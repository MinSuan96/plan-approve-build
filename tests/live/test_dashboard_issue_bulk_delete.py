"""LIVE integration test — the issues page's bulk-delete flow, driven through
the very checkbox issue #26 repositioned.

The checkbox's own geometry is pinned by ``test_dashboard_issue_card_mobile``
(gap from the card border at 360 px); what NO module proved until now is the
flow the checkbox exists for (the issue text: "a checkbox for issue card on
the issue page to bulk delete"): select rows in the stacked mobile cards ->
the selection bar -> the confirm dialog -> the threads really die (UI + API +
store index). The /issues page carries the destructive bulk path (the queue
page has its own remove-from-queue twin); a regression here loses issues
silently, so the whole flow is probed at 360 px — the stacked-card layout
whose CSS the issue changed (checkbox inset + selector specificity + the
``inline-size: auto`` reset that keeps the cell from collapsing under the
input). Playwright's ``check()`` actionability IS the hit-test proof: the
input must be visible, stable and receive the click at its own coordinates
inside the floated card cell.

Boot the stack per :mod:`tests.live.conftest` (Postgres 5433, mock OpenCode
4100, Aegra 2097), THEN the dashboard from THIS checkout, pointed at the
SAME stack::

    cd dashboard
    $env:AEGRA_URL="http://127.0.0.1:2097"; $env:DASHBOARD_PASSWORD="<pw>"
    npm run dev -- --port 3123

Run with the live gate open::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run --with playwright pytest tests/live/test_dashboard_issue_bulk_delete.py -q
"""

from __future__ import annotations

import os

import httpx
import pytest

from tests.live.conftest import STACK_URL as STACK, dashboard_gate  # noqa: E402

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

DRAFTS_NS = ["pipeline", "drafts"]

# Unique marker: every assertion lands on the RIGHT threads even with
# leftover stack state from earlier live modules.
TITLE_MARK = "IT bulk-del"
TITLE_A = f"{TITLE_MARK} alpha: a draft issue for the bulk-delete flow probe"
TITLE_B = f"{TITLE_MARK} beta: the second draft issue selected alongside alpha"

# Explicit numeric ids — unused by every other live module (990001/2 the
# no-hscroll module, 990021/2 the card-mobile module), so leftovers cannot
# collide.
ID_A = "990031"
ID_B = "990032"

# Newest-first draft ordering keeps the seeds deterministic on screen.
DRAFT_SINCE = "2026-12-01T00:00:00Z"


def _seed_draft(client: httpx.Client, tid: str, title: str) -> None:
    """One pipeline thread with an EXPLICIT id, seeded the way the
    dashboard's own flows make it (state values + the draft index item) —
    the card-mobile module's shape."""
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
                "issue": f"{title} — seeded for the bulk-delete flow probe.",
                "repo": "demo",
                "plan": "",
                "gate": None,
                "feedback": None,
                "round": 0,
                "status": "draft",
            }
        },
    )
    assert s.status_code < 300, f"state write failed: {s.status_code} {s.text}"
    # Index the draft in pipeline/drafts — the source of the "Not in queue"
    # list AND of the All-issues rows the checkboxes live on.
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


def _draft_keys(client: httpx.Client) -> set[str]:
    r = client.post(
        f"{STACK}/store/items/search",
        json={"namespace_prefix": DRAFTS_NS, "limit": 200},
    )
    assert r.status_code < 300, f"store search failed: {r.status_code} {r.text}"
    return {item["key"] for item in r.json().get("items", [])}


@pytest.fixture(scope="module")
def page():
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
    """Reveal the lazy All-issues section and wait until its table carries
    rows — the seeds are the newest threads on the stack, so the newest-first
    first page holds them."""
    page.get_by_role("button", name="Show all issues").click()
    page.wait_for_selector('section[aria-labelledby="all-issues-heading"]', timeout=30_000)
    page.wait_for_selector(
        'section[aria-labelledby="all-issues-heading"] table tbody tr',
        timeout=30_000,
    )


def _all_issues_row(tid: str) -> str:
    return (
        'section[aria-labelledby="all-issues-heading"] '
        f'tbody tr:has(a[href="/issues/{tid}"])'
    )


