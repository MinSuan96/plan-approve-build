"""Unit tests for the pipeline graph (MemorySaver + mocked OpenCode/GitHub).

The graph runs against ``tests/mock_opencode.py``: real client code over a
mock transport, scripted agent replies and shell results. Covers the
orchestration machinery: gates, reject loops, escalation decisions, the
automatic retry loops (CI red / review findings / merge conflict) with the
round cap, the pr gate (approve ALWAYS merges + deploys; skip merges but
skips the deploy), hard-failure escalation, and session/worktree reuse.
"""

from __future__ import annotations

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from mock_opencode import FakeStore as _FakeStore
from mock_opencode import mock_services
from plan_approve_build.graph import build_graph
from plan_approve_build.nodes.agents import (
    ensure_worktree,
    issue_branch_candidates,
    issue_branch_name,
)
from plan_approve_build.pipeline_schema import PipelineConfig

ISSUE = "Add rate limiting to /api/build"


def _branch(thread_id: str, title: str = "") -> str:
    """The branch a thread's issues cut under the ``issue/<slug>-<number>``
    naming (the same helper the nodes use — the tests that PIN the naming
    assert the shape explicitly; the rest just need the thread's branch
    identity)."""
    return issue_branch_name(title, ISSUE, thread_id)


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


def _minimal_config():
    """plan -> gate1: the smallest config that exercises gate/escalation."""
    return PipelineConfig.model_validate(
        {
            "name": "minimal",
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


def _full_graph(thread_id: str, github: bool = True):
    services, mock, gh = mock_services(github=github)
    _seed_agent_pr(gh, thread_id)
    graph = build_graph(checkpointer=MemorySaver(), services=services)
    cfg = {"configurable": {"thread_id": thread_id}}
    return graph, cfg, mock, gh


def _seed_agent_pr(gh, thread_id: str, number: int = 1) -> dict:
    """Seed the PR the pr AGENT creates in production (``gh pr create``).

    The mock world has no ``gh`` CLI, so the pull the agent "created" simply
    exists on (mock) GitHub before the pr node runs — the node records it
    through its find-by-branch lookup (the signal-fallback path). The merge
    node then merges THAT pull (the API actions the pipeline kept)."""
    return gh.add_pull(number, f"octo:{_branch(thread_id)}", repo="demo")


def _approve(resume={"action": "approve", "note": None}):
    return Command(resume=resume)


def _stage_of(mock, session_id: str) -> str:
    """The session's FIRST prompt. Round 2+ prompts are CONTINUE continuations
    (no template markers), so scripted replies resolve the stage from round 1."""
    seen = mock.sessions.get(session_id, {}).get("prompts") or []
    return seen[0] if seen else ""


# --------------------------------------------------------------------------
# Gates: approve / reject / validation
# --------------------------------------------------------------------------


def test_approve_path_reaches_done():
    graph, cfg, mock, gh = _new_graph("approve")
    result = graph.invoke(_initial(), cfg)

    # Paused at GATE 1 with a renderable payload.
    assert "__interrupt__" in result
    intr = result["__interrupt__"][0]
    assert intr.value["kind"] == "gate1"
    # Gate payloads carry no plan-pass / gate-tally counter: the dashboard
    # reads the subject node's real execution count from state.attempts.
    assert "round" not in intr.value
    # The payload carries the gate's subject — NOT the previous node's output
    # (the plan renders in its own node panel; checkpoints stay small).
    assert "plan" not in intr.value
    # ...but it DOES carry the reject candidates: every stage before the gate
    # (here: just the plan stage) — the dashboard renders the destination
    # picker from it, and the reject decision must name one of them.
    assert intr.value["reject_targets"] == ["plan"]

    result = graph.invoke(_approve(), cfg)
    assert "__interrupt__" not in result
    assert result["status"] == "done"
    assert result["round"] == 1
    assert result["gate"] == {"action": "approve", "note": None}


def test_reject_loops_back_with_feedback_and_resumes_the_session():
    """Manual rejects are human decisions: they loop back indefinitely. The
    plan stage RESUMES its round-1 session with the note appended."""
    graph, cfg, mock, gh = _new_graph("reject")
    result = graph.invoke(_initial(), cfg)
    assert result["round"] == 1
    plan_session = result["sessions"]["plan"]

    result = graph.invoke(
        Command(resume={"action": "reject", "note": "misses the retry path", "reject_target": "plan"}),
        cfg,
    )
    assert "__interrupt__" in result
    assert result["round"] == 2

    # Same session, second prompt carries the feedback — as a CONTINUE
    # continuation (only what is new), NOT a re-injection of the template.
    prompts = mock.prompts_for(plan_session)
    assert len(prompts) == 2
    assert "misses the retry path" in prompts[1]
    assert prompts[1].startswith("You are being re-run")
    assert "PLANNING stage" not in prompts[1]

    # Round 3: no cap; the gate simply re-pauses.
    result = graph.invoke(
        Command(resume={"action": "reject", "note": "still wrong", "reject_target": "plan"}),
        cfg,
    )
    assert result["round"] == 3
    assert result["status"] == "awaiting_gate"
    assert len(mock.prompts_for(plan_session)) == 3


def test_reject_without_note_is_rejected():
    graph, cfg, mock, gh = _new_graph("no-note")
    graph.invoke(_initial(), cfg)
    # The destination IS valid here — the test isolates the note rule.
    with pytest.raises(ValueError, match="note"):
        graph.invoke(
            Command(
                resume={
                    "action": "reject",
                    "note": None,
                    "reject_target": "plan",
                }
            ),
            cfg,
        )


def test_reject_without_destination_is_rejected():
    """A reject WITHOUT a destination is rejected too: the choice is the
    human's and mandatory (the candidate list the payload carried). An
    UNKNOWN id is not a valid destination either — fresh threads per case (a
    failed resume leaves the gate paused for the next attempt)."""
    graph, cfg, mock, gh = _new_graph("no-destination")
    graph.invoke(_initial(), cfg)  # plan -> gate1 (the only candidate: plan)
    with pytest.raises(ValueError, match="destination"):
        graph.invoke(Command(resume={"action": "reject", "note": "redo"}), cfg)

    graph2, cfg2, _mock2, _gh2 = _new_graph("no-destination-unknown")
    graph2.invoke(_initial(), cfg2)
    with pytest.raises(ValueError, match="destination"):
        graph2.invoke(
            Command(
                resume={
                    "action": "reject",
                    "note": "redo",
                    "reject_target": "nope",
                }
            ),
            cfg2,
        )


def test_reject_destination_must_precede_the_gate():
    """A destination AFTER the gate is not a valid reject target (a reject
    loops back): plan -> gate1 -> implement, and gate1 rejects to
    "implement" — rejected (the candidate list carries only "plan")."""
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "reject-forward",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "gate1", "kind": "gate"},
                {"id": "implement", "kind": "implement"},
            ],
        }
    )
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "reject-forward"}}
    g.invoke(_initial(), cfg)  # plan -> gate1
    with pytest.raises(ValueError, match="destination"):
        g.invoke(
            Command(
                resume={
                    "action": "reject",
                    "note": "redo",
                    "reject_target": "implement",
                }
            ),
            cfg,
        )


def test_invalid_action_is_rejected():
    graph, cfg, mock, gh = _new_graph("bad-action")
    graph.invoke(_initial(), cfg)
    with pytest.raises(ValueError, match="Invalid gate action"):
        graph.invoke(Command(resume={"action": "maybe", "note": None}), cfg)


# --------------------------------------------------------------------------
# Draft threads: submitting an issue drafts it (no run); the dashboard's
# Start button begins the pipeline with a plain input run.
# --------------------------------------------------------------------------


def test_draft_thread_runs_nothing_until_started():
    """The start contract, end to end: a thread seeded as ``draft`` (the
    dashboard's new-issue flow writes these values directly — no run is
    created) executes NOTHING — no agent session, no worktree, no branch.
    Starting it (the Start button's plain input run, which restarts from the
    first stage) runs the pipeline as usual: the plan stage executes, cuts
    the branch/worktree, and pauses at the first gate."""
    graph, cfg, mock, gh = _new_graph("draft-start")
    branch = _branch("draft-start", ISSUE)  # the title seeds the slug here

    # Seed the draft state exactly like the dashboard's state write.
    graph.update_state(
        cfg,
        {
            "title": ISSUE,
            "issue": ISSUE,
            "repo": "demo",
            "plan": "",
            "gate": None,
            "feedback": None,
            "round": 0,
            "status": "draft",
        },
    )

    # Nothing ran: no sessions, no worktrees, no branch anywhere.
    assert not mock.sessions
    assert not mock.worktrees
    assert branch not in mock.branches
    assert branch not in mock.remote_branches

    # Start: a plain input run (the Start button's POST) restarts from the
    # first stage — the issue's fields already live in the checkpoint.
    result = graph.invoke({"status": "planning"}, cfg)

    # The plan stage ran and paused at the first gate, as any fresh run does.
    assert "__interrupt__" in result
    assert result["__interrupt__"][0].value["kind"] == "gate1"
    assert result["status"] == "awaiting_gate"
    # ...and only NOW do the worktree/branch exist (ensure_worktree runs
    # inside the work nodes — a draft never reaches them).
    assert result["sessions"]["plan"] in mock.sessions
    assert result["worktree"]
    assert result["branch"] == branch
    assert branch in mock.branches


# --------------------------------------------------------------------------
# Gate reject routing: the fix belongs in the code (README), not re-review
# --------------------------------------------------------------------------


def test_gate2_reject_loops_to_implement_not_review():
    """The reject destination is the HUMAN's choice: the test picks implement
    (the natural target — "disapproving at gate 2 goes back to implementation,
    not review"), and the loop runs implement -> CI -> review -> gate 2 again.
    The gate payload carries no counter; the dashboard reads the subject's
    state.attempts — but it DOES carry the reject candidates (every stage
    before the gate)."""
    graph, cfg, mock, gh = _full_graph("gate2-reject")
    graph.invoke(_initial(), cfg)  # plan -> gate1
    result = graph.invoke(_approve(), cfg)  # gate1 -> implement -> verify -> review -> gate2
    assert result["__interrupt__"][0].value["kind"] == "gate2"
    assert "round" not in result["__interrupt__"][0].value  # no gate/plan tally
    # The payload offers EVERY stage before the gate as a reject destination.
    assert result["__interrupt__"][0].value["reject_targets"] == [
        "plan",
        "gate1",
        "implement",
        "verify",
        "test",
        "review",
    ]

    result = graph.invoke(
        Command(
            resume={
                "action": "reject",
                "note": "the limiter needs a cleanup pass",
                "reject_target": "implement",
            }
        ),
        cfg,
    )
    # The reject landed on IMPLEMENT (not review): implement re-ran, and so
    # did verify + review on the way back to the gate.
    assert result["__interrupt__"][0].value["kind"] == "gate2"
    assert result["attempts"]["implement"] == 2
    assert result["attempts"]["review"] == 2
    # The gate payload still carries no counter after the reject loop; the
    # node panel reads implement/review attempts from state.attempts instead.
    assert "round" not in result["__interrupt__"][0].value
    # The reject note reached the implement session as feedback — a CONTINUE
    # continuation (only what is new), not a re-injection of the template.
    implement_prompts = mock.prompts_for(result["sessions"]["implement"])
    assert len(implement_prompts) == 2
    assert "cleanup pass" in implement_prompts[1]
    assert "IMPLEMENTATION stage" not in implement_prompts[1]
    # The SAME note also reaches the REVIEW stage (on the gate_note channel —
    # implement consumes/clears ``feedback`` first), so the reviewers check the
    # human's concern is addressed in the diff, not just the plan.
    review_prompts = mock.prompts_for(result["sessions"]["review:0"])
    assert len(review_prompts) == 2
    assert "cleanup pass" in review_prompts[1]
    assert "<feedback>" in review_prompts[1]


def test_gate_note_cleared_on_approval_no_leak():
    """gate_note persists until the gate is re-approved, then clears. A
    plan-level (gate 1) reject note therefore never leaks into the code review
    that follows the approval — only a reject of the gate that reviews the code
    (gate 2) reaches the reviewers (see the gate2-reject test)."""
    graph, cfg, mock, gh = _full_graph("gate-note-clear")
    first = graph.invoke(_initial(), cfg)  # plan -> gate1
    assert first.get("gate_note") is None

    result = graph.invoke(
        Command(
            resume={
                "action": "reject",
                "note": "rethink the approach",
                "reject_target": "plan",
            }
        ),
        cfg,
    )
    # plan re-ran -> gate1; the note is held on gate_note meanwhile.
    assert result["__interrupt__"][0].value["kind"] == "gate1"
    assert result["gate_note"] == "rethink the approach"

    # Approve -> gate_note cleared; the pipeline works forward to gate2.
    result = graph.invoke(_approve(), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate2"
    assert result.get("gate_note") is None
    # The plan-level note did NOT leak into any review prompt.
    review_prompts = mock.prompts_for(result["sessions"]["review:0"])
    assert review_prompts
    assert all("rethink the approach" not in p for p in review_prompts)


def test_pr_gate_reject_loops_to_implement():
    """The pr gate (gate3) is a PLAIN gate now — its reject takes the same
    fix-and-reship route as every gate: the HUMAN picks the destination (here
    implement, the natural target). The old automatic target (the pr stage)
    just re-found the existing PR and returned straight to the gate."""
    graph, cfg, mock, gh = _full_graph("gate3-reject")
    graph.invoke(_initial(), cfg)
    for _ in range(2):  # gate1, gate2
        result = graph.invoke(_approve(), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate3"

    result = graph.invoke(
        Command(
            resume={
                "action": "reject",
                "note": "not ready to ship",
                "reject_target": "implement",
            }
        ),
        cfg,
    )
    # implement re-ran; the pipeline works back to the next gate (gate2).
    assert result["__interrupt__"][0].value["kind"] == "gate2"
    assert result["attempts"]["implement"] == 2


def test_gate_skip_optional_stage_goes_to_pr():
    """A gate whose NEXT stage is optional offers "skip": it jumps past the
    optional stage AND its gate (the gate that reviews it) straight to the
    next work stage — the optional stage never runs. (The base config has no
    optional stages — test runs before review — so this exercises the
    mechanism on a custom config.)"""
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "skip-optional",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "gate1", "kind": "gate"},
                {"id": "implement", "kind": "implement"},
                {"id": "verify", "kind": "verify"},
                {"id": "gate2", "kind": "gate"},
                {"id": "test", "kind": "test", "optional": True},
                {"id": "gate3", "kind": "gate"},
                {"id": "pr", "kind": "pr"},
            ],
        }
    )
    graph = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    _seed_agent_pr(gh, "skip-optional")
    cfg = {"configurable": {"thread_id": "skip-optional"}}
    graph.invoke(_initial(), cfg)  # plan -> gate1
    result = graph.invoke(_approve(), cfg)  # gate1 -> implement -> verify -> gate2
    assert result["__interrupt__"][0].value["kind"] == "gate2"
    # The payload offers skipping the optional next stage.
    assert result["__interrupt__"][0].value["skip"] == "test"

    # Skip: past test + gate3 -> pr -> done (no gate follows the pr stage in
    # this config, so there is no merge node — the PR is simply opened).
    result = graph.invoke(Command(resume={"action": "skip", "note": None}), cfg)
    assert "__interrupt__" not in result
    # The decision records WHICH stage was skipped (a skip is an approval that
    # jumps past it) — the dashboard renders "approve and skip test", not "skip".
    assert result["gate"] == {"action": "skip", "note": None, "skip": "test"}
    # pr ran; test never did.
    assert result["pr_number"] == 1
    assert "test" not in result.get("attempts", {})
    assert result.get("test_output") is None


def test_gate_reject_destination_from_decision():
    """The reject destination is the DECISION's, not a config field: this
    gate2 rejects to review (the human's choice — not the nearest implement),
    so implement does NOT re-run. There is no reject_target setting anymore."""
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "reject-destination",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "gate1", "kind": "gate"},
                {"id": "implement", "kind": "implement"},
                {"id": "verify", "kind": "verify"},
                {"id": "review", "kind": "review"},
                {"id": "gate2", "kind": "gate"},
            ],
        }
    )
    graph = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "reject-destination"}}
    graph.invoke(_initial(), cfg)  # plan -> gate1
    result = graph.invoke(_approve(), cfg)  # gate1 -> implement -> verify -> review -> gate2
    assert result["__interrupt__"][0].value["kind"] == "gate2"
    assert result["attempts"]["implement"] == 1
    assert result["attempts"]["review"] == 1
    # The payload offers every preceding stage (plan, gate1, implement,
    # verify, review) — review is among them.
    assert result["__interrupt__"][0].value["reject_targets"] == [
        "plan",
        "gate1",
        "implement",
        "verify",
        "review",
    ]

    # Reject -> review (the CHOSEN destination), NOT implement.
    result = graph.invoke(
        Command(
            resume={
                "action": "reject",
                "note": "re-check",
                "reject_target": "review",
            }
        ),
        cfg,
    )
    assert result["__interrupt__"][0].value["kind"] == "gate2"
    assert result["attempts"]["review"] == 2  # review re-ran
    assert result["attempts"]["implement"] == 1  # implement did NOT
    # The decision carries the chosen destination (state + timeline).
    assert result["gate"]["reject_target"] == "review"


def test_reject_archives_the_CHOSEN_target_output():
    """The archive follows the CHOSEN node: gate2 rejects to plan (not the
    nearest implement), so PLAN's output is archived at the reject — and
    implement's is NOT (its rerun archives its own output when it runs)."""
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "reject-archive",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "gate1", "kind": "gate"},
                {"id": "implement", "kind": "implement"},
                {"id": "gate2", "kind": "gate"},
            ],
        }
    )
    graph = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "reject-archive"}}
    graph.invoke(_initial(), cfg)  # plan -> gate1
    first_plan = graph.invoke(_approve(), cfg)["plan"]  # implement -> gate2
    assert first_plan

    result = graph.invoke(
        Command(
            resume={
                "action": "reject",
                "note": "rethink from the plan",
                "reject_target": "plan",
            }
        ),
        cfg,
    )
    # PLAN's first-run output was archived at the reject ...
    history = result["stage_history"]["plan"]
    assert len(history) == 1
    assert history[0]["output"] == first_plan
    # ... and implement's output was NOT (it reruns and archives its own).
    assert not (result["stage_history"].get("implement") or [])
    # The loop went back to PLAN: it re-ran and re-paused at gate1.
    assert result["__interrupt__"][0].value["kind"] == "gate1"


def test_rerun_archives_previous_output():
    """A rerun ARCHIVES the stage's current output into stage_history (the node
    card minimizes it the moment the rerun starts) and refreshes the live field
    — the old output never lingers as the live output until the new run lands.
    The archive happens at the reject (the gate archives the target), NOT on
    completion, so the first run leaves no history of its own."""
    graph, cfg, mock, gh = _new_graph("history")  # plan -> gate1
    first = graph.invoke(_initial(), cfg)  # plan runs (round 1) -> gate1
    first_plan = first["plan"]
    assert first_plan  # the first run produced output
    # No history yet: a plain run does NOT snapshot itself (the archive is for
    # SUPERSEDED runs, created when a rerun starts).
    assert not (first.get("stage_history") or {}).get("plan")

    result = graph.invoke(
        Command(resume={"action": "reject", "note": "again", "reject_target": "plan"}),
        cfg,
    )
    # plan re-ran (round 2) -> gate1.
    assert result["__interrupt__"][0].value["kind"] == "gate1"
    history = result["stage_history"]["plan"]
    # The FIRST run's output was archived (superseded) — exactly one entry.
    assert len(history) == 1
    assert history[0]["output"] == first_plan
    assert "at" in history[0]
    # The entry points at the run's FULL-output store item (``plan#1``) and
    # describes its inline preview.
    assert history[0]["run"] == 1
    assert history[0]["chars"] == len(first_plan)
    assert history[0]["truncated"] is False
    # The live plan field holds the rerun's (fresh) output.
    assert result["plan"]


def test_archive_stage_output_without_attempts_tracks_run_zero():
    """Legacy state (no ``attempts`` — a thread checkpointed before the counter
    existed): the archived entry gets ``run`` 0, so the dashboard offers NO
    full-output disclosure for it (falsy) and falls back to the inline preview.
    A preview cut at the cap is flagged ``truncated`` with the full ``chars``.
    """
    from plan_approve_build.nodes.agents import _archive_stage_output

    updates = _archive_stage_output({"plan": "x" * 5000}, "plan", ("plan",), ())
    entry = updates["stage_history"]["plan"][0]
    assert entry["run"] == 0
    assert entry["chars"] == 5000
    assert entry["truncated"] is True
    assert entry["output"] == "x" * 4000  # HISTORY_OUTPUT_CAP


# --------------------------------------------------------------------------
# Escalation decision point (manual gate escalation)
# --------------------------------------------------------------------------


def test_gate_escalate_pauses_at_escalation_decision():
    graph, cfg, mock, gh = _new_graph("escalate")
    graph.invoke(_initial(), cfg)
    result = graph.invoke(Command(resume={"action": "escalate", "note": None}), cfg)
    assert "__interrupt__" in result
    intr = result["__interrupt__"][0]
    assert intr.value["kind"] == "escalation"
    assert intr.value["gate"] == "gate1"
    assert intr.value["previous"] == "plan"
    assert intr.value["reason"] is None  # manual escalation: no reason
    assert result["status"] == "escalated"


def test_escalation_continue_returns_to_the_gate():
    """Retry (wire action ``continue``) returns to the gate itself; nothing
    re-runs and the attempt count is preserved."""
    graph, cfg, mock, gh = _new_graph("esc-continue")
    result = graph.invoke(_initial(), cfg)
    assert result["round"] == 1
    graph.invoke(Command(resume={"action": "escalate", "note": None}), cfg)
    result = graph.invoke(Command(resume={"action": "continue"}), cfg)
    assert "__interrupt__" in result
    intr = result["__interrupt__"][0]
    assert intr.value["kind"] == "gate1"  # back at the gate
    assert result["round"] == 1  # no re-plan: the round is unchanged
    # A non-restart decision leaves prior attempt counts intact.
    assert result["attempts"]["plan"] == 1
    assert result["status"] == "awaiting_gate"


def test_continue_after_work_node_escalation_marks_running():
    """The status fix: continuing a WORK-node escalation (context carries
    "node" — stop / stage_error / retry cap) retries that node, which executes
    NOW. The escalation node marks the thread "running" (the gate's own
    pattern) so the dashboard never shows a stale "waiting" while the agent
    works. The timeline records the status it set (the retried node overwrites
    the live status when it completes)."""
    graph, cfg, mock, gh = _full_graph("esc-work-running")
    graph.invoke(_initial(), cfg)  # gate1
    mock.fail_prompts_remaining = 1  # the implement agent explodes -> stage_error
    result = graph.invoke(_approve(), cfg)
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "implement"  # a work-node escalation

    result = graph.invoke(Command(resume={"action": "continue"}), cfg)
    esc = [t for t in result["timeline"] if t["node"] == "escalated"]
    assert esc[-1]["delta"]["status"] == "running"  # NOT the stale awaiting_gate


