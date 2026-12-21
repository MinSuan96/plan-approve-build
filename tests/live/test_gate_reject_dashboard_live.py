"""LIVE integration tests — issue #29's DASHBOARD surfaces over real HTTP
+ a real browser.

The backend module (test_gate_reject_destination_live.py) proves the rules
over the API; these prove the UI a user actually touches:

- the gate card's "Reject destination" picker lists every stage BEFORE the
  gate (fed by the interrupt payload's ``reject_targets``);
- a reject WITHOUT a destination is blocked client-side ("Choose where the
  rejection goes.") — no resume leaves the browser;
- a reject WITH a destination rides the queue's DECISION channel (issue
  #24 — the paused thread holds no slot, so the decision re-queues the
  thread at the top): the test drives one dispatch pass of the real
  worker (the IT stack runs no resident worker), and the pipeline routes
  to the chosen node, Run activity shows "gate: reject → <node>", and the
  gate panel's decision line names the chosen node;
- a single-candidate gate preselects the only option (the decision still
  carries it explicitly);
- the node drawer no longer offers "Reject loops back to" (the setting is
  gone — note_required + round cap stay);
- base-sync purges a legacy stored ``reject_target`` once (the dead field
  disappears; the user's gate tuning survives the rewrite);
- the gate card stays mobile-safe at 360 px (no horizontal page scroll,
  full-width controls).

Boots per :mod:`tests.live.conftest` (Postgres 5433, mock OpenCode 4100
with --stack-url, Aegra 2097, dashboard 3123 from THIS checkout). Run with
the live gate open::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run --with playwright pytest tests/live/test_gate_reject_dashboard_live.py -q
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from pathlib import Path

import httpx
import pytest

from plan_approve_build.queue_worker import QueueWorker
from tests.live.conftest import STACK_URL as STACK, dashboard_gate

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

CONFIGS_NS = ["pipeline", "configs"]
REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PIPELINE_JSON = REPO_ROOT / "dashboard" / "lib" / "default-pipeline.json"

# The loop-back shape: gate2 has three candidates (plan, gate1, implement)
# and the OLD automatic bounce target (nearest preceding implement) is
# "implement" — rejecting to "plan" is the human's choice the old compiler
# could never have made.
LOOP_STAGES = [
    {"id": "plan", "kind": "plan"},
    {"id": "gate1", "kind": "gate"},
    {"id": "implement", "kind": "implement"},
    {"id": "gate2", "kind": "gate"},
]


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _put(client: httpx.Client, namespace: list[str], key: str, value: object) -> None:
    r = client.put(
        f"{STACK}/store/items", json={"namespace": namespace, "key": key, "value": value}
    )
    assert r.status_code < 300, f"store put {namespace}/{key} failed: {r.status_code} {r.text}"


def _get(client: httpx.Client, namespace: list[str], key: str):
    r = client.get(
        f"{STACK}/store/items",
        params={"namespace": ".".join(namespace), "key": key},
    )
    if r.status_code == 404:
        return None
    assert r.status_code < 300, f"store get {namespace}/{key} failed: {r.status_code} {r.text}"
    return (r.json() or {}).get("value")


def _delete(client: httpx.Client, namespace: list[str], key: str) -> None:
    try:
        client.request("DELETE", f"{STACK}/store/items", json={"namespace": namespace, "key": key})
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


def _delete_thread(client: httpx.Client, tid: str) -> None:
    """Best-effort thread cleanup (cancel live runs first, like the other
    live modules' drains)."""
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


def _run_to_gate(stack, config_name: str, stages: list[dict], tag: str) -> str:
    """Start a real issue (mock OpenCode) with ``stages`` and wait for its
    first gate interrupt — the thread page then renders the GateCard."""
    tid = stack.create_thread()
    config = stack.put_config(config_name, stages)
    stack.start(tid, f"Gate reject destination {tag}", config_name=config_name, config=config)
    assert stack.interrupt_kind(tid) is not None, "the run must pause at the gate"
    return tid


def _wait_interrupt(stack, tid: str, kind: str, timeout: float = 60.0) -> None:
    """Poll until the thread pauses at the given gate kind. Safe for a
    route change (the kind differs before/after); for a same-kind re-pause
    use :func:`_wait_recorded` instead."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if stack.interrupt_kind(tid) == kind:
            return
        time.sleep(0.5)
    raise AssertionError(
        f"the thread never paused at {kind} (last: {stack.interrupt_kind(tid)!r})"
    )


def _wait_recorded(stack, tid: str, reject_target: str, timeout: float = 60.0) -> None:
    """Poll until a reject decision naming ``reject_target`` is recorded
    AND the thread has re-paused (the reject's cycle completed). A
    same-kind re-pause (gate2 rejects to a stage that loops back through
    gate2) is invisible to the interrupt kind — the recorded decision is
    the completion signal."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        values = stack.values(tid)
        gate = values.get("gate") or {}
        if gate.get("reject_target") == reject_target:
            kind = stack.interrupt_kind(tid)
            if kind is not None:
                return
        time.sleep(0.5)
    raise AssertionError(
        f"no reject decision to {reject_target!r} recorded (gate: "
        f"{stack.values(tid).get('gate')!r}, interrupt: {stack.interrupt_kind(tid)!r})"
    )


def _default_base() -> dict:
    """The built-in default pipeline (the dashboard's mirror of the code
    default) — the base-sync contract's comparison baseline."""
    return json.loads(DEFAULT_PIPELINE_JSON.read_text(encoding="utf-8"))


def _tick() -> None:
    """One dispatch pass of the REAL worker against the REAL stack. The
    gate card's reject decision no longer resumes the run directly
    (issue #24 — the paused thread holds no slot): it re-queues the thread
    AT THE TOP, and the dispatcher is what resumes it. The IT stack runs
    no resident worker, so the test drives the pass itself (the
    ``test_attention_sound`` / ``test_agent_error_escalation`` pattern).

    ``asyncio.run`` needs NO loop on the calling thread — and the browser
    module's Playwright sync API keeps one RUNNING there (its greenlet
    bridge drives the async side on the thread's loop), so when a loop is
    already running the pass goes to a fresh loop in a worker thread
    instead. Both call shapes behave identically."""

    async def _run() -> None:
        async with httpx.AsyncClient(base_url=STACK, timeout=60) as client:
            await QueueWorker(client, "anonymous").tick()

    if asyncio.events._get_running_loop() is not None:
        import concurrent.futures

        def _fresh_loop() -> None:
            loop = asyncio.new_event_loop()
            try:
                loop.run_until_complete(_run())
            finally:
                loop.close()

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(_fresh_loop).result()
    else:
        asyncio.run(_run())


# --------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def page():
    """One logged-in browser page for the module. FAILS (never skips)
    without playwright, a password, or a reachable dashboard — same gate as
    the other dashboard live modules."""
    pw = dashboard_gate(DASHBOARD_URL, DASHBOARD_PASSWORD)

    driver = pw.sync_playwright().start()
    browser = driver.chromium.launch(headless=True)
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    pg = ctx.new_page()
    pg.set_default_timeout(20_000)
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
def cleanup(_client: httpx.Client):
    """Track the thread + the seeded store items for teardown."""
    threads: list[str] = []
    items: list[tuple[list[str], str]] = []
    yield threads, items
    for tid in threads:
        _delete_thread(_client, tid)
        _delete(_client, ["pipeline", "pins"], tid)
    for namespace, key in items:
        _delete(_client, namespace, key)


# --------------------------------------------------------------------------
# 1. The gate card: the picker, the client-side block, the resume.
# --------------------------------------------------------------------------


def test_gate_card_picker_blocks_without_destination_and_sends_the_choice(
    page, stack, _client, cleanup
):
    """The picker lists every stage BEFORE the gate; a reject WITHOUT a
    destination is blocked client-side (no resume leaves the browser); the
    chosen destination rides the resume channel — Run activity names it and
    the gate panel's decision line names it too."""
    threads, _items = cleanup
    tid = _run_to_gate(stack, "it-reject-picker", LOOP_STAGES, "picker")
    threads.append(tid)
    # Run to gate2 (approve gate1): three candidates on the picker.
    stack.resume(tid, {"action": "approve", "note": None})
    _wait_interrupt(stack, tid, "gate2")

    page.goto(f"{DASHBOARD_URL}/issues/{tid}")
    picker = page.locator("#gate-reject-target")
    picker.wait_for(timeout=30_000)

    # The picker offers the placeholder + every stage BEFORE gate2.
    options = picker.evaluate(
        """(sel) => Array.from(sel.options).map((o) => ({value: o.value, text: o.textContent.trim()}))"""
    )
    values = [o["value"] for o in options]
    assert values[0] == "", f"the picker needs a placeholder option, got {options!r}"
    assert set(values[1:]) == {"plan", "gate1", "implement"}, (
        f"the picker must offer every stage before the gate, got {options!r}"
    )

    # A note but NO destination: the reject is blocked client-side — the
    # error renders and the thread stays paused (no resume was sent).
    page.fill("#gate-note", "the plan misses the point")
    page.get_by_role("button", name="Reject", exact=True).click()
    error = page.locator("#gate-note-error")
    error.wait_for(timeout=10_000)
    assert "Choose where the rejection goes." in (error.inner_text() or "")
    time.sleep(2)  # give a stray resume a chance to land — it must NOT
    # Under the decision queue (issue #24) a stray decision would SIT IN
    # THE QUEUE instead of resuming directly — drive one dispatch pass so
    # a stray QUEUED decision would also have to land to break the
    # assertions below (none should exist: the block is client-side).
    _tick()
    assert stack.interrupt_kind(tid) == "gate2"
    # The recorded decision is untouched (still the fixture's gate1 approve).
    assert stack.values(tid)["gate"]["action"] == "approve"

    # Now choose the destination and reject: implement re-runs, gate2
    # re-pauses (the SAME kind — the recorded decision is the completion
    # signal), and Run activity names the chosen node. The reject RE-QUEUES
    # the thread at the top (issue #24 — a paused thread holds no slot);
    # the queued banner proves the DECISION item landed, then one dispatch
    # pass of the real worker resumes it (no resident worker on the IT
    # stack — the test_attention_sound pattern).
    picker.select_option("implement")
    page.get_by_role("button", name="Reject", exact=True).click()
    page.wait_for_selector("text=Decision registered:", timeout=20_000)
    _tick()
    _wait_recorded(stack, tid, "implement")
    # The card re-renders for the next round once the resume lands (the
    # busy "Working…" button is gone) before the next interaction.
    page.get_by_role("button", name="Reject", exact=True).wait_for(timeout=30_000)
    timeline_ol = page.locator('h3:text-is("Run activity") + ol')
    timeline_ol.wait_for(timeout=30_000)
    entry = timeline_ol.locator("li", has_text=re.compile(r"gate: reject\s*→\s*implement"))
    entry.wait_for(timeout=30_000)

    # The note field cleared for the next round (the card re-mounted).
    assert page.locator("#gate-note").input_value() == ""
    assert picker.input_value() == "", (
        "the destination resets for the next round (multiple candidates)"
    )

    # Second reject — this time to PLAN: the loop goes back to plan, gate1
    # re-pauses, and gate2's panel shows the decision line naming the node.
    # (Queued-decision dispatch, as above: banner, then one worker pass.)
    page.fill("#gate-note", "rethink the approach from scratch")
    picker.select_option("plan")
    page.get_by_role("button", name="Reject", exact=True).click()
    page.wait_for_selector("text=Decision registered:", timeout=20_000)
    _tick()
    _wait_interrupt(stack, tid, "gate1")

    # The decision line (gate2 is no longer pending): "reject → plan".
    page.evaluate("document.getElementById('panel-gate2').open = true")
    decision = page.locator("#panel-gate2 p", has_text="decision:")
    decision.wait_for(timeout=20_000)
    text = decision.inner_text() or ""
    assert "reject" in text and "plan" in text, f"the decision line must name the node: {text!r}"
    # ...and the state carries the decision (the UI reads it from there).
    assert stack.values(tid)["gate"]["reject_target"] == "plan"


def test_single_candidate_gate_preselects_the_destination(page, stack, cleanup):
    """A plan -> gate1 pipeline offers ONE candidate: the picker preselects
    it (no pointless friction), and the reject still carries the explicit
    choice (the decision records it)."""
    threads, _items = cleanup
    tid = _run_to_gate(
        stack,
        "it-reject-single-candidate",
        [
            {"id": "plan", "kind": "plan"},
            {"id": "gate1", "kind": "gate"},
        ],
        "single",
    )
    threads.append(tid)

    page.goto(f"{DASHBOARD_URL}/issues/{tid}")
    picker = page.locator("#gate-reject-target")
    picker.wait_for(timeout=30_000)
    assert picker.input_value() == "plan", (
        "the single candidate must be preselected"
    )

    page.fill("#gate-note", "add the retry path")
    page.get_by_role("button", name="Reject", exact=True).click()
    # Queued-decision dispatch (as above): the preselection rides the
    # queued DECISION item; the banner proves it landed, then one worker
    # pass resumes the thread (issue #24).
    page.wait_for_selector("text=Decision registered:", timeout=20_000)
    _tick()
    # The gate re-pauses at the SAME kind (gate1) — the recorded decision
    # is the completion signal, not the interrupt kind.
    _wait_recorded(stack, tid, "plan")
    values = stack.values(tid)
    assert values["gate"] == {
        "action": "reject",
        "note": "add the retry path",
        "reject_target": "plan",
    }


# --------------------------------------------------------------------------
# 2. The node drawer: the "Reject loops back to" setting is GONE.
# --------------------------------------------------------------------------


def test_node_drawer_has_no_reject_loops_back_setting(page, stack, _client, cleanup):
    """The gate drawer no longer offers "Reject loops back to" (the setting
    is gone — a reject's destination is chosen at reject time). The gate
    tuning that STAYS (note_required, round cap) still renders."""
    threads, items = cleanup
    # Ensure a "base" config exists (the page's default edit target); track
    # whether THIS test created it (teardown removes it again).
    existed = _get(_client, CONFIGS_NS, "base") is not None
    if not existed:
        _put(_client, CONFIGS_NS, "base", _default_base())
        items.append((CONFIGS_NS, "base"))

    page.goto(f"{DASHBOARD_URL}/pipeline")
    # Open the base config (its topology is structure-locked). The chip's
    # text carries a "(default)" suffix only when base IS the default.
    base_chip = page.get_by_role("button", name=re.compile(r"^base( \(default\))?$"))
    base_chip.wait_for(timeout=30_000)
    base_chip.click()

    # Open the gate1 stage's drawer.
    gate_btn = page.locator('button[title^="gate1 "]')
    gate_btn.wait_for(timeout=20_000)
    gate_btn.click()

    # The drawer is the NODE SETTINGS dialog (the page also mounts a hidden
    # confirm dialog — scope to the named one).
    drawer = page.get_by_role("dialog", name="Node settings")
    drawer.wait_for(timeout=10_000)

    # The removed setting is GONE.
    assert page.locator("#nd-reject-target").count() == 0, (
        "the reject-target select must be gone from the gate drawer"
    )
    text = drawer.inner_text() or ""
    assert "Reject loops back to" not in text, (
        "the 'Reject loops back to' label must be gone"
    )
    # ...the note says so, and the gate tuning that stays still renders.
    assert "chosen at reject time" in text
    assert page.get_by_text("Reject requires a note").count() >= 1
    assert page.locator("#nd-cap").count() == 1


# --------------------------------------------------------------------------
# 3. Base sync: a legacy stored reject_target is purged once.
# --------------------------------------------------------------------------


def test_base_sync_purges_legacy_reject_target(page, stack, _client, cleanup):
    """A stored base carrying the dead ``reject_target`` gate field differs
    from the default's topology signature: the first /pipeline load rewrites
    it ONCE — the field disappears, the user's gate tuning (note_required,
    round cap) survives the rewrite."""
    threads, items = cleanup
    existed = _get(_client, CONFIGS_NS, "base") is not None

    # Seed the legacy base: the default topology, gate1 carrying the dead
    # field + tuning that must survive.
    base = _default_base()
    for stage in base["stages"]:
        if stage["id"] == "gate1":
            stage["gate"] = {
                "note_required": False,
                "round_cap": 5,
                "reject_target": "implement",
            }
    _put(_client, CONFIGS_NS, "base", base)
    if not existed:
        items.append((CONFIGS_NS, "base"))
    seeded_gate1 = next(
        s for s in _get(_client, CONFIGS_NS, "base")["stages"] if s["id"] == "gate1"
    )
    assert seeded_gate1["gate"]["reject_target"] == "implement"

    # The page load runs base-sync.
    page.goto(f"{DASHBOARD_URL}/pipeline")
    page.get_by_text("Configs — click to edit").wait_for(timeout=30_000)

    # Poll the store: the rewrite lands (reject_target gone, tuning kept).
    deadline = time.time() + 20
    purged = None
    while time.time() < deadline:
        stored = _get(_client, CONFIGS_NS, "base")
        gate1 = next(s for s in stored["stages"] if s["id"] == "gate1")
        if "reject_target" not in (gate1.get("gate") or {}):
            purged = gate1.get("gate") or {}
            break
        time.sleep(0.5)
    assert purged is not None, "base-sync must rewrite the legacy field away"
    assert purged.get("round_cap") == 5, f"the round cap must survive: {purged!r}"
    assert purged.get("note_required") is False, f"note_required must survive: {purged!r}"

    # Idempotent: a second load does NOT write (steady state is one read,
    # no PUT) — watch the page's store-write requests through the reload.
    before = _get(_client, CONFIGS_NS, "base")
    writes: list[str] = []

    def _on_request(req) -> None:
        if req.method == "PUT" and "/store/items" in req.url:
            writes.append(req.url)

    page.on("request", _on_request)
    try:
        page.reload()
        page.get_by_text("Configs — click to edit").wait_for(timeout=30_000)
        time.sleep(2)  # a stray sync write would land within the load window
    finally:
        page.remove_listener("request", _on_request)
    assert not writes, f"the steady-state load must not write the base: {writes}"
    assert _get(_client, CONFIGS_NS, "base") == before


# --------------------------------------------------------------------------
# 4. Mobile 360 px: the gate card stays phone-safe.
# --------------------------------------------------------------------------


def test_gate_card_mobile_360(page, stack, _client, cleanup):
    """At 360 px the gate card never scrolls the page sideways, the
    destination picker is full-width (like the note field), and its touch
    target is no smaller than the card's existing controls (AGENTS.md
    mobile rules)."""
    threads, _items = cleanup
    tid = _run_to_gate(stack, "it-reject-mobile", LOOP_STAGES, "mobile")
    threads.append(tid)
    stack.resume(tid, {"action": "approve", "note": None})  # -> gate2
    _wait_interrupt(stack, tid, "gate2")

    page.goto(f"{DASHBOARD_URL}/issues/{tid}")
    page.locator("#gate-reject-target").wait_for(timeout=30_000)

    page.set_viewport_size({"width": 360, "height": 844})
    try:
        # No horizontal page scroll (the AGENTS.md rule).
        scroll = page.evaluate(
            "() => ({w: document.documentElement.scrollWidth, "
            "c: document.documentElement.clientWidth})"
        )
        assert scroll["w"] <= scroll["c"] + 1, f"horizontal page scroll: {scroll}"

        # The picker is full-width — the same box as the note field.
        widths = page.evaluate(
            """() => {
                const sel = document.getElementById('gate-reject-target');
                const note = document.getElementById('gate-note');
                return {sel: sel.getBoundingClientRect().width,
                        note: note.getBoundingClientRect().width};
            }"""
        )
        assert abs(widths["sel"] - widths["note"]) <= 1, (
            f"the picker must be full-width like the note field: {widths}"
        )

        # Touch target: no SMALLER than the card's existing controls.
        heights = page.evaluate(
            """() => {
                const h = (el) => el.getBoundingClientRect().height;
                const sel = document.getElementById('gate-reject-target');
                const btn = Array.from(document.querySelectorAll('button'))
                    .find((b) => b.textContent.trim() === 'Reject');
                return {sel: h(sel), btn: btn ? h(btn) : null};
            }"""
        )
        assert heights["btn"] is not None, "the Reject button must be on the card"
        assert heights["sel"] >= heights["btn"], (
            f"the picker must not be a smaller touch target than the card's "
            f"buttons: {heights}"
        )

        # The picker is usable at 360 px (select + verify).
        page.locator("#gate-reject-target").select_option("plan")
        assert page.locator("#gate-reject-target").input_value() == "plan"
    finally:
        page.set_viewport_size({"width": 1280, "height": 800})