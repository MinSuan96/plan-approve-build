# TODO — agents handle the GitHub network ops

Let the agents do the remaining GitHub network operations themselves — instead
of the pipeline holding a token and performing them server-side.

## Why (high level)

The pipeline's stated philosophy is that **the agents own the git ops**: they
fetch, sync, commit, push, resolve conflicts, and create the PR through the
GitHub CLI — authenticating through each OpenCode server's git credential
helper, so no session ever holds the token in a command text, URL, or config
([../architecture.md §7](../architecture.md#agent-owned-git-ops),
[§7 — security posture](../architecture.md#security-posture--trade-offs)).
One residue contradicts the philosophy: the pipeline itself still holds a
GitHub token (store `pipeline/github` → `{owner, token}`) and performs the
release flow's network writes server-side — the PR **merge** at gate 3, the PR
**close** on the cancel path, and the mergeability checks around them. Every
credential the pipeline holds is a credential that must be stored, rotated,
and trusted; moving these last network ops to the agents (which already
authenticate without the pipeline) shrinks that surface to zero — or to a
single, policy-enforcing proxy.

## Current state (what the pipeline does with the token today)

- **`GitHubClient`** (`src/plan_approve_build/opencode/github.py`) — Bearer-token
  REST client, repo passed per call: `POST /pulls` (create — mostly historical
  now; the pr-stage agent creates the PR via `gh`), `GET /pulls/{n}` (PR state),
  `PATCH /pulls/{n}` (edit the body; `state: closed` — the cancel cleanup),
  `PUT /pulls/{n}/merge` (merge commit/squash/rebase; 405/409 with a conflict
  message → `MergeConflictError`), `GET /pulls` (find by head branch).
  `mergeable_state` polls until GitHub's async mergeability computation settles
  (≤ 60s).
- **The merge node** (`nodes/merge.py`, compiler-internal at the pr gate) —
  checks `mergeable_state` (an already-merged PR IS the merged outcome —
  crash recovery; dirty → conflict path), then merges. The conflict path is
  the only bounce: `merge_outcome: "conflict"` → the pr stage re-syncs the
  branch in its session → the gate RE-APPROVES → the merge retries; beyond the
  round cap → escalation (`merge_conflict`). The merge node's own hard
  failures escalate with `node="merge"` — the escalation router retries the
  MERGE op itself (idempotent: the already-merged check leads), never a whole
  stage.
- **The cancel path** (`nodes/escalation.py` + the dashboard's delete routes) —
  cancel is the ONE path that disposes of a PR: after force-stopping every
  session and deleting the branch family, it CLOSES the issue's open PR
  (`close_pull` — GitHub has no PR delete; best-effort, the outcome rides the
  timeline).
- **The token's blast radius today**: merge + close + body-edit + reads, held
  in the store, used only server-side. (The pr-stage agent's `gh` calls use
  the OpenCode server's `GITHUB_TOKEN` env via the credential helper — a
  different credential, on a different machine, already agent-owned.)

## Sketch — three shapes, in increasing ambition

### A. Direct in-session (gh / curl, no pipeline token for writes)

The pr-stage session already holds tier-3 permissions (`gh` allowed). At gate
3, instead of the merge node calling the API, the pipeline sends a short
**merge prompt** into the issue's pr session ("the gate approved; run
`gh pr merge <n> --<method>`; report the outcome through
`pipeline_*_submit`"), and the agent executes it. The agent's `gh` authenticates
through the server's credential helper — the pipeline never touches the token
for the write.

- Pros: zero new infrastructure; maximal alignment with "agents own the git
  ops"; the agent can report a refused merge (branch protection, checks red)
  in its own words.
- Cons: the merge stops being a deterministic button — an agent timeout or a
  wedged session at the moment of shipping is a new failure mode at the most
  sensitive point of the flow; the merge METHOD (merge commit/squash/rebase)
  must still be pinned by the pipeline (config or gate decision), not chosen
  by the agent; crash recovery ("never merge twice") still needs a state
  check, which needs READ access — i.e. the pipeline keeps a read-scoped
  credential anyway.

### B. Token-injecting proxy (the §7 hardening list's own suggestion)

A small proxy service (compose service, next to `pipeline_mcp`) that the
agents call INSTEAD of github.com for the release-flow writes: the agent runs
`curl`/`gh api` against the proxy's URL; the proxy injects the `Authorization`
header from its own env and enforces a POLICY — e.g. `PUT .../merge` only on
the issue's open PR, `PATCH .../pulls/{n}` with `state: closed` only, nothing
else passes. The token lives in exactly one process, auditable and rotatable
in one place; no session ever sees it (the §7 posture holds), and the ops are
still deterministic (the proxy enforces the exact call — the agent is the
caller, not the decider).

- Pros: keeps determinism AND removes the pipeline's token; policy is
  machine-enforced (already-merged → idempotent success; wrong PR → refused);
  the cancel path can use it too IF a caller exists (see constraints); this is
  literally the "token-injecting git proxy" listed under §7's hardening
  options.
- Cons: one more service to run/monitor; the proxy becomes a release-flow
  single point of failure (mitigation: it only serves the merge/close moments,
  not the hot path); `gh`'s API-base override is clunkier than raw `curl`
  against a proxy (the prompt would say "curl the proxy", or map the hostname).

### C. Hybrid (recommended starting point)

The pipeline keeps the READS (mergeability poll, already-merged check, find-
by-branch — a read-only token or GitHub's public read for OSS repos), and the
WRITES (merge, close, body-edit) move to the agents via shape A or B. The
merge node stays a node — it just delegates the write and verifies the result
through its existing `GET /pulls/{n}` check. This preserves every invariant
below while removing the write-scoped credential from the pipeline's store.

## Constraints to respect (whatever shape wins)

1. **Merge determinism**: gate 3's approve is one button today. The merge
   method, the target, and the "GitHub's mergeability is the verdict of
   record" rule ([§6 — merge](../architecture.md#per-kind-executors)) must not
   become agent judgment. An agent-mediated merge is acceptable only where the
   CALL is pinned (exact PR, exact method) and the RESULT is verified by the
   node's own state check.
2. **Crash-recovery idempotency**: the already-merged check leads — a retried
   merge op must never double-merge, and the escalation router's "retry the
   merge itself" path must stay meaningful. Whoever performs the write must
   answer "is it merged?" cheaply and truthfully.
3. **The cancel path's PR closure**: cancel is dashboard-driven and
   force-stops every session FIRST — there is often NO agent session left to
   delegate the close to. Either the close stays pipeline-side (a
   close-only-scoped credential), or the proxy (shape B) serves it with no
   session at all (the dashboard posts to the proxy directly), or a short-lived
   session is spawned just to close. The first is the honest default.
4. **Branch protection remains the hard backstop** — unchanged by any of this;
   a refused merge (checks red, protection) must surface as the existing
   conflict/escalation paths, not as a new error class.
5. **No token in a command text, URL, or config** — the §7 posture applies to
   the agents unchanged; shape B satisfies it structurally, shape A inherits
   it from the credential helper.

## Files involved

`src/plan_approve_build/opencode/github.py` (the client whose writes move),
`nodes/merge.py` (delegate + verify), `nodes/escalation.py` (cancel close),
`nodes/pr.py` (the merge prompt, if shape A), `opencode/services.py` (the
github config's fate), `nodes/prompts.py` (merge/close instructions), the new
proxy (shape B: a new module or service + `docker-compose.override.yml`),
`mcp_signals.py`/`mcp_server.py` (if the outcome rides a report tool),
dashboard (the merge node's panel wording), `tests/test_graph.py` (the
release-flow crash-recovery tests must keep passing — they pin exactly these
invariants), live suite.

## Open questions

- Shape: start with C (reads stay), choose A or B for the writes? (A is
  cheaper to try, B is the stronger posture; B also serves the cancel path
  without a session.)
- Where does the proxy's token come from — env (ops-managed, like the OpenCode
  servers' `GITHUB_TOKEN`) or the store (dashboard-managed, like today)?
- Method pinning: per-config (`WorkSettings` on the pr stage? a gate setting?)
  or a pipeline-level default with a gate-time override?
- Does the pr stage's OWN `gh` usage (create/update PR) eventually route
  through the same proxy for uniform policy — or does the credential helper
  stay as-is for the agent's day-to-day git?
- Success metric: "the pipeline's store holds no GitHub token" — is the read
  credential (shape C's residue) acceptable, or must reads move too (public
  reads / a read-only token on the proxy)?
