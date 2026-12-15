"""LIVE integration tests — issue: "pipeline-only retry for pipeline git
actions" (transient fetch/push retry + git_resume resume markers).

The unit suite (``tests/test_graph.py``: the retry schedule, the fail-fast
veto, the three resume sites) proves the contracts in-process over a
MemorySaver with the retry sleeps stubbed. These tests prove the SAME
contracts through the REAL stack — real Aegra server, real Postgres
checkpointer + store, real graph factory, real OpenCode client over HTTP,
REAL ``time.sleep`` backoff — which is where the change could still bite:

- a transient fetch blip self-heals inside the server process (no
  escalation at all) and a persistent one burns the REAL 2s/5s schedule
  before escalating with the retry-exhausted suffix;
- a permanent 403 fails FAST (one attempt, no sleep) — retries never
  mask real errors;
- the implement stage's push failure escalates with the ``resume`` payload
  on the interrupt the dashboard consumes; "continue" re-pushes WITHOUT
  re-prompting the agent (mock prompt counter), recovers the summary from
  the agent's SIGNAL (the store-side item its MCP report wrote), consumes
  ``git_resume``, and the timeline records the pipeline-only retry;
- the marker is human-gated: a second failed re-push escalates AGAIN (no
  automatic continue);
- the test stage's resume parses the verdict from the RECOVERED report;
- a restart clears the stale marker.

Booting: see ``tests/live/conftest.py`` (isolated postgres on 5433, mock
OpenCode on 4100, ``aegra serve`` on 2097, then ``PAB_LIVE=1``).
"""

from __future__ import annotations

import time

from tests.live.conftest import STACK_URL as STACK  # noqa: F401  (documented endpoint home)

ISSUE = "Add rate limiting to /api/build"
PLAN_STAGE = {"id": "plan", "kind": "plan"}
GATE1 = {"id": "gate1", "kind": "gate"}
IMPLEMENT_STAGE = {"id": "implement", "kind": "implement"}
TEST_STAGE = {"id": "test", "kind": "test"}

# The transient blip shape the retry wrapper matches (and the permanent
# 403 it must NOT retry — real git wraps both in "unable to access").
TRANSIENT_FETCH = {
    "command_contains": "git fetch",
    "exit": 128,
    "output": "fatal: unable to access 'https://github.com/o/r.git': Empty reply from server",
}
FETCH_403 = {
    "command_contains": "git fetch",
    "exit": 128,
    "output": "fatal: unable to access 'https://github.com/o/r.git': The requested URL returned error: 403",
}
# A PERMANENT push failure (fails fast — no retry burn) — the resume
# contract's trigger.
PUSH_FAILURE = {
    "command_contains": "HEAD:refs/heads/",
    "exit": 1,
    "output": "remote: error: failed to push some refs (mock failure)",
}


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _shells(stack) -> list[dict]:
    return list(stack.mock_state()["shells"].values())


def _fetch_shells(stack) -> list[dict]:
    return [s for s in _shells(stack) if (s.get("command") or "").strip().startswith("git fetch")]


def _head_push_shells(stack) -> list[dict]:
    """The HEAD pushes (``git push <url> HEAD:refs/heads/<branch>``) — the
    branch-cut, work-stage, and resume pushes. The ``--delete`` cleanups
    are a different command shape and stay out."""
    return [
        s
        for s in _shells(stack)
        if (s.get("command") or "").startswith("git push")
        and "HEAD:refs/heads/" in (s.get("command") or "")
    ]


def _session_with_first_prompt(stack, marker: str) -> str:
    """The mock session whose FIRST prompt carries ``marker`` (a stage's
    template) — session identity via the template, as the live suite does."""
    for sid, sess in stack.mock_state()["sessions"].items():
        prompts = sess.get("prompts") or []
        if prompts and marker in prompts[0]:
            return sid
    raise AssertionError(f"no session with first prompt containing {marker!r}")


def _timeline_events(values: dict, node: str) -> list[dict]:
    return [e for e in (values.get("timeline") or []) if e.get("node") == node]


# --------------------------------------------------------------------------
# 1. Part A — bounded transient retry (real schedule, real process)
# --------------------------------------------------------------------------


