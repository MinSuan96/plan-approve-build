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
  Unqueue (queued -> draft, item gone), bulk Unqueue via the per-row
  checkboxes + the selection bar (one click — unqueue is reversible),
  Start now (creates the run immediately, bypassing the queue), the
  status filter's hides-the-waiting hint, and the "Started: <issue>"
  toast when the dispatcher starts an item between polls;
- the thread page's "position N of M" banner agrees with the Issues page's
  ranks (the shared ``lib/queue.ts`` comparator);
- issue #24: the ↑/↓ reorder controls persist the materialized ``order``
  through the REAL store and the ranks follow; and a DECISION item (a paused
  issue's queued decision) renders the "Decision: …" registered badge in its
  Status column (not beside the issue title), whose "Resume now" resumes the
  real graph with the decision; a malformed resume payload falls back to the
  ordinary status badge, and the longest decision label stays inside the
  360/430 px stacked cards without page-level horizontal scroll.
- issue #48: the lifecycle sections never double-place an issue — a
  human-waiting (gate-paused) issue renders under "Not in queue" (never
  under "In flight"; it holds no slot either way), and once its decision is
  registered it appears EXACTLY ONCE, under "Waiting in queue" with its
  decision badge. The in-flight summary paragraphs ("… waiting for a human
  decision …" / "… registered decision … waiting for a free slot …") are
  gone. Testing-stage additions pin the rest of the contract: the
  ESCALATED half of the human-waiting set (placement + the "Open decision"
  action + the decision-registration move), the bulk-selection boundary
  (only draft rows are selectable in "Not in queue"), the in-flight
  selection prune against the RENDERED set (a row that moves sections
  mid-selection never stays selected invisibly), and the section headings'
  counts agreeing with the rows their tables render.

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


def _row_rank(page, tid: str) -> int:
    """The rank label (#N) rendered on a waiting row, or -1. The rank lives
    in its own col-position cell (the queue actions expansion split it out
    of the row header); the thread ids are hex — they carry no '#'."""
    row = page.locator(_waiting_row(tid))
    if row.count() == 0:
        return -1
    m = re.search(r"#(\d+)", row.locator("td.col-position").inner_text())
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
# and the thread page's position banner (the shared comparator). All
# tolerate leftover stack state from earlier live modules.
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

    The status can flip to ``awaiting_gate``/``escalated`` one poll BEFORE
    the interrupt entry lands in the state read — under full-suite load that
    gap widens and the callers' ``interrupts[0]`` assertions trip over the
    half-landed state (observed: two start-now flakes in one suite run).
    When the status says paused but the list is still empty, keep re-reading
    for a few seconds instead of returning it. ``done`` is terminal — no
    interrupt ever comes — and exits as before."""
    deadline = time.time() + timeout
    last: dict = {}
    while time.time() < deadline:
        r = client.get(f"{STACK}/threads/{tid}/state")
        assert r.status_code < 300, r.text
        last = r.json()
        if last.get("interrupts"):
            return last
        status = (last.get("values") or {}).get("status")
        if status == "done":
            return last
        if status in ("awaiting_gate", "escalated"):
            for _ in range(5):
                time.sleep(1)
                r = client.get(f"{STACK}/threads/{tid}/state")
                assert r.status_code < 300, r.text
                last = r.json()
                if last.get("interrupts"):
                    return last
            # Still empty after the grace: hand the state to the caller —
            # its own assertion decides (a run that never interrupts fails).
            return last
        time.sleep(1)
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


def test_api_queue_malformed_order_is_not_a_rank(page, _client):
    """The /api/queue row normalization matches the worker's integer-VALUE
    rank tolerance (queue_worker.py's ``_queue_sort_key`` — and the shared
    comparator's own check): a queue item whose ``order`` is a non-integer-
    valued FLOAT is not a rank — the row carries NO ``order`` and sorts with
    the FIFO block, exactly where the dispatcher puts it. (An integer-valued
    float IS a rank on both sides — the companion test below pins that.)
    Before the fix the route normalized with ``Number.isFinite`` and a
    fractional ``order`` (0.5) ranked AHEAD of a valid rank 1 — the displayed
    order diverged from the dispatch order."""
    valid = _seed_queued(_client, "IT queuepage ord-valid", "it-qp-ord", "2026-01-01T00:00:03Z")
    malformed = _seed_queued(_client, "IT queuepage ord-bad", "it-qp-ord", "2026-01-01T00:00:01Z")
    plain = _seed_queued(_client, "IT queuepage ord-plain", "it-qp-ord", "2026-01-01T00:00:02Z")
    try:
        # Give the seeded plain items their ``order`` values through the RAW
        # store API (the dashboard's own writers only ever write integers —
        # a fractional rank can only reach the store from outside).
        r = _client.put(
            f"{STACK}/store/items",
            json={
                "namespace": QUEUE_NS,
                "key": valid,
                "value": {"enqueued_at": "2026-01-01T00:00:03Z", "order": 1},
            },
        )
        assert r.status_code < 300, r.text
        r = _client.put(
            f"{STACK}/store/items",
            json={
                "namespace": QUEUE_NS,
                "key": malformed,
                "value": {"enqueued_at": "2026-01-01T00:00:01Z", "order": 0.5},
            },
        )
        assert r.status_code < 300, r.text
        # The store holds the RAW malformed value — the route must not pass
        # it through as a rank.
        r = _client.get(
            f"{STACK}/store/items",
            params={"namespace": "pipeline.queue", "key": malformed},
        )
        assert r.status_code < 300, r.text
        assert (r.json().get("value") or {}).get("order") == 0.5, "seed lost the malformed order"

        resp = page.request.get(f"{DASHBOARD_URL}/api/queue")
        assert resp.status == 200, resp.text()
        rows = {row["thread_id"]: row for row in resp.json()["items"]}
        v, m, p = rows[valid], rows[malformed], rows[plain]
        # The integer rank is carried; the malformed item carries NO rank
        # (normalized away — the worker never ranks it either).
        assert v.get("order") == 1, v
        assert m.get("order") is None, m
        assert p.get("order") is None, p
        # The ordered item sorts ahead of BOTH unordered ones, and the
        # malformed item's FIFO position follows its enqueued_at (…01 before
        # the plain item's …02) — never AHEAD of the rank-1 item (the
        # pre-fix behavior: 0.5 < 1 ranked it first).
        assert v["position"] < m["position"] < p["position"], (
            v["position"],
            m["position"],
            p["position"],
        )
    finally:
        for tid in (valid, malformed, plain):
            try:
                _client.request("DELETE", f"{STACK}/store/items",
                                json={"namespace": QUEUE_NS, "key": tid})
            except Exception:  # noqa: BLE001 - teardown is best effort
                pass
            _drop_thread(_client, tid)


def test_api_queue_integer_valued_float_order_is_a_rank(page, _client):
    """The flip side of the malformed-order contract: an INTEGER-VALUED float
    ``order`` (2.0 — reachable only via a raw store write; the dashboard's JS
    writers can never emit it, JSON.stringify(2.0) === "2") IS a rank on both
    sides. JSON has a single Number type: the store preserves the float, the
    route's JS sees ``JSON.parse("2.0") === 2`` and RANKS it — so the worker
    (queue_worker.py's ``_queue_sort_key``) accepts integer-valued floats
    too, or the displayed order would disagree with the dispatch order. The
    unit parity test (tests/test_queue_order_parity.py) pins the two
    comparators together on 2.0; this pins the route's end of the store →
    JS → rank path over the REAL store."""
    ranked = _seed_queued(_client, "IT queuepage fltint", "it-qp-flt", "2026-01-01T00:00:03Z")
    fifo = _seed_queued(_client, "IT queuepage fltfifo", "it-qp-flt", "2026-01-01T00:00:01Z")
    try:
        # The raw write stores the FLOAT (2.0) — httpx's json= sends it
        # verbatim and the store preserves the decimal point.
        r = _client.put(
            f"{STACK}/store/items",
            json={
                "namespace": QUEUE_NS,
                "key": ranked,
                "value": {"enqueued_at": "2026-01-01T00:00:03Z", "order": 2.0},
            },
        )
        assert r.status_code < 300, r.text
        r = _client.get(
            f"{STACK}/store/items",
            params={"namespace": "pipeline.queue", "key": ranked},
        )
        assert r.status_code < 300, r.text
        raw_order = (r.json().get("value") or {}).get("order")
        assert isinstance(raw_order, float) and raw_order == 2.0, (
            f"the store must preserve the float rank: {raw_order!r}"
        )

        resp = page.request.get(f"{DASHBOARD_URL}/api/queue")
        assert resp.status == 200, resp.text()
        rows = {row["thread_id"]: row for row in resp.json()["items"]}
        rk, ff = rows[ranked], rows[fifo]
        # The route ranks it (JS's JSON.parse collapsed 2.0 to the integer 2)
        # — ahead of the FIFO item enqueued EARLIER: the ordered block beats
        # the FIFO block, exactly where the worker's key (which accepts the
        # same float) places it.
        assert rk.get("order") == 2, rk
        assert ff.get("order") is None, ff
        assert rk["position"] < ff["position"], (rk["position"], ff["position"])
    finally:
        for tid in (ranked, fifo):
            try:
                _client.request("DELETE", f"{STACK}/store/items",
                                json={"namespace": QUEUE_NS, "key": tid})
            except Exception:  # noqa: BLE001 - teardown is best effort
                pass
            _drop_thread(_client, tid)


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
    """The per-row Unqueue (the thread page's Stop sequence): state queued ->
    draft FIRST, item last — the row leaves the waiting list and the store
    reflects a re-queueable draft."""
    tid = _seed_queued(_client, "IT queuepage gamma", "it-qp-gamma",
                       "2026-01-01T00:00:03Z")
    try:
        _goto_queue(page)
        row = page.locator(_waiting_row(tid))
        assert row.count() == 1, "gamma not in the waiting list"
        row.get_by_role("button", name="Unqueue: IT queuepage gamma").click()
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


def test_bulk_unqueue_select_rows_and_unqueue(page, seeded, _client):
    """Bulk Unqueue: CHECK the two seeded rows (per-row checkboxes — the
    toolbar no longer filters the waiting list, and leftover stack rows must
    NOT be swept by a select-all), then the selection bar's one-click
    Unqueue — both issues go back to draft, reported in one toast. No
    dialog: unqueue is reversible (the queue actions expansion replaced the
    confirm dialog with the one-click bulk bar)."""
    delta = _seed_queued(_client, "IT queuepage bulk delta", "it-qp-delta",
                         "2026-01-01T00:00:04Z")
    epsilon = _seed_queued(_client, "IT queuepage bulk epsilon", "it-qp-epsilon",
                           "2026-01-01T00:00:05Z")
    try:
        _goto_queue(page)
        page.locator(_waiting_row(delta)).wait_for(timeout=20_000)
        page.locator(_waiting_row(epsilon)).wait_for(timeout=20_000)
        page.get_by_role(
            "checkbox", name="Select queued issue: IT queuepage bulk delta"
        ).check()
        page.get_by_role(
            "checkbox", name="Select queued issue: IT queuepage bulk epsilon"
        ).check()
        page.get_by_role("button", name="Unqueue 2").click()
        page.wait_for_selector(
            "text=Unqueued 2 issue(s)", timeout=15_000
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
    real pipeline pauses at its gate — which holds NO slot (issue #24)."""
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
        # the gate — the no-slot-holding state (issue #24).
        state = _wait_paused(_client, tid)
        assert state["values"]["status"] == "awaiting_gate"
        interrupts = state.get("interrupts") or []
        assert (interrupts[0].get("value") or {}).get("kind") == "gate1"
    finally:
        # Tear the thread down (best effort).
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


# --------------------------------------------------------------------------
# Testing-stage addition (issue/field-rename): the issues page's stacked card
# moved to its own col-pipeline hook so it says "Pipeline:" like ITS desktop
# header. The queue sections have since moved onto the SAME col-pipeline hook
# (their desktop headers read "Pipeline" too — the old col-config/"Config:"
# pairing is retired), so their stacked card must say "Pipeline:" as well.
# This live test pins that pairing in the rendered DOM (the unit suite's
# source-level pin in tests/test_dashboard_issue_pipeline_label.py cannot see
# the computed ::before content).
# --------------------------------------------------------------------------


def test_mobile_stacked_card_pipeline_label_matches_desktop_header(page, seeded):
    """Desktop/mobile pairing on the consolidated Issues page: the waiting
    table's header column reads "Pipeline", so the 360 px stacked card's
    injected label must read "Pipeline:" — never the retired "Config:" (the
    queue sections share the col-pipeline hook with the All issues table)."""
    tid = seeded["alpha"]
    _goto_queue(page)
    # Desktop half of the pairing: the waiting table's header column reads
    # Pipeline (thead is hidden once the rows stack, so check it first).
    headers = page.eval_on_selector_all(
        'section[aria-labelledby="waiting-heading"] thead th',
        "els => els.map(el => el.innerText.trim())",
    )
    assert "Pipeline" in headers, f"waiting table lacks a Pipeline header: {headers}"
    page.set_viewport_size({"width": 360, "height": 844})
    try:
        _goto_queue(page)
        row_sel = _waiting_row(tid)
        display = page.eval_on_selector(row_sel, "el => getComputedStyle(el).display")
        assert display in ("block", "grid", "flex"), (
            f"row is not stacked into a card at 360px (display={display})"
        )
        before = page.eval_on_selector(
            f"{row_sel} td.col-pipeline",
            "el => getComputedStyle(el, '::before').content",
        )
        assert "Pipeline" in before, (
            f"queue stacked card lacks the Pipeline label (content={before!r})"
        )
        assert "Config" not in before, (
            "queue stacked card shows the retired Config label — the "
            f"col-config pairing is gone (content={before!r})"
        )
    finally:
        page.set_viewport_size({"width": 1280, "height": 800})


# --------------------------------------------------------------------------
# Issue #24: manual queue ordering (the ↑/↓ controls), the DECISION rows
# (a paused issue's queued decision: the marker + the "Resume now"
# override), and — issue #48 — the lifecycle sections' placement of a
# human-waiting issue (it holds NO slot and is NOT "In flight"). All
# tolerate leftover stack state from earlier live modules — the reorder
# assertions are relative (the swap is with the NEIGHBOR), never absolute
# ranks.
# --------------------------------------------------------------------------


def _snapshot_order(page) -> list[str]:
    """The /api/queue snapshot's displayed order (thread ids, rank 1..N)."""
    data = page.request.get(f"{DASHBOARD_URL}/api/queue").json()
    return [r["thread_id"] for r in data["items"]]


def _queue_values(client: httpx.Client) -> dict[str, dict]:
    r = client.post(
        f"{STACK}/store/items/search",
        json={"namespace_prefix": QUEUE_NS, "limit": 500},
    )
    assert r.status_code < 300, r.text
    return {i["key"]: i["value"] for i in r.json().get("items", [])}


def _wait_snapshot_order(page, tid: str, idx: int, timeout: float = 15.0) -> list[str]:
    """Poll the snapshot until ``tid`` sits at display index ``idx``."""
    deadline = time.time() + timeout
    order = _snapshot_order(page)
    while time.time() < deadline:
        order = _snapshot_order(page)
        if len(order) > idx and order[idx] == tid:
            return order
        page.wait_for_timeout(500)
    raise AssertionError(f"{tid} never reached snapshot index {idx}: {order}")


def test_move_buttons_reorder_the_queue(page, seeded, _client):
    """The ↑/↓ controls (the pipeline config's move pattern): a row's ↑
    swaps it with the neighbor above and persists the materialized 1..N
    order — the ranks follow immediately, every other item field rides
    along untouched, and ↓ swaps back."""
    _goto_queue(page)
    alpha_sel = _waiting_row(seeded["alpha"])
    beta_sel = _waiting_row(seeded["beta"])
    page.locator(alpha_sel).wait_for(timeout=20_000)
    page.locator(beta_sel).wait_for(timeout=20_000)

    # FIFO first: alpha (enqueued earlier) above beta — so beta is never
    # first and its ↑ is enabled; the neighbor above is the swap target.
    order = _snapshot_order(page)
    assert order.index(seeded["alpha"]) < order.index(seeded["beta"])
    beta_idx = order.index(seeded["beta"])
    neighbor = order[beta_idx - 1]

    # ↑ on beta: swap with the neighbor above.
    page.get_by_role("button", name="Move IT queuepage beta up").click()
    # The store: the materialized order — beta takes the neighbor's rank,
    # the neighbor takes beta's; enqueued_at rides along untouched.
    deadline = time.time() + 15
    values: dict[str, dict] = {}
    while time.time() < deadline:
        values = _queue_values(_client)
        if (values.get(seeded["beta"]) or {}).get("order") == beta_idx:
            break
        page.wait_for_timeout(500)
    beta_val = values.get(seeded["beta"]) or {}
    assert beta_val.get("order") == beta_idx, beta_val
    assert beta_val.get("enqueued_at") == BETA_AT, beta_val
    neighbor_val = values.get(neighbor) or {}
    assert neighbor_val.get("order") == beta_idx + 1, neighbor_val
    # The ranks follow: beta sits directly above the neighbor.
    order_after = _wait_snapshot_order(page, seeded["beta"], beta_idx - 1)
    assert order_after.index(neighbor) == beta_idx

    # ↓ on beta: swap back with the row below (the old neighbor) — the
    # original relative order returns, the materialized orders flip back.
    page.get_by_role("button", name="Move IT queuepage beta down").click()
    order_back = _wait_snapshot_order(page, seeded["beta"], beta_idx)
    assert order_back.index(neighbor) == beta_idx - 1
    values = _queue_values(_client)
    assert (values.get(seeded["beta"]) or {}).get("order") == beta_idx + 1
    assert (values.get(neighbor) or {}).get("order") == beta_idx


def _seed_paused_at_gate(
    client: httpx.Client, stack, title: str, repo: str, config_name: str, config: dict
) -> str:
    """A thread run to its gate1 pause over the REAL pipeline — the state
    the issue #24 contract is about (paused, holding no slot). No queue
    item: the decision items are written by the tests themselves."""
    r = client.post(
        f"{STACK}/threads",
        json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
    )
    assert r.status_code < 300, r.text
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
                "status": "draft",
            }
        },
    )
    assert s.status_code < 300, s.text
    stack.store_put(["pipeline", "pins"], tid, {"name": config_name, "config": config})
    r = client.post(
        f"{STACK}/threads/{tid}/runs",
        json={"assistant_id": "pipeline", "input": {"status": "planning"}},
        timeout=120,
    )
    assert r.status_code < 300, r.text
    state = _wait_paused(client, tid)
    assert state["values"]["status"] == "awaiting_gate"
    assert (state.get("interrupts") or [{}])[0].get("value", {}).get("kind") == "gate1"
    return tid


def _teardown_paused(client: httpx.Client, stack, tid: str) -> None:
    client.post(f"{STACK}/threads/{tid}/state", json={"values": {"status": "cancelled"}})
    try:
        _drop_thread(client, tid)
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass
    for ns in (QUEUE_NS, ["pipeline", "pins"]):
        try:
            client.request(
                "DELETE", f"{STACK}/store/items", json={"namespace": ns, "key": tid}
            )
        except Exception:  # noqa: BLE001 - teardown is best effort
            pass


def _seed_paused_decision(
    client: httpx.Client,
    title: str,
    repo: str,
    resume: dict,
    *,
    enqueued_at: str = "2026-01-01T00:00:09Z",
) -> str:
    """A gate-paused thread whose decision is already queued, seeded directly
    (no run needed: the Status-column contract reads the thread status and the
    queue item's ``resume`` payload)."""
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
                "issue": f"{title} — seeded for the decision-status probes.",
                "repo": repo,
                "plan": "",
                "gate": None,
                "feedback": None,
                "round": 0,
                "status": "awaiting_gate",
            }
        },
    )
    assert s.status_code < 300, f"state write failed: {s.status_code} {s.text}"
    q = client.put(
        f"{STACK}/store/items",
        json={
            "namespace": QUEUE_NS,
            "key": tid,
            "value": {
                "enqueued_at": enqueued_at,
                "order": 0,
                "resume": resume,
            },
        },
    )
    assert q.status_code < 300, f"queue item write failed: {q.status_code} {q.text}"
    return tid


