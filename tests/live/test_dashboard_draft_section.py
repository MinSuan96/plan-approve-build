"""LIVE integration tests — the "Not in queue" section of the consolidated
Issues page.

What only a RUNNING system proves (CI's unit suite cannot see any of this):
the implement stage added a NEW lifecycle section to /issues — the current
page's draft issues render under "Not in queue" (``id="draft-heading"``)
while queued work stays under "Waiting in queue", and the exhaustive "All
issues" table keeps every row (the lifecycle sections are operational
shortcuts, not filters). These modules pin that contract over the REAL
stack and the dashboard running from the checkout under test:

- a DRAFT thread (status ``draft``) lists under "Not in queue" — with its
  repo column — and does NOT appear under "Waiting in queue";
- a QUEUED thread stays under "Waiting in queue" and is not listed as a
  draft;
- the exhaustive All issues table still lists BOTH rows (a draft that also
  lives in "Not in queue" is never dropped from the complete list);
- the toolbar's status filter is SERVER-SIDE and applies to the All issues
  section ONLY (lazy-loaded, hidden behind the reveal button): ``draft``
  narrows the exhaustive table to the draft — the lifecycle sections are
  never filtered by the toolbar anymore;
- the toolbar's title search narrows the All issues table (server-side,
  across EVERY issue) and clear-filters restores it.

Issue #48 widened the section: "Not in queue" now ALSO lists the unqueued
human-waiting rows (a gate pause / escalation with no queue item — a
registered decision puts the row under "Waiting in queue" instead). The
draft/queued separation below is unchanged by that; the queue-page module
pins the decision-row half of the contract.

Boot the stack per :mod:`tests.live.conftest` (Postgres 5433, mock OpenCode
4100, Aegra 2097), THEN the dashboard from THIS checkout, pointed at the
SAME stack::

    cd dashboard
    $env:AEGRA_URL="http://127.0.0.1:2097"; $env:DASHBOARD_PASSWORD="<pw>"
    npm run dev -- --port 3123

Run with the live gate open::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run --with playwright pytest tests/live -q

Without playwright installed, without ``PAB_DASHBOARD_PASSWORD``, or without
a reachable dashboard every test here FAILS loudly — a missing dashboard
setup is a setup ERROR, never a silent skip (shared gate: ``dashboard_gate``
in tests/live/conftest.py).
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

# Seeded rows: unique titles + repos so every assertion lands on the RIGHT
# thread even with leftover stack state from earlier live modules.
DRAFT_TITLE = "IT draftsection alpha"
DRAFT_REPO = "it-ds-alpha"
QUEUED_TITLE = "IT draftsection beta"
QUEUED_REPO = "it-ds-beta"
QUEUED_AT = "2026-01-01T00:00:01Z"
# Fixed draft_since for the seeded draft — the value is never asserted (the
# "Not in queue" list sorts by it, but a single draft makes order moot).
DRAFT_SINCE = "2026-01-01T00:00:00Z"


def _draft_row(tid: str) -> str:
    return (
        'section[aria-labelledby="draft-heading"] '
        f'tbody tr:has(a[href="/issues/{tid}"])'
    )


def _waiting_row(tid: str) -> str:
    return (
        'section[aria-labelledby="waiting-heading"] '
        f'tbody tr:has(a[href="/issues/{tid}"])'
    )


def _all_issues_row(tid: str) -> str:
    return (
        'section[aria-labelledby="all-issues-heading"] '
        f'tr:has(a[href="/issues/{tid}"])'
    )


@pytest.fixture(scope="module")
def seeded(_client: httpx.Client) -> dict:
    """One DRAFT + one QUEUED pipeline thread, seeded the way the
    dashboard's own flows write them (state values + a queue item for the
    queued one + a draft-index item for the draft). Teardown removes the
    threads, the queue item, and the draft-index item."""
    ids: dict[str, str] = {}
    try:
        for key, title, repo, status, queued in (
            ("draft", DRAFT_TITLE, DRAFT_REPO, "draft", False),
            ("queued", QUEUED_TITLE, QUEUED_REPO, "queued", True),
        ):
            r = _client.post(
                f"{STACK}/threads",
                json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
            )
            assert r.status_code < 300, f"thread create failed: {r.status_code} {r.text}"
            tid = r.json()["thread_id"]
            s = _client.post(
                f"{STACK}/threads/{tid}/state",
                json={
                    "values": {
                        "title": title,
                        "issue": f"{title} — seeded for the draft-section suite.",
                        "repo": repo,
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
                q = _client.put(
                    f"{STACK}/store/items",
                    json={
                        "namespace": QUEUE_NS,
                        "key": tid,
                        "value": {"enqueued_at": QUEUED_AT},
                    },
                )
                assert q.status_code < 300, f"queue item write failed: {q.status_code} {q.text}"
            elif status == "draft":
                # A draft is indexed in pipeline/drafts — the source of the
                # "Not in queue" list's draft half (issue #48 added the
                # unqueued human-waiting rows beside it). Every production
                # path that makes a thread a draft (the dashboard's
                # create/demote flows, the worker's poison-pill demote)
                # writes this item alongside the state; the reconcile sweep
                # only PRUNES stale items, it never creates missing ones, so
                # seeding the state alone would leave the thread out of the
                # exhaustive draft list.
                d = _client.put(
                    f"{STACK}/store/items",
                    json={
                        "namespace": DRAFTS_NS,
                        "key": tid,
                        "value": {"draft_since": DRAFT_SINCE},
                    },
                )
                assert d.status_code < 300, f"draft index write failed: {d.status_code} {d.text}"
            ids[key] = tid
        yield ids
    finally:
        for tid in ids.values():
            for ns in (QUEUE_NS, DRAFTS_NS):
                try:
                    _client.request(
                        "DELETE",
                        f"{STACK}/store/items",
                        json={"namespace": ns, "key": tid},
                    )
                except Exception:  # noqa: BLE001 - teardown is best effort
                    pass
            try:
                _client.delete(f"{STACK}/threads/{tid}")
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


def _reveal_all_issues(page) -> None:
    """Open the lazy-loaded All issues section (hidden on every load) and
    wait for its first rows."""
    page.get_by_role("button", name="Show all issues").click()
    page.wait_for_selector('section[aria-labelledby="all-issues-heading"]', timeout=30_000)
    page.wait_for_selector(
        'section[aria-labelledby="all-issues-heading"] table tbody tr',
        timeout=30_000,
    )


def _clear_filters(page) -> None:
    """Click the toolbar's Clear filters (scoped — the toolbar lives inside
    the revealed All issues section)."""
    page.locator('search[aria-label="Filter issues"]').get_by_role(
        "button", name="Clear filters"
    ).click()


def _wait_row_count(page, selector: str, expected: int, timeout_s: float = 12.0) -> None:
    """Poll a row count until it reaches ``expected`` — filter changes cost a
    SERVER round trip now (server-side filtering + the row cache), so fixed
    sleeps are flaky."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if page.locator(selector).count() == expected:
            return
        page.wait_for_timeout(200)
    assert page.locator(selector).count() == expected, (
        f"row count for {selector} never reached {expected}"
    )


