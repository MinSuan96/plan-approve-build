"""LIVE integration test — issue #26: the issue card's two mobile defects.

1. CHECKBOX SPACING: the bulk-delete checkbox hugged the stacked card's
   right border (the 0.75rem inset + the cell padding left ~16 px to the
   rounded corner). The fix nudges the inset to 1.25rem — this module
   measures every checkbox card's gap to its card edge at 360 px.
2. TITLE TRUNCATION: a long issue title wrapped — often mid-word — across
   ragged lines (``overflow-wrap: anywhere``). On the stacked card the
   title now ellipsizes on ONE line (``td.col-issue > .col-issue-text``);
   the desktop table keeps WRAPPING (PR #47's no-horizontal-scroll
   behavior must survive — the truncation is scoped to the container
   query).

Only real layout measurement proves a visual fix: the module seeds two
worst-case threads with a very long title (one queued — the Waiting
table's checkbox card; one draft — the drafts + All-issues tables) and
probes the rendered geometry at 360x844 and 1280x800.

Boot the stack per :mod:`tests.live.conftest` (Postgres 5433, mock OpenCode
4100, Aegra 2097), THEN the dashboard from THIS checkout, pointed at the
SAME stack::

    cd dashboard
    $env:AEGRA_URL="http://127.0.0.1:2097"; $env:DASHBOARD_PASSWORD="<pw>"
    npm run dev -- --port 3123

Run with the live gate open::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run --with playwright pytest tests/live/test_dashboard_issue_card_mobile.py -q
"""

from __future__ import annotations

import os

import httpx
import pytest

from tests.live.conftest import STACK_URL as STACK, dashboard_gate  # noqa: E402

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

QUEUE_NS = ["pipeline", "queue"]
DRAFTS_NS = ["pipeline", "drafts"]

# Unique marker: every measurement lands on the RIGHT threads even with
# leftover stack state from earlier live modules. The titles are long and
# wordy — long enough to overflow a 360 px card AND to wrap on desktop.
TITLE_MARK = "IT card-mobile"
QUEUED_TITLE = (
    f"{TITLE_MARK} queued: an intentionally very long issue title that the "
    "stacked issue card must ellipsize on one line instead of wrapping "
    "mid-word across ragged lines"
)
DRAFT_TITLE = (
    f"{TITLE_MARK} draft: an intentionally very long issue title that the "
    "stacked issue card must ellipsize on one line instead of wrapping "
    "mid-word across ragged lines"
)

# Explicit numeric ids (the new thread-id format) — distinct from every
# other live module's seeds so leftovers cannot collide.
QUEUED_ID = "990021"
DRAFT_ID = "990022"

# Newest-first ordering makes the seeds deterministic on screen: the waiting
# table sorts FIFO by enqueued_at, the draft list sorts newest-first by
# draft_since, and the All-issues list is newest-first, so the just-created
# seeds land on its FIRST page despite the server-side pagination.
QUEUED_ENQUEUED_AT = "2026-06-01T00:00:00Z"
DRAFT_SINCE = "2026-12-01T00:00:00Z"

# The checkbox gap bound: the fixed inset (1.25rem = 20px) + the cell
# padding (0.25rem = 4px) + the card border (1px) leave ~25px from the
# input's right edge to the card's right edge; the old 0.75rem inset left
# ~17px. The bound separates the two with room for tuning the rem value.
MIN_CHECKBOX_GAP_PX = 20.0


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
    item) — the no-hscroll module's shape."""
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
                "issue": f"{title} — seeded for the issue-card mobile probe.",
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
    """Thread teardown: delete and ASSERT it landed (a leaked thread would
    poison the modules that follow)."""
    r = client.delete(f"{STACK}/threads/{tid}")
    assert r.status_code < 300, f"thread delete failed: {r.status_code} {r.text}"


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
    """Two worst-case rows with the long title: a QUEUED thread (the Waiting
    table's checkbox card + All issues) and a DRAFT thread (the drafts table
    + All issues). Teardown removes everything it seeded."""
    ids = {"queued": QUEUED_ID, "draft": DRAFT_ID}
    try:
        _seed_thread(_client, ids["queued"], QUEUED_TITLE, "queued", queued=True)
        _seed_thread(_client, ids["draft"], DRAFT_TITLE, "draft", queued=False)
        yield ids
    finally:
        for tid in ids.values():
            _drop_store_item(_client, QUEUE_NS, tid)
            _drop_store_item(_client, DRAFTS_NS, tid)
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