def test_human_waiting_issue_moves_to_not_in_queue(page, seeded, stack, _client):
    """Issue #48's display contract: a human-waiting issue (gate pause) is
    NOT in flight — it holds no slot and waits for a human, so it renders
    under "Not in queue" (it has no queue item) and NEVER under the In
    flight table or the waiting list. The old in-flight summary paragraphs
    are gone; the header's slots-used count still follows the SLOT_STATUSES
    set, self-consistently with the live snapshot; and the snapshot keeps
    listing the row among its broad active candidates (the API shape is
    unchanged)."""
    config = stack.put_config("it-qp-inflight", [PLAN_STAGE, GATE1])
    tid = _seed_paused_at_gate(
        _client, stack, "IT queuepage inflight", "it-qp-inflight",
        "it-qp-inflight", config,
    )
    try:
        _goto_queue(page)
        # The row is LISTED under "Not in queue"...
        draft_link = page.locator(
            f'section[aria-labelledby="draft-heading"] a[href="/issues/{tid}"]'
        )
        draft_link.first.wait_for(timeout=20_000)
        # ...but NOT under In flight and NOT in the waiting list.
        assert page.locator(
            f'section[aria-labelledby="active-heading"] a[href="/issues/{tid}"]'
        ).count() == 0, "a human-waiting issue must not render under In flight"
        assert page.locator(
            f'section[aria-labelledby="waiting-heading"] a[href="/issues/{tid}"]'
        ).count() == 0, "the issue has no queue item — it is not waiting"
        # The old in-flight summary paragraphs never render.
        assert page.get_by_text("waiting for a human decision").count() == 0
        assert page.get_by_text("waiting for a free slot").count() == 0
        # The snapshot still carries the row among its broad active
        # candidates (the API shape is unchanged), and the header's
        # slots-used count does NOT include it (it holds no slot).
        data = page.request.get(f"{DASHBOARD_URL}/api/queue").json()
        assert any(
            r["thread_id"] == tid for r in data["active"]
        ), "the paused issue must stay listed in the snapshot's active rows"
        slot_rows = [r for r in data["active"] if r["status"] in ("planning", "running")]
        page.wait_for_selector(
            f"text={len(slot_rows)}/{data['concurrency']} slots used", timeout=15_000
        )
    finally:
        _teardown_paused(_client, stack, tid)


