"""LIVE integration tests — issue: "stop a queued issue, edit a draft, recolour Start now".

What only a RUNNING system proves (the changed surface is dashboard CLIENT
code driving the real Aegra API — the unit suite cannot see any of it):

- the Stop button's DEQUEUE sequence (guard -> demote to draft -> delete the
  queue item -> race-check runs) unqueues a QUEUED issue back to draft, the
  queue item goes with it, no run exists — and the issue can be re-queued
  (Start again) afterwards;
- the self-heal claim ``dequeueThread``'s best-effort delete relies on: with
  the queue-item delete LOST, the REAL ``QueueWorker.tick()`` prunes the
  stale item on its next pass and never starts the demoted thread;
- the draft edit page's SAVE-IN-PLACE sequence: re-pin the config (so a
  pipeline change takes effect) + save the edited fields WITHOUT touching
  ``status`` — the issue stays a draft, nothing runs, no mock activity;
- the browser flows end to end (Playwright, same gate as
  ``test_dashboard_issue_rows``): the draft banner's Edit button opens the
  prefilled editor with draft copy ("Save changes"); saving updates the
  draft and re-pins the config; the queued banner carries Stop + the
  RECOLOURED "Start now" (success palette — visually distinct from the
  draft banner's accent Start); Stop returns the issue to draft and removes
  the queue item; "Start now" still starts the run after the recolour; the
  queued banner says the issue won't start while the queue is STOPPED
  (``queue_paused``) and reverts on resume; the
  edit guard refuses an issue that left draft while the form was open; and
  the queued banner stays mobile-friendly at 360 px (AGENTS.md).

Boot the stack per :mod:`tests.live.conftest` (isolated Postgres, mock
OpenCode, ``aegra serve``), THEN the dashboard from the checkout under test
pointed at the SAME stack::

    cd dashboard
    $env:AEGRA_URL="http://127.0.0.1:2097"; $env:DASHBOARD_PASSWORD="<pw>"
    npm run dev -- --port 3123

Run with the live gate open (env knobs per conftest/module docstring)::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run --with playwright pytest tests/live -q

The HTTP-only tests below need just the stack + mock (no dashboard, no
playwright); the browser tests SKIP without playwright,
``PAB_DASHBOARD_PASSWORD``, or a reachable dashboard — the unit suite stays
server-free and browser-free by design.
"""

from __future__ import annotations

import asyncio
import os
import time

import httpx
import pytest

from plan_approve_build.queue_worker import QueueWorker
from tests.live.conftest import MOCK_URL as MOCK
from tests.live.conftest import STACK_URL as STACK
from tests.live.conftest import dashboard_gate

QUEUE_NS = ["pipeline", "queue"]
META_NS = ["pipeline", "meta"]
PINS_NS = ["pipeline", "pins"]
CONFIGS_NS = ["pipeline", "configs"]

PLAN_STAGE = {"id": "plan", "kind": "plan"}
GATE1 = {"id": "gate1", "kind": "gate"}

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")


# --------------------------------------------------------------------------
# helpers (HTTP level — replay the dashboard's exact call sequences)
# --------------------------------------------------------------------------


def _drain(client: httpx.Client) -> None:
    """Clean slate (the isolation rule from test_queue_live): delete every
    pipeline thread, every queue item, and the concurrency setting — the
    self-heal tick test counts free slots globally."""
    r = client.post(
        f"{STACK}/threads/search",
        json={"metadata": {"graph": "pipeline"}, "limit": 1000},
    )
    assert r.status_code < 300, f"thread search failed: {r.status_code} {r.text}"
    for t in r.json():
        tid = t["thread_id"]
        r = client.delete(f"{STACK}/threads/{tid}")
        if r.status_code >= 400:
            rr = client.get(f"{STACK}/threads/{tid}/runs")
            for run in (rr.json() if rr.status_code < 300 else []):
                client.post(f"{STACK}/threads/{tid}/runs/{run['run_id']}/cancel")
            time.sleep(1)
            r = client.delete(f"{STACK}/threads/{tid}")
        assert r.status_code < 300, f"thread delete failed: {r.status_code} {r.text}"
    for item in _queue_items(client):
        client.request(
            "DELETE",
            f"{STACK}/store/items",
            json={"namespace": item["namespace"], "key": item["key"]},
        )
    client.request(
        "DELETE",
        f"{STACK}/store/items",
        json={"namespace": META_NS, "key": "queue_concurrency"},
    )


