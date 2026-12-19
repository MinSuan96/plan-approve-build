"""LIVE integration tests — the queue sections consolidated into /issues.

What only a RUNNING system proves (CI's unit suite cannot see any of this):
the Issues page renders the seeded queue the way the worker would dispatch
it, the pause control writes the store flag the worker reads, and the
filters narrow the list — all against the REAL stack and the dashboard
running from the checkout under test:

- the waiting section lists queued issues in FIFO order (rank labels and
  row order follow ``enqueued_at``, not creation);
- **Stop queue / Start queue** flips ``pipeline/meta`` ->
  ``queue_paused`` through the REAL store (the worker's read shape), shows
  the paused banner, and flips back;
- the repo filter narrows the waiting list to the matching issues;
- the page is usable at a ~360 px viewport (no horizontal page scroll —
  dashboard/AGENTS.md's mobile rule);
- the batched ``GET /api/queue`` contract: FIFO ranks with joined display
  fields, the paused/concurrency settings, derived filter options, and
  ``missing`` rows for queue items whose thread was deleted;
- the consolidated page's queue MANAGEMENT actions against the real store: per-row
  Remove (queued -> draft, item gone), bulk remove via select-all +
  confirm dialog, Start now (creates the run immediately, bypassing the
  queue), the status filter's hides-the-waiting hint, and the
  "Started: <issue>" toast when the dispatcher starts an item between
  polls;
- the thread page's "position N of M" banner agrees with the Issues page's
  ranks (the shared ``lib/queue.ts`` comparator).

Boot the stack per :mod:`tests.live.conftest` (Postgres 5433, mock OpenCode
4100, Aegra 2097), THEN the dashboard from THIS checkout (it serves the
consolidated /issues page), pointed at the SAME stack::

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
import re
import time
import uuid

import httpx
import pytest

from tests.live.conftest import STACK_URL as STACK, dashboard_gate  # noqa: E402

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


def _goto_queue(page) -> None:
    page.goto(f"{DASHBOARD_URL}/issues")
    page.wait_for_selector('section[aria-labelledby="waiting-heading"]', timeout=30_000)
    page.wait_for_selector(
        'section[aria-labelledby="waiting-heading"] tbody tr', timeout=30_000
    )


def _clear_filters(page) -> None:
    """Click the single toolbar's Clear filters. The bare label is ambiguous on
    a stack with leftovers: lifecycle sections render their own "Clear
    filters" buttons while filtered-empty — scope to the <search> toolbar."""
    page.locator('search[aria-label="Filter issues"]').get_by_role(
        "button", name="Clear filters"
    ).click()


def _row_rank(page, tid: str) -> int:
    """The rank label (#N) rendered on a waiting row, or -1. The rank span
    comes first in the row header, so the FIRST ``#N`` in its text is the
    rank (thread ids are hex — they carry no '#'')."""
    row = page.locator(_waiting_row(tid))
    if row.count() == 0:
        return -1
    m = re.search(r"#(\d+)", row.locator("th").inner_text())
    return int(m.group(1)) if m else -1


def test_queue_url_redirects_to_consolidated_issues_page(page):
    """The old /queue URL remains a compatibility entry point to the Waiting
    in queue section instead of rendering a second queue implementation."""
    page.goto(f"{DASHBOARD_URL}/queue")
    page.wait_for_url(f"{DASHBOARD_URL}/issues#waiting", timeout=30_000)
    page.wait_for_selector('section[aria-labelledby="waiting-heading"]', timeout=30_000)
    assert page.locator('section[aria-labelledby="active-heading"]').count() == 1
    assert page.locator('section[aria-labelledby="draft-heading"]').count() == 1
    # The fragment must not dangle: the Waiting SECTION carries id="waiting"
    # (the redirect + the thread page's banner target it), and the browser
    # actually LANDS ON it — the section's box intersects the viewport after
    # the redirect (scroll-mt-24 keeps it below the sticky header). A dangling
    # fragment would leave the page at the top, far above the section.
    assert page.locator("section#waiting").count() == 1
    page.wait_for_timeout(500)  # let hydration/layout settle before measuring
    box = page.locator("section#waiting").bounding_box()
    vp_height = page.evaluate("() => window.innerHeight")
    assert box is not None, "the waiting section has no bounding box"
    assert box["y"] < vp_height and box["y"] + box["height"] > 0, (
        f"#waiting did not scroll into view after the redirect: "
        f"box={box}, viewport_height={vp_height}"
    )