def test_continue_after_gate_escalation_stays_awaiting_gate():
    """A MANUAL gate escalation (context carries "gate", no "node") continues
    back to the gate, which pauses again — the status stays "awaiting_gate"
    (the work-node "running" fix must not leak into the gate path)."""
    graph, cfg, mock, gh = _new_graph("esc-gate-status")
    graph.invoke(_initial(), cfg)
    graph.invoke(Command(resume={"action": "escalate", "note": None}), cfg)
    result = graph.invoke(Command(resume={"action": "continue"}), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate1"  # back at the gate
    esc = [t for t in result["timeline"] if t["node"] == "escalated"]
    assert esc[-1]["delta"]["status"] == "awaiting_gate"


def test_escalation_continue_carries_feedback():
    """Continue may carry feedback for the retried node: it lands in
    state.feedback (the implement stage consumes it like a gate-reject note).
    """
    graph, cfg, mock, gh = _new_graph("esc-feedback")
    graph.invoke(_initial(), cfg)
    graph.invoke(Command(resume={"action": "escalate", "note": None}), cfg)
    result = graph.invoke(
        Command(resume={"action": "continue", "feedback": "focus on the retry path"}),
        cfg,
    )
    assert result["feedback"] == "focus on the retry path"
    assert result["__interrupt__"][0].value["kind"] == "gate1"  # back at the gate


def test_escalation_restart_resets_the_pipeline():
    graph, cfg, mock, gh = _new_graph("esc-restart")
    graph.invoke(_initial(), cfg)
    graph.invoke(Command(resume={"action": "escalate", "note": None}), cfg)
    # Seed a stale count that only a restart may clear; continue would keep it.
    graph.update_state(cfg, {"attempts": {"plan": 7}})
    result = graph.invoke(Command(resume={"action": "restart"}), cfg)
    assert "__interrupt__" in result
    intr = result["__interrupt__"][0]
    assert intr.value["kind"] == "gate1"
    assert result["round"] == 1
    assert result["gate"] is None
    # Restart cleared the seeded count; the fresh plan run is attempt 1.
    assert result["attempts"]["plan"] == 1


def test_escalation_restart_with_rewritten_issue():
    graph, cfg, mock, gh = _new_graph("esc-rewrite")
    graph.invoke(_initial(), cfg)
    graph.invoke(Command(resume={"action": "escalate", "note": None}), cfg)
    result = graph.invoke(
        Command(
            resume={
                "action": "restart",
                "issue": "  a rewritten issue  ",
                "title": "  a rewritten title  ",
            }
        ),
        cfg,
    )
    assert result["issue"] == "a rewritten issue"
    assert result["title"] == "a rewritten title"
    assert "__interrupt__" in result


def test_escalation_restart_resets_the_workspace_in_place():
    """Restart is a fresh start, but NOT a re-cut: the branch and dev worktree
    SURVIVE (same identity) and are reset IN PLACE — every change discarded,
    the checkout hard-reset to the freshly fetched start ref and force-pushed
    — while the restarted plan stage gets a BRAND-NEW session with the FULL
    template. The store-side session tracking is wiped too: it is what a retry
    ADOPTS the old session from, so without the wipe the restarted stage would
    resurrect S1."""
    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    graph = build_graph(
        checkpointer=MemorySaver(), config=_minimal_config(), services=services
    )
    cfg = {"configurable": {"thread_id": "esc-restart-fresh"}}
    # Seed origin/main so the start-ref resolution takes the realistic
    # origin path (a fresh clone always has the remote default branch).
    mock.remote_branches.add("main")
    result = graph.invoke(_initial(), cfg)  # plan runs in session S1 -> gate1
    s1 = result["sessions"]["plan"]
    old_wt = result["worktree"]
    branch = result["branch"]
    assert old_wt == "/wt/0"
    assert branch in mock.branches and branch in mock.remote_branches

    graph.invoke(Command(resume={"action": "escalate", "note": None}), cfg)
    result = graph.invoke(Command(resume={"action": "restart"}), cfg)
    # The restarted pipeline re-ran the plan stage and paused at gate1 again.
    assert result["__interrupt__"][0].value["kind"] == "gate1"

    # In-place reset: the branch + worktree SURVIVE (never deleted, never
    # re-cut) — the reset hard-reset the checkout to origin/main and
    # force-pushed it back.
    assert old_wt not in mock.removed_worktrees
    assert branch not in mock.removed_branches
    assert result["branch"] == branch
    assert result["worktree"] == old_wt
    assert branch in mock.branches and branch in mock.remote_branches
    assert any(
        c.startswith("git reset --hard origin/main") for c in _commands(mock)
    )
    assert any("--force-with-lease" in c for c in mock.force_pushes)

    # Fresh sessions: the old session got NOTHING more; the new one starts
    # with the full PLANNING template (not a CONTINUE continuation) — the
    # tracking wipe is what keeps the adoption from resuming S1.
    s2 = result["sessions"]["plan"]
    assert s2 != s1
    assert len(mock.prompts_for(s1)) == 1
    prompts = mock.prompts_for(s2)
    assert len(prompts) == 1
    assert "PLANNING stage" in prompts[0]
    assert "You are being re-run" not in prompts[0]
    # The tracking item now carries the FRESH session (the wiped trail was
    # re-written by the restarted stage, not the old one).
    item = store.items.get((SESSIONS_NS + ("esc-restart-fresh",), "plan"))
    assert item == {"session": s2, "role": "dev"}
    # The workspace outcome rides the escalation's timeline event.
    esc = [e for e in result["timeline"] if e["node"] == "escalated"]
    assert "dev reset to origin/main" in esc[-1]["delta"]["workspace"]
    assert esc[-1]["delta"]["sessions"] == "cleared"


def _commands(mock) -> list[str]:
    """Every shell command the mock ran (assertion helper)."""
    return [s["command"] for s in mock.shells.values()]


def test_escalation_restart_after_reject_starts_fresh():
    """A gate reject RESUMED the plan session with the note; a restart after
    it still starts fresh: a brand-new session with the full template and
    the reject's feedback cleared — the store tracking (which a retry would
    adopt) is wiped alongside ``state.sessions``."""
    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    graph = build_graph(
        checkpointer=MemorySaver(), config=_minimal_config(), services=services
    )
    cfg = {"configurable": {"thread_id": "esc-restart-reject"}}
    result = graph.invoke(_initial(), cfg)  # plan in S1 -> gate1
    s1 = result["sessions"]["plan"]
    graph.invoke(
        Command(resume={"action": "reject", "note": "fix the plan", "reject_target": "plan"}),
        cfg,
    )
    # The reject resumed S1 with the note (round 2) ...
    assert len(mock.prompts_for(s1)) == 2
    assert result["__interrupt__"][0].value["kind"] == "gate1"

    graph.invoke(Command(resume={"action": "escalate", "note": None}), cfg)
    result = graph.invoke(Command(resume={"action": "restart"}), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate1"
    assert result["feedback"] is None

    s2 = result["sessions"]["plan"]
    assert s2 != s1
    assert len(mock.prompts_for(s1)) == 2  # the old session got nothing more
    prompts = mock.prompts_for(s2)
    assert len(prompts) == 1
    assert "PLANNING stage" in prompts[0]
    item = store.items.get((SESSIONS_NS + ("esc-restart-reject",), "plan"))
    assert item == {"session": s2, "role": "dev"}


def test_escalation_restart_with_new_title_keeps_the_branch():
    """Restart carrying a new title: renaming is OUT of scope — the branch
    keeps its original name (the in-place reset does not re-cut), and the
    restarted issue text is the new one."""
    graph, cfg, mock, gh = _new_graph("esc-restart-title")
    graph.invoke(_initial(), cfg)  # plan -> gate1 (branch <slug>-<num>)
    branch = graph.get_state(cfg).values["branch"]
    graph.invoke(Command(resume={"action": "escalate", "note": None}), cfg)
    result = graph.invoke(
        Command(resume={"action": "restart", "title": "Ship the widget"}), cfg
    )
    # The old branch SURVIVES (never deleted, never re-cut) ...
    assert branch not in mock.removed_branches
    assert result["branch"] == branch
    assert branch in mock.branches
    # ... and the issue/title carry the rewrite.
    assert result["title"] == "Ship the widget"


def test_escalation_restart_removes_the_test_worktree_too():
    """Restart resets the DEV checkout IN PLACE (kept + hard-reset) but removes
    the TEST worktree + its local branch — the rewritten history makes the
    testing server's checkout stale, and the test stage recreates both from
    the force-pushed origin/<branch>."""
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "esc-restart-both",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "gate1", "kind": "gate"},
                {"id": "implement", "kind": "implement"},
                {"id": "test", "kind": "test"},
                {"id": "gate2", "kind": "gate"},
            ],
        }
    )
    graph = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "esc-restart-both-1"}}
    graph.invoke(_initial(), cfg)
    result = graph.invoke(_approve(), cfg)  # gate1 -> implement -> test -> gate2
    assert result["__interrupt__"][0].value["kind"] == "gate2"
    dev_wt, test_wt = result["worktree"], result["test_worktree"]
    assert dev_wt and test_wt
    branch = result["branch"]

    graph.invoke(Command(resume={"action": "escalate", "note": None}), cfg)
    result = graph.invoke(Command(resume={"action": "restart"}), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate1"
    # The DEV branch + worktree SURVIVE (reset in place, never re-cut) ...
    assert result["branch"] == branch
    assert result["worktree"] == dev_wt
    # ... the TEST worktree field clears (the testing server's checkout is
    # removed — stale after the rewrite — and the test stage re-creates it
    # from the force-pushed origin/<branch>). (One mock server hosts every
    # role, so dev/test may share the path and the test-local branch delete
    # rides the shared removal lists; the FIELD clearing + the reset outcome
    # are the contract the unit test can pin.)
    assert result["test_worktree"] is None
    esc = [e for e in result["timeline"] if e["node"] == "escalated"]
    assert "dev reset" in esc[-1]["delta"]["workspace"]
    assert "test worktree removed" in esc[-1]["delta"]["workspace"]


def test_escalation_cancel_terminates_as_cancelled():
    graph, cfg, mock, gh = _new_graph("esc-cancel")
    graph.invoke(_initial(), cfg)
    graph.invoke(Command(resume={"action": "escalate", "note": None}), cfg)
    result = graph.invoke(Command(resume={"action": "cancel"}), cfg)
    assert "__interrupt__" not in result
    assert result["status"] == "cancelled"


def test_invalid_escalation_action_raises():
    graph, cfg, mock, gh = _new_graph("esc-bad")
    graph.invoke(_initial(), cfg)
    graph.invoke(Command(resume={"action": "escalate", "note": None}), cfg)
    with pytest.raises(ValueError, match="Invalid escalation action"):
        graph.invoke(Command(resume={"action": "give_up"}), cfg)


# --------------------------------------------------------------------------
# Full pipeline: the pr gate (approve = merge + deploy), skip (don't ship),
# legacy resume compat
# --------------------------------------------------------------------------


def test_full_pipeline_happy_path_merge_and_deploy():
    graph, cfg, mock, gh = _full_graph("full")
    result = graph.invoke(_initial(), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate1"

    # approve gate1 -> implement -> verify (pass) -> test (pass) -> review
    # (clean) -> gate2
    result = graph.invoke(_approve(), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate2"
    assert result["verify_status"] == "pass"
    assert result["test_status"] == "pass"
    assert result["review_status"] == "clean"
    assert result["attempts"] == {
        "plan": 1, "implement": 1, "verify": 1, "test": 1, "review": 1,
    }
    # Stage outputs the panels render: implement's summary, the CI command,
    # the test report, and the reviewer's summary prose.
    assert result["implement_summary"] == "Implemented the change and committed."
    # The implement stage's commit link (the pr stage's pr_url analogue):
    # GitHub URL of the HEAD commit it pushed.
    assert result["implement_commit_url"] == (
        f"https://github.com/octo/demo/commit/{mock.head_sha}"
    )
    assert result["verify_command"] == "make test"
    assert "localhost:8080" in result["test_output"]
    assert "small and follows the plan" in result["review_summary"]

    # approve gate2 -> pr (agent drafts the body, the NODE creates the PR)
    # -> gate3 (the pr gate — a PLAIN gate: no release flag, but the deploy
    # stage after it is ALWAYS optional, so the payload offers the skip)
    result = graph.invoke(_approve(), cfg)
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "gate3"
    assert intr["skip"] == "deploy"
    assert "release" not in intr
    assert result["pr_number"] == 1
    assert result["pr_url"] == "https://github.com/octo/demo/pull/1"
    # The PR's description (the agent's drafted body, posted verbatim) is
    # stored for the panel, not just the link.
    assert "## Evidence" in result["pr_description"]

    # approve gate3 -> the merge node merges via the API -> the deploy stage
    # runs its command -> done. ONE button ships: merge AND deploy.
    result = graph.invoke(_approve(), cfg)
    assert "__interrupt__" not in result
    assert result["status"] == "done"
    assert result["merge_outcome"] == "merged"
    assert gh.merged == [1]
    # The deploy command ran on the production server.
    assert any("echo" in shell["command"] for shell in mock.shells.values())
    assert result["deploy_output"] == "ok"
    # The command the panel shows is the one that actually ran.
    assert "echo" in result["deploy_command"]


def test_full_pipeline_skip_deploy_merges_but_does_not_deploy():
    """Skip at the pr gate: the PR MERGES (approve and skip BOTH route through
    the merge node) but the deploy stage never runs — merge, don't ship. The
    merged PR is the record; the issue is done."""
    graph, cfg, mock, gh = _full_graph("full-skip")
    graph.invoke(_initial(), cfg)
    for _ in range(2):  # gate1, gate2 -> pr -> gate3
        result = graph.invoke(_approve(), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate3"

    result = graph.invoke(Command(resume={"action": "skip", "note": None}), cfg)
    assert "__interrupt__" not in result
    assert result["status"] == "done"
    # The decision records WHICH stage was skipped ("approve and skip deploy").
    assert result["gate"] == {"action": "skip", "note": None, "skip": "deploy"}
    # The PR merged — but nothing deployed: no deploy command, no deploy
    # output.
    assert gh.merged == [1]
    assert result["merge_outcome"] == "merged"
    assert result.get("deploy_output") is None
    assert not any("echo" in shell["command"] for shell in mock.shells.values())
    assert result["pr_number"] == 1


def test_skip_deploy_conflict_then_reskip_merges_without_deploy():
    """Skip at the pr gate with a merge conflict: the conflict bounces to the
    pr stage, the gate RE-PAUSES — and skipping AGAIN merges without
    deploying (the fresh decision governs where the merge lands)."""
    graph, cfg, mock, gh = _full_graph("skip-conflict")
    # The merge node's first check (1) is dirty (conflict); the retry (2) is
    # clean (the pr node no longer checks mergeability).
    gh.merge_state_script = lambda n, i: "dirty" if i == 1 else "clean"

    result = graph.invoke(_initial(), cfg)
    for _ in range(2):  # gate1, gate2 -> pr -> gate3
        result = graph.invoke(_approve(), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate3"

    # Skip -> merge finds it dirty -> pr resolves -> BACK TO gate3 (re-decide,
    # NOT auto-merged).
    result = graph.invoke(Command(resume={"action": "skip", "note": None}), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate3"
    assert result["attempts"]["pr"] == 2  # create + 1 resolution
    assert result["merge_outcome"] == "conflict"

    # Skip again: clean now -> merged -> lands PAST the deploy (done).
    result = graph.invoke(Command(resume={"action": "skip", "note": None}), cfg)
    assert "__interrupt__" not in result
    assert result["status"] == "done"
    assert result["merge_outcome"] == "merged"
    assert gh.merged == [1]
    # Nothing deployed: no deploy command ran.
    assert result.get("deploy_output") is None
    assert not any("echo" in shell["command"] for shell in mock.shells.values())


def test_skip_deploy_conflict_then_approve_deploys():
    """The conflict re-pause offers a FRESH decision: skipping first, then
    approving at the re-pause merges AND deploys (the earlier skip intent
    does not carry over)."""
    graph, cfg, mock, gh = _full_graph("skip-conflict-approve")
    # The merge node's first check (1) is dirty (conflict); the retry (2) is
    # clean (the pr node no longer checks mergeability).
    gh.merge_state_script = lambda n, i: "dirty" if i == 1 else "clean"

    result = graph.invoke(_initial(), cfg)
    for _ in range(2):  # gate1, gate2 -> pr -> gate3
        result = graph.invoke(_approve(), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate3"

    # Skip -> dirty -> pr resolves -> BACK TO gate3.
    result = graph.invoke(Command(resume={"action": "skip", "note": None}), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate3"
    assert result["merge_outcome"] == "conflict"

    # Approve at the re-pause: clean -> merged -> deploy -> done.
    result = graph.invoke(_approve(), cfg)
    assert "__interrupt__" not in result
    assert result["status"] == "done"
    assert result["merge_outcome"] == "merged"
    assert gh.merged == [1]
    assert result["deploy_output"] == "ok"


def test_legacy_ship_gate_actions_resume_as_approve():
    """Compat: a stale client resuming a thread that paused under the old
    two-action ship gate sends ``merge`` / ``merge_and_deploy`` — both are
    accepted as approve aliases (the pr gate merges on approve now, so an old
    "merge" click merges AND deploys). The decision is recorded normalized."""
    for action in ("merge", "merge_and_deploy"):
        graph, cfg, mock, gh = _full_graph(f"legacy-{action}")
        graph.invoke(_initial(), cfg)
        for _ in range(2):  # gate1, gate2 -> pr -> gate3
            result = graph.invoke(_approve(), cfg)
        assert result["__interrupt__"][0].value["kind"] == "gate3"

        result = graph.invoke(Command(resume={"action": action, "note": None}), cfg)
        assert "__interrupt__" not in result
        assert result["status"] == "done"
        assert result["merge_outcome"] == "merged"
        assert gh.merged == [1]
        # Recorded as approve (normalized), not the legacy action.
        assert result["gate"] == {"action": "approve", "note": None}
        # The merge fed the gate's next stage: the deploy ran too.
        assert result["deploy_output"] == "ok"


def test_pr_gate_merges_then_continues_to_its_next_stage():
    """The pr gate's merge step continues to the gate's NEXT stage whatever
    it is — no deploy required (the old release-gate topology rule is gone):
    a pr gate as the LAST stage merges then ends the run; a pr gate followed
    by a work stage merges, then runs that stage."""
    # pr gate last: approve -> merge -> done (no deploy stage anywhere).
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "pr-gate-last",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "pr", "kind": "pr"},
                {"id": "g", "kind": "gate"},
            ],
        }
    )
    graph = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    _seed_agent_pr(gh, "pr-gate-last")
    cfg = {"configurable": {"thread_id": "pr-gate-last"}}
    result = graph.invoke(_initial(), cfg)
    assert result["__interrupt__"][0].value["kind"] == "g"
    result = graph.invoke(_approve(), cfg)
    assert result["status"] == "done"
    assert result["merge_outcome"] == "merged"
    assert gh.merged == [1]

    # pr gate -> test: approve -> merge -> the test stage runs.
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "pr-gate-then-test",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "pr", "kind": "pr"},
                {"id": "g", "kind": "gate"},
                {"id": "t", "kind": "test"},
            ],
        }
    )
    graph = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    _seed_agent_pr(gh, "pr-gate-then-test")
    cfg = {"configurable": {"thread_id": "pr-gate-then-test"}}
    result = graph.invoke(_initial(), cfg)
    assert result["__interrupt__"][0].value["kind"] == "g"
    result = graph.invoke(_approve(), cfg)
    assert result["status"] == "done"
    assert result["merge_outcome"] == "merged"
    assert gh.merged == [1]
    assert result["test_status"] == "pass"


def test_pr_without_github_config_escalates():
    graph, cfg, mock, gh = _full_graph("full-no-gh", github=False)
    graph.invoke(_initial(), cfg)  # gate1
    result = graph.invoke(_approve(), cfg)  # implement -> verify -> test -> review -> gate2
    assert result["__interrupt__"][0].value["kind"] == "gate2"
    # Approve gate2 -> the pr stage itself fails without the github config ->
    # escalation.
    result = graph.invoke(_approve(), cfg)
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "pr"
    assert intr["reason"] == "stage_error"
    assert "github" in (intr.get("error") or "")


def test_github_calls_target_the_issue_repo():
    """Every GitHub API call uses the issue's repo (basename of state.repo),
    never a repo pinned in the github config (there is none anymore)."""
    graph, cfg, mock, gh = _full_graph("gh-repo")
    graph.invoke(_initial(), cfg)
    for _ in range(2):  # gate1, gate2
        graph.invoke(_approve(), cfg)
    graph.invoke(_approve(), cfg)  # gate3 -> merge -> deploy -> done
    assert gh.repo_calls, "no GitHub calls recorded"
    assert set(gh.repo_calls) == {"demo"}


# --------------------------------------------------------------------------
# Agent-owned git: the agents hold no credentials (the servers' credential
# helper authenticates); provisioning publishes the branch; the pipeline's
# only git network ops are provisioning + cleanup + the deploy sync.
# --------------------------------------------------------------------------


def test_agents_never_see_the_github_token():
    """No agent session receives the token in its environment, and no prompt
    carries a tokenized URL — the agents authenticate through the servers'
    credential helper, and the pr agent creates the PR through ``gh`` (which
    reads the server's GITHUB_TOKEN env itself)."""
    graph, cfg, mock, gh = _full_graph("no-token")
    graph.invoke(_initial(), cfg)
    for _ in range(2):
        result = graph.invoke(_approve(), cfg)
    pr_session = result["sessions"]["pr"]
    assert mock.sessions[pr_session]["env"] == {}
    prompts = mock.prompts_for(pr_session)
    assert "pipeline_pr_submit" in prompts[0]  # the reporting contract
    assert "gh pr create" in prompts[0]  # the PR lifecycle runs through gh
    joined = " ".join(" ".join(prompts).split())
    assert "x-access-token" not in joined  # no tokenized URLs anywhere


def test_provisioning_publishes_the_branch_and_agents_push_their_own_work():
    """The pipeline's ONE git push is the provisioning publish (the fresh
    issue branch, so a test-before-implement topology finds it on origin);
    the work nodes never fetch/sync anymore — the implement prompt tells the
    AGENT to push its own commits."""
    graph, cfg, mock, gh = _full_graph("push-sync")
    branch = _branch("push-sync")
    graph.invoke(_initial(), cfg)  # plan (provisioning: branch + publish)
    commands = [s["command"] for s in mock.shells.values()]
    assert any(
        c.startswith("git push")
        and f"{branch}:refs/heads/{branch}" in c
        for c in commands
    )
    # No fetch: provisioning is local-only, and the agents own the fetching.
    assert not any(c.startswith("git fetch") for c in commands)
    result = graph.invoke(_approve(), cfg)  # implement -> ... -> gate2
    assert result["__interrupt__"][0].value["kind"] == "gate2"
    implement_session = result["sessions"]["implement"]
    prompt = mock.prompts_for(implement_session)[0]
    normalized_prompt = " ".join(prompt.split())
    # The agent pushes its own work, scoped to the issue branch only.
    assert "push to the issue branch ONLY" in normalized_prompt
    assert "Never push the target branch" in normalized_prompt
    assert "Do NOT push" not in prompt


def test_detached_worktree_is_repaired():
    """OpenCode's worktree API can land a worktree on a detached HEAD — the
    postcondition check repairs it (checkout back onto the branch) instead of
    letting the agent commit into the detachment."""
    graph, cfg, mock, gh = _new_graph("detached-repair")
    detached = {"value": True}

    def handler(cmd, cwd):
        c = (cmd or "").strip()
        if c == "git branch --show-current" and detached["value"]:
            return (0, "")
        if c.startswith("git checkout") and detached["value"]:
            detached["value"] = False  # the checkout "succeeds"
            return (0, "")
        return mock.default_shell(c, cwd)

    mock.shell_handler = handler
    result = graph.invoke(_initial(), cfg)
    # Repaired before the agent ran: the stage proceeds to the gate.
    assert result["__interrupt__"][0].value["kind"] == "gate1"
    assert not detached["value"]


def test_unrepairable_worktree_escalates_loudly():
    """When the checkout repair fails (the branch is held by another
    worktree), the stage escalates with the worktree list in the error."""
    graph, cfg, mock, gh = _new_graph("detached-stuck")

    def handler(cmd, cwd):
        c = (cmd or "").strip()
        if c == "git branch --show-current":
            return (0, "")
        if c.startswith("git checkout"):
            return (1, "fatal: branch is already checked out at '/wt/0'")
        return mock.default_shell(c, cwd)

    mock.shell_handler = handler
    result = graph.invoke(_initial(), cfg)
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "plan"
    assert "not checked out on branch" in (intr.get("error") or "")


# --------------------------------------------------------------------------
# Base/target branch selection (new-issue page): base = where the issue
# branch is cut from; target = PR merge target + review diff base.
# --------------------------------------------------------------------------


def test_explicit_base_branch_cuts_the_issue_branch():
    services, mock, gh = mock_services()
    mock.base_branches.add("develop")
    graph = build_graph(
        checkpointer=MemorySaver(), config=_minimal_config(), services=services
    )
    cfg = {"configurable": {"thread_id": "base-explicit"}}
    result = graph.invoke({**_initial(), "base_branch": "develop"}, cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate1"
    commands = [s["command"] for s in mock.shells.values()]
    assert any(f"git branch {_branch('base-explicit')} origin/develop" in c for c in commands)


def test_ref_priority_base_beats_target_for_the_cut():
    """The cut-ref priority: base_branch + target_branch both selected -> the
    branch is cut from the BASE (where the issue branch is cut from), not the
    target (what the PR merges into)."""
    services, mock, gh = mock_services()
    mock.base_branches.update({"develop", "release/1.x"})
    mock.remote_branches.update({"develop", "release/1.x"})
    graph = build_graph(
        checkpointer=MemorySaver(), config=_minimal_config(), services=services
    )
    cfg = {"configurable": {"thread_id": "ref-prio"}}
    result = graph.invoke(
        {**_initial(), "base_branch": "develop", "target_branch": "release/1.x"}, cfg
    )
    assert result["__interrupt__"][0].value["kind"] == "gate1"
    commands = [s["command"] for s in mock.shells.values()]
    assert any(f"git branch {_branch('ref-prio')} origin/develop" in c for c in commands)
    assert not any("origin/release/1.x" in c and c.startswith("git branch ") for c in commands)


def test_target_only_selection_cuts_from_the_normalized_base():
    """Only target_branch selected -> base_branch is EMPTY -> normalization
    auto-picks the detected default (main/master) at provisioning: the branch
    is cut from origin/main, and the normalized selection persists (the
    fields are ALWAYS non-empty downstream — no consumer falls back)."""
    services, mock, gh = mock_services()
    mock.base_branches.add("release/1.x")
    mock.remote_branches.add("release/1.x")
    graph = build_graph(
        checkpointer=MemorySaver(), config=_minimal_config(), services=services
    )
    cfg = {"configurable": {"thread_id": "ref-target-only"}}
    result = graph.invoke({**_initial(), "target_branch": "release/1.x"}, cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate1"
    # The normalization persisted both selections.
    assert result["base_branch"] == "main"
    assert result["target_branch"] == "release/1.x"
    commands = [s["command"] for s in mock.shells.values()]
    assert any(f"git branch {_branch('ref-target-only')} origin/main" in c for c in commands)
    assert not any("origin/release/1.x" in c and c.startswith("git branch ") for c in commands)


def test_missing_explicit_base_escalates():
    """An explicit base that doesn't exist on origin fails loudly — no
    silent fallback to the detected base."""
    services, mock, gh = mock_services()
    graph = build_graph(
        checkpointer=MemorySaver(), config=_minimal_config(), services=services
    )
    cfg = {"configurable": {"thread_id": "base-missing"}}
    result = graph.invoke({**_initial(), "base_branch": "nope"}, cfg)
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert "base branch 'nope' not found on origin" in (intr.get("error") or "")


def test_empty_selections_are_normalized_at_provisioning():
    """Empty base/target selections are auto-picked ONCE at provisioning (the
    detected default, main/master) and persisted — the fields are ALWAYS
    non-empty downstream, and the prompts name the concrete refs (no
    main/master guessing left in any template)."""
    services, mock, gh = mock_services()
    graph = build_graph(
        checkpointer=MemorySaver(), config=_minimal_config(), services=services
    )
    cfg = {"configurable": {"thread_id": "normalize"}}
    result = graph.invoke(_initial(), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate1"
    assert result["base_branch"] == "main"
    assert result["target_branch"] == "main"
    commands = [s["command"] for s in mock.shells.values()]
    assert any(f"git branch {_branch('normalize')} origin/main" in c for c in commands)
    plan_prompt = mock.prompts_for(result["sessions"]["plan"])[0]
    assert "cut from origin/main and merging into origin/main" in plan_prompt
    assert "merging into origin/main" in plan_prompt
    assert "git rebase origin/main" in plan_prompt
    assert "main/master" not in plan_prompt


def test_prompts_carry_the_issue_branch_refs():
    """PLAN + IMPLEMENT prompts name the issue's base/target refs concretely
    (from the selections); the shared SYNC_BLOCK names the base ref (the
    rebase source)."""
    services, mock, gh = mock_services()
    mock.base_branches.update({"develop", "release/1.x"})
    mock.remote_branches.update({"develop", "release/1.x"})
    config = PipelineConfig.model_validate(
        {
            "name": "branch-refs",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "implement", "kind": "implement"},
            ],
        }
    )
    graph = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "branch-refs"}}
    result = graph.invoke(
        {**_initial(), "base_branch": "develop", "target_branch": "release/1.x"}, cfg
    )
    plan_prompt = mock.prompts_for(result["sessions"]["plan"])[0]
    assert "cut from origin/develop and merging into origin/release/1.x" in plan_prompt
    assert "git rebase origin/develop" in plan_prompt
    impl_prompt = mock.prompts_for(result["sessions"]["implement"])[0]
    assert "cut from origin/develop and merging into origin/release/1.x" in impl_prompt
    assert "Never push the target branch (origin/release/1.x)" in impl_prompt
    assert "rebase the issue branch onto origin/develop" in impl_prompt


def test_issue_target_branch_drives_review_and_pr():
    """The issue's target: review diffs against origin/<target> (exactly the
    PR diff) and the pr AGENT is briefed to merge/PR against it (the agent
    creates the PR through gh — the base flows through the prompt)."""
    services, mock, gh = mock_services()
    mock.base_branches.add("release/1.x")
    _seed_agent_pr(gh, "target")
    graph = build_graph(checkpointer=MemorySaver(), services=services)
    cfg = {"configurable": {"thread_id": "target"}}
    result = graph.invoke({**_initial(), "target_branch": "release/1.x"}, cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate1"
    for _ in range(2):  # gate1, gate2 -> pr -> gate3 (the pr gate)
        result = graph.invoke(_approve(), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate3"
    review_prompts = mock.prompts_for(result["sessions"]["review:0"])
    assert "git diff origin/release/1.x...HEAD" in review_prompts[0]
    pr_prompt = mock.prompts_for(result["sessions"]["pr"])[0]
    assert "git merge origin/release/1.x" in pr_prompt
    assert result["pr_number"] == 1


def _branch_selection_config():
    """plan..g2 -> pr (stale work.base=cfg-base) -> g3: the branch-selection
    playground — the pr stage's ``work.base`` is REMOVED (the issue's
    ``target_branch`` is authoritative); a stored config still carrying it
    loads with the value inert (pydantic ignores the unknown work field)."""
    return PipelineConfig.model_validate(
        {
            "name": "branch-sel",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "g1", "kind": "gate"},
                {"id": "implement", "kind": "implement"},
                {"id": "verify", "kind": "verify"},
                {"id": "review", "kind": "review"},
                {"id": "g2", "kind": "gate"},
                {"id": "pr", "kind": "pr", "work": {"base": "cfg-base"}},
                {"id": "g3", "kind": "gate"},
            ],
        }
    )


def test_issue_target_beats_stale_work_base():
    services, mock, gh = mock_services()
    mock.base_branches.update({"release/1.x", "cfg-base"})
    _seed_agent_pr(gh, "prio")
    graph = build_graph(
        checkpointer=MemorySaver(), config=_branch_selection_config(), services=services
    )
    cfg = {"configurable": {"thread_id": "prio"}}
    graph.invoke({**_initial(), "target_branch": "release/1.x"}, cfg)
    graph.invoke(_approve(), cfg)  # -> g2
    result = graph.invoke(_approve(), cfg)  # -> pr -> g3
    assert result["__interrupt__"][0].value["kind"] == "g3"
    pr_prompt = mock.prompts_for(result["sessions"]["pr"])[0]
    assert "git merge origin/release/1.x" in pr_prompt
    assert "cfg-base" not in pr_prompt


def test_pr_targets_the_normalized_default_without_selection():
    """No issue selections -> normalization auto-picks the detected default
    (main/master): the PR targets origin/main — the stale ``work.base`` in
    the config is inert (the field is removed; pydantic ignores it)."""
    services, mock, gh = mock_services()
    mock.base_branches.add("cfg-base")
    _seed_agent_pr(gh, "prio-fallback")
    graph = build_graph(
        checkpointer=MemorySaver(), config=_branch_selection_config(), services=services
    )
    cfg = {"configurable": {"thread_id": "prio-fallback"}}
    graph.invoke(_initial(), cfg)
    graph.invoke(_approve(), cfg)  # -> g2
    result = graph.invoke(_approve(), cfg)  # -> pr -> g3
    assert result["__interrupt__"][0].value["kind"] == "g3"
    pr_prompt = mock.prompts_for(result["sessions"]["pr"])[0]
    assert "git merge origin/main" in pr_prompt
    assert "cfg-base" not in pr_prompt


def test_restart_carries_repo_and_branch_selections():
    """The edit-issue restart payload carries repo (the pre-existing drop
    bug) plus the base/target selections."""
    graph, cfg, mock, gh = _full_graph("restart-carry")
    mock.commit_count = 0  # the implement artifact guard fails -> escalation
    graph.invoke(_initial(), cfg)  # gate1
    result = graph.invoke(_approve(), cfg)  # implement -> escalation
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "implement"
    result = graph.invoke(
        Command(
            resume={
                "action": "restart",
                "repo": "other-repo",
                "base_branch": "develop",
                "target_branch": "release/1.x",
            }
        ),
        cfg,
    )
    assert result["repo"] == "other-repo"
    assert result["base_branch"] == "develop"
    assert result["target_branch"] == "release/1.x"


# --------------------------------------------------------------------------
# Automatic loops: CI red, review findings, merge conflicts
# --------------------------------------------------------------------------


def test_verify_failure_bounces_to_implement_then_caps():
    """CI red bounces through the default cap: failure round 3 still bounces;
    failure round 4 escalates. Dashboard Retry (wire action ``continue``)
    preserves the attempt counts, so the retry is attempt 5 and re-escalates
    immediately rather than receiving a fresh budget."""
    graph, cfg, mock, gh = _full_graph("verify-loop")
    mock.shell_handler = (
        lambda cmd, cwd: (1, "FAIL: tests failed") if "make test" in cmd else None
    )

    result = graph.invoke(_initial(), cfg)
    result = graph.invoke(_approve(), cfg)  # 4 implement/verify rounds -> cap

    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "implement"
    assert intr["reason"] == "verify_failed"
    assert result["verify_status"] == "fail_capped"
    # Round 3 bounced; round 4 (beyond cap 3) escalated.
    assert result["attempts"]["implement"] == 4
    assert result["attempts"]["verify"] == 4

    # The implement session was resumed every round, with the CI error fed in.
    implement_session = result["sessions"]["implement"]
    prompts = mock.prompts_for(implement_session)
    assert len(prompts) == 4
    assert "CI failed" in prompts[1]

    # Retry preserves the counts: implement runs attempt 5, verify fails, and
    # the preserved count (> 3) escalates immediately.
    result = graph.invoke(Command(resume={"action": "continue"}), cfg)
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["reason"] == "verify_failed"
    assert result["attempts"]["implement"] == 5
    assert result["attempts"]["verify"] == 5


