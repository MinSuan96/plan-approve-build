"""LIVE integration tests — coverage for the Markdown component's
post-sanitization table wrap (the fix for "plan-node output tables overflow
the node card on mobile", see :mod:`tests.live.test_dashboard_plan_table_mobile`).

The mobile suite proves the LAYOUT contract; this module proves the two
contracts of the CHANGED CODE PATH that fix rides on — the
``marked -> DOMPurify -> template wrap`` pipeline in
``dashboard/components/markdown.tsx``:

- **Sanitization survives the wrap step.** The wrap parses the sanitized HTML
  through an inert ``<template>`` and re-serializes it. If that pipeline ever
  stops sanitizing (step reordered, sanitize skipped, a future edit trusting
  the template), active content in plan output would reach the live DOM. The
  seeded plan carries a ``<script>``, an ``<img onerror>``, and a
  ``javascript:`` link inside/around tables — none may appear in the DOM, and
  the ``window.__PAB_PWNED__`` tripwire must stay unset.
- **EVERY table gets wrapped, not just the first.** The seeded plan has THREE
  tables (plus a paragraph and a fenced code block); all three must end up as
  ``div.markdown-table > table`` — the wrap loop must not stop early.
- **The CSS wiring is live.** Each wrapper must actually compute
  ``overflow-x: auto`` — the div alone scrolls nothing if
  ``globals.css``'s ``.markdown .markdown-table`` rule is ever dropped; this
  pins component + stylesheet together.
- **Non-table content survives the round-trip.** The paragraph and fenced
  code markers must still render (the template parse/serialize must not drop
  or mangle content that has no table).
- **The new-issue PREVIEW route renders wrapped tables too.** The 8th render
  site of the shared component (``app/issues/new``) gets the same wrap at
  360 px — no page-level horizontal scroll there either.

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

TITLE = "IT markdown table wrap"

# Tripwire global: ANY active content reaching the live DOM sets it.
PWNED = "window.__PAB_PWNED__"

# Three tables on purpose (wrap-all-tables, not just-first), each carrying a
# different active-content attempt or plain marker, plus a paragraph and a
# fenced code block so the round-trip has non-table content to preserve.
_PLAN = (
    "## Wrap coverage plan\n"
    "\n"
    "SANITIZE-PARA-MARKER stays a paragraph after the wrap round-trip.\n"
    "\n"
    "| One | Two |\n"
    "| --- | --- |\n"
    f"| <script>{PWNED} = 1</script> | TABLEONE-MARKER |\n"
    "\n"
    "| One | Two |\n"
    "| --- | --- |\n"
    f'| <img src=x onerror="{PWNED} = 1"> | TABLETWO-MARKER |\n'
    "\n"
    "| One | Two |\n"
    "| --- | --- |\n"
    "| [marker](javascript:javascript_ignored_marker) | TABLETHREE-MARKER |\n"
    "\n"
    "```text\n"
    "WRAPCODE-MARKER\n"
    "```\n"
)


@pytest.fixture(scope="module")
def seeded(_client: httpx.Client) -> dict:
    """One thread pinned to a single plan node whose state carries the
    active-content-laden plan. Seeded the way the dashboard's own flows write
    it — direct state write + pinned config snapshot (test_draft_start.py /
    the mobile-table suite). ``status: "done"`` is terminal so the page never
    starts its run poller. Teardown removes everything it created."""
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
                    "issue": f"{TITLE} — seeded to audit the sanitize+wrap pipeline.",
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
                    "name": "it-markdown-wrap",
                    "config": {
                        "name": "it-markdown-wrap",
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


def test_sanitize_wrap_pipeline_active_content_never_reaches_dom(page, seeded):
    """THE security contract of the changed pipeline: after the post-DOMPurify
    template wrap, no ``<script>``, no ``onerror`` attribute, no ``javascript:``
    href is in the plan panel's DOM, and the tripwire global stayed unset.
    ALSO: every one of the three seeded tables is wrapped
    (``div.markdown-table > table``) and the non-table content survived the
    template round-trip."""
    _open_thread(page, seeded)
    page.click("#panel-plan > summary")
    page.wait_for_selector("#panel-plan[open]", timeout=5_000)
    # Wait for the effect's upgrade from the SSR <pre> fallback.
    page.wait_for_selector("#panel-plan .markdown-table > table", timeout=15_000)

    audit = page.evaluate(
        """() => {
            const panel = document.querySelector('#panel-plan');
            const wraps = [...panel.querySelectorAll('.markdown-table')];
            return {
                tables: panel.querySelectorAll('table').length,
                wrappedTables: panel.querySelectorAll('.markdown-table > table').length,
                scripts: panel.querySelectorAll('script').length,
                onerror: panel.querySelectorAll('[onerror]').length,
                jsHrefs: [...panel.querySelectorAll('a[href]')]
                    .filter(a => a.getAttribute('href')
                        .trim().toLowerCase().startsWith('javascript:')).length,
                pwned: window.__PAB_PWNED__ !== undefined,
                wrapOverflowX: wraps.length
                    ? getComputedStyle(wraps[0]).overflowX : null,
                text: panel.textContent,
            };
        }"""
    )

    # All three seeded tables are wrapped — the loop must not stop early.
    assert audit["tables"] == 3, f"expected 3 tables in the panel: {audit}"
    assert audit["wrappedTables"] == 3, (
        f"only {audit['wrappedTables']}/3 tables wrapped in div.markdown-table: {audit}"
    )
    # The CSS wiring is live: the wrapper actually scrolls, not just exists.
    assert audit["wrapOverflowX"] == "auto", (
        f".markdown-table computes overflow-x={audit['wrapOverflowX']!r} — "
        "the globals.css rule is not applying: "
        f"{audit}"
    )
    # Sanitization survived the wrap step.
    assert audit["scripts"] == 0, f"script elements in the DOM: {audit}"
    assert audit["onerror"] == 0, f"onerror attributes in the DOM: {audit}"
    assert audit["jsHrefs"] == 0, f"javascript: hrefs in the DOM: {audit}"
    assert audit["pwned"] is False, "active content EXECUTED — tripwire set"
    # Non-table content survived the template parse/serialize round-trip.
    assert "SANITIZE-PARA-MARKER" in audit["text"]
    assert "WRAPCODE-MARKER" in audit["text"]
    for marker in ("TABLEONE-MARKER", "TABLETWO-MARKER", "TABLETHREE-MARKER"):
        assert marker in audit["text"], f"table cell content lost: {marker}"


# A wide table for the new-issue preview probe (long unbreakable tokens, so
# the table overflows the preview box and must scroll inside its wrapper).
_PREVIEW_TABLE = (
    "| Component | Path | Change | Notes |\n"
    "| --- | --- | --- | --- |\n"
    "| previewroutewide_table_a | dashboardcomponentsdirpath | "
    "wraptableinscrolldivwrapper | mobileviewportnoextragap |\n"
)


def test_new_issue_preview_route_wraps_table_no_page_hscroll(page):
    """ROUTE-LEVEL coverage: the new-issue page's Markdown PREVIEW (the 8th
    render site of the shared component) also wraps its tables — at 360 px the
    page keeps no horizontal scroll and the wide table scrolls inside
    ``div.markdown-table`` within the preview box."""
    page.set_viewport_size({"width": 360, "height": 844})
    try:
        page.goto(f"{DASHBOARD_URL}/issues/new")
        page.fill("#issue", f"Preview route probe.\n\n{_PREVIEW_TABLE}\n")
        page.get_by_role("button", name="Preview").click()
        # The Markdown effect upgrades the SSR <pre> fallback to wrapped HTML.
        page.wait_for_selector(
            '[aria-label="Markdown preview"] .markdown-table > table', timeout=15_000
        )
        # No page-level horizontal scroll (AGENTS.md mobile rule).
        scroll = page.evaluate(
            "() => ({w: document.documentElement.scrollWidth, "
            "c: document.documentElement.clientWidth})"
        )
        assert scroll["w"] <= scroll["c"] + 1, f"horizontal page scroll: {scroll}"
        # The wide table scrolls INSIDE the wrapper within the preview box.
        wrap = page.evaluate(
            """() => {
                const w = document.querySelector(
                    '[aria-label="Markdown preview"] .markdown-table');
                return {sw: w.scrollWidth, cw: w.clientWidth};
            }"""
        )
        assert wrap["sw"] > wrap["cw"], (
            "expected the wide preview table to overflow its wrapper at 360px: "
            f"{wrap}"
        )
    finally:
        page.set_viewport_size({"width": 1280, "height": 800})