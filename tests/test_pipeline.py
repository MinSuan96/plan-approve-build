"""Tests for the config-driven pipeline: schema validation, compiler, and the
Aegra factory's config loading + per-thread config pinning."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from mock_opencode import mock_services
from plan_approve_build.graph import (
    CONFIGS_NS,
    META_NS,
    PINS_NS,
    VERSIONS_NS,
    build_graph,
    graph,
    user_scoped,
)
from plan_approve_build.opencode.services import PipelineServices, RepoCommands
from plan_approve_build.pipeline_schema import (
    DEFAULT_PIPELINE_CONFIG,
    PipelineConfig,
)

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


def _run(graph_obj, config_dict, resume=None):
    cfg = {"configurable": {"thread_id": "t1"}}
    if resume is None:
        return graph_obj.invoke(config_dict, cfg)
    return graph_obj.invoke(Command(resume=resume), cfg)


# --------------------------------------------------------------------------
# Schema validation
# --------------------------------------------------------------------------


def test_default_config_is_the_full_pipeline():
    assert DEFAULT_PIPELINE_CONFIG.name == "base"
    assert [s.id for s in DEFAULT_PIPELINE_CONFIG.stages] == [
        "plan",
        "gate1",
        "implement",
        "verify",
        "test",
        "review",
        "gate2",
        "pr",
        "gate3",
        "deploy",
    ]
    assert [s.kind for s in DEFAULT_PIPELINE_CONFIG.stages] == [
        "plan",
        "gate",
        "implement",
        "verify",
        "test",
        "review",
        "gate",
        "pr",
        "gate",
        "deploy",
    ]
    # The review comes AFTER testing (the test report rides into the review
    # as evidence); every base stage is required (test is not optional).
    assert DEFAULT_PIPELINE_CONFIG.stages[4].kind == "test"
    assert not any(s.optional for s in DEFAULT_PIPELINE_CONFIG.stages)
    # gate3 is a PLAIN gate (the release flag is gone) — but both topology
    # rules apply to it: it directly follows the pr stage (approve ALWAYS
    # merges the PR via the compiler's merge node) and it precedes a deploy
    # stage (deploy is always optional — the gate offers skip: merge the PR,
    # don't deploy).
    assert DEFAULT_PIPELINE_CONFIG.stages[7].kind == "pr"
    assert DEFAULT_PIPELINE_CONFIG.stages[8].kind == "gate"
    assert DEFAULT_PIPELINE_CONFIG.stages[8].gate is not None
    assert DEFAULT_PIPELINE_CONFIG.stages[9].kind == "deploy"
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
        # reserved id: merge (compiler-internal PR-merge node)
        (
            {"name": "c", "stages": [{"id": "plan", "kind": "plan"}, {"id": "merge", "kind": "gate"}]},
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
        # work settings on a gate stage
        (
            {"name": "c", "stages": [{"id": "plan", "kind": "plan"}, {"id": "g", "kind": "gate", "work": {"model": "x"}}]},
            "cannot carry work settings",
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
        # two gates directly after a pr stage — only one gate merges the PR
        # (the compiler's merge node is singular and reserved)
        (
            {"name": "c", "stages": [
                {"id": "pr1", "kind": "pr"},
                {"id": "g1", "kind": "gate"},
                {"id": "pr2", "kind": "pr"},
                {"id": "g2", "kind": "gate"},
            ]},
            "only one gate may directly follow",
        ),
        # work settings field not valid for the kind (reviewers on plan)
        (
            {"name": "c", "stages": [{"id": "plan", "kind": "plan", "work": {"reviewers": 2}}, {"id": "g", "kind": "gate"}]},
            "cannot set work settings",
        ),
        # review_target is GONE (the review's subject is derived from the
        # topology) — a known work field of ANOTHER kind still fails loudly
        (
            {"name": "c", "stages": [{"id": "p", "kind": "plan"}, {"id": "r", "kind": "review", "work": {"command": "x"}}]},
            "cannot set work settings",
        ),
        # a review stage needs a producer to review: a plan or an implement
        # stage must precede it (the subject is derived from the topology)
        (
            {"name": "c", "stages": [{"id": "r", "kind": "review"}, {"id": "g", "kind": "gate"}]},
            "nothing to review",
        ),
        # prompt override is agent-stage only (verify is plain CI)
        (
            {"name": "c", "stages": [{"id": "v", "kind": "verify", "work": {"prompt": "x"}}]},
            "cannot set work settings",
        ),
        # prompt override is agent-stage only (deploy runs a command)
        (
            {"name": "c", "stages": [{"id": "d", "kind": "deploy", "work": {"prompt": "x"}}]},
            "cannot set work settings",
        ),
        # max_rounds must be a positive integer
        (
            {"name": "c", "stages": [{"id": "plan", "kind": "plan"}], "max_rounds": 0},
            "max_rounds",
        ),
        # only work stages can be optional (a gate can't be skipped)
        (
            {"name": "c", "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "g", "kind": "gate", "optional": True},
            ]},
            "cannot be optional",
        ),
    ],
)
def test_invalid_configs_rejected(config_dict, match):
    with pytest.raises(Exception, match=match):
        PipelineConfig.model_validate(config_dict)


def test_legacy_release_flag_is_ignored():
    """The old gate ``release`` flag is GONE from the schema — a stored config
    that still carries it validates (pydantic ignores the unknown field) and
    the gate behaves uniformly: the topology decides (a gate after a pr stage
    merges; a gate before a deploy is skippable), not a flag."""
    config = PipelineConfig.model_validate(
        {
            "name": "legacy",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "pr", "kind": "pr"},
                {"id": "g", "kind": "gate", "gate": {"release": True}},
                {"id": "d", "kind": "deploy"},
            ],
        }
    )
    assert not hasattr(config.stages[2].gate, "release")
    # And it compiles like any other pr gate (the merge node is wired by
    # topology, not by the dead flag).
    services, _mock, _gh = mock_services()
    assert "merge" in build_graph(config=config, services=services).nodes


def test_legacy_reject_target_is_ignored():
    """The gate ``reject_target`` setting is GONE (a reject's destination is
    the human's decision now, carried by the resume payload) — a stored config
    that still carries it validates (pydantic ignores the unknown field) and
    the stale value is inert: the gate node validates the DECISION's
    destination against the gate's preceding stages, never the config."""
    config = PipelineConfig.model_validate(
        {
            "name": "legacy-reject-target",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "g", "kind": "gate", "gate": {"reject_target": "plan"}},
            ],
        }
    )
    assert not hasattr(config.stages[1].gate, "reject_target")


