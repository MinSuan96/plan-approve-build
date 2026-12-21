"""LIVE integration tests — queue ordering on the RUNNING system: float-rank
dispatch + three-way order agreement.

What the unit suite pins separately (``tests/test_queue.py`` — the worker key
against the fake transport; ``tests/test_queue_order_parity.py`` — the two
comparators under Node) and what the queue-page live tests pin on the route
side (``test_dashboard_queue_page.py`` — the store -> ``/api/queue``
normalization) leave ONE promise unproven on a running system: ARCHITECTURE.md
§Issue queue's "the dispatcher, the page's ranks, and the thread page's
position banner can never disagree" — END TO END.

These tests prove it on the real stack (real Postgres JSONB store, real
``QueueWorker.tick()`` over real HTTP, the real dashboard's ``/api/queue``):

- an item whose ``order`` is an INTEGER-VALUED FLOAT (``2.0`` — reachable only
  via a raw store write; JSON has a single Number type, so the Python worker
  sees float 2.0 while the dashboard's JS sees the integer 2) DISPATCHES ahead
  of a FIFO item enqueued EARLIER — the worker's ``_queue_sort_key`` ranks it
  (``float.is_integer()``), exactly where the route/comparators put it;
- a NON-integer float (``2.5``) is NOT a rank on the real worker: the item
  falls to the FIFO block and dispatches by ``enqueued_at``;
- the worker's ACTUAL dispatch sequence (concurrency 1 — one item per tick,
  observed via the queue item's dequeue) equals the ``/api/queue`` ``position``
  numbers for the same seed.

Boot the stack per :mod:`tests.live.conftest` (Postgres 5433, mock OpenCode
4100, Aegra 2097), THEN the dashboard from THIS checkout on port 3123, and
run with the gate open::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run --with playwright pytest tests/live -q
"""

from __future__ import annotations

import asyncio
import os
import time

import httpx
import pytest

from plan_approve_build.queue_worker import QueueWorker
from tests.live.conftest import STACK_URL as STACK  # noqa: E402
from tests.live.conftest import dashboard_gate  # noqa: E402

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

QUEUE_NS = ["pipeline", "queue"]
PINS_NS = ["pipeline", "pins"]
CONFIGS_NS = ["pipeline", "configs"]

PLAN_STAGE = {"id": "plan", "kind": "plan"}
GATE1 = {"id": "gate1", "kind": "gate"}

# The seed tags (each gets its own config ``it-flt-rank-<tag>``).
_TAGS = ("int1", "flt", "bad", "fifo")


# --------------------------------------------------------------------------
# helpers (the test_queue_live / test_dashboard_queue_page patterns)
# --------------------------------------------------------------------------


def _drain(client: httpx.Client) -> None:
    """Clean slate: delete every pipeline thread, every queue item, and the
    concurrency + pause settings — slot counting starts from zero held slots
    and dispatching from the default (not paused)."""
    r = client.post(
        f"{STACK}/threads/search",
        json={"metadata": {"graph": "pipeline"}, "limit": 1000},
    )
    assert r.status_code < 300, f"thread search failed: {r.status_code} {r.text}"
    for t in r.json():
        tid = t["thread_id"]
        r = client.delete(f"{STACK}/threads/{tid}")
        if r.status_code >= 400:
            # A live run may block the delete — cancel its runs, then retry.
            rr = client.get(f"{STACK}/threads/{tid}/runs")
            for run in (rr.json() if rr.status_code < 300 else []):
                client.post(f"{STACK}/threads/{tid}/runs/{run['run_id']}/cancel")
            time.sleep(1)
            r = client.delete(f"{STACK}/threads/{tid}")
        assert r.status_code < 300, f"thread delete failed: {r.status_code} {r.text}"
    r = client.post(
        f"{STACK}/store/items/search",
        json={"namespace_prefix": QUEUE_NS, "limit": 500},
    )
    assert r.status_code < 300, r.text
    for item in r.json().get("items", []):
        client.request(
            "DELETE",
            f"{STACK}/store/items",
            json={"namespace": item["namespace"], "key": item["key"]},
        )
    for key in ("queue_concurrency", "queue_paused"):
        client.request(
            "DELETE", f"{STACK}/store/items", json={"namespace": ["pipeline", "meta"], "key": key}
        )


