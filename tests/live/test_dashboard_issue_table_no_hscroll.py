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

Coverage (testing stage extended the original three-table module to ALL of
the changed surface):

- drafts, waiting and all-issues tables: the original three worst-case rows;
- the gate-paused thread (a human-waiting issue — NOT a slot holder): a REAL
  thread with a legacy UUID id, pinned to a plan->gate config and run until
  the gate1 pause — the run status "interrupted" + state status
  "awaiting_gate" put it under "Not in queue" (issue #48: it holds no slot
  and waits for a human), so its capped link is measured there;
- the waiting table's MISSING-THREAD case (thread deleted while queued): a
  ghost queue item whose id has no thread — its muted id span carries the
  same cap + full-id title as the links, and a legacy-length id there must
  not stretch the column either.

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

from tests.live.conftest import (  # noqa: E402
    MOCK_URL,
    STACK_URL as STACK,
    WORKSPACE,
    Stack,
    dashboard_gate,
)

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

QUEUE_NS = ["pipeline", "queue"]
DRAFTS_NS = ["pipeline", "drafts"]
PINS_NS = ["pipeline", "pins"]
CONFIGS_NS = ["pipeline", "configs"]
SERVERS_NS = ["pipeline", "servers"]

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
ACTIVE_TITLE = (
    "IT no-hscroll active: an intentionally very long issue title on a "
    "thread paused at a gate waiting for a human decision"
)
LONG_REPO = "itnohscrollrepositoryslugthatcannotbreakwithoutawholespacesanywhere"

# Explicit ids: the numeric pair is the NEW thread-id format (a few digits at
# most), the UUID is the LEGACY format the issue reports as "long". The
# dashboard's new-issue flow creates threads with explicit ids the same way
# (see tests/live/test_dashboard_thread_id_api.py).
NUMERIC_DRAFT_ID = "990001"
NUMERIC_QUEUED_ID = "990002"
LEGACY_UUID = "12345678-1234-1234-1234-123456789abc"
# The ghost queue item's id: a thread deleted WHILE QUEUED leaves the queue
# index item behind — the waiting table renders its id in a muted span
# (the missing-thread case), never as a link.
GHOST_UUID = "deadbeef-cafe-fedc-ba98-76543210fedc"
# The gate-paused thread: a REAL thread with a legacy UUID id, run to a
# gate pause (run status "interrupted" + state status "awaiting_gate" = a
# human-waiting issue — "Not in queue", never a slot holder; issue #48).
ACTIVE_UUID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

# The gate-paused thread's run: a minimal plan -> gate1 config (the
# attention-sound module's shape) — the plan stage completes against the
# mock and the gate interrupts, pausing the thread as a human-waiting issue.
CONFIG = "it-no-hscroll-table"
PLAN_STAGE = {"id": "plan", "kind": "plan"}
GATE1 = {"id": "gate1", "kind": "gate"}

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


def _drop_store_item(client: httpx.Client, namespace: list[str], key: str) -> None:
    try:
        client.request(
            "DELETE", f"{STACK}/store/items",
            json={"namespace": namespace, "key": key},
        )
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


