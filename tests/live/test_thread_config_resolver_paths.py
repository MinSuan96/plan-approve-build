"""LIVE integration tests — the thread page's config resolver, EVERY branch.

``tests/live/test_draft_queued_pipeline_display.py`` anchors issue #19's
headline branch: a DRAFT/QUEUED issue pinned NAME-ONLY shows its config's
panels even under a >300-item ``pipeline`` prefix. But ``resolveThreadConfig``
(dashboard/lib/thread-config.ts) is a full mirror of the server's
``_resolve_config`` with more branches, and the thread page's config effect
carries two more targeted reads (the curated ``pipeline/meta`` -> ``models``
list, ``pipeline/github`` -> ``config``). The static source pin
(``tests/test_dashboard_thread_config_resolution.py``) proves those branches
EXIST as strings; only a running system proves they RENDER:

- a pinned SNAPSHOT (``{name, config}``) renders the snapshot's stages;
- a LEGACY version pin (``{version}``) renders ``pipeline/versions/v<n>`` —
  and the resolver upgrades NOTHING (a display read must never rewrite a pin);
- with no pin, the store DEFAULT POINTER (``pipeline/meta`` -> ``default``)
  renders its config — and the resolver writes no pin (the server pins only
  at run time, ``pin_writes=True`` on ``threads.create_run``);
- a name pin whose config is GONE (404) falls through to the default pointer
  — the same degradation the server's chain performs;
- with NOTHING in the store, the built-in ``DEFAULT_PIPELINE_CONFIG`` renders
  (the old ``[plan]`` stub matched no runnable pipeline);
- the ``storeGet`` wire format (dot-separated namespace through the dashboard
  proxy) answers 200-with-value for a real item and 404 for a missing one —
  the 404 is what every fall-through step rides on;
- a draft's display FOLLOWS a config re-pin (the edit-then-start contract: a
  draft follows config edits until start — the pin shape the issue editor
  writes is what the page must render after);
- the curated ``pipeline/meta`` -> ``models`` list reaches the gate card's
  model picker (the "auto" option + the curated models) — and the pin
  snapshot's ``work.model`` renders as the picker's "(current)" model (the
  store default is gone — the pin is the only source);
- issue #32: with NO ``work.model`` on the pin's agent stages the picker's
  default option renders EMPTY (the old "Keep current config" label is
  gone) and the curated list shows AS-IS — on the thread page, whose pin
  carries no model for legacy issues;
- issue #34: on the create-issue page (which never passes a current model)
  an UNTOUCHED picker defaults to "auto" — the system picks from the
  priority list — instead of sitting on the blank option;
- issue #34 requirement (2): the ESCALATION card's picker shows the issue's
  model exactly like the gate card's does — the pin's agent-stage
  ``work.model`` renders as the default option's "(current)" model, and the
  select sits on "" (no override — the issue keeps its current model).

Boots per :mod:`tests.live.conftest` (isolated Postgres, mock OpenCode,
``aegra serve``, dashboard from the checkout under test). Run with the live
gate open::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run --with playwright pytest tests/live -q
"""

from __future__ import annotations

import asyncio
import os
import time

import httpx
import pytest

from plan_approve_build.queue_worker import QueueWorker
from tests.live.conftest import STACK_URL as STACK
from tests.live.conftest import dashboard_gate

PINS_NS = ["pipeline", "pins"]
CONFIGS_NS = ["pipeline", "configs"]
VERSIONS_NS = ["pipeline", "versions"]
META_NS = ["pipeline", "meta"]

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

# The built-in baseline's stage ids (dashboard/lib/pipeline.ts mirrors the
# server's DEFAULT_PIPELINE_CONFIG): the built-in fallback must render ALL of
# them — the old [plan] stub rendered only "plan".
BUILTIN_STAGE_IDS = [
    "plan", "gate1", "implement", "verify", "test",
    "review", "gate2", "pr", "gate3", "deploy",
]


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _put(client: httpx.Client, namespace: list[str], key: str, value: object) -> None:
    r = client.put(
        f"{STACK}/store/items", json={"namespace": namespace, "key": key, "value": value}
    )
    assert r.status_code < 300, f"store put {namespace}/{key} failed: {r.status_code} {r.text}"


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


