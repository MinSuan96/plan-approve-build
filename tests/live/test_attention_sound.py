"""LIVE integration tests — notification sounds: the two attention chimes.

What only a RUNNING system proves (the changed surface is dashboard CLIENT
code reacting to poll diffs — the unit suite's static pins cannot see any
of it):

- the issues page's "Needs your attention" chime: a thread NEWLY entering
  the attention list makes the page play the chime EXACTLY ONCE (one
  ``AudioContext.resume()`` per chime), and the next poll stays SILENT for
  the same item (no repeat chime while it sits there);
- the thread page's human-input chime: an issue running with the page open
  and no interrupt chimes EXACTLY ONCE when its gate interrupt arrives —
  and reloading the already-paused thread page does NOT chime (the
  first-load silent seed).

The testing stage extended the module with the remaining claims on the
changed surface, each proven against the running stack:

- the first-fetch silent seed PROVEN (not just reset around): threads
  ALREADY awaiting a gate before the page loads never chime, on load nor
  on the polls after;
- the persisted mute preference (``pab_sound_muted``): while set, a new
  attention item stays silent; clearing it restores the chime;
- the batch rule: several threads newly entering attention in one poll
  cycle chime ONCE (not once per item), and the next poll stays silent;
- the escalation decision point is a human-input event too: an escalation
  interrupt (a stage's hard failure) arriving on an open thread page chimes
  exactly once — and the synthesis itself completed (two oscillator notes
  recorded per chime);
- a gate decision CLEARING the interrupt never chimes: approving the gate
  through the card's own button (which re-queues the issue at the top —
  issue #24 — and the dispatcher resumes it) leaves the counter untouched.

NOTE (testing stage, live run against the head as committed): the issues-
page chime was solid — every issues-page test above passes. The THREAD-page
chime was BROKEN there: the first interrupt after a page load chimed only
when the stages store-read's effect re-run happened to land after the first
state fetch (a millisecond race — observed silent in 5 of 6 natural runs
with the gate card rendering fine), so the first arriving interrupt fell
into the silent fresh-thread seed branch. The fix (implementation stage):
a DEDICATED seed effect in ``app/issues/[id]/page.tsx`` records the
per-thread interrupt mark the moment the thread's first state render lands
(keyed on ``state``/``threadId``, behind the stale-state guard), so the
first interrupt arriving after the load always finds a seeded mark and
chimes. The three thread-page tests below pinned that intended behavior
while it was red; the module is green against the fixed head (verified
across repeated full live runs plus 3 consecutive runs of the thread-page
subset).

The chime itself is synthesized (``dashboard/lib/notification-sound.ts``);
headless Chromium has no audible output anyway, so the test replaces
``window.AudioContext`` with a recording stub (installed via
``add_init_script`` BEFORE any page script) and counts its ``resume()``
calls — one per ``playAttentionChime()``. The recorded plays live in
``sessionStorage`` so they SURVIVE the reload in the second test (which is
the point: the reload must add nothing).

Boot the stack per :mod:`tests.live.conftest` (isolated Postgres, mock
OpenCode, ``aegra serve``), THEN the dashboard from the checkout under test
pointed at the SAME stack::

    cd dashboard
    $env:AEGRA_URL="http://127.0.0.1:2097"; $env:DASHBOARD_PASSWORD="<pw>"
    npm run dev -- --port 3123

Run with the live gate open (env knobs per conftest/module docstring)::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run --with playwright pytest tests/live/test_attention_sound.py -q

The browser tests FAIL loudly (never skip) without playwright,
``PAB_DASHBOARD_PASSWORD``, or a reachable dashboard — a missing dashboard
setup is a setup error, not a silent skip.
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

PINS_NS = ["pipeline", "pins"]
CONFIGS_NS = ["pipeline", "configs"]
QUEUE_NS = ["pipeline", "queue"]

PLAN_STAGE = {"id": "plan", "kind": "plan"}
GATE1 = {"id": "gate1", "kind": "gate"}

CONFIG = "it-attention-sound"


def _tick() -> None:
    """One dispatch pass of the REAL worker against the REAL stack. The
    gate card's decision no longer resumes the run directly (issue #24 —
    the paused thread holds no slot): it re-queues the thread AT THE TOP,
    and the dispatcher is what resumes it.

    ``asyncio.run`` needs NO loop on the calling thread — and the browser
    module's Playwright sync API keeps one RUNNING there (its greenlet
    bridge drives the async side on the thread's loop), so when a loop is
    already running the pass goes to a fresh loop in a worker thread
    instead (the ``test_agent_error_escalation`` pattern). Both call
    shapes behave identically."""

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

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

# The recording AudioContext stub. Installed as an INIT script (before any
# page script) on the browser context. ``resume()`` stands for one chime
# (``playAttentionChime`` resumes exactly once per play); the counter lives
# in sessionStorage so it survives reloads within the tab.
SOUND_STUB = """
(() => {
  const KEY = "__pabSoundPlays";
  const load = () => {
    try { return JSON.parse(sessionStorage.getItem(KEY) ?? "[]"); }
    catch { return []; }
  };
  window.__soundPlays = load();
  window.__resetSoundPlays = () => {
    window.__soundPlays = [];
    try { sessionStorage.removeItem(KEY); } catch {}
  };
  const record = (kind) => {
    window.__soundPlays.push(kind);
    try { sessionStorage.setItem(KEY, JSON.stringify(window.__soundPlays)); }
    catch {}
  };
  class FakeAudioContext {
    constructor() {
      this.state = "running";
      this.currentTime = 0;
      this.destination = {};
    }
    resume() { record("resume"); this.state = "running"; return Promise.resolve(); }
    suspend() { this.state = "suspended"; return Promise.resolve(); }
    createOscillator() {
      record("oscillator");
      return {
        type: "sine",
        frequency: { value: 0 },
        connect: (node) => node,
        start: () => {},
        stop: () => {},
      };
    }
    createGain() {
      return {
        gain: {
          setValueAtTime: () => {},
          exponentialRampToValueAtTime: () => {},
        },
        connect: (node) => node,
      };
    }
  }
  window.AudioContext = FakeAudioContext;
})();
"""


def _chimes(page) -> int:
    """Chimes played since the last reset (one ``resume()`` per chime)."""
    return page.evaluate("() => window.__soundPlays").count("resume")


def _plays(page) -> list[str]:
    """The FULL recorded log since the last reset. Each chime contributes
    one ``resume()`` (the autoplay-policy unlock) plus TWO ``oscillator``
    records — the A5 + E6 notes ``tone()`` schedules — so the oscillator
    count also proves the synthesis path ran to completion (an exception
    swallowed inside the chime would drop notes)."""
    return page.evaluate("() => window.__soundPlays")


def _reset(page) -> None:
    page.evaluate("() => window.__resetSoundPlays()")


def _wait_for_chime(page, *, timeout: float = 25.0) -> int:
    """Poll the page's play counter until it moves (or the timeout hits)."""
    deadline = time.time() + timeout
    while time.time() < deadline and _chimes(page) == 0:
        page.wait_for_timeout(500)
    return _chimes(page)