def test_escalation_decision_writes_a_queue_item_not_a_run(page, seeded, stack, _client):
    """Issue #24's thread-page contract: a NON-TERMINAL decision on a
    paused issue no longer resumes the run directly — "Retry" on an
    escalated issue writes a DECISION item to the queue (order 0 + the
    resume payload; NO new run is created) and the page shows the
    decision-queued banner. The dispatcher's resume half is pinned by the
    queue live suite (``test_decision_item_resumes_a_paused_issue_at_the_top``)."""
    config = stack.put_config("it-qp-esc", [PLAN_STAGE, GATE1])
    # Arm BEFORE the start: the plan stage's agent prompt dies like a
    # crashed server -> stage_error escalation -> the run pauses at the
    # escalation decision point (runs/wait returns on the interrupt).
    stack.mock_fail(prompts=1)
    tid = stack.create_thread()
    stack.start(tid, "Escalation decision queues", config_name=config["name"], config=config)
    state = stack.state(tid)
    assert state["values"]["status"] == "escalated", state["values"].get("status")
    assert stack.interrupt_kind(tid) == "escalation"
    try:
        runs_before = {
            run["run_id"] for run in _client.get(f"{STACK}/threads/{tid}/runs").json()
        }
        # The thread page: the escalation card is up; "Retry" decides.
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        page.get_by_role("button", name="Retry", exact=True).click()
        page.wait_for_selector("text=Decision registered:", timeout=20_000)
        # A registered decision is no longer awaiting human input: the global
        # attention list must drop the issue even though its pipeline status is
        # still ``escalated`` while the decision waits for a slot.
        attention = page.request.get(f"{DASHBOARD_URL}/api/issues?mode=attention")
        assert attention.ok, attention.text()
        attention_ids = {
            row["thread_id"] for row in attention.json().get("attention", [])
        }
        assert tid not in attention_ids, (
            "a queued decision must leave the needs-attention list"
        )
        # The decision went to the QUEUE — order 0 + the resume payload...
        values = _queue_values(_client)
        item = values.get(tid)
        assert item is not None, "Retry never wrote the decision's queue item"
        assert item.get("order") == 0, item
        assert item.get("resume") == {"action": "continue"}, item
        # ...and NO new run was created directly (the dispatcher resumes).
        runs_after = {
            run["run_id"] for run in _client.get(f"{STACK}/threads/{tid}/runs").json()
        }
        assert runs_after == runs_before, (
            "a non-terminal decision must not create a run directly"
        )
    finally:
        _teardown_paused(_client, stack, tid)


