"""Unit tests for the auto-model resolver, the warning channel, and the
"auto" sentinel's graph-level behavior.

The resolver (``plan_approve_build.opencode.auto_model``) picks the model
when a stage's ``work.model`` is the ``"auto"`` sentinel: the Settings
priority list drives the choice, the stage's ROLE server answers the two
probes (in-use sessions / availability), and the even-split fallback
carries a warning note into ``PipelineState.model_warning`` (the thread
page's banner). Everything runs over ``mock_services()`` — its three role
URLs are distinct (``http://mock-dev`` / ``http://mock-test`` /
``http://mock-production``) over ONE mock instance, so the host-aware
``mock.requests`` log shows WHERE a probe landed.
"""

from __future__ import annotations

from datetime import datetime

import httpx
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from mock_opencode import mock_services
from plan_approve_build.graph import build_graph
from plan_approve_build.opencode.auto_model import (
    AUTO_MODEL,
    is_auto_model,
    resolve_auto_model,
)
from plan_approve_build.opencode.client import OpenCodeClient
from plan_approve_build.opencode.servers import ServerInfo, ServerRegistry
from plan_approve_build.opencode.services import PipelineServices
from plan_approve_build.pipeline_schema import PipelineConfig

ISSUE = "Add rate limiting to /api/build"


def _initial(issue: str = ISSUE) -> dict:
    return {
        "issue": issue,
        "repo": "demo",  # workspace-relative; the mock workspace is /repo
        "plan": "",
        "gate": None,
        "feedback": None,
        "round": 0,
        "status": "planning",
    }


def _auto_config(model: str | None = AUTO_MODEL, name: str = "auto-c"):
    """plan -> gate1 with the plan stage's ``work.model`` (unset when None)."""
    plan: dict = {"id": "plan", "kind": "plan"}
    if model is not None:
        plan["work"] = {"model": model}
    return PipelineConfig.model_validate(
        {
            "name": name,
            "stages": [plan, {"id": "gate1", "kind": "gate"}],
        }
    )


def _foreign_running(mock, sid: str, provider: str, model_id: str) -> None:
    """A FOREIGN session RUNNING on the role server, pinned to a model —
    the in-use probe attributes it (the model counts as busy). The session
    record carries the model the way the real API's session object does."""
    mock.sessions[sid] = {
        "prompts": [],
        "responses": [],
        "env": {},
        "model": {"providerID": provider, "id": model_id},
    }
    mock.mark_running(sid)


