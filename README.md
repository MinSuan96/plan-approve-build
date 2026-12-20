# plan-approve-build

> A coding-agent pipeline where you write an issue, the agent proposes a plan, you approve at three gates — the plan, a clean review, and the ship — while CI and review loop automatically on a sandboxed branch, and the PR opens with the proof attached.

## What this is

You describe a change as an issue. The agent proposes a plan. You approve it, or reject it with a note — choosing which node to go back to — and it tries again. Only then does it write code, in a disposable sandbox on its own branch. CI then runs, the live-test stage boots the system on a dedicated VM — integration-testing it and committing the live tests it writes so future runs inherit them — and one or more read-only reviewers check the diff with the test report as evidence. Red CI, failed checks and review findings bounce back to implementation automatically for up to three automatic retry rounds; a failure beyond that cap (round 4 by default) lands an escalation on you. You step in three times: the plan, the clean review, and the ship — at the last gate you decide whether the change deploys to the live system: approve merges the PR and deploys it, skip merges the PR but skips the deploy. Each PR carries the plan, the diff, and the proof, so you approve evidence, not claims.

## High-level architecture

```diagram
  You write an issue — it lands as a DRAFT (nothing runs yet)
        │
        ▼  you press Start — it joins the FIFO queue; the dispatcher
        ▼  starts it when a slot frees (Settings → concurrency, default 1)
  Plan: agent reads it and writes a PLAN
        │
        ▼
  ⏸  YOUR GATE 1 — approve the plan, or reject with feedback + a node you
        │        choose ↺
        │
        ▼
  Implement: agent implements it in a sandbox, on its own branch
        │
        ▼
  Verification: CI/CD runs — no agent
        │        fail ↺ old build session, error appended (through round 3)
        ▼
  Testing: agent boots the system on VM B — integration & regression tests
        │        fail ↺ old build session with the failed checks + error codes (through round 3)
        ▼
  Review: read-only agents check the diff with the test report as evidence;
        │        findings land in a # Feedback section
        │        any finding ↺ old build session with findings → CI → test → old review session (through round 3)
        ▼
  ⏸  YOUR GATE 2 — approve, or disapprove with feedback + a node you choose
        │        ↺ (e.g. the old build session)
        ▼
  Pull request: with plan + diff + evidence
        │
        ▼
  ⏸  YOUR GATE 3 — approve (merge + deploy), skip (merge the PR but
        │        don't deploy), or disapprove with feedback + a node you
        │        choose ↺
        ▼
  Merged + deployed — or skipped: merged, nothing deployed
```

## How it works

Technical details — graph, state, routing, OpenCode integration: see [ARCHITECTURE.md](ARCHITECTURE.md).

