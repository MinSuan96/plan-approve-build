"""LIVE integration tests — consolidation wiring probes for /issues.

The per-concern modules (test_dashboard_queue_page, test_dashboard_draft_section,
test_dashboard_issue_rows, ...) pin each moved section on its own. These probes
cover the seams ONLY a running consolidated page exposes — the wiring between
the moved queue controls and the issue list around them:

- the ``onQueueMutation`` callback: a queue mutation (per-row Remove) refreshes
  the issue list IMMEDIATELY, so the removed issue lands under "Not in queue"
  on the SAME page — no reload, and faster than the 10 s poll (the wiring the
  consolidation added: the queue hook and the issues list are independent
  pollers that must still agree);
- the header's "Start next now" (moved with the queue header): it targets the
  QUEUE HEAD regardless of the toolbar filters — the oldest enqueued_at starts,
  the queue item goes, the run is created immediately;
- the "Not in queue" empty-state bodies are mutually exclusive in BOTH
  filtered-empty shapes: the generic "No drafts match your filters." card
  (status all + non-matching search) and the "No drafts on this page"
  EmptyState (status draft + non-matching search) — each renders ALONE, never
  stacked with the status hint or each other;
- the consolidated page at 360 px with a draft AND a queued row: no horizontal
  page scroll (AGENTS.md mobile rule — the draft table is a NEW stacked table,
  untested at phone width by the per-section modules);
- the rendered shell nav offers no separate Queue entry (the consolidation's
  navigation change, in the live DOM — the static pin in
  tests/test_dashboard_issue_pipeline_label.py cannot see the render);
- ERROR ISOLATION between the page's two independent pollers: a failed
  /api/queue fetch must not wipe the issue list (draft + All issues rows),
  and a failed /api/issues fetch must not wipe the queue sections — each
  poller's failure shows its OWN error banner while the other side keeps
  rendering (the consolidation merged two pages' fetchers into one tree);
- the two SELECTION SETS stay independent: the All issues table's selection
  drives bulk DELETE, the waiting table's drives bulk REMOVE — checking one
  never touches the other's rows or bulk bar (two pages' multi-select state
  merged into one component tree);
- the moved queue header's summary line ("N waiting · X/Y slots used ·
  concurrency Z") renders on /issues;
- the shared toolbar NEVER hides the Needs-attention cards: a status choice
  plus a non-matching search filters every lifecycle section while the
  attention card stays (urgent items are never hidden by a filter choice —
  the plan's contract for the single toolbar).

Boot the stack per :mod:`tests.live.conftest` (Postgres 5433, mock OpenCode
4100, Aegra 2097), THEN the dashboard from THIS checkout, pointed at the SAME
stack::

    cd dashboard
    $env:AEGRA_URL="http://127.0.0.1:2097"; $env:DASHBOARD_PASSWORD="<pw>"
    npm run dev -- --port 3123

Run with the live gate open::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run --with playwright pytest tests/live -q
"""

from __future__ import annotations

import os
import re
import time

import httpx
import pytest

from tests.live.conftest import STACK_URL as STACK, dashboard_gate  # noqa: E402

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

QUEUE_NS = ["pipeline", "queue"]

# Unique titles + repos: every assertion lands on the RIGHT thread even with
# leftover stack state from earlier live modules. enqueued_at dates are
# STAGGERED so FIFO position is deterministic even against leftovers: the
# head seed (zeta, 2020) is strictly older than every other seed here (and
# than the 2026 dates the other modules leave behind) — the FIFO comparator
# tie-breaks on thread id, so equal dates would make the head a coin flip.
DRAFT_TITLE = "IT consolidation delta"
DRAFT_REPO = "it-cons-delta"
QUEUED_TITLE = "IT consolidation epsilon"
QUEUED_REPO = "it-cons-epsilon"
QUEUED_ENQUEUED_AT = "2021-01-01T00:00:00Z"
HEAD_TITLE = "IT consolidation zeta"
HEAD_REPO = "it-cons-zeta"
HEAD_ENQUEUED_AT = "2020-01-01T00:00:00Z"

