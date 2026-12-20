"""LIVE integration tests — issue: "the whole issue card opens the thread page".

What only a RUNNING system proves (CI's unit suite cannot see any of this):
clicking the non-interactive parts of an "All issues" row — and of the
stacked card it becomes on narrow viewports — navigates to ``/issues/<id>``,
while the row's interactive controls keep their own behavior:

- the thread-id ``<Link>`` still navigates, and EXACTLY once (the row handler
  must skip ``a`` targets — no double pushState);
- the select checkbox toggles selection without navigating;
- the delete button opens the confirm dialog without navigating;
- modified clicks (Ctrl/Cmd/Shift/Alt) and drag-to-select text never hijack;
- keyboard users still reach every thread via the thread-id link (Tab/Enter);
- the "Needs your attention" cards stay full-card links whose dismiss button
  does not navigate (regression: they share the page with the new row handler);
- the mobile stacked-card layout (AGENTS.md: ~360 px) keeps whole-card
  clicking and no horizontal page scroll.

Boot the stack per :mod:`tests.live.conftest` (Postgres 5433, mock OpenCode
4100, Aegra 2097), THEN the dashboard from the checkout under test, pointed
at the SAME stack::

    cd dashboard
    $env:AEGRA_URL="http://127.0.0.1:2097"; $env:DASHBOARD_PASSWORD="<pw>"
    npm run dev -- --port 3123

One-time browser install (the test needs the ``playwright`` package, which is
deliberately NOT a project dependency)::

    uv run --with playwright playwright install chromium

Run with the live gate open::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run --with playwright pytest tests/live -q

Use ``localhost`` (not 127.0.0.1) for the dashboard URL against ``next dev``:
Next 16 blocks cross-origin dev resources, so 127.0.0.1 breaks the page's
client runtime. Without playwright installed, without
``PAB_DASHBOARD_PASSWORD``, or without a reachable dashboard every test here
FAILS loudly — a missing dashboard setup is a setup ERROR, never a
silent skip (shared gate: ``dashboard_gate`` in tests/live/conftest.py).
"""

from __future__ import annotations

import os

import httpx
import pytest

from tests.live.conftest import STACK_URL as STACK, dashboard_gate  # noqa: E402

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

# Seeded rows: deterministic titles so a click lands on the RIGHT thread.
ALPHA_TITLE = "IT rowclick alpha"
GAMMA_TITLE = "IT rowclick gamma"

# The timing-cell seed (issue #35): a completed run of exactly 42 minutes.
TIMING_TITLE = "IT timing cell"
STARTED_AT = "2026-01-01T00:00:00+00:00"
COMPLETED_AT = "2026-01-01T00:42:00+00:00"

# The running-row seed (issue #35): a thread whose state says RUNNING with a
# recent started_at — the timing cell's live "running <elapsed>" line.
RUNNING_TITLE = "IT timing running cell"


@pytest.fixture(scope="module")
def running_thread(_client: httpx.Client) -> dict:
    """A thread whose state says ``running`` with a started_at ~10 minutes
    old (issue #35): the timing cell's live elapsed line — the CURRENT
    round's in-flight timing while it is NOT complete. The instant is
    computed at fixture time (the elapsed string is clock-dependent; the
    assertions pin its SHAPE, not its value). Teardown removes it."""
    from datetime import datetime, timedelta, timezone

    started = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(
        timespec="seconds"
    )
    r = _client.post(
        f"{STACK}/threads",
        json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
    )
    assert r.status_code < 300, f"thread create failed: {r.status_code} {r.text}"
    tid = r.json()["thread_id"]
    try:
        s = _client.post(
            f"{STACK}/threads/{tid}/state",
            json={
                "values": {
                    "title": RUNNING_TITLE,
                    "issue": f"{RUNNING_TITLE} — seeded for the live-elapsed probe.",
                    "repo": "demo",
                    "plan": "",
                    "gate": None,
                    "feedback": None,
                    "round": 1,
                    "status": "running",
                    "started_at": started,
                }
            },
        )
        assert s.status_code < 300, f"state write failed: {s.status_code} {s.text}"
        yield {"thread_id": tid}
    finally:
        try:
            _client.delete(f"{STACK}/threads/{tid}")
        except Exception:  # noqa: BLE001 - teardown is best effort
            pass


