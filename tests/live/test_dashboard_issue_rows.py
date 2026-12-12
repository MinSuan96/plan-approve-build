"""LIVE integration tests — issue: "the whole issue card opens the thread page".

What only a RUNNING system proves (CI's unit suite cannot see any of this):
clicking the non-interactive parts of an "All threads" row — and of the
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
4100, Aegra 2027), THEN the dashboard from the checkout under test, pointed
at the SAME stack::

    cd dashboard
    $env:AEGRA_URL="http://127.0.0.1:2027"; $env:DASHBOARD_PASSWORD="<pw>"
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
SKIPS — the unit suite stays server-free and browser-free by design (same
gate as the rest of tests/live).
"""

from __future__ import annotations

import os

import httpx
import pytest

_pw_module = pytest.importorskip(
    "playwright.sync_api",
    reason="playwright package required (uv run --with playwright pytest ...)",
)

from tests.live.conftest import STACK_URL as STACK  # noqa: E402

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

# Seeded rows: deterministic titles so a click lands on the RIGHT thread.
ALPHA_TITLE = "IT rowclick alpha"
GAMMA_TITLE = "IT rowclick gamma"


def _row(tid: str) -> str:
    return f'tr:has(a[href="/issues/{tid}"])'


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
def page(seeded):
    """One logged-in browser page for the module. Skips (not fails) when the
    dashboard is not reachable or the password does not fit it."""
    # Dashboard reachable?
    try:
        probe = httpx.get(f"{DASHBOARD_URL}/login", timeout=5)
        reachable = probe.status_code == 200
    except Exception:  # noqa: BLE001
        reachable = False
    if not reachable:
        pytest.skip(f"dashboard not reachable at {DASHBOARD_URL} — see module docstring")
    if not DASHBOARD_PASSWORD:
        pytest.skip("PAB_DASHBOARD_PASSWORD not set — see module docstring")

    driver = _pw_module.sync_playwright().start()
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
    page.wait_for_selector("table tbody tr", timeout=30_000)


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


def test_attention_card_opens_thread_and_dismiss_does_not(page, seeded):
    """REGRESSION on the section that shares the page: the needs-attention
    cards were already full-card links — clicking one still navigates, and
    its dismiss button still does NOT (the new row handler must not touch it;
    the dismiss button is not inside a table row anyway)."""
    tid = seeded["gamma"]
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