NO_MATCH_SEARCH = "zzz-no-match-xyz"

PLAN_STAGE = {"id": "plan", "kind": "plan"}
GATE1 = {"id": "gate1", "kind": "gate"}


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


def _seed_thread(
    client: httpx.Client,
    title: str,
    repo: str,
    status: str,
    *,
    queued: bool,
    enqueued_at: str = QUEUED_ENQUEUED_AT,
) -> str:
    """One pipeline thread in the seeded shape (state values + a queue item
    for the queued one) — the same writes the dashboard's own flows make."""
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
                "issue": f"{title} — seeded for the consolidation probes.",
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
        q = client.put(
            f"{STACK}/store/items",
            json={
                "namespace": QUEUE_NS,
                "key": tid,
                "value": {"enqueued_at": enqueued_at},
            },
        )
        assert q.status_code < 300, f"queue item write failed: {q.status_code} {r.text}"
    return tid


def _drop_thread(client: httpx.Client, tid: str) -> None:
    """Thread teardown: cancel live runs first (a run can block the delete),
    then delete and ASSERT it landed (a leaked thread would poison the
    modules that follow)."""
    rr = client.get(f"{STACK}/threads/{tid}/runs")
    if rr.status_code < 300:
        for run in rr.json():
            client.post(f"{STACK}/threads/{tid}/runs/{run['run_id']}/cancel")
        time.sleep(1)
    r = client.delete(f"{STACK}/threads/{tid}")
    assert r.status_code < 300, f"thread delete failed: {r.status_code} {r.text}"


def _drop_queue_item(client: httpx.Client, tid: str) -> None:
    try:
        client.request(
            "DELETE", f"{STACK}/store/items",
            json={"namespace": QUEUE_NS, "key": tid},
        )
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


def _thread_status(client: httpx.Client, tid: str) -> str:
    r = client.get(f"{STACK}/threads/{tid}/state")
    assert r.status_code < 300, r.text
    return ((r.json().get("values") or {}).get("status")) or ""


@pytest.fixture(scope="module")
def seeded(_client: httpx.Client) -> dict:
    """One DRAFT + one QUEUED thread for the section probes. Teardown removes
    the threads and the queue item."""
    ids: dict[str, str] = {}
    try:
        ids["draft"] = _seed_thread(
            _client, DRAFT_TITLE, DRAFT_REPO, "draft", queued=False
        )
        ids["queued"] = _seed_thread(
            _client, QUEUED_TITLE, QUEUED_REPO, "queued", queued=True
        )
        yield ids
    finally:
        for tid in ids.values():
            _drop_queue_item(_client, tid)
            try:
                _drop_thread(_client, tid)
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
    page.wait_for_selector(
        "text=/All issues \\(\\d+\\)/", timeout=30_000
    )


def _clear_filters(page) -> None:
    """Click the single toolbar's Clear filters (scoped — lifecycle sections
    render their own "Clear filters" buttons while filtered-empty)."""
    page.locator('search[aria-label="Filter issues"]').get_by_role(
        "button", name="Clear filters"
    ).click()


# --------------------------------------------------------------------------
# Probe 1: the onQueueMutation seam — a queue mutation refreshes the issue
# list immediately, so the removed issue lands under "Not in queue" on the
# SAME page (no reload; faster than the 10 s poll).
# --------------------------------------------------------------------------


