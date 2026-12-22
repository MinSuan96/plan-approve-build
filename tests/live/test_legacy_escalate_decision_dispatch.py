"""LIVE integration test — a LEGACY queued escalate DECISION item still dispatches.

Issue #53 made the dashboard's gate Escalate decision resume IMMEDIATELY —
the thread page no longer WRITES escalate DECISION items. The change's
safety promise is that nothing breaks for items written under the OLD
contract (an old tab, or a decision registered before the upgrade): the
worker's kind guard still accepts ``escalate`` at a gate interrupt
(``GATE_DECISION_ACTIONS`` ⊇ gate.py's ``NORMAL_ACTIONS``) and dispatches
it like any gate decision — no migration, no pruning of old items.

The unit suite pins the dispatcher's DECISION items with a FakeAegra
(continue/approve shapes, ``tests/test_queue.py``); this module proves the
legacy escalate item END-TO-END on the REAL stack: a real run pauses at a
real gate, a legacy-shaped DECISION item sits in the queue, ONE dispatch
pass of the REAL ``QueueWorker`` consumes it, and the graph lands the
thread at the escalation decision point (``escalated`` status, interrupt
kind ``escalation``).

Boots per :mod:`tests.live.conftest` (Postgres 5433, mock OpenCode 4100
with --stack-url, Aegra 2097 from THIS checkout — no dashboard needed).
Run with the live gate open::

    $env:PAB_LIVE="1";
    uv run --with playwright pytest tests/live/test_legacy_escalate_decision_dispatch.py -q
"""

from __future__ import annotations

import asyncio
import time

import httpx

from plan_approve_build.queue_worker import QueueWorker
from tests.live.conftest import STACK_URL as STACK

QUEUE_NS = ["pipeline", "queue"]
PINS_NS = ["pipeline", "pins"]
META_NS = ["pipeline", "meta"]

PLAN_STAGE = {"id": "plan", "kind": "plan"}
GATE_STAGE = {"id": "gate1", "kind": "gate"}
CONFIG_NAME = "it-legacy-escalate-dispatch"


def _cleanup(stack, tid: str) -> None:
    """Best-effort teardown: thread, pin, config, side items, and any pause
    flag this module's world could have left behind."""
    client = stack.client
    try:
        runs = client.get(f"{STACK}/threads/{tid}/runs")
        if runs.status_code < 300:
            for run in runs.json():
                client.post(
                    f"{STACK}/threads/{tid}/runs/{run['run_id']}/cancel"
                )
        time.sleep(0.2)
        client.delete(f"{STACK}/threads/{tid}")
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass
    for namespace in (QUEUE_NS, PINS_NS):
        try:
            client.request(
                "DELETE",
                f"{STACK}/store/items",
                json={"namespace": namespace, "key": tid},
            )
        except Exception:  # noqa: BLE001 - teardown is best effort
            pass
    try:
        client.request(
            "DELETE",
            f"{STACK}/store/items",
            json={"namespace": ["pipeline", "configs"], "key": CONFIG_NAME},
        )
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass
    try:
        client.request(
            "DELETE",
            f"{STACK}/store/items",
            json={"namespace": META_NS, "key": "queue_paused"},
        )
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


def _tick() -> None:
    """One dispatch pass of the REAL worker against the REAL stack (the IT
    stack runs no resident worker — the ``test_gate_reject_dashboard_live``
    pattern). ``asyncio.run`` needs no loop on the calling thread; if one is
    already running the pass goes to a fresh loop in a worker thread."""

    async def _run() -> None:
        async with httpx.AsyncClient(base_url=STACK, timeout=60) as client:
            await QueueWorker(client, "anonymous").tick()

    if asyncio.events._get_running_loop() is not None:
        import concurrent.futures

        def _fresh_loop() -> None:
            loop = asyncio.new_event_loop()
            try:
                loop.run_until_complete(_run())
            finally:
                loop.close()

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(_fresh_loop).result()
    else:
        asyncio.run(_run())


def test_legacy_queued_escalate_item_still_dispatches(stack) -> None:
    """The OLD contract's item (order 0 + ``resume: {action: escalate}``)
    at a real gate interrupt: one dispatcher pass consumes it and the REAL
    graph lands the thread at the escalation decision point — the upgrade
    needs no migration and prunes nothing."""
    tid = stack.create_thread()
    try:
        # Defensive: the dispatcher must not be paused for this probe.
        stack.client.request(
            "DELETE",
            f"{STACK}/store/items",
            json={"namespace": META_NS, "key": "queue_paused"},
        )
        config = stack.put_config(CONFIG_NAME, [PLAN_STAGE, GATE_STAGE])
        stack.start(
            tid,
            "Legacy queued escalate dispatch.",
            config_name=CONFIG_NAME,
            config=config,
        )
        assert stack.interrupt_kind(tid) == "gate1", (
            f"the real run must pause at the gate (kind: "
            f"{stack.interrupt_kind(tid)!r})"
        )

        # The OLD contract's item shape — exactly what the dashboard wrote
        # before issue #53 (order 0 + the resume payload; the dashboard's
        # immediate path never writes this anymore).
        stack.store_put(
            QUEUE_NS,
            tid,
            {
                "enqueued_at": "2026-01-01T00:00:00Z",
                "order": 0,
                "resume": {"action": "escalate", "note": None},
            },
        )

        _tick()  # ONE dispatch pass of the REAL worker

        # The dispatch consumed the legacy item...
        deadline = time.time() + 30.0
        consumed = False
        while time.time() < deadline:
            if tid not in {item["key"] for item in stack.store_search(QUEUE_NS)}:
                consumed = True
                break
            time.sleep(0.25)
        assert consumed, "the dispatcher never consumed the legacy escalate item"

        # ...and the REAL graph resumed it: gate → escalation decision point.
        deadline = time.time() + 60.0
        while time.time() < deadline and stack.interrupt_kind(tid) != "escalation":
            time.sleep(0.5)
        assert stack.interrupt_kind(tid) == "escalation", (
            f"the dispatched escalate resume never reached the escalation "
            f"decision point (last kind: {stack.interrupt_kind(tid)!r})"
        )
        values = stack.values(tid)
        assert values.get("status") == "escalated", values.get("status")
        assert (values.get("escalation") or {}).get("gate") == "gate1"
    finally:
        _cleanup(stack, tid)