def test_transient_fetch_self_heals_without_escalation(stack):
    """The headline behavior, live: two transient fetch failures burn the
    bounded schedule and the THIRD attempt succeeds — the node completes,
    the run pauses at the gate, no escalation ever happens."""
    stack.mock_shell_script([dict(TRANSIENT_FETCH, times=2)])
    config = stack.put_config("it-retry-selfheal", [PLAN_STAGE, GATE1])
    tid = stack.create_thread()
    started = time.monotonic()
    stack.start(tid, ISSUE, config_name=config["name"], config=config)

    # The run PAUSED at the gate (not escalated) — the self-heal worked.
    assert stack.interrupt_kind(tid) == "gate1"
    values = stack.values(tid)
    assert values.get("stage_error") is None, values.get("stage_error")
    assert values.get("plan"), "the plan stage completed"
    # The real backoff ran in the server process: two sleeps (2s + 5s)
    # happened between the attempts — the unit suite stubs them, this
    # proves they are real.
    elapsed = time.monotonic() - started
    assert elapsed >= 6.5, f"the 2s+5s backoff schedule never ran (elapsed {elapsed:.1f}s)"
    # The fetch accounting: the branch-cut fetch burned two transient
    # failures and landed on the third; the sync fetch then succeeded.
    fetches = _fetch_shells(stack)
    failed = [s for s in fetches if s["exit"] != 0]
    assert len(failed) == 2, f"expected exactly two failed attempts: {failed}"
    assert all("Empty reply" in (s.get("output") or "") for s in failed)
    assert fetches[-1]["exit"] == 0, "the retry schedule must end on a success"


def test_persistent_fetch_failure_escalates_after_real_backoff(stack):
    """Every attempt fails transiently -> the REAL schedule is burned (the
    server-side sleeps are observable as wall time) and the escalation
    carries the retry-exhausted suffix — the card stays actionable."""
    stack.mock_shell_script([TRANSIENT_FETCH])
    config = stack.put_config("it-retry-exhausted", [PLAN_STAGE, GATE1])
    tid = stack.create_thread()
    started = time.monotonic()
    stack.start(tid, ISSUE, config_name=config["name"], config=config)

    elapsed = time.monotonic() - started
    assert elapsed >= 6.5, f"the 2s+5s backoff schedule never ran (elapsed {elapsed:.1f}s)"
    assert stack.interrupt_kind(tid) == "escalation"
    intr = stack.state(tid)["interrupts"][0]["value"]
    assert intr["node"] == "plan"
    assert intr["reason"] == "stage_error"
    assert "git fetch failed" in intr["error"]
    assert "retries exhausted after 3 attempts" in intr["error"], intr["error"]
    # Exactly the bounded schedule — no fourth attempt, no runaway.
    fetches = _fetch_shells(stack)
    assert len(fetches) == 3, f"expected exactly 3 fetch attempts: {len(fetches)}"


def test_permanent_fetch_failure_fails_fast(stack):
    """A REAL error (403) is never retried: exactly one attempt, no sleep,
    immediate escalation — retries must not mask real failures."""
    stack.mock_shell_script([FETCH_403])
    config = stack.put_config("it-retry-fastfail", [PLAN_STAGE, GATE1])
    tid = stack.create_thread()
    started = time.monotonic()
    stack.start(tid, ISSUE, config_name=config["name"], config=config)

    elapsed = time.monotonic() - started
    assert elapsed < 3.0, f"the fail-fast path must not sleep (elapsed {elapsed:.1f}s)"
    assert stack.interrupt_kind(tid) == "escalation"
    intr = stack.state(tid)["interrupts"][0]["value"]
    assert intr["node"] == "plan"
    assert "git fetch failed" in intr["error"]
    assert "retries exhausted" not in intr["error"], "a permanent failure must not report retries"
    assert len(_fetch_shells(stack)) == 1, "a 403 must fail on the first attempt"


# --------------------------------------------------------------------------
# 2. Part B — git_resume: continue retries ONLY the git step
# --------------------------------------------------------------------------


