"""LIVE integration test — the /issues tables never scroll horizontally.

The report this module pins: on desktop the issue-card tables overflowed
their ``.table-wrap`` container and scrolled sideways. Three content sources
stretched the auto-layout tables past the container:

- the Thread column: a legacy 36-char UUID thread id (new threads get short
  numeric ids) — one legacy row stretched the whole column;
- the Issue column: ``truncate``'s ``white-space: nowrap`` made ``max-w-xs``
  inert on desktop (max-width on a table cell is ignored in auto layout), so
  long titles stretched the cell to their full width;
- long unbreakable repo/config tokens (slugs) — few break points.

The fix: ``overflow-wrap: anywhere`` on the table cells (globals.css) so no
column keeps a large minimum width, plus a capped, ellipsizing thread-id
element (``inline-block max-w-24 truncate`` + ``title`` carrying the full id)
in all four tables. Only real layout measurement proves a visual/structural
fix: this module seeds the worst-case rows (very long title, one unbroken
long repo token, legacy UUID id) and probes EVERY ``.table-wrap`` plus the
page itself at 1280 and 768 viewports — the 640-1024 band is the tightest
desktop case (the All-issues table carries 8 columns) — and guards the 360 px
stacked-card layout against regression.

Coverage note: the ACTIVE table (concurrency-slot holders) shares the
identical markup pattern (same row-header thread link, same col-issue cell)
with the three tables measured here; seeding a genuinely running thread is
heavy, so drafts + waiting + all-issues coverage is sufficient.

Boot the stack per :mod:`tests.live.conftest` (Postgres 5433, mock OpenCode
4100, Aegra 2097), THEN the dashboard from THIS checkout, pointed at the
SAME stack::

    cd dashboard
    $env:AEGRA_URL="http://127.0.0.1:2097"; $env:DASHBOARD_PASSWORD="<pw>"
    npm run dev -- --port 3123

Run with the live gate open::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run --with playwright pytest tests/live/test_dashboard_issue_table_no_hscroll.py -q
"""

from __future__ import annotations

import os
import time

import httpx
import pytest

from tests.live.conftest import STACK_URL as STACK, dashboard_gate  # noqa: E402

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

QUEUE_NS = ["pipeline", "queue"]
DRAFTS_NS = ["pipeline", "drafts"]

# Unique titles + repo: every assertion lands on the RIGHT thread even with
# leftover stack state from earlier live modules. The repo is ONE unbroken
# token (no hyphens, no spaces) — the worst case for a table column's minimum
# width: without ``overflow-wrap: anywhere`` it forces the cell, and the whole
# table, to its full width. The titles are long and wordy: with the old
# ``truncate`` (nowrap) on the Issue cell they could not wrap, which is
# exactly what stretched the table.
DRAFT_TITLE = (
    "IT no-hscroll delta: an intentionally very long issue title that the "
    "Issue column must wrap instead of stretching the table"
)
QUEUED_TITLE = (
    "IT no-hscroll epsilon: an intentionally very long issue title that the "
    "Issue column must wrap instead of stretching the table"
)
LEGACY_TITLE = (
    "IT no-hscroll legacy: an intentionally very long issue title on a "
    "thread whose id is still a 36-char legacy UUID"
)
LONG_REPO = "itnohscrollrepositoryslugthatcannotbreakwithoutawholespacesanywhere"

# Explicit ids: the numeric pair is the NEW thread-id format (a few digits at
# most), the UUID is the LEGACY format the issue reports as "long". The
# dashboard's new-issue flow creates threads with explicit ids the same way
# (see tests/live/test_dashboard_thread_id_api.py).
NUMERIC_DRAFT_ID = "990001"
NUMERIC_QUEUED_ID = "990002"
LEGACY_UUID = "12345678-1234-1234-1234-123456789abc"

# Newest-first ordering makes the seeds deterministic on screen: the waiting
# table sorts FIFO by enqueued_at (the date only matters against leftovers —
# position is never asserted), the draft list sorts newest-first by
# draft_since, and the All-issues list is newest-first, so the just-created
# seeds land on its FIRST page despite the server-side pagination.
QUEUED_ENQUEUED_AT = "2026-06-01T00:00:00Z"
DRAFT_SINCE = "2026-12-01T00:00:00Z"