def _row(tid: str) -> str:
    return (
        'section[aria-labelledby="all-issues-heading"] '
        f'tr:has(a[href="/issues/{tid}"])'
    )


@pytest.fixture(scope="module")
def seeded(_client: httpx.Client) -> dict:
    """Two pipeline threads with known titles, seeded the way the dashboard's
    own new-issue flow does it (graph_id metadata at creation + a direct state
    write — see test_draft_start.py). Teardown removes them."""
    ids: dict[str, str] = {}
    try:
        for key, title, status in (
            ("alpha", ALPHA_TITLE, "idle"),
            ("gamma", GAMMA_TITLE, "awaiting_gate"),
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
                        "issue": f"{title} — seeded for the dashboard row-click suite.",
                        "repo": "demo",
                        "plan": "",
                        "gate": None,
                        "feedback": None,
                        "round": 1,
                        "status": status,
                    }
                },
            )
            assert s.status_code < 300, f"state write failed: {s.status_code} {s.text}"
            ids[key] = tid
        yield ids
    finally:
        for tid in ids.values():
            try:
                _client.delete(f"{STACK}/threads/{tid}")
            except Exception:  # noqa: BLE001 - teardown is best effort
                pass


@pytest.fixture(scope="module")
def timing_thread(_client: httpx.Client) -> dict:
    """A COMPLETED pipeline thread with run-timing metadata seeded (issue
    #35): the timing cell's "started" + "took" render from the mirror's
    fields (the gap fallback reads the live state — the IT stack runs no
    resident worker). Teardown removes it."""
    r = _client.post(
        f"{STACK}/threads",
        json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
    )
    assert r.status_code < 300, f"thread create failed: {r.status_code} {r.text}"
    tid = r.json()["thread_id"]
    try:
        s = _client.post(
            f"{STACK}/threads/{tid}/state",
            json={
                "values": {
                    "title": TIMING_TITLE,
                    "issue": f"{TIMING_TITLE} — seeded for the timing-cell suite.",
                    "repo": "demo",
                    "plan": "",
                    "gate": None,
                    "feedback": None,
                    "round": 1,
                    "status": "done",
                    "started_at": STARTED_AT,
                    "completed_at": COMPLETED_AT,
                }
            },
        )
        assert s.status_code < 300, f"state write failed: {s.status_code} {s.text}"
        yield {"thread_id": tid}
    finally:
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


@pytest.fixture
def gated_thread(stack):
    """A thread ACTUALLY paused at a gate (run status ``interrupted``) — the
    attention card's subject.

    Attention detection is SEARCH-DRIVEN off the thread's RUN status
    (interrupted/error), NOT its pipeline state: the state-only ``seeded``
    threads report run status ``idle`` and are never attention candidates, so
    this regression runs the real pipeline (the mock OpenCode server serves
    the plan stage) until it interrupts at gate1. Teardown cancels the run and
    removes the thread + pin (a leaked interrupted thread would pollute the
    modules that follow)."""
    config_name = "it-rowclick-gated"
    config = stack.put_config(
        config_name,
        [{"id": "plan", "kind": "plan"}, {"id": "gate1", "kind": "gate"}],
    )
    r = stack.client.post(
        f"{STACK}/threads",
        json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
    )
    assert r.status_code < 300, f"thread create failed: {r.status_code} {r.text}"
    tid = r.json()["thread_id"]
    stack.start(
        tid,
        "attention card regression probe",
        title="IT rowclick gated",
        repo="demo",
        config_name=config_name,
        config=config,
    )
    yield tid
    rr = stack.client.get(f"{STACK}/threads/{tid}/runs")
    if rr.status_code < 300:
        for run in rr.json():
            stack.client.post(f"{STACK}/threads/{tid}/runs/{run['run_id']}/cancel")
    stack.client.delete(f"{STACK}/threads/{tid}")
    stack.client.request(
        "DELETE",
        f"{STACK}/store/items",
        json={"namespace": ["pipeline", "pins"], "key": tid},
    )