@pytest.fixture(scope="module")
def seeded(_client: httpx.Client) -> dict:
    """The five worst-case rows covering every changed table: a numeric-id
    DRAFT, a numeric-id QUEUED thread, a LEGACY-UUID draft, a GHOST queue
    item (thread deleted while queued — the waiting table's missing-thread
    span) and a gate-PAUSED thread (a real legacy-UUID thread run to a
    gate1 pause — a human-waiting issue under "Not in queue", issue #48).
    The first three carry the long title and the unbreakable long repo
    token. Teardown removes everything it seeded, runs included."""
    ids = {
        "draft": NUMERIC_DRAFT_ID,
        "queued": NUMERIC_QUEUED_ID,
        "legacy": LEGACY_UUID,
        "ghost": GHOST_UUID,
        "active": ACTIVE_UUID,
    }
    stack = Stack(_client)
    try:
        # The active thread's run infrastructure (the attention-sound
        # module's shape): a clean mock, the server registry pointing every
        # role at it, and the plan -> gate1 config the thread runs under.
        stack.mock_reset()
        for role in ("dev", "test", "production"):
            stack.store_put(
                SERVERS_NS,
                role,
                {"url": MOCK_URL, "workspace": WORKSPACE, "password": None},
            )
        config = {"name": CONFIG, "stages": [PLAN_STAGE, GATE1]}
        stack.store_put(CONFIGS_NS, CONFIG, config)

        _seed_thread(_client, ids["draft"], DRAFT_TITLE, "draft", queued=False)
        _seed_thread(_client, ids["queued"], QUEUED_TITLE, "queued", queued=True)
        _seed_thread(_client, ids["legacy"], LEGACY_TITLE, "draft", queued=False)

        # GHOST: the queue index item a thread-deleted-while-queued leaves
        # behind — no thread exists for the id, so the waiting table shows
        # its id in the muted span (the missing-thread case), never a link.
        g = _client.put(
            f"{STACK}/store/items",
            json={
                "namespace": QUEUE_NS,
                "key": ids["ghost"],
                "value": {"enqueued_at": QUEUED_ENQUEUED_AT},
            },
        )
        assert g.status_code < 300, f"ghost queue item write failed: {g.status_code} {g.text}"

        # ACTIVE: create the legacy-UUID thread, then run it to the gate1
        # pause the way the dispatcher does — the run status "interrupted"
        # plus the state status "awaiting_gate" (set by the plan node before
        # the gate) make it a human-waiting issue, so the "Not in queue"
        # table renders its row with the capped thread link (issue #48).
        r = _client.post(
            f"{STACK}/threads",
            json={
                "threadId": ids["active"],
                "metadata": {"graph": "pipeline", "graph_id": "pipeline"},
                "ifExists": "raise",
            },
        )
        assert r.status_code < 300, f"active thread create failed: {r.status_code} {r.text}"
        stack.start(
            ids["active"],
            issue=f"{ACTIVE_TITLE} — seeded for the no-horizontal-scroll probe.",
            title=ACTIVE_TITLE,
            repo=LONG_REPO,
            config_name=CONFIG,
            config=config,
        )
        assert stack.interrupt_kind(ids["active"]) == "gate1", (
            f"the seeded active thread never paused at gate1: {stack.state(ids['active'])}"
        )

        yield ids
    finally:
        # The run infrastructure + the ghost item (best effort).
        _drop_queue_item(_client, ids["ghost"])
        _drop_store_item(_client, PINS_NS, ids["active"])
        _drop_store_item(_client, CONFIGS_NS, CONFIG)
        for role in ("dev", "test", "production"):
            _drop_store_item(_client, SERVERS_NS, role)
        # The threads: the three seeds AND the active thread (_drop_thread
        # cancels its interrupted run first).
        for tid in (ids["draft"], ids["queued"], ids["legacy"], ids["active"]):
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
        # The waiting table's GHOST row (thread deleted while queued): its
        # muted id span carries the SAME cap + full-id title as the links —
        # a legacy-length id there must not stretch the column either. The
        # full id stays in the DOM (truncate is a visual ellipsis only).
        ghost = seeded["ghost"]
        ghost_spans = page.locator(
            f'section[aria-labelledby="waiting-heading"] span[title="{ghost}"]'
        )
        ghost_spans.first.wait_for(timeout=20_000)
        ghost_widths = ghost_spans.evaluate_all("els => els.map(e => e.offsetWidth)")
        assert ghost_widths and all(w <= 120 for w in ghost_widths), (
            f"ghost thread-id span is not capped at {viewport['width']}px: {ghost_widths}px"
        )
        ghost_texts = ghost_spans.evaluate_all("els => els.map(e => e.textContent)")
        assert all(t == ghost for t in ghost_texts), (
            f"ghost span does not keep the full id in the DOM: {ghost_texts}"
        )
        # The gate-paused thread (a human-waiting issue — NOT in flight,
        # issue #48): it renders under "Not in queue" with the same capped
        # link + full-id title as every other table. Scoped to the section:
        # the thread is ALSO an attention candidate (interrupted run), and
        # the attention card is a full-width block link — not part of the
        # table cap pattern.
        active = seeded["active"]
        active_links = page.locator(
            f'section[aria-labelledby="draft-heading"] a[href="/issues/{active}"]'
        )
        active_links.first.wait_for(timeout=20_000)
        active_widths = active_links.evaluate_all("els => els.map(e => e.offsetWidth)")
        assert active_widths and all(w <= 120 for w in active_widths), (
            f"active-row thread link is not capped at {viewport['width']}px: {active_widths}px"
        )
        active_titles = active_links.evaluate_all(
            "els => els.map(e => e.getAttribute('title'))"
        )
        assert all(t == active for t in active_titles), (
            f"active-row thread link title does not carry the full id: {active_titles}"
        )
    finally:
        page.set_viewport_size({"width": 1280, "height": 800})


# --------------------------------------------------------------------------
# Mobile regression guard: the stacked-card layout still never scrolls the
# page sideways (AGENTS.md mobile rule) with the same worst-case rows.
# --------------------------------------------------------------------------


def test_mobile_360_stacked_page_no_hscroll(page, seeded):
    """At 360 px the tables stack into cards; the wrap fix must not leak into
    that layout — the page never scrolls sideways with ALL five worst-case
    rows present (draft, queued, legacy-UUID draft, ghost queue item,
    gate-paused human-waiting row; mirrors the consolidation module's mobile
    probe, now with the worst-case content)."""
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
