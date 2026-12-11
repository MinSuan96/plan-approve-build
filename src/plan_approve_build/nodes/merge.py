"""MERGE node — the compiler-internal release step after a release gate.

The pipeline merges the PR itself (deterministic, auditable — GitHub API,
not an agent). When GitHub reports the PR dirty (merge conflicts), the node
routes back to the PR stage, whose SAME session resolves the conflicts; the
merge is then retried. Conflict retries follow the round cap: at
MAX_ROUNDS the merge escalates instead (reason ``merge_conflict``), and
"retry" from escalation retries the pr node once more (no round consumed —
the retry runs as the next round).

Only exists when the config has a release gate; the release-gate router and
this node's router wire it in (merged -> deploy|done, conflict -> pr).
"""

from __future__ import annotations

from langchain_core.runnables import RunnableLambda

from plan_approve_build.nodes.agents import repo_name, work_node
from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.opencode.github import MergeConflictError
from plan_approve_build.state import MAX_ROUNDS, PipelineState


def make_merge_node(services, pr_stage_id: str, max_rounds: int = MAX_ROUNDS) -> RunnableLambda:
    """Build the merge executor. ``pr_stage_id`` is the pr stage whose session
    resolves conflicts (and whose attempts bound the conflict loop)."""

    def merge(state: PipelineState, config: dict) -> dict:
        gh = services.github_client()  # raises when unconfigured -> escalation
        pr_number = state.get("pr_number")
        if not pr_number:
            raise RuntimeError("no PR number in state — the pr stage did not complete")

        decision = state.get("gate") or {}

        def conflict_path() -> dict:
            bounce_attempts = (state.get("attempts") or {}).get(pr_stage_id, 0)
            capped = bounce_attempts >= max_rounds
            timeline_delta = {"status": "escalated" if capped else "running", "pr": pr_number}
            # The conflict context is set on BOTH paths: when the cap is hit,
            # "retry" from escalation must retry conflict RESOLUTION (not
            # PR creation) — the pr node keys off this marker.
            conflict = (
                f"PR #{pr_number} has merge conflicts with the base branch "
                f"(mergeable_state=dirty). Merge the base into the branch, "
                f"resolve every conflict, run the test suite (make test), "
                f"commit and push."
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
                        # The SOURCE round: the pr stage's run count at cap
                        # time (3 on first cap; the count continues after
                        # retries).
                        "round": bounce_attempts,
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