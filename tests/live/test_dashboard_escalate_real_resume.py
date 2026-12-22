"""LIVE integration test — the gate-escalate IMMEDIATE resume on the REAL graph.

The mocked-boundary probe (``test_dashboard_escalate_bypass.py``) fulfils
the paused-state read and the resume stream, so it proves the client
contract without a running pipeline. This module proves the SAME decision
end-to-end against the REAL stack: a real run pauses at a real gate, the
browser's Escalate click streams a REAL resume, and the REAL graph runs
the deterministic gate node into the escalation decision point — the
thread's own checkpoint moves from ``awaiting_gate`` (interrupt kind
``gate1``) to ``escalated`` (interrupt kind ``escalation``) with NO queue
item ever written.

Immediacy needs no clock: the IT stack runs NO resident queue worker, so
a DECISION item would sit there forever — the thread moving to the
escalation decision point at all is the proof that the resume ran
IMMEDIATELY, not behind a dispatcher slot.

Boots per :mod:`tests.live.conftest` (Postgres 5433, mock OpenCode 4100
with --stack-url, Aegra 2097, dashboard 3123 from THIS checkout). Run
with the live gate open::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run --with playwright pytest tests/live/test_dashboard_escalate_real_resume.py -q
"""

from __future__ import annotations

import os
import time

import pytest

from tests.live.conftest import STACK_URL as STACK  # noqa: F401
from tests.live.conftest import dashboard_gate

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

QUEUE_NS = ["pipeline", "queue"]
PINS_NS = ["pipeline", "pins"]
META_NS = ["pipeline", "meta"]

PLAN_STAGE = {"id": "plan", "kind": "plan"}
GATE_STAGE = {"id": "gate1", "kind": "gate"}
CONFIG_NAME = "it-dashboard-escalate-real-resume"


def _cleanup(stack, tid: str) -> None:
    """Best-effort teardown: thread, pin, config, and every side item."""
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


def _queue_values(stack) -> dict[str, dict]:
    items = stack.store_search(QUEUE_NS)
    return {item["key"]: item.get("value") or {} for item in items}


def _wait_queue_absent(stack, tid: str, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if tid not in _queue_values(stack):
            return
        time.sleep(0.25)
    pytest.fail(f"the immediate escalate decision left a queue item for {tid}")


def _wait_escalation_point(stack, tid: str, timeout: float = 60.0) -> None:
    """Poll until the REAL graph has landed the thread at the escalation
    decision point (its interrupt carries kind ``escalation``)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if stack.interrupt_kind(tid) == "escalation":
            return
        time.sleep(0.5)
    pytest.fail(
        "the resumed run never reached the escalation decision point "
        f"(last interrupt kind: {stack.interrupt_kind(tid)!r})"
    )


@pytest.fixture(scope="module")
def page():
    """One logged-in browser page; the shared live gate fails loudly when the
    dashboard stack is unavailable."""
    pw = dashboard_gate(DASHBOARD_URL, DASHBOARD_PASSWORD)
    driver = pw.sync_playwright().start()
    browser = driver.chromium.launch(headless=True)
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    pg = ctx.new_page()
    pg.set_default_timeout(15_000)
    pg.goto(f"{DASHBOARD_URL}/login")
    pg.fill("#password", DASHBOARD_PASSWORD)
    pg.click('button[type=submit]')
    try:
        pg.wait_for_url("**/issues", timeout=20_000)
    except Exception as exc:  # noqa: BLE001
        browser.close()
        driver.stop()
        pytest.fail(f"dashboard login failed at {DASHBOARD_URL}: {exc}")
    yield pg
    ctx.close()
    browser.close()
    driver.stop()


def _run_to_gate(stack, tid: str, issue: str) -> None:
    """Pin the ``plan -> gate`` topology and run the thread until its real
    gate interrupt (the Agent Protocol's runs/wait blocks until then)."""
    config = stack.put_config(CONFIG_NAME, [PLAN_STAGE, GATE_STAGE])
    stack.start(tid, issue, config_name=CONFIG_NAME, config=config)
    assert stack.interrupt_kind(tid) == "gate1", (
        f"the real run must pause at the gate (kind: "
        f"{stack.interrupt_kind(tid)!r})"
    )
    assert stack.values(tid).get("status") == "awaiting_gate"


def test_gate_escalate_resumes_the_real_graph_into_the_escalation_point(
    page, stack
) -> None:
    """A REAL paused run's Escalate click streams a REAL resume: the
    deterministic gate node consumes it, writes the escalation context +
    ``escalated`` status, and the escalation decision point interrupts
    again for the human — all with NO queue item ever written. The IT
    stack runs no resident worker, so the thread moving at all proves the
    resume was immediate (issue #53)."""
    tid = stack.create_thread()
    try:
        _run_to_gate(stack, tid, "Escalate resumes the real pipeline now.")

        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        escalate = page.get_by_role("button", name="Escalate", exact=True)
        escalate.wait_for(state="visible", timeout=20_000)
        escalate.click()

        # The immediate path's toast — no queued-decision receipt.
        page.wait_for_selector("text=Escalated immediately", timeout=20_000)
        assert page.get_by_text("Decision registered").count() == 0

        # The REAL graph consumed the resume: gate1 → escalation.
        _wait_escalation_point(stack, tid)
        values = stack.values(tid)
        assert values.get("status") == "escalated", values.get("status")
        assert (values.get("escalation") or {}).get("gate") == "gate1"

        # Immediacy: no DECISION item ever existed for this thread.
        assert tid not in _queue_values(stack), _queue_values(stack)

        # The page landed on the next human decision point.
        page.wait_for_selector("text=Escalated — your call", timeout=20_000)
    finally:
        _cleanup(stack, tid)


def test_escalate_over_a_registered_decision_removes_the_item_and_resumes_the_real_graph(
    page, stack
) -> None:
    """The CHANGE path over a registered decision on the REAL store (issue
    #46's precondition met — the queue is stopped): the immediate escalate
    resume deletes the stale DECISION item for real (the dispatcher can
    never resume it afterwards), and the real graph still lands at the
    escalation decision point."""
    tid = stack.create_thread()
    try:
        _run_to_gate(stack, tid, "Escalate over a registered decision.")

        # A registered decision (what a previous Reject would have left)
        # and the queue stopped — decide()'s fresh reads must see both.
        stack.store_put(
            QUEUE_NS,
            tid,
            {
                "enqueued_at": "2026-01-01T00:00:00Z",
                "order": 0,
                "resume": {"action": "reject", "note": "stale real-graph decision"},
            },
        )
        stack.store_put(META_NS, "queue_paused", {"paused": True})

        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        escalate = page.get_by_role("button", name="Escalate", exact=True)
        escalate.wait_for(state="visible", timeout=20_000)
        escalate.click()

        page.wait_for_selector("text=Escalated immediately", timeout=20_000)

        # The stale item is GONE from the real store — the best-effort
        # delete ran BEFORE the stream, so a dispatcher can never resume
        # the old payload after the immediate move.
        _wait_queue_absent(stack, tid)

        _wait_escalation_point(stack, tid)
        values = stack.values(tid)
        assert values.get("status") == "escalated", values.get("status")
        assert (values.get("escalation") or {}).get("gate") == "gate1"
    finally:
        _cleanup(stack, tid)