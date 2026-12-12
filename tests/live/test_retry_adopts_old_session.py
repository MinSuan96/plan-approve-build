"""LIVE integration tests — issue: "Retry should always use an old session".

The unit suite (``tests/test_graph.py``) proves the adoption contracts
in-process over a MemorySaver + fake store. These tests prove the SAME
contracts through the REAL stack — real Aegra server, real Postgres
checkpointer + store, real interrupt/resume, real graph factory, real
OpenCode client code over HTTP — which is where the fix's moving parts
actually meet:

- the store-side session tracking (``pipeline/sessions/<thread_id>``) is
  written through the REAL store before the wait, and the retry ADOPTS the
  failed attempt's session from it (the failed node never returned, so the
  id never reached ``state.sessions``);
- an escalation ``continue`` after a hard failure (``stage_error``) resumes
  the triggering node's OLD session with the feedback-only CONTINUE
  continuation — never the full stage template;
- the pr stage's draft path carries a CONTINUE ``retry_prompt`` too;
- the shell stages (verify) adopt the tracked session across a hard
  failure's retry (session continuity, no prompts involved);
- the adopted session is interrupted best-effort before the new prompt (the
  dead run's orphan generation);
- an escalation ``restart`` WIPES the store tracking (``clear_tracked_
  sessions``) so the restarted pipeline starts genuinely fresh — without
  the wipe, the adoption above would resurrect the old run's sessions.

The mock OpenCode server's ``/_mock/fail`` control (added with this suite)
drives the hard failures: the next N prompts (or session-shell commands)
die like a crashed OpenCode server, and the failed prompt/command is not
recorded — exactly the shape the adoption fix targets.

Booting: see ``tests/live/conftest.py`` (isolated postgres, mock OpenCode,
``aegra serve`` from THIS checkout, then ``PAB_LIVE=1``).
"""

from __future__ import annotations

from tests.live.conftest import STACK_URL

PLAN_STAGE = {"id": "plan", "kind": "plan"}
GATE1 = {"id": "gate1", "kind": "gate"}


def _tracked(stack, tid: str) -> dict:
    """The thread's store-side session tracking: key -> item value."""
    items = stack.store_search(["pipeline", "sessions", tid])
    return {item["key"]: item["value"] for item in items}


def _escalated_events(values: dict) -> list[dict]:
    return [
        e for e in (values.get("timeline") or []) if e.get("node") == "escalated"
    ]


# --------------------------------------------------------------------------
# 1. The core bug: stage_error -> continue must reuse the old session
# --------------------------------------------------------------------------


