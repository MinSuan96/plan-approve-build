"""LIVE browser probe — the gate-escalate decision queue bypass (issue #53).

The changed surface is the thread page's decision branch: the gate card's
Escalate decision must resume IMMEDIATELY at ANY gate (and clear any stale
decision item), while a non-escalate decision at the SAME gate must still
write the order-0 queue item. The graph's escalation hop itself is the
deterministic gate node → escalation decision point, which this stack has
no reason to re-run for real (the mocked paused checkpoint stands in for
it). This module therefore keeps the REAL dashboard, REAL store, and REAL
thread identity, but fulfils only the Aegra boundaries a probe mocks: the
paused-state read, the resume stream, and (for the stranded pre-check
probe) the thread's runs list. The assertions are the client contract the
change introduces — the exact resume request, stale-item deletion,
immediate toast (fresh AND over a registered decision), the pause-first
refusal, the pause-agnostic fresh bypass, both stranded signposts (the
pre-check and the late 400), the queued reject control, and the 360px
layout — not a reproduction of the graph. The REAL graph's escalate hop
is proven end-to-end (zero mocked boundaries) by
``test_dashboard_escalate_real_resume.py``.

Boot the stack per :mod:`tests.live.conftest`, then run the whole live suite:

    $env:PAB_LIVE="1";
    $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run --with playwright pytest tests/live -q
"""

from __future__ import annotations

import json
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
PR_STAGE = {"id": "pr", "kind": "pr"}
GATE_STAGE = {"id": "gate1", "kind": "gate"}
DEPLOY_STAGE = {
    "id": "ship",
    "kind": "deploy",
    "work": {"command": "it-escalate-pr-gate-deploy", "server": "testing"},
}
CONFIG_NAME = "it-dashboard-escalate-bypass"
TITLE = "IT escalate queue bypass"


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


def _queue_values(stack) -> dict[str, dict]:
    items = stack.store_search(QUEUE_NS)
    return {item["key"]: item.get("value") or {} for item in items}


def _wait_queue_value(stack, tid: str, timeout: float = 20.0) -> dict:
    deadline = time.time() + timeout
    value: dict = {}
    while time.time() < deadline:
        value = _queue_values(stack).get(tid) or {}
        if value.get("resume") is not None:
            return value
        time.sleep(0.25)
    pytest.fail(f"the queued decision never wrote an item for {tid}: {value!r}")
    raise AssertionError("unreachable")


def _wait_queue_absent(stack, tid: str, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if tid not in _queue_values(stack):
            return
        time.sleep(0.25)
    pytest.fail(f"the immediate escalate decision left a queue item for {tid}")


def _pause_queue(stack) -> None:
    """Stop the queue through the store's real meta flag (the same write the
    page's Stop queue toggle makes)."""
    stack.store_put(META_NS, "queue_paused", {"paused": True})


def _resume_queue(stack) -> None:
    """Delete the queue's pause flag (a test that stopped the queue must
    leave the shared stack running for the next module)."""
    stack.client.request(
        "DELETE",
        f"{STACK}/store/items",
        json={"namespace": META_NS, "key": "queue_paused"},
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


def _seed_gate(
    page,
    stack,
    tid: str,
    *,
    seed_stale_decision: bool = True,
    stream_status: int = 200,
    stream_body: str = "event: message\ndata: {\"type\":\"complete\"}\n\n",
    stages: list[dict] | None = None,
    interrupt_value: dict | None = None,
) -> tuple[list[dict], list[dict]]:
    """Seed the real pin/store and fulfil the paused-state + resume boundaries.

    Returns the captured stream payloads.  The default topology is
    deliberately ``plan -> gate`` — NO ``pr`` stage: every gate offers
    Escalate (gate.py NORMAL_ACTIONS), so the bypass must fire on this plain
    gate while the mocked checkpoint keeps the probe independent of a running
    graph.  ``stages`` / ``interrupt_value`` re-shape the seeded topology (the
    PR-gate probe reuses it for the merge-bypass's own topology).
    """
    config = stack.put_config(CONFIG_NAME, stages or [PLAN_STAGE, GATE_STAGE])
    stack.store_put(PINS_NS, tid, {"name": config["name"], "config": config})
    if seed_stale_decision:
        stack.store_put(
            QUEUE_NS,
            tid,
            {
                "enqueued_at": "2026-01-01T00:00:00Z",
                "order": 0,
                "resume": {"action": "reject", "note": "stale probe decision"},
            },
        )

    stream_calls: list[dict] = []

    def _state_route(route):
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                {
                    "values": {
                        "title": TITLE,
                        "issue": "Gate Escalate decisions bypass the queue.",
                        "repo": "demo",
                        "plan": "Escalate without queueing.",
                        "status": "awaiting_gate",
                        "round": 1,
                        "gate": None,
                        "feedback": None,
                        "timeline": [],
                        "attempts": {},
                    },
                    "next": [],
                    "tasks": [],
                    "interrupts": [
                        {
                            "id": "it-escalate-bypass-interrupt",
                            "value": interrupt_value
                            or {
                                "kind": "gate1",
                                "after": "plan",
                                "reject_targets": ["plan"],
                            },
                        }
                    ],
                    "metadata": {},
                    "checkpoint": {
                        "checkpoint_id": "it-escalate-bypass",
                        "thread_id": tid,
                        "checkpoint_ns": "",
                    },
                    "parent_checkpoint": None,
                    "checkpoint_id": "it-escalate-bypass",
                    "parent_checkpoint_id": None,
                }
            ),
        )

    def _stream_route(route):
        stream_calls.append(json.loads(route.request.post_data or "{}"))
        route.fulfill(
            status=stream_status,
            content_type=(
                "text/event-stream" if stream_status == 200 else "text/plain"
            ),
            body=stream_body,
        )

    page.route(f"**/api/aegra/threads/{tid}/state", _state_route)
    page.route(f"**/api/aegra/threads/{tid}/runs/stream", _stream_route)
    return stream_calls, [
        f"**/api/aegra/threads/{tid}/state",
        f"**/api/aegra/threads/{tid}/runs/stream",
    ]