def _delete_thread(client: httpx.Client, tid: str) -> None:
    """Best-effort thread cleanup (cancel live runs first, like the other
    live modules' teardown)."""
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


# --------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def seeded_store(_client: httpx.Client):
    """The store fixtures the run-based test needs: one pipeline config
    (plan -> gate1) and the servers registry pointing every role at the mock
    OpenCode server. Teardown removes everything it seeded."""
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
        r = _client.put(
            f"{STACK}/store/items",
            json={
                "namespace": CONFIGS_NS,
                "key": CONFIG,
                "value": {"name": CONFIG, "stages": [PLAN_STAGE, GATE1]},
            },
        )
        assert r.status_code < 300, r.text
        yield
    finally:
        _client.request("DELETE", f"{STACK}/store/items", json={"namespace": CONFIGS_NS, "key": CONFIG})
        for role in ("dev", "test", "production"):
            _client.request("DELETE", f"{STACK}/store/items", json={"namespace": ["pipeline", "servers"], "key": role})


@pytest.fixture(scope="module")
def page(seeded_store):
    """One logged-in browser page for the module, with the SOUND STUB
    installed as an init script (it must replace ``window.AudioContext``
    before ANY page script runs). FAILS (never skips) without playwright, a
    password, or a reachable dashboard — same gate as the other dashboard
    live modules."""
    pw = dashboard_gate(DASHBOARD_URL, DASHBOARD_PASSWORD)

    driver = pw.sync_playwright().start()
    browser = driver.chromium.launch(headless=True)
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    ctx.add_init_script(SOUND_STUB)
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
def seed_thread(_client: httpx.Client):
    """Seed a pipeline thread the way the dashboard does (thread + config pin
    + state write); the factory's teardown removes every thread + pin it
    made."""
    made: list[str] = []

    def _make(tag: str, *, status: str) -> str:
        r = _client.post(
            f"{STACK}/threads",
            json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
        )
        assert r.status_code < 300, r.text
        tid = r.json()["thread_id"]
        made.append(tid)
        r = _client.put(
            f"{STACK}/store/items",
            json={"namespace": PINS_NS, "key": tid, "value": {"name": CONFIG}},
        )
        assert r.status_code < 300, r.text
        r = _client.post(
            f"{STACK}/threads/{tid}/state",
            json={"values": {
                "title": f"Attention sound {tag}",
                "issue": f"Description of the {tag} issue.",
                "repo": "demo",
                "plan": "",
                "gate": None,
                "feedback": None,
                "round": 0,
                "status": status,
            }},
        )
        assert r.status_code < 300, r.text
        return tid

    yield _make
    for tid in made:
        _delete_thread(_client, tid)
        _client.request("DELETE", f"{STACK}/store/items", json={"namespace": PINS_NS, "key": tid})
        # The thread's QUEUE item goes with it: a decision clicked through
        # the card re-queues the thread (issue #24), and a leaked item —
        # worse, an ``order``-carrying one that sorts ahead of everything —
        # would poison the queue state the next module's tests assert on.
        _client.request("DELETE", f"{STACK}/store/items", json={"namespace": QUEUE_NS, "key": tid})