def test_remove_refreshes_draft_section_without_reload(page, seeded, _client):
    """Remove (waiting -> draft) must surface in the "Not in queue" section of
    the SAME page view: the queue hook's onQueueMutation callback refreshes
    the issue list. The two pollers are independent (queue 10 s, issues 10 s) —
    without the callback the demoted issue would only reappear after the next
    issues poll, if at all. The probe's 5 s window is tighter than the 10 s
    poll: a pass proves the callback fired, not a lucky poll."""
    tid = _seed_thread(
        _client, "IT consolidation gamma", "it-cons-gamma", "queued", queued=True
    )
    try:
        _goto_issues(page)
        row = page.locator(_waiting_row(tid))
        row.wait_for(timeout=20_000)
        row.get_by_role("button", name=f"Remove from queue: IT consolidation gamma").click()
        page.wait_for_selector("text=Unqueued", timeout=15_000)
        # The row left the waiting list (the queue hook's snapshot refresh
        # landed — the toast fires BEFORE the refresh, so wait it out) ...
        page.locator(_waiting_row(tid)).wait_for(state="detached", timeout=10_000)
        # ... and IMMEDIATELY appeared under "Not in queue" — same page, no
        # reload, within a 5 s window (tighter than the 10 s issues poll: a
        # pass proves the callback fired, not a lucky poll).
        draft_row = page.locator(_draft_row(tid))
        draft_row.wait_for(timeout=5_000)
        assert draft_row.count() == 1
        # Store truth: back to draft, queue item gone.
        assert _thread_status(_client, tid) == "draft"
    finally:
        _drop_queue_item(_client, tid)
        try:
            _drop_thread(_client, tid)
        except Exception:  # noqa: BLE001 - teardown is best effort
            pass


# --------------------------------------------------------------------------
# Probe 2: the header's "Start next now" (moved with the queue header) starts
# the QUEUE HEAD — the oldest enqueued_at — bypassing the queue.
# --------------------------------------------------------------------------


def test_start_next_now_header_button_starts_queue_head(
    page, seeded, stack, _client
):
    """The header button targets ``items[0]`` — the head of the unfiltered
    snapshot, regardless of the toolbar filters. The seed's 2020 enqueued_at
    is older than anything the other modules leave behind, so the head is
    deterministically the seeded row: clicking starts IT (run created
    immediately with the Start-button body, queue item gone) and the real
    pipeline pauses at its gate — the slot-holding state."""
    config = stack.put_config("it-cons-startnow", [PLAN_STAGE, GATE1])
    tid = _seed_thread(
        _client, HEAD_TITLE, HEAD_REPO, "queued", queued=True,
        enqueued_at=HEAD_ENQUEUED_AT,
    )
    stack.store_put(
        ["pipeline", "pins"], tid, {"name": config["name"], "config": config}
    )
    try:
        _goto_issues(page)
        row = page.locator(_waiting_row(tid))
        row.wait_for(timeout=20_000)
        # The seed is the head: position 1 in the live snapshot (the button
        # targets items[0], not the filtered/visible rows).
        snapshot = page.request.get(f"{DASHBOARD_URL}/api/queue").json()
        head = snapshot["items"][0]
        assert head["thread_id"] == tid, (
            f"the 2020-enqueued seed is not the queue head: {head}"
        )
        page.get_by_role("button", name="Start next now").click()
        page.wait_for_selector("text=Started now", timeout=15_000)
        # The run exists with the Start button's body; the queue item is gone
        # the moment the start is made.
        deadline = time.time() + 30
        runs: list = []
        while time.time() < deadline:
            r = _client.get(f"{STACK}/threads/{tid}/runs")
            assert r.status_code < 300, r.text
            runs = r.json()
            if runs:
                break
            time.sleep(1)
        assert runs, f"no run appeared on {tid} within 30s"
        assert runs[0]["input"] == {"status": "planning"}, runs[0]["input"]
        _drop_queue_item(_client, tid)
        keys = {
            i["key"]
            for i in _client.post(
                f"{STACK}/store/items/search",
                json={"namespace_prefix": QUEUE_NS, "limit": 500},
            ).json().get("items", [])
        }
        assert tid not in keys
        # The run executes the real pipeline (mock OpenCode) and pauses at
        # the gate — the slot-holding state. The plan node commits
        # status=awaiting_gate BEFORE the gate node records its interrupt
        # (a sub-second window; the run flips to "interrupted" only when the
        # interrupt lands), so wait for the INTERRUPT itself — breaking on
        # the status alone races that window and reads an empty interrupts.
        deadline = time.time() + 90
        state: dict = {}
        interrupts: list = []
        while time.time() < deadline:
            r = _client.get(f"{STACK}/threads/{tid}/state")
            assert r.status_code < 300, r.text
            state = r.json()
            interrupts = state.get("interrupts") or []
            if interrupts:
                break
            if (state.get("values") or {}).get("status") in ("done", "cancelled"):
                break  # terminal without an interrupt — the assert reports it
            time.sleep(0.5)
        else:
            pytest.fail(f"run never paused: last state {state}")
        assert state["values"]["status"] == "awaiting_gate"
        assert interrupts, f"the run paused without an interrupt: {state}"
        assert (interrupts[0].get("value") or {}).get("kind") == "gate1"
    finally:
        # Free the slot, then tear the thread down (best effort).
        _client.post(
            f"{STACK}/threads/{tid}/state",
            json={"values": {"status": "cancelled"}},
        )
        try:
            _drop_thread(_client, tid)
        except Exception:  # noqa: BLE001 - teardown is best effort
            pass
        _client.request(
            "DELETE", f"{STACK}/store/items",
            json={"namespace": ["pipeline", "pins"], "key": tid},
        )