def _goto_issues(page) -> None:
    page.goto(f"{DASHBOARD_URL}/issues")
    # The All issues section is lazy-loaded (hidden on every load behind a
    # reveal button): reveal it, then wait for its first rows.
    page.get_by_role("button", name="Show all issues").click()
    page.wait_for_selector('section[aria-labelledby="all-issues-heading"]', timeout=30_000)
    page.wait_for_selector(
        'section[aria-labelledby="all-issues-heading"] table tbody tr',
        timeout=30_000,
    )


def test_plain_row_click_opens_thread(page, seeded):
    """THE issue: clicking a non-interactive part of the row (the issue-label
    cell) opens the thread page — the behavior the thread-id link always had."""
    tid = seeded["alpha"]
    _goto_issues(page)
    page.click(f'{_row(tid)} td.col-issue')
    page.wait_for_url(f"**/issues/{tid}")
    # The thread page itself renders the seeded title (end-to-end, not just URL).
    page.wait_for_selector(f"text={ALPHA_TITLE}", timeout=20_000)


def test_status_cell_click_opens_thread(page, seeded):
    """Another non-interactive cell (status badge) navigates too."""
    tid = seeded["gamma"]
    _goto_issues(page)
    page.click(f'{_row(tid)} td.col-status')
    page.wait_for_url(f"**/issues/{tid}")


def test_thread_link_click_navigates_exactly_once(page, seeded):
    """REGRESSION ANCHOR for the double-navigation risk: the thread-id <Link>
    navigates by itself and the row handler must SKIP `a` targets — exactly
    ONE history pushState per click."""
    tid = seeded["alpha"]
    _goto_issues(page)
    page.evaluate(
        """() => {
            window.__pushCount = 0;
            const orig = history.pushState.bind(history);
            history.pushState = function (...a) { window.__pushCount++; return orig(...a); };
        }"""
    )
    page.click(f'{_row(tid)} th a')
    page.wait_for_url(f"**/issues/{tid}")
    page.wait_for_timeout(500)
    n = page.evaluate("() => window.__pushCount")
    assert n == 1, f"thread-id click caused {n} pushState calls (expected exactly 1)"


def test_checkbox_toggles_without_navigating(page, seeded):
    """The select checkbox keeps its own behavior — no navigation, selection lands."""
    tid = seeded["alpha"]
    _goto_issues(page)
    box = f'{_row(tid)} td.col-select input'
    page.click(box)
    page.wait_for_timeout(300)
    assert page.is_checked(box), "checkbox did not check"
    assert page.url.rstrip("/").endswith("/issues"), f"navigated: {page.url}"
    page.click(box)  # leave the selection clean for later tests


def test_delete_button_opens_dialog_without_navigating(page, seeded):
    """The delete button opens the native confirm dialog; cancel closes it;
    neither navigates."""
    tid = seeded["alpha"]
    _goto_issues(page)
    page.click(f'{_row(tid)} td.col-actions button')
    page.wait_for_selector("dialog[open]", timeout=5_000)
    assert page.url.rstrip("/").endswith("/issues"), f"navigated: {page.url}"
    page.click("dialog[open] button[value=cancel]")
    page.wait_for_timeout(300)
    assert page.query_selector("dialog[open]") is None, "dialog did not close on cancel"


