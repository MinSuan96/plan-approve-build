"""LIVE integration tests — the retry classification policy (error_class).

The unit suite (``tests/test_graph.py``: the classification, the new-session
policy, the resume markers) proves the contracts in-process over a
MemorySaver + fake store. These tests prove the SAME contracts through the
REAL stack — real Aegra server, real Postgres checkpointer + store, real
interrupt/resume, real graph factory, real OpenCode client code over HTTP —
which is where the policy's moving parts actually meet:

- an OPENCODE-class hard failure (the agent prompt dies like a crashed
  OpenCode server) retries an AGENT stage in a BRAND-NEW session: the
  escalation drops the stage's session (state + store tracking — the failed
  node never returned, so the id only ever lived in the tracking) and the
  retried node creates a fresh session with the FULL template + the error as
  feedback; the broken session is never re-prompted;
- a resume marker (a pipeline git/GitHub op failed AFTER the agent's work was
  done) retries ONLY that op — the agent is never re-prompted, the draft is
  recovered from the agent's SIGNAL (the store-side item its MCP report
  wrote); a re-failure re-escalates with the SAME marker (human-gated);
- SHELL stages (verify) are the exception to the new-session policy: their
  session is a command host, so the retry ADOPTS the tracked session and runs
  the command THERE (session continuity, no prompts involved);
- an escalation ``restart`` WIPES the store tracking (``clear_tracked_
  sessions``) so the restarted pipeline starts genuinely fresh — without the
  wipe, the adoption above would resurrect the old run's sessions;
- the gate-reject resume path still agrees with whichever session the retry
  left in state.

The mock OpenCode server's ``/_mock/fail`` control drives the hard failures:
the next N prompts (or session-shell commands) die like a crashed OpenCode
server, and the failed prompt/command is not recorded.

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
# 1. OPENCODE-class hard failure -> the retry creates a NEW session
# --------------------------------------------------------------------------


def test_opencode_error_continue_creates_a_new_session(stack):
    """The implement agent explodes mid-prompt (the session exists — it was
    tracked before the wait — but the node never RETURNED, so the id never
    reached ``state.sessions``). The failure is OPENCODE-class, so ``continue``
    retries the AGENT stage in a BRAND-NEW session: the escalation drops the
    stage's tracking, the retried node creates a fresh session with the FULL
    IMPLEMENT template + the error as feedback — the broken session is never
    re-prompted, never interrupted."""
    config = stack.put_config(
        "it-retry-newsession",
        [PLAN_STAGE, GATE1, {"id": "implement", "kind": "implement"}, {"id": "gate2", "kind": "gate"}],
    )
    tid = stack.create_thread()
    stack.start(tid, "Retry in a new session", config_name=config["name"], config=config)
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
    assert "agent exploded" in (intr.get("error") or "")
    # The failure's class rides the state (the retry policy reads it).
    assert (values.get("escalation") or {}).get("error_class") == "opencode"

    # The failed attempt's session lives ONLY in the store tracking.
    failed_session = _tracked(stack, tid)["implement"]["session"]
    assert failed_session
    assert failed_session not in (values.get("sessions") or {})  # state never got it
    # The failed prompt never landed (the mock died before recording it).
    assert stack.mock_state()["sessions"][failed_session]["prompts"] == []

    # Continue: the new-session policy drops the implement tracking -> the
    # retried node creates a NEW session with the FULL template + feedback.
    stack.resume(tid, {"action": "continue", "feedback": "keep the diff small"})
    assert stack.interrupt_kind(tid) == "gate2"
    after = stack.values(tid)
    assert after["stage_error"] is None  # cleared on success

    new_session = after["sessions"]["implement"]
    assert new_session and new_session != failed_session
    prompts = stack.mock_state()["sessions"][new_session]["prompts"]
    assert len(prompts) == 1
    assert "IMPLEMENTATION stage" in prompts[0]  # the FULL template ...
    assert not prompts[0].startswith("You are being re-run")  # ... never a CONTINUE
    # The error still reached the retry (as feedback in the fresh prompt):
    # the error FIRST, then the user's guidance.
    assert "agent exploded" in prompts[0]
    assert "keep the diff small" in prompts[0]
    assert prompts[0].index("agent exploded") < prompts[0].index("keep the diff small")
    # The broken session: never re-prompted, never interrupted (no adoption
    # here — the orphan-guard interrupt belongs to the adoption path only).
    assert stack.mock_state()["sessions"][failed_session]["prompts"] == []
    assert failed_session not in stack.mock_state()["interrupts"]
    # The tracking moved to the NEW session (the adoption source for the NEXT
    # retry is the fresh one, never the broken one).
    assert _tracked(stack, tid)["implement"]["session"] == new_session
    # The plan session is untouched throughout.
    assert after["sessions"]["plan"] == s_plan


# --------------------------------------------------------------------------
# 2. A resume marker (GitHub op failed after the agent drafted) retries ONLY
#    the op — the agent is never re-prompted
# --------------------------------------------------------------------------


def test_pr_create_failure_continue_retries_only_the_create(stack):
    """The pr stage's agent drafts fine but the GitHub API rejects the fake
    token (this stack has no real GitHub) — a GITHUB-class failure AFTER the
    agent's work, wrapped with the create_pull resume point. ``continue`` must
    retry ONLY the create: the draft is recovered from the agent's SIGNAL, the
    agent is NEVER re-prompted (the prompt history proves it). The create
    fails again (the fake token is still bad) and escalates AGAIN with the
    SAME marker — the retry budget is the human's decision."""
    # Seed the github config so the pr node gets PAST client resolution and
    # the agent draft runs; PR creation itself fails (fake token, 401).
    # CLEANUP: the store persists across runs (the fixture only resets the
    # mock) — a leaked github config would flip later runs' "no GitHub"
    # expectations (test_pr_gate_release), so the seed goes after us.
    stack.store_put(["pipeline", "github"], "config", {"owner": "octo", "token": "ghp_fake_token"})
    try:
        config = stack.put_config(
            "it-retry-prcreate",
            [PLAN_STAGE, GATE1, {"id": "pr", "kind": "pr"}, {"id": "gate3", "kind": "gate"}],
        )
        tid = stack.create_thread()
        stack.start(tid, "PR create resume", config_name=config["name"], config=config)
        stack.resume(tid, {"action": "approve", "note": None})

        state = stack.state(tid)
        values = state["values"]
        assert values["status"] == "escalated", values.get("status")
        intr = state["interrupts"][0]["value"]
        assert intr["kind"] == "escalation"
        assert intr["node"] == "pr"
        assert intr["reason"] == "stage_error"
        # The resume point rides the interrupt (the dashboard's hint + the
        # continue decision's marker both read it from here) and the class is
        # github — NOT opencode, so the new-session policy must NOT fire.
        assert intr["resume"] == {"stage": "pr", "op": "create_pull", "role": "dev"}
        assert (values.get("escalation") or {}).get("error_class") == "github"
        assert "PR creation" in (intr.get("error") or "")

        pr_session = _tracked(stack, tid)["pr"]["session"]
        assert pr_session and pr_session not in (values.get("sessions") or {})
        # The draft ran exactly once (the failed attempt's template).
        prompts = stack.mock_state()["sessions"][pr_session]["prompts"]
        assert len(prompts) == 1
        assert "PULL REQUEST stage" in prompts[0]

        # Continue: the resume path retries ONLY the create — the draft is
        # recovered from the agent's signal, NO new prompt anywhere. The
        # create fails again (the fake token) -> escalated AGAIN with the same
        # marker (human-gated: never an automatic continue).
        stack.resume(tid, {"action": "continue"})
        state = stack.state(tid)
        assert state["values"]["status"] == "escalated", state["values"].get("status")
        intr = state["interrupts"][0]["value"]
        assert intr["kind"] == "escalation"
        assert intr["node"] == "pr"
        assert intr["resume"] == {"stage": "pr", "op": "create_pull", "role": "dev"}
        # The agent was NEVER re-prompted across either attempt (the resume
        # path skipped it both times) and the tracking never moved.
        prompts = stack.mock_state()["sessions"][pr_session]["prompts"]
        assert len(prompts) == 1, "the agent was re-prompted"
        assert _tracked(stack, tid)["pr"]["session"] == pr_session
        # No loud fallback (the draft was recovered): the timeline carries no
        # "agent draft lost" note.
        notes = [
            e
            for e in (state["values"].get("timeline") or [])
            if e.get("node") == "pr" and "draft lost" in (e.get("delta", {}).get("note") or "")
        ]
        assert notes == []
    finally:
        # Tear the seed down (best-effort): a leaked github config flips
        # later runs' "no GitHub on this stack" expectations.
        stack.client.request(
            "DELETE",
            f"{STACK_URL}/store/items",
            json={"namespace": ["pipeline", "github"], "key": "config"},
        )