# --------------------------------------------------------------------------
# Probe 3: the "Not in queue" empty-state bodies are mutually exclusive in
# BOTH filtered-empty shapes (the implement stage's dedupe fix).
# --------------------------------------------------------------------------


def test_draft_empty_states_render_exactly_one_body(page, seeded):
    """Three shapes, one body each — never stacked:

    - status all + non-matching search -> the generic "No drafts match your
      filters." card (with its Clear filters);
    - status draft + non-matching search -> the "No drafts on this page"
      EmptyState (the search, not the status, empties the slice);
    - status non-draft (done) -> the "Not in queue only contains drafts"
      hint (pinned by the draft-section module; re-asserted here as the third
      exclusive body).

    The generic card must NOT fire under the status hint and vice versa —
    two explanations / two Clear-filters buttons was the bug the fix closed."""
    draft_tid = seeded["draft"]
    section = 'section[aria-labelledby="draft-heading"]'
    _goto_issues(page)
    # Baseline: the draft row is listed (the section is populated).
    page.locator(_draft_row(draft_tid)).wait_for(timeout=20_000)

    # Shape 1: status all + non-matching search -> ONLY the generic card.
    page.fill("#issue-search", NO_MATCH_SEARCH)
    page.wait_for_timeout(300)  # live client-side filter
    generic = page.locator(f'{section} >> text=No drafts match your filters.')
    generic.wait_for(timeout=10_000)
    assert page.locator(f'{section} >> text=Not in queue only contains drafts').count() == 0, (
        "the status hint stacked under the generic filter card"
    )
    assert page.locator(f'{section} >> text=No drafts on this page').count() == 0, (
        "the no-drafts EmptyState stacked under the generic filter card"
    )

    # Shape 2: status draft + non-matching search -> ONLY the EmptyState
    # (the search empties the slice; the status filter itself matches).
    page.select_option("#status-filter", "draft")
    page.wait_for_timeout(300)
    empty = page.locator(f'{section} >> text=No drafts on this page')
    empty.wait_for(timeout=10_000)
    assert page.locator(f'{section} >> text=No drafts match your filters.').count() == 0, (
        "the generic filter card stacked under the draft-status EmptyState"
    )
    assert page.locator(f'{section} >> text=Not in queue only contains drafts').count() == 0, (
        "the status hint fired under the draft filter (it IS the draft filter)"
    )
    # The EmptyState points at the creation path.
    assert page.locator(f'{section} a[href="/issues/new"]').count() == 1

    # Shape 3: status done -> ONLY the status hint (the third exclusive body).
    page.fill("#issue-search", "")
    page.select_option("#status-filter", "done")
    page.wait_for_timeout(300)
    page.wait_for_selector(
        f'{section} >> text=Not in queue only contains drafts', timeout=10_000
    )
    assert page.locator(f'{section} >> text=No drafts match your filters.').count() == 0
    assert page.locator(f'{section} >> text=No drafts on this page').count() == 0

    # Clear restores the populated section.
    _clear_filters(page)
    page.wait_for_timeout(300)
    assert page.locator(_draft_row(draft_tid)).count() == 1


