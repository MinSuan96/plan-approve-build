# Setup

Everything needed to take **plan-approve-build** from a fresh clone to a
running dev / testing / production deployment: the Python environment, the
OpenCode configuration (MCP servers, agent skills, CodeGraph), the pipeline
server, the dashboard, the queue worker, both test suites, and the per-server
one-time ops.

**Doc convention**: every section pairs a high-level **"Why"** paragraph (for
humans) with the machine-readable **"Details"** (exact commands, file paths,
config). The system's mechanics live in [architecture.md](architecture.md);
this document is the single place to go to get the whole thing running.

- Product description + table of contents: [../README.md](../README.md)
- System reference: [architecture.md](architecture.md)

These instructions target **OpenCode** as the coding agent and assume a POSIX
shell unless a block is marked `powershell`.

## 1. Python environment (uv)

### Why

The pipeline is a Python package plus a web UI. [uv](https://docs.astral.sh/uv/)
manages the virtual environment and the locked dependencies, so a clone becomes
a runnable environment with one command — and the container build uses the same
lockfile, so what you test locally is what ships.

### Details

- **Dependencies**: `aegra-api` + `aegra-cli` (the self-hosted Agent Protocol
  server and its CLI — the open-source replacement for LangSmith Deployments),
  `langgraph` (the graph library Aegra runs), `langgraph-sdk` (the client the
  CLI and the dashboard use — Aegra is SDK-compatible), `mcp` (the pipeline MCP
  server), `langchain` / `langchain-anthropic` (top-level; everything else is
  pinned transitively in `uv.lock`)
- **Python**: `requires-python = ">=3.12"` — local dev uses 3.13 (pinned in
  `.python-version`; the machine default is a free-threaded 3.14 build, which
  was avoided for wheel compatibility). The lower bound matches the
  aegra-generated Dockerfile base (`python:3.12-slim`): with `>=3.13` the
  in-container uv sync downloads a managed interpreter whose path doesn't exist
  in the final image, and the container crash-loops.
- **Files**: `pyproject.toml` and `uv.lock` (both committed)

Restore and run:

```sh
uv sync          # creates .venv (if missing) and installs the locked dependencies
uv run python    # run inside the project environment
```

Add a dependency:

```sh
uv add <package>
```

**Windows note — venv creation can fail (Defender vs. uv)**: on Windows with
antivirus real-time scanning (here: Windows Defender), `uv venv` — or the
venv-creation step of `uv sync` — can fail intermittently with:

```text
error: Failed to update Windows PE resources: ...\Temp\.tmpXXXX\uv-trampoline-NNNN.exe
  Caused by: The system cannot open the device or file specified. (os error -2147024786)
```

Known issue: the AV scanner races with uv's exclusive re-open of the trampoline
exe it just wrote ([astral-sh/uv#20792](https://github.com/astral-sh/uv/issues/20792)).
Workaround — pre-create the venv with the stdlib `venv` module (no trampolines
involved), then let uv install into it:

```powershell
py -3.13 -m venv .venv
uv sync
```

## 2. OpenCode configuration (project)

### Why

The agents that do the work run on **OpenCode servers**, and the configuration
they need — documentation MCP servers, the browser-automation MCP server, the
pipeline's reporting MCP server, and the CodeGraph index — travels with the
clone. A correctly configured `opencode.json` means anyone who opens the repo
gets the full toolchain with no install step; a misconfigured one means agents
that cannot look things up, cannot drive a browser, or — worst — cannot report
their stage's result and time out.

### Details

The project config is `opencode.json` at the repo root (committed; OpenCode
hot-reloads it on save — no restart needed). Each MCP entry and what it is
for:

| Entry | Type | Why it exists |
| --- | --- | --- |
| `aegra-docs` | remote (`https://docs.aegra.dev/mcp`) | Real-time access to the Aegra server docs: deployment, configuration, auth, HITL, threads/state, streaming, cron, observability |
| `docs-langchain` | remote (`https://docs.langchain.com/mcp`) | Real-time access to the LangGraph docs: graphs, state/reducers, `interrupt()`/`Command`, checkpointers — the graph code itself |
| `playwright` | local (`npx @playwright/mcp@latest --headless`) | Browser automation: the **test stage's** UI probes on the testing server, and any UI verification. Required on the **testing server's** OpenCode (see §7); without it the test agent falls back to non-browser probes (HTTP/CLI) and reports what it could not verify |
| `pipeline` | remote (the stack's MCP server) | The agent→system reporting bus — every agent stage ends by calling its `pipeline_*` tool. Registered per OpenCode server, below |
| `codegraph` | local (`codegraph serve --mcp`) | Code intelligence over the checkout — symbol search, call paths, blast radius in one call (see §3) |
| `qmd` | local (`qmd mcp`) | **Optional pilot** — on-device hybrid search over the repo's curated Markdown (README, `docs/`, reports). Committed **disabled by default**; enabling it is a deliberate per-host choice (see §11) |

The two documentation MCPs need no sign-in (public docs servers). To
(re)create them:

```sh
opencode mcp add aegra-docs --url https://docs.aegra.dev/mcp
opencode mcp add docs-langchain --url https://docs.langchain.com/mcp
```

#### The `pipeline` MCP server (required on every OpenCode server)

Every OpenCode server that hosts agent stages (dev, testing, production) must
reach the pipeline MCP server. On each server's machine (with `PAB_MCP_TOKEN`
set in the OpenCode server's environment to the SAME value as `MCP_AUTH_TOKEN`
in the pipeline's `.env`):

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

**The server name must be `pipeline`** — prompts reference the tools by their
normalized names (`pipeline_<tool>`). The URL must be reachable FROM the
OpenCode server (the stack's host IP on your LAN/Tailscale when the stack runs
in Docker elsewhere); the host port is `MCP_PORT` (default 2027).

**Secrets belong in the environment, not in the committed file.** The
committed `opencode.json` / `docker-compose.override.yml` currently carry a
literal token and a LAN address for homelab convenience — treat that as
provisioning debt, not the pattern. The safe pattern is the `{env:…}`
placeholder above; rotating a live secret is an ops task, not a doc edit.

Failure modes:

- **An OpenCode server without the registration**: its agents cannot call the
  tools — the stage waits to its timeout and escalates with a message pointing
  at `opencode mcp list`. It never completes silently.
- **The MCP service is down**: tool calls answer with a retryable error the
  agent sees; the stage escalates on its timeout.
- **The bus is mandatory**: agent stages fail loudly when the signal bus is
  not configured — there is no fallback to reading the last message.
- **Redis (the wake-up layer) is down or unconfigured**: everything degrades
  to store polling — reports, stops, and deletes still land, within the ~2s
  fallback cadence instead of milliseconds. Nothing new to install: the
  stack's Redis already runs for Aegra's broker; `pipeline_mcp` and the API
  service both point at it (`REDIS_URL`).
- **Rollout note**: this changed how every agent stage reports — drain
  in-flight issues (or cancel them) before deploying, and register the MCP
  server on the OpenCode servers before the first run.

The signal bus's mechanics (registry, signal items, the halt marker, the
agent-error marker) are in
[architecture.md §6 — the reporting contract](architecture.md#the-reporting-contract-the-mcp-signal-bus).

#### Agent skills

Two agent skills, installed **project-scoped** with the
[skills](https://github.com/vercel-labs/skills) CLI:

```sh
npx skills add https://docs.aegra.dev --agent opencode --yes
npx skills add langchain-ai/langchain-skills --agent opencode --skill langchain-build-agent --yes
```

- Skills land in `.agents/skills/` — a directory OpenCode discovers
  automatically — and are committed with the repo.
- `skills-lock.json` (committed) pins each skill to its upstream commit/digest.
  Restore with `npx skills install`; update with `npx skills update`, then
  start a new session.
- OpenCode picks up new skills live; start a new session for a clean context.

| Skill | Use for |
| --- | --- |
| `aegra` | Deploying/managing self-hosted LangGraph agents on Aegra: configuration, auth, HITL gates, streaming, threads/state, cron, observability |
| `langchain-build-agent` | Building/modifying the LangGraph graph code: graphs, state, Deep Agents, and how the libraries fit together |

Note: the skills CLI's security audit (Snyk via skills.sh) may flag content
patterns; review at <https://skills.sh> if that matters to you.

Skills and MCP servers are configured independently — installing a skill does
not register the MCP server, and vice versa. Both are needed for the full
setup.

#### Verify

```sh
opencode mcp list            # aegra-docs + docs-langchain + pipeline connected
npx skills list              # aegra + langchain-build-agent, project scope
```

## 3. CodeGraph, per worktree

### Why

[CodeGraph](https://www.npmjs.com/package/codegraph) keeps a per-directory
code index (`.codegraph/`) — symbols, call paths, blast radius — so agents
answer "how does X work" and "what breaks if I touch Y" in one call instead of
a grep/read loop. The index is **per directory, not shared**: the pipeline cuts
one git worktree per issue, and humans work in worktrees too — so every
worktree an agent (or you) operates in needs its own index, or agents search
stale or missing code.

### Details

- **Initialize each worktree** (once per directory; the index builds from the
  current checkout):

  ```sh
  codegraph init        # or: codegraph index — rebuilds from scratch
  ```

- **The MCP entry is already in `opencode.json`** (§2): the local `codegraph`
  server runs `codegraph serve --mcp` and serves the index of the directory
  OpenCode was started in. In a session the tools are named
  `codegraph_codegraph_explore` and friends; the shell equivalent
  (`codegraph explore "<query>"`) always works.
- **Keep it fresh**: the file watcher syncs ~1s after writes; after a long
  pause or a rebase that rewrote many files, run `codegraph sync` (incremental)
  or `codegraph index` (full rebuild). `codegraph status` shows index health.
- **Staleness banners**: when the index lags the working tree, tool responses
  carry a banner naming the affected files — trust the unflagged ones, re-read
  the flagged ones. A "changed on disk after the last index sync" file means
  the served slice may be wrong; read the file directly.
- **The index is local tooling state — nothing to commit**: the tracked
  `.codegraph/.gitignore` ignores everything in `.codegraph/` except itself
  (the database, daemon pid, sockets, and logs never show up in git). No root
  `.gitignore` entry is needed; a fresh clone or worktree simply runs
  `codegraph init` again.
- The root `AGENTS.md` (committed) tells every agent session to reach for
  CodeGraph before grep/find in indexed repos — that convention only pays off
  when each worktree is indexed.

## 4. Running the pipeline — dev server

### Why

The orchestration server is **Aegra** (`aegra.json` declares the `pipeline`
graph). `aegra dev` is the fast loop: it boots the API plus an auto-managed
PostgreSQL (Docker) and leaves the broker in-memory, so you can drive issues
through the CLI or the dashboard without standing up the full stack. The queue
worker and the pipeline MCP server run as separate processes (or compose
services in the full stack, §9).

### Details

First run: copy `.env.example` to `.env` (the `POSTGRES_*` values must match
the container `aegra dev` creates). Then:

```sh
uv run aegra dev      # dev server + auto-managed PostgreSQL (Docker), http://localhost:2026
uv run aegra down     # stop the compose services
uv run aegra up       # production-like full stack (server + Postgres + Redis)
```

Health: `GET /health`. Note: `docker-compose.yml` and `Dockerfile` in the repo
root are generated and maintained by the Aegra CLI (`aegra dev`/`aegra up`) —
committed, but treat them as tool-managed. `aegra up` passes `-f` explicitly
and does **not** merge `docker-compose.override.yml` — for the full stack
(with dashboard, queue worker, MCP server) use plain
`docker compose up -d --build` (§9).

Interact with the pipeline via the CLI (same API the dashboard uses):

```sh
uv run cli.py start --issue "Add rate limiting to /api/build"
uv run cli.py status <thread_id>        # state + pending gate interrupt
uv run cli.py approve <thread_id>       # resume: approved
uv run cli.py reject <thread_id> --note "..." --target <stage>
uv run cli.py list
```

**The pipeline is data, not code.** `src/plan_approve_build/graph.py` is an
Aegra *factory graph*: per request it loads a `PipelineConfig` (JSON) from the
Aegra store, compiles it with `compiler.py`, and runs it. For running the
pipeline you only need three things:

- **Configs live in the store** — `pipeline/configs`, one item per config
  name; `pipeline/meta` → `default` names the config new runs use.
- **Empty store → the built-in baseline**: `DEFAULT_PIPELINE_CONFIG`, named
  `base` — the full README pipeline (`plan → gate1 → implement → verify →
  test → review → gate2 → pr → gate3 → deploy`; test runs BEFORE review, so
  its report rides into the review as evidence). Gate3 is the **pr gate**:
  approving it ALWAYS merges the PR (then deploys); skipping it MERGES the PR
  and skips the deploy stage (deploy is always optional) — merge, don't
  deploy. The `base` config on the dashboard is a read-only baseline;
  **Duplicate** it to customize.
- **Pinning**: each thread pins its resolved config (name + snapshot) on its
  first run, so config edits never disturb in-flight issues. The factory
  writes pins only for real runs — a state read never (re-)creates a pin.

Configs are edited on the dashboard's `/pipeline` page (a topology view plus
an "Edit JSON" mode; the store API `PUT /store/items` works too). The full
technical detail — [store layout](architecture.md#9-store-layout),
[config resolution and per-thread pinning](architecture.md#2-entry-point--config-resolution),
[the config schema](architecture.md#3-pipeline-config-schema), and
[the compiler's routing](architecture.md#4-the-compiler--routing) — is in
[architecture.md](architecture.md).

### The queue worker (issue queue)

Pressing **Start** on an issue doesn't run it directly — the issue enters a
FIFO queue (ordered by when Start was pressed) and a **queue worker** starts
queued issues as concurrency slots free. The concurrency is set on the
dashboard's Settings page (default 1 = strictly serial); an issue holds its
slot from its first run until it's done or cancelled (gate pauses included).
Run the worker locally against a dev server with:

```sh
uv run python -m plan_approve_build.queue_worker
```

Env: `AEGRA_URL` (default `http://localhost:2026`), `QUEUE_POLL_INTERVAL`
(seconds between dispatch ticks, default 5), `QUEUE_USER_ID` (the store user
whose queue it serves, default `anonymous`). The compose full stack (§9) runs
the worker as a service via `docker-compose.override.yml`. The CLI's
`cli.py start` remains a direct, unqueued start. The dispatcher's tick
semantics (slots, pause, poison pills, sweeps) are in
[architecture.md §1 — Issue queue](architecture.md#issue-queue).

### The pipeline MCP server (local runs)

In the dev setup the MCP server is optional-but-recommended: agent stages
report through it, and without it every agent stage waits to its timeout. Run
it locally against the dev server with:

```sh
uv run python -m plan_approve_build.mcp_server   # MCP_AUTH_TOKEN gates it
```

(Env: `AEGRA_URL`, `MCP_AUTH_TOKEN` — the bearer the OpenCode servers present,
`MCP_PORT` default 2027, `REDIS_URL` optional wake-up layer.) In the full
stack it runs as the `pipeline_mcp` compose service (§9). Registration on the
OpenCode servers: §2.

## 5. Unit tests

### Why

The unit suite is the fast, server-free guarantee: the REAL graph code runs
against mocked OpenCode/GitHub/store transports, so every loop, gate, retry,
and crash-recovery path is pinned without a server, an agent, or a network.
`uv run pytest` is green on a fresh clone — that is the contract.

### Details

```sh
uv run pytest                          # everything (live suites skip themselves)
uv run pytest tests/test_graph.py      # one file
uv run pytest tests/test_graph.py -k <name-substring>   # one test
```

What runs server-free:

- **`tests/test_graph.py`** — the orchestration machinery: approve/reject
  loops, the pr gate (merge/don't-ship), escalation decisions, the automatic
  loops and their caps, the MCP signal bus + its Redis wake-up, shell-stage
  sessions, crash recovery, the deploy sync, worktree naming/cleanup, the
  permission fence. Mocked at the **transport level**
  (`tests/mock_opencode.py`: `httpx.MockTransport`), so the real client code
  (URL building, auth headers, envelopes, cursor pagination) runs.
- **`tests/test_pipeline.py`** — schema + compiler + factory: config
  validation, merge-node wiring, per-repo command overrides, pin lifecycle.
- **`tests/test_queue.py`** — the FIFO dispatcher, tick-by-tick over a fake
  Aegra: FIFO order, slot holding, concurrency, pause, poison pills, the
  zombie-run sweep, the agent-error escalation pass.
- **`tests/test_mcp_server.py`** — the pipeline MCP server: registry
  resolution, kind validation, the one-shot guard, the publisher, the bearer
  auth middleware.
- **`tests/test_auto_model.py`, `tests/test_node_metadata.py`** — model
  resolution and node metadata.
- **Dashboard-source pinning** (`tests/test_dashboard_*.py`) — Python tests
  that read the dashboard's TypeScript source and pin its behavior (attempt
  counts, auto-model selection, card styles, pipeline labels, output copy,
  notification sound, thread config resolution): the dashboard has no JS test
  runner of its own (see [docs/todo/test-coverage-everything.md](todo/test-coverage-everything.md)).
- **Default-fixture drift** (`tests/test_default_fixture.py`) — fails when
  `dashboard/lib/default-pipeline.json` drifts from the Python
  `DEFAULT_PIPELINE_CONFIG`; regenerate with `uv run python -m
  plan_approve_build.export_default`.
- **OpenCode config pinning** (`tests/test_opencode_qmd_entry.py`) — fails
  when the committed `opencode.json` loses its `qmd` MCP entry or ships it
  without `disabled: true` (or with a dead `enabled` key, which OpenCode
  v2 ignores): the optional QMD pilot must stay off by default (§11).
- **`conftest.py`** (root) pins the package under test to THIS checkout —
  the suite always imports the code it sits next to, even when the venv
  belongs to another checkout's editable install.

## 6. Live / integration tests

### Why

Mock transports prove the code is correct; the live suites prove the SYSTEM is
correct: the real graph inside a real Aegra server (real Postgres
checkpointer, real interrupt/resume, real store), real HTTP clients, and — in
`tests/live/` — the dashboard driven through a real browser. They opt in via
an environment gate so the default suite stays green server-free.

### Details

**`tests/test_resume.py`** — the minimal integration file: health,
start-pauses-at-gate, a reject cycle persisting across runs, thread listing.
It skips itself when no server is reachable, so it is safe in the default
run:

- `LANGGRAPH_URL` — the server URL (default `http://localhost:2026`);
  unreachable → every test skips.
- `PAB_OPENCODE_URL` — an OpenCode server the store's `pipeline/servers` must
  point at; pipeline-dependent tests additionally require it.

Stand up the minimal server for them: `uv run aegra dev` (§4), then
`uv run pytest tests/test_resume.py`.

**`tests/live/`** — the full live suite (~48 modules): the real stack over
real HTTP, with the OpenCode server itself faked by
`tests/live/mock_opencode_server.py` (the unit suite's `MockOpenCode` handler
wrapped in real HTTP), plus Playwright-driven dashboard modules. The gate:
`PAB_LIVE=1` + both endpoints healthy (`PAB_LIVE_STACK_URL` default
`http://127.0.0.1:2097`, `PAB_LIVE_MOCK_URL` default `http://127.0.0.1:4100`);
without it every test here SKIPS. The dashboard modules do NOT skip when the
gate is open — they fail loudly unless the dashboard dev server is booted
(`PAB_DASHBOARD_URL` default `http://localhost:3123`, `PAB_DASHBOARD_PASSWORD`
required). Every live test carries a 5-minute timeout.

**The boot recipe lives in [`tests/live/conftest.py`](../tests/live/conftest.py)'s
module docstring** — it is the authoritative, step-by-step version. In short
(the live ports are deliberately NOT the deployment ports — 2026/2027/3000/5432/6379
belong to the dev stack; never point these tests at it):

1. An isolated PostgreSQL (`pgvector/pgvector:pg18` on host port 5433, db
   `pab_it`).
2. The mock OpenCode server: `uv run python tests/live/mock_opencode_server.py
   --port 4100 --stack-url http://127.0.0.1:2097` (the `--stack-url` points it
   at the stack's store, where the MCP signal bus lives — WITHOUT it every
   agent stage waits for a report that never arrives).
3. The Aegra server from THIS checkout on port 2097 (fresh database:
   `uv run aegra db upgrade` then `uv run aegra serve --port 2097`, with the
   `POSTGRES_*` / `AUTH_TYPE=noop` / `REDIS_BROKER_ENABLED=false` env from the
   docstring).
4. The dashboard from THIS checkout pointed at step 3's stack (port 3123;
   `npm install` first if `node_modules` is missing); wait for `/login` to
   answer before running pytest.
5. OPTIONAL — the kill-capable stack for `test_watchdog_platform_kill` (its
   own database, a low `BG_JOB_TIMEOUT_SECS`, a hang-mode mock, and its own
   Redis; gated by `PAB_LIVE_KILL_STACK_URL` + `PAB_LIVE_KILL_MOCK_URL`).

Then run with the gate open:

```powershell
$env:PAB_LIVE="1";
$env:PAB_DASHBOARD_URL="http://localhost:3123";
$env:PAB_DASHBOARD_PASSWORD="<pw>";
uv run pytest tests/live -q
```

The dashboard live tests need Playwright's browser: `uv run playwright
install chromium` (the `playwright` Python package is pulled in by the live
suite's requirements — a missing install is a setup error, never a silent
skip).

## 7. Server roles: dev / testing / production

### Why

The pipeline drives **three OpenCode servers** with fixed roles, because the
work has different trust and environment needs: the **dev** server plans,
implements, reviews, and opens PRs inside the issue's worktree; the **testing**
server boots the branch and integration-tests it (and nothing else — its
environment is ephemeral); **production** is the live system that receives code
only through the deploy stage behind gate 3. Keeping them separate is what
lets review be read-only, test be isolated, and deploy be a decision rather
than a default.

### Details

Configure the roles on the dashboard's **Settings** page (store namespace
`pipeline/servers`, one item per role — `dev` / `test` / `production` — each
`{"url", "password", "workspace"}`): the URL + password of each OpenCode
server, and its **workspace** (a folder of repos — servers carry a workspace,
not a repo; which repo an issue works on is an issue property). The settings
page also curates: the GitHub owner/token (test-connection button), the repos
that appear in the new-issue repo picker (`pipeline/meta` → `repos`), the
per-repo verify/test/deploy command overrides (`pipeline/repo_commands` —
each beats the config's `work.command`), the queue concurrency, the auto-model
priority list + agent/shell timeouts (`pipeline/meta`). The stage-kind →
role mapping is fixed: `plan`/`implement`/`verify`/`review`/`pr` → **dev**,
`test` → **testing**, `deploy` → its configured target (`work.server`, default
production).

One-time ops **per server machine**:

- **GitHub credentials**: set `GITHUB_TOKEN` in the server's environment (a
  scoped, expiring fine-grained PAT — Contents + Pull-requests write, limited
  to the managed repos) and configure the git credential helper once, so it
  reads that env. No session ever receives the token in a command text, URL,
  or config; `gh` reads the same env. Trade-off (accepted for the
  accidents-not-intent model): any shell-capable session could read the env
  var — the scoped, expiring token bounds a leak.
- **Reachability**: to reach the dashboard — and so the session deep links —
  from other machines, the OpenCode server must listen beyond loopback
  (`opencode serve --hostname 0.0.0.0`) with its port allowed through the
  firewall.
- **Pipeline MCP registration**: §2 — required on all three roles, before the
  first run on that server.
- **Playwright MCP on the testing server**: the test agent's browser checks
  drive the booted app through the Playwright MCP server — configure it in the
  testing server's OpenCode (`opencode.json` → `mcp.servers`, the same local
  entry as §2). PAB neither requires nor blocks MCP tools: without it the
  agent falls back to non-browser probes (HTTP/CLI), so a UI-only change on a
  server without Playwright reports what it could verify — and a check it
  cannot run fails the stage rather than passing silently.
- **CodeGraph per worktree**: §3 — the dev server's workspaces (and any
  checkout an agent reasons over) should be indexed.

What the pipeline does with the servers at run time (so you know what NOT to
set up by hand): the first work stage clones a missing repo into
`workspace/<name>` (token from settings; a bare repo name resolves
`workspace/<name>` → `workspace/repo/<name>`), cuts the issue's deterministic
branch `issue/<slug>-<number>` + worktree on the dev server, and **publishes
the branch to origin immediately**; the test stage gets its own worktree on
the testing server (provisioned local-only — the test agent fetches origin and
checks the issue branch out itself); worktrees AND the branch are removed when
an issue ends (done keeps the branch; cancel/failed delete it — the merged PR
is the record). The full lifecycle — repo resolution, branch naming/self-heal,
worktree cleanup at every exit, the three permission tiers, the security
posture — is in
[architecture.md §7](architecture.md#7-git--workspace-lifecycle); the client
and session models in
[§8](architecture.md#8-opencode-integration-layer) and
[§6](architecture.md#6-stage-execution).

## 8. Dashboard

### Why

The dashboard is the human surface: issue entry, the live run timeline over
SSE, the three gates, the escalation cards, the pipeline-config editor, and
the infrastructure settings. It is a Next.js app that proxies everything to
Aegra behind a single-password login — the browser never talks to the
orchestration server directly.

### Details

A Next.js 16 (TypeScript, Tailwind 4) web UI in `dashboard/`. What it offers
(issue entry with repo + config pickers, the thread page's panels and gate
cards, `/pipeline` config management, `/settings` infrastructure) is
summarized in [architecture.md §10](architecture.md#10-dashboard); the UI's
own conventions (mobile-first rules, component patterns) live in
[dashboard/README.md](../dashboard/README.md) and
[dashboard/AGENTS.md](../dashboard/AGENTS.md) — note `dashboard/AGENTS.md` is
**tool-managed** (`next dev` rewrites its generated blocks) and stays inside
the app by requirement.

### Run it (development)

```sh
cd dashboard
# create .env.local (no example file is committed — set the two values):
#   DASHBOARD_PASSWORD=<the shared login password>
#   AEGRA_URL=http://localhost:2026     (the dev server from §4)
npm install
npm run dev                        # http://localhost:3000
```

### Run it (production / compose)

```sh
# from the repo root — plain `docker compose` merges docker-compose.override.yml
docker compose up -d --build       # dashboard on http://localhost:3000
```

Note: `aegra up` passes `-f` explicitly and does **not** merge the override —
for the full stack (with dashboard) use plain `docker compose up -d --build`.
Set `DASHBOARD_PASSWORD` (and optionally `DASHBOARD_PORT`) in the root `.env`.

### How auth works

Single shared password (`DASHBOARD_PASSWORD`) → session cookie (7-day JWT,
HttpOnly) → Next.js proxy (`proxy.ts`) gates every route. The browser never
talks to Aegra directly; all API calls go through `/api/aegra/*` route handlers
that stream responses (SSE included) back. Aegra itself stays open on :2026
for the CLI/tests (trusted-network tradeoff). The session cookie's `Secure`
flag follows the scheme the request arrived with (override with
`DASHBOARD_COOKIE_SECURE`) — phones and LAN addresses on plain http work out
of the box, because browsers reject `Secure` cookies over http and the login
would silently bounce back to /login.

### Gotchas

- `output: "standalone"` in `next.config.ts` — `next start` does not work with
  it; run `node .next/standalone/server.js` (the Docker image does this).
- The dashboard's SSE client sends `on_disconnect: "continue"` — Aegra defaults
  to *cancelling* the run when the stream client disconnects, which would reset
  the thread out of `interrupted` and block resume. Runs must survive tab
  closes and network drops.

## 9. Full stack (compose)

### Why

One command should bring up the whole system — orchestration server, database,
cache, dashboard, dispatcher, and the agent-reporting MCP server — with the
same wiring the production deployment uses. Plain `docker compose` merges the
hand-written `docker-compose.override.yml` on top of the Aegra-generated
`docker-compose.yml`, which is what adds the three project services.

### Details

```sh
docker compose up -d --build       # from the repo root; .env supplies the secrets
```

Services:

| Service | Image / build | Port | What it is |
| --- | --- | --- | --- |
| `plan_approve_build` | repo `Dockerfile` (`python:3.12-slim`, uv builder, non-root) | 2026 (`PORT`) | The Aegra API server — `AEGRA_CONFIG=aegra.json`, `AUTH_TYPE=noop` default, `REDIS_BROKER_ENABLED=true`; mounts `./src` + `aegra.json` read-only; `BG_JOB_TIMEOUT_SECS=21600` (6h platform job cap — a run exceeding it is killed and the queue worker's watchdog escalates the thread) |
| `postgres` | `pgvector/pgvector:pg18` | 5432 (`POSTGRES_PORT`) | The checkpointer + store database (credentials from `.env` / defaults) |
| `redis` | `redis:7-alpine` | 6379 | Aegra's job broker + the event bus's wake-up layer |
| `dashboard` | `dashboard/Dockerfile` (Next.js standalone) | 3000 (`DASHBOARD_PORT`) | The web UI (§8); `AEGRA_URL=http://plan_approve_build:2026` |
| `queue_worker` | repo `Dockerfile` | — | The FIFO dispatcher: `python -m plan_approve_build.queue_worker` (§4) |
| `pipeline_mcp` | repo `Dockerfile` | 2027 (`MCP_PORT`) | The agent→system signal bus: `python -m plan_approve_build.mcp_server`; `MCP_AUTH_TOKEN` (must match `PAB_MCP_TOKEN` on the OpenCode servers — §2), `REDIS_URL=redis://redis:6379/0`, `/health` unauthenticated for the healthcheck |

`docker-compose.yml` + `Dockerfile` are tool-managed (Aegra CLI);
`docker-compose.override.yml` is hand-written and NOT merged by `aegra up`.

Environment variables (the full reference is
[architecture.md §11](architecture.md#11-interfaces--deployment)):

| Variable | Used by | Meaning |
| --- | --- | --- |
| `PORT` | server | API port (default 2026) |
| `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB` / `POSTGRES_HOST` / `POSTGRES_PORT` | server | must match the container `aegra dev` creates |
| `DATABASE_URL`, `REDIS_URL`, `REDIS_BROKER_ENABLED` | server | external Postgres/Redis overrides (`aegra serve` / production). `REDIS_URL` is ALSO the event bus's wake-up layer: the API service and the MCP server both use it; the graph's waits degrade to store polling when it's unset |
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
`dashboard/.env.local` in development (§8).

## 10. Verification checklist

### Why

A setup that "mostly works" is a setup that fails at the first gate. This
checklist proves each layer independently — dependencies, the server, the
OpenCode toolchain, the index, the test suite — so a failure points at exactly
one layer.

### Details

```sh
uv run python -c "import aegra_api, langgraph, langgraph_sdk; print('python deps OK')"
uv run aegra version         # aegra-cli + aegra-api versions
opencode mcp list            # aegra-docs + docs-langchain + pipeline connected
npx skills list              # aegra + langchain-build-agent, project scope
codegraph status             # index healthy in THIS worktree (§3)
uv run pytest                # unit suite green (live suites skip without the gate)
```

- The dev server answers `GET /health` (§4); the MCP server answers
  `GET /health` unauthenticated (§9, when it runs).
- The dashboard's `/login` answers (§8); logging in lands on `/issues`.
- In an OpenCode session: ask it to look up Aegra docs or LangGraph semantics
  (the MCP tools should answer) or mention a topic such as human-in-the-loop —
  the `aegra` or `langchain-build-agent` skill should be offered automatically;
  ask it a code question — the `codegraph` tools should answer from the index.
- (Optional, §11) with QMD enabled: `qmd status` is healthy and a known
  documentation query returns the right source.

## 11. Optional: QMD documentation search (pilot)

### Why

[QMD](https://github.com/tobi/qmd) is an on-device hybrid search engine for
Markdown (BM25 + vector + local LLM reranking, all local GGUF models). PAB's
agents repeatedly re-discover the same documentation and reports; a curated
QMD index over the repo's prose answers those lookups in one fast local call,
with no remote service. This section is a **pilot**: everything here is
optional, off by default, and must never become a hard dependency — a stage
with no QMD installed must be completely unaffected. The evaluation that
produced this section (QMD vs Mem0 vs Hindsight) is in
[report/2026-12-22-issue-57-qmd-mem0-hindsight.md](report/2026-12-22-issue-57-qmd-mem0-hindsight.md).

The division of labor with CodeGraph (§3): **QMD is for prose** — README,
`docs/`, research and incident reports — and **CodeGraph stays the tool for
code** — symbols, call paths, blast radius. QMD is retrieval, not memory: it
finds what is already on disk, it does not remember anything across sessions.

### Details

- **Requirement**: Node.js >= 22. Pin the pilot to `@tobilu/qmd` v2.9.0
  (MIT) — do not float the version:

  ```sh
  npm install -g @tobilu/qmd@2.9.0
  qmd doctor          # runtime, sqlite-vec, embedding fingerprints, model probe
  ```

- **One collection per host, over the CANONICAL checkout** — never a
  worktree (issue worktrees are disposable sandboxes that appear and
  disappear; the index follows the default branch). Curate it: Markdown
  only, nothing secret:

  ```sh
  # root-level entry points
  qmd collection add <canonical-checkout> --name pab-root --mask "README.md,AGENTS.md"
  # the documentation tree
  qmd collection add <canonical-checkout>/docs --name pab-docs --mask "**/*.md"
  ```

  The `**/*.md` mask keeps non-Markdown files (including `.env*`) out of the
  index; QMD additionally skips `node_modules`, `.git`, `.cache`, `vendor`,
  `dist`, and `build` by default. If you later add directories, keep them
  curated — a broad index can silently pick up secrets or generated files.

- **Context** (helps the search and is returned with each match):

  ```sh
  qmd context add qmd://pab-root "plan-approve-build entry points (README, agent conventions)"
  qmd context add qmd://pab-docs "plan-approve-build setup, architecture, and research/incident reports"
  ```

- **Build and verify**:

  ```sh
  qmd update              # index (or re-index) all collections
  qmd embed               # vector embeddings for semantic search (idempotent)
  qmd status              # health, collections, contexts
  qmd query "how do agents report their stage results" -c pab-docs
  ```

  The last query should surface `docs/architecture.md` (the reporting
  contract) or `docs/setup.md` §2. `qmd search` is BM25-only (fast),
  `qmd vsearch` vector-only, `qmd query` the full hybrid pipeline — agents
  should use `query`.

- **Agent access**: the committed `opencode.json` ships the `qmd` MCP entry
  **off by default** (`"disabled": true`), so a missing global install
  can never make OpenCode attempt to spawn it. To enable on a host, set
  `"disabled": false` (or remove the key) for the `qmd` entry (OpenCode
  hot-reloads the file), then `opencode mcp list` should show it connected.
  Use `disabled`, not an `enabled` field: OpenCode v2's config schema has
  no `enabled` property on MCP entries, so an `"enabled": false` entry is
  ignored and the server is still spawn-attempted (shows `failed` in
  `opencode mcp list` when the binary is missing). The tools are
  `query`, `get`, `multi_get`, `status`, `metadata`; agents may also drive
  the CLI directly (`qmd query "..." --json`). On a host running several
  OpenCode servers, prefer the shared HTTP daemon so the GGUF models load
  once instead of per client:

  ```sh
  qmd mcp --http --daemon   # localhost:8181; stop with: qmd mcp stop
  ```

  and point the entry at it as a remote server (`http://localhost:8181/mcp`).

- **Keeping it fresh**: after `origin/main` moves, sync the canonical
  checkout (e.g. `git pull --ff-only`) and run `qmd update && qmd embed`.
  QMD can run a refresh hook before every `qmd update` — only set it on a
  checkout nothing else moves, because a non-zero exit aborts the whole
  update:

  ```sh
  qmd collection update-cmd pab-docs 'git pull --ff-only'
  ```

- **Pilot exit criteria** (record the verdict in the report above): a known
  documentation query returns the correct source; stage execution is
  unaffected when QMD is absent or disabled; measured query latency and
  stage duration are no worse than baseline; no secrets are indexed.
