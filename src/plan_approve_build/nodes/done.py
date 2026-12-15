"""Terminal nodes: ``done`` (gate approved) and the terminal ``escalated``
stage — both clean up the issue's worktrees AND branch first (the checkout is
disposable and the branch's record is the merged PR). EXCEPTION: an OPEN
(unmerged) PR's branch is RETAINED — deleting its head branch on origin would
close the PR (the worktrees are still removed; only the branch goes).

The built-in ``escalated`` DECISION point (nodes/escalation.py) is a separate
node and not terminal — it interrupts for continue/restart/cancel; its cancel
branch runs the same cleanup.
"""

from __future__ import annotations

from langchain_core.runnables import RunnableLambda

from plan_approve_build.nodes.agents import cleanup_branches, cleanup_worktrees
from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.state import PipelineState


def _cleanup_branches_guarded(services, state: PipelineState) -> tuple[dict, str]:
    """Branch cleanup with the open-PR guard: an OPEN (unmerged) PR's head
    branch must survive — deleting it on origin closes the PR on GitHub.
    Same ``(updates, outcome)`` shape as :func:`cleanup_branches`."""
    if state.get("pr_number") and state.get("merge_outcome") != "merged":
        return {}, "retained (open PR)"
    return cleanup_branches(services, state)


def make_done_node(services) -> RunnableLambda:
    """Build the ``done`` executor. ``services`` (OpenCode clients) lets the
    terminal delete the issue's worktrees and branch; ``None`` = no cleanup
    (no servers configured — and no worktrees were created either)."""

    def done(state: PipelineState) -> dict:
        updates, outcome = cleanup_worktrees(services, state)
        branch_updates, branch_outcome = _cleanup_branches_guarded(services, state)
        return {
            "status": "done",
            **updates,
            **branch_updates,
            "timeline": [
                timeline_event(
                    "done",
                    {"status": "done", "worktrees": outcome, "branches": branch_outcome},
                )
            ],
        }

    return RunnableLambda(done)


def make_escalated_node(services) -> RunnableLambda:
    """Build the terminal ``escalated``-stage executor (a config stage that
    ends the run in failure — the built-in ``escalated`` node is the separate
    decision point). Same worktree + branch cleanup as ``done``: the issue is
    over."""

    def escalated(state: PipelineState) -> dict:
        # README: loops are capped at three rounds, then escalate to you.
        updates, outcome = cleanup_worktrees(services, state)
        branch_updates, branch_outcome = _cleanup_branches_guarded(services, state)
        return {
            "status": "escalated",
            **updates,
            **branch_updates,
            "timeline": [
                timeline_event(
                    "escalated",
                    {"status": "escalated", "worktrees": outcome, "branches": branch_outcome},
                )
            ],
        }

    return RunnableLambda(escalated)