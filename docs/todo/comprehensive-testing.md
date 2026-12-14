# Todo — comprehensive testing (literally everything)

Status: **planned**. The issue asks for tests covering "literally everything":
dashboard, backend, agents, and perhaps more. This document inventories the
current state and lists the gaps. See [architecture.md §12](../architecture.md#12-testing-strategy)
for the current suite's design.

## Current state (inventory)

| Area | What covers it today | How |
| --- | --- | --- |
| Orchestration machinery (graph, state, routing, executors, sessions, crash recovery, halt, signal bus) | `tests/test_graph.py` | `MemorySaver` + mocked OpenCode/GitHub (`tests/mock_opencode.py`) |
| Schema, compiler, factory, config lifecycle | `tests/test_pipeline.py` | in-process graph runs |
| Queue dispatcher | `tests/test_queue.py` | tick-by-tick over `httpx.MockTransport` + fake Aegra |
| Pipeline MCP server | `tests/test_mcp_server.py` | store API faked at the transport level |
| Dashboard default fixture | `tests/test_default_fixture.py` | fixture drift guard |
| Dashboard source-level contracts | `tests/test_dashboard_notification_sound.py`, `tests/test_dashboard_issue_pipeline_label.py` | static source pins |
| Integration (single server) | `tests/test_resume.py` | real Aegra server, skips when unreachable |
| Live stack (real HTTP end to end) | `tests/live/` (23 modules + Playwright dashboard set) | gated by `PAB_LIVE=1`; real Aegra + real Postgres + mocked OpenCode over real HTTP + real dashboard |
| CLI (`cli.py`) | — | **no tests** |
| Dashboard components/routes (beyond the live set) | partial — live suite covers issue API/rows/filters, queue page, thread-id API, node output labels, markdown wrap, plan table mobile, new-issue numeric id, attention sound | no unit-level route tests; no unit tests for components |

## Gaps — target coverage

### Dashboard

- [ ] **API route unit tests**: every `dashboard/app/api/**/route.ts`
      (`issues`, `queue`, `thread-id`, `servers/test`, `servers/models`,
      `github/repos`, `github/test`, `worktrees/cleanup`, `login`, `logout`,
      the `aegra/[...path]` proxy) against a faked Aegra — today the proxy and
      several routes are only exercised through the live suite.
- [ ] **Playwright E2E for the flows the live suite misses**: gate approve /
      reject-with-note / skip across a full run, escalation card decisions
      (continue / restart / rewrite / mark done / cancel), Stop button
      behavior, SSE timeline rendering, gate/attention toasts + chime, the
      settings pages (server test-connection, repo curation, repo commands),
      the `/pipeline` editor (drawer, JSON mode, set default, guarded delete,
      migration).
- [ ] **Mobile-compat regression**: the `dashboard/AGENTS.md` mobile rules
      (no horizontal scroll at 360px, wrapping rows, touch targets,
      full-width dialogs) as Playwright viewport checks, not just the two
      source-level pins that exist today.
- [ ] **Component tests** (if a test runner is adopted): gate card,
      escalation card, node panel, queue table — decision-UI logic only.

### Backend

- [ ] **Coverage audit** of `src/plan_approve_build/` against the current
      suite: nodes (`merge.py`, `escalation.py`, `done.py`, `events.py`
      paths), `opencode/client.py` error surfaces (timeouts, 5xx, envelope
      variants), `queue_worker.py` edge ticks, `graph.py` legacy-resolution
      branches, `mcp_signals.py` payload builders. Fill named-test gaps the
      audit finds (the suite's style: every behavior worth keeping gets a
      named test — follow it).
- [ ] **Store-shape contract tests**: the store item shapes in
      [architecture.md §9](../architecture.md#9-store-layout) pinned against
      the writers (a schema test per namespace catches drift between the doc
      table and the code).

### Agents (prompt + signal contracts)

- [ ] **Prompt-contract tests**: every template in `nodes/prompts.py` keeps
      its contract variables (the reporting-contract tool names, `{branch}`
      and friends) — an override that drops a contract variable must fail a
      test, not just time out at runtime.
- [ ] **Signal-shape tests**: the tool payloads the `SignalBus` double writes
      match the production tool schemas exactly (the schemas ARE the
      contract — pin them together).
- [ ] **Template rendering tests**: `work.prompt` override semantics
      (interpolation, stray-brace verbatim fallback, first-round-only
      application) beyond the two cases `test_graph.py` pins today.

### CLI

- [ ] `cli.py` tests over `httpx.MockTransport`: thread creation with the
      numeric-id allocator (occupied numbers, 409 retry), start/status/
      approve/reject/list flows, the empty-note refusal.

### Live-environment matrix

- [ ] The live suite runs ONE stack shape today (mock OpenCode over real
      HTTP). Extend the matrix: dev-role stage against a REAL OpenCode
      server (smoke), test-role boot against a real booted app (the test
      stage's own machinery exercised for real), deploy against a real
      target checkout (fast-forward + diverged cases).
- [ ] Decide what runs in CI vs what stays manual (the live suite's boot
      steps are heavy — a CI job with service containers is feasible for the
      stack part; the real-OpenCode part likely stays a nightly/manual
      matrix).

### CI wiring

- [ ] A CI workflow running: `uv run pytest` (unit, server-free) on every
      push/PR; optionally the gated live suite nightly; the fixture drift
      guard as a hard gate; a committed-files secret scan (pairs with the
      [token rotation todo](mcp-requirements.md#security-todo--hardcoded-mcp-token-blocks-the-above)).

## Ordering suggestion

1. Backend coverage audit (cheapest, protects the core).
2. Dashboard API route unit tests + CI wiring (the dashboard is where users
   feel regressions).
3. Prompt/signal contract tests (protects the agent boundary).
4. CLI tests.
5. Playwright E2E expansion + live matrix (heaviest; schedule last).