# Incident report — issue 36 bricked after a stack restart; escalation Retry crashed the thread

- **Reported:** 2026-12-21 (operator local, UTC+8) — incident window **2026-12-20 16:20–16:21 UTC**
- **Environment:** live stack (`docker compose`: `plan_approve_build-api` / `-queue-worker` / `-dashboard` / `-mcp` + Postgres + Redis), image rebuilt from `main` + local queue changes at **16:20:13 UTC**
- **Affected:** thread **36** — "queue-ordering-24" (pipeline `simple-base`: plan → gate1 → implement → verify → test → review → pr)
- **Severity:** thread unrecoverable through the UI (zombie state). No data lost. Repaired manually the same day via API surgery.
- **Status:** issue 36 is `escalated` again with a working decision card. The branch `issue/report-investigated-and-fix-44` automates the recovery and the error-message fidelity (recommendations 1 + 3 — see [Resolution](#resolution)); the remaining product gaps stay open.

## Summary

A stack rebuild killed the in-flight pipeline run of issue 36 mid-`pr`-stage. Aegra's **lease reaper** adopted the orphaned job and re-ran it repeatedly — with the OpenCode platform returning **503** during the window, every re-run failed and the retry budget was exhausted. The reaper marked the run `error` ("Max retries exceeded after repeated worker failures" — a *platform* message, not a pr-stage failure) and flipped the thread row to `error`. The queue worker's **kill watchdog** then did its job: it escalated the resulting zombie and restored the decision point. But when the user clicked **Retry**, the resume crashed with LangGraph `InvalidUpdateError` ("At key 'status': Can receive only one value per step") on top of the corrupted checkpoint — **consuming the escalation interrupt without applying the decision**. The thread was left in a zombie shape no component in the product can recover: pipeline status `running`, no interrupt, no pending tasks, run status `error`. The queue page then dropped it from "holding a slot" — correct by design, since `error`-run threads never hold a slot.

## Symptoms (user-visible)

1. Issue 36 escalated — the card showed `pr` / `stage_error` / "Max retries exceeded after repeated worker failures".
2. Clicked **Retry** — nothing happened afterwards; the issue displayed "running" but no stage ever progressed.
3. On the queue page, the issue **automatically disappeared from the "holding a slot" section**.

## Timeline (UTC, 2026-12-20)

| Time | Event | Evidence |
|---|---|---|
| 14:17:56 | Run `22516de8` starts (the retry of the implement escalation caused by the 14:17:48 user stop). It executes implement → verify → test → review → implement (fix) → verify → test → review re-review (clean, 15:32:19) and reaches the **pr** stage. | runs list; `values` outputs; `node_runs` |
| ~16:20:13 | New docker image built; containers recreated. The old API instance dies, **orphaning run `22516de8` mid-pr-stage**. | image created 16:20:13 (`docker inspect`); new API logs start 16:20:20 |
| 16:20:20–51 | Aegra's **lease reaper** (`aegra_api/services/lease_reaper.py`) re-runs the orphaned job, charging the retry budget per lease-expiry cycle (`_retry_count` persists in the run's execution params). The OpenCode platform (`host.docker.internal:4096`) was returning **503** throughout the window — 82 occurrences in the 16:20–16:26 API log window alone (other threads' runs hit it too) — so re-run pr-stage executions could not succeed. | API log: first reap of the new container at 16:20:51; thread-40 run logs showing 503s |
| 16:20:51 | Reaper finds the budget **already exhausted** (charged by earlier cycles — the old container's reaper, whose logs did not survive the recreate): marks run `22516de8` `error` with `_MAX_RETRIES_ERROR` = "Max retries exceeded after repeated worker failures" (`lease_reaper.py:28`) and sets the thread row status to `error` (`set_thread_status_if_no_active_runs`). | API log: "Reaping crashed worker runs" + "Run exceeded max retries, marking as permanently failed" |
| 16:20:52–53 | Queue worker **platform-kill watchdog** (`queue_worker.py::_escalate_one_killed`, lines 458–546) sees the zombie (pipeline status `running` + pending task `pr`). It reads the latest run's `error_message` — the reaper's message — writes the escalation state (`status: escalated`, `stage_error`, `escalation` context `{node: pr, reason: stage_error, error: <reaper message>}`, `platform_kill` marker, timeline breadcrumb), and creates recovery run `dda73da2` (`{"assistant_id": "pipeline", "command": {"goto": "pr"}}` — the goto value is ignored under current Aegra; the run re-executes the pending work). The run lands the graph at the **escalated** node within 0.5 s (`node_runs.escalated` run 3 starts 16:20:53), which interrupts — **the decision point is restored**. (Whether the pending `pr` task briefly re-ran and failed fast on the 503-ing platform before the router sent the graph to `escalated`, or the run reached `escalated` directly, is not recoverable from the lost worker logs; the resulting state is identical.) | run `dda73da2` (created from the queue-worker container 172.19.0.4, ended `interrupted`); timeline breadcrumb 16:20:52 `node=pr {status: escalated, error: "Max retries..."}` |
| 16:21:32 | User clicks **Retry** on the escalation card → dashboard `POST /threads/36/runs/stream` with `{command: {resume: {action: "continue", ...}}}` → run `f203d6de`. The escalated node resumes and processes the decision (its output: `status: running`, `escalation_choice: continue`, `feedback`/`gate_note` = the error text, `platform_kill` consumed) — but applying the writes **crashes**: `InvalidUpdateError: At key 'status': Can receive only one value per step` (`INVALID_CONCURRENT_GRAPH_UPDATE`). Run `f203d6de` → `error`. | API log "Run failed" + traceback (run_executor `_stream_legacy` → graph_streaming → langgraph `pregel/main.py astream` → `_loop.py after_tick` → `_algo.py apply_writes` → `channels/last_value.py update`) |
| 16:21:33+ | **Zombie state**: pipeline `values.status = "running"` (the crashed resume's partial write), `next: []`, `interrupts: []`, the escalated task recorded with a `result` but its channel writes never applied; thread row `error`; mirror shows `running`. The escalation interrupt was **consumed** by the crashed resume — the decision card is gone, nothing runs, nothing polls. | state GETs at 16:25 / 16:31; corrupted checkpoint `1f1fc915…` (step 22) |
| 16:38–16:43 | **Manual repair** (see below). Issue 36 is `escalated` again with a live decision card; OpenCode platform confirmed healthy (HTTP 200 from host and from the API container) before the repair. | repair run `2b5dacf7` |

## Root cause

**Primary trigger — restart orphans the run; the reaper terminally fails it.** Restarting the stack while a run was in flight orphaned run `22516de8`. Aegra's lease reaper adopted the job and re-ran it repeatedly; with the OpenCode platform down (503), every re-run failed and the retry budget was exhausted (the count was already at the cap at the new container's first reap — charged by earlier lease-expiry cycles). The reaper's terminal error also flipped the thread row to `error`.

**Fatal blow — Retry on a corrupted checkpoint consumes the interrupt and bricks the thread.** The crashed run had left the checkpoint with un-applied/dangling writes. The dashboard's Retry resumed the escalation interrupt on top of that: the resumed `escalated` node's update (which writes `status`) collided with the stale writes in the same superstep → `InvalidUpdateError`. The resume **consumed the interrupt but its writes were rejected**, leaving the thread with:

- pipeline status `running` (stale mid-run value — partially applied),
- **no interrupt** (the decision card cannot render — there is nothing to decide),
- **no pending tasks** (`next: []` — the thread page's poller stays idle; nothing will ever run),
- run status `error` (the thread is excluded from every recovery path).

**No component detects or repairs this shape:**

- The worker's watchdog zombie predicate requires a **pending task** (`next` non-empty, `queue_worker.py:470-473`) — after the crash `next` is empty, so the watchdog skips the thread forever.
- The dashboard's `threadIsStranded` handles "latest run errored **while an interrupt stayed pending**" — here the interrupt was consumed by the crashed resume, so the shape doesn't match either.
- Every decision path (escalation card, gate card, queue decision items) requires an interrupt.

The thread was therefore permanently stuck: it claimed to be `running`, showed no card, held no slot, and could not be decided.

**Why the queue page dropped it (by design, not a bug).** "Holding a slot" candidates are threads whose **run** status is `busy`/`interrupted` (`/api/queue` route step 3; worker `_count_active`: "error threads never hold a slot"). The reaper set the row to `error` at 16:20:51, so the issue legitimately left the section. The slot accounting was right; the zombie state was the bug.

**Misleading error text.** The escalation card's error — "Max retries exceeded after repeated worker failures" — is the **lease reaper's platform message**, not a genuine pr-stage failure. The watchdog copies the latest run's `error_message` verbatim into the escalation context (`queue_worker.py:476-490`). The pr stage itself never actually failed on its own merits; the real pr attempt is still ahead of the issue.

## Repair applied (manual, via API — no code changes)

1. Backed up the pre-repair state JSON (`%TEMP%\thread36-backup.json` on the operator machine).
2. `POST /threads/36/state` with `{"values": {"status": "escalated"}, "as_node": "pr"}` — `stage_error` was still set, so the work router after `pr` (`compiler.py::_work_router`) routes to the `escalated` decision node → `next: [escalated]`.
3. `POST /threads/36/runs` with `{"assistant_id": "pipeline", "checkpoint": {"checkpoint_id": <current>}}` — Aegra's supported **checkpoint-only resume** (input stays `None` → Pregel resumes from `next`) → the escalated node executed → `interrupt()` → a genuine escalation decision point.
4. Verified: repair run `2b5dacf7` ended `interrupted`; interrupt payload `{kind: "escalation", node: "pr", reason: "stage_error", error: …, issue: …}`; thread row `interrupted`; mirror `escalated` / `interrupted: true`; the queue page picks the issue back up in "holding a slot" (`escalated` ∈ `ACTIVE_STATUSES`).

The repair is the manual version of what recommendation 1 below should automate.

## Recommended fixes (product gaps)

1. **Zombie-shape recovery.** Detect "pipeline status non-terminal + no interrupt + `next` empty + latest run `error`" and offer repair — either automatically (extend the worker's watchdog predicate to `next`-less zombies and re-escalate the same way `_escalate_one_killed` does: state-write + checkpoint-resume run) or as a needs-attention row with a one-click "re-escalate" that performs the surgery above. This exact shape is currently invisible to every recovery path.
2. **Harden the resume/retry path.** A resume that crashes mid-apply consumes the interrupt and bricks the thread. At minimum: detect "a resume run errored within seconds while an interrupt had been pending" and auto-re-escalate (the watchdog's `platform_kill` path is close — extend it to resume crashes). Ideally: pre-flight the checkpoint (pending-writes sanity) before resuming, or make the escalated node's resume idempotent.
3. **Error-message fidelity.** The watchdog copies the platform's run error verbatim; lease-reaper messages read like pipeline failures on the escalation card. Tag or reword platform-origin errors (e.g. "platform: run lost during a worker restart — the stage never failed on its own").
4. **Restart hygiene / reaper budget.** Restarting the stack mid-run guarantees an orphan plus a fast budget burn (the cap was reached at the new container's first reap). Consider quiescing runs before `docker compose up --build`, and surfacing the reaper's retry count / the original failure in the terminal error message so the escalation card tells the truth.
5. **(Observation) OpenCode 503 window.** The platform was returning 503 during the incident window (transient — healthy by repair time). Reaper re-runs were doomed while it was down; a stack restart during a platform outage amplifies this failure mode. Worth a health precheck before retrying.

## Evidence appendix

- **Runs (thread 36):**
  - `22516de8` — 14:17:56 → 16:20:51, `error`, "Max retries exceeded after repeated worker failures" (lease reaper)
  - `dda73da2` — 16:20:53, `interrupted` (watchdog recovery run; restored the decision point)
  - `f203d6de` — 16:21:32, `error`, `InvalidUpdateError: At key 'status': Can receive only one value per step` (the user's Retry)
  - `2b5dacf7` — repair run, `interrupted` (decision point restored)
- **Key code:**
  - `aegra_api/services/lease_reaper.py:28` (`_MAX_RETRIES_ERROR`), `_recover_crashed_runs` (budget charging, terminal error, `set_thread_status_if_no_active_runs(…, "error")`)
  - `src/plan_approve_build/queue_worker.py:458-546` (`_escalate_one_killed` — zombie predicate, error-message copy, escalation state write, recovery run)
  - `src/plan_approve_build/compiler.py:161-192` (`_work_router` — `stage_error` → `escalated`), `195-221` (`_escalation_router`)
  - `src/plan_approve_build/nodes/escalation.py:118-255` (interrupt payload; continue path writes)
  - `dashboard/app/api/queue/route.ts` steps 3/6 (active candidates = run status `busy`/`interrupted`; `ACTIVE_STATUSES` filter)
  - `dashboard/app/issues/[id]/page.tsx:778-867` (`decide()` — the Retry wire call; stranded handling)
- **Corrupted checkpoint shape (pre-repair):** `values.status="running"`, `next=[]`, `interrupts=[]`, one task `escalated` carrying a `result` (the continue output) whose channel writes were never applied; metadata step 22, source `update`.
- **Timeline breadcrumbs:** 16:20:52 `node=pr {status: escalated, error: "Max retries..."}` (watchdog write); 16:21:32 `node=escalated {status: running}` (the crashed resume's partial write — the last event before the zombie state).

## Resolution

Branch `issue/report-investigated-and-fix-44` (queue worker + tests + docs). What it implements:

- **Recommendation 1 (zombie-shape recovery) — the automatic option.** The kill watchdog's predicate no longer requires a pending task: a thread in THIS incident's shape — thread row `error` + pipeline status `planning`/`running` + `next: []` + no interrupt + latest run `error` — is re-escalated within one tick (~5 s), with no user action and no dashboard change. `_escalate_one_nextless` automates the surgery above, byte-for-byte in shape: `POST /threads/<id>/state` with the values + `as_node` (the lost node — resolved as `escalation.node` → `stage_error.node` → the last non-gate, non-terminal `timeline` node; `stage_error` routes the graph to `escalated`, recomputing `next`) + `POST /threads/<id>/runs` **checkpoint-only** from the state write's new checkpoint id (Pregel resumes from `next`; the escalated node's real `interrupt()` renders the decision card). Guards: a pending interrupt or a non-`error` latest run → skip; nothing resolvable → a loud skip (the manual surgery stays the documented fallback); idempotent by the status flip. The queue page's "holding a slot" drop-out was correct by design and resolves itself: `escalated` ∈ `ACTIVE_STATUSES`.
- **Recommendation 3 (error-message fidelity).** Platform-origin run errors no longer read like genuine stage failures on the escalation card: the reaper's retry-budget message becomes "platform: run lost during a worker restart — the stage never failed on its own", the job-timeout kill keeps the friendly default — each with the RAW text preserved in parentheses; genuine stage/graph errors pass through verbatim.
- **Recommendation 2's "at minimum"** (detect a resume that crashed around a consumed interrupt and re-escalate): the same watchdog pass — this incident shape IS "a resume run errored while its decision was being consumed", and the next-less predicate now sees it.
- **Test coverage — unit AND live.** `tests/test_queue.py` section 13b pins every guard and variant over `FakeAegra` (the exact incident shape, both write variants, node resolution with the gate/terminal skips, the interrupt/non-error-run skips, the failed-runs-fetch default, idempotency, 409/500, the checkpoint-id fallbacks, the tagger through both paths). `tests/live/test_watchdog_nextless_repair.py` then drives the REAL `QueueWorker.tick()` against the booted stack: the incident's observable shape IS faithfully seedable through the stack's OWN public API (a genuine escalation → an invalid-decision resume that errors the run + the row → a state write through the terminal node that clears the pending task AND the interrupt), and the full loop is proven end-to-end — the `as_node` write recomputing `next` on the real graph, the checkpoint-only resume reaching the decision node's real interrupt, the preserved context, the second tick's idempotency, and the repaired thread's DECIDABILITY (cancel finalizes it).

What stays open (noted, not implemented here):

- **Recommendation 2's "ideally"** (checkpoint pre-flight / idempotent escalated-node resume): preventing the `InvalidUpdateError` itself lives in Aegra/LangGraph write-application internals — not changeable in this repo. The crash's AFTERMATH is what the watchdog repairs.
- **Recommendation 4** (restart hygiene / reaper budget): the lease reaper lives in the external `aegra-api` dependency (pinned `>=0.13.2`). The restart-hygiene guidance (quiesce in-flight runs before `docker compose up --build` — an orphan burns the retry budget fast) ships as a doc note: the worker's module docstring and `docs/architecture.md`.
- **Recommendation 5** (OpenCode 503 health precheck): filed as an observation; a dispatch-side platform health check is a separate feature.
- **The `awaiting_gate` next-less variant** (a crashed GATE resume): a different repair — the gate's decision point must be restored, not escalated (the gate router follows the recorded decision, ignoring `stage_error`). Those threads keep today's exits (the stranded guidance + direct close); noted as a follow-up.