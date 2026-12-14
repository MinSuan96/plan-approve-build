# Todo — agents handling network GitHub actions

Status: **planned**. Today the pipeline (PAB) owns EVERY network git
operation: agents do local git only (commit, diff, conflict resolution), and
PAB fetches/pushes through one-shot authenticated URLs. The issue asks to let
agents handle network GitHub actions instead — either through a proxy or
directly via CLI after configuration. This document records the current
boundary, the options, and a migration sketch. See
[architecture.md §7](../architecture.md#7-git--workspace-lifecycle) for the
current design and its security posture.

## Current boundary (what would change)

- PAB clones (token in the clone URL, then `origin` is NEUTRALIZED —
  `git remote set-url origin https://github.com/<owner>/<name>.git`), fetches
  and pushes through one-shot authenticated URLs (`_fetch_origin` /
  `push_branch`), and creates/merges PRs via `GitHubClient` (Bearer token).
- **No session ever receives the GitHub token.** Accepted trade-off: the
  token is visible in the OpenCode servers' shell-command logs (auth rides in
  the URL because OpenCode's shell API takes command text but no per-command
  environment) — fine under the sloppy-agent threat model, weaker against an
  adversarial agent on the same machine.
- Agents cannot push mid-task: pushes happen at node boundaries (implement's
  artifact guard, conflict resolution), so the staged pipeline defines when
  work ships.

## Options

### A. Git credential helper / askpass on each OpenCode server

Configure a credential helper (`git config credential.helper` /
`credential.<url>.helper`, or `GIT_ASKPASS`) on each OpenCode machine,
holding the token in a restricted file (or a secret manager).

- **Pros**: smallest change — PAB's network ops become plain `git fetch` /
  `git push` against a neutral `origin`; the token leaves command texts and
  shell logs entirely; agents could also do network git if allowed.
- **Cons**: the token now sits on the agent machines (a credential-bearing
  file readable by any shell-capable session — the exfiltration surface grows
  from "logs" to "filesystem"); per-machine setup; revocation/rotation story
  needed.

### B. Git proxy (PAB-side or dedicated)

Agents talk to a local proxy (`http://127.0.0.1:<port>` as the remote, or
`insteadOf` rewriting); the proxy injects auth and forwards to GitHub.

- **Pros**: the token never touches the agent machines at all — strongest
  credential boundary; per-call authorization is possible (the proxy can
  enforce WHICH repos/branches a session may touch, rate-limit, and audit);
  the existing "pushes happen at node boundaries" policy can move INTO the
  proxy (deny pushes outside allowed windows).
- **Cons**: most work — a new service (auth, routing per role/issue,
  logging); latency on every fetch/push; a new failure domain (the proxy is
  now on the critical path of every work node — the current
  `_run_network_git` retry logic would move there or duplicate).

### C. `gh` CLI in sessions (after configuration)

Install + authenticate the GitHub CLI on each OpenCode server
(`gh auth login` with a token in a restricted file, or `GH_TOKEN` env in the
server's environment); agents run `gh pr create` / `gh pr view` / `gh api`
directly.

- **Pros**: unlocks the richest agent behavior — PR creation from the pr
  session (today the NODE creates it from the agent's drafted body), PR
  comments, checks inspection, issue lookups (pairs with
  [mcp-feature-additions item 4](mcp-feature-additions.md)); no PAB code
  change for the happy path.
- **Cons**: `gh` holds a token on the agent machine (same exposure as A);
  the deterministic guarantees erode — PR number/URL would come from an
  agent's transcription instead of an API response, and the
  merge-conflict/mergeability flow (`GitHubClient.merge_pull`,
  `mergeable_state` polling) would need an agent-driven equivalent or stay
  PAB-side; every repo's `gh` config must be right (a wrong default repo is
  a silent misfire).

## Recommendation shape (decision needed)

- **A** is the pragmatic first step for FETCH/PUSH (removes the token from
  logs — the stated hardening path in architecture.md §7).
- **C** is worth adding for PR-side ergonomics, but keep the MERGE
  deterministic (PAB-side) — merging is the one action that must not depend
  on an agent's transcription.
- **B** only if per-session authorization (which repo/branch, when) becomes a
  requirement — it is the only option that enforces policy at the network
  layer.

## Migration sketch (option A first)

1. Setup docs per OpenCode machine: credential helper configured, token in a
   restricted file (or secret manager), `origin` neutralized everywhere (the
   clone already does this).
2. PAB: `_fetch_origin` / `push_branch` drop the one-shot URL (plain git
   against neutral origin); keep `_run_network_git` retry + the
   `PipelineGitError` resume markers unchanged.
3. Keep the structural guarantees that still hold: pushes at node boundaries
   (agents are not given push PERMISSIONS beyond what the helper exposes —
   on a shared machine the helper is readable by any session, so this
   guarantee weakens to "by convention"; note it in the security posture
   section when it happens).
4. Update [architecture.md §7](../architecture.md#7-git--workspace-lifecycle)
   (security posture & trade-offs) and the setup docs in the same change —
   the credential boundary is the doc's headline invariant.
5. Tests: the unit suite's "no token in any session env" pin
   (`tests/test_graph.py`, PAB-only git) gets rewritten to the new boundary —
   decide the new invariant FIRST (e.g. "no token in command texts" stays;
   "no token on agent machines" is false under A).