"""LIVE browser probe — the PR gate's queue bypass.

The changed surface is the thread page's decision branch: a gate directly
after a ``pr`` stage must resume immediately (and clear any stale decision
item), while a non-merge decision at the SAME gate must still write the
order-0 queue item.  The graph's merge node itself needs a real GitHub API,
which this stack deliberately does not have (see ``test_pr_gate_release.py``).
This module therefore keeps the REAL dashboard, REAL store, and REAL thread
identity, but fulfils only the two Aegra boundaries that would otherwise
require a fake GitHub server: the paused-state read and the resume stream.
The assertions are the client contract the change introduces — the exact
resume request, stale-item deletion, immediate toast, queued reject, and the
360px layout — not a reproduction of GitHub's merge API.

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
    "work": {"command": "it-pr-merge-bypass-deploy", "server": "testing"},
}
CONFIG_NAME = "it-dashboard-pr-merge-bypass"
TITLE = "IT PR merge queue bypass"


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
    pytest.fail(f"the immediate merge decision left a queue item for {tid}")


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


def _seed_pr_gate(
    page,
    stack,
    tid: str,
    *,
    seed_stale_decision: bool = True,
    stream_status: int = 200,
    stream_body: str = "event: message\ndata: {\"type\":\"complete\"}\n\n",
) -> tuple[list[dict], list[dict]]:
    """Seed the real pin/store and fulfil the paused-state + resume boundaries.

    Returns the captured stream payloads.  The topology is deliberately
    ``plan -> pr -> gate -> deploy`` so the rendered gate is unambiguously a
    PR gate (approve & deploy / skip ship), while the mocked checkpoint keeps
    the probe independent of GitHub.
    """
    config = stack.put_config(
        CONFIG_NAME,
        [PLAN_STAGE, PR_STAGE, GATE_STAGE, DEPLOY_STAGE],
    )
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
                        "issue": "PR-gate merge decisions bypass the queue.",
                        "repo": "demo",
                        "plan": "Resolve the PR, then merge without queueing.",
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
                            "id": "it-pr-gate-interrupt",
                            "value": {
                                "kind": "gate1",
                                "after": "pr",
                                "skip": "ship",
                                "reject_targets": ["plan", "pr"],
                            },
                        }
                    ],
                    "metadata": {},
                    "checkpoint": {
                        "checkpoint_id": "it-pr-merge-bypass",
                        "thread_id": tid,
                        "checkpoint_ns": "",
                    },
                    "parent_checkpoint": None,
                    "checkpoint_id": "it-pr-merge-bypass",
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


def test_pr_gate_approve_resumes_immediately_and_clears_stale_queue_item(
    page, stack
) -> None:
    """Changing a registered PR-gate decision to Approve requires the queue
    stop (issue #46), then makes one immediate resume request, removes the
    stale decision item, and never shows a queued-decision receipt."""
    tid = stack.create_thread()
    try:
        stream_calls, routes = _seed_pr_gate(page, stack, tid)
        # Exercise the changed card/toast at the required phone width first;
        # restore the module fixture's desktop viewport in the finally below.
        page.set_viewport_size({"width": 360, "height": 844})
        try:
            page.goto(f"{DASHBOARD_URL}/issues/{tid}")
            page.wait_for_selector("text=Decision registered: Reject", timeout=20_000)
            # Issue #46: Approve overwrites the registered Reject decision,
            # so the pause-first gate requires the queue stop before the
            # immediate merge branch may delete the stale item and resume.
            stop = page.get_by_role("button", name="Stop queue", exact=True)
            stop.click()
            page.wait_for_selector("text=Start queue", timeout=20_000)
            approve = page.get_by_role("button", name="Approve & deploy", exact=True)
            approve.wait_for(state="visible", timeout=20_000)
            assert approve.get_attribute("title") == (
                "Merge the PR, then run the deploy command on the target server"
            )
            scroll = page.evaluate(
                """() => ({
                    w: document.documentElement.scrollWidth,
                    c: document.documentElement.clientWidth,
                })"""
            )
            assert scroll["w"] <= scroll["c"] + 1, f"horizontal page scroll: {scroll}"

            approve.click()

            page.wait_for_selector("text=Merge started immediately", timeout=20_000)
            assert len(stream_calls) == 1, stream_calls
            body = stream_calls[0]
            assert body["assistant_id"] == "pipeline"
            assert body["command"]["resume"]["action"] == "approve"
            assert body["on_disconnect"] == "continue"
            _wait_queue_absent(stack, tid)
            assert page.get_by_text("Decision registered: Reject").count() == 0
            box = approve.bounding_box()
            assert box is not None and box["width"] > 0, box
        finally:
            page.set_viewport_size({"width": 1280, "height": 900})
    finally:
        for route in routes:
            page.unroute(route)
        # This test stops the queue to satisfy issue #46's pause-first gate;
        # leave the shared stack running for the next module.
        stack.client.request(
            "DELETE",
            f"{STACK}/store/items",
            json={"namespace": META_NS, "key": "queue_paused"},
        )
        _cleanup(stack, tid)


def test_pr_gate_reject_still_writes_the_order_zero_decision_item(page, stack) -> None:
    """The bypass is action-specific: Reject at the SAME PR gate keeps the
    existing queued-decision contract and creates no resume stream."""
    tid = stack.create_thread()
    try:
        stream_calls, routes = _seed_pr_gate(
            page, stack, tid, seed_stale_decision=False
        )
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        page.wait_for_selector("#gate-note", timeout=20_000)
        page.fill("#gate-note", "The PR needs one more change.")
        page.select_option("#gate-reject-target", "pr")

        page.get_by_role("button", name="Reject", exact=True).click()

        page.wait_for_selector("text=Decision registered: Reject", timeout=20_000)
        item = _wait_queue_value(stack, tid)
        assert item["order"] == 0, item
        assert item["resume"] == {
            "action": "reject",
            "note": "The PR needs one more change.",
            "reject_target": "pr",
        }, item
        assert stream_calls == [], stream_calls
    finally:
        for route in routes:
            page.unroute(route)
        _cleanup(stack, tid)


def test_pr_gate_merge_late_stranded_rejection_shows_guidance(page, stack) -> None:
    """A late 400 from the immediate resume keeps the PR-gate signpost rather
    than the generic decision-rejection copy (and still never queues)."""
    tid = stack.create_thread()
    try:
        stream_calls, routes = _seed_pr_gate(
            page,
            stack,
            tid,
            seed_stale_decision=False,
            stream_status=400,
            stream_body="Cannot resume: thread is not in interrupted state",
        )
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        page.get_by_role("button", name="Approve & deploy", exact=True).click()

        page.wait_for_selector(
            "text=This issue's pipeline is stranded", timeout=20_000
        )
        assert len(stream_calls) == 1, stream_calls
        assert stream_calls[0]["command"]["resume"]["action"] == "approve"
        assert tid not in _queue_values(stack)
        assert page.get_by_text("Decision rejected (400)").count() == 0
    finally:
        for route in routes:
            page.unroute(route)
        _cleanup(stack, tid)
