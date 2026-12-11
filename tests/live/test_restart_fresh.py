"""LIVE integration tests — Issue 4: "restart pipeline" starts from FRESH.

The unit suite (``tests/test_graph.py``) proves the restart branch resets
sessions + worktrees + branch over a MemorySaver in-process. These tests
prove the same contract through the REAL stack: a real Aegra server with a
real Postgres checkpointer (interrupt/resume replay), the real factory
graph (store-pinned config), the real OpenCode client over HTTP — only the
OpenCode server itself is faked (``tests/live/mock_opencode_server.py``).

The restart flows driven here are exactly the two the dashboard funnels
through (escalation-card "Restart pipeline"; edit-issue "Edit issue &
restart" — same node, restart decision with optional issue/title).
"""

from __future__ import annotations

ISSUE = "Add rate limiting to /api/build"
BRANCH = "issue/add-rate-limiting-to-api-build"

PLAN_STAGE = {"id": "plan", "kind": "plan"}
GATE1 = {"id": "gate1", "kind": "gate"}


def _minimal(name: str) -> list[dict]:
    return [PLAN_STAGE, GATE1]


def _escalated_events(values: dict) -> list[dict]:
    return [
        e for e in (values.get("timeline") or []) if e.get("node") == "escalated"
    ]


def test_restart_replaces_sessions_and_checkout(stack):
    """The core contract, end to end: after a restart decision the pipeline
    (a) deletes the issue's worktree AND branch, (b) re-cuts a fresh branch
    from the base, (c) runs the plan stage in a BRAND-NEW session with the
    FULL template — the old session receives nothing more."""
    name = "it-restart-fresh"
    config = stack.put_config(name, _minimal(name))
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=name, config=config)
    assert stack.interrupt_kind(tid) == "gate1"

    before = stack.values(tid)
    s1 = before["sessions"]["plan"]
    old_wt = before["worktree"]
    assert s1 and old_wt
    mock0 = stack.mock_state()
    assert BRANCH in mock0["branches"]
    assert BRANCH in mock0["remote_branches"]

    # The dashboard's two restart paths both funnel here: the gate's
    # "escalate" decision pauses at the escalation card, then the restart.
    stack.resume(tid, {"action": "escalate", "note": None})
    assert stack.interrupt_kind(tid) == "escalation"
    stack.resume(tid, {"action": "restart"})
    assert stack.interrupt_kind(tid) == "gate1"  # the restarted run re-paused

    after = stack.values(tid)
    # (c) fresh session: a NEW id, and its FIRST prompt is the full PLANNING
    # template — never a CONTINUE continuation of the old run.
    s2 = after["sessions"]["plan"]
    assert s2 != s1
    sessions = stack.mock_state()["sessions"]
    assert len(sessions[s1]["prompts"]) == 1  # the old session got nothing more
    fresh = sessions[s2]["prompts"]
    assert len(fresh) == 1
    assert "PLANNING stage" in fresh[0]
    assert "You are being re-run" not in fresh[0]

    # (a) fresh checkout: the old worktree + branch were removed ...
    ms = stack.mock_state()
    assert old_wt in ms["removed_worktrees"]
    assert BRANCH in ms["removed_branches"]
    # ... and the restarted plan stage re-materialized them: a worktree
    # checked out on the branch again, the branch re-cut from the freshly
    # fetched origin/<base> (same slug — the title is unchanged — and
    # re-pushed). (The mock re-issues the same /wt/N path once the old
    # entry is gone, so identity is via the branch mapping, not the path.)
    assert after["worktree"]
    assert ms["worktree_branches"].get(after["worktree"]) == BRANCH
    assert after["branch"] == BRANCH
    assert BRANCH in ms["branches"]
    assert BRANCH in ms["remote_branches"]

    # The cleanup outcomes ride the escalation's timeline event (what the
    # thread page surfaces) — worktrees AND branches for the restart.
    esc = _escalated_events(after)
    assert esc, "the restart must record an 'escalated' timeline event"
    assert esc[-1]["delta"]["worktrees"] == "removed dev"
    assert esc[-1]["delta"]["branches"] == "removed dev + origin"


