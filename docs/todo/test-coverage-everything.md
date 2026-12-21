# TODO — test coverage: dashboard, backend, agents ("literally everything")

Goal recorded here, work NOT done here: a test plan that covers the whole
system — the Python orchestration backend, the TypeScript dashboard, and the
agent-facing contracts — with the inventory of what exists, the gaps, and the
proposed shape.

## Why (high level)

The suite today is strong where it exists: the orchestration machinery runs
against mock transports and pins every loop, gate, and crash-recovery path;
the live suite proves the real stack over real HTTP when someone boots it.
But coverage is not uniform: the dashboard — the surface humans actually
touch — has **no JavaScript test runner at all** (its "tests" are Python
scripts that grep its TypeScript source for expected patterns), the live suite
runs only when a human boots the gated stack (the repo has no CI workflow to
run it), and the agent-facing contracts (prompts, permission tiers, tool
schemas) are pinned by string-level tests rather than executed as contracts.
"Literally everything" means closing those three gaps without breaking the
suite's defining property: `uv run pytest` stays green server-free.

## Inventory — what exists today

### Python unit suite (server-free, the default `uv run pytest`)

| File | What it pins |
| --- | --- |
| `tests/test_graph.py` | The orchestration machinery — `MemorySaver` checkpointer + mocked OpenCode/GitHub: approve/reject loops, the pr gate, escalation decisions, the automatic loops + caps, the MCP signal bus + Redis wake-up, shell-stage sessions, crash recovery, the deploy sync, worktree naming/cleanup, the permission fence, prompt overrides, model resolution |
| `tests/test_pipeline.py` | Schema + compiler + factory: config validation, merge-node wiring, per-repo command overrides, services loading, the pin lifecycle |
| `tests/test_queue.py` | The FIFO dispatcher tick-by-tick over `httpx.MockTransport`: ordering, slots, concurrency, pause, poison pills, the zombie sweep, the agent-error pass |
| `tests/test_mcp_server.py` | The pipeline MCP server: registry resolution, kind validation, the one-shot guard, the publisher, the bearer auth, tool schemas/descriptions |
| `tests/test_auto_model.py` | The `"auto"` model sentinel: in-use + availability probes, even-split fallback |
| `tests/test_node_metadata.py` | Node metadata shape |
| `tests/test_default_fixture.py` | Drift guard: `dashboard/lib/default-pipeline.json` vs the Python `DEFAULT_PIPELINE_CONFIG` |
| `tests/test_dashboard_*.py` (7 files) | **Dashboard source pinning**: Python tests that read the dashboard's TypeScript source and assert expected patterns (attempt counts, auto-model selection, card styles, pipeline labels, output copy, notification sound, thread config resolution) — string-level guards, NOT behavior tests |
| `tests/mock_opencode.py` | The harness: `httpx.MockTransport` interception (real client code runs), `MockOpenCode` / `MockGitHub` / `FakeStore` / `FakeRedis` / `SignalBus`, `mock_services()` |
| `conftest.py` (root) | Pins the package under test to THIS checkout (hermetic imports) |

### Live suite (`tests/live/`, opt-in gate — `PAB_LIVE=1` + booted endpoints)

~48 modules over the REAL stack: real Aegra server + real Postgres
checkpointer + real HTTP clients, with the OpenCode server faked by
`tests/live/mock_opencode_server.py` (the unit suite's handler wrapped in real
HTTP). Dashboard modules drive a real browser via `playwright.sync_api`
(they FAIL loudly, never skip, when the gate is open but the dashboard is
down). Modules cover: draft/start, queue pages, gate reject + destination,
pr-gate release, thread mirror, branch self-heal (real git), CLI reject
target, MCP one-shot guard, shell output, attention sound, mobile/viewport
checks, the platform-kill watchdog (optional kill stack), and more. Every
test carries a 5-minute timeout; the boot recipe lives in
`tests/live/conftest.py`'s docstring. `tests/test_resume.py` is the smaller
server-gated integration file (skips when `LANGGRAPH_URL` is unreachable).

### What does NOT exist

- **No JavaScript test runner in `dashboard/`** — `package.json` scripts are
  `dev` / `build` / `start` / `lint` only; no vitest, no jest, no
  `@playwright/test` config. Component logic, hooks, and `lib/*.ts`
  (`sse.ts`, `store.ts`, `pipeline.ts` validation, `base-sync.ts`,
  `session-links.ts`, `worktree-cleanup.ts`, `auth.ts`) have no behavior
  tests — the Python source-pinning tests only prove expected strings exist in
  the source.
