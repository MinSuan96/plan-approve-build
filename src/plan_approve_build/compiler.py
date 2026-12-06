"""Compile a PipelineConfig into a LangGraph StateGraph.

Topology rules (deliberately narrow):
- stages execute in order;
- a gate approves -> next stage (or ``done`` when it was the last stage);
- a gate rejects -> the PREVIOUS stage with feedback, counted in that gate's
  ``gate_attempts``; once the count reaches the gate's ``round_cap`` the run
  goes to ``escalated`` instead;
- ``escalated`` kind stages are terminal and must be last.
"""

from __future__ import annotations

from langgraph.graph import END, START, StateGraph

from plan_approve_build.nodes.done import done, escalated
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
        return make_gate_node(stage.id, stage.gate, previous)  # type: ignore[arg-type]
    if stage.kind in STUB_KINDS:
        return make_stub_node(stage.id, stage.kind, next_is_gate=next_is_gate)
    if stage.kind == "escalated":
        return escalated
    raise ValueError(f"unhandled stage kind: {stage.kind}")  # pragma: no cover


def _gate_router(stage: StageConfig, previous_id: str, next_id: str):
    """Reject-loop / escalation routing for a gate stage.

    The cap lives in the edge, not inside the gate node, so resume semantics
    stay simple. Each gate counts its own rejects (gate_attempts[stage.id]).
    """

    def route(state: PipelineState) -> str:
        decision = state.get("gate")
        if decision is not None and decision["action"] == "approve":
            return next_id
        attempts = (state.get("gate_attempts") or {}).get(stage.id, 0)
        if attempts >= stage.gate.round_cap:  # type: ignore[union-attr]
            return "escalated"
        return previous_id

    return route


def compile_pipeline(config: PipelineConfig, checkpointer=None):
    stages = config.stages
    builder = StateGraph(PipelineState)

    for index, stage in enumerate(stages):
        builder.add_node(stage.id, _executor_for(index, stage, stages))
    builder.add_node("done", done)
    builder.add_node("escalated", escalated)

    builder.add_edge(START, stages[0].id)

    for index, stage in enumerate(stages):
        next_stage = stages[index + 1] if index + 1 < len(stages) else None

        if stage.kind == "gate":
            previous_id = stages[index - 1].id
            next_id = next_stage.id if next_stage is not None else "done"
            router = _gate_router(stage, previous_id, next_id)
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
    builder.add_edge("escalated", END)

    return builder.compile(checkpointer=checkpointer)