def test_restart_after_gate_reject_starts_fresh(stack):
    """A gate reject RESUMES the plan session with the note; a restart after
    it still starts fresh — a brand-new session with the full template, and
    the reject's feedback cleared."""
    name = "it-restart-reject"
    config = stack.put_config(name, _minimal(name))
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=name, config=config)
    s1 = stack.values(tid)["sessions"]["plan"]

    stack.resume(tid, {"action": "reject", "note": "fix the plan"})
    assert stack.interrupt_kind(tid) == "gate1"
    # The reject resumed S1 with the note (round 2) ...
    sessions = stack.mock_state()["sessions"]
    assert len(sessions[s1]["prompts"]) == 2

    stack.resume(tid, {"action": "escalate", "note": None})
    stack.resume(tid, {"action": "restart"})
    assert stack.interrupt_kind(tid) == "gate1"

    after = stack.values(tid)
    s2 = after["sessions"]["plan"]
    assert s2 != s1
    sessions = stack.mock_state()["sessions"]
    assert len(sessions[s1]["prompts"]) == 2  # the old session got nothing more
    fresh = sessions[s2]["prompts"]
    assert len(fresh) == 1
    assert "PLANNING stage" in fresh[0]
    assert "You are being re-run" not in fresh[0]
    # The reject's feedback is cleared by the restart.
    assert not (after.get("feedback") or "").strip()


def test_escalation_continue_keeps_the_checkout(stack):
    """The contract Issue 4 deliberately did NOT change: ``continue`` still
    resumes the run where it paused — the worktree and branch are KEPT (the
    retry needs the checkout), and no cleanup runs. Live regression guard
    for the restart/continue split in the escalation node."""
    name = "it-continue-keeps"
    config = stack.put_config(name, _minimal(name))
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=name, config=config)
    before = stack.values(tid)
    wt, branch = before["worktree"], before["branch"]
    s1 = before["sessions"]["plan"]
    assert wt and branch

    stack.resume(tid, {"action": "escalate", "note": None})
    stack.resume(tid, {"action": "continue"})
    # A manual gate escalation's continue returns to the gate ...
    assert stack.interrupt_kind(tid) == "gate1"
    after = stack.values(tid)
    # ... keeping the checkout: nothing was removed, the branch + worktree
    # stand, and the session is untouched (no fresh-session reset).
    ms = stack.mock_state()
    assert wt not in ms["removed_worktrees"]
    assert branch not in ms["removed_branches"]
    assert after["worktree"] == wt
    assert after["branch"] == branch
    assert after["sessions"]["plan"] == s1
    assert len(ms["sessions"][s1]["prompts"]) == 1


def test_restart_with_rewritten_title_cuts_a_new_branch(stack):
    """The edit-issue restart carries a rewritten title: the fresh branch's
    slug derives from the NEW title (the old branch was deleted first, so
    the new slug is free) — and the restarted issue text is the new one."""
    name = "it-restart-title"
    config = stack.put_config(name, _minimal(name))
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=name, config=config)
    assert stack.interrupt_kind(tid) == "gate1"

    stack.resume(tid, {"action": "escalate", "note": None})
    # The edit-issue page's restart decision: issue + title rewritten.
    stack.resume(
        tid,
        {"action": "restart", "issue": "Ship the widget", "title": "Ship the widget"},
    )
    assert stack.interrupt_kind(tid) == "gate1"

    after = stack.values(tid)
    ms = stack.mock_state()
    assert BRANCH in ms["removed_branches"]  # the old branch went
    assert after["branch"] == "issue/ship-the-widget"
    assert "issue/ship-the-widget" in ms["branches"]
    assert after["issue"] == "Ship the widget"


def test_restart_removes_the_test_worktree_too(stack):
    """Restart deletes BOTH checkouts (dev + test) and the branch — the
    testing server's local copy included — with the terminals' cleanup,
    then re-runs from the first stage."""
    name = "it-restart-both"
    config = stack.put_config(
        name,
        [
            PLAN_STAGE,
            GATE1,
            {"id": "implement", "kind": "implement"},
            {"id": "test", "kind": "test"},
            {"id": "gate2", "kind": "gate"},
        ],
    )
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=name, config=config)
    stack.resume(tid, {"action": "approve", "note": None})
    assert stack.interrupt_kind(tid) == "gate2"

    before = stack.values(tid)
    dev_wt, test_wt = before["worktree"], before["test_worktree"]
    # (One mock server hosts every role, so the test stage's worktree
    # lookup can legitimately reuse the dev checkout — the unit test makes
    # the same trade; what matters is that BOTH fields are set and that
    # restart removes every checkout the state records.)
    assert dev_wt and test_wt

    stack.resume(tid, {"action": "escalate", "note": None})
    stack.resume(tid, {"action": "restart"})
    assert stack.interrupt_kind(tid) == "gate1"

    ms = stack.mock_state()
    assert dev_wt in ms["removed_worktrees"]
    assert test_wt in ms["removed_worktrees"]
    assert BRANCH in ms["removed_branches"]
    after = stack.values(tid)
    assert after["worktree"]  # the dev checkout is re-materialized
    esc = _escalated_events(after)
    assert esc[-1]["delta"]["worktrees"] == "removed dev + test"
    assert esc[-1]["delta"]["branches"] == "removed dev + origin + test"
