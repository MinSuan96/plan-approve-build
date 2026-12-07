"""ESCALATION decision point — how the issue proceeds after an escalation.

Instead of dead-ending, the pipeline pauses here and asks how to proceed.
The decision arrives as ``Command(resume=...)``:

- ``continue`` — retry the TRIGGERING node: automatic escalations carry
  ``escalation.node`` (the stage to retry — implement for CI/findings caps,
  pr for merge conflicts, the failed stage for hard errors); manual gate
  escalations carry ``gate`` and go back to the gate itself. Nothing is reset;
- ``restart`` — full pipeline restart from the first stage (rounds, plan,
  gate, feedback reset); optionally carries a rewritten ``issue`` and/or
  ``title`` (the dashboard's edit-issue page collects them);
- ``cancel`` — soft-close the issue (terminal ``cancelled`` status; history
  kept, excluded from needs-attention).

The compiler's post-escalation router reads ``state["escalation_choice"]``
(+ ``escalation.node`` / ``gate`` / ``previous``) to pick the target.

Side-effect free before the interrupt: resume replays the node from the top.
"""

from __future__ import annotations

from langgraph.types import interrupt

from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.state import PipelineState

VALID_ACTIONS = ("continue", "restart", "cancel")


def make_escalation_node(first_stage: str):
    """Build the escalation decision executor. ``first_stage`` is the restart
    target (the pipeline's first stage)."""

    def escalation(state: PipelineState) -> dict:
        context = state.get("escalation") or {}
        decision = interrupt(
            {
                "kind": "escalation",
                "gate": context.get("gate"),
                "previous": context.get("previous"),
                "node": context.get("node"),
                "reason": context.get("reason"),
                "error": context.get("error"),
                "issue": state.get("issue", ""),
                "round": state.get("round", 0),
            }
        )

        if not isinstance(decision, dict):
            raise ValueError(
                f"Invalid escalation decision (expected an object): {decision!r}"
            )
        action = decision.get("action")
        if action not in VALID_ACTIONS:
            raise ValueError(
                f"Invalid escalation action: {action!r} "
                f"(expected one of {', '.join(VALID_ACTIONS)})"
            )

        if action == "cancel":
            return {
                "status": "cancelled",
                "escalation_choice": action,
                "timeline": [timeline_event("escalated", {"status": "cancelled"})],
            }

        # Continue goes back to the gate, which pauses again: mark the thread
        # awaiting a decision (the gate node writes no status before its
        # interrupt — normally the work stage does that). Restart hands off
        # to the first stage, which sets its own status as it runs.
        status = "awaiting_gate" if action == "continue" else "running"
        updates: dict = {
            "status": status,
            "escalation_choice": action,
            "timeline": [timeline_event("escalated", {"status": status})],
        }
        if action == "restart":
            updates.update(
                {
                    "round": 0,
                    "plan": "",
                    "gate": None,
                    "feedback": None,
                    "gate_attempts": {},
                }
            )
            new_issue = decision.get("issue")
            if isinstance(new_issue, str) and new_issue.strip():
                updates["issue"] = new_issue.strip()
            new_title = decision.get("title")
            if isinstance(new_title, str) and new_title.strip():
                updates["title"] = new_title.strip()
        return updates

    return escalation