"""The pipeline graph.

Skeleton scope (one gate):

    START -> plan -> gate -> approve -> done  -> END
                          -> reject (round < 3) -> plan   (feedback appended)
                          -> reject (round = 3) -> escalated -> END

GATES 2-4, CI, review and testing stages extend this shape naturally in later
phases: more nodes + more interrupt() gates on the same state.
"""

from __future__ import annotations

from langgraph.graph import END, START, StateGraph

from plan_approve_build.nodes.done import done, escalated
from plan_approve_build.nodes.gate import gate
from plan_approve_build.nodes.plan import plan
from plan_approve_build.state import MAX_ROUNDS, PipelineState


def route_after_gate(state: PipelineState) -> str:
    """Round cap lives in the edge, not inside the gate node, so resume
    semantics stay simple."""
    decision = state.get("gate")
    if decision is not None and decision["action"] == "approve":
        return "done"
    if state.get("round", 0) >= MAX_ROUNDS:
        return "escalated"
    return "plan"


def build_graph(checkpointer=None):
    builder = StateGraph(PipelineState)
    builder.add_node("plan", plan)
    builder.add_node("gate", gate)
    builder.add_node("done", done)
    builder.add_node("escalated", escalated)

    builder.add_edge(START, "plan")
    builder.add_edge("plan", "gate")
    builder.add_conditional_edges(
        "gate",
        route_after_gate,
        {"plan": "plan", "done": "done", "escalated": "escalated"},
    )
    builder.add_edge("done", END)
    builder.add_edge("escalated", END)

    return builder.compile(checkpointer=checkpointer)


# Module-level graph for aegra.json
graph = build_graph()