def _wait_seeded_rows(page) -> None:
    """Both seeded rows must be on screen before any measurement (a loading
    table is not the measured state)."""
    waiting_row = (
        'section[aria-labelledby="waiting-heading"] '
        'tbody tr:has(a[href="/issues/{tid}"])'
    )
    draft_row = (
        'section[aria-labelledby="draft-heading"] '
        'tbody tr:has(a[href="/issues/{tid}"])'
    )
    page.locator(waiting_row.format(tid=QUEUED_ID)).wait_for(timeout=20_000)
    page.locator(draft_row.format(tid=DRAFT_ID)).wait_for(timeout=20_000)


def _reveal_all_issues(page) -> None:
    """Reveal the lazy All-issues section and wait until its table carries
    rows — the seeds are the newest threads on the stack, so the newest-first
    first page holds them (the server-side filter/pagination cannot hide
    them behind leftovers)."""
    page.get_by_role("button", name="Show all issues").click()
    page.wait_for_selector('section[aria-labelledby="all-issues-heading"]', timeout=30_000)
    page.wait_for_selector(
        'section[aria-labelledby="all-issues-heading"] table tbody tr',
        timeout=30_000,
    )


# --------------------------------------------------------------------------
# Mobile 360 px: the checkbox gap + the single-line title truncation.
# --------------------------------------------------------------------------


def test_mobile_360_checkbox_gap_and_title_truncation(page, seeded):
    """At 360 px the tables stack into cards: every checkbox card keeps a
    comfortable gap from its right border (issue #26 defect 1), and every
    seeded long title ellipsizes on ONE line instead of wrapping mid-word
    (defect 2). The page never scrolls sideways either (AGENTS.md mobile
    rule)."""
    page.set_viewport_size({"width": 360, "height": 844})
    try:
        _goto_issues(page)
        _wait_seeded_rows(page)
        _reveal_all_issues(page)

        # (a) Checkbox spacing: every card carrying a select checkbox (the
        # Waiting + All-issues tables carry the bulk-delete selection) keeps
        # its input away from the card's right edge.
        gaps = page.evaluate(
            """() => {
                const out = [];
                for (const tr of document.querySelectorAll('.table-wrap tbody tr')) {
                    const cell = tr.querySelector('td.col-select');
                    if (!cell) continue;
                    const input = cell.querySelector('input[type=checkbox]');
                    if (!input) continue;
                    const card = tr.getBoundingClientRect();
                    const box = input.getBoundingClientRect();
                    out.push({
                        table: tr.closest('.table-wrap').getAttribute('aria-label'),
                        gap: card.right - box.right,
                    });
                }
                return out;
            }"""
        )
        assert len(gaps) >= 3, (
            f"expected the waiting + all-issues checkbox cards (>= 3 rows), "
            f"got {gaps}"
        )
        for g in gaps:
            assert g["gap"] >= MIN_CHECKBOX_GAP_PX, (
                f"the checkbox in '{g['table']}' hugs the card border: "
                f"{g['gap']:.1f}px from the right edge "
                f"(need >= {MIN_CHECKBOX_GAP_PX}px)"
            )

        # (b) Title truncation: the seeded long titles render as ONE line
        # ending in an ellipsis inside the card — not wrapped mid-word.
        titles = page.evaluate(
            """() => {
                const out = [];
                for (const el of document.querySelectorAll('td.col-issue .col-issue-text')) {
                    const cs = getComputedStyle(el);
                    const r = el.getBoundingClientRect();
                    const lineH = parseFloat(cs.lineHeight) || parseFloat(cs.fontSize) * 1.2;
                    out.push({
                        text: (el.textContent || '').slice(0, 20),
                        whiteSpace: cs.whiteSpace,
                        textOverflow: cs.textOverflow,
                        clipped: el.scrollWidth > el.clientWidth,
                        lines: Math.ceil(r.height / lineH),
                    });
                }
                return out;
            }"""
        )
        long_titles = [t for t in titles if t["text"].startswith(TITLE_MARK)]
        assert len(long_titles) >= 4, (
            "the seeded titles must render in the waiting + drafts + "
            f"all-issues tables (>= 4 cells), got {len(long_titles)}: {titles}"
        )
        for t in long_titles:
            assert t["whiteSpace"] == "nowrap", (
                f"the card title must not wrap ('{t['text']}…'): "
                f"white-space={t['whiteSpace']}"
            )
            assert t["textOverflow"] == "ellipsis", (
                f"the card title must ellipsize ('{t['text']}…'): "
                f"text-overflow={t['textOverflow']}"
            )
            assert t["clipped"], (
                f"the long title must actually be clipped ('{t['text']}…') — "
                "the ellipsis alone proves nothing if the text fits"
            )
            assert t["lines"] == 1, (
                f"the card title must occupy ONE line ('{t['text']}…'): "
                f"{t['lines']} line(s)"
            )

        # The card layout must not introduce sideways scroll (AGENTS.md).
        scroll = page.evaluate(
            "() => ({w: document.documentElement.scrollWidth, "
            "c: document.documentElement.clientWidth})"
        )
        assert scroll["w"] <= scroll["c"] + 1, f"horizontal page scroll: {scroll}"
    finally:
        page.set_viewport_size({"width": 1280, "height": 800})