def test_work_settings_valid_per_kind():
    config = PipelineConfig.model_validate(
        {
            "name": "c",
            "stages": [
                {"id": "p", "kind": "plan"},
                {"id": "v", "kind": "verify", "work": {"command": "make ci", "cwd": "/x"}},
                {"id": "r", "kind": "review", "work": {"reviewers": 3, "model": "p/m"}},
                {"id": "d", "kind": "deploy", "work": {"server": "testing", "command": "make deploy"}},
            ],
        }
    )
    assert config.stages[1].work.command == "make ci"
    assert config.stages[2].work.reviewers == 3
    assert config.stages[3].work.server == "testing"


def test_work_settings_new_knobs_valid_per_kind():
    """prompt on every agent stage; max_rounds at config level."""
    config = PipelineConfig.model_validate(
        {
            "name": "c",
            "stages": [
                {"id": "p", "kind": "plan", "work": {"prompt": "do it"}},
                {"id": "i", "kind": "implement", "work": {"prompt": "go"}},
                {"id": "r", "kind": "review", "work": {"prompt": "review"}},
                {"id": "t", "kind": "test", "work": {"prompt": "boot"}},
                {"id": "pr", "kind": "pr", "work": {"prompt": "open pr"}},
            ],
            "max_rounds": 5,
        }
    )
    assert config.stages[0].work.prompt == "do it"
    assert config.stages[4].work.prompt == "open pr"
    assert config.max_rounds == 5
    # unset max_rounds stays None (-> the built-in cap at compile time)
    plain = PipelineConfig.model_validate(
        {"name": "c", "stages": [{"id": "p", "kind": "plan"}]}
    )
    assert plain.max_rounds is None


def test_old_config_with_work_timeout_still_loads():
    """Timeout consolidation: ``work.timeout`` is gone from the schema, but old
    PINNED configs carry it — pydantic ignores the extra field, so the config
    loads and the stale value is simply inert (the named defaults apply)."""
    config = PipelineConfig.model_validate(
        {
            "name": "legacy",
            "stages": [
                {"id": "p", "kind": "plan", "work": {"timeout": 90}},
                {"id": "v", "kind": "verify", "work": {"command": "make ci", "timeout": 120}},
            ],
        }
    )
    assert config.stages[0].work is not None
    assert not hasattr(config.stages[0].work, "timeout")
    assert config.stages[1].work.command == "make ci"


def test_gate_settings_defaults():
    config = PipelineConfig.model_validate(
        {"name": "c", "stages": [{"id": "plan", "kind": "plan"}, {"id": "g", "kind": "gate"}]}
    )
    assert config.stages[1].gate.round_cap == 3
    assert config.stages[1].gate.note_required is True


def test_effective_agent_timeout_resolution():
    """Agent wait cap: the configured agent_timeout, else the 2h default.
    Always a number — the signal wait is bounded, never endless."""
    from plan_approve_build.nodes.agents import (
        DEFAULT_AGENT_TIMEOUT_SECS,
        effective_agent_timeout,
    )
    from plan_approve_build.opencode.servers import ServerRegistry

    configured = PipelineServices(registry=ServerRegistry({}), agent_timeout=900)
    unset = PipelineServices(registry=ServerRegistry({}))
    assert effective_agent_timeout(configured) == 900.0  # configured wins
    assert effective_agent_timeout(unset) == DEFAULT_AGENT_TIMEOUT_SECS
    assert DEFAULT_AGENT_TIMEOUT_SECS == 7200.0  # the named default: 2 hours
    assert effective_agent_timeout(None) == DEFAULT_AGENT_TIMEOUT_SECS


def test_effective_shell_timeout_resolution():
    """Shell command cap: the configured shell_timeout, else the 30min default.
    Always a number (shell commands never run uncapped)."""
    from plan_approve_build.nodes.agents import (
        DEFAULT_SHELL_TIMEOUT_SECS,
        effective_shell_timeout,
    )
    from plan_approve_build.opencode.servers import ServerRegistry

    configured = PipelineServices(registry=ServerRegistry({}), shell_timeout=300)
    unset = PipelineServices(registry=ServerRegistry({}))
    assert effective_shell_timeout(configured) == 300.0  # configured wins
    assert effective_shell_timeout(unset) == DEFAULT_SHELL_TIMEOUT_SECS
    assert DEFAULT_SHELL_TIMEOUT_SECS == 1800.0  # the named default: 30 minutes
    assert effective_shell_timeout(None) == DEFAULT_SHELL_TIMEOUT_SECS


# --------------------------------------------------------------------------
# Compiler + execution (mocked OpenCode/GitHub)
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
    services, mock, gh = mock_services()
    g = build_graph(checkpointer=MemorySaver(), config=THREE_STAGE, services=services)
    result = _run(g, _initial())

    # plan + build run, then the gate interrupts.
    assert "__interrupt__" in result
    assert result["status"] == "awaiting_gate"
    intr = result["__interrupt__"][0]
    assert intr.value["kind"] == "review_gate"
    assert result["round"] == 1

    result = _run(g, _initial(), resume={"action": "approve", "note": None})
    assert result["status"] == "done"


def test_manual_rejects_are_unlimited():
    """Rejects are human decisions: no cap escalation, even with a low
    round_cap (reserved for future per-gate tuning). The per-gate tally
    keeps counting — informational only."""
    services, mock, gh = mock_services()
    g = build_graph(checkpointer=MemorySaver(), config=THREE_STAGE, services=services)
    _run(g, _initial())  # round_cap = 2 on review_gate

    for _ in range(3):  # more rejects than the old cap allowed
        result = _run(
            g,
            _initial(),
            resume={"action": "reject", "note": "again", "reject_target": "build"},
        )
        assert "__interrupt__" in result  # looped back, gate re-paused
    assert result["status"] == "awaiting_gate"
    assert result["gate_attempts"]["review_gate"] == 3


