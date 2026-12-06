"""Unit tests for the pipeline graph (MemorySaver — pure orchestration logic)."""

from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from plan_approve_build.graph import build_graph
from plan_approve_build.state import MAX_ROUNDS

ISSUE = "Add rate limiting to /api/build"


def _initial(issue: str = ISSUE) -> dict:
    return {
        "issue": issue,
        "plan": "",
        "gate": None,
        "feedback": None,
        "round": 0,
        "status": "planning",
    }


def _new_graph(thread_id: str):
    graph = build_graph(checkpointer=MemorySaver())
    return graph, {"configurable": {"thread_id": thread_id}}


def test_approve_path_reaches_done():
    graph, config = _new_graph("approve")
    result = graph.invoke(_initial(), config)

    # Paused at GATE 1 with a renderable payload.
    assert "__interrupt__" in result
    intr = result["__interrupt__"][0]
    assert intr.value["kind"] == "gate1"
    assert intr.value["round"] == 1
    # Renderable payload: the plan carries step text. (The stub no longer
    # echoes the issue text — the gate card shows the issue title instead.)
    assert "Read the issue" in intr.value["plan"]

    result = graph.invoke(Command(resume={"action": "approve", "note": None}), config)
    assert "__interrupt__" not in result
    assert result["status"] == "done"
    assert result["round"] == 1
    assert result["gate"] == {"action": "approve", "note": None}


def test_reject_loops_back_with_feedback_then_escalates():
    graph, config = _new_graph("reject")
    result = graph.invoke(_initial(), config)
    assert "__interrupt__" in result
    assert result["round"] == 1

    # Round 1 reject -> plan round 2, feedback carried into the plan.
    result = graph.invoke(
        Command(resume={"action": "reject", "note": "misses the retry path"}), config
    )
    assert "__interrupt__" in result
    assert result["round"] == 2
    assert "misses the retry path" in result["plan"]

    # Round 2 reject -> plan round 3.
    result = graph.invoke(
        Command(resume={"action": "reject", "note": "still wrong"}), config
    )
    assert "__interrupt__" in result
    assert result["round"] == 3

    # Round 3 reject -> round cap hit -> escalated, no further gate.
    result = graph.invoke(
        Command(resume={"action": "reject", "note": "nope"}), config
    )
    assert "__interrupt__" not in result
    assert result["status"] == "escalated"
    assert result["round"] == MAX_ROUNDS


def test_reject_without_note_is_rejected():
    graph, config = _new_graph("no-note")
    graph.invoke(_initial(), config)
    try:
        graph.invoke(Command(resume={"action": "reject", "note": None}), config)
        raised = False
    except ValueError:
        raised = True
    assert raised, "reject without a note must raise (no 'no' without a note)"


def test_invalid_action_is_rejected():
    graph, config = _new_graph("bad-action")
    graph.invoke(_initial(), config)
    try:
        graph.invoke(Command(resume={"action": "maybe", "note": None}), config)
        raised = False
    except ValueError:
        raised = True
    assert raised