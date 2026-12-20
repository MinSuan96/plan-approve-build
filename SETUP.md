# Setup

Environment setup for **plan-approve-build**: Python dependencies via [uv](https://docs.astral.sh/uv/), plus OpenCode tooling — the Aegra and LangChain documentation MCP servers, and the Aegra and LangChain agent skills. The split mirrors the stack: Aegra is the self-hosted server, LangGraph is the graph library the server runs.

These instructions target **OpenCode** as the coding agent.

## 1. Python environment (uv)

The project uses [uv](https://docs.astral.sh/uv/) for dependency and virtual-environment management.

- **Dependencies**: `aegra-api` + `aegra-cli` (the self-hosted Agent Protocol server and its CLI — the open-source replacement for LangSmith Deployments), `langgraph` (the graph library Aegra runs), `langgraph-sdk` (the client the CLI and the future dashboard use — Aegra is SDK-compatible), `langchain` / `langchain-anthropic` (top-level; everything else is pinned transitively in `uv.lock`)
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

This is how the current `.venv` was created.

## 2. Documentation MCP servers (OpenCode)

Two MCP servers give the agent real-time access to documentation. They are registered in the project's OpenCode config — `opencode.json` at the repo root, committed to the repo — so they apply to **this project only** and travels with the clone: anyone who opens the project in OpenCode gets them with no install step.

| Server | URL | Covers |
| --- | --- | --- |
| `aegra-docs` | `https://docs.aegra.dev/mcp` | The Aegra server: deployment, configuration, auth, HITL, threads/state, streaming, cron, observability |
| `docs-langchain` | `https://docs.langchain.com/mcp` | The LangGraph library: graphs, state/reducers, `interrupt()`/`Command`, checkpointers — the graph code itself |

### Install (already done — the config file is committed)

To (re)add them, run from the project root:

```sh
opencode mcp add aegra-docs --url https://docs.aegra.dev/mcp
opencode mcp add docs-langchain --url https://docs.langchain.com/mcp
```

This writes remote-server entries under `mcp.servers` in the project's `opencode.json`:

```jsonc
{
  "mcp": {
    "servers": {
      "aegra-docs": {
        "type": "remote",
        "url": "https://docs.aegra.dev/mcp"
      },
      "docs-langchain": {
        "type": "remote",
        "url": "https://docs.langchain.com/mcp"
      }
    }
  }
}
```

No sign-in is required (public docs servers). OpenCode hot-reloads config on save — no restart needed.

### Verify

```sh
opencode mcp list
```

Both servers should show as `connected`. In a session, they expose doc search/retrieval tools.

## 3. Agent skills (OpenCode)

Two agent skills, installed **project-scoped** with the [skills](https://github.com/vercel-labs/skills) CLI:

```sh
npx skills add https://docs.aegra.dev --agent opencode --yes
npx skills add langchain-ai/langchain-skills --agent opencode --skill langchain-build-agent --yes
```

- Skills land in `.agents/skills/` — a directory OpenCode discovers automatically — and are committed with the repo.
- `skills-lock.json` (committed) pins each skill to its upstream commit/digest. Restore with `npx skills install`; update with `npx skills update`, then start a new session.
- OpenCode picks up new skills live; start a new session for a clean context.

### Installed skills

| Skill | Use for |
| --- | --- |
| `aegra` | Deploying/managing self-hosted LangGraph agents on Aegra: configuration, auth, HITL gates, streaming, threads/state, cron, observability |
| `langchain-build-agent` | Building/modifying the LangGraph graph code: graphs, state, Deep Agents, and how the libraries fit together |

Note: the skills CLI's security audit (Snyk via skills.sh) may flag content patterns; review at <https://skills.sh> if that matters to you.

Skills and MCP servers are configured independently — installing a skill does not register the MCP server, and vice versa. Both are needed for the full setup.

## 4. Running the pipeline

The orchestration server is **Aegra** (`aegra.json` declares the `pipeline` graph).

```sh
uv run aegra dev      # dev server + auto-managed PostgreSQL (Docker), http://localhost:2026
uv run aegra down     # stop the compose services
uv run pytest         # unit tests (server-free) + integration tests (server must be up)
```

First run: copy `.env.example` to `.env` (the `POSTGRES_*` values must match the
container `aegra dev` creates). Health: `GET /health`. For the production-like
full stack (server + Postgres + Redis): `uv run aegra up`.

Interact with the pipeline via the CLI (same API the dashboard will use):

```sh
uv run cli.py start --issue "Add rate limiting to /api/build"
uv run cli.py status <thread_id>        # state + pending gate interrupt
uv run cli.py approve <thread_id>       # resume: approved
uv run cli.py reject <thread_id> --note "..."   # resume: back to planning
uv run cli.py list
```

Note: `docker-compose.yml` and `Dockerfile` in the repo root are generated and
maintained by the Aegra CLI (`aegra dev`/`aegra up`) — committed, but treat them
as tool-managed.

### Issue queue (queue worker)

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
whose queue it serves, default `anonymous`). The compose full stack
(`docker compose up -d --build`) runs the worker as a service via
`docker-compose.override.yml`. The CLI's `cli.py start` remains a direct,
unqueued start.

## 5. Config-driven pipeline

The pipeline is **data, not code**. `src/plan_approve_build/graph.py` is an
Aegra *factory graph*: per request it loads a `PipelineConfig` (JSON) from the
Aegra store, compiles it with `compiler.py`, and runs it.

Everything technical about this lives in [ARCHITECTURE.md](ARCHITECTURE.md):
the [store layout](ARCHITECTURE.md#9-store-layout) (where configs, pins,
server settings, and run side-items live), [config resolution and per-thread
pinning](ARCHITECTURE.md#2-entry-point--config-resolution), the
[config schema and its validation rules](ARCHITECTURE.md#3-pipeline-config-schema),
and the [compiler's routing](ARCHITECTURE.md#4-the-compiler--routing) (reject
targets, skip actions, loop caps, escalation).

For running the pipeline you only need three things:

- **Configs live in the store** — `pipeline/configs`, one item per config
  name; `pipeline/meta` → `default` names the config new runs use.
- **Empty store → the built-in baseline**: `DEFAULT_PIPELINE_CONFIG`, named
  `base` — the full README pipeline (`plan → gate1 → implement → verify →
  test → review → gate2 → pr → gate3 → deploy`; test runs BEFORE
  review, so its report rides into the review as evidence). Gate3 is the
  **pr gate**: approving it ALWAYS merges the PR (then deploys); skipping it
  MERGES the PR and skips the deploy stage (deploy is always optional) —
  merge, don't deploy.
  The
  `base` config on the dashboard is a read-only baseline; **Duplicate** it to
  customize.
- **Pinning**: each thread pins its resolved config (name + snapshot) on its
  first run, so config edits never disturb in-flight issues. The factory
  writes pins only for real runs — a state read never (re-)creates a pin.

Configs are edited on the dashboard's `/pipeline` page — a topology view (the
node chain, add/remove/reorder, a per-node settings drawer) plus an "Edit
JSON" mode (the store API `PUT /store/items` works too); see
[§6](#6-dashboard) below.

## 5a. OpenCode integration

Work stages run against **OpenCode servers** over their HTTP API (Basic auth
with the server password). The stage kind fixes the server role:
`plan`/`implement`/`verify`/`review`/`pr` → **dev**, `test` → **testing**,
`deploy` → its configured target (`work.server`, default production).

- **Repo per issue**: servers carry a **workspace** (folder of repos), not a
  repo. The settings page curates which of your GitHub repos (`GET /user/repos`)
  appear in the new-issue repo picker (checkboxes, stored in `pipeline/meta` →
  `repos`); the issue page reads only that selection and calls no repo APIs —
  whether a picked repo is cloned is a run-time question. A bare repo name
  resolves at run time to `workspace/<name>` (where auto-clones land), then
  `workspace/repo/<name>` (the hand-cloned layout); if neither exists it is
  cloned into `workspace/<name>` at the first work stage that needs it (token
  from settings). A run without a repo fails loudly at the first work stage.
- **Worktrees**: the first dev stage creates the issue's branch
  (`issue/<slug>-<number>`, deterministic from the issue number) and its worktree
  on the dev server, and **publishes the branch to origin immediately** (the
  pipeline's one git push — required, so any topology finds it on origin);
  every dev stage reuses them. The **test stage gets its own worktree on the
  testing server** (provisioned on the local default branch — provisioning is
  local-only; the test agent fetches origin and checks the issue branch out
  itself) so two issues on the same repo never share a checkout; the agent
  boots from it on a free port, integration-tests the change, commits and
  pushes the live tests it authors to the issue branch (the next run inherits
  the suite), and tears everything down before reporting — failed checks
  (with their error codes, coverage gaps included) bounce back to
  implementation.
  Fresh clones have no OpenCode project registration (there is no register
  API), so they fall back to plain `git worktree add` under
  `<workspace>/.worktrees/` — sessions don't need registration, only the
  worktree API does. Worktrees are disposable: when an issue reaches a
  terminal state (done / cancelled / failed) or is deleted from the
  dashboard, its worktrees AND branch are removed — the merged PR is the
  record.
- **Testing-server tooling**: the test agent's browser checks drive the
  booted app through the **Playwright MCP** server — configure it in the
  testing server's OpenCode (`opencode.json` → `mcp.servers`). PAB neither
  requires nor blocks MCP tools: without it the agent falls back to
  non-browser probes (HTTP/CLI), so a UI-only change on a server without
  Playwright reports what it could verify — and a check it cannot run fails
  the stage rather than passing silently.
- **Sessions**: each stage creates a fresh OpenCode session on its first run
  and resumes the SAME session on every retry (round 2+ appends the
  feedback/error/findings as a new prompt). Session ids live in
  `state.sessions`; per-stage attempt counters in `state.attempts` bound the
  automatic loops. The issue page links every agent stage's session in the
  OpenCode **web UI** (a deep link row at the top of the stage's panel —
  `<origin>/server/<base64url(origin)>/session/<id>`, with a Copy-password
  button for the UI's sign-in panel). The link's host is the URL you opened
  the dashboard with (Tailscale IP, LAN IP, or a DNS name — the OpenCode
  server shares the machine, and the web app keys the link on the origin it
  is opened with); `localhost` stays `localhost`. Reaching the dashboard —
  and so the session links — from other machines requires the OpenCode server
  to listen beyond loopback (`opencode serve --hostname 0.0.0.0`) with its
  port allowed through the firewall.
- **Auto model & timeouts**: agent stages resolve their model as
  `work.model` → (the `"auto"` sentinel: the system picks from the ORDERED
  priority list in `pipeline/meta` / `models` — set on the dashboard's
  Settings page; in-use + availability probes on the stage's server) → the
  server's own default. Timeouts are global per stage
  kind (Settings page): agent stages wait for the MCP report up to
  `pipeline/meta` / `agent_timeout` (unset → 7200s = 2h); shell stages
  (verify/deploy) cap their command at `pipeline/meta` / `shell_timeout`
  (unset → 1800s = 30min). The legacy keys `default_timeout` /
  `default_shell_timeout` are still read as a fallback. A global,
  non-modifiable platform timeout (Aegra's `BG_JOB_TIMEOUT_SECS`, deployment
  config) also caps the whole run — a run exceeding it is killed and escalated
  with a decision point. The stage's prompt comes from `work.prompt` if set,
  otherwise the hardcoded template in `nodes/prompts.py`.
- **Panel evidence**: what each stage shows on the thread page is stored in
  state — implement keeps the agent's final message (`implement_summary`),
  review keeps the reviewers' summary (`review_summary`; the verdict contract
  asks for a verdict line, a free-form report, and the feedback in a
  `# Feedback` section — the panel renders the summary and a "Findings (N)"
  list), pr keeps the PR's GitHub body (`pr_description`,
  shown under the link — a SHORT summary of the plan, not the full plan), and
  verify/deploy keep the command that ran (`verify_command` /
  `deploy_command`, shown as `$ <command>` above the output). A RERUN archives
  the stage's current output into `stage_history` the moment it starts (and
  clears the live field), so the old output is minimized immediately — it never
  lingers as the live output until the new run lands; the node card lists the
  superseded runs collapsed under "previous runs". (The pr stage archives
  nothing: its description is PR metadata, re-fetched on the create path.)
  Each gate panel shows its OWN decision (read from the timeline), so a later
  gate never echoes an earlier gate's. While the pr stage resolves a merge
  conflict, `conflict` is set and the pr panel shows a warning.
- **Permissions**: per-session rulesets in THREE tiers — plan: inspect +
  fetch + rebase only (a catch-all shell deny, no edits); review: read-only
  (shell allowed for `git diff`, edits and the git write verbs denied);
  implement/test: local writes + pushes to the ISSUE BRANCH only (the
  catch-all push deny precedes the branch-specific allows — last match wins;
  `--force-with-lease` allowed after the agent's own rebase/amend); pr:
  tier 2 plus the GitHub CLI (`gh` — it creates/updates the PR). `.env` reads
  denied for plan/review/test (committed tests must never embed secrets).
  The fence is best-effort (patterns match command TEXT); **GitHub branch
  protection on the target branch is the hard backstop**.
- **Git credentials**: **no session ever receives the GitHub token** in a
  command text, URL, or config — the OpenCode servers' git credential helper
  reads `GITHUB_TOKEN` from the server environment (set it when starting each
  server and configure the helper once per server; see
  [§7](ARCHITECTURE.md#7-git--workspace-lifecycle)), and `gh` reads the same
  env. The agents own the git network ops; the pipeline's git is provisioning
  (clone, branch cut, the required publish) + cleanup + the deploy checkout
  sync. Trade-off (accepted for the accidents-not-intent model): any
  shell-capable session could read the env var — a scoped, expiring
  fine-grained token bounds a leak.
- **Sync**: the AGENTS sync — every work prompt opens with "fetch origin and
  rebase the issue branch onto the head of the base", with guardrails
  (never force-push to reconcile, never discard uncommitted work, escalate
  when a commit's purpose is unknowable). Commits a human pushed between
  nodes are picked up by the agent's own fetch.
- **Release flow**: the pr stage's agent first SYNCs the branch so the PR
  merges cleanly — it fetches origin, rebases onto the base branch (the cut
  ref), merges the target branch in, resolves every conflict, and runs the
  full test suite when any code changed — then PUSHES the result and creates
  the PR itself through the GitHub CLI (`gh`; if `gh` is missing the agent
  decides: report the error through the MCP tool, or fall back to the REST
  API with curl), reporting the PR's number/url through `pr_submit`. The gate
  that directly follows the pr stage (gate3) is where shipping is decided:
  approve — the compiler-internal merge node merges via the GitHub API (both
  against the issue's repo, `GitHubClient` takes the repo per call; the
  config stores owner + token only), then the deploy stage runs; skip — the
  PR still merges, the deploy stage never runs (merge, don't deploy). A merge
  that fails on a dirty PR (the target moved between creation and the merge)
  routes back to the pr stage — its session re-syncs the branch and pushes the
  resolution (rebase + merge the target, conflicts resolved there,
  attempt-capped), then escalates with reason `merge_conflict` beyond the cap.
  A resolved conflict is **not** auto-merged: it returns to the gate and is
  re-approved there before the merge retries.
- **Hard failures**: a stage that errors (agent crash, timeout, missing
  config) escalates with `stage_error`; the dashboard's **Retry** action retries
  that node while preserving its attempt count.

The technical detail — the OpenCode client's routes and envelope handling, the
session model, the git/worktree lifecycle, and the per-session permission
rulesets — is in [ARCHITECTURE.md](ARCHITECTURE.md):
[#6 stage execution](ARCHITECTURE.md#6-stage-execution),
[#7 git & workspace lifecycle](ARCHITECTURE.md#7-git--workspace-lifecycle),
[#8 OpenCode integration layer](ARCHITECTURE.md#8-opencode-integration-layer).

## 5b. Pipeline MCP server (agent → system signaling)

Agent stages do NOT report through chat messages — the **pipeline MCP
server** is their primary channel to the system. An agent calls its stage
tool (`pipeline_plan_submit`, `pipeline_implement_submit`,
`pipeline_review_submit`, `pipeline_test_submit`, `pipeline_pr_submit`, or
`pipeline_report_error`), and the node waits for THAT report instead of the
session going idle — an idle main agent that delegated its work to a
background agent is no longer mistaken for a finished stage. The last chat
message is never read as a stage's output; the stage timeout remains the
safety net for an agent that never reports.

The server runs with the stack (`pipeline_mcp` in
`docker-compose.override.yml` — plain `docker compose up -d`) and talks to
the pipeline through the LangGraph store (the bus): nodes register each stage
session before the prompt is sent; the server records the agent's report as a
signal item and pokes the thread's Redis event channel so the waiting node
wakes in milliseconds (no `REDIS_URL` → the node falls back to store
polling). No component calls the pipeline API directly. Stop and Delete ride
the same bus: the dashboard writes the thread's halt marker and a blocked
node bails/ends at once instead of spinning to its stage timeout. A late
`report_error` (after the stage's recorded submit — the signal can no longer
reach a wait) rides the same bus as the thread-level agent-error marker: the
queue worker's housekeeping pass escalates the paused thread to the decision
point (carrying the agent's message) instead of the report being dropped.

### Register it on every OpenCode server (one-time, required)

Every OpenCode server that hosts agent stages (dev, testing, production) must
reach the pipeline MCP server. On each server's machine (with
`PAB_MCP_TOKEN` set in the OpenCode server's environment to the SAME value as
`MCP_AUTH_TOKEN` in the pipeline's `.env`):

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
normalized names (`pipeline_<tool>`). Verify with `opencode mcp list` (status
`connected`). The URL must be reachable FROM the OpenCode server (the stack's
host IP on your LAN/Tailscale when the stack runs in Docker elsewhere); the
host port is `MCP_PORT` (default 2027).

### Failure modes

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

## 6. Dashboard

A Next.js 16 (TypeScript, Tailwind 4) web UI in `dashboard/` — the interactive
layer: issues list with a "needs your attention" section, markdown issue entry
(with a repo picker fed by the settings page's curated selection, base/target
branch inputs — empty = the detected default (main/master) picked at
provisioning, the target is what the PR merges into and what review diffs
against — and a
per-issue pipeline-config picker), thread detail with an issue section (the
first panel, minimized) and the gate card (approve / skip-optional-or-deploy-stage /
reject-with-required-note
— decision UI only; the gated stage's output renders in that stage's own
panel; its "round N" badge counts THIS gate's passes — 1 on first appearance,
+1 per reject of that gate) and live SSE run timeline. Node panels are headed
by their id (kind on
hover), every agent-stage panel carries a link row that opens its OpenCode
session in the server's web UI (plus a Copy-password button for the web UI's
sign-in; the link's host is the URL the dashboard was opened with, so it
works from the machine you reach the dashboard from), the implement and pr panels each show the branch with a "View commits /
View PR on GitHub ↗" link (the pr panel also warns while a merge conflict is
being resolved), node panels keep a rerun's previous outputs collapsed under
"previous runs", and the
verify / deploy panels offer the FULL command output (a store side item under
`pipeline/outputs`, collected across OpenCode's ~64KB output pages; the graph
state keeps only the tail). A pending gate
highlights its panel AND the node it reviews and auto-opens both; when a WORK
node FINISHES (while the page is open) its panel opens exactly once — the user
can minimize it again, and it re-opens on that node's next completion (a thread
visit seeds the existing history without expanding it); the
running node gets an accent highlight; a pipeline
page managing named configs (topology view of the node chain with a per-node
settings drawer — model, prompt override, timeout, commands, a gate's reject
target, and the optional/skip flag — plus an
"Edit JSON" mode, set default, guarded delete, legacy-version migration, and
a config-level loop cap), and a settings page for the infrastructure config
(OpenCode servers per role with workspace + test-connection, GitHub owner/token
with test-connection, the curated repo selection for the issue picker (loaded
with its own timeout — a slow GitHub never blocks the page), and the default
model + node/shell default timeouts with a "load models" list from the dev
server).

The UI follows the Modern Web Guidance skill: native `<dialog>` confirmations
(issue deletion), `popover`-based toasts with `ariaNotify()` announcements,
`<progress>`-based spinners, `:user-invalid` form feedback, container-query
responsive tables, markdown-rendered plans (sanitized with DOMPurify),
system-aware dark mode via `color-scheme` (scrollbars and form controls theme
with the page), and opt-in view transitions / entry animations that respect
reduced motion.

The dashboard's technical detail — the auth proxy, the Aegra streaming proxy,
the SSE client, and the page↔store mapping — is in
[ARCHITECTURE.md](ARCHITECTURE.md#10-dashboard).

### Run it (development)

```sh
cd dashboard
cp .env.local.example .env.local   # set DASHBOARD_PASSWORD
npm install
npm run dev                        # http://localhost:3000
```

`AEGRA_URL` in `.env.local` points the dashboard's proxy at the server
(`http://localhost:2026` locally).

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
that stream responses (SSE included) back. Aegra itself stays open on :2026 for
the CLI/tests (trusted-network tradeoff). The session cookie's `Secure` flag
follows the scheme the request arrived with (override with
`DASHBOARD_COOKIE_SECURE`) — phones and LAN addresses on plain http work out of
the box, because browsers reject `Secure` cookies over http and the login would
silently bounce back to /login.

### Gotchas

- `output: "standalone"` in `next.config.ts` — `next start` does not work with
  it; run `node .next/standalone/server.js` (the Docker image does this).
- The dashboard's SSE client sends `on_disconnect: "continue"` — Aegra defaults
  to *cancelling* the run when the stream client disconnects, which would reset
  the thread out of `interrupted` and block resume. Runs must survive tab
  closes and network drops.

## Verification checklist

```sh
uv run python -c "import aegra_api, langgraph, langgraph_sdk; print('python deps OK')"
uv run aegra version         # aegra-cli + aegra-api versions
opencode mcp list            # aegra-docs + docs-langchain connected
npx skills list              # aegra + langchain-build-agent, project scope
```

In an OpenCode session: ask it to look up Aegra docs or LangGraph semantics (the MCP tools should answer) or mention a topic such as human-in-the-loop — the `aegra` or `langchain-build-agent` skill should be offered automatically.
