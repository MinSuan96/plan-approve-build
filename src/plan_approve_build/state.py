"""Pipeline state schema.

Kept deliberately stage-oriented so the future dashboard can render stage
progress without a schema change: node names map 1:1 to pipeline stages and
every gate interrupt carries its own payload.
"""

from __future__ import annotations

from operator import add
from typing import Annotated, Any, Literal, TypedDict

# Hard cap on plan/gate rounds before escalation (README: loops capped at 3).
MAX_ROUNDS = 3


class GateDecision(TypedDict):
    """A gate answer. Reject requires a note — "no 'no' without a note"."""

    action: Literal["approve", "reject"]
    note: str | None


class TimelineEvent(TypedDict):
    """One row of run activity, persisted in the checkpoint so history
    survives page reloads and includes the very first run (not just the
    streams observed by a browser)."""

    node: str  # stage id that produced it
    at: str  # ISO-8601 UTC timestamp
    delta: dict[str, Any]  # curated output: status / gate decision


class PipelineState(TypedDict, total=False):
    issue: str  # the issue text, set at thread start
    title: str  # human-readable title for lists/headers (optional; falls back to issue's first line)
    plan: str  # stub plan output
    test_output: str  # stub test-stage output (see nodes/stubs.py)
    gate: GateDecision | None  # last gate decision
    feedback: str | None  # rejection note fed into the next plan round
    round: int  # plan-stage pass counter (UI/back-compat; loops bounded per-gate)
    gate_attempts: dict[str, int]  # per-gate reject counter, keyed by stage id
    status: Literal["planning", "running", "awaiting_gate", "done", "escalated"]
    # Append-only run-activity history (the reducer merges node writes).
    timeline: Annotated[list[TimelineEvent], add]