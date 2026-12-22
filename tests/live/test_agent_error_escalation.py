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
  restart / cancel / done) — the report only BRINGS it there;
- the UI junction: the RENDERED escalation card carries the agent's message
  (the gate merge tags the context ``reason: "agent_report"`` — the card's
  reason line switches on it; the default case renders nothing, so without
  the tag the message would appear NOWHERE on the decision card).

Boot the stack per ``tests/live/conftest.py`` (Postgres + Aegra + mock
OpenCode + the dashboard from THIS checkout — port 3123 by default, or
``PAB_DASHBOARD_URL`` / ``PAB_DASHBOARD_PASSWORD`` to point at another
dev server). The mock OpenCode server reports the plan stage through the
real signal bus, so the thread pauses at its gate like any run.
"""

from __future__ import annotations

import asyncio
import os
import re
import time

import httpx
import pytest

from plan_approve_build.queue_worker import QueueWorker
from tests.live.conftest import STACK_URL as STACK
from tests.live.conftest import dashboard_gate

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

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")


def _tick() -> None:
    """One housekeeping pass of the REAL worker against the REAL server (the
    ``test_queue_live`` pattern — no worker process needed).

    ``asyncio.run`` needs NO loop on the calling thread — and the browser
    module's Playwright sync API keeps one RUNNING there (its greenlet
    bridge drives the async side on the thread's loop), so when a loop is
    already running the pass goes to a fresh loop in a worker thread
    instead. Both call shapes behave identically."""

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


def _registry_entry(
    stack, tid: str, stage_id: str = "plan"
) -> tuple[str, dict]:
    """The registry entry the NODE wrote for one stage (the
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
            and value.get("stage_id") == stage_id
        ):
            return item["key"], value
    raise AssertionError(f"no {stage_id}-stage registry entry for thread {tid}")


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


def test_late_review_report_keeps_its_origin_at_a_later_gate(mcp_url, stack, page):
    """The reported cross-stage race over the REAL stack: review records its
    result, the pipeline advances through implement and pauses at a later
    gate, then the review session reports through the REAL MCP protocol. The
    worker resumes the gate; the gate consumes the marker and must keep
    REVIEW as the escalation source even though ``previous`` is IMPLEMENT."""
    config = stack.put_config(
        "it-agent-error-origin",
        [
            PLAN_STAGE,
            {"id": "review", "kind": "review"},
            {"id": "implement", "kind": "implement"},
            GATE1,
        ],
    )
    tid = stack.create_thread()
    session_id: str | None = None
    stage_key: str | None = None
    try:
        stack.start(
            tid,
            "Keep the late report's origin",
            config_name=config["name"],
            config=config,
        )
        assert stack.interrupt_kind(tid) == "gate1"

        # The real node-written registry entry for the REVIEW session. The
        # replayed review_submit stamps the one-shot guard exactly as the real
        # reporting sequence would; report_error then writes the late marker.
        session_id, reg = _registry_entry(stack, tid, "review")
        stage_key = reg.get("stage_key")
        message = "the recorded review conclusion is wrong"

        def go():
            return _run(
                _call_tools(
                    mcp_url,
                    [
                        (
                            session_id,
                            "review_submit",
                            {
                                "verdict": "clean",
                                "findings": [],
                                "report": "the recorded review conclusion",
                            },
                        ),
                        (session_id, "report_error", {"message": message, "kind": "blocked"}),
                    ],
                )
            )

        _, (submit_ack, err_ack) = go()
        assert submit_ack.startswith("Recorded"), submit_ack
        assert err_ack.startswith("Recorded"), err_ack
        assert "escalating the thread" in err_ack

        marker = _agent_error_item(stack, tid)
        assert marker is not None
        assert marker["stage_id"] == "review"
        assert marker["stage_key"] == stage_key

        _tick()
        state = _wait_escalated(stack.client, tid)

        assert state["values"]["status"] == "escalated"
        intr = state["interrupts"][0].get("value") or {}
        assert intr["kind"] == "escalation"
        assert intr["node"] == "review"
        assert intr["gate"] == "gate1"
        assert intr["previous"] == "implement"
        assert intr["reason"] == "agent_report"
        assert intr["error"] == message
        assert state["values"]["escalation"]["node"] == "review"
        assert not _marker_pending(stack.client, tid)

        # The human-facing junction: the card names the REPORTING stage
        # (review), not the gate it was acted on at (gate1) or the stage the
        # graph had reached (implement).
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        page.wait_for_selector("text=Escalated — your call", timeout=20_000)
        card = page.locator("p", has_text="Escalated from").first
        assert re.search(r"Escalated from\s+review\b", card.inner_text())
    finally:
        _sweep_thread(stack, tid, session_id, stage_key)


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
        session_id, reg = _registry_entry(stack, tid)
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
        assert "escalating the thread" in err_ack
        assert "recorded result was reported wrong" in err_ack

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


@pytest.fixture(scope="module")
def page():
    """One logged-in browser page for the module. FAILS (never skips)
    without playwright, a password, or a reachable dashboard — same gate as
    test_retry_cap_boundary."""
    pw = dashboard_gate(DASHBOARD_URL, DASHBOARD_PASSWORD)

    driver = pw.sync_playwright().start()
    browser = driver.chromium.launch(headless=True)
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    pg = ctx.new_page()
    pg.set_default_timeout(15_000)
    pg.goto(f"{DASHBOARD_URL}/login")
    pg.fill("#password", DASHBOARD_PASSWORD)
    pg.click("button[type=submit]")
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


def test_escalation_card_shows_the_late_agent_report(page, stack):
    """The UI junction of the escape hatch: the worker-driven escalation (the
    agent reported late; the human clicked NOTHING) renders the agent's
    message on the decision card. The card's reason line switches on the
    payload's ``reason`` — the gate merge tags the context
    ``reason: "agent_report"`` — and renders ``error`` for it. The default
    case (a manual gate escalation) renders nothing, so without the tag the
    message would appear NOWHERE on the card."""
    config = stack.put_config("it-agent-error-card", [PLAN_STAGE, GATE1])
    tid = stack.create_thread()
    try:
        stack.start(
            tid,
            "Card shows the late report",
            config_name=config["name"],
            config=config,
        )
        assert stack.interrupt_kind(tid) == "gate1"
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
        _tick()
        state = _wait_escalated(stack.client, tid)
        intr = state["interrupts"][0].get("value") or {}
        # The payload carries the reason tag + the message...
        assert intr["reason"] == "agent_report"
        assert intr["error"] == message

        # ...and the RENDERED card shows them: the reason line (the card's
        # agent_report case) explains WHY the pipeline stopped, carrying the
        # agent's message verbatim.
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        page.wait_for_selector("text=Escalated — your call", timeout=20_000)
        body = page.inner_text("body")
        assert message in body
        assert "The stage's agent reported after recording its result" in body

        # Mobile rule (dashboard/AGENTS.md): no horizontal page scroll at
        # 360 px — the reason paragraph wraps.
        page.set_viewport_size({"width": 360, "height": 844})
        try:
            page.wait_for_timeout(250)
            scroll = page.evaluate(
                "() => ({w: document.documentElement.scrollWidth, "
                "c: document.documentElement.clientWidth})"
            )
            assert scroll["w"] <= scroll["c"] + 1, (
                f"horizontal page scroll at 360px: {scroll}"
            )
        finally:
            page.set_viewport_size({"width": 1280, "height": 800})
    finally:
        _sweep(stack.client, tid)