def test_issues_page_contains_all_queue_sections(page, seeded):
    """One page, three lifecycle sections: slot holders, queued work, and
    current-page drafts (the latter may be empty depending on stack state)."""
    _goto_queue(page)
    for heading_id in ("active-heading", "waiting-heading", "draft-heading"):
        assert page.locator(f'section[aria-labelledby="{heading_id}"]').count() == 1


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
    """Stop queue / Start queue flip ``pipeline/meta`` ->
    ``queue_paused`` through the REAL store (the worker's read shape) and
    the banner/button follow."""
    _goto_queue(page)
    # Pause.
    page.get_by_role("button", name="Stop queue").click()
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
    page.select_option("#issue-repo-filter", ALPHA_REPO)
    page.wait_for_timeout(300)  # live client-side filter
    assert page.locator(_waiting_row(seeded["alpha"])).count() == 1
    assert page.locator(_waiting_row(seeded["beta"])).count() == 0
    # Clear filters -> both rows are back (toolbar-scoped — the active
    # section can render its own Clear filters while filtered-empty).
    _clear_filters(page)
    page.wait_for_timeout(300)
    assert page.locator(_waiting_row(seeded["alpha"])).count() == 1
    assert page.locator(_waiting_row(seeded["beta"])).count() == 1


def test_mobile_no_horizontal_scroll(page, seeded):
    """AGENTS.md mobile rule at 360 px: the consolidated Issues page never
    scrolls sideways with a populated queue."""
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


# --------------------------------------------------------------------------
# Testing-stage additions: the /api/queue batch contract, the Issues page's
# MANAGEMENT actions (remove / bulk remove / start now / dispatcher toast),
# the status-filter hint, and the thread page's position banner (the shared
# comparator). All tolerate leftover stack state from earlier live modules.
# --------------------------------------------------------------------------

PLAN_STAGE = {"id": "plan", "kind": "plan"}
GATE1 = {"id": "gate1", "kind": "gate"}


