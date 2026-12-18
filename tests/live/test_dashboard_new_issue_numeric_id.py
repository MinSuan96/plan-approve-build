"""LIVE browser tests — the new-issue page's NUMERIC thread-id flow.

The allocator route's HTTP contract is pinned by
``test_dashboard_thread_id_api.py`` and the server-side call sequence by
``test_draft_start.py``; what only a real browser proves is the changed
CLIENT surface end-to-end:

- submitting a new issue in the UI allocates the counter's next number and
  lands on ``/issues/<numeric-id>`` — the thread exists server-side under
  that id with the drafted state (title/issue/repo, status ``draft``), and
  the counter persisted ``{"next": n+1}`` (the persistency the issue
  demands for restarts/redeployments);
- a second submit takes the NEXT number (1, then 2 from a fresh counter);
- the issues list shows the FULL numeric id — the UUID-era
  ``slice(0, 8)…`` truncation is gone — at desktop AND at a 360 px phone
  viewport with no horizontal page scroll (the dashboard's mobile rules);
- the consolidated Issues page's Waiting in queue section shows the full
  numeric id too (its truncation sites came off in the same change).

Boot the stack per :mod:`tests.live.conftest` (isolated Postgres, mock
OpenCode, ``aegra serve``), THEN the dashboard from the checkout under test
pointed at the SAME stack::

    cd dashboard
    $env:AEGRA_URL="http://127.0.0.1:2097"; $env:DASHBOARD_PASSWORD="<pw>"
    npm run dev -- --port 3123

Run with the live gate open::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run --with playwright pytest tests/live/test_dashboard_new_issue_numeric_id.py -q

NOTE: ``PAB_DASHBOARD_URL`` must use the SAME host the dev server was booted
with (``localhost``, not ``127.0.0.1``): Next 16 blocks CROSS-ORIGIN dev
resources (the HMR WebSocket — the dev server logs "Blocked cross-origin
request"), and without HMR the page never hydrates — the login form's React
handler never attaches, a click submits the form NATIVELY (a GET to
``/login?password=...``), and every browser test times out at login.

The browser tests SKIP without playwright, ``PAB_DASHBOARD_PASSWORD``, or a
reachable dashboard — the unit suite stays server-free and browser-free by
design.
"""

from __future__ import annotations

import os
import re

import httpx
import pytest

from tests.live.conftest import STACK_URL as STACK, dashboard_gate

META_NS = ["pipeline", "meta"]
QUEUE_NS = ["pipeline", "queue"]
SEQ_KEY = "thread_seq"

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

# The numeric id long enough that a re-introduced slice(0, 8) + "…" would
# be obvious ("12345678…"), and short enough to assert verbatim.
LONG_ID = "12345"


# -- helpers -------------------------------------------------------------------


def _drop_thread(client: httpx.Client, tid: str) -> None:
    """Best-effort thread delete (pre-clean / teardown)."""
    try:
        client.delete(f"{STACK}/threads/{tid}")
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


def _drop_queue_item(client: httpx.Client, tid: str) -> None:
    try:
        client.request("DELETE", f"{STACK}/store/items", json={"namespace": QUEUE_NS, "key": tid})
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


def _seed_counter(client: httpx.Client, n: int) -> None:
    r = client.put(
        f"{STACK}/store/items",
        json={"namespace": META_NS, "key": SEQ_KEY, "value": {"next": n}},
    )
    assert r.status_code < 300, f"counter seed failed: {r.status_code} {r.text}"


def _read_seq(client: httpx.Client) -> object:
    r = client.post(
        f"{STACK}/store/items/search",
        json={"namespace_prefix": META_NS, "limit": 100},
    )
    assert r.status_code < 300, r.text
    item = next((i for i in r.json().get("items", []) if i["key"] == SEQ_KEY), None)
    return (item or {}).get("value")