def test_terminal_decision_resumes_immediately_without_queueing(page, seeded, stack, _client):
    """Issue #24's terminal-decision carve-out: escalation cancel/done keep
    the IMMEDIATE stream (closing an issue must never wait behind a full
    queue). "Cancel issue" on an escalated thread creates the resume run
    right away — NO dispatcher tick happens in this test, so a run appearing
    at all proves the immediate path — writes NO queue item, and the thread
    leaves its escalation for the terminal ``cancelled`` status."""
    config = stack.put_config("it-qp-esc-terminal", [PLAN_STAGE, GATE1])
    # Arm BEFORE the start: the plan stage's agent prompt dies like a
    # crashed server -> stage_error escalation -> the run pauses at the
    # escalation decision point.
    stack.mock_fail(prompts=1)
    tid = stack.create_thread()
    stack.start(
        tid, "Terminal decision stays immediate",
        config_name=config["name"], config=config,
    )
    state = stack.state(tid)
    assert state["values"]["status"] == "escalated", state["values"].get("status")
    assert stack.interrupt_kind(tid) == "escalation"
    try:
        runs_before = {
            run["run_id"] for run in _client.get(f"{STACK}/threads/{tid}/runs").json()
        }
        # The thread page: the escalation card's cancel sequence (confirm
        # step first — no nested modals).
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        page.get_by_role("button", name="Cancel issue").click()
        page.get_by_role("button", name="Yes, cancel").click()
        # No tick in this test: the resume run MUST appear without one.
        deadline = time.time() + 90
        status = ""
        while time.time() < deadline:
            status = _thread_status(_client, tid)
            if status == "cancelled":
                break
            time.sleep(1)
        assert status == "cancelled", (
            f"the terminal decision never completed (status {status!r}) — "
            "a queued terminal decision would sit here until a tick"
        )
        # ...and the decision never touched the queue at any point (no
        # dispatcher runs in this test — a written item would still be here).
        assert tid not in _queue_values(_client), (
            "a terminal decision must never be queued — closing waits for nothing"
        )
        runs_after = {
            run["run_id"] for run in _client.get(f"{STACK}/threads/{tid}/runs").json()
        }
        assert runs_after - runs_before, (
            "no resume run was created for the terminal decision"
        )
    finally:
        _teardown_paused(_client, stack, tid)


