"""Terminal nodes: ``done`` (gate approved) and the terminal ``escalated``
stage. Both remove the issue's worktrees first (the checkout is disposable).

``done`` NEVER deletes the branch — merged or not: the issue is over, the
merged PR is the record, and an unmerged branch may still be wanted (the
dashboard's PR panel renders it afterwards). The terminal ``escalated`` stage
(the config-stage failure exit) keeps the guarded branch cleanup instead: its
open-PR guard RETAINS an open (unmerged) PR's head branch — deleting it on
origin would close the PR — and deletes the branch otherwise.

The built-in ``escalated`` DECISION point (nodes/escalation.py) is a separate
node and not terminal — it interrupts for continue/restart/cancel; its cancel
branch deletes the worktrees AND the branch family (the issue is cancelled —
everything goes).
"""

from __future__ import annotations

from datetime import datetime, timezone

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
    terminal delete the issue's worktrees; the BRANCH always survives (the
    merged PR is the record, an unmerged branch may still be wanted).
    ``None`` = no cleanup (no servers configured — and no worktrees were
    created either)."""

    def done(state: PipelineState) -> dict:
        updates, outcome = cleanup_worktrees(services, state)
        return {
            "status": "done",
            # Terminal metadata (issue #35): when the pipeline reached its
            # terminal status — the issue's "time taken" is
            # ``completed_at - started_at``. EVERY writer of a terminal status
            # records it, or the duration silently disappears on that path.
            "completed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            **updates,
            "timeline": [
                timeline_event(
                    "done",
                    {"status": "done", "worktrees": outcome},
                )
            ],
        }

    return RunnableLambda(done)


def make_escalated_node(services) -> RunnableLambda:
    """Build the terminal ``escalated``-stage executor (a config stage that
    ends the run in failure — the built-in ``escalated`` node is the separate
    decision point). Worktree cleanup plus the GUARDED branch cleanup (an open
    PR's head branch is retained — deleting it would close the PR)."""

    def escalated(state: PipelineState) -> dict:
        # README: loops allow three automatic retry rounds and escalate on a
        # failure beyond that cap.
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