# --------------------------------------------------------------------------
# tests
# --------------------------------------------------------------------------


def test_new_attention_item_chimes_once_and_stays_flat(page, _client, seed_thread):
    """THE issues-page issue: a thread newly entering "Needs your attention"
    chimes EXACTLY ONCE on the poll that spots it (the first fetch seeds
    silently — the pre-existing backlog never chimes), and the next poll
    stays SILENT for the same item."""
    page.goto(f"{DASHBOARD_URL}/issues")
    # The "All issues" section is lazy-loaded — hidden on every load behind a
    # reveal button — so its header (the first-fetch-complete signal below)
    # only renders once revealed.
    page.get_by_role("button", name="Show all issues").click()
    # Wait until the FIRST fetch is provably complete: the header reads
    # "All issues (…)" WHILE loading and only shows the numeric count once
    # the response landed — and the silent first-fetch seed runs in the same
    # synchronous refresh pass that sets the rows. Resetting on the bare
    # "All issues" text raced the seed below INTO that first fetch (the
    # item then counted as pre-existing backlog and never chimed — the
    # flake the testing stage's live run caught).
    page.wait_for_selector("text=/All issues \\(\\d+\\)/", timeout=25_000)
    _reset(page)

    # A state-only seed is NOT an attention candidate: detection is
    # SEARCH-DRIVEN off the thread's RUN status (interrupted/error), and a
    # thread never run reports run status idle. Seed it, then run the real
    # pipeline to the gate1 pause so the thread GENUINELY enters attention
    # on a poll AFTER the silent first-fetch seed.
    tid = seed_thread("attention-chime", status="queued")
    _start_run_and_wait_interrupt(_client, tid, "gate1")

    # The next poll (<= 10s) diffs the attention set: the item is new ->
    # the section appears AND one chime plays.
    page.wait_for_selector("text=Needs your attention", timeout=25_000)
    assert _wait_for_chime(page) == 1, "the new attention item did not chime exactly once"

    # One more poll cycle later the SAME item must stay silent (the
    # seen-set diff already consumed it).
    page.wait_for_timeout(12_000)
    assert _chimes(page) == 1, "the chime repeated for an item that was already announced"