def test_work_stages_keep_status_coherent_before_gate():
    services, mock, gh = mock_services()
    g = build_graph(checkpointer=MemorySaver(), config=THREE_STAGE, services=services)
    result = _run(g, _initial())
    # plan ran (next=build -> running), build ran (next=gate -> awaiting_gate)
    assert result["status"] == "awaiting_gate"
    assert result["round"] == 1  # only the plan stage counts rounds


def test_escalated_stage_is_terminal():
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "c",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "give_up", "kind": "escalated"},
            ],
        }
    )
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    result = _run(g, _initial())
    assert "__interrupt__" not in result
    assert result["status"] == "escalated"
    # Terminal cleanup: the escalated stage ends the issue, so the worktree
    # is deleted (disposable — the branch is the record).
    assert "/wt/0" in mock.removed_worktrees
    assert result["worktree"] is None


def test_timeline_accumulates_across_reject_loop():
    """Run activity is checkpointed: every executor appends an event, and the
    history spans the whole reject loop — not just the latest stream."""
    services, mock, gh = mock_services()
    g = build_graph(checkpointer=MemorySaver(), config=THREE_STAGE, services=services)
    result = _run(g, _initial())
    assert [e["node"] for e in result["timeline"]] == ["plan", "build"]
    assert result["timeline"][0]["delta"]["status"] == "running"
    assert result["timeline"][1]["delta"]["status"] == "awaiting_gate"
    assert all(e["at"] for e in result["timeline"])

    # The reject goes to the stage the human CHOSE ("build" — the gate's
    # preceding stage), which reruns and re-pauses at the gate — the history
    # keeps every hop.
    result = _run(
        g,
        _initial(),
        resume={"action": "reject", "note": "first", "reject_target": "build"},
    )
    assert [e["node"] for e in result["timeline"]] == [
        "plan",
        "build",
        "review_gate",
        "build",
    ]
    gate_events = [e for e in result["timeline"] if "gate" in e["delta"]]
    assert gate_events[0]["delta"]["gate"] == {
        "action": "reject",
        "note": "first",
        "reject_target": "build",
    }


def test_default_config_graph_nodes():
    services, mock, gh = mock_services()
    g = build_graph(checkpointer=MemorySaver(), services=services)
    assert {
        "plan", "gate1", "implement", "verify", "test", "review", "gate2",
        "pr", "gate3", "deploy", "merge", "done", "escalated",
    } <= set(g.nodes)


def test_merge_node_wiring_follows_the_topology():
    """The merge node exists exactly when a gate DIRECTLY FOLLOWS a pr stage
    (topology-derived — no config flag): that gate's approve always merges the
    PR. A pipeline without such a gate (deploy-only, or a pr stage with no
    gate after it) has no merge node at all."""
    services, mock, gh = mock_services()
    with_pr_gate = PipelineConfig.model_validate(
        {
            "name": "pr-gate",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "pr", "kind": "pr"},
                {"id": "g", "kind": "gate"},
                {"id": "d", "kind": "deploy"},
            ],
        }
    )
    assert "merge" in build_graph(config=with_pr_gate, services=services).nodes

    deploy_only = PipelineConfig.model_validate(
        {"name": "deploy-only", "stages": [{"id": "d", "kind": "deploy"}]}
    )
    assert "merge" not in build_graph(config=deploy_only, services=services).nodes

    pr_without_gate = PipelineConfig.model_validate(
        {
            "name": "pr-no-gate",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "g", "kind": "gate"},
                {"id": "pr", "kind": "pr"},
            ],
        }
    )
    assert "merge" not in build_graph(config=pr_without_gate, services=services).nodes


def test_test_stage_reports_access_info():
    """The test stage runs its agent in the issue's OWN worktree on the testing
    server (already on the issue branch) and reports."""
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {"name": "c", "stages": [{"id": "t", "kind": "test"}]}
    )
    g = build_graph(config=config, services=services)  # no checkpointer: plain invoke
    branch = "issue/add-rate-limiting"
    mock.remote_branches.add(branch)  # the dev stage would have pushed it
    result = g.invoke(
        {**_initial(), "branch": branch}, {"configurable": {"thread_id": "t1"}}
    )
    assert "localhost:8080" in result["test_output"]
    assert result["test_status"] == "pass"
    assert result["test_findings"] == []
    assert result["status"] == "done"
    # The session ran in the test worktree, not the main checkout.
    session = mock.sessions[result["sessions"]["t"]]
    assert session["directory"] == "/wt/0"
    # Terminal cleanup (done): the test worktree is deleted and the field
    # cleared (the branch is the record).
    assert result["test_worktree"] is None
    assert "/wt/0" in mock.removed_worktrees


def test_test_stage_without_issue_branch_errors():
    """A test stage with no branch in state (no dev stage ran) fails loudly."""
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {"name": "c", "stages": [{"id": "t", "kind": "test"}]}
    )
    g = build_graph(config=config, services=services)
    result = g.invoke(_initial(), {"configurable": {"thread_id": "t2"}})
    assert result["status"] == "escalated"
    assert "no issue branch" in result["stage_error"]["error"]


def test_stage_without_repo_errors_actionably():
    """No repo on the issue -> the first work stage escalates with an
    actionable message (never a silent wrong-directory run)."""
    services, mock, gh = mock_services()
    g = build_graph(
        config=PipelineConfig.model_validate(
            {"name": "c", "stages": [{"id": "plan", "kind": "plan"}, {"id": "g", "kind": "gate"}]}
        ),
        services=services,
    )
    result = g.invoke(
        {**_initial(), "repo": ""}, {"configurable": {"thread_id": "t3"}}
    )
    assert result["status"] == "escalated"
    assert "issue has no repo" in result["stage_error"]["error"]


