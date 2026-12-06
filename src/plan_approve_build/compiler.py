"""Compile a PipelineConfig into a LangGraph StateGraph.

Topology rules (deliberately narrow):
- stages execute in order;
- a gate approves -> next stage (or ``done`` when it was the last stage);
- a gate rejects -> the PREVIOUS stage with feedback (unlimited — manual
  rejects are human decisions and never auto-escalate; ``gate_attempts``
  keeps an informational tally, ``round_cap`` is reserved for future
  autonomous loops);
- a gate escalates -> the built-in ``escalated`` decision point: interrupt
  with continue / restart / cancel (see ``nodes/escalation.py``);
- ``escalated`` kind stages are terminal and must be last.
"""

from __future__ import annotations

from langgraph.graph import END, START, StateGraph

from plan_approve_build.nodes.done import done, escalated
from plan_approve_build.nodes.escalation import make_escalation_node
from plan_approve_build.nodes.gate import make_gate_node
from plan_approve_build.nodes.plan import make_plan_node
from plan_approve_build.nodes.stubs import STUB_KINDS, make_stub_node
from plan_approve_build.pipeline_schema import PipelineConfig, StageConfig
from plan_approve_build.state import PipelineState


def _executor_for(index: int, stage: StageConfig, stages: list[StageConfig]):
    next_stage = stages[index + 1] if index + 1 < len(stages) else None
    next_is_gate = next_stage is not None and next_stage.kind == "gate"

    if stage.kind == "plan":
        return make_plan_node(stage.id, next_is_gate=next_is_gate)
    if stage.kind == "gate":
        # The stage the gate reviews is the one compiled before it.
        previous = stages[index - 1].id if index > 0 else None
        return make_gate_node(stage.id, stage.gate, previous)
    if stage.kind in STUB_KINDS:
        return make_stub_node(stage.id, stage.kind, next_is_gate=next_is_gate)
    if stage.kind == "escalated":
        return escalated
    raise ValueError(f"unhandled stage kind: {stage.kind}")  # pragma: no cover


def _gate_router(previous_id: str, next_id: str):
    """Decision routing for a gate stage: approve -> next, escalate -> the
    escalation decision point, reject -> the previous stage (unlimited)."""

    def route(state: PipelineState) -> str:
        decision = state.get("gate")
        if decision is not None:
            action = decision.get("action")
            if action == "approve":
                return next_id
            if action == "escalate":
                return "escalated"
        return previous_id

    return route


def _escalation_router(stages: list[StageConfig]):
    """Routing after the escalation decision point: cancel -> END,
    continue -> BACK TO THE GATE itself (resume the decision; the work stage
    is not re-run), restart -> the first stage."""
    first = stages[0].id
    ids = {s.id for s in stages}

    def route(state: PipelineState) -> str:
        choice = state.get("escalation_choice")
        if choice == "cancel":
            return END
        if choice == "continue":
            context = state.get("escalation") or {}
            gate = context.get("gate")
            if gate in ids:
                return gate
            previous = context.get("previous")
            return previous if previous in ids else first
        return first

    return route


def compile_pipeline(config: PipelineConfig, checkpointer=None):
    stages = config.stages
    builder = StateGraph(PipelineState)

    for index, stage in enumerate(stages):
        builder.add_node(stage.id, _executor_for(index, stage, stages))
    builder.add_node("done", done)
    # The built-in "escalated" node is the escalation DECISION point (not
    # terminal): it interrupts, and the router below picks the target from
    # the applied choice.
    builder.add_node("escalated", make_escalation_node(stages[0].id))

    builder.add_edge(START, stages[0].id)

    for index, stage in enumerate(stages):
        next_stage = stages[index + 1] if index + 1 < len(stages) else None

        if stage.kind == "gate":
            previous_id = stages[index - 1].id
            next_id = next_stage.id if next_stage is not None else "done"
            router = _gate_router(previous_id, next_id)
            targets = {previous_id: previous_id, next_id: next_id, "escalated": "escalated"}
            builder.add_conditional_edges(stage.id, router, targets)
        elif stage.kind == "escalated":
            # terminal: the escalated executor sets status; go straight to END
            builder.add_edge(stage.id, END)
        elif next_stage is not None:
            builder.add_edge(stage.id, next_stage.id)
        else:
            builder.add_edge(stage.id, "done")

    builder.add_edge("done", END)
    escalation_targets = {s.id: s.id for s in stages}
    escalation_targets[END] = END
    builder.add_conditional_edges("escalated", _escalation_router(stages), escalation_targets)

    return builder.compile(checkpointer=checkpointer)