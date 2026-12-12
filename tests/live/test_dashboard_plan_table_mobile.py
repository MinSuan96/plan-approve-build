"""LIVE integration tests — issue: "plan-node output tables overflow the
node card and leave extra space at the right of the screen on mobile".

What only a RUNNING system proves (CI's unit suite cannot see any of this):
on a real issue page whose plan contains a deliberately wide GFM table —

- at ~360 px (AGENTS.md mobile rule) the page NEVER scrolls sideways: the
  over-wide table scrolls inside its own ``div.markdown-table`` wrapper
  instead of widening the document (the reported "extra space" at the
  right of the screen);
- the node card itself (``#panel-plan``) stays within the viewport — the
  table no longer paints past the card's right border;
- the wrapper is engaged for EVERY rendered table (``div.markdown-table >
  table``), i.e. the Markdown component's post-sanitization wrap runs on
  the real plan content;
- at 1280 px a table that fits renders WITHOUT a wrapper scrollbar —
  desktop tables look exactly as before the fix.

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

TITLE = "IT plan table mobile layout"

# A deliberately WIDE GFM table: 4 columns, each cell carrying a long
# unbreakable alphanumeric token (<=27 chars, no break opportunities).
# ``overflow-wrap: break-word`` on .markdown does NOT shrink a table's
# intrinsic width, so the table renders ~740-900 px wide: far beyond a 360 px
# phone's card (~290 px of content) but comfortably inside the desktop
# container (~990 px of content at 1280 x 800). That split is what makes the
# mobile/desktop assertions below meaningful.
_LONG_TOKENS = [
    "planpanelmarkdowncomponent",
    "dashboardcomponentsdirpath",
    "wraptableinscrolldivwrapper",
    "mobileviewportnoextragap",
]
_PLAN = (
    "## Migration plan\n"
    "\n"
    "| Component | Path | Change | Notes |\n"
    "| --- | --- | --- | --- |\n"
    f"| {_LONG_TOKENS[0]} | {_LONG_TOKENS[1]} | {_LONG_TOKENS[2]} | "
    f"{_LONG_TOKENS[3]} |\n"
    f"| {_LONG_TOKENS[1]} | {_LONG_TOKENS[2]} | {_LONG_TOKENS[3]} | "
    f"{_LONG_TOKENS[0]} |\n"
    "\n"
    "The table above must scroll inside the card on phones.\n"
)


def _wrap_metrics(page) -> dict:
    """scrollWidth/clientWidth of the plan panel's first table wrapper."""
    return page.evaluate(
        """() => {
            const w = document.querySelector('#panel-plan .markdown-table');
            if (!w) return null;
            return {sw: w.scrollWidth, cw: w.clientWidth};
        }"""
    )


@pytest.fixture(scope="module")
def seeded(_client: httpx.Client) -> dict:
    """One thread pinned to a single plan node whose state carries the wide
    table. Seeded the way the dashboard's own flows write it — direct state
    write + pinned config snapshot (test_draft_start.py / the node-output
    label suite). ``status: "done"`` is terminal so the page never starts its
    run poller and the panels render the seeded content deterministically.
    Teardown removes everything it created."""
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
                    "title": TITLE,
                    "issue": f"{TITLE} — seeded with a wide plan table.",
                    "repo": "demo",
                    "plan": _PLAN,
                    "gate": None,
                    "feedback": None,
                    "round": 1,
                    "status": "done",
                    "timeline": [],
                }
            },
        )
        assert s.status_code < 300, f"state write failed: {s.status_code} {s.text}"

        # The pinned config drives the node panels (the page resolves
        # pin-embedded config snapshots directly).
        pin = _client.put(
            f"{STACK}/store/items",
            json={
                "namespace": ["pipeline", "pins"],
                "key": tid,
                "value": {
                    "name": "it-plan-table",
                    "config": {
                        "name": "it-plan-table",
                        "stages": [{"id": "plan", "kind": "plan"}],
                    },
                },
            },
        )
        assert pin.status_code < 300, f"pin put failed: {pin.status_code} {pin.text}"
        yield {"thread_id": tid}
    finally:
        try:
            _client.delete(
                f"{STACK}/store/items",
                json={"namespace": ["pipeline", "pins"], "key": tid},
            )
        except Exception:  # noqa: BLE001 - teardown is best effort
            pass
        try:
            _client.delete(f"{STACK}/threads/{tid}")
        except Exception:  # noqa: BLE001
            pass


@pytest.fixture(scope="module")
def page(seeded):
    """One logged-in browser page for the module. Skips (not fails) when the
    dashboard is not reachable or the password does not fit it."""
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


def _open_thread(page, seeded) -> None:
    page.goto(f"{DASHBOARD_URL}/issues/{seeded['thread_id']}")
    # The plan node panel exists once the pinned config resolves.
    page.wait_for_selector("#panel-plan summary", timeout=30_000)


def _open_panel(page, stage: str) -> None:
    page.click(f"#panel-{stage} > summary")
    page.wait_for_selector(f"#panel-{stage}[open]", timeout=5_000)


def _wait_wrapped_table(page) -> None:
    """The Markdown effect upgrades the SSR <pre> fallback to sanitized HTML
    with every table wrapped — wait for that upgrade, not the fallback."""
    page.wait_for_selector("#panel-plan .markdown-table > table", timeout=15_000)


def test_desktop_table_fits_without_wrapper_scroll(page, seeded):
    """Desktop sanity (1280 x 800): the seeded table fits the card, so the
    wrapper adds no scrollbar — tables look exactly as before the fix."""
    _open_thread(page, seeded)
    _open_panel(page, "plan")
    _wait_wrapped_table(page)
    wrap = _wrap_metrics(page)
    assert wrap is not None, "no .markdown-table wrapper found in the plan panel"
    assert wrap["sw"] <= wrap["cw"] + 1, (
        f"table unexpectedly overflows its wrapper at 1280px: {wrap}"
    )


def test_mobile_wide_table_scrolls_inside_card_no_page_hscroll(page, seeded):
    """THE issue at 360 x 844 (AGENTS.md mobile rule): the wide plan table
    scrolls INSIDE its wrapper — no extra space at the right of the screen
    (no page-level horizontal scroll) and the card's border stays intact
    (the table never paints past it)."""
    page.set_viewport_size({"width": 360, "height": 844})
    try:
        _open_thread(page, seeded)
        _open_panel(page, "plan")
        _wait_wrapped_table(page)

        # 1. No page-level horizontal scroll — the reported "extra space".
        scroll = page.evaluate(
            "() => ({w: document.documentElement.scrollWidth, "
            "c: document.documentElement.clientWidth})"
        )
        assert scroll["w"] <= scroll["c"] + 1, f"horizontal page scroll: {scroll}"

        # 2. The card stays within the viewport — the table no longer extends
        #    beyond the node card's right border.
        box = page.locator("#panel-plan").bounding_box()
        assert box is not None, "plan panel has no bounding box"
        assert box["x"] + box["width"] <= 360 + 1, f"card overflows viewport: {box}"

        # 3. The wide table is CLIPPED at the wrapper and scrolls inside it
        #    (the seeded table is far wider than the ~290px mobile card).
        wrap = _wrap_metrics(page)
        assert wrap is not None, "no .markdown-table wrapper found in the plan panel"
        assert wrap["sw"] > wrap["cw"], (
            "expected the seeded wide table to overflow its wrapper on mobile "
            f"(got {wrap}) — the test table may have become too narrow"
        )
    finally:
        page.set_viewport_size({"width": 1280, "height": 800})