# --------------------------------------------------------------------------
# Probe 4: the consolidated page at 360 px with a draft AND a queued row —
# the draft table is a NEW stacked table, untested at phone width by the
# per-section modules.
# --------------------------------------------------------------------------


def test_mobile_360_consolidated_page_no_hscroll(page, seeded):
    """AGENTS.md mobile rule at 360 px: the page never scrolls sideways with
    ALL lifecycle sections populated (draft + waiting rows present at once —
    the queue module's mobile test runs with waiting rows only)."""
    page.set_viewport_size({"width": 360, "height": 844})
    try:
        _goto_issues(page)
        # Both populated sections must have rendered their rows before the
        # scroll measurement (a loading table is not the mobile layout).
        page.locator(_draft_row(seeded["draft"])).wait_for(timeout=20_000)
        page.wait_for_selector(_waiting_row(seeded["queued"]), timeout=20_000)
        scroll = page.evaluate(
            "() => ({w: document.documentElement.scrollWidth, "
            "c: document.documentElement.clientWidth})"
        )
        assert scroll["w"] <= scroll["c"] + 1, f"horizontal page scroll: {scroll}"
    finally:
        page.set_viewport_size({"width": 1280, "height": 800})


# --------------------------------------------------------------------------
# Probe 5: the rendered shell nav — the consolidation removed the separate
# Queue entry (the static pin cannot see the render).
# --------------------------------------------------------------------------


def test_nav_offers_no_queue_entry(page):
    """The live DOM's nav lists Issues / Pipeline / Settings only — no /queue
    link anywhere in the shell (the queue is a section of /issues now)."""
    _goto_issues(page)
    nav = page.locator('nav[aria-label="Main"]')
    assert nav.count() == 1
    assert nav.locator('a[href="/queue"]').count() == 0, (
        "the nav still offers a separate Queue entry"
    )
    labels = nav.locator("a").evaluate_all("els => els.map(e => e.textContent.trim())")
    assert labels == ["Issues", "Pipeline", "Settings"], f"unexpected nav: {labels}"
    # And the whole page carries no /queue link (the queue sections link to
    # thread pages, never back to a /queue route).
    assert page.locator('a[href="/queue"]').count() == 0


# --------------------------------------------------------------------------
# Probe 6/7: ERROR ISOLATION — the consolidated page runs TWO independent
# pollers (the issue list in the page component, the queue hook in
# issue-queue.tsx). A fetch failure on one side must not wipe the other
# side's sections: each shows its OWN error banner while the healthy side
# keeps rendering. The failures are seeded with Playwright route
# interception (test-side only — no product code changes); the window
# focus event triggers both pollers' refresh deterministically (both
# register a focus listener) instead of waiting for the 10 s tick.
# --------------------------------------------------------------------------


def _fail_api(page, glob: str) -> None:
    """Route every dashboard API call matching ``glob`` to a 500."""
    page.route(
        glob,
        lambda route: route.fulfill(
            status=500,
            headers={"content-type": "application/json"},
            body='{"error": "seeded failure (test)"}',
        ),
    )


def _unfail_api(page, glob: str) -> None:
    page.unroute(glob)


def _dispatch_focus(page) -> None:
    page.evaluate("() => window.dispatchEvent(new Event('focus'))")


QUEUE_ERR = 'p[role="alert"]'
QUEUE_ERR_TEXT = "is the Aegra server running?"


