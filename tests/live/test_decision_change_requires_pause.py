"""LIVE integration tests — issue #46: changing a registered decision
requires the queue to be stopped first.

The problem: a registered decision is ONE store item (``pipeline/queue/
<thread_id>`` carrying ``order: 0`` + a ``resume`` payload) and the queue
worker consumes it non-atomically — a human overwriting the item while the
queue runs can race the dispatcher's consumption, and the change is buried
silently (the dispatcher resumes with the OLD decision and deletes the
item). The protocol this module proves over the REAL stack:

1. The FIRST decision on a paused-at-gate issue needs no pause (nothing is
   registered yet — nothing to race with).
2. The FIRST decision while the queue is ALREADY stopped needs no pause
   either (the gate fires on CHANGES only — acceptance criterion 4: the
   pause flag cannot refuse a registration that has nothing to race with).
3. A decision CHANGE while the queue runs is refused with guidance — the
   registered item is verifiably untouched in the store.
4. "Stop queue" on the THREAD PAGE's decision-registered banner writes
   ``pipeline/meta`` → ``queue_paused`` (literal true — the same flag the
   Issues page writes) and flips the banner to the paused variant.
5. With the queue stopped the change lands: "Decision changed" toast, the
   item carries the NEW action.
6. "Start queue" resumes dispatching; ONE dispatch pass of the real worker
   (the IT stack runs no resident worker) resumes the thread with the NEW
   decision — the routing evidence: approve at the final gate completes the
   pipeline (status "done"). The change vehicle is a QUEUED action: gate
   escalate resumes IMMEDIATELY since issue #53 (its own semantics are
   covered by tests/live/test_dashboard_escalate_bypass.py), so it cannot
   stand in for one.
7. The ESCALATION CARD's decision channel rides the SAME gate (one decide()
   choke point): its first decision needs no pause, its change while the
   queue runs is refused (guidance, item untouched), and with the queue
   stopped the change lands.
8. TERMINAL decisions (cancel) ride the SAME gate too: refused while a
   decision is registered + the queue runs (PROVABLY no resume run created —
   the gate precedes the immediate terminal stream), and with the queue
   stopped the cancel lands on its immediate path (the issue closes, never
   queueing).
9. The banner stays mobile-safe at 360 px (no horizontal page scroll, the
   toggle is a >= 40 px touch target — dashboard/AGENTS.md).

Boot the stack per :mod:`tests.live.conftest` (isolated Postgres, mock
OpenCode, ``aegra serve``), THEN the dashboard from the checkout under test
pointed at the SAME stack::

    cd dashboard
    $env:AEGRA_URL="http://127.0.0.1:2097"; $env:DASHBOARD_PASSWORD="<pw>"
    npm run dev -- --port 3123

Run with the live gate open::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run --with playwright pytest tests/live/test_decision_change_requires_pause.py -q

Every test owns the pause flag: each ``finally`` clears ``queue_paused``
(the conftest convention — a later module must never inherit a stopped
queue).
"""

from __future__ import annotations

import asyncio
import os
import time

import httpx
import pytest

from plan_approve_build.queue_worker import QueueWorker
from tests.live.conftest import STACK_URL as STACK, dashboard_gate

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

QUEUE_NS = ["pipeline", "queue"]
META_NS = ["pipeline", "meta"]
PINS_NS = ["pipeline", "pins"]
THREADS_NS = ["pipeline", "threads"]  # the thread mirror — _tick()'s reconcile
# pass backfills one per thread; the cleanup deletes it with the thread (the
# IT stack runs no resident worker, so nothing else ever prunes it).

# The minimal shape: plan -> gate1. gate1's reject destination offers the
# single candidate "plan" (preselected); Escalate and Approve need no form
# input — Escalate is the change the queue-running refusal proves (step 2),
# Approve the QUEUED change that lands once the queue is stopped (step 4).
STAGES = [
    {"id": "plan", "kind": "plan"},
    {"id": "gate1", "kind": "gate"},
]