# --------------------------------------------------------------------------
# Desktop 1280 px: the truncation stays scoped to the card layout — the
# desktop table keeps WRAPPING (PR #47's no-horizontal-scroll behavior).
# --------------------------------------------------------------------------


def test_desktop_1280_titles_keep_wrapping(page, seeded):
    """At 1280 px the same long titles keep wrapping: no nowrap, no
    ellipsis, multiple line boxes. The truncation lives inside the
    ``@container (width < 640px)`` block only — nowrap on the desktop table
    would re-stretch the auto-layout columns (the #25 regression)."""
    page.set_viewport_size({"width": 1280, "height": 800})
    try:
        _goto_issues(page)
        _wait_seeded_rows(page)
        _reveal_all_issues(page)
        info = page.evaluate(
            """() => {
                const out = [];
                for (const el of document.querySelectorAll('td.col-issue .col-issue-text')) {
                    const cs = getComputedStyle(el);
                    out.push({
                        text: (el.textContent || '').slice(0, 20),
                        whiteSpace: cs.whiteSpace,
                        textOverflow: cs.textOverflow,
                        rects: el.getClientRects().length,
                    });
                }
                return out;
            }"""
        )
        long_titles = [i for i in info if i["text"].startswith(TITLE_MARK)]
        assert len(long_titles) >= 4, (
            "the seeded titles must render in the waiting + drafts + "
            f"all-issues tables (>= 4 cells), got {len(long_titles)}: {info}"
        )
        for i in long_titles:
            assert i["whiteSpace"] != "nowrap", (
                f"desktop titles must keep wrapping, not truncating "
                f"('{i['text']}…')"
            )
            assert i["textOverflow"] != "ellipsis", (
                f"desktop titles must not ellipsize ('{i['text']}…')"
            )
            assert i["rects"] >= 2, (
                f"the long title should wrap to multiple line boxes on "
                f"desktop ('{i['text']}…'): {i['rects']} rect(s)"
            )
    finally:
        page.set_viewport_size({"width": 1280, "height": 800})