def test_queue_fetch_failure_keeps_the_issue_list(page, seeded):
    """A failed /api/queue fetch shows the queue's own error banner but
    does NOT wipe the issue list: the draft row, the All issues row and
    the waiting section (last good snapshot) keep rendering. The next
    successful refresh clears the banner."""
    tid_q, tid_d = seeded["queued"], seeded["draft"]
    _goto_issues(page)
    page.locator(_waiting_row(tid_q)).wait_for(timeout=20_000)
    page.locator(_draft_row(tid_d)).wait_for(timeout=20_000)

    _fail_api(page, "**/api/queue")
    try:
        _dispatch_focus(page)
        # The queue poller's own error banner appears ...
        page.locator(QUEUE_ERR, has_text=QUEUE_ERR_TEXT).first.wait_for(timeout=15_000)
        # ... while the issue list stays intact and the waiting section
        # keeps its last-good snapshot.
        assert page.locator(_draft_row(tid_d)).count() == 1
        assert page.locator(_all_issues_row(tid_q)).count() == 1
        assert page.locator('section[aria-labelledby="waiting-heading"]').count() == 1
        assert page.locator(_waiting_row(tid_q)).count() == 1
    finally:
        _unfail_api(page, "**/api/queue")
    # Recovery: the next focus refresh succeeds and clears the banner.
    _dispatch_focus(page)
    page.locator(QUEUE_ERR, has_text=QUEUE_ERR_TEXT).first.wait_for(
        state="detached", timeout=15_000
    )


def test_issues_fetch_failure_keeps_the_queue_sections(page, seeded):
    """The mirror: a failed /api/issues fetch (seeded BEFORE the page's
    first fetch, so the mount fetch fails) shows the issues' own error
    banner but does NOT wipe the queue sections — the queue poller is
    independent and its waiting row renders from its own healthy
    snapshot. Recovery: the All issues list comes back on the next
    successful refresh."""
    tid_q = seeded["queued"]
    _fail_api(page, "**/api/issues**")
    try:
        page.goto(f"{DASHBOARD_URL}/issues")
        # The queue poller is healthy: its section renders the waiting row ...
        page.wait_for_selector(_waiting_row(tid_q), timeout=30_000)
        # ... while the issues fetch shows its own error banner.
        page.locator(QUEUE_ERR, has_text=QUEUE_ERR_TEXT).first.wait_for(timeout=15_000)
        assert page.locator('section[aria-labelledby="waiting-heading"]').count() == 1
    finally:
        _unfail_api(page, "**/api/issues**")
    # Recovery: the next focus refresh succeeds — the All issues list returns.
    _dispatch_focus(page)
    page.locator(_all_issues_row(tid_q)).wait_for(timeout=20_000)


# --------------------------------------------------------------------------
# Probe 8: the two SELECTION SETS stay independent — the All issues table's
# selection drives bulk DELETE, the waiting table's drives bulk REMOVE.
# Checking one select-all never touches the other's rows or bulk bar.
# --------------------------------------------------------------------------