- **Orchestration — Aegra**: one thread per issue. Aegra is an open-source (Apache 2.0), self-hosted Agent Protocol server that runs LangGraph graphs with the same SDK and APIs as LangSmith Deployments — no license key, no vendor lock-in. Gates pause with `interrupt()` and checkpoint to PostgreSQL (Redis-backed job queue with lease-based crash recovery) — days-long waits and restarts resume exactly where the issue stopped. Automatic loops allow three retry rounds and escalate on a failure beyond that cap (round 4 by default).
- **Pipeline is data**: the graph is compiled per run from a named JSON `PipelineConfig` (stage kinds, gate settings) stored in Aegra's store, with one config marked as the default. Each issue picks a config (or follows the default) **and a repo** — repos live in each server's *workspace*; the picker offers the repos curated on the settings page, and a not-yet-cloned one is cloned into the workspace on first use, so which repo an issue works on is an issue property, not a server property. Each thread pins its resolved config, so edits never disturb in-flight issues. The pipeline is constrained on purpose — a fixed stage-kind enum and near-linear topology, not a general workflow DSL.
- **Dashboard**: a Next.js web UI (compose service, port 3000) — write issues in markdown (picking the repo and the pipeline config per issue); submitting **drafts** the issue — nothing runs, and no branch/worktree is cut, until you press **Start** on its thread page, which **queues** it: a FIFO dispatcher (the queue worker) starts queued issues oldest-start-first, as many as the Settings-page **concurrency** allows (default 1 — strictly serial; an issue holds its slot until it's done or cancelled, gate pauses included). Then watch runs live over SSE, get toasts when nodes finish or issues need your attention, approve/reject/escalate gates (a reject without a note — or without a destination node you choose — is impossible), at the deploy gate approve (merge + deploy) or skip (don't ship — the PR stays open), decide at escalation (retry / restart / rewrite & restart / mark done / cancel), see a "needs your attention" list, and manage the queue from the same `/issues` page (Holding a slot, Waiting in queue, and Not in queue sections; every waiting issue shows rank, repo, config and enqueued time; **Stop queue / Start queue** pauses or resumes the dispatcher; start an item now or remove items — individually or in bulk — back to draft; one filter toolbar covers repo, status, pipeline config and title search). `/queue` remains only a compatibility redirect to `/issues#waiting`, and manage the infrastructure from two pages: `/pipeline` (named configs as a node chain — reorder/add/remove nodes, a per-node settings drawer for model/prompt/commands, an "Edit JSON" mode, a config-level loop cap, set default, guarded delete) and `/settings` (OpenCode servers per role with workspace + GitHub owner/token, each with a test-connection button, per-repo testing/verification/deployment command overrides, the queue concurrency, and the auto model priority list + the agent/shell timeout defaults). The browser talks only to the dashboard, which proxies Aegra behind a single-password login.
- **Engine — OpenCode**: each stage runs against an OpenCode server over its HTTP API — plan/implement/verify/review/pr on the development server, test on the testing server, deploy on its configured target (testing or production). Agents report through the **pipeline MCP server** (a compose service): each stage ends by calling its report tool (`pipeline_plan_submit`, `pipeline_review_submit`, …) — the last chat message is never read as a stage's result, so an agent that delegates work to a background agent and goes idle is not mistaken for a finished stage (the stage waits to its timeout and escalates instead). Each stage opens a fresh session against the issue's worktree (branch `issue/<slug>-<number>` — a deterministic name carrying the issue number, created via the worktree API); retries resume the *old* session — the same agent remembers what it already did, with the feedback or error appended as new input — and that holds for escalation retries too (a hard failure or a stop you escalated: the failed attempt's session is recovered from the pipeline's session tracking, since a failed run never committed it). A retry injects only the feedback, never the full task brief again. One exception: when the OpenCode server/session itself is the broken component, the escalation's **retry** action retries the agent stage in a **new** session (the old one may be wedged); every other retry re-runs the whole node with the error as feedback. Reviewers are read-only by session permission rules. **The agents own the git ops**: they fetch, sync, commit, push, and (for the pr stage) create the PR through the GitHub CLI — authenticating through each OpenCode server's git credential helper (the server's `GITHUB_TOKEN` env), so no session ever holds the token in a command text, URL, or config. The pipeline's git role is provisioning and cleanup only: clone, cut the worktree + issue branch (published to origin immediately, so any topology finds it), and the end-of-issue branch/worktree cleanup. What each agent may run is fenced by per-session permission rules (three tiers: plan inspect/fetch/rebase only; implement/test push to the issue branch only; pr additionally gets the GitHub CLI), with GitHub branch protection as the hard backstop.
- **The release flow**: the pr-stage agent syncs the branch so the PR merges cleanly — it fetches origin, rebases onto the base branch (where the issue branch was cut from), merges the target branch in, resolves every conflict, runs the full test suite when any code changed — then pushes the result and opens the PR itself through the GitHub CLI (`gh`), reporting the PR's number and URL back through the pipeline MCP server. At gate 3 you decide whether it deploys. Approve: the pipeline merges the PR (GitHub API — deterministic, not an agent), then syncs the target server's checkout to the latest code on the target branch (fetch + fast-forward, diverged checkouts escalate) and runs the deploy command there. Skip: the PR still merges, but the deploy stage never runs (merge, don't deploy). If the merge fails because the PR is dirty (the target moved between PR creation and the merge), the pipeline bounces back to the pr stage — its session re-syncs the branch and pushes the resolution (rebase + merge the target, conflicts resolved there, attempt-capped), the gate re-approves, and the merge retries; failures beyond the cap escalate. A deploy that recreates the orchestrator's own container (PAB deploying itself) is survivable: the re-enqueued run recovers the finished command's result instead of deploying twice.
- **Every rejection has feedback — and a destination you choose**: a gate can never be answered "no" without a note, and never without a destination: at reject time you pick which node the issue goes back to (any node before the gate — the pipeline is linear, so a rejection is a loop back). The note is what the resumed agent runs on. A retry never re-briefs: the session already carries the full task, so it gets a short continuation with just the note (or the CI error / findings).
- **Verification is plain CI/CD today**: no agent — exit code and raw output are the evidence. An agent verification skill can be added after CI/CD later to make verification rounds more robust.
- **Review is read-only, and may be several reviewers**: `edit: deny` — multiple review agents can run and discuss before anything returns, so implementation gets what they agree truly matters, not one agent's raw list. Found problems bounce back automatically, no gate; you see only a clean review. Each review states what changed and what was reviewed. Safety is structural: edits denied and git write verbs fenced by session permission rules (no token ever appears in a command text, URL, or config — the servers' credential helper authenticates), access scoped to the issue's worktree, and only the orchestrator answers permission requests.
- **Disapproving sends the issue where YOU choose**: a rejection carries a note AND a destination — any node before the gate. Pick implementation and your note joins the old build session as feedback and the loop runs implement → CI → test → review → gate 2 again — the same machinery as the automatic findings loop (the natural choice: re-reviewing unchanged code would change nothing, so the fix belongs in the code); pick review and the reviewers re-review with your note as their prompt. The reviewers get your note regardless of the chosen target (on a separate channel that survives the implement stage consuming it), so they check your concern specifically in the diff, not just the plan. Open question: whether human-initiated loops count toward the three-round cap (each round burns CI + review compute), unlike gate-1 rejects, which are unlimited and free.
- **Sandbox — three persistent VMs**: VM A runs the pipeline (orchestrator, OpenCode server, one disposable worktree per issue × repo — the worktree is removed when an issue ends (done, cancelled, or failed) or is deleted from the dashboard, so nothing accumulates; the issue branch goes too on cancel/failed — the merged PR is the record — but **done keeps the branch** (the work may still be wanted, and the dashboard's PR panel renders it)). VM B is the testing box: an agent boots the committed branch and integration-tests it (regression probes around the diff; UI flows via Playwright MCP) — its report rides into the review stage as evidence, and you can read it on the node card — the test environment is ephemeral: the agent tears everything it booted down before reporting, and nothing is left running on VM B. VM C is the live system — it receives code only via the deploy stage behind GATE 3 (approve merges the PR and deploys; skip ships nothing).
- **Noted alternative — E2B**: the orchestrator spins up an isolated VM per issue from a prebuilt template and pauses it at each gate (filesystem and memory survive; resume ~1s). True OS-level isolation; the adapter boundary means it can swap in later.

## Development setup

Python project managed with [uv](https://docs.astral.sh/uv/), developed with OpenCode. Environment setup — dependencies, the Aegra documentation MCP server, and the Aegra agent skill — is documented in [SETUP.md](SETUP.md).

# Reference

1. https://claude.dev/blog/solving-code-review-at-anthropic/
2. https://claude.dev/blog/how-the-claude-code-team-thinks-about-verification/
3. https://docs.aegra.dev/introduction
4. https://opencode.ai/docs
5. https://docs.e2b.dev/
