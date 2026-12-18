"""LIVE integration tests — the agent-error escalation pass (the LATE
``report_error``'s carrier) over the REAL stack.

The unit suite (``tests/test_queue.py``) drives the pass against a fake
Aegra; the one-shot-guard module (``test_mcp_one_shot_guard.py``) proves the
MCP server's marker WRITE over the real protocol. These tests prove the
whole ESCAPE HATCH end to end: the real pipeline paused at its first gate (an
INERT thread — no pipeline code runs until the interrupt is resumed), the
marker a stamped session's late ``report_error`` writes, the REAL queue
worker's tick resuming the thread with the gate's ``escalate`` decision, and
the resumed run's gate node merging the agent's message into the escalation
context (the decision card carries WHY the pipeline stopped) and consuming
the marker.

What only this proves:

- the worker's resume endpoint form (command-form resume on plain
  ``POST /threads/<id>/runs``) is accepted by the real Aegra for an
  interrupt-paused thread (the kill watchdog's command-form ``goto`` is the
  precedent; this spikes ``resume``);
- the gate node's merge reads the marker through the node-side store and the
  escalation interrupt carries the agent's message;
- the thread lands ESCALATED with the human decision point (continue /
  restart / cancel / done) — the report only BRINGS it there.

Boot the stack per ``tests/live/conftest.py`` (Postgres + Aegra + mock
OpenCode). The mock OpenCode server reports the plan stage through the real
signal bus, so the thread pauses at its gate like any run.
"""

from __future__ import annotations

import asyncio
import time

import httpx

from plan_approve_build.queue_worker import QueueWorker
from tests.live.conftest import STACK_URL as STACK

# The REAL-protocol MCP server fixture + its call helpers (the one-shot-guard
# module owns them): the combined test below drives the reported scenario
# through the same served server the agent talks to — session resolution
# from the request ``_meta``, the guard stamp, and the marker write all run
# for real. Importing the fixture registers it for this module's tests.
from tests.live.test_mcp_one_shot_guard import (  # noqa: F401
    _agent_error_item,
    _call_tools,
    _run,
    mcp_url,
)

PLAN_STAGE = {"id": "plan", "kind": "plan"}
GATE1 = {"id": "gate1", "kind": "gate"}

REGISTRY_NS = ["pipeline", "mcp", "registry"]
SIGNALS_NS = ["pipeline", "mcp", "signals"]


def _tick() -> None:
    """One housekeeping pass of the REAL worker against the REAL server (the
    ``test_queue_live`` pattern — no worker process needed)."""

    async def _run() -> None:
        async with httpx.AsyncClient(base_url=STACK, timeout=60) as client:
            await QueueWorker(client, "anonymous").tick()

    asyncio.run(_run())


def _marker_pending(client: httpx.Client, tid: str) -> bool:
    """The marker is still PENDING: the item exists and is not a consumed
    tombstone (a node-side store without ``delete`` tombstones; either shape
    reads as "answered")."""
    r = client.get(
        f"{STACK}/store/items",
        params={
            "namespace": ".".join(["pipeline", "events", str(tid)]),
            "key": "agent_error",
        },
    )
    if r.status_code == 404:
        return False
    assert r.status_code == 200, r.text
    return not (r.json().get("value") or {}).get("consumed")


def _wait_escalated(client: httpx.Client, tid: str, timeout: float = 60.0) -> dict:
    """Poll like the dashboard's poller until the resumed run reaches the
    escalation decision point."""
    deadline = time.time() + timeout
    state: dict = {}
    while time.time() < deadline:
        r = client.get(f"{STACK}/threads/{tid}/state")
        assert r.status_code < 300, r.text
        state = r.json()
        interrupts = state.get("interrupts") or []
        if interrupts and (interrupts[0].get("value") or {}).get("kind") == "escalation":
            return state
        time.sleep(1)
    raise AssertionError(f"thread never reached the escalation decision point: {state}")


def _sweep(client: httpx.Client, tid: str) -> None:
    """Best-effort teardown: the marker (a failed run may leave it pending)
    and the thread."""
    try:
        client.request(
            "DELETE",
            f"{STACK}/store/items",
            json={"namespace": ["pipeline", "events", str(tid)], "key": "agent_error"},
        )
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass
    try:
        client.delete(f"{STACK}/threads/{tid}")
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


def _plan_registry_entry(stack, tid: str) -> tuple[str, dict]:
    """The registry entry the NODE wrote for this thread's plan stage (the
    ``_register_stage_session`` entry written BEFORE the prompt — the same
    entry the real MCP server resolves a tool call against). Returns
    ``(session_id, value)``."""
    r = stack.client.post(
        f"{STACK}/store/items/search",
        json={"namespace_prefix": REGISTRY_NS, "limit": 200},
    )
    assert r.status_code < 300, r.text
    for item in r.json().get("items", []):
        value = item.get("value") or {}
        if (
            str(value.get("thread_id")) == str(tid)
            and value.get("stage_id") == "plan"
        ):
            return item["key"], value
    raise AssertionError(f"no plan-stage registry entry for thread {tid}")


def _sweep_thread(stack, tid: str, session_id: str | None, stage_key: str | None) -> None:
    """The combined test's teardown: the thread's registry entry, its signal
    item, the agent-error marker, and the thread itself (best effort)."""
    client = stack.client
    if session_id:
        client.request(
            "DELETE",
            f"{STACK}/store/items",
            json={"namespace": REGISTRY_NS, "key": session_id},
        )
    if stage_key:
        client.request(
            "DELETE",
            f"{STACK}/store/items",
            json={"namespace": [*SIGNALS_NS, str(tid)], "key": stage_key},
        )
    _sweep(client, tid)


