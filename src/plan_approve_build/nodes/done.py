"""Terminal nodes: ``done`` (gate approved) and ``escalated`` (round cap hit)."""

from __future__ import annotations

from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.state import PipelineState


def done(state: PipelineState) -> dict:
    return {
        "status": "done",
        "timeline": [timeline_event("done", {"status": "done"})],
    }


def escalated(state: PipelineState) -> dict:
    # README: loops are capped at three rounds, then escalate to you.
    return {
        "status": "escalated",
        "timeline": [timeline_event("escalated", {"status": "escalated"})],
    }