def test_thread_page_chimes_once_when_gate_arrives(page, _client, seed_thread):
    """THE thread-page issue: an issue sitting at the queue with the thread
    page open chimes EXACTLY ONCE when its gate interrupt arrives (the
    poller delivers the pause -> "a human input is needed"), and reloading
    the already-paused page does NOT chime (the first-load silent seed)."""
    # "queued" keeps the page's poller alive (the dispatcher's handover
    # shape): the external run's checkpoints flip the status the moment it
    # starts, and the gate pause lands on a poll.
    tid = seed_thread("thread-chime", status="queued")
    page.goto(f"{DASHBOARD_URL}/issues/{tid}")
    page.wait_for_selector("text=In queue", timeout=20_000)
    _reset(page)

    # Start the run the way the dispatcher does: the mock OpenCode server
    # serves the plan stage, and the pipeline pauses at gate1.
    r = _client.post(
        f"{STACK}/threads/{tid}/runs",
        json={"assistant_id": "pipeline", "input": {"status": "planning"}},
        timeout=120,
    )
    assert r.status_code < 300, r.text
    deadline = time.time() + 90
    state: dict = {}
    while time.time() < deadline:
        state = _client.get(f"{STACK}/threads/{tid}/state").json()
        interrupts = state.get("interrupts") or []
        if interrupts and interrupts[0].get("value", {}).get("kind") == "gate1":
            break
        time.sleep(1)
    else:
        pytest.fail(f"the run never paused at gate1: {state}")

    # The thread page's poller (2s) delivers the interrupt -> one chime.
    assert _wait_for_chime(page, timeout=20.0) == 1, (
        "the arriving gate interrupt did not chime exactly once"
    )

    # Reload the ALREADY-PAUSED page: the gate card renders, but the silent
    # first-load seed must keep the counter flat (the stub's counter lives
    # in sessionStorage, so it survives the reload).
    page.reload()
    page.wait_for_selector("[data-interrupt-id]", timeout=20_000)
    page.wait_for_timeout(3_000)
    assert _chimes(page) == 1, "reloading an already-paused thread page chimed again"


def test_existing_backlog_seeds_silently(page, _client, seed_thread):
    """The first-fetch silent seed PROVEN (not just reset around): threads
    ALREADY awaiting a gate before the page loads never chime — neither on
    the load itself nor on the polls after. A backlog must not announce
    itself on page open."""
    # Both threads must be GENUINE attention candidates (run status
    # interrupted) BEFORE the page loads, so the first fetch counts them as
    # pre-existing backlog: a state-only seed reports run status idle and is
    # never a candidate. Run each to the gate1 pause first.
    _start_run_and_wait_interrupt(
        _client, seed_thread("backlog one", status="queued"), "gate1"
    )
    _start_run_and_wait_interrupt(
        _client, seed_thread("backlog two", status="queued"), "gate1"
    )
    # Reset BEFORE the navigation: sessionStorage survives the reload, so
    # any chime the first fetch (or a later poll) would play lands in the
    # count.
    _reset(page)
    page.goto(f"{DASHBOARD_URL}/issues")
    page.wait_for_selector("text=Attention sound backlog one", timeout=25_000)
    page.wait_for_selector("text=Attention sound backlog two", timeout=25_000)
    # Two full poll cycles (10s each): the seen-set diff must stay empty.
    page.wait_for_timeout(22_000)
    assert _chimes(page) == 0, (
        "the pre-existing attention backlog chimed on load or poll"
    )


