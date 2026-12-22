# Architecture

Technical reference for **plan-approve-build**: how the system actually works —
the graph factory, the compiled pipeline, state, routing, stage executors, the
OpenCode integration layer, the store, the dashboard, and the tests.

- Product-level description + table of contents: [../README.md](../README.md)
- Environment setup: [setup.md](setup.md)

**Doc convention**: every section opens with a plain-language **"In plain
language"** intro (what the section describes, why it exists, what problem it
solves) before the machine-readable tables and diagrams. Follow-up ideas
recorded but not built live in [todo/](todo/).

## Table of contents

1. [System overview](#1-system-overview) — the five components, the request path, the issue queue, the source map
2. [Entry point & config resolution](#2-entry-point--config-resolution) — the factory graph, user scoping, the resolution order, the pin rules
3. [Pipeline config schema](#3-pipeline-config-schema) — `PipelineConfig` / `StageConfig` / gate + work settings, validation, the built-in baseline
4. [The compiler & routing](#4-the-compiler--routing) — node registration, routers, targeting, round caps, the escalation decision point, the `base` pipeline
5. [State](#5-state) — the field reference, `GateDecision`, the two note channels
6. [Stage execution](#6-stage-execution) — the work-node wrapper contract, the per-kind executors, the MCP signal bus, the session model, the shell stages
7. [Git & workspace lifecycle](#7-git--workspace-lifecycle) — repo resolution, checkout, worktrees, permissions, the security posture
8. [OpenCode integration layer](#8-opencode-integration-layer) — the clients, the services object, the prompts, the pipeline MCP server
9. [Store layout](#9-store-layout) — every namespace, its keys, and its content
10. [Dashboard](#10-dashboard) — the auth proxy, the SSE client, the store helpers, the page ↔ store mapping
11. [Interfaces & deployment](#11-interfaces--deployment) — the CLI, the server config, the containers, the environment variables
12. [Testing strategy](#12-testing-strategy) — what each test file pins

## 1. System overview

**In plain language**: the system is five moving parts — an orchestration
server that keeps every issue's state and survives restarts, coding-agent
servers that do the actual work, a web UI where you watch and decide, a
dispatcher that respects your concurrency limit, and GitHub for the release.
This section maps each part to its code, shows how a request flows from
browser to agent, and documents the issue queue that fronts every run. The
rest of the document then goes one layer deeper at a time.

Five components:

| Component | What it is | Where |
| --- | --- | --- |
| **Aegra server** | Self-hosted Agent Protocol server (LangGraph-compatible SDK/APIs) running the pipeline's factory graph; PostgreSQL checkpointer, Redis job queue | `src/plan_approve_build/` + `aegra.json`; run with `uv run aegra dev` / `aegra serve` |
| **OpenCode servers** | The agent engine — HTTP API servers running coding agents (sessions, shell, worktrees, permissions). One per role: `dev`, `test`, `production` | configured in the store (`pipeline/servers`); see [§8](#8-opencode-integration-layer) |
| **Dashboard** | Next.js web UI: issue entry, live run timeline (SSE), gate/escalation cards, pipeline-config and infrastructure management | `dashboard/`; see [§10](#10-dashboard) |
| **Queue worker** | Stateless queue dispatcher: starts queued issues (manual order first, then FIFO) and resumes decisions made on paused issues when a concurrency slot frees (see [Issue queue](#issue-queue) below) | `src/plan_approve_build/queue_worker.py`; compose service |
| **GitHub** | The release flow: PR lookup, mergeability checks, and the merge itself — deterministic REST calls, not an agent | `src/plan_approve_build/opencode/github.py` |

Request path:

```diagram
Browser
   │   dashboard proxy (dashboard/proxy.ts — single-password JWT gate)
   │   every API call is same-origin: /api/aegra/* (streamed through, SSE included)
   ▼
Aegra server (:2026)
   │   Agent Protocol REST + SSE (threads / runs / store)
   │   aegra.json binds the graph name "pipeline" → graph.py:graph (factory)
   ▼
Compiled pipeline (compiler.py)
   │   one StateGraph per request, compiled from the thread's PipelineConfig
   ▼
OpenCode HTTP API + GitHub REST
       sessions (agents) · shell (CI/deploy) · worktrees · permissions · PR merge
```

One **thread per issue**. Gates pause the run with `interrupt()` and checkpoint
to PostgreSQL, so days-long waits and restarts resume exactly where the issue
stopped. All automatic loops are capped (`MAX_ROUNDS = 3` by default, overridable
per config with `max_rounds`); beyond the cap the issue escalates to a human
decision point instead of looping forever.

### Issue queue

Issues keep the submit → draft → **Start** lifecycle, but Start no longer
launches a run directly — it **enqueues**:

```diagram
submit issue  →  draft  (no run, no branch/worktree)
      │
      ▼  user presses Start (thread page)
   queued  ──────► queue (manual order first, then FIFO by Start time)
                        │
                        ▼  the queue worker starts the run when a slot is free
                 planning → … → done / cancelled   (the pipeline, unchanged)
                        │
                        ▼  pauses at a gate / escalates (no slot held while waiting)
                 most decisions re-queue AT THE TOP (order 0 + the resume
                 payload) → the dispatcher resumes them when a slot frees
                 PR-gate merge decisions and gate Escalate decisions resume
                 immediately — never queue
```

- **Enqueue** (dashboard): the thread's state flips `draft → queued` (a direct
  state write), then one store item lands: `pipeline/queue/<thread_id>` →
  `{"enqueued_at": <ISO-8601>}` — the moment Start was pressed. State first,
  item last; a failed item write rolls the status back to `draft`. The item
  PUT is keyed by thread id, so racing Starts can't double-enqueue.
- **Ordering**: items sort by an optional integer `order` FIRST (the queue
  page's ↑/↓ manual reorder materializes the displayed order as 1..N; a
  decision re-queued at the top carries `order: 0`), then FIFO by
  `enqueued_at` among the items without one ("manual order wins, new work
  goes to the back" — a newly enqueued item carries no `order`). A rank is
  an integer OR an integer-valued float: JSON has a single Number type, so
  a raw-written `2.0` reaches the Python worker as float `2.0` but the
  dashboard's JS as the integer `2` (which it ranks) — the worker accepts
  integer-valued floats too (`float.is_integer()`), and a malformed rank (a
  non-integer float, string, bool, null, NaN/Infinity) sorts with the FIFO
  block on all three comparators. Ties anywhere break by `enqueued_at` then
  thread id. The rule is identical in all three comparators:
  `queue_worker.py::_queue_sort_key`, `lib/queue.ts::compareQueueOrder`, and
  the `/api/queue` snapshot — the dispatcher, the page's ranks, and the
  thread page's position banner can never disagree. Reordering writes only
  the items whose `order` changed (a swap is 2 writes; the first move
  materializes the queue once).
- **Decision resume** (issue #24): a thread paused at a gate or escalation
  (`awaiting_gate` / `escalated`) holds NO slot — a human decision must not
  block the queue. Most NON-TERMINAL decisions (gate reject;
  escalation continue/restart) therefore re-queue the thread AT THE TOP —
  one DECISION item, `{"enqueued_at": iso, "order": 0, "resume":
  <decision minus the model>}` (the model override rides the pin, applied
  first, exactly as the old immediate path did) — and the dispatcher
  RESUMES it (the same `command: {"resume": …}` the card used to send) when
  a slot frees, so concurrency is respected. Re-deciding overwrites the
  item (same key; last decision wins) ONLY after the queue is stopped
  (issue #46 — the pause-first gate; see Pause below). The PR gate's
  merge-triggering decisions are the exception to the QUEUE wait:
  `approve` / `skip` and the legacy `merge` / `merge_and_deploy` aliases at
  the gate directly after a `pr` stage resume immediately
  (`lib/queue.ts::isMergeGateDecision`), because merging a PR must never
  wait for a dispatcher slot; the page also deletes any stale decision item
  best-effort before streaming. A conflicting merge still takes the existing
  PR-stage bounce / re-approval path — only the pre-merge queue wait is
  removed. So does the gate card's ESCALATE decision (issue #53):
  `lib/queue.ts::isEscalateGateDecision` matches `escalate` at ANY gate
  (every gate offers it — `gate.py` NORMAL_ACTIONS), and the resume carries
  no agent compute — the deterministic gate node runs into the escalation
  decision point and interrupts again — so escalation is immediate like
  the merge bypass, with the same stale-item deletion and pause-first
  rules. Immediate terminal closes, PR-gate merges, and gate escalations
  still ride the pause-first gate when a decision is already registered, so
  exactly one resume path exists. TERMINAL decisions (escalation cancel / done) keep the
  immediate stream: closing an issue never waits behind a full queue, and
  their resume run only cleans up. The dispatcher
  resumes a decision item ONLY while the thread still sits at a decision
  point (anything else prunes) AND the queued action still FITS the
  thread's CURRENT pending interrupt — a **kind guard**: the gate interrupt
  accepts approve/reject/skip/escalate (+ the legacy merge aliases), the
  escalation interrupt accepts continue/restart. While the item waited,
  another actor can SWAP the interrupt (the agent-error / kill-watchdog
  passes resume a gate-paused thread with `{action: escalate}`), and
  replaying the mismatched decision raises inside the node — the resume
  CONSUMES the interrupt, the run errors, no card remains (the thread
  bricks and BOTH decisions are lost; queueing widens that race window
  from milliseconds to the whole queue wait). A mismatch prunes with a
  loud log — the page re-renders the CURRENT card for a fresh decision.
  A stranded thread (Aegra refuses every resume) is pruned with a loud log
  too — and the thread page PRE-CHECKS the stranded shape (its latest run
  errored) before queueing or immediately resuming a decision, showing the
  stranded guidance (direct close / delete) instead of a bounce that
  reverts the banner silently. On the Issues page the placement follows the
  queue state (issue #48): a registered decision's row appears ONLY under
  "Waiting in queue" (its badge names the decision); a human-waiting issue
  with no queue item appears under "Not in queue" — never "In flight",
  which renders the issues ACTUALLY doing work (plus dead "error" runs).
- **Draft index** (`pipeline/drafts/<thread_id>` → `{"draft_since": <ISO-8601>}`):
  a derived cache of the draft threads so the dashboard's "Not in queue" list
  needs no full-thread fan-out (drafts are a bounded set; display fields still
  come from the thread state). The list also carries the unqueued
  human-waiting rows (a gate pause / escalation with no queue item — issue
  #48), derived from the snapshot's active rows, not from this index. Kept
  current by the writers at each transition — created by `/issues/new`,
  deleted by Start (enqueue), re-added by
  Stop (dequeue) and the worker's poison-pill demote, deleted by issue deletion
  — with the same state-first/item-last ceremony as enqueue. The worker's
  reconcile sweep (`_reconcile_drafts`) is the backstop: housekeeping that runs
  **every tick regardless of pause**, validating each item against the
  checkpoint and deleting the ones that disagree (deleted thread → 404, or
  `status ≠ draft`) while a transient state-read error keeps the item (never
  deletes on doubt). The checkpoint stays the source of truth — the sweep only
  prunes disagreement, never a valid draft.
- **Thread mirror** (`pipeline/threads/<thread_id>` → the display fields): a
  derived index of the per-thread display fields (title / issue head / repo /
  status / round / interrupt flag) the Issues page's "All issues" list reads,
  so listing EVERY issue costs ONE store search instead of a state read per
  thread — Aegra serves state reads at a bounded, serialized throughput, and
  the full fan-out is what made the cold `/api/issues` take seconds. Writers
  upsert/patch their own item synchronously (create / edit / enqueue / demote /
  delete — `thread_updated_at: ""` forces the next refresh); the worker's
  reconcile pass (`_reconcile_thread_mirrors` — housekeeping, runs **every tick
  regardless of pause**) converges the rest: a thread is re-read when its
  mirror is MISSING (backfill), when the thread row MOVED (the search's
  `updated_at` differs — it advances on run start/finalize, status transitions
  and metadata edits, but NOT on checkpoint writes), or while the run is
  `busy` (mid-run stage transitions stay near-live); everything else is re-read
  once the mirror AGES past `MIRROR_SWEEP_SECS` (the convergence backstop for
  writes that touch neither — a raw-API state write on an idle thread, a lost
  best-effort PUT). State reads are capped per tick (`MIRROR_SCAN_CAP`) so the
  one-time backfill drains over ticks; a 404 deletes the item, a read error
  skips it (never mutates on doubt), and orphan items (thread gone) are
  pruned. The poison-pill demote touches the mirror item up directly (its
  draft write is checkpoint-only — a change the gate would miss for up to a
  sweep). The checkpoint stays the source of truth.
- **Platform-kill watchdog** (`_escalate_killed_runs`): a run that dies from
  OUTSIDE the graph leaves its thread a ZOMBIE — thread row `error`, the
  state still claiming an in-flight stage (`planning`/`running`). The pass
  scans every errored thread each tick and repairs BOTH shapes:
  - **Pending-task kill (issue 13)** — Aegra's `BG_JOB_TIMEOUT_SECS` cap or
    the lease reaper kills the run; the PENDING TASK survives. Repair: the
    escalation breadcrumb + a consumable kill marker + a command-form run —
    the re-executed node consumes the marker (agents.py's entry check) and
    returns the escalation dict WITHOUT re-prompting the agent; the existing
    router carries the graph to the decision node.
  - **Next-less lost resume (issue 36 —
    `docs/report/2026-12-21-issue-36-bricked-thread.md`)** — a resume
    crashed mid-write-application (LangGraph `InvalidUpdateError`) CONSUMED
    the escalation interrupt WITHOUT applying its writes: status frozen
    mid-run, `next` empty, no interrupt — no component could ever decide the
    thread. The repair is the operator's manual surgery, automated
    (`_escalate_one_nextless`): `POST /threads/<id>/state` with the values +
    `as_node` (Aegra applies them as if the node had written them; every
    work router checks `stage_error` FIRST, so `next` recomputes to
    `["escalated"]`), then `POST /threads/<id>/runs` **checkpoint-only**
    (input stays `None` → Pregel resumes from `next`; the escalated node
    hits its real `interrupt()` — the existing decision card). A
    command-form run cannot do this: `goto` re-executes a PENDING task —
    there is none. The lost node resolves as `escalation.node` →
    `stage_error.node` → the last non-gate, non-terminal `timeline` node (a
    gate router follows the recorded decision, not `stage_error` — never a
    safe `as_node`); nothing resolvable → a loud skip (the manual surgery
    stays the fallback). When the escalation context SURVIVED the crash the
    write PRESERVES it (the card keeps the original error); otherwise it
    writes the full set — no `platform_kill` marker (the repair run lands
    directly on the decision node; `continue` must re-run the named node
    for real).
  - **Error-text fidelity (issue 36, recommendation 3)**: platform-origin
    run errors are tagged honestly on the card — the lease reaper's
    retry-budget message becomes "platform: run lost during a worker
    restart — the stage never failed on its own", the job-timeout kill
    keeps the friendly default — with the RAW text preserved in parentheses;
    a genuine stage/graph error passes through verbatim.
  Guards: a pending interrupt or a non-`error` latest run → skip (something
  else owns the thread); the runs fetch is best effort (its failure leaves
  the status unknown and the path's default text standing). Housekeeping:
  runs **every tick regardless of pause**, best-effort per thread, capped
  per tick (`KILL_SCAN_CAP`) — the backlog drains over consecutive ticks
  without starving, and the escalated status flip makes each repair
  idempotent. **Restart hygiene**: quiesce in-flight runs BEFORE `docker
  compose up --build` — an orphaned run burns the reaper's retry budget
  fast (the incident report's timeline).
- **Zombie-run sweep** (`_finalize_zombie_runs`): the interrupt-side twin of
  the platform-kill watchdog. A cancel path that writes a terminal status
  over a PAUSED run leaves the run frozen at `interrupted` forever — the
  thread sits in Aegra's busy/interrupted candidate sets and EVERY
  state-fetch pass keeps paying for it (the worker's slot count,
  `/api/queue`'s active section, the Issues page's attention list); under
  load that queue of dead reads is what makes `/api/queue` take seconds.
  The sweep DELETES such threads — signature: thread status `interrupted` +
  pipeline status terminal (`cancelled`/`done`) + no pending interrupt +
  frozen (stale, ≥ `ZOMBIE_STALE_SECS`) timestamp — together with their
  directly-keyed store items (pin / queue / draft / thread mirror). Guards:
  `draft`/`queued`
  are never deleted (unsent issue content), a fresh timestamp means a cancel
  may still be in flight, a pending interrupt is left for a human, and only
  `interrupted` is searched (a busy thread's run is still live — it
  finalizes itself). Housekeeping: runs **every tick regardless of pause**,
  best-effort per thread, capped per tick like the kill watchdog. The
  dashboard's cancel paths avoid creating these in the first place:
  cancel-on-config-delete DELETES a thread paused at an interrupt instead of
  writing a terminal state over its frozen run, and the issue page's direct
  close cancels non-terminal runs (interrupts included) best-effort before
  its state write.
- **Agent-error escalation** (`_escalate_reported_errors`): the consumer of
  the LATE `report_error`'s thread-level marker (the stage already reported —
  its signal can no longer reach a wait; see
  [§6](#6-stage-execution)). The pass scans the events namespace for pending
  markers (ONE store search — only threads that actually carry a request are
  touched, no thread fan-out) and acts on each: deleted/terminal → prune;
  already at the escalation decision point → prune (a human is deciding —
  the pass never fabricates a decision); a GATE interrupt → resume the
  thread with the gate's `escalate` decision (command-form run on the plain
  runs endpoint; the marker is NOT deleted at POST time — the gate node
  merges its message and caller identity, then consumes it, while the resumed run executes); no interrupt
  (running/idle) → leave it: an ACTIVE wait of the running stage may
  still bail on it, or the thread may pause at a gate with the marker
  pending (a later tick's gate branch picks it up) — otherwise the next
  stage's fresh send clears it before its wait runs, the gate-less
  chain's coverage limit (§6). A 409 (a human resumed concurrently / thread
  busy) leaves the marker for the next tick; consumed tombstones (a
  node-side store without `delete`) are pruned. Housekeeping: runs **every
  tick regardless of pause**, best-effort per thread (one bad thread never
  blocks the rest), capped per tick (`AGENT_ERROR_SCAN_CAP`) like the kill
  watchdog — the backlog drains over consecutive ticks.
- **Dispatch** (queue worker, `queue_worker.py`): a stateless poll loop over
  the Aegra REST API. Each tick: read the queue, read the concurrency setting,
  count the active issues, then dispatch the **head** of the queue (manual
  `order` first, then FIFO by `enqueued_at`, tie-break thread id) per free
  slot. A PLAIN item starts the thread's run with the same body the Start
  button used to create (`POST /threads/<id>/runs`, `assistant_id:
  "pipeline"`, `input: {"status": "planning"}`); a DECISION item (a `resume`
  payload) RESUMES the paused thread's interrupt with the same
  `command: {"resume": …}` the decision card used to send. Drafts and queued
  issues are invisible to the dispatcher; the graph never branches on
  `queued` (the run's input carries `planning`).
- **Slots**: only `planning` / `running` hold one — a human-waiting thread
  (`awaiting_gate` / `escalated`) consumes zero compute while a human decides
  and RELEASES its slot (its decision re-queues it at the top instead; issue
  #24). Counted per tick, no bookkeeping: pipeline threads whose THREAD
  status is `busy`/`interrupted` whose pipeline status is in
  `{planning, running}` — plus a thread whose run is BUSY while its status
  hasn't caught up (a decision resume mid-flight; the run IS the work, so the
  tick window can never over-start), except the just-finished / dead /
  not-started shapes (`done` / `cancelled` / `error` / `draft` / `queued`).
  `error` threads don't hold slots (their run is dead — a crashed issue is
  restartable by hand).
- **Concurrency**: `pipeline/meta` → `queue_concurrency`
  (`{"concurrency": n}`; missing/malformed → 1; clamped ≥ 1), re-read every
  tick — raising it starts more on the next tick; lowering it below the active
  count just pauses starts. Set on the dashboard's Settings page.
- **Pause** ("Stop queue" / "Start queue" — the Issues page's queue section
  AND the thread page's decision-registered banner, which needs the control
  right where a decision gets changed): `pipeline/meta` → `queue_paused`
  (`{"paused": true}`; missing/malformed → not paused; only a literal `true`
  pauses), re-read every tick — while paused the worker dispatches NOTHING
  (queued items stay put, no prunes either) and running issues are
  unaffected. A decision waiting to resume waits too (the flag means nothing
  new starts — documented, not special-cased). A tick already past the check
  may still start one item; the next tick respects the pause. The flag is
  store-backed, so the paused state survives dashboard reloads.
  **Changing a registered decision requires the paused queue** (issue #46):
  `decide()` refuses the overwrite while the queue runs — the dispatcher can
  consume the item on any tick and bury the change silently. With the queue
  stopped the overwrite is safe by construction (the dispatch pass does
  nothing at all while paused); a rare in-flight tick that consumes the OLD
  decision between the pause and the change is SURFACED (a best-effort
  post-write check: item gone / run started → error, never a clean
  "Decision changed" toast).
- **Overrides**: a queued issue's thread page offers "Start now" — deletes the
  queue item and starts the run immediately, bypassing the limit. The queue
  page's per-row "Start now" is the same override for a waiting row — and
  for a DECISION item it RESUMES the paused thread with its queued decision
  instead. The queue page's per-row ↑/↓ buttons are the manual ordering
  controls (they write the items' `order`). The CLI's `cli.py start` remains
  a direct, unqueued start.
- **Failure modes**: a stale queue item (thread deleted, started by hand, a
  decision whose thread moved on) is pruned on sight; a run-creation 409 (the
  thread is already busy — the double-tick race) is a prune, not a failure; a
  stranded thread's decision item is pruned with a loud log (Aegra refuses
  every resume — retrying can never succeed); repeated run-creation failures
  bump an attempts counter and, past 3, dequeue — a PLAIN item demotes the
  thread to `draft` (the Start button becomes the manual retry), a DECISION
  item leaves the thread PAUSED at its decision point instead (it is
  mid-flight, not a draft — the card on its page is the manual retry). The
  worker is stateless — a restart mid-queue drains in queue order, and
  Aegra's per-thread run mutex plus the pre-start state check mean an issue
  is never started twice.

> **Performance note**: several of the mechanisms above (the thread mirror,
> the draft index, the capped sweeps) exist because Aegra serializes state
> reads at ~45 ms each — the known perf observations and candidate
> improvements are collected in
> [todo/performance-improvements.md](todo/performance-improvements.md).

### Source map

| Path | Role |
| --- | --- |
| `src/plan_approve_build/graph.py` | Aegra factory-graph entrypoint: config resolution, pinning, user scoping |
| `src/plan_approve_build/queue_worker.py` | Issue-queue dispatcher (compose service; see [Issue queue](#issue-queue)) |
| `src/plan_approve_build/pipeline_schema.py` | `PipelineConfig` / `StageConfig` / gate + work settings, validation, built-in baseline |
| `src/plan_approve_build/compiler.py` | `compile_pipeline`: config → `StateGraph`, plus every conditional router |
| `src/plan_approve_build/state.py` | `PipelineState`, `GateDecision`, `TimelineEvent`, `MAX_ROUNDS` |
| `src/plan_approve_build/nodes/` | Per-kind stage executors (`plan.py` … `escalation.py`) + shared helpers (`agents.py`, `prompts.py`, `events.py`) |
| `src/plan_approve_build/opencode/` | `client.py` (OpenCode HTTP client), `servers.py` (registry), `services.py` (injection), `github.py` (release flow) |
| `cli.py` | Minimal CLI over the Agent Protocol REST API (the same surface the dashboard uses) |
| `aegra.json` | Server config: binds the `pipeline` graph |
| `dashboard/` | Next.js web UI |
| `tests/` | Unit tests (mock transport) + integration tests (live server) |

## 2. Entry point & config resolution

**In plain language**: every run of the pipeline is built from a JSON config
stored in the database — not baked into the code — and the first time a thread
runs, that config is frozen ("pinned") so later edits never disturb work in
flight. This section covers how the server finds a thread's config, the order
it falls back through, and the rule that keeps state reads from writing pins.

`aegra.json` binds the graph:

```json
{
  "graphs": { "pipeline": "./src/plan_approve_build/graph.py:graph" },
  "checkpointer": { "durability": "sync" }
}
```

`graph.py:graph(config, runtime)` is an Aegra **factory graph**: per request it
resolves the thread's `PipelineConfig`, builds the `PipelineServices`
(OpenCode clients + GitHub config, [§8](#8-opencode-integration-layer)), and
returns `compile_pipeline(cfg, services=services)`.

### User scoping

Store namespaces in a factory graph are **relative** — the store injected into
a factory is not auto-scoped the way the HTTP API scopes it under
`users/<user_id>`. Every store call in `graph.py` prefixes the namespace
explicitly via `user_scoped(user_id, relative)` → `("users", <user_id>, ...)`,
so factory reads/writes land in exactly the items the dashboard writes through
the API. The user id resolves as: `configurable.langgraph_auth_user_id` →
`runtime.user` (str / dict / attributes) → `"anonymous"` (`_user_id`).

### Resolution order (`_resolve_config`)

For a thread, the config is resolved in this order:

1. **Pin with a snapshot** (`pipeline/pins/<thread_id>` = `{"name", "config"}`)
   — used as-is; the snapshot IS the thread's graph.
2. **Pin with a name** (`{"name": "<config>"}`) — fetches
   `pipeline/configs/<name>`; on a hit the pin is upgraded to the snapshot
   form (when pinning is allowed), so later edits can't change this thread.
3. **Legacy pin** (`{"version": n}`) — resolves `pipeline/versions/v{n}` and
   upgrades the pin to the snapshot format.
4. **Store default** — `pipeline/meta.default` = `{"name": "<config>"}` →
   `pipeline/configs/<name>`; the result is pinned.
5. **Legacy default** — `pipeline/meta.latest` = `{"version": n}` →
   `pipeline/versions/v{n}`; pinned.
6. **Built-in baseline** — `DEFAULT_PIPELINE_CONFIG` (named `base`), pinned
   nowhere (nothing in the store).

Invalid stored configs **propagate**: a bad save fails loudly on the next run
instead of silently swapping in the built-in pipeline.

### The `pin_writes` rule

Only **real runs** write pins. `_load_config` reads
`runtime.access_context` (defaulting to `"threads.create_run"`) and passes
`pin_writes=(access_context == "threads.create_run")`. The server also builds
the graph for state reads/updates (`threads.read` / `threads.update` — which
the dashboard polls every few seconds); a pin write there would resurrect pins
that were just deleted (force-delete, issue delete). So a read resolves the
config for topology but never (re-)creates a pin.

### Local/test entrypoint

`build_graph(checkpointer=None, config=None, services=None)` compiles a config
directly (default: the built-in pipeline) — used by the tests and local runs;
the Aegra server uses the `graph` factory above.

## 3. Pipeline config schema

**In plain language**: a pipeline config is a deliberately small, validated
recipe — a fixed menu of stage kinds in a near-linear order — and that
constraint is exactly what makes it safe to edit from the dashboard without a
graph editor. This section is the field-by-field reference: what each field
means, what the validator rejects, and what the built-in `base` pipeline looks
like.

`pipeline_schema.py` is deliberately constrained: fixed stage kinds,
near-linear topology, exactly two branch mechanisms (reject-loop, escalation).
It is **not** a general workflow DSL — that constraint is what makes configs
editable from the dashboard without a graph editor.

```python
StageKind = Literal["plan", "implement", "verify", "review", "test", "pr",
                    "deploy", "gate", "escalated"]
WORK_KINDS = ("plan", "implement", "verify", "review", "test", "pr", "deploy")
RESERVED_IDS = frozenset({"done", "escalated", "merge"})  # compiler-owned node names
```

### `PipelineConfig`

| Field | Rule |
| --- | --- |
| `name` | matches `^[a-z][a-z0-9_-]*$` (config names are entities, not versions) |
| `stages` | non-empty list of `StageConfig`, executed in order |
| `max_rounds` | optional int ≥ 1 — config-level cap on **automatic** retry rounds (verify red / review findings / test failures / merge conflicts); unset → `MAX_ROUNDS` (3) |

### `StageConfig`

| Field | Rule |
| --- | --- |
| `id` | matches `^[a-z][a-z0-9_]*$`; unique; may not collide with `RESERVED_IDS` |
| `kind` | one of the nine `StageKind`s |
| `gate` | only on `gate` stages (defaulted to `GateSettings()` when absent) |
| `work` | only on work stages; fields validated per kind (below) |
| `optional` | work stages only — the gate before it offers a **skip** action. `deploy` stages are ALWAYS optional regardless of the flag (the compiler derives it from the kind) |

`StageConfig._settings_consistency` enforces: gates carry no `work`, escalated
carries no settings, and a work stage may only set the fields its kind allows.

### `GateSettings`

| Field | Default | Meaning |
| --- | --- | --- |
| `round_cap` | `MAX_ROUNDS` (3) | reserved for future per-gate cap tuning — automatic loops currently share the global cap; **manual rejects are unlimited** and never auto-escalate |
| `note_required` | `True` | "no 'no' without a note" — a reject without a note raises |

A reject's **destination is NOT a setting**: the human chooses it at reject
time — the decision carries `reject_target` (one of the gate's PRECEDING
stages; mandatory for a reject, validated by the gate node against the
candidate list in its interrupt payload). The old `reject_target` setting is
removed — a stored config still carrying it loads with the stale value inert
(pydantic ignores the extra field), and `dashboard/lib/base-sync.ts` purges
it from the stored base.

Two gate behaviors are **topology-derived**, not settings: a gate whose next
stage is a `deploy` stage offers **skip** (deploy is always optional — at the
pr gate skip merges the PR and then skips the deploy), and a gate that
directly follows a `pr` stage (the **pr gate**) merges the PR on approve AND
on skip — the compiler wires its internal `merge` node after it, and the
merge router lands a skip past the deploy stage. At most one gate may
directly follow a `pr` stage (validation).

### `WorkSettings` and the per-kind allow-list

`_WORK_FIELDS_BY_KIND` — a misconfigured stage fails loudly at config
validation, not at run time:

| Kind | Allowed `work` fields |
| --- | --- |
| `plan` | `model`, `prompt` |
| `implement` | `model`, `prompt` |
| `verify` | `command`, `cwd` |
| `review` | `model`, `prompt`, `reviewers` |
| `test` | `model`, `prompt`, `command` |
| `pr` | `model`, `prompt`, `base` |
| `deploy` | `command`, `cwd`, `server` |

Timeouts are NOT per-stage: the two named defaults (Settings → `pipeline/meta`
`agent_timeout` / `shell_timeout`; unset → 7200s / 1800s) apply to every stage
of their kind. An old pinned config carrying `work.timeout` still loads —
pydantic ignores the extra field; the stale value is inert.

Field meanings: `model` (`"provider/model-id"` or `{providerID, id}`; the
`"auto"` sentinel makes the system pick from the Settings priority list —
`pipeline/meta` `models`, see `opencode/auto_model.py`; unset → the server
default), `prompt` (override the hardcoded
template — contract variables still interpolate; see
[§8](#8-opencode-integration-layer)), `command` (verify: CI, default
`make test`; deploy: the deploy command; test: the boot command — each
resolved **repo override (Settings → Repo commands,
`pipeline/repo_commands`) → this field → the built-in default**, so a
repo-specific command beats the config's), `cwd`,
`reviewers` (parallel read-only reviewers, default 1), `server`
(deploy target: `testing`/`production`, default production). The pr
stage's old `base` field is REMOVED — the issue's `target_branch` selection
is authoritative for the PR base (normalized at provisioning; an empty
selection becomes the detected default, main/master), and a stored config
carrying `work.base` loads with the stale value inert (pydantic ignores the
extra field, like `work.timeout`).

### Pipeline-level validation (`PipelineConfig._validate`)

- Duplicate stage ids → error; ids in `RESERVED_IDS` → error.
- A `gate` may not be the **first** stage (nothing to loop back to).
- A `review` stage needs a producer: a `plan` or `implement` stage must
  precede it — the review's subject is **derived from the topology** (an
  implement precedes → the implement diff; else the plan's output; see
  [§6](#6-stage-execution)).
- Only work stages can be `optional`.
- An `escalated` stage must be the **last** stage.
- At most one gate may **directly follow a `pr` stage** — that is the pr gate
  (its approve merges the PR via the compiler's `merge` node; a second one
  would have nowhere to merge).

### The built-in baseline

`DEFAULT_PIPELINE_CONFIG` (named `base`) is the full README pipeline — the
stage table is in [§4](#4-the-compiler--routing). With an empty store, every
run uses it.

The dashboard mirrors the default as a **generated fixture**
(`dashboard/lib/default-pipeline.json`, written by `uv run python -m
plan_approve_build.export_default`; `tests/test_default_fixture.py` fails on
drift), so the Python schema is the single source of truth. Because the
pipeline is store data, a deploy that changes the baseline would otherwise
leave an already-seeded store stale. The dashboard therefore **syncs the
stored `base` on page load** (`/pipeline`, `/issues/new` — `lib/base-sync.ts`):
it diffs the stored base's TOPOLOGY (stage id/kind/order/optional — exactly
the fields the base editor locks; the removed `release` gate flag is part of
the signature too, so a stale base carrying it is rewritten once) against the
mirror and, only when it differs, rewrites the stored base with the new
topology, carrying the user's node settings over by stage id (work settings
filtered to the kind's valid fields; gate tuning — `note_required`,
`round_cap`; `max_rounds`). It never creates a missing `base`
(the empty-store seed button owns that), never touches pins, duplicates,
`pipeline/meta`, `pipeline/servers`, or outputs, and pinned in-flight threads
keep their snapshots. Known gap: an issue created via the raw API between a
deploy and the first dashboard open still resolves the stale `base`.

## 4. The compiler & routing

**In plain language**: the compiler turns a config into the actual state
machine — wiring every stage, gate, and failure loop together, including the
rules that keep automatic retries bounded and hand over to a human when the
cap is hit. This section documents the nodes, the routers, the targeting
helpers, and the escalation decision point.

`compile_pipeline(config, checkpointer=None, services=None)`
(`compiler.py`) turns a config into a LangGraph `StateGraph(PipelineState)`
and compiles it. `max_rounds = config.max_rounds or MAX_ROUNDS`.

### Node registration

- Every stage becomes a node under its `id`, built by `_executor_for` (the
  per-kind executor factories in `nodes/`).
- Reserved nodes the compiler always adds:
  - **`done`** (`nodes/done.py:make_done_node`) — terminal: sets
    `status: "done"` → `END`, and deletes the issue's worktrees but RETAINS
    the branch (see [§7](#7-git--workspace-lifecycle)).
  - **`escalated`** (`nodes/escalation.py:make_escalation_node`) — the
    escalation **decision point** (an interrupt, not terminal; see below). Its
    terminal `cancel` branch force-stops every session, then deletes the
    worktrees AND the branch family and CLOSES the issue's open PR (cancel is
    the only path that disposes of a PR); its `done` branch deletes the worktrees
    but keeps the branch; its `restart` branch resets the workspace in place.
- **`merge`** (`nodes/merge.py:make_merge_node`) — added when a gate DIRECTLY
  FOLLOWS a `pr` stage (the pr gate — topology-derived, no config flag; the
  schema allows at most one): the pr gate's approve routes into it, and it is
  bound to that `pr` stage, whose session resolves conflicts.

Note the two meanings of "escalated": a config stage of **kind** `escalated`
is a terminal marker (→ `END`, sets `status: "escalated"`, built by
`nodes/done.py:make_escalated_node` — which cleans up the issue's worktrees
like `done`), while the compiler-internal **`escalated` node** is the human
decision point. They never collide because `escalated` is a reserved stage id.

### Edges and routers

`START → stages[0]`. Every work stage gets a conditional edge
(`_work_router`): normally the next stage — the bounce target for verify/review
— but a hard failure (`stage_error`) sends it to `escalated`. Gates, the
merge node, and the escalation decision point are conditional too; an
`escalated`-kind stage and `done` go straight to `END`. The pr stage is a
plain work stage: its next stage IS the pr gate, so a fresh PR AND a conflict
resolution both go back to the gate (a resolved conflict is **not**
auto-merged — the gate re-approves it). The routers:

| Router | Used by | Routing |
| --- | --- | --- |
| `_gate_router` | every gate | `approve` → the next stage (or `approve_id` — the pr gate routes approve into the `merge` node); `skip` → the skip target (offered when the next stage is optional OR a deploy stage — deploy is always optional) — or `skip_id` when set (the pr gate routes skip into the `merge` node too: the PR merges, the merge router skips the deploy); `escalate` → `escalated`; otherwise (reject) → the node the human CHOSE — the decision's `reject_target`, validated and recorded by the gate node (the conditional edge's targets carry EVERY preceding stage). **Unlimited** — manual rejects never auto-escalate. |
| `_merge_router` | the merge node (the pr gate's merge step) | `stage_error` → `escalated`; `merge_outcome == "merged"` → the pr gate's NEXT stage (`done` when the gate was last) — unless the gate's decision was a skip (`gate.skip` recorded), then the gate's SKIP target (the deploy is skipped: merge, don't ship); `"conflict_capped"` → `escalated`; `"conflict"` → the pr stage (resolve, then the gate re-approves). |
| `_work_router` | work stages | `stage_error` → `escalated`; verify: `"pass"` → next, `"fail_capped"` → `escalated`, `"fail"` → the bounce target; review: `"clean"` → next, `"findings_capped"` → `escalated`, `"findings"` → the bounce target; test: `"pass"` → next, `"fail_capped"` → `escalated`, `"fail"` → the bounce target. |
| `_escalation_router` | the `escalated` node | `cancel` / `done` → `END`; `continue` → the triggering target (`escalation.node`, then `gate`, then `previous` — first one that is a real stage id, else the first stage); when a pr gate exists the compiler-internal `merge` node is ALSO a legal target (a failed merge op retries the merge itself — idempotent, never the first stage); `restart` (or anything else) → the first stage. |

### Targeting helpers

- **`_bounce_target(stages, index)`** — where an AUTOMATIC failure bounces:
  the nearest preceding **implement** stage; else the previous stage; else the
  first. The fix belongs in the code — re-reviewing unchanged code changes
  nothing — so a red verify / findings / test failure re-runs implement → CI →
  review. Used by the verify/review/test automatic loops ONLY: gate rejects no
  longer route automatically — the human chooses the destination node at
  reject time (the decision carries it; every preceding stage is a candidate).
- **`_skip_target(stages, optional_index)`** — where a gate's "skip" lands:
  past the optional stage **and** the gates that review it (a gate corresponds
  to the node before it), on to the next work stage — e.g. gate2 → skip test →
  past test + gate3 → pr; gate3 → skip deploy → `done`. At the pr gate skip
  FIRST enters the merge node (the PR merges), then lands on this target (the
  merge router reads the recorded skip decision — merge, don't ship). Only work
  stages can be skipped (deploy stages are always skippable), so the scan stops
  at the next non-gate stage; nothing but gates after it → `done`.

### Round caps

Automatic loops are bounded by `state.attempts` (per-stage execution counts):
verify/review/test record `fail_capped` / `findings_capped` / `fail_capped`
when `attempts[bounce_target] > max_rounds`; the merge node records
`conflict_capped` when `attempts[pr_stage_id] > max_rounds`. Failures through
the cap still bounce; only a failure on a round BEYOND the cap escalates
(default cap 3: round 4 escalates). Reasons are `verify_failed` /
`review_findings` / `test_failed` / `merge_conflict`. The escalation card's
**Retry** action (wire name `continue`) preserves `attempts`, so the retry runs
as attempt `n + 1`; when the count is already beyond the cap, another failure
re-escalates immediately instead of receiving a fresh budget. Only `restart`
resets `attempts`. Manual gate rejects are unlimited human decisions;
`gate_attempts` is an informational per-gate tally only.

### The escalation decision point

`nodes/escalation.py:make_escalation_node` interrupts with the escalation
context (`{gate, previous}` for manual gate escalations; `{node, reason,
error, error_class}` for automatic ones; a late agent report acted on at a gate
keeps `{gate, previous}` but adds the reporting stage as `node` — reasons `verify_failed`,
`review_findings`, `test_failed`, `merge_conflict`, `stage_error`, `agent_report`, `stopped`)
and accepts:

- **`continue`** (the dashboard's **Retry** button) — retry the triggering
  node/gate while preserving `attempts`, so the retry runs as the next attempt
  and a count already beyond the cap re-escalates on its next failure; the
  escalation's `error` (when it carries one — a hard failure, an agent's
  MCP error report, or a stop) is injected into `state.feedback` FIRST, then
  any user `feedback`, so the retried node sees why it is retried (both ride
  the `gate_note` channel for the reviewers too). The retry is UNIFORM: the
  WHOLE node re-runs (there are no per-failure resume paths — the agents own
  the git ops, and a failed git step IS the agent's failure). Which SESSION
  the retry runs in follows the failure's `error_class` (the work wrapper
  tags it — `_error_class`):
  - **`"opencode"`** (the OpenCode server/session/agent runtime is the broken
    component — `OpenCodeError`/`OpenCodeTimeout`/`AgentSignalTimeout`/
    `AgentReportedError`) retries an **agent** stage in a **NEW session**: the
    stage's session key(s) drop from `state.sessions` and their store tracking
    is tombstoned (`clear_tracked_sessions(keys=...)`), so the retried node
    creates a fresh session with the FULL template — never a CONTINUE
    continuation of the broken one;
  - everything else (`"github"`, `"other"`, a loop cap, a stop) and
    every **shell** stage (verify/deploy — their session is a command host,
    not an agent): the retried node **resumes the triggering node's OLD
    session** — including after a hard failure or a stop, whose session id
    never reached `state.sessions` (the failed node never returned): the
    store-side tracking is the recovery source ([§6](#6-stage-execution)) —
    and it gets the feedback-only `CONTINUE` continuation, never the full
    template.

  A shell-stage escalation (verify/deploy) may also carry a `command`: it
  rides as `state.retry_command` and the retried shell stage runs it (consumed
  on its success).
- **`restart`** — full reset (round, plan, gate, feedback, gate attempts,
  attempts, **sessions** — every stage starts a fresh session with the full
  template, and the **store-side session tracking is wiped too**
  (`clear_tracked_sessions` — it is what a retry adopts the old session
  from, so the trail must go for a genuinely fresh start) — plus
  **`retry_command`**). The **workspace resets IN PLACE**
  (`reset_issue_workspace`): EVERY OpenCode session is force-stopped first
  (`interrupt_all_sessions` — the old agents are about to be orphaned), then
  origin is fetched and the CURRENT branch + worktree are hard-reset to the
  issue's start ref (`issue_start_ref` — the issue's base branch, normalized —
  discarding every change: uncommitted edits AND the old run's commits) and
  the reset branch is force-pushed; the stale test checkout is removed. The
  branch and dev worktree SURVIVE (a restart is a reset, not a re-cut —
  renaming is out of scope, so a rewritten title keeps the old branch name);
  with no branch (never ran) it degrades to the delete-family + clear-branch
  fallback and the restarted run cuts fresh. May carry a rewritten `issue`
  and/or `title`, the `repo`, and the `base_branch`/`target_branch` selections
  (an empty value clears the selection — provisioning re-normalizes it to the detected default) — the NEW selections drive the
  reset's ref resolution.
- **`cancel`** — terminal `cancelled` status; history kept, excluded from
  needs-attention. EVERY OpenCode session the issue owns is force-stopped
  FIRST (`interrupt_all_sessions` — the agents must stop editing before the
  checkout goes), then the worktrees AND the branch family are deleted
  (disposable — the merged PR is the record): the issue's branch plus its
  LEGACY thread-suffixed `issue/<slug>` candidates (`family_branches`), and
  the issue's PR is **CLOSED** (`close_pull` — GitHub has no PR delete;
  cancel is the ONE path that disposes of a PR: a round-cap escalation
  leaves it open; best-effort, the outcome rides the timeline).
- **`done`** — mark the issue done from the escalation: terminal `done`
  status (the pipeline counts it COMPLETE); the worktrees are deleted, the
  branch is RETAINED (the work may be wanted).

### The `base` pipeline

`DEFAULT_PIPELINE_CONFIG` (also the store's read-only `base` config):

| # | id | kind | runs on | routing notes |
| --- | --- | --- | --- | --- |
| 1 | `plan` | plan | dev agent | agent reads the repo, writes the plan |
| 2 | `gate1` | gate | — | reject → the node the human chooses (the only candidate here: `plan`) |
| 3 | `implement` | implement | dev agent | artifact guard: must have committed |
| 4 | `verify` | verify | dev shell (`make test`) | red → `implement` through `max_rounds`; beyond it, escalate |
| 5 | `test` | test | testing agent | integration+regression against the booted system + coverage audit; authors live tests, commits AND pushes them to the issue branch; fail → `implement` through `max_rounds`; beyond it, escalate |
| 6 | `review` | review | dev agents (read-only) | reviews the implement diff — with the test report (stage 5) injected as **evidence**; findings → `implement` through `max_rounds`; beyond it, escalate |
| 7 | `gate2` | gate | — | reject → the node the human chooses (any preceding stage; e.g. `implement`) |
| 8 | `pr` | pr | dev agent | syncs + pushes the branch, creates the PR via `gh`; conflict resolutions return here |
| 9 | `gate3` | gate | — | the **pr gate** (plain gate): approve → merge → deploy; **skip** → merge → `done` (merge the PR, don't deploy); reject → the node the human chooses; escalate |
| 10 | `deploy` | deploy | production shell | ALWAYS optional (skippable from gate3); on approve: runs after the merge |

Compiler-internal nodes alongside: `merge` (present because gate3 directly
follows the `pr` stage), `done`, `escalated`.

## 5. State

**In plain language**: state is the issue's dossier — everything the run
knows, checkpointed after every node, so a crash or a days-long gate pause
loses nothing. This section is the field reference, plus the two note channels
that carry human feedback through the loops.

`state.py` defines `PipelineState` (a `TypedDict`, `total=False`) — kept
stage-oriented so the dashboard can render stage progress without schema
changes: node names map 1:1 to pipeline stages, and every gate interrupt
carries its own payload.

### Field reference

**Issue context**

| Field | Type | Meaning |
| --- | --- | --- |
| `issue` | `str` | the issue text, set at thread start |
| `title` | `str` | human-readable title (falls back to the issue's first line) |
| `repo` | `str \| None` | the issue's repo (workspace-relative), picked on the new-issue page |
| `base_branch` | `str \| None` | where the issue branch is cut from (new-issue page; normalized at provisioning — empty selection → the detected default, main/master — so ALWAYS non-empty downstream) |
| `target_branch` | `str \| None` | what the PR merges into — and what review diffs against (same normalization; the pr stage's old `work.base` fallback is removed) |

**Stage outputs (panel evidence)**

| Field | Type | Meaning |
| --- | --- | --- |
| `plan` | `str` | plan-stage agent output |
| `test_output` | `str` | test-stage report: verdict, checklist, advisory CI gaps, committed tests, teardown confirmation |
| `verify_output` | `str` | latest CI output — a SHORT preview tail (the dashboard's minimized output; the FULL output goes to a store side item, [§9](#9-store-layout)) |
| `verify_command` | `str \| None` | the CI command that ran |
| `verify_exit` | `int \| None` | the CI command's exit code — the test stage shows it as display-only `<ci_evidence>` (its gap-audit reference; its own unit-suite run only proves its committed tests stayed excluded, never to re-judge CI) |
| `implement_summary` | `str \| None` | the implement agent's final message (what changed) |
| `implement_commit_url` | `str \| None` | GitHub URL of the HEAD commit the implement stage pushed (the implement panel's commit link; the pr stage's `pr_url` analogue — None when GitHub is unconfigured or the sha is unavailable) |
| `review_summary` | `str \| None` | reviewers' summary prose |
| `review_findings` | `list[str]` | aggregated findings (empty = clean) |
| `test_findings` | `list[str]` | failed test checks (empty = pass); each item carries its error code / exit code — broken behaviors and coverage gaps alike — they ride `feedback` into implement when a failure bounces |
| `pr_number`, `pr_url`, `pr_description` | `int?`, `str?`, `str?` | PR identity + its body as created on GitHub |
| `deploy_output`, `deploy_command` | `str?` | deploy evidence — `deploy_output` is a short preview tail (the FULL output goes to a store side item, [§9](#9-store-layout)) |
| `stage_history` | `dict[str, list[dict]]` | per-stage superseded outputs — a rerun archives the current output here the moment it starts (`{at, run, output}`, capped CHECKPOINT preview + the `run` pointer; the dashboard lazy-loads the run's FULL output from `pipeline/outputs` `<stage_id>#<run>` on expand, the preview being fallback only) |

**Routing markers (read by the compiler's conditional edges)**

| Field | Type | Meaning |
| --- | --- | --- |
| `gate` | `GateDecision \| None` | the last gate decision |
| `feedback` | `str \| None` | the note/error/findings fed into the next work stage — **consumed and cleared by implement** |
| `gate_note` | `str \| None` | the latest human gate-REJECT note on its own channel (see below) |
| `retry_command` | `str \| None` | command override for the next verify/deploy run (set by an escalation's `continue`); **consumed on the shell stage's success** |
| `verify_status` | `str \| None` | `"pass"` / `"fail"` / `"fail_capped"` |
| `review_status` | `str \| None` | `"clean"` / `"findings"` / `"findings_capped"` |
| `test_status` | `str \| None` | `"pass"` / `"fail"` / `"fail_capped"` |
| `pr_outcome` | `str \| None` | `"created"` (→ gate) / `"resolved"` (→ gate — re-approved before the merge retries) |
| `merge_outcome` | `str \| None` | `"merged"` / `"conflict"` / `"conflict_capped"` (the pr gate's merge node) |
| `conflict` | `str \| None` | divergence context for pr retries (the merge node found a dirty PR / the merge failed — the pr stage re-syncs the branch in its session) |
| `stage_error` | `dict \| None` | `{node, error}` — a work node failed hard |
| `status` | `Literal` | `draft` (submitted but NOT started — no run exists; the thread page's Start button queues it) / `queued` (Start pressed — awaits a dispatcher slot in the FIFO queue; no run exists yet) / `planning` / `running` / `awaiting_gate` / `done` / `escalated` / `cancelled` |

**Bookkeeping**

| Field | Type | Meaning |
| --- | --- | --- |
| `round` | `int` | plan-stage pass counter (informational; manual loops are uncapped) |
| `gate_attempts` | `dict[str, int]` | per-gate reject tally, keyed by stage id |
| `sessions` | `dict[str, str]` | OpenCode session id per stage key (`<stage>` or `<stage>:<reviewer>`) — agent stages AND the shell stages (verify/deploy run their command in a session; [§6](#6-stage-execution)) |
| `attempts` | `dict[str, int]` | per-stage execution count — the automatic-loop cap reads this |
| `branch`, `worktree` | `str \| None` | the issue's branch + worktree on the dev server |
| `test_worktree` | `str \| None` | the issue's worktree on the testing server |

**Escalation & stop**

| Field | Type | Meaning |
| --- | --- | --- |
| `escalation` | `dict \| None` | decision context: `{gate, previous}` (manual), `{node, reason, error, error_class}` (automatic), or `{gate, previous, node, reason: "agent_report", ...}` for a late report acted on at a gate — `node` names the reporting stage, and `error_class` (opencode/github/other) drives the continue session policy |
| `escalation_choice` | `str \| None` | the resume decision (`continue` / `restart` / `cancel` / `done`) |
| `retry_command` | `str \| None` | command override for the next verify/deploy run (the escalation card's "command for the retry"); consumed on the shell stage's success |
| `stop_request` | `str \| None` | the stage id the dashboard's Stop button targeted |

**History**

| Field | Type | Meaning |
| --- | --- | --- |
| `timeline` | `Annotated[list[TimelineEvent], add]` | append-only run-activity history — the `add` reducer merges node writes; checkpointed, so the dashboard renders the full history (first run included) without replaying SSE streams |

### `GateDecision` and the two note channels

```python
class GateDecision(TypedDict):
    action: Literal["approve", "reject", "escalate", "skip"]
    note: str | None
    skip: NotRequired[str]            # which optional stage was skipped
    reject_target: NotRequired[str]   # a REJECT: the node the human chose
```

(`skip` is offered when the gate's next stage is optional — or a deploy stage,
always optional. A REJECT carries `reject_target` — the stage the human chose
to go to (one of the gate's PRECEDING stages — the gate node validates it
against the candidate list in its interrupt payload; mandatory, like the
note). The old two-action ship-gate values `merge` /
`merge_and_deploy` are gone; stale checkpoints may still hold them — they
render as history and resume as approve aliases.)

A human gate reject travels on **two channels** (regardless of the node the
human chose as the destination — the decision's `reject_target`):

- `feedback` — feeds the chosen stage as its next prompt (whatever the human
  picked — typically implement); implement consumes and clears it.
- `gate_note` — set on any gate reject and read by the **review** stage, so
  the reviewers check the human's concern specifically in the diff (they would
  otherwise never see it: implement clears `feedback` first). It persists
  until the next gate approve/skip (kept on escalate), then clears — so every
  review round of the loop sees it, and it never leaks stale into later stages.

A `skip` decision records the skipped stage id (`skip`) so the dashboard can
render it as "approve and skip \<stage\>" — a skip IS an approval that jumps
past the optional stage and its gate. The merge node's router reads the same
record: at the pr gate a skip merges the PR, then lands past the skipped stage
(the deploy — merge, don't ship).

`TimelineEvent` is `{node, at (ISO-8601 UTC), delta}` — built by
`nodes/events.py:timeline_event`; every executor appends one.

## 6. Stage execution

**In plain language**: every stage — agent or shell — runs inside a tracked
OpenCode session with the same guarantees: a stop always works, a rerun
archives the old output before it starts, a crash never loses a session, and
an agent's result arrives as a structured MCP report rather than a chat
message that might never come. This section documents the wrapper contract,
each stage's executor, the signal bus, and the session / crash-recovery model.

### The `work_node` wrapper contract

Every work-stage executor is wrapped by `nodes/agents.py:work_node(stage_id,
fn, services, kind=...)`, which turns a plain state→updates function into a
`RunnableLambda` with three guarantees:

1. **Stop handling** — if `state.stop_request == stage_id` (the dashboard
   cancels the running run, then starts a follow-up `Command(update=...)` run
   carrying the flag), the node bails **before any work**: it interrupts
   EVERY OpenCode session the issue owns (`interrupt_all_sessions` — a stop
   stops the WORK, not just this stage's agent; the pass also kills each
   session's running shell commands, and the store-side tracking is the
   recovery source for a run cancelled mid-stage) and escalates
   with reason `stopped` — the same decision point as every escalation. A flag
   naming a *different* stage (a stop that raced past its node) is cleared, so
   it never fires on an unrelated later run. A stop that lands MID-WAIT
   (`StageStopped` — the halt marker the dashboard's stop button writes)
   bails through the SAME path (the same interrupt-everything pass).
2. **Archive-on-rerun** — the stage's CURRENT output is pushed into
   `stage_history` and the live fields cleared the moment a rerun starts
   (`_archive_stage_output`, per-kind field mapping `_STAGE_OUTPUT_FIELDS`;
   per-entry cap 4000 chars, newest 6 kept), so the node card minimizes the
   old output immediately instead of until the new run lands. (A gate reject
   ALSO archives the CHOSEN reject target up front, so the collapse is
   committed before the rerun node even starts.)
3. **Hard failure → escalation, never a crash** — any exception from the body
   becomes `stage_error: {node, error}` + `escalation: {node, reason:
   "stage_error"}` + `status: "escalated"`, so "continue" from the escalation
   decision point retries exactly the triggering node. An agent that cannot
   finish reports through the MCP error tool (`report_error` →
   `AgentReportedError`): its message IS the error and rides into the retry feedback; when the report crosses a stage boundary, its stamped caller identity makes that reporting stage the escalation source rather than the node that consumed it.
   On success the wrapper clears any stale `stage_error` /
   `stop_request` and merges the archived updates with the body's result.

### Agent-owned git (uniform retry — no pipeline-only resume paths)

The AGENTS own every git action that moves history: fetch, sync, commit,
push, merge/rebase, conflict resolution — and the pr stage creates the PR
through the GitHub CLI. The pipeline's git role is provisioning and cleanup
only ([§7](#7-git--workspace-lifecycle)): clone, cut the worktree + issue
branch, **publish the branch** (required — a test-before-implement topology
fetches it), the end-of-issue cleanup, and the deploy checkout sync.

A failed git op inside an agent turn is therefore the AGENT's failure: it
retries what it judges retryable and reports what it cannot through the MCP
error tool — the uniform retry re-runs the WHOLE node with the error as
feedback (the agent's committed work survives in the worktree, so nothing is
lost). The old pipeline-only resume machinery (`PipelineGitError`,
`state.git_resume`, the push/create-only retry paths, `_recover_signal`) is
GONE by design: one failure class, one retry path.

### Per-kind executors

All live in `src/plan_approve_build/nodes/`; each `make_*_node(...)` returns a
`work_node`-wrapped executor. Syncing is the AGENTS' job: every work prompt
opens with "fetch origin and rebase the issue branch onto the head of the
base", with guardrails (never force-push to reconcile — `--force-with-lease`
only over the agent's own history; never discard uncommitted work; escalate
when a commit's purpose is unknowable). The pipeline never fetches for an
agent stage.

- **plan** (`plan.py:make_plan_node`) — ensures the dev worktree
  ([§7](#7-git--workspace-lifecycle)), renders the `PLAN` prompt (issue +
  branch + feedback section), runs the agent with the tier-1 `permissions_for
  ("plan", branch)` ruleset (inspect + fetch + rebase only). Output: `plan`,
  `round + 1`, `feedback` cleared.
- **implement** (`implement.py:make_implement_node`) — same worktree/prompt
  pattern (issue, plan, branch, feedback + the sync block). The agent commits
  AND pushes its own work to the issue branch (tier-2 permissions: the issue
  branch only — a failed push is the agent's failure: MCP error report + the
  uniform node retry). Then an **artifact guard**:
  `git rev-list --count <base>..HEAD` must be > 0 — a stalled agent that
  "finishes" with zero changes fails loudly (stage_error escalation) instead
  of burning CI/review rounds on an empty diff. The guard's reference is the
  branch point: `origin/<base_branch>` when the issue picked one, else the
  detected base. Output:
  `implement_summary` (the agent's reported summary), `feedback` cleared. The
  node also records `implement_commit_url` (`git rev-parse HEAD` →
  `https://github.com/<owner>/<repo>/commit/<sha>`, timeline delta key `commit`)
  — display metadata for the panel's commit link: a missing GitHub config or a
  failing rev-parse yields None, never a failed stage.
- **verify** (`verify.py:make_verify_node`) — plain CI, **no agent**: a shell
  command in the worktree, resolved **repo override (Settings → Repo commands)
  → `work.command` → `make test`**, run **in a tracked OpenCode session**
  (`run_stage_shell` — the session-scoped shell route, so the command and its
  live progress show in the web UI; one session per issue, reused across
  rounds) with the shell-timeout resolution. Exit 0 →
  `verify_status: "pass"`; else `feedback` = the CI tail, and when
  `attempts[bounce_target] > max_rounds` → `"fail_capped"` + escalation. The
  FULL output goes to a store side item (`store_full_output`, best-effort);
  state keeps a short 2k preview tail — the dashboard's minimized output (the
  panel toggles to the full, lazy-loaded text).
- **review** (`review.py:make_review_node`) — the review's SUBJECT is
  derived from the TOPOLOGY (the compiler passes `review_kind`; the schema
  guarantees a `plan` or `implement` stage precedes every review): an
  `implement` stage precedes → the implement diff; else a `plan` precedes →
  the plan's output. **Diff review** (`REVIEW`): the diff is NOT pasted into
  the prompt — the prompt tells each reviewer to run `git diff <base>...HEAD`
  themselves in the worktree (the node only resolves the base), so reviewer
  sessions allow shell but deny edits. The diff base is the issue's
  **target** branch (`origin/<target_branch>`, validated — when base ≠ target
  the reviewers see exactly the PR diff, `target...HEAD`); the selection is
  ALWAYS non-empty (normalized at provisioning — no fallback). When a **test** stage also precedes the review (the base flow:
  implement → verify → test → review), the test stage's report is injected
  into the prompt (tagged `<test_report>`) as **evidence** — the reviewers
  judge test quality and blind spots against it, never speculating without
  it. **Plan review** (`PLAN_REVIEW`): the plan stage's OUTPUT is injected
  into the prompt (tagged like every injected block) — no diff to run, so no
  base resolution at all; an empty or missing plan gets a placeholder the
  prompt turns into a finding (the bounce re-runs the plan stage, which
  fills it — capped like every loop). The retry of a resumed session carries
  what is NEW: a diff review's retry says "re-run git diff" (the reviewer
  fetches new code itself) plus the current test evidence; a plan review's
  retry carries the CURRENT plan content (otherwise it would re-review a
  stale copy). Both kinds report through the SAME tool (`pipeline_review_submit`
  — ONE shared template constant), so the review node and the loop mechanics
  are kind-agnostic. **N parallel reviewer sessions**
  (`work.reviewers`, default 1; `run_parallel`; session keys `<stage>:<i>`).
  The prompt includes one combined feedback section built from `gate_note` and
  retry `feedback` (duplicates are collapsed). Each report arrives
  structured (verdict + findings — [§6](#6-stage-execution)); findings are
  aggregated and tagged `[reviewer N]`.
  Clean → next; findings → bounce (capped → escalation, reason
  `review_findings`). Bounce routing is unchanged: the nearest preceding
  implement stage, else the previous stage — so a review after `plan`
  (`plan → review`) bounces its findings back to `plan`.
- **test** (`test.py:make_test_node`) — an agent on the **testing** server in
  its OWN worktree (`ensure_worktree(role="test")`): an **integration and
  regression tester, coverage auditor, and test author** — the unit CI already
  ran in verify, and its command + exit code ride the prompt as display-only
  `<ci_evidence>` (the gap audit's reference — the evidence text prefers the
  store's FULL CI output, capped for the prompt, falling back to the state's
  preview tail). It boots the system from the
  branch (boot command resolved **repo override → `work.command` → the agent's
  own judgement**), picks a free port, runs the repo's **entire inherited live
  suite** (the tests earlier testing stages left behind — never a filtered
  subset), plus a checklist derived from the issue/plan + `git diff
  <base>...HEAD` (the issue's base branch — the start ref, strict vs origin;
  normalized at provisioning) — the prompt mandates exploration ("start from the diff, not
  bound by it"), not a category menu. Failed checks are: broken behavior, a
  red unit suite, and coverage gaps on CHANGED surfaces (a regression CI
  would not catch there); gaps found OUTSIDE the changed areas are advisory
  (`## CI gaps` — they never fail the verdict). It reports through
  `pipeline_test_submit` (verdict `pass`/`fail` + the failed checks as
  structured findings — [§6](#6-stage-execution)): pass → the gate; fail →
  bounce to the implement stage with the failed checks as `feedback`, capped
  → escalation (reason `test_failed`). A check
  that cannot run (system unbootable, surface unobservable) is a FAILURE,
  never a silent pass. Every test worth keeping is COMMITTED and PUSHED by
   the agent itself to the issue branch (test files + minimal wiring —
   product code stays off-limits, prompt-enforced; `.env` reads stay denied
   so tests never embed secrets; tier-2 permissions fence the push to the
   issue branch); new tests stay excluded from the unit suite (the agent
   re-runs it once after committing to prove it; zero commits is valid), so
   the next issue's testing stage inherits the suite.
  The test environment is EPHEMERAL: the agent tears down everything it
  booted and leaves the worktree clean before reporting (the report carries
  the teardown confirmation) — nothing is left running on the testing
  server; the gate reviews the report, not a live system.
- **pr** (`pr.py:make_pr_node`) — TWO branch refs, no collapsing: the **target**
  (the PR base — what the PR merges into) is the issue's `target_branch` —
  ALWAYS non-empty (normalized at provisioning; no fallback); the **cut ref**
  (the rebase source — where the issue branch was cut from) resolves via
  `issue_start_ref` (the issue's `base_branch`, strict vs origin). Round 1: the agent (tier-3
  permissions — tier 2 + the GitHub CLI) does the WHOLE turn in ONE session:
  **sync** (fetch origin, rebase the issue branch onto the head of the base),
  **Phase 1** — `git rebase <cut ref>`, resolving every conflict; **Phase 2** —
  `git merge origin/<target>`, resolving every conflict; the FULL test suite
  when any code changed; then it **pushes** (`--force-with-lease` — its
  rebase/merge rewrote its own history) and **creates the PR through `gh`**
  (the CLI reads the server's GITHUB_TOKEN env — the token never appears in a
  command text; if `gh` is missing the agent decides: report through the MCP
  error tool, or fall back to the REST API with curl). The agent reports the
  body + PR number + URL through `pr_submit`; the NODE records them (a
  missing number falls back to a find-by-branch lookup — `GitHubClient` stays
  in the pipeline for the merge/close ops only). Output: `pr_number`,
  `pr_url`, `pr_description`, `pr_outcome: "created"`. A
  retry of the drafting round RESUMES the session with the short CONTINUE
  continuation carrying the feedback — the full PR template is never
  re-injected (§6's session model applies here too). **An
  OPENCODE-class escalation of this stage still retries in a NEW session**
  (§4's policy). CRASH RECOVERY: a worktree left MID-REBASE / MID-MERGE (the
  run died during the sync turn) gives the agent the built-in
  `FINISH_INTERRUPTED` prompt —
  it finishes the interrupted operation, then pushes + creates/reports the PR. The
  divergence path (the merge node bounced here on a dirty PR / a failed
  merge): the SAME unified agent turn (`REDO_SYNC` — rebase onto the cut ref,
  merge the target, test, push) runs in the SAME session →
  `pr_outcome: "resolved"`. A resolved divergence is NOT auto-merged: the gate
  re-approves it and the merge retries. A failed push is the agent's own
  failure: it reports through the MCP error tool and the uniform retry
  re-runs the node (the committed work survives in the worktree). The
  post-agent turn sanity check fails loudly if the worktree is STILL
  mid-rebase/mid-merge when the report lands — the branch would carry a
  broken state.
- **deploy** (`deploy.py:make_deploy_node`) — shell command on the target
  server (`work.server`: testing/production, default production), run **in a
  tracked OpenCode session** (`run_stage_shell`, like verify), resolved
  **repo override (Settings → Repo commands) → `work.command` → the
  built-in placeholder**; cwd defaults
  the server's repo checkout (NOT synced first — see the §7 trade-offs).
  Non-zero exit → hard failure (escalation); output kept as evidence (short
  preview tail in state, full in the store side item).
- **gate** (`gate.py:make_gate_node`) — the human approval gate. Interrupts
  with a payload carrying the gate's subject, optional next stage, and the
  stages a reject may go to — `{kind: stage_id, after? (the gated stage),
  skip? (the optional next stage — deploy stages always offer it),
  reject_targets? (EVERY stage before the gate — the reject destination
  candidates)}` — and nothing else (the gated stage's output and its
  `state.attempts` count render in its own panel; duplicating either here
  would bloat checkpoints or risk showing the wrong tally). The decision
  arrives as `Command(resume=...)` and is validated: the action must be in
  the allowed set (`approve`/`reject`/`escalate`, plus `skip` when the next
  stage is optional or a deploy stage — deploy is always optional), a reject
  without a note raises ("no 'no' without a note"), and a reject WITHOUT a
  valid destination raises too — the decision's `reject_target` must be one
  of the payload's candidates (the human's choice is mandatory). The old
  two-action ship-gate resume values `merge` / `merge_and_deploy` (a stale
  client resuming a thread paused under the old gate) are accepted as
  **approve aliases** — recorded normalized. Side effects (gate decision —
  carrying the chosen `reject_target` on a reject — feedback/gate_note,
  per-gate tally, the CHOSEN target's output archived at the reject, timeline
  event) happen **after** the interrupt — resume replays the node from the
  top, so the node must be side-effect free before it. On approve/skip the
  `gate_note` clears; on escalate the node records `{gate, previous}` — plus the reporting stage as `node` when a late agent-error marker is present — and sets
  `status: "escalated"`.
- **merge** (`merge.py:make_merge_node`) — compiler-internal PR-merge step
  (exists when a gate directly follows a `pr` stage — the pr gate; approve
  AND skip both route here): checks `mergeable_state` (an already-merged PR
  IS the merged outcome — crash recovery; dirty → conflict path), then merges
  via `GitHubClient.merge_pull` (a `MergeConflictError` between check and
  merge takes the same path). The conflict path is the ONLY bounce: the pr
  stage's round-1 sync already rebased onto the cut ref and merged the
  target, and GitHub's mergeability is the verdict of record — a proactive
  behind-check would bounce PRs GitHub would merge fine (the branch carries a
  merge of the target, so linear history is no longer the contract). The
  conflict path sets `merge_outcome: "conflict"` → the pr stage re-syncs the
  branch in its session (REDO_SYNC — rebase + merge the target, conflicts
  resolved there), then the gate RE-APPROVES before the merge retries; when
  `attempts[pr_stage] > max_rounds` → `"conflict_capped"` + escalation
  (reason `merge_conflict`) — and the conflict context is set on BOTH paths,
  so "continue" retries conflict *resolution*, not PR creation. The merge
  node's OWN hard failures (a GitHub 5xx, not a conflict) escalate with
  `node="merge"` — the escalation router retries the MERGE op itself
  (idempotent: the already-merged check leads), never a whole stage.
- **done / escalated terminals** (`done.py`) — set `status` and append a
  timeline event. `done` deletes the issue's worktrees (`cleanup_worktrees` —
  best-effort + forced; the outcome rides the timeline event) but NEVER the
  branch — merged or not (the merged PR is the record; an unmerged branch may
  still be wanted — the dashboard's PR panel renders it afterwards). The
  terminal `escalated` config stage (the failure exit) keeps the GUARDED
  branch cleanup (`_cleanup_branches_guarded`): its open-PR guard RETAINS an
  open (unmerged) PR's head branch — deleting it on origin would close the PR
  — and deletes the branch otherwise. The `escalated`-kind config stage is
  terminal; the compiler-internal `escalated` **node** is the interrupt-driven
  decision point (`nodes/escalation.py`, see
  [§4](#4-the-compiler--routing)), whose `cancel` branch deletes the worktrees
  AND the branch family (after force-stopping every session) and CLOSES the
  issue's open PR.

### The reporting contract (the MCP signal bus)

**In plain language**: agents talk to the system through a dedicated MCP
server, not through chat — each stage ends by calling its report tool, and the
node waits for THAT tool call instead of the session going idle. The same bus
carries the human's stop/delete intents and late error reports. Ideas for
extending the bus beyond stage reporting (agent questions, multiple plans,
implement-stage CI evidence, issue context) are recorded in
[todo/mcp-feature-additions.md](todo/mcp-feature-additions.md).

Agent stages do NOT report through chat messages — the **pipeline MCP server**
(`mcp_server.py`, run with the stack as the `pipeline_mcp` container) is their
primary channel to the system. Each stage's template ends with the tool
contract; the agent's job is done when the TOOL answers, not when the session
goes idle:

- **The tools** (bare names; the OpenCode server is registered as `pipeline`,
  so agents see `pipeline_plan_submit` etc.): `plan_submit(plan)`,
  `implement_submit(summary)`, `review_submit(verdict: clean|findings,
  findings: list[str]|None, report)`, `test_submit(verdict: pass|fail,
  findings, report)`, `pr_submit(body)`, and `report_error(message,
  kind="fatal")` — allowed for every stage. The unified payload key is
  `output` (the primary text); `verdict`/`findings` are the review/test
  extras. The contract constants live in `mcp_signals.py` (shared by the
  server and the prompt templates). A stage reports ONCE per round: its
  FIRST submit is recorded and any later one is refused (`NOT RECORDED`,
  pointing at `report_error` as the escape hatch) — the guard is a
  `submitted_at` stamp the server writes onto the registry entry, reset by
  every `run_stage_agent` re-registration.
- **The store IS the bus — Redis is the wake-up** — neither side calls the
  other. Before the prompt is sent, `run_stage_agent` registers the session in
  the registry (`pipeline/mcp/registry`, keyed by session id → `{thread_id,
  stage_id, stage_key, kind, role, run_id, ...}`); the MCP server resolves the
  caller from the request `_meta` (`ai.opencode/sessionID` — OpenCode sends it
  on every tool call), checks the registry (unregistered sessions and the wrong
  tool for a stage are rejected), and writes the report as a signal item
  (`pipeline/mcp/signals/<thread_id>` → `<stage_key>`). The node waits on that
  item **event-driven**: after the store write the server publishes a thin poke
  on the thread's Redis channel (`pipeline:events:<thread_id>`), the waiting
  node listens instead of sleeping, and re-reads the store on every poke
  (milliseconds). Pub/sub has no persistence, so a lost poke only costs
  latency: the wait re-reads the store on a fallback cadence (every 2nd 1s
  window — the no-Redis degradation floor equals the old 2s poll), and the
  deadline is checked every window (a timeout fires within one chunk). No
  `REDIS_URL` → pure store polling (the old behavior). An agent-reported error
  becomes `AgentReportedError` → the `stage_error` escalation (the agent's
  message rides into the retry feedback; the kind tags
  `escalation["error_kind"]`; the registered stage identity — when present — is the escalation source).
- **The last message is never the output.** An agent that delegates to a
  background agent and goes idle WITHOUT reporting is not done: the node
  waits to its timeout (`AgentSignalTimeout` — the message points at
  `opencode mcp list`, the usual cause). The timeout is the only safety net;
  there is no nudge and no fail-fast.
- **Human events ride the same bus — the HALT marker.** The dashboard's Stop
  and Delete buttons write a thread-level marker (`pipeline/events/<thread_id>`
  → `halt` → `{status: "stopped"|"deleted", at}`); the wait loops read it on
  every store-check iteration, BEFORE the signal read (the user's intent
  outranks a concurrent completion). **Stop** → `StageStopped` → the same
  "stopped" escalation the `work_node` entry check produces (sessions
  interrupted; the human gets the decision point) — a node blocked mid-wait
  bails at once instead of spinning to its stage timeout (the follow-up run's
  `stop_request` entry bail remains the authoritative path; both converge, and
  the entry bail pokes the channel so a concurrently-blocked node wakes too).
  **Delete** → `ThreadDeleted` — the ONE failure that re-raises past
  `work_node`'s escalation wrapper: the thread and its checkpoint are gone, so
  the run simply ends (an escalation would have no audience). The halt is
  cleared by the fresh-send clear (a stale stop can never re-fire on a later
  run; "continue" after a stop IS the human's answer) and SURVIVES crash
  recovery (a stop that landed during the outage still applies). Shell stages
  (verify/deploy) block on ONE POST — no poll loop to check — so their halt
  check is a daemon watchdog inside `run_stage_shell`: it polls the marker
  (~0.5s), kills the session's running shells on a halt, and the stage
  re-raises after the command unwinds (the command's result never masks the
  halt). Its fresh start consumes a stale marker with the same lifecycle;
  recovery keeps it.
- **The escape hatch's second position — the AGENT-ERROR marker.** A stage
  that ALREADY reported (the one-shot guard is stamped; its signal was
  consumed by the wait that finished) cannot escalate through the signal
  alone: no wait reads that key anymore, and the thread sits inert at a gate.
  So `report_error` landing on a STAMPED session writes the thread-level
  marker (`pipeline/events/<thread_id>` → `agent_error` → `{message, kind,
  session_id, stage_id, stage_key, at}`) next to the dead-lettered signal —
  NOT best-effort (a lost marker silently re-creates the bug; the write
  failure answers the retryable error, and the retry is safe because
  `report_error` never stamps the guard). An UNSTAMPED report keeps the
  signal-only path: the stage's own wait reads it directly. The consumers,
  exactly once per report: the queue worker's escalation pass (a
  housekeeping tick resumes a gate-paused thread with the gate's `escalate`
  decision — the worker is the only actor that can move an inert thread
  without teaching the MCP server run-control); the gate's escalate branch
  (merges the message and caller identity into the escalation context, records the reporting stage as `node`, and tags it
  ``reason: "agent_report"`` — the dashboard's decision card switches its
  reason line on the tag and renders the message, so the card carries WHY
  the pipeline stopped — and consumes the marker); the stage
  wait loops (the marker is thread-level, so EVERY wait ACTIVE when the
  report lands bails on a late report from an earlier stage's agent whose
  signal is keyed to the old stage key; the marker's stage identity remains the escalation source — the same precedence rationale as
  the halt check). The fresh-send clear consumes it like the halt marker:
  a "continue" past the escalation IS the human's answer, so a stale
  request never re-bails the retried stage. KNOWN COVERAGE LIMIT — the
  clear cannot tell its intended case apart: it ALSO consumes a marker
  that landed BEFORE the next stage's fresh send, so a late report from an
  agent stage in a gate-less chain (implement→verify→test→review) is
  honored only when it lands while a LATER agent stage's own wait is
  active (after that stage's fresh send) or while the thread is paused at
  a gate/decision point (the worker pass) — a report landing between
  stages, or during a shell stage (verify/deploy have no signal wait), is
  consumed by the next stage's clear and reaches no wait (crash recovery
  skips the clear when it recovers in-flight work — a marker surviving an
  outage still reaches that wait). An entry check (check + consume beside
  the stop/kill bails) would close the gap but was REJECTED on precedence:
  it lets a pending marker override a human gate APPROVE that raced the
  worker's tick, inverting the clear's contract that a human continue IS
  the answer — and the gate-pause scenario the hatch exists for is
  unaffected (a paused thread has no fresh send racing it).
- **The machine-read parts are structured, never parsed from prose.** The
  node-side normalizers (`_review_verdict` / `_test_verdict`) keep the old
  contract's safe sides: an unusable verdict counts as findings/fail (the
  loop bounces rather than shipping), and a findings verdict with no items
  falls back to a report snippet. The prompt templates' report prose around
  the tool call is free-form markdown.

### The session model (`run_stage_agent`)

`agents.py:run_stage_agent` is how every agent stage talks to OpenCode:

- **Round 1 creates a fresh session** (keyed by `session_key or stage_id`;
  review uses `<stage>:<reviewer>` per parallel reviewer) with title,
  directory, model, permissions, and metadata `{pipeline_stage, session_key,
  thread_id, kind}` (the stage's identity on the OpenCode side — UI links and
  the bus's context carrier).
- **Retries resume the SAME session with a `CONTINUE` continuation** — the
  agent remembers what it already did, so it is NOT re-briefed: the retry
  prompt carries only what is new (the reason + the feedback / human gate
  note / previous failed checks). A **(re)created session always gets the
  FULL template** — a fresh run, or a model change that recreated it, would
  otherwise be contextless. `run_stage_agent` owns that choice via its
  `retry_prompt` argument (README: "retries resume the old session").
- **Retries ALWAYS use the old session** — including an escalation `continue`
  after a hard failure or a stop: a node that fails hard never RETURNS, so
  its session id never reaches `state.sessions`; the retry (a new run, or a
  bare re-invocation) **adopts** the store-tracked session instead — with the
  feedback-only continuation, never the full template. A tracked session gone
  server-side (404) falls back to fresh creation, and an adopted session is
  interrupted best-effort first (a dead run's agent generation may still be
  in flight — the orphan the Stop path handles).
- **An escalation `restart` wipes `state.sessions` AND the store-side
  tracking** (`clear_tracked_sessions`) — the restarted pipeline is a FRESH
  start, not a retry: every stage creates a new session and gets the full
  template (the old run's sessions are orphaned, never resumed — the tracking
  wipe is what keeps the adoption above from resurrecting them); the
  worktrees and branch go with them
  ([§7](#7-git--workspace-lifecycle)).
- **Model change recreates the session**: OpenCode pins a session's model at
  creation and ignores patches, so before resuming, `_session_model_matches`
  compares the resolved model against the session's pinned model — a mismatch
  (or a 404) deletes and recreates the session on the new model. An unset
  model (server default) always matches; transient API errors count as a
  match (never churn on a flaky server).
- **Model resolution**: explicit `work.model` (the `"auto"` sentinel resolves
  via the Settings priority list — `opencode/auto_model.py`: an in-use probe
  on the stage's server, then a short-prompt availability probe on the idle
  candidates; the even-split fallback sets `model_warning`) → the server's
  own default. Resolution happens **on every agent-node execution, before the
  session lookup / creation / resume and before `send_prompt`**: a stable load
  resolves the same model again (plain resume, no churn), a shifted load
  recreates the session on the new model, and parallel reviewers resolve
  independently. The active check is cheap; the availability probe is
  expensive and runs only against models the active check just showed idle
  (never in the dashboard's warning re-check loop).
- **Store-side tracking**: `_track_session` writes the session id to
  `pipeline/sessions/<thread_id>` → `<stage_key>` **before** the wait —
  graph state only commits when a node RETURNS, so a run cancelled mid-stage
  would otherwise lose the id and the Stop button could not interrupt the
  orphan (the agent would keep editing files). Agent executions also put the
  resolved `model` + `at` on the same best-effort item, so the dashboard's
  "model in use" metadata is live during the run instead of waiting for the
  node to commit `stage_models`. It is also what makes "retries always use
  the old session" true after a hard failure (above), and
  `clear_tracked_sessions` wipes it on `restart`.
- **Crash recovery (the `run_id` intent marker)**: a run whose worker dies
  (Aegra's `LeaseReaper` re-enqueues it — the `run_id` is stable across the
  re-queue and new for a new run) resumes at the last checkpoint and the node
  runs again — but its session id never reached `state.sessions` and its
  prompt may still be generating (or have finished during the outage). The
  tracking item doubles as the intent marker: with `run_id` + the prompt's
  message id it is written BEFORE `send_prompt` (which is idempotent on that
  id), and a re-run that finds the marker under the CURRENT `run_id` recovers
  instead of restarting: it verifies the prompt landed (`get_message` — a 404
  falls through to a fresh send), waits the in-flight agent out, and picks up
  its SIGNAL (the report may have landed while this run was dead — the
  recovery path NEVER clears the signal; only the fresh-send path does, so a
  stale report from an earlier run can never be picked up as this run's
  result). Recovery takes precedence over adoption; a marker under
  ANOTHER run is stale AS AN INTENT (no recovery — the new run sends its own
  prompt), but its SESSION is adopted: retries always use the old session
  (above). A completed run consumes its marker (so a later round of the same
  run never recovers the finished one). A recovered/adopted session is a dead
  end when the server deleted it (a 404 recreates instead of sending into a
  void).
- The run is `send_prompt` → **wait for the agent's SIGNAL** (the MCP report
  above — polled from the store; the wait cap: the configured `agent_timeout`
  (`pipeline/meta`), else the 7200s / 2h default). The session going idle
  ends nothing: the report is the only completion signal, and the timeout is
  the only safety net. A SEPARATE global cap — Aegra's `BG_JOB_TIMEOUT_SECS`
  (deployment-level, not user-facing) — kills the whole RUN when it fires;
  the queue worker's watchdog escalates the killed thread to a decision point.

### The shell-stage session (`run_stage_shell`)

The non-agentic stages (verify/deploy) run their command through a real
OpenCode session too, so the user can watch the command and its progress in
the web UI like any agent stage:

- **One session per shell stage per issue** (`state.sessions[stage_id]`),
  **reused across rounds** — every CI/deploy round accumulates in the same
  session (the agent stages' resume model, without prompts: nothing is ever
  sent to a model; the exit code and full output come straight from the
  shell). Retries adopt the store-tracked session like the agent stages do
  (a dead run's command may still be executing in it — the adoption kills
  its running shells best-effort first). The session is recreated when the
  resolved `cwd` no longer matches the session's working directory
  (`_session_directory_matches`) — the session-scoped shell route runs the
  command THERE (the route takes no cwd of its own).
- **Store-side tracking before the command runs** (same `_track_session`):
  the dashboard's session link is live while the command is in flight, and a
  cancelled run's session stays findable. Stop then really stops it: OpenCode's
  `interrupt_session` stops agent runs but does NOT kill a running session
  shell (verified against v2.5.0), so the interrupt pass also kills the
  session's running shell commands (`kill_running_session_shells` —
  `DELETE /api/shell/{id}`, which does kill them); the node's own timeout
  kills the shell the same way.
- **Crash recovery — the command never runs twice**: the same `run_id` intent
  marker (`run_id` + the client-chosen shell message id, written BEFORE the
  blocking POST) makes a re-run of a run that died mid-command recover the
  command's result through `run_session_shell_command`'s GET-first path: the
  message exists → a RUNNING command is polled to completion, a finished one
  is read back (exit + full output — it may have completed during the
  outage); 404 (the POST never landed) → a fresh POST under the same id.
  That is what makes a **self-deploy survivable**: `docker compose up -d
  --build` on the target recreates the orchestrator's own container mid-run,
  and the re-enqueued run picks the finished deploy up (exit 0) instead of
  starting it again — the thread reaches its terminal state with the deploy
  output as evidence.

## 7. Git & workspace lifecycle

**In plain language**: every issue gets a disposable branch and worktree on
each server it needs; the AGENTS own the git that moves history, and the
pipeline owns provisioning and cleanup only. This section covers repo
resolution, the branch naming and self-heal rules, the worktree lifecycle at
every exit, the per-session permission tiers, and the security posture —
including the recorded idea of letting agents own the remaining GitHub network
ops ([todo/agents-handle-github-network.md](todo/agents-handle-github-network.md)).

Servers carry a **workspace** (a folder of repos); which repo an issue works
on is an issue property (`state.repo`, picked on the new-issue page), resolved
as `workspace + repo`.

### Repo resolution (`repo_dir` / `repo_name`)

- A repo value containing a slash is a legacy relative path — joined to the
  workspace as-is.
- A bare repo name (what the picker stores) resolves in order:
  `workspace/<name>` (flat — where auto-clones land), then
  `workspace/repo/<name>` (the hand-cloned layout); the first that is a git
  repo wins. If neither exists, the flat path is returned as the **clone
  target**. A missing repo/workspace raises an actionable error — a run never
  works in a wrong directory.
- `repo_name` = the basename of the picked path — the GitHub identity the
  merge/PR calls target.

### Checkout (`ensure_checkout`)

The first stage that needs a repo clones it if it isn't there:
`git clone https://github.com/<owner>/<name>.git` — a PLAIN url: the
OpenCode server's git credential helper authenticates (it reads the
server's `GITHUB_TOKEN` env), so no token appears in the command text and
none persists in `.git/config`. An existing non-git folder is an error
("pick a repo, not a plain folder"); no GitHub config + no checkout is an
error.

### Agent-owned git ops

The AGENTS own every network git op that moves history (fetch/sync/push/
merge/PR): they authenticate through the servers' credential helper — no
token in a command text, URL, or config. The pipeline's remaining git
network ops are provisioning and cleanup only: the branch PUBLISH
(`ensure_worktree`), the restart reset (`reset_issue_workspace`), the
cleanup sweeps (`cleanup_branches`), and the deploy checkout sync
(`sync_deploy_checkout`) — all plain `origin`, no retry schedule: a failure
escalates like any other node failure, and the uniform retry re-runs the
whole node ([§6](#agent-owned-git-uniform-retry--no-pipeline-only-resume-paths)).

### Deploy checkout sync (`sync_deploy_checkout`)

The deploy runs its command on the target server's checkout — which may
trail the just-merged PR. Before the command, the deploy node syncs it:

- A directory that is NOT a git repo (an explicit `work.cwd` pointing
  elsewhere) is skipped — the deploy command handles its own checkout.
- `_fetch_origin` (plain `git fetch origin` — the credential helper
  authenticates), then the target branch — the issue's `target_branch`
  selection, ALWAYS non-empty (normalized at provisioning; an issue that
  never ran an agent stage fails loudly instead of guessing).
- The branch lands on the checkout (`_ensure_checkout_branch` verifies /
  repairs), then `git merge --ff-only origin/<branch>`: a **diverged or dirty
  checkout fails loudly** (stage escalation — resolving it is a human
  decision; never a silent merge or reset). A target branch that is not on
  origin deploys the checkout as-is (the fetch happened; there is simply
  nothing to pull). The deploy stage is a SHELL stage (no agent to sync its
  own checkout), so this stays pipeline-owned.

### Worktrees (`ensure_worktree`)

Idempotent; returns state updates (`branch` + `worktree` / `test_worktree`).

Worktrees/branches exist ONLY inside work nodes — so a **draft** issue
(`status: "draft"`: submitted from the dashboard but not started, no run
created) has neither. The thread page's Start button creates the thread's
first run (plain input, restarting from the first stage); the plan stage
then cuts the branch/worktree on its first execution.

- **dev role**: the issue's deterministic branch `issue/<slug>-<number>`
  (`issue_branch_name`): `slug` is the title (or the issue's first line),
  slugified, lowercased, ≤ 60 chars; `number` is the ISSUE NUMBER — the
  thread's numeric id ("1", "2", …, allocated by the dashboard's thread-id
  counter), unique per issue, so the name never collides (legacy UUID threads
  use the first 8 hex chars of the thread id instead). The worktree DIRECTORY
  is named the same with the slash flattened (`issue-<slug>-<number>`,
  `worktree_dir_name`) — the slash stays only in the git branch, never in
  paths. The LEGACY `issue/<slug>` candidates (`issue_branch_candidates`)
  survive ONLY for the cancel sweep (`family_branches`) — new issues never
  create them; under the canonical naming the suffixed candidate may COINCIDE
  with the branch itself, and the sweep's `!= state.branch` guard keeps it
  honest. **Self-heal** (`_issue_branch`): the deterministic name means
  there is no collision machinery — when the name already exists locally it is
  an earlier attempt of THIS issue whose state never committed (the node
  failed before returning) or a cleanup leftover: if a worktree HOLDS it, the
  branch + worktree are REUSED (the resume model — git also refuses a
  force-update of a checked-out branch); if NOTHING holds it, it is a leftover
  ref — RESET to the start ref (`git branch -f <branch> <start>`) and
  force-re-published clean, so the run converges on the single branch at the
  base instead of crashing. A reset git refuses fails loudly with the
  `git worktree list` output. The branch is cut from the start ref
  (`issue_start_ref`) — the LOCAL remote-tracking ref (provisioning does NOT
  fetch; a stale cut converges when the agents rebase onto the head of the
  base). **Start ref** (`issue_start_ref` — shared by the restart reset,
  the implement artifact guard, the test diff base, and the stage prompts):
  the issue's `base_branch` — ALWAYS non-empty (normalized at provisioning:
  an empty selection becomes the detected default, main/master — the ONE
  auto-pick point, `normalize_branch_selections`), STRICT vs origin:
  `origin/<base_branch>` must exist (a typo fails loudly, never a silent
  fallback). No resolution chain — nothing to fall back to. The fresh branch is
  **PUBLISHED immediately** (`git push origin <branch>:refs/heads/<branch>` —
  REQUIRED, not best-effort: a test-before-implement topology fetches it, so
  a publish failure fails the node loudly and the uniform retry re-runs it).
- **Checkout postcondition** (`_ensure_checkout_branch`): after materializing
  or reusing a worktree, it must actually be checked out ON the branch —
  OpenCode's worktree API can land a DETACHED HEAD when the branch can't be
  applied (e.g. already checked out in another worktree), and the agent would
  commit into the detachment. Verify (`git branch --show-current`), repair
  (`git checkout <branch>`), re-verify; unrepairable → loud escalation with
  `git worktree list` (shows who holds the branch). The check runs at
  provisioning (every dev worktree); mid-run detachments are the agents'
  business (their prompts own the checkout state).
- **test role**: the worktree is provisioned on the LOCAL default branch
  (provisioning is local-only — no fetch, and the issue branch may not exist
  locally yet); the TEST AGENT's first action fetches origin and checks the
  issue branch out (`git checkout -B <branch> origin/<branch>` — the worktree
  is disposable, so a hard reset to origin is always safe). It gets its
  **own** worktree on the testing server — two issues on the same repo never
  share a checkout.
- Worktree materialization: via the OpenCode **worktree API** when the
  checkout has a project registration (reusing an existing worktree for the
  branch when there is one); fresh clones have no registration (there is no
  register API), so they fall back to plain `git worktree add` under
  `<workspace>/.worktrees/<repo>--<branch-slug>` (`_shell_worktree`) —
  sessions don't need registration, only the worktree API does.
- **Cleanup at the terminals** (`cleanup_worktrees` + `cleanup_branches`):
  the checkouts are disposable — **the merged PR is the record**. Both
  checkouts (dev + test) are removed when an issue reaches a true terminal
  state (`done`, the escalation `cancel`, a terminal `escalated` stage):
  forced via the worktree API (`DELETE /api/worktree`, `force`) when the repo
  has a project registration, else `git worktree remove --force` through the
  shell. **Branch handling differs by exit**: `done` NEVER deletes the branch
  (merged or not — the merged PR is the record, an unmerged branch may still
  be wanted; the dashboard's PR panel renders it afterwards). The terminal
  `escalated` config stage keeps the GUARDED cleanup
  (`_cleanup_branches_guarded`): its open-PR guard RETAINS an open (unmerged)
  PR's head branch (deleting it on origin would close the PR) and deletes the
  branch otherwise. The escalation `cancel` deletes the branch FAMILY — the
  issue's branch plus the LEGACY thread-suffixed `issue/<slug>` candidates
  (`family_branches`; the suffixed variant is deleted only by the owning
  thread's cleanup, and the canonical primary goes only as `state.branch`,
  since it may belong to another issue with the same title) — AFTER
  force-stopping EVERY issue session (`interrupt_all_sessions`: the agents
  must stop editing before the checkout goes) — and CLOSES the issue's open
  PR (`close_pull`: GitHub has no PR delete; cancel is the ONE path that
  disposes of a PR — a round-cap escalation leaves it open). The deletes
  themselves are the
  same best-effort contract: the local branch on the dev server (plus its
  origin branch via `git push --delete` when the remote still lists it — never
  pushed / already auto-deleted counts as gone) and on the testing server
  (local only). `state.branch` stays (the dashboard's PR panel renders it
  after done). Best-effort — a failure rides the timeline event (`worktrees` /
  `branches` keys) and never breaks the terminal transition; the state fields
  of removed worktrees clear (a later re-run recreates instead of syncing to a
  dead directory), and an already-gone worktree/branch counts as removed
  (idempotent re-runs). Removal is FORCED: uncommitted edits are lost by
  design. The `escalated` PAUSE splits the two decisions: **continue** keeps
  the worktrees and branch (the retry needs the checkout), **restart** resets
  the workspace IN PLACE (`reset_issue_workspace` — keep the branch + dev
  worktree, fetch origin, hard-reset to the start ref, force-push; remove the
  test worktree + local branch), so the restarted pipeline re-runs from the
  first stage on a clean, not-behind checkout (only when there was NEVER a
  branch — e.g. the first stage failed before any cut — does it fall back to
  the delete-family + clear-`state.branch` path and the restarted run cuts a
  fresh branch). The exits that bypass the graph — issue / thread deletion and
  config-deletion cancellation — delete them through the dashboard's
  `/api/worktrees/cleanup` route (a TS mirror of the helpers; its cancel path
  force-stops the issue's OpenCode sessions first — `stopSessions` — mirroring
  `interrupt_all_sessions`).

### Per-session permissions (`permissions_for`)

Applied on top of the agent's own rules at session creation — THREE tiers
(the fence is best-effort: patterns match command TEXT; GitHub branch
protection on the target branch is the hard backstop):

| Kind | Rules |
| --- | --- |
| `plan` (tier 1) | catch-all shell deny, then allow: git inspect (`status/diff/log/show/rev-parse/rev-list/branch/remote/worktree list`) + `fetch` + `rebase` only; deny edit, deny `.env` reads, deny questions |
| `review` | deny edit, deny the git write verbs (`push`/`commit`/`merge`/`rebase`), deny `.env` reads, deny questions (shell at the server default — the reviewer runs `git diff` itself) |
| `test` (tier 2) | allow edit (authors live tests — "test files only, never product code" is prompt-enforced) + the local-write git set (`add/commit/checkout/switch/merge/rebase/reset/stash/cherry-pick`) + pushes to the ISSUE BRANCH only; deny `.env` reads, deny questions |
| `implement` (tier 2) | as `test`, but `.env` reads allowed (sandbox worktree) |
| `pr` (tier 3) | tier 2 + `gh` allowed (the PR lifecycle runs through the GitHub CLI — it reads the server's GITHUB_TOKEN env) |
| `verify`, `deploy` | no ruleset — the stages run no agent; their command runs in a session created without permissions (nothing is ever prompted) |

The tier-2/3 push fence is ORDERED: the catch-all `git push *` deny comes
BEFORE the branch-specific allows (`git push origin <branch>`, `-u`,
`--force-with-lease` — last match wins), so every push EXCEPT the issue
branch's stays denied — plain `--force` and main/master pushes included.
Headless pipeline: questions are denied everywhere (nobody can answer them);
only the orchestrator would ever answer permission requests, and the
pipeline's rulesets pre-empt them.

### Security posture & trade-offs

The credential model: **no token ever appears in a command text, URL,
`.git/config`, session env, or prompt** — the OpenCode servers' git
credential helper reads `GITHUB_TOKEN` from the server environment (an ops
step per server), and `gh` reads the same env. The agents own the git
network ops; the pipeline's git is provisioning + cleanup + the deploy sync.
Known trade-offs, in order of weight:

- **Any shell-capable session could read the env var** (or the credential
  helper's file). Accepted under the pipeline's **accidents-not-intent**
  threat model — and the token is a SCOPED, expiring fine-grained PAT
  (Contents + Pull-requests write, limited to the managed repos), so a leak
  is bounded in time and blast radius. Hardening, in order: shorter expiry +
  automatic rotation, per-agent tokens (the permission rules are already
  written per kind — only the URL helper grows a `kind` parameter), or a
  token-injecting git proxy.
- **The permission fence is pattern-based.** An alias, `sh -c`, or a
  full-URL push can dodge the command-text patterns. The hard guarantees
  live on GitHub's side: branch protection on the target branch (no direct
  push, no force-push, PRs + status checks required).
- **Unrestricted shell ≠ containment.** A shell-capable agent (implement,
  review, test, pr) can exfiltrate the working tree with `curl` or web tools
  regardless of git policy. If code exfiltration matters, contain it at the
  network level (egress rules on the servers) — no git-side design fixes
  that.
- **Agents push mid-task.** Pushes happen when the agent decides (after its
  commits) — the fence limits WHERE it can push, not WHEN. Divergence between
  the worktree and `origin/<branch>` (a human force-push, a failed push) is
  reconciled by the agent per its prompt's guardrails (never force-push to
  reconcile; escalate when a commit's purpose is unknowable).
- **The deploy checkout is synced, but only fast-forward.** `deploy` fetches
  origin and fast-forwards the target branch before running its command
  ([§7 — deploy checkout sync](#deploy-checkout-sync-sync_deploy_checkout));
  a diverged or dirty checkout escalates instead of being reset — a human
  decides what the deploy server's checkout becomes.

## 8. OpenCode integration layer

**In plain language**: the pipeline talks to the coding agents through a thin
HTTP client over OpenCode's API — sessions, shell, worktrees, permissions —
plus a minimal GitHub client for the release flow. This section documents each
client, the service object injected into every node, the prompt templates, and
the pipeline MCP server service.

### `OpenCodeClient` (`opencode/client.py`)

A thin **synchronous** httpx wrapper over one OpenCode server (verified
against opencode v2.5.0). Auth is HTTP Basic with the server password
(username `opencode`). Most listings arrive in a `{data: ...}` envelope, which
`_unwrap` normalizes away; non-2xx raises `OpenCodeError(status, message)`;
timeouts raise `OpenCodeTimeout`. Routes used:

| Area | Routes |
| --- | --- |
| sessions | `POST /api/session` (create — idempotent via a client-chosen id), `GET`/`DELETE /api/session/{id}`, `GET /api/session/active` (running sessions — the cheap in-use probe), `POST /api/session/{id}/prompt` (async agent run), `POST /api/experimental/session/{id}/wait` (block until idle), `GET /api/session/{id}/message` (history), `GET /api/session/{id}/message/{messageID}` (one message — the shell stages read their command's result back), `POST /api/session/{id}/interrupt`, `PUT /api/session/{id}/environment` |
| model availability | `POST /api/experimental/generate/text` (stateless one-shot — the expensive availability probe; used only at resolution time against models the active check showed idle, never by the dashboard's warning re-check) |
| shell | `POST /api/shell`, `GET /api/shell/{id}` (status), `GET /api/shell/{id}/output?cursor=` (≈64KB pages; `location[directory]=` scopes the lookup), `DELETE /api/shell/{id}` (kills — also a session shell's) |
| session shell | `POST /api/session/{id}/shell` — run one command IN a session (the CI verify / deploy stages): executes in the session's working directory, BLOCKS until the command exits (204), and the run shows in the web UI as a session shell message. `run_session_shell_command` GETs the client-chosen message id FIRST — a crash re-run recovers the command's result (running → poll; finished → read back) instead of running it twice; a 404 POSTs fresh |
| worktrees | `GET`/`POST`/`DELETE /api/worktree` |
| projects | `GET /api/project` (`find_project` matches the canonical directory) |
| permissions | `GET /api/permission/request`, `POST /api/session/{id}/permission/{rid}/reply` |

`run_shell_command` runs a command to completion (poll 0.5s; on timeout the
shell is interrupted and `OpenCodeTimeout` raised) and collects the COMPLETE
output by following cursor pages (`shell_output_full` — UN-CAPPED: every page
until the cursor is exhausted, so the store side item's text is the command's
full output; a pathological runaway log is bounded by the command timeout,
not by a silent cut). `run_session_shell_command` is the session-scoped variant
(POST blocks until the command exits; the result is read back from the
session's shell message — exit code + `shellID` — and the FULL output comes
from the shell resource, location-scoped to the session's working directory;
on timeout the shell is killed via `DELETE /api/shell/{id}`). Note: the
session shell's body takes no cwd — the command runs in the session's
working directory. `get_final_text` returns the latest run's assistant text +
the idle outcome. `parse_model_ref` accepts `"provider/model-id"` (split on
the FIRST slash) or `{providerID, id}`.

### Auto-model resolution and the warning lifecycle

`opencode/auto_model.py` resolves the `"auto"` sentinel from the Settings
priority list. It performs **two different probes**:

- **Active check** — `GET /api/session/active`, then `GET /api/session/{id}`
  per running session to read each session's pinned model. This is a cheap
  OpenCode-server query with no inference, so the thread page's warning
  re-check may poll it (60s while an `all_in_use` warning is visible).
- **Availability check** — `POST /api/experimental/generate/text` with a tiny
  prompt. This is a real model generation (prompt-cache / provider cost), so
  it runs only at resolution time and only against models the active check
  just showed idle. It never runs in the re-check loop.

When every curated model is busy, the resolver places the stage on the
least-loaded model and writes `model_warning`. The thread page re-checks the
active sessions on an interval and dismisses the warning through
`pipeline/model_warnings/<thread_id>` when another curated model becomes idle;
a manual model choice dismisses the same warning immediately (the choice is
written to the issue's pin). Dismissal is display-level and keyed by the
warning's `at`: a later auto warning re-surfaces, and `idle_unavailable` is
not auto-retired because retiring it would require the expensive probe.

### `ServerRegistry` / `ServerInfo` (`opencode/servers.py`)

Three fixed roles — `dev`, `test`, `production` — one store item each in
`pipeline/servers`: `{"url", "password", "workspace"}` (the legacy
`repo_directory` field still reads as the workspace; `base_branch` is gone —
the base is auto-detected per repo). `ServerRegistry.get` raises a `LookupError`
naming the configured roles when one is missing.

### `PipelineServices` (`opencode/services.py`)

The one object the factory injects at compile time; every node gets its
clients through it:

- `registry` — role → `ServerInfo`.
- `github` — `GitHubConfig(owner, token)` or `None` (a stray `repo` key in
  older store entries is ignored — the repo is per call).
- `auto_models` — the ORDERED priority list the system picks from for the
  `"auto"` sentinel (`pipeline/meta` → `models`; first = most priority);
  `agent_timeout` / `shell_timeout` — from `pipeline/meta` (timeout
  resolution, [§6](#6-stage-execution); the legacy `default_timeout` /
  `default_shell_timeout` keys are still read as a fallback).
- `repo_commands` — `pipeline/repo_commands` → per-repo `RepoCommands`
  (verify/test/deploy commands) that **beat** the config's `work.command`
  for that repo (repo-keyed — shared across every config; curated on
  Settings → Repo commands; loaded via the store's `search` API, so a store
  double without `search` yields none). Like the defaults above, **not
  pinned** (pins protect topology/`WorkSettings` only): an edit takes effect
  from the next node run of in-flight issues. Overrides apply per kind, not
  per stage id — a config with two verify stages gets the override on both.
- `store` + `outputs_ns` / `sessions_ns` — pre-scoped namespaces for the
  shell-output side items and session tracking (unset in tests → writes skipped).
- `user_id` + `signals_ns` / `mcp_registry_ns` + `signal_poll_interval` — the
  MCP signal bus ([§6](#6-stage-execution)): the agent stages register their
  sessions and wait on their reports through these (the MCP server writes the
  same items via the store HTTP API); the bus is MANDATORY — `run_stage_agent`
  fails loudly when the wiring is missing (no fallback to reading the last
  message).
- `events_ns` — the pre-scoped halt-marker namespace (`pipeline/events/
  <thread_id>` → `halt`): the dashboard's Stop/Delete writes it, the wait
  loops read it on every store-check iteration (stop → "stopped" escalation;
  delete → the run ends). Unset → halt reads degrade to "no halt" (the stop
  still lands through the `work_node` entry check).
- `redis_url` (env `REDIS_URL` — the API container already carries it for
  Aegra's broker) + `redis` (injected client; tests' `FakeRedis`) +
  `redis_client()` — the event bus's wake-up layer: lazy sync client, `None`
  when unconfigured (pure store polling). `signal_chunk_secs` (1.0) /
  `signal_fallback_chunks` (2) pace the event-driven wait (listen window /
  fallback store-read cadence — the no-Redis degradation floor equals the old
  2s poll); `signal_poll_interval` paces the polling loop itself.
- `client_factory` / `github_factory` — injection seams so **tests** can wire
  mock transports (`tests/mock_opencode.py:mock_services`); production uses
  real HTTP. `client_for(role)` caches clients per role; `github_client()`
  raises when unconfigured — the calling node turns that into an escalation,
  not a crash.
- `from_store(store, user_id)` — classmethod the factory uses; raises on
  malformed entries.

### `GitHubClient` (`opencode/github.py`)

Minimal REST client for the release flow — Bearer-token auth, **repo passed
per call** (each issue picks its own repo). Routes: `POST
/repos/{o}/{r}/pulls` (create the PR — the node does it from the agent's
drafted body), `GET /repos/{o}/{r}/pulls/{n}` (PR state), `PATCH
/repos/{o}/{r}/pulls/{n}` (edit the body — the pr stage's fix round
resubmits it; `state: closed` — the escalation's cancel cleanup, GitHub has
no PR delete), `PUT /repos/{o}/{r}/pulls/{n}/merge` (merge commit/squash/
rebase; 405/409 with a conflict message → `MergeConflictError`), `GET
/repos/{o}/{r}/pulls` (find by head branch). `mergeable_state` polls until
GitHub's async mergeability computation settles (≤ 60s; `"unknown"` past
that).

### Prompts (`nodes/prompts.py`)

Hardcoded templates per stage (`PLAN`, `IMPLEMENT`, `REVIEW`, `PLAN_REVIEW`,
`TEST`, `PR`, `REDO_SYNC`, `FINISH_INTERRUPTED`, `CONTINUE`,
`DEPLOY_PLACEHOLDER`) are part of the engine, not the topology.
`work.prompt` overrides a stage template through
`render(override, default, **variables)`. Variables interpolate when present;
unused variables are ignored. An override with braces that make `str.format`
fail is used verbatim rather than crashing the stage.

The node supplies this variable contract:

- PLAN / IMPLEMENT: `issue`, `branch`, `base_ref`, `target_ref`; IMPLEMENT also
  receives `plan`. Both receive a rendered `feedback_section`.
- REVIEW: `issue`, `plan`, `branch`, `base`, `feedback_section`, and optional
  `test_evidence_section`. PLAN_REVIEW uses `base_ref` / `target_ref` instead of
  `branch` / `base`.
- TEST: `issue`, `plan`, `implement_summary`, `branch`, `base`, optional
  `command_section` and `ci_evidence_section`, plus `feedback_section` and
  `previous_failures_section`.
- PR: `issue`, `plan`, `implement_summary`, `title`, `base_ref`, `target_ref`,
  `branch`, `verify_summary`, `review_summary`, `test_summary`, and
  `feedback_section`. The title falls back to the issue's first non-empty line.
  The pre-sync diffstat is deliberately not injected; the agent refreshes it
  after syncing when it needs one.
- REDO_SYNC / FINISH_INTERRUPTED: fresh branch refs plus `feedback_section`
  when feedback exists. CONTINUE receives only `reason` and the newly injected
  sections.

**The override applies to the first session send only.** A resumed retry gets
the built-in short `CONTINUE` prompt; a recreated session (including a model
change) receives the full rendered template. Keeping the `pipeline_*` reporting
tool in an override is essential — an override that drops it leaves the stage
unable to report and it fails through its timeout escalation.

Injected values are tagged (`<issue>`, `<plan>`, `<feedback>`,
`<previous_failures>`, `<test_report>`, …) so Markdown inside a value cannot
become prompt structure. Feedback, findings, and reports are bounded by
`SECTION_MAX_CHARS` with a visible truncation marker; CI evidence keeps its
existing 20,000-character cap. Empty sections render as empty strings rather
than leaving headings behind.

Every agent template states its reporting tool once ([§6](#6-stage-execution)).
The review diff is not injected: REVIEW runs `git diff` itself. PLAN_REVIEW
receives the current plan, and an implement review may receive the preceding
test report as `<test_report>` evidence. REVIEW and PLAN_REVIEW compose the
same reporting-contract constant. PR recovery prompts are built-in and are not
overridable by `work.prompt`.

### The pipeline MCP server (`mcp_server.py` / `mcp_signals.py`)

The agent→system signaling bus as a service (the contract itself:
[§6](#6-stage-execution)):

- `mcp_signals.py` — the shared vocabulary: the registry/signals/events
  namespaces, the `_meta` session key, the tool→stage-kind map, the payload
  builders (`complete_payload` / `error_payload` / `poke_message`), the
  event-channel naming (`event_channel`), the wait pacing constants
  (`CHUNK_SECS` / `FALLBACK_CHUNKS`), and the status constants
  (complete/error/stopped/deleted). Imported by BOTH the server and the node
  side (the prompt templates quote the tool names), so the two sides can't
  drift.
- `mcp_server.py` — an official-MCP-SDK (v2) server on Starlette's
  streamable-HTTP app: one tool per stage kind (`plan_submit`,
  `implement_submit`, `review_submit`, `test_submit`, `pr_submit`) plus
  `report_error` (any stage). A pure-ASGI `BearerAuthMiddleware` gates
  everything but `/health` (`MCP_AUTH_TOKEN` — the same secret the OpenCode
  servers present). Each tool call resolves the caller's session from the
  request `_meta`, looks it up in the registry, validates the tool against
  the stage's kind, and writes the signal item — every failure answer is an
  actionable string the agent sees (retry the call / tell the user), never a
  crash. Interpolated store exception text is bounded. The server instructions
  and tool descriptions state the reporting contract once per surface; a late
  `report_error` carries its calling stage's identity into the thread's escalation rather than claiming an already-finished
  stage failed. `StoreClient` talks to the Aegra store HTTP API (the same routes the
  queue worker uses). `SignalPublisher` (`redis.asyncio`, env `REDIS_URL`)
  pokes the thread's event channel after EVERY successful store write —
  best effort: a lost poke only costs the node its fallback-cadence
  latency, so a publish failure is logged, never raised (and no
  `REDIS_URL` → the stack runs store-polling only). Runs with the stack
  (`pipeline_mcp` in `docker-compose.override.yml`); OpenCode connects to it
  as a remote MCP server named `pipeline` ([setup.md](setup.md) → "The
  `pipeline` MCP server").

## 9. Store layout

**In plain language**: everything the pipeline keeps besides the thread state
itself — configs, pins, server settings, queue items, session tracking, full
shell output, and the signal bus's markers — lives in the LangGraph store under
a fixed set of namespaces. This table is the single reference for where
everything lives; the derived indexes here (thread mirror, draft index) are
also where the known performance work is tracked
([todo/performance-improvements.md](todo/performance-improvements.md)).

All namespaces are relative — the Aegra HTTP API auto-scopes them under
`users/<user_id>`; the factory graph prefixes the same root explicitly via
`user_scoped` ([§2](#2-entry-point--config-resolution)). This is the single
reference for where everything lives.

| Namespace | Key | Content |
| --- | --- | --- |
| `pipeline/configs` | `<name>` | a `PipelineConfig` JSON (carries its `name`) |
| `pipeline/meta` | `default` | `{"name": "<config>"}` — the config new runs use |
| `pipeline/meta` | `agent_timeout` | `{"seconds": n}` — default wait cap for agent stages (unset → 7200s = 2h; the legacy `default_timeout` key is still read as a fallback) |
| `pipeline/meta` | `shell_timeout` | `{"seconds": n}` — default command timeout for shell stages (verify/deploy) (unset → 1800s = 30min; the legacy `default_shell_timeout` key is still read as a fallback) |
| `pipeline/meta` | `repos` | `{"names": [...]}` — the repos curated on Settings → issue picker repos (read by the dashboard's new-issue page only; the graph never reads it) |
| `pipeline/repo_commands` | `<repo name>` | `{"verify", "test", "deploy"}` — per-repo command overrides curated on Settings → Repo commands; each beats the config's `work.command` for that repo (keyed by the repo basename — legacy slash paths match; empty/null field = fall back). Repo-keyed, shared across configs; **not pinned** — an edit takes effect from the next node run |
| `pipeline/meta` | `models` | `{"models": [...]}` — the ORDERED auto-model priority list curated on Settings (first = most priority): the system picks from it whenever a stage's `work.model` is the `"auto"` sentinel (`opencode/auto_model.py`); the dashboard's pickers read the same list to offer "auto" + the curated models |
| `pipeline/meta` | `queue_concurrency` | `{"concurrency": n}` — how many issues the queue dispatcher runs at once (Settings → Queue; missing/malformed → 1; the graph never reads it) |
| `pipeline/meta` | `queue_paused` | `{"paused": true}` — the dispatcher's pause flag (the Issues page queue section's "Stop queue" / "Start queue" AND the thread page's decision-registered banner toggle — changing a registered decision requires the stopped queue, issue #46; missing/malformed → not paused; while paused the worker dispatches nothing; the graph never reads it) |
| `pipeline/meta` | `thread_seq` | `{"next": n}` — the numeric thread-id counter: new threads get ids `"1"`, `"2"`, … allocated from this value (incremented past any number whose thread already exists), persisted at allocation time by the dashboard's `/api/thread-id` route and by `cli.py start`; missing/malformed → 1. It lives in the same Postgres-backed store as the threads, so numbering survives restarts and redeploys; **old threads keep their UUIDs — no migration, numbering starts at 1** |
| `pipeline/queue` | `<thread_id>` | `{"enqueued_at": <ISO-8601>}` (+ optional `"order": <int>` — the manual/top rank, sorted BEFORE the FIFO block; `"resume": {...}` — a DECISION item: a paused thread's queued decision, dispatched as a resume run; `"attempts"`, `"last_error"` while a dispatch is failing) — the issue queue: one item per queued thread, written by the dashboard's Start (enqueue) and decide() (decision items at the top; PR-gate merge and gate-escalate decisions resume immediately instead), consumed by the queue worker (dispatch/prune); see [Issue queue](#issue-queue) |
| `pipeline/drafts` | `<thread_id>` | `{"draft_since": <ISO-8601>}` — the draft index: one item per draft thread, so the dashboard's "Not in queue" list needs **no full-thread fan-out** (drafts are a bounded set; display fields still come from the thread state). The list ALSO carries the unqueued human-waiting rows (a gate pause / escalation with no queue item — issue #48), derived from the snapshot's active rows, not from this index. Written by draft creation (`/issues/new`) and re-added by Stop (dequeue) / the worker's poison-pill demote; deleted by Start (enqueue) and issue deletion. The worker's reconcile sweep (`_reconcile_drafts` — housekeeping, runs every tick **regardless of pause**) prunes items that disagree with the checkpoint (deleted thread → 404, or `status ≠ draft`); a transient state-read error keeps the item (never deletes on doubt). The thread state stays the source of truth — the index is a derived cache; see [Issue queue](#issue-queue) |
| `pipeline/threads` | `<thread_id>` | `{values: {title, issue (capped), repo, status?, round?}, interrupted, thread_updated_at, mirrored_at}` — the THREAD MIRROR: the derived display index the Issues page's "All issues" list reads, so listing every issue needs **one store search, no thread fan-out** (Aegra serializes state reads at ~45ms each — the full fan-out is what made the cold `/api/issues` take seconds). Writers upsert/patch at create / edit / enqueue / demote / delete (`thread_updated_at: ""` forces the next refresh); the worker's reconcile pass (`_reconcile_thread_mirrors` — housekeeping, every tick **regardless of pause**) converges the rest via the `updated_at` gate + busy-thread rule + capped aged sweep (`MIRROR_SCAN_CAP` reads/tick, `MIRROR_SWEEP_SECS` age). Goes with the thread on issue deletion (dashboard delete paths, zombie sweep) and is pruned as an orphan otherwise. The thread state stays the source of truth — see [Issue queue](#issue-queue) |
| `pipeline/outputs` | `<thread_id>` → `<stage_id>` | a shell stage's FULL command output `{"stage", "command", "exit", "output", "truncated", "chars"}` (best-effort side item — the graph state keeps only the truncated tail; the stored output is UN-CAPPED, `truncated` is False on every new write and remains only on legacy capped items) |
| `pipeline/sessions` | `<thread_id>` → `<stage_key>` | `{"session", "role"}` (+ `"model"`, `"at"` for an agent execution's resolved model; + `"run_id"`, `"message_id"` while the run's work is in flight) — the session id a stage created (agent stages AND the shell stages verify/deploy), recorded the moment it exists so Stop can interrupt a session whose run was cancelled before the id reached the graph state, the issue page can link the stage's session in the OpenCode web UI, and the thread page can show the model currently in use before the node returns. The intent fields double as the crash-recovery marker: written before the prompt/send or the command's POST, consumed when the result is in hand — a re-enqueued run (same `run_id`) recovers its in-flight work instead of starting it twice ([§6](#6-stage-execution)) |
| `pipeline/model_warnings` | `<thread_id>` | `{"dismissed_warning_at", "model?", "reason": "user_choice"\|"recheck_cleared", "dismissed_at"}` — the dashboard's display-only dismissal of the latest degraded-load warning, keyed by the warning's `at` so a later warning re-surfaces; swept when the issue is deleted |
| `pipeline/mcp/registry` | `<session id>` | `{"session", "thread_id", "user_id", "stage_id", "stage_key", "kind", "role", "run_id", "at"}` — the MCP server's authorization table: an agent stage registers its session BEFORE the prompt is sent, and the server rejects tool calls from unregistered sessions (stray agents cannot signal) ([§6](#6-stage-execution)) |
| `pipeline/mcp/signals` | `<thread_id>` → `<stage_key>` | `{"status": "complete"\|"error", "output", ...}` (verdict/findings for review/test; `message`/`kind` for errors) — the agent's MCP report: the MCP server writes it, the node waits on it event-driven (the server pokes the thread's Redis channel after the write; the node re-reads the store on the poke and on a fallback cadence) as the stage's result. Kept after consumption until the next fresh send clears it (crash recovery reads it back) |
| `pipeline/events` | `<thread_id>` → `halt` | `{"status": "stopped"\|"deleted", "at"}` — the thread-level HALT marker: the dashboard's Stop / Delete buttons write it; a waiting node reads it on every store-check iteration (before the signal read — the user's intent outranks a concurrent completion). "stopped" bails into the "stopped" escalation (sessions interrupted); "deleted" ends the run (ThreadDeleted re-raises — the thread and checkpoint are gone). Cleared by the fresh-send clear (a stale stop can never re-fire; "continue" after a stop IS the answer); SURVIVES crash recovery (a stop during the outage still applies). The dashboard also sweeps it (with the signals + registry items) when the issue is deleted |
| `pipeline/events` | `<thread_id>` → `agent_error` | `{message, kind, session_id, stage_id, stage_key, at}` — the thread-level AGENT-ERROR marker (the LATE report's carrier): the MCP server's `report_error` writes it when the calling session's registry entry ALREADY carries `submitted_at` (the stage's signal can no longer reach a wait — it would be dead-lettered). The queue worker's escalation pass consumes it (a gate-paused thread is resumed with `escalate`); the gate's escalate merge reads + consumes it (the message and caller identity ride into the escalation context and the reporting stage becomes `node`, tagged `reason: "agent_report"` — the decision card renders it, carrying WHY the pipeline stopped and where it came from); the stage wait loops bail on it while ACTIVE while preserving the marker's stage identity as the source (thread-level — every wait running when the report lands sees it; a marker landing BEFORE the next stage's fresh-send clear is consumed by that clear and reaches no wait — the gate-less chain's coverage limit, §6). The fresh-send clear consumes it like the halt marker; the worker prunes it on a deleted/terminal thread or one already at the decision point ([§6](#6-stage-execution)) |
| `pipeline/pins` | `<thread_id>` | `{"name", "config"}` — name + snapshot, written by the factory on a thread's first RUN (never on state reads/updates); the new-issue page can pre-pin a thread before its first run |
| `pipeline/servers` | `dev` / `test` / `production` | OpenCode server: `{"url", "password", "workspace"}` (legacy `repo_directory` still reads as the workspace) |
| `pipeline/github` | `config` | `{"owner", "token"}` — the release flow (PR merge, conflict checks); the repo is an issue property, passed per call |

Legacy (version-number era) entries are still read: `pipeline/versions`
(`v{n}` → config JSON), `pipeline/meta.latest` (`{"version": n}`), and pins
with a `version` field (upgraded to the snapshot format on next run). The
dashboard offers a one-shot migration (copy each `v{n}` to a named config,
repoint pins, set `default`).

## 10. Dashboard

**In plain language**: the dashboard is the human surface — a Next.js app that
proxies everything to the orchestration server behind a single-password login,
renders the live timeline over SSE, and hosts the issue, pipeline-config, and
infrastructure pages. This section documents the auth proxy, the SSE client,
the store helpers, and what each page reads and writes.

A Next.js 16 app (TypeScript, Tailwind 4) in `dashboard/`. The browser talks
**only** to the dashboard; it proxies Aegra behind a single-password login.

- **Auth** (`proxy.ts` + `lib/auth.ts`): Next 16 renamed the middleware
  convention to `proxy.ts`. A single shared password (`DASHBOARD_PASSWORD`)
  signs a 7-day HS256 JWT (`pab_session` cookie, HttpOnly); `proxy.ts` gates
  every route except the login surface, redirecting to `/login` without a
  valid token. The cookie's `Secure` flag follows the scheme the request
  arrived with (override: `DASHBOARD_COOKIE_SECURE`) — browsers reject
  `Secure` cookies over plain http, which would silently bounce LAN users.
- **Aegra proxy** (`app/api/aegra/[...path]/route.ts`): all dashboard API
  calls go through here (GET/POST/PUT/PATCH/DELETE), same-origin, streaming
  the response body through untouched — **SSE included**, never buffered.
  `AEGRA_URL` points at the server (`http://localhost:2026` locally;
  `http://plan_approve_build:2026` in compose).
- **SSE client** (`lib/sse.ts`): `streamRun` POSTs
  `/api/aegra/threads/<id>/runs/stream` with `assistant_id: "pipeline"`,
  `stream_mode: ["updates"]`, and — critically — `on_disconnect: "continue"`
  (Aegra defaults to *cancelling* the run on client disconnect, which would
  reset the thread out of `interrupted` and block resume; runs must survive
  tab closes and network drops). On network failure the caller falls back to
  `get_state` polling — gates can pause for days, so disconnects are normal.
  A **non-2xx response** (the run was never created) throws `RunStreamHttpError`
  (status + body) instead — a genuine rejection the caller must surface,
  distinct from mid-stream disconnect noise.
- **Schema mirror** (`lib/pipeline.ts`): a client-side mirror of the Python
  schema (`validatePipelineConfig` + a new-config template) for editor
  validation; the server re-validates at run time, so a bad save fails loudly
  on the next run rather than corrupting runs. `DEFAULT_PIPELINE_CONFIG` is
  no longer hand-mirrored — it is the generated `lib/default-pipeline.json`
  fixture of the Python default (see §3 "The built-in baseline"; regenerate
  with `uv run python -m plan_approve_build.export_default`, drift-guarded by
  `tests/test_default_fixture.py`).
- **Base sync** (`lib/base-sync.ts`): page-load refresh of the stored `base`
  config — topology-only diff against the fixture, merge that keeps the
  user's node settings, one PUT, never touches anything else (see §3).
- **Store helpers** (`lib/store.ts`): search/put/delete over
  `/api/aegra/store/items` (the HTTP API auto user-scopes; search requires
  `namespace_prefix`).
- **Worktree + branch cleanup** (`lib/worktree-cleanup.ts` +
  `app/api/worktrees/cleanup/route.ts`): the graph deletes an issue's
  worktrees AND branch at its own terminal states — but issue/thread deletion,
  config-deletion cancellation, and the issue page's stranded-thread direct
  close bypass the graph, so the dashboard does it there. The helper reads the
  thread state (which names the worktree dirs, the branch, AND the per-stage
  OpenCode session ids) + `pipeline/servers` + the GitHub config, and posts to
  the route, a TS mirror of the Python `cleanup_worktrees` +
  `cleanup_branches`: worktree-API delete when the repo has a project
  registration, else `git worktree remove --force` through the shell API; then
  `git branch -D` (dev + origin, testing-server local only) for the branch.
  `keepBranch` cleans the worktrees only — mirroring the graph's `done`
  branch, which retains it. `stopSessions` (the issue page's CANCEL close)
  force-stops the issue's OpenCode sessions FIRST — the route's `stopSession`
  helper interrupts each session and kills its running shell commands (mirrors
  the Python client's `interrupt_session` + `kill_running_session_shells`; the
  session ids ride the thread state's `sessions` map, and the route tries each
  server until one answers) — the agents must stop editing before the checkout
  goes (mirrors the graph cancel branch's `interrupt_all_sessions`).
  Best-effort (failures toast, never block a deletion); removal is forced —
  uncommitted work is lost by design, the merged PR is the record.
- **Session links + live model metadata** (`lib/session-links.ts`,
  `components/stage-sessions.tsx`): every agent-stage panel carries a deep
  link that opens its OpenCode session in the server's web UI
  (`<origin>/server/<base64url(origin)>/session/<id>` — the server key is
  computed from the origin the link is opened with, matching how the web app
  registers itself) plus a Copy-password button for the UI's sign-in panel.
  Machine-local configured hosts (loopback, Docker's `host.docker.internal`
  alias) are rewritten to the dashboard's own page hostname before the key is
  computed, so links work from any machine the dashboard is reachable from.
  The same `pipeline/sessions` tracking items carry an agent execution's
  resolved `model` + `at`; the thread page merges those live records with the
  completed `stage_models` state (newest `at` wins), so the metadata row
  follows the model currently in use instead of waiting for stage completion.
- **Model-warning lifecycle** (`lib/model-warning.ts`,
  `app/api/servers/active-sessions/route.ts`): while a degraded-load warning
  is visible, the thread page re-checks the warned stage's server every 60s
  through the same-origin Basic-auth proxy (active sessions + each session's
  pinned model — never the model-generation endpoint) and writes a
  store-backed dismissal when another curated model becomes idle. The banner
  also offers a model picker: choosing a model applies it to the issue's agent
  stages and dismisses the warning immediately. Dismissals are keyed by the
  warning's `at`, survive reloads, and are swept with the issue.

Pages and the store namespaces they edit:

| Page | What it does | Store namespaces |
| --- | --- | --- |
| `/issues` | consolidated issue operations page: "needs your attention", the queue sections moved from `/queue` (**In flight** — the issues ACTUALLY doing work (`planning`/`running`) plus the dead "error" runs kept visible; a human-waiting issue — gate pause / escalation — is NEVER here: it holds NO slot and waits for a human, issue #48; **Waiting in queue** in dispatch order — manual `order` first, then FIFO — with per-row **↑/↓ reorder** (writes the items' `order`), per-item **Start now** (a DECISION row shows its "Decision: <action>" receipt in the **Status** column instead of the ambiguous waiting status, and its **Start now** becomes **Resume now** — it resumes the paused thread with the queued decision) / **Remove** and bulk remove, plus **Stop queue / Start queue** and **Start next now**), an exhaustive **Not in queue** section — the draft index (`pipeline/drafts` via `/api/queue`, so listing drafts needs no thread fan-out) PLUS the unqueued human-waiting rows (a gate pause / escalation with NO queue item; its row offers **Open decision** instead of a queue action, and a registered DECISION item puts the row under "Waiting in queue" with its badge — an issue appears in exactly ONE lifecycle section, issue #48; the section renders UNFILTERED), and the lazy-loaded **All issues** section: a filter toolbar (title/status/repo/pipeline) + the exhaustive paginated table, hidden on every load behind a reveal button at the page bottom; when the queue snapshot has a registered decision for a row, that table shows the same "Decision: <action>" badge in its Status column while status filtering still uses the underlying pipeline state. The filters are **SERVER-SIDE** and match across EVERY issue (not just the loaded page). `/api/issues` has TWO modes — `mode=attention` (the page load + poll while the section is hidden: the global attention list, computed from the fresh search payload's paused (`interrupted`) and stranded (`error`) candidates, capped) and `mode=full` (filtered + paginated rows + attention + filter options derived from the whole index, pre-filter) — rows come from the `pipeline/threads` **thread mirror**: ONE store search, zero thread-state fan-out (Aegra serializes state reads at ~45ms each — the fan-out is what made the cold list take seconds; the worker's `_reconcile_thread_mirrors` converges the mirror every tick, and the page upserts/patches its own items at create/edit/enqueue/demote/delete — a thread the mirror has no item for falls back to ONE live state read, the pre-mirror degradation, ~zero on a converged stack). Attention detection stays search-driven and immediate: a paused candidate is an attention item unless the mirror says the issue is terminal OR its DECISION item is already queued (the human action is registered; it waits for a slot, not for attention), a dead (stranded) candidate gets a capped live-state refinement. Replaces the old N+1 pattern | reads threads via the Aegra API; `/api/issues` also reads `pipeline/queue` to exclude already-decided paused threads from attention; `/api/queue` reads `pipeline/queue`, `pipeline/drafts`, `pipeline/pins`, `pipeline/meta` (the Not in queue section renders the snapshot's `drafts` PLUS the unqueued human-waiting `active` rows — issue #48); **writes `pipeline/meta` → `queue_paused`**; queue start/remove mirror the thread page's sequences; on issue delete: writes the thread's HALT marker (`pipeline/events` — a blocked node ends its run instead of git-ing against a deleted worktree), then deletes the issue's worktrees + a thread's pins + checkpoints + its queue item + its draft index item + its thread mirror item + its MCP bus items (signals, halt, registry sweep) |
| `/issues/new` | markdown issue entry; repo picker (fed by the curated selection) + pipeline-config picker + model picker. Submitting creates a **draft** thread with a **numeric id** (`"1"`, `"2"`, …) allocated from the persisted `pipeline/meta` → `thread_seq` counter via `/api/thread-id` (skips occupied numbers, retried on 409) — created WITH `graph_id` in its metadata (Aegra only associates the graph at run creation, so a direct state write on a never-run thread would 400 without it), then the state is written directly (`status: "draft"`), NO run starts, so no stage runs and no branch/worktree is cut until the user starts the thread on its page (a failed submit deletes the orphan thread) | reads `pipeline/meta` → `repos`, `pipeline/configs`; **writes `pipeline/pins`** — pins the chosen config before the first run (a model override pins a snapshot with `work.model` set on the agent stages) |
| `/issues/<id>` | thread detail: issue section, node panels (previous runs collapsed — each entry lazy-loads the run's FULL output from its `pipeline/outputs` store side item on expand and shows it directly, un-truncated, the inline preview being fallback only; every panel whose stage has a tracked session - agent stages AND verify/deploy - carries an OpenCode web-UI session link + Copy-password), gate card (approve / skip / reject-with-note-and-destination — the human picks the node the rejection goes to, mandatory), escalation card (retry / restart / rewrite / mark done / cancel), Stop button, minimized/full shell output toggle (lazy-loaded from the store side item), live SSE timeline; the metadata strip shows the model currently in use (live tracking item first, completed `stage_models` second, pin fallback last) and the degraded-load banner offers an Apply & dismiss model picker plus a 60s active-session re-check. A **draft** issue shows a "Not started" banner with the **Start** button — Start **enqueues** the issue (status → `queued` + a `pipeline/queue` item; no run yet — the queue worker starts it, see [Issue queue](#issue-queue)); a **queued** issue shows its queue position ("In queue — position N of M") plus a **Start now** override that starts the run immediately, bypassing the queue; a **paused** issue (gate/escalation) whose decision was made shows a neutral "Decision registered: <action> — queued at position N of M" receipt carrying the **Stop queue / Start queue** toggle (the decision re-queued the thread at the top; the gate/escalation warning treatment is dropped because no human action is pending; CHANGING the registered decision requires the queue to be stopped first — issue #46: `decide()` refuses the overwrite while the queue runs because a dispatcher tick can consume the item on any tick and bury the change silently, the banner's toggle stops the queue right where the decision lives, and a rare in-flight tick that consumes the OLD decision between the pause and the change is SURFACED by a best-effort post-write check — never claimed as a clean "Decision changed" — see [Issue queue](#issue-queue)). New timeline events toast as nodes finish (history seeds silently); "needs your attention" entries toast once when they newly appear on `/issues`. Most NON-TERMINAL decisions (gate reject; escalation continue/restart) RE-QUEUE the thread at the top instead of resuming directly (one DECISION item — order 0 + the resume payload; the worker dispatches it, concurrency respected); PR-gate merge-triggering decisions (approve / skip plus the legacy merge aliases) AND the gate card's Escalate decision resume immediately and write no DECISION item — a stale item is deleted best-effort first; an escalate resume carries no agent compute, it only moves the issue to the escalation decision point (issue #53) — while a merge conflict still bounces to the PR stage and requires re-approval; TERMINAL decisions (cancel / mark done) keep the immediate resume stream. A decision resume the server **refuses** (400 "Cannot resume: thread is not in interrupted state" — a *stranded* thread: an earlier run errored while its interrupt stayed pending, so the checkpoint still shows the card but the graph can never receive a decision) is surfaced, never swallowed — the terminal path falls back to a **direct close** (same status + cleanup + timeline event via a state update, the fresh checkpoint clears the interrupt, mirroring the pipeline page's cancel-on-config-delete); a stranded thread's queued decision is pruned by the worker with a loud log | reads threads/state/timeline + the store side items (`pipeline/outputs`, `pipeline/sessions`, `pipeline/model_warnings`, pins, `pipeline/queue`); most non-terminal gate/escalation decisions write a DECISION item to `pipeline/queue` (order 0 + the resume payload — the worker resumes the thread); PR-gate merge decisions, gate-escalate resumes, and terminal decisions / stops go out as run commands (the merge/escalate bypasses never wait in the queue) — **Stop ALSO writes the thread's HALT marker** (`pipeline/events` → `halt`, status "stopped": a node blocked mid-wait bails at once into the same "stopped" escalation instead of spinning to its stage timeout; best effort — the follow-up run's `stop_request` entry bail remains the authoritative path); **Delete writes the marker (status "deleted") before pulling the worktrees** (the blocked node ends its run — no escalation: the thread is going away) and sweeps the thread's MCP bus items (signals + halt + a registry sweep by `value.thread_id`); enqueue/Start-now/decide/delete touch `pipeline/queue`; the decision-registered banner's Stop/Start queue toggle writes `pipeline/meta` → `queue_paused` (the same flag as the Issues page's queue controls — issue #46) |
| `/queue` | compatibility redirect to `/issues#waiting`; queue management itself lives on `/issues` (see above). The batched `/api/queue` route joins queue items, the draft index, active candidates, pins, and meta for the consolidated page — display fields from the `pipeline/threads` **thread mirror** like `/api/issues` (parallel searches, no state fan-out; a thread the mirror has no item for falls back to ONE live state read, and a row's `missing` flag comes from thread-search MEMBERSHIP, replacing the old state 404) | reads `pipeline/queue`, `pipeline/drafts`, `pipeline/threads`, `pipeline/pins`, `pipeline/meta` (via `/api/queue`); the redirect itself writes nothing |
| `/pipeline` | named configs: topology view (node chain, per-node settings drawer — reorder/add/remove), the editor header's single **Config name** input (names a new config AND renames an existing one — one binding, `draft.name`; JSON mode edits the name inside the JSON), "Edit JSON" mode, set default, guarded delete (lists live pinned threads; delete cancels them — a thread paused at an interrupt is DELETED instead, its frozen run cannot be finalized — and deletes their worktrees), legacy-version migration, config-level loop cap; `base` is a read-only baseline (Duplicate to customize; its name input is disabled) | reads/writes `pipeline/configs`, `pipeline/meta` → `default`, `pipeline/versions`; reads pins (delete guard), repoints pins during migration |
| `/settings` | infrastructure: OpenCode servers per role (workspace + test-connection), GitHub owner/token (test-connection), the curated repo selection, per-repo test/verify/deploy command overrides ("Repo commands" — beat the config's `work.command`), the queue section (concurrent-issue limit + how many issues are queued right now), the **auto model priority list** (ordered — the system picks from it for "auto"; "load models" from the dev server) + agent/shell timeouts | reads/writes `pipeline/servers`, `pipeline/github`, `pipeline/meta`, `pipeline/repo_commands`; reads `pipeline/queue` (the queued count) |

Other API routes: `/api/login`, `/api/logout`, `/api/github/repos` (the repo
curation list), `/api/github/test`, `/api/servers/models`, `/api/servers/test`,
`/api/servers/active-sessions` (the warning re-check's Basic-auth active-session
listing — session routes only, never a model generation),
`/api/thread-id` (the numeric thread-id allocator for the new-issue flow —
reads `pipeline/meta` → `thread_seq`, increments past any number whose thread
already exists, persists the next value at allocation time),
`/api/worktrees/cleanup` (worktree deletion for the exits that bypass the
graph — issue/thread deletion, config-deletion cancellation).

## 11. Interfaces & deployment

**In plain language**: the system ships as containers — API, database, cache,
dashboard, dispatcher, and the agent-reporting MCP server — with a small CLI
over the same API the dashboard uses. This section covers the CLI, the server
config, the container layout, and every environment variable. (How to bring
the stack up step by step: [setup.md §4, §8–§9](setup.md).)

### CLI (`cli.py`)

A small CLI over the Agent Protocol REST API via `langgraph-sdk` — exactly
the surface the dashboard uses; no direct graph imports. Graph/assistant id:
`pipeline`. Server URL: `--url` or `LANGGRAPH_URL` (default
`http://localhost:2026`).

| Command | What it does |
| --- | --- |
| `cli.py start --issue "..."` | creates a thread with the next **numeric id** (`"1"`, `"2"`, …) from the persisted `pipeline/meta` → `thread_seq` counter (metadata `{graph: pipeline}`; skips occupied numbers, retried on 409, counter written back after success), starts a run with the initial state, waits for the GATE 1 pause, prints state |
| `cli.py status <thread_id>` | prints state + the pending gate interrupt |
| `cli.py approve <thread_id>` | resumes with `{"action": "approve", "note": None}` |
| `cli.py reject <thread_id> --note "..." --target <stage>` | resumes with the note and the chosen destination (refuses an empty note — "no 'no' without a note" — and a `--target` outside the gate's preceding stages) |
| `cli.py list` | lists pipeline threads |

### Server config (`aegra.json`)

Binds `graphs.pipeline` → `./src/plan_approve_build/graph.py:graph`;
`checkpointer.durability: "sync"`. See [§2](#2-entry-point--config-resolution).

### Containers

- `Dockerfile` — `python:3.12-slim-bookworm`, uv builder stage, non-root
  runtime user, `CMD ["aegra", "serve"]`, port 2026.
- `docker-compose.yml` — PostgreSQL (`pgvector/pgvector:pg18`), Redis 7, and
  the API service (`AEGRA_CONFIG=aegra.json`, `AUTH_TYPE=noop` default,
  `REDIS_BROKER_ENABLED=true`). **Tool-managed**: generated and maintained by
  the Aegra CLI (`aegra dev` / `aegra up`) — committed, but treat as
  tool-managed.
- `docker-compose.override.yml` — adds the dashboard service (port 3000,
  `DASHBOARD_PASSWORD`, `AEGRA_URL=http://plan_approve_build:2026`), the
  queue-worker service (`python -m plan_approve_build.queue_worker`, same
  `AEGRA_URL`, `QUEUE_POLL_INTERVAL`, `QUEUE_USER_ID`), and the pipeline MCP
  server (`python -m plan_approve_build.mcp_server`, port `MCP_PORT`
  (default 2027), `AEGRA_URL`, `MCP_AUTH_TOKEN` — the bearer token the
  OpenCode servers present, `REDIS_URL=redis://redis:6379/0` — the event
  bus's wake-up layer + `depends_on: redis`; `/health` unauthenticated for
  the healthcheck). The API service already carries `REDIS_URL` (Aegra's
  broker) — the graph's event-bus waits pick it up from the same env. Merged automatically
  by plain `docker compose up`; `aegra up` passes `-f` explicitly and does
  **not** merge overrides.

### Environment variables

| Variable | Used by | Meaning |
| --- | --- | --- |
| `PORT` | server | API port (default 2026) |
| `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB` / `POSTGRES_HOST` / `POSTGRES_PORT` | server | must match the container `aegra dev` creates |
| `DATABASE_URL`, `REDIS_URL`, `REDIS_BROKER_ENABLED` | server | external Postgres/Redis overrides (`aegra serve` / production). `REDIS_URL` is ALSO the event bus's wake-up layer: the API service (Aegra's broker) and the MCP server (poke publisher) both use it; the graph's waits degrade to store polling when it's unset |
| `AUTH_TYPE` | server | auth mode (compose default `noop`) |
| `DASHBOARD_PASSWORD` | dashboard | the single shared login password (also signs the JWT) |
| `DASHBOARD_PORT` | compose | dashboard host port (default 3000) |
| `DASHBOARD_COOKIE_SECURE` | dashboard | override the session cookie's Secure flag |
| `AEGRA_URL` | dashboard, queue worker, MCP server | where the proxy / the dispatcher / the store client sends API calls |
| `QUEUE_POLL_INTERVAL` | queue worker | seconds between dispatch ticks (default 5) |
| `QUEUE_USER_ID` | queue worker | the store user whose queue the worker serves (default `anonymous` — Aegra's no-auth mode) |
| `MCP_AUTH_TOKEN` | MCP server | the shared bearer token — must match `PAB_MCP_TOKEN` on the OpenCode servers (default `change-me`; SET IT) |
| `MCP_PORT` | MCP server / compose | the service's host port (default 2027) |
| `LANGGRAPH_URL` | CLI / tests | server URL for integration tests (default `http://localhost:2026`) |
| `PAB_OPENCODE_URL` | tests | an OpenCode server the store's `pipeline/servers` must point at (pipeline-dependent integration tests) |

`.env.example` documents the server-side set; the dashboard reads its own
`dashboard/.env.local` in development.

## 12. Testing strategy

**In plain language**: the test suite is built to run green with no servers —
the unit tests drive the real graph code against mock transports, and the live
suites opt in through an environment gate when a real stack is up. This section
maps each test file to what it pins, so a regression fails loudly and you know
exactly which file to look at. The gap inventory (dashboard has no JS test
runner yet, live/E2E expansion, agent-behavior contracts) is recorded in
[todo/test-coverage-everything.md](todo/test-coverage-everything.md).

`uv run pytest` runs everything; the integration file skips itself when no
server is up, so the suite is green server-free.

| File | What it pins |
| --- | --- |
| `tests/test_graph.py` | Unit tests of the **orchestration machinery** — `MemorySaver` checkpointer + mocked OpenCode/GitHub: the approve path, reject loops (feedback + session resume, note-required, the reject destination from the DECISION — mandatory, validated against the gate's preceding stages, the archive follows the chosen node, `gate_note` lifecycle), the pr gate (approve = merge + deploy in one button, skip merges but skips the deploy — merge, don't ship, including the conflict re-skip / re-approve paths, legacy `merge`/`merge_and_deploy` resumes accepted as approve aliases, per-call repo targeting), skip + chosen reject destination, rerun archiving, all escalation decisions (retry/restart/rewrite/cancel, feedback carry, preserved attempts on retry — restart is the only decision that clears attempts and resets the workspace IN PLACE: the branch + dev worktree SURVIVE (hard-reset to the fetched start ref + force-pushed), the test worktree is removed, brand-new sessions with the full template, the store-side tracking wiped), the retry classification (`error_class`: an OPENCODE-class
failure retries an agent stage in a NEW session, github/other + shell stages keep the OLD session — the retry is uniform: the WHOLE node re-runs with the error as feedback), the automatic loops (verify red, review findings, merge conflict — bounce then cap), review subjects derived from the topology (plan review: the plan injected tagged, findings bounce to plan with the UPDATED plan on retry, missing-plan placeholder, the `PLAN_REVIEW` template; diff review: the test report injected as `<test_report>` evidence when a test stage precedes, no injection otherwise; both review templates compose ONE contract constant), model resolution (default, override, no ref, session recreation on model change), prompt overrides (including stray-brace verbatim fallback), `max_rounds` config, stage-error escalation + continue retry, the implement artifact guard, Stop (`stop_request` bail, session interrupts, store-tracked orphans, raced flags — plus the event-bus halt: a marker landing mid-wait bails into the SAME "stopped" escalation, a stale halt is cleared by the fresh send, a halt SURVIVES crash recovery, the entry bail pokes the channel; shell stages: the halt watchdog kills the running command mid-flight and bails/ends on Stop/Delete, the fresh start consumes a stale marker), the event-bus delete (the deleted halt marker ends the run — ThreadDeleted re-raises past the escalation wrapper; the halt outranks a concurrent complete signal), the agent-error marker (a cross-stage review report consumed by PR escalates from review and continues there; a gate's escalate merge carries a late report's message + kind + reporting node into the escalation context and consumes it — unchanged without a marker, without caller identity, or without services; an ACTIVE wait bails on it into the standard stage_error escalation; a marker landing before the stage's fresh send is consumed by the clear — the gate-less chain's coverage limit, §6), store-side session tracking, the MCP signal bus (the registry written before the send, stale signals cleared before a fresh send, an error signal escalating with the agent's message + kind, a silent agent timing out into escalation, parallel reviewers reporting independently through their own registry entries) AND its Redis wake-up layer (the wait wakes on the poke, the fallback cadence picks the report up when pokes are lost, no-Redis degrades to pure polling, the deadline fires within one chunk on the event loop), shell-stage sessions (verify/deploy run in a tracked session, tracked before the command runs, reused across rounds, Stop kills the running command), crash recovery (the `run_id` intent marker: agent stages recover the in-flight run — wait for the SIGNAL, never re-send; a prompt that never landed sends fresh; a stale intent from another run is ignored; a dead tracked session recreates — shell stages recover a completed command WITHOUT re-running it (the self-deploy case), poll a still-running one, consume the marker for later rounds; the full flow stays coherent with a `run_id` in the config), deploy checkout sync (fetch + fast-forward the target branch before the command, diverged → escalation, non-git `work.cwd` skipped), release-flow crash recovery (an already-merged PR is the merged outcome — never merged twice; an already-opened PR is reused — never duplicated), worktree branch naming (deterministic `issue/<slug>-<number>`) / self-heal (a worktree-held branch is REUSED, an unheld leftover is RESET to the base) / ref priority (`issue_start_ref`: base → target → auto), worktree cleanup at terminal states (`done` deletes the worktrees but NEVER the branch; the escalation `cancel` deletes the worktrees + the branch family after force-stopping every session; the terminal `escalated` config stage keeps the open-PR branch guard — an unmerged PR's branch is retained; API + shell-worktree variants, dev + test worktrees, cleanup failure stays best-effort, continue keeps the worktree, restart resets in place), agent-owned git (no token in any session env or command text, the PR created by the agent through gh, the implement agent pushes its own work, provisioning publishes the issue branch, the three-tier permission fence) |
| `tests/test_pipeline.py` | **Schema + compiler + factory**: the built-in config's shape, invalid-config rejection (incl. two gates directly after a pr stage), legacy-flag tolerance (the `release` flag and the `reject_target` gate setting — ignored, pydantic drops them; topology / the reject decision decide), merge-node wiring follows the topology (only a gate directly after a pr stage gets one), per-kind work settings, timeout resolution, per-repo command overrides (services loading incl. malformed/absent; verify/deploy/test resolution — override beats `work.command`, fallbacks, per-repo scoping), multi-stage sequential runs, unlimited manual rejects, status coherence, terminal `escalated` (+ worktree cleanup), timeline accumulation, test-stage behavior (+ its worktree cleaned at `done`), repo error paths (no repo, uncloned → clone + shell worktree, plain folder, nested checkout), services loading (incl. legacy fallbacks, empty store), and the factory's config lifecycle: empty/no store → built-in, pin-on-run, pinned name over a newer default, snapshot surviving a config edit, legacy version pins, state reads/updates never writing pins, auth-user scoping, invalid stored config raising |
| `tests/test_resume.py` | **Integration against a running Aegra server** (real PostgreSQL checkpointer) over the Agent Protocol REST API: health, start-pauses-at-gate, a reject cycle persisting across runs, thread listing. Skipped when `LANGGRAPH_URL` is unreachable; pipeline-dependent tests additionally require `PAB_OPENCODE_URL` |
| `tests/test_queue.py` | **The issue-queue dispatcher** (`queue_worker.py`, driven tick-by-tick over `httpx.MockTransport` against a fake Aegra): the Start body the dispatcher creates is exactly the old Start-button run; manual `order` sorts before the FIFO block (ties break on `enqueued_at`; a malformed order is ignored); FIFO by `enqueued_at` (not creation time); slot accounting (`busy`/`interrupted` + `planning`/`running` hold; `interrupted`+`awaiting_gate`/`escalated` RELEASE theirs — a busy-but-not-caught-up resume mid-flight counts, `done`, `error`, draft/queued never do; >100 candidates count the overflow conservatively); concurrency defaults/clamping (missing/malformed/0/negative → 1); concurrency 2 starts the next issues in order; the pause flag (a paused tick dispatches nothing and touches nothing; malformed values behave as not paused; clearing it resumes; a mid-queue pause still drains FIFO on resume); stale items pruned (thread deleted / no longer `queued`); a 409 run creation is a prune, not a failure; the poison pill (3× 500 → dequeue + demote to draft, loudly); the DECISION items (a `resume` payload resumes an `escalated`/`awaiting_gate` thread with the card's exact command — never the fresh-start input; a non-decision-point / deleted thread prunes; 409 prunes without bookkeeping; a stranded 400 "Cannot resume" prunes loudly with NO demote; the attempt cap dequeues WITHOUT demoting — the card is the manual retry; a top-of-queue decision dispatches before older FIFO items and still respects concurrency); the platform-kill watchdog (errored-thread zombies in BOTH shapes: the PENDING-TASK kill — issue 13 — gets the escalation write + command-form recovery run re-executing the pending node, with platform-origin error texts tagged honestly — reaper / job timeout, the raw text preserved inside the tag, a genuine error passing through verbatim; the NEXT-LESS lost resume — issue 36, a resume crashed mid-apply having consumed the interrupt without applying its writes: `next` empty, no interrupt, latest run `error` — gets the operator's surgery automated: an `as_node` state write routed to `escalated` by `stage_error` + a checkpoint-only resume run started from the state write's new checkpoint id; node resolution escalation context → `stage_error` → last non-gate/non-terminal timeline node, unresolvable → a loud skip; context-preserving vs full-context-writing variants — no `platform_kill` marker on the repair run; pending interrupt / non-`error` latest run → skip; a failed runs fetch proceeds on the default text (an errored row with NO runs at all too, on the lost default); idempotent across ticks; 409 tolerated; 500 keeps the state write with no retry; a failed repair write never blocks the scan; the checkpoint-id GET fallback when the POST envelope drifts — and NO run on a guessed id when BOTH sources drift; the preserve variant adds a missing `stage_error` back (the router routes on its truthiness); the pending-path zombie likewise proceeds on the default text when its runs fetch fails); the zombie-run sweep (terminal status + frozen `interrupted` run + stale timestamp → the thread is DELETED with its pin/queue/draft items; legit interrupts, fresh timestamps, pending interrupts, busy threads, and draft/queued are never touched; runs while paused; one bad thread never blocks the rest; the scan cap drains a backlog without starving; the zombie is gone before the slot count searches the candidate sets); the agent-error escalation pass (a gate-paused thread with a pending marker is resumed with the gate's escalate decision even when the marker names an earlier reporting stage — the marker stands for the gate's merge and origin attribution; an escalation-decision thread prunes it; a running thread leaves it; terminal/missing threads prune it; a 409 keeps the marker for the next tick; consumed tombstones are pruned; runs while paused; the cap drains a backlog without starving; one bad thread never blocks the rest); and the write surface — the worker writes nothing but queue-item prunes/updates, the demote, and the sweep's thread + item deletions |
| `tests/test_mcp_server.py` | Unit tests of the **pipeline MCP server** (the Aegra store API faked at the transport level, user-scoping emulated): registry resolution, kind validation (the wrong tool for a stage is rejected; `report_error` is allowed everywhere), the signal writes, the actionable error strings (unregistered session, missing session id, store blip → retry), the event-bus publisher (the poke rides AFTER the store write with the marker's status + stage key; a publish failure never fails the submit; no Redis → publishing is a no-op), the tool SCHEMAS (the SDK `Context` never leaks into a tool's schema), the late-report agent-error marker (a stamped session's `report_error` writes it next to the dead-lettered signal; an unstamped one writes no marker; a marker-write failure answers the retryable error), the tool DESCRIPTIONS (every submit tool's description carries its signature + the one-shot rule; `report_error`'s carries its guard exemption + caller-stage escalation outcome), and the bearer auth middleware (everything but `/health` gated) |
| `tests/mock_opencode.py` | The mock transport approach: `httpx.MockTransport` intercepts at the **transport level**, so the real client code (URL building, auth headers, `{data}` envelopes, cursor pagination) runs with no server or agent. `MockOpenCode` scripts sessions/shell/worktrees/projects with a git-aware default shell simulator and hooks (`respond`, `shell_handler`, `fail_prompts_remaining`, `commit_count`, `interrupts` for assertions); `MockGitHub` scripts PR creation (`POST /pulls`) and mergeability (`merge_state_script`, `repo_calls`); `FakeStore` is the in-memory LangGraph store; `FakeRedis`/`FakePubSub` are the event bus's wake-up double (publish queues a poke; the wait loop drains it — no sockets, no timing); `SignalBus` simulates the pipeline MCP server — on every mocked agent reply it converts the free-form verdict texts the tests script into the structured tool payloads, writes them where the node waits, AND pokes the thread's channel (the production parsers are gone — the tools' schemas ARE the contract); `mock_services()` wires `PipelineServices` through the `client_factory` / `github_factory` seams |

Behavior worth knowing before changing code: the loop caps, the two note
channels, the pin rules, the store-side session tracking, and the queue's
FIFO/slot semantics are each pinned by named tests — a regression there fails
loudly, which is the intent.