def test_fresh_escalate_resumes_immediately_and_writes_no_queue_item(
    page, stack
) -> None:
    """A FRESH Escalate at a plain ``plan -> gate`` gate makes exactly one
    immediate resume request and NEVER writes a queue item — the bypass
    applies regardless of the queue's pause state (nothing was registered
    to race). Exercise the changed card/toast at the required phone width
    first (no horizontal page scroll — the dashboard's 360px rule); the
    module fixture's desktop viewport is restored in the finally."""
    tid = stack.create_thread()
    try:
        stream_calls, routes = _seed_gate(page, stack, tid, seed_stale_decision=False)
        page.set_viewport_size({"width": 360, "height": 844})
        try:
            page.goto(f"{DASHBOARD_URL}/issues/{tid}")
            escalate = page.get_by_role("button", name="Escalate", exact=True)
            escalate.wait_for(state="visible", timeout=20_000)
            scroll = page.evaluate(
                """() => ({
                    w: document.documentElement.scrollWidth,
                    c: document.documentElement.clientWidth,
                })"""
            )
            assert scroll["w"] <= scroll["c"] + 1, f"horizontal page scroll: {scroll}"

            escalate.click()

            page.wait_for_selector("text=Escalated immediately", timeout=20_000)
            assert len(stream_calls) == 1, stream_calls
            body = stream_calls[0]
            assert body["assistant_id"] == "pipeline"
            assert body["command"]["resume"]["action"] == "escalate"
            assert body["on_disconnect"] == "continue"
            # The bypass never queues: no DECISION item at all, and no
            # queued-decision receipt.
            assert tid not in _queue_values(stack), _queue_values(stack)
            assert page.get_by_text("Decision registered").count() == 0
            box = escalate.bounding_box()
            assert box is not None and box["width"] > 0, box
        finally:
            page.set_viewport_size({"width": 1280, "height": 900})
    finally:
        for route in routes:
            page.unroute(route)
        # A fresh escalate never pauses the queue; clear the flag
        # defensively so this module always leaves the stack running.
        _resume_queue(stack)
        _cleanup(stack, tid)