def test_muted_preference_silences_chime_until_cleared(page, _client, seed_thread):
    """The persisted mute preference (``pab_sound_muted``): while set, a
    newly-entering attention item stays SILENT; clearing the preference
    restores the chime for the next new item (the flag is read per play —
    ``isSoundMuted`` inside ``playAttentionChime``)."""
    page.goto(f"{DASHBOARD_URL}/issues")
    # The "All issues" section is lazy-loaded (hidden on every load): reveal
    # it so its header — the first-fetch-complete signal — renders.
    page.get_by_role("button", name="Show all issues").click()
    page.wait_for_selector("text=/All issues \\(\\d+\\)/", timeout=25_000)
    _reset(page)
    try:
        page.evaluate("() => localStorage.setItem('pab_sound_muted', '1')")
        # A state-only seed is never an attention candidate (run status
        # idle); run it to the gate1 pause. Waiting for its title keeps it
        # out of the unmuted probe's poll cycle (no batch mixing).
        tid = seed_thread("silenced probe", status="queued")
        _start_run_and_wait_interrupt(_client, tid, "gate1")
        page.wait_for_selector("text=Attention sound silenced probe", timeout=25_000)
        # Grace for the diff pass that announced it: silence, per the flag.
        page.wait_for_timeout(1_500)
        assert _chimes(page) == 0, (
            "the muted preference did not silence the new attention chime"
        )

        page.evaluate("() => localStorage.removeItem('pab_sound_muted')")
        tid = seed_thread("unmuted probe", status="queued")
        _start_run_and_wait_interrupt(_client, tid, "gate1")
        assert _wait_for_chime(page) == 1, (
            "clearing the mute did not restore the chime for the next item"
        )
    finally:
        page.evaluate("() => localStorage.removeItem('pab_sound_muted')")


def test_batch_of_new_attention_items_chimes_once(page, _client, seed_thread):
    """The batch rule: several threads NEWLY entering attention in one poll
    cycle chime ONCE — not once per item (matching the capped toasts) — and
    the poll after the batch stays silent for all of them."""
    page.goto(f"{DASHBOARD_URL}/issues")
    # The "All issues" section is lazy-loaded (hidden on every load): reveal
    # it so its header — the first-fetch-complete signal — renders.
    page.get_by_role("button", name="Show all issues").click()
    page.wait_for_selector("text=/All issues \\(\\d+\\)/", timeout=25_000)
    _reset(page)
    # Both threads must enter the attention set within ONE poll cycle so the
    # batch rule fires once. A state-only seed reports run status idle and is
    # never a candidate, so both are run to the gate1 pause; the two runs land
    # well inside a single poll interval, and the focus event forces the diff
    # the moment both are candidates.
    tid_a = seed_thread("batch alpha", status="queued")
    tid_b = seed_thread("batch beta", status="queued")
    _start_run_and_wait_interrupt(_client, tid_a, "gate1")
    _start_run_and_wait_interrupt(_client, tid_b, "gate1")
    page.evaluate("() => window.dispatchEvent(new Event('focus'))")
    page.wait_for_selector("text=Attention sound batch alpha", timeout=25_000)
    page.wait_for_selector("text=Attention sound batch beta", timeout=25_000)
    assert _wait_for_chime(page) == 1, (
        "a batch of new attention items did not chime exactly once"
    )
    # One more poll cycle: both items sit in the seen-set — silence.
    page.wait_for_timeout(11_500)
    assert _chimes(page) == 1, "the batch chime repeated on a later poll"