def _make_draft_thread(client: httpx.Client, tag: str) -> str:
    """A draft thread the way the dashboard writes one: thread (graph +
    graph_id metadata) + the draft state write. NO pin — callers seed pins
    per branch under test."""
    r = client.post(
        f"{STACK}/threads",
        json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
    )
    assert r.status_code < 300, r.text
    tid = r.json()["thread_id"]
    r = client.post(
        f"{STACK}/threads/{tid}/state",
        json={"values": {
            "title": f"Resolver paths {tag}",
            "issue": f"Thread-config resolver path ({tag}).",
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


def _pin_value(client: httpx.Client, tid: str) -> object:
    """The thread's pin value as the store holds it (None when no pin)."""
    r = client.post(
        f"{STACK}/store/items/search",
        json={"namespace_prefix": PINS_NS, "limit": 500},
    )
    assert r.status_code < 300, r.text
    item = next((i for i in r.json().get("items", []) if i["key"] == tid), None)
    return item["value"] if item else None


def _wait_chip(page, name: str) -> None:
    """The header chip names the resolved config (title-anchored, like the
    anchor module)."""
    chip = page.get_by_title("Pipeline config this thread runs")
    chip.wait_for(state="visible", timeout=20_000)
    assert name in (chip.inner_text() or ""), f"chip text: {chip.inner_text()!r}"


def _wait_panels(page, stage_ids: list[str]) -> None:
    for sid in stage_ids:
        page.wait_for_selector(f"#panel-{sid}", timeout=20_000)


def _tick() -> None:
    """One dispatch pass of the REAL worker against the REAL stack. The
    card decisions these tests click no longer resume the run directly
    (issue #24 — the paused thread holds no slot): they re-queue the thread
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
    """One logged-in browser page for the module. FAILS (never skips) without
    playwright, a password, or a reachable dashboard — same gate as
    test_draft_queued_pipeline_display."""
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
def seeded(_client: httpx.Client):
    """The draft-thread + store-item scaffolding the branch tests need.
    ``make(tag)`` writes the draft thread; ``store(ns, key, value)`` writes a
    store item AND registers it for teardown. Teardown removes every thread
    (runs cancelled first), its pin, and every seeded item."""
    threads: list[str] = []
    items: list[tuple[list[str], str]] = []

    def make(tag: str) -> str:
        tid = _make_draft_thread(_client, tag)
        threads.append(tid)
        return tid

    def store(namespace: list[str], key: str, value: object) -> None:
        _put(_client, namespace, key, value)
        items.append((namespace, key))

    yield make, store

    for tid in threads:
        _delete_thread(_client, tid)
        _delete(_client, PINS_NS, tid)
    for namespace, key in items:
        _delete(_client, namespace, key)


# --------------------------------------------------------------------------
# the resolver's branches (dashboard/lib/thread-config.ts)
# --------------------------------------------------------------------------


def test_snapshot_pin_renders_its_stages(seeded, page, _client):
    """Branch 1a: a ``{name, config}`` SNAPSHOT pin (what the server writes
    when an issue STARTS, and what the issue page writes WITH a model
    override) renders the snapshot's stages + chip — and stays untouched."""
    make, store = seeded
    tid = make("snapshot")
    config = {
        "name": "it-res-snapshot",
        "stages": [{"id": "snapplan", "kind": "plan"}, {"id": "snapgate", "kind": "gate"}],
    }
    store(PINS_NS, tid, {"name": config["name"], "config": config})

    page.goto(f"{DASHBOARD_URL}/issues/{tid}")
    page.wait_for_selector("text=Not started", timeout=20_000)
    _wait_panels(page, ["snapplan", "snapgate"])
    _wait_chip(page, "it-res-snapshot")
    # A display read never rewrites the pin.
    assert _pin_value(_client, tid) == {"name": config["name"], "config": config}


def test_legacy_version_pin_renders_and_is_not_upgraded(seeded, page, _client):
    """Branch 1c: a LEGACY ``{version}`` pin renders ``pipeline/versions/v<n>``
    (chip ``v<n>``) — and the resolver upgrades NOTHING (the server upgrades
    the pin only at run time; a display read must leave it be)."""
    make, store = seeded
    tid = make("legacy-version")
    store(
        VERSIONS_NS,
        "v7",
        {
            "name": "it-res-legacy",
            "stages": [{"id": "legplan", "kind": "plan"}, {"id": "leggate", "kind": "gate"}],
        },
    )
    store(PINS_NS, tid, {"version": 7})

    page.goto(f"{DASHBOARD_URL}/issues/{tid}")
    page.wait_for_selector("text=Not started", timeout=20_000)
    _wait_panels(page, ["legplan", "leggate"])
    _wait_chip(page, "v7")
    # The resolver writes nothing: the legacy pin is still the legacy pin.
    assert _pin_value(_client, tid) == {"version": 7}


def test_default_pointer_renders_without_pin_and_writes_no_pin(seeded, page, _client):
    """Branch 2: with NO pin, the store DEFAULT POINTER
    (``pipeline/meta`` -> ``default``) renders its config — and the resolver
    pins NOTHING (the server pins the resolved config only at run time,
    ``pin_writes=True`` on ``threads.create_run``; a read must not)."""
    make, store = seeded
    tid = make("default-pointer")
    store(CONFIGS_NS, "it-res-default-ptr", {
        "name": "it-res-default-ptr",
        "stages": [{"id": "defptrplan", "kind": "plan"}, {"id": "defptrgate", "kind": "gate"}],
    })
    store(META_NS, "default", {"name": "it-res-default-ptr"})
    assert _pin_value(_client, tid) is None  # precondition: no pin

    page.goto(f"{DASHBOARD_URL}/issues/{tid}")
    page.wait_for_selector("text=Not started", timeout=20_000)
    _wait_panels(page, ["defptrplan", "defptrgate"])
    _wait_chip(page, "it-res-default-ptr")
    # The resolver created no pin — the thread still has none.
    assert _pin_value(_client, tid) is None


def test_missing_name_pin_falls_through_to_the_default_pointer(seeded, page, _client):
    """The 404 fall-through: a name pin whose config is GONE (the config was
    deleted under it) degrades to the NEXT step of the chain — the default
    pointer — exactly like the server's ``_resolve_config``. The dangling pin
    stays (the resolver deletes/upgrades nothing)."""
    make, store = seeded
    tid = make("fallthrough")
    store(CONFIGS_NS, "it-res-fallthru", {
        "name": "it-res-fallthru",
        "stages": [{"id": "fallplan", "kind": "plan"}, {"id": "fallgate", "kind": "gate"}],
    })
    store(META_NS, "default", {"name": "it-res-fallthru"})
    store(PINS_NS, tid, {"name": "it-res-config-gone"})

    page.goto(f"{DASHBOARD_URL}/issues/{tid}")
    page.wait_for_selector("text=Not started", timeout=20_000)
    # The default pointer's config rendered — not a stub, not the default's.
    _wait_panels(page, ["fallplan", "fallgate"])
    _wait_chip(page, "it-res-fallthru")
    # The dangling pin is untouched (no upgrade, no delete).
    assert _pin_value(_client, tid) == {"name": "it-res-config-gone"}


def test_builtin_default_renders_when_store_resolves_nothing(seeded, page, _client):
    """Branch 4: with NOTHING in the store for the thread (no pin, no default
    pointer), the built-in ``DEFAULT_PIPELINE_CONFIG`` renders — ALL ten of
    its stages (the old ``[plan]`` stub rendered one) — and NO chip (the
    built-in has no store name to show). Precondition: the shared default /
    latest pointers are cleared first (another module's leak would make the
    fall-through correct but the built-in untestable)."""
    make, store = seeded
    # Precondition cleanup: the built-in branch needs the pointer chain empty.
    for key in ("default", "latest"):
        _delete(_client, META_NS, key)
    tid = make("builtin")
    assert _pin_value(_client, tid) is None  # precondition: no pin

    page.goto(f"{DASHBOARD_URL}/issues/{tid}")
    page.wait_for_selector("text=Not started", timeout=20_000)
    # The transient [plan] placeholder also renders #panel-plan — wait for a
    # stage ONLY the built-in default has (deploy, last), then all ten.
    page.wait_for_selector("#panel-deploy", timeout=20_000)
    _wait_panels(page, BUILTIN_STAGE_IDS)
    # The built-in fallback carries no name: the chip never appears.
    assert page.get_by_title("Pipeline config this thread runs").count() == 0


def test_store_get_wire_format_through_the_dashboard_proxy(page, _client):
    """The ``storeGet`` wire contract against the REAL dashboard proxy +
    Aegra: the dot-separated namespace form answers 200 with ``{value: ...}``
    for an existing item and 404 for a missing key — the 404 is what every
    resolver fall-through step rides on (``storeGet`` maps it to null)."""
    ns = ["pipeline", "outputs", "it-res-probe"]
    key = "wire-format"
    _put(_client, ns, key, {"hello": "world"})
    try:
        result = page.evaluate(
            """async ([nsDot, key]) => {
                const res = await fetch(
                    `/api/aegra/store/items?namespace=${encodeURIComponent(nsDot)}&key=${encodeURIComponent(key)}`,
                    { cache: "no-store" },
                );
                let body = null;
                try { body = await res.json(); } catch { /* 404 shape varies */ }
                return { status: res.status, body };
            }""",
            [".".join(ns), key],
        )
        assert result["status"] == 200, f"existing item: {result}"
        assert result["body"]["value"] == {"hello": "world"}, f"item value: {result}"

        missing = page.evaluate(
            """async ([nsDot, key]) => {
                const res = await fetch(
                    `/api/aegra/store/items?namespace=${encodeURIComponent(nsDot)}&key=${encodeURIComponent(key)}`,
                    { cache: "no-store" },
                );
                return { status: res.status };
            }""",
            [".".join(ns), "it-res-probe-no-such-key"],
        )
        assert missing["status"] == 404, f"missing key must 404 (storeGet -> null): {missing}"
    finally:
        _delete(_client, ns, key)


def test_draft_display_follows_a_config_repin(seeded, page, _client):
    """The edit-then-start contract, display side: a draft follows its pin's
    config — re-pin (the exact ``{name}`` write the issue editor's Save does)
    and the thread page renders the NEW config's stages + chip, not the old
    one. (The editor flow itself is covered by
    ``test_issue_stop_edit.test_edit_draft_saves_in_place_and_re_pins``; this
    proves the page RENDERS what that write leaves in the store.)"""
    make, store = seeded
    tid = make("repin")
    store(CONFIGS_NS, "it-res-repin-a", {
        "name": "it-res-repin-a",
        "stages": [{"id": "repina_plan", "kind": "plan"}, {"id": "repina_gate", "kind": "gate"}],
    })
    store(CONFIGS_NS, "it-res-repin-b", {
        "name": "it-res-repin-b",
        "stages": [{"id": "repinb_plan", "kind": "plan"}, {"id": "repinb_gate", "kind": "gate"}],
    })
    store(PINS_NS, tid, {"name": "it-res-repin-a"})

    page.goto(f"{DASHBOARD_URL}/issues/{tid}")
    page.wait_for_selector("text=Not started", timeout=20_000)
    _wait_panels(page, ["repina_plan", "repina_gate"])
    _wait_chip(page, "it-res-repin-a")

    # The editor's Save-changes write: re-pin by name (no model override).
    _put(_client, PINS_NS, tid, {"name": "it-res-repin-b"})

    # A remount (the editor navigates back to the thread page) re-resolves.
    page.reload()
    page.wait_for_selector("text=Not started", timeout=20_000)
    _wait_panels(page, ["repinb_plan", "repinb_gate"])
    _wait_chip(page, "it-res-repin-b")
    # The OLD config's panels are gone — the display follows the pin live.
    assert page.locator("#panel-repina_plan").count() == 0


# --------------------------------------------------------------------------
# the effect's targeted reads (the curated models list -> the gate card's picker)
# --------------------------------------------------------------------------


def _run_to_gate(stack, config_name: str, stages: list[dict], tag: str) -> str:
    """Start a real issue (mock OpenCode) with ``stages`` and wait for its
    first gate interrupt — the thread page then renders the GateCard with its
    model picker."""
    tid = stack.create_thread()
    config = stack.put_config(config_name, stages)
    stack.start(tid, f"Resolver gate model {tag}", config_name=config_name, config=config)
    assert stack.interrupt_kind(tid) is not None, "the run must pause at the gate"
    return tid


def test_curated_list_offers_auto_in_the_gate_card_model_picker(page, stack, _client):
    """The thread page's model surface (the store default is GONE — D3): with
    a NON-EMPTY curated list (``pipeline/meta`` -> ``models``) the gate card's
    picker offers the "auto" option (the system picks from the priority list)
    plus the curated models, and the pin's ``work.model`` still renders as
    the default option's "(current)" model. (The github-owner read's surface —
    the implement panel's branch-history link — is covered by
    ``test_implement_commit_link.test_issue_page_shows_commit_link_beside_branch_link``.)"""
    config_name = "it-res-gate-model"
    tid = None
    _put(_client, META_NS, "models", {"models": ["acme/curated-x", "acme/curated-y"]})
    try:
        tid = _run_to_gate(
            stack,
            config_name,
            [
                {"id": "gateplan", "kind": "plan", "work": {"model": "acme/pinned-model-y"}},
                {"id": "gategate", "kind": "gate"},
            ],
            "curated-auto",
        )
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        page.wait_for_selector("#gate-model", timeout=30_000)
        # The picker's default option carries the pin's model once the
        # curated list loads ("Loading…" -> "<model> (current)").
        page.wait_for_function(
            """() => {
                const el = document.querySelector('#gate-model option[value=""]');
                return !!el && el.textContent.includes("acme/pinned-model-y (current)");
            }""",
            timeout=30_000,
        )
        # The curated list is non-empty -> the "auto" option is offered ...
        page.wait_for_function(
            """() => !!document.querySelector('#gate-model option[value="auto"]')""",
            timeout=30_000,
        )
        # ... together with the curated models themselves.
        option_values = page.evaluate(
            """() => Array.from(document.querySelectorAll('#gate-model option')).map((o) => o.value)"""
        )
        assert "acme/curated-x" in option_values, option_values
        assert "acme/curated-y" in option_values, option_values
    finally:
        if tid:
            _delete_thread(_client, tid)
        _delete(_client, META_NS, "models")
        _delete(_client, CONFIGS_NS, config_name)


def test_pin_model_is_the_pickers_current_model(page, stack, _client):
    """The pin is the ONLY source of the current model now (the store
    default read is gone — D3): the resolved config's agent-stage
    ``work.model`` renders as the gate card picker's "(current)" model."""
    config_name = "it-res-gate-pinmodel"
    tid = None
    try:
        tid = _run_to_gate(
            stack,
            config_name,
            [
                {"id": "pinmodelplan", "kind": "plan", "work": {"model": "acme/pinned-model-y"}},
                {"id": "pinmodelgate", "kind": "gate"},
            ],
            "pin-model",
        )
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        page.wait_for_selector("#gate-model", timeout=30_000)
        page.wait_for_function(
            """() => {
                const el = document.querySelector('#gate-model option[value=""]');
                return !!el && el.textContent.includes("acme/pinned-model-y (current)");
            }""",
            timeout=30_000,
        )
    finally:
        if tid:
            _delete_thread(_client, tid)
        _delete(_client, CONFIGS_NS, config_name)


def test_gate_card_picker_is_empty_without_a_pinned_model(page, stack, _client):
    """Issue #32 on the thread page: when the pin carries NO agent-stage
    ``work.model``, the gate card picker's default option renders EMPTY —
    the old "Keep current config" label is gone — and the curated list
    shows AS-IS (there is no current model to filter out or duplicate)."""
    config_name = "it-res-gate-nomodel"
    tid = None
    _put(_client, META_NS, "models", {"models": ["acme/curated-x", "acme/curated-y"]})
    try:
        tid = _run_to_gate(
            stack,
            config_name,
            [
                {"id": "nomodelplan", "kind": "plan"},
                {"id": "nomodelgate", "kind": "gate"},
            ],
            "no-model",
        )
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        page.wait_for_selector("#gate-model", timeout=30_000)
        # The curated option renders once the store read lands — that same
        # render carries the LOADED default option ("Loading…" is gone).
        # (wait_for_function, not wait_for_selector: an <option> inside a
        # CLOSED select is never "visible" — the DOM query is the check.)
        page.wait_for_function(
            """() => !!document.querySelector('#gate-model option[value="acme/curated-x"]')""",
            timeout=30_000,
        )
        # The default (value="") option is EMPTY — issue #32: "when no
        # selected config, show empty".
        default_text = page.evaluate(
            """() => document.querySelector('#gate-model option[value=""]').textContent"""
        )
        assert default_text.strip() == "", f"default option text: {default_text!r}"
        # ... and the misleading copy appears nowhere in the picker.
        picker_text = page.evaluate(
            """() => document.querySelector('#gate-model').textContent"""
        )
        assert "Keep current config" not in picker_text, picker_text
        # No current model -> nothing is filtered from the curated list,
        # "auto" is still offered, and the select sits on the empty option
        # (value "" = follow the issue's config).
        option_values = page.evaluate(
            """() => Array.from(document.querySelectorAll('#gate-model option')).map((o) => o.value)"""
        )
        assert option_values == ["", "auto", "acme/curated-x", "acme/curated-y"], option_values
        select_value = page.evaluate(
            """() => document.querySelector('#gate-model').value"""
        )
        assert select_value == "", select_value
    finally:
        if tid:
            _delete_thread(_client, tid)
        _delete(_client, META_NS, "models")
        _delete(_client, CONFIGS_NS, config_name)


def test_escalation_card_shows_the_issue_model_as_current(page, stack, _client):
    """Issue #34 requirement (2) on the ESCALATION card (the gate card's
    twin — pinned by the tests above): the issue's model — the pin's
    agent-stage ``work.model`` — renders as the escalation picker's default
    option ``<model> (current)``, and the select sits on "" (no override —
    the issue keeps its current model). Reached through the REAL decision
    path: the gate card's Escalate button hands the issue to the escalation
    decision point IMMEDIATELY (issue #53 — no queue wait), and the thread
    page swaps the cards on the poll."""
    config_name = "it-res-esc-model"
    tid = None
    _put(_client, META_NS, "models", {"models": ["acme/curated-x", "acme/curated-y"]})
    try:
        tid = _run_to_gate(
            stack,
            config_name,
            [
                {"id": "escplan", "kind": "plan", "work": {"model": "acme/pinned-model-y"}},
                {"id": "escgate", "kind": "gate"},
            ],
            "esc-model",
        )
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        page.wait_for_selector("#gate-model", timeout=30_000)
        # Hand the issue to the escalation decision point (the gate card's
        # Escalate button — the manual escalation path; no note required).
        # The decision resumes IMMEDIATELY (issue #53 — the resume carries no
        # agent compute, so it never waits for a dispatcher slot): the toast
        # proves the immediate resume, NO queue item is written, and no
        # dispatch pass is needed.
        page.get_by_role("button", name="Escalate", exact=True).click()
        page.wait_for_selector("text=Escalated immediately", timeout=20_000)
        # The deterministic gate node lands the thread at the escalation
        # interrupt; the thread page's poller swaps the GateCard for the
        # EscalationCard.
        page.wait_for_selector("#esc-model", timeout=30_000)
        # The escalation picker's default option carries the issue's model
        # once the curated list loads ("Loading…" -> "<model> (current)").
        page.wait_for_function(
            """() => {
                const el = document.querySelector('#esc-model option[value=""]');
                return !!el && el.textContent.includes("acme/pinned-model-y (current)");
            }""",
            timeout=30_000,
        )
        # The select sits on the empty default ("" = no override — the
        # issue keeps its current model), with the curated models offered
        # alongside (the pin's model is not in the curated list, so nothing
        # is filtered and "auto" is offered).
        select_value = page.evaluate(
            """() => document.querySelector('#esc-model').value"""
        )
        assert select_value == "", select_value
        option_values = page.evaluate(
            """() => Array.from(document.querySelectorAll('#esc-model option')).map((o) => o.value)"""
        )
        assert option_values == ["", "auto", "acme/curated-x", "acme/curated-y"], option_values
    finally:
        if tid:
            _delete_thread(_client, tid)
        _delete(_client, META_NS, "models")
        _delete(_client, CONFIGS_NS, config_name)


def test_gate_card_shows_an_auto_pin_as_current_without_a_duplicate_option(page, stack, _client):
    """Issue #34's DOMINANT post-change state: every new issue pins
    ``work.model: "auto"`` by default, so the thread pages' pickers show
    "auto (current)" as the default option — and the extra "Auto — system
    picks" option is SKIPPED (the default option already represents it;
    the component's no-duplicate rule)."""
    config_name = "it-res-gate-autopin"
    tid = None
    _put(_client, META_NS, "models", {"models": ["acme/curated-x", "acme/curated-y"]})
    try:
        tid = _run_to_gate(
            stack,
            config_name,
            [
                {"id": "autoplan", "kind": "plan", "work": {"model": "auto"}},
                {"id": "autogate", "kind": "gate"},
            ],
            "auto-pin",
        )
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        page.wait_for_selector("#gate-model", timeout=30_000)
        # The curated render carries the loaded default option:
        # "auto (current)" — the issue's model (the resolver may run the
        # stage on a fallback model when the curated pool is unusable —
        # the PIN still carries the sentinel, and the pin is the picker's
        # only source).
        page.wait_for_function(
            """() => {
                const el = document.querySelector('#gate-model option[value=""]');
                return !!el && el.textContent.includes("auto (current)");
            }""",
            timeout=30_000,
        )
        # The duplicate "Auto — system picks" option is SKIPPED (the
        # default option already represents it) ...
        assert page.locator('#gate-model option[value="auto"]').count() == 0, (
            "the auto option must not duplicate the 'auto (current)' default"
        )
        # ... the curated models are still offered, and the select sits on
        # the default ("" = no override — the issue keeps running on auto).
        option_values = page.evaluate(
            """() => Array.from(document.querySelectorAll('#gate-model option')).map((o) => o.value)"""
        )
        assert option_values == ["", "acme/curated-x", "acme/curated-y"], option_values
        select_value = page.evaluate(
            """() => document.querySelector('#gate-model').value"""
        )
        assert select_value == "", select_value
    finally:
        if tid:
            _delete_thread(_client, tid)
        _delete(_client, META_NS, "models")
        _delete(_client, CONFIGS_NS, config_name)


def test_new_issue_page_picker_defaults_to_auto(page, _client):
    """Issue #34 on the create-issue page — the call site that NEVER passes
    ``currentModel`` (a brand-new issue has no model yet): an UNTOUCHED
    picker defaults to "auto" (the system picks from the Settings priority
    list) instead of sitting on a blank option. The empty-value option still
    exists with an EMPTY label (issue #32's contract — the escape hatch to
    follow the config), and the option order is unchanged."""
    _put(_client, META_NS, "models", {"models": ["acme/curated-x", "acme/curated-y"]})
    try:
        page.goto(f"{DASHBOARD_URL}/issues/new")
        page.wait_for_selector("#model-choice", timeout=30_000)
        # The curated option renders once the store read lands (DOM query —
        # an <option> inside a CLOSED select is never "visible").
        page.wait_for_function(
            """() => !!document.querySelector('#model-choice option[value="acme/curated-x"]')""",
            timeout=30_000,
        )
        # The auto-default lands with the same render: the select sits on
        # "auto" (issue #34 — the untouched default is the system's pick,
        # not a blank option).
        page.wait_for_function(
            """() => document.querySelector('#model-choice').value === 'auto'""",
            timeout=30_000,
        )
        # The empty-value option still exists with an EMPTY label (issue
        # #32's contract): the follow-the-config escape hatch.
        default_text = page.evaluate(
            """() => document.querySelector('#model-choice option[value=""]').textContent"""
        )
        assert default_text.strip() == "", f"default option text: {default_text!r}"
        picker_text = page.evaluate(
            """() => document.querySelector('#model-choice').textContent"""
        )
        assert "Keep current config" not in picker_text, picker_text
        option_values = page.evaluate(
            """() => Array.from(document.querySelectorAll('#model-choice option')).map((o) => o.value)"""
        )
        assert option_values == ["", "auto", "acme/curated-x", "acme/curated-y"], option_values
    finally:
        _delete(_client, META_NS, "models")


def test_gate_decision_model_contract_through_the_picker(page, stack, _client):
    """Issue #32's contract AROUND the changed label — the picker's VALUES
    still drive the decision chain: an UNTOUCHED picker (value "") means NO
    override (the pin is left alone and the post-gate agent stage's session
    carries no model), while picking a curated model rewrites the pin's
    agent stages BEFORE the resume — the post-gate stage's session records
    it. (The label change must never touch this load-bearing contract.)"""
    stages = [
        {"id": "decplan", "kind": "plan"},
        {"id": "decgate", "kind": "gate"},
        {"id": "decimpl", "kind": "implement"},
    ]
    tids: list[str] = []
    _put(_client, META_NS, "models", {"models": ["acme/curated-x"]})
    try:
        # -- Phase A: the untouched picker (value "") = no override ----------
        tid_a = _run_to_gate(stack, "it-res-dec-a", stages, "decide-no-model")
        tids.append(tid_a)
        before = set(stack.mock_state()["sessions"])
        page.goto(f"{DASHBOARD_URL}/issues/{tid_a}")
        page.wait_for_selector("#gate-model", timeout=30_000)
        # Leave the picker on its empty default and approve. The decision
        # RE-QUEUES the thread at the top (issue #24): the queued banner
        # proves the DECISION item landed, then one dispatch pass of the
        # real worker resumes it (no resident worker on the IT stack — the
        # test_attention_sound pattern).
        page.get_by_role("button", name="Approve", exact=True).click()
        page.wait_for_selector("text=Decision registered:", timeout=20_000)
        _tick()
        # The post-gate agent stage starts a NEW session — model-less.
        new_sid: str | None = None
        deadline = time.time() + 60
        while time.time() < deadline:
            sessions = stack.mock_state()["sessions"]
            fresh = set(sessions) - before
            if fresh:
                new_sid = fresh.pop()
                break
            time.sleep(0.5)
        assert new_sid is not None, "the post-gate stage never started a session"
        # The client converts the stage's "provider/model-id" into a Model.Ref
        # ({"providerID", "id"}) at session creation — no override means NO
        # model ref at all (the server default).
        assert stack.mock_state()["sessions"][new_sid]["model"] is None, (
            "the no-override decision must leave the stage model-less: "
            f"{stack.mock_state()['sessions'][new_sid]!r}"
        )
        # ... and the pin is untouched (no work.model on any stage).
        pin_a = _pin_value(_client, tid_a)
        for s in (pin_a.get("config") or {}).get("stages", []):
            assert not (s.get("work") or {}).get("model"), pin_a

        # -- Phase B: a picked model rewrites the pin before the resume -----
        tid_b = _run_to_gate(stack, "it-res-dec-b", stages, "decide-model")
        tids.append(tid_b)
        page.goto(f"{DASHBOARD_URL}/issues/{tid_b}")
        page.wait_for_selector("#gate-model", timeout=30_000)
        page.wait_for_function(
            """() => !!document.querySelector('#gate-model option[value="acme/curated-x"]')""",
            timeout=30_000,
        )
        page.select_option("#gate-model", "acme/curated-x")
        # Queued-decision dispatch (as in phase A): the model rewrite lands
        # in the pin BEFORE the queue write, so the pin check below holds
        # the moment the banner lands; the tick is what gets the post-gate
        # stage running on the chosen model.
        page.get_by_role("button", name="Approve", exact=True).click()
        page.wait_for_selector("text=Decision registered:", timeout=20_000)
        _tick()
        # The pin's agent stages carry the chosen model (the rewrite happens
        # BEFORE the resume; the gate stage itself is untouched) ...
        pin_b: dict | None = None
        deadline = time.time() + 30
        while time.time() < deadline:
            pin_b = _pin_value(_client, tid_b)
            by_id = {s.get("id"): s for s in (pin_b or {}).get("config", {}).get("stages", [])}
            if (by_id.get("decimpl", {}).get("work") or {}).get("model") == "acme/curated-x":
                break
            time.sleep(0.5)
        by_id = {s.get("id"): s for s in (pin_b or {}).get("config", {}).get("stages", [])}
        assert (by_id.get("decimpl", {}).get("work") or {}).get("model") == "acme/curated-x", pin_b
        assert not (by_id.get("decgate", {}).get("work") or {}).get("model"), pin_b
        # ... and the post-gate stage's session records the chosen model —
        # as a Model.Ref ({"providerID", "id"}), the shape the client sends
        # at session creation (client.py's model-ref conversion).
        chosen_ref = {"providerID": "acme", "id": "curated-x"}
        deadline = time.time() + 60
        hit = False
        while time.time() < deadline:
            sessions = stack.mock_state()["sessions"]
            if any(s.get("model") == chosen_ref for s in sessions.values()):
                hit = True
                break
            time.sleep(0.5)
        assert hit, "the post-gate stage never ran on the chosen model"
    finally:
        for t in tids:
            _delete_thread(_client, t)
        _delete(_client, META_NS, "models")
        _delete(_client, CONFIGS_NS, "it-res-dec-a")
        _delete(_client, CONFIGS_NS, "it-res-dec-b")