def test_implement_push_failure_continue_retries_only_the_push(stack):
    """The pipeline-only retry contract, end to end through the real stack:
    the implement agent finishes and commits, PAB's push fails -> the
    escalation interrupt carries the ``resume`` payload (what the dashboard
    card consumes) -> "continue" re-runs ONLY the push: NO new prompt to
    the agent session, the summary is the RECOVERED final text read back
    over HTTP, ``git_resume`` is consumed, the timeline records it."""
    stack.mock_shell_script([PUSH_FAILURE])
    config = stack.put_config(
        "it-resume-implement", [PLAN_STAGE, GATE1, IMPLEMENT_STAGE]
    )
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=config["name"], config=config)
    assert stack.interrupt_kind(tid) == "gate1"

    # Approve -> the implement agent runs -> the push fails -> escalation.
    # (The plan stage's best-effort branch push fails under the same rule —
    # swallowed, as designed; the run reaching implement is the proof.)
    stack.resume(tid, {"action": "approve", "note": None})
    state = stack.state(tid)
    values = state["values"]
    assert values["status"] == "escalated", values.get("status")
    error = values.get("stage_error") or {}
    assert error.get("node") == "implement", error
    assert "push of" in error.get("error", ""), error
    intr = state["interrupts"][0]["value"]
    assert intr["kind"] == "escalation"
    assert intr["node"] == "implement"
    assert intr["reason"] == "stage_error"
    # The resume payload rides the interrupt — the dashboard's hint and the
    # continue decision's marker both read it from here.
    assert intr.get("resume") == {
        "stage": "implement",
        "op": "push",
        "role": "dev",
    }, intr

    implement_session = _session_with_first_prompt(stack, "IMPLEMENTATION stage")
    assert len(stack.mock_state()["sessions"][implement_session]["prompts"]) == 1

    # The store-side session tracking (written BEFORE the wait) is what the
    # resume path reads — the failed run's updates never committed.
    tracked = stack.store_search(
        ["users", "anonymous", "pipeline", "sessions", tid]
    )
    item = next((i for i in tracked if i.get("key") == "implement"), None)
    assert item is not None, "the implement session must be tracked in the store"
    assert item["value"]["session"] == implement_session
    assert item["value"]["role"] == "dev"

    # Heal the network, then continue: ONLY the push re-runs.
    stack.mock_shell_script([])
    stack.resume(tid, {"action": "continue"})

    values = stack.values(tid)
    assert values["status"] == "done", values.get("status")
    # NO new prompt: the agent's completed work is kept, never re-prompted.
    sessions = stack.mock_state()["sessions"]
    assert len(sessions[implement_session]["prompts"]) == 1, "the agent was re-prompted"
    # Three HEAD pushes: the (swallowed) branch cut, the scripted failure,
    # and the resume push — which LANDED (exit 0, last).
    pushes = _head_push_shells(stack)
    assert len(pushes) == 3, f"expected 3 HEAD pushes: {[p['exit'] for p in pushes]}"
    assert pushes[-1]["exit"] == 0, "the resume push must land"
    # The summary is the RECOVERED final text (read back over HTTP).
    assert values["implement_summary"] == "Implemented the change and committed."
    assert values.get("git_resume") is None, "the marker is consumed on use"
    assert values.get("stage_error") is None
    assert values["attempts"]["implement"] == 1
    # The timeline records the pipeline-only retry.
    events = [
        e for e in _timeline_events(values, "implement") if e["delta"].get("resumed_push")
    ]
    assert events and events[-1]["delta"]["resumed_push"] is True


def test_resume_push_failing_again_escalates_again(stack):
    """The marker is HUMAN-gated: no automatic continue — if the re-push
    fails too, the run escalates AGAIN with the resume payload (the retry
    budget is the human's decision, never the pipeline's)."""
    stack.mock_shell_script([PUSH_FAILURE])
    config = stack.put_config(
        "it-resume-twice", [PLAN_STAGE, GATE1, IMPLEMENT_STAGE]
    )
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=config["name"], config=config)
    stack.resume(tid, {"action": "approve", "note": None})
    intr = stack.state(tid)["interrupts"][0]["value"]
    assert intr["kind"] == "escalation"
    assert intr.get("resume") == {"stage": "implement", "op": "push", "role": "dev"}

    # The network is STILL broken: continue re-pushes -> fails -> escalates
    # again (same payload — the marker re-arms through the failure).
    stack.resume(tid, {"action": "continue"})
    state = stack.state(tid)
    assert state["values"]["status"] == "escalated"
    intr = state["interrupts"][0]["value"]
    assert intr["kind"] == "escalation"
    assert intr["node"] == "implement"
    assert intr.get("resume") == {"stage": "implement", "op": "push", "role": "dev"}
    # The agent was never re-prompted across either attempt.
    implement_session = _session_with_first_prompt(stack, "IMPLEMENTATION stage")
    assert len(stack.mock_state()["sessions"][implement_session]["prompts"]) == 1
    # Three HEAD pushes: branch cut, first failure, resume failure. No
    # fourth — the second escalation happened BEFORE any re-run.
    assert len(_head_push_shells(stack)) == 3


def test_test_stage_push_resume_recovers_the_verdict(stack):
    """The testing server's resume site: the test agent's report is
    recovered from its session, ONLY the push re-runs, and the pass/fail
    routing parses the RECOVERED text (verdict unchanged)."""
    stack.mock_shell_script([dict(PUSH_FAILURE, ordinal=3)])  # the TEST push fails
    config = stack.put_config(
        "it-resume-test", [PLAN_STAGE, GATE1, IMPLEMENT_STAGE, TEST_STAGE]
    )
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=config["name"], config=config)
    stack.resume(tid, {"action": "approve", "note": None})

    state = stack.state(tid)
    values = state["values"]
    assert values["status"] == "escalated", values.get("status")
    error = values.get("stage_error") or {}
    assert error.get("node") == "test", error
    intr = state["interrupts"][0]["value"]
    assert intr["kind"] == "escalation"
    assert intr.get("resume") == {"stage": "test", "op": "push", "role": "test"}, intr
    test_session = _session_with_first_prompt(stack, "TESTING stage")
    assert len(stack.mock_state()["sessions"][test_session]["prompts"]) == 1

    # Heal the network, then continue: the resume path re-pushes and parses
    # the verdict from the recovered report (the mock's PASS template).
    stack.mock_shell_script([])
    stack.resume(tid, {"action": "continue"})

    values = stack.values(tid)
    assert values["status"] == "done", values.get("status")
    sessions = stack.mock_state()["sessions"]
    assert len(sessions[test_session]["prompts"]) == 1, "the test agent was re-prompted"
    pushes = _head_push_shells(stack)
    assert len(pushes) == 4, f"expected 4 HEAD pushes: {[p['exit'] for p in pushes]}"
    assert pushes[-1]["exit"] == 0, "the resume push must land"
    assert values["test_status"] == "pass", values.get("test_status")
    assert "VERDICT: pass" in (values.get("test_output") or ""), "the RECOVERED report"
    assert values.get("git_resume") is None
    assert values["attempts"]["test"] == 1