# --------------------------------------------------------------------------
# helpers (the test_gate_reject_dashboard_live / test_queue_paused_banner
# patterns)
# --------------------------------------------------------------------------


def _put(client: httpx.Client, namespace: list[str], key: str, value: object) -> None:
    r = client.put(
        f"{STACK}/store/items", json={"namespace": namespace, "key": key, "value": value}
    )
    assert r.status_code < 300, f"store put {namespace}/{key} failed: {r.status_code} {r.text}"


def _get(client: httpx.Client, namespace: list[str], key: str):
    r = client.get(
        f"{STACK}/store/items",
        params={"namespace": ".".join(namespace), "key": key},
    )
    if r.status_code == 404:
        return None
    assert r.status_code < 300, f"store get {namespace}/{key} failed: {r.status_code} {r.text}"
    return (r.json() or {}).get("value")


def _delete(client: httpx.Client, namespace: list[str], key: str) -> None:
    try:
        client.request("DELETE", f"{STACK}/store/items", json={"namespace": namespace, "key": key})
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


def _delete_thread(client: httpx.Client, tid: str) -> None:
    """Best-effort thread cleanup (cancel live runs first, like the other
    live modules' drains)."""
    try:
        r = client.delete(f"{STACK}/threads/{tid}")
        if r.status_code >= 400:
            rr = client.get(f"{STACK}/threads/{tid}/runs")
            for run in (rr.json() if rr.status_code < 300 else []):
                client.post(f"{STACK}/threads/{tid}/runs/{run['run_id']}/cancel")
            time.sleep(1)
            client.delete(f"{STACK}/threads/{tid}")
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


def _clear_paused(_client: httpx.Client) -> None:
    """Best-effort flag removal (every test's finally block — the conftest
    convention: a later module must never inherit a stopped queue)."""
    try:
        _client.request(
            "DELETE", f"{STACK}/store/items", json={"namespace": META_NS, "key": "queue_paused"}
        )
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


def _run_to_gate(stack, config_name: str, tag: str) -> str:
    """Start a real issue (mock OpenCode) with ``STAGES`` and wait for its
    first gate interrupt — the thread page then renders the GateCard."""
    tid = stack.create_thread()
    config = stack.put_config(config_name, STAGES)
    stack.start(tid, f"Decision-change pause {tag}", config_name=config_name, config=config)
    assert stack.interrupt_kind(tid) is not None, "the run must pause at the gate"
    return tid


def _tick() -> None:
    """One dispatch pass of the REAL worker against the REAL stack (the IT
    stack runs no resident worker — the test_gate_reject_dashboard_live
    pattern). ``asyncio.run`` needs NO loop on the calling thread — and the
    browser module's Playwright sync API keeps one RUNNING there, so when a
    loop is already running the pass goes to a fresh loop in a worker
    thread instead."""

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


