"""LIVE integration tests — the stopped-queue banner's edges (issue/queue-stop).

The queue-stop change gave the thread page's banners paused variants
(``pipeline/meta`` -> ``queue_paused``, read through the shared
``isPausedMeta`` in ``dashboard/lib/queue.ts``). ``test_issue_stop_edit``
covers the QUEUED banner with its queue item present; these probes cover the
changed surfaces that leaves open — what only a RUNNING system proves:

- the DRAFT banner's paused copy: with the queue STOPPED, a draft's
  "Not started" banner must say nothing will start until the queue is
  resumed (the plan's consistency item — the same complaint, prevented on
  the draft page). The draft page has to read the flag too;
- ``GET /api/queue``'s ``paused`` field through the REAL store for the
  literal-true shape ({"paused": true} -> true) and the malformed tolerance
  the shared ``isPausedMeta`` promises: only a LITERAL true pauses —
  missing/malformed = not paused, mirroring ``queue_worker.py::_paused``;
- the queued banner's paused variant when the queue ITEM is gone (position
  unknown — fetch miss / lost item): the copy must still say the queue is
  stopped (no position suffix), keep the warning treatment, and revert to
  the original promise on resume.

Boot the stack per :mod:`tests.live.conftest` (isolated Postgres, mock
OpenCode, ``aegra serve``), THEN the dashboard from the checkout under test
pointed at the SAME stack::

    cd dashboard
    $env:AEGRA_URL="http://127.0.0.1:2097"; $env:DASHBOARD_PASSWORD="<pw>"
    npm run dev -- --port 3123

Run with the live gate open::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run --with playwright pytest tests/live/test_queue_paused_banner.py -q

Every test owns its pause flag: the module teardowns here do NOT clean it
(only this module's ``finally`` blocks delete ``queue_paused``), so a later
module never inherits a stopped queue.
"""

from __future__ import annotations

import os
import re

import httpx
import pytest

from tests.live.conftest import MOCK_URL as MOCK
from tests.live.conftest import STACK_URL as STACK
from tests.live.conftest import dashboard_gate

QUEUE_NS = ["pipeline", "queue"]
META_NS = ["pipeline", "meta"]
PINS_NS = ["pipeline", "pins"]
CONFIGS_NS = ["pipeline", "configs"]

CONFIG_NAME = "it-pause-banner-a"
PLAN_STAGE = {"id": "plan", "kind": "plan"}
GATE1 = {"id": "gate1", "kind": "gate"}

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")


# --------------------------------------------------------------------------
# fixtures — the same shapes test_issue_stop_edit uses (its page/seed_thread
# pattern, trimmed to what the banner probes need)
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def seeded_store(_client: httpx.Client):
    """The store the banner probes need: one pipeline config (the draft page
    renders its pinned config), and the servers registry pointing every role
    at the mock OpenCode server. Teardown removes everything it seeded."""
    try:
        _client.post(f"{MOCK}/_mock/reset")
        for role in ("dev", "test", "production"):
            r = _client.put(
                f"{STACK}/store/items",
                json={
                    "namespace": ["pipeline", "servers"],
                    "key": role,
                    "value": {"url": MOCK, "workspace": "/repo", "password": None},
                },
            )
            assert r.status_code < 300, r.text
        r = _client.put(
            f"{STACK}/store/items",
            json={
                "namespace": CONFIGS_NS,
                "key": CONFIG_NAME,
                "value": {"name": CONFIG_NAME, "stages": [PLAN_STAGE, GATE1]},
            },
        )
        assert r.status_code < 300, r.text
        yield
    finally:
        _client.request(
            "DELETE", f"{STACK}/store/items", json={"namespace": CONFIGS_NS, "key": CONFIG_NAME}
        )
        for role in ("dev", "test", "production"):
            _client.request(
                "DELETE", f"{STACK}/store/items", json={"namespace": ["pipeline", "servers"], "key": role}
            )


@pytest.fixture(scope="module")
def page(seeded_store):
    """One logged-in browser page for the module. FAILS (never skips) without
    playwright, a password, or a reachable dashboard — same gate as
    test_issue_stop_edit."""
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


