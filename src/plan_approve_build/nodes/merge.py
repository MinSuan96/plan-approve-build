"""MERGE node — the compiler-internal PR-merge step after the pr gate.

The gate that directly follows a pr stage routes its approve here: the
pipeline merges the PR itself (deterministic, auditable — GitHub API, not an
agent). One path bounces back to the PR stage before merging: GitHub reports
the PR DIRTY (merge conflicts), or the merge API answers a conflict anyway
(the check and the merge raced) — the pr stage's session re-syncs the branch
(rebase onto the cut ref + merge the target, conflicts resolved there) and
the gate then RE-APPROVES and the merge retries.

The bounce is the ONLY one: the pr stage's round-1 sync already rebases onto
the cut ref and merges the target, and the mergeability verdict of record is
GitHub's own (``mergeable_state``) — a proactive behind-check would bounce
PRs GitHub would merge fine (the branch carries a merge of the target, so
linear history is no longer the contract).

Divergence retries follow the attempt cap: through MAX_ROUNDS PR attempts the
merge bounces; beyond that cap it escalates (reason ``merge_conflict``), and
"continue" from escalation retries the pr node once more. The merge node's OWN
hard failures escalate with
``node="merge"`` — the escalation router retries the MERGE op itself
(idempotent: the already-merged check leads), not a whole stage.

Exists only when a gate directly follows a pr stage (the schema allows at
most one); the pr gate's router and this node's router wire it in (merged ->
the gate's next stage, divergence -> pr).
"""

from __future__ import annotations

from langchain_core.runnables import RunnableLambda

from plan_approve_build.nodes.agents import repo_name, work_node
from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.opencode.github import MergeConflictError
from plan_approve_build.state import MAX_ROUNDS, PipelineState


def make_merge_node(services, pr_stage_id: str, max_rounds: int = MAX_ROUNDS) -> RunnableLambda:
    """Build the merge executor. ``pr_stage_id`` is the pr stage whose session
    resolves conflicts (and whose attempts bound the divergence loop)."""

    def merge(state: PipelineState, config: dict) -> dict:
        gh = services.github_client()  # raises when unconfigured -> escalation
        pr_number = state.get("pr_number")
        if not pr_number:
            raise RuntimeError("no PR number in state — the pr stage did not complete")

        def conflict_path() -> dict:
            bounce_attempts = (state.get("attempts") or {}).get(pr_stage_id, 0)
            capped = bounce_attempts > max_rounds
            timeline_delta = {"status": "escalated" if capped else "running", "pr": pr_number}
            # The divergence context is set on BOTH paths: when the cap is hit,
            # "continue" from escalation must retry the divergence RESOLUTION
            # (not PR creation) — the pr node keys off this marker.
            conflict = (
                f"PR #{pr_number} has merge conflicts with the target "
                "branch (mergeable_state=dirty). The pr stage re-syncs the "
                "branch (rebase onto the cut ref, merge the target) and its "
                "session resolves the conflicts; the gate re-approves and the "
                "merge retries."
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