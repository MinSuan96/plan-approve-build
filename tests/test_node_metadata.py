"""Unit tests for the run-timing metadata (issue #35): ``started_at`` /
``completed_at`` / ``config_name`` / ``node_runs`` / ``stage_models``.

The graph runs against ``tests/mock_opencode.py`` (MemorySaver + mocked
OpenCode/GitHub), like tests/test_graph.py. The timing wrapper
(nodes/timing.py) wraps EVERY compiled node, so these tests cover the whole
surface: the first-run metadata, the per-attempt log across a reject loop,
the gate-interrupt resume REUSING the open attempt (the live store marker
carries the true start), ``completed_at`` on every terminal path, the
resolved model recording, the per-stage cap, and legacy checkpoints (no
metadata fields at all) still running.
"""

from __future__ import annotations

from datetime import datetime

from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from mock_opencode import mock_services
from plan_approve_build.graph import build_graph
from plan_approve_build.nodes.timing import NODE_RUNS_KEEP
from plan_approve_build.pipeline_schema import PipelineConfig

ISSUE = "Add rate limiting to /api/build"

# The timing wrapper's live-marker namespace (mirrors the mock services'
# user-scoped convention — set on the services in the marker tests; the
# default mock wiring leaves it unset and the markers are skipped).
NODES_NS = ("users", "anonymous", "pipeline", "nodes")


def _initial(issue: str = ISSUE) -> dict:
    return {
        "issue": issue,
        "repo": "demo",
        "plan": "",
        "gate": None,
        "feedback": None,
        "round": 0,
        "status": "planning",
    }


def _minimal_config(name: str = "minimal"):
    """plan -> gate1: the smallest config that exercises gate/escalation."""
    return PipelineConfig.model_validate(
        {
            "name": name,
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "gate1", "kind": "gate"},
            ],
        }
    )


def _new_graph(thread_id: str, config=None):
    services, mock, gh = mock_services()
    graph = build_graph(
        checkpointer=MemorySaver(), config=config or _minimal_config(), services=services
    )
    cfg = {"configurable": {"thread_id": thread_id}}
    return graph, cfg, mock, gh


def _marker(services, thread_id: str, stage_id: str) -> dict | None:
    """The live start marker for a stage (None when absent/unwired)."""
    ns = getattr(services, "nodes_ns", None)
    if ns is None:
        return None
    item = services.store.get(tuple(ns) + (thread_id,), stage_id)
    return getattr(item, "value", None) if item is not None else None