def test_uncloned_repo_is_cloned_then_shell_worktree():
    """A picked repo that isn't in the workspace yet gets cloned on the first
    work stage; its worktree is a plain git worktree under <workspace>/.worktrees
    (no OpenCode project registration needed for fresh clones)."""
    services, mock, gh = mock_services()
    existing = {"/repo/demo"}  # directories that "exist" on the server

    def handler(cmd, cwd):
        c = (cmd or "").strip()
        if c.startswith("git rev-parse --is-inside-work-tree"):
            if cwd not in existing:
                raise RuntimeError("failed to spawn: directory missing")
            return (0, "true")
        if c.startswith("git clone"):
            target = c.split('"')[-2]  # git clone "<url>" "<dir>"
            existing.add(target)
            return (0, "")
        if c.startswith("git worktree list --porcelain"):
            return (0, "")
        return mock.default_shell(c, cwd)

    mock.shell_handler = handler
    g = build_graph(
        config=PipelineConfig.model_validate(
            {"name": "c", "stages": [{"id": "plan", "kind": "plan"}, {"id": "g", "kind": "gate"}]}
        ),
        services=services,
    )
    result = g.invoke(
        {**_initial(), "repo": "fresh"}, {"configurable": {"thread_id": "clone"}}
    )
    assert result["status"] == "awaiting_gate"
    # The shell worktree is named after the branch (<repo>--<branch with the
    # slash flattened>: fresh--issue-<slug>-<number>).
    assert result["worktree"].startswith(
        "/repo/.worktrees/fresh--issue-add-rate-limiting-to-api-build-"
    )
    assert any("git clone" in s["command"] for s in mock.shells.values())


def test_plain_folder_in_workspace_errors():
    """A workspace entry that exists but isn't a git repo fails loudly."""
    services, mock, gh = mock_services()

    def handler(cmd, cwd):
        c = (cmd or "").strip()
        if c.startswith("git rev-parse --is-inside-work-tree"):
            return (128, "fatal: not a git repository")
        return mock.default_shell(c, cwd)

    mock.shell_handler = handler
    g = build_graph(
        config=PipelineConfig.model_validate(
            {"name": "c", "stages": [{"id": "plan", "kind": "plan"}, {"id": "g", "kind": "gate"}]}
        ),
        services=services,
    )
    result = g.invoke(
        {**_initial(), "repo": "fresh"}, {"configurable": {"thread_id": "plain"}}
    )
    assert result["status"] == "escalated"
    assert "not a git repository" in result["stage_error"]["error"]


def test_repo_name_resolves_to_nested_existing_checkout():
    """A bare repo name resolves to workspace/repo/<name> when the flat
    workspace/<name> doesn't exist (the hand-cloned layout) — no clone."""
    services, mock, gh = mock_services(workspace="/ws", project_dir="/ws/repo/demo")

    def handler(cmd, cwd):
        c = (cmd or "").strip()
        if c.startswith("git rev-parse --is-inside-work-tree"):
            if cwd == "/ws/repo/demo":
                return (0, "true")
            raise RuntimeError("failed to spawn: directory missing")
        return mock.default_shell(c, cwd)

    mock.shell_handler = handler
    g = build_graph(
        config=PipelineConfig.model_validate(
            {"name": "c", "stages": [{"id": "plan", "kind": "plan"}, {"id": "g", "kind": "gate"}]}
        ),
        services=services,
    )
    result = g.invoke(
        {**_initial(), "repo": "demo"}, {"configurable": {"thread_id": "nested"}}
    )
    assert result["status"] == "awaiting_gate"
    assert not any("git clone" in s["command"] for s in mock.shells.values())
    assert result["worktree"] == "/wt/0"


# --------------------------------------------------------------------------
# Services loading
# --------------------------------------------------------------------------


class FakeStore:
    """Minimal BaseStore stand-in: aget/aput + sync put/get/search/delete over
    an in-memory dict (the sync API mirrors mock_opencode.FakeStore — the
    signal bus and the session tracking use it on the node side)."""

    def __init__(self, items=None):
        self.items = items or {}
        self.deleted: list[tuple[tuple[str, ...], str]] = []

    async def aget(self, namespace, key):
        value = self.items.get((tuple(namespace), key))
        if value is None:
            return None
        return SimpleNamespace(value=value)

    async def aput(self, namespace, key, value):
        self.items[(tuple(namespace), key)] = value

    def put(self, namespace, key, value):
        self.items[(tuple(namespace), key)] = value

    def get(self, namespace, key):
        value = self.items.get((tuple(namespace), key))
        if value is None:
            return None
        return SimpleNamespace(key=key, value=value)

    def delete(self, namespace, key):
        self.deleted.append((tuple(namespace), key))
        self.items.pop((tuple(namespace), key), None)

    def search(self, namespace_prefix, limit=10, **_kwargs):
        prefix = tuple(namespace_prefix)
        out = [
            SimpleNamespace(key=key, value=value)
            for (ns, key), value in self.items.items()
            if ns[: len(prefix)] == prefix
        ]
        return out[:limit]


class AsyncGuardStore(FakeStore):
    """Mimics AsyncPostgresStore's sync/async split: the SYNC api raises when
    called from the event loop (langgraph's ``_check_loop`` guard), the async
    api works. Code on the graph-factory path (main loop) must use ``asearch``
    — a sync call here fails EVERY request that builds the graph (state reads
    included), which is exactly the "state fetch failed: 500" regression."""

    def search(self, namespace_prefix, limit=10, **_kwargs):
        raise asyncio.InvalidStateError(
            "Synchronous calls to AsyncPostgresStore detected in the main "
            "event loop. Please use the asynchronous interface."
        )

    async def asearch(self, namespace_prefix, limit=10, **_kwargs):
        prefix = tuple(namespace_prefix)
        out = [
            SimpleNamespace(key=key, value=value)
            for (ns, key), value in self.items.items()
            if ns[: len(prefix)] == prefix
        ]
        return out[:limit]


def _runtime(store, access_context="threads.create_run"):
    # The real ServerRuntime always carries access_context; runs use
    # "threads.create_run" (pins written), state reads "threads.read" (no
    # pins — a read must never (re-)create a pin).
    return SimpleNamespace(store=store, access_context=access_context)


def _ns(relative):
    """Seed keys the way the HTTP API stores them (user-scoped). The factory
    gets the same scoping via ``user_scoped`` — runs here have no auth user,
    so they resolve to "anonymous"."""
    return user_scoped("anonymous", relative)