# --------------------------------------------------------------------------
# 3. Shell stages: the exception to the new-session policy — verify keeps ONE
#    session even on an OPENCODE-class failure
# --------------------------------------------------------------------------


def test_verify_stage_error_continue_reuses_the_old_session(stack):
    """The verify stage's command dies server-side (the session-shell POST
    500s like a crashed OpenCode — an OPENCODE-class failure) AFTER the
    session was created + tracked. But verify is a SHELL stage (its session
    is a command host, not an agent), so the new-session policy must NOT
    fire: ``continue`` adopts that session (killing any running shell
    best-effort) and runs the command THERE — the rounds keep accumulating
    in ONE session. Nothing is prompted, so the proof is the recorded
    shell's session id."""
    config = stack.put_config(
        "it-retry-verify",
        [
            PLAN_STAGE,
            GATE1,
            {"id": "verify", "kind": "verify", "work": {"command": "make ci-demo"}},
            {"id": "gate2", "kind": "gate"},
        ],
    )
    tid = stack.create_thread()
    stack.start(tid, "Shell stage keeps its session", config_name=config["name"], config=config)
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
    # The class IS opencode — the shell-stage exception is what keeps the
    # session (the policy would otherwise drop it).
    assert (state["values"].get("escalation") or {}).get("error_class") == "opencode"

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
    assert after["sessions"]["verify"] == verify_session  # ONE session throughout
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
        "it-retry-restart-wipe",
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
    # mid-prompt — its template never landed. (The restart interrupts every
    # session first, but an interrupt is not a prompt.)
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
# 5. Gate reject (the pre-existing resume path) still works after the
#    new-session retry
# --------------------------------------------------------------------------


