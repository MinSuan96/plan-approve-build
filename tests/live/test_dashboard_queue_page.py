"""LIVE integration tests — issue: "queue page for the dashboard (/queue)".

What only a RUNNING system proves (CI's unit suite cannot see any of this):
the /queue page renders the seeded queue the way the worker would dispatch
it, the pause control writes the store flag the worker reads, and the
filters narrow the list — all against the REAL stack and the dashboard
running from the checkout under test:

- the waiting section lists queued issues in FIFO order (rank labels and
  row order follow ``enqueued_at``, not creation);
- **Stop all queue / Start queue** flips ``pipeline/meta`` ->
  ``queue_paused`` through the REAL store (the worker's read shape), shows
  the paused banner, and flips back;
- the repo filter narrows the waiting list to the matching issues;
- the page is usable at a ~360 px viewport (no horizontal page scroll —
  dashboard/AGENTS.md's mobile rule).

Boot the stack per :mod:`tests.live.conftest` (Postgres 5433, mock OpenCode
4100, Aegra 2027), THEN the dashboard from THIS checkout (it serves the new
/queue page), pointed at the SAME stack::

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
import re

import httpx
import pytest

_pw_module = pytest.importorskip(
    "playwright.sync_api",
    reason="playwright package required (uv run --with playwright pytest ...)",
)

from tests.live.conftest import STACK_URL as STACK  # noqa: E402

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

QUEUE_NS = ["pipeline", "queue"]
META_NS = ["pipeline", "meta"]

# Seeded rows: deterministic titles + repos so an assertion lands on the
# RIGHT thread; distinct enqueued_at values pin the FIFO order (alpha first).
ALPHA_TITLE = "IT queuepage alpha"
BETA_TITLE = "IT queuepage beta"
ALPHA_REPO = "it-qp-alpha"
BETA_REPO = "it-qp-beta"
ALPHA_AT = "2026-01-01T00:00:01Z"
BETA_AT = "2026-01-01T00:00:02Z"


def _waiting_row(tid: str) -> str:
    return f'section[aria-labelledby="waiting-heading"] tbody tr:has(a[href="/issues/{tid}"])'


@pytest.fixture(scope="module")
def seeded(_client: httpx.Client) -> dict:
    """Two QUEUED pipeline threads with known titles/repos, seeded the way
    the dashboard's own Start (enqueue) sequence does it: the state flips to
    ``queued`` and one queue item lands (item value ``enqueued_at``).
    Teardown removes the threads, the queue items, and any meta the tests
    wrote."""
    ids: dict[str, str] = {}
    try:
        for key, title, repo, at in (
            ("alpha", ALPHA_TITLE, ALPHA_REPO, ALPHA_AT),
            ("beta", BETA_TITLE, BETA_REPO, BETA_AT),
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
                        "issue": f"{title} — seeded for the queue-page suite.",
                        "repo": repo,
                        "plan": "",
                        "gate": None,
                        "feedback": None,
                        "round": 0,
                        "status": "queued",
                    }
                },
            )
            assert s.status_code < 300, f"state write failed: {s.status_code} {s.text}"
            q = _client.put(
                f"{STACK}/store/items",
                json={"namespace": QUEUE_NS, "key": tid, "value": {"enqueued_at": at}},
            )
            assert q.status_code < 300, f"queue item write failed: {q.status_code} {q.text}"
            ids[key] = tid
        yield ids
    finally:
        for tid in ids.values():
            try:
                _client.request("DELETE", f"{STACK}/store/items",
                                json={"namespace": QUEUE_NS, "key": tid})
            except Exception:  # noqa: BLE001 - teardown is best effort
                pass
            try:
                _client.delete(f"{STACK}/threads/{tid}")
            except Exception:  # noqa: BLE001 - teardown is best effort
                pass
        for key in ("queue_paused", "queue_concurrency"):
            try:
                _client.request("DELETE", f"{STACK}/store/items",
                                json={"namespace": META_NS, "key": key})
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


def _goto_queue(page) -> None:
    page.goto(f"{DASHBOARD_URL}/queue")
    page.wait_for_selector("text=Waiting in queue", timeout=30_000)
    page.wait_for_selector("tbody tr", timeout=30_000)


def _row_rank(page, tid: str) -> int:
    """The rank label (#N) rendered on a waiting row, or -1. The rank span
    comes first in the row header, so the FIRST ``#N`` in its text is the
    rank (thread ids are hex — they carry no '#'')."""
    row = page.locator(_waiting_row(tid))
    if row.count() == 0:
        return -1
    m = re.search(r"#(\d+)", row.locator("th").inner_text())
    return int(m.group(1)) if m else -1


def test_waiting_list_renders_in_fifo_order(page, seeded):
    """The seeded queue lists both issues, in dispatch order: the OLDER
    enqueued_at (alpha) carries the lower rank and the earlier row — the
    page's ranks come from the worker's own comparator."""
    _goto_queue(page)
    alpha_sel = (
        'section[aria-labelledby="waiting-heading"] tbody tr'
        f':has(a[href="/issues/{seeded["alpha"]}"])'
    )
    beta_sel = (
        'section[aria-labelledby="waiting-heading"] tbody tr'
        f':has(a[href="/issues/{seeded["beta"]}"])'
    )
    alpha_row = page.locator(alpha_sel)
    beta_row = page.locator(beta_sel)
    assert alpha_row.count() == 1, "alpha not in the waiting list"
    assert beta_row.count() == 1, "beta not in the waiting list"
    # Row order: alpha (enqueued first) above beta.
    a_index = alpha_row.evaluate("el => [...el.parentElement.children].indexOf(el)")
    b_index = beta_row.evaluate("el => [...el.parentElement.children].indexOf(el)")
    assert a_index < b_index, f"alpha row ({a_index}) is not above beta row ({b_index})"
    # Rank labels follow the same order.
    a_rank = _row_rank(page, seeded["alpha"])
    b_rank = _row_rank(page, seeded["beta"])
    assert 1 <= a_rank < b_rank, f"ranks out of order: alpha={a_rank}, beta={b_rank}"


def test_stop_all_and_start_queue_write_the_pause_flag(page, seeded, stack):
    """Stop all queue / Start queue flip ``pipeline/meta`` ->
    ``queue_paused`` through the REAL store (the worker's read shape) and
    the banner/button follow."""
    _goto_queue(page)
    # Pause.
    page.get_by_role("button", name="Stop all queue").click()
    page.wait_for_selector("text=Dispatching is paused", timeout=10_000)
    meta = {i["key"]: i["value"] for i in stack.store_search(META_NS)}
    assert meta.get("queue_paused") == {"paused": True}, meta.get("queue_paused")
    # The button flips to its resume label.
    page.get_by_role("button", name="Start queue").click()
    # Resume: the banner is gone and the flag is back to not-paused.
    page.wait_for_selector("text=Dispatching is paused", state="detached", timeout=10_000)
    meta = {i["key"]: i["value"] for i in stack.store_search(META_NS)}
    assert meta.get("queue_paused") in (None, {"paused": False}), meta.get("queue_paused")


def test_repo_filter_narrows_the_waiting_list(page, seeded):
    """The repo filter (a store-derived option) keeps the matching issue and
    drops the other; clear-filters restores both."""
    _goto_queue(page)
    page.select_option("#queue-repo-filter", ALPHA_REPO)
    page.wait_for_timeout(300)  # live client-side filter
    assert page.locator(_waiting_row(seeded["alpha"])).count() == 1
    assert page.locator(_waiting_row(seeded["beta"])).count() == 0
    # Clear filters -> both rows are back.
    page.get_by_role("button", name="Clear filters").click()
    page.wait_for_timeout(300)
    assert page.locator(_waiting_row(seeded["alpha"])).count() == 1
    assert page.locator(_waiting_row(seeded["beta"])).count() == 1


def test_mobile_no_horizontal_scroll(page, seeded):
    """AGENTS.md mobile rule at 360 px: the queue page never scrolls
    sideways with a populated queue."""
    page.set_viewport_size({"width": 360, "height": 844})
    try:
        _goto_queue(page)
        scroll = page.evaluate(
            "() => ({w: document.documentElement.scrollWidth, "
            "c: document.documentElement.clientWidth})"
        )
        assert scroll["w"] <= scroll["c"] + 1, f"horizontal page scroll: {scroll}"
    finally:
        page.set_viewport_size({"width": 1280, "height": 800})