def _seed_queued(client: httpx.Client, title: str, repo: str, enqueued_at: str) -> str:
    """One more QUEUED thread in the seeded fixture's shape (no config pin —
    its config stays unresolvable, which is itself part of the contract)."""
    r = client.post(
        f"{STACK}/threads",
        json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
    )
    assert r.status_code < 300, f"thread create failed: {r.status_code} {r.text}"
    tid = r.json()["thread_id"]
    s = client.post(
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
    q = client.put(
        f"{STACK}/store/items",
        json={"namespace": QUEUE_NS, "key": tid, "value": {"enqueued_at": enqueued_at}},
    )
    assert q.status_code < 300, f"queue item write failed: {q.status_code} {q.text}"
    return tid


def _queue_keys(client: httpx.Client) -> set[str]:
    r = client.post(
        f"{STACK}/store/items/search",
        json={"namespace_prefix": QUEUE_NS, "limit": 500},
    )
    assert r.status_code < 300, r.text
    return {i["key"] for i in r.json().get("items", [])}


def _thread_status(client: httpx.Client, tid: str) -> str:
    r = client.get(f"{STACK}/threads/{tid}/state")
    assert r.status_code < 300, r.text
    return ((r.json().get("values") or {}).get("status")) or ""


def _drop_thread(client: httpx.Client, tid: str) -> None:
    """Thread teardown (the _drain pattern from test_queue_live): cancel live
    runs first — a run can block the delete — then delete and ASSERT it
    landed (a leaked thread would poison the modules that follow)."""
    rr = client.get(f"{STACK}/threads/{tid}/runs")
    if rr.status_code < 300:
        for run in rr.json():
            client.post(f"{STACK}/threads/{tid}/runs/{run['run_id']}/cancel")
        time.sleep(1)
    r = client.delete(f"{STACK}/threads/{tid}")
    assert r.status_code < 300, f"thread delete failed: {r.status_code} {r.text}"


def _wait_run(client: httpx.Client, tid: str, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(f"{STACK}/threads/{tid}/runs")
        assert r.status_code < 300, r.text
        runs = r.json()
        if runs:
            return runs[0]
        time.sleep(1)
    raise AssertionError(f"no run appeared on {tid} within {timeout}s")


def _wait_paused(client: httpx.Client, tid: str, timeout: float = 90.0) -> dict:
    """Poll until the run pauses at its gate (the slot-holding state).

    The plan node commits status=awaiting_gate BEFORE the gate node records
    its interrupt (a sub-second window; the run only flips to "interrupted"
    when the interrupt lands) — returning on the status alone races that
    window and hands callers an empty interrupts list, so wait for the
    INTERRUPT itself. A terminal status without one (done/cancelled) ends
    the wait: the caller's assert reports it."""
    deadline = time.time() + timeout
    last: dict = {}
    while time.time() < deadline:
        r = client.get(f"{STACK}/threads/{tid}/state")
        assert r.status_code < 300, r.text
        last = r.json()
        if last.get("interrupts"):
            return last
        if (last.get("values") or {}).get("status") in ("done", "cancelled"):
            return last
        time.sleep(0.5)
    raise AssertionError(f"run never paused: last state {last}")


def test_api_queue_snapshot_contract(page, seeded):
    """The batched GET /api/queue the Issues page polls: FIFO ranks (positions
    1..N) with the joined display fields, the meta settings, and the
    derived filter options — over the REAL store/threads."""
    resp = page.request.get(f"{DASHBOARD_URL}/api/queue")
    assert resp.status == 200, resp.text()
    data = resp.json()
    for key in ("items", "active", "concurrency", "paused", "repos", "configs"):
        assert key in data, f"missing key in snapshot: {key}"
    # Settings: the pause flag reflects the store (not paused here); the
    # concurrency default is 1 (tolerance: >= 1 whatever the store holds).
    assert data["paused"] is False
    assert isinstance(data["concurrency"], int) and data["concurrency"] >= 1
    assert isinstance(data["active"], list)
    # The seeded rows: present, in dispatch order, with joined fields.
    rows = {row["thread_id"]: row for row in data["items"]}
    assert seeded["alpha"] in rows, "alpha missing from the snapshot"
    assert seeded["beta"] in rows, "beta missing from the snapshot"
    alpha, beta = rows[seeded["alpha"]], rows[seeded["beta"]]
    assert alpha["position"] < beta["position"], (
        f"ranks not FIFO: alpha={alpha['position']}, beta={beta['position']}"
    )
    assert alpha["enqueued_at"] == ALPHA_AT
    assert beta["enqueued_at"] == BETA_AT
    assert alpha["title"] == ALPHA_TITLE
    assert alpha["repo"] == ALPHA_REPO
    assert alpha["status"] == "queued"
    assert beta["repo"] == BETA_REPO
    # No pin and no default pointer -> the config stays unresolvable (null),
    # and a live thread is never marked missing.
    assert alpha["config"] is None
    assert alpha.get("missing") is not True
    # Filter options are derived from the data actually present (superset —
    # earlier live modules may have added their own rows).
    assert ALPHA_REPO in data["repos"]
    assert BETA_REPO in data["repos"]


def test_api_queue_flags_deleted_threads(page, _client):
    """A queue item whose thread is gone (deleted while queued) comes back
    as a ``missing`` row — the page offers a plain remove for those, and
    the worker prunes the item on its next tick."""
    ghost = str(uuid.uuid4())
    try:
        r = _client.put(
            f"{STACK}/store/items",
            json={
                "namespace": QUEUE_NS,
                "key": ghost,
                "value": {"enqueued_at": "2026-01-01T00:00:00Z"},
            },
        )
        assert r.status_code < 300, r.text
        resp = page.request.get(f"{DASHBOARD_URL}/api/queue")
        assert resp.status == 200, resp.text()
        row = next(
            (i for i in resp.json()["items"] if i["thread_id"] == ghost), None
        )
        assert row is not None, "the ghost queue item must render as a row"
        assert row.get("missing") is True
        assert row.get("title") is None
    finally:
        _client.request(
            "DELETE", f"{STACK}/store/items",
            json={"namespace": QUEUE_NS, "key": ghost},
        )


def test_thread_page_banner_agrees_with_queue_ranks(page, seeded):
    """Acceptance criterion: the thread page's "position N of M" banner and
    the Issues page's queue ranks come from the SAME comparator (lib/queue.ts) —
    the banner must show the beta's exact rank in the live snapshot."""
    data = page.request.get(f"{DASHBOARD_URL}/api/queue").json()
    rows = data["items"]
    beta_pos = next(i for i in rows if i["thread_id"] == seeded["beta"])["position"]
    total = len(rows)
    page.goto(f"{DASHBOARD_URL}/issues/{seeded['beta']}")
    page.wait_for_selector(
        f"text=position {beta_pos} of {total}", timeout=30_000
    )


def test_remove_row_unqueues_back_to_draft(page, seeded, _client):
    """The per-row Remove (the thread page's Stop sequence): state queued ->
    draft FIRST, item last — the row leaves the waiting list and the store
    reflects a re-queueable draft."""
    tid = _seed_queued(_client, "IT queuepage gamma", "it-qp-gamma",
                       "2026-01-01T00:00:03Z")
    try:
        _goto_queue(page)
        row = page.locator(_waiting_row(tid))
        assert row.count() == 1, "gamma not in the waiting list"
        row.get_by_role("button", name="Remove from queue: IT queuepage gamma").click()
        page.wait_for_selector("text=Unqueued", timeout=15_000)
        page.wait_for_selector(_waiting_row(tid), state="detached", timeout=15_000)
        # Store truth: back to draft, queue item gone.
        assert _thread_status(_client, tid) == "draft"
        assert tid not in _queue_keys(_client)
    finally:
        _client.request(
            "DELETE", f"{STACK}/store/items",
            json={"namespace": QUEUE_NS, "key": tid},
        )
        _drop_thread(_client, tid)


def test_bulk_remove_select_all_and_confirm(page, seeded, _client):
    """Bulk remove: filter to isolate the seeded rows, select all, confirm
    through the dialog — both issues go back to draft, reported in one
    toast (the issues-page bulk pattern)."""
    delta = _seed_queued(_client, "IT queuepage bulk delta", "it-qp-delta",
                         "2026-01-01T00:00:04Z")
    epsilon = _seed_queued(_client, "IT queuepage bulk epsilon", "it-qp-epsilon",
                           "2026-01-01T00:00:05Z")
    try:
        _goto_queue(page)
        page.fill("#issue-search", "IT queuepage bulk")
        page.wait_for_timeout(300)  # live client-side filter
        assert page.locator(_waiting_row(delta)).count() == 1
        assert page.locator(_waiting_row(epsilon)).count() == 1
        assert page.locator(_waiting_row(seeded["alpha"])).count() == 0
        # Select all (filtered rows only) -> bulk bar -> confirm dialog.
        page.get_by_role("checkbox", name="Select all queued issues").check()
        page.get_by_role("button", name="Remove 2 from queue").click()
        dialog = page.locator("dialog[open]")
        dialog.wait_for(state="visible", timeout=10_000)
        assert "Remove 2 items from the queue?" in dialog.inner_text()
        dialog.get_by_role("button", name="Remove 2").click()
        page.wait_for_selector(
            "text=Removed 2 item(s) from the queue", timeout=15_000
        )
        # Store truth: both back to draft, both queue items gone.
        assert _thread_status(_client, delta) == "draft"
        assert _thread_status(_client, epsilon) == "draft"
        keys = _queue_keys(_client)
        assert delta not in keys and epsilon not in keys
    finally:
        for tid in (delta, epsilon):
            _client.request(
                "DELETE", f"{STACK}/store/items",
                json={"namespace": QUEUE_NS, "key": tid},
            )
            _drop_thread(_client, tid)


def test_start_now_creates_run_and_leaves_queue(page, seeded, stack, _client):
    """Start now (the row + header action): creates the run IMMEDIATELY
    (bypassing concurrency and the pause), removes the queue item, and the
    real pipeline pauses at its gate — the issue holds its slot."""
    config = stack.put_config(
        "it-qp-startnow", [PLAN_STAGE, GATE1]
    )
    tid = _seed_queued(_client, "IT queuepage zeta", "it-qp-zeta",
                       "2026-01-01T00:00:06Z")
    stack.store_put(
        ["pipeline", "pins"], tid, {"name": config["name"], "config": config}
    )
    try:
        _goto_queue(page)
        row = page.locator(_waiting_row(tid))
        assert row.count() == 1, "zeta not in the waiting list"
        row.get_by_role("button", name="Start now").click()
        page.wait_for_selector("text=Started now", timeout=15_000)
        # The run exists with the Start button's body; the queue item is
        # gone the moment the start is made.
        run = _wait_run(_client, tid)
        assert run["input"] == {"status": "planning"}, run["input"]
        assert tid not in _queue_keys(_client)
        # The run executes the real pipeline (mock OpenCode) and pauses at
        # the gate — the slot-holding state.
        state = _wait_paused(_client, tid)
        assert state["values"]["status"] == "awaiting_gate"
        interrupts = state.get("interrupts") or []
        assert (interrupts[0].get("value") or {}).get("kind") == "gate1"
    finally:
        # Free the slot, then tear the thread down (best effort).
        _client.post(
            f"{STACK}/threads/{tid}/state",
            json={"values": {"status": "cancelled"}},
        )
        _drop_thread(_client, tid)
        _client.request(
            "DELETE", f"{STACK}/store/items",
            json={"namespace": ["pipeline", "pins"], "key": tid},
        )


def test_dispatcher_started_toast_when_item_leaves_queue(page, seeded, stack, _client):
    """The page's polling contract: when the dispatcher starts a queued
    issue between polls (item gone, thread now active), the next snapshot
    toasts "Started: <issue>" — the user hears about it without watching."""
    config = stack.put_config("it-qp-toast", [PLAN_STAGE, GATE1])
    tid = _seed_queued(_client, "IT queuepage eta", "it-qp-eta",
                       "2026-01-01T00:00:07Z")
    stack.store_put(
        ["pipeline", "pins"], tid, {"name": config["name"], "config": config}
    )
    try:
        _goto_queue(page)
        # First snapshot seeds the seen-set SILENTLY (no toast for a
        # pre-existing queue) — make sure the row is there first.
        assert page.locator(_waiting_row(tid)).count() == 1
        # The dispatcher's exact move, in its exact order: create the run
        # FIRST (the thread goes busy -> active candidate), delete the item.
        r = _client.post(
            f"{STACK}/threads/{tid}/runs",
            json={"assistant_id": "pipeline", "input": {"status": "planning"}},
            timeout=120,
        )
        assert r.status_code < 300, f"manual start failed: {r.status_code} {r.text}"
        _client.request(
            "DELETE", f"{STACK}/store/items",
            json={"namespace": QUEUE_NS, "key": tid},
        )
        # Wait until the run pauses at the gate — eta is an active issue the
        # whole time (busy -> interrupted), the toast's precondition.
        _wait_paused(_client, tid)
        # Force the next poll (the focus listener refreshes immediately).
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        page.wait_for_selector("text=Started: IT queuepage eta", timeout=20_000)
        # And the row is gone from the waiting list.
        assert page.locator(_waiting_row(tid)).count() == 0
    finally:
        _client.post(
            f"{STACK}/threads/{tid}/state",
            json={"values": {"status": "cancelled"}},
        )
        _drop_thread(_client, tid)
        _client.request(
            "DELETE", f"{STACK}/store/items",
            json={"namespace": ["pipeline", "pins"], "key": tid},
        )


def test_status_filter_hides_waiting_with_hint(page, seeded):
    """The waiting queue is inherently "queued" — a non-queued status filter
    hides it WITH an explanatory hint (not an empty table), and clear-filters
    restores the rows."""
    _goto_queue(page)
    page.select_option("#status-filter", "done")
    page.wait_for_timeout(300)
    page.wait_for_selector(
        "text=The waiting queue is inherently", timeout=10_000
    )
    assert page.locator(_waiting_row(seeded["alpha"])).count() == 0
    _clear_filters(page)
    page.wait_for_timeout(300)
    assert page.locator(_waiting_row(seeded["alpha"])).count() == 1
    assert page.locator(_waiting_row(seeded["beta"])).count() == 1


# --------------------------------------------------------------------------
# Testing-stage addition (issue/field-rename): the issues page's stacked card
# moved to its own col-pipeline hook so it says "Pipeline:" like ITS desktop
# header. The queue sections' desktop headers literally read "Config", so their
# stacked card must KEEP the shared col-config rule's "Config:" label — this
# live test pins that scoping boundary in the rendered DOM (the unit suite's
# source-level pin in tests/test_dashboard_issue_pipeline_label.py cannot see
# the computed ::before content).
# --------------------------------------------------------------------------


def test_mobile_stacked_card_config_label_stays_config(page, seeded):
    """Desktop/mobile pairing on the consolidated Issues page: the waiting table's header
    column reads "Config", so the 360 px stacked card's injected label must
    stay "Config:" — never the issues page's "Pipeline:" (the shared
    col-config rule must not be widened)."""
    tid = seeded["alpha"]
    _goto_queue(page)
    # Desktop half of the pairing: the waiting table's header column reads
    # Config (thead is hidden once the rows stack, so check it first).
    headers = page.eval_on_selector_all(
        'section[aria-labelledby="waiting-heading"] thead th',
        "els => els.map(el => el.innerText.trim())",
    )
    assert "Config" in headers, f"waiting table lacks a Config header: {headers}"
    page.set_viewport_size({"width": 360, "height": 844})
    try:
        _goto_queue(page)
        row_sel = _waiting_row(tid)
        display = page.eval_on_selector(row_sel, "el => getComputedStyle(el).display")
        assert display in ("block", "grid", "flex"), (
            f"row is not stacked into a card at 360px (display={display})"
        )
        before = page.eval_on_selector(
            f"{row_sel} td.col-config",
            "el => getComputedStyle(el, '::before').content",
        )
        assert "Config" in before, (
            f"queue stacked card lacks the Config label (content={before!r})"
        )
        assert "Pipeline" not in before, (
            "queue stacked card shows the issues page's Pipeline label — the "
            f"shared col-config rule was widened (content={before!r})"
        )
    finally:
        page.set_viewport_size({"width": 1280, "height": 800})
