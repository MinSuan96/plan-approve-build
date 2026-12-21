# plan-approve-build

> A coding-agent pipeline where you write an issue, the agent proposes a plan, you approve at three gates — the plan, a clean review, and the ship — while CI and review loop automatically on a sandboxed branch, and the PR opens with the proof attached.

## What this is

You describe a change as an issue. The agent proposes a plan. You approve it, or reject it with a note — choosing which node to go back to — and it tries again. Only then does it write code, in a disposable sandbox on its own branch. CI then runs, the live-test stage boots the system on a dedicated VM — integration-testing it and committing the live tests it writes so future runs inherit them — and one or more read-only reviewers check the diff with the test report as evidence. Red CI, failed checks and review findings bounce back to implementation automatically for up to three automatic retry rounds; a failure beyond that cap (round 4 by default) lands an escalation on you. You step in three times: the plan, the clean review, and the ship — at the last gate you decide whether the change deploys to the live system: approve merges the PR and deploys it, skip merges the PR but skips the deploy. Each PR carries the plan, the diff, and the proof, so you approve evidence, not claims.

## The pipeline in one diagram

```diagram
You write an issue — it lands as a DRAFT (nothing runs yet)
      │  press Start → it joins the FIFO queue → the dispatcher
      │  starts it when a slot frees (Settings → concurrency, default 1)
      ▼
PLAN: agent reads the issue and writes a plan
      ▼
⏸ GATE 1 — approve the plan, or reject with feedback + a node you choose ↺
      ▼
IMPLEMENT: agent implements it in a sandbox, on its own branch
      ▼
VERIFY: CI/CD runs — no agent            fail ↺ implement (through round 3)
      ▼
TEST: agent boots the system on VM B —  fail ↺ implement (through round 3)
      │  integration & regression tests, authors live tests
      ▼
REVIEW: read-only agents check the diff with the test report as evidence;
      │  findings ↺ implement (through round 3)
      ▼
⏸ GATE 2 — approve the clean review, or disapprove with feedback + a node ↺
      ▼
PR: agent syncs the branch, pushes, opens the PR (plan + diff + evidence)
      ▼
⏸ GATE 3 — approve: merge + deploy · skip: merge, don't deploy ·
      │        disapprove: feedback + a node you choose ↺
      ▼
Merged + deployed — or skipped: merged, nothing deployed

Beyond any automatic round cap → an ESCALATION lands on you:
retry / restart / rewrite & restart / mark done / cancel
```

The full narrative — every loop, gate behavior, and failure path — is in the
[architecture doc](docs/architecture.md).

## Where do I go?

