"""Terminal nodes: ``done`` (gate approved) and ``escalated`` (round cap hit)."""

from __future__ import annotations

from plan_approve_build.state import PipelineState


def done(state: PipelineState) -> dict:
    return {"status": "done"}


def escalated(state: PipelineState) -> dict:
    # README: loops are capped at three rounds, then escalate to you.
    return {"status": "escalated"}