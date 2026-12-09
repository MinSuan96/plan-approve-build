"""Terminal nodes: ``done`` (gate approved) and the terminal ``escalated``
stage — both clean up the issue's worktrees first (the worktrees are
disposable; the branch is the record).

The built-in ``escalated`` DECISION point (nodes/escalation.py) is a separate
node and not terminal — it interrupts for continue/restart/cancel; its cancel
branch runs the same cleanup.
"""

from __future__ import annotations

from langchain_core.runnables import RunnableLambda

from plan_approve_build.nodes.agents import cleanup_worktrees
from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.state import PipelineState


def make_done_node(services) -> RunnableLambda:
    """Build the ``done`` executor. ``services`` (OpenCode clients) lets the
    terminal delete the issue's worktrees; ``None`` = no cleanup (no servers
    configured — and no worktrees were created either)."""

    def done(state: PipelineState) -> dict:
        updates, outcome = cleanup_worktrees(services, state)
        return {
            "status": "done",
            **updates,
            "timeline": [timeline_event("done", {"status": "done", "worktrees": outcome})],
        }

    return RunnableLambda(done)


def make_escalated_node(services) -> RunnableLambda:
    """Build the terminal ``escalated``-stage executor (a config stage that
    ends the run in failure — the built-in ``escalated`` node is the separate
    decision point). Same worktree cleanup as ``done``: the issue is over."""

    def escalated(state: PipelineState) -> dict:
        # README: loops are capped at three rounds, then escalate to you.
        updates, outcome = cleanup_worktrees(services, state)
        return {
            "status": "escalated",
            **updates,
            "timeline": [
                timeline_event("escalated", {"status": "escalated", "worktrees": outcome})
            ],
        }

    return RunnableLambda(escalated)