def _seed_numeric_thread(client: httpx.Client, tid: str, *, title: str, status: str = "draft") -> None:
    """A pipeline thread under an EXPLICIT numeric id, seeded the way the
    new-issue flow does it (graph_id metadata + a direct state write)."""
    r = client.post(
        f"{STACK}/threads",
        json={
            "threadId": tid,
            "metadata": {"graph": "pipeline", "graph_id": "pipeline"},
            "ifExists": "raise",
        },
    )
    assert r.status_code < 300, f"thread create failed: {r.status_code} {r.text}"
    assert r.json()["thread_id"] == tid
    s = client.post(
        f"{STACK}/threads/{tid}/state",
        json={
            "values": {
                "title": title,
                "issue": f"{title} — seeded for the numeric-id display suite.",
                "repo": "demo",
                "plan": "",
                "gate": None,
                "feedback": None,
                "round": 0,
                "status": status,
            }
        },
    )
    assert s.status_code < 300, f"state write failed: {s.status_code} {s.text}"


def _fill_and_submit(page, title: str) -> None:
    """Fill the new-issue form (repo "demo" from the seeded picker) and
    submit it."""
    page.goto(f"{DASHBOARD_URL}/issues/new")
    page.fill("#issue-title", title)
    page.fill("#issue", f"{title} — written by the numeric-id browser suite.")
    page.select_option("#issue-repo", "demo")
    page.click("button[type=submit]")


# -- fixtures ------------------------------------------------------------------


@pytest.fixture(scope="module")
def seeded_store(_client: httpx.Client):
    """The store fixture the browser flows need: the repo picker options
    (``pipeline/meta`` -> ``repos``). The submit flow runs NO pipeline
    (draft only), so no configs/pins/servers are needed. Teardown removes
    what it seeded."""
    r = _client.put(
        f"{STACK}/store/items",
        json={"namespace": META_NS, "key": "repos", "value": {"names": ["demo"]}},
    )
    assert r.status_code < 300, r.text
    yield
    _client.request("DELETE", f"{STACK}/store/items", json={"namespace": META_NS, "key": "repos"})


@pytest.fixture(scope="module")
def page(seeded_store):
    """One logged-in browser page for the module. FAILS (never skips) without
    playwright, a password, or a reachable dashboard — same gate as the
    other dashboard browser modules."""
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
def made_threads(_client: httpx.Client):
    """Track every thread a test makes so teardown cleans it (even on
    failure) — the registry pattern the sibling browser modules use."""
    made: list[str] = []
    yield made
    for tid in made:
        _drop_queue_item(_client, tid)
        _drop_thread(_client, tid)


# -- the new-issue flow through the real page ----------------------------------


def test_submit_lands_on_a_numeric_thread_id(page, _client, made_threads):
    """THE flow: from a fresh counter (1) with the numbers free, submitting
    the form lands on ``/issues/1`` — a numeric id — and the thread exists
    server-side under it with the drafted state and the persisted counter
    (``{"next": 2}``)."""
    for tid in ("1", "2"):
        _drop_thread(_client, tid)
    _seed_counter(_client, 1)
    made_threads.extend(["1", "2"])
    try:
        _fill_and_submit(page, "IT numeric-id browser submit")
        page.wait_for_url(re.compile(r"/issues/\d+$"), timeout=30_000)
        tid = page.url.rstrip("/").split("/")[-1]
        assert tid == "1", f"expected the counter's first number, got {page.url}"

        # Server-side: the thread exists under that id, drafted with the
        # form's values (the page's create + draft-write sequence landed).
        s = _client.get(f"{STACK}/threads/{tid}/state")
        assert s.status_code == 200, s.text
        values = s.json().get("values") or {}
        assert values.get("status") == "draft", values
        assert values.get("title") == "IT numeric-id browser submit", values
        assert values.get("repo") == "demo", values
        # The counter persisted at allocation time — the restart/redeploy
        # persistency the issue demands.
        assert _read_seq(_client) == {"next": 2}, _read_seq(_client)
    finally:
        for tid in ("1", "2"):
            _drop_thread(_client, tid)


def test_second_submit_takes_the_next_number(page, _client, made_threads):
    """Two consecutive submits through the page take 1 then 2 — the counter
    advances per submit (no reuse, no rewind)."""
    for tid in ("1", "2"):
        _drop_thread(_client, tid)
    _seed_counter(_client, 1)
    made_threads.extend(["1", "2"])
    try:
        _fill_and_submit(page, "IT numeric-id browser first")
        page.wait_for_url(re.compile(r"/issues/\d+$"), timeout=30_000)
        first = page.url.rstrip("/").split("/")[-1]
        assert first == "1", page.url

        _fill_and_submit(page, "IT numeric-id browser second")
        page.wait_for_url(re.compile(r"/issues/\d+$"), timeout=30_000)
        second = page.url.rstrip("/").split("/")[-1]
        assert second == "2", page.url
    finally:
        for tid in ("1", "2"):
            _drop_thread(_client, tid)