def _seed_draft(stack, tag: str, *, issue: str | None = None, config: str | None = "it-stop-edit-a") -> str:
    """A drafted issue in the new-issue flow's shape: thread (graph +
    graph_id metadata) + config pin + draft state write. The pin is the
    NAME-only shape ``pinIssueConfig`` writes with no model override."""
    if config is not None:
        stack.put_config(config, [PLAN_STAGE, GATE1])
    r = stack.client.post(
        f"{STACK}/threads",
        json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
    )
    assert r.status_code < 300, r.text
    tid = r.json()["thread_id"]
    if config is not None:
        stack.store_put(PINS_NS, tid, {"name": config})
    title = issue or f"Stop-edit issue {tag}"
    r = stack.client.post(
        f"{STACK}/threads/{tid}/state",
        json={"values": {
            "title": title,
            "issue": issue or f"Original description of the {tag} issue.",
            "repo": "demo",
            "plan": "",
            "gate": None,
            "feedback": None,
            "round": 0,
            "status": "draft",
        }},
    )
    assert r.status_code < 300, r.text
    return tid


def _enqueue(client: httpx.Client, tid: str) -> None:
    """The thread page's Start sequence, verbatim: state queued FIRST, then
    the queue item."""
    r = client.post(f"{STACK}/threads/{tid}/state", json={"values": {"status": "queued"}})
    assert r.status_code < 300, f"queued state write failed: {r.status_code} {r.text}"
    r = client.put(
        f"{STACK}/store/items",
        json={"namespace": QUEUE_NS, "key": tid, "value": {"enqueued_at": "2026-01-01T00:00:01Z"}},
    )
    assert r.status_code < 300, f"queue item write failed: {r.status_code} {r.text}"


def _dequeue(client: httpx.Client, tid: str) -> None:
    """``dequeueThread()``'s EXACT call sequence against the real API:
    guard (re-read state, must be queued) -> demote to draft -> delete the
    queue item (best effort) -> race-check the runs list."""
    cur = client.get(f"{STACK}/threads/{tid}/state")
    assert cur.status_code < 300, cur.text
    status = (cur.json().get("values") or {}).get("status")
    assert status == "queued", f"guard precondition failed: status is {status!r}"
    r = client.post(f"{STACK}/threads/{tid}/state", json={"values": {"status": "draft"}})
    assert r.status_code < 300, f"demote failed: {r.status_code} {r.text}"
    client.request("DELETE", f"{STACK}/store/items", json={"namespace": QUEUE_NS, "key": tid})
    runs = client.get(f"{STACK}/threads/{tid}/runs")
    assert runs.status_code < 300, runs.text
    busy = [x for x in runs.json() if x.get("status") in ("running", "pending")]
    assert not busy, f"race check would fire (dispatcher started first): {busy}"


def _queue_items(client: httpx.Client) -> list[dict]:
    r = client.post(
        f"{STACK}/store/items/search",
        json={"namespace_prefix": QUEUE_NS, "limit": 500},
    )
    assert r.status_code < 300, r.text
    return r.json().get("items", [])


def _runs(client: httpx.Client, tid: str) -> list[dict]:
    r = client.get(f"{STACK}/threads/{tid}/runs")
    assert r.status_code < 300, r.text
    return r.json()


def stack_interrupt_kind(client: httpx.Client, tid: str) -> str | None:
    interrupts = client.get(f"{STACK}/threads/{tid}/state").json().get("interrupts") or []
    if not interrupts:
        return None
    return (interrupts[0].get("value") or {}).get("kind")


def _tick() -> None:
    """One dispatch pass of the REAL worker against the REAL server."""

    async def _run() -> None:
        async with httpx.AsyncClient(base_url=STACK, timeout=60) as client:
            await QueueWorker(client, "anonymous").tick()

    asyncio.run(_run())


# --------------------------------------------------------------------------
# 1. HTTP level — the sequences the new dashboard code drives
# --------------------------------------------------------------------------


def test_dequeue_sequence_unqueues_back_to_draft(stack):
    """THE issue, at the API level: the Stop button's exact sequence takes a
    QUEUED issue back to draft — queue item gone, no run ever created — and
    the demoted issue can be re-queued (Start again) straight away."""
    _drain(stack.client)
    tid = _seed_draft(stack, "dequeue")
    _enqueue(stack.client, tid)

    _dequeue(stack.client, tid)

    assert stack.values(tid)["status"] == "draft"
    assert not any(i["key"] == tid for i in _queue_items(stack.client)), "queue item survived the stop"
    assert _runs(stack.client, tid) == [], "stopping must not create a run"
    assert stack.mock_state()["sessions"] == {}, "stopping must not touch any agent"

    # Re-queueable (the toast promises "press Start to queue it again").
    _enqueue(stack.client, tid)
    assert stack.values(tid)["status"] == "queued"
    assert any(i["key"] == tid for i in _queue_items(stack.client))