def _unreachable_services(auto_models: list[str]) -> PipelineServices:
    """Services whose every client fails on TRANSPORT (the role server is
    unreachable): both probes degrade, the resolver must not raise."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    registry = ServerRegistry(
        {
            role: ServerInfo(role=role, url=f"http://mock-{role}", workspace="/repo")
            for role in ("dev", "test", "production")
        }
    )
    services = PipelineServices(
        registry=registry,
        client_factory=lambda info: OpenCodeClient(
            info.url, None, transport=httpx.MockTransport(handler)
        ),
    )
    services.auto_models = auto_models
    return services


# --------------------------------------------------------------------------
# The sentinel itself
# --------------------------------------------------------------------------


def test_is_auto_model():
    assert is_auto_model("auto")
    assert is_auto_model("  AUTO ")  # stripped + case-insensitive
    assert not is_auto_model("opencode/model-a")
    assert not is_auto_model(None)
    assert not is_auto_model({"providerID": "opencode", "id": "model-a"})


# --------------------------------------------------------------------------
# Resolver: the choice rules (issue points 8/9/10 + the probe gating)
# --------------------------------------------------------------------------


def test_empty_list_resolves_to_server_default():
    """Nothing curated -> (None, None): the server's own default, NO probes
    (the UI hides "auto" then — issue point 8)."""
    services, mock, gh = mock_services()
    services.auto_models = []
    assert resolve_auto_model(services, "dev") == (None, None)
    assert mock.requests == []
    assert mock.model_probes == []


def test_single_model_no_probes():
    """Exactly one selected model -> it, NO in-use probe and NO availability
    probe (issue point 9 — nothing to choose)."""
    services, mock, gh = mock_services()
    services.auto_models = ["opencode/only-one"]
    model, note = resolve_auto_model(services, "dev")
    assert model == "opencode/only-one"
    assert note is None
    assert mock.requests == []
    assert mock.model_probes == []


def test_multiple_idle_first_usable_in_priority_order_wins():
    """More than one selected, all idle -> the availability probe runs on
    EVERY idle model (concurrently) and the FIRST usable in priority order
    wins (issue points 3/5)."""
    services, mock, gh = mock_services()
    services.auto_models = ["opencode/a", "opencode/b", "opencode/c"]
    model, note = resolve_auto_model(services, "dev")
    assert model == "opencode/a"  # priority order
    assert note is None
    # >1 idle -> every idle model probed (completion order is nondeterministic
    # under the concurrent probes — the SET is the contract).
    assert sorted(mock.model_probes) == ["opencode/a", "opencode/b", "opencode/c"]


def test_busy_top_priority_skipped_single_idle_probed_and_wins():
    """The top-priority model is busy (a foreign running session) -> the
    next idle model wins. The idle set is probed even when it holds EXACTLY
    ONE model (the probe result decides whether the resolution is healthy —
    usable -> it wins, no note / warning banner)."""
    services, mock, gh = mock_services()
    services.auto_models = ["opencode/a", "opencode/b"]
    _foreign_running(mock, "ses_busy", "opencode", "a")
    model, note = resolve_auto_model(services, "dev")
    assert model == "opencode/b"
    assert note is None
    # The in-use probe ran AND the availability probe ran on the single
    # idle model (it is usable — no warning).
    assert any("/api/session/active" in r for r in mock.requests)
    assert mock.model_probes == ["opencode/b"]


def test_single_idle_model_unusable_falls_back_with_note():
    """The sole idle model's availability probe FAILS -> the resolution is
    degraded: the even-split fallback fires (fewest active sessions — the
    idle model itself, zero sessions) and the note carries
    reason="idle_unavailable" — the thread page's warning banner. The probe
    on the single idle model is what bought the warning."""
    services, mock, gh = mock_services()
    services.auto_models = ["opencode/a", "opencode/b"]
    _foreign_running(mock, "ses_busy", "opencode", "a")  # a in use
    mock.set_unusable("opencode/b")  # b idle but its probe fails
    model, note = resolve_auto_model(services, "dev")
    # b has zero active sessions (the fewest) -> it wins the fallback ...
    assert model == "opencode/b"
    # ... WITH the degraded note (the banner the healthy path never shows).
    assert note == {"reason": "idle_unavailable", "model": "opencode/b", "active": 0}
    assert mock.model_probes == ["opencode/b"]


def test_sessions_without_a_model_are_not_attributed():
    """A running session with NO pinned model (server default) cannot be
    attributed to a curated model — it counts for nobody (documented
    limitation): every model stays idle, the first usable wins."""
    services, mock, gh = mock_services()
    services.auto_models = ["opencode/a", "opencode/b"]
    mock.sessions["ses_default"] = {"prompts": [], "responses": [], "env": {}, "model": None}
    mock.mark_running("ses_default")
    model, note = resolve_auto_model(services, "dev")
    assert model == "opencode/a"  # both still idle -> probe -> priority order
    assert note is None
    assert sorted(mock.model_probes) == ["opencode/a", "opencode/b"]


def test_all_in_use_even_split_fewest_sessions_wins():
    """Every selected model in use -> NO availability probe; the model with
    the FEWEST active sessions wins; the note carries reason="all_in_use" +
    the chosen model + its count (issue point 10, D8)."""
    services, mock, gh = mock_services()
    services.auto_models = ["opencode/a", "opencode/b"]
    _foreign_running(mock, "ses_a1", "opencode", "a")
    _foreign_running(mock, "ses_b1", "opencode", "b")
    _foreign_running(mock, "ses_b2", "opencode", "b")
    model, note = resolve_auto_model(services, "dev")
    assert model == "opencode/a"  # 1 active session vs b's 2
    assert note == {"reason": "all_in_use", "model": "opencode/a", "active": 1}
    assert mock.model_probes == []  # no idle models -> nothing to probe


def test_all_in_use_tie_broken_by_priority():
    """Equal active-session counts -> the priority order decides."""
    services, mock, gh = mock_services()
    services.auto_models = ["opencode/a", "opencode/b"]
    _foreign_running(mock, "ses_a1", "opencode", "a")
    _foreign_running(mock, "ses_b1", "opencode", "b")
    model, note = resolve_auto_model(services, "dev")
    assert model == "opencode/a"  # tie -> first in the ordered list
    assert note is not None
    assert note["reason"] == "all_in_use"
    assert note["model"] == "opencode/a"
    assert note["active"] == 1


def test_unusable_idle_model_skipped_usable_wins():
    """Availability by probe (issue point 11): an idle model whose probe
    fails (registered != usable) is skipped even though idle; the usable
    idle model wins. Removing it from the scripted failures makes it
    eligible again at the NEXT resolution ("back online later")."""
    services, mock, gh = mock_services()
    services.auto_models = ["opencode/a", "opencode/b"]
    mock.set_unusable("opencode/a")  # a is idle but its probe answers 502
    model, note = resolve_auto_model(services, "dev")
    assert model == "opencode/b"
    assert note is None
    assert sorted(mock.model_probes) == ["opencode/a", "opencode/b"]
    # The model comes back online: the NEXT resolution probes again.
    mock.set_unusable()
    model2, note2 = resolve_auto_model(services, "dev")
    assert model2 == "opencode/a"  # priority order again
    assert note2 is None


def test_every_idle_probe_fails_even_split_with_note():
    """Every idle model's probe fails -> the even-split fallback with
    reason="idle_unavailable"; the resolver NEVER raises (D4)."""
    services, mock, gh = mock_services()
    services.auto_models = ["opencode/a", "opencode/b"]
    mock.set_unusable("opencode/a", "opencode/b")
    model, note = resolve_auto_model(services, "dev")
    # Both idle, both probes failed -> fallback; no running sessions ->
    # every count is zero -> priority order.
    assert model == "opencode/a"
    assert note == {"reason": "idle_unavailable", "model": "opencode/a", "active": 0}


def test_probes_hit_the_role_server_only():
    """Both probes target the stage's ROLE server (the one that will host
    the session): dev-role resolution -> the mock-dev host; test-role ->
    the mock-test host; the production server is NEVER probed (deploy is a
    shell stage — the resolver never runs for it)."""
    services, mock, gh = mock_services()
    services.auto_models = ["opencode/a", "opencode/b"]
    resolve_auto_model(services, "dev")
    # Both probes ran (in-use + availability on the two idle models) —
    # every request carries the mock-dev host.
    hosts = {r.split()[1].split("/")[0] for r in mock.requests}
    assert hosts == {"mock-dev"}
    del mock.requests[:]
    resolve_auto_model(services, "test")
    hosts = {r.split()[1].split("/")[0] for r in mock.requests}
    assert hosts == {"mock-test"}


def test_in_use_probe_runs_before_availability_probe():
    """The ordered request log: /api/session/active comes BEFORE the
    generate/text calls for a multi-idle resolution (the gating order)."""
    services, mock, gh = mock_services()
    services.auto_models = ["opencode/a", "opencode/b"]
    resolve_auto_model(services, "dev")
    active_idx = next(
        i for i, r in enumerate(mock.requests) if "/api/session/active" in r
    )
    gen_idx = next(i for i, r in enumerate(mock.requests) if "/generate/text" in r)
    assert active_idx < gen_idx


def test_unreachable_server_degrades_to_priority_pick():
    """The role server is unreachable (transport failure on BOTH probes):
    the in-use probe contributes nothing, the availability filtering is
    moot -> the priority-order pick; the resolver never raises."""
    services = _unreachable_services(["opencode/a", "opencode/b"])
    model, note = resolve_auto_model(services, "dev")
    assert model == "opencode/a"  # no in-use information -> priority order
    # The fallback path ran (every probe failed) -> the note is carried.
    assert note is not None
    assert note["reason"] == "idle_unavailable"
    assert note["model"] == "opencode/a"
    assert note["active"] == 0


# --------------------------------------------------------------------------
# Graph level: the sentinel flows through the stages + the warning channel
# --------------------------------------------------------------------------


def test_auto_with_empty_list_sends_no_ref():
    """Empty priority list + "auto" on the stage -> the session carries NO
    model ref (the server default) and no probes run at all."""
    services, mock, gh = mock_services()
    services.auto_models = []
    g = build_graph(checkpointer=MemorySaver(), config=_auto_config(), services=services)
    result = g.invoke(_initial(), {"configurable": {"thread_id": "auto-empty"}})
    session = mock.sessions[result["sessions"]["plan"]]
    assert session["model"] is None  # server default
    # The live tracking item records the session but NO model field: a server-
    # default resolution must never clobber the dashboard's model metadata.
    tracked = services.store.get(
        tuple(services.sessions_ns) + ("auto-empty",), "plan"
    )
    assert tracked is not None
    assert tracked.value["session"] == result["sessions"]["plan"]
    assert "model" not in tracked.value
    # No probes at all (the graph's own plumbing requests are expected —
    # only the resolver's two probe routes must be absent).
    assert not any("/api/session/active" in r for r in mock.requests)
    assert not any("/generate/text" in r for r in mock.requests)
    assert result.get("model_warning") is None


def test_auto_plan_session_carries_the_resolved_model():
    """The auto plan stage's session is created on the resolved model (the
    top-priority idle model — both idle, the probe picks the first)."""
    services, mock, gh = mock_services()
    services.auto_models = ["opencode/model-a", "opencode/model-b"]
    g = build_graph(checkpointer=MemorySaver(), config=_auto_config(), services=services)
    result = g.invoke(_initial(), {"configurable": {"thread_id": "auto-resolved"}})
    session = mock.sessions[result["sessions"]["plan"]]
    assert session["model"] == {"providerID": "opencode", "id": "model-a"}
    assert result.get("model_warning") is None  # healthy resolution


def test_auto_resolution_rides_the_live_session_tracking():
    """The store tracking item written before the wait carries the resolved
    model + timestamp, so the dashboard's "model in use" metadata is live
    instead of waiting for the node to return."""
    services, mock, gh = mock_services()
    services.auto_models = ["opencode/model-a", "opencode/model-b"]
    g = build_graph(checkpointer=MemorySaver(), config=_auto_config(), services=services)
    cfg = {"configurable": {"thread_id": "auto-tracked"}}
    result = g.invoke(_initial(), cfg)

    tracked = services.store.get(
        tuple(services.sessions_ns) + ("auto-tracked",), "plan"
    )
    assert tracked is not None
    assert tracked.value["session"] == result["sessions"]["plan"]
    assert tracked.value["model"] == "opencode/model-a"
    datetime.fromisoformat(tracked.value["at"])  # parseable ISO-8601


def test_auto_rechecks_before_every_stage_prompt():
    """Per-execution resolution contract: plan runs on A while both models
    are idle; a foreign session then makes A busy; the gate-approved
    implement stage re-resolves BEFORE its prompt and lands on B (the plan
    session stays on A)."""
    services, mock, gh = mock_services()
    services.auto_models = ["opencode/model-a", "opencode/model-b"]
    config = PipelineConfig.model_validate(
        {
            "name": "auto-recheck-stages",
            "stages": [
                {"id": "plan", "kind": "plan", "work": {"model": "auto"}},
                {"id": "gate1", "kind": "gate"},
                {"id": "implement", "kind": "implement", "work": {"model": "auto"}},
            ],
        }
    )
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "auto-recheck-stages"}}
    first = g.invoke(_initial(), cfg)
    assert "__interrupt__" in first
    plan_session = first["sessions"]["plan"]
    assert mock.sessions[plan_session]["model"] == {
        "providerID": "opencode",
        "id": "model-a",
    }

    _foreign_running(mock, "ses_busy_a", "opencode", "model-a")
    result = g.invoke(Command(resume={"action": "approve", "note": None}), cfg)
    implement_session = result["sessions"]["implement"]
    assert mock.sessions[implement_session]["model"] == {
        "providerID": "opencode",
        "id": "model-b",
    }
    # The earlier stage keeps its own session/model; only the NEW execution
    # re-resolves and recreates when its resolved model changes.
    assert result["sessions"]["plan"] == plan_session
    assert mock.sessions[plan_session]["model"] == {
        "providerID": "opencode",
        "id": "model-a",
    }


def test_warning_channel_set_then_cleared():
    """D8 at graph level: all models scripted in use -> the plan run's
    even-split fallback writes ``model_warning`` (node/reason/model/active);
    with the load freed, a gate-reject retry resolves normally and the
    field is CLEARED (None)."""
    services, mock, gh = mock_services()
    services.auto_models = ["opencode/model-a", "opencode/model-b"]
    _foreign_running(mock, "ses_busy_a", "opencode", "model-a")
    _foreign_running(mock, "ses_busy_b", "opencode", "model-b")
    g = build_graph(checkpointer=MemorySaver(), config=_auto_config(), services=services)
    cfg = {"configurable": {"thread_id": "auto-warn"}}
    result = g.invoke(_initial(), cfg)
    warning = result["model_warning"]
    assert warning is not None
    assert warning["node"] == "plan"
    assert warning["reason"] == "all_in_use"
    assert warning["model"] == "opencode/model-a"  # tie -> priority order
    assert warning["active"] == 1
    assert warning["at"]
    # The session landed on the fallback model.
    assert mock.sessions[result["sessions"]["plan"]]["model"] == {
        "providerID": "opencode",
        "id": "model-a",
    }
    # The load frees up: the retry's auto resolution is healthy -> cleared.
    mock.running_sessions.clear()
    result = g.invoke(
        Command(resume={"action": "reject", "note": "redo", "reject_target": "plan"}),
        cfg,
    )
    assert result.get("model_warning") is None


def test_non_auto_stage_leaves_model_warning_untouched():
    """A NON-auto resolution omits the key: the last auto warning stays
    visible until the next auto resolution (plain overwrite semantics)."""
    services, mock, gh = mock_services()
    services.auto_models = ["opencode/model-a", "opencode/model-b"]
    _foreign_running(mock, "ses_busy_a", "opencode", "model-a")
    _foreign_running(mock, "ses_busy_b", "opencode", "model-b")
    config = PipelineConfig.model_validate(
        {
            "name": "warn-untouched",
            "stages": [
                {"id": "plan", "kind": "plan", "work": {"model": "auto"}},
                {"id": "gate1", "kind": "gate"},
                {"id": "implement", "kind": "implement", "work": {"model": "strata/qwen4"}},
            ],
        }
    )
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "warn-untouched"}}
    result = g.invoke(_initial(), cfg)
    assert result["model_warning"]["node"] == "plan"  # the auto stage degraded
    # Approve: the implement stage runs with an EXPLICIT model — its updates
    # omit the key, so the plan's warning is STILL there.
    result = g.invoke(Command(resume={"action": "approve", "note": None}), cfg)
    assert result["model_warning"]["node"] == "plan"
    assert result["sessions"]["implement"]  # implement ran on its explicit model


def test_auto_session_recreation_on_model_change():
    """Case 11 at graph level: the load shifts between rounds so the auto
    resolution picks differently -> the session is RECREATED on the new
    model with the FULL prompt; with stable load the SAME model resumes
    (no churn)."""
    services, mock, gh = mock_services()
    services.auto_models = ["opencode/model-a", "opencode/model-b"]
    g = build_graph(checkpointer=MemorySaver(), config=_auto_config(), services=services)
    cfg = {"configurable": {"thread_id": "auto-switch"}}
    result = g.invoke(_initial(), cfg)
    first = result["sessions"]["plan"]
    # Round 1: both idle -> the availability probe -> the top-priority model.
    assert mock.sessions[first]["model"] == {"providerID": "opencode", "id": "model-a"}
    assert sorted(mock.model_probes) == ["opencode/model-a", "opencode/model-b"]

    # Stable load: reject -> the SAME model resolves -> resume (no churn).
    result = g.invoke(
        Command(resume={"action": "reject", "note": "again", "reject_target": "plan"}),
        cfg,
    )
    assert result["sessions"]["plan"] == first
    resumed = mock.prompts_for(first)[-1]
    assert resumed.startswith("You are being re-run")
    assert "PLANNING stage" not in resumed

    # The load shifts: model-a gets a foreign running session -> the retry's
    # auto resolution lands on model-b (the only idle one — the single-idle
    # availability probe confirms it usable) and the stale session is
    # REPLACED.
    _foreign_running(mock, "ses_busy_a", "opencode", "model-a")
    result = g.invoke(
        Command(resume={"action": "reject", "note": "redo", "reject_target": "plan"}),
        cfg,
    )
    second = result["sessions"]["plan"]
    assert second != first
    assert mock.sessions[second]["model"] == {"providerID": "opencode", "id": "model-b"}
    # The recreated session has NO history — it gets the full template, not
    # the continuation (which would leave it contextless).
    assert "PLANNING stage" in mock.prompts_for(second)[0]


def test_explicit_model_beats_the_auto_list():
    """Case 12: an explicit ``work.model`` needs NO resolution — it beats
    the curated list (the session carries it; no probes run)."""
    services, mock, gh = mock_services()
    services.auto_models = ["opencode/model-a", "opencode/model-b"]
    config = _auto_config("strata/qwen4", name="explicit-beats-auto")
    g = build_graph(config=config, services=services)
    result = g.invoke(_initial(), {"configurable": {"thread_id": "explicit-beats"}})
    session = mock.sessions[result["sessions"]["plan"]]
    assert session["model"] == {"providerID": "strata", "id": "qwen4"}
    assert mock.model_probes == []
    assert not any("/api/session/active" in r for r in mock.requests)


def test_auto_and_explicit_models_coexist_across_stages():
    """Case 12: auto and explicit models coexist in ONE config — the
    explicit stage carries its model, the auto stage resolves from the list."""
    services, mock, gh = mock_services()
    services.auto_models = ["opencode/model-a", "opencode/model-b"]
    config = PipelineConfig.model_validate(
        {
            "name": "coexist",
            "stages": [
                {"id": "plan", "kind": "plan", "work": {"model": "strata/qwen4"}},
                {"id": "implement", "kind": "implement", "work": {"model": "auto"}},
                {"id": "gate1", "kind": "gate"},
            ],
        }
    )
    g = build_graph(config=config, services=services)
    result = g.invoke(_initial(), {"configurable": {"thread_id": "coexist"}})
    assert mock.sessions[result["sessions"]["plan"]]["model"] == {
        "providerID": "strata",
        "id": "qwen4",
    }
    # The implement stage resolved "auto" -> the top-priority idle model.
    assert mock.sessions[result["sessions"]["implement"]]["model"] == {
        "providerID": "opencode",
        "id": "model-a",
    }


def test_parallel_reviewers_carry_the_last_resolution_warning():
    """The review stage's parallel reviewers each resolve "auto"
    independently; the node's merge carries the LAST resolution's warning
    (same server, same load -> identical notes)."""
    services, mock, gh = mock_services()
    services.auto_models = ["opencode/model-a", "opencode/model-b"]
    _foreign_running(mock, "ses_busy_a", "opencode", "model-a")
    _foreign_running(mock, "ses_busy_b", "opencode", "model-b")
    config = PipelineConfig.model_validate(
        {
            "name": "review-warn",
            "stages": [
                {"id": "plan", "kind": "plan", "work": {"model": "strata/qwen4"}},
                {"id": "gate1", "kind": "gate"},
                {"id": "implement", "kind": "implement", "work": {"model": "strata/qwen4"}},
                {"id": "review", "kind": "review", "work": {"model": "auto", "reviewers": 2}},
            ],
        }
    )
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "review-warn"}}
    g.invoke(_initial(), cfg)  # plan -> gate1 (explicit model: no warning)
    result = g.invoke(Command(resume={"action": "approve", "note": None}), cfg)
    # implement (explicit) + review x2 (auto, both models busy -> the
    # even-split fallback) -> the merge carries the LAST reviewer's warning.
    # (Review is the last stage: clean -> the done node, no interrupt.)
    assert "__interrupt__" not in result
    warning = result["model_warning"]
    assert warning["node"] == "review"
    assert warning["reason"] == "all_in_use"
    assert warning["model"] == "opencode/model-a"  # tie -> priority order
    assert warning["active"] == 1
