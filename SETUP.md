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

## 5. Config-driven pipeline

The pipeline is **data, not code**. `src/plan_approve_build/graph.py` is an
Aegra *factory graph*: per request it loads a `PipelineConfig` (JSON) from the
Aegra store, compiles it with `compiler.py`, and runs it.

Store layout (namespace → key):

| Namespace | Key | Content |
| --- | --- | --- |
| `pipeline/configs` | `<name>` | a `PipelineConfig` JSON (carries its `name`) |
| `pipeline/meta` | `default` | `{"name": "<config>"}` pointer |
| `pipeline/meta` | `default_model` | `{"model": "provider/model-id"}` — used when a stage's `work.model` is unset |
| `pipeline/meta` | `default_timeout` | `{"seconds": n}` — default wait cap for agent stages whose `work.timeout` is unset |
| `pipeline/meta` | `default_shell_timeout` | `{"seconds": n}` — default command timeout for shell stages (verify/deploy) whose `work.timeout` is unset |
| `pipeline/meta` | `repos` | `{"names": [...]}` — the repos curated on Settings → Issue picker repos; the new-issue page reads only this selection (no repo APIs there) |
| `pipeline/meta` | `models` | `{"models": ["provider/model-id", ...]}` — the models curated on Settings → Issue model picker; the gate + escalation cards' model pickers read only this list (the settings page is the only place that calls the model API) |
| `pipeline/outputs` | `<thread_id>` → `<stage_id>` | a shell stage's FULL command output `{"stage", "command", "exit", "output", "truncated", "chars"}` (best-effort side item; the graph state keeps only the truncated tail — the dashboard's "view full output" reads this back). OpenCode's shell-output API returns ~64KB pages; the client follows its `cursor` to collect the complete output (collection cap 4MB, store cap ~2MB with a `truncated` marker) |
| `pipeline/sessions` | `<thread_id>` → `<stage_key>` | `{"session", "role"}` — the session id an agent stage created, recorded the moment it exists so the Stop button can interrupt a session whose run was cancelled before the id reached the graph state (and so the issue page can link the stage's session in the OpenCode web UI) |
| `pipeline/pins` | `<thread_id>` | `{"name", "config"}` — name + snapshot, pinned on a thread's first RUN (never on state reads/updates) |
| `pipeline/servers` | `dev` / `test` / `production` | OpenCode server: `{"url", "password", "workspace"}` — the workspace is the folder repos live in; an issue picks its repo from it (legacy `repo_directory` still reads as the workspace) |
| `pipeline/github` | `config` | `{"owner", "token"}` — the release flow (PR merge, conflict checks); the repo is an issue property, passed per call |

Legacy (version-number era) entries are still read: `pipeline/versions` (`v{n}`),
`pipeline/meta.latest` (`{"version": n}`), and pins with a `version` field. The
dashboard offers a one-shot migration (copy each `v{n}` to a named config,
repoint pins, set `default`); old pins keep resolving either way.

Rules:

- **Empty store → built-in baseline** (`DEFAULT_PIPELINE_CONFIG`, named `base`:
  the full README pipeline — `plan → gate1 → implement → verify → review →
  gate2 → test → gate3 → pr → gate4 (release) → deploy`, with `test` marked
  optional — gate 2 can skip it, and its gate, straight to pr).
- **Config pinning**: each thread pins its resolved config (name + snapshot) on
  its first RUN, so config edits never change an in-flight/paused thread's graph
  — checkpoints stay consistent across resumes. The new-issue page can pin a
  thread to a specific named config before its first run. The factory writes
  pins ONLY for real runs (`threads.create_run`) — a state read/update
  (`threads.read` / `threads.update`, which the dashboard polls) resolves the
  config for topology but never (re-)creates a pin, so a pin removed by a
  delete never springs back to the default.
- **Stage kinds** (fixed enum, near-linear topology): `plan`, `implement`,
  `review`, `test`, `pr` (OpenCode agent stages), `verify`, `deploy` (shell
  command stages — CI and deployment, no agent), `gate` (interrupt +
  approve/reject-with-note/escalate — manual rejects are unlimited), and
  `escalated` (terminal). A gate's reject bounces to the configured
  `gate.reject_target` stage; unset, it falls back to the nearest preceding
  **implement** stage — the fix belongs in the code, so gate 2 re-runs
  implement → CI → review → gate 2, not review; a gate with no implement
  before it, like gate 1, re-plans. The reject note rides on two channels: it
  feeds the bounced stage (implement) AND — on a separate `gate_note` field,
  because implement consumes and clears `feedback` first — the **review**
  stage, so the reviewers check the human's concern is addressed in the diff.
  The note persists until the gate is re-approved (every review round of the
  loop sees it), then clears. Work stages can be marked
  `optional: true`: the gate directly before such a stage offers a `skip`
  action that jumps past the stage **and** the gate that reviews it, on to the
  next work stage (gate 2 → skip test → straight to pr). A gate with
  `release: true` is the ship-it gate: its approve actions are
  `merge` / `merge_and_deploy`, it must be preceded by a `pr` stage and
  followed by a `deploy` stage; only one per pipeline.
  Automatic loops (CI red / review findings → implement, merge conflict → pr)
  are capped (3 rounds by default; override per config with `max_rounds`) and
  then escalate. Escalation hands the
  issue to the built-in decision point: continue (retry the triggering
  node/gate with a FRESH bounce budget (the cap that triggered the escalation
  never re-fires on the retry's first bounce), optionally a model override
  (rewrites the thread's pinned config; reused sessions are recreated on the
  new model — OpenCode pins a session's model at creation) and feedback
  (written to state.feedback for the retry), restart (full reset), restart
  with a rewritten issue, or cancel
  (`cancelled` status, history kept). A running WORK stage also carries a
  **Stop** button (two-step confirm): it cancels the in-flight run, then
  starts a `Command(update={stop_request: <stage>})` run — a Command update
  RESUMES the run's pending task with the update applied (plain input would
  restart from the first stage). The resumed node sees the flag and bails
  before any work — interrupting its OpenCode session(s) — escalating with
  reason `stopped` at the same decision point, so the human still chooses
  continue / restart / cancel. Because cancelling a run kills the waiting
  coroutine before the node can commit its session id to the graph state,
  every agent stage ALSO records its session id in the store the moment it
  is created (`pipeline/sessions/<thread_id>` -> `<stage_key>`); the stop
  reads both, so a session orphaned by a mid-run cancel is still interrupted
  (the agent stops working, it does not keep editing files). A stop flag
  naming a different stage (a stop that raced past its node) is cleared by
  the next work node, never firing on an unrelated retry. Config validation lives in
  `pipeline_schema.py` (pydantic); invalid configs fail the run loudly.
- **Work settings**: work stages take an optional `work` object — `model`
  (`"provider/model-id"`; unset = the default model, then the server default),
  `prompt` (agent stages: override the hardcoded prompt template — variables
  like `{issue}`/`{branch}` still interpolate; dropping a contract variable
  changes what the agent sees), `command` (verify/deploy/test), `cwd`,
  `timeout` (all work stages — agent wait cap / shell command timeout),
  `reviewers` (review), `server` (`testing`/`production`, deploy target),
  `base` (pr). Only the fields valid for the stage's kind are allowed.
  Config-level `max_rounds` overrides the 3-round cap on the automatic loops.
- Configs are edited on the dashboard's `/pipeline` page: a **topology view**
  (the node chain — add/remove/reorder, click a node for its settings drawer)
  plus an "Edit JSON" mode for everything else (store API `PUT /store/items`
  works too). The config named `base` is a **read-only baseline** — the README
  pipeline: view-only topology and JSON, no edit/delete controls;
  **Duplicate** creates an editable copy to customize. Deleting is guarded:
  the default config can't be deleted. When live threads are pinned to the
  config, the delete popup lists them (click one to open its thread page) and
  confirms that deleting **cancels** those threads (active run stopped, status
  `cancelled`); every pinned thread is unpinned either way. Finished
  (`done`/`cancelled`) pins are not listed — they're just unpinned. The
  new-issue page's config selector lists the named configs (the default
  marked) and pre-selects it — no placeholder option.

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
  (`issue/<slug-from-title>`, thread-suffixed on collision) and its worktree
  on the dev server; every dev stage reuses them, and the branch is pushed
  best-effort. The **test stage gets its own worktree on the testing server**
  (fetched from origin, already on the issue branch) so two issues on the same
  repo never share a checkout; the agent boots from it on a free port.
  Fresh clones have no OpenCode project registration (there is no register
  API), so their worktrees are plain `git worktree add` under
  `<workspace>/.worktrees/` — sessions don't need registration, only the
  worktree API does.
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
- **Default model & timeouts**: agent stages resolve their model as
  `work.model` → `pipeline/meta` / `default_model` (set on the dashboard's
  Settings page) → the server's own default. Timeouts resolve per kind:
  agent stages `work.timeout` → `pipeline/meta` / `default_timeout` → the
  client's 1800s cap; shell stages (verify/deploy) `work.timeout` →
  `pipeline/meta` / `default_shell_timeout` → 600s. The stage's prompt comes
  from `work.prompt` if set, otherwise the hardcoded template in
  `nodes/prompts.py`.
- **Panel evidence**: what each stage shows on the thread page is stored in
  state — implement keeps the agent's final message (`implement_summary`),
  review keeps the reviewers' summary (`review_summary`; the verdict contract
  asks for a verdict line then structured `## Reviewed` / `## Conclusion`
  sections, with findings as tagged `- ` lines — the panel renders the summary
  and a "Findings (N)" list), pr keeps the PR's GitHub body (`pr_description`,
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
- **Permissions**: per-session rulesets — reviewers are read-only (edits and
  shell denied), plan/test deny edits, `.env` reads denied for read-only
  stages. The GitHub token reaches the PR agent via the session environment
  (`PUT /api/session/{id}/environment`), never in prompt text.
- **Release flow**: the pr stage's agent creates the PR (pipeline finds it
  deterministically by branch); the compiler-internal merge node merges via
  the GitHub API — both against the issue's repo (`GitHubClient` takes the
  repo per call; the config stores owner + token only). A dirty PR (conflicts)
  routes back to the pr stage — its
  session resolves the conflicts — round-capped, then escalating with reason
  `merge_conflict`. A resolved conflict is **not** auto-merged: it returns to
  the release gate and is re-approved there (merge / merge & deploy) before
  the merge retries. The issue branch is created from the freshly fetched
  `origin/<base>` ref, so it never starts from a stale local base.
- **Hard failures**: a stage that errors (agent crash, timeout, missing
  config) escalates with `stage_error`; "continue" retries that node.

## 6. Dashboard

A Next.js 16 (TypeScript, Tailwind 4) web UI in `dashboard/` — the interactive
layer: issues list with a "needs your attention" section, markdown issue entry
(with a repo picker fed by the settings page's curated selection + a
per-issue pipeline-config picker), thread detail with an issue section (the
first panel, minimized) and the gate card (approve / skip-optional-stage /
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