def _wait_status(stack, tid: str, status: str, timeout: float = 60.0) -> None:
    """Poll until the thread's state carries ``status`` — the dispatched
    decision's routing evidence (the resume run completes asynchronously
    after the test's _tick(); the IT stack runs no resident worker)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if stack.values(tid).get("status") == status:
            return
        time.sleep(0.5)
    raise AssertionError(
        f"the thread never reached status {status!r} (got "
        f"{stack.values(tid).get('status')!r})"
    )


# --------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def page():
    """One logged-in browser page for the module. FAILS (never skips)
    without playwright, a password, or a reachable dashboard — same gate as
    the other dashboard live modules."""
    pw = dashboard_gate(DASHBOARD_URL, DASHBOARD_PASSWORD)

    driver = pw.sync_playwright().start()
    browser = driver.chromium.launch(headless=True)
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    pg = ctx.new_page()
    pg.set_default_timeout(20_000)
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


@pytest.fixture
def cleanup(_client: httpx.Client):
    """Track the thread + the seeded store items for teardown. The thread's
    queue item AND its mirror item go too (a failed test can leave them
    behind — the module must never inherit them; the IT stack's _tick()
    reconcile backfills a mirror per thread and no resident worker prunes
    it)."""
    threads: list[str] = []
    items: list[tuple[list[str], str]] = []
    yield threads, items
    for tid in threads:
        _delete_thread(_client, tid)
        _delete(_client, PINS_NS, tid)
        _delete(_client, QUEUE_NS, tid)
        _delete(_client, THREADS_NS, tid)
    for namespace, key in items:
        _delete(_client, namespace, key)


# --------------------------------------------------------------------------
# 1. The protocol, end to end.
# --------------------------------------------------------------------------


def test_decision_change_requires_queue_stop(page, stack, _client, cleanup):
    """The whole protocol over the real stack: the first decision registers
    WITHOUT a pause; a change while the queue runs is REFUSED (guidance, the
    item verifiably untouched); the banner's Stop queue flips the literal-true
    meta flag; the change then lands ("Decision changed", the item carries
    the new action); one dispatch pass of the real worker resumes the thread
    with the NEW decision — the routing evidence: approve at the final gate
    completes the pipeline. The change vehicle is a QUEUED action: gate
    escalate resumes immediately since issue #53, so it cannot stand in for
    one."""
    threads, _items = cleanup
    tid = _run_to_gate(stack, "it-decision-pause-a", "protocol")
    threads.append(tid)
    try:
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        page.locator("#gate-note").wait_for(timeout=30_000)

        # 1. The FIRST decision needs no pause (nothing is registered yet).
        #    Reject at gate1: the single candidate "plan" is preselected;
        #    the note is required.
        page.fill("#gate-note", "the plan misses the point")
        page.get_by_role("button", name="Reject", exact=True).click()
        page.wait_for_selector("text=Decision registered:", timeout=20_000)
        item = _get(_client, QUEUE_NS, tid)
        assert item is not None, "the decision item must exist after the first decision"
        assert item["resume"]["action"] == "reject"
        # The receipt + the banner name the pause-first protocol.
        page.wait_for_selector("text=/stop the queue first/i", timeout=20_000)

        # 2. A CHANGE while the queue runs is refused — the guidance ERROR
        #    (scoped to the alert: the banner copy ALSO contains "stop the
        #    queue first", so a bare text= wait would match it and prove
        #    nothing), and the registered decision is VERIFIABLY untouched
        #    in the store (the thread never resumed).
        page.get_by_role("button", name="Escalate", exact=True).click()
        page.wait_for_selector(
            'p[role="alert"] >> text=Stop the queue first', timeout=20_000
        )
        item = _get(_client, QUEUE_NS, tid)
        assert item is not None and item["resume"]["action"] == "reject", (
            f"the registered decision must be untouched, got {item!r}"
        )
        assert stack.interrupt_kind(tid) == "gate1", "the refusal must not resume the thread"

        # 3. Stop queue ON THE THREAD PAGE — the banner's toggle writes the
        #    same literal-true meta flag the Issues page writes, and the
        #    banner flips to the paused variant.
        stop = page.get_by_role("button", name="Stop queue", exact=True)
        stop.wait_for(timeout=20_000)
        stop.click()
        page.wait_for_selector("text=Start queue", timeout=20_000)
        meta = _get(_client, META_NS, "queue_paused")
        assert meta == {"paused": True}, f"the flag must be literal true: {meta!r}"
        page.wait_for_selector("text=/queue is stopped/i", timeout=20_000)

        # 4. With the queue stopped the change LANDS: "Decision changed"
        #    toast; the item carries the NEW action. The vehicle is Approve —
        #    still QUEUED at this plain gate (the PR-merge bypass needs a pr
        #    stage before the gate; gate1 has none). Gate Escalate cannot
        #    serve here: since issue #53 it resumes IMMEDIATELY (no item ever
        #    exists) — its own semantics live in
        #    tests/live/test_dashboard_escalate_bypass.py.
        page.get_by_role("button", name="Approve", exact=True).click()
        page.wait_for_selector("text=Decision changed:", timeout=20_000)
        item = _get(_client, QUEUE_NS, tid)
        assert item is not None, "the changed decision's item must exist"
        assert item["resume"]["action"] == "approve", (
            f"the item must carry the NEW action, got {item!r}"
        )

        # 5. Resume the queue (the toggle's other direction), then ONE
        #    dispatch pass of the real worker resumes the thread with the
        #    NEW decision — the routing evidence: approve at the FINAL gate
        #    completes the pipeline (status "done"; the stale reject item
        #    would have bounced the thread back to plan instead).
        page.get_by_role("button", name="Start queue", exact=True).click()
        deadline = time.time() + 20
        while time.time() < deadline:
            if _get(_client, META_NS, "queue_paused") != {"paused": True}:
                break
            time.sleep(0.5)
        else:
            pytest.fail("the Start queue toggle must clear the pause flag")
        _tick()
        _wait_status(stack, tid, "done")
    finally:
        _clear_paused(_client)


def test_first_decision_while_paused_needs_no_stop(page, stack, _client, cleanup):
    """Acceptance criterion 4: the gate fires on CHANGES ONLY. With the queue
    ALREADY stopped (the flag set through the store — the user stopped it for
    unrelated work, or from the Issues page), the FIRST decision on a
    freshly paused issue registers without the guidance: nothing is
    registered yet, so nothing can race the dispatcher."""
    threads, _items = cleanup
    tid = _run_to_gate(stack, "it-decision-pause-first", "first-while-paused")
    threads.append(tid)
    try:
        # Stop the queue BEFORE any decision exists — the thread runs to its
        # gate regardless (the pause only freezes DISPATCH, not active runs).
        _put(_client, META_NS, "queue_paused", {"paused": True})
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        page.locator("#gate-note").wait_for(timeout=30_000)

        # The first decision registers while the queue is stopped — no
        # guidance, no refusal (the item carries the chosen action).
        page.fill("#gate-note", "first decision while paused")
        page.get_by_role("button", name="Reject", exact=True).click()
        page.wait_for_selector("text=Decision registered:", timeout=20_000)
        item = _get(_client, QUEUE_NS, tid)
        assert item is not None, "the first decision must register while paused"
        assert item["resume"]["action"] == "reject", (
            f"the first decision must register as chosen, got {item!r}"
        )
        # And NO pause-first guidance anywhere: the refusal is for CHANGES.
        assert (
            page.locator('p[role="alert"] >> text=Stop the queue first').count() == 0
        ), "the pause-first gate refused a FIRST decision — it must fire on CHANGES only"
        # The banner's toggle reflects the externally-set pause (the page
        # reads the flag on mount) — it offers to START the queue.
        page.wait_for_selector("text=Start queue", timeout=20_000)
    finally:
        _clear_paused(_client)


# --------------------------------------------------------------------------
# 2. The escalation card + TERMINAL decisions ride the SAME gate.
# --------------------------------------------------------------------------


def _escalate_thread(stack, config_name: str, tag: str) -> str:
    """Start a real issue whose plan stage dies like a crashed server ->
    stage_error escalation -> the thread pauses at the ESCALATION decision
    point (the test_dashboard_queue_page pattern; runs/wait returns on the
    interrupt)."""
    stack.mock_fail(prompts=1)
    tid = stack.create_thread()
    config = stack.put_config(config_name, STAGES)
    stack.start(tid, f"Decision-change pause {tag}", config_name=config_name, config=config)
    assert stack.values(tid).get("status") == "escalated", stack.values(tid).get("status")
    assert stack.interrupt_kind(tid) == "escalation"
    return tid


def _run_ids(client: httpx.Client, tid: str) -> set:
    r = client.get(f"{STACK}/threads/{tid}/runs")
    assert r.status_code < 300, r.text
    return {run["run_id"] for run in r.json()}


def test_escalation_card_change_requires_queue_stop(page, stack, _client, cleanup):
    """The escalation card's decision channel rides the SAME pause-first gate
    (acceptance criterion 1: gate card, ESCALATION CARD, node panel — one
    ``decide()`` choke point). The first decision (Retry) needs no pause; a
    CHANGE (Restart pipeline) while the queue runs is refused with the
    guidance (the registered item verifiably untouched); with the queue
    stopped the change lands ("Decision changed", the item carries the new
    action)."""
    threads, _items = cleanup
    tid = _escalate_thread(stack, "it-decision-pause-esc", "escalation-card")
    threads.append(tid)
    try:
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        retry = page.get_by_role("button", name="Retry", exact=True)
        retry.wait_for(timeout=30_000)

        # 1. The FIRST decision needs no pause (nothing registered yet).
        retry.click()
        page.wait_for_selector("text=Decision registered:", timeout=20_000)
        item = _get(_client, QUEUE_NS, tid)
        assert item is not None, "the decision item must exist after the first decision"
        assert item["resume"] == {"action": "continue"}, item

        # 2. A CHANGE while the queue runs is refused — the guidance error
        #    is scoped to the alert (the banner copy ALSO contains "stop the
        #    queue first", so a bare text= wait would match it and prove
        #    nothing), and the registered item is verifiably untouched.
        page.get_by_role("button", name="Restart pipeline", exact=True).click()
        page.wait_for_selector(
            'p[role="alert"] >> text=Stop the queue first', timeout=20_000
        )
        item = _get(_client, QUEUE_NS, tid)
        assert item is not None and item["resume"] == {"action": "continue"}, (
            f"the registered decision must be untouched, got {item!r}"
        )

        # 3. With the queue STOPPED the change lands: "Decision changed"
        #    toast; the item carries the NEW action.
        page.get_by_role("button", name="Stop queue", exact=True).click()
        page.wait_for_selector("text=Start queue", timeout=20_000)
        assert _get(_client, META_NS, "queue_paused") == {"paused": True}
        page.get_by_role("button", name="Restart pipeline", exact=True).click()
        page.wait_for_selector("text=Decision changed:", timeout=20_000)
        item = _get(_client, QUEUE_NS, tid)
        assert item is not None and item["resume"] == {"action": "restart"}, (
            f"the item must carry the NEW action, got {item!r}"
        )
    finally:
        _clear_paused(_client)


def test_terminal_decision_change_requires_queue_stop(page, stack, _client, cleanup):
    """TERMINAL decisions (escalation cancel) ride the SAME pause-first gate
    (acceptance criterion 1: "terminal included") — exactly one resume path
    exists. A cancel while a decision is registered + the queue runs is
    REFUSED: no resume run is created (the immediate terminal stream never
    fires), the thread stays at its escalation, the item is untouched. With
    the queue stopped the cancel lands on its IMMEDIATE path: the issue
    closes (status ``cancelled``) WITHOUT ever queueing — closing waits for
    nothing."""
    threads, _items = cleanup
    tid = _escalate_thread(stack, "it-decision-pause-term", "terminal")
    threads.append(tid)
    runs_before = _run_ids(_client, tid)
    try:
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        retry = page.get_by_role("button", name="Retry", exact=True)
        retry.wait_for(timeout=30_000)

        # 1. Register a NON-TERMINAL decision first (needs no pause) — the
        #    terminal cancel then overwrites a REGISTERED decision: the gate
        #    must fire for terminal actions too.
        retry.click()
        page.wait_for_selector("text=Decision registered:", timeout=20_000)
        item = _get(_client, QUEUE_NS, tid)
        assert item is not None and item["resume"] == {"action": "continue"}, item

        # 2. The terminal change (cancel) while the queue runs is REFUSED —
        #    guidance surfaced, and PROVEABLY no resume run was created (the
        #    refusal precedes the immediate terminal stream).
        page.get_by_role("button", name="Cancel issue").click()
        page.get_by_role("button", name="Yes, cancel").click()
        page.wait_for_selector(
            'p[role="alert"] >> text=Stop the queue first', timeout=20_000
        )
        assert _run_ids(_client, tid) == runs_before, (
            "the refused terminal decision created a resume run — the gate "
            "must precede the immediate terminal stream"
        )
        item = _get(_client, QUEUE_NS, tid)
        assert item is not None and item["resume"] == {"action": "continue"}, (
            f"the registered decision must be untouched, got {item!r}"
        )
        assert stack.interrupt_kind(tid) == "escalation", (
            "the refusal must not resume the thread"
        )

        # 3. Stop the queue (the banner toggle), then the cancel LANDS on
        #    its immediate path: the issue closes (status cancelled) — a
        #    terminal decision never queues, so the item still carries the
        #    OLD action (the stale item is the worker's prune, not ours).
        page.get_by_role("button", name="Stop queue", exact=True).click()
        page.wait_for_selector("text=Start queue", timeout=20_000)
        assert _get(_client, META_NS, "queue_paused") == {"paused": True}
        page.get_by_role("button", name="Yes, cancel").click()
        deadline = time.time() + 90
        status = ""
        while time.time() < deadline:
            status = stack.values(tid).get("status")
            if status == "cancelled":
                break
            time.sleep(1)
        assert status == "cancelled", (
            f"the terminal decision never completed (status {status!r})"
        )
        item = _get(_client, QUEUE_NS, tid)
        assert item is not None and item["resume"] == {"action": "continue"}, (
            f"a terminal decision must never touch the queue, got {item!r}"
        )
    finally:
        _clear_paused(_client)


# --------------------------------------------------------------------------
# 3. Mobile 360 px: the banner stays phone-safe.
# --------------------------------------------------------------------------


def test_decision_banner_mobile_360(page, stack, _client, cleanup):
    """At 360 px the decision-registered banner never scrolls the page
    sideways, and the stop/resume toggle stays a >= 40 px touch target
    (dashboard/AGENTS.md mobile rules). The toggle still works at the
    narrow viewport (it stops the queue)."""
    threads, _items = cleanup
    tid = _run_to_gate(stack, "it-decision-pause-mobile", "mobile")
    threads.append(tid)
    try:
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        page.locator("#gate-note").wait_for(timeout=30_000)
        # Register the first decision (no pause needed) so the banner — and
        # its toggle — render.
        page.fill("#gate-note", "mobile probe")
        page.get_by_role("button", name="Reject", exact=True).click()
        page.wait_for_selector("text=Decision registered:", timeout=20_000)

        page.set_viewport_size({"width": 360, "height": 844})
        try:
            # No horizontal page scroll (the AGENTS.md rule).
            scroll = page.evaluate(
                "() => ({w: document.documentElement.scrollWidth, "
                "c: document.documentElement.clientWidth})"
            )
            assert scroll["w"] <= scroll["c"] + 1, f"horizontal page scroll: {scroll}"

            # The toggle is visible and a comfortable touch target.
            toggle = page.get_by_role("button", name="Stop queue", exact=True)
            assert toggle.is_visible(), "the banner's stop/resume toggle must render"
            height = toggle.evaluate("(el) => el.getBoundingClientRect().height")
            assert height >= 40, f"the toggle must stay a >= 40px touch target: {height}"

            # The toggle still works at 360 px (it stops the queue).
            toggle.click()
            page.wait_for_selector("text=Start queue", timeout=20_000)
            meta = _get(_client, META_NS, "queue_paused")
            assert meta == {"paused": True}, f"the flag must be literal true: {meta!r}"
        finally:
            page.set_viewport_size({"width": 1280, "height": 800})
    finally:
        _clear_paused(_client)