def test_resume_row_renders_and_starts_now_resumes(page, seeded, stack, _client):
    """A DECISION item (a paused issue's queued decision — the thread
    page's decide() write: order 0 + the resume payload) renders as a
    waiting row with the "Decision: …" registered badge, and its "Resume now"
    override resumes the thread with the decision (the dispatcher's exact
    command shape) instead of starting a fresh pipeline — the graph
    consumes it and the thread leaves its pause."""
    config = stack.put_config("it-qp-resume", [PLAN_STAGE, GATE1])
    tid = _seed_paused_at_gate(
        _client, stack, "IT queuepage resume", "it-qp-resume",
        "it-qp-resume", config,
    )
    try:
        # The dashboard's decide() write, verbatim: a DECISION item at the
        # top (the plain item never existed — the thread paused on its own).
        r = _client.put(
            f"{STACK}/store/items",
            json={
                "namespace": QUEUE_NS,
                "key": tid,
                "value": {
                    "enqueued_at": "2026-01-01T00:00:09Z",
                    "order": 0,
                    "resume": {"action": "approve", "note": None},
                },
            },
        )
        assert r.status_code < 300, r.text
        r = _client.get(f"{STACK}/threads/{tid}/runs")
        runs_before = {run["run_id"] for run in r.json()}

        _goto_queue(page)
        row = page.locator(_waiting_row(tid))
        row.wait_for(timeout=20_000)
        # The decision is the row's STATUS, not an extra badge under the
        # issue title.
        assert row.locator("td.col-status").get_by_text("Decision: Approve").count() == 1
        assert row.locator("td.col-issue").get_by_text("Decision: Approve").count() == 0
        # Issue #48: the registered decision lives in EXACTLY ONE lifecycle
        # section — "Waiting in queue". The paused thread is NOT in flight
        # (it holds no slot) and NOT under "Not in queue" (its queue item
        # exists), and the old in-flight summary paragraph never renders.
        assert page.locator(
            f'section[aria-labelledby="active-heading"] '
            f'tbody tr:has(a[href="/issues/{tid}"])'
        ).count() == 0, "a registered decision's row must not render under In flight"
        assert page.locator(
            f'section[aria-labelledby="draft-heading"] '
            f'tbody tr:has(a[href="/issues/{tid}"])'
        ).count() == 0, "a registered decision's row must not render under Not in queue"
        assert page.get_by_text("waiting for a free slot").count() == 0

        # The lazy-loaded All issues table shows the same registered decision
        # rather than the underlying awaiting_gate status.
        reveal = page.get_by_role("button", name="Show all issues")
        if reveal.count():
            reveal.click()
        page.wait_for_selector("text=/All issues \\(\\d+\\)/", timeout=25_000)
        all_row = page.locator(
            f'section#all-issues tbody tr:has(a[href="/issues/{tid}"])'
        )
        all_row.wait_for(timeout=25_000)
        assert all_row.locator("td.col-status").get_by_text("Decision: Approve").count() == 1
        assert all_row.locator("td.col-status").get_by_text("waiting", exact=True).count() == 0

        # The resume-flavored override.
        row.get_by_role("button", name="Resume now").click()
        page.wait_for_selector("text=Resumed now", timeout=15_000)
        # The item is gone the moment the resume is made...
        assert tid not in _queue_keys(_client)
        # ...and a NEW run appeared carrying the decision — the graph
        # consumes it: the thread leaves its gate pause.
        new_run = None
        deadline = time.time() + 30
        while time.time() < deadline:
            r = _client.get(f"{STACK}/threads/{tid}/runs")
            assert r.status_code < 300, r.text
            fresh = [run for run in r.json() if run["run_id"] not in runs_before]
            if fresh:
                new_run = fresh[0]
                break
            time.sleep(1)
        assert new_run is not None, "Resume now never created the resume run"
        status = ""
        deadline = time.time() + 60
        while time.time() < deadline:
            status = _thread_status(_client, tid)
            if status not in ("awaiting_gate", "escalated"):
                break
            time.sleep(1)
        assert status not in ("awaiting_gate", "escalated"), (
            f"the resumed run never consumed the decision (status {status!r})"
        )
    finally:
        _teardown_paused(_client, stack, tid)


def test_malformed_queued_decision_falls_back_to_status(page, seeded, stack, _client):
    """A queue item whose ``resume`` payload cannot be parsed is NOT a
    registered decision: every /issues table must fall back to the underlying
    status badge instead of inventing (or hiding) a decision receipt."""
    tid = _seed_paused_decision(
        _client,
        "IT queuepage malformed decision",
        "it-qp-malformed",
        {"action": 42},
    )
    try:
        _goto_queue(page)
        row = page.locator(_waiting_row(tid))
        row.wait_for(timeout=20_000)
        assert row.locator("td.col-status").get_by_text("waiting", exact=True).count() == 1
        assert row.locator("td.col-status").get_by_text("Decision:").count() == 0
        assert row.locator("td.col-issue").get_by_text("Decision:").count() == 0

        reveal = page.get_by_role("button", name="Show all issues")
        if reveal.count():
            reveal.click()
        page.wait_for_selector("text=/All issues \\(\\d+\\)/", timeout=25_000)
        all_row = page.locator(
            f'section#all-issues tbody tr:has(a[href="/issues/{tid}"])'
        )
        all_row.wait_for(timeout=25_000)
        assert all_row.locator("td.col-status").get_by_text("waiting", exact=True).count() == 1
        assert all_row.locator("td.col-status").get_by_text("Decision:").count() == 0
    finally:
        _teardown_paused(_client, stack, tid)