def test_dequeue_lost_queue_delete_selfheals_on_worker_tick(stack):
    """The self-heal claim behind ``dequeueThread``'s best-effort delete:
    with the demote applied but the queue-item delete LOST, the real worker's
    next tick prunes the stale item — and never starts the demoted thread."""
    _drain(stack.client)
    tid = _seed_draft(stack, "selfheal")
    _enqueue(stack.client, tid)

    # Only the demote — the delete is lost (the failure mode the try/catch
    # swallows in dequeueThread).
    r = stack.client.post(f"{STACK}/threads/{tid}/state", json={"values": {"status": "draft"}})
    assert r.status_code < 300, r.text
    assert any(i["key"] == tid for i in _queue_items(stack.client)), "precondition: stale item present"

    _tick()

    assert not any(i["key"] == tid for i in _queue_items(stack.client)), "worker did not prune the stale item"
    assert _runs(stack.client, tid) == [], "the worker must never start a non-queued thread"
    assert stack.values(tid)["status"] == "draft"
    assert stack.mock_state()["sessions"] == {}


def test_edit_draft_sequence_saves_in_place_and_re_pins(stack):
    """The draft edit page's save-in-place branch, verbatim: re-pin the
    config FIRST (pipeline change takes effect), then save the edited fields
    WITHOUT touching ``status`` — still a draft, no run, no agent activity."""
    _drain(stack.client)
    tid = _seed_draft(stack, "edit-draft", issue="Original description.", config="it-stop-edit-a")

    # pinIssueConfig(editId, "it-stop-edit-b", "") — no model override: a
    # NAME-only pin.
    stack.store_put(PINS_NS, tid, {"name": "it-stop-edit-b"})
    # The draft branch's state save: edited fields, NO status key.
    r = stack.client.post(
        f"{STACK}/threads/{tid}/state",
        json={"values": {
            "issue": "Edited description with a new pipeline.",
            "title": "Stop-edit issue edit-draft",
            "repo": "demo",
            "base_branch": "",
            "target_branch": "",
        }},
    )
    assert r.status_code < 300, f"draft edit save failed: {r.status_code} {r.text}"

    values = stack.values(tid)
    assert values["status"] == "draft", f"the draft edit must not change status: {values['status']}"
    assert values["issue"] == "Edited description with a new pipeline."
    pin = next(
        p for p in stack.store_search(PINS_NS) if p["key"] == tid
    )
    assert pin["value"] == {"name": "it-stop-edit-b"}, f"config re-pin lost: {pin['value']}"
    assert _runs(stack.client, tid) == [], "saving a draft edit must not start anything"
    assert stack.mock_state()["sessions"] == {}


# --------------------------------------------------------------------------
# 2. Browser level — the dashboard flows end to end (Playwright)
# --------------------------------------------------------------------------

CONFIG_UI_A = "it-stop-edit-ui-a"
CONFIG_UI_B = "it-stop-edit-ui-b"


def _delete_thread(client: httpx.Client, tid: str) -> None:
    """Best-effort thread cleanup (cancel live runs first, like _drain)."""
    try:
        r = client.delete(f"{STACK}/threads/{tid}")
        if r.status_code >= 400:
            rr = client.get(f"{STACK}/threads/{tid}/runs")
            for run in (rr.json() if rr.status_code < 300 else []):
                client.post(f"{STACK}/threads/{tid}/runs/{run['run_id']}/cancel")
            time.sleep(1)
            client.delete(f"{STACK}/threads/{tid}")
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


@pytest.fixture(scope="module")
def seeded_store(_client: httpx.Client):
    """The store fixtures the browser flows need: two pipeline configs, the
    repo picker options, the store default, and the servers registry pointing
    every role at the mock OpenCode server (the Start-now test runs the real
    pipeline). Teardown removes everything it seeded."""
    try:
        _client.post(f"{MOCK}/_mock/reset")
        for role in ("dev", "test", "production"):
            r = _client.put(
                f"{STACK}/store/items",
                json={
                    "namespace": ["pipeline", "servers"],
                    "key": role,
                    "value": {"url": MOCK, "workspace": "/repo", "password": None},
                },
            )
            assert r.status_code < 300, r.text
        for name in (CONFIG_UI_A, CONFIG_UI_B):
            r = _client.put(
                f"{STACK}/store/items",
                json={
                    "namespace": CONFIGS_NS,
                    "key": name,
                    "value": {"name": name, "stages": [PLAN_STAGE, GATE1]},
                },
            )
            assert r.status_code < 300, r.text
        for key, value in (
            ("repos", {"names": ["demo"]}),
            ("default", {"name": CONFIG_UI_A}),
        ):
            r = _client.put(
                f"{STACK}/store/items",
                json={"namespace": META_NS, "key": key, "value": value},
            )
            assert r.status_code < 300, r.text
        yield
    finally:
        for name in (CONFIG_UI_A, CONFIG_UI_B):
            _client.request("DELETE", f"{STACK}/store/items", json={"namespace": CONFIGS_NS, "key": name})
        for key in ("repos", "default"):
            _client.request("DELETE", f"{STACK}/store/items", json={"namespace": META_NS, "key": key})
        for role in ("dev", "test", "production"):
            _client.request("DELETE", f"{STACK}/store/items", json={"namespace": ["pipeline", "servers"], "key": role})


