# Todo — pipeline MCP feature additions

Status: **planned**. New capabilities for the pipeline MCP server
(`mcp_server.py` / `mcp_signals.py`) beyond the current five submit tools +
`report_error`. The registry/signal shapes already carry most of what these
need (the `mcp_server.py` module docstring flags "Phase 2"). Each item below
has a suggested tool name, payload shape, and the affected components.

## 1. Agent questions (`ask_question`)

Today questions are DENIED in every ruleset ([architecture.md §7](../architecture.md#7-git--workspace-lifecycle))
— the headless pipeline has no answer channel, so an agent that needs a
decision can only escalate or guess.

- **Tool**: `ask_question(question: str, context: str | None, options: list[str] | None)`.
- **Routing**: NOT a signal item — a gate-like interrupt. The MCP server
  writes a pending-question item; the stage's wait loop treats it like a halt
  marker (bail into an escalation-shaped decision point with reason
  `question`), the dashboard renders a question card next to the gate card,
  and the human's answer resumes the run and is delivered to the session as
  the next prompt (the `CONTINUE` continuation pattern — feedback-only).
- **Alternative shape**: a gate-style `interrupt()` payload the node raises
  after the wait loop sees the question item (reuses the existing
  resume plumbing end to end).
- **Affected**: `mcp_server.py` (new tool + pending-question store item),
  `mcp_signals.py` (namespace + status constant), `nodes/agents.py` (wait
  loop checks the question item), `nodes/prompts.py` (templates mention the
  tool), dashboard thread page (question card + answer box), rulesets
  (questions stay denied — the tool replaces the permission-request path).

## 2. Multiple plan submissions (alternative plans)

Gate 1 today approves ONE plan. Let the plan stage propose several for the
human to choose between.

- **Tool**: `plan_submit(plan)` stays (the primary plan); add
  `plan_submit_alternative(title: str, plan: str, rationale: str)` — callable
  N times before the stage reports done.
- **Payload**: alternative plans ride the signal item as
  `{"status": "complete", "output": <primary>, "alternatives": [{title, plan, rationale}, ...]}`.
- **State/gate**: `state.plan_alternatives` (list); the gate-1 interrupt
  payload carries them; the dashboard's plan card shows a selector — choosing
  an alternative writes it into `state.plan` before the approve resumes (the
  implement stage consumes `state.plan` unchanged).
- **Affected**: `mcp_server.py` (new tool), `mcp_signals.py` (payload
  builder), `nodes/plan.py` + `nodes/prompts.py` (contract), `state.py`
  (field), `nodes/gate.py` (payload), dashboard thread page (selector).

## 3. CI evidence at the implement stage (verify node becomes optional)

Today verify is a separate agent-free stage running CI in the worktree. If
the implement agent itself runs CI and submits the evidence, a dedicated
verify node is redundant for many repos.

- **Tool**: `implement_submit(summary, ci_evidence: {command, exit, output} | None)`
  — optional structured evidence attached to the implement report (or a
  separate `ci_submit` so the shape stays small).
- **Verify node**: schema change — `verify` stages become skippable when an
  implement stage precedes them with evidence (compiler derives the skip,
  like deploy's always-optional), or dropped from the `base` config entirely
  (decision needed; `base` sync is topology-only, so a base change needs the
  fixture regenerated + the dashboard base-sync carrying user settings —
  [architecture.md §3](../architecture.md#3-pipeline-config-schema)).
- **State**: `verify_*` fields (`verify_output`, `verify_command`,
  `verify_exit`) sourced from the implement evidence when no verify stage
  runs — the test stage's `<ci_evidence>` display and the gap audit keep
  working unchanged.
- **Cap interaction**: the evidence must be re-submitted on every implement
  retry (a stale pass must not ride a new diff) — the fresh-send signal clear
  already guarantees this.
- **Affected**: `mcp_server.py` + `mcp_signals.py` (tool/payload),
  `pipeline_schema.py` (verify optional-ness rule), `compiler.py` (derive the
  skip), `nodes/implement.py` + `nodes/verify.py` (evidence handoff),
  `nodes/test.py` (evidence source), `export_default.py` (if base changes),
  dashboard fixture + panels.

## 4. Issue-related information tools (read-only context)

Agents today see only the current issue (+ repo/branch state). Let them fetch
context beyond it — without scoping to the current issue.

- **Tools** (read-only, any stage):
  - `get_issue_info(thread_id)` — another thread's state (issue text, status,
    plan, outcome) — cross-issue context ("what did issue 7 decide about
    this?").
  - `get_pr_info(repo, number | None)` — PR state/body/commits via the
    existing `GitHubClient` (the token stays PAB-side; the tool answers
    through the MCP server, never the session).
  - `get_repo_history(repo, path | None, limit)` — recent commits touching a
    path (local git log in the worktree — no network needed).
- **Auth**: the registry already maps session → `{thread_id, user_id, ...}`;
  the tools authorize against the caller's user scope (store items are
  user-scoped anyway).
- **Affected**: `mcp_server.py` (new tools), `mcp_signals.py` (kind map —
  these are allowed for EVERY stage kind), `opencode/github.py` (reuse),
  prompt templates (mention the tools).

## 5. Perhaps more (open-ended)

Candidate hooks, none specified yet:

- `report_progress(message)` — a heartbeat the timeline renders (long stages
  today show nothing between registry-write and signal).
- `request_more_time(seconds)` — the agent asks to extend its own stage
  timeout (vs the fixed `work.timeout`).
- Stage-to-stage notes (`handoff_note`) — structured carry-over between
  stages beyond the feedback channel.
- A `done` confirmation tool distinct from the submit tools, for stages that
  complete with nothing to report (shell stages already skip the bus).

Add items here as they surface; each needs the same treatment: tool name,
payload shape, affected components, and a test in the
[comprehensive-testing](comprehensive-testing.md) plan.