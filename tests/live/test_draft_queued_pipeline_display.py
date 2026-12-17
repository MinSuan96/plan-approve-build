"""LIVE integration tests — issue #19: "draft/queued issues show the WRONG
pipeline until they start".

The thread page rendered one node panel per stage of the thread's RESOLVED
pipeline config — but its resolution was ONE broad, CAPPED store search
(namespace prefix ``pipeline``, limit 300) that looked for the thread's pin
AND (for name-only pins) the config the pin points at INSIDE those ≤300
results. Under ``pipeline/*`` live unbounded namespaces (outputs accumulates
per-run items, sessions/pins one per thread ever created), so on a real
deployment the pin/config could fall outside the returned page and the
display silently degraded to the ``[plan]`` stub / the default pipeline.
Drafts are hit hardest: the new-issue page pins them NAME-ONLY (``pinIssueConfig``
with no model override writes ``{name}`` — no embedded config) and the server
upgrades the pin to a {name, config} snapshot only when the issue STARTS —
which is why the correct pipeline "only loads when they start".

What only a RUNNING system proves (the changed surface is dashboard CLIENT
code driving the real Aegra API — the unit suite cannot see any of it):

- a DRAFT issue pinned NAME-ONLY shows its config's stage panels + the
  ``config: <name>`` header chip on the thread page — before any run exists,
  with the ``[plan]`` stub gone;
- the same for a QUEUED issue;
- STRONG ANCHOR (repo anchor style): >300 filler items under the ``pipeline``
  prefix (seeded AFTER the thread's pin — Aegra orders search results
  newest-first, so the filler must be newer to push the pin/config past
  position 300) simulate the real accumulated-store state: the OLD capped
  search never sees the pin, so the test is RED on origin/main (stub panel,
  no chip) and GREEN with the targeted resolver;
- the resolver WRITES NOTHING: the pin stays NAME-ONLY after the page load +
  the state-read polling (a read must never (re-)create a pin — the same
  contract as the server's ``_resolve_config(pin_writes=False)``).

The stage ids are deliberately DISTINCT from the built-in default pipeline
(``plan2``/``gatex``/``implement2`` vs ``plan``/``gate1``/...) so a panel for
the resolved config can never be mistaken for the default's — and the
``[plan]`` stub's ``#panel-plan`` must be ABSENT once resolution lands.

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
"""

from __future__ import annotations

import os
import time

import httpx
import pytest

from tests.live.conftest import STACK_URL as STACK
from tests.live.conftest import dashboard_gate

QUEUE_NS = ["pipeline", "queue"]
PINS_NS = ["pipeline", "pins"]
CONFIGS_NS = ["pipeline", "configs"]

# The seeded config — stage ids DISTINCT from the built-in default pipeline
# (plan/gate1/implement/...), so the resolved panels can never be mistaken
# for the default's and the old [plan] stub is unmistakable. (Ids must match
# the server's STAGE_ID_PATTERN ^[a-z][a-z0-9_]*$ — the state write builds
# the graph and validates the resolved config, so a bad id 500s.)
CONFIG_NAME = "it-draft-pipeline-display"
STAGES = [
    {"id": "plan2", "kind": "plan"},
    {"id": "gatex", "kind": "gate"},
    {"id": "implement2", "kind": "implement"},
]

# The capped-search filler: >300 items under the ``pipeline`` prefix (the
# thread page's OLD broad search scanned exactly that prefix with limit 300).
# Aegra returns search results NEWEST-FIRST (verified against the real stack:
# the last-written items lead the page), so the filler is seeded AFTER the
# thread's pin/config — simulating the real deployment state (the thread was
# created a while ago; per-run output items accumulated on top of it). The
# 350 newer filler items then push the pin/config past position 300, the OLD
# code misses them and degrades to the [plan] stub — these tests go RED on
# origin/main — while the targeted resolver (exact namespace+key GETs) is
# unaffected and stays GREEN.
FILLER_NS = ["pipeline", "outputs", "it-pipeline-19-fill"]
FILLER_COUNT = 350

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _filler_key(n: int) -> str:
    return f"filler-{n:03d}"


def _seed_filler(client: httpx.Client) -> None:
    """Seed the capped-search filler (see FILLER_NS above — call it AFTER the
    thread's pin/config exist so the filler lands NEWER than them)."""
    for n in range(FILLER_COUNT):
        r = client.put(
            f"{STACK}/store/items",
            json={"namespace": FILLER_NS, "key": _filler_key(n), "value": {"i": n}},
        )
        assert r.status_code < 300, f"filler write failed: {r.status_code} {r.text}"


def _delete_filler(client: httpx.Client) -> None:
    """Teardown: remove every filler item (best effort — keys are known)."""
    for n in range(FILLER_COUNT):
        try:
            client.request(
                "DELETE",
                f"{STACK}/store/items",
                json={"namespace": FILLER_NS, "key": _filler_key(n)},
            )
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


def _pin_value(client: httpx.Client, tid: str) -> object:
    """The thread's pin value as the store holds it (via search — the pin
    namespace is tiny)."""
    r = client.post(
        f"{STACK}/store/items/search",
        json={"namespace_prefix": PINS_NS, "limit": 500},
    )
    assert r.status_code < 300, r.text
    item = next((i for i in r.json().get("items", []) if i["key"] == tid), None)
    return item["value"] if item else None