def test_services_load_from_store():
    store = FakeStore(
        {
            (_ns(("pipeline", "servers")), "dev"): {
                "url": "http://dev:4097",
                "password": "pw",
                "workspace": "/work",
            },
            (_ns(("pipeline", "servers")), "test"): {"url": "http://test:4097"},
            (_ns(("pipeline", "github")), "config"): {
                "owner": "octo",
                "token": "tok",
            },
        }
    )
    services = asyncio.run(PipelineServices.from_store(store, "anonymous"))
    assert services.registry.get("dev").url == "http://dev:4097"
    assert services.registry.get("dev").workspace == "/work"
    assert services.registry.get("test").url == "http://test:4097"
    assert services.github.owner == "octo"
    assert services.github.token == "tok"
    # The MCP signal bus namespaces (agent stages register + wait through
    # them; the pipeline MCP server writes the same items via the store API).
    assert services.user_id == "anonymous"
    assert services.sessions_ns == ("users", "anonymous", "pipeline", "sessions")
    assert services.signals_ns == ("users", "anonymous", "pipeline", "mcp", "signals")
    assert services.mcp_registry_ns == (
        "users",
        "anonymous",
        "pipeline",
        "mcp",
        "registry",
    )
    # Unconfigured role -> actionable error.
    with pytest.raises(LookupError, match="no OpenCode server configured"):
        services.registry.get("production")


def test_server_workspace_legacy_fallback():
    """Older entries carry repo_directory; it still resolves as the workspace."""
    from plan_approve_build.opencode.servers import ServerInfo

    info = ServerInfo.from_value("dev", {"url": "http://x", "repo_directory": "C:\\old"})
    assert info.workspace == "C:\\old"
    new = ServerInfo.from_value("dev", {"url": "http://x", "workspace": "C:\\new"})
    assert new.workspace == "C:\\new"


def test_github_config_ignores_repo_key():
    """The repo is an issue property now; a stray repo key is ignored."""
    from plan_approve_build.opencode.services import GitHubConfig

    cfg = GitHubConfig.from_value({"owner": "o", "repo": "stale", "token": "t"})
    assert (cfg.owner, cfg.token) == ("o", "t")


def test_services_empty_store():
    services = asyncio.run(PipelineServices.from_store(FakeStore(), "anonymous"))
    assert not services.registry
    assert services.github is None


def test_services_load_auto_models():
    """pipeline/meta -> models ({"models": [...]}) becomes the services'
    ORDERED auto-model priority list (the order IS the priority — preserved);
    blank/malformed entries degrade to empty (the resolver then resolves
    "auto" to the server default — a store blip never fails a stage)."""
    store = FakeStore(
        {
            (_ns(("pipeline", "meta")), "models"): {
                "models": ["opencode/hy4-flash-free", "strata/qwen4"]
            },
        }
    )
    services = asyncio.run(PipelineServices.from_store(store, "anonymous"))
    assert services.auto_models == ["opencode/hy4-flash-free", "strata/qwen4"]

    blank = FakeStore(
        {(_ns(("pipeline", "meta")), "models"): {"models": ["   ", 42, None, ""]}}
    )
    assert asyncio.run(PipelineServices.from_store(blank, "anonymous")).auto_models == []

    malformed = FakeStore({(_ns(("pipeline", "meta")), "models"): {"nope": True}})
    assert asyncio.run(PipelineServices.from_store(malformed, "anonymous")).auto_models == []


def test_services_load_default_timeout():
    """pipeline/meta -> agent_timeout / shell_timeout ({"seconds": n}) become
    the services' defaults; the LEGACY keys (default_timeout /
    default_shell_timeout) are read as a fallback; blank/absent/invalid stay
    unset (the built-in defaults apply at resolution time)."""
    store = FakeStore(
        {
            (_ns(("pipeline", "meta")), "agent_timeout"): {"seconds": 900},
            (_ns(("pipeline", "meta")), "shell_timeout"): {"seconds": 120},
        }
    )
    services = asyncio.run(PipelineServices.from_store(store, "anonymous"))
    assert services.agent_timeout == 900
    assert services.shell_timeout == 120
    # The outputs side-item namespace travels with the services (user-scoped).
    assert services.store is store
    assert services.outputs_ns == _ns(("pipeline", "outputs"))

    # Legacy keys still load (migration: old deployments keep working).
    legacy = FakeStore(
        {
            (_ns(("pipeline", "meta")), "default_timeout"): {"seconds": 600},
            (_ns(("pipeline", "meta")), "default_shell_timeout"): {"seconds": 300},
        }
    )
    legacy_services = asyncio.run(PipelineServices.from_store(legacy, "anonymous"))
    assert legacy_services.agent_timeout == 600
    assert legacy_services.shell_timeout == 300

    # The new key WINS over a stale legacy one.
    both = FakeStore(
        {
            (_ns(("pipeline", "meta")), "agent_timeout"): {"seconds": 900},
            (_ns(("pipeline", "meta")), "default_timeout"): {"seconds": 600},
        }
    )
    both_services = asyncio.run(PipelineServices.from_store(both, "anonymous"))
    assert both_services.agent_timeout == 900

    bad = FakeStore({(_ns(("pipeline", "meta")), "agent_timeout"): {"seconds": 0}})
    loaded = asyncio.run(PipelineServices.from_store(bad, "anonymous"))
    assert loaded.agent_timeout is None
    assert loaded.shell_timeout is None


def test_services_load_repo_commands():
    """pipeline/repo_commands -> <repo name> -> {verify, test, deploy}:
    per-repo command overrides load into the services; whitespace-only
    entries stay unset; a store double without ``search`` yields none
    (the feature degrades to today's behavior); malformed entries raise
    naming the repo."""
    store = FakeStore(
        {
            (_ns(("pipeline", "repo_commands")), "demo"): {
                "verify": "pytest -q",
                "test": None,
                "deploy": "   ",
            },
            (_ns(("pipeline", "repo_commands")), "other"): {"verify": "make ci"},
        }
    )
    services = asyncio.run(PipelineServices.from_store(store, "anonymous"))
    assert services.repo_commands["demo"].verify == "pytest -q"
    assert services.repo_commands["demo"].test is None
    assert services.repo_commands["demo"].deploy is None  # whitespace -> unset
    assert services.repo_commands["other"].verify == "make ci"
    assert services.repo_commands["other"].test is None

    # Empty store -> the feature is off (today's behavior).
    empty = asyncio.run(PipelineServices.from_store(FakeStore(), "anonymous"))
    assert empty.repo_commands == {}

    # A store double without search (older test doubles) -> no overrides.
    class NoSearchStore(FakeStore):
        search = None

    no_search = asyncio.run(PipelineServices.from_store(NoSearchStore(), "anonymous"))
    assert no_search.repo_commands == {}

    # Malformed entry -> raises, naming the repo.
    malformed = FakeStore({(_ns(("pipeline", "repo_commands")), "demo"): {"verify": 42}})
    with pytest.raises(ValueError, match="demo"):
        asyncio.run(PipelineServices.from_store(malformed, "anonymous"))

    not_a_dict = FakeStore({(_ns(("pipeline", "repo_commands")), "demo"): "oops"})
    with pytest.raises(ValueError, match="demo"):
        asyncio.run(PipelineServices.from_store(not_a_dict, "anonymous"))