def test_modified_click_does_not_navigate(page, seeded):
    """Ctrl/Cmd/Shift/Alt clicks are not hijacked (open-in-new-tab stays the
    browser's job)."""
    tid = seeded["alpha"]
    _goto_issues(page)
    page.click(f'{_row(tid)} td.col-issue', modifiers=["Control"])
    page.wait_for_timeout(600)
    assert page.url.rstrip("/").endswith("/issues"), f"navigated: {page.url}"


def test_drag_selection_does_not_navigate(page, seeded):
    """Drag-to-select text inside a row must not navigate on mouseup."""
    tid = seeded["alpha"]
    _goto_issues(page)
    label = page.locator(f'{_row(tid)} td.col-issue')
    status = page.locator(f'{_row(tid)} td.col-status')
    lb = label.bounding_box()
    sb = status.bounding_box()
    assert lb and sb, "cells not laid out"
    page.mouse.move(lb["x"] + 5, lb["y"] + lb["height"] / 2)
    page.mouse.down()
    page.mouse.move(sb["x"] + sb["width"] / 2, sb["y"] + sb["height"] / 2, steps=8)
    page.mouse.up()
    page.wait_for_timeout(600)
    assert page.url.rstrip("/").endswith("/issues"), f"navigated: {page.url}"
    sel = page.evaluate("() => window.getSelection()?.toString() ?? ''")
    assert sel.strip(), "drag produced no selection — the guard was not exercised"


def test_keyboard_enter_on_thread_link_opens_thread(page, seeded):
    """The accessible path is unchanged: focus the thread-id link, Enter opens
    the thread (keyboard users never needed the row handler)."""
    tid = seeded["gamma"]
    _goto_issues(page)
    link = f'{_row(tid)} th a'
    page.focus(link)
    page.press(link, "Enter")
    page.wait_for_url(f"**/issues/{tid}")


def test_attention_card_opens_thread_and_dismiss_does_not(page, gated_thread):
    """REGRESSION on the section that shares the page: the needs-attention
    cards were already full-card links — clicking one still navigates, and
    its dismiss button still does NOT (the new row handler must not touch it;
    the dismiss button is not inside a table row anyway)."""
    tid = gated_thread
    _goto_issues(page)
    # Dismissals are per-browser localStorage — start from a clean slate.
    page.evaluate("() => localStorage.removeItem('pab_attention_dismissed')")
    _goto_issues(page)
    card = page.locator(
        f'section[aria-labelledby="attention-heading"] a[href="/issues/{tid}"]'
    )
    card.wait_for(state="visible", timeout=10_000)
    card.click(position={"x": 5, "y": 5})
    page.wait_for_url(f"**/issues/{tid}")

    _goto_issues(page)
    page.evaluate("() => localStorage.removeItem('pab_attention_dismissed')")
    _goto_issues(page)
    dismiss = page.locator(
        f'section[aria-labelledby="attention-heading"] '
        f'button[aria-label^="Dismiss"]'
    )
    dismiss.first.click()
    page.wait_for_timeout(600)
    assert page.url.rstrip("/").endswith("/issues"), f"dismiss navigated: {page.url}"
    remaining = page.locator(
        f'section[aria-labelledby="attention-heading"] a[href="/issues/{tid}"]'
    ).count()
    assert remaining == 0, "dismissed item still in the attention section"


def test_mobile_stacked_card_clicks_and_no_hscroll(page, seeded):
    """AGENTS.md mobile rule at 360 px: rows stack into cards, the WHOLE card
    click navigates, the floating checkbox still works, and the page never
    scrolls sideways."""
    tid = seeded["alpha"]
    page.set_viewport_size({"width": 360, "height": 844})
    try:
        _goto_issues(page)
        display = page.eval_on_selector(_row(tid), "el => getComputedStyle(el).display")
        assert display in ("block", "grid", "flex"), (
            f"row is not stacked into a card at 360px (display={display})"
        )
        scroll = page.evaluate(
            "() => ({w: document.documentElement.scrollWidth, "
            "c: document.documentElement.clientWidth})"
        )
        assert scroll["w"] <= scroll["c"] + 1, f"horizontal page scroll: {scroll}"

        page.click(f'{_row(tid)} td.col-issue')
        page.wait_for_url(f"**/issues/{tid}")

        _goto_issues(page)
        box = f'{_row(tid)} td.col-select input'
        page.click(box)
        page.wait_for_timeout(300)
        assert page.is_checked(box), "mobile card checkbox did not check"
        assert page.url.rstrip("/").endswith("/issues"), f"navigated: {page.url}"
    finally:
        page.set_viewport_size({"width": 1280, "height": 800})