@pytest.mark.parametrize("width", [360, 430], ids=["360px", "430px"])
def test_decision_status_badge_fits_mobile_cards(page, seeded, stack, _client, width):
    """The Status column's registered-decision badge must stay inside the
    stacked mobile card and never introduce page-level horizontal scroll, even
    for the longest decision label ("Decision: Restart pipeline")."""
    tid = _seed_paused_decision(
        _client,
        "IT queuepage decision mobile",
        "it-qp-decision-mobile",
        {"action": "restart", "note": None},
    )
    page.set_viewport_size({"width": width, "height": 844})
    try:
        _goto_queue(page)
        row = page.locator(_waiting_row(tid))
        row.wait_for(timeout=20_000)
        badge = row.locator("td.col-status").get_by_text("Decision: Restart pipeline")
        badge.wait_for(timeout=20_000)

        reveal = page.get_by_role("button", name="Show all issues")
        if reveal.count():
            reveal.click()
        page.wait_for_selector("text=/All issues \\(\\d+\\)/", timeout=25_000)
        all_row = page.locator(
            f'section#all-issues tbody tr:has(a[href="/issues/{tid}"])'
        )
        all_row.wait_for(timeout=25_000)
        all_badge = all_row.locator("td.col-status").get_by_text(
            "Decision: Restart pipeline"
        )
        all_badge.wait_for(timeout=20_000)

        scroll = page.evaluate(
            "() => ({w: document.documentElement.scrollWidth, "
            "c: document.documentElement.clientWidth})"
        )
        assert scroll["w"] <= scroll["c"] + 1, (
            f"horizontal page scroll at {width}px with a decision badge: {scroll}"
        )
        for label, target in (("waiting", row), ("all issues", all_row)):
            card = target.bounding_box()
            cell_box = target.locator("td.col-status").bounding_box()
            badge_box = target.locator(
                "td.col-status"
            ).get_by_text("Decision: Restart pipeline").bounding_box()
            assert card is not None and cell_box is not None and badge_box is not None
            assert badge_box["x"] >= card["x"] - 1, (
                f"{label} decision badge overflows the card left edge at "
                f"{width}px: {badge_box} vs {card}"
            )
            assert badge_box["x"] + badge_box["width"] <= card["x"] + card["width"] + 1, (
                f"{label} decision badge overflows the card right edge at "
                f"{width}px: {badge_box} vs {card}"
            )
            assert badge_box["x"] >= cell_box["x"] - 1, (
                f"{label} decision badge escapes its Status cell at {width}px: "
                f"{badge_box} vs {cell_box}"
            )
    finally:
        page.set_viewport_size({"width": 1280, "height": 800})
        _teardown_paused(_client, stack, tid)


def test_remove_on_a_decision_row_is_a_plain_drop(page, seeded, stack, _client):
    """Issue #24's remove contract for DECISION rows: removing a queued
    decision is a PLAIN item drop — the item leaves the queue, but the
    thread stays PAUSED at its decision point (no draft demote, no draft
    index entry): the decision card on its page is the retry path, and a
    fresh decision simply re-queues."""
    config = stack.put_config("it-qp-resume-drop", [PLAN_STAGE, GATE1])
    tid = _seed_paused_at_gate(
        _client, stack, "IT queuepage resume drop", "it-qp-resume-drop",
        "it-qp-resume-drop", config,
    )
    try:
        # The dashboard's decide() write, verbatim: a DECISION item at the
        # top (the thread paused on its own — the plain item never existed).
        r = _client.put(
            f"{STACK}/store/items",
            json={
                "namespace": QUEUE_NS,
                "key": tid,
                "value": {
                    "enqueued_at": "2026-01-01T00:00:09Z",
                    "order": 0,
                    "resume": {"action": "approve", "note": None},
                },
            },
        )
        assert r.status_code < 300, r.text
        _goto_queue(page)
        row = page.locator(_waiting_row(tid))
        row.wait_for(timeout=20_000)
        row.get_by_role(
            "button", name="Unqueue: IT queuepage resume drop"
        ).click()
        page.wait_for_selector("text=Queue item removed", timeout=15_000)
        page.wait_for_selector(_waiting_row(tid), state="detached", timeout=15_000)
        # Store truth: the item is gone, the thread STAYS paused (a demote
        # would have flipped it to draft), and no draft index entry landed.
        assert tid not in _queue_keys(_client)
        assert _thread_status(_client, tid) == "awaiting_gate", (
            "a decision row's Unqueue must not demote the paused thread"
        )
        drafts = {i["key"] for i in stack.store_search(["pipeline", "drafts"])}
        assert tid not in drafts, "a decision row's Unqueue must not index a draft"
    finally:
        _teardown_paused(_client, stack, tid)


# --------------------------------------------------------------------------
# Testing-stage additions — the issue #48 coverage audit. The contract above
# pins the GATE-paused half; these pin the rest of the changed surface: the
# ESCALATED half (placement + its row actions), the draft bulk-selection
# boundary, the in-flight selection prune against the RENDERED set, and the
# headings' counts agreeing with the rows their tables render. Same
# leftover-tolerance rule as the rest of the module: every assertion is
# scoped to the test's own thread ids (the heading-count test compares the
# heading with its own table — both sides move together with any leftover).
# --------------------------------------------------------------------------