def test_change_registered_decision_to_escalate_requires_stop_then_resumes(
    page, stack
) -> None:
    """Escalate OVER a registered decision is a CHANGE: issue #46's
    pause-first gate requires the queue stop first, then the immediate
    resume deletes the stale item and never shows a queued-decision
    receipt."""
    tid = stack.create_thread()
    try:
        stream_calls, routes = _seed_gate(page, stack, tid)
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        page.wait_for_selector("text=Decision registered: Reject", timeout=20_000)
        # Issue #46: Escalate overwrites the registered Reject decision, so
        # the pause-first gate requires the queue stop before the immediate
        # branch may delete the stale item and resume.
        stop = page.get_by_role("button", name="Stop queue", exact=True)
        stop.click()
        page.wait_for_selector("text=Start queue", timeout=20_000)
        escalate = page.get_by_role("button", name="Escalate", exact=True)
        escalate.click()

        page.wait_for_selector("text=Escalated immediately", timeout=20_000)
        assert len(stream_calls) == 1, stream_calls
        assert stream_calls[0]["command"]["resume"]["action"] == "escalate"
        _wait_queue_absent(stack, tid)
        assert page.get_by_text("Decision registered: Reject").count() == 0
    finally:
        for route in routes:
            page.unroute(route)
        # This test stops the queue to satisfy issue #46's pause-first gate;
        # leave the shared stack running for the next module.
        _resume_queue(stack)
        _cleanup(stack, tid)


def test_escalate_change_is_refused_while_the_queue_runs(page, stack) -> None:
    """The pause-first protocol covers the escalate bypass too (issue #53 +
    #46): with a decision registered and the queue RUNNING, Escalate is
    refused with the stop-first guidance — zero resume streams, the stale
    item untouched."""
    tid = stack.create_thread()
    try:
        # Defensive: the queue must be RUNNING for this probe — clear any
        # pause flag a previous module/test left behind.
        _resume_queue(stack)
        stream_calls, routes = _seed_gate(page, stack, tid)
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        page.wait_for_selector("text=Decision registered: Reject", timeout=20_000)

        page.get_by_role("button", name="Escalate", exact=True).click()

        page.wait_for_selector("text=Stop the queue first", timeout=20_000)
        assert stream_calls == [], stream_calls
        item = _queue_values(stack).get(tid) or {}
        assert item.get("resume") == {
            "action": "reject",
            "note": "stale probe decision",
        }, item
    finally:
        for route in routes:
            page.unroute(route)
        _cleanup(stack, tid)


def test_gate_reject_still_writes_the_order_zero_decision_item(page, stack) -> None:
    """The bypass is action-specific: Reject at the SAME plain gate keeps
    the existing queued-decision contract (it starts agent work) and
    creates no resume stream."""
    tid = stack.create_thread()
    try:
        stream_calls, routes = _seed_gate(
            page, stack, tid, seed_stale_decision=False
        )
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        page.wait_for_selector("#gate-note", timeout=20_000)
        page.fill("#gate-note", "The plan needs one more pass.")
        page.select_option("#gate-reject-target", "plan")

        page.get_by_role("button", name="Reject", exact=True).click()

        page.wait_for_selector("text=Decision registered: Reject", timeout=20_000)
        item = _wait_queue_value(stack, tid)
        assert item["order"] == 0, item
        assert item["resume"] == {
            "action": "reject",
            "note": "The plan needs one more pass.",
            "reject_target": "plan",
        }, item
        assert stream_calls == [], stream_calls
    finally:
        for route in routes:
            page.unroute(route)
        _cleanup(stack, tid)


def test_fresh_escalate_bypasses_while_the_queue_is_stopped(page, stack) -> None:
    """A FRESH Escalate (nothing registered) is immediate REGARDLESS of the
    queue's pause state — the pause-first gate (issue #46) only guards a
    CHANGE over a REGISTERED decision. Stop the queue through the store's
    real meta flag, then escalate: the resume fires at once, no item is
    written, and no refusal copy appears."""
    tid = stack.create_thread()
    try:
        _pause_queue(stack)
        stream_calls, routes = _seed_gate(
            page, stack, tid, seed_stale_decision=False
        )
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        escalate = page.get_by_role("button", name="Escalate", exact=True)
        escalate.wait_for(state="visible", timeout=20_000)

        escalate.click()

        page.wait_for_selector("text=Escalated immediately", timeout=20_000)
        assert len(stream_calls) == 1, stream_calls
        assert stream_calls[0]["command"]["resume"]["action"] == "escalate"
        assert tid not in _queue_values(stack), _queue_values(stack)
        assert page.get_by_text("Stop the queue first").count() == 0
    finally:
        for route in routes:
            page.unroute(route)
        _resume_queue(stack)
        _cleanup(stack, tid)