# -- display: the UUID-era truncations are gone --------------------------------


def test_issues_page_shows_the_full_numeric_id(page, _client, made_threads):
    """The issues list renders the FULL numeric id — no ``slice(0, 8)…``
    truncation — as a link to the thread."""
    tid = LONG_ID
    _drop_thread(_client, tid)
    made_threads.append(tid)
    try:
        _seed_numeric_thread(_client, tid, title="IT numeric-id display issue")
        page.goto(f"{DASHBOARD_URL}/issues")
        # The All issues section is lazy-loaded (hidden on every load).
        page.get_by_role("button", name="Show all issues").click()
        # Scoped to the All issues table: the consolidated page lists a draft
        # in TWO sections ("Not in queue" + "All issues"), so an unscoped
        # id link would be a strict-mode violation.
        link = page.locator(
            f'section[aria-labelledby="all-issues-heading"] a[href=\'/issues/{tid}\']'
        )
        link.wait_for(timeout=25_000)
        text = link.inner_text().strip()
        assert text == tid, f"id cell shows {text!r}, expected the full {tid!r}"
        assert "…" not in text
    finally:
        _drop_thread(_client, tid)


def test_issues_page_at_360_shows_full_id_without_page_scroll(page, _client, made_threads):
    """The mobile rule on the changed surface: at a 360 px phone viewport
    the issues page shows the full numeric id AND never scrolls sideways
    (the page element itself; inner scroll regions are the sanctioned
    pattern)."""
    tid = LONG_ID
    _drop_thread(_client, tid)
    made_threads.append(tid)
    try:
        _seed_numeric_thread(_client, tid, title="IT numeric-id mobile issue")
        page.set_viewport_size({"width": 360, "height": 740})
        try:
            page.goto(f"{DASHBOARD_URL}/issues")
            # The All issues section is lazy-loaded (hidden on every load):
            # reveal it, then wait for the heading's numeric count.
            page.get_by_role("button", name="Show all issues").click()
            page.wait_for_selector("text=/All issues \\(\\d+\\)/", timeout=25_000)
            # Scoped to the All issues table (the draft section lists the
            # same thread too — see the desktop test's comment).
            link = page.locator(
                f'section[aria-labelledby="all-issues-heading"] a[href=\'/issues/{tid}\']'
            )
            link.wait_for(timeout=25_000)
            text = link.inner_text().strip()
            assert text == tid, f"id cell shows {text!r}, expected the full {tid!r}"
            scroll_width = page.evaluate(
                "() => document.documentElement.scrollWidth"
            )
            inner_width = page.evaluate("() => window.innerWidth")
            assert scroll_width <= inner_width + 1, (
                f"horizontal page scroll at 360px: {scroll_width} > {inner_width}"
            )
        finally:
            page.set_viewport_size({"width": 1280, "height": 800})
    finally:
        _drop_thread(_client, tid)


def test_waiting_queue_shows_the_full_numeric_id(page, _client, made_threads):
    """The consolidated Issues page's Waiting in queue id column renders the
    full numeric id for a queued thread."""
    tid = "9"
    _drop_thread(_client, tid)
    _drop_queue_item(_client, tid)
    made_threads.append(tid)
    try:
        _seed_numeric_thread(_client, tid, title="IT numeric-id queue issue", status="queued")
        r = _client.put(
            f"{STACK}/store/items",
            json={"namespace": QUEUE_NS, "key": tid, "value": {"enqueued_at": "2026-01-01T00:00:00Z"}},
        )
        assert r.status_code < 300, r.text
        page.goto(f"{DASHBOARD_URL}/issues")
        page.wait_for_selector('section[aria-labelledby="waiting-heading"]', timeout=25_000)
        link = page.locator(
            f'section[aria-labelledby="waiting-heading"] a[href=\'/issues/{tid}\']'
        )
        link.wait_for(timeout=25_000)
        text = link.inner_text().strip()
        assert text == tid, f"id cell shows {text!r}, expected the full {tid!r}"
        assert "…" not in text
    finally:
        _drop_queue_item(_client, tid)
        _drop_thread(_client, tid)