def test_escalated_issue_moves_to_not_in_queue_with_open_decision(
    page, seeded, stack, _client
):
    """Issue #48 on the ESCALATED half of the human-waiting set: an
    escalated issue with no queue item renders under "Not in queue" (never
    "In flight", never waiting), its row offers **Open decision** instead of
    a queue action (it is not queueable until a human decides) and NO
    selection checkbox, and registering the decision moves the row to
    "Waiting in queue" with its badge — exactly one lifecycle section at
    every step."""
    config = stack.put_config("it-qp-esc48", [PLAN_STAGE, GATE1])
    # Arm BEFORE the start: the plan stage's agent prompt dies like a
    # crashed server -> stage_error escalation -> the run pauses at the
    # escalation decision point (the
    # test_escalation_decision_writes_a_queue_item_not_a_run pattern).
    stack.mock_fail(prompts=1)
    tid = stack.create_thread()
    stack.start(tid, "IT queuepage esc48", config_name=config["name"], config=config)
    state = stack.state(tid)
    assert state["values"]["status"] == "escalated", state["values"].get("status")
    try:
        _goto_queue(page)
        section = 'section[aria-labelledby="draft-heading"]'
        # Under "Not in queue"...
        row = page.locator(f'{section} tbody tr:has(a[href="/issues/{tid}"])')
        row.wait_for(timeout=20_000)
        # ...never under In flight and never in the waiting list.
        assert page.locator(
            f'section[aria-labelledby="active-heading"] a[href="/issues/{tid}"]'
        ).count() == 0, "an escalated issue must not render under In flight"
        assert page.locator(
            f'section[aria-labelledby="waiting-heading"] a[href="/issues/{tid}"]'
        ).count() == 0, "the issue has no queue item — it is not waiting"
        # The row's actions: Open decision (the decision card lives on the
        # thread page), NOT Queue now — and no checkbox: the row is not
        # queueable, so the draft bulk flow must never select it.
        assert row.get_by_role("button", name="Open decision").count() == 1
        assert row.get_by_role("button", name="Queue now").count() == 0
        assert row.locator('input[type="checkbox"]').count() == 0
        # The timing cell names the thread's updated time (the pause's last
        # touch) — the same contract the gate-paused row pins.
        assert "updated" in row.locator("td.col-timing").inner_text()
        # Open decision navigates to the thread page.
        row.get_by_role("button", name="Open decision").click()
        page.wait_for_url(f"**/issues/{tid}", timeout=20_000)
        # Back on /issues: register the decision the way the escalation
        # card's Retry does — a DECISION item (order 0 + the resume
        # payload). The thread-page flow itself is pinned by
        # test_escalation_decision_writes_a_queue_item_not_a_run; the store
        # write here isolates the LIST's projection. The row leaves "Not in
        # queue" for "Waiting in queue" — exactly one section, badge and
        # all.
        page.goto(f"{DASHBOARD_URL}/issues")
        page.wait_for_selector(
            'section[aria-labelledby="waiting-heading"]', timeout=30_000
        )
        r = _client.put(
            f"{STACK}/store/items",
            json={
                "namespace": QUEUE_NS,
                "key": tid,
                "value": {
                    "enqueued_at": "2026-01-01T00:00:09Z",
                    "order": 0,
                    "resume": {"action": "continue"},
                },
            },
        )
        assert r.status_code < 300, r.text
        waiting_row = page.locator(_waiting_row(tid))
        waiting_row.wait_for(timeout=20_000)
        assert (
            waiting_row.locator("td.col-status").get_by_text("Decision: Retry").count()
            == 1
        ), "the escalated row's registered decision must badge in Waiting in queue"
        assert page.locator(
            f'{section} a[href="/issues/{tid}"]'
        ).count() == 0, "a registered decision must leave Not in queue"
        assert page.locator(
            f'section[aria-labelledby="active-heading"] a[href="/issues/{tid}"]'
        ).count() == 0, "a registered decision's row must never render under In flight"
    finally:
        _teardown_paused(_client, stack, tid)


def test_decision_row_is_not_draft_selectable(page, seeded, stack, _client):
    """Issue #48's bulk-selection boundary in "Not in queue": only DRAFT rows
    are selectable (the bulk Queue flow) — a human-waiting decision row has
    no checkbox and keeps "Queue N" from silently skipping a selected item.
    The draft row beside it keeps its checkbox + Queue now action."""
    config = stack.put_config("it-qp-sel48", [PLAN_STAGE, GATE1])
    tid = _seed_paused_at_gate(
        _client, stack, "IT queuepage sel48", "it-qp-sel48",
        "it-qp-sel48", config,
    )
    # A draft row beside it — the draft-index shape the section renders.
    r = _client.post(
        f"{STACK}/threads",
        json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
    )
    assert r.status_code < 300, r.text
    draft_tid = r.json()["thread_id"]
    s = _client.post(
        f"{STACK}/threads/{draft_tid}/state",
        json={
            "values": {
                "title": "IT queuepage sel48 draft",
                "issue": "IT queuepage sel48 draft — seeded for the bulk-selection probe.",
                "repo": "it-qp-sel48",
                "plan": "",
                "gate": None,
                "feedback": None,
                "round": 0,
                "status": "draft",
            }
        },
    )
    assert s.status_code < 300, s.text
    d = _client.put(
        f"{STACK}/store/items",
        json={
            "namespace": ["pipeline", "drafts"],
            "key": draft_tid,
            "value": {"draft_since": "2026-01-01T00:00:08Z"},
        },
    )
    assert d.status_code < 300, d.text
    section = 'section[aria-labelledby="draft-heading"]'
    try:
        _goto_queue(page)
        decision_row = page.locator(f'{section} tbody tr:has(a[href="/issues/{tid}"])')
        decision_row.wait_for(timeout=20_000)
        draft_row = page.locator(
            f'{section} tbody tr:has(a[href="/issues/{draft_tid}"])'
        )
        draft_row.wait_for(timeout=20_000)
        # The draft row: checkbox + Queue now. The decision row: neither —
        # Open decision instead (it is not queueable).
        assert draft_row.locator('input[type="checkbox"]').count() == 1
        assert draft_row.get_by_role("button", name="Queue now").count() == 1
        assert decision_row.locator('input[type="checkbox"]').count() == 0
        assert decision_row.get_by_role("button", name="Open decision").count() == 1
        # Select-all selects exactly the DRAFT rows. The bulk bar's count
        # must equal the checkboxes rendered in the section — leftover
        # drafts from earlier modules ride on BOTH sides, so the invariant
        # is residual-proof: every selectable row is selected, and the
        # decision row can never join the selection.
        select_all = page.get_by_label("Select all drafts")
        assert not select_all.is_checked()
        select_all.check()
        bar = page.locator(f'{section} div[role="status"]')
        bar.wait_for(timeout=15_000)
        m = re.search(r"(\d+)\s+drafts?\s+selected", bar.inner_text())
        assert m, f"bulk bar text: {bar.inner_text()!r}"
        selected_n = int(m.group(1))
        checkbox_n = page.locator(f'{section} tbody input[type="checkbox"]').count()
        assert selected_n >= 1, "the seeded draft must be selectable"
        assert selected_n == checkbox_n, (
            f"select-all selected {selected_n} of {checkbox_n} selectable rows"
        )
        assert bar.get_by_role("button", name=f"Queue {selected_n}").count() == 1
        # Deselect: the bar goes away (leave no selection for the next test —
        # the page fixture is module-scoped).
        select_all.uncheck()
        page.wait_for_selector(f'{section} div[role="status"]', state="detached", timeout=15_000)
    finally:
        try:
            _client.request(
                "DELETE",
                f"{STACK}/store/items",
                json={"namespace": ["pipeline", "drafts"], "key": draft_tid},
            )
        except Exception:  # noqa: BLE001 - teardown is best effort
            pass
        try:
            _drop_thread(_client, draft_tid)
        except Exception:  # noqa: BLE001 - teardown is best effort
            pass
        _teardown_paused(_client, stack, tid)