@pytest.fixture(scope="module")
def page(seeded_store):
    """One logged-in browser page for the module. FAILS (never skips) without
    playwright, a password, or a reachable dashboard — same gate as
    test_dashboard_issue_rows."""
    pw = dashboard_gate(DASHBOARD_URL, DASHBOARD_PASSWORD)

    driver = pw.sync_playwright().start()
    browser = driver.chromium.launch(headless=True)
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    pg = ctx.new_page()
    pg.set_default_timeout(15_000)
    pg.goto(f"{DASHBOARD_URL}/login")
    pg.fill("#password", DASHBOARD_PASSWORD)
    pg.click("button[type=submit]")
    try:
        pg.wait_for_url("**/issues", timeout=20_000)
    except Exception as exc:  # noqa: BLE001
        browser.close()
        driver.stop()
        pytest.fail(f"dashboard login failed at {DASHBOARD_URL}: {exc}")
    yield pg
    ctx.close()
    browser.close()
    driver.stop()


@pytest.fixture
def seed_thread(seeded_store, _client: httpx.Client):
    """Seed draft threads the way the dashboard does; the registry lets the
    module teardown clean every thread + its store traces up."""
    made: list[str] = []

    def _make(tag: str, *, queued: bool = False, issue: str | None = None, config: str = CONFIG_UI_A) -> str:
        r = _client.post(
            f"{STACK}/threads",
            json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
        )
        assert r.status_code < 300, r.text
        tid = r.json()["thread_id"]
        made.append(tid)
        r = _client.put(
            f"{STACK}/store/items",
            json={"namespace": PINS_NS, "key": tid, "value": {"name": config}},
        )
        assert r.status_code < 300, r.text
        title = issue or f"UI stop-edit {tag}"
        r = _client.post(
            f"{STACK}/threads/{tid}/state",
            json={"values": {
                "title": title,
                "issue": issue or f"Original description of the UI {tag} issue.",
                "repo": "demo",
                "plan": "",
                "gate": None,
                "feedback": None,
                "round": 0,
                "status": "draft",
            }},
        )
        assert r.status_code < 300, r.text
        if queued:
            r = _client.post(f"{STACK}/threads/{tid}/state", json={"values": {"status": "queued"}})
            assert r.status_code < 300, r.text
            r = _client.put(
                f"{STACK}/store/items",
                json={"namespace": QUEUE_NS, "key": tid, "value": {"enqueued_at": "2026-01-01T00:00:01Z"}},
            )
            assert r.status_code < 300, r.text
        return tid

    yield _make
    for tid in made:
        _delete_thread(_client, tid)
        _client.request("DELETE", f"{STACK}/store/items", json={"namespace": PINS_NS, "key": tid})
        _client.request("DELETE", f"{STACK}/store/items", json={"namespace": QUEUE_NS, "key": tid})


def _goto_thread(page, tid: str) -> None:
    page.goto(f"{DASHBOARD_URL}/issues/{tid}")
    page.wait_for_selector("text=/Not started|In queue|Escalated/", timeout=20_000)


def _bg(page, selector: str) -> str:
    return page.eval_on_selector(selector, "el => getComputedStyle(el).backgroundColor")


def _settle_fill(page, selector: str, value: str, *, stable_reads: int = 3, interval_ms: int = 200, attempts: int = 5) -> None:
    """Fill a controlled field and KEEP it filled.

    In ``next dev``, React Strict Mode runs the edit page's prefill effect
    TWICE — the second run's ``setIssue``/``setConfigChoice`` can land after
    the first run enabled the form, silently reverting an early edit. Re-fill
    until the value holds for ``stable_reads`` consecutive reads (production
    builds run the effect once; this helper is a no-op there)."""
    for _ in range(attempts):
        page.fill(selector, value)
        held = 0
        while held < stable_reads:
            page.wait_for_timeout(interval_ms)
            if page.input_value(selector) != value:
                held = 0  # a late prefill reverted it — re-fill
                break
            held += 1
        if held >= stable_reads:
            return
    page.fill(selector, value)  # last attempt — the assertions judge


def _settle_select(page, selector: str, value: str, *, stable_reads: int = 3, interval_ms: int = 200, attempts: int = 5) -> None:
    """``_settle_fill`` for a <select> (same Strict Mode prefill race)."""
    for _ in range(attempts):
        page.select_option(selector, value)
        held = 0
        while held < stable_reads:
            page.wait_for_timeout(interval_ms)
            if page.input_value(selector) != value:
                held = 0
                break
            held += 1
        if held >= stable_reads:
            return
    page.select_option(selector, value)


def _probe_bg(page, classes: str) -> str:
    """The computed background of an offscreen element carrying ``classes``
    — resolves the Tailwind token without depending on the token's name."""
    return page.evaluate(
        """(cls) => {
            const el = document.createElement("div");
            el.className = cls;
            el.style.position = "fixed";
            el.style.left = "-9999px";
            document.body.appendChild(el);
            const bg = getComputedStyle(el).backgroundColor;
            el.remove();
            return bg;
        }""",
        classes,
    )


