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
    $env:AEGRA_URL="http://127.0.0.1:2027"; $env:DASHBOARD_PASSWORD="<pw>"
    npm run dev -- --port 3123

Run with the live gate open (env knobs per conftest/module docstring)::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run --with playwright pytest tests/live/test_attention_sound.py -q

The browser tests SKIP without playwright, ``PAB_DASHBOARD_PASSWORD``, or a
reachable dashboard — the unit suite stays server-free and browser-free by
design.
"""

from __future__ import annotations

import os
import time

import httpx
import pytest

from tests.live.conftest import MOCK_URL as MOCK
from tests.live.conftest import STACK_URL as STACK

PINS_NS = ["pipeline", "pins"]
CONFIGS_NS = ["pipeline", "configs"]

PLAN_STAGE = {"id": "plan", "kind": "plan"}
GATE1 = {"id": "gate1", "kind": "gate"}

CONFIG = "it-attention-sound"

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
    before ANY page script runs). Skips (not fails) without playwright, a
    password, or a reachable dashboard — same gate as the other dashboard
    live modules."""
    pw = pytest.importorskip(
        "playwright.sync_api",
        reason="playwright package required (uv run --with playwright pytest ...)",
    )
    try:
        probe = httpx.get(f"{DASHBOARD_URL}/login", timeout=5)
        reachable = probe.status_code == 200
    except Exception:  # noqa: BLE001
        reachable = False
    if not reachable:
        pytest.skip(f"dashboard not reachable at {DASHBOARD_URL} — see module docstring")
    if not DASHBOARD_PASSWORD:
        pytest.skip("PAB_DASHBOARD_PASSWORD not set — see module docstring")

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


# --------------------------------------------------------------------------
# tests
# --------------------------------------------------------------------------


def test_new_attention_item_chimes_once_and_stays_flat(page, _client, seed_thread):
    """THE issues-page issue: a thread newly entering "Needs your attention"
    chimes EXACTLY ONCE on the poll that spots it (the first fetch seeds
    silently — the pre-existing backlog never chimes), and the next poll
    stays SILENT for the same item."""
    page.goto(f"{DASHBOARD_URL}/issues")
    page.wait_for_selector("text=All threads", timeout=20_000)
    # The page's first fetch has seeded the attention set silently by now —
    # reset the counter so only the new item below counts.
    _reset(page)

    tid = seed_thread("attention-chime", status="awaiting_gate")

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