@pytest.fixture
def seed_thread(seeded_store, _client: httpx.Client):
    """Seed a pipeline thread the way the dashboard does; teardown removes
    the thread + its pin + any queue item it made. ``queued`` additionally
    writes the queue item (the Start sequence's shape); leave it False to
    simulate a queued thread whose item is gone."""

    def _make(tag: str, *, queued: bool = False, with_item: bool = True) -> str:
        r = _client.post(
            f"{STACK}/threads",
            json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
        )
        assert r.status_code < 300, r.text
        tid = r.json()["thread_id"]
        r = _client.put(
            f"{STACK}/store/items",
            json={"namespace": PINS_NS, "key": tid, "value": {"name": CONFIG_NAME}},
        )
        assert r.status_code < 300, r.text
        title = f"Pause-banner {tag}"
        r = _client.post(
            f"{STACK}/threads/{tid}/state",
            json={"values": {
                "title": title,
                "issue": f"Original description of the {tag} issue.",
                "repo": "demo",
                "plan": "",
                "gate": None,
                "feedback": None,
                "round": 0,
                "status": "queued" if queued else "draft",
            }},
        )
        assert r.status_code < 300, r.text
        if queued and with_item:
            r = _client.put(
                f"{STACK}/store/items",
                json={"namespace": QUEUE_NS, "key": tid, "value": {"enqueued_at": "2026-01-01T00:00:01Z"}},
            )
            assert r.status_code < 300, r.text
        return tid

    made: list[str] = []
    # Rebind so teardown sees every id even if the test made several.
    def _tracked(*args, **kwargs) -> str:
        tid = _make(*args, **kwargs)
        made.append(tid)
        return tid

    yield _tracked
    for tid in made:
        try:
            _client.delete(f"{STACK}/threads/{tid}")
        except Exception:  # noqa: BLE001 - teardown is best effort
            pass
        _client.request("DELETE", f"{STACK}/store/items", json={"namespace": PINS_NS, "key": tid})
        _client.request("DELETE", f"{STACK}/store/items", json={"namespace": QUEUE_NS, "key": tid})


def _set_paused(_client: httpx.Client, paused: bool) -> None:
    """Write the flag the way the Issues page queue controls do: the real store
    shape ({"paused": bool}) under pipeline/meta."""
    r = _client.put(
        f"{STACK}/store/items",
        json={"namespace": META_NS, "key": "queue_paused", "value": {"paused": paused}},
    )
    assert r.status_code < 300, r.text


def _clear_paused(_client: httpx.Client) -> None:
    """Best-effort flag removal (every test's finally block)."""
    try:
        _client.request(
            "DELETE", f"{STACK}/store/items", json={"namespace": META_NS, "key": "queue_paused"}
        )
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


def _goto_thread(page, tid: str) -> None:
    page.goto(f"{DASHBOARD_URL}/issues/{tid}")
    page.wait_for_selector("text=/Not started|In queue|Escalated/", timeout=20_000)


# --------------------------------------------------------------------------
# the probes
# --------------------------------------------------------------------------


def test_draft_banner_warns_when_queue_stopped(page, seed_thread, _client):
    """The plan's consistency item: with the queue STOPPED, the DRAFT banner
    must carry the same warning as the queued one — "Start queues it, but the
    queue is stopped, so nothing will start until you resume the queue." The
    draft page reads the flag too; otherwise a draft page keeps promising
    "; the pipeline runs when a slot frees." while nothing can start."""
    tid = seed_thread("draft-paused")
    try:
        _set_paused(_client, True)
        _goto_thread(page, tid)
        page.wait_for_selector("text=Not started", timeout=20_000)
        try:
            page.wait_for_selector("text=/queue is stopped/i", timeout=15_000)
        except Exception:  # noqa: BLE001
            pytest.fail(
                "the draft banner never says the queue is stopped — with "
                "pipeline/meta queue_paused={'paused': true}, the draft's "
                "'Not started' banner still promises the pipeline runs when a "
                "slot frees. Likely cause: the queue-position effect resets "
                "queuePaused for every non-queued thread, so the draft branch's "
                "paused copy is unreachable (dead code).",
                pytrace=False,
            )
        assert page.get_by_text("the pipeline runs when a slot frees").count() == 0, (
            "the draft banner still shows the unpaused promise next to the warning"
        )
        # The actions are unchanged: Edit + Start (Start queues it — the
        # pause only changes what the banner SAYS).
        assert page.get_by_role("button", name="Edit", exact=True).is_visible()
        assert page.get_by_role("button", name="Start", exact=True).is_visible()
    finally:
        _clear_paused(_client)