def _start_run_and_wait_interrupt(
    client: httpx.Client, tid: str, kind: str
) -> dict:
    """Start the queued thread's run the way the dispatcher does and wait
    until it pauses at the given interrupt kind (gate id or "escalation")."""
    r = client.post(
        f"{STACK}/threads/{tid}/runs",
        json={"assistant_id": "pipeline", "input": {"status": "planning"}},
        timeout=120,
    )
    assert r.status_code < 300, r.text
    deadline = time.time() + 90
    state: dict = {}
    while time.time() < deadline:
        state = client.get(f"{STACK}/threads/{tid}/state").json()
        interrupts = state.get("interrupts") or []
        if interrupts and interrupts[0].get("value", {}).get("kind") == kind:
            return state
        time.sleep(1)
    raise AssertionError(f"the run never paused at {kind}: {state}")


def test_thread_page_chimes_when_escalation_arrives(page, _client, seed_thread):
    """The escalation decision point is a human-input event too: with the
    thread page open, an ESCALATION interrupt (here: the plan stage's agent
    prompt hard-fails -> stage_error) chimes EXACTLY ONCE on arrival — the
    same path a gate pause takes. The play log also pins the synthesis:
    every chime records TWO oscillators (the A5 + E6 notes), so a swallowed
    error inside the chime cannot pass unnoticed."""
    tid = seed_thread("escalation chime", status="queued")
    page.goto(f"{DASHBOARD_URL}/issues/{tid}")
    page.wait_for_selector("text=In queue", timeout=20_000)
    _reset(page)

    # Arm the hard failure: the next agent prompt (the plan stage's) dies.
    r = _client.post(f"{MOCK}/_mock/fail", json={"prompts": 1, "shells": 0})
    assert r.status_code == 200, r.text
    try:
        _start_run_and_wait_interrupt(_client, tid, "escalation")
        # The page's poller (2s) delivers the escalation -> one chime.
        assert _wait_for_chime(page, timeout=20.0) == 1, (
            "the arriving escalation interrupt did not chime exactly once"
        )
        plays = _plays(page)
        assert plays.count("oscillator") == 2 * plays.count("resume"), (
            f"the chime synthesis did not complete: {plays}"
        )
    finally:
        # Disarm the scripted failure for whatever runs next.
        _client.post(f"{MOCK}/_mock/fail", json={"prompts": 0, "shells": 0})


def test_gate_decision_clearing_interrupt_stays_silent(page, _client, seed_thread):
    """A decision CLEARING the interrupt never chimes: after the gate pause
    chimed once, approving it through the card's own button (the real user
    flow — the decision re-queues the issue at the top, the dispatcher
    resumes it, and the page's poller then delivers the cleared state)
    must leave the counter untouched."""
    tid = seed_thread("decision chime", status="queued")
    page.goto(f"{DASHBOARD_URL}/issues/{tid}")
    page.wait_for_selector("text=In queue", timeout=20_000)
    _reset(page)

    _start_run_and_wait_interrupt(_client, tid, "gate1")
    assert _wait_for_chime(page, timeout=20.0) == 1, (
        "the arriving gate interrupt did not chime exactly once"
    )

    # Approve via the gate card's own button: the decision RE-QUEUES the
    # issue at the top (issue #24 — the paused thread holds no slot, so
    # the decision waits for a dispatcher slot like any queue item). The
    # banner proves the item landed; the tick dispatches it — the run
    # resumes and completes (config is plan -> gate1, so approval ends
    # it), and the interrupt clears.
    page.wait_for_selector("[data-interrupt-id]", timeout=20_000)
    page.click("[data-interrupt-id] button:text-is('Approve')")
    page.wait_for_selector("text=Decision registered:", timeout=20_000)
    _tick()
    page.wait_for_selector("[data-interrupt-id]", state="detached", timeout=60_000)
    # Give the poller a couple of ticks on the cleared state: the effect
    # re-runs with no interrupt — the guard must keep it silent.
    page.wait_for_timeout(5_000)
    assert _chimes(page) == 1, (
        "clearing the interrupt by decision chimed again"
    )
