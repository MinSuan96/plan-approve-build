"""LIVE integration tests — issue #29: the reject destination is the
HUMAN'S CHOICE, over the REAL stack.

The unit suite (tests/test_graph.py) proves the gate node + compiler wiring
in-process (MemorySaver). These tests prove the same rules through the REAL
Aegra server (real Postgres checkpointer, real interrupt/resume over HTTP):

- the interrupt payload carries the candidate list (``reject_targets`` —
  every stage BEFORE the gate);
- a reject routes to the node the DECISION chose — even when that is NOT the
  old automatic bounce target (the nearest preceding implement stage): the
  regression shape of the removed behavior;
- the decision (state + timeline) records the chosen destination;
- a reject WITHOUT a destination (or with an unknown / forward one) fails
  LOUDLY — the gate node's ValueError rides out over HTTP;
- the failed resume commits NOTHING (the interrupt stays in the checkpoint,
  no decision recorded) and the platform then STRANDS the thread (Aegra
  refuses every subsequent resume — the documented stranded pattern the
  dashboard's decision handler surfaces with guidance; pre-existing platform
  behavior for any node error mid-resume, the mandatory note rule included);
- a legacy ``gate.reject_target`` setting is INERT: it does not leak into the
  candidate list and does not resurrect the old validation semantics (a
  forward legacy value does not make the forward stage a valid target);
- the archive follows the CHOSEN node: the chosen target's output is
  archived at the reject, other stages' outputs are not.

Boots per :mod:`tests.live.conftest` (Postgres 5433, mock OpenCode 4100
with --stack-url, Aegra 2097). Run with the live gate open::

    $env:PAB_LIVE="1";
    uv run pytest tests/live/test_gate_reject_destination_live.py -q
"""

from __future__ import annotations

import httpx

from tests.live.conftest import Stack

# The loop-back shape every test uses: plan -> gate1 -> implement -> gate2.
# gate2 has THREE candidates (plan, gate1, implement) and its nearest
# preceding implement is "implement" — the old automatic bounce target.
# Rejecting gate2 to "plan" therefore routes somewhere the OLD compiler
# could never have chosen: the regression proof of the human's choice.
LOOP_STAGES = [
    {"id": "plan", "kind": "plan"},
    {"id": "gate1", "kind": "gate"},
    {"id": "implement", "kind": "implement"},
    {"id": "gate2", "kind": "gate"},
]


def _resume_raw(stack: Stack, tid: str, decision: dict) -> httpx.Response:
    """A resume that does NOT assert success — the failed-resume tests need
    the raw response (the run fails when the gate node rejects the decision)."""
    return stack.client.post(
        f"{stack.stack_url}/threads/{tid}/runs/wait",
        json={
            "assistant_id": "pipeline",
            "command": {"resume": decision},
        },
        timeout=120,
    )


def _assert_reject_failed_loudly(r: httpx.Response) -> None:
    """The invalid reject FAILED loudly: Aegra surfaces the gate node's
    ValueError either as a 4xx/5xx or (observed) as a 200 whose body carries
    the ``__error__`` wrapper — the run's status is "error" either way. A
    silent success here would mean the mandatory rule is unenforced."""
    assert r.status_code >= 400 or "__error__" in r.text, (
        f"the invalid reject must fail loudly, got {r.status_code}: {r.text[:300]!r}"
    )
    assert "destination" in r.text.lower(), (
        f"the failure must name the missing/invalid destination: {r.text[:300]!r}"
    )


def _assert_stranded(stack: Stack, tid: str) -> None:
    """After a failed resume the platform strands the thread: Aegra refuses
    every subsequent resume (400 "Cannot resume: thread is not in
    interrupted state") while the checkpoint still carries the interrupt.
    This is the documented stranded pattern (the dashboard's decide()
    surfaces it with guidance) — pre-existing platform behavior for ANY node
    error mid-resume (the mandatory note rule included), NOT specific to the
    destination rule. Probed with another bare reject: on a healthy (fixed)
    platform that would fail the same way instead of resuming — the probe
    never mutates the thread."""
    r = _resume_raw(stack, tid, {"action": "reject", "note": "redo"})
    assert (
        r.status_code == 400 and "cannot resume" in r.text.lower()
    ), (
        "after a failed resume the thread is stranded (Aegra refuses every "
        f"resume): got {r.status_code}: {r.text[:200]!r}"
    )


def _gate_events(values: dict) -> list[dict]:
    return [
        e["delta"]["gate"]
        for e in (values.get("timeline") or [])
        if isinstance(e.get("delta"), dict) and "gate" in e["delta"]
    ]


# --------------------------------------------------------------------------
# 1. The happy path over HTTP: the decision's destination IS the route.
# --------------------------------------------------------------------------


