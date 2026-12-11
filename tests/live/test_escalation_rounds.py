"""LIVE integration tests — the escalation RETRY contract over the REAL stack.

The unit suite (``tests/test_graph.py``) proves the retry contract
in-process over a MemorySaver. These tests prove the same through real HTTP:
a real Aegra server with a real Postgres checkpointer (real interrupt/resume
replay), the real factory graph (store-pinned config), the real OpenCode
client — only the OpenCode server itself is faked
(:mod:`tests.live.mock_opencode_server`, extended with the ``/_mock/shell``
and ``/_mock/fail_prompts`` control endpoints).

The issue's three promises, end to end:

1. the retry does NOT reset the round count — the retried node runs as the
   NEXT round (3 -> 4), the already-exhausted cap re-fires on its failure,
   and the ``<stage>#<run>`` store side items keep per-run keys (the retry's
   run gets its OWN key instead of overwriting the archived run 1);
2. the action was renamed continue -> retry — the new name is what the
   dashboard sends and what ``escalation_choice`` stores; the legacy
   ``"continue"`` (threads checkpointed at an escalation before the rename)
   still resumes and is NORMALIZED to ``"retry"``;
3. the escalation interrupt payload carries the SOURCE round — the round the
   escalation came from (the cap's bounce-target count / the failed run /
   the gate's pass), not the plan pass counter.
"""

from __future__ import annotations

import os

# Same default as the suite's conftest (the gate checks this endpoint too).
# Read directly rather than importing conftest: the repo root carries its own
# conftest.py, and under pytest's basename imports ``sys.modules["conftest"]``
# may be that one.
MOCK_URL = os.environ.get("PAB_LIVE_MOCK_URL", "http://127.0.0.1:4100")

ISSUE = "Add rate limiting to /api/build"

PLAN_STAGE = {"id": "plan", "kind": "plan"}
GATE1 = {"id": "gate1", "kind": "gate"}


def _interrupt(stack, thread_id: str) -> dict:
    """The pending interrupt's full payload (the dashboard reads the same
    ``state.interrupts[0].value``)."""
    interrupts = stack.state(thread_id).get("interrupts") or []
    assert interrupts, "expected a pending interrupt"
    return interrupts[0].get("value") or {}


def _side_keys(stack, thread_id: str) -> set[str]:
    """The thread's store side-item keys (the ``<stage>#<run>`` per-run
    outputs + the latest-per-stage keys). The HTTP store search auto-prefixes
    the user scope, so the RELATIVE namespace finds the graph's writes."""
    items = stack.store_search(["pipeline", "outputs", thread_id])
    return {it["key"] for it in items}


def _agent_session(stack, marker: str) -> dict:
    """The mock session whose FIRST prompt (the template) contains
    ``marker`` — round 2+ prompts are CONTINUE continuations."""
    sessions = stack.mock_state()["sessions"]
    found = {
        sid: s
        for sid, s in sessions.items()
        if s["prompts"] and marker in s["prompts"][0]
    }
    assert len(found) == 1, f"expected exactly one {marker!r} session, got {list(found)}"
    return next(iter(found.values()))


# --------------------------------------------------------------------------
# 1. the retry does not consume a round — the count CONTINUES
# --------------------------------------------------------------------------


def test_verify_cap_retry_continues_the_round_count(stack):
    """The issue's core promise over the real stack: a verify loop capped at
    MAX_ROUNDS escalates with the SOURCE round (3); ``retry`` runs the
    triggering node as the NEXT round (implement #4 — the counters are NOT
    reset), its failure re-fires the exhausted cap, and the re-escalation
    carries the CONTINUED round (4). The per-run store side items prove the
    collision fix as well: run 4 gets its OWN ``implement#4`` key while the
    archived ``implement#1..3`` survive untouched."""
    name = "it-esc-rounds"
    config = stack.put_config(
        name,
        [
            PLAN_STAGE,
            GATE1,
            {"id": "implement", "kind": "implement"},
            {"id": "verify", "kind": "verify"},
            {"id": "gate2", "kind": "gate"},
        ],
    )
    # CI red on every run: "make test" exits 1 (the verify stage's default
    # command) — the loop bounces to implement until the cap.
    r = stack.client.post(
        f"{MOCK_URL}/_mock/shell",
        json={"rules": [{"contains": "make test", "exit": 1, "output": "FAIL: tests failed"}]},
    )
    assert r.status_code == 200, r.text

    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=name, config=config)
    assert stack.interrupt_kind(tid) == "gate1"
    stack.resume(tid, {"action": "approve", "note": None})

    # Capped: implement ran 3 times, verify matched — escalation with the
    # SOURCE round (the bounce target's run count at cap time).
    intr = _interrupt(stack, tid)
    assert intr["kind"] == "escalation"
    assert intr["node"] == "implement"
    assert intr["reason"] == "verify_failed"
    assert intr["round"] == 3  # the SOURCE round, not the plan counter (1)
    values = stack.values(tid)
    assert values["verify_status"] == "fail_capped"
    assert values["attempts"]["implement"] == 3
    assert {"implement#1", "implement#2", "implement#3"} <= _side_keys(stack, tid)

    # Retry: NO counter reset — implement runs as round 4, verify fails
    # again, the exhausted cap re-fires, and the human is asked again with
    # the count CONTINUING (no reset to 1).
    stack.resume(tid, {"action": "retry"})
    intr = _interrupt(stack, tid)
    assert intr["kind"] == "escalation"
    assert intr["reason"] == "verify_failed"
    assert intr["round"] == 4  # the continued round — the count keeps climbing
    values = stack.values(tid)
    assert values["escalation_choice"] == "retry"  # the renamed action, stored
    assert values["attempts"]["implement"] == 4  # round 4 — NOT reset to 1
    keys = _side_keys(stack, tid)
    assert "implement#4" in keys  # the retry's run got its OWN key ...
    assert {"implement#1", "implement#2", "implement#3"} <= keys  # ... archives intact
    assert "verify#4" in keys  # the shell stage's runs are keyed per-run too

    # The implement session was CONTINUED 4 times (same session — retry keeps
    # the checkout and the session; the count never restarted).
    implement = _agent_session(stack, "IMPLEMENTATION stage")
    assert len(implement["prompts"]) == 4


