"""Tests for the config-driven pipeline: schema validation, compiler, and the
Aegra factory's config loading + per-thread version pinning."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from plan_approve_build.graph import META_NS, PINS_NS, VERSIONS_NS, build_graph, graph
from plan_approve_build.pipeline_schema import (
    DEFAULT_PIPELINE_CONFIG,
    PipelineConfig,
)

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


def _run(graph_obj, config_dict, resume=None):
    cfg = {"configurable": {"thread_id": "t1"}}
    if resume is None:
        return graph_obj.invoke(config_dict, cfg)
    return graph_obj.invoke(Command(resume=resume), cfg)


# --------------------------------------------------------------------------
# Schema validation
# --------------------------------------------------------------------------


def test_default_config_is_the_original_pipeline():
    assert DEFAULT_PIPELINE_CONFIG.version == 1
    assert [s.id for s in DEFAULT_PIPELINE_CONFIG.stages] == [
        "test_plan",
        "gate1",
        "test_run",
    ]
    assert [s.kind for s in DEFAULT_PIPELINE_CONFIG.stages] == ["plan", "gate", "test"]
    assert DEFAULT_PIPELINE_CONFIG.stages[1].gate.round_cap == 3
    assert DEFAULT_PIPELINE_CONFIG.stages[1].gate.note_required is True


@pytest.mark.parametrize(
    "config_dict, match",
    [
        # duplicate ids
        (
            {"version": 1, "stages": [{"id": "plan", "kind": "plan"}, {"id": "plan", "kind": "gate"}]},
            "duplicate",
        ),
        # reserved id
        (
            {"version": 1, "stages": [{"id": "plan", "kind": "plan"}, {"id": "done", "kind": "gate"}]},
            "reserved",
        ),
        # gate first (nothing to loop back to)
        ({"version": 1, "stages": [{"id": "gate1", "kind": "gate"}, {"id": "plan", "kind": "plan"}]},
         "must follow a work stage",
        ),
        # gate settings on a non-gate stage
        (
            {"version": 1, "stages": [{"id": "plan", "kind": "plan", "gate": {"round_cap": 2}}, {"id": "g", "kind": "gate"}]},
            "cannot carry gate settings",
        ),
        # bad id pattern
        ({"version": 1, "stages": [{"id": "Plan!", "kind": "plan"}, {"id": "g", "kind": "gate"}]},
         "pattern",
        ),
        # escalated not last
        (
            {"version": 1, "stages": [{"id": "plan", "kind": "plan"}, {"id": "end", "kind": "escalated"}, {"id": "g2", "kind": "plan"}]},
            "must be the last",
        ),
    ],
)
def test_invalid_configs_rejected(config_dict, match):
    with pytest.raises(Exception, match=match):
        PipelineConfig.model_validate(config_dict)


def test_gate_settings_defaults():
    config = PipelineConfig.model_validate(
        {"version": 2, "stages": [{"id": "plan", "kind": "plan"}, {"id": "g", "kind": "gate"}]}
    )
    assert config.stages[1].gate.round_cap == 3
    assert config.stages[1].gate.note_required is True


# --------------------------------------------------------------------------
# Compiler
# --------------------------------------------------------------------------


THREE_STAGE = PipelineConfig.model_validate(
    {
        "version": 2,
        "stages": [
            {"id": "plan", "kind": "plan"},
            {"id": "build", "kind": "implement"},
            {"id": "review_gate", "kind": "gate", "gate": {"round_cap": 2, "note_required": True}},
        ],
    }
)


def test_multi_stage_config_runs_sequentially_then_gates():
    g = build_graph(checkpointer=MemorySaver(), config=THREE_STAGE)
    result = _run(g, _initial())

    # plan + build run, then the gate interrupts (stub stages pass through).
    assert "__interrupt__" in result
    assert result["status"] == "awaiting_gate"
    intr = result["__interrupt__"][0]
    assert intr.value["kind"] == "review_gate"
    assert result["round"] == 1

    result = _run(g, _initial(), resume={"action": "approve", "note": None})
    assert result["status"] == "done"


def test_multi_stage_gate_cap_is_per_gate():
    g = build_graph(checkpointer=MemorySaver(), config=THREE_STAGE)
    result = _run(g, _initial())

    # cap = 2 for this gate: reject twice -> escalated.
    result = _run(g, _initial(), resume={"action": "reject", "note": "first"})
    assert "__interrupt__" in result  # looped back, gate re-paused
    result = _run(g, _initial(), resume={"action": "reject", "note": "second"})
    assert "__interrupt__" not in result
    assert result["status"] == "escalated"
    assert result["gate_attempts"]["review_gate"] == 2


def test_stub_stages_keep_status_running_before_gate():
    config = PipelineConfig.model_validate(
        {
            "version": 3,
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "build", "kind": "implement"},
                {"id": "g", "kind": "gate"},
            ],
        }
    )
    g = build_graph(checkpointer=MemorySaver(), config=config)
    result = _run(g, _initial())
    # plan ran (next=build -> running), build ran (next=gate -> awaiting_gate)
    assert result["status"] == "awaiting_gate"
    assert result["round"] == 1  # only the plan stage counts rounds


def test_escalated_stage_is_terminal():
    config = PipelineConfig.model_validate(
        {
            "version": 4,
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "give_up", "kind": "escalated"},
            ],
        }
    )
    g = build_graph(checkpointer=MemorySaver(), config=config)
    result = _run(g, _initial())
    assert "__interrupt__" not in result
    assert result["status"] == "escalated"


def test_default_config_graph_nodes():
    g = build_graph(checkpointer=MemorySaver())
    assert {"test_plan", "gate1", "test_run", "done", "escalated"} <= set(g.nodes)


# --------------------------------------------------------------------------
# Factory: store loading + version pinning
# --------------------------------------------------------------------------


class FakeStore:
    """Minimal BaseStore stand-in: aget/aput over an in-memory dict."""

    def __init__(self, items=None):
        self.items = items or {}

    async def aget(self, namespace, key):
        value = self.items.get((tuple(namespace), key))
        if value is None:
            return None
        return SimpleNamespace(value=value)

    async def aput(self, namespace, key, value):
        self.items[(tuple(namespace), key)] = value


def _runtime(store):
    return SimpleNamespace(store=store)


def _config_v2():
    return {
        "version": 2,
        "stages": [
            {"id": "plan", "kind": "plan"},
            {"id": "build", "kind": "implement"},
            {"id": "gate1", "kind": "gate"},
        ],
    }


def test_factory_empty_store_uses_default():
    runtime = _runtime(FakeStore())
    g = asyncio.run(graph({"configurable": {"thread_id": "a"}}, runtime))
    assert {"test_plan", "gate1", "test_run", "done", "escalated"} <= set(g.nodes)


def test_factory_no_store_uses_default():
    runtime = SimpleNamespace(store=None)
    g = asyncio.run(graph({"configurable": {"thread_id": "a"}}, runtime))
    assert {"test_plan", "gate1", "test_run"} <= set(g.nodes)


def test_factory_uses_latest_and_pins_thread():
    store = FakeStore(
        {
            (META_NS, "latest"): {"version": 2},
            (VERSIONS_NS, "v2"): _config_v2(),
        }
    )
    runtime = _runtime(store)
    g = asyncio.run(graph({"configurable": {"thread_id": "thread-x"}}, runtime))

    assert {"plan", "build", "gate1"} <= set(g.nodes)
    # pin written for the thread
    assert store.items[(PINS_NS, "thread-x")] == {"version": 2}


def test_factory_respects_existing_pin_over_newer_latest():
    store = FakeStore(
        {
            (META_NS, "latest"): {"version": 2},
            (VERSIONS_NS, "v1"): DEFAULT_PIPELINE_CONFIG.model_dump(),
            (VERSIONS_NS, "v2"): _config_v2(),
            (PINS_NS, "thread-y"): {"version": 1},
        }
    )
    runtime = _runtime(store)
    g = asyncio.run(graph({"configurable": {"thread_id": "thread-y"}}, runtime))

    # v1 (the pinned pipeline) — no "build" stage despite v2 being latest.
    assert {"test_plan", "gate1", "test_run", "done", "escalated"} <= set(g.nodes)
    assert "build" not in g.nodes


def test_factory_invalid_stored_config_raises():
    store = FakeStore(
        {
            (META_NS, "latest"): {"version": 9},
            (VERSIONS_NS, "v9"): {"version": 9, "stages": [{"id": "plan", "kind": "nope"}]},
        }
    )
    runtime = _runtime(store)
    with pytest.raises(Exception):
        asyncio.run(graph({"configurable": {"thread_id": "z"}}, runtime))


def test_test_stage_waits_then_reports():
    """The simulated test stage waits a few seconds, then reports a result."""
    from plan_approve_build.nodes.stubs import TEST_STAGE_DELAY_SECONDS

    config = PipelineConfig.model_validate(
        {"version": 1, "stages": [{"id": "t", "kind": "test"}]}
    )
    g = build_graph(config=config)  # no checkpointer: plain invoke, no config
    started = time.monotonic()
    result = g.invoke(_initial())
    elapsed = time.monotonic() - started
    # time.sleep never returns early, so the floor is exact.
    assert elapsed >= TEST_STAGE_DELAY_SECONDS
    assert "TEST OK" in result["test_output"]
    assert result["status"] == "done"