def test_gate2_reject_to_chosen_node_routes_and_records(stack):
    """Reject at gate2 with the decision's destination "plan": the loop goes
    back to PLAN (plan re-runs, gate1 re-pauses) — NOT to implement, the
    old automatic bounce target (the nearest preceding implement). The
    decision (state + timeline) records the chosen destination; the payload
    carries the candidate lists at every gate."""
    name = "it-reject-destination-route"
    config = stack.put_config(name, LOOP_STAGES)
    tid = stack.create_thread()
    stack.start(tid, "Add rate limiting to /api/build", config_name=name, config=config)

    # gate1 pauses: its ONLY candidate is the preceding plan stage.
    assert stack.interrupt_kind(tid) == "gate1"
    intr = stack.state(tid)["interrupts"][0]
    assert intr["value"]["reject_targets"] == ["plan"]

    # Approve gate1 -> implement runs -> gate2 pauses (three candidates).
    stack.resume(tid, {"action": "approve", "note": None})
    assert stack.interrupt_kind(tid) == "gate2"
    intr = stack.state(tid)["interrupts"][0]
    assert intr["value"]["reject_targets"] == ["plan", "gate1", "implement"]

    values_before = stack.values(tid)
    assert values_before["attempts"] == {"plan": 1, "implement": 1}

    # Reject at gate2 -> the CHOSEN destination "plan" (the old compiler
    # could only ever have routed this to implement).
    stack.resume(
        tid,
        {
            "action": "reject",
            "note": "rethink the approach from scratch",
            "reject_target": "plan",
        },
    )

    # The loop went back to PLAN: it re-ran and re-paused at gate1.
    # IMPLEMENT did NOT re-run (attempts unchanged) — the route followed
    # the DECISION, not the old nearest-implement bounce.
    assert stack.interrupt_kind(tid) == "gate1"
    values = stack.values(tid)
    assert values["attempts"] == {"plan": 2, "implement": 1}

    # The decision records the chosen destination — state AND timeline.
    assert values["gate"] == {
        "action": "reject",
        "note": "rethink the approach from scratch",
        "reject_target": "plan",
    }
    gate_events = _gate_events(values)
    assert gate_events[-1] == values["gate"]


# --------------------------------------------------------------------------
# 2. The mandatory rule over HTTP: invalid destinations fail loudly; the
#    failed resume commits nothing (and strands the thread — platform).
# --------------------------------------------------------------------------


def test_reject_without_destination_fails_loudly(stack):
    """A bare reject (note, no destination) fails LOUDLY — the gate node's
    ValueError rides out over HTTP — and commits NOTHING: the interrupt
    stays in the checkpoint (the decision card still renders) and the
    recorded decision is untouched. The platform then strands the thread
    (Aegra refuses every subsequent resume — the documented pattern the
    dashboard surfaces with guidance). A fresh thread rejects fine: the
    mandatory rule is not sticky."""
    name = "it-reject-missing-destination"
    config = stack.put_config(name, LOOP_STAGES)
    tid = stack.create_thread()
    stack.start(tid, "Add rate limiting to /api/build", config_name=name, config=config)
    stack.resume(tid, {"action": "approve", "note": None})  # gate1 -> gate2
    assert stack.interrupt_kind(tid) == "gate2"

    # The bare reject fails loudly.
    r = _resume_raw(stack, tid, {"action": "reject", "note": "redo"})
    _assert_reject_failed_loudly(r)

    # Nothing committed: the gate is STILL the pending interrupt (the
    # checkpoint carries it — the dashboard's stranded handler renders the
    # card from it) and the recorded decision is the gate1 approve, NOT a
    # reject.
    assert stack.interrupt_kind(tid) == "gate2"
    values = stack.values(tid)
    assert values["gate"] == {"action": "approve", "note": None}

    # The platform strands the thread after a failed resume.
    _assert_stranded(stack, tid)

    # A fresh thread rejects fine with a valid destination.
    tid2 = stack.create_thread()
    stack.start(tid2, "Add rate limiting to /api/build", config_name=name, config=config)
    stack.resume(
        tid2,
        {"action": "reject", "note": "redo", "reject_target": "plan"},
    )
    assert stack.interrupt_kind(tid2) == "gate1"  # plan re-ran -> gate1
    assert stack.values(tid2)["gate"]["reject_target"] == "plan"


