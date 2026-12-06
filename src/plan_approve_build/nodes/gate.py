"""GATE executor factory — the human approval gate.

Pauses the thread with ``interrupt()`` carrying everything a dashboard needs to
render the gate (stage id, round, plan). The decision arrives as
``Command(resume=...)`` and is validated here: when ``note_required`` is set,
a reject without a note is rejected — "no 'no' without a note".

Each gate tracks its own reject count in ``state["gate_attempts"]``; the
compiler's router escalates once the count reaches the gate's ``round_cap``.

Side-effect free before the interrupt: resume replays the node from the top.
"""

from __future__ import annotations

from langgraph.types import interrupt

from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.pipeline_schema import GateSettings
from plan_approve_build.state import PipelineState


def make_gate_node(
    stage_id: str,
    settings: GateSettings,
    previous_stage: str | None = None,
):
    """Build a gate executor bound to a stage id, its settings, and the stage
    it gates (the node before it — dashboards show that as the gate's subject)."""

    def gate(state: PipelineState) -> dict:
        payload: dict = {
            "kind": stage_id,
            "round": state.get("round", 0),
            "plan": state.get("plan", ""),
        }
        if previous_stage:
            payload["after"] = previous_stage
        decision = interrupt(payload)

        if not isinstance(decision, dict):
            raise ValueError(f"Invalid gate decision (expected an object): {decision!r}")

        action = decision.get("action")
        note = decision.get("note")

        if action not in ("approve", "reject"):
            raise ValueError(
                f"Invalid gate action: {action!r} (expected 'approve' or 'reject')"
            )

        if (
            settings.note_required
            and action == "reject"
            and not (isinstance(note, str) and note.strip())
        ):
            raise ValueError("A rejected gate requires a note (no 'no' without a note).")

        attempts = dict(state.get("gate_attempts") or {})
        if action == "reject":
            attempts[stage_id] = attempts.get(stage_id, 0) + 1

        decision_value = {"action": action, "note": note}
        return {
            "gate": decision_value,
            "feedback": note if action == "reject" else None,
            "gate_attempts": attempts,
            # After the interrupt: resume replays the node up to the
            # interrupt, so this append happens exactly once per decision.
            "timeline": [timeline_event(stage_id, {"gate": decision_value})],
        }

    return gate