def test_resume_falls_back_to_a_full_run_when_the_report_is_lost(stack):
    """The fallback contract, live: recovery is keyed on the agent's SIGNAL —
    when the report itself is gone (never made / cleared), the resume path
    recovers nothing and falls back to the FULL node run (a NEW session is
    created and prompted, the run never crashes), and the timeline records
    the fallback loudly. The session's liveness no longer matters: the report
    lives in the store, readable even when the session is gone — the mock
    reset below loses the session too, but the SIGNAL deletion is the trigger."""
    stack.mock_shell_script([PUSH_FAILURE])
    config = stack.put_config(
        "it-resume-fallback", [PLAN_STAGE, GATE1, IMPLEMENT_STAGE]
    )
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=config["name"], config=config)
    stack.resume(tid, {"action": "approve", "note": None})
    intr = stack.state(tid)["interrupts"][0]["value"]
    assert intr["kind"] == "escalation"
    assert intr.get("resume") == {"stage": "implement", "op": "push", "role": "dev"}
    implement_session = _session_with_first_prompt(stack, "IMPLEMENTATION stage")

    # The agent's REPORT is gone — the signal item is the recovery source, so
    # deleting it is what triggers the fallback (the session's liveness no
    # longer matters; the reset below loses it too) — AND the push network is
    # healed (the reset clears the shell scripting too).
    stack.mock_reset()
    stack.client.request(
        "DELETE",
        f"{STACK}/store/items",
        json={"namespace": ["pipeline", "mcp", "signals", tid], "key": "implement"},
    )

    stack.resume(tid, {"action": "continue"})
    values = stack.values(tid)
    assert values["status"] == "done", values.get("status")
    # The fallback ran the FULL node: a NEW session was created and prompted
    # (the old one is gone) — the run completed, never a crash.
    new_session = values["sessions"]["implement"]
    assert new_session != implement_session
    sessions = stack.mock_state()["sessions"]
    prompts = sessions[new_session]["prompts"]
    assert len(prompts) == 1
    assert "IMPLEMENTATION stage" in prompts[0]
    # Loud via the timeline: the fallback is recorded, never silent.
    events = [
        e
        for e in _timeline_events(values, "implement")
        if e["delta"].get("resumed_push") is False
    ]
    assert events, "the fallback must record a resumed_push=False timeline event"
    assert "full node run" in events[-1]["delta"]["note"]
    assert values.get("git_resume") is None


def test_restart_clears_the_resume_marker(stack):
    """A restart is a fresh start: the stale push marker must not fire —
    ``git_resume`` clears and the restarted pipeline resets the workspace IN
    PLACE (the branch + worktree survive, hard-reset to the start ref) and
    runs the plan stage normally."""
    stack.mock_shell_script([PUSH_FAILURE])
    config = stack.put_config(
        "it-resume-restart", [PLAN_STAGE, GATE1, IMPLEMENT_STAGE]
    )
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=config["name"], config=config)
    stack.resume(tid, {"action": "approve", "note": None})
    intr = stack.state(tid)["interrupts"][0]["value"]
    assert intr["kind"] == "escalation"
    assert intr.get("resume") == {"stage": "implement", "op": "push", "role": "dev"}
    old_plan = stack.values(tid)["sessions"]["plan"]

    stack.resume(tid, {"action": "restart"})
    assert stack.interrupt_kind(tid) == "gate1", "the restarted run re-paused at gate1"
    after = stack.values(tid)
    assert after.get("git_resume") is None, "a stale push marker must not survive a restart"
    assert after["attempts"] == {"plan": 1}, after.get("attempts")
    # Fresh session (the workspace reset IN PLACE — the branch survives) —
    # the marker never fired anywhere.
    assert after["sessions"]["plan"] != old_plan
    implement_session = _session_with_first_prompt(stack, "IMPLEMENTATION stage")
    assert len(stack.mock_state()["sessions"][implement_session]["prompts"]) == 1