def test_late_report_escalates_a_gate_paused_thread(stack):
    """The reported bug, fixed end to end over the real stack: the agent
    submitted its result (recorded, consumed — the gate paused), then
    escalated with ``report_error``. The marker the late report writes brings
    the INERT thread to the escalation decision point within one worker tick,
    carrying the agent's message; the human still decides."""
    config = stack.put_config("it-agent-error", [PLAN_STAGE, GATE1])
    tid = stack.create_thread()
    try:
        # The pipeline runs to its first gate pause — the thread is now inert
        # (awaiting_gate): no pipeline code runs until the interrupt resumes.
        stack.start(
            tid,
            "Escalate the late report",
            config_name=config["name"],
            config=config,
        )
        assert stack.interrupt_kind(tid) == "gate1"

        # The agent's LATE report (the stage already recorded its submit —
        # the guard is stamped): the marker the MCP server writes next to
        # the dead-lettered signal. Seeded directly here; the writer side is
        # pinned by test_mcp_one_shot_guard + the unit suite.
        message = "the recorded plan is wrong — the API contract changed"
        stack.store_put(
            ["pipeline", "events", tid],
            "agent_error",
            {
                "message": message,
                "kind": "blocked",
                "session_id": "ses_live",
                "stage_id": "plan",
                "stage_key": "plan",
                "at": "2026-12-19T00:00:00+00:00",
            },
        )

        # The worker's housekeeping pass: the inert thread is resumed with
        # the gate's escalate decision (command-form resume on the plain
        # runs endpoint — the spike this module exists for).
        _tick()

        # The resumed run lands the thread at the escalation decision point:
        # the gate's merge carried the agent's message (the decision card
        # renders it) and consumed the marker.
        state = _wait_escalated(stack.client, tid)
        assert state["values"]["status"] == "escalated"
        intr = state["interrupts"][0].get("value") or {}
        assert intr["kind"] == "escalation"
        assert intr["error"] == message
        assert not _marker_pending(stack.client, tid)
    finally:
        _sweep(stack.client, tid)


def test_late_report_via_the_real_protocol_escalates(mcp_url, stack):
    """The reported scenario END TO END over the real surfaces in ONE chain:
    the agent's stage submit was recorded (the registry entry the NODE wrote
    during the run), the thread paused at its gate (inert — the reported
    symptom), and the agent escalated with ``report_error`` through the REAL
    MCP protocol (the served server this checkout boots: session resolved
    from the request ``_meta``, the kind check against the node's registry
    entry, the one-shot guard stamped by the real server, the marker written
    to the real user-scoped store). The worker's tick then brings the inert
    thread to the escalation decision point carrying the agent's message.

    What only this proves: the two halves the sibling modules pin separately
    MEET — the marker the real protocol writes (test_mcp_one_shot_guard's
    writer side) is found by the real worker's prefix scan and consumed by
    the real gate's merge (this module's seeded-marker test) — and the
    node-written registry entry (not a synthetic one) is what the real
    server resolves the late report against."""
    config = stack.put_config("it-agent-error-e2e", [PLAN_STAGE, GATE1])
    tid = stack.create_thread()
    session_id: str | None = None
    stage_key: str | None = None
    try:
        # The pipeline runs to its first gate pause — the thread is inert
        # (awaiting_gate), exactly the reported starting position.
        stack.start(
            tid,
            "Escalate the late report via the real protocol",
            config_name=config["name"],
            config=config,
        )
        assert stack.interrupt_kind(tid) == "gate1"

        # The session the NODE registered for the plan stage — the real
        # server's tool calls resolve against this entry (the same lookup
        # the agent's calls make).
        session_id, reg = _plan_registry_entry(stack, tid)
        stage_key = reg.get("stage_key")

        message = "the recorded plan is wrong — the API contract changed"

        def go():
            return _run(
                _call_tools(
                    mcp_url,
                    [
                        # The recorded submit (the real server stamps the
                        # one-shot guard — the state the bug starts from;
                        # the original report was consumed by the finished
                        # wait, this replay re-records it).
                        (session_id, "plan_submit", {"plan": "the plan"}),
                        # The LATE report: the guard is stamped, so the real
                        # server writes the thread-level agent-error marker.
                        (session_id, "report_error", {"message": message, "kind": "blocked"}),
                    ],
                )
            )

        _, (submit_ack, err_ack) = go()
        assert submit_ack.startswith("Recorded"), submit_ack
        assert err_ack.startswith("Recorded"), err_ack
        assert "failing and escalating" in err_ack

        # The marker is on file in the REAL store — the carrier the worker
        # and the gate consume (message + kind + the reporting stage's
        # identity, all from the node-written registry entry).
        marker = _agent_error_item(stack, tid)
        assert marker is not None
        assert marker["message"] == message
        assert marker["kind"] == "blocked"
        assert marker["session_id"] == session_id
        assert marker["stage_id"] == "plan"
        assert marker["stage_key"] == stage_key

        # The worker's housekeeping pass: the inert thread resumes at its
        # gate with the escalate decision.
        _tick()

        # The resumed run lands the thread at the escalation decision point:
        # the gate's merge carried the agent's message and consumed the
        # marker — the reported bug, fixed end to end.
        state = _wait_escalated(stack.client, tid)
        assert state["values"]["status"] == "escalated"
        intr = state["interrupts"][0].get("value") or {}
        assert intr["kind"] == "escalation"
        assert intr["error"] == message
        assert not _marker_pending(stack.client, tid)
    finally:
        _sweep_thread(stack, tid, session_id, stage_key)