- **No CI workflow in this repo** (no `.github/`) — the live suite runs only
  when a human boots the gated stack; nothing runs it on push. (The verify
  stage's default command is `make test`, and this repo has no `Makefile` —
  the repo-commands override on Settings supplies the real one; a committed
  CI workflow for this repo is itself part of the gap.)
- **No executed agent-contract tests** — prompt templates' contract variables
  (`{branch}`, `{base_ref}`, the report contract), the permission-tier ORDER
  (catch-all push deny BEFORE the branch allows), and the MCP tool schemas
  are pinned by unit tests that inspect rendered strings/schemas, but no test
  exercises an agent against a real prompt end-to-end except through the live
  suite's mock server.
- **Backend executor gaps** — the unit suite is deep on the main paths, but
  several executor error paths are only partially covered, and the TypeScript
  MIRROR of the Python cleanup helpers (`dashboard/lib/worktree-cleanup.ts` +
  its route — `cleanup_worktrees` / `cleanup_branches` / `stopSessions` in TS)
  has no tests of its own: a divergence between the Python and TS cleanup
  paths is caught only by the live suite, if at all.

## Proposed shape

### 1. Dashboard: pick a JS test setup (the decision this todo exists for)

- **Unit/component**: vitest + `@testing-library/react` — fast, no browser,
  covers `lib/*.ts` (the SSE client's disconnect semantics, the store helpers'
  namespace scoping, `validatePipelineConfig`, `base-sync`'s topology diff,
  `session-links`' host rewriting) and the components' render/interaction
  logic. This is where the Python source-pinning tests should eventually be
  REPLACED by real behavior tests (they were a bridge — the dashboard had no
  runner — not a destination).
- **E2E**: do NOT introduce a second E2E framework. The Python live suite's
  Playwright modules already drive the real dashboard against the real stack;
  extend THOSE (new flows land as `tests/live/test_dashboard_*.py` modules)
  rather than adding `@playwright/test` alongside.
- **Mobile rules**: the dashboard's AGENTS.md mandates a 360–430 px viewport
  check for every UI change — vitest + a viewport-aware harness (or the live
  suite's existing viewport modules) should pin the no-horizontal-scroll rule
  automatically instead of by hand.

### 2. Live/E2E expansion + a CI job for it

- Containerize the live recipe (the `tests/live/conftest.py` steps — isolated
  Postgres, the mock OpenCode server, `aegra serve`, the dashboard) into a
  compose file or a GH Actions job so `tests/live` runs on push WITHOUT a
  human booting it. The recipe is already documented step-by-step; the work is
  scripting it.
- Fill the happy-path gap: the default suite's end-to-end is
  `tests/test_resume.py` (start → gate → reject → resume); the live suite
  covers more but is gated. A CI-run live job turns "integration proved once
  by hand" into "integration proved every push".
- The kill-stack module (`test_watchdog_platform_kill`) needs its own
  database + Redis + low cap — scriptable in the same job.

### 3. Agent-behavior contract tests

- **Prompt contracts**: a test per template asserting the contract variables
  it MUST carry are present after render (`{branch}`, `{base_ref}`,
  `{target_ref}`, the report-tool contract in every agent template) — so a
  `work.prompt` override that drops the contract fails at render time, not at
  a 2h stage timeout. (Partially exists via the override tests; formalize as
  a contract suite.)
- **Permission tiers**: a test per tier asserting the RULE ORDER (catch-all
  deny before branch allows — last-match-wins is the whole fence) and the
  per-kind field sets, so a ruleset edit can't silently widen a tier.
- **Tool schemas**: `tests/test_mcp_server.py` already pins the schemas (the
  SDK `Context` never leaks, descriptions carry the one-shot rule) — extend
  with schema-snapshot tests so a tool-contract change is a visible diff.

### 4. Backend gaps

- Enumerate the executor error paths with no named test (the unit suite's
  docstrings are the map — a missing entry is the gap list) and close them
  with `MockOpenCode`/`MockGitHub` scripting (`fail_prompts_remaining`,
  `merge_state_script`, `shell_handler` hooks already exist for exactly this).
- **The TS/Python cleanup mirror**: with a vitest setup (item 1), test
  `worktree-cleanup.ts` + the cleanup route directly (session stop ordering,
  worktree-API-vs-shell variants, `keepBranch`), and add a cross-check test
  that the TS mirror's behavior matches the Python helper's contract (the
  divergence risk is real — two implementations of one lifecycle).

## Explicitly NOT doing here

This file records the plan. No runner is added, no CI job is written, no test
is moved — picking any item above is a separate issue through the pipeline.