def test_draft_banner_shows_edit_and_start(page, seed_thread, _client):
    """The draft banner carries the NEW Edit button next to Start — and no
    Stop (nothing is queued)."""
    tid = seed_thread("banner-draft")
    _goto_thread(page, tid)
    page.wait_for_selector("text=Not started", timeout=20_000)
    edit = page.get_by_role("button", name="Edit", exact=True)
    start = page.get_by_role("button", name="Start", exact=True)
    edit.wait_for(state="visible")
    assert start.is_visible(), "the draft banner lost its Start button"
    assert page.get_by_role("button", name="Stop", exact=True).count() == 0, (
        "a draft must not carry the queued banner's Stop button"
    )
    # The draft Start keeps the accent palette (unchanged by the issue).
    assert _bg(page, "button.bg-accent") == _probe_bg(page, "bg-accent")


def test_edit_button_opens_prefilled_draft_editor(page, seed_thread):
    """The Edit button navigates to the editor PRE-FILLED for the draft: the
    draft copy ("Save changes", not "Save & restart"), the seeded description,
    and the pinned config all show up."""
    tid = seed_thread("edit-open", issue="Find the bug in the frobnicator.")
    _goto_thread(page, tid)
    page.get_by_role("button", name="Edit", exact=True).click()
    page.wait_for_url(f"**/issues/new?edit={tid}")
    page.wait_for_selector("text=Edit issue", timeout=20_000)
    # Draft-aware copy: saving updates the draft, it does NOT restart.
    page.wait_for_selector("text=Saving updates the draft", timeout=10_000)
    submit = page.get_by_role("button", name="Save changes")
    submit.wait_for(state="visible")
    assert page.get_by_role("button", name="Save & restart").count() == 0
    # Prefill: the seeded description and the pinned config. Wait for the
    # page's OWN readiness gate first — the submit button stays DISABLED
    # until the prefill (thread state + pin search) lands — then for the
    # select's value to APPLY: its options load separately, so a controlled
    # value set before the options land reads back empty (next dev's
    # Strict Mode runs the effect twice — the same race the _settle helpers
    # exist for; reading straight away flakes under load).
    from playwright.sync_api import expect  # lazy: the module collects without playwright

    expect(submit).to_be_enabled(timeout=20_000)
    page.wait_for_function(
        """(want) => document.querySelector("#config-choice")?.value === want""",
        arg=CONFIG_UI_A,
        timeout=20_000,
    )
    assert page.input_value("#issue") == "Find the bug in the frobnicator."
    assert page.input_value("#config-choice") == CONFIG_UI_A


def test_edit_draft_saves_in_place_and_re_pins(page, seed_thread, _client):
    """THE issue end to end: editing a draft's description AND pipeline and
    saving updates the draft in place — the thread page shows the new
    description, the pin carries the new config, the status is STILL draft,
    and nothing ran."""
    tid = seed_thread("edit-save", issue="Original description.", config=CONFIG_UI_A)
    _goto_thread(page, tid)
    page.get_by_role("button", name="Edit", exact=True).click()
    page.wait_for_url(f"**/issues/new?edit={tid}")
    # The prefill effect overwrites the form fields as it lands — wait for
    # the page's own readiness gate (the submit button stays DISABLED until
    # ``editLoaded``) before editing, exactly like a user would.
    from playwright.sync_api import expect  # lazy: the module collects without playwright

    submit = page.get_by_role("button", name="Save changes")
    submit.wait_for(state="visible", timeout=20_000)
    expect(submit).to_be_enabled(timeout=20_000)
    _settle_fill(page, "#issue", "Edited: add rate limiting to /api/build.")
    _settle_select(page, "#config-choice", CONFIG_UI_B)
    submit.click()

    page.wait_for_url(f"**/issues/{tid}")
    # The issue description lives in a COLLAPSED <details> panel ("issue
    # (description)") — open it like a user would, then the edited text.
    page.click("#panel-issue summary")
    page.locator("#panel-issue").get_by_text(
        "Edited: add rate limiting to /api/build."
    ).wait_for(state="visible", timeout=20_000)

    values = _client.get(f"{STACK}/threads/{tid}/state").json()["values"]
    assert values["status"] == "draft", f"saving an edit must not start the issue: {values['status']}"
    assert values["issue"] == "Edited: add rate limiting to /api/build."
    pins = _client.post(
        f"{STACK}/store/items/search", json={"namespace_prefix": PINS_NS, "limit": 200}
    ).json()["items"]
    pin = next(p for p in pins if p["key"] == tid)
    assert pin["value"] == {"name": CONFIG_UI_B}, f"pipeline change lost: {pin['value']}"
    assert _runs(_client, tid) == [], "saving a draft edit must not create a run"