def test_stage_error_continue_reuses_the_failed_run_session(stack):
    """The implement agent explodes mid-prompt (the session exists — it was
    tracked before the wait — but the node never RETURNED, so the id never
    reached ``state.sessions``). ``continue`` starts a NEW run: the retried
    node must ADOPT the tracked session, interrupt it best-effort (the dead
    run's generation may still be in flight), and send ONLY the CONTINUE
    continuation carrying the error — never the full IMPLEMENT template."""
    config = stack.put_config(
        "it-adopt-implement",
        [PLAN_STAGE, GATE1, {"id": "implement", "kind": "implement"}, {"id": "gate2", "kind": "gate"}],
    )
    tid = stack.create_thread()
    stack.start(tid, "Adopt the old session", config_name=config["name"], config=config)
    s_plan = stack.values(tid)["sessions"]["plan"]

    stack.mock_fail(prompts=1)  # the implement agent explodes
    stack.resume(tid, {"action": "approve", "note": None})
    state = stack.state(tid)
    values = state["values"]
    assert values["status"] == "escalated", values.get("status")
    intr = state["interrupts"][0]["value"]
    assert intr["kind"] == "escalation"
    assert intr["node"] == "implement"
    assert intr["reason"] == "stage_error"
    error = intr["error"]
    assert "agent exploded" in error

    # The failed attempt's session lives ONLY in the store tracking.
    failed_session = _tracked(stack, tid)["implement"]["session"]
    assert failed_session
    assert failed_session not in (values.get("sessions") or {})  # state never got it
    assert stack.interrupt_kind(tid) == "escalation"

    # Continue retries the failing node with the error as feedback.
    stack.resume(tid, {"action": "continue", "feedback": "keep the diff small"})
    assert stack.interrupt_kind(tid) == "gate2"
    after = stack.values(tid)
    assert after["stage_error"] is None  # cleared on success

    # The retried node RESUMED the failed run's session ...
    assert after["sessions"]["implement"] == failed_session
    # ... it was interrupted best-effort first (the adoption's orphan guard) ...
    assert failed_session in stack.mock_state()["interrupts"]
    # ... and the ONLY prompt it ever received is the CONTINUE continuation
    # with the error + the user's guidance (error first) — the failed
    # attempt's prompt never landed (the mock died before recording it), and
    # the full IMPLEMENT template was never re-injected.
    prompts = stack.mock_state()["sessions"][failed_session]["prompts"]
    assert len(prompts) == 1
    assert prompts[0].startswith("You are being re-run")
    assert "agent exploded" in prompts[0]
    assert "keep the diff small" in prompts[0]
    assert prompts[0].index("agent exploded") < prompts[0].index("keep the diff small")
    assert "IMPLEMENTATION stage" not in prompts[0]
    # The plan session is untouched throughout.
    assert after["sessions"]["plan"] == s_plan


# --------------------------------------------------------------------------
# 2. The pr stage: hard failure -> continue adopts + CONTINUE retry_prompt
# --------------------------------------------------------------------------


def test_pr_stage_error_continue_reuses_the_old_session(stack):
    """The pr stage's round-1 draft path now carries a CONTINUE retry
    prompt. Here the agent drafts fine but the GitHub API rejects the fake
    token (this stack has no real GitHub) — the stage escalates AFTER the
    session was created + tracked. ``continue`` must adopt that session and
    send only the CONTINUE continuation (never the PR template again); the
    PR creation then fails again and escalates — the adoption is proven by
    the session's prompt history."""
    # Seed the github config so the pr node gets PAST client resolution and
    # the agent draft runs; PR creation itself fails (fake token, 401).
    # CLEANUP: the store persists across runs (the fixture only resets the
    # mock) — a leaked github config would flip later runs' "no GitHub"
    # expectations (test_pr_gate_release), so the seed goes after us.
    stack.store_put(["pipeline", "github"], "config", {"owner": "octo", "token": "ghp_fake_token"})
    try:
        config = stack.put_config(
            "it-adopt-pr",
            [PLAN_STAGE, GATE1, {"id": "pr", "kind": "pr"}, {"id": "gate3", "kind": "gate"}],
        )
        tid = stack.create_thread()
        stack.start(tid, "PR adoption", config_name=config["name"], config=config)
        stack.resume(tid, {"action": "approve", "note": None})

        state = stack.state(tid)
        values = state["values"]
        assert values["status"] == "escalated", values.get("status")
        intr = state["interrupts"][0]["value"]
        assert intr["kind"] == "escalation"
        assert intr["node"] == "pr"
        assert intr["reason"] == "stage_error"
        error = intr["error"]
        assert "github" in error.lower()

        pr_session = _tracked(stack, tid)["pr"]["session"]
        assert pr_session and pr_session not in (values.get("sessions") or {})

        # Continue: the pr node adopts the session; the draft's CONTINUE
        # continuation carries the error; PR creation fails again ->
        # escalated. (The retry fails again, so the node never RETURNS —
        # state.sessions still carries no pr id: proof enough that WITHOUT
        # adoption the retry would have created a THIRD session. The
        # adoption itself is proven by the session's prompt history + the
        # tracking staying on the same id.)
        stack.resume(tid, {"action": "continue"})
        state = stack.state(tid)
        assert state["interrupts"][0]["value"]["kind"] == "escalation"
        after = stack.values(tid)
        assert "pr" not in (after.get("sessions") or {})
        assert _tracked(stack, tid)["pr"]["session"] == pr_session

        prompts = stack.mock_state()["sessions"][pr_session]["prompts"]
        assert len(prompts) == 2
        assert "PULL REQUEST stage" in prompts[0]  # the failed run's draft template
        assert prompts[1].startswith("You are being re-run")  # the retry's continuation
        assert "github" in prompts[1].lower()
        assert "PULL REQUEST stage" not in prompts[1]  # the template is NEVER re-injected
    finally:
        # Tear the seed down (best-effort): a leaked github config flips
        # later runs' "no GitHub on this stack" expectations.
        stack.client.request(
            "DELETE",
            f"{STACK_URL}/store/items",
            json={"namespace": ["pipeline", "github"], "key": "config"},
        )