def _parse(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


# --------------------------------------------------------------------------
# First-run metadata + the per-attempt log
# --------------------------------------------------------------------------


def test_first_run_records_started_at_config_name_and_node_runs():
    graph, cfg, mock, gh = _new_graph("meta-first")
    result = graph.invoke(_initial(), cfg)

    # Paused at the gate — the plan stage already ran and committed.
    assert "__interrupt__" in result
    assert result["started_at"], "the first run must record when it started"
    assert result["config_name"] == "minimal"
    # Parseable ISO-8601 (the timeline events' format).
    _parse(result["started_at"])

    plan_runs = result["node_runs"]["plan"]
    assert len(plan_runs) == 1
    entry = plan_runs[0]
    assert entry["run"] == 1
    _parse(entry["started_at"])
    _parse(entry["completed_at"])
    assert entry["completed_at"] >= entry["started_at"]
    assert isinstance(entry["duration_s"], (int, float)) and entry["duration_s"] >= 0
    # The attempt's status is the returned delta's (the plan stage paused
    # at the gate -> awaiting_gate).
    assert entry["status"] == "awaiting_gate"
    # The gate's own entry is NOT committed yet (it is the interrupting
    # node — its updates land when it returns).
    assert "gate1" not in result.get("node_runs", {})


def test_reject_loop_grows_node_runs_per_attempt():
    graph, cfg, mock, gh = _new_graph("meta-reject")
    graph.invoke(_initial(), cfg)
    result = graph.invoke(
        Command(resume={"action": "reject", "note": "misses the retry path", "reject_target": "plan"}),
        cfg,
    )

    assert "__interrupt__" in result
    assert result["round"] == 2
    plan_runs = result["node_runs"]["plan"]
    # Two attempts, newest last, each with its own run number + timing.
    assert [e["run"] for e in plan_runs] == [1, 2]
    for entry in plan_runs:
        _parse(entry["started_at"])
        _parse(entry["completed_at"])
        assert isinstance(entry["duration_s"], (int, float)) and entry["duration_s"] >= 0
    # The attempts counter and the node_runs log agree (both count attempts).
    assert result["attempts"]["plan"] == 2


def test_completed_at_on_the_done_node():
    graph, cfg, mock, gh = _new_graph("meta-done")
    graph.invoke(_initial(), cfg)
    result = graph.invoke(Command(resume={"action": "approve", "note": None}), cfg)

    assert "__interrupt__" not in result
    assert result["status"] == "done"
    # The terminal path records WHEN the pipeline completed — the issue's
    # "time taken" is completed_at - started_at.
    assert result["completed_at"]
    _parse(result["completed_at"])
    assert result["completed_at"] >= result["started_at"]
    # The done node's own attempt is logged too (internal node).
    done_runs = result["node_runs"]["done"]
    assert len(done_runs) == 1 and done_runs[0]["run"] == 1
    assert done_runs[0]["status"] == "done"


# --------------------------------------------------------------------------
# The gate interrupt: the open attempt is REUSED (no duplicate entry)
# --------------------------------------------------------------------------


def test_gate_interrupt_leaves_the_entry_open_and_the_resume_reuses_it():
    services, mock, gh = mock_services()
    # Wire the live-marker namespace (the default mock wiring leaves it
    # unset — the marker is the resume's reuse source).
    services.nodes_ns = NODES_NS
    graph = build_graph(
        checkpointer=MemorySaver(), config=_minimal_config(), services=services
    )
    thread_id = "meta-gate-resume"
    cfg = {"configurable": {"thread_id": thread_id}}

    # First leg: plan runs, the gate interrupts. The marker carries the
    # gate attempt's TRUE start (written on node entry, before the wait);
    # the plan stage's marker is gone (it returned normally).
    result = graph.invoke(_initial(), cfg)
    assert "__interrupt__" in result
    marker = _marker(services, thread_id, "gate1")
    assert marker is not None, "the interrupting node's live marker must stay"
    assert marker["run"] == 1
    original_start = marker["started_at"]
    assert _marker(services, thread_id, "plan") is None

    # The human decides (the wait is part of the attempt). Resume: the gate
    # re-executes from the top and REUSES the open attempt — the committed
    # entry keeps the ORIGINAL started_at, and there is exactly ONE entry.
    result = graph.invoke(Command(resume={"action": "approve", "note": None}), cfg)
    assert "__interrupt__" not in result
    gate_runs = result["node_runs"]["gate1"]
    assert len(gate_runs) == 1, "the resume must reuse the open attempt, not duplicate it"
    assert gate_runs[0]["run"] == 1
    assert gate_runs[0]["started_at"] == original_start
    _parse(gate_runs[0]["completed_at"])
    assert gate_runs[0]["completed_at"] >= original_start
    # The marker is consumed on return.
    assert _marker(services, thread_id, "gate1") is None


# --------------------------------------------------------------------------
# completed_at on the escalation terminal branches
# --------------------------------------------------------------------------


def _escalate_then_decide(graph, cfg, action: str) -> dict:
    """Gate -> escalate -> the decision point -> the terminal decision."""
    graph.invoke(_initial(), cfg)
    result = graph.invoke(Command(resume={"action": "escalate"}), cfg)
    assert "__interrupt__" in result
    assert result["__interrupt__"][0].value["kind"] == "escalation"
    return graph.invoke(Command(resume={"action": action}), cfg)


def test_completed_at_on_escalation_cancel():
    graph, cfg, mock, gh = _new_graph("meta-cancel")
    result = _escalate_then_decide(graph, cfg, "cancel")
    assert result["status"] == "cancelled"
    assert result["completed_at"]
    _parse(result["completed_at"])
    assert result["completed_at"] >= result["started_at"]


def test_completed_at_on_escalation_done():
    graph, cfg, mock, gh = _new_graph("meta-esc-done")
    result = _escalate_then_decide(graph, cfg, "done")
    assert result["status"] == "done"
    assert result["completed_at"]
    _parse(result["completed_at"])
    assert result["completed_at"] >= result["started_at"]


# --------------------------------------------------------------------------
# The resolved model (stage_models)
# --------------------------------------------------------------------------


def test_stage_models_record_the_resolved_model():
    config = PipelineConfig.model_validate(
        {
            "name": "with-model",
            "stages": [
                {"id": "plan", "kind": "plan", "work": {"model": "test/model-1"}},
                {"id": "gate1", "kind": "gate"},
            ],
        }
    )
    graph, cfg, mock, gh = _new_graph("meta-model", config=config)
    result = graph.invoke(_initial(), cfg)

    assert "__interrupt__" in result
    # The model the stage ACTUALLY ran on (after any auto-resolution).
    assert result["stage_models"]["plan"]["model"] == "test/model-1"
    _parse(result["stage_models"]["plan"]["at"])
    # The timing wrapper copied it into the attempt's node_runs entry.
    assert result["node_runs"]["plan"][-1]["model"] == "test/model-1"


# --------------------------------------------------------------------------
# Legacy checkpoints + the per-stage cap
# --------------------------------------------------------------------------


def test_legacy_checkpoint_without_the_new_fields_still_runs():
    """A thread checkpointed before the metadata existed carries NONE of the
    new fields — the graph runs unchanged and the log starts fresh, seeded
    from the attempts counter so run numbers keep joining."""
    graph, cfg, mock, gh = _new_graph("meta-legacy")
    result = graph.invoke(
        # Legacy-shaped input: no node_runs / started_at / stage_models.
        {"issue": ISSUE, "repo": "demo", "status": "planning"},
        cfg,
    )
    assert "__interrupt__" in result
    assert result["started_at"]
    assert len(result["node_runs"]["plan"]) == 1
    assert result["node_runs"]["plan"][0]["run"] == 1


def test_node_runs_capped_per_stage_with_run_numbers_intact():
    graph, cfg, mock, gh = _new_graph("meta-cap")
    graph.invoke(_initial(), cfg)
    # Seed the stage's log past the cap (runs 1..10, all closed) — the next
    # attempt continues from the NEWEST run number and the cap holds.
    seeded = {
        "gate1": [
            {
                "run": n,
                "started_at": "2026-01-01T00:00:00+00:00",
                "completed_at": "2026-01-01T00:00:05+00:00",
                "duration_s": 5.0,
                "status": "awaiting_gate",
            }
            for n in range(1, 11)
        ]
    }
    graph.update_state(cfg, {"node_runs": seeded})
    result = graph.invoke(Command(resume={"action": "approve", "note": None}), cfg)

    assert "__interrupt__" not in result
    gate_runs = result["node_runs"]["gate1"]
    assert len(gate_runs) == NODE_RUNS_KEEP
    # The run numbers continue from the newest seeded run (11) — the cap is
    # display-safe: entries carry their own numbers.
    assert [e["run"] for e in gate_runs] == list(range(11 - NODE_RUNS_KEEP + 1, 12))