def test_api_queue_paused_flag_shapes(page, _client):
    """GET /api/queue's ``paused`` field through the REAL store — the
    refactored route (shared ``isPausedMeta``) must report the literal-true
    shape as paused, and keep the worker's tolerance: missing/malformed =
    not paused (only a literal ``true`` pauses)."""
    try:
        # The shape the Issues page's Stop button writes: paused.
        _set_paused(_client, True)
        data = page.request.get(f"{DASHBOARD_URL}/api/queue").json()
        assert data["paused"] is True, f"literal true must pause: {data['paused']!r}"

        # Malformed shapes: NOT paused (mirrors queue_worker.py::_paused —
        # only a literal True pauses; dict shapes the store certainly holds).
        for value in ({"paused": "true"}, {"paused": 1}, {}, {"yes": True}):
            r = _client.put(
                f"{STACK}/store/items",
                json={"namespace": META_NS, "key": "queue_paused", "value": value},
            )
            assert r.status_code < 300, r.text
            data = page.request.get(f"{DASHBOARD_URL}/api/queue").json()
            assert data["paused"] is False, f"value {value!r} must NOT pause: {data['paused']!r}"

        # Missing key: not paused (the store-default state).
        _clear_paused(_client)
        data = page.request.get(f"{DASHBOARD_URL}/api/queue").json()
        assert data["paused"] is False
        # The rest of the contract is intact alongside the flag.
        assert isinstance(data["items"], list)
        assert isinstance(data["concurrency"], int) and data["concurrency"] >= 1
    finally:
        _clear_paused(_client)


def test_queued_banner_paused_without_queue_item(page, seed_thread, _client):
    """The queued banner's paused variant when the position is UNKNOWN (the
    queue item is gone — lost delete / fetch miss): the copy must still say
    the queue is stopped (with NO position suffix), keep the warning
    treatment, and revert to the original promise on resume."""
    tid = seed_thread("queued-no-item", queued=True, with_item=False)
    try:
        _set_paused(_client, True)
        _goto_thread(page, tid)
        page.wait_for_selector("text=In queue", timeout=20_000)
        page.wait_for_selector("text=/queue is stopped/i", timeout=15_000)

        # No position suffix (the item is gone — queuePosition is null).
        assert page.get_by_text(re.compile(r"position \d+ of \d+")).count() == 0, (
            "a position suffix rendered without a queue item"
        )
        assert page.get_by_text("the pipeline starts when a slot frees").count() == 0, (
            "the paused banner still promises the pipeline will start"
        )
        # The consolidated issues page owns the queue sections now — the
        # banner links to the Waiting in queue section, not a /queue page.
        queue_link = page.get_by_role("link", name="View the queue")
        assert queue_link.is_visible()
        assert queue_link.get_attribute("href") == "/issues#waiting"

        # The warning treatment: the banner container renders the warning
        # token (same palette as the Issues page queue's paused banner), not the default
        # card background.
        banner_bg = page.evaluate(
            """() => {
                const el = [...document.querySelectorAll("div")].find(
                    (d) => typeof d.className === "string"
                        && d.className.includes("bg-warning")
                        && d.textContent.includes("queue is stopped"));
                return el ? getComputedStyle(el).backgroundColor : null;
            }"""
        )
        assert banner_bg, "no warning-styled banner container found"
        assert banner_bg != "rgba(0, 0, 0, 0)", "the warning banner has no background — cosmetic-only"

        # Resume: the poller re-fetches and the original promise returns.
        _set_paused(_client, False)
        page.wait_for_selector(
            "text=the pipeline starts when a slot frees", timeout=20_000
        )
        assert page.get_by_text("queue is stopped").count() == 0
    finally:
        _clear_paused(_client)
