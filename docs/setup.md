# Setup

Environment setup for **plan-approve-build**: Python dependencies via [uv](https://docs.astral.sh/uv/), the servers for every environment (dev, full test stack, testing/production OpenCode servers), the test suites (unit, integration, live), OpenCode configuration, and the MCP servers the system requires. These instructions target **OpenCode** as the coding agent.

- Product-level description: [../README.md](../README.md)
- Technical reference: [architecture.md](architecture.md)

## 1. Prerequisites

| Tool | Why | Notes |
| --- | --- | --- |
| Python ≥ 3.12 | the pipeline package (`requires-python = ">=3.12"`) | local dev uses 3.13 (pinned in `.python-version`) |
| [uv](https://docs.astral.sh/uv/) | dependency + virtual-environment management | `pyproject.toml` / `uv.lock` are committed |
| Node.js / npm | the dashboard (Next.js 16) and the Playwright MCP server (`npx @playwright/mcp`) | |
| Docker (+ compose) | PostgreSQL/Redis for the dev server; the full stack (API + dashboard + queue worker + pipeline MCP) | `aegra dev` auto-manages Postgres via Docker |
| [opencode](https://opencode.ai/docs) CLI | the agent engine + the MCP/skill configuration surface | servers run `opencode serve`; the CLI registers MCP servers and skills |
| git | the pipeline's network git ops and the worktree lifecycle | |
| codegraph CLI (optional tooling) | the `codegraph` MCP server (agent code intelligence) | see [§7](#7-mcp-servers--requirements) and [todo/mcp-requirements.md](todo/mcp-requirements.md) |

## 2. Python environment (uv)

The project uses [uv](https://docs.astral.sh/uv/) for dependency and virtual-environment management.

- **Dependencies**: `aegra-api` + `aegra-cli` (the self-hosted Agent Protocol server and its CLI — the open-source replacement for LangSmith Deployments), `langgraph` (the graph library Aegra runs), `langgraph-sdk` (the client the CLI and the dashboard use — Aegra is SDK-compatible), `langchain` / `langchain-anthropic` (top-level; everything else is pinned transitively in `uv.lock`), `mcp` (the pipeline MCP server), `redis` (the event bus's wake-up layer)
- **Python**: `requires-python = ">=3.12"` — local dev uses 3.13 (pinned in `.python-version`; the machine default is a free-threaded 3.14 build, which was avoided for wheel compatibility). The lower bound matches the aegra-generated Dockerfile base (`python:3.12-slim`): with `>=3.13` the in-container uv sync downloads a managed interpreter whose path doesn't exist in the final image, and the container crash-loops.
- **Files**: `pyproject.toml` and `uv.lock` (both committed)

### Restore and run

```sh
uv sync          # creates .venv (if missing) and installs the locked dependencies
uv run python    # run inside the project environment
```

### Add a dependency

```sh
uv add <package>
```

### Windows note: venv creation can fail (Defender vs. uv)

On Windows with antivirus real-time scanning (here: Windows Defender), `uv venv` — or the venv-creation step of `uv sync` — can fail intermittently with:

```text
error: Failed to update Windows PE resources: ...\Temp\.tmpXXXX\uv-trampoline-NNNN.exe
  Caused by: The system cannot open the device or file specified. (os error -2147024786)
```

Known issue: the AV scanner races with uv's exclusive re-open of the trampoline exe it just wrote ([astral-sh/uv#20792](https://github.com/astral-sh/uv/issues/20792)).

**Workaround**: pre-create the venv with the stdlib `venv` module (no trampolines involved), then let uv install into it:

```powershell
py -3.13 -m venv .venv
uv sync
```

## 3. Environment config

Copy `.env.example` to `.env` and adjust:

- **`POSTGRES_*`** must match the container `aegra dev` creates (its generated `docker-compose.yml` defaults; adjust both together).
- **`DASHBOARD_PASSWORD`** (and optionally `DASHBOARD_PORT`) — the full stack's dashboard login.
- **`MCP_AUTH_TOKEN`** — the shared bearer token for the pipeline MCP server; set the SAME value as `PAB_MCP_TOKEN` on every OpenCode server ([§7](#7-mcp-servers--requirements)).

The full environment-variable table (every variable, every consumer, defaults) lives in [architecture.md §11](architecture.md#11-interfaces--deployment) — it is the single source of truth.

## 4. Servers — bringing up each environment

### Dev server (Aegra)

The orchestration server is **Aegra** (`aegra.json` declares the `pipeline` graph):

```sh
uv run aegra dev      # dev server + auto-managed PostgreSQL (Docker), http://localhost:2026
uv run aegra down     # stop the compose services
```

Health check: `GET /health`. Note: `docker-compose.yml` and `Dockerfile` in the repo root are generated and maintained by the Aegra CLI (`aegra dev`/`aegra up`) — committed, but treat them as tool-managed.

Interact with the pipeline via the CLI (the same API the dashboard uses):

```sh
uv run cli.py start --issue "Add rate limiting to /api/build"
uv run cli.py status <thread_id>        # state + pending gate interrupt
uv run cli.py approve <thread_id>       # resume: approved
uv run cli.py reject <thread_id> --note "..."   # resume: back to planning
uv run cli.py list
```

### Test / full stack (Docker compose)

The production-like full stack — API + PostgreSQL + Redis + dashboard + queue worker + pipeline MCP server:

```sh
docker compose up -d --build       # from the repo root
```

Plain `docker compose` merges `docker-compose.override.yml` (dashboard on :3000, the queue worker, the pipeline MCP server on :2027). **`aegra up` passes `-f` explicitly and does NOT merge overrides** — for the full stack use plain `docker compose up -d --build`. Set `DASHBOARD_PASSWORD` (and optionally `DASHBOARD_PORT`, `MCP_PORT`) in the root `.env`.

Verify: `docker compose ps` (all healthy), `GET :2026/health` (API), `GET :2027/health` (pipeline MCP), the dashboard login at :3000.

### Test server (OpenCode, `test` role)

The testing server hosts the **test stage**: the agent gets its OWN worktree on that machine (fetched from origin), boots the committed branch on a free port, integration- and regression-tests the change (UI flows via the Playwright MCP server), commits the live tests it authors (the node pushes them — the next run inherits the suite), and **tears everything it booted down before reporting** — the environment is ephemeral, nothing is left running.

Setup per testing machine:

1. Install opencode + Node (the Playwright MCP runs via `npx`); run the server: `opencode serve --hostname 0.0.0.0` (beyond loopback so the dashboard's session links work from other machines — open its port through the firewall).
2. Register the server in the pipeline store (Settings → OpenCode servers → `test`): url, password, **workspace** (a folder of repos; issues' repos are cloned into it on first use).
3. Register the **pipeline MCP server** on it ([§7](#7-mcp-servers--requirements)) — hard requirement; without it the test stage times out and escalates.
4. Register the **Playwright MCP server** on it — a hard system requirement for UI checks (provisioning/enforcement is not yet automated; see [todo/mcp-requirements.md](todo/mcp-requirements.md)). Today the entry exists in the project `opencode.json` (`npx @playwright/mcp@latest --headless`); without it the agent falls back to non-browser probes (HTTP/CLI), and a check it cannot run FAILS the stage rather than passing silently.

### Production server (deploy target)

The deploy stage runs its command on the target server (`work.server`: `testing`/`production`, default production) — register it in the store like the test server (role `production`).

- **Deploy command resolution**: repo override (Settings → Repo commands, `pipeline/repo_commands`) → the config's `work.command` → the built-in placeholder.
- **Checkout contract**: the deploy node first syncs the target server's checkout — fetch + `git merge --ff-only origin/<target-branch>`; a diverged or dirty checkout fails loudly (escalation — resolving it is a human decision, never a silent merge or reset). A non-git `work.cwd` is skipped (the deploy command handles its own checkout).
- **Self-deploy survivability**: a deploy that recreates the orchestrator's own container (`docker compose up -d --build` on the stack machine) is survivable — the re-enqueued run recovers the finished command's result instead of deploying twice (the `run_id` intent marker; see [architecture.md §6](architecture.md#6-stage-execution)).

### Queue worker

Pressing **Start** on an issue doesn't run it directly — the issue enters a FIFO queue (ordered by when Start was pressed) and a **queue worker** starts queued issues as concurrency slots free. The concurrency is set on the dashboard's Settings page (default 1 = strictly serial); an issue holds its slot from its first run until it's done or cancelled (gate pauses included). Run the worker locally against a dev server with:

```sh
uv run python -m plan_approve_build.queue_worker
```

Env: `AEGRA_URL` (default `http://localhost:2026`), `QUEUE_POLL_INTERVAL` (seconds between dispatch ticks, default 5), `QUEUE_USER_ID` (the store user whose queue it serves, default `anonymous`). The compose full stack runs the worker as a service via `docker-compose.override.yml`. The CLI's `cli.py start` remains a direct, unqueued start.

## 5. Tests

### Unit tests (server-free)

```sh
uv run pytest
```

The suite is green with no server up: `tests/test_graph.py` / `tests/test_pipeline.py` drive the real client and orchestration code over `httpx.MockTransport` (the mock approach: `tests/mock_opencode.py` — `MockOpenCode`, `MockGitHub`, `FakeStore`, `FakeRedis`, `SignalBus`), `tests/test_queue.py` drives the dispatcher over a fake Aegra, and `tests/test_mcp_server.py` tests the MCP server against a faked store. The integration files skip themselves when no server is reachable.

### Integration tests (server must be up)

`tests/test_resume.py` runs against a real Aegra server (real PostgreSQL checkpointer) over the Agent Protocol REST API:

```sh
uv run aegra dev      # the server must be up
uv run pytest tests/test_resume.py
```

`LANGGRAPH_URL` (default `http://localhost:2026`) points at it; the file skips itself when unreachable. Pipeline-dependent tests additionally require `PAB_OPENCODE_URL` (the store's `pipeline/servers` entries must point at it).

### Live suite (the real stack, gated)

`tests/live/` is the full live integration suite: the pipeline graph inside a REAL Aegra server (real Postgres, real interrupt/resume, real OpenCode client code over real HTTP — only the OpenCode server itself is faked, by `tests/live/mock_opencode_server.py`, with `--stack-url` so agent-stage signals ride the real MCP bus), plus a Playwright-driven dashboard set. It is gated by `PAB_LIVE=1` — without the gate every live test skips, so `uv run pytest` stays server-free by design.

The boot steps (isolated Postgres on :5433, the mock OpenCode server, an Aegra server from this checkout on :2097, the dashboard on :3123 — deliberately NOT the deployment ports) and the env knobs (`PAB_LIVE_STACK_URL`, `PAB_LIVE_MOCK_URL`, `PAB_DASHBOARD_URL`, `PAB_DASHBOARD_PASSWORD`) are documented in the module docstring of `tests/live/conftest.py`. With the gate open the dashboard modules FAIL loudly (never skip) when the dashboard is missing, and every live test carries a 5-minute timeout cap.

### Docs-integrity suite (gated)

`tests/docs/` pins the docs-consolidation invariants as pure-file consistency checks (no server or stack needed): no stale references to the pre-consolidation root-level docs anywhere in the tracked tree, every local markdown link/anchor resolves, the architecture Overview/Details split survives, the §12 test table stays in sync, the docs indexes are complete, and setup.md keeps its mandated topic headings. Gated by `PAB_DOCS=1` — without the gate every test there skips, like the live suite:

```sh
# POSIX
PAB_DOCS=1 uv run pytest tests/docs -q
# PowerShell
$env:PAB_DOCS="1"; uv run pytest tests/docs -q
```

### Fixture drift guard

`tests/test_default_fixture.py` fails when `dashboard/lib/default-pipeline.json` drifts from the Python `DEFAULT_PIPELINE_CONFIG`. Regenerate with:

```sh
uv run python -m plan_approve_build.export_default
```

## 6. OpenCode configuration

### Project config (committed)

The repo root's `opencode.json` is project-scoped — it applies to this project only and travels with the clone: anyone who opens the project in OpenCode gets its MCP servers with no install step. It currently carries entries for all five MCP servers ([§7](#7-mcp-servers--requirements) for the status of each). OpenCode hot-reloads config on save — no restart needed.

Per-role server registration (which OpenCode machine serves which role) lives in the pipeline STORE, not in `opencode.json`: Settings → OpenCode servers → `dev` / `test` / `production`, each with url + password + workspace ([architecture.md §8](architecture.md#8-opencode-integration-layer)).

### Agent skills

Two agent skills, installed **project-scoped** with the [skills](https://github.com/vercel-labs/skills) CLI:

```sh
npx skills add https://docs.aegra.dev --agent opencode --yes
npx skills add langchain-ai/langchain-skills --agent opencode --skill langchain-build-agent --yes
```

- Skills land in `.agents/skills/` — a directory OpenCode discovers automatically — and are committed with the repo.
- `skills-lock.json` (committed) pins each skill to its upstream commit/digest. Restore with `npx skills install`; update with `npx skills update`, then start a new session.
- OpenCode picks up new skills live; start a new session for a clean context.

| Skill | Use for |
| --- | --- |
| `aegra` | Deploying/managing self-hosted LangGraph agents on Aegra: configuration, auth, HITL gates, streaming, threads/state, cron, observability |
| `langchain-build-agent` | Building/modifying the LangGraph graph code: graphs, state, Deep Agents, and how the libraries fit together |

Note: the skills CLI's security audit (Snyk via skills.sh) may flag content patterns; review at <https://skills.sh> if that matters to you.

Skills and MCP servers are configured independently — installing a skill does not register the MCP server, and vice versa. Both are needed for the full setup.

### How stages use the servers (operational summary)

Work stages run against **OpenCode servers** over their HTTP API (Basic auth with the server password). The stage kind fixes the server role: `plan`/`implement`/`verify`/`review`/`pr` → **dev**, `test` → **testing**, `deploy` → its configured target (`work.server`, default production).

- **Repo per issue**: servers carry a **workspace** (folder of repos), not a repo. The settings page curates which of your GitHub repos appear in the new-issue repo picker (stored in `pipeline/meta` → `repos`); a bare repo name resolves at run time to `workspace/<name>` (where auto-clones land), then `workspace/repo/<name>`; if neither exists it is cloned at the first work stage that needs it (token from settings). A run without a repo fails loudly at the first work stage.
- **Worktrees**: the first dev stage creates the issue's branch (`issue/<slug-from-title>`, thread-suffixed on collision) and its worktree on the dev server; the **test stage gets its own worktree on the testing server**. Worktrees are disposable: at a terminal state (done / cancelled / failed) or deletion, the worktrees AND branch are removed — the merged PR is the record.
- **Sessions**: each stage creates a fresh OpenCode session on its first run and resumes the SAME session on every retry (the retry carries only the feedback, never the full brief). The issue page links every stage's session in the OpenCode **web UI** (a deep link row at the top of the stage's panel, with a Copy-password button); reaching the dashboard — and so the session links — from other machines requires the OpenCode server to listen beyond loopback (`opencode serve --hostname 0.0.0.0`) with its port allowed through the firewall.
- **Default model & timeouts**: agent stages resolve their model as `work.model` → `pipeline/meta` / `default_model` (Settings page) → the server's own default. Timeouts resolve per kind: agent stages `work.timeout` → `default_timeout` → the client's 6000s cap; shell stages (verify/deploy) `work.timeout` → `default_shell_timeout` → 900s. The stage's prompt comes from `work.prompt` if set, otherwise the hardcoded template in `nodes/prompts.py`.
- **Permissions**: per-session rulesets — plan denies edits and shell; review denies edits (shell allowed — reviewers run `git diff`); test keeps shell AND edits (it authors live tests — "test files only" is prompt-enforced); `.env` reads denied for plan/review/test. **No session ever receives the GitHub token**: PAB alone does network git and creates the PR itself ([architecture.md §7](architecture.md#7-git--workspace-lifecycle)).
- **Sync**: every work node fetches origin and fast-forwards the worktree before running — commits a human pushed between nodes are picked up automatically; a diverged or dirty worktree fails loudly (escalation), never a silent merge.

The technical detail — the OpenCode client's routes, the session model, the git/worktree lifecycle, the permission rulesets — is in [architecture.md](architecture.md): [#6 stage execution](architecture.md#6-stage-execution), [#7 git & workspace lifecycle](architecture.md#7-git--workspace-lifecycle), [#8 OpenCode integration layer](architecture.md#8-opencode-integration-layer).

## 7. MCP servers & requirements

| Server | Role | Status |
| --- | --- | --- |
| `aegra-docs` | Aegra server docs (deployment, config, auth, HITL, threads/state, streaming, cron, observability) | configured in the committed `opencode.json` (public remote `https://docs.aegra.dev/mcp`); optional but recommended |
| `docs-langchain` | LangGraph library docs (graphs, state/reducers, `interrupt()`/`Command`, checkpointers) | configured in the committed `opencode.json` (public remote `https://docs.langchain.com/mcp`); optional but recommended |
| `pipeline` | **The agent→system signal bus** — every agent stage reports through it; the bus is MANDATORY (stages fail loudly without it — no fallback to reading the last chat message) | **HARD requirement — implemented**: runs with the stack (`pipeline_mcp` compose service); per-OpenCode-server registration required (below) |
| `playwright` | UI checks for the test stage (boots the app and drives it in a browser) | **HARD system requirement — provisioning not yet enforced**: entry exists in the project `opencode.json` (local `npx @playwright/mcp@latest --headless`); per-testing-server registration/verification and enforcement are NOT yet implemented → [todo/mcp-requirements.md](todo/mcp-requirements.md). Today, without it, the test agent falls back to non-browser probes and a check it cannot run fails the stage |
| `codegraph` | Agent code intelligence (symbol/call-graph exploration) | required agent tooling — entry exists in the project `opencode.json` (local `codegraph serve --mcp`); per-repo/workspace indexing (`codegraph init`) is NOT yet set up → [todo/mcp-requirements.md](todo/mcp-requirements.md) |

### Documentation MCP servers (already done — the config file is committed)

To (re)add them, run from the project root:

```sh
opencode mcp add aegra-docs --url https://docs.aegra.dev/mcp
opencode mcp add docs-langchain --url https://docs.langchain.com/mcp
```

This writes remote-server entries under `mcp.servers` in the project's `opencode.json`. No sign-in is required (public docs servers).

### Pipeline MCP server (register on every OpenCode server — one-time, required)

Every OpenCode server that hosts agent stages (dev, testing, production) must reach the pipeline MCP server. On each server's machine (with `PAB_MCP_TOKEN` set in the OpenCode server's environment to the SAME value as `MCP_AUTH_TOKEN` in the pipeline's `.env`):

```sh
opencode mcp add pipeline --global \
  --url http://<pipeline-host>:2027/mcp \
  --header 'Authorization=Bearer {env:PAB_MCP_TOKEN}'
```

The entry must disable OAuth (the bearer token IS the credential):

```jsonc
{
  "mcp": {
    "servers": {
      "pipeline": {
        "type": "remote",
        "url": "http://<pipeline-host>:2027/mcp",
        "oauth": false,
        "headers": { "Authorization": "Bearer {env:PAB_MCP_TOKEN}" }
      }
    }
  }
}
```

**The server name must be `pipeline`** — prompts reference the tools by their normalized names (`pipeline_<tool>`). Verify with `opencode mcp list` (status `connected`). The URL must be reachable FROM the OpenCode server (the stack's host IP on your LAN/Tailscale when the stack runs in Docker elsewhere); the host port is `MCP_PORT` (default 2027).

The server runs with the stack (`pipeline_mcp` in `docker-compose.override.yml` — plain `docker compose up -d`) and talks to the pipeline through the LangGraph store (the bus): nodes register each stage session before the prompt is sent; the server records the agent's report as a signal item and pokes the thread's Redis event channel so the waiting node wakes in milliseconds (no `REDIS_URL` → the node falls back to store polling). No component calls the pipeline API directly. Stop and Delete ride the same bus: the dashboard writes the thread's halt marker and a blocked node bails/ends at once instead of spinning to its stage timeout.

**Security note**: the committed `opencode.json` and `docker-compose.override.yml` currently carry a hardcoded bearer token (`pab96`) — a known issue tracked in [todo/mcp-requirements.md](todo/mcp-requirements.md) (move to env/secrets, rotate).

### Failure modes

- **An OpenCode server without the registration**: its agents cannot call the tools — the stage waits to its timeout and escalates with a message pointing at `opencode mcp list`. It never completes silently.
- **The MCP service is down**: tool calls answer with a retryable error the agent sees; the stage escalates on its timeout.
- **The bus is mandatory**: agent stages fail loudly when the signal bus is not configured — there is no fallback to reading the last message.
- **Redis (the wake-up layer) is down or unconfigured**: everything degrades to store polling — reports, stops, and deletes still land, within the ~2s fallback cadence instead of milliseconds. Nothing new to install: the stack's Redis already runs for Aegra's broker; `pipeline_mcp` and the API service both point at it (`REDIS_URL`).
- **Rollout note**: this changed how every agent stage reports — drain in-flight issues (or cancel them) before deploying, and register the MCP server on the OpenCode servers before the first run.

## 8. Dashboard

A Next.js 16 (TypeScript, Tailwind 4) web UI in `dashboard/` — the interactive layer: issues list with a "needs your attention" section, markdown issue entry (with a repo picker fed by the settings page's curated selection, base/target branch inputs — empty = auto-detect main/master, the target is what the PR merges into and what review diffs against — and a per-issue pipeline-config picker), thread detail with an issue section (the first panel, minimized) and the gate card (approve / skip-optional-or-deploy-stage / reject-with-required-note — decision UI only; the gated stage's output renders in that stage's own panel; its "round N" badge counts THIS gate's passes) and live SSE run timeline. Node panels are headed by their id (kind on hover), every agent-stage panel carries a link row that opens its OpenCode session in the server's web UI (plus a Copy-password button), the implement and pr panels each show the branch with a "View commits / View PR on GitHub ↗" link (the pr panel also warns while a merge conflict is being resolved), node panels keep a rerun's previous outputs collapsed under "previous runs", and the verify / deploy panels offer the FULL command output (a store side item under `pipeline/outputs`; the graph state keeps only the tail). A pending gate highlights its panel AND the node it reviews and auto-opens both; when a WORK node FINISHES (while the page is open) its panel opens exactly once; the running node gets an accent highlight. There is a `/queue` page (the FIFO queue: dispatch order, per-item Start now / Remove, bulk remove, filters, Stop queue / Start queue), a `/pipeline` page managing named configs (topology view of the node chain with a per-node settings drawer, "Edit JSON" mode, set default, guarded delete, legacy-version migration, config-level loop cap), and a `/settings` page for the infrastructure config (OpenCode servers per role with workspace + test-connection, GitHub owner/token with test-connection, the curated repo selection, per-repo command overrides, the queue section, and the default model + node/shell default timeouts).

The UI follows the Modern Web Guidance skill: native `<dialog>` confirmations (issue deletion), `popover`-based toasts with `ariaNotify()` announcements, `<progress>`-based spinners, `:user-invalid` form feedback, container-query responsive tables, markdown-rendered plans (sanitized with DOMPurify), system-aware dark mode via `color-scheme`, and opt-in view transitions / entry animations that respect reduced motion.

The dashboard's technical detail — the auth proxy, the Aegra streaming proxy, the SSE client, and the page↔store mapping — is in [architecture.md §10](architecture.md#10-dashboard).

### Run it (development)

```sh
cd dashboard
cp .env.local.example .env.local   # set DASHBOARD_PASSWORD
npm install
npm run dev                        # http://localhost:3000
```

`AEGRA_URL` in `.env.local` points the dashboard's proxy at the server (`http://localhost:2026` locally).

### Run it (production / compose)

```sh
# from the repo root — plain `docker compose` merges docker-compose.override.yml
docker compose up -d --build       # dashboard on http://localhost:3000
```

Note: `aegra up` passes `-f` explicitly and does **not** merge the override — for the full stack (with dashboard) use plain `docker compose up -d --build`. Set `DASHBOARD_PASSWORD` (and optionally `DASHBOARD_PORT`) in the root `.env`.

### How auth works

Single shared password (`DASHBOARD_PASSWORD`) → session cookie (7-day JWT, HttpOnly) → Next.js proxy (`proxy.ts`) gates every route. The browser never talks to Aegra directly; all API calls go through `/api/aegra/*` route handlers that stream responses (SSE included) back. Aegra itself stays open on :2026 for the CLI/tests (trusted-network tradeoff). The session cookie's `Secure` flag follows the request scheme automatically (override with `DASHBOARD_COOKIE_SECURE`) — phones and LAN addresses on plain http work out of the box, because browsers reject `Secure` cookies over http and the login would silently bounce back to /login.

### Gotchas

- `output: "standalone"` in `next.config.ts` — `next start` does not work with it; run `node .next/standalone/server.js` (the Docker image does this).
- The dashboard's SSE client sends `on_disconnect: "continue"` — Aegra defaults to *cancelling* the run when the stream client disconnects, which would reset the thread out of `interrupted` and block resume. Runs must survive tab closes and network drops.

## 9. Config-driven pipeline

The pipeline is **data, not code**. `src/plan_approve_build/graph.py` is an Aegra *factory graph*: per request it loads a `PipelineConfig` (JSON) from the Aegra store, compiles it with `compiler.py`, and runs it.

Everything technical about this lives in [architecture.md](architecture.md): the [store layout](architecture.md#9-store-layout) (where configs, pins, server settings, and run side-items live), [config resolution and per-thread pinning](architecture.md#2-entry-point--config-resolution), the [config schema and its validation rules](architecture.md#3-pipeline-config-schema), and the [compiler's routing](architecture.md#4-the-compiler--routing) (reject targets, skip actions, loop caps, escalation).

For running the pipeline you only need three things:

- **Configs live in the store** — `pipeline/configs`, one item per config name; `pipeline/meta` → `default` names the config new runs use.
- **Empty store → the built-in baseline**: `DEFAULT_PIPELINE_CONFIG`, named `base` — the full README pipeline (`plan → gate1 → implement → verify → test → review → gate2 → pr → gate3 → deploy`; test runs BEFORE review, so its report rides into the review as evidence). Gate3 is the **pr gate**: approving it ALWAYS merges the PR (then deploys); skipping it ships nothing (the deploy stage is always optional) and leaves the PR open. The `base` config on the dashboard is a read-only baseline; **Duplicate** it to customize.
- **Pinning**: each thread pins its resolved config (name + snapshot) on its first run, so config edits never disturb in-flight issues. The factory writes pins only for real runs — a state read never (re-)creates a pin.

Configs are edited on the dashboard's `/pipeline` page — a topology view (the node chain, add/remove/reorder, a per-node settings drawer) plus an "Edit JSON" mode (the store API `PUT /store/items` works too); see [§8](#8-dashboard) above.

## Verification checklist

```sh
uv run python -c "import aegra_api, langgraph, langgraph_sdk; print('python deps OK')"
uv run aegra version         # aegra-cli + aegra-api versions
uv run pytest                # green server-free (unit + self-skipping integration/live)
PAB_DOCS=1 uv run pytest tests/docs -q   # docs-integrity profile (gated)
opencode mcp list            # aegra-docs, docs-langchain, playwright, pipeline, codegraph — connected
npx skills list              # aegra + langchain-build-agent, project scope
docker compose ps            # full stack: all services healthy
curl -sf http://localhost:2026/health   # Aegra API up
curl -sf http://localhost:2027/health   # pipeline MCP up
```

In an OpenCode session: ask it to look up Aegra docs or LangGraph semantics (the MCP tools should answer) or mention a topic such as human-in-the-loop — the `aegra` or `langchain-build-agent` skill should be offered automatically.