def test_escalate_stranded_pre_check_shows_guidance_before_streaming(
    page, stack
) -> None:
    """The immediate branch's stranded pre-check covers escalate too (the
    condition grew to ``mergeGateDecision || escalateGateDecision``): an
    errored latest run — Aegra refuses every resume — shows the stranded
    guidance BEFORE any stream. No resume leaves the browser, no queue
    item is written."""
    tid = stack.create_thread()
    try:
        stream_calls, routes = _seed_gate(
            page, stack, tid, seed_stale_decision=False
        )
        # threadIsStranded() reads the thread's runs: the latest one
        # errored (the stranded shape — an earlier run died while its
        # interrupt stayed pending).
        runs_route = f"**/api/aegra/threads/{tid}/runs"
        page.route(
            runs_route,
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    [{"run_id": "it-escalate-stranded", "status": "error"}]
                ),
            ),
        )
        routes.append(runs_route)
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        escalate = page.get_by_role("button", name="Escalate", exact=True)
        escalate.wait_for(state="visible", timeout=20_000)

        escalate.click()

        page.wait_for_selector(
            "text=This issue's pipeline is stranded", timeout=20_000
        )
        assert stream_calls == [], stream_calls
        assert tid not in _queue_values(stack), _queue_values(stack)
        assert page.get_by_text("Escalated immediately").count() == 0
    finally:
        for route in routes:
            page.unroute(route)
        _cleanup(stack, tid)


def test_escalate_late_stranded_400_shows_guidance_and_never_queues(
    page, stack
) -> None:
    """The late fallback shares the merge bypass's signpost: a 400 "Cannot
    resume" from the immediate escalate stream shows the stranded guidance
    instead of the generic "Decision rejected (400)" copy — and still never
    queues (the extended ``stranded && (merge || escalate)`` condition)."""
    tid = stack.create_thread()
    try:
        stream_calls, routes = _seed_gate(
            page,
            stack,
            tid,
            seed_stale_decision=False,
            stream_status=400,
            stream_body="Cannot resume: thread is not in interrupted state",
        )
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        escalate = page.get_by_role("button", name="Escalate", exact=True)
        escalate.wait_for(state="visible", timeout=20_000)

        escalate.click()

        page.wait_for_selector(
            "text=This issue's pipeline is stranded", timeout=20_000
        )
        assert len(stream_calls) == 1, stream_calls
        assert stream_calls[0]["command"]["resume"]["action"] == "escalate"
        assert tid not in _queue_values(stack), _queue_values(stack)
        assert page.get_by_text("Decision rejected (400)").count() == 0
    finally:
        for route in routes:
            page.unroute(route)
        _cleanup(stack, tid)


def test_escalate_bypasses_at_a_pr_gate_too(page, stack) -> None:
    """The bypass is gate-CLASS, not topology: at the PR gate — the very
    topology the MERGE bypass lives on (``plan -> pr -> gate -> deploy``) —
    the SAME Escalate click resumes immediately, beside the card's merge
    buttons (Approve & deploy / Skip ship). The two immediate classes
    coexist on one card without interfering: escalate is NOT a merge
    action (MERGE_GATE_ACTIONS stays free of it), and the merge toast
    never fires for it."""
    tid = stack.create_thread()
    try:
        stream_calls, routes = _seed_gate(
            page,
            stack,
            tid,
            seed_stale_decision=False,
            stages=[PLAN_STAGE, PR_STAGE, GATE_STAGE, DEPLOY_STAGE],
            interrupt_value={
                "kind": "gate1",
                "after": "pr",
                "skip": "ship",
                "reject_targets": ["plan", "pr"],
            },
        )
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        # The PR gate's merge buttons are present alongside Escalate — the
        # most confusable topology for the two immediate classes.
        page.get_by_role(
            "button", name="Approve & deploy", exact=True
        ).wait_for(state="visible", timeout=20_000)
        escalate = page.get_by_role("button", name="Escalate", exact=True)
        escalate.click()

        page.wait_for_selector("text=Escalated immediately", timeout=20_000)
        assert len(stream_calls) == 1, stream_calls
        assert stream_calls[0]["command"]["resume"]["action"] == "escalate"
        assert tid not in _queue_values(stack), _queue_values(stack)
        assert page.get_by_text("Merge started immediately").count() == 0
    finally:
        for route in routes:
            page.unroute(route)
        _cleanup(stack, tid)