def test_in_flight_selection_prunes_when_the_row_leaves_the_rendered_set(
    page, seeded, stack, _client
):
    """Issue #48's prune boundary: the in-flight selection is pruned against
    the RENDERED set (isInFlightStatus), not the snapshot's broad active
    list — a row that moves sections mid-selection (a working issue pausing
    at its gate) must not stay selected invisibly: the bulk bar would count
    a row no table renders.

    The transition is driven SYNTHETICALLY (the repo's display-seed pattern —
    the running_thread fixture seeds a state-only "running" thread): a REAL
    run paused at the gate makes the thread a snapshot candidate (its run
    status is "interrupted"); the state status then flips running ->
    awaiting_gate, the exact snapshot transition a live gate pause produces.
    No timing window to race: the row only renders while the state says
    running."""
    config = stack.put_config("it-qp-prune48", [PLAN_STAGE, GATE1])
    tid = _seed_paused_at_gate(
        _client, stack, "IT queuepage prune48", "it-qp-prune48",
        "it-qp-prune48", config,
    )
    section = 'section[aria-labelledby="active-heading"]'
    bar_sel = f'{section} div[role="status"]'
    try:
        _goto_queue(page)
        # Baseline: gate-paused (state awaiting_gate) -> "Not in queue".
        page.locator(
            f'section[aria-labelledby="draft-heading"] a[href="/issues/{tid}"]'
        ).first.wait_for(timeout=20_000)
        # Flip the state to "running": the thread stays a candidate (its run
        # is interrupted) but now renders under In flight.
        s = _client.post(
            f"{STACK}/threads/{tid}/state",
            json={"values": {"status": "running"}},
        )
        assert s.status_code < 300, s.text
        row = page.locator(f'{section} tbody tr:has(a[href="/issues/{tid}"])')
        row.wait_for(timeout=30_000)  # the next poll (<=10s) renders it
        # Select it while it renders in flight — the bulk bar shows.
        row.locator('input[type="checkbox"]').check()
        bar = page.locator(bar_sel)
        bar.wait_for(timeout=15_000)
        assert "1 issue selected" in bar.inner_text(), bar.inner_text()
        # Flip back to "awaiting_gate": the row leaves the RENDERED set —
        # the next poll must prune the selection (the bar disappears) and
        # the row must land under "Not in queue". A prune against the broad
        # active list would keep the invisible selection: the bar would
        # linger counting a row no table renders.
        s = _client.post(
            f"{STACK}/threads/{tid}/state",
            json={"values": {"status": "awaiting_gate"}},
        )
        assert s.status_code < 300, s.text
        page.wait_for_selector(bar_sel, state="detached", timeout=30_000)
        page.locator(
            f'section[aria-labelledby="draft-heading"] a[href="/issues/{tid}"]'
        ).first.wait_for(timeout=20_000)
        assert page.locator(f'{section} a[href="/issues/{tid}"]').count() == 0
    finally:
        _teardown_paused(_client, stack, tid)


def test_section_heading_counts_match_rendered_rows(page, seeded):
    """The headings' counts come from the SAME derived sets the tables
    render (issue #48): "In flight (N)" counts the isInFlightStatus rows —
    not the snapshot's broad active list — and "Not in queue (N)" counts
    drafts PLUS the unqueued human-waiting rows. A heading that disagrees
    with its own table is a visible bug; on this quiet stack (no resident
    worker, no writes during the test) the two DOM reads cannot drift."""
    _goto_queue(page)
    heading = page.locator("#active-heading").inner_text()
    m = re.search(r"In flight \((\d+)\)", heading)
    assert m, f"in-flight heading text: {heading!r}"
    n = int(m.group(1))
    rows = page.locator('section[aria-labelledby="active-heading"] tbody tr').count()
    if n == 0:
        assert rows == 0, heading
        assert page.locator("text=Nothing is running").count() >= 1, (
            f"the empty in-flight section renders no empty state: {heading!r}"
        )
    else:
        assert rows == n, f"{heading!r} but the table renders {rows} rows"
    heading2 = page.locator("#draft-heading").inner_text()
    m2 = re.search(r"Not in queue \((\d+)\)", heading2)
    assert m2, f"not-in-queue heading text: {heading2!r}"
    n2 = int(m2.group(1))
    rows2 = page.locator('section[aria-labelledby="draft-heading"] tbody tr').count()
    if n2 == 0:
        assert rows2 == 0, heading2
        assert page.locator("text=No drafts or pending decisions").count() >= 1, (
            f"the empty not-in-queue section renders no empty state: {heading2!r}"
        )
    else:
        assert rows2 == n2, f"{heading2!r} but the table renders {rows2} rows"


def test_stale_draft_index_entry_loses_to_the_decision_row(page, seeded, stack, _client):
    """Issue #48's one-row-per-thread rule: a draft-index item whose thread
    already paused mid-pipeline (the index lags the state until the worker's
    next reconcile sweep) must NOT double-place the issue — the section
    renders the DECISION row (Open decision, no checkbox, the thread's
    updated time), never a draft row beside it."""
    config = stack.put_config("it-qp-stale48", [PLAN_STAGE, GATE1])
    tid = _seed_paused_at_gate(
        _client, stack, "IT queuepage stale48", "it-qp-stale48",
        "it-qp-stale48", config,
    )
    # The stale draft-index item — a production shape only between the
    # pause and the worker's next reconcile sweep (the sweep prunes it;
    # the IT stack runs no resident worker, so it persists here).
    d = _client.put(
        f"{STACK}/store/items",
        json={
            "namespace": ["pipeline", "drafts"],
            "key": tid,
            "value": {"draft_since": "2026-01-01T00:00:07Z"},
        },
    )
    assert d.status_code < 300, d.text
    section = 'section[aria-labelledby="draft-heading"]'
    try:
        _goto_queue(page)
        rows = page.locator(f'{section} tbody tr:has(a[href="/issues/{tid}"])')
        rows.first.wait_for(timeout=20_000)
        assert rows.count() == 1, (
            f"the stale draft item double-placed the issue: {rows.count()} rows"
        )
        row = rows.first
        # The rendered row is the DECISION form, not the draft form.
        assert row.get_by_role("button", name="Open decision").count() == 1
        assert row.get_by_role("button", name="Queue now").count() == 0
        assert row.locator('input[type="checkbox"]').count() == 0
        assert "updated" in row.locator("td.col-timing").inner_text()
    finally:
        try:
            _client.request(
                "DELETE",
                f"{STACK}/store/items",
                json={"namespace": ["pipeline", "drafts"], "key": tid},
            )
        except Exception:  # noqa: BLE001 - teardown is best effort
            pass
        _teardown_paused(_client, stack, tid)