def test_review_findings_bounce_to_implement_then_clean():
    graph, cfg, mock, gh = _full_graph("review-loop")
    rounds = {"n": 0}

    def respond(text, sid):
        if "READ-ONLY code reviewer" in _stage_of(mock, sid):
            rounds["n"] += 1
            if rounds["n"] == 1:
                return (
                    "VERDICT: findings\n\n"
                    "The change is close, but the limiter has an off-by-one error.\n\n"
                    "# Feedback\n"
                    "- off-by-one in the limiter — the window check uses > instead "
                    "of >=, so the last request of each window slips through"
                )
            return (
                "VERDICT: clean\n\n"
                "The off-by-one is fixed; the rest of the diff is unchanged."
            )
        return mock.default_respond(text, sid)

    mock.respond = respond
    result = graph.invoke(_initial(), cfg)
    result = graph.invoke(_approve(), cfg)  # implement -> verify -> review(findings)
    # -> implement -> verify -> review(clean) -> gate2
    assert result["__interrupt__"][0].value["kind"] == "gate2"
    assert result["attempts"]["implement"] == 2
    assert result["review_status"] == "clean"
    assert result["review_findings"] == []
    # The panel summary is the reviewer's prose (the latest round's).
    assert "off-by-one is fixed" in result["review_summary"]

    # The findings reached the implement session as feedback.
    implement_session = result["sessions"]["implement"]
    prompts = mock.prompts_for(implement_session)
    assert len(prompts) == 2
    assert "off-by-one" in prompts[1]

    # The reviewer's second round is a CONTINUE continuation: no template
    # re-injection, but the re-diff reason carries the resolved base.
    review_prompts = mock.prompts_for(result["sessions"]["review:0"])
    assert len(review_prompts) == 2
    assert "READ-ONLY code reviewer" not in review_prompts[1]
    assert "git diff origin/main...HEAD" in review_prompts[1]


def test_review_findings_cap_is_beyond_max_rounds():
    """Always-dirty review pins the fourth cap comparison: findings on review
    attempt 3 still bounce; attempt 4 (beyond cap 3) escalates. Retry keeps
    the counts, so attempt 5 re-escalates immediately."""
    graph, cfg, mock, gh = _full_graph("review-cap")
    review_failure = (
        "VERDICT: findings\n\n"
        "The limiter still has an off-by-one error.\n\n"
        "# Feedback\n"
        "- the window check still uses > instead of >= for the last request"
    )
    mock.respond = lambda text, sid: (
        review_failure
        if "READ-ONLY code reviewer" in _stage_of(mock, sid)
        else mock.default_respond(text, sid)
    )

    result = graph.invoke(_initial(), cfg)
    result = graph.invoke(_approve(), cfg)
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "implement"
    assert intr["reason"] == "review_findings"
    assert result["review_status"] == "findings_capped"
    assert result["attempts"]["implement"] == 4
    assert result["attempts"]["review"] == 4

    result = graph.invoke(Command(resume={"action": "continue"}), cfg)
    assert result["__interrupt__"][0].value["kind"] == "escalation"
    assert result["attempts"]["implement"] == 5
    assert result["attempts"]["review"] == 5


# --------------------------------------------------------------------------
# Review subjects: derived from the topology (a plan review when no
# implement precedes; the implement diff review otherwise — with the test
# report riding in as evidence when a test stage precedes)
# --------------------------------------------------------------------------


def test_plan_review_reviews_the_plan_output():
    """A review placed after plan (no implement precedes it) reviews the
    PLAN: the plan stage's output IS the review subject — injected into the
    prompt (tagged), no diff instructions, the verdict contract unchanged.
    Clean -> the gate."""
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "review-plan",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "review", "kind": "review"},
                {"id": "gate1", "kind": "gate"},
            ],
        }
    )
    graph = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "review-plan-1"}}
    result = graph.invoke(_initial(), cfg)

    # The plan ran; the reviewer's FIRST prompt carries the plan text inside
    # <plan> tags + the reporting contract — and no git-diff instruction.
    assert result["__interrupt__"][0].value["kind"] == "gate1"
    assert result["review_status"] == "clean"
    plan_text = result["plan"]
    assert plan_text  # the mock's default plan answer
    review_prompt = mock.prompts_for(result["sessions"]["review:0"])[0]
    assert plan_text in review_prompt
    assert "<plan>" in review_prompt and "</plan>" in review_prompt
    assert "pipeline_review_submit" in review_prompt  # the reporting contract
    assert '"clean"' in review_prompt and '"findings"' in review_prompt
    assert "# Feedback" not in review_prompt  # the text-section contract is gone
    assert "git diff" not in review_prompt  # nothing to diff
    # The branch context reaches the reviewer (normalized selections).
    assert "cut from the base branch (origin/main)" in review_prompt
    assert "merge into the target branch (origin/main)" in review_prompt
    # The timeline records what was reviewed.
    review_events = [e for e in result["timeline"] if e["node"] == "review"]
    assert review_events[-1]["delta"]["target"] == "plan"


def test_plan_review_findings_bounce_to_plan_with_the_updated_plan():
    """Findings on a plan review bounce to PLAN (the subject's producer),
    the plan re-runs, and the reviewer's retry is a CONTINUE continuation
    carrying the UPDATED plan (a resumed session would otherwise re-review
    a stale artifact)."""
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "review-plan-bounce",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "review", "kind": "review"},
                {"id": "gate1", "kind": "gate"},
            ],
        }
    )
    graph = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "review-plan-bounce-1"}}

    def respond(text, sid):
        first = _stage_of(mock, sid)
        if "PLANNING stage" in first:
            round_n = len(mock.prompts_for(sid))
            if round_n == 1:
                return "PLAN-V1: add the limiter"
            return "PLAN-V2: add the limiter with a 429 window"
        if "READ-ONLY" in first:
            round_n = len(mock.prompts_for(sid))
            if round_n == 1:
                return (
                    "VERDICT: findings\n\n"
                    "The plan misses the rate-limit window.\n\n"
                    "# Feedback\n"
                    "- no 429 window specified — the plan never says how long "
                    "the limiter window is, so the implement stage would guess"
                )
            return "VERDICT: clean\n\nThe plan now specifies the 429 window."
        return mock.default_respond(text, sid)

    mock.respond = respond
    result = graph.invoke(_initial(), cfg)

    # Findings bounced to plan (attempt 2); the re-review is clean -> gate1.
    assert result["__interrupt__"][0].value["kind"] == "gate1"
    assert result["review_status"] == "clean"
    assert result["attempts"] == {"plan": 2, "review": 2}

    # The findings reached the plan session as feedback (CONTINUE retry).
    plan_prompts = mock.prompts_for(result["sessions"]["plan"])
    assert len(plan_prompts) == 2
    assert "no 429 window specified" in plan_prompts[1]

    # The reviewer's second prompt: a CONTINUE continuation (no template
    # re-injection) carrying the UPDATED plan content — not the stale one.
    review_prompts = mock.prompts_for(result["sessions"]["review:0"])
    assert len(review_prompts) == 2
    assert "READ-ONLY" not in review_prompts[1]
    assert "PLAN-V2" in review_prompts[1]
    assert "PLAN-V1" not in review_prompts[1]
    assert "git diff" not in review_prompts[1]


def test_plan_review_missing_plan_is_injected_as_a_placeholder():
    """A plan stage that produced no content (whitespace-only — the client
    rejects a fully empty reply, so nothing lands in state): the review
    prompt carries the placeholder (the template turns an empty plan into
    a finding)."""
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "review-plan-empty",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "review", "kind": "review"},
                {"id": "gate1", "kind": "gate"},
            ],
        }
    )
    graph = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "review-plan-empty-1"}}
    mock.respond = lambda text, sid: (
        "   "  # whitespace-only: no plan content reaches the review stage
        if "PLANNING stage" in _stage_of(mock, sid)
        else mock.default_respond(text, sid)
    )
    result = graph.invoke(_initial(), cfg)
    assert not (result["plan"] or "").strip()
    review_prompt = mock.prompts_for(result["sessions"]["review:0"])[0]
    assert "(no plan produced — the plan stage returned nothing)" in review_prompt


def test_review_after_test_injects_the_test_report_as_evidence():
    """An implement review placed AFTER a test stage (the base flow:
    implement -> test -> review) still reviews the DIFF — the reviewer is
    told to run git diff itself — but the test report is injected into the
    prompt (tagged <test_report>) as evidence: the reviewers judge test
    quality and blind spots against it."""
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "review-test-evidence",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "gate1", "kind": "gate"},
                {"id": "implement", "kind": "implement"},
                {"id": "test", "kind": "test"},
                {"id": "review", "kind": "review"},
                {"id": "gate2", "kind": "gate"},
            ],
        }
    )
    graph = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "review-test-evidence-1"}}

    test_report = (
        "VERDICT: pass\n\n"
        "## Checked\n"
        "- Booted the system; the health endpoint responds.\n"
        "- The limiter holds under load — 429s past the limit.\n"
    )
    mock.respond = lambda text, sid: (
        test_report
        if "TESTING stage" in _stage_of(mock, sid)
        else mock.default_respond(text, sid)
    )
    result = graph.invoke(_initial(), cfg)  # plan -> gate1
    result = graph.invoke(_approve(), cfg)  # gate1 -> implement -> test -> review -> gate2

    assert result["test_status"] == "pass"
    assert result["__interrupt__"][0].value["kind"] == "gate2"
    assert result["review_status"] == "clean"
    review_prompt = mock.prompts_for(result["sessions"]["review:0"])[0]
    assert "429s past the limit" in review_prompt  # the test report's content
    assert "<test_report>" in review_prompt and "</test_report>" in review_prompt
    assert "git diff" in review_prompt  # the SUBJECT is still the diff
    assert "pipeline_review_submit" in review_prompt  # the reporting contract
    review_events = [e for e in result["timeline"] if e["node"] == "review"]
    assert review_events[-1]["delta"]["target"] == "diff"


def test_diff_review_without_a_test_stage_gets_no_evidence():
    """No test stage before the review: the reviewer is told to run
    git diff itself and NO <test_report> is injected (nothing to show)."""
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "review-no-evidence",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "gate1", "kind": "gate"},
                {"id": "implement", "kind": "implement"},
                {"id": "review", "kind": "review"},
                {"id": "gate2", "kind": "gate"},
            ],
        }
    )
    graph = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "review-no-evidence-1"}}
    graph.invoke(_initial(), cfg)  # plan -> gate1
    result = graph.invoke(_approve(), cfg)  # gate1 -> implement -> review -> gate2

    assert result["__interrupt__"][0].value["kind"] == "gate2"
    review_prompt = mock.prompts_for(result["sessions"]["review:0"])[0]
    assert "git diff" in review_prompt
    assert "<test_report>" not in review_prompt
    review_events = [e for e in result["timeline"] if e["node"] == "review"]
    assert review_events[-1]["delta"]["target"] == "diff"


def test_review_prompt_templates():
    """Both review templates render with the SAME reporting contract (ONE
    shared constant composed into both — the review node is kind-agnostic);
    the diff template carries the git-diff instructions, the plan template
    carries none (there is no diff)."""
    from plan_approve_build.nodes import prompts

    diff_text = prompts.render(
        None,
        prompts.REVIEW,
        issue="I",
        plan="P",
        branch="issue/x",
        base="main",
        test_evidence_section="",
        feedback_section="",
    )
    assert "git diff main...HEAD" in diff_text
    assert "issue/x" in diff_text
    assert "READ-ONLY" in diff_text  # the reviewer role line

    plan_text = prompts.render(
        None,
        prompts.PLAN_REVIEW,
        issue="I",
        plan="P",
        base_ref="origin/develop",
        target_ref="origin/release/1.x",
        feedback_section="",
    )
    assert "git diff" not in plan_text
    assert "<plan>" in plan_text and "\nP\n</plan>" in plan_text
    assert "READ-ONLY" in plan_text
    # The branch context: the reviewer knows where the change lands.
    assert "cut from the base branch (origin/develop)" in plan_text
    assert "merge into the target branch (origin/release/1.x)" in plan_text

    # The contract is ONE constant composed into both templates.
    assert diff_text.endswith(prompts._REVIEW_CONTRACT)
    assert plan_text.endswith(prompts._REVIEW_CONTRACT)
    assert "pipeline_review_submit" in diff_text and "pipeline_review_submit" in plan_text
    assert "VERDICT:" not in diff_text and "VERDICT:" not in plan_text
    assert "<findings>" not in diff_text and "<findings>" not in plan_text


TEST_FAIL_RESPONSE = (
    "VERDICT: fail\n\n"
    "## Checked\n"
    "Boot ok — the health endpoint responds.\n\n"
    "## Conclusion\n"
    "The changed endpoint is broken.\n\n"
    "# Feedback\n"
    "- POST /api/build returned 500 (exit 1) — expected 200"
)


def test_test_failure_bounces_to_implement_then_caps():
    """A failed test bounces to implement with the failed checks (error codes
    included) as feedback; the fourth failure (beyond cap 3) escalates
    (test_failed) — the same loop shape as CI red / review findings. In the
    base flow NO gate sits between implement and test (test runs BEFORE
    review), so the whole fail-bounce-fix chain runs inside ONE approve."""
    graph, cfg, mock, gh = _full_graph("test-loop")
    mock.respond = lambda text, sid: (
        TEST_FAIL_RESPONSE
        if "TESTING stage" in _stage_of(mock, sid)
        else mock.default_respond(text, sid)
    )

    result = graph.invoke(_initial(), cfg)  # plan -> gate1
    # ONE approve: implement -> verify -> test(fail -> bounce) through round
    # 3; round 4 fails beyond the cap -> escalation.
    result = graph.invoke(_approve(), cfg)

    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "implement"
    assert intr["reason"] == "test_failed"
    assert result["test_status"] == "fail_capped"
    # Four implement/test attempts; the fourth failure is beyond cap 3.
    assert result["attempts"]["implement"] == 4
    assert result["attempts"]["test"] == 4

    # The failed check (WITH its error code) reached the implement session.
    prompts = mock.prompts_for(result["sessions"]["implement"])
    assert len(prompts) == 4
    assert "POST /api/build returned 500" in prompts[1]
    assert "POST /api/build returned 500" in prompts[2]
    assert "POST /api/build returned 500" in prompts[3]

    # The test retries are CONTINUE continuations: no template re-injection,
    # and the previous round's failed checks ride along.
    test_prompts = mock.prompts_for(result["sessions"]["test"])
    assert len(test_prompts) == 4
    assert test_prompts[1].startswith("You are being re-run")
    assert "TESTING stage" not in test_prompts[1]
    assert "POST /api/build returned 500" in test_prompts[1]

    # Retry preserves the counts: attempt 5 fails and re-escalates immediately.
    result = graph.invoke(Command(resume={"action": "continue"}), cfg)
    assert result["__interrupt__"][0].value["kind"] == "escalation"
    assert result["attempts"]["implement"] == 5
    assert result["attempts"]["test"] == 5


def test_test_failure_bounces_once_then_passes():
    """Fail -> bounce -> implement fixes -> the re-test passes -> review ->
    gate2: the failure rides the feedback into the implement session, the
    retry test prompt carries the previous failed check, and by the gate the
    report is passing (the whole chain runs inside ONE approve — no gate sits
    between implement and test)."""
    graph, cfg, mock, gh = _full_graph("test-once")
    rounds = {"n": 0}

    def respond(text, sid):
        if "TESTING stage" in _stage_of(mock, sid):
            rounds["n"] += 1
            if rounds["n"] == 1:
                return TEST_FAIL_RESPONSE
        return mock.default_respond(text, sid)

    mock.respond = respond
    result = graph.invoke(_initial(), cfg)  # plan -> gate1
    # implement -> verify -> test(fail) -> bounce -> implement -> verify ->
    # test(pass) -> review -> gate2 — all inside ONE approve.
    result = graph.invoke(_approve(), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate2"
    assert result["attempts"]["implement"] == 2
    assert result["attempts"]["test"] == 2
    # The failure cleared once the re-test passed.
    assert result["test_status"] == "pass"
    assert result["test_findings"] == []
    assert result["feedback"] is None
    # The implement retry carried the failed check as feedback.
    implement_prompts = mock.prompts_for(result["sessions"]["implement"])
    assert len(implement_prompts) == 2
    assert "POST /api/build returned 500" in implement_prompts[1]
    # The test retry was a CONTINUE continuation carrying the previous failed check.
    test_prompts = mock.prompts_for(result["sessions"]["test"])
    assert len(test_prompts) == 2
    assert "TESTING stage" not in test_prompts[1]
    assert "POST /api/build returned 500" in test_prompts[1]


def test_test_prompt_carries_the_ci_evidence_from_state():
    """The test prompt shows the verify stage's ACTUAL result — the command
    and exit code straight from state, never a hardcoded line — as
    display-only evidence, plus the diff base and the reporting contract."""
    graph, cfg, mock, gh = _full_graph("ci-evidence")
    graph.invoke(_initial(), cfg)  # plan -> gate1
    result = graph.invoke(
        _approve(), cfg
    )  # implement -> verify(make test, exit 0) -> test -> review -> gate2
    assert result["__interrupt__"][0].value["kind"] == "gate2"
    assert result["verify_exit"] == 0  # the verify node recorded its real exit
    prompt = mock.prompts_for(result["sessions"]["test"])[0]
    assert "<ci_evidence>" in prompt
    assert "make test — exit 0" in prompt
    assert "already run by the verify stage" in prompt
    assert "pipeline_test_submit" in prompt  # the reporting contract
    assert "git diff origin/main...HEAD" in prompt  # the resolved diff base
    assert "INTEGRATION and REGRESSION" in prompt  # the scope framing


def test_test_prompt_without_ci_output_omits_the_evidence():
    """No verify stage in the pipeline (a custom config) -> no
    <ci_evidence> block: nothing is claimed about CI that never ran."""
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {"name": "c", "stages": [{"id": "t", "kind": "test"}]}
    )
    g = build_graph(config=config, services=services)
    branch = "issue/add-rate-limiting"
    mock.remote_branches.add(branch)  # the dev stage would have pushed it
    result = g.invoke(
        {**_initial(), "branch": branch}, {"configurable": {"thread_id": "t-no-ci"}}
    )
    assert result["status"] == "done"
    prompt = mock.prompts_for(result["sessions"]["t"])[0]
    assert "<ci_evidence>" not in prompt


def test_test_node_sends_feedback_and_findings_on_fresh_and_resumed_prompts():
    """A fresh (and therefore model-recreated) test session gets the full
    template with both dynamic sections; a resumed session gets them in its
    continuation."""
    from plan_approve_build.nodes.test import make_test_node
    from plan_approve_build.pipeline_schema import WorkSettings

    services, mock, gh = mock_services()
    branch = _branch("test-dynamic")
    mock.remote_branches.add(branch)
    node = make_test_node(
        "t", services, WorkSettings(), next_is_gate=False, bounce_target="t"
    )
    cfg = {"configurable": {"thread_id": "test-dynamic"}}
    state = {
        **_initial(),
        "branch": branch,
        "feedback": "FRESH_FEEDBACK",
        "test_findings": ["FRESH_FAILURE"],
    }

    fresh = node.invoke(state, cfg)
    fresh_prompt = mock.prompts_for(fresh["sessions"]["t"])[0]
    assert "TESTING stage" in fresh_prompt
    assert "FRESH_FEEDBACK" in fresh_prompt
    assert "FRESH_FAILURE" in fresh_prompt

    resumed_state = {
        **state,
        **fresh,
        "feedback": "RESUMED_FEEDBACK",
        "test_findings": state["test_findings"],
    }
    resumed = node.invoke(resumed_state, cfg)
    resumed_prompt = mock.prompts_for(resumed["sessions"]["t"])[1]
    assert "TESTING stage" not in resumed_prompt
    assert "RESUMED_FEEDBACK" in resumed_prompt
    assert "FRESH_FAILURE" in resumed_prompt


def test_ci_evidence_prefers_the_store_full_output():
    """The verify state field is a SHORT preview now (2K tail) — the test
    prompt's <ci_evidence> PREFERS the store's FULL CI output (the verify
    node's side item, capped for the prompt) when it exists, and falls back
    to the state tail when the side item is missing (no store configured)."""
    # ~10k chars of numbered lines: above the 2K state cap (the store side
    # item is uncapped, so it holds all of it). Line 0 sits OUTSIDE the 2K
    # tail window (the LAST ~2K chars), so its presence in the prompt proves
    # the FULL output was used.
    long_output = "".join(f"ci line {i}\n" for i in range(1_000))
    assert len(long_output) > 2_000

    def handler(cmd, cwd):
        c = (cmd or "").strip()
        if c == "make test":
            return (0, long_output)
        return mock.default_shell(c, cwd)

    # Store present: the evidence carries the FULL output (line 0 included).
    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.outputs_ns = ("users", "anonymous", "pipeline", "outputs")
    mock.shell_handler = handler
    graph = build_graph(checkpointer=MemorySaver(), services=services)
    cfg = {"configurable": {"thread_id": "ci-evidence-full"}}
    graph.invoke(_initial(), cfg)  # plan -> gate1
    result = graph.invoke(_approve(), cfg)  # implement -> verify -> test -> ...
    assert result["verify_exit"] == 0
    # The state keeps the SHORT preview ...
    assert result["verify_output"].startswith("…")
    assert len(result["verify_output"]) <= 2_001
    # ... and the side item the FULL text ...
    item = store.items.get(
        (("users", "anonymous", "pipeline", "outputs", "ci-evidence-full"), "verify")
    )
    assert item is not None and item["output"] == long_output
    # ... which is what the prompt's evidence carries.
    prompt = mock.prompts_for(result["sessions"]["test"])[0]
    assert "<ci_evidence>" in prompt
    assert "ci line 0\n" in prompt  # only in the FULL output
    assert "ci line 999" in prompt

    # No store (the tests' default): the side item never lands — the evidence
    # falls back to the state tail (its END is there, its start is not).
    services, mock, gh = mock_services()
    mock.shell_handler = handler
    graph = build_graph(checkpointer=MemorySaver(), services=services)
    cfg = {"configurable": {"thread_id": "ci-evidence-fallback"}}
    graph.invoke(_initial(), cfg)
    result = graph.invoke(_approve(), cfg)
    prompt = mock.prompts_for(result["sessions"]["test"])[0]
    assert "<ci_evidence>" in prompt
    assert "ci line 0\n" not in prompt  # the 2K tail never reaches it
    assert "ci line 999" in prompt  # ...but the tail's end is there


