"""GATE executor factory — the human approval gate.

Pauses the thread with ``interrupt()`` carrying everything a dashboard needs to
render the gate (stage id, gated subject, skip target, the stages a reject may
go to). The decision arrives as ``Command(resume=...)`` and is validated here:
when ``note_required`` is set, a reject without a note is rejected — "no 'no'
without a note" — and a reject WITHOUT a valid destination is rejected too (the
human chooses it; it is mandatory).

Decisions: ``approve`` (continue), ``reject`` (loop back to the stage the
HUMAN CHOSE with the note — unlimited, never auto-escalating), ``escalate``
(hand the issue to the escalation decision point), plus ``skip`` when the
gate's next stage is optional — or a deploy stage (always optional): skipping
jumps past it. At the pr gate skip MERGES the PR and skips the deploy stage
(merge, don't ship — the merge router reads the recorded skip decision).
``state["gate_attempts"]`` keeps a per-gate reject tally for display; nothing
enforces a cap on manual rejects — ``round_cap`` is reserved for future
per-gate cap tuning.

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

from langchain_core.runnables import RunnableConfig
from langgraph.types import interrupt

from plan_approve_build.nodes.agents import (
    _archive_stage_output,
    _clear_agent_error,
    _read_agent_error,
    stage_output_fields,
)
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
    reject_targets: list[str] | None = None,
    stage_kinds: dict[str, str] | None = None,
    services=None,
):
    """Build a gate executor bound to a stage id, its settings, the stage it
    gates (the node before it — dashboards show that as the gate's subject),
    — when the NEXT stage is optional — the stage a "skip" would jump past
    (the gate then offers skip: the compiler routes it past that stage and its
    gate to the next work stage), and — the stages a REJECT may go to (all the
    stages BEFORE this gate: the pipeline is linear, a reject is a loop back).

    The reject destination is the HUMAN's decision, not a bound constant: the
    interrupt payload carries the candidate list (``reject_targets``) so the
    dashboard renders the picker, and the decision must carry ``reject_target``
    (a member of the list) — a reject without a valid one is rejected, exactly
    like a reject without a note.

    The chosen target matters for two things at the reject: its current output
    is archived (so the node card minimizes it the MOMENT of the reject, before
    the rerun node starts), and the note rides to the review stage on the
    ``gate_note`` channel (implement consumes/clears ``feedback`` first).

    ``services`` lets the escalate decision carry an agent's LATE report
    (``report_error`` after the stage's recorded submit — the queue worker's
    pass resumes the gate with ``escalate`` on its behalf): the marker's
    message and caller identity ride into the escalation context, so the
    decision card carries WHY the pipeline stopped and continues from the
    reporting stage."""
    allowed = NORMAL_ACTIONS
    if skip_stage:
        allowed = allowed + (SKIP_ACTION,)

    def gate(state: PipelineState, config: RunnableConfig) -> dict:
        # The payload carries the gate's subject (the stage it follows), NOT
        # the previous node's output: the gated stage's result already renders
        # in its own node panel, and duplicating it here bloats checkpoints.
        # Attempt counts come from ``state.attempts`` on the page, so this
        # payload deliberately carries no plan-pass or gate-tally counter.
        payload: dict = {
            "kind": stage_id,
        }
        if previous_stage:
            payload["after"] = previous_stage
        if skip_stage:
            # The next stage is optional (or a deploy stage — always optional):
            # the dashboard offers "Skip <stage>", which jumps past it (and its
            # gate) to the next work stage.
            payload["skip"] = skip_stage
        if reject_targets:
            # The stages a REJECT may go to (all the stages BEFORE this gate):
            # the dashboard renders the destination picker from this list —
            # the choice is the human's, and mandatory for a reject.
            payload["reject_targets"] = list(reject_targets)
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

        reject_target = None
        if action == "reject":
            # A reject WITHOUT a destination is rejected too: the human chooses
            # where the issue goes — one of the gate's PRECEDING stages (the
            # candidate list the interrupt payload carried). Mandatory, like
            # the note.
            reject_target = decision.get("reject_target")
            if not (
                isinstance(reject_target, str)
                and reject_targets
                and reject_target in reject_targets
            ):
                candidates = ", ".join(reject_targets or []) or "none"
                raise ValueError(
                    "A rejected gate requires a destination — choose the node "
                    f"to go to (one of: {candidates})."
                )

        attempts = dict(state.get("gate_attempts") or {})
        if action == "reject":
            attempts[stage_id] = attempts.get(stage_id, 0) + 1

        decision_value = {"action": action, "note": note}
        if action == "reject":
            # Record the CHOSEN destination: state["gate"] and the timeline
            # event carry it, and the compiler's gate router follows it.
            decision_value["reject_target"] = reject_target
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
            # Archive the CHOSEN target's current output so its node card is
            # minimized the MOMENT of the reject — committed now, before the
            # rerun node even starts (the rerun's own work_node archive is then
            # a no-op, the field already cleared). The target was just
            # validated against the candidate list, so it is always a real
            # preceding stage here; its kind comes from the stage map.
            kind = (stage_kinds or {}).get(reject_target)
            archive_fields, clear_fields = (
                stage_output_fields(kind) if kind else ((), ())
            )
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
            escalation: dict = {"gate": stage_id, "previous": previous_stage}
            # The agent's LATE report (``report_error`` after the stage's
            # recorded submit — the queue worker's pass resumes this gate
            # with ``escalate`` on its behalf): merge the message AND the
            # caller's stage identity into the escalation context, so the
            # decision card carries WHY the pipeline stopped and "continue"
            # retries the REPORTING stage rather than this gate. Consume the
            # marker exactly once per decision (resume replays the node up to
            # the interrupt, like the timeline append above). The ``reason``
            # tag is what the dashboard's escalation card switches on to
            # RENDER the message (a manual gate escalation carries none — the
            # card's default). Best-effort: no services / no marker / a read
            # error behaves exactly as the human-only path (the bare
            # {gate, previous} context; a marker without stage identity keeps
            # that fallback shape).
            thread_id = ((config or {}).get("configurable") or {}).get("thread_id")
            reported = _read_agent_error(services, thread_id)
            if reported is not None:
                escalation["reason"] = "agent_report"
                escalation["error"] = reported.get("message")
                escalation["error_kind"] = reported.get("kind")
                source_stage_id = reported.get("stage_id")
                if source_stage_id:
                    escalation["node"] = source_stage_id
                _clear_agent_error(services, thread_id)
            updates["escalation"] = escalation
            updates["status"] = "escalated"
        return updates

    return gate