def test_reject_unknown_and_forward_destinations_fail(stack):
    """An UNKNOWN id and a stage AFTER the gate are not valid destinations
    (a reject loops back): both fail loudly (each on a fresh thread — a
    failed resume strands the thread). The valid preceding stage works on a
    fresh thread: the failures are not sticky."""
    name = "it-reject-invalid-destinations"
    stages = [
        {"id": "plan", "kind": "plan"},
        {"id": "gate1", "kind": "gate"},
        {"id": "implement", "kind": "implement"},
    ]
    config = stack.put_config(name, stages)

    def _fresh():
        tid = stack.create_thread()
        stack.start(tid, "Add rate limiting to /api/build", config_name=name, config=config)
        assert stack.interrupt_kind(tid) == "gate1"
        return tid

    # Unknown id -> fails loudly (the error lists the real candidates).
    tid = _fresh()
    r = _resume_raw(
        stack, tid, {"action": "reject", "note": "redo", "reject_target": "nope"}
    )
    _assert_reject_failed_loudly(r)
    assert "plan" in r.text, f"the error must name the candidates: {r.text[:300]!r}"
    assert stack.interrupt_kind(tid) == "gate1"  # the interrupt is still there

    # A stage AFTER the gate -> fails too (the candidate list carries only
    # the preceding stages).
    tid2 = _fresh()
    r = _resume_raw(
        stack, tid2, {"action": "reject", "note": "redo", "reject_target": "implement"}
    )
    _assert_reject_failed_loudly(r)
    assert stack.interrupt_kind(tid2) == "gate1"

    # The valid destination works — the failures are not sticky.
    tid3 = _fresh()
    stack.resume(tid3, {"action": "reject", "note": "redo", "reject_target": "plan"})
    assert stack.interrupt_kind(tid3) == "gate1"  # plan re-ran -> gate1 again
    values = stack.values(tid3)
    assert values["gate"]["reject_target"] == "plan"
    assert values["attempts"] == {"plan": 2}


# --------------------------------------------------------------------------
# 3. Legacy tolerance: the dead setting never comes back to life.
# --------------------------------------------------------------------------


def test_legacy_reject_target_setting_is_inert(stack):
    """A stored config whose gate STILL carries the removed
    ``reject_target`` setting validates (pydantic ignores the unknown field)
    and the stale value is INERT: it does not leak into the candidate list
    and does not resurrect the old semantics — here the legacy value points
    at a stage AFTER the gate (the old schema would have REJECTED this
    config at validation time), and rejecting to it still fails."""
    name = "it-reject-legacy-inert"
    stages = [
        {"id": "plan", "kind": "plan"},
        {"id": "gate1", "kind": "gate", "gate": {"reject_target": "implement"}},
        {"id": "implement", "kind": "implement"},
    ]
    config = stack.put_config(name, stages)
    tid = stack.create_thread()
    stack.start(tid, "Add rate limiting to /api/build", config_name=name, config=config)

    # The config validated and the run reached the gate (the legacy field
    # did not break anything) — the candidates are the PRECEDING stages only.
    assert stack.interrupt_kind(tid) == "gate1"
    intr = stack.state(tid)["interrupts"][0]
    assert intr["value"]["reject_targets"] == ["plan"]

    # The legacy value ("implement", a stage AFTER the gate) is NOT a valid
    # destination — the server validates against the candidate list.
    r = _resume_raw(
        stack, tid, {"action": "reject", "note": "redo", "reject_target": "implement"}
    )
    _assert_reject_failed_loudly(r)

    # The valid destination works — on a fresh thread (the failed resume
    # stranded the first one).
    tid2 = stack.create_thread()
    stack.start(tid2, "Add rate limiting to /api/build", config_name=name, config=config)
    stack.resume(tid2, {"action": "reject", "note": "redo", "reject_target": "plan"})
    assert stack.interrupt_kind(tid2) == "gate1"
    assert stack.values(tid2)["gate"]["reject_target"] == "plan"


# --------------------------------------------------------------------------
# 4. The archive follows the CHOSEN node.
# --------------------------------------------------------------------------


def test_reject_archives_the_chosen_target_output(stack):
    """Reject at gate2 to PLAN (not the nearest implement): PLAN's first-run
    output is archived at the reject (its node card minimizes it the MOMENT
    of the reject), and IMPLEMENT's output is NOT (it was not the chosen
    target — and it does not re-run on this route)."""
    name = "it-reject-archive-follows"
    config = stack.put_config(name, LOOP_STAGES)
    tid = stack.create_thread()
    stack.start(tid, "Add rate limiting to /api/build", config_name=name, config=config)
    first_plan = stack.values(tid)["plan"]
    assert first_plan  # the plan stage produced output

    stack.resume(tid, {"action": "approve", "note": None})  # -> gate2
    assert stack.interrupt_kind(tid) == "gate2"

    stack.resume(
        tid,
        {"action": "reject", "note": "rethink from the plan", "reject_target": "plan"},
    )

    values = stack.values(tid)
    # PLAN's first-run output was archived at the reject ...
    history = values.get("stage_history", {}).get("plan") or []
    assert len(history) == 1, f"plan's output must be archived at the reject: {history!r}"
    assert history[0]["output"] == first_plan
    # ... and IMPLEMENT's was NOT (not the chosen target; it did not rerun).
    assert not (values.get("stage_history", {}).get("implement") or [])
    # The loop went back to PLAN: it re-ran and re-paused at gate1.
    assert stack.interrupt_kind(tid) == "gate1"
    assert values["attempts"] == {"plan": 2, "implement": 1}