def test_merge_conflict_loops_pr_session_then_caps():
    graph, cfg, mock, gh = _full_graph("conflict")
    # Every merge-node check reports dirty — the bounce path (the pr node no
    # longer checks mergeability; the merge node is the only checker).
    gh.merge_state_script = lambda n, i: "dirty"

    result = graph.invoke(_initial(), cfg)
    for _ in range(2):  # gate1, gate2 -> pr -> gate3 (the pr gate)
        result = graph.invoke(_approve(), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate3"

    # Approvals bounce through cap 3: PR attempts 2, 3, and 4 each re-sync and
    # return to the gate. Only the next merge (PR attempt count 4 > cap 3)
    # escalates, so the first escalation shows PR attempt 4.
    for expected in (2, 3, 4):
        result = graph.invoke(_approve(), cfg)
        assert result["__interrupt__"][0].value["kind"] == "gate3"
        assert result["attempts"]["pr"] == expected

    result = graph.invoke(_approve(), cfg)
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "pr"
    assert intr["reason"] == "merge_conflict"
    assert result["merge_outcome"] == "conflict_capped"
    assert result["attempts"]["pr"] == 4

    # The pr session was resumed with the REDO_SYNC prompt (not a fresh PR);
    # the AGENT pushes its resolutions (the pipeline never pushes here).
    pr_session = result["sessions"]["pr"]
    prompts = mock.prompts_for(pr_session)
    assert len(prompts) == 4  # create + 3 resolutions
    assert "redo both phases" in prompts[1]
    assert "redo both phases" in prompts[2]
    assert "redo both phases" in prompts[3]

    # Retry preserves the count: PR attempt 5 re-syncs and returns to the
    # gate. The next dirty merge sees 5 > 3 and re-escalates immediately.
    result = graph.invoke(Command(resume={"action": "continue"}), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate3"
    assert result["attempts"]["pr"] == 5
    prompts = mock.prompts_for(pr_session)
    assert "redo both phases" in prompts[4]

    result = graph.invoke(_approve(), cfg)
    assert result["__interrupt__"][0].value["kind"] == "escalation"
    assert result["merge_outcome"] == "conflict_capped"
    assert result["attempts"]["pr"] == 5


def test_target_ahead_no_longer_bounces():
    """The behind-check is GONE: the target having new commits no longer
    bounces a clean PR — GitHub's mergeability verdict is the only bounce
    trigger (the pr stage's round-1 sync already rebased onto the cut ref
    and merged the target, so linear history is no longer the contract)."""
    graph, cfg, mock, gh = _full_graph("target-ahead")
    mock.remote_branches.add("main")
    mock.behind_count = 2  # irrelevant: nothing counts anymore

    result = graph.invoke(_initial(), cfg)
    for _ in range(2):  # gate1, gate2 -> pr -> gate3
        result = graph.invoke(_approve(), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate3"
    pr_session = result["sessions"]["pr"]
    assert len(mock.prompts_for(pr_session)) == 1  # draft only

    # approve -> merges straight through (no bounce, no pipeline rebase, no
    # second agent run).
    result = graph.invoke(_approve(), cfg)
    assert result["status"] == "done"
    assert result["merge_outcome"] == "merged"
    assert gh.merged == [1]
    assert len(mock.prompts_for(pr_session)) == 1  # the agent NEVER ran again
    assert not any(c.startswith("git rebase") for c in _commands(mock))


def test_pr_resumes_a_mid_rebase_worktree():
    """Crash recovery: the run died during the sync turn and the worktree is
    left MID-REBASE — the node skips the ff-only sync (it would fail against
    that state) and the agent's prompt FINISHES the interrupted operation
    (never a re-brief)."""
    graph, cfg, mock, gh = _full_graph("mid-rebase")
    seen = {"armed": False}

    def handler(cmd, cwd):
        c = (cmd or "").strip()
        if "git-path rebase-merge" in c and not seen["armed"]:
            # The pr node's entry check: the worktree IS mid-rebase — once
            # (the post-turn sanity check must see it finished).
            seen["armed"] = True
            return (0, "yes")
        return mock.default_shell(c, cwd)

    mock.shell_handler = handler
    result = graph.invoke(_initial(), cfg)
    for _ in range(2):  # gate1, gate2 -> pr -> gate3
        result = graph.invoke(_approve(), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate3"
    assert result["pr_number"] == 1
    pr_session = result["sessions"]["pr"]
    prompts = mock.prompts_for(pr_session)
    assert "MID-rebase" in prompts[0]  # the FINISH prompt, not the template
    assert "PULL REQUEST stage" not in prompts[0]


def test_pr_prompt_carries_the_sync_and_publish_contract():
    """The PR template is the sync + publish brief: fetch, rebase onto the
    CUT ref (the base branch), merge the TARGET ref, run the full test suite
    when code changed, PUSH (force-with-lease — the agent owns the push),
    create the PR through gh — and carry the freshly resolved ref names (the
    two branches can differ)."""
    services, mock, gh = mock_services()
    mock.base_branches.update({"develop", "release/1.x"})
    _seed_agent_pr(gh, "pr-prompt")
    graph = build_graph(checkpointer=MemorySaver(), services=services)
    cfg = {"configurable": {"thread_id": "pr-prompt"}}
    graph.invoke(
        {**_initial(), "base_branch": "develop", "target_branch": "release/1.x"}, cfg
    )
    for _ in range(2):  # gate1, gate2 -> pr -> gate3
        result = graph.invoke(_approve(), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate3"
    prompt = mock.prompts_for(result["sessions"]["pr"])[0]
    joined = " ".join(prompt.split())
    assert "git fetch origin" in joined  # the sync block
    assert "git rebase origin/develop" in prompt  # phase 1: the cut ref
    assert "git merge origin/release/1.x" in prompt  # phase 2: the target ref
    assert "FULL test suite" in prompt
    assert "git push --force-with-lease" in joined  # the agent pushes
    assert "gh pr create" in joined  # the PR lifecycle runs through gh
    assert "pipeline_pr_submit" in prompt  # the reporting contract
    assert "<diffstat>" not in prompt  # no stale pre-sync summary
    assert "<title>" in prompt and ISSUE in prompt  # title falls back to the issue's first line
    assert "CI: passed" in prompt
    assert "Review: clean" in prompt
    assert "Testing: passed" in prompt


def test_pr_conflict_and_interrupted_prompts_carry_feedback():
    from plan_approve_build.nodes.pr import make_pr_node
    from plan_approve_build.pipeline_schema import WorkSettings

    services, mock, gh = mock_services()
    branch = _branch("pr-feedback")
    mock.remote_branches.add(branch)
    node = make_pr_node("pr", services, WorkSettings(), next_is_gate=False)
    cfg = {"configurable": {"thread_id": "pr-feedback"}}
    state = {
        **_initial(),
        "branch": branch,
        "conflict": "merge conflicts detected",
        "feedback": "PR_FEEDBACK",
    }

    conflict = node.invoke(state, cfg)
    conflict_prompt = mock.prompts_for(conflict["sessions"]["pr"])[0]
    assert "merge conflicts" in conflict_prompt
    assert "PR_FEEDBACK" in conflict_prompt

    armed = {"value": False}

    def handler(command, cwd):
        cleaned = (command or "").strip()
        if "git-path rebase-merge" in cleaned and not armed["value"]:
            armed["value"] = True
            return (0, "yes")
        return mock.default_shell(command, cwd)

    interrupted_services, interrupted_mock, _ = mock_services()
    interrupted_mock.remote_branches.add(branch)
    interrupted_mock.shell_handler = handler
    interrupted_node = make_pr_node(
        "pr", interrupted_services, WorkSettings(), next_is_gate=False
    )
    interrupted_cfg = {"configurable": {"thread_id": "pr-feedback-interrupted"}}
    interrupted = interrupted_node.invoke(
        {**state, "feedback": "INTERRUPTED_FEEDBACK"}, interrupted_cfg
    )
    interrupted_prompt = interrupted_mock.prompts_for(
        interrupted["sessions"]["pr"]
    )[0]
    assert "MID-rebase" in interrupted_prompt
    assert "INTERRUPTED_FEEDBACK" in interrupted_prompt


def test_merge_conflict_recovery_after_resolution():
    """First merge-node check dirty (conflict -> pr re-syncs -> BACK TO gate3
    for re-approval), then clean: approving at the gate merges the PR and the
    deploy stage ships it — done. The resolution is never auto-merged."""
    graph, cfg, mock, gh = _full_graph("conflict-ok")
    # Check 1 is the merge node's (dirty -> the bounce); check 2 is the merge
    # retry (clean -> merged). The pr node no longer checks mergeability.
    gh.merge_state_script = lambda n, i: "dirty" if i == 1 else "clean"

    result = graph.invoke(_initial(), cfg)
    for _ in range(2):
        result = graph.invoke(_approve(), cfg)
    # approve -> dirty -> pr resolves -> re-paused at gate3 (NOT auto-merged).
    result = graph.invoke(_approve(), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate3"
    assert result["attempts"]["pr"] == 2  # create + 1 resolution
    # Approve again at the gate: now clean -> merged -> deploy -> done.
    result = graph.invoke(_approve(), cfg)
    assert "__interrupt__" not in result
    assert result["status"] == "done"
    assert result["merge_outcome"] == "merged"
    assert gh.merged == [1]
    assert result["conflict"] is None
    assert result["deploy_output"] == "ok"


# --------------------------------------------------------------------------
# Node config knobs: auto model, prompt overrides, max_rounds
# --------------------------------------------------------------------------


def test_stage_model_beats_the_auto_list():
    """An explicit stage model needs NO resolution — it beats a populated
    auto priority list (the session carries it; no probes run)."""
    services, mock, gh = mock_services()
    services.auto_models = ["opencode/hy4-flash-free", "strata/other"]
    config = PipelineConfig.model_validate(
        {
            "name": "c",
            "stages": [
                {"id": "plan", "kind": "plan", "work": {"model": "strata/qwen4"}},
                {"id": "g", "kind": "gate"},
            ],
        }
    )
    g = build_graph(config=config, services=services)
    result = g.invoke(_initial(), {"configurable": {"thread_id": "dm2"}})
    session = mock.sessions[result["sessions"]["plan"]]
    assert session["model"] == {"providerID": "strata", "id": "qwen4"}
    # The explicit model resolved nothing: no in-use probe, no availability
    # probe (the resolver only runs for the "auto" sentinel).
    assert not any("/api/session/active" in r for r in mock.requests)
    assert mock.model_probes == []


def test_no_model_anywhere_sends_no_ref():
    services, mock, gh = mock_services()
    g = build_graph(config=_minimal_config(), services=services)
    result = g.invoke(_initial(), {"configurable": {"thread_id": "dm3"}})
    session = mock.sessions[result["sessions"]["plan"]]
    assert session["model"] is None  # server default


def test_session_recreated_when_resolved_model_changes():
    """OpenCode pins a session's model at creation and ignores model patches,
    so when the resolved model changes the retry recreates the session on the
    new model instead of resuming the stale one. Same model -> resume as
    before. With the "auto" sentinel the resolution is load-driven: a stable
    load resolves the same model (plain resume); a shifted load (a foreign
    session occupies the busy model) moves the choice — and recreates."""
    services, mock, gh = mock_services()
    services.auto_models = ["opencode/model-a", "opencode/model-b"]
    config = PipelineConfig.model_validate(
        {
            "name": "auto-switch",
            "stages": [
                {"id": "plan", "kind": "plan", "work": {"model": "auto"}},
                {"id": "gate1", "kind": "gate"},
            ],
        }
    )
    g = build_graph(
        checkpointer=MemorySaver(), config=config, services=services
    )
    cfg = {"configurable": {"thread_id": "model-switch"}}
    result = g.invoke(_initial(), cfg)
    first = result["sessions"]["plan"]
    # Round 1: both models idle -> the availability probe -> the
    # top-priority model.
    assert mock.sessions[first]["model"] == {"providerID": "opencode", "id": "model-a"}

    # Stable load: reject -> the SAME model resolves -> the session resumes
    # (no churn).
    result = g.invoke(
        Command(resume={"action": "reject", "note": "again", "reject_target": "plan"}),
        cfg,
    )
    assert result["sessions"]["plan"] == first
    resumed = mock.prompts_for(first)[-1]
    assert resumed.startswith("You are being re-run")
    assert "PLANNING stage" not in resumed

    # The load shifts: model-a gets a foreign running session -> the retry's
    # auto resolution lands on model-b (the only idle one) and the stale
    # session is replaced on the new model.
    mock.sessions["ses_busy_a"] = {
        "prompts": [],
        "responses": [],
        "env": {},
        "model": {"providerID": "opencode", "id": "model-a"},
    }
    mock.mark_running("ses_busy_a")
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


def test_prompt_override_replaces_the_template():
    """work.prompt wins over the hardcoded template; its variables still
    interpolate."""
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "c",
            "stages": [
                {
                    "id": "plan",
                    "kind": "plan",
                    "work": {"prompt": "CUSTOM: plan this — {issue}"},
                },
                {"id": "g", "kind": "gate"},
            ],
        }
    )
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    result = g.invoke(_initial(), {"configurable": {"thread_id": "po"}})
    prompts = mock.prompts_for(result["sessions"]["plan"])
    assert prompts[0] == f"CUSTOM: plan this — {ISSUE}"
    assert "PLANNING stage" not in prompts[0]


def test_prompt_override_with_stray_braces_is_used_verbatim():
    """A JSON example with unescaped braces would crash str.format — the
    override degrades to the raw text instead of failing the stage."""
    services, mock, gh = mock_services()
    raw = 'reply with {"ok": true} for {issue}'
    config = PipelineConfig.model_validate(
        {
            "name": "c",
            "stages": [
                {"id": "plan", "kind": "plan", "work": {"prompt": raw}},
                {"id": "g", "kind": "gate"},
            ],
        }
    )
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    result = g.invoke(_initial(), {"configurable": {"thread_id": "po2"}})
    prompts = mock.prompts_for(result["sessions"]["plan"])
    assert prompts[0] == raw  # verbatim, no interpolation, no crash


def test_injected_content_is_tag_encapsulated():
    """Issue text with markdown headings of its own stays inside <issue> —
    it can't be confused with the prompt's own sections."""
    services, mock, gh = mock_services()
    issue = "# Section\n\nSome body text\n\n## Subsection\nmore text"
    config = PipelineConfig.model_validate(
        {
            "name": "tags",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "g", "kind": "gate"},
            ],
        }
    )
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    result = g.invoke(_initial(issue), {"configurable": {"thread_id": "tags"}})
    prompt = mock.prompts_for(result["sessions"]["plan"])[0]
    assert f"<issue>\n{issue}\n</issue>" in prompt
    assert "## Issue" not in prompt  # the old heading wrapper is gone


def test_feedback_section_wraps_content_in_tags():
    from plan_approve_build.nodes import prompts

    section = prompts.feedback_section("  fix the off-by-one  ", "feedback to address")
    assert section == "\nFeedback to address:\n<feedback>\nfix the off-by-one\n</feedback>\n"
    assert prompts.feedback_section(None) == ""
    assert prompts.feedback_section("   ") == ""


def test_prompt_templates_render_their_complete_variable_contract():
    """Every built-in prompt resolves all documented variables and retains its
    reporting tool. Empty injected sections leave no stray tags."""
    from plan_approve_build.nodes import prompts

    feedback = prompts.feedback_section("FEEDBACK_SENTINEL")
    previous = prompts.list_section(
        "Previous failures", "previous_failures", ["PREVIOUS_SENTINEL"]
    )
    command = "\n<boot_command>\nCOMMAND_SENTINEL\n</boot_command>\n"
    ci = "\n<ci_evidence>\nCI_SENTINEL\n</ci_evidence>\n"
    test_report = "\n<test_report>\nREPORT_SENTINEL\n</test_report>\n"
    cases = [
        (
            prompts.PLAN,
            {
                "branch": "BRANCH_SENTINEL",
                "base_ref": "BASE_SENTINEL",
                "target_ref": "TARGET_SENTINEL",
                "issue": "ISSUE_SENTINEL",
                "feedback_section": feedback,
            },
            "PLANNING stage",
            "pipeline_plan_submit",
        ),
        (
            prompts.IMPLEMENT,
            {
                "branch": "BRANCH_SENTINEL",
                "base_ref": "BASE_SENTINEL",
                "target_ref": "TARGET_SENTINEL",
                "issue": "ISSUE_SENTINEL",
                "plan": "PLAN_SENTINEL",
                "feedback_section": feedback,
            },
            "IMPLEMENTATION stage",
            "pipeline_implement_submit",
        ),
        (
            prompts.REVIEW,
            {
                "issue": "ISSUE_SENTINEL",
                "plan": "PLAN_SENTINEL",
                "branch": "BRANCH_SENTINEL",
                "base": "BASE_SENTINEL",
                "test_evidence_section": test_report,
                "feedback_section": feedback,
            },
            "READ-ONLY code reviewer",
            "pipeline_review_submit",
        ),
        (
            prompts.PLAN_REVIEW,
            {
                "issue": "ISSUE_SENTINEL",
                "plan": "PLAN_SENTINEL",
                "base_ref": "BASE_SENTINEL",
                "target_ref": "TARGET_SENTINEL",
                "feedback_section": feedback,
            },
            "READ-ONLY plan reviewer",
            "pipeline_review_submit",
        ),
        (
            prompts.TEST,
            {
                "issue": "ISSUE_SENTINEL",
                "plan": "PLAN_SENTINEL",
                "implement_summary": "SUMMARY_SENTINEL",
                "branch": "BRANCH_SENTINEL",
                "base": "BASE_SENTINEL",
                "command_section": command,
                "ci_evidence_section": ci,
                "feedback_section": feedback,
                "previous_failures_section": previous,
            },
            "TESTING stage",
            "pipeline_test_submit",
        ),
        (
            prompts.PR,
            {
                "issue": "ISSUE_SENTINEL",
                "plan": "PLAN_SENTINEL",
                "implement_summary": "SUMMARY_SENTINEL",
                "title": "TITLE_SENTINEL",
                "verify_summary": "CI_STATUS_SENTINEL",
                "review_summary": "REVIEW_STATUS_SENTINEL",
                "test_summary": "TEST_STATUS_SENTINEL",
                "base_ref": "BASE_SENTINEL",
                "target_ref": "TARGET_SENTINEL",
                "branch": "BRANCH_SENTINEL",
                "feedback_section": feedback,
            },
            "PULL REQUEST stage",
            "pipeline_pr_submit",
        ),
        (
            prompts.REDO_SYNC.format(
                base_ref="BASE_SENTINEL",
                target_ref="TARGET_SENTINEL",
                branch="BRANCH_SENTINEL",
                feedback_section=feedback,
            ),
            {},
            "merge conflicts",
            "pipeline_pr_submit",
        ),
        (
            prompts.FINISH_INTERRUPTED.format(
                operation="rebase",
                target_ref="TARGET_SENTINEL",
                branch="BRANCH_SENTINEL",
                feedback_section=feedback,
            ),
            {},
            "MID-rebase",
            "pipeline_pr_submit",
        ),
        (
            prompts.continue_prompt("REASON_SENTINEL", feedback),
            {},
            "REASON_SENTINEL",
            "`pipeline` MCP tool",
        ),
    ]

    for template, variables, role, tool in cases:
        rendered = (
            template
            if template.startswith(("You are being re-run:", "Your previous"))
            else prompts.render(None, template, **variables)
        )
        assert "{" not in rendered and "}" not in rendered
        assert role in rendered
        assert tool in rendered
        for value in variables.values():
            assert value in rendered

    assert prompts.feedback_section("") == ""
    assert prompts.list_section("Previous failures", "previous_failures", []) == ""
    # Rendering with empty optional sections leaves no dangling section tags.
    test_text = prompts.render(
        None,
        prompts.TEST,
        issue="I",
        plan="P",
        implement_summary="S",
        branch="B",
        base="BASE",
        command_section="",
        ci_evidence_section="",
        feedback_section="",
        previous_failures_section="",
    )
    for tag in ("boot_command", "ci_evidence", "feedback", "previous_failures"):
        assert f"<{tag}>" not in test_text


def test_injected_prompt_sections_are_bounded_with_a_visible_marker():
    from plan_approve_build.nodes import prompts

    section = prompts.feedback_section("x" * (prompts.SECTION_MAX_CHARS + 100))
    assert "<feedback>" in section
    assert "… [truncated]" in section
    assert len(section) < prompts.SECTION_MAX_CHARS + 200


def test_review_feedback_section_combines_without_duplicating():
    from plan_approve_build.nodes import prompts

    same = prompts.review_feedback_section("same", "same")
    assert same.count("<feedback>") == 1
    assert same.count("same") == 1

    different = prompts.review_feedback_section("gate", "retry")
    assert different.count("<feedback>") == 1
    assert "gate" in different and "retry" in different


def test_review_prompt_has_the_agent_run_the_diff_itself():
    """The diff is NOT pasted into the review prompt — the reviewer runs
    git diff in the worktree (shell allowed, edits denied)."""
    from plan_approve_build.nodes import prompts

    text = prompts.render(
        None,
        prompts.REVIEW,
        issue="I",
        plan="P",
        branch="issue/x",
        base="main",
        test_evidence_section="",
        feedback_section="",
    )
    assert "git diff main...HEAD" in text
    assert "<diff>" not in text
    assert "issue/x" in text  # the branch context still reaches the agent


def test_test_prompt_requires_teardown():
    """The test environment is EPHEMERAL: the template boots the system,
    probes it, and tears everything down before reporting (nobody pokes it
    after the agent) — the report carries the teardown confirmation."""
    from plan_approve_build.nodes import prompts

    text = prompts.render(
        None,
        prompts.TEST,
        issue="I",
        plan="P",
        implement_summary="S",
        branch="issue/x",
        base="main",
        command_section="",
        ci_evidence_section="",
        feedback_section="",
        previous_failures_section="",
    )
    assert "keeps running after you finish" not in text  # no keep-alive
    assert "EPHEMERAL" in text
    assert "tear down" in text
    assert "pipeline_test_submit" in text  # the reporting contract


def test_test_prompt_carries_the_gap_and_commit_contract():
    """The TEST prompt's mission: prove what only a RUNNING system can prove
    (CI's blind spot) while staying free to explore — start from the diff,
    not bound by it; run the ENTIRE inherited live suite; commit every test
    worth keeping AND push it to the issue branch (the agent owns the push);
    route coverage gaps (a gap on a CHANGED surface fails the verdict,
    advisory gaps elsewhere never fail). The machine-read contract is the
    structured ``test_submit`` report (verdict + findings) — and the report
    prose around it is free-form markdown (no taxonomy, no per-line format
    rules)."""
    from plan_approve_build.nodes import prompts

    text = prompts.render(
        None,
        prompts.TEST,
        issue="I",
        plan="P",
        implement_summary="S",
        branch="issue/x",
        base="main",
        command_section="",
        ci_evidence_section="",
        feedback_section="",
        previous_failures_section="",
    )
    assert "coverage auditor" in text and "test author" in text  # the roles
    assert "not bound by it" in text  # exploration is a mandate, not a menu
    assert "ENTIRE inherited suite" in text  # no filtered subsets
    assert "coverage gap on" in text and "CHANGED surface" in text  # the failing tier
    assert "## CI gaps" in text  # the advisory tier
    assert "pipeline_test_submit" in text  # the reporting contract
    assert '"pass"' in text and '"fail"' in text
    assert "checkout -B" in text  # the agent checks the issue branch out
    assert "git push origin" in text  # the agent pushes its own commits
    # No taxonomy, no block contract: the old tag vocabulary is gone.
    assert "[ci-gap]" not in text
    assert "<failed_checks>" not in text
    assert "[api|frontend|db|logs|boot|ci-gap|other]" not in text
    # No brittle line conventions left: the report must NOT constrain bullets.
    assert 'NEVER "- "' not in text
    # The <ci_evidence> TAG only appears via the injected section — the prose
    # must not claim it when no CI ran (the omission test above).
    assert "<ci_evidence>" not in text


def test_permissions_three_tiers_fence_the_push_target():
    """The three-tier fence: plan gets inspect/fetch/rebase ONLY (a catch-all
    shell deny precedes the specific allows); review stays read-only (the
    write verbs denied); implement/test/pr push to the ISSUE BRANCH only —
    the catch-all push deny comes BEFORE the branch-specific allows (last
    match wins), and pr additionally gets ``gh`` (the PR lifecycle)."""
    from plan_approve_build.nodes.agents import permissions_for

    # plan (tier 1): catch-all shell deny + inspect/fetch/rebase allows.
    plan = permissions_for("plan", "fix-42")
    plan_pairs = {(r["resource"], r["effect"]) for r in plan}
    assert ("*", "deny") in plan_pairs  # the catch-all comes first
    assert ("git fetch *", "allow") in plan_pairs
    assert ("git rebase *", "allow") in plan_pairs
    assert ("git commit *", "allow") not in plan_pairs
    assert ("git push *", "allow") not in plan_pairs

    # review: the write verbs denied, edits denied, questions denied.
    review = permissions_for("review")
    review_pairs = {(r["resource"], r["effect"]) for r in review}
    assert ("git push *", "deny") in review_pairs
    assert ("git commit *", "deny") in review_pairs
    assert ("git merge *", "deny") in review_pairs
    assert any(r["action"] == "edit" and r["effect"] == "deny" for r in review)
    assert any(r["action"] == "question" and r["effect"] == "deny" for r in review)

    # tier 2 (test): edits allowed, .env denied, pushes fenced to the branch.
    rules = permissions_for("test", "fix-42")
    pairs = {(r["action"], r["effect"]) for r in rules}
    assert ("edit", "deny") not in pairs
    assert ("read", "deny") in pairs  # *.env / *.env.*
    assert ("question", "deny") in pairs
    resources = {(r["resource"], r["effect"]) for r in rules}
    assert ("git push *", "deny") in resources  # the catch-all ...
    assert ("git push --force*", "deny") in resources
    assert ("git push origin main*", "deny") in resources
    assert ("git push origin fix-42", "allow") in resources  # ... before the
    assert ("git push origin fix-42 *", "allow") in resources  # branch allows
    assert ("git push --force-with-lease origin fix-42 *", "allow") in resources
    # Ordering: the catch-all deny MUST precede the branch allows (last match
    # wins — the other order would let everything through).
    order = [r["resource"] for r in rules]
    assert order.index("git push *") < order.index("git push origin fix-42")
    # No gh for the non-pr tiers.
    assert not any(r["resource"] == "gh *" for r in rules)

    # implement: same as test but .env reads allowed.
    impl = permissions_for("implement", "fix-42")
    assert not any(
        r["action"] == "read" and r["resource"].startswith("*.env") and r["effect"] == "deny"
        for r in impl
    )

    # tier 3 (pr): + gh (the PR lifecycle).
    pr_rules = permissions_for("pr", "fix-42")
    assert any(
        r["resource"] == "gh *" and r["effect"] == "allow" for r in pr_rules
    )


def test_max_rounds_config_caps_the_verify_loop():
    """Config-level max_rounds replaces the built-in cap: with 1, the first
    verify failure bounces and the second (beyond cap 1) escalates."""
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "capped",
            "max_rounds": 1,
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "gate1", "kind": "gate"},
                {"id": "implement", "kind": "implement"},
                {"id": "verify", "kind": "verify"},
                {"id": "gate2", "kind": "gate"},
            ],
        }
    )
    mock.shell_handler = (
        lambda cmd, cwd: (1, "FAIL: tests failed") if "make test" in cmd else None
    )
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "mr"}}
    g.invoke(_initial(), cfg)
    result = g.invoke(Command(resume={"action": "approve", "note": None}), cfg)

    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "implement"
    assert intr["reason"] == "verify_failed"
    assert result["verify_status"] == "fail_capped"
    # Failure 1 bounced; failure 2 is beyond max_rounds=1.
    assert result["attempts"]["implement"] == 2
    assert result["attempts"]["verify"] == 2


# --------------------------------------------------------------------------
# Hard failures + worktree/branch mechanics
# --------------------------------------------------------------------------


def test_stage_error_escalates_and_continue_retries():
    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    graph = build_graph(checkpointer=MemorySaver(), services=services)
    cfg = {"configurable": {"thread_id": "stage-error"}}
    result = graph.invoke(_initial(), cfg)  # gate1
    mock.fail_prompts_remaining = 1  # the implement agent explodes
    result = graph.invoke(_approve(), cfg)

    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "implement"
    assert intr["reason"] == "stage_error"
    assert "agent exploded" in (intr.get("error") or "")
    error = intr["error"]
    # The failed attempt's session lives ONLY in the store tracking — the
    # node never returned, so its id never reached state.sessions.
    item = store.items.get((SESSIONS_NS + ("stage-error",), "implement"))
    assert item is not None
    failed_session = item["session"]

    # Continue retries the failing node; it succeeds -> pipeline proceeds.
    result = graph.invoke(Command(resume={"action": "continue"}), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate2"
    assert result["stage_error"] is None  # cleared on success

    # The retried node RESUMES the failed run's session (retries always use
    # the old session) — and the failure's error reaches it as the CONTINUE
    # continuation (feedback-only), NOT a re-injection of the full IMPLEMENT
    # template. No user feedback here.
    assert result["sessions"]["implement"] == failed_session
    prompts = mock.prompts_for(failed_session)
    # The failed attempt's prompt never landed (the mock raises BEFORE
    # recording it): the session holds exactly the retry's continuation.
    assert len(prompts) == 1
    assert prompts[0].startswith("You are being re-run")
    assert "agent exploded" in prompts[0]
    assert "IMPLEMENTATION stage" not in prompts[0]
    # ...and the reviewers see it too (the gate_note channel).
    assert error in (result["gate_note"] or "")


def test_stage_error_continue_combines_error_with_user_feedback():
    """Continue with user feedback: the retried node resumes the OLD session
    and its CONTINUE continuation carries BOTH the failure's error and the
    human's guidance — error first."""
    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    graph = build_graph(checkpointer=MemorySaver(), services=services)
    cfg = {"configurable": {"thread_id": "stage-error-feedback"}}
    graph.invoke(_initial(), cfg)
    mock.fail_prompts_remaining = 1
    result = graph.invoke(_approve(), cfg)
    error = result["__interrupt__"][0].value["error"]
    item = store.items.get((SESSIONS_NS + ("stage-error-feedback",), "implement"))
    failed_session = item["session"]

    result = graph.invoke(
        Command(resume={"action": "continue", "feedback": "keep the diff small"}),
        cfg,
    )
    assert result["__interrupt__"][0].value["kind"] == "gate2"
    assert result["sessions"]["implement"] == failed_session
    prompts = mock.prompts_for(failed_session)
    assert len(prompts) == 1  # the failed attempt's prompt never landed
    assert prompts[0].startswith("You are being re-run")
    assert "agent exploded" in prompts[0]
    assert "keep the diff small" in prompts[0]
    assert prompts[0].index("agent exploded") < prompts[0].index("keep the diff small")
    assert "IMPLEMENTATION stage" not in prompts[0]
    assert error in (result["gate_note"] or "")
    assert "keep the diff small" in (result["gate_note"] or "")


def test_pr_stage_error_continue_retries_in_the_old_session():
    """The same contract on the pr stage (its draft path has no session
    history to lean on): a hard failure's session is adopted on "continue"
    and the retried node gets the CONTINUE continuation carrying the error —
    the full PR template is never re-injected into the resumed session."""
    services, mock, gh = mock_services()
    _seed_agent_pr(gh, "pr-stage-error")
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    graph = build_graph(checkpointer=MemorySaver(), services=services)
    cfg = {"configurable": {"thread_id": "pr-stage-error"}}
    graph.invoke(_initial(), cfg)  # gate1
    result = graph.invoke(_approve(), cfg)  # gate2
    mock.fail_prompts_remaining = 1  # the pr agent explodes
    result = graph.invoke(_approve(), cfg)
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "pr"
    assert intr["reason"] == "stage_error"
    assert "agent exploded" in (intr.get("error") or "")
    item = store.items.get((SESSIONS_NS + ("pr-stage-error",), "pr"))
    assert item is not None
    failed_session = item["session"]

    result = graph.invoke(Command(resume={"action": "continue"}), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate3"
    # The retried pr node resumed the FAILED run's session ...
    assert result["sessions"]["pr"] == failed_session
    # ... with the error as the CONTINUE continuation — never the PR template.
    prompts = mock.prompts_for(failed_session)
    assert len(prompts) == 1  # the failed attempt's prompt never landed
    assert prompts[0].startswith("You are being re-run")
    assert "agent exploded" in prompts[0]
    assert "PULL REQUEST stage" not in prompts[0]
    assert result["pr_number"] == 1  # the PR was created as usual


def test_implement_no_commits_escalates():
    """The artifact guard: an agent that commits nothing (a stall that 'finishes'
    with a sentence) fails the stage loudly instead of sailing through CI on an
    empty diff and burning review rounds."""
    services, mock, gh = mock_services()
    mock.commit_count = 0  # the agent made no commits
    config = PipelineConfig.model_validate(
        {
            "name": "c",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "g", "kind": "gate"},
                {"id": "impl", "kind": "implement"},
            ],
        }
    )
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "no-commits"}}
    g.invoke(_initial(), cfg)
    result = g.invoke(_approve(), cfg)
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "impl"
    assert intr["reason"] == "stage_error"
    assert "no commits" in (intr.get("error") or "")


def test_implement_with_commits_proceeds():
    """The guard passes when the agent committed (the default mock: 1)."""
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "c",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "g", "kind": "gate"},
                {"id": "impl", "kind": "implement"},
            ],
        }
    )
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "has-commits"}}
    g.invoke(_initial(), cfg)
    result = g.invoke(_approve(), cfg)
    assert "__interrupt__" not in result  # ran to completion (no gate after impl)
    assert result["status"] == "done"


# --------------------------------------------------------------------------
# Stop button: a stop request bails the node into the escalation decision point
# --------------------------------------------------------------------------


def test_interrupt_all_sessions_hits_every_session():
    """The stop cleanup force-stops EVERY session the issue owns — every stage
    key (including ``<stage>:<reviewer>`` parallel keys), not just the stopped
    stage's (the issue's contract: "force stop any opencode agent")."""
    from plan_approve_build.nodes.agents import interrupt_all_sessions

    services, mock, gh = mock_services()
    client = services.client_for("dev")
    impl = client.create_session(title="impl")
    reviewer = client.create_session(title="review:r1")
    other = client.create_session(title="other")
    state = {"sessions": {"impl": impl, "review:r1": reviewer, "other": other}}

    interrupt_all_sessions(services, state)
    # Every session got the interrupt — including the ones no single stage
    # "owns" (the all-sessions contract).
    assert set(mock.interrupts) == {impl, reviewer, other}


def _stop_via_update_state(graph, cfg, stage_id: str):
    """Seed a stop flag the way the dashboard's stop run does: the cancelled
    run left the thread parked at the stage (no pending interrupt) and the
    follow-up run's input merges ``stop_request`` into the state. In a
    synchronous test the equivalent is update_state on the parked checkpoint.
    """
    graph.update_state(cfg, {"stop_request": stage_id})


def test_stop_request_bails_node_to_escalation_and_continue_retries():
    """The stop flow end-to-end: a work node that runs with
    ``stop_request: <its own id>`` bails BEFORE any work — a "stopped"
    escalation at the same decision point as every other escalation —
    consumes the flag, and the dashboard's Retry action (wire action
    "continue") retries the node with its attempt count preserved."""
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "stop",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "gate1", "kind": "gate"},
                {"id": "implement", "kind": "implement"},
            ],
        }
    )
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "stop-1"}}
    g.invoke(_initial(), cfg)  # plan runs -> gate1 interrupt
    _stop_via_update_state(g, cfg, "implement")

    result = g.invoke(_approve(), cfg)  # gate1 -> implement bails
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "implement"
    assert intr["reason"] == "stopped"
    assert "stopped by user" in (intr.get("error") or "")
    assert result["stop_request"] is None  # flag consumed
    assert result["stage_error"]["error"] == "stopped by user"

    # Retry preserves the attempt count; the stopped node runs to done.
    result = g.invoke(Command(resume={"action": "continue"}), cfg)
    assert result["status"] == "done"
    assert result["attempts"].get("implement") == 1


def test_stop_interrupts_the_stages_existing_session():
    """Stopping a stage that already ran (a retry in flight) interrupts its
    OpenCode session — cancelling the Aegra run kills the waiting coroutine,
    not the agent, so the stop must stop the work too."""
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "stop-session",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "gate1", "kind": "gate"},
                {"id": "implement", "kind": "implement"},
                {"id": "gate2", "kind": "gate"},
            ],
        }
    )
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "stop-2"}}
    g.invoke(_initial(), cfg)
    result = g.invoke(_approve(), cfg)  # implement runs (session created) -> gate2
    assert result["__interrupt__"][0].value["kind"] == "gate2"
    impl_session = result["sessions"]["implement"]

    # Stop the retry: gate2 reject would normally bounce to implement; with
    # the stop flag set, implement bails instead — interrupting its session.
    _stop_via_update_state(g, cfg, "implement")
    result = g.invoke(
        _approve({"action": "reject", "note": "redo", "reject_target": "implement"}),
        cfg,
    )
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "implement"
    assert intr["reason"] == "stopped"
    assert impl_session in mock.interrupts