def test_selection_sets_are_independent(page, seeded):
    _goto_issues(page)
    issues_all = page.locator(
        'section[aria-labelledby="all-issues-heading"] '
        'input[aria-label="Select all issues"]'
    )
    waiting_all = page.locator(
        'section[aria-labelledby="waiting-heading"] '
        'input[aria-label="Select all queued issues"]'
    )
    issues_all.wait_for(timeout=20_000)
    waiting_all.wait_for(timeout=20_000)

    delete_btn = page.get_by_role("button", name=re.compile(r"^Delete \d+$"))
    remove_btn = page.get_by_role(
        "button", name=re.compile(r"^Remove \d+ from queue$")
    )
    issues_bar = page.locator(
        'section[aria-labelledby="all-issues-heading"] div[role="status"]'
    ).filter(has=delete_btn)
    queue_bar = page.locator(
        'section[aria-labelledby="waiting-heading"] div[role="status"]'
    ).filter(has=remove_btn)

    # Baseline: no selection, no bulk bars.
    assert issues_bar.count() == 0
    assert queue_bar.count() == 0

    # Select ALL ISSUES only -> the DELETE bar, and ONLY the issues rows
    # are checked.
    issues_all.check()
    delete_btn.first.wait_for(timeout=10_000)
    assert issues_bar.count() == 1
    assert queue_bar.count() == 0
    issues_checked = page.locator(
        'section[aria-labelledby="all-issues-heading"] '
        'tbody input[type="checkbox"]:checked'
    )
    issues_rows = page.locator(
        'section[aria-labelledby="all-issues-heading"] tbody tr'
    )
    assert issues_checked.count() == issues_rows.count()
    waiting_checked = page.locator(
        'section[aria-labelledby="waiting-heading"] '
        'tbody input[type="checkbox"]:checked'
    )
    assert (
        waiting_checked.count() == 0
    ), "the issues select-all leaked into the queue selection"

    # Select ALL QUEUED too -> BOTH bars are up; each table's rows are
    # checked within its own table only.
    waiting_all.check()
    remove_btn.first.wait_for(timeout=10_000)
    assert (
        issues_bar.count() == 1
    ), "the queue select-all wiped the issues selection"
    assert queue_bar.count() == 1
    waiting_rows = page.locator(
        'section[aria-labelledby="waiting-heading"] tbody tr'
    )
    assert waiting_checked.count() == waiting_rows.count()

    # Clearing the DELETE bar leaves the QUEUE selection untouched ...
    issues_bar.get_by_role("button", name="Clear").click()
    issues_bar.first.wait_for(state="detached", timeout=10_000)
    assert issues_bar.count() == 0
    assert queue_bar.count() == 1
    assert waiting_checked.count() > 0
    # ... and clearing the queue bar too returns to the baseline.
    queue_bar.get_by_role("button", name="Clear").click()
    queue_bar.first.wait_for(state="detached", timeout=10_000)
    assert queue_bar.count() == 0


# --------------------------------------------------------------------------
# Probe 9: the queue header moved WITH its controls — its summary line
# ("N waiting · X/Y slots used · concurrency Z") renders on /issues.
# --------------------------------------------------------------------------


def test_queue_header_summary_renders_on_the_issues_page(page, seeded):
    _goto_issues(page)
    summary = page.locator(
        "p",
        has_text=re.compile(
            r"\d+ waiting · \d+/\d+ slots used · concurrency \d+"
        ),
    )
    assert summary.count() == 1


# --------------------------------------------------------------------------
# Probe 10: the shared toolbar NEVER hides the Needs-attention cards — the
# toolbar applies to the lifecycle sections only, so urgent items are never
# hidden by a draft/queued/repo/search choice (the plan's contract for the
# single toolbar).
# --------------------------------------------------------------------------


def test_filters_never_hide_the_attention_cards(page, seeded, _client):
    tid = _seed_thread(
        _client,
        "IT consolidation attention",
        "it-cons-attention",
        "awaiting_gate",
        queued=False,
    )
    try:
        _goto_issues(page)
        card = page.locator(
            f'section[aria-labelledby="attention-heading"] a[href="/issues/{tid}"]'
        )
        card.wait_for(timeout=25_000)
        # A status choice that excludes the thread (done) PLUS a
        # non-matching search: every lifecycle section filters down, the
        # attention card stays.
        page.select_option("#status-filter", "done")
        page.fill("#issue-search", NO_MATCH_SEARCH)
        page.wait_for_timeout(300)
        assert (
            page.locator(_draft_row(seeded["draft"])).count() == 0
        ), "the draft section did not filter (probe premise broken)"
        assert card.count() == 1, "the toolbar hid a needs-attention card"
        _clear_filters(page)
        page.wait_for_timeout(300)
        assert card.count() == 1
    finally:
        try:
            _drop_thread(_client, tid)
        except Exception:  # noqa: BLE001 - teardown is best effort
            pass