def test_queued_banner_stop_and_recoloured_start_now(page, seed_thread):
    """The queued banner carries Stop + "Start now", and the recolour holds:
    "Start now" renders the SUCCESS palette — a real, non-transparent
    background that is VISUALLY DISTINCT from the draft banner's accent
    Start (the issue's colour requirement)."""
    queued = seed_thread("banner-queued", queued=True)
    draft = seed_thread("banner-draft2")

    _goto_thread(page, queued)
    page.wait_for_selector("text=In queue", timeout=20_000)
    stop = page.get_by_role("button", name="Stop", exact=True)
    now = page.get_by_role("button", name="Start now")
    stop.wait_for(state="visible")
    assert now.is_visible()

    now_bg = _bg(page, "button.bg-success")
    assert now_bg == _probe_bg(page, "bg-success"), "Start now is not rendered with the success token"
    assert now_bg != "rgba(0, 0, 0, 0)", "Start now has no background — the recolour is cosmetic-only"

    # The draft banner's Start keeps the accent palette — the two primaries
    # must NOT look identical (that was the complaint).
    _goto_thread(page, draft)
    page.wait_for_selector("text=Not started", timeout=20_000)
    start_bg = _bg(page, "button.bg-accent")
    assert start_bg != now_bg, "queued Start now and draft Start look identical — recolour missing"


def test_queued_banner_says_queue_stopped_when_paused(page, seed_thread, _client):
    """THE issue: with the queue STOPPED (pipeline/meta -> queue_paused — the
    real shape the Issues page's Stop button writes), the queued banner says the issue
    won't start until the queue is resumed: the old "the pipeline starts when
    a slot frees" promise is gone, the actions stay (Stop unqueues; Start now
    is the explicit override that bypasses the pause), and resuming the queue
    flips the banner back live (the poller re-fetches)."""
    tid = seed_thread("banner-paused", queued=True)

    def _set_paused(paused: bool) -> None:
        r = _client.put(
            f"{STACK}/store/items",
            json={"namespace": META_NS, "key": "queue_paused", "value": {"paused": paused}},
        )
        assert r.status_code < 300, r.text

    try:
        _set_paused(True)
        _goto_thread(page, tid)
        page.wait_for_selector("text=/queue is stopped/i", timeout=20_000)
        assert page.get_by_text("the pipeline starts when a slot frees").count() == 0, (
            "the paused banner still promises the pipeline will start"
        )
        # The actions are unchanged, and the banner links back to where the
        # user stopped the queue.
        stop = page.get_by_role("button", name="Stop", exact=True)
        now = page.get_by_role("button", name="Start now")
        stop.wait_for(state="visible")
        assert now.is_visible()
        # The queue now lives ON the issues page: the banner links to its
        # Waiting in queue section (the consolidated /queue redirect target).
        queue_link = page.get_by_role("link", name="View the queue")
        assert queue_link.is_visible()
        assert queue_link.get_attribute("href") == "/issues#waiting"

        # Resume: the poller re-fetches and the original promise returns.
        _set_paused(False)
        page.wait_for_selector(
            "text=the pipeline starts when a slot frees", timeout=20_000
        )

        # AGENTS.md mobile rule at 360 px with the (re-paused) banner.
        _set_paused(True)
        page.set_viewport_size({"width": 360, "height": 844})
        try:
            page.wait_for_selector("text=/queue is stopped/i", timeout=20_000)
            scroll = page.evaluate(
                "() => ({w: document.documentElement.scrollWidth, "
                "c: document.documentElement.clientWidth})"
            )
            assert scroll["w"] <= scroll["c"] + 1, (
                f"horizontal page scroll at 360px: {scroll}"
            )
            for name in ("Stop", "Start now"):
                btn = page.get_by_role("button", name=name)
                box = btn.bounding_box()
                assert box, f"{name} not laid out at 360px"
                assert box["height"] >= 40, (
                    f"{name} touch target too small: {box['height']}px"
                )
        finally:
            page.set_viewport_size({"width": 1280, "height": 800})
    finally:
        # The module's seed_thread teardown removes threads/pins/queue items
        # but NOT the pause flag — this test owns it.
        _client.request(
            "DELETE",
            f"{STACK}/store/items",
            json={"namespace": META_NS, "key": "queue_paused"},
        )


def test_stop_button_unqueues_back_to_draft(page, seed_thread, _client):
    """Clicking Stop on the queued banner: the "Unqueued" toast lands, the
    banner returns to the draft one (Edit is back), and at the API level the
    status is draft, the queue item is gone, and no run exists."""
    tid = seed_thread("stop-ui", queued=True)
    _goto_thread(page, tid)
    page.wait_for_selector("text=In queue", timeout=20_000)
    page.get_by_role("button", name="Stop", exact=True).click()

    page.wait_for_selector("[aria-label=Notifications] >> text=Unqueued", timeout=15_000)
    page.wait_for_selector("text=Not started", timeout=20_000)
    page.get_by_role("button", name="Edit", exact=True).wait_for(state="visible")

    values = _client.get(f"{STACK}/threads/{tid}/state").json()["values"]
    assert values["status"] == "draft", values["status"]
    items = _client.post(
        f"{STACK}/store/items/search", json={"namespace_prefix": QUEUE_NS, "limit": 200}
    ).json()["items"]
    assert not any(i["key"] == tid for i in items), "the queue item survived the Stop click"
    assert _runs(_client, tid) == []