def test_draft_lists_under_not_in_queue_not_waiting(page, seeded):
    """THE new section: the draft thread renders under "Not in queue" with
    its repo, and the waiting list stays exclusively for queued work."""
    _goto_issues(page)
    draft_row = page.locator(_draft_row(seeded["draft"]))
    draft_row.wait_for(timeout=20_000)
    assert draft_row.count() == 1
    # The repo column carries the seeded repo (the section's new column).
    assert DRAFT_REPO in draft_row.inner_text()
    # A draft is NOT queued work — it must not leak into the waiting list.
    assert page.locator(_waiting_row(seeded["draft"])).count() == 0


def test_queued_thread_is_not_listed_as_draft(page, seeded):
    """The mirror boundary: a queued thread stays under "Waiting in queue"
    and never appears in "Not in queue"."""
    _goto_issues(page)
    page.wait_for_selector(
        _waiting_row(seeded["queued"]), timeout=20_000
    )
    assert page.locator(_draft_row(seeded["queued"])).count() == 0


def test_all_issues_table_keeps_draft_and_queued_rows(page, seeded):
    """The recommendation the issue rests on: the lifecycle sections are
    shortcuts — the exhaustive All issues table still lists BOTH the draft
    and the queued thread (nothing is dropped from the complete list)."""
    _goto_issues(page)
    _reveal_all_issues(page)
    assert page.locator(_all_issues_row(seeded["draft"])).count() == 1
    assert page.locator(_all_issues_row(seeded["queued"])).count() == 1


def test_status_filter_draft_narrows_all_issues_only(page, seeded):
    """Status ``draft`` (SERVER-SIDE, All issues section only): the
    exhaustive table narrows to the draft thread — and the lifecycle
    sections are NOT filtered by the toolbar anymore (both rows stay
    visible there). Clear filters restores the exhaustive table."""
    _goto_issues(page)
    _reveal_all_issues(page)
    page.select_option("#status-filter", "draft")
    _wait_row_count(page, _all_issues_row(seeded["draft"]), 1)
    _wait_row_count(page, _all_issues_row(seeded["queued"]), 0)
    # The lifecycle sections render unfiltered.
    assert page.locator(_draft_row(seeded["draft"])).count() == 1
    assert page.locator(_waiting_row(seeded["queued"])).count() == 1
    _clear_filters(page)
    _wait_row_count(page, _all_issues_row(seeded["queued"]), 1)
    assert page.locator("#status-filter").input_value() == "all"


def test_title_search_narrows_all_issues_only(page, seeded):
    """The toolbar's title search is SERVER-SIDE now and applies to the
    All issues section only (the unique seeded title keeps the assertions
    deterministic against leftover stack state); the lifecycle sections
    render unfiltered. Clear filters restores the exhaustive table."""
    _goto_issues(page)
    _reveal_all_issues(page)
    page.fill("#issue-search", DRAFT_TITLE)
    _wait_row_count(page, _all_issues_row(seeded["draft"]), 1)
    _wait_row_count(page, _all_issues_row(seeded["queued"]), 0)
    # The lifecycle sections render unfiltered.
    assert page.locator(_draft_row(seeded["draft"])).count() == 1
    assert page.locator(_waiting_row(seeded["queued"])).count() == 1
    _clear_filters(page)
    _wait_row_count(page, _all_issues_row(seeded["queued"]), 1)
    assert page.locator("#issue-search").input_value() == ""