def test_services_load_repo_commands_from_async_store():
    """Regression ("state fetch failed: 500"): Aegra injects an
    AsyncPostgresStore whose SYNC api raises in the event loop — the graph
    factory runs there, so from_store must read repo_commands via ``asearch``
    and never touch sync ``search`` (a sync call 500s every request that
    builds the graph)."""
    store = AsyncGuardStore(
        {(_ns(("pipeline", "repo_commands")), "demo"): {"verify": "pytest -q"}}
    )
    services = asyncio.run(PipelineServices.from_store(store, "anonymous"))
    assert services.repo_commands["demo"].verify == "pytest -q"


def test_verify_writes_full_output_side_item():
    """Shell stages write their FULL output to store side items
    (pipeline/outputs/<thread_id> -> the plain ``<stage_id>`` latest-run key
    AND ``<stage_id>#<run>`` for this run); the graph state keeps only the
    truncated tail — checkpoints stay small, the dashboard offers the rest.

    The mock emulates OpenCode's ~64KB output pages + cursor, so this also
    proves the client's cursor-pagination collects the WHOLE output (300KB =
    5 pages), not just the first page."""
    services, mock, gh = mock_services()
    store = FakeStore()
    services.store = store
    services.outputs_ns = _ns(("pipeline", "outputs"))
    big_output = "test line output\n" * 18_000  # ~306k chars: 5 API pages;
    # above the state tail cap (2k).
    def handler(cmd, cwd):
        c = (cmd or "").strip()
        if c == "make test":
            return (0, big_output)
        return mock.default_shell(c, cwd)  # git plumbing keeps its real answers

    mock.shell_handler = handler
    config = PipelineConfig.model_validate(
        {"name": "c", "stages": [{"id": "v", "kind": "verify"}]}
    )
    g = build_graph(config=config, services=services)
    result = g.invoke(
        {**_initial(), "repo": "demo"}, {"configurable": {"thread_id": "tv"}}
    )
    assert result["status"] == "done"
    item = store.items.get(
        (("users", "anonymous", "pipeline", "outputs", "tv"), "v")
    )
    assert item is not None
    assert item["stage"] == "v"
    assert item["exit"] == 0
    assert item["output"] == big_output  # the FULL text (under the cap)
    assert item["truncated"] is False
    assert item["chars"] == len(big_output)
    # The same run ALSO lands under its per-run key (<stage_id>#<run>): when a
    # rerun supersedes it, the archived history entry (which carries ``run``)
    # points at this item for the full text — and the wrapper must NOT
    # overwrite it with the state's tail (shell kinds are exempt there).
    run_item = store.items.get(
        (("users", "anonymous", "pipeline", "outputs", "tv"), "v#1")
    )
    assert run_item == item
    # State carries the truncated tail (tail() prepends "…"), not the full text.
    tail = result["verify_output"]
    assert len(tail) <= 2_001
    assert tail.startswith("…")
    assert big_output.endswith(tail[1:])


def test_verify_full_output_side_item_is_uncapped():
    """The store side item holds the COMPLETE output — UN-CAPPED: an output
    ABOVE the old ~2MB store cap lands UNCHANGED (no truncation, ``truncated``
    False, ``chars`` the full length). The previous-run cards show the full
    output, so nothing in the chain may cut it.

    The mock emulates OpenCode's ~64KB output pages + cursor, so the ~2.5MB
    output is collected through ~40 cursor pages — which also proves the
    collection itself is unbounded (the old 4MB collection cap is gone)."""
    services, mock, gh = mock_services()
    store = FakeStore()
    services.store = store
    services.outputs_ns = _ns(("pipeline", "outputs"))
    # ~2.55M chars: above the old 2MB store cap.
    big_output = "test line output\n" * 150_000
    assert len(big_output) > 2_000_000

    def handler(cmd, cwd):
        c = (cmd or "").strip()
        if c == "make test":
            return (0, big_output)
        return mock.default_shell(c, cwd)  # git plumbing keeps its real answers

    mock.shell_handler = handler
    config = PipelineConfig.model_validate(
        {"name": "c", "stages": [{"id": "v", "kind": "verify"}]}
    )
    g = build_graph(config=config, services=services)
    result = g.invoke(
        {**_initial(), "repo": "demo"}, {"configurable": {"thread_id": "tbig"}}
    )
    assert result["status"] == "done"
    ns = ("users", "anonymous", "pipeline", "outputs", "tbig")
    item = store.items.get((ns, "v"))
    assert item is not None
    assert item["output"] == big_output  # the FULL text, UNCHANGED
    assert item["truncated"] is False
    assert item["chars"] == len(big_output)
    # The per-run key carries the identical item — the "Previous runs" entry
    # lazy-loads it and shows the complete text.
    run_item = store.items.get((ns, "v#1"))
    assert run_item == item
    # The checkpoint state STILL keeps only the short tail (checkpoints stay
    # lean — the full text lives in the store item).
    tail = result["verify_output"]
    assert len(tail) <= 2_001
    assert tail.startswith("…")
    assert big_output.endswith(tail[1:])