def test_gate_reject_after_new_session_retry_still_resumes(stack):
    """Regression guard around the new-session policy: after an OPENCODE-class
    failure's retry landed in a NEW session (now IN state), a gate reject on
    the NEXT gate bounces to the target and the retry RESUMES that same state
    session with the CONTINUE continuation — the two channels agree on one
    session."""
    config = stack.put_config(
        "it-retry-newsession-reject",
        [PLAN_STAGE, GATE1, {"id": "implement", "kind": "implement"}, {"id": "gate2", "kind": "gate"}],
    )
    tid = stack.create_thread()
    stack.start(tid, "New session then reject", config_name=config["name"], config=config)

    stack.mock_fail(prompts=1)
    stack.resume(tid, {"action": "approve", "note": None})  # -> escalation
    assert stack.interrupt_kind(tid) == "escalation"
    # The broken session lives ONLY in the tracking (the node never returned).
    failed_session = _tracked(stack, tid)["implement"]["session"]
    assert failed_session
    stack.resume(tid, {"action": "continue"})  # -> new-session retry -> gate2
    assert stack.interrupt_kind(tid) == "gate2"
    impl_session = stack.values(tid)["sessions"]["implement"]
    # The retry ran in a NEW session (the broken one is gone from the trail).
    assert impl_session and impl_session != failed_session

    # Reject at gate2: the bounce re-runs implement — the state session (the
    # new one) is reused with the reject's note as continuation.
    stack.resume(tid, {"action": "reject", "note": "simplify the limiter"})
    assert stack.interrupt_kind(tid) == "gate2"
    after = stack.values(tid)
    assert after["sessions"]["implement"] == impl_session
    prompts = stack.mock_state()["sessions"][impl_session]["prompts"]
    # prompt 1: the new session's FULL template (with the error as feedback);
    # prompt 2: the reject's CONTINUE (note). The template appears exactly
    # once — the reject never re-injects it.
    assert len(prompts) == 2
    assert "IMPLEMENTATION stage" in prompts[0]
    assert "agent exploded" in prompts[0]
    assert prompts[1].startswith("You are being re-run")
    assert "simplify the limiter" in prompts[1]
    assert "IMPLEMENTATION stage" not in prompts[1]