def test_stop_flag_on_another_stage_is_cleared_not_honored():
    """A stop that raced past its target stage (the flag names a stage the
    graph is no longer about to run) must not fire on an unrelated later
    retry: the next work node that runs clears it."""
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "stop-race",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "gate1", "kind": "gate"},
                {"id": "implement", "kind": "implement"},
            ],
        }
    )
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "stop-race-1"}}
    g.invoke(_initial(), cfg)  # plan -> gate1 interrupt
    # A stale flag naming a DIFFERENT stage (the stop raced past "verify"):
    # implement runs normally and clears the flag.
    _stop_via_update_state(g, cfg, "verify")

    result = g.invoke(_approve(), cfg)
    assert result["status"] == "done"  # implement ran to completion
    assert result["stop_request"] is None  # cleared, never fires later
    assert "stop" not in str(result.get("__interrupt__", ""))


def test_stop_continue_reuses_the_tracked_interrupted_session():
    """The stop flow's session contract: a stage whose FIRST attempt was
    cancelled mid-flight never committed its session id to state — the
    stop's interrupt pass finds it through the store tracking, and "continue"
    then retries the stage IN that (interrupted) session: the orphan's
    generation is stopped, and the retry carries the stop reason as the
    feedback-only continuation."""
    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    config = PipelineConfig.model_validate(
        {
            "name": "stop-adopt",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "gate1", "kind": "gate"},
                {"id": "implement", "kind": "implement"},
            ],
        }
    )
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "stop-adopt-1"}}
    g.invoke(_initial(), cfg)  # plan runs -> gate1 interrupt

    # The cancelled first attempt's session: tracked in the store ONLY (the
    # node never returned, so state.sessions never carried it) — seeded with
    # its IMPLEMENTATION prompt so the mock answers verdicts off it.
    client = services.client_for("dev")
    orphan_session = client.create_session(title="implement")
    client.send_prompt(
        orphan_session, "IMPLEMENTATION stage: implement the plan", message_id="msg-1"
    )
    store.put(
        SESSIONS_NS + ("stop-adopt-1",),
        "implement",
        {"session": orphan_session, "role": "dev"},
    )

    # The stop lands on the stage: it bails, interrupting the tracked orphan.
    _stop_via_update_state(g, cfg, "implement")
    result = g.invoke(_approve(), cfg)
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["reason"] == "stopped"
    assert orphan_session in mock.interrupts

    # Continue retries the stopped stage: it ADOPTS the tracked session (the
    # state carries none) and runs in it with the stop reason as feedback.
    result = g.invoke(Command(resume={"action": "continue"}), cfg)
    assert result["status"] == "done"
    assert result["sessions"]["implement"] == orphan_session
    prompts = mock.prompts_for(orphan_session)
    assert len(prompts) == 2  # the orphan's seed prompt + the continuation
    assert prompts[1].startswith("You are being re-run")
    assert "stopped by user" in prompts[1]
    assert "IMPLEMENTATION stage" not in prompts[1]


# The store double is the SHARED FakeStore (tests/mock_opencode.py — put /
# get / search / delete, the sync subset the nodes' session tracking and the
# signal bus use); it is imported at the top as ``_FakeStore``. ``mock_services``
# wires one into the services AND the signal bus (which resolves the store per
# report through the services — swapping ``services.store`` here keeps the
# simulation on the swapped store).

SESSIONS_NS = ("users", "anonymous", "pipeline", "sessions")


def test_track_session_writes_the_store_at_creation():
    """run_stage_agent records the session id in the store the moment it is
    created — BEFORE the wait — so a cancel during the wait leaves an
    interruptible trail even though the id never reached the graph state."""
    from plan_approve_build.nodes.agents import run_stage_agent

    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS

    state = {"sessions": {}}
    _text, _outcome, updates = run_stage_agent(
        state, services, role="dev", stage_id="pr", prompt="push and open the PR",
        thread_id="tid-track",
    )
    item = store.items.get((SESSIONS_NS + ("tid-track",), "pr"))
    assert item is not None
    assert item["session"] == updates["sessions"]["pr"]
    assert item["role"] == "dev"


def test_stop_interrupts_a_session_only_tracked_in_the_store():
    """The orphan-stop fix: a session created by a run CANCELLED mid-stage
    never committed its id to state.sessions — the store tracking written at
    creation is what lets Stop interrupt it (the agent no longer keeps
    working after the thread escalates)."""
    from plan_approve_build.nodes.agents import interrupt_all_sessions

    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    client = services.client_for("dev")
    pr_session = client.create_session(title="pr")

    # Tracked in the store ONLY (state.sessions empty — the cancel lost it).
    store.put(
        SESSIONS_NS + ("tid-orphan",),
        "pr",
        {"session": pr_session, "role": "dev"},
    )
    state = {"sessions": {}}

    interrupt_all_sessions(services, state, "tid-orphan")
    assert pr_session in mock.interrupts


def test_stop_interrupts_every_tracked_session_not_just_one_stage():
    """The all-sessions stop contract: the store fallback interrupts EVERY
    stage's tracked session under the thread (a stop force-stops any opencode
    agent — no stage is spared)."""
    from plan_approve_build.nodes.agents import interrupt_all_sessions

    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    client = services.client_for("dev")
    pr_session = client.create_session(title="pr")
    impl_session = client.create_session(title="implement")
    store.put(SESSIONS_NS + ("tid-x",), "pr", {"session": pr_session, "role": "dev"})
    store.put(
        SESSIONS_NS + ("tid-x",), "implement", {"session": impl_session, "role": "dev"}
    )

    interrupt_all_sessions(services, {"sessions": {}}, "tid-x")
    assert pr_session in mock.interrupts
    assert impl_session in mock.interrupts


def test_clear_tracked_sessions_wipes_only_the_threads_items():
    """The restart's tracking wipe: every item under the thread's namespace
    goes (tombstoned when the store has no ``delete`` — every reader treats a
    falsy session as "no session"); OTHER threads' items are untouched."""
    from plan_approve_build.nodes.agents import clear_tracked_sessions

    class _TombstoneStore(_FakeStore):
        # The store exposes no ``delete``: the wipe tombstones instead.
        delete = None  # type: ignore[assignment]

    services, mock, gh = mock_services()
    store = _TombstoneStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    store.put(SESSIONS_NS + ("tid-a",), "plan", {"session": "s1", "role": "dev"})
    store.put(SESSIONS_NS + ("tid-a",), "review:0", {"session": "s2", "role": "dev"})
    store.put(SESSIONS_NS + ("tid-b",), "plan", {"session": "s3", "role": "dev"})

    clear_tracked_sessions(services, "tid-a")

    # Every item of tid-a survives as a TOMBSTONE (readers see no session)...
    for key in ("plan", "review:0"):
        item = store.items.get((SESSIONS_NS + ("tid-a",), key))
        assert item is not None
        assert not item.get("session")
        assert item["role"] == ""
    # ... and the other thread's tracking is untouched.
    assert store.items[(SESSIONS_NS + ("tid-b",), "plan")] == {
        "session": "s3",
        "role": "dev",
    }


def test_clear_tracked_sessions_prefers_the_stores_delete():
    """When the store exposes ``delete``, the wipe deletes the items outright
    (no tombstones left behind)."""
    from plan_approve_build.nodes.agents import clear_tracked_sessions

    class _DeletableStore(_FakeStore):
        def __init__(self):
            super().__init__()
            self.deleted: list[tuple[tuple[str, ...], str]] = []

        def delete(self, namespace, key):
            self.deleted.append((tuple(namespace), key))
            self.items.pop((tuple(namespace), key), None)

    services, mock, gh = mock_services()
    store = _DeletableStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    store.put(SESSIONS_NS + ("tid-a",), "plan", {"session": "s1", "role": "dev"})
    store.put(SESSIONS_NS + ("tid-a",), "implement", {"session": "s2", "role": "dev"})

    clear_tracked_sessions(services, "tid-a")

    assert not [k for k in store.items if k[0] == SESSIONS_NS + ("tid-a",)]
    assert set(store.deleted) == {
        (SESSIONS_NS + ("tid-a",), "plan"),
        (SESSIONS_NS + ("tid-a",), "implement"),
    }


def test_clear_tracked_sessions_never_raises():
    """Best-effort by contract: no store / no namespace / a raising store —
    the wipe degrades silently (a stale item only means the next retry
    resumes the old session, never a crash)."""
    from plan_approve_build.nodes.agents import clear_tracked_sessions

    services, mock, gh = mock_services()
    clear_tracked_sessions(services, "tid-x")  # no store configured: no-op
    clear_tracked_sessions(None, "tid-x")  # no services: no-op

    class _RaisingStore:
        def search(self, namespace_prefix, limit=10, **_kwargs):
            raise RuntimeError("store down")

        def put(self, namespace, key, value):
            raise RuntimeError("store down")

    services.store = _RaisingStore()
    services.sessions_ns = SESSIONS_NS
    clear_tracked_sessions(services, "tid-x")  # swallowed


# --------------------------------------------------------------------------
# Shell stages (verify/deploy) run their command in a TRACKED OpenCode
# session — visible in the web UI, reused across rounds, no agent involved.
# --------------------------------------------------------------------------


def test_verify_runs_its_command_in_a_tracked_session():
    """The verify node runs its command through the session-scoped shell route
    (so the command + its live progress show in the OpenCode web UI) and
    tracks the session in the store BEFORE the command runs — the dashboard's
    link is live while CI is in flight, and a cancelled run's session stays
    findable."""
    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    seen: dict = {}

    def handler(cmd, cwd):
        if (cmd or "").strip() == "make test":
            # Snapshot the store WHILE the command runs: the tracking write
            # must already have happened.
            seen["items"] = dict(store.items)
            return (0, "ok")
        return mock.default_shell(cmd, cwd)

    mock.shell_handler = handler
    graph = build_graph(
        checkpointer=MemorySaver(),
        config=PipelineConfig.model_validate(
            {"name": "c", "stages": [{"id": "verify", "kind": "verify"}]}
        ),
        services=services,
    )
    result = graph.invoke(_initial(), {"configurable": {"thread_id": "ses-verify"}})
    assert result["status"] == "done"

    session_id = result["sessions"]["verify"]
    item = store.items.get((SESSIONS_NS + ("ses-verify",), "verify"))
    assert item == {"session": session_id, "role": "dev"}
    # Shell stages carry NO model metadata (nothing is prompted; the live
    # model row must not invent one).
    assert "model" not in item
    assert "at" not in item
    # Tracked BEFORE the command ran (the snapshot was taken mid-command).
    assert seen["items"].get((SESSIONS_NS + ("ses-verify",), "verify")) == item
    # The command ran through the SESSION-scoped route — in the worktree (the
    # session's working directory; the route takes no cwd of its own).
    ran = [s for s in mock.shells.values() if s.get("command") == "make test"]
    assert len(ran) == 1
    assert ran[0].get("session") == session_id
    # The session was created in the issue's worktree (the mock's first
    # worktree — the done node already cleared state.worktree).
    assert mock.sessions[session_id]["directory"] == "/wt/0"


def test_deploy_runs_its_command_in_a_tracked_session():
    """Same for deploy: the command runs on the target server's role through a
    tracked session (role = the deploy target), tracked before it runs. The
    target selection is seeded — deploy syncs the issue's ``target_branch``
    (ALWAYS non-empty: normalized at provisioning / migrated at intake; a
    deploy-only issue that never ran an agent stage fails loudly instead)."""
    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    graph = build_graph(
        checkpointer=MemorySaver(),
        config=PipelineConfig.model_validate(
            {"name": "c", "stages": [{"id": "deploy", "kind": "deploy"}]}
        ),
        services=services,
    )
    result = graph.invoke(
        {**_initial(), "target_branch": "main"},
        {"configurable": {"thread_id": "ses-deploy"}},
    )
    assert result["status"] == "done"

    session_id = result["sessions"]["deploy"]
    item = store.items.get((SESSIONS_NS + ("ses-deploy",), "deploy"))
    assert item == {"session": session_id, "role": "production"}
    ran = [s for s in mock.shells.values() if s.get("session") == session_id]
    assert len(ran) == 1
    assert ran[0]["command"] == result["deploy_command"]


def test_shell_stage_session_is_reused_across_rounds():
    """CI red -> bounce -> CI green: both verify rounds run in the SAME
    session — the shell stage follows the agent stages' resume model, so every
    round's command accumulates in one session (visible together in the web
    UI)."""
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "reuse",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "gate1", "kind": "gate"},
                {"id": "implement", "kind": "implement"},
                {"id": "verify", "kind": "verify"},
                {"id": "gate2", "kind": "gate"},
            ],
        }
    )
    rounds = {"n": 0}

    def handler(cmd, cwd):
        if (cmd or "").strip() == "make test":
            rounds["n"] += 1
            return (1, "FAIL: tests failed") if rounds["n"] == 1 else (0, "ok")
        return mock.default_shell(cmd, cwd)

    mock.shell_handler = handler
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "ses-reuse"}}
    g.invoke(_initial(), cfg)
    # implement -> verify(red) -> implement -> verify(green) -> gate2
    result = g.invoke(_approve(), cfg)

    assert rounds["n"] == 2
    assert result["__interrupt__"][0].value["kind"] == "gate2"
    assert result["verify_status"] == "pass"
    ran = [s for s in mock.shells.values() if s.get("command") == "make test"]
    assert len(ran) == 2
    # Both rounds' commands landed in ONE session — the one state tracks.
    assert {s.get("session") for s in ran} == {result["sessions"]["verify"]}


def test_stop_kills_a_running_shell_stage_command():
    """Stop on a shell stage actually kills the running command: the follow-up
    run's interrupt pass finds the session (store-tracked BEFORE the command
    ran — the state copy died with the cancelled run) and kills its RUNNING
    shell. OpenCode's interrupt alone does NOT stop a session shell's process
    (verified against v2.5.0), so without the kill the command would run to
    completion."""
    from plan_approve_build.nodes.agents import interrupt_all_sessions

    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    client = services.client_for("production")
    session_id = client.create_session(title="deploy")
    # One command has run in the session; flip it to "running" (the mock's
    # shells exit at once) — the stop path must find and kill it.
    client.run_session_shell_command(session_id, "make ship")
    shid = next(k for k, s in mock.shells.items() if s.get("command") == "make ship")
    mock.shells[shid]["status"] = "running"
    message = next(m for m in mock.shell_messages.values() if m["shellID"] == shid)
    message["status"] = "running"
    # Tracked the way run_stage_shell tracks it (only in the store: the
    # cancel lost the state copy).
    store.put(
        SESSIONS_NS + ("tid-stop",), "deploy", {"session": session_id, "role": "production"}
    )

    interrupt_all_sessions(services, {"sessions": {}}, "tid-stop")
    assert session_id in mock.interrupts
    assert mock.shells[shid]["status"] == "killed"


# -- Stop via the event bus (the halt marker) ----------------------------------
# The dashboard's Stop button writes the thread's halt marker (the store) in
# ADDITION to cancel + follow-up: a node blocked in a wait loop reads it on
# every store-check iteration and bails at once — instead of spinning to the
# stage timeout. The follow-up run's entry bail (stop_request) remains the
# authoritative path; both converge on the same "stopped" escalation.


def test_stop_marker_bails_a_waiting_stage():
    """The event-bus stop: the halt marker lands while the stage is WAITING
    for its report (the hook replaces the bus — the agent never reports) ->
    the wait loop reads the marker and the node bails into the SAME
    "stopped" escalation the entry check produces. The stop stopped the WORK
    too: the stage's session (store-tracked before the wait) is interrupted."""
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "stop-wait",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "gate1", "kind": "gate"},
            ],
        }
    )
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "stop-wait-1"}}

    def halt_writer(sid, text):
        # The stop lands DURING the prompt (the user pressed Stop while the
        # agent was mid-run): the marker is on file before the wait starts.
        services.store.put(
            tuple(services.events_ns) + ("stop-wait-1",),
            "halt",
            {"status": "stopped", "at": "2026-12-14T00:00:00+00:00"},
        )

    mock.on_prompt = halt_writer  # replaces the bus: the agent never reports
    result = g.invoke(_initial(), cfg)
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "plan"
    assert intr["reason"] == "stopped"
    assert intr["error"] == "stopped by user"
    assert result["status"] == "escalated"
    tracked = services.store.items.get((SESSIONS_NS + ("stop-wait-1",), "plan"))
    assert tracked is not None
    assert tracked["session"] in mock.interrupts


def test_stale_halt_cleared_by_a_fresh_send():
    """The halt lifecycle: a stop that landed BEFORE the stage's fresh send
    is consumed by the clear — "continue" after a stop IS the human's answer
    to the escalation, so the re-run must NOT immediately re-bail. The
    agent's normal report completes the stage (gate1, not stopped)."""
    services, mock, gh = mock_services()
    services.store.put(
        tuple(services.events_ns) + ("stale-halt",),
        "halt",
        {"status": "stopped", "at": "2026-12-14T00:00:00+00:00"},
    )
    config = PipelineConfig.model_validate(
        {
            "name": "stale-halt",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "gate1", "kind": "gate"},
            ],
        }
    )
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    result = g.invoke(_initial(), {"configurable": {"thread_id": "stale-halt"}})
    assert result["__interrupt__"][0].value["kind"] == "gate1"
    assert result["status"] == "awaiting_gate"


def test_halt_survives_crash_recovery():
    """A stop that landed during the outage still applies: the recovery path
    (run_id match) NEVER clears the halt — the re-enqueued run's wait reads
    the marker and bails (StageStopped), not the agent's report."""
    from plan_approve_build.nodes.agents import StageStopped, run_stage_agent

    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    mock.on_prompt = None  # the agent never reports (outage)
    client = services.client_for("dev")
    session_id = client.create_session(title="plan")
    store.put(
        services.mcp_registry_ns,
        session_id,
        {
            "session": session_id,
            "thread_id": "tid-halt-recover",
            "stage_id": "plan",
            "stage_key": "plan",
            "kind": "plan",
            "role": "dev",
            "run_id": "run-1",
        },
    )
    client.send_prompt(session_id, "PLANNING stage: write the plan", message_id="msg-1")
    store.put(
        SESSIONS_NS + ("tid-halt-recover",),
        "plan",
        {"session": session_id, "role": "dev", "run_id": "run-1", "message_id": "msg-1"},
    )
    # The stop landed during the outage: the marker is on file.
    store.put(
        tuple(services.events_ns) + ("tid-halt-recover",),
        "halt",
        {"status": "stopped", "at": "2026-12-14T00:00:00+00:00"},
    )

    with pytest.raises(StageStopped):
        run_stage_agent(
            {"sessions": {}},
            services,
            role="dev",
            stage_id="plan",
            prompt="PLANNING stage: write the plan",
            kind="plan",
            thread_id="tid-halt-recover",
            run_id="run-1",
        )


def test_stop_poke_publishes_on_entry_bail():
    """Variant E: the follow-up run's entry bail pokes the thread's event
    channel — a node blocked on the halt marker wakes at once (the poke is
    best effort; the marker in the store is what the node acts on)."""
    import json

    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "stop-poke",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "gate1", "kind": "gate"},
            ],
        }
    )
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "stop-poke-1"}}
    result = g.invoke({**_initial(), "stop_request": "plan"}, cfg)
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["reason"] == "stopped"
    pokes = [
        json.loads(msg)
        for ch, msg in services.redis.published
        if ch == "pipeline:events:stop-poke-1"
    ]
    assert pokes and pokes[0]["status"] == "stopped"


# -- Delete via the event bus (the halt marker, status "deleted") ----------------
# The dashboard's Delete button writes the same halt marker (status
# "deleted") BEFORE pulling the worktrees: a node blocked in a wait loop
# ENDS the run — ThreadDeleted re-raises past work_node's escalation wrapper
# (the thread and its checkpoint are gone; an escalation would have no
# audience, and continuing would git against a deleted worktree).


def test_delete_marker_ends_a_waiting_stage():
    """The event-bus delete: the halt marker lands while the stage waits ->
    the run ENDS with ThreadDeleted (no escalation, no next stage), never
    proceeding to the gate."""
    from plan_approve_build.nodes.agents import ThreadDeleted

    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "delete-wait",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "gate1", "kind": "gate"},
            ],
        }
    )
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "delete-wait-1"}}

    def delete_writer(sid, text):
        services.store.put(
            tuple(services.events_ns) + ("delete-wait-1",),
            "halt",
            {"status": "deleted", "at": "2026-12-14T00:00:00+00:00"},
        )

    mock.on_prompt = delete_writer  # replaces the bus: the agent never reports
    with pytest.raises(ThreadDeleted):
        g.invoke(_initial(), cfg)


def test_delete_marker_wins_over_a_concurrent_report():
    """The user's intent outranks a concurrent completion: a complete signal
    AND the deleted halt both on file -> the wait raises ThreadDeleted (the
    halt is checked BEFORE the signal read)."""
    from plan_approve_build.mcp_signals import complete_payload
    from plan_approve_build.nodes.agents import ThreadDeleted, _wait_for_signal

    services, mock, gh = mock_services()
    services.signal_chunk_secs = 0.05
    # Both markers land before the wait starts.
    services.store.put(
        tuple(services.signals_ns) + ("delete-race",),
        "plan",
        complete_payload("the report that will never be read"),
    )
    services.store.put(
        tuple(services.events_ns) + ("delete-race",),
        "halt",
        {"status": "deleted", "at": "2026-12-14T00:00:00+00:00"},
    )
    with pytest.raises(ThreadDeleted):
        _wait_for_signal(
            services, "delete-race", "plan", 5, stage_id="plan", role="dev"
        )


# -- The agent-error marker (the LATE report's carrier) ----------------------
# ``report_error`` after the stage's RECORDED submit (the one-shot guard is
# stamped — the signal can no longer reach a wait): the MCP server writes the
# thread-level marker (events/<thread_id> -> agent_error) next to the
# dead-lettered signal. The consumers: the queue worker's escalation pass (a
# paused thread is resumed with escalate), the gate's escalate merge (the
# message rides into the escalation context), the stage wait loops (a late
# report bails the CURRENT wait), and the fresh-send clear (a "continue" past
# the escalation IS the human's answer — a stale request must never re-bail).


def test_gate_escalate_carries_a_late_agent_report():
    """The escape hatch's landing: a REVIEW agent reported AFTER its stage's
    recorded submit, while the thread later paused at the PR gate. The queue
    worker's pass resumes that gate with ``escalate``; the gate merges the
    marker's message AND caller identity into the escalation context, so the
    decision comes from review rather than the gate's previous stage. The
    marker is consumed and the human still decides."""
    services, mock, gh = mock_services()
    thread_id = "late-report-1"
    config = PipelineConfig.model_validate(
        {
            "name": "late-report",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "review", "kind": "review"},
                {"id": "pr", "kind": "pr"},
                {"id": "gate1", "kind": "gate"},
            ],
        }
    )
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    _seed_agent_pr(gh, thread_id)
    cfg = {"configurable": {"thread_id": thread_id}}
    result = g.invoke(_initial(), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate1"
    # The LATE report: the marker is on file with the REVIEWER's identity
    # (what the MCP server writes when the guard is already stamped — the
    # stage's signal is dead-lettered). The gate below it follows ``pr``, so
    # the source cannot be inferred from gate/previous alone.
    services.store.put(
        tuple(services.events_ns) + (thread_id,),
        "agent_error",
        {
            "message": "the recorded result is wrong",
            "kind": "blocked",
            "session_id": "ses_review",
            "stage_id": "review",
            "stage_key": "review:0",
            "at": "2026-12-19T00:00:00+00:00",
        },
    )
    result = g.invoke(Command(resume={"action": "escalate", "note": None}), cfg)
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "review"
    assert intr["error"] == "the recorded result is wrong"
    # The reason tag is what the dashboard's escalation card switches on to
    # RENDER the message (the card's default case — a manual gate escalation
    # — renders nothing).
    assert intr["reason"] == "agent_report"
    assert result["escalation"] == {
        "gate": "gate1",
        "previous": "pr",
        "node": "review",
        "reason": "agent_report",
        "error": "the recorded result is wrong",
        "error_kind": "blocked",
    }
    assert result["gate"] == {"action": "escalate", "note": None}
    # The marker was CONSUMED (deleted — the mock store exposes delete).
    assert any(
        ns[-1] == thread_id and key == "agent_error"
        for ns, key in services.store.deleted
    )


def test_late_report_escalates_from_the_reporting_stage_while_pr_waits():
    """The reported race: review finishes, then its late ``report_error``
    marker is consumed by the PR node's active wait. The consumer remains PR
    for execution history, but the escalation source — display and the
    continue target — is review."""
    from plan_approve_build.mcp_signals import agent_error_payload

    services, mock, gh = mock_services()
    thread_id = "review-late-report"
    config = PipelineConfig.model_validate(
        {
            "name": "review-late-report",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "review", "kind": "review"},
                {"id": "pr", "kind": "pr"},
            ],
        }
    )
    graph = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    _seed_agent_pr(gh, thread_id)
    cfg = {"configurable": {"thread_id": thread_id}}
    default_report = mock.on_prompt
    reviewer = {}

    def report_after_review(sid, text):
        item = services.store.get(tuple(services.mcp_registry_ns), sid)
        registration = item.value if item else {}
        if registration.get("kind") == "review":
            reviewer.update(registration)
            reviewer["session_id"] = sid
            default_report(sid, text)
            return
        if registration.get("kind") == "pr":
            # The marker lands after PR's fresh-send clear but before its wait
            # reads it, exactly like a real late MCP call from review.
            services.store.put(
                tuple(services.events_ns) + (thread_id,),
                "agent_error",
                agent_error_payload(
                    "the recorded result is wrong",
                    "blocked",
                    session_id=reviewer.get("session_id"),
                    stage_id=reviewer.get("stage_id"),
                    stage_key=reviewer.get("stage_key"),
                ),
            )
            return
        default_report(sid, text)

    mock.on_prompt = report_after_review
    result = graph.invoke(_initial(), cfg)

    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "review"
    assert intr["reason"] == "stage_error"
    assert intr["error"] == "the recorded result is wrong"
    assert result["status"] == "escalated"
    assert result["escalation"]["node"] == "review"
    assert result["stage_error"]["node"] == "review"
    # The timeline stays factual about WHO CONSUMED the marker; the extra
    # delta preserves who reported it.
    assert result["timeline"][-1]["node"] == "pr"
    assert result["timeline"][-1]["delta"]["reported_from"] == "review"

    # "Continue" retries the reported stage, not the consuming PR node. An
    # agent-reported error is OPENCODE-class, so that retry intentionally uses
    # a NEW review session rather than resuming the reporting one.
    mock.on_prompt = default_report
    result = graph.invoke(Command(resume={"action": "continue"}), cfg)
    retried_review_session = result["sessions"].get("review:0")
    assert retried_review_session
    assert retried_review_session != reviewer["session_id"]
    retry_prompts = mock.prompts_for(retried_review_session)
    assert len(retry_prompts) == 1
    assert "READ-ONLY" in retry_prompts[0]


def test_gate_escalate_late_report_without_caller_identity_falls_back():
    """A legacy marker without stage identity keeps the gate's existing
    {gate, previous} attribution; the escalation router then resumes the gate
    rather than inventing a source node."""
    services, mock, gh = mock_services()
    config = _minimal_config()
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "legacy-late-report"}}
    g.invoke(_initial(), cfg)
    services.store.put(
        tuple(services.events_ns) + ("legacy-late-report",),
        "agent_error",
        {
            "message": "the recorded result is wrong",
            "kind": "blocked",
            "at": "2026-12-19T00:00:00+00:00",
        },
    )
    result = g.invoke(Command(resume={"action": "escalate", "note": None}), cfg)
    assert result["__interrupt__"][0].value["node"] is None
    assert result["escalation"] == {
        "gate": "gate1",
        "previous": "plan",
        "reason": "agent_report",
        "error": "the recorded result is wrong",
        "error_kind": "blocked",
    }


def test_gate_escalate_without_a_marker_is_unchanged():
    """The human-only path: no late report on file — the escalation context
    stays the bare {gate, previous} shape (the existing behavior)."""
    services, mock, gh = mock_services()
    config = _minimal_config()
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "no-marker"}}
    g.invoke(_initial(), cfg)
    result = g.invoke(Command(resume={"action": "escalate", "note": None}), cfg)
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["error"] is None
    assert result["escalation"] == {"gate": "gate1", "previous": "plan"}


def test_gate_escalate_without_services_degrades():
    """services=None (the gate built without the bus services): the escalate
    branch reads no marker — the context stays the human-only shape, no
    crash."""
    from langgraph.graph import END, START, StateGraph

    from plan_approve_build.nodes.gate import make_gate_node
    from plan_approve_build.pipeline_schema import GateSettings
    from plan_approve_build.state import PipelineState

    gate = make_gate_node("gate1", GateSettings(), "plan", services=None)
    g = StateGraph(PipelineState)
    g.add_node("gate1", gate)
    g.add_edge(START, "gate1")
    g.add_edge("gate1", END)
    built = g.compile(checkpointer=MemorySaver())
    cfg = {"configurable": {"thread_id": "no-services"}}
    result = built.invoke({"issue": "x", "status": "planning"}, cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate1"
    result = built.invoke(Command(resume={"action": "escalate", "note": None}), cfg)
    assert result["escalation"] == {"gate": "gate1", "previous": "plan"}
    assert result["status"] == "escalated"


def test_agent_error_marker_bails_a_waiting_stage():
    """The late report from an EARLIER stage's agent (its signal is keyed to
    the old stage key and would never be read): the thread-level marker is
    seen by the stage's ACTIVE wait — the current wait bails into the
    standard stage_error escalation carrying the agent's message (the same
    outcome as the in-wait error-signal path). Coverage limit: a marker
    landing BEFORE the stage's fresh send is consumed by that clear instead
    (test_stale_agent_error_cleared_by_a_fresh_send; ARCHITECTURE.md §6)."""
    services, mock, gh = mock_services()
    config = _minimal_config()
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "err-wait-1"}}

    def error_writer(sid, text):
        # The late report lands DURING the prompt (the marker is on file
        # before the wait starts) — and replaces the bus: the agent never
        # reports through the signal.
        services.store.put(
            tuple(services.events_ns) + ("err-wait-1",),
            "agent_error",
            {
                "message": "the recorded result is wrong",
                "kind": "blocked",
                "at": "2026-12-19T00:00:00+00:00",
            },
        )

    mock.on_prompt = error_writer
    result = g.invoke(_initial(), cfg)
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "plan"
    assert intr["reason"] == "stage_error"
    assert intr["error"] == "the recorded result is wrong"
    assert result["status"] == "escalated"