def test_minimized_output_is_shorter_than_full_output():
    """Regression (issue: "deploy and verify node has 2 outputs … both of
    them have the same length"): a command output ABOVE the state cap (2K) —
    the common case the old 20K cap let through UNCHANGED, so the dashboard's
    "minimized" output was byte-identical to the full one — must land in state
    as a SHORT preview (tail() prepends "…") while the store side item holds
    the FULL text: the two outputs actually differ. Covers both shell stages
    (verify AND deploy)."""
    services, mock, gh = mock_services()
    store = FakeStore()
    services.store = store
    services.outputs_ns = _ns(("pipeline", "outputs"))
    # ~4.5k chars: above the 2K state cap.
    long_output = "ci line output\n" * 400
    assert len(long_output) > 2_000
    def handler(cmd, cwd):
        c = (cmd or "").strip()
        if c in ("make test", "deploy-demo"):
            return (0, long_output)
        return mock.default_shell(c, cwd)  # git plumbing keeps its real answers

    mock.shell_handler = handler
    config = PipelineConfig.model_validate(
        {
            "name": "c",
            "stages": [
                {"id": "v", "kind": "verify", "work": {"command": "make test"}},
                {"id": "d", "kind": "deploy", "work": {"command": "deploy-demo"}},
            ],
        }
    )
    g = build_graph(config=config, services=services)
    result = g.invoke(
        {**_initial(), "repo": "demo"}, {"configurable": {"thread_id": "tm"}}
    )
    assert result["status"] == "done"
    ns = ("users", "anonymous", "pipeline", "outputs", "tm")
    # VERIFY: the minimized (state) output is shorter than the full one...
    preview = result["verify_output"]
    item = store.items.get((ns, "v"))
    assert item is not None
    assert item["output"] == long_output  # the store holds the FULL text
    assert len(preview) <= 2_001
    assert preview.startswith("…")
    assert len(preview) < len(item["output"])  # minimized IS shorter
    assert long_output.endswith(preview[1:])
    # ...and DEPLOY: same contract.
    preview = result["deploy_output"]
    item = store.items.get((ns, "d"))
    assert item is not None
    assert item["output"] == long_output
    assert len(preview) <= 2_001
    assert preview.startswith("…")
    assert len(preview) < len(item["output"])
    assert long_output.endswith(preview[1:])


def test_agent_stage_writes_per_run_full_output():
    """Agent stages write their FULL output to a per-run store side item
    (``<stage_id>#<run>``) at completion — the work_node choke point — and a
    gate reject archives the superseded run WITH its ``run`` number, so the
    dashboard can lazy-load the FULL text of every previous run."""
    services, mock, gh = mock_services()
    store = FakeStore()
    services.store = store
    services.outputs_ns = _ns(("pipeline", "outputs"))
    config = PipelineConfig.model_validate(
        {
            "name": "c",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "gate1", "kind": "gate"},
            ],
        }
    )
    g = build_graph(config=config, services=services, checkpointer=MemorySaver())
    cfg = {"configurable": {"thread_id": "ta"}}
    g.invoke({**_initial(), "repo": "demo"}, cfg)  # plan run 1 -> gate1
    ns = ("users", "anonymous", "pipeline", "outputs", "ta")
    first = store.items.get((ns, "plan#1"))
    assert first is not None
    assert first["output"] == (
        "1. Read the code.\n2. Make the smallest change.\n3. Verify with make test."
    )
    assert first["command"] is None  # agent stage: no command / exit code
    assert first["exit"] is None
    # The plain latest-run key carries the same item.
    assert store.items.get((ns, "plan")) == first

    # Reject -> the gate archives run 1 (the entry carries run=1 + preview
    # metadata) -> plan re-runs -> run 2's full output lands under its own key.
    result = g.invoke(
        Command(resume={"action": "reject", "note": "again", "reject_target": "plan"}),
        cfg,
    )
    assert result["__interrupt__"][0].value["kind"] == "gate1"
    history = result["stage_history"]["plan"]
    assert len(history) == 1
    assert history[0]["run"] == 1
    assert history[0]["output"] == first["output"]  # preview (fits under cap)
    assert history[0]["chars"] == len(first["output"])
    assert history[0]["truncated"] is False
    second = store.items.get((ns, "plan#2"))
    assert second is not None
    assert second["output"] == first["output"]  # the mock resumes the session
    # Run 1's item SURVIVES the rerun (per-run keys are never overwritten).
    assert store.items.get((ns, "plan#1")) == first


# --------------------------------------------------------------------------
# Per-repo command overrides (pipeline/repo_commands)
# --------------------------------------------------------------------------


def test_verify_repo_override_runs_and_beats_work_command():
    """The repo override (Settings) BEATS the config's ``work.command`` —
    otherwise a config that already ships a command would never see its
    repo-specific one. The evidence shows what actually ran."""
    services, mock, gh = mock_services()
    services.repo_commands = {"demo": RepoCommands(verify="pytest -q")}
    config = PipelineConfig.model_validate(
        {
            "name": "c",
            "stages": [
                {"id": "verify", "kind": "verify", "work": {"command": "make test"}}
            ],
        }
    )
    g = build_graph(config=config, services=services)
    result = g.invoke(
        {**_initial(), "repo": "demo"}, {"configurable": {"thread_id": "rcv1"}}
    )
    assert result["status"] == "done"
    assert result["verify_command"] == "pytest -q"
    assert any(s["command"] == "pytest -q" for s in mock.shells.values())
    assert not any(s["command"] == "make test" for s in mock.shells.values())


def test_verify_command_falls_back_to_work_command_then_default():
    """No override -> ``work.command``; neither -> the built-in default."""
    services, mock, gh = mock_services()
    g = build_graph(
        config=PipelineConfig.model_validate(
            {"name": "c", "stages": [{"id": "verify", "kind": "verify"}]}
        ),
        services=services,
    )
    result = g.invoke(
        {**_initial(), "repo": "demo"}, {"configurable": {"thread_id": "rcv2"}}
    )
    assert result["verify_command"] == "make test"  # DEFAULT_VERIFY_COMMAND

    services2, mock2, _ = mock_services()
    g2 = build_graph(
        config=PipelineConfig.model_validate(
            {
                "name": "c",
                "stages": [
                    {"id": "verify", "kind": "verify", "work": {"command": "cargo test"}}
                ],
            }
        ),
        services=services2,
    )
    result2 = g2.invoke(
        {**_initial(), "repo": "demo"}, {"configurable": {"thread_id": "rcv3"}}
    )
    assert result2["verify_command"] == "cargo test"


