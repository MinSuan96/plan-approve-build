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
- the status filter's section interaction: ``draft`` keeps the section and
  hides the waiting list with its explanatory hint while narrowing All
  issues to drafts; a non-draft status (``done``) shows the "Not in queue
  only contains drafts" hint instead of an empty table;
- the shared title search filters the draft section and clear-filters
  restores it;
- the draft row is clickable (the whole row opens the thread page — the
  row-click contract the All issues table pins, on the NEW table);
- the shared Repo filter applies to the draft section (and drops the
  other-repo queued thread from every row list);
- the draft table stacks into cards at 360 px with its injected labels
  (Repo:/Pipeline:/Created:) — the new table at phone width.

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

import httpx
import pytest

from tests.live.conftest import STACK_URL as STACK, dashboard_gate  # noqa: E402

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

QUEUE_NS = ["pipeline", "queue"]

# Seeded rows: unique titles + repos so every assertion lands on the RIGHT
# thread even with leftover stack state from earlier live modules.
DRAFT_TITLE = "IT draftsection alpha"
DRAFT_REPO = "it-ds-alpha"
QUEUED_TITLE = "IT draftsection beta"
QUEUED_REPO = "it-ds-beta"
QUEUED_AT = "2026-01-01T00:00:01Z"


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
    queued one). Teardown removes the threads and the queue item."""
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
            ids[key] = tid
        yield ids
    finally:
        for tid in ids.values():
            try:
                _client.request(
                    "DELETE",
                    f"{STACK}/store/items",
                    json={"namespace": QUEUE_NS, "key": tid},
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
    # The first fetch landed: the All issues heading shows its numeric count.
    page.wait_for_selector("text=/All issues \\(\\d+\\)/", timeout=30_000)


def _clear_filters(page) -> None:
    """Click the single toolbar's Clear filters (scoped — lifecycle sections
    render their own "Clear filters" buttons while filtered-empty)."""
    page.locator('search[aria-label="Filter issues"]').get_by_role(
        "button", name="Clear filters"
    ).click()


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
    assert page.locator(_all_issues_row(seeded["draft"])).count() == 1
    assert page.locator(_all_issues_row(seeded["queued"])).count() == 1


def test_status_filter_draft_hides_waiting_and_keeps_drafts(page, seeded):
    """Status ``draft``: the draft section keeps its rows, the waiting list
    is replaced by its explanatory hint, and All issues narrows to the draft
    (the queued thread's row drops out of the exhaustive table)."""
    _goto_issues(page)
    page.select_option("#status-filter", "draft")
    page.wait_for_timeout(300)  # live client-side filter
    assert page.locator(_draft_row(seeded["draft"])).count() == 1
    page.wait_for_selector("text=The waiting queue is inherently", timeout=10_000)
    assert page.locator(_waiting_row(seeded["queued"])).count() == 0
    assert page.locator(_all_issues_row(seeded["draft"])).count() == 1
    assert page.locator(_all_issues_row(seeded["queued"])).count() == 0
    _clear_filters(page)
    page.wait_for_timeout(300)
    assert page.locator(_all_issues_row(seeded["queued"])).count() == 1


def test_status_filter_non_draft_shows_draft_section_hint(page, seeded):
    """A non-draft status choice (``done``) shows the "Not in queue only
    contains drafts" hint in the draft section instead of an empty table,
    with a working Clear filters. The hint is the ONLY empty state — the
    generic "No drafts match your filters." card must NOT stack under it
    (a non-draft status filter hides all drafts, so both conditions used to
    fire together: two explanations, two Clear-filters buttons)."""
    _goto_issues(page)
    page.select_option("#status-filter", "done")
    page.wait_for_timeout(300)
    page.wait_for_selector("text=Not in queue only contains drafts", timeout=10_000)
    assert page.locator(_draft_row(seeded["draft"])).count() == 0
    section = page.locator('section[aria-labelledby="draft-heading"]')
    assert section.get_by_text("No drafts match your filters.").count() == 0, (
        "the generic filter hint must not stack under the status-filter hint"
    )
    _clear_filters(page)
    page.wait_for_timeout(300)
    assert page.locator(_draft_row(seeded["draft"])).count() == 1


def test_title_search_filters_draft_section_and_clear_restores(page, seeded):
    """The shared toolbar's title search applies to the draft section (the
    unique seeded title keeps the assertions deterministic against leftover
    stack state); Clear filters restores the unfiltered view."""
    _goto_issues(page)
    page.fill("#issue-search", DRAFT_TITLE)
    page.wait_for_timeout(300)
    assert page.locator(_draft_row(seeded["draft"])).count() == 1
    # The search hides the queued thread everywhere it lists rows.
    assert page.locator(_waiting_row(seeded["queued"])).count() == 0
    assert page.locator(_all_issues_row(seeded["queued"])).count() == 0
    _clear_filters(page)
    page.wait_for_timeout(300)
    assert page.locator(_draft_row(seeded["draft"])).count() == 1
    assert page.locator(_waiting_row(seeded["queued"])).count() == 1


def test_draft_row_click_opens_thread_page(page, seeded):
    """The draft section's rows are clickable like every other table's:
    clicking a non-interactive cell (the Issue column — IssueLabel renders
    plain text) opens the thread page; the thread-id link stays the
    accessible path."""
    tid = seeded["draft"]
    _goto_issues(page)
    row = page.locator(_draft_row(tid))
    row.wait_for(timeout=20_000)
    row.locator("td.col-issue").click()
    page.wait_for_url(f"**/issues/{tid}", timeout=15_000)
    # The detail page rendered: the thread id under the title.
    page.get_by_text(tid, exact=True).first.wait_for(timeout=15_000)


def test_repo_filter_applies_to_draft_section(page, seeded):
    """The shared toolbar's Repo filter applies to the draft section too:
    selecting the draft's repo keeps its row and drops the other-repo
    queued thread from every list that renders rows."""
    _goto_issues(page)
    page.select_option("#issue-repo-filter", DRAFT_REPO)
    page.wait_for_timeout(300)
    assert page.locator(_draft_row(seeded["draft"])).count() == 1
    assert page.locator(_waiting_row(seeded["queued"])).count() == 0
    assert page.locator(_all_issues_row(seeded["draft"])).count() == 1
    assert page.locator(_all_issues_row(seeded["queued"])).count() == 0
    _clear_filters(page)
    page.wait_for_timeout(300)
    assert page.locator(_draft_row(seeded["draft"])).count() == 1
    assert page.locator(_waiting_row(seeded["queued"])).count() == 1


def test_mobile_draft_card_labels(page, seeded):
    """AGENTS.md mobile rule: the NEW draft table stacks into cards at
    360 px with its injected labels (Repo:/Pipeline:/Created:) — the
    per-section modules never measure this table at phone width."""
    tid = seeded["draft"]
    page.set_viewport_size({"width": 360, "height": 844})
    try:
        _goto_issues(page)
        row = page.locator(_draft_row(tid))
        row.wait_for(timeout=25_000)
        display = row.evaluate("el => getComputedStyle(el).display")
        assert display in ("block", "grid", "flex"), (
            f"row is not stacked into a card at 360px (display={display})"
        )
        for col, label in (
            ("col-repo", "Repo"),
            ("col-pipeline", "Pipeline"),
            ("col-created", "Created"),
        ):
            before = row.locator(f"td.{col}").evaluate(
                "el => getComputedStyle(el, '::before').content"
            )
            assert label in before, (
                f"stacked draft card lacks the {label} label (content={before!r})"
            )
        # The repo VALUE renders inside the card (not just the label).
        assert DRAFT_REPO in row.locator("td.col-repo").evaluate(
            "el => el.innerText"
        )
    finally:
        page.set_viewport_size({"width": 1280, "height": 800})
