"""LIVE integration tests — issue: "pipeline type on each issue card + filter".

What only a RUNNING system proves (the unit suite cannot see any of this):
the issues page shows each thread's resolved pipeline config name and lets
the user filter by it —

- the Pipeline column shows the pinned config name for a pinned thread, and
  "—" (or the store's default config name) for an unpinned one;
- the "Needs your attention" card carries the config name beside the status
  badge (attention cards are thread cards too);
- the Pipeline filter (SERVER-SIDE now — the match set spans EVERY issue,
  and the section is lazy-loaded behind the reveal button) narrows the table
  to the pinned thread and "Clear filters" restores the full list;
- the mobile stacked card (~360 px, AGENTS.md) shows the injected "Pipeline:"
  label and the page never scrolls horizontally.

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
import time

import httpx
import pytest

from tests.live.conftest import STACK_URL as STACK, dashboard_gate  # noqa: E402

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

# Seeded rows: deterministic titles so lookups land on the RIGHT thread.
PINNED_TITLE = "IT pipefilter pinned"
UNPINNED_TITLE = "IT pipefilter unpinned"
# The pin's config name — distinctive enough that no other row can match it.
PIPE_CONFIG = "it-pipeline-filter-cfg"

PINS_NS = ["pipeline", "pins"]
META_NS = ["pipeline", "meta"]


def _row(tid: str) -> str:
    return (
        'section[aria-labelledby="all-issues-heading"] '
        f'tr:has(a[href="/issues/{tid}"])'
    )


@pytest.fixture(scope="module")
def seeded(_client: httpx.Client) -> dict:
    """Two pipeline threads — one with a store pin at ["pipeline","pins"],
    one without — seeded the way the dashboard's own new-issue flow does it
    (graph_id metadata at creation + a direct state write — see
    test_dashboard_issue_rows.py). The pinned thread carries the pipeline
    STATE ``awaiting_gate`` the status/config-column tests read; attention
    detection is RUN-status-driven, so the attention-card test uses
    ``gated_pinned`` (a thread genuinely paused at a gate) instead. Teardown
    removes the threads and the pin."""
    ids: dict[str, str] = {}
    try:
        for key, title, status, repo in (
            ("pinned", PINNED_TITLE, "awaiting_gate", "it-pipefilter-pinned"),
            ("unpinned", UNPINNED_TITLE, "idle", "it-pipefilter-unpinned"),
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
                        "issue": f"{title} — seeded for the pipeline-filter suite.",
                        "repo": repo,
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
        # The pin: {"name": ...} is the minimal shape configNameOf resolves.
        p = _client.put(
            f"{STACK}/store/items",
            json={
                "namespace": PINS_NS,
                "key": ids["pinned"],
                "value": {"name": PIPE_CONFIG},
            },
        )
        assert p.status_code < 300, f"pin write failed: {p.status_code} {p.text}"
        # What the UNPINNED thread should show: the store's default config
        # name when one exists, otherwise "—". Read it here so the assertion
        # is exact without touching shared state.
        m = _client.post(
            f"{STACK}/store/items/search",
            json={"namespace_prefix": META_NS, "limit": 100},
        )
        default_name = None
        if m.status_code < 300:
            for item in m.json().get("items", []):
                if item.get("key") == "default":
                    default_name = (item.get("value") or {}).get("name")
        ids["default_name"] = default_name
        yield ids
    finally:
        try:
            _client.request(
                "DELETE", f"{STACK}/store/items", json={"namespace": PINS_NS, "key": ids.get("pinned", "")}
            )
        except Exception:  # noqa: BLE001 - teardown is best effort
            pass
        for key in ("pinned", "unpinned"):
            tid = ids.get(key, "")
            if not tid:
                continue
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
def gated_pinned(stack):
    """A thread ACTUALLY paused at a gate (run status ``interrupted``) with the
    pipeline-filter config pinned — the attention card's subject.

    Why a real run: attention detection is SEARCH-DRIVEN off the thread's RUN
    status (interrupted/error), NOT its pipeline state — a thread seeded with
    state ``awaiting_gate`` but never run reports run status ``idle`` and is
    never a candidate, so its card never renders. This fixture runs the real
    pipeline (the mock OpenCode server serves the plan stage) until it
    interrupts at gate1, which is what makes the thread a candidate. Teardown
    cancels the run and removes the thread + pin (a leaked interrupted thread
    would pollute the modules that follow)."""
    config = stack.put_config(
        PIPE_CONFIG,
        [{"id": "plan", "kind": "plan"}, {"id": "gate1", "kind": "gate"}],
    )
    # graph_id like the module's other threads (stack.create_thread only sets
    # graph); the issues list keys off the pipeline metadata.
    r = stack.client.post(
        f"{STACK}/threads",
        json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
    )
    assert r.status_code < 300, f"thread create failed: {r.status_code} {r.text}"
    tid = r.json()["thread_id"]
    stack.start(
        tid,
        "attention config-chip probe",
        title="IT pipefilter gated",
        repo="it-pipefilter-gated",
        config_name=PIPE_CONFIG,
        config=config,
    )
    yield tid
    # Cancel the interrupted run first (it can block the delete), then the
    # thread + its pin. The config item + servers registry are idempotent
    # store fixtures the stack/other modules re-seed; they are left in place.
    rr = stack.client.get(f"{STACK}/threads/{tid}/runs")
    if rr.status_code < 300:
        for run in rr.json():
            stack.client.post(f"{STACK}/threads/{tid}/runs/{run['run_id']}/cancel")
    stack.client.delete(f"{STACK}/threads/{tid}")
    stack.client.request(
        "DELETE", f"{STACK}/store/items", json={"namespace": PINS_NS, "key": tid}
    )


def _goto_issues(page) -> None:
    page.goto(f"{DASHBOARD_URL}/issues")
    # The All issues section is lazy-loaded (hidden on every load): reveal
    # it, then wait for its first rows.
    page.get_by_role("button", name="Show all issues").click()
    page.wait_for_selector('section[aria-labelledby="all-issues-heading"]', timeout=30_000)
    page.wait_for_selector(
        'section[aria-labelledby="all-issues-heading"] table tbody tr',
        timeout=30_000,
    )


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


def _config_cell(page, tid: str) -> str:
    return page.eval_on_selector(f"{_row(tid)} td.col-pipeline", "el => el.innerText").strip()


def test_pipeline_column_shows_pinned_config(page, seeded):
    """THE issue: each thread card shows its pipeline config. The pinned row's
    Pipeline cell carries the pin's name; the unpinned row shows the default
    config name — or "—" when the store has no default pointer."""
    expected_unpinned = seeded.get("default_name") or "—"
    _goto_issues(page)
    assert _config_cell(page, seeded["pinned"]) == PIPE_CONFIG
    unpinned = _config_cell(page, seeded["unpinned"])
    assert unpinned == expected_unpinned, (
        f"unpinned row shows {unpinned!r}, expected {expected_unpinned!r}"
    )


def test_attention_card_shows_config_chip(page, gated_pinned):
    """The "needs attention" cards are thread cards too: a thread genuinely
    paused at a gate carries its config name beside the status badge."""
    tid = gated_pinned
    # Dismissals are per-browser localStorage — start from a clean slate.
    page.evaluate("() => localStorage.removeItem('pab_attention_dismissed')")
    _goto_issues(page)
    card = page.locator(
        f'section[aria-labelledby="attention-heading"] a[href="/issues/{tid}"]'
    )
    card.wait_for(state="visible", timeout=10_000)
    assert PIPE_CONFIG in card.inner_text(), (
        f"attention card for {tid} lacks the config chip: {card.inner_text()!r}"
    )


def test_pipeline_filter_narrows_and_clear_restores(page, seeded):
    """The Pipeline filter narrows the table to the pinned thread — SERVER-
    SIDE now (the match set spans EVERY issue, not just the loaded page) —
    and "Clear filters" restores the full list."""
    tid = seeded["pinned"]
    other = seeded["unpinned"]
    _goto_issues(page)
    page.select_option("#issue-config-filter", PIPE_CONFIG)
    _wait_row_count(page, _row(tid), 1)
    _wait_row_count(page, _row(other), 0)
    assert PIPE_CONFIG in page.locator("#issue-config-filter").input_value()

    page.locator(
        'search[aria-label="Filter issues"] button', has_text="Clear filters"
    ).click()
    _wait_row_count(page, _row(tid), 1)
    _wait_row_count(page, _row(other), 1)
    assert page.locator("#issue-config-filter").input_value() == "all"


def test_repo_filter_narrows_all_issues(page, seeded):
    """The Repo filter uses the API-derived repo options and applies to the
    exhaustive All issues table — SERVER-SIDE now (across EVERY issue)."""
    _goto_issues(page)
    page.select_option("#issue-repo-filter", "it-pipefilter-pinned")
    _wait_row_count(page, _row(seeded["pinned"]), 1)
    _wait_row_count(page, _row(seeded["unpinned"]), 0)
    page.locator(
        'search[aria-label="Filter issues"] button', has_text="Clear filters"
    ).click()
    _wait_row_count(page, _row(seeded["pinned"]), 1)
    _wait_row_count(page, _row(seeded["unpinned"]), 1)


def test_status_filter_narrows_all_issues(page, seeded):
    """The status filter is SERVER-SIDE now: it matches across EVERY issue
    (not just the loaded page). The pinned thread pauses at a gate
    (``awaiting_gate``); the unpinned one is idle — the filter keeps the
    former and drops the latter. Clear filters restores."""
    _goto_issues(page)
    page.select_option("#status-filter", "awaiting_gate")
    _wait_row_count(page, _row(seeded["pinned"]), 1)
    _wait_row_count(page, _row(seeded["unpinned"]), 0)
    page.locator(
        'search[aria-label="Filter issues"] button', has_text="Clear filters"
    ).click()
    _wait_row_count(page, _row(seeded["pinned"]), 1)
    _wait_row_count(page, _row(seeded["unpinned"]), 1)


def test_mobile_stacked_card_pipeline_label_no_hscroll(page, seeded):
    """AGENTS.md mobile rule at 360 px: the stacked card shows the injected
    "Pipeline:" label (matching the desktop header) and the page never scrolls
    sideways."""
    tid = seeded["pinned"]
    page.set_viewport_size({"width": 360, "height": 844})
    try:
        _goto_issues(page)
        display = page.eval_on_selector(_row(tid), "el => getComputedStyle(el).display")
        assert display in ("block", "grid", "flex"), (
            f"row is not stacked into a card at 360px (display={display})"
        )
        before = page.eval_on_selector(
            f"{_row(tid)} td.col-pipeline",
            "el => getComputedStyle(el, '::before').content",
        )
        assert "Pipeline" in before, (
            f"stacked card lacks the Pipeline label (content={before!r})"
        )
        assert "Config" not in before, (
            f"stacked card still shows the old Config label (content={before!r})"
        )
        assert PIPE_CONFIG in page.eval_on_selector(
            f"{_row(tid)} td.col-pipeline", "el => el.innerText"
        )
        scroll = page.evaluate(
            "() => ({w: document.documentElement.scrollWidth, "
            "c: document.documentElement.clientWidth})"
        )
        assert scroll["w"] <= scroll["c"] + 1, f"horizontal page scroll: {scroll}"
    finally:
        page.set_viewport_size({"width": 1280, "height": 800})