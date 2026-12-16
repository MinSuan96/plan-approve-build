"""MERGE node — the compiler-internal PR-merge step after the pr gate.

The gate that directly follows a pr stage routes its approve here: the
pipeline merges the PR itself (deterministic, auditable — GitHub API, not an
agent). Two paths bounce back to the PR stage before merging:

- GitHub reports the PR DIRTY (merge conflicts) — or the merge API answers a
  conflict anyway (the check and the merge raced);
- the TARGET BRANCH HAS NEW COMMITS the issue branch hasn't seen (the
  behind-check: ``git rev-list --count HEAD..origin/<target>`` > 0) — even
  when GitHub would still merge cleanly, the branch is rebased onto the
  target first so the merged history stays linear (the issue's contract:
  "if target branch has new commits, rebase").

Both route back to the PR stage, whose pipeline rebase flow resolves the
divergence (a clean rebase needs no agent; a conflicted one resumes the pr
session); the gate then RE-APPROVES and the merge retries. Divergence retries
follow the round cap: at MAX_ROUNDS the merge escalates instead (reason
``merge_conflict``), and "continue" from escalation retries the pr node once
more. The merge node's OWN hard failures escalate with ``node="merge"`` —
the escalation router retries the MERGE op itself (idempotent: the
already-merged check leads), not a whole stage.

Exists only when a gate directly follows a pr stage (the schema allows at
most one); the pr gate's router and this node's router wire it in (merged ->
the gate's next stage, divergence -> pr).
"""

from __future__ import annotations

from langchain_core.runnables import RunnableLambda

from plan_approve_build.nodes.agents import (
    _fetch_origin,
    _ref_exists,
    detect_base_branch,
    repo_dir,
    repo_name,
    work_node,
)
from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.opencode.github import MergeConflictError
from plan_approve_build.state import MAX_ROUNDS, PipelineState


def _target_behind_count(
    services, state: PipelineState, work_base: str | None = None
) -> int | None:
    """How many commits the PR's target branch has that the issue branch
    hasn't seen (``git rev-list --count HEAD..origin/<target>``) — ``None``
    when the check cannot run or fails (best-effort: the merge proceeds and
    GitHub's own mergeability stays the verdict of record).

    The target resolves with the SAME priority as the pr stage's rebase base
    (pr.py): the issue's ``target_branch`` selection, then the pr stage's
    ``work.base``, then auto-detection (main/master). They MUST agree — a
    behind-check measured against a DIFFERENT ref than the rebase targets
    never resolves (after a clean rebase onto ``work.base`` the branch is
    still "behind" the auto-detected ref), so the merge bounces back to pr
    forever until the round cap and escalates with the divergence never
    resolved. The count runs in the DEV worktree (its HEAD is the issue
    branch); the fetch keeps the origin refs fresh (a human may have pushed
    to the target between nodes)."""
    worktree = (state.get("worktree") or "").strip()
    if services is None or not worktree:
        return None
    try:
        client = services.client_for("dev")
        directory = repo_dir(services, "dev", state)
        _fetch_origin(client, services, state, worktree)
        target = (
            (state.get("target_branch") or "").strip() or (work_base or "").strip()
        )
        if not target:
            target = detect_base_branch(client, directory)
        if not _ref_exists(client, directory, f"remotes/origin/{target}"):
            return None
        code, out = client.run_shell_command(
            f"git rev-list --count HEAD..origin/{target}", cwd=worktree
        )
        if code != 0:
            return None
        return int((out or "").strip() or 0)
    except Exception:  # noqa: BLE001 - best-effort: any failure -> no rebase gate
        return None


def make_merge_node(
    services,
    pr_stage_id: str,
    max_rounds: int = MAX_ROUNDS,
    work_base: str | None = None,
) -> RunnableLambda:
    """Build the merge executor. ``pr_stage_id`` is the pr stage whose session
    resolves conflicts (and whose attempts bound the divergence loop).
    ``work_base`` is that pr stage's ``work.base`` — the behind-check resolves
    its target with the SAME priority as the pr stage's rebase base
    (target_branch -> work.base -> auto), so the two never measure against
    different refs."""

    def merge(state: PipelineState, config: dict) -> dict:
        gh = services.github_client()  # raises when unconfigured -> escalation
        pr_number = state.get("pr_number")
        if not pr_number:
            raise RuntimeError("no PR number in state — the pr stage did not complete")

        def conflict_path(*, behind: int | None = None) -> dict:
            bounce_attempts = (state.get("attempts") or {}).get(pr_stage_id, 0)
            capped = bounce_attempts >= max_rounds
            timeline_delta = {"status": "escalated" if capped else "running", "pr": pr_number}
            # The divergence context is set on BOTH paths: when the cap is hit,
            # "continue" from escalation must retry the divergence RESOLUTION
            # (not PR creation) — the pr node keys off this marker.
            if behind is not None:
                conflict = (
                    f"PR #{pr_number} is behind the target branch: the target "
                    f"has {behind} new commit(s) the issue branch hasn't seen. "
                    f"Rebase the branch onto the target (the pipeline runs it; "
                    f"conflicts, if any, are resolved in the pr session), then "
                    f"the gate re-approves and the merge retries."
                )
            else:
                conflict = (
                    f"PR #{pr_number} has merge conflicts with the target "
                    f"branch (mergeable_state=dirty). The pipeline rebases the "
                    f"branch onto the target; conflicts, if any, are resolved "
                    f"in the pr session. The gate re-approves and the merge "
                    f"retries."
                )
            if capped:
                return {
                    "merge_outcome": "conflict_capped",
                    "status": "escalated",
                    "conflict": conflict,
                    "escalation": {
                        "node": pr_stage_id,
                        "reason": "merge_conflict",
                        "pr": pr_number,
                    },
                    "timeline": [timeline_event("merge", timeline_delta)],
                }
            return {
                "merge_outcome": "conflict",
                "status": "running",
                "conflict": conflict,
                "timeline": [timeline_event("merge", timeline_delta)],
            }

        mergeable = gh.mergeable_state(repo_name(state), pr_number)
        # Crash recovery: the merge may have LANDED before the run died (the
        # node never committed its result — a re-enqueued run reaches it
        # again). A merged PR cannot be merged a second time (GitHub 405s):
        # an already-merged PR IS the merged outcome.
        if mergeable == "merged":
            return {
                "merge_outcome": "merged",
                "conflict": None,
                "status": "running",
                "timeline": [
                    timeline_event("merge", {"status": "running", "merged": pr_number})
                ],
            }
        if mergeable == "dirty":
            return conflict_path()

        # The target has new commits: rebase before merging even when GitHub
        # would still merge cleanly (the branch stays linear with the target —
        # the issue's contract). Best-effort check: a failure here never
        # blocks the merge (the merge itself is the verdict of record).
        behind = _target_behind_count(services, state, work_base)
        if behind is not None and behind > 0:
            return conflict_path(behind=behind)

        try:
            gh.merge_pull(repo_name(state), pr_number)
        except MergeConflictError:
            # Became dirty between the check and the merge — same path.
            return conflict_path()

        return {
            "merge_outcome": "merged",
            "conflict": None,
            "status": "running",
            "timeline": [
                timeline_event("merge", {"status": "running", "merged": pr_number})
            ],
        }

    return work_node("merge", merge, services)