def _seed_thread(
    client: httpx.Client,
    tid: str,
    title: str,
    status: str,
    *,
    queued: bool,
) -> None:
    """One pipeline thread with an EXPLICIT id, seeded the way the
    dashboard's own flows make it (state values + the queue/draft index
    item)."""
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
                "issue": f"{title} — seeded for the no-horizontal-scroll probe.",
                "repo": LONG_REPO,
                "plan": "",
                "gate": None,
                "feedback": None,
                "round": 0,
                "status": status,
            }
        },
    )
    assert s.status_code < 300, f"state write failed: {s.status_code} {s.text}"
    if queued:
        q = client.put(
            f"{STACK}/store/items",
            json={
                "namespace": QUEUE_NS,
                "key": tid,
                "value": {"enqueued_at": QUEUED_ENQUEUED_AT},
            },
        )
        assert q.status_code < 300, f"queue item write failed: {q.status_code} {q.text}"
    elif status == "draft":
        # Index the draft in pipeline/drafts — the source of the exhaustive
        # "Not in queue" list (seeding the state alone leaves the thread out).
        d = client.put(
            f"{STACK}/store/items",
            json={
                "namespace": DRAFTS_NS,
                "key": tid,
                "value": {"draft_since": DRAFT_SINCE},
            },
        )
        assert d.status_code < 300, f"draft index write failed: {d.status_code} {d.text}"


def _drop_thread(client: httpx.Client, tid: str) -> None:
    """Thread teardown: cancel live runs first (a run can block the delete),
    then delete and ASSERT it landed (a leaked thread would poison the
    modules that follow)."""
    rr = client.get(f"{STACK}/threads/{tid}/runs")
    if rr.status_code < 300:
        for run in rr.json():
            client.post(f"{STACK}/threads/{tid}/runs/{run['run_id']}/cancel")
        time.sleep(1)
    r = client.delete(f"{STACK}/threads/{tid}")
    assert r.status_code < 300, f"thread delete failed: {r.status_code} {r.text}"


def _drop_queue_item(client: httpx.Client, tid: str) -> None:
    try:
        client.request(
            "DELETE", f"{STACK}/store/items",
            json={"namespace": QUEUE_NS, "key": tid},
        )
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


def _drop_draft_item(client: httpx.Client, tid: str) -> None:
    try:
        client.request(
            "DELETE", f"{STACK}/store/items",
            json={"namespace": DRAFTS_NS, "key": tid},
        )
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


@pytest.fixture(scope="module")
def seeded(_client: httpx.Client) -> dict:
    """The three worst-case rows: a numeric-id DRAFT, a numeric-id QUEUED
    thread and a LEGACY-UUID draft — all carrying the long title and the
    unbreakable long repo token. Teardown removes the threads and index
    items."""
    ids = {
        "draft": NUMERIC_DRAFT_ID,
        "queued": NUMERIC_QUEUED_ID,
        "legacy": LEGACY_UUID,
    }
    try:
        _seed_thread(_client, ids["draft"], DRAFT_TITLE, "draft", queued=False)
        _seed_thread(_client, ids["queued"], QUEUED_TITLE, "queued", queued=True)
        _seed_thread(_client, ids["legacy"], LEGACY_TITLE, "draft", queued=False)
        yield ids
    finally:
        for tid in ids.values():
            _drop_queue_item(_client, tid)
            _drop_draft_item(_client, tid)
            try:
                _drop_thread(_client, tid)
            except Exception:  # noqa: BLE001 - teardown is best effort
                pass


@pytest.fixture(scope="module")
def page(seeded):
    """One logged-in browser page for the module. The shared gate FAILS
    (never skips) when the dashboard setup is missing — see the conftest
    docstring, boot step 4."""
    pw = dashboard_gate(DASHBOARD_URL, DASHBOARD_PASSWORD)

    driver = pw.sync_playwright().start()
    browser = driver.chromium.launch(headless=True)
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()
    page.set_default_timeout(15_000)
    # Log in through the real login form (the proxy gates every other route).
    page.goto(f"{DASHBOARD_URL}/login")
    page.fill("#password", DASHBOARD_PASSWORD)
    page.click('button[type=submit]')
    try:
        page.wait_for_url("**/issues", timeout=20_000)
    except Exception as exc:  # noqa: BLE001
        browser.close()
        driver.stop()
        pytest.fail(f"dashboard login failed at {DASHBOARD_URL}: {exc}")
    yield page
    ctx.close()
    browser.close()
    driver.stop()


def _goto_issues(page) -> None:
    page.goto(f"{DASHBOARD_URL}/issues")
    page.wait_for_selector('section[aria-labelledby="draft-heading"]', timeout=30_000)


def _wait_seeded_rows(page, seeded) -> None:
    """Every populated section must carry its seeded worst-case row before
    any scroll measurement (a loading table is not the measured state)."""
    draft_row = (
        'section[aria-labelledby="draft-heading"] '
        'tbody tr:has(a[href="/issues/{tid}"])'
    )
    waiting_row = (
        'section[aria-labelledby="waiting-heading"] '
        'tbody tr:has(a[href="/issues/{tid}"])'
    )
    for tid in (seeded["draft"], seeded["legacy"]):
        page.locator(draft_row.format(tid=tid)).wait_for(timeout=20_000)
    page.locator(waiting_row.format(tid=seeded["queued"])).wait_for(timeout=20_000)