| I want to… | Go to |
| --- | --- |
| **Set up the environment** — Python (uv), OpenCode config, MCP servers (docs, Playwright, pipeline, CodeGraph), agent skills | [docs/setup.md](docs/setup.md) §1–§3 |
| **Run the system** — dev server, queue worker, dashboard, full compose stack | [docs/setup.md](docs/setup.md) §4, §8–§9 |
| **Run the tests** — unit, live/integration; what each suite needs | [docs/setup.md](docs/setup.md) §5–§6, [docs/architecture.md §12](docs/architecture.md#12-testing-strategy) |
| **Configure the servers** — dev / testing / production roles, GitHub credentials, per-server one-time ops | [docs/setup.md](docs/setup.md) §7, [docs/architecture.md §8](docs/architecture.md#8-opencode-integration-layer) |
| **Understand how it works** — components, request path, the issue queue | [docs/architecture.md §1](docs/architecture.md#1-system-overview) |
| …config resolution & pinning (why edits never disturb in-flight issues) | [docs/architecture.md §2](docs/architecture.md#2-entry-point--config-resolution) |
| …the config schema (stage kinds, gates, validation, the `base` pipeline) | [docs/architecture.md §3](docs/architecture.md#3-pipeline-config-schema) |
| …the compiler & routing (loops, round caps, escalation) | [docs/architecture.md §4](docs/architecture.md#4-the-compiler--routing) |
| …state (the issue's dossier, the two note channels) | [docs/architecture.md §5](docs/architecture.md#5-state) |
| …stage execution (the work-node contract, per-kind executors) | [docs/architecture.md §6](docs/architecture.md#6-stage-execution) |
| …the MCP signal bus (how agents report; stops & deletes) | [docs/architecture.md §6 — the reporting contract](docs/architecture.md#the-reporting-contract-the-mcp-signal-bus) |
| …git & workspace lifecycle (branches, worktrees, permissions, security) | [docs/architecture.md §7](docs/architecture.md#7-git--workspace-lifecycle) |
| …the OpenCode integration layer (clients, prompts, MCP server) | [docs/architecture.md §8](docs/architecture.md#8-opencode-integration-layer) |
| …where everything lives in the store | [docs/architecture.md §9](docs/architecture.md#9-store-layout) |
| …the dashboard (auth proxy, SSE, page ↔ store mapping) | [docs/architecture.md §10](docs/architecture.md#10-dashboard) |
| …deployment (containers, env vars) | [docs/architecture.md §11](docs/architecture.md#11-interfaces--deployment) |
| **Read the orchestration engine code** | [`src/plan_approve_build/`](src/plan_approve_build/) — [`graph.py`](src/plan_approve_build/graph.py) (factory entrypoint), [`compiler.py`](src/plan_approve_build/compiler.py) (config → StateGraph), [`pipeline_schema.py`](src/plan_approve_build/pipeline_schema.py) (the config schema), [`state.py`](src/plan_approve_build/state.py), [`nodes/`](src/plan_approve_build/nodes/) (per-kind executors + prompts), [`opencode/`](src/plan_approve_build/opencode/) (OpenCode/GitHub clients), [`queue_worker.py`](src/plan_approve_build/queue_worker.py) (FIFO dispatcher), [`mcp_server.py`](src/plan_approve_build/mcp_server.py) + [`mcp_signals.py`](src/plan_approve_build/mcp_signals.py) (the agent→system signal bus) — full map in [docs/architecture.md — Source map](docs/architecture.md#source-map) |
| **Work on the web UI** | [`dashboard/`](dashboard/) — a Next.js 16 app; its own [dashboard/README.md](dashboard/README.md) covers running it, [docs/architecture.md §10](docs/architecture.md#10-dashboard) the internals |
| **Read or extend the tests** | [`tests/`](tests/) — unit suite (mock transports, server-free) + [`tests/live/`](tests/live/) (real stack, opt-in gate); how to run them: [docs/setup.md §5–§6](docs/setup.md) |
| **See what's planned next** — roadmap / follow-up ideas | [docs/todo/](docs/todo/) |
| **Read incident reports** | [docs/report/](docs/report/) |
| **Agent conventions** (CodeGraph usage, Next.js rules, mobile rules) | root [AGENTS.md](AGENTS.md) and [dashboard/AGENTS.md](dashboard/AGENTS.md) — these stay at their locations by tooling requirement: OpenCode auto-loads the root `AGENTS.md` into every session, and `dashboard/AGENTS.md` is regenerated by `next dev` |

## Doc conventions

Every technical section in this doc set is paired two ways:

- **High level** — a plain-language "what & why" a human can read in one pass
  (the "In plain language" / "Why" intros).
- **In depth** — the machine-readable part: exact field names, file paths,
  commands, store namespaces, config JSON (the tables and "Details" sections).

The entry points are [docs/setup.md](docs/setup.md) (how to get it running)
and [docs/architecture.md](docs/architecture.md) (how it works); the root
`README.md` you are reading is the router between them, the code, and the
`docs/` folders.

# Reference

1. https://claude.dev/blog/solving-code-review-at-anthropic/
2. https://claude.dev/blog/how-the-claude-code-team-thinks-about-verification/
3. https://docs.aegra.dev/introduction
4. https://opencode.ai/docs
5. https://docs.e2b.dev/
