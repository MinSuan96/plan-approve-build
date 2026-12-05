"""GATE 1 — the human approval gate.

Pauses the thread with ``interrupt()`` carrying everything a dashboard needs to
render the gate (kind, round, plan). The decision arrives as
``Command(resume=...)`` and is validated here: a reject without a note is
rejected — "no 'no' without a note".

Side-effect free before the interrupt: resume replays the node from the top.
"""

from __future__ import annotations

from langgraph.types import interrupt

from plan_approve_build.state import PipelineState


def gate(state: PipelineState) -> dict:
    decision = interrupt(
        {
            "kind": "gate1",
            "round": state.get("round", 0),
            "plan": state.get("plan", ""),
        }
    )

    if not isinstance(decision, dict):
        raise ValueError(f"Invalid gate decision (expected an object): {decision!r}")

    action = decision.get("action")
    note = decision.get("note")

    if action not in ("approve", "reject"):
        raise ValueError(
            f"Invalid gate action: {action!r} (expected 'approve' or 'reject')"
        )

    if action == "reject" and not (isinstance(note, str) and note.strip()):
        raise ValueError("A rejected gate requires a note (no 'no' without a note).")

    return {
        "gate": {"action": action, "note": note},
        "feedback": note if action == "reject" else None,
    }