def test_agent_error_marker_bails_a_polling_wait():
    """The same bail on the POLLING floor (no event bus configured — the
    degradation path a Redis-less stack runs on): the marker check is on
    every poll iteration too, so a late report that landed while the prompt
    was in flight bails the wait into the standard AgentReportedError —
    message + kind intact (the event-driven wait's outcome, exactly)."""
    from plan_approve_build.nodes.agents import AgentReportedError, run_stage_agent

    services, mock, gh = mock_services()
    services.redis = None
    services.redis_url = None  # no bus -> the store-polling wait
    services.signal_poll_interval = 0.05

    def error_writer(sid, text):
        # The late report lands DURING the prompt (after the fresh-send
        # clear — the marker is on file before the wait starts) — and
        # replaces the bus: the agent never reports through the signal.
        services.store.put(
            tuple(services.events_ns) + ("err-poll-1",),
            "agent_error",
            {
                "message": "the recorded result is wrong",
                "kind": "blocked",
                "at": "2026-12-19T00:00:00+00:00",
            },
        )

    mock.on_prompt = error_writer
    with pytest.raises(AgentReportedError) as ei:
        run_stage_agent(
            {"sessions": {}},
            services,
            role="dev",
            stage_id="plan",
            prompt="PLANNING stage: write the plan",
            kind="plan",
            thread_id="err-poll-1",
        )
    assert ei.value.message == "the recorded result is wrong"
    assert ei.value.kind == "blocked"
    # Legacy marker without caller identity: the executing node remains the
    # escalation source.
    assert ei.value.source_stage_id is None
    assert ei.value.source_stage_key is None
    assert ei.value.session_id is None


def test_stale_agent_error_cleared_by_a_fresh_send():
    """The marker lifecycle: a late report that landed BEFORE the stage's
    fresh send is consumed by the clear — "continue" past the escalation IS
    the human's answer to the report, so the re-run must NOT re-bail. The
    agent's normal report completes the stage (gate1, not escalated).

    The clear cannot tell this human-answered case apart from a marker that
    landed before the fresh send in a gate-less chain (a late report from
    the previous stage): the SAME mechanism consumes it there and it
    reaches no wait — the coverage limit ARCHITECTURE.md §6 documents
    (an entry check that would close the gap was rejected on precedence:
    it would override a human gate APPROVE that raced the worker's tick)."""
    services, mock, gh = mock_services()
    services.store.put(
        tuple(services.events_ns) + ("stale-err",),
        "agent_error",
        {"message": "stale", "kind": "fatal", "at": "2026-12-19T00:00:00+00:00"},
    )
    config = _minimal_config()
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    result = g.invoke(_initial(), {"configurable": {"thread_id": "stale-err"}})
    assert result["__interrupt__"][0].value["kind"] == "gate1"
    assert result["status"] == "awaiting_gate"
    # The marker was consumed by the fresh send (deleted, not tombstoned).
    assert any(
        ns[-1] == "stale-err" and key == "agent_error"
        for ns, key in services.store.deleted
    )


# -- Shell stages: the halt watchdog (Stop/Delete on verify/deploy) --------------
# The session shell route BLOCKS on one POST (no client-side poll loop), so
# `run_stage_shell` watches the thread's halt marker with a daemon thread: on
# a halt it kills the session's running shells (the POST unwinds) and the
# stage re-raises after the command unwinds — Stop/Delete ends a shell stage
# at once instead of spinning to the command timeout. A fresh start consumes
# a stale marker (the agent stages' lifecycle); recovery keeps it.


def test_shell_stage_halt_watchdog_bails_mid_command():
    """Stop while a shell command runs: the watchdog sees the marker within
    one interval, kills the running shells, and the stage raises
    StageStopped (work_node maps it to the usual "stopped" escalation) — the
    command's eventual result never masks the halt."""
    import threading
    import time

    from plan_approve_build.nodes.agents import StageStopped, run_stage_shell

    services, mock, gh = mock_services()

    def handler(cmd, cwd):
        time.sleep(0.8)  # the POST blocks — the watchdog's window
        return (0, "done")

    mock.shell_handler = handler

    def halter():
        time.sleep(0.2)  # the stop lands WHILE the command runs
        services.store.put(
            tuple(services.events_ns) + ("tid-shell-halt",),
            "halt",
            {"status": "stopped", "at": "2026-12-14T00:00:00+00:00"},
        )

    t = threading.Thread(target=halter)
    t.start()
    with pytest.raises(StageStopped):
        run_stage_shell(
            {"sessions": {}},
            services,
            stage_id="verify",
            role="dev",
            command="make test",
            cwd="/repo/demo",
            timeout=30,
            thread_id="tid-shell-halt",
        )
    t.join()


def test_shell_stage_delete_watchdog_ends_the_run():
    """Delete while a shell command runs: the same watchdog and kill — but
    the stage raises ThreadDeleted (the run ends; no escalation: the thread
    is going away), not the command's result."""
    import threading
    import time

    from plan_approve_build.nodes.agents import ThreadDeleted, run_stage_shell

    services, mock, gh = mock_services()

    def handler(cmd, cwd):
        time.sleep(0.8)
        return (0, "done")

    mock.shell_handler = handler

    def deleter():
        time.sleep(0.2)
        services.store.put(
            tuple(services.events_ns) + ("tid-shell-del",),
            "halt",
            {"status": "deleted", "at": "2026-12-14T00:00:00+00:00"},
        )

    t = threading.Thread(target=deleter)
    t.start()
    with pytest.raises(ThreadDeleted):
        run_stage_shell(
            {"sessions": {}},
            services,
            stage_id="deploy",
            role="production",
            command="make ship",
            cwd="/repo/demo",
            timeout=30,
            thread_id="tid-shell-del",
        )
    t.join()


def test_shell_stage_fresh_start_clears_a_stale_halt():
    """The halt lifecycle on shell stages: a stale marker (a stop already
    answered — "continue") is consumed by the fresh start, and the command
    runs to completion instead of re-bailing. (Recovery KEEPS the marker: a
    stop during the outage still applies — the agent stages' contract.)"""
    from plan_approve_build.nodes.agents import run_stage_shell

    services, mock, gh = mock_services()
    services.store.put(
        tuple(services.events_ns) + ("tid-shell-stale",),
        "halt",
        {"status": "stopped", "at": "2026-12-14T00:00:00+00:00"},
    )

    def handler(cmd, cwd):
        return (0, "ok")

    mock.shell_handler = handler
    exit_code, _output, _updates = run_stage_shell(
        {"sessions": {}},
        services,
        stage_id="verify",
        role="dev",
        command="make test",
        cwd="/repo/demo",
        timeout=30,
        thread_id="tid-shell-stale",
    )
    assert exit_code == 0
    # The marker was CONSUMED by the fresh start (deleted, not tombstoned).
    assert any(
        ns[-1] == "tid-shell-stale" and key == "halt"
        for ns, key in services.store.deleted
    )


# --------------------------------------------------------------------------
# Crash recovery: a run that died mid-stage is re-enqueued by Aegra's lease
# reaper and the graph resumes at the last checkpoint — the node runs again
# and must RECOVER its in-flight OpenCode work (the session + the prompt/
# command it started) instead of starting it twice. The run_id (stable
# across the re-queue, new for a new run) + the store-side intent marker are
# the discriminator.
# --------------------------------------------------------------------------


def test_agent_stage_recovers_its_in_flight_run_after_a_restart():
    """A crash re-run (same run_id) of an agent stage whose prompt already
    landed picks the agent's result up from its SIGNAL — it never creates a
    new session and never sends the prompt twice."""
    from plan_approve_build.nodes.agents import run_stage_agent

    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    # The session the crashed run created — registered (the bus resolves the
    # report through it) and tracked before its wait, exactly as
    # run_stage_agent does (intent: run "run-1", prompt message "msg-1").
    client = services.client_for("dev")
    session_id = client.create_session(title="plan")
    store.put(
        services.mcp_registry_ns,
        session_id,
        {
            "session": session_id,
            "thread_id": "tid-crash",
            "stage_id": "plan",
            "stage_key": "plan",
            "kind": "plan",
            "role": "dev",
            "run_id": "run-1",
        },
    )
    client.send_prompt(session_id, "PLANNING stage: write the plan", message_id="msg-1")
    store.put(
        SESSIONS_NS + ("tid-crash",),
        "plan",
        {"session": session_id, "role": "dev", "run_id": "run-1", "message_id": "msg-1"},
    )

    state = {"sessions": {}}  # the crash never committed the session id
    text, _signal, updates = run_stage_agent(
        state,
        services,
        role="dev",
        stage_id="plan",
        prompt="PLANNING stage: write the plan",
        thread_id="tid-crash",
        run_id="run-1",
    )
    # Picked up the in-flight run's result from the OLD session's signal...
    assert updates["sessions"]["plan"] == session_id
    assert text  # the agent's report came back
    # ...without a second prompt: the session holds exactly the one.
    assert len(mock.prompts_for(session_id)) == 1
    # The intent was consumed (a later round of the run sends its own prompt).
    item = store.items.get((SESSIONS_NS + ("tid-crash",), "plan"))
    assert item == {"session": session_id, "role": "dev"}


def test_agent_stage_sends_fresh_when_the_prompt_never_landed():
    """The intent was written but the POST never landed (the crash hit
    between the two): the re-run's GET finds no message and sends the prompt
    fresh — in the RECOVERED session (no new session, no double work)."""
    from plan_approve_build.nodes.agents import run_stage_agent

    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    client = services.client_for("dev")
    session_id = client.create_session(title="plan")
    # The intent names a message that does NOT exist (the send never landed).
    store.put(
        SESSIONS_NS + ("tid-never",),
        "plan",
        {"session": session_id, "role": "dev", "run_id": "run-1", "message_id": "msg-ghost"},
    )

    _text, _outcome, updates = run_stage_agent(
        {"sessions": {}},
        services,
        role="dev",
        stage_id="plan",
        prompt="PLANNING stage: write the plan",
        thread_id="tid-never",
        run_id="run-1",
    )
    assert updates["sessions"]["plan"] == session_id  # the recovered session
    assert mock.prompts_for(session_id) == ["PLANNING stage: write the plan"]


def test_agent_stage_adopts_the_tracked_session_on_a_new_run():
    """A NEW run (different run_id) never RECOVERS the previous run's work —
    its stale intent marker is ignored (no in-flight pickup) — but it DOES
    adopt the session: retries always use the old session. A failed attempt's
    node never returned, so its session id only ever lived in the store
    tracking; the retry resumes it with the continuation prompt (the full
    template is never re-injected). The one intentional fresh start (an
    escalation `restart`) wipes the tracking first — see the companion test
    below."""
    from plan_approve_build.nodes.agents import run_stage_agent

    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    client = services.client_for("dev")
    old_session = client.create_session(title="plan")
    client.send_prompt(old_session, "PLANNING stage: round 1", message_id="msg-1")
    store.put(
        SESSIONS_NS + ("tid-stale",),
        "plan",
        {"session": old_session, "role": "dev", "run_id": "run-OLD", "message_id": "msg-1"},
    )

    _text, _outcome, updates = run_stage_agent(
        {"sessions": {}},
        services,
        role="dev",
        stage_id="plan",
        prompt="PLANNING stage: round 1",
        retry_prompt="CONTINUE: the plan was sent back",
        thread_id="tid-stale",
        run_id="run-NEW",
    )
    # The OLD session is adopted (retries always use the old session) ...
    assert updates["sessions"]["plan"] == old_session
    # ... with the CONTINUATION — the stale intent was not recovered (its
    # prompt was not re-picked-up), the new run sent its own: the session
    # holds the round-1 prompt + this run's continuation, and the old run's
    # prompt was never re-sent a second time.
    assert mock.prompts_for(old_session) == [
        "PLANNING stage: round 1",
        "CONTINUE: the plan was sent back",
    ]
    # The adopted session is interrupted best-effort first (a dead run's
    # agent generation may still be in flight — the interrupt is a no-op on
    # a completed session).
    assert old_session in mock.interrupts


def test_agent_stage_starts_fresh_once_the_tracking_is_cleared():
    """The restart contract's other half: ``clear_tracked_sessions`` wipes
    the trail, so the next run creates a genuinely FRESH session and gets
    the FULL prompt (never the continuation) — a restart is a fresh start,
    not a retry."""
    from plan_approve_build.nodes.agents import (
        clear_tracked_sessions,
        run_stage_agent,
    )

    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    client = services.client_for("dev")
    old_session = client.create_session(title="plan")
    client.send_prompt(old_session, "PLANNING stage: round 1", message_id="msg-1")
    store.put(
        SESSIONS_NS + ("tid-stale",),
        "plan",
        {"session": old_session, "role": "dev", "run_id": "run-OLD", "message_id": "msg-1"},
    )

    clear_tracked_sessions(services, "tid-stale")
    _text, _outcome, updates = run_stage_agent(
        {"sessions": {}},
        services,
        role="dev",
        stage_id="plan",
        prompt="PLANNING stage: round 1",
        retry_prompt="CONTINUE: the plan was sent back",
        thread_id="tid-stale",
        run_id="run-NEW",
    )
    new_session = updates["sessions"]["plan"]
    assert new_session != old_session  # a FRESH session — the trail is wiped
    # The old session was left alone; the new one got the FULL prompt.
    assert len(mock.prompts_for(old_session)) == 1
    assert mock.prompts_for(new_session) == ["PLANNING stage: round 1"]


def test_agent_stage_adopts_the_tracked_session_with_no_run_id():
    """The bare/local path (no ``run_id`` at all — a plain re-invocation):
    the store tracking still feeds the retry adoption. A node re-run this
    way with the session only in the store resumes it with the continuation
    (retries always use the old session)."""
    from plan_approve_build.nodes.agents import run_stage_agent

    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    client = services.client_for("dev")
    old_session = client.create_session(title="implement")
    client.send_prompt(old_session, "IMPLEMENTATION stage: round 1", message_id="msg-1")
    store.put(
        SESSIONS_NS + ("tid-bare",),
        "implement",
        {"session": old_session, "role": "dev"},
    )

    _text, _outcome, updates = run_stage_agent(
        {"sessions": {}},
        services,
        role="dev",
        stage_id="implement",
        prompt="IMPLEMENTATION stage: round 1",
        retry_prompt="CONTINUE: your implementation was sent back",
        thread_id="tid-bare",
    )
    assert updates["sessions"]["implement"] == old_session  # adopted, not fresh
    assert mock.prompts_for(old_session) == [
        "IMPLEMENTATION stage: round 1",
        "CONTINUE: your implementation was sent back",
    ]


def test_agent_stage_falls_back_to_a_fresh_session_when_adopting_a_dead_one():
    """An ADOPTED session gone server-side (404) falls back to fresh
    creation — the same guard the crash-recovery path has, so a deleted
    session never loops on 404 sends."""
    from plan_approve_build.nodes.agents import run_stage_agent

    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    client = services.client_for("dev")
    dead_session = client.create_session(title="plan")
    client.delete_session(dead_session)
    store.put(
        SESSIONS_NS + ("tid-adopt-dead",),
        "plan",
        {"session": dead_session, "role": "dev"},
    )

    _text, _outcome, updates = run_stage_agent(
        {"sessions": {}},
        services,
        role="dev",
        stage_id="plan",
        prompt="PLANNING stage: write the plan",
        retry_prompt="CONTINUE: the plan was sent back",
        thread_id="tid-adopt-dead",
    )
    session_id = updates["sessions"]["plan"]
    assert session_id != dead_session  # a FRESH session
    assert mock.prompts_for(session_id) == ["PLANNING stage: write the plan"]


def test_agent_stage_recreates_an_adopted_session_on_a_model_change():
    """A model change on an ADOPTED session behaves like a resumed one: the
    session is recreated on the new model and gets the FULL prompt (the new
    session would have no context)."""
    from plan_approve_build.nodes.agents import run_stage_agent

    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    client = services.client_for("dev")
    old_session = client.create_session(title="plan")  # no model pinned
    client.send_prompt(old_session, "PLANNING stage: round 1", message_id="msg-1")
    store.put(
        SESSIONS_NS + ("tid-adopt-model",),
        "plan",
        {"session": old_session, "role": "dev"},
    )

    _text, _outcome, updates = run_stage_agent(
        {"sessions": {}},
        services,
        role="dev",
        stage_id="plan",
        prompt="PLANNING stage: write the plan",
        retry_prompt="CONTINUE: the plan was sent back",
        model="anthropic/claude-sonnet-4-5",
        thread_id="tid-adopt-model",
    )
    new_session = updates["sessions"]["plan"]
    assert new_session != old_session  # recreated on the new model
    assert old_session not in mock.sessions  # the stale-model session was deleted
    assert mock.sessions[new_session]["model"] == {
        "providerID": "anthropic",
        "id": "claude-sonnet-4-5",
    }
    # The fresh session gets the FULL prompt, never the continuation.
    assert mock.prompts_for(new_session) == ["PLANNING stage: write the plan"]


def test_agent_stage_recovers_a_session_gone_from_the_server():
    """The tracked session was DELETED server-side: the recovery forgets it
    and creates a fresh session instead of sending into a 404 (which would
    escalate in a loop — every continue recovering the same dead id)."""
    from plan_approve_build.nodes.agents import run_stage_agent

    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    client = services.client_for("dev")
    dead_session = client.create_session(title="plan")
    client.delete_session(dead_session)
    store.put(
        SESSIONS_NS + ("tid-gone",),
        "plan",
        {"session": dead_session, "role": "dev", "run_id": "run-1", "message_id": "msg-1"},
    )

    _text, _outcome, updates = run_stage_agent(
        {"sessions": {}},
        services,
        role="dev",
        stage_id="plan",
        prompt="PLANNING stage: write the plan",
        thread_id="tid-gone",
        run_id="run-1",
    )
    session_id = updates["sessions"]["plan"]
    assert session_id != dead_session  # a FRESH session
    assert len(mock.prompts_for(session_id)) == 1  # the prompt went there


def test_shell_stage_recovers_a_completed_command_without_rerunning():
    """The self-deploy case: the command FINISHED during the outage (the
    deploy recreated the orchestrator's own container mid-command). The
    crash re-run (same run_id) recovers the result — exit 0 + the full
    output — and the command never runs a second time."""
    from plan_approve_build.nodes.agents import run_stage_shell

    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    client = services.client_for("production")
    session_id = client.create_session(title="deploy", directory="/repo/demo")
    client.run_session_shell_command(
        session_id, "docker compose up -d --build", cwd="/repo/demo", message_id="msg-1"
    )
    store.put(
        SESSIONS_NS + ("tid-deploy",),
        "deploy",
        {"session": session_id, "role": "production", "run_id": "run-1", "message_id": "msg-1"},
    )

    exit_code, output, updates = run_stage_shell(
        {"sessions": {}},
        services,
        stage_id="deploy",
        role="production",
        command="docker compose up -d --build",
        cwd="/repo/demo",
        timeout=30,
        thread_id="tid-deploy",
        run_id="run-1",
    )
    assert exit_code == 0
    assert output  # the command's output came back
    assert updates["sessions"]["deploy"] == session_id
    # NO second execution: the command ran exactly once (the setup's POST).
    ran = [s for s in mock.shells.values() if s.get("command") == "docker compose up -d --build"]
    assert len(ran) == 1
    # The intent was consumed.
    item = store.items.get((SESSIONS_NS + ("tid-deploy",), "deploy"))
    assert item == {"session": session_id, "role": "production"}


def test_shell_stage_waits_out_a_command_still_running_after_a_restart():
    """The crash was SHORT: the command is STILL RUNNING when the re-run
    recovers — the re-run polls the shell message to completion instead of
    starting the command twice, and the result is the command's own."""
    import threading
    import time

    from plan_approve_build.nodes.agents import run_stage_shell

    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    client = services.client_for("production")
    session_id = client.create_session(title="deploy", directory="/repo/demo")
    client.run_session_shell_command(session_id, "make ship", cwd="/repo/demo", message_id="msg-1")
    # Flip the command to RUNNING (the mock's shells exit at once) — the
    # re-run will find it mid-flight.
    shid = next(k for k, s in mock.shells.items() if s.get("command") == "make ship")
    message = next(m for m in mock.shell_messages.values() if m["shellID"] == shid)
    message["status"] = "running"
    store.put(
        SESSIONS_NS + ("tid-run",),
        "deploy",
        {"session": session_id, "role": "production", "run_id": "run-1", "message_id": "msg-1"},
    )

    result: dict = {}

    def recover():
        result["out"] = run_stage_shell(
            {"sessions": {}},
            services,
            stage_id="deploy",
            role="production",
            command="make ship",
            cwd="/repo/demo",
            timeout=30,
            thread_id="tid-run",
            run_id="run-1",
        )

    t = threading.Thread(target=recover)
    t.start()
    time.sleep(1.2)  # the poller (0.5s interval) is mid-loop
    message["status"] = "exited"  # the command finishes during the wait
    t.join(timeout=15)
    assert not t.is_alive()
    exit_code, output, updates = result["out"]
    assert exit_code == 0
    assert output
    assert updates["sessions"]["deploy"] == session_id
    # The command ran exactly ONCE — the recovery polled, it did not re-run.
    ran = [s for s in mock.shells.values() if s.get("command") == "make ship"]
    assert len(ran) == 1


def test_shell_stage_adopts_the_tracked_session_on_a_new_run():
    """A NEW run never recovers the previous run's command (its stale intent
    marker is ignored — the command is NOT read back), but it DOES adopt the
    session: retries always use the old session, so every round of the shell
    stage keeps accumulating in ONE session (the UI continuity the resume
    model is about). The one intentional fresh start (an escalation
    `restart`) wipes the tracking first — see the companion test below."""
    from plan_approve_build.nodes.agents import run_stage_shell

    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    client = services.client_for("dev")
    old_session = client.create_session(title="verify", directory="/repo/demo")
    client.run_session_shell_command(old_session, "make test", cwd="/repo/demo", message_id="msg-1")
    store.put(
        SESSIONS_NS + ("tid-stale",),
        "verify",
        {"session": old_session, "role": "dev", "run_id": "run-OLD", "message_id": "msg-1"},
    )

    exit_code, _output, updates = run_stage_shell(
        {"sessions": {}},
        services,
        stage_id="verify",
        role="dev",
        command="make test",
        cwd="/repo/demo",
        timeout=30,
        thread_id="tid-stale",
        run_id="run-NEW",
    )
    assert exit_code == 0
    # The OLD session is adopted — the retry's command runs THERE ...
    assert updates["sessions"]["verify"] == old_session
    # ... and the command ran twice overall: the old session's setup + this
    # run's (the stale intent was not recovered — no read-back of msg-1).
    ran = [s for s in mock.shells.values() if s.get("command") == "make test"]
    assert len(ran) == 2
    assert ran[-1].get("session") == old_session


def test_shell_stage_starts_fresh_once_the_tracking_is_cleared():
    """The restart contract's shell half: after ``clear_tracked_sessions``
    wipes the trail, the next run starts its OWN session."""
    from plan_approve_build.nodes.agents import (
        clear_tracked_sessions,
        run_stage_shell,
    )

    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    client = services.client_for("dev")
    old_session = client.create_session(title="verify", directory="/repo/demo")
    client.run_session_shell_command(old_session, "make test", cwd="/repo/demo", message_id="msg-1")
    store.put(
        SESSIONS_NS + ("tid-stale",),
        "verify",
        {"session": old_session, "role": "dev", "run_id": "run-OLD", "message_id": "msg-1"},
    )

    clear_tracked_sessions(services, "tid-stale")
    exit_code, _output, updates = run_stage_shell(
        {"sessions": {}},
        services,
        stage_id="verify",
        role="dev",
        command="make test",
        cwd="/repo/demo",
        timeout=30,
        thread_id="tid-stale",
        run_id="run-NEW",
    )
    assert exit_code == 0
    new_session = updates["sessions"]["verify"]
    assert new_session != old_session  # a FRESH session — the trail is wiped
    ran = [s for s in mock.shells.values() if s.get("command") == "make test"]
    assert len(ran) == 2
    assert ran[-1].get("session") == new_session


def test_agent_stage_recovers_later_round_work_with_the_session_in_state():
    """Round 2+ of the SAME run: the session is in state (an earlier round
    committed it), but THIS run's prompt is in flight — a crash re-run
    recovers it (wait for the signal), never re-sending the prompt."""
    from plan_approve_build.nodes.agents import run_stage_agent

    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    client = services.client_for("dev")
    session_id = client.create_session(title="implement")
    # The crashed run had registered the session (the bus resolves its
    # reports through the registry) BEFORE the prompts landed.
    store.put(
        services.mcp_registry_ns,
        session_id,
        {
            "session": session_id,
            "thread_id": "tid-round2",
            "stage_id": "implement",
            "stage_key": "implement",
            "kind": "implement",
            "role": "dev",
            "run_id": "run-1",
        },
    )
    client.send_prompt(session_id, "IMPLEMENTATION stage: round 1", message_id="msg-r1")
    # Round 2's prompt landed and is in flight; the intent marker names it.
    client.send_prompt(session_id, "CONTINUE: round 2", message_id="msg-r2")
    store.put(
        SESSIONS_NS + ("tid-round2",),
        "implement",
        {"session": session_id, "role": "dev", "run_id": "run-1", "message_id": "msg-r2"},
    )
    state = {"sessions": {"implement": session_id}}  # round 1 committed it

    text, _signal, updates = run_stage_agent(
        state,
        services,
        role="dev",
        stage_id="implement",
        prompt="IMPLEMENTATION stage: round 1",
        retry_prompt="CONTINUE: round 2",
        thread_id="tid-round2",
        run_id="run-1",
    )
    assert updates["sessions"]["implement"] == session_id
    # Round 2's prompt was NOT re-sent: exactly the two prompts (r1 + r2).
    assert len(mock.prompts_for(session_id)) == 2
    assert text  # the recovered run's signal came back


def test_shell_stage_recovers_later_round_work_with_the_session_in_state():
    """Same for a shell stage: round 2's command FINISHED during the outage
    (the marker names it) — the re-run reads the result back instead of
    running a third time."""
    from plan_approve_build.nodes.agents import run_stage_shell

    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    client = services.client_for("dev")
    session_id = client.create_session(title="verify", directory="/repo/demo")
    client.run_session_shell_command(session_id, "make test", cwd="/repo/demo", message_id="msg-r1")
    # Round 2's command ran and finished (exit 0); the intent names it.
    client.run_session_shell_command(session_id, "make test", cwd="/repo/demo", message_id="msg-r2")
    store.put(
        SESSIONS_NS + ("tid-round2",),
        "verify",
        {"session": session_id, "role": "dev", "run_id": "run-1", "message_id": "msg-r2"},
    )
    state = {"sessions": {"verify": session_id}}

    exit_code, output, updates = run_stage_shell(
        state,
        services,
        stage_id="verify",
        role="dev",
        command="make test",
        cwd="/repo/demo",
        timeout=30,
        thread_id="tid-round2",
        run_id="run-1",
    )
    assert exit_code == 0
    assert output
    assert updates["sessions"]["verify"] == session_id
    # The command ran exactly twice (r1 + r2 setups) — NOT a third time.
    ran = [s for s in mock.shells.values() if s.get("command") == "make test"]
    assert len(ran) == 2


def test_shell_stage_intent_is_consumed_for_later_rounds():
    """Defense in depth: a completed run consumes its intent marker — even
    if a later visit of the SAME run finds no session in state, it runs the
    command fresh instead of recovering the finished one."""
    from plan_approve_build.nodes.agents import run_stage_shell

    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    state: dict = {"sessions": {}}
    for _ in range(2):
        exit_code, _output, updates = run_stage_shell(
            state,
            services,
            stage_id="verify",
            role="dev",
            command="make test",
            cwd="/repo/demo",
            timeout=30,
            thread_id="tid-rounds",
            run_id="run-1",
        )
        assert exit_code == 0
        state = {"sessions": {}}  # deliberately WITHOUT the session (crash-like)
    # Both visits ran the command (the first run's result was not recovered
    # by the second — the marker was consumed).
    ran = [s for s in mock.shells.values() if s.get("command") == "make test"]
    assert len(ran) == 2