# --------------------------------------------------------------------------
# 3. Shell stages: verify hard failure -> continue keeps ONE session
# --------------------------------------------------------------------------


def test_verify_stage_error_continue_reuses_the_old_session(stack):
    """The verify stage's command dies server-side (the session-shell POST
    500s like a crashed OpenCode) AFTER the session was created + tracked.
    ``continue`` must adopt that session (killing any running shell
    best-effort) and run the command THERE — the rounds keep accumulating
    in ONE session. Nothing is prompted, so the proof is the recorded
    shell's session id."""
    config = stack.put_config(
        "it-adopt-verify",
        [
            PLAN_STAGE,
            GATE1,
            {"id": "verify", "kind": "verify", "work": {"command": "make ci-demo"}},
            {"id": "gate2", "kind": "gate"},
        ],
    )
    tid = stack.create_thread()
    stack.start(tid, "Shell adoption", config_name=config["name"], config=config)
    # Arm BEFORE the approve: the gate1 resume runs the verify stage in the
    # SAME run, so the failure must be live when the command POSTs.
    stack.mock_fail(shells=1)  # the verify command dies server-side
    stack.resume(tid, {"action": "approve", "note": None})
    state = stack.state(tid)
    assert state["values"]["status"] == "escalated", state["values"].get("status")
    intr = state["interrupts"][0]["value"]
    assert intr["kind"] == "escalation"
    assert intr["node"] == "verify"
    assert intr["reason"] == "stage_error"

    verify_session = _tracked(stack, tid)["verify"]["session"]
    assert verify_session
    assert verify_session not in (state["values"].get("sessions") or {})
    # The failed command was NOT recorded (the server died mid-command).
    shells = stack.mock_state()["shells"]
    assert [s for s in shells.values() if "ci-demo" in (s.get("command") or "")] == []

    # Continue: the verify node adopts the session and runs the command in it.
    stack.resume(tid, {"action": "continue"})
    assert stack.interrupt_kind(tid) == "gate2"
    after = stack.values(tid)
    assert after["verify_status"] == "pass"
    assert after["sessions"]["verify"] == verify_session
    shells = stack.mock_state()["shells"]
    ci_shells = [s for s in shells.values() if "ci-demo" in (s.get("command") or "")]
    assert len(ci_shells) == 1  # the retry's command ran exactly once ...
    assert ci_shells[0]["session"] == verify_session  # ... IN the old session


# --------------------------------------------------------------------------
# 4. Restart: the store tracking goes with state.sessions (fresh start)
# --------------------------------------------------------------------------