def _seed_queued_with_item(stack, tag: str, item_value: dict) -> str:
    """A QUEUED thread (the new-issue flow's shape: pin + queued state write)
    with a RAW queue item value — the ``order`` shapes only a raw store write
    can produce (the dashboard's JS writers emit integers)."""
    config = stack.put_config(f"it-flt-rank-{tag}", [PLAN_STAGE, GATE1])
    r = stack.client.post(
        f"{STACK}/threads",
        json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
    )
    assert r.status_code < 300, r.text
    tid = r.json()["thread_id"]
    stack.store_put(PINS_NS, tid, {"name": config["name"], "config": config})
    r = stack.client.post(
        f"{STACK}/threads/{tid}/state",
        json={
            "values": {
                "title": f"Float-rank issue {tag}",
                "issue": f"Float-rank issue {tag}",
                "repo": "demo",
                "plan": "",
                "gate": None,
                "feedback": None,
                "round": 0,
                "status": "queued",
            }
        },
    )
    assert r.status_code < 300, r.text
    r = stack.client.put(
        f"{STACK}/store/items",
        json={"namespace": QUEUE_NS, "key": tid, "value": item_value},
    )
    assert r.status_code < 300, r.text
    return tid


def _queue_items(client: httpx.Client) -> dict[str, dict]:
    r = client.post(
        f"{STACK}/store/items/search",
        json={"namespace_prefix": QUEUE_NS, "limit": 500},
    )
    assert r.status_code < 300, r.text
    return {i["key"]: i["value"] for i in r.json().get("items", [])}