def test_start_now_still_starts_run_after_recolour(page, seed_thread, _client):
    """Functional regression for the recolour: "Start now" on the queued
    banner still bypasses the queue and starts the real run (the mock
    OpenCode server sees the plan stage; the run pauses at gate 1)."""
    tid = seed_thread("start-now-ui", queued=True)
    _goto_thread(page, tid)
    page.wait_for_selector("text=In queue", timeout=20_000)
    page.get_by_role("button", name="Start now").click()

    # The run appears and the queue item is dropped (startThreadNow's delete).
    deadline = time.time() + 30
    run = None
    while time.time() < deadline:
        runs = _runs(_client, tid)
        if runs:
            run = runs[0]
            break
        time.sleep(1)
    assert run is not None, "Start now created no run"
    assert run["input"] == {"status": "planning"}, run["input"]
    items = _client.post(
        f"{STACK}/store/items/search", json={"namespace_prefix": QUEUE_NS, "limit": 200}
    ).json()["items"]
    assert not any(i["key"] == tid for i in items), "Start now left the queue item behind"

    # The pipeline actually executed: it pauses at the first gate. The status
    # can flip to awaiting_gate one poll BEFORE the interrupt entry lands in
    # the state read (observed flake under full-suite load) — when the status
    # says paused but the list is still empty, keep re-reading for a few
    # seconds instead of asserting on the half-landed state.
    deadline = time.time() + 90
    state: dict = {}
    while time.time() < deadline:
        state = _client.get(f"{STACK}/threads/{tid}/state").json()
        if state.get("interrupts"):
            break
        status = (state.get("values") or {}).get("status")
        if status == "done":
            break
        if status == "awaiting_gate":
            for _ in range(5):
                time.sleep(1)
                state = _client.get(f"{STACK}/threads/{tid}/state").json()
                if state.get("interrupts"):
                    break
            break
        time.sleep(1)
    assert state.get("interrupts"), f"the started run never paused at a gate: {state.get('values', {}).get('status')}"
    assert (state["interrupts"][0].get("value") or {}).get("kind") == "gate1"


def test_edit_escalated_issue_still_restarts(page, _client):
    """REGRESSION on the restructured submit(): an ESCALATED thread's edit
    page keeps its restart behavior — the "Save & restart" copy (NOT the
    draft's "Save changes"), and submitting resumes the pipeline with the
    edited issue. The new draft branch must not hijack or refuse it."""
    # Seed a draft, start it (the Start button's run shape), pause at gate 1,
    # then escalate — the thread now sits at the escalation decision point.
    r = _client.post(
        f"{STACK}/threads",
        json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
    )
    assert r.status_code < 300, r.text
    tid = r.json()["thread_id"]
    try:
        _client.put(
            f"{STACK}/store/items",
            json={"namespace": PINS_NS, "key": tid, "value": {"name": CONFIG_UI_A}},
        )
        r = _client.post(
            f"{STACK}/threads/{tid}/state",
            json={"values": {
                "title": "UI stop-edit escalated",
                "issue": "Original escalated issue.",
                "repo": "demo",
                "plan": "",
                "gate": None,
                "feedback": None,
                "round": 0,
                "status": "draft",
            }},
        )
        assert r.status_code < 300, r.text
        r = _client.post(
            f"{STACK}/threads/{tid}/runs",
            json={"assistant_id": "pipeline", "input": {"status": "planning"}},
            timeout=120,
        )
        assert r.status_code < 300, r.text
        deadline = time.time() + 90
        while time.time() < deadline:
            state = _client.get(f"{STACK}/threads/{tid}/state").json()
            if (state.get("interrupts") or [{}])[0].get("value", {}).get("kind") == "gate1":
                break
            time.sleep(1)
        else:
            pytest.fail(f"the run never paused at gate1: {state}")
        r = _client.post(
            f"{STACK}/threads/{tid}/runs/wait",
            json={"assistant_id": "pipeline",
                  "command": {"resume": {"action": "escalate", "note": None}}},
            timeout=120,
        )
        assert r.status_code < 300, f"escalate failed: {r.status_code} {r.text[:300]}"
        assert stack_interrupt_kind(_client, tid) == "escalation"

        # The escalation UI names the actual retry target and shows its real
        # state.attempts count — not the plan-pass round. The primary action is
        # labeled Retry (while the wire action remains "continue").
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        page.wait_for_selector("text=Escalated — your call", timeout=20_000)
        retry_btn = page.get_by_role("button", name="Retry", exact=True)
        retry_btn.wait_for(state="visible", timeout=20_000)
        assert page.get_by_role("button", name="Continue", exact=True).count() == 0
        assert "after 1 attempt" in page.inner_text("body")
        plan_summary = page.locator("#panel-plan > summary")
        assert "attempt 1" in plan_summary.inner_text()
        assert "round" not in plan_summary.inner_text().lower()

        # Mobile rule: the decision card and node panels stay usable at ~360px
        # with no horizontal page scroll.
        page.set_viewport_size({"width": 360, "height": 844})
        try:
            page.wait_for_timeout(250)
            scroll = page.evaluate(
                "() => ({w: document.documentElement.scrollWidth, "
                "c: document.documentElement.clientWidth})"
            )
            assert scroll["w"] <= scroll["c"] + 1, f"horizontal page scroll: {scroll}"
            assert retry_btn.is_visible()
        finally:
            page.set_viewport_size({"width": 1280, "height": 800})

        # The edit page: escalated copy + the RESTART button (not the draft's).
        page.goto(f"{DASHBOARD_URL}/issues/new?edit={tid}")
        page.wait_for_selector("text=Edit issue", timeout=20_000)
        restart_btn = page.get_by_role("button", name="Save & restart")
        restart_btn.wait_for(state="visible", timeout=20_000)
        page.wait_for_selector(
            "text=Saving restarts the pipeline with the edited issue", timeout=10_000
        )
        assert page.get_by_role("button", name="Save changes").count() == 0

        from playwright.sync_api import expect

        expect(restart_btn).to_be_enabled(timeout=20_000)
        _settle_fill(page, "#issue", "Escalated issue, rewritten.")
        restart_btn.click()

        # The restart resumes the pipeline: it re-runs and re-pauses at
        # gate 1, carrying the EDITED issue text.
        page.wait_for_url(f"**/issues/{tid}", timeout=20_000)
        deadline = time.time() + 90
        state = {}
        while time.time() < deadline:
            state = _client.get(f"{STACK}/threads/{tid}/state").json()
            interrupts = state.get("interrupts") or []
            if interrupts and interrupts[0].get("value", {}).get("kind") == "gate1":
                break
            time.sleep(1)
        else:
            pytest.fail(f"the restarted run never re-paused at gate1: {state}")
        assert state["values"]["issue"] == "Escalated issue, rewritten."
    finally:
        _delete_thread(_client, tid)


