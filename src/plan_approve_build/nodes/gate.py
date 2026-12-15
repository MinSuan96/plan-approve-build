"""GATE executor factory — the human approval gate.

Pauses the thread with ``interrupt()`` carrying everything a dashboard needs to
render the gate (stage id, round, plan). The decision arrives as
``Command(resume=...)`` and is validated here: when ``note_required`` is set,
a reject without a note is rejected — "no 'no' without a note".

Decisions: ``approve`` (continue), ``reject`` (loop back with the note —
unlimited, never auto-escalating), ``escalate`` (hand the issue to the
escalation decision point), plus ``skip`` when the gate's next stage is
optional — or a deploy stage (always optional): skipping jumps past it. At the
pr gate skip MERGES the PR and skips the deploy stage (merge, don't ship —
the merge router reads the recorded skip decision). ``state["gate_attempts"]``
keeps a per-gate reject tally for display; nothing enforces a cap on manual
rejects — ``round_cap`` is reserved for future per-gate cap tuning.

A gate that DIRECTLY FOLLOWS a pr stage (the pr gate) merges the PR on
approve: the compiler routes approve into the merge node (GitHub API), then
continues to the gate's next stage — conflicts bounce back to the pr stage,
the gate re-approves, the merge retries. LEGACY compat: the old ship-gate
resume values ``merge`` / ``merge_and_deploy`` are no longer offered, but a
stale client resuming a thread that paused under the old two-action gate
sends them — both are accepted as ``approve`` aliases (the semantic shift: an
old "merge" click — merge WITHOUT deploy — now merges AND deploys, the
deploy stage's command running after the merge node).

Side-effect free before the interrupt: resume replays the node from the top.
"""

from __future__ import annotations

from langgraph.types import interrupt

from plan_approve_build.nodes.agents import _archive_stage_output, stage_output_fields
from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.pipeline_schema import GateSettings
from plan_approve_build.state import PipelineState

NORMAL_ACTIONS = ("approve", "reject", "escalate")
# Added when the gate's next stage is optional — or a deploy stage (always
# optional): the gate then offers "skip".
SKIP_ACTION = "skip"
# Legacy ship-gate resume values accepted as approve aliases (a stale client
# resuming a thread that paused under the old two-action gate; see the module
# docstring for the semantic shift).
LEGACY_APPROVE_ALIASES = {"merge": "approve", "merge_and_deploy": "approve"}


def make_gate_node(
    stage_id: str,
    settings: GateSettings,
    previous_stage: str | None = None,
    skip_stage: str | None = None,
    reject_target: str | None = None,
    reject_target_kind: str | None = None,
):
    """Build a gate executor bound to a stage id, its settings, the stage it
    gates (the node before it — dashboards show that as the gate's subject),
    — when the NEXT stage is optional — the stage a "skip" would jump past
    (the gate then offers skip: the compiler routes it past that stage and its
    gate to the next work stage), and — the stage a REJECT loops back to.

    The reject target matters for two things at the reject: its current output
    is archived (so the node card minimizes it the MOMENT of the reject, before
    the rerun node starts), and the note rides to the review stage on the
    ``gate_note`` channel (implement consumes/clears ``feedback`` first)."""
    allowed = NORMAL_ACTIONS
    if skip_stage:
        allowed = allowed + (SKIP_ACTION,)
    archive_fields, clear_fields = (
        stage_output_fields(reject_target_kind) if reject_target_kind else ((), ())
    )

    def gate(state: PipelineState) -> dict:
        # The payload carries the gate's subject (the stage it follows) and
        # THIS GATE'S pass number — NOT the previous node's output: the gated
        # stage's result already renders in its own node panel on the
        # dashboard, and duplicating it here bloats checkpoints.
        # The pass number is the per-gate reject tally + 1 (first pause -> 1,
        # after one reject -> 2); state.round is the PLAN pass counter and
        # would sit at 1 forever through non-plan reject loops.
        attempts = state.get("gate_attempts") or {}
        payload: dict = {
            "kind": stage_id,
            "round": attempts.get(stage_id, 0) + 1,
        }
        if previous_stage:
            payload["after"] = previous_stage
        if skip_stage:
            # The next stage is optional (or a deploy stage — always optional):
            # the dashboard offers "Skip <stage>", which jumps past it (and its
            # gate) to the next work stage.
            payload["skip"] = skip_stage
        decision = interrupt(payload)

        if not isinstance(decision, dict):
            raise ValueError(f"Invalid gate decision (expected an object): {decision!r}")

        action = decision.get("action")
        note = decision.get("note")

        # Legacy ship-gate actions: a stale client resuming a thread that
        # paused under the old two-action gate sends "merge"/"merge_and_deploy"
        # — both were approvals that shipped. Accept them as approve (the pr
        # gate owns the merge now: an old "merge" click merges AND deploys).
        # The decision is recorded normalized.
        if isinstance(action, str) and action in LEGACY_APPROVE_ALIASES:
            action = LEGACY_APPROVE_ALIASES[action]

        if action not in allowed:
            raise ValueError(
                f"Invalid gate action: {action!r} (expected one of {', '.join(allowed)})"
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
        if action == "skip" and skip_stage:
            # Record WHICH optional stage was skipped: a skip IS an approval
            # that jumps past the optional stage (and its gate), so the
            # dashboard renders it as "approve and skip <stage>" instead of a
            # bare "skip". The compiler's merge router reads this too: at the
            # pr gate the skip merges the PR, then lands past the skipped
            # stage (the merge node's router checks this decision).
            decision_value["skip"] = skip_stage
        updates: dict = {
            "gate": decision_value,
            "feedback": note if action == "reject" else None,
            "gate_attempts": attempts,
            # Approve/skip/reject keep the pipeline moving: mark it running
            # NOW so dashboards never show a stale "waiting" while the next
            # stage (or the reject loop's re-plan) executes. The next node
            # overwrites with its own status when it completes.
            "status": "running",
            # After the interrupt: resume replays the node up to the
            # interrupt, so this append happens exactly once per decision.
            "timeline": [timeline_event(stage_id, {"gate": decision_value})],
        }
        if action == "reject":
            # The note ALSO rides to the REVIEW stage on its own channel:
            # implement consumes/clears ``feedback`` before review runs, so
            # review reads ``gate_note`` to check the human's concern is
            # addressed. It persists until the next gate approval (below).
            updates["gate_note"] = note
            # Archive the reject target's current output so its node card is
            # minimized the MOMENT of the reject — committed now, before the
            # rerun node even starts (the rerun's own work_node archive is then
            # a no-op, the field already cleared).
            if reject_target:
                updates.update(
                    _archive_stage_output(
                        state, reject_target, archive_fields, clear_fields
                    )
                )
        elif action != "escalate":
            # approve / skip: the note has done its job (review has seen it);
            # clear it so it never leaks into later stages. Escalate KEEPS it
            # — the loop is not re-approved yet.
            updates["gate_note"] = None
        if action == "escalate":
            # Hand over to the escalation decision point: record where we
            # came from (its router loops back here for "continue").
            updates["escalation"] = {"gate": stage_id, "previous": previous_stage}
            updates["status"] = "escalated"
        return updates

    return gate