def test_mobile_bulk_delete_cancel_then_confirm_deletes_both(page, _client):
    """At 360 px the tables stack into cards and the select checkbox floats
    in the card's top-right corner (the CSS issue #26 changed). Drive the
    whole bulk-delete flow through those checkboxes: select two draft issues,
    CANCEL the confirm (nothing may die), then confirm for real — both
    threads vanish from the UI, 404 on the API, and their draft index items
    are pruned."""
    try:
        _seed_draft(_client, ID_A, TITLE_A)
        _seed_draft(_client, ID_B, TITLE_B)
        page.set_viewport_size({"width": 360, "height": 844})
        try:
            _goto_issues(page)
            _reveal_all_issues(page)
            for tid in (ID_A, ID_B):
                page.locator(_all_issues_row(tid)).wait_for(timeout=20_000)

            # Select both through the MOVED checkboxes. check() is the
            # actionability probe: visible + stable + receives the click at
            # its own coordinates — a collapsed/overflowing cell (the
            # inline-size trap the fix resets) fails here.
            page.get_by_role("checkbox", name=f"Select issue: {TITLE_A}").check()
            page.get_by_role("checkbox", name=f"Select issue: {TITLE_B}").check()

            # The selection bar counts them and offers the destructive action.
            delete_btn = page.get_by_role("button", name="Delete 2")
            delete_btn.wait_for(state="visible", timeout=10_000)

            # --- CANCEL path first: a cancelled confirm must kill nothing. ---
            delete_btn.click()
            dialog = page.locator("dialog[open]")
            dialog.wait_for(state="visible", timeout=10_000)
            text = dialog.inner_text()
            assert "Delete 2 issues?" in text, f"dialog title wrong: {text!r}"
            # The dialog lists exactly the selection (not leftover rows).
            assert TITLE_A in text and TITLE_B in text, (
                f"the confirm dialog does not list the selection: {text!r}"
            )
            dialog.locator('button[value=cancel]').click()
            page.wait_for_selector("dialog[open]", state="hidden", timeout=5_000)
            # Selection survives a cancel; both threads are untouched.
            assert delete_btn.is_visible(), "the selection bar vanished after cancel"
            assert page.get_by_role(
                "checkbox", name=f"Select issue: {TITLE_A}"
            ).is_checked(), "cancel dropped the selection"
            for tid in (ID_A, ID_B):
                r = _client.get(f"{STACK}/threads/{tid}")
                assert r.status_code < 300, (
                    f"thread {tid} died on a CANCELLED bulk delete: {r.status_code}"
                )

            # --- CONFIRM path: the destructive half of the flow. ---
            delete_btn.click()
            dialog = page.locator("dialog[open]")
            dialog.wait_for(state="visible", timeout=10_000)
            dialog.locator('button[value=confirm]').click()
            page.wait_for_selector("text=Deleted 2 issue(s)", timeout=20_000)

            # The rows leave the UI (the page refreshes after the deletes).
            for tid in (ID_A, ID_B):
                page.locator(_all_issues_row(tid)).wait_for(
                    state="hidden", timeout=20_000
                )
            # API truth: both threads are gone.
            for tid in (ID_A, ID_B):
                r = _client.get(f"{STACK}/threads/{tid}")
                assert r.status_code == 404, (
                    f"thread {tid} survived the bulk delete: GET -> {r.status_code}"
                )
            # Store truth: the delete flow pruned the draft index items.
            keys = _draft_keys(_client)
            assert ID_A not in keys and ID_B not in keys, (
                f"draft index items leaked: {sorted(keys)}"
            )
        finally:
            page.set_viewport_size({"width": 1280, "height": 800})
    finally:
        # Teardown best effort: the confirm path already deleted everything;
        # the cancel path (or a mid-test failure) leaves the seeds behind.
        for tid in (ID_A, ID_B):
            _drop_store_item(_client, DRAFTS_NS, tid)
            try:
                _drop_thread(_client, tid)
            except Exception:  # noqa: BLE001 - teardown is best effort
                pass