def test_verify_repo_override_is_per_repo():
    """An override for a DIFFERENT repo does not apply; legacy slash paths
    resolve to their basename (the same identity the picker stores)."""
    services, mock, gh = mock_services()
    services.repo_commands = {"other": RepoCommands(verify="other-ci")}
    g = build_graph(
        config=PipelineConfig.model_validate(
            {"name": "c", "stages": [{"id": "verify", "kind": "verify"}]}
        ),
        services=services,
    )
    result = g.invoke(
        {**_initial(), "repo": "teams/repo/demo"},
        {"configurable": {"thread_id": "rcv4"}},
    )
    assert result["verify_command"] == "make test"
    assert not any(s["command"] == "other-ci" for s in mock.shells.values())

    # The same repo picked as a bare name matches the basename override.
    services2, mock2, _ = mock_services()
    services2.repo_commands = {"demo": RepoCommands(verify="pytest -q")}
    g2 = build_graph(
        config=PipelineConfig.model_validate(
            {"name": "c", "stages": [{"id": "verify", "kind": "verify"}]}
        ),
        services=services2,
    )
    result2 = g2.invoke(
        {**_initial(), "repo": "org/demo"}, {"configurable": {"thread_id": "rcv5"}}
    )
    assert result2["verify_command"] == "pytest -q"


def test_deploy_repo_override_runs_on_the_target_server():
    """The deploy stage resolves the same way: repo override -> work.command
    -> the placeholder. The evidence (deploy_command) shows what ran. The
    target selection is seeded — deploy syncs the issue's ``target_branch``
    (ALWAYS non-empty: normalized at provisioning / migrated at intake)."""
    services, mock, gh = mock_services()
    services.repo_commands = {"demo": RepoCommands(deploy="make ship")}
    config = PipelineConfig.model_validate(
        {"name": "c", "stages": [{"id": "deploy", "kind": "deploy"}]}
    )
    g = build_graph(config=config, services=services)
    result = g.invoke(
        {**_initial(), "repo": "demo", "target_branch": "main"},
        {"configurable": {"thread_id": "rcd1"}},
    )
    assert result["status"] == "done"
    assert result["deploy_command"] == "make ship"
    assert any(s["command"] == "make ship" for s in mock.shells.values())


def test_test_stage_repo_override_feeds_the_boot_prompt():
    """The test stage's boot command resolves the same way and lands in the
    agent prompt's <boot_command> section."""
    services, mock, gh = mock_services()
    services.repo_commands = {"demo": RepoCommands(test="npm run dev")}
    config = PipelineConfig.model_validate(
        {"name": "c", "stages": [{"id": "t", "kind": "test"}]}
    )
    g = build_graph(config=config, services=services)
    branch = "issue/add-rate-limiting"
    mock.remote_branches.add(branch)  # the dev stage would have pushed it
    result = g.invoke(
        {**_initial(), "branch": branch}, {"configurable": {"thread_id": "rtt1"}}
    )
    assert result["status"] == "done"
    prompt = mock.prompts_for(result["sessions"]["t"])[0]
    assert "Run: npm run dev" in prompt


# --------------------------------------------------------------------------
# Factory: store loading + per-thread config pinning
# --------------------------------------------------------------------------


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
    assert {"plan", "gate1", "deploy", "merge", "done", "escalated"} <= set(g.nodes)


def test_factory_state_read_with_async_guarded_store():
    """The issue page's state fetch (threads.read -> graph factory ->
    services): with an AsyncPostgresStore-shaped store the factory must not
    touch the sync search api — that call 500'd every state read."""
    store = AsyncGuardStore(
        {(_ns(("pipeline", "repo_commands")), "demo"): {"verify": "pytest -q"}}
    )
    runtime = _runtime(store, access_context="threads.read")
    g = asyncio.run(graph({"configurable": {"thread_id": "a"}}, runtime))
    assert {"plan", "gate1", "deploy", "merge", "done", "escalated"} <= set(g.nodes)


def test_factory_no_store_uses_default():
    runtime = SimpleNamespace(store=None)
    g = asyncio.run(graph({"configurable": {"thread_id": "a"}}, runtime))
    assert {"plan", "gate1", "deploy"} <= set(g.nodes)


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
    assert {"plan", "gate1", "deploy", "merge"} <= set(g.nodes)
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


def test_factory_state_read_does_not_write_pin():
    """State reads (threads.read) resolve the config for topology but must not
    write pins — the dashboard polls thread state every few seconds, so a pin
    written on a read would resurrect pins that were just deleted."""
    store = FakeStore(
        {
            (_ns(META_NS), "default"): {"name": "two"},
            (_ns(CONFIGS_NS), "two"): _config_two(),
        }
    )
    runtime = _runtime(store, access_context="threads.read")
    g = asyncio.run(graph({"configurable": {"thread_id": "thread-r"}}, runtime))
    assert {"plan", "build", "gate1"} <= set(g.nodes)
    assert (_ns(PINS_NS), "thread-r") not in store.items


def test_factory_state_update_does_not_write_pin():
    """State updates (threads.update — e.g. the dashboard marking a thread
    cancelled) also must not write pins."""
    store = FakeStore(
        {
            (_ns(META_NS), "default"): {"name": "two"},
            (_ns(CONFIGS_NS), "two"): _config_two(),
        }
    )
    runtime = _runtime(store, access_context="threads.update")
    asyncio.run(graph({"configurable": {"thread_id": "thread-u"}}, runtime))
    assert (_ns(PINS_NS), "thread-u") not in store.items


def test_factory_state_read_does_not_snapshot_name_pin():
    """A name-only pin stays name-only on reads; the snapshot upgrade happens
    on the next real run (threads.create_run)."""
    store = FakeStore(
        {
            (_ns(META_NS), "default"): {"name": "two"},
            (_ns(CONFIGS_NS), "two"): _config_two(),
            (_ns(PINS_NS), "thread-n"): {"name": "two"},
        }
    )
    runtime = _runtime(store, access_context="threads.read")
    asyncio.run(graph({"configurable": {"thread_id": "thread-n"}}, runtime))
    assert store.items[(_ns(PINS_NS), "thread-n")] == {"name": "two"}
    # …and the next run does upgrade it.
    run_runtime = _runtime(store, access_context="threads.create_run")
    asyncio.run(graph({"configurable": {"thread_id": "thread-n"}}, run_runtime))
    pin = store.items[(_ns(PINS_NS), "thread-n")]
    assert pin["name"] == "two"
    assert pin["config"] == _config_two()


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