# --------------------------------------------------------------------------
# The timing cell (issue #35): started + took replace "Created" / "Updated"
# --------------------------------------------------------------------------


def test_timing_cell_replaces_the_created_column(page, timing_thread, seeded):
    """Issue #35's explicit ask for the All issues table: the timing cell
    shows time started and time taken (the seeded completed run renders
    "started …" + "took 42m") instead of the old "Created" relative time —
    and a row that never started falls back to the thread's created_at,
    labeled "created"."""
    _goto_issues(page)
    # The column header is renamed (same column count — mobile-safe).
    headers = [
        t.strip()
        for t in page.locator(
            'section[aria-labelledby="all-issues-heading"] thead th'
        ).all_inner_texts()
    ]
    assert "Timing" in headers, headers
    assert "Created" not in headers, headers

    row = _row(timing_thread["thread_id"])
    cell = page.locator(f"{row} td.col-timing")
    cell.wait_for(state="visible", timeout=20_000)
    text = cell.inner_text()
    assert "started" in text, text
    assert "took 42m" in text, text

    # A never-started row (the seeded threads carry no started_at) falls
    # back to the thread's created_at, labeled "created".
    fallback = page.locator(f'{_row(seeded["alpha"])} td.col-timing')
    ftext = fallback.inner_text()
    assert "created" in ftext, ftext


def test_timing_cell_shows_live_elapsed_for_a_running_thread(page, running_thread):
    """The CURRENT round's in-flight timing (issue #35: "current round needs
    to have time started, time taken when complete"): a thread whose state
    says ``running`` renders the live "running <elapsed>" line under
    "started" — NOT "took" (the completion line belongs to completed runs).
    The elapsed string is clock-dependent (and renders only after
    hydration), so the assertion pins its SHAPE — "running" + a duration —
    via wait_for_function, not its value."""
    _goto_issues(page)
    cell_sel = f'{_row(running_thread["thread_id"])} td.col-timing'
    cell = page.locator(cell_sel)
    cell.wait_for(state="visible", timeout=20_000)
    # The live line appears once the cell hydrates (pre-hydration it is the
    # "running…" placeholder — no elapsed yet).
    page.wait_for_function(
        """(sel) => {
            const el = document.querySelector(sel);
            return !!el && /running\\s+\\d/.test(el.textContent || "");
        }""",
        arg=cell_sel,
        timeout=20_000,
    )
    text = cell.inner_text()
    assert "started" in text, text
    assert "took" not in text, f"a running row must not show a completion line: {text}"


def test_holding_a_slot_timing_cell(page, gated_thread):
    """The queue section's timing cell: the slot-holding table shows the run's
    started time (committed by the REAL run's first node) instead of the old
    "Updated" relative time — the issue's "replace this with time started"
    ask, on the section that holds live issues."""
    _goto_issues(page)
    section = page.locator('section[aria-labelledby="active-heading"]')
    headers = [t.strip() for t in section.locator("thead th").all_inner_texts()]
    assert "Timing" in headers, headers
    assert "Updated" not in headers, headers

    row = section.locator(f'tr:has(a[href="/issues/{gated_thread}"])')
    cell = row.locator("td.col-timing")
    cell.wait_for(state="visible", timeout=20_000)
    text = cell.inner_text()
    assert "started" in text, text