def test_full_flow_stays_coherent_with_a_run_id():
    """The production path: Aegra puts run_id in the node config — the whole
    pipeline runs with the intent markers active (written before the work,
    consumed after) and lands at gate with the tracking item clean."""
    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    graph = build_graph(checkpointer=MemorySaver(), config=_minimal_config(), services=services)
    cfg = {"configurable": {"thread_id": "run-id-flow", "run_id": "run-42"}}
    result = graph.invoke(_initial(), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate1"
    item = store.items.get((SESSIONS_NS + ("run-id-flow",), "plan"))
    assert item == {"session": result["sessions"]["plan"], "role": "dev"}
    result = graph.invoke(_approve(), cfg)
    assert result["status"] == "done"


# --------------------------------------------------------------------------
# Deploy sync: the deploy ships the target branch's latest code — fetch +
# fast-forward BEFORE the command (a diverged checkout escalates; a non-git
# cwd is skipped).
# --------------------------------------------------------------------------


def test_deploy_syncs_the_checkout_to_the_target_branch_before_running():
    """fetch origin -> checkout the target -> fast-forward -> THEN the
    deploy command: the checkout may trail the just-merged PR, and the
    deploy must not ship stale code."""
    services, mock, gh = mock_services()
    mock.remote_branches.add("main")
    seen: list[str] = []

    def handler(cmd, cwd):
        if cmd and cmd.strip():
            seen.append(cmd.strip())
        return mock.default_shell(cmd, cwd)

    mock.shell_handler = handler
    graph = build_graph(
        checkpointer=MemorySaver(),
        config=PipelineConfig.model_validate(
            {"name": "c", "stages": [{"id": "deploy", "kind": "deploy"}]}
        ),
        services=services,
    )
    result = graph.invoke(
        {**_initial(), "target_branch": "main"},
        {"configurable": {"thread_id": "sync-1"}},
    )
    assert result["status"] == "done"
    fetch_i = next(i for i, c in enumerate(seen) if c.startswith("git fetch"))
    merge_i = next(i for i, c in enumerate(seen) if c == "git merge --ff-only origin/main")
    deploy_i = next(i for i, c in enumerate(seen) if c == result["deploy_command"])
    assert fetch_i < merge_i < deploy_i
    # The checkout landed on the target branch (the postcondition).
    assert mock.worktree_branches.get("/repo/demo") == "main"


def test_deploy_diverged_checkout_escalates_instead_of_merging():
    """A diverged/dirty deploy checkout FAILS LOUDLY (escalation) — the
    deploy never silently merges or resets a human's checkout."""
    services, mock, gh = mock_services()
    mock.remote_branches.add("main")

    def handler(cmd, cwd):
        if (cmd or "").startswith("git merge --ff-only"):
            return (1, "fatal: Not possible to fast-forward, aborting")
        return mock.default_shell(cmd, cwd)

    mock.shell_handler = handler
    graph = build_graph(
        checkpointer=MemorySaver(),
        config=PipelineConfig.model_validate(
            {"name": "c", "stages": [{"id": "deploy", "kind": "deploy"}]}
        ),
        services=services,
    )
    result = graph.invoke(
        {**_initial(), "target_branch": "main"},
        {"configurable": {"thread_id": "sync-2"}},
    )
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "deploy"
    assert "diverged" in (intr.get("error") or "")
    # The deploy command never ran.
    assert result.get("deploy_output") is None


def test_deploy_skips_the_sync_for_a_non_git_cwd():
    """An explicit work.cwd that is not a git repo is skipped (the deploy
    command handles its own checkout) — no fetch, the command still runs."""
    services, mock, gh = mock_services()
    seen: list[str] = []

    def handler(cmd, cwd):
        if cmd and cmd.strip():
            seen.append(cmd.strip())
        if (cmd or "").startswith("git rev-parse --is-inside-work-tree") and cwd == "/repo/deploy-scripts":
            return (128, "fatal: not a git repository")
        return mock.default_shell(cmd, cwd)

    mock.shell_handler = handler
    graph = build_graph(
        checkpointer=MemorySaver(),
        config=PipelineConfig.model_validate(
            {
                "name": "c",
                "stages": [
                    {"id": "deploy", "kind": "deploy", "work": {"cwd": "/repo/deploy-scripts"}}
                ],
            }
        ),
        services=services,
    )
    result = graph.invoke(_initial(), {"configurable": {"thread_id": "sync-3"}})
    assert result["status"] == "done"
    assert not any(c.startswith("git fetch") for c in seen)
    assert result["deploy_command"] in seen
    session_id = result["sessions"]["deploy"]
    assert mock.sessions[session_id]["directory"] == "/repo/deploy-scripts"


# --------------------------------------------------------------------------
# Release-flow crash recovery: an already-merged PR is the merged outcome
# (never merged twice); an already-opened PR is reused (never duplicated).
# --------------------------------------------------------------------------


def test_merge_node_accepts_an_already_merged_pr():
    """The merge LANDED before the node committed — the re-enqueued run
    reaches the merge node again; the already-merged PR is reported as the
    merged outcome instead of being merged a second time (a GitHub 405)."""
    from plan_approve_build.nodes.merge import make_merge_node

    services, mock, gh = mock_services()
    pull = gh.add_pull(1, "octo:issue/x")
    pull["state"] = "merged"
    pull["merged"] = True
    node = make_merge_node(services, "pr", 3)
    result = node.invoke({"pr_number": 1, "repo": "demo", "gate": {"action": "merge"}}, {})
    assert result["merge_outcome"] == "merged"
    assert gh.merged == []  # no second merge call


def test_pr_node_reuses_an_existing_open_pr():
    """The PR was OPENED before the node committed — the re-run finds the
    open PR for the branch and reuses it instead of failing on GitHub's
    duplicate-PR 422."""
    services, mock, gh = mock_services()
    branch = _branch("pr-reuse")
    existing = gh.add_pull(7, f"octo:{branch}")
    existing["state"] = "open"
    config = PipelineConfig.model_validate(
        {
            "name": "c",
            "stages": [{"id": "pr", "kind": "pr"}, {"id": "gate1", "kind": "gate"}],
        }
    )
    graph = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    result = graph.invoke(
        {**_initial(), "branch": branch}, {"configurable": {"thread_id": "pr-reuse"}}
    )
    assert result["__interrupt__"][0].value["kind"] == "gate1"
    assert result["pr_number"] == 7
    assert len(gh.create_calls) == 0  # no duplicate PR created


def test_worktree_branch_naming_is_deterministic():
    """The branch name is deterministic: ``issue/<slug>-<number>`` — the
    ``issue/`` namespace + the title's slug + the issue number (the thread's
    numeric id). Two issues with the SAME title get DIFFERENT names (the
    numbers differ) — no collision machinery is needed."""
    services, mock, gh = mock_services()
    graph = build_graph(checkpointer=MemorySaver(), config=_minimal_config(), services=services)

    result = graph.invoke(
        {**_initial(), "title": "Add rate limiting"},
        {"configurable": {"thread_id": "7"}},
    )
    assert result["branch"] == "issue/add-rate-limiting-7"
    assert result["worktree"] == "/wt/0"

    # Second issue, same title, different number: a DIFFERENT branch (no
    # collision fallback — the issue number makes the name unique).
    result2 = graph.invoke(
        {**_initial(), "title": "Add rate limiting"},
        {"configurable": {"thread_id": "8"}},
    )
    assert result2["branch"] == "issue/add-rate-limiting-8"
    assert result2["branch"] != result["branch"]
    assert result2["worktree"] == "/wt/1"


def test_untitled_issue_falls_back_to_the_issue_slug():
    """An untitled issue (no title, empty body) falls back to the ``issue``
    slug — the branch still sits under the ``issue/`` namespace
    (``issue/issue-<number>``); cosmetic, but the shape is pinned."""
    assert issue_branch_name("", "", "30") == "issue/issue-30"


def test_worktree_directory_name_is_flat_on_both_provisioning_paths():
    """The issue branch lives under ``issue/``, but the worktree DIRECTORY
    never carries the slash: both provisioning paths name it with the branch
    name's slashes flattened (:func:`worktree_dir_name` —
    ``issue-<slug>-<number>``). A slashed directory name would NEST under the
    workspace root on the real OpenCode server (it joins directory + name),
    diverging from the shell fallback's flat shape — the identity must be ONE
    consistent shape on both paths."""
    # The dev role through the graph (the worktree API path).
    services, mock, gh = mock_services()
    graph = build_graph(checkpointer=MemorySaver(), config=_minimal_config(), services=services)
    result = graph.invoke(
        {**_initial(), "title": "Add rate limiting"},
        {"configurable": {"thread_id": "31"}},
    )
    assert result["branch"] == "issue/add-rate-limiting-31"
    # The worktree API was asked for the FLAT directory name — the branch
    # with the slash flattened, NEVER the branch itself.
    assert mock.worktree_names == ["issue-add-rate-limiting-31"]

    # The test role: the same flat identity for its own worktree.
    services2, mock2, _ = mock_services()
    updates = ensure_worktree(
        {
            "repo": "demo",
            "branch": "issue/add-rate-limiting-31",
            "base_branch": "main",
            "target_branch": "main",
        },
        services2,
        role="test",
        thread_id="31",
        title="Add rate limiting",
        issue=ISSUE,
    )
    assert updates["test_worktree"]
    assert mock2.worktree_names == ["issue-add-rate-limiting-31"]


def test_test_role_reuses_the_worktree_by_flat_directory_name():
    """The test-role idempotency lookup matches the provisioned directory by
    its FLAT name (the branch with the slash flattened): the API path's
    directory (last segment ``issue-<slug>-<number>``) AND the shell
    fallback's (``<repo>--issue-<slug>-<number>``). A re-run whose state lost
    the worktree field REUSES it instead of cutting a duplicate — the branch
    itself (with the slash) matches NEITHER shape, so the lookup argument is
    the flattened name."""
    branch = "issue/add-rate-limiting-31"
    flat = "issue-add-rate-limiting-31"

    # The API shape: a directory whose LAST segment is the flat name, sitting
    # on the local default branch (the agent checks the issue branch out
    # itself — the branch match must miss it).
    services, mock, gh = mock_services()
    api_dir = f"/srv/wt/{flat}"
    mock.worktrees.append(api_dir)
    mock.worktree_branches[api_dir] = "main"
    updates = ensure_worktree(
        {"repo": "demo", "branch": branch, "base_branch": "main", "target_branch": "main"},
        services,
        role="test",
        thread_id="31",
        title="Add rate limiting",
        issue=ISSUE,
    )
    assert updates["test_worktree"] == api_dir  # reused, not re-cut
    assert mock.worktree_names == []  # no create_worktree call

    # The shell-fallback shape: the repo-prefixed directory.
    services2, mock2, _ = mock_services()
    shell_dir = f"/srv/wt/.worktrees/demo--{flat}"
    mock2.worktrees.append(shell_dir)
    mock2.worktree_branches[shell_dir] = "main"
    updates2 = ensure_worktree(
        {"repo": "demo", "branch": branch, "base_branch": "main", "target_branch": "main"},
        services2,
        role="test",
        thread_id="31",
        title="Add rate limiting",
        issue=ISSUE,
    )
    assert updates2["test_worktree"] == shell_dir
    assert mock2.worktree_names == []


def test_fence_pins_the_slashed_issue_branch():
    """The permission fence interpolates ``state.branch`` into its push
    patterns — under the ``issue/<slug>-<number>`` naming the branch carries
    a slash: the allow patterns are built with it as a LITERAL (the slash
    changes nothing in the rule shape), the catch-all push deny still
    precedes them (last match wins), and pr keeps its ``gh`` allowance."""
    from plan_approve_build.nodes.agents import permissions_for

    branch = "issue/add-rate-limiting-31"
    rules = permissions_for("test", branch)
    resources = [(r["resource"], r["effect"]) for r in rules]
    assert ("git push origin " + branch, "allow") in resources
    assert ("git push origin " + branch + " *", "allow") in resources
    assert ("git push -u origin " + branch, "allow") in resources
    assert ("git push --force-with-lease origin " + branch, "allow") in resources
    assert ("git push --force-with-lease origin " + branch + " *", "allow") in resources
    # Ordering: the catch-all deny MUST precede the branch allows.
    order = [r["resource"] for r in rules]
    assert order.index("git push *") < order.index(f"git push origin {branch}")
    # tier 3: the same branch allows + gh.
    pr_rules = permissions_for("pr", branch)
    pr_pairs = {(r["resource"], r["effect"]) for r in pr_rules}
    assert ("git push origin " + branch, "allow") in pr_pairs
    assert ("gh *", "allow") in pr_pairs


def test_test_prompt_checkout_command_survives_the_slash():
    """The TEST prompt's git block interpolates the branch into real git
    commands (``git checkout -B <branch> origin/<branch>``, ``git cherry
    origin/<branch>``) — under the ``issue/`` naming the slash must land in
    the commands VERBATIM (valid git syntax, no quoting/escaping artifacts)."""
    from plan_approve_build.nodes import prompts

    branch = issue_branch_name(ISSUE, ISSUE, "7")
    assert branch == "issue/add-rate-limiting-to-api-build-7"
    text = prompts.render(
        None,
        prompts.TEST,
        issue="I",
        plan="P",
        implement_summary="S",
        branch=branch,
        base="main",
        command_section="",
        ci_evidence_section="",
        feedback_section="",
        previous_failures_section="",
    )
    assert f"git checkout -B {branch} origin/{branch}" in text
    assert f"git cherry origin/{branch}" in text


# --------------------------------------------------------------------------
# Deterministic-name self-heal + cancel branch-family sweep: a re-run of the
# same issue RESETS its own branch to the base (never collides); cancel sweeps
# the issue's LEGACY branch family.
# --------------------------------------------------------------------------


def test_existing_branch_name_self_heals_with_a_reset():
    """The issue's deterministic branch name already exists locally (a leftover
    of earlier runs of the SAME issue — a restart whose cleanup missed it):
    the selection self-heals instead of raising — the branch is RESET to the
    start ref (``git branch -f``) and re-pushed clean, so the run converges on
    the one branch at the base."""
    services, mock, gh = mock_services()
    graph = build_graph(
        checkpointer=MemorySaver(), config=_minimal_config(), services=services
    )
    # Seed the issue's OWN deterministic branch as an existing leftover (an
    # earlier run of thread crash-1). It is NOT in ``mock.branches``: a
    # show-ref interceptor reports it as an existing ref, so the branch-
    # presence assertion below can only pass if the ``git branch -f`` RESET
    # handler adds it — the assertion exercises the handler, not the seed.
    branch = issue_branch_name("Add rate limiting", ISSUE, "crash-1")
    assert branch == "issue/add-rate-limiting-crash1"

    def handler(cmd, cwd):
        c = (cmd or "").strip()
        if c.startswith("git show-ref") and c.endswith(f"refs/heads/{branch}"):
            return (0, "")  # the leftover ref: exists, not in mock.branches
        return mock.default_shell(c, cwd)

    mock.shell_handler = handler

    result = graph.invoke(
        {**_initial(), "title": "Add rate limiting"},
        {"configurable": {"thread_id": "crash-1"}},
    )
    # No RuntimeError: the run pauses at gate1 on the issue's branch.
    assert result["__interrupt__"][0].value["kind"] == "gate1"
    assert result["branch"] == branch
    # The branch was reset to the base and re-pushed (the refspec push form
    # the test stage fetches back). The start ref is the STRICT origin form
    # (the issue's base branch, normalized — issue_start_ref verifies
    # origin/<base> and never falls back to the local ref).
    assert any(
        s["command"] == f"git branch -f {branch} origin/main"
        for s in mock.shells.values()
    )
    # branch is in mock.branches ONLY because the reset handler added it.
    assert branch in mock.branches and branch in mock.remote_branches


def test_cancel_sweeps_the_leftover_branch_family():
    """Cancel while ``state.branch`` is set and a LEGACY suffixed leftover
    exists: the cleanup sweeps BOTH family members (the extra_branches sweep).
    (Restart no longer sweeps — it resets the workspace in place — so the
    family sweep lives on the cancel terminal only.)"""
    # The id keeps its "_" in the LEGACY candidate derivation (dashes only
    # are stripped) but NOT in the canonical ``issue/<slug>-<number>`` one —
    # so the two DIVERGE. Under the canonical naming a suffixed candidate
    # may COINCIDE with ``state.branch`` for a typical id (the same thread
    # produces the same name) — the ``!= state.branch`` guard is what keeps
    # the sweep honest then; here it diverges, so the sweep is exercised
    # as a real leftover BEYOND state.branch.
    graph, cfg, mock, gh = _new_graph("cancel_fam")
    result = graph.invoke(_initial(), cfg)  # branch set, worktree /wt/0
    branch = result["branch"]
    # A LEGACY leftover from earlier runs of THIS thread (the suffix hashes
    # the id) — the old ``issue/<slug>`` naming.
    leftover = issue_branch_candidates("", ISSUE, "cancel_fam")[1]
    assert leftover != branch
    mock.branches.add(leftover)

    graph.invoke(Command(resume={"action": "escalate", "note": None}), cfg)
    result = graph.invoke(Command(resume={"action": "cancel"}), cfg)
    assert result["status"] == "cancelled"
    # Both family members went ...
    assert branch in mock.removed_branches
    assert leftover in mock.removed_branches
    # ... and the issue's branch is gone from origin too.
    assert branch not in mock.remote_branches
    esc = [e for e in result["timeline"] if e["node"] == "escalated"]
    assert "removed" in esc[-1]["delta"]["branches"]


def test_held_branch_is_reused_not_reset():
    """The issue's branch name already exists AND a worktree holds it (an
    earlier attempt of the SAME issue whose state never committed — the node
    failed before returning): the branch + worktree are REUSED (the resume
    model), never reset — git refuses a force-update of a checked-out branch,
    and the work is this issue's. The run proceeds (no wedge, no loud reset
    failure)."""
    services, mock, gh = mock_services()
    graph = build_graph(
        checkpointer=MemorySaver(), config=_minimal_config(), services=services
    )
    branch = issue_branch_name("Add rate limiting", ISSUE, "stuck-1")
    mock.branches.add(branch)
    # A worktree holds the branch — registered in BOTH the API list and the
    # shell listing so _find_worktree and _branch_held_by_worktree see it.
    mock.worktrees.append("/wt/9")
    mock.worktree_branches["/wt/9"] = branch

    result = graph.invoke(
        {**_initial(), "title": "Add rate limiting"},
        {"configurable": {"thread_id": "stuck-1"}},
    )
    # The run PROCEEDS to gate1 on the reused branch (no reset, no failure).
    assert result["__interrupt__"][0].value["kind"] == "gate1"
    assert result["branch"] == branch
    assert result["worktree"] == "/wt/9"  # the holding worktree was reused
    # No reset was attempted (the branch was held -> reuse, not self-heal).
    assert not any(c.startswith(f"git branch -f {branch}") for c in _commands(mock))


def test_restart_reset_failure_is_best_effort():
    """A workspace reset failure during a restart never blocks it: the restart
    still proceeds and the failure rides the timeline's workspace outcome."""
    graph, cfg, mock, gh = _new_graph("restart-reset-fail")
    graph.invoke(_initial(), cfg)
    branch = graph.get_state(cfg).values["branch"]
    graph.invoke(Command(resume={"action": "escalate", "note": None}), cfg)
    # Make the hard reset fail (the worktree "diverged"): the restart still
    # proceeds, the failure rides the workspace outcome.
    def handler(cmd, cwd):
        c = (cmd or "").strip()
        if c.startswith("git reset --hard"):
            return (1, "fatal: cannot reset (mock failure)")
        return mock.default_shell(c, cwd)

    mock.shell_handler = handler
    result = graph.invoke(Command(resume={"action": "restart"}), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate1"
    # The branch + worktree SURVIVE the failed reset (never deleted).
    assert branch not in mock.removed_branches
    esc = [e for e in result["timeline"] if e["node"] == "escalated"]
    assert "git reset --hard" in esc[-1]["delta"]["workspace"]


def test_worktree_is_created_once_and_reused():
    services, mock, gh = mock_services()
    graph = build_graph(checkpointer=MemorySaver(), config=_minimal_config(), services=services)
    cfg = {"configurable": {"thread_id": "reuse"}}
    result = graph.invoke(_initial(), cfg)
    # plan created the worktree; a reject loop must not create another.
    graph.invoke(
        Command(resume={"action": "reject", "note": "again", "reject_target": "plan"}),
        cfg,
    )
    assert len(mock.worktrees) == 1
    assert result["worktree"] == "/wt/0"


# --------------------------------------------------------------------------
# Worktree cleanup at terminal states: the worktrees are disposable (the
# branch is the record) — done / cancelled / the terminal escalated stage
# delete them; the escalated PAUSE keeps them (continue/restart need them).
# --------------------------------------------------------------------------


def test_done_deletes_worktree_but_keeps_the_branch():
    """Reaching `done` removes the issue's worktree (via the worktree API —
    the project is registered) and clears the state field, but NEVER deletes
    the branch (merged or not — the merged PR is the record, an unmerged
    branch may still be wanted). The worktree outcome rides the timeline."""
    graph, cfg, mock, gh = _new_graph("cleanup-done")
    graph.invoke(_initial(), cfg)
    branch = graph.get_state(cfg).values["branch"]
    result = graph.invoke(_approve(), cfg)  # gate1 -> done
    assert result["status"] == "done"
    assert "/wt/0" in mock.removed_worktrees
    assert result["worktree"] is None
    # The branch SURVIVES: no local deletion, origin untouched.
    assert branch not in mock.removed_branches
    assert branch in mock.remote_branches
    # state.branch stays (the dashboard's PR panel renders it after done).
    assert result["branch"] == branch
    done_events = [e for e in result["timeline"] if e["node"] == "done"]
    assert done_events[-1]["delta"] == {"status": "done", "worktrees": "removed dev"}


def test_done_keeps_the_branch_even_of_a_merged_pr():
    """`done` NEVER deletes the branch — even when the PR was MERGED (the old
    open-PR guard is gone: done keeps the branch unconditionally). The
    worktrees still go (disposable)."""
    graph, cfg, mock, gh = _new_graph("cleanup-merged-pr")
    # A PR exists for the issue AND was merged.
    graph.invoke({**_initial(), "pr_number": 7, "merge_outcome": "merged"}, cfg)
    result = graph.invoke(_approve(), cfg)  # gate1 -> done
    assert result["status"] == "done"
    assert "/wt/0" in mock.removed_worktrees
    branch = graph.get_state(cfg).values["branch"]
    # The branch survives regardless of the merge.
    assert branch not in mock.removed_branches
    assert branch in mock.remote_branches
    assert result["branch"] == branch


def test_done_deletes_dev_and_test_worktrees():
    """Both checkouts go: the dev worktree on the dev server and the test
    worktree on the testing server (the mock serves both roles from one
    server, so both fields clear and both removals are recorded). The branch
    is retained (done never deletes it)."""
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "c",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "gate1", "kind": "gate"},
                {"id": "implement", "kind": "implement"},
                {"id": "test", "kind": "test"},
                {"id": "gate2", "kind": "gate"},
            ],
        }
    )
    graph = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "cleanup-both"}}
    graph.invoke(_initial(), cfg)
    result = graph.invoke(_approve(), cfg)  # gate1 -> implement -> test -> gate2
    assert result["__interrupt__"][0].value["kind"] == "gate2"
    dev_wt, test_wt = result["worktree"], result["test_worktree"]
    assert dev_wt and test_wt
    branch = result["branch"]
    result = graph.invoke(_approve(), cfg)  # gate2 -> done
    assert result["status"] == "done"
    assert dev_wt in mock.removed_worktrees
    assert test_wt in mock.removed_worktrees
    assert result["worktree"] is None
    assert result["test_worktree"] is None
    # The branch is RETAINED (done never deletes it).
    assert branch not in mock.removed_branches
    done_events = [e for e in result["timeline"] if e["node"] == "done"]
    assert done_events[-1]["delta"]["worktrees"] == "removed dev + test"
    assert "branches" not in done_events[-1]["delta"]


def test_done_deletes_shell_worktree():
    """Fresh-clone repos have no project registration — their worktree is a
    plain git worktree; cleanup removes it with `git worktree remove`."""
    services, mock, gh = mock_services()
    existing = {"/repo/demo"}  # directories that "exist" on the server

    def handler(cmd, cwd):
        c = (cmd or "").strip()
        if c.startswith("git rev-parse --is-inside-work-tree"):
            if cwd not in existing:
                raise RuntimeError("failed to spawn: directory missing")
            return (0, "true")
        if c.startswith("git clone"):
            existing.add(c.split('"')[-2])
            return (0, "")
        if c.startswith("git worktree list --porcelain"):
            return (0, "")
        return mock.default_shell(c, cwd)

    mock.shell_handler = handler
    graph = build_graph(
        checkpointer=MemorySaver(), config=_minimal_config(), services=services
    )
    cfg = {"configurable": {"thread_id": "cleanup-shell"}}
    result = graph.invoke({**_initial(), "repo": "fresh"}, cfg)
    wt = result["worktree"]
    # The shell worktree is named after the branch (<repo>--<branch with the
    # slash flattened>: fresh--issue-<slug>-<number>).
    assert wt.startswith("/repo/.worktrees/fresh--issue-add-rate-limiting-to-api-build-")
    result = graph.invoke(_approve(), cfg)  # gate1 -> done
    assert result["status"] == "done"
    assert wt in mock.removed_worktrees
    assert result["worktree"] is None
    assert any(
        s["command"].startswith("git worktree remove --force") for s in mock.shells.values()
    )


def test_escalation_cancel_deletes_worktree_and_stops_sessions():
    """Cancel is terminal: every OpenCode session is force-stopped FIRST, then
    the worktree AND the branch go with the issue."""
    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    graph = build_graph(
        checkpointer=MemorySaver(), config=_minimal_config(), services=services
    )
    cfg = {"configurable": {"thread_id": "cleanup-cancel"}}
    result = graph.invoke(_initial(), cfg)
    plan_session = result["sessions"]["plan"]
    graph.invoke(Command(resume={"action": "escalate", "note": None}), cfg)
    result = graph.invoke(Command(resume={"action": "cancel"}), cfg)
    assert result["status"] == "cancelled"
    # The issue's sessions were force-stopped (the agents stop before the
    # worktree goes).
    assert plan_session in mock.interrupts
    assert "/wt/0" in mock.removed_worktrees
    assert result["worktree"] is None
    branch = result["branch"]
    assert branch in mock.removed_branches
    assert branch not in mock.remote_branches
    esc = [e for e in result["timeline"] if e["node"] == "escalated"]
    assert esc[-1]["delta"] == {
        "status": "cancelled",
        "worktrees": "removed dev",
        "branches": "removed dev + origin",
        "pr": "none",  # no PR was ever opened (nothing to close)
    }


def test_escalation_mark_done_keeps_branch_and_deletes_worktree():
    """Mark-done is terminal as COMPLETE: the worktree is cleaned up, but the
    BRANCH is retained (unlike cancel — the work may be wanted)."""
    graph, cfg, mock, gh = _new_graph("cleanup-done")
    graph.invoke(_initial(), cfg)
    branch = graph.get_state(cfg).values["branch"]
    graph.invoke(Command(resume={"action": "escalate", "note": None}), cfg)
    result = graph.invoke(Command(resume={"action": "done"}), cfg)
    assert "__interrupt__" not in result
    assert result["status"] == "done"
    assert result["escalation_choice"] == "done"
    assert "/wt/0" in mock.removed_worktrees
    assert result["worktree"] is None
    # The branch SURVIVES: no local deletion, origin untouched.
    assert branch not in mock.removed_branches
    assert branch in mock.remote_branches
    done_events = [e for e in result["timeline"] if e["node"] == "done"]
    assert done_events[-1]["delta"] == {"status": "done", "worktrees": "removed dev"}


def test_escalation_continue_carries_command_for_shell_retry():
    """A shell-stage escalation (verify) continues with a command override:
    it rides ``retry_command`` into state, the retried verify runs THAT
    command (not the configured default), and consumes it on success."""
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "shell-retry",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "gate1", "kind": "gate"},
                {"id": "verify", "kind": "verify"},
            ],
        }
    )
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "shell-retry-1"}}
    g.invoke(_initial(), cfg)  # plan runs -> gate1 interrupt
    _stop_via_update_state(g, cfg, "verify")

    result = g.invoke(_approve(), cfg)  # gate1 -> verify bails (stopped)
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "verify"
    assert intr["reason"] == "stopped"

    # Continue with a command: the retry runs the override, not "make test".
    result = g.invoke(
        Command(resume={"action": "continue", "command": "custom ci"}), cfg
    )
    assert result["verify_command"] == "custom ci"
    assert any(s["command"] == "custom ci" for s in mock.shells.values())
    assert result["retry_command"] is None  # consumed on success
    assert result["status"] == "done"


