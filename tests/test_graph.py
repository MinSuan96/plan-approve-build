"""Unit tests for the pipeline graph (MemorySaver — pure orchestration logic)."""

from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from plan_approve_build.graph import build_graph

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


def test_reject_loops_back_with_feedback_unbounded():
    """Manual rejects are human decisions: they loop back indefinitely and
    never auto-escalate (the old round-cap behavior is gone; round_cap is
    reserved for future autonomous loops)."""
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

    # Round 2 reject -> round 3: no cap; the gate simply re-pauses.
    result = graph.invoke(
        Command(resume={"action": "reject", "note": "still wrong"}), config
    )
    assert "__interrupt__" in result
    assert result["round"] == 3
    assert result["status"] == "awaiting_gate"


def test_gate_escalate_pauses_at_escalation_decision():
    """Escalate is an explicit gate action: the run pauses at the escalation
    decision point instead of dead-ending."""
    graph, config = _new_graph("escalate")
    graph.invoke(_initial(), config)
    result = graph.invoke(Command(resume={"action": "escalate", "note": None}), config)
    assert "__interrupt__" in result
    intr = result["__interrupt__"][0]
    assert intr.value["kind"] == "escalation"
    assert intr.value["gate"] == "gate1"
    assert intr.value["previous"] == "test_plan"
    assert result["status"] == "escalated"


def test_escalation_restart_resets_the_pipeline():
    graph, config = _new_graph("esc-restart")
    graph.invoke(_initial(), config)
    graph.invoke(Command(resume={"action": "escalate", "note": None}), config)
    result = graph.invoke(Command(resume={"action": "restart"}), config)
    # Full reset: the first stage re-runs (round back to 1), gate re-pauses,
    # the previous decision is cleared.
    assert "__interrupt__" in result
    intr = result["__interrupt__"][0]
    assert intr.value["kind"] == "gate1"
    assert result["round"] == 1
    assert result["gate"] is None


def test_escalation_restart_with_rewritten_issue():
    graph, config = _new_graph("esc-rewrite")
    graph.invoke(_initial(), config)
    graph.invoke(Command(resume={"action": "escalate", "note": None}), config)
    result = graph.invoke(
        Command(
            resume={
                "action": "restart",
                "issue": "  a rewritten issue  ",
                "title": "  a rewritten title  ",
            }
        ),
        config,
    )
    assert result["issue"] == "a rewritten issue"
    assert result["title"] == "a rewritten title"
    assert "__interrupt__" in result


def test_escalation_continue_returns_to_the_gate():
    """Continue resumes the decision: the pipeline goes back to the gate
    itself — the work stage is NOT re-run and rounds are unchanged."""
    graph, config = _new_graph("esc-continue")
    result = graph.invoke(_initial(), config)
    assert result["round"] == 1
    graph.invoke(Command(resume={"action": "escalate", "note": None}), config)
    result = graph.invoke(Command(resume={"action": "continue"}), config)
    assert "__interrupt__" in result
    intr = result["__interrupt__"][0]
    assert intr.value["kind"] == "gate1"  # back at the gate
    assert result["round"] == 1  # no re-plan: the round is unchanged
    assert result["status"] == "awaiting_gate"


def test_escalation_cancel_terminates_as_cancelled():
    graph, config = _new_graph("esc-cancel")
    graph.invoke(_initial(), config)
    graph.invoke(Command(resume={"action": "escalate", "note": None}), config)
    result = graph.invoke(Command(resume={"action": "cancel"}), config)
    assert "__interrupt__" not in result
    assert result["status"] == "cancelled"


def test_invalid_escalation_action_raises():
    graph, config = _new_graph("esc-bad")
    graph.invoke(_initial(), config)
    graph.invoke(Command(resume={"action": "escalate", "note": None}), config)
    try:
        graph.invoke(Command(resume={"action": "give_up"}), config)
        raised = False
    except ValueError:
        raised = True
    assert raised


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