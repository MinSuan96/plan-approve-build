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

PLAN_STAGE = {"id": "plan", "kind": "plan"}
GATE1 = {"id": "gate1", "kind": "gate"}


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