def _reveal_all_issues(page) -> None:
    """Reveal the lazy All-issues section and wait until its table carries
    rows — the seeds are the newest threads on the stack, so the newest-first
    first page holds all three (the server-side filter/pagination cannot hide
    them behind leftovers)."""
    page.get_by_role("button", name="Show all issues").click()
    page.wait_for_selector('section[aria-labelledby="all-issues-heading"]', timeout=30_000)
    page.wait_for_selector(
        'section[aria-labelledby="all-issues-heading"] table tbody tr',
        timeout=30_000,
    )


def _scroll_probe(page) -> dict:
    """The page-level and per-table horizontal overflow measurements:
    ``scrollWidth <= clientWidth`` (+1 for rounding) means no horizontal
    scrollbar anywhere."""
    return page.evaluate(
        """() => {
            const doc = document.documentElement;
            const tables = [...document.querySelectorAll('.table-wrap')].map((el) => ({
                label: el.getAttribute('aria-label'),
                w: el.scrollWidth,
                c: el.clientWidth,
            }));
            return { page: { w: doc.scrollWidth, c: doc.clientWidth }, tables };
        }"""
    )


# --------------------------------------------------------------------------
# Desktop: no table and no page scrolls sideways at the two probe widths.
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "viewport",
    [
        {"width": 1280, "height": 800},
        # The 640-1024 band is the tightest desktop case: the All-issues
        # table carries 8 columns in barely more room than the 640 px
        # stacked-card breakpoint.
        {"width": 768, "height": 800},
    ],
    ids=["1280x800", "768x800"],
)
def test_desktop_tables_never_scroll_horizontally(page, seeded, viewport):
    """Every ``.table-wrap`` on /issues fits its container at desktop widths
    with the worst-case rows seeded — the auto-layout tables can no longer be
    stretched past the container by long thread ids, long titles or
    unbreakable slugs. The page itself never scrolls sideways either."""
    page.set_viewport_size(viewport)
    try:
        _goto_issues(page)
        _wait_seeded_rows(page, seeded)
        _reveal_all_issues(page)
        probe = _scroll_probe(page)
        assert probe["tables"], "no .table-wrap rendered — nothing was measured"
        overflowing = [t for t in probe["tables"] if t["w"] > t["c"] + 1]
        assert not overflowing, (
            f"table scrolls horizontally at {viewport['width']}px: {overflowing}"
        )
        assert probe["page"]["w"] <= probe["page"]["c"] + 1, (
            f"horizontal page scroll at {viewport['width']}px: {probe['page']}"
        )
        # The Thread column cap: the legacy 36-char UUID link ellipsizes
        # inside the capped width instead of stretching the column, and the
        # full id stays available on hover via the title attribute (the same
        # short-display/full-id pattern the bulk-delete list uses).
        legacy = seeded["legacy"]
        legacy_links = page.locator(f'a[href="/issues/{legacy}"]')
        assert legacy_links.count() >= 1, f"legacy UUID row not rendered: {legacy}"
        widths = legacy_links.evaluate_all("els => els.map(e => e.offsetWidth)")
        assert all(w <= 120 for w in widths), (
            f"legacy UUID thread link is not capped at {viewport['width']}px: {widths}px"
        )
        titles = legacy_links.evaluate_all(
            "els => els.map(e => e.getAttribute('title'))"
        )
        assert all(t == legacy for t in titles), (
            f"thread link title does not carry the full id: {titles}"
        )
    finally:
        page.set_viewport_size({"width": 1280, "height": 800})


# --------------------------------------------------------------------------
# Mobile regression guard: the stacked-card layout still never scrolls the
# page sideways (AGENTS.md mobile rule) with the same worst-case rows.
# --------------------------------------------------------------------------


def test_mobile_360_stacked_page_no_hscroll(page, seeded):
    """At 360 px the tables stack into cards; the wrap fix must not leak into
    that layout — the page never scrolls sideways with the long-title,
    long-slug and legacy-UUID rows present (mirrors the consolidation
    module's mobile probe, now with the worst-case content)."""
    page.set_viewport_size({"width": 360, "height": 844})
    try:
        _goto_issues(page)
        _wait_seeded_rows(page, seeded)
        _reveal_all_issues(page)
        scroll = page.evaluate(
            "() => ({w: document.documentElement.scrollWidth, "
            "c: document.documentElement.clientWidth})"
        )
        assert scroll["w"] <= scroll["c"] + 1, f"horizontal page scroll: {scroll}"
    finally:
        page.set_viewport_size({"width": 1280, "height": 800})