# --------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def seeded_store(_client: httpx.Client):
    """The store fixtures the flows need: the non-default config (the filler
    is seeded per test, AFTER each thread's pin — see FILLER_NS). Teardown
    removes everything it seeded."""
    try:
        r = _client.put(
            f"{STACK}/store/items",
            json={"namespace": CONFIGS_NS, "key": CONFIG_NAME, "value": {"name": CONFIG_NAME, "stages": STAGES}},
        )
        assert r.status_code < 300, r.text
        yield
    finally:
        _client.request("DELETE", f"{STACK}/store/items", json={"namespace": CONFIGS_NS, "key": CONFIG_NAME})


@pytest.fixture
def seeded_filler(_client: httpx.Client):
    """The capped-search filler, seeded per test AFTER the thread's pin
    exists (Aegra orders search results newest-first — the filler must be
    NEWER than the pin/config to push them off the old search's first page).
    Teardown removes every item it seeded."""
    try:
        yield lambda: _seed_filler(_client)
    finally:
        _delete_filler(_client)


@pytest.fixture(scope="module")
def page(seeded_store):
    """One logged-in browser page for the module. FAILS (never skips) without
    playwright, a password, or a reachable dashboard — same gate as
    test_issue_stop_edit."""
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
    """Seed a draft (or queued) thread the way the dashboard does: thread
    (graph + graph_id metadata) + NAME-ONLY config pin (the exact shape
    ``pinIssueConfig`` writes with no model override) + the draft state
    write. The registry lets the module teardown clean every thread + its
    store traces up."""
    made: list[tuple[str, bool]] = []

    def _make(tag: str, *, queued: bool = False) -> str:
        r = _client.post(
            f"{STACK}/threads",
            json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
        )
        assert r.status_code < 300, r.text
        tid = r.json()["thread_id"]
        made.append((tid, queued))
        r = _client.put(
            f"{STACK}/store/items",
            json={"namespace": PINS_NS, "key": tid, "value": {"name": CONFIG_NAME}},
        )
        assert r.status_code < 300, r.text
        r = _client.post(
            f"{STACK}/threads/{tid}/state",
            json={"values": {
                "title": f"Pipeline display {tag}",
                "issue": f"Draft/queued pipeline display issue ({tag}).",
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
    for tid, queued in made:
        _delete_thread(_client, tid)
        _client.request("DELETE", f"{STACK}/store/items", json={"namespace": PINS_NS, "key": tid})
        if queued:
            _client.request("DELETE", f"{STACK}/store/items", json={"namespace": QUEUE_NS, "key": tid})


# --------------------------------------------------------------------------
# assertions shared by the draft + queued flows
# --------------------------------------------------------------------------


def _assert_pinned_pipeline_rendered(page, tid: str, _client: httpx.Client) -> None:
    """The thread page shows the PINNED config's pipeline: one panel per
    stage of ``it-draft-pipeline-display`` (distinct ids), the ``[plan]``
    stub gone, the header chip naming the config — and the pin is still
    NAME-ONLY afterwards (the resolver wrote nothing)."""
    # The resolved config's panels — non-default stage ids, so they can only
    # come from the name-only pin's config (the old capped search would have
    # missed it entirely and rendered the [plan] stub instead).
    for stage in STAGES:
        page.wait_for_selector(f"#panel-{stage['id']}", timeout=20_000)
    # The old stub never outlives the resolution: #panel-plan (the [plan]
    # fallback's id) is absent once the real panels rendered.
    page.wait_for_selector("#panel-plan", state="detached", timeout=20_000)
    # The header chip names the resolved config.
    chip = page.get_by_title("Pipeline config this thread runs")
    chip.wait_for(state="visible", timeout=20_000)
    assert CONFIG_NAME in (chip.inner_text() or ""), f"chip text: {chip.inner_text()!r}"
    # The resolver WRITES NOTHING: the pin is still the name-only shape the
    # new-issue page wrote (a read must never re-create/upgrade a pin — the
    # server upgrades it only when the issue starts).
    assert _pin_value(_client, tid) == {"name": CONFIG_NAME}, (
        "the thread page's config resolution wrote to the pin — a display "
        "read must never (re-)create a pin"
    )


# --------------------------------------------------------------------------
# tests
# --------------------------------------------------------------------------


def test_draft_thread_page_shows_the_pinned_config_pipeline(page, seed_thread, seeded_filler, _client):
    """THE issue, draft side: an issue at ``status: draft`` with the
    name-only pin the new-issue page writes shows its config's panels + chip
    on the thread page — BEFORE it starts (the server snapshots the pin only
    at start; the old broad capped search missed the pin/config under the
    accumulated pipeline/* items and showed the [plan] stub instead)."""
    tid = seed_thread("draft")
    # Newer than the pin: the old capped search misses it (red on origin/main).
    seeded_filler()
    page.goto(f"{DASHBOARD_URL}/issues/{tid}")
    page.wait_for_selector("text=Not started", timeout=20_000)
    _assert_pinned_pipeline_rendered(page, tid, _client)


def test_queued_thread_page_shows_the_pinned_config_pipeline(page, seed_thread, seeded_filler, _client):
    """THE issue, queued side: same contract while the issue waits in the
    queue (``status: queued`` + queue item) — the pipeline it will run is on
    screen before the dispatcher starts it."""
    tid = seed_thread("queued", queued=True)
    seeded_filler()
    page.goto(f"{DASHBOARD_URL}/issues/{tid}")
    page.wait_for_selector("text=In queue", timeout=20_000)
    _assert_pinned_pipeline_rendered(page, tid, _client)