def test_restart_wipes_the_store_tracking(stack):
    """``restart`` is the one intentional fresh start: it clears
    ``state.sessions`` AND wipes the store tracking (``clear_tracked_
    sessions``) — the retry's adoption source. Observable: a LATER stage's
    tracking item (the failed implement's) must be gone after the restart,
    while the re-run's own stages track their NEW sessions. Without the
    wipe, the implement item would still point at the old run's session."""
    config = stack.put_config(
        "it-restart-wipe",
        [PLAN_STAGE, GATE1, {"id": "implement", "kind": "implement"}],
    )
    tid = stack.create_thread()
    stack.start(tid, "Restart wipes tracking", config_name=config["name"], config=config)
    s1 = stack.values(tid)["sessions"]["plan"]

    stack.mock_fail(prompts=1)  # the implement agent explodes
    stack.resume(tid, {"action": "approve", "note": None})
    assert stack.interrupt_kind(tid) == "escalation"
    before = _tracked(stack, tid)
    s_impl_failed = before["implement"]["session"]
    assert s_impl_failed and before["plan"]["session"] == s1

    stack.resume(tid, {"action": "restart"})
    assert stack.interrupt_kind(tid) == "gate1"  # the restarted run re-paused

    after = stack.values(tid)
    s2 = after["sessions"]["plan"]
    assert s2 and s2 != s1
    # The old sessions got nothing more: the failed implement session died
    # mid-prompt — its template never landed.
    sessions = stack.mock_state()["sessions"]
    assert len(sessions[s1]["prompts"]) == 1
    assert sessions[s_impl_failed]["prompts"] == []
    # The tracking trail: the plan item points at the NEW session; the
    # failed implement's item is GONE (deleted) or tombstoned (falsy
    # session) — never the old run's session.
    trail = _tracked(stack, tid)
    assert trail["plan"]["session"] == s2
    impl_item = trail.get("implement")
    assert impl_item is None or not impl_item.get("session"), impl_item
    # The restart's timeline event records the session wipe (what the
    # thread page surfaces alongside worktrees/branches).
    esc = _escalated_events(after)
    assert esc, "the restart must record an 'escalated' timeline event"
    assert esc[-1]["delta"].get("sessions") == "cleared"


# --------------------------------------------------------------------------
# 5. Gate reject (the pre-existing resume path) still works after adoption
# --------------------------------------------------------------------------


def test_gate_reject_after_hard_failure_retry_still_resumes(stack):
    """Regression guard around the adoption: after a hard-failure retry
    succeeded (the session is now IN state), a gate reject on the NEXT gate
    bounces to the target and the retry RESUMES that same state session
    with the CONTINUE continuation — the two channels agree on one session."""
    config = stack.put_config(
        "it-adopt-then-reject",
        [PLAN_STAGE, GATE1, {"id": "implement", "kind": "implement"}, {"id": "gate2", "kind": "gate"}],
    )
    tid = stack.create_thread()
    stack.start(tid, "Adopt then reject", config_name=config["name"], config=config)

    stack.mock_fail(prompts=1)
    stack.resume(tid, {"action": "approve", "note": None})  # -> escalation
    assert stack.interrupt_kind(tid) == "escalation"
    stack.resume(tid, {"action": "continue"})  # -> adoption retry -> gate2
    assert stack.interrupt_kind(tid) == "gate2"
    impl_session = stack.values(tid)["sessions"]["implement"]
    failed_session = _tracked(stack, tid)["implement"]["session"]
    assert impl_session == failed_session

    # Reject at gate2: the bounce re-runs implement — the state session
    # (the adopted one) is reused with the reject's note as continuation.
    stack.resume(tid, {"action": "reject", "note": "simplify the limiter"})
    assert stack.interrupt_kind(tid) == "gate2"
    after = stack.values(tid)
    assert after["sessions"]["implement"] == impl_session
    prompts = stack.mock_state()["sessions"][impl_session]["prompts"]
    # prompt 1: the adoption's CONTINUE (error); prompt 2: the reject's
    # CONTINUE (note). No template ever.
    assert len(prompts) == 2
    assert prompts[0].startswith("You are being re-run")
    assert "agent exploded" in prompts[0]
    assert prompts[1].startswith("You are being re-run")
    assert "simplify the limiter" in prompts[1]
    assert "IMPLEMENTATION stage" not in prompts[0] + prompts[1]