def _tick() -> None:
    """One dispatch pass of the REAL worker against the REAL server (the
    ``test_agent_error_escalation`` pattern — no worker process needed).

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


def _wait_run(client: httpx.Client, tid: str, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(f"{STACK}/threads/{tid}/runs")
        assert r.status_code < 300, r.text
        runs = r.json()
        if runs:
            return runs[0]
        time.sleep(1)
    raise AssertionError(f"no run appeared on {tid} within {timeout}s")


def _wait_status(client: httpx.Client, tid: str, status: str, timeout: float = 60.0) -> dict:
    """Poll the thread state until ``status`` lands (the slot-release point —
    ``awaiting_gate`` holds no slot, so the next tick can dispatch)."""
    deadline = time.time() + timeout
    state: dict = {}
    while time.time() < deadline:
        r = client.get(f"{STACK}/threads/{tid}/state")
        assert r.status_code < 300, r.text
        state = r.json()
        if ((state.get("values") or {}).get("status")) == status:
            return state
        time.sleep(1)
    raise AssertionError(f"{tid} never reached status {status!r}: {state}")


def _cleanup(stack, tids: list[str]) -> None:
    """Thorough teardown (a leaked thread would poison the modules that
    follow): cancel live runs, delete the threads, and drop the queue/pin/
    config items."""
    client = stack.client
    for tid in tids:
        rr = client.get(f"{STACK}/threads/{tid}/runs")
        if rr.status_code < 300:
            for run in rr.json():
                client.post(f"{STACK}/threads/{tid}/runs/{run['run_id']}/cancel")
        time.sleep(0.5)
        try:
            r = client.delete(f"{STACK}/threads/{tid}")
            assert r.status_code < 300, f"thread delete failed: {r.text}"
        except Exception:  # noqa: BLE001 - teardown is best effort
            pass
        for ns in (QUEUE_NS, PINS_NS):
            client.request(
                "DELETE", f"{STACK}/store/items", json={"namespace": ns, "key": tid}
            )
    for tag in _TAGS:
        client.request(
            "DELETE",
            f"{STACK}/store/items",
            json={"namespace": CONFIGS_NS, "key": f"it-flt-rank-{tag}"},
        )


@pytest.fixture(scope="module")
def page():
    """One logged-in browser page for the module (the /api/queue read is
    cookie-authed). FAILS (never skips) without playwright, a password, or a
    reachable dashboard — the shared gate (tests/live/conftest.py)."""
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


# --------------------------------------------------------------------------
# the running-system order contract
# --------------------------------------------------------------------------


def test_float_rank_dispatch_and_api_positions_agree(stack, page):
    """The dispatcher's ACTUAL sequence equals the API's positions for a seed
    that exercises the whole rank value space:

    - ``int1`` (rank 1) and ``flt`` (rank 2.0 — an integer-valued FLOAT, the
      shape a raw store write produces and the dashboard's JS cannot tell from
      the integer 2) sort into the ranked block by ``order``;
    - ``bad`` (rank 2.5 — NOT integer-valued, malformed on BOTH sides) and
      ``fifo`` (no rank) fall to the FIFO block, ordered by ``enqueued_at``
      (…01 before …04).

    The worker (real HTTP store reads — Postgres JSONB preserves the float)
    must dispatch int1 -> flt -> fifo -> bad, one per tick at concurrency 1.
    The pre-fix worker (``isinstance(order, int)`` only) would have treated
    2.0 as malformed and dispatched fifo BEFORE flt — the displayed order
    (which ranks 2.0) disagreeing with the dispatch order (the exact
    divergence the "identical in all three comparators" contract exists to
    prevent).
    """
    _drain(stack.client)
    int1 = _seed_queued_with_item(
        stack, "int1", {"enqueued_at": "2026-01-01T00:00:05Z", "order": 1}
    )
    flt = _seed_queued_with_item(
        stack, "flt", {"enqueued_at": "2026-01-01T00:00:09Z", "order": 2.0}
    )
    bad = _seed_queued_with_item(
        stack, "bad", {"enqueued_at": "2026-01-01T00:00:04Z", "order": 2.5}
    )
    fifo = _seed_queued_with_item(
        stack, "fifo", {"enqueued_at": "2026-01-01T00:00:01Z"}
    )
    # The expected order: ranked block first (1, then 2.0), then the FIFO
    # block by enqueued_at (…01 before …04).
    expected = [int1, flt, fifo, bad]
    try:
        # The store preserved the RAW values — the worker reads a FLOAT for
        # ``flt`` (JSON has a single Number type: the dashboard's JSON.parse
        # collapses 2.0 to the integer 2, but Python's json.loads keeps
        # float 2.0 — the worker is the side that must rank it).
        for tid, want in ((flt, 2.0), (bad, 2.5)):
            r = stack.client.get(
                f"{STACK}/store/items",
                params={"namespace": "pipeline.queue", "key": tid},
            )
            assert r.status_code < 300, r.text
            raw = (r.json().get("value") or {}).get("order")
            assert isinstance(raw, float) and raw == want, (tid, raw)

        # The route's positions for the same seed: the ranked block first,
        # the FIFO block after — the comparator's order, not the worker's.
        resp = page.request.get(f"{DASHBOARD_URL}/api/queue")
        assert resp.status == 200, resp.text()
        rows = {row["thread_id"]: row for row in resp.json()["items"]}
        positions = [rows[t]["position"] for t in expected]
        assert positions == [1, 2, 3, 4], {t: rows[t].get("position") for t in expected}

        # The worker's ACTUAL dispatch sequence: concurrency 1 — one item per
        # tick (each dispatched thread pauses at its gate, releasing its
        # slot). The dequeue IS the dispatch order.
        for want in expected:
            before = _queue_items(stack.client)
            _tick()
            gone: set[str] = set()
            deadline = time.time() + 30
            while time.time() < deadline and not gone:
                gone = set(before) - set(_queue_items(stack.client))
                if not gone:
                    time.sleep(1)
            assert gone == {want}, (
                f"the tick dispatched {gone or 'nothing'} — expected {want} "
                "(the dispatch order disagrees with the API's positions)"
            )
            _wait_run(stack.client, want)
            # The dispatched thread pauses at its gate — the slot releases
            # (awaiting_gate holds none) and the next tick can dispatch.
            _wait_status(stack.client, want, "awaiting_gate", timeout=60)
    finally:
        _cleanup(stack, expected)