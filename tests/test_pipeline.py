"""Tests for the config-driven pipeline: schema validation, compiler, and the
Aegra factory's config loading + per-thread config pinning."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from plan_approve_build.graph import (
    CONFIGS_NS,
    META_NS,
    PINS_NS,
    VERSIONS_NS,
    build_graph,
    graph,
    user_scoped,
)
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
    assert DEFAULT_PIPELINE_CONFIG.name == "default"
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
            {"name": "c", "stages": [{"id": "plan", "kind": "plan"}, {"id": "plan", "kind": "gate"}]},
            "duplicate",
        ),
        # reserved id
        (
            {"name": "c", "stages": [{"id": "plan", "kind": "plan"}, {"id": "done", "kind": "gate"}]},
            "reserved",
        ),
        # gate first (nothing to loop back to)
        ({"name": "c", "stages": [{"id": "gate1", "kind": "gate"}, {"id": "plan", "kind": "plan"}]},
         "must follow a work stage",
        ),
        # gate settings on a non-gate stage
        (
            {"name": "c", "stages": [{"id": "plan", "kind": "plan", "gate": {"round_cap": 2}}, {"id": "g", "kind": "gate"}]},
            "cannot carry gate settings",
        ),
        # bad id pattern
        ({"name": "c", "stages": [{"id": "Plan!", "kind": "plan"}, {"id": "g", "kind": "gate"}]},
         "pattern",
        ),
        # escalated not last
        (
            {"name": "c", "stages": [{"id": "plan", "kind": "plan"}, {"id": "end", "kind": "escalated"}, {"id": "g2", "kind": "plan"}]},
            "must be the last",
        ),
    ],
)
def test_invalid_configs_rejected(config_dict, match):
    with pytest.raises(Exception, match=match):
        PipelineConfig.model_validate(config_dict)


def test_gate_settings_defaults():
    config = PipelineConfig.model_validate(
        {"name": "c", "stages": [{"id": "plan", "kind": "plan"}, {"id": "g", "kind": "gate"}]}
    )
    assert config.stages[1].gate.round_cap == 3
    assert config.stages[1].gate.note_required is True


# --------------------------------------------------------------------------
# Compiler
# --------------------------------------------------------------------------


THREE_STAGE = PipelineConfig.model_validate(
    {
        "name": "three",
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


def test_manual_rejects_are_unlimited():
    """Rejects are human decisions: no cap escalation, even with a low
    round_cap (reserved for future autonomous loops). The per-gate tally
    keeps counting — informational only."""
    g = build_graph(checkpointer=MemorySaver(), config=THREE_STAGE)
    _run(g, _initial())  # round_cap = 2 on review_gate

    for _ in range(3):  # more rejects than the old cap allowed
        result = _run(g, _initial(), resume={"action": "reject", "note": "again"})
        assert "__interrupt__" in result  # looped back, gate re-paused
    assert result["status"] == "awaiting_gate"
    assert result["gate_attempts"]["review_gate"] == 3


def test_stub_stages_keep_status_running_before_gate():
    config = PipelineConfig.model_validate(
        {
            "name": "c",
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
            "name": "c",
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


def test_timeline_accumulates_across_reject_loop():
    """Run activity is checkpointed: every executor appends an event, and the
    history spans the whole reject loop — not just the latest stream."""
    g = build_graph(checkpointer=MemorySaver(), config=THREE_STAGE)
    result = _run(g, _initial())
    assert [e["node"] for e in result["timeline"]] == ["plan", "build"]
    # plan's next stage is work (-> "running"); build's next is the gate
    # (-> "awaiting_gate") — each node records the status it wrote.
    assert result["timeline"][0]["delta"]["status"] == "running"
    assert result["timeline"][1]["delta"]["status"] == "awaiting_gate"
    assert all(e["at"] for e in result["timeline"])

    # Reject routes back to the stage before the gate ("build"), which reruns
    # and re-pauses at the gate — the history keeps every hop.
    result = _run(g, _initial(), resume={"action": "reject", "note": "first"})
    assert [e["node"] for e in result["timeline"]] == [
        "plan",
        "build",
        "review_gate",
        "build",
    ]
    gate_events = [e for e in result["timeline"] if "gate" in e["delta"]]
    assert gate_events[0]["delta"]["gate"] == {"action": "reject", "note": "first"}


def test_default_config_graph_nodes():
    g = build_graph(checkpointer=MemorySaver())
    assert {"test_plan", "gate1", "test_run", "done", "escalated"} <= set(g.nodes)


# --------------------------------------------------------------------------
# Factory: store loading + per-thread config pinning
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


def _ns(relative):
    """Seed keys the way the HTTP API stores them (user-scoped). The factory
    gets the same scoping via ``user_scoped`` — runs here have no auth user,
    so they resolve to "anonymous"."""
    return user_scoped("anonymous", relative)


def _config_two():
    return {
        "name": "two",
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


def test_factory_uses_default_config_and_pins_thread():
    store = FakeStore(
        {
            (_ns(META_NS), "default"): {"name": "two"},
            (_ns(CONFIGS_NS), "two"): _config_two(),
        }
    )
    runtime = _runtime(store)
    g = asyncio.run(graph({"configurable": {"thread_id": "thread-x"}}, runtime))

    assert {"plan", "build", "gate1"} <= set(g.nodes)
    # Pin written for the thread: name + snapshot of the resolved config.
    pin = store.items[(_ns(PINS_NS), "thread-x")]
    assert pin["name"] == "two"
    assert pin["config"] == _config_two()


def test_factory_respects_pinned_name_over_newer_default():
    store = FakeStore(
        {
            (_ns(META_NS), "default"): {"name": "two"},
            (_ns(CONFIGS_NS), "one"): DEFAULT_PIPELINE_CONFIG.model_dump(),
            (_ns(CONFIGS_NS), "two"): _config_two(),
            (_ns(PINS_NS), "thread-y"): {"name": "one"},
        }
    )
    runtime = _runtime(store)
    g = asyncio.run(graph({"configurable": {"thread_id": "thread-y"}}, runtime))

    # "one" (the pinned config) — no "build" stage despite "two" being default.
    assert {"test_plan", "gate1", "test_run", "done", "escalated"} <= set(g.nodes)
    assert "build" not in g.nodes


def test_factory_pin_snapshot_survives_config_edit():
    """Once a thread has run, editing the config must not change its graph."""
    store = FakeStore(
        {
            (_ns(META_NS), "default"): {"name": "c"},
            (_ns(CONFIGS_NS), "c"): _config_two(),
        }
    )
    runtime = _runtime(store)
    asyncio.run(graph({"configurable": {"thread_id": "thread-s"}}, runtime))

    # Someone edits config "c" in place; thread-s must keep the old graph.
    store.items[(_ns(CONFIGS_NS), "c")] = {
        "name": "c",
        "stages": [{"id": "solo", "kind": "plan"}, {"id": "g", "kind": "gate"}],
    }
    g = asyncio.run(graph({"configurable": {"thread_id": "thread-s"}}, runtime))
    assert {"plan", "build", "gate1"} <= set(g.nodes)
    assert "solo" not in g.nodes


def test_factory_legacy_version_pin_still_resolves():
    """Pins from the version-number era keep working via the legacy path."""
    store = FakeStore(
        {
            (_ns(VERSIONS_NS), "v2"): _config_two(),
            (_ns(PINS_NS), "old-thread"): {"version": 2},
        }
    )
    runtime = _runtime(store)
    g = asyncio.run(graph({"configurable": {"thread_id": "old-thread"}}, runtime))
    assert {"plan", "build", "gate1"} <= set(g.nodes)


def test_factory_legacy_default_pointer_fallback():
    """No default pointer -> legacy 'latest' pointer still works."""
    store = FakeStore(
        {
            (_ns(META_NS), "latest"): {"version": 2},
            (_ns(VERSIONS_NS), "v2"): _config_two(),
        }
    )
    runtime = _runtime(store)
    g = asyncio.run(graph({"configurable": {"thread_id": "thread-z"}}, runtime))
    assert {"plan", "build", "gate1"} <= set(g.nodes)


def test_factory_respects_auth_user_scoping():
    """Runs carry langgraph_auth_user_id; the factory must read/write that
    user's scoped namespaces — the injected store is NOT auto-scoped like the
    HTTP API (this was a real production bug: unscoped reads saw nothing and
    every run silently fell back to the built-in default)."""
    store = FakeStore(
        {
            (_ns(META_NS), "default"): {"name": "two"},  # anonymous' default
            (user_scoped("alice", META_NS), "default"): {"name": "alice-cfg"},
            (user_scoped("alice", CONFIGS_NS), "alice-cfg"): _config_two(),
        }
    )
    runtime = _runtime(store)
    g = asyncio.run(
        graph(
            {"configurable": {"thread_id": "t", "langgraph_auth_user_id": "alice"}},
            runtime,
        )
    )
    assert {"plan", "build", "gate1"} <= set(g.nodes)
    pin = store.items[(user_scoped("alice", PINS_NS), "t")]
    assert pin["name"] == "alice-cfg"
    # The anonymous default must NOT have been touched.
    assert (_ns(PINS_NS), "t") not in store.items


def test_factory_invalid_stored_config_raises():
    store = FakeStore(
        {
            (_ns(META_NS), "default"): {"name": "bad"},
            (_ns(CONFIGS_NS), "bad"): {
                "name": "bad",
                "stages": [{"id": "plan", "kind": "nope"}],
            },
        }
    )
    runtime = _runtime(store)
    with pytest.raises(Exception):
        asyncio.run(graph({"configurable": {"thread_id": "z"}}, runtime))


def test_test_stage_waits_then_reports():
    """The simulated test stage waits a few seconds, then reports a result."""
    from plan_approve_build.nodes.stubs import TEST_STAGE_DELAY_SECONDS

    config = PipelineConfig.model_validate(
        {"name": "c", "stages": [{"id": "t", "kind": "test"}]}
    )
    g = build_graph(config=config)  # no checkpointer: plain invoke, no config
    started = time.monotonic()
    result = g.invoke(_initial())
    elapsed = time.monotonic() - started
    # time.sleep never returns early, so the floor is exact.
    assert elapsed >= TEST_STAGE_DELAY_SECONDS
    assert "TEST OK" in result["test_output"]
    assert result["status"] == "done"