def test_edit_guard_refuses_when_issue_left_draft(page, seed_thread, _client):
    """The edit page's guard: if the issue left draft while the form was
    open (queued from another tab), submitting REFUSES with the explanatory
    error instead of writing blindly — fields unchanged on the server."""
    tid = seed_thread("edit-guard", issue="Guarded description.")
    page.goto(f"{DASHBOARD_URL}/issues/new?edit={tid}")
    page.wait_for_selector("text=Save changes", timeout=20_000)

    # Another tab queues the issue while the form sits open.
    r = _client.post(f"{STACK}/threads/{tid}/state", json={"values": {"status": "queued"}})
    assert r.status_code < 300, r.text

    page.get_by_role("button", name="Save changes").click()
    # Scoped to the FORM: Next.js injects an empty route-announcer div with
    # role="alert" at body level, which a bare [role=alert] would race.
    alert = page.locator("form [role=alert]")
    alert.wait_for(state="visible", timeout=15_000)
    assert "no longer a draft" in alert.inner_text(), alert.inner_text()

    # Nothing was written: the description is untouched, status is the
    # other tab's queued.
    values = _client.get(f"{STACK}/threads/{tid}/state").json()["values"]
    assert values["issue"] == "Guarded description.", values["issue"]
    assert values["status"] == "queued"


def test_mobile_queued_banner_wraps_without_hscroll(page, seed_thread):
    """AGENTS.md mobile rule at 360 px: the queued banner's Stop + Start now
    wrap without horizontal page scroll, and both stay touch-sized (>= 40 px)."""
    tid = seed_thread("banner-mobile", queued=True)
    page.set_viewport_size({"width": 360, "height": 844})
    try:
        _goto_thread(page, tid)
        page.wait_for_selector("text=In queue", timeout=20_000)
        scroll = page.evaluate(
            "() => ({w: document.documentElement.scrollWidth, "
            "c: document.documentElement.clientWidth})"
        )
        assert scroll["w"] <= scroll["c"] + 1, f"horizontal page scroll at 360px: {scroll}"

        for name in ("Stop", "Start now"):
            btn = page.get_by_role("button", name=name)
            box = btn.bounding_box()
            assert box, f"{name} not laid out at 360px"
            assert box["height"] >= 40, f"{name} touch target too small: {box['height']}px"
            assert box["x"] >= 0 and box["x"] + box["width"] <= 361, (
                f"{name} overflows the viewport: {box}"
            )
    finally:
        page.set_viewport_size({"width": 1280, "height": 800})