def test_escalation_restart_clears_stale_retry_command():
    """Restart is a full reset: a retry command left over from a FAILED shell
    retry (the failure deliberately keeps it) must not leak into the
    restarted pipeline — its deploy runs the configured command, not the
    stale override."""
    from plan_approve_build.nodes.prompts import DEPLOY_PLACEHOLDER

    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "restart-retry-cmd",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "gate1", "kind": "gate"},
                {"id": "deploy", "kind": "deploy"},
            ],
        }
    )
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "restart-retry-cmd-1"}}

    # The override command fails on the server; everything else is default.
    def handler(cmd, cwd):
        if (cmd or "").strip() == "custom ci":
            return (1, "boom")
        return mock.default_shell(cmd, cwd)

    mock.shell_handler = handler
    g.invoke(_initial(), cfg)  # plan runs -> gate1 interrupt
    _stop_via_update_state(g, cfg, "deploy")

    result = g.invoke(_approve(), cfg)  # gate1 -> deploy bails (stopped)
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "deploy"
    assert intr["reason"] == "stopped"

    # Continue with the override: the retried deploy runs it and FAILS again —
    # the failure escalates and (deliberately) keeps retry_command set.
    result = g.invoke(
        Command(resume={"action": "continue", "command": "custom ci"}), cfg
    )
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "deploy"
    assert result["retry_command"] == "custom ci"  # survived the failure

    # Restart: full reset — the stale override must not ride along.
    result = g.invoke(Command(resume={"action": "restart"}), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate1"
    assert result["retry_command"] is None

    # The restarted deploy runs the CONFIGURED command, not the stale one.
    result = g.invoke(_approve(), cfg)
    assert result["deploy_command"] == DEPLOY_PLACEHOLDER
    assert result["status"] == "done"
    assert sum(1 for s in mock.shells.values() if s["command"] == "custom ci") == 1


def test_escalation_continue_keeps_worktree():
    """The escalated PAUSE is not terminal: continue/restart retry the issue,
    so the worktree AND the branch must survive the decision point."""
    graph, cfg, mock, gh = _new_graph("cleanup-continue")
    graph.invoke(_initial(), cfg)
    branch = graph.get_state(cfg).values["branch"]
    graph.invoke(Command(resume={"action": "escalate", "note": None}), cfg)
    result = graph.invoke(Command(resume={"action": "continue"}), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate1"
    assert result["worktree"] == "/wt/0"
    assert mock.removed_worktrees == []
    assert mock.removed_branches == []
    assert branch in mock.remote_branches  # origin untouched too


def test_cancel_without_worktree_is_a_noop():
    """An issue that never reached a work node (plan failed before the
    worktree existed) cancels cleanly — nothing to delete, nothing breaks."""
    graph, cfg, mock, gh = _new_graph("cleanup-nowt")
    result = graph.invoke({**_initial(), "repo": ""}, cfg)  # plan: no repo -> escalation
    assert result["__interrupt__"][0].value["kind"] == "escalation"
    result = graph.invoke(Command(resume={"action": "cancel"}), cfg)
    assert result["status"] == "cancelled"
    assert mock.removed_worktrees == []
    esc = [e for e in result["timeline"] if e["node"] == "escalated"]
    assert esc[-1]["delta"]["worktrees"] == "none"


def test_cleanup_failure_is_best_effort():
    """A removal the server refuses (locked worktree, API down) never breaks
    the terminal transition: the run still ends `done`, the field stays (the
    checkout is still there), and the timeline records the failure."""
    graph, cfg, mock, gh = _new_graph("cleanup-fail")
    mock.fail_worktree_removal = True
    graph.invoke(_initial(), cfg)
    result = graph.invoke(_approve(), cfg)  # gate1 -> done
    assert result["status"] == "done"
    assert result["worktree"] == "/wt/0"  # NOT cleared — removal failed
    assert mock.removed_worktrees == []
    done_events = [e for e in result["timeline"] if e["node"] == "done"]
    assert done_events[-1]["delta"]["worktrees"].startswith("failed: dev (/wt/0)")


def test_branch_cleanup_failure_is_best_effort():
    """A refused branch removal (locked branch, push rejected) never breaks
    the terminal transition either: the TERMINAL escalated stage (which still
    deletes the branch, open-PR guarded) ends the run, the worktree cleanup is
    unaffected, and the timeline records the branch failures."""
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "branch-cleanup-fail",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "give_up", "kind": "escalated"},
            ],
        }
    )
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "branch-cleanup-fail"}}
    mock.fail_branch_removal = True
    graph_result = g.invoke(_initial(), cfg)  # plan -> terminal escalated stage
    assert graph_result["status"] == "escalated"
    assert "/wt/0" in mock.removed_worktrees  # worktree cleanup unaffected
    assert mock.removed_branches == []  # branch removals refused
    branch = graph_result["branch"]
    assert branch in mock.remote_branches  # origin branch survives
    done_events = [e for e in graph_result["timeline"] if e["node"] == "escalated"]
    branches = done_events[-1]["delta"]["branches"]
    assert branches.startswith("failed: dev: git branch -D")
    assert "origin: origin branch deletion failed" in branches


# --------------------------------------------------------------------------
# The MCP signal bus: agents report through the pipeline MCP server — the
# store registry authorizes the call, the signal item IS the stage's result
# (the last chat message is never read). The bus double (mock_opencode)
# converts the mocked agent's free-form replies into the structured payloads
# the tools deliver; the tests below cover the conversion, the node-side
# wait/clear/error/timeout semantics, and the escalation routing.
# --------------------------------------------------------------------------


def test_signal_bus_converts_review_verdict_text():
    """The mocked reviewer's free-form reply becomes the structured
    review_submit payload: verdict + findings items + the report prose (the
    old summary semantics: the report WITHOUT the machine-read parts)."""
    from mock_opencode import _verdict_payload

    ident = {"session_id": "s", "stage_id": "review", "stage_key": "review:0"}
    p = _verdict_payload("VERDICT: clean\n\nThe diff is small.", "review", ident)
    assert p["status"] == "complete"
    assert p["verdict"] == "clean" and p["findings"] == []
    assert p["output"] == "The diff is small."

    p = _verdict_payload(
        "VERDICT: findings\n\n"
        "The change is close, but the limiter has an off-by-one error.\n\n"
        "# Feedback\n"
        "- off-by-one in the limiter\n"
        "- unvalidated input",
        "review",
        ident,
    )
    assert p["verdict"] == "findings"
    assert p["findings"] == ["off-by-one in the limiter", "unvalidated input"]
    assert p["output"] == "The change is close, but the limiter has an off-by-one error."


def test_signal_bus_converts_test_verdict_text():
    """The test kind's report keeps the FULL text (the old test_output
    semantics); the failed checks come from the # Feedback section."""
    from mock_opencode import _verdict_payload

    ident = {"session_id": "s", "stage_id": "t", "stage_key": "t"}
    p = _verdict_payload("VERDICT: pass\n\nBooted ok.", "test", ident)
    assert p["verdict"] == "pass" and p["findings"] == []
    assert p["output"] == "VERDICT: pass\n\nBooted ok."

    p = _verdict_payload(
        "VERDICT: fail\n\n## Checked\n- Boot ok.\n\n# Feedback\n"
        "- POST /api/build returned 500 (exit 1) — expected 200",
        "test",
        ident,
    )
    assert p["verdict"] == "fail"
    assert p["findings"] == ["POST /api/build returned 500 (exit 1) — expected 200"]
    assert p["output"].startswith("VERDICT: fail")


def test_signal_bus_missing_verdict_is_the_safe_side():
    """An unparseable reply degrades the way the old parser did: the bouncy
    answer with a (verdict missing) item — the loop never ships on noise."""
    from mock_opencode import _verdict_payload

    ident = {"session_id": "s", "stage_id": "review", "stage_key": "review:0"}
    p = _verdict_payload("I think it looks fine to me", "review", ident)
    assert p["verdict"] == "findings"
    assert p["findings"][0].startswith("(verdict missing)")

    p = _verdict_payload("seems fine", "test", ident)
    assert p["verdict"] == "fail"  # the test kind's bouncy word
    assert p["findings"][0].startswith("(verdict missing)")


def test_run_stage_agent_registers_the_session_before_sending():
    """The registry entry (what authorizes the agent's MCP tool calls) is
    written BEFORE the prompt is sent — and carries the stage's full identity
    (thread, stage, key, kind, role). The bus then reports through it: the
    signal IS the output."""
    from plan_approve_build.nodes.agents import run_stage_agent

    services, mock, gh = mock_services()
    store = services.store
    text, signal, updates = run_stage_agent(
        {"sessions": {}},
        services,
        role="dev",
        stage_id="plan",
        prompt="PLANNING stage: write the plan",
        kind="plan",
        thread_id="tid-reg",
    )
    sid = updates["sessions"]["plan"]
    reg = store.items.get((tuple(services.mcp_registry_ns), sid))
    assert reg is not None
    assert reg["thread_id"] == "tid-reg"
    assert reg["stage_id"] == "plan" and reg["stage_key"] == "plan"
    assert reg["kind"] == "plan" and reg["role"] == "dev"
    assert signal["status"] == "complete"
    assert text == signal["output"]


def test_run_stage_agent_clears_a_stale_signal_before_sending():
    """A signal on file from an EARLIER run (the adopted session's report)
    must never be picked up as this run's result: the fresh send clears it
    first, so the next signal on file can only be this run's."""
    from plan_approve_build.nodes.agents import run_stage_agent

    services, mock, gh = mock_services()
    store = services.store
    sig_ns = tuple(services.signals_ns) + ("tid-stale-sig",)
    store.put(sig_ns, "plan", {"status": "complete", "output": "STALE-REPORT"})

    text, _signal, _updates = run_stage_agent(
        {"sessions": {}},
        services,
        role="dev",
        stage_id="plan",
        prompt="PLANNING stage: write the plan",
        kind="plan",
        thread_id="tid-stale-sig",
    )
    assert text != "STALE-REPORT"
    assert text  # this run's report came back
    assert store.items[(sig_ns, "plan")]["output"] == text


def _error_reporter(services, message, kind):
    """An ``on_prompt`` hook that reports an ERROR signal (the agent called
    ``report_error`` instead of its submit tool)."""
    from plan_approve_build.mcp_signals import error_payload

    def report_error(sid, text):
        store = services.store
        item = store.get(tuple(services.mcp_registry_ns), sid)
        reg = item.value if item else {}
        store.put(
            tuple(services.signals_ns) + (reg.get("thread_id"),),
            reg.get("stage_key"),
            error_payload(message, kind),
        )

    return report_error


def test_run_stage_agent_raises_on_an_error_signal():
    """The agent reported a failure (report_error): the stage raises
    AgentReportedError with the agent's message + kind — work_node turns it
    into the stage_error escalation."""
    from plan_approve_build.nodes.agents import AgentReportedError, run_stage_agent

    services, mock, gh = mock_services()
    mock.on_prompt = _error_reporter(services, "the repo is unreachable", "blocked")
    with pytest.raises(AgentReportedError) as ei:
        run_stage_agent(
            {"sessions": {}},
            services,
            role="dev",
            stage_id="plan",
            prompt="PLANNING stage: write the plan",
            kind="plan",
            thread_id="tid-err",
        )
    assert ei.value.message == "the repo is unreachable"
    assert ei.value.kind == "blocked"
    # An unstamped direct signal keeps the legacy behavior: the executing
    # stage is its own escalation source.
    assert ei.value.source_stage_id is None
    assert ei.value.source_stage_key is None
    assert ei.value.session_id is None


def test_finish_signal_carries_a_stamped_report_identity():
    """The in-wait ERROR path preserves the MCP registry's caller identity, so
    a same-node report still escalates from that node and a cross-stage direct
    payload can identify its true reporter."""
    from plan_approve_build.mcp_signals import error_payload
    from plan_approve_build.nodes.agents import AgentReportedError, _finish_signal

    payload = error_payload(
        "the recorded result is wrong",
        "blocked",
        session_id="ses_review",
        stage_id="review",
        stage_key="review:0",
    )
    with pytest.raises(AgentReportedError) as ei:
        _finish_signal(payload)
    assert ei.value.message == "the recorded result is wrong"
    assert ei.value.kind == "blocked"
    assert ei.value.source_stage_id == "review"
    assert ei.value.source_stage_key == "review:0"
    assert ei.value.session_id == "ses_review"


def test_run_stage_agent_times_out_without_a_signal():
    """No report by the deadline: AgentSignalTimeout — the stage timeout is
    the ONLY safety net (an idle session is not done), and the message points
    at the MCP registration (the usual cause)."""
    from plan_approve_build.nodes.agents import AgentSignalTimeout, run_stage_agent

    services, mock, gh = mock_services()
    mock.on_prompt = None  # the agent never reports
    services.signal_poll_interval = 0.05
    services.agent_timeout = 1  # the only knob: the named agent default
    with pytest.raises(AgentSignalTimeout) as ei:
        run_stage_agent(
            {"sessions": {}},
            services,
            role="dev",
            stage_id="plan",
            prompt="PLANNING stage: write the plan",
            kind="plan",
            thread_id="tid-silent",
        )
    assert "did not report" in str(ei.value)
    assert "opencode mcp list" in str(ei.value)


def test_run_stage_agent_requires_the_signal_bus():
    """Services without the store: agent stages fail LOUDLY (the signal bus
    is mandatory — never a silent fallback to reading the last message)."""
    from plan_approve_build.nodes.agents import run_stage_agent

    services, mock, gh = mock_services()
    services.store = None
    with pytest.raises(RuntimeError, match="signal bus unavailable"):
        run_stage_agent(
            {"sessions": {}},
            services,
            role="dev",
            stage_id="plan",
            prompt="PLANNING stage: write the plan",
            kind="plan",
            thread_id="tid-nobus",
        )


def _late_reporter(services, thread_id, stage_key, payload, *, poke=True, delay=0.1):
    """A reporter thread: writes the stage's signal to the store AFTER a
    delay (and pokes the event bus unless told not to) — the wait must pick
    it up from there, the way the MCP server does (marker first, poke after).
    Returns the started thread (callers join it)."""
    import json
    import threading
    import time

    from plan_approve_build.mcp_signals import event_channel, poke_message

    def run():
        time.sleep(delay)
        services.store.put(
            tuple(services.signals_ns) + (str(thread_id),), stage_key, payload
        )
        if poke:
            services.redis.publish(
                event_channel(str(thread_id)),
                json.dumps(poke_message(str(payload.get("status") or ""), stage_key)),
            )

    t = threading.Thread(target=run)
    t.start()
    return t


def test_wait_for_signal_wakes_on_the_poke():
    """The event-driven wait: the report lands AFTER the wait starts, and the
    poke rides the thread's channel. The fallback read is disabled (a huge
    chunk count), so the ONLY wake source is the poke — the node wakes on it
    and reads the store (the marker is the truth; the poke body is never
    parsed)."""
    from plan_approve_build.mcp_signals import complete_payload
    from plan_approve_build.nodes.agents import _wait_for_signal

    services, mock, gh = mock_services()
    services.signal_chunk_secs = 0.05
    services.signal_fallback_chunks = 10**9  # fallback effectively off

    t = _late_reporter(
        services, "wake-poke", "plan", complete_payload("late report")
    )
    payload = _wait_for_signal(
        services, "wake-poke", "plan", 5, stage_id="plan", role="dev"
    )
    t.join()
    assert payload["status"] == "complete"
    assert payload["output"] == "late report"


def test_wait_for_signal_falls_back_without_pokes():
    """Redis is up but the pokes are lost (or never published): the fallback
    cadence's store read still picks the report up — the degradation floor.
    No poke is sent; only the periodic store read can find the marker."""
    from plan_approve_build.mcp_signals import complete_payload
    from plan_approve_build.nodes.agents import _wait_for_signal

    services, mock, gh = mock_services()
    services.signal_chunk_secs = 0.02
    services.signal_fallback_chunks = 2  # fallback read every 2nd idle window

    t = _late_reporter(
        services, "wake-fallback", "plan", complete_payload("quiet report"),
        poke=False,
    )
    payload = _wait_for_signal(
        services, "wake-fallback", "plan", 5, stage_id="plan", role="dev"
    )
    t.join()
    assert payload["output"] == "quiet report"


def test_wait_for_signal_degrades_to_polling_without_redis():
    """No event bus configured (no client, no URL): the wait is the old
    store-polling loop — same semantics, the poll interval paces it."""
    from plan_approve_build.mcp_signals import complete_payload
    from plan_approve_build.nodes.agents import _wait_for_signal

    services, mock, gh = mock_services()
    services.redis = None
    services.redis_url = None
    services.signal_poll_interval = 0.02

    t = _late_reporter(
        services, "wake-poll", "plan", complete_payload("polled report"),
        poke=False,
    )
    payload = _wait_for_signal(
        services, "wake-poll", "plan", 5, stage_id="plan", role="dev"
    )
    t.join()
    assert payload["output"] == "polled report"


def test_wait_for_signal_times_out_on_the_event_loop():
    """The deadline is checked EVERY window on the event loop (the chunk only
    bounds its punctuality): a silent agent still escalates, never hangs."""
    from plan_approve_build.nodes.agents import AgentSignalTimeout, _wait_for_signal

    services, mock, gh = mock_services()
    services.signal_chunk_secs = 0.05
    services.signal_fallback_chunks = 2
    with pytest.raises(AgentSignalTimeout, match="did not report"):
        _wait_for_signal(
            services, "wake-timeout", "plan", 0.2, stage_id="plan", role="dev"
        )


def test_review_verdict_safe_sides():
    """The review node's normalization of the reported payload (the old
    parser's safe sides, kept): an unusable verdict counts as findings, and
    a findings verdict with no items falls back to a report snippet."""
    from plan_approve_build.nodes.review import _review_verdict

    assert _review_verdict({"verdict": "clean", "output": "x"}) == ("clean", [])
    verdict, findings = _review_verdict({"output": "no verdict here"})
    assert verdict == "findings"
    assert findings[0].startswith("(verdict missing)")
    verdict, findings = _review_verdict({"verdict": "findings", "output": "the report"})
    assert verdict == "findings"
    assert findings == ["the report"]


def test_test_verdict_safe_sides():
    """Same for the test stage: an unusable verdict counts as fail."""
    from plan_approve_build.nodes.test import _test_verdict

    assert _test_verdict({"verdict": "pass", "output": "x"}) == ("pass", [])
    verdict, findings = _test_verdict({"output": "no verdict here"})
    assert verdict == "fail"
    assert findings[0].startswith("(verdict missing)")
    verdict, findings = _test_verdict({"verdict": "fail", "output": "broken"})
    assert verdict == "fail"
    assert findings == ["broken"]


def test_agent_error_report_escalates_with_the_agents_message():
    """Graph level: the agent reports an error through the bus -> the stage
    fails into the escalation decision point with the agent's message as the
    error (it rides into the retry feedback) and the kind tagged."""
    services, mock, gh = mock_services()
    mock.on_prompt = _error_reporter(services, "the repo is unreachable", "blocked")
    graph = build_graph(
        checkpointer=MemorySaver(), config=_minimal_config(), services=services
    )
    cfg = {"configurable": {"thread_id": "agent-error"}}
    result = graph.invoke(_initial(), cfg)
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "plan"
    assert intr["reason"] == "stage_error"
    assert intr["error"] == "the repo is unreachable"  # the agent's words
    assert result["status"] == "escalated"
    assert result["escalation"]["error_kind"] == "blocked"
    assert result["stage_error"]["error"] == "the repo is unreachable"


def test_agent_that_never_reports_times_out_into_escalation():
    """Graph level: the agent goes idle WITHOUT reporting (the delegated-work
    case) -> the stage waits to its timeout -> escalation. The last message
    is never mistaken for the result."""
    services, mock, gh = mock_services()
    mock.on_prompt = None
    services.signal_poll_interval = 0.05
    services.agent_timeout = 1  # the named default is the only knob now
    config = PipelineConfig.model_validate(
        {
            "name": "silent",
            "stages": [{"id": "plan", "kind": "plan"}],
        }
    )
    graph = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "silent-agent"}}
    result = graph.invoke(_initial(), cfg)
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "plan"
    assert intr["reason"] == "stage_error"
    assert "did not report" in intr["error"]


# --------------------------------------------------------------------------
# Platform-kill recovery (the watchdog's marker — Variant C)
# --------------------------------------------------------------------------


def _kill_marker(node: str) -> dict:
    return {
        "node": node,
        "run_id": "killed-run",
        "killed_at": "2026-12-16T00:00:00+00:00",
    }


def _kill_state(thread_id_state: dict, node: str = "plan") -> dict:
    """The state shape the watchdog leaves on a zombie thread: the kill
    marker + the escalation breadcrumb it wrote."""
    thread_id_state["platform_kill"] = _kill_marker(node)
    thread_id_state["escalation"] = {
        "node": node,
        "reason": "stage_error",
        "error": (
            "platform job timeout — the run exceeded the deployment's "
            "job-timeout cap (BG_JOB_TIMEOUT_SECS)"
        ),
    }
    return thread_id_state


def test_platform_kill_marker_short_circuits_to_the_decision_point():
    """The marker names THIS stage: the node returns the escalation dict
    WITHOUT re-prompting the agent — the mock's signal bus would have
    finished the stage instantly had it run, so the escalation interrupt
    below is the proof — and the decision node raises its REAL interrupt
    (the existing card's payload, timeout reason and all)."""
    graph, cfg, mock, gh = _new_graph("kill-short-circuit")
    state = _kill_state(_initial())
    result = graph.invoke(state, cfg)
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "plan"
    assert intr["reason"] == "stage_error"
    assert "platform job timeout" in intr["error"]
    # The marker still stands while the decision waits (continue/restart
    # clear it — the retry then runs for real).
    assert result["platform_kill"]["node"] == "plan"
    # No agent session was created: the short-circuit never prompted.
    assert not result.get("sessions")


def test_platform_kill_marker_for_another_stage_runs_normally():
    """The marker names a DIFFERENT stage: this node runs for real (the
    node-keyed gate — a stale marker can never short-circuit an unrelated
    run). The mock's bus finishes plan; the gate pauses."""
    graph, cfg, mock, gh = _new_graph("kill-other-node")
    state = _kill_state(_initial(), node="verify")  # a stage this config lacks
    result = graph.invoke(state, cfg)
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "gate1"
    assert result.get("plan")


def test_stop_request_takes_precedence_over_the_kill_marker():
    """An explicit user stop wins over the watchdog's marker (entry-check
    order): the decision point carries reason "stopped", not the kill
    breadcrumb."""
    graph, cfg, mock, gh = _new_graph("kill-stop-precedence")
    state = _kill_state(_initial())
    state["stop_request"] = "plan"
    result = graph.invoke(state, cfg)
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["reason"] == "stopped"
    assert intr["error"] == "stopped by user"


def test_continue_clears_the_marker_and_the_node_runs_for_real():
    """The decision's continue branch clears the marker: the retried node
    executes FOR REAL (the mock's bus finishes it — the gate pause is the
    proof; a stale marker would short-circuit it back to the decision
    point — an endless decision loop)."""
    graph, cfg, mock, gh = _new_graph("kill-continue")
    graph.invoke(_kill_state(_initial()), cfg)  # pauses at the decision point
    result = graph.invoke(
        Command(resume={"action": "continue", "feedback": "try again"}), cfg
    )
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "gate1"  # plan ran for real -> the gate paused
    assert result.get("plan")
    assert result.get("platform_kill") is None  # consumed by the decision


def test_restart_clears_the_marker_and_starts_fresh():
    """The decision's restart branch clears the marker too (it names a run
    that no longer exists): the fresh start runs the first stage for real —
    even when the killed stage WAS the first stage."""
    graph, cfg, mock, gh = _new_graph("kill-restart")
    graph.invoke(_kill_state(_initial()), cfg)
    result = graph.invoke(Command(resume={"action": "restart"}), cfg)
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "gate1"  # plan ran fresh (the bus reported) -> gate
    assert result.get("plan")
    assert result.get("platform_kill") is None


def test_parallel_reviewers_report_independently():
    """Two reviewers, two sessions, two signals: each registers under its own
    ``<stage>:<i>`` key (the bus resolves each report through ITS registry
    entry) and the node aggregates the structured reports — the findings carry
    their reviewer tag into the bounce."""
    services, mock, gh = mock_services()
    config = PipelineConfig.model_validate(
        {
            "name": "review-parallel",
            "stages": [
                {"id": "plan", "kind": "plan"},
                {"id": "gate1", "kind": "gate"},
                {"id": "implement", "kind": "implement"},
                {"id": "review", "kind": "review", "work": {"reviewers": 2}},
                {"id": "gate2", "kind": "gate"},
            ],
        }
    )
    graph = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "review-parallel-1"}}

    def respond(text, sid):
        first = _stage_of(mock, sid)
        if "READ-ONLY" in first:
            meta = mock.sessions.get(sid, {}).get("metadata") or {}
            round_n = len(mock.prompts_for(sid))
            if str(meta.get("session_key", "")).endswith(":1") and round_n == 1:
                return (
                    "VERDICT: findings\n\n"
                    "The limiter has an off-by-one.\n\n"
                    "# Feedback\n"
                    "- off-by-one in the limiter — the last request slips through"
                )
            return "VERDICT: clean\n\nThe diff is fine."
        return mock.default_respond(text, sid)

    mock.respond = respond
    graph.invoke(_initial(), cfg)  # plan -> gate1
    # implement -> review x2 (reviewer 2 finds) -> bounce -> implement again
    # -> review x2 (clean) -> gate2.
    result = graph.invoke(_approve(), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate2"
    assert result["review_status"] == "clean"  # the second round came back clean
    assert result["attempts"] == {"plan": 1, "implement": 2, "review": 2}

    # The two reviewers are separate sessions, each registered under its own
    # stage key (what let the bus route each report to its own signal).
    store = services.store
    regs = [
        value
        for (ns, _key), value in store.items.items()
        if ns == tuple(services.mcp_registry_ns) and value.get("stage_id") == "review"
    ]
    assert sorted(r["stage_key"] for r in regs) == ["review:0", "review:1"]
    assert all(r["kind"] == "review" for r in regs)
    assert result["sessions"]["review:0"] != result["sessions"]["review:1"]

    # The tagged findings rode the bounce into the implement retry.
    impl_prompts = mock.prompts_for(result["sessions"]["implement"])
    assert len(impl_prompts) == 2
    assert "[reviewer 2]" in impl_prompts[1]
    assert "off-by-one in the limiter" in impl_prompts[1]


def test_merge_node_failure_continue_retries_the_merge_node():
    """A hard merge failure (a GitHub 5xx, NOT a conflict) escalates with
    node="merge" — "continue" retries the MERGE node itself (idempotent: the
    already-merged check leads), never the first stage."""
    graph, cfg, mock, gh = _full_graph("merge-fail")
    result = graph.invoke(_initial(), cfg)
    for _ in range(2):  # gate1, gate2 -> pr -> gate3
        result = graph.invoke(_approve(), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate3"
    gh.merge_fail_remaining = 1  # the merge API dies (5xx — not a conflict)
    result = graph.invoke(_approve(), cfg)  # gate3 -> merge FAILS
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "merge"
    assert result["escalation"]["error_class"] == "github"
    # Continue: routes back to the MERGE node (the router's merge target) —
    # the merge retries and lands (deploy -> done). Had it fallen through to
    # the FIRST stage instead, the run would have re-paused at gate1.
    result = graph.invoke(Command(resume={"action": "continue"}), cfg)
    assert result["status"] == "done"
    assert result["merge_outcome"] == "merged"
    assert gh.merged == [1]


def test_opencode_error_continue_creates_a_new_session():
    """An OPENCODE-class failure (the agent reported one through the MCP
    server — AgentReportedError) retries an AGENT stage in a NEW session: the
    escalation's "continue" drops the stage's session (state + store tracking)
    and the retried node creates a fresh session with the FULL template —
    never a CONTINUE continuation of the broken one."""
    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    config = PipelineConfig.model_validate(
        {
            "name": "oc-err",
            "stages": [{"id": "plan", "kind": "plan"}, {"id": "g", "kind": "gate"}],
        }
    )
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "oc-err"}}
    bus = mock.on_prompt  # the SignalBus mock_services wired
    mock.on_prompt = _error_reporter(services, "the model is overloaded", "fatal")
    result = g.invoke(_initial(), cfg)
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "plan"
    assert result["escalation"]["error_class"] == "opencode"
    failed_session = store.items[(SESSIONS_NS + ("oc-err",), "plan")]["session"]

    # Continue: the new-session policy drops the plan session — the retried
    # node creates a NEW session with the FULL template (the bus is restored:
    # the retry's agent reports normally).
    mock.on_prompt = bus
    result = g.invoke(Command(resume={"action": "continue"}), cfg)
    assert result["__interrupt__"][0].value["kind"] == "g"
    new_session = result["sessions"]["plan"]
    assert new_session != failed_session
    prompts = mock.prompts_for(new_session)
    assert len(prompts) == 1
    assert "PLANNING stage" in prompts[0]  # the FULL template ...
    assert "You are being re-run" not in prompts[0]  # ... never a CONTINUE
    # The error still reached the retry (as feedback in the fresh prompt).
    assert "the model is overloaded" in prompts[0]


def test_non_opencode_error_continue_keeps_the_old_session():
    """The contrast case: a NON-opencode hard failure (the mock's plain
    RuntimeError — classified "other") keeps the OLD session on "continue"
    (the feedback-only CONTINUE continuation — today's adoption behavior)."""
    services, mock, gh = mock_services()
    store = _FakeStore()
    services.store = store
    services.sessions_ns = SESSIONS_NS
    config = PipelineConfig.model_validate(
        {
            "name": "other-err",
            "stages": [{"id": "plan", "kind": "plan"}, {"id": "g", "kind": "gate"}],
        }
    )
    g = build_graph(checkpointer=MemorySaver(), config=config, services=services)
    cfg = {"configurable": {"thread_id": "other-err"}}
    mock.fail_prompts_remaining = 1  # the prompt send itself dies (plain RuntimeError)
    result = g.invoke(_initial(), cfg)
    intr = result["__interrupt__"][0].value
    assert intr["kind"] == "escalation"
    assert intr["node"] == "plan"
    assert result["escalation"]["error_class"] == "other"
    failed_session = store.items[(SESSIONS_NS + ("other-err",), "plan")]["session"]

    result = g.invoke(Command(resume={"action": "continue"}), cfg)
    assert result["__interrupt__"][0].value["kind"] == "g"
    # The retried node ADOPTED the old session (no new-session policy here).
    assert result["sessions"]["plan"] == failed_session
    prompts = mock.prompts_for(failed_session)
    assert prompts[0].startswith("You are being re-run")  # the CONTINUE continuation


def test_restart_without_a_branch_falls_back_to_a_fresh_cut():
    """A restart with no branch/worktree in state (the first stage failed
    before any branch was cut): the workspace reset falls back to the
    delete-family + clear-branch path, and the restarted pipeline cuts a
    fresh branch."""
    services, mock, gh = mock_services()
    graph = build_graph(
        checkpointer=MemorySaver(), config=_minimal_config(), services=services
    )
    cfg = {"configurable": {"thread_id": "restart-nobranch"}}
    # The plan stage fails before any branch is cut (no repo).
    result = graph.invoke({**_initial(), "repo": ""}, cfg)
    assert result["__interrupt__"][0].value["kind"] == "escalation"
    assert not result.get("branch")
    # Restart carrying a repo: the reset finds no branch (fallback — nothing
    # to clean, branch cleared), and the restarted plan cuts a fresh one.
    result = graph.invoke(Command(resume={"action": "restart", "repo": "demo"}), cfg)
    assert result["__interrupt__"][0].value["kind"] == "gate1"
    assert result["repo"] == "demo"
    branch = result["branch"]
    assert branch  # a fresh branch was cut
    assert branch in mock.branches
    esc = [e for e in result["timeline"] if e["node"] == "escalated"]
    assert "branches" in esc[-1]["delta"]["workspace"]