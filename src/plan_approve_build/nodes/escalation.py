"""ESCALATION decision point — how the issue proceeds after an escalation.

Instead of dead-ending, the pipeline pauses here and asks how to proceed.
The decision arrives as ``Command(resume=...)``:

- ``continue`` — retry the TRIGGERING node: automatic escalations carry
  ``escalation.node`` (the stage to retry — implement for CI/findings caps,
  pr for merge conflicts, the failed stage for hard errors); manual gate
  escalations carry ``gate`` and go back to the gate itself. The retry gets a
  FRESH bounce budget (attempts reset — the cap that triggered this escalation
  must not re-fire immediately), and may carry ``feedback`` (written to
  ``state.feedback`` for the retried node, like a gate-reject note);
- ``restart`` — full pipeline restart from the first stage (rounds, plan,
  gate, feedback, attempts reset); optionally carries a rewritten ``issue``
  and/or ``title``, the ``repo``, and the base/target branch selections (the
  dashboard's edit-issue page collects them);
- ``cancel`` — soft-close the issue (terminal ``cancelled`` status; history
  kept, excluded from needs-attention). The terminal cancel branch also
  deletes the issue's worktrees (disposable — the branch is the record).

The compiler's post-escalation router reads ``state["escalation_choice"]``
(+ ``escalation.node`` / ``gate`` / ``previous``) to pick the target.

Side-effect free before the interrupt: resume replays the node from the top.
"""

from __future__ import annotations

from langgraph.types import interrupt

from plan_approve_build.nodes.agents import cleanup_worktrees
from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.state import PipelineState

VALID_ACTIONS = ("continue", "restart", "cancel")


def make_escalation_node(first_stage: str, services=None):
    """Build the escalation decision executor. ``first_stage`` is the restart
    target (the pipeline's first stage); ``services`` lets the terminal
    ``cancel`` branch delete the issue's worktrees (disposable — the branch is
    the record). ``continue``/``restart`` keep them: the retry needs the
    checkout."""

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
            # Terminal: the issue's worktrees are disposable (the branch is
            # the record) — delete them so the VMs don't keep the checkout.
            # Best-effort: a cleanup failure rides the timeline, never blocks
            # the cancellation.
            updates, outcome = cleanup_worktrees(services, state)
            return {
                "status": "cancelled",
                "escalation_choice": action,
                **updates,
                "timeline": [
                    timeline_event("escalated", {"status": "cancelled", "worktrees": outcome})
                ],
            }

        # Continue retries the triggering target with a FRESH bounce budget
        # (the cap that triggered this escalation must not re-fire on the
        # retry's first bounce). WHERE it lands decides the status:
        # - a work-node escalation (context carries "node" — stop /
        #   stage_error / verify / review / merge-conflict cap): continue runs
        #   that node NOW, so mark it "running" — the gate's own pattern — or
        #   the dashboard shows a stale "waiting" while the agent works (the
        #   node overwrites the status when it completes);
        # - a manual gate escalation (context carries "gate", no "node"):
        #   continue returns to the gate, which pauses again — "awaiting_gate".
        # Restart hands off to the first stage, which sets its own status.
        if action == "continue":
            status = "awaiting_gate" if not context.get("node") else "running"
        else:
            status = "running"
        updates: dict = {
            "status": status,
            "escalation_choice": action,
            "attempts": {},
            "timeline": [timeline_event("escalated", {"status": status})],
        }
        if action == "continue":
            # Optional feedback for the retried node (the implement stage
            # consumes state.feedback like a gate-reject note). It ALSO rides
            # the gate_note channel so the review stage sees the human's
            # guidance when it runs.
            new_feedback = decision.get("feedback")
            if isinstance(new_feedback, str) and new_feedback.strip():
                updates["feedback"] = new_feedback.strip()
                updates["gate_note"] = new_feedback.strip()
        if action == "restart":
            updates.update(
                {
                    "round": 0,
                    "plan": "",
                    "gate": None,
                    "feedback": None,
                    "gate_note": None,
                    "gate_attempts": {},
                }
            )
            new_issue = decision.get("issue")
            if isinstance(new_issue, str) and new_issue.strip():
                updates["issue"] = new_issue.strip()
            new_title = decision.get("title")
            if isinstance(new_title, str) and new_title.strip():
                updates["title"] = new_title.strip()
            new_repo = decision.get("repo")
            if isinstance(new_repo, str) and new_repo.strip():
                updates["repo"] = new_repo.strip()
            # Branch selections ride the restart too; an empty value clears
            # back to auto-detect (main/master).
            for field in ("base_branch", "target_branch"):
                value = decision.get(field)
                if isinstance(value, str):
                    updates[field] = value.strip() or None
        return updates

    return escalation