# --------------------------------------------------------------------------
# 2. the rename continue -> retry (with the legacy alias)
# --------------------------------------------------------------------------


def test_retry_action_resumes_and_stores_retry(stack):
    """The dashboard's new name end to end: ``retry`` resumes the decision
    point, routes back to the triggering node, and ``escalation_choice``
    stores exactly "retry" (never the legacy name)."""
    name = "it-esc-retry-name"
    config = stack.put_config(name, [PLAN_STAGE, GATE1])
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=name, config=config)
    assert stack.interrupt_kind(tid) == "gate1"

    stack.resume(tid, {"action": "escalate", "note": None})
    assert stack.interrupt_kind(tid) == "escalation"
    stack.resume(tid, {"action": "retry"})

    assert stack.interrupt_kind(tid) == "gate1"  # back at the gate
    values = stack.values(tid)
    assert values["escalation_choice"] == "retry"


def test_legacy_continue_alias_still_resumes(stack):
    """Threads checkpointed at an escalation BEFORE the rename resume with
    the OLD name (an old dashboard/client still has the payload in hand):
    the real graph accepts "continue" as a deprecated alias, retries like
    "retry" does, and NORMALIZES the stored choice to "retry"."""
    name = "it-esc-legacy-alias"
    config = stack.put_config(name, [PLAN_STAGE, GATE1])
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=name, config=config)
    assert stack.interrupt_kind(tid) == "gate1"

    stack.resume(tid, {"action": "escalate", "note": None})
    assert stack.interrupt_kind(tid) == "escalation"
    stack.resume(tid, {"action": "continue"})  # the LEGACY name

    assert stack.interrupt_kind(tid) == "gate1"  # retried, back at the gate
    values = stack.values(tid)
    assert values["escalation_choice"] == "retry"  # normalized, not "continue"


# --------------------------------------------------------------------------
# 3. the escalation payload carries the CORRECT source round
# --------------------------------------------------------------------------


def test_manual_gate_escalation_round_follows_gate_passes(stack):
    """A manual gate escalation's source round is THIS GATE'S pass number:
    after a reject re-pauses the gate at its second pass, the escalation
    carries round 2 (the old payload sent the plan pass counter — almost
    always 1 — which was wrong for every escalation type)."""
    name = "it-esc-gate-round"
    config = stack.put_config(name, [PLAN_STAGE, GATE1])
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=name, config=config)
    assert stack.interrupt_kind(tid) == "gate1"  # first pass

    stack.resume(tid, {"action": "reject", "note": "rethink"})
    assert stack.interrupt_kind(tid) == "gate1"  # second pass

    stack.resume(tid, {"action": "escalate", "note": None})
    intr = _interrupt(stack, tid)
    assert intr["kind"] == "escalation"
    assert intr["gate"] == "gate1"
    assert intr["previous"] == "plan"
    assert intr["round"] == 2  # the gate's SECOND pass — not the plan counter


def test_stage_error_round_is_the_failed_run(stack):
    """A hard agent failure (stage_error) escalates with the SOURCE round:
    the run that failed (the node card's "round N+1 running…" convention —
    the failed run never bumped the counter). implement's FIRST run fails
    -> round 1; the retry succeeds and the pipeline proceeds."""
    name = "it-esc-stage-error"
    config = stack.put_config(
        name,
        [PLAN_STAGE, GATE1, {"id": "implement", "kind": "implement"}, {"id": "gate2", "kind": "gate"}],
    )
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=name, config=config)
    assert stack.interrupt_kind(tid) == "gate1"

    # The implement agent explodes on its FIRST prompt (hard failure).
    r = stack.client.post(f"{MOCK_URL}/_mock/fail_prompts", json={"remaining": 1})
    assert r.status_code == 200, r.text
    stack.resume(tid, {"action": "approve", "note": None})

    intr = _interrupt(stack, tid)
    assert intr["kind"] == "escalation"
    assert intr["node"] == "implement"
    assert intr["reason"] == "stage_error"
    assert intr["round"] == 1  # the run that failed (attempts + 1)
    assert "agent exploded" in (intr.get("error") or "")

    # Retry recovers: the failure's error joins the feedback channel, the
    # retried implement succeeds, and the pipeline proceeds to gate2.
    stack.resume(tid, {"action": "retry", "feedback": "keep the diff small"})
    assert stack.interrupt_kind(tid) == "gate2"
    values = stack.values(tid)
    assert values["stage_error"] is None  # cleared on success
    assert values["attempts"]["implement"] == 1  # the retry WAS the first completed run
