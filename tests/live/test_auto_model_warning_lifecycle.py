"""LIVE integration tests — issue #45's warning lifecycle and live metadata.

These tests exercise the surfaces that only a RUNNING system proves:

- the dashboard's same-origin active-session proxy really speaks HTTP Basic
  to the OpenCode server, reads ``/api/session/active`` plus each session's
  pinned model, and passes a wrong password through as 401;
- a real graph run publishes its resolved model on the store's session
  tracking item (before the stage returns);
- the thread page's metadata row prefers that live tracked model over an
  older completed ``stage_models`` entry;
- choosing a model from the degraded-load banner updates the issue's pin,
  writes the store-backed dismissal, survives a reload, and stays usable at
  a 360px viewport;
- the visible ``all_in_use`` warning re-checks on its short delay, retires
  when a curated model becomes idle, and never calls the expensive
  ``/api/experimental/generate/text`` availability probe.

Boots per :mod:`tests.live.conftest`. Run with the gate open::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run --with playwright pytest tests/live/test_auto_model_warning_lifecycle.py -q
"""

from __future__ import annotations

import base64
import json
import os
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Iterator
from contextlib import contextmanager

import httpx
import pytest

from tests.live.conftest import MOCK_URL, STACK_URL as STACK, dashboard_gate

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

PINS_NS = ["pipeline", "pins"]
META_NS = ["pipeline", "meta"]
SERVERS_NS = ["pipeline", "servers"]
SESSIONS_NS = ["pipeline", "sessions"]
MODEL_WARNINGS_NS = ["pipeline", "model_warnings"]

MODEL_A = "acme/auto-a"
MODEL_B = "acme/beta"
LIVE_MODEL = "acme/live-in-use"
OLD_MODEL = "acme/completed-earlier"


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _put(client: httpx.Client, namespace: list[str], key: str, value: object) -> None:
    r = client.put(
        f"{STACK}/store/items",
        json={"namespace": namespace, "key": key, "value": value},
    )
    assert r.status_code < 300, f"store put {namespace}/{key} failed: {r.status_code} {r.text}"


def _get(client: httpx.Client, namespace: list[str], key: str) -> object:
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
        client.request(
            "DELETE",
            f"{STACK}/store/items",
            json={"namespace": namespace, "key": key},
        )
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


def _delete_thread(client: httpx.Client, tid: str) -> None:
    try:
        r = client.delete(f"{STACK}/threads/{tid}")
        if r.status_code >= 400:
            rr = client.get(f"{STACK}/threads/{tid}/runs")
            for run in rr.json() if rr.status_code < 300 else []:
                client.post(f"{STACK}/threads/{tid}/runs/{run['run_id']}/cancel")
            time.sleep(1)
            client.delete(f"{STACK}/threads/{tid}")
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


def _mock_active(client: httpx.Client, sessions: dict) -> None:
    r = client.post(f"{MOCK_URL}/_mock/active", json={"sessions": sessions})
    assert r.status_code == 200, r.text


def _mock_reset(client: httpx.Client) -> None:
    r = client.post(f"{MOCK_URL}/_mock/reset")
    assert r.status_code == 200, r.text


def _auto_config(name: str) -> dict:
    return {
        "name": name,
        "stages": [
            {"id": "plan", "kind": "plan", "work": {"model": "auto"}},
            {"id": "gate1", "kind": "gate"},
        ],
    }


def _create_thread(client: httpx.Client) -> str:
    """Create a thread with BOTH graph metadata keys this Aegra version needs
    before a seeded state write is accepted."""
    r = client.post(
        f"{STACK}/threads",
        json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
    )
    assert r.status_code < 300, f"thread create failed: {r.status_code} {r.text}"
    return r.json()["thread_id"]


def _seed_warning_thread(
    client: httpx.Client,
    stack,
    *,
    warning_at: str,
    status: str = "awaiting_gate",
    stage_models: dict | None = None,
) -> str:
    """A paused thread whose state carries an ``all_in_use`` warning, with the
    pin, curated pool, role server (HTTP Basic password), and live tracking
    item the thread page needs. Returns the thread id."""
    tid = _create_thread(client)
    _put(
        client,
        META_NS,
        "models",
        {"models": [MODEL_A, MODEL_B]},
    )
    _put(
        client,
        SERVERS_NS,
        "dev",
        {
            "url": MOCK_URL,
            "workspace": "/repo",
            "password": DASHBOARD_PASSWORD,
        },
    )
    config_name = f"it-auto-model-warning-{tid}"
    config = _auto_config(config_name)
    _put(
        client,
        PINS_NS,
        tid,
        {"name": config_name, "config": config},
    )
    _put(
        client,
        [*SESSIONS_NS, tid],
        "plan",
        {
            "session": "ses-tracked-plan",
            "role": "dev",
            "model": MODEL_A,
            "at": warning_at,
        },
    )
    r = client.post(
        f"{STACK}/threads/{tid}/state",
        json={
            "values": {
                "title": "Auto model warning lifecycle",
                "issue": "Seed a thread for the warning lifecycle.",
                "repo": "demo",
                "plan": "",
                "gate": None,
                "feedback": None,
                "round": 1,
                "status": status,
                "config_name": config_name,
                "model_warning": {
                    "node": "plan",
                    "reason": "all_in_use",
                    "model": MODEL_A,
                    "active": 2,
                    "at": warning_at,
                },
                **({"stage_models": stage_models} if stage_models is not None else {}),
                "timeline": [],
            }
        },
    )
    assert r.status_code < 300, f"state write failed: {r.status_code} {r.text}"
    return tid


def _wait_for(predicate, timeout: float = 20.0, interval: float = 0.5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return predicate()


@contextmanager
def _basic_auth_opencode_server(password: str) -> Iterator[dict]:
    """A tiny real HTTP OpenCode stand-in that REQUIRES ``opencode:<password>``
    Basic auth and serves the two session-listing routes the proxy uses."""
    expected = base64.b64encode(f"opencode:{password}".encode()).decode()
    observed: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args) -> None:  # silence stderr noise
            return

        def _json(self, status: int, payload: object) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 - stdlib API
            observed.append(self.path)
            if self.headers.get("authorization") != f"Basic {expected}":
                self._json(401, {"error": "unauthorized"})
                return
            if self.path == "/api/session/active":
                self._json(200, {"data": {"ses_auth_1": {"type": "running"}}})
                return
            if self.path == "/api/session/ses_auth_1":
                self._json(
                    200,
                    {
                        "data": {
                            "id": "ses_auth_1",
                            "model": {"providerID": "acme", "id": "alpha"},
                        }
                    },
                )
                return
            self._json(404, {"error": "not found"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield {"url": f"http://127.0.0.1:{server.server_port}", "observed": observed}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture(scope="module")
def page():
    """One logged-in browser page for the module. FAILS (never skips) without
    Playwright, the dashboard password, or a reachable dashboard."""
    dashboard_gate(DASHBOARD_URL, DASHBOARD_PASSWORD)
    import playwright.sync_api as pw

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
    """Track created threads and store items for teardown."""
    threads: list[str] = []
    items: list[tuple[list[str], str]] = []
    yield threads, items
    for tid in threads:
        _delete_thread(_client, tid)
        for namespace, key in [
            (PINS_NS, tid),
            ([*SESSIONS_NS, tid], "plan"),
            (MODEL_WARNINGS_NS, tid),
        ]:
            _delete(_client, namespace, key)
    _delete(_client, META_NS, "models")
    for namespace, key in items:
        _delete(_client, namespace, key)


# --------------------------------------------------------------------------
# 1. The active-session proxy and real graph tracking publication
# --------------------------------------------------------------------------


def test_active_sessions_proxy_uses_basic_auth_and_session_routes_only(_client: httpx.Client) -> None:
    """The new same-origin route really sends ``Authorization: Basic
    opencode:<password>``, reads the active listing and each session record,
    and surfaces a wrong password as 401. It never needs a generation route."""
    dashboard_gate(DASHBOARD_URL, DASHBOARD_PASSWORD)
    with _basic_auth_opencode_server(DASHBOARD_PASSWORD) as server:
        authed = httpx.Client(timeout=20)
        try:
            login = authed.post(
                f"{DASHBOARD_URL}/api/login",
                json={"password": DASHBOARD_PASSWORD},
            )
            assert login.status_code < 300, login.text

            ok = authed.post(
                f"{DASHBOARD_URL}/api/servers/active-sessions",
                json={"url": server["url"], "password": DASHBOARD_PASSWORD},
            )
            assert ok.status_code == 200, ok.text
            assert ok.json() == {
                "sessions": [{"id": "ses_auth_1", "model": "acme/alpha"}]
            }
            assert server["observed"] == [
                "/api/session/active",
                "/api/session/ses_auth_1",
            ], server["observed"]

            wrong = authed.post(
                f"{DASHBOARD_URL}/api/servers/active-sessions",
                json={"url": server["url"], "password": "wrong-password"},
            )
            assert wrong.status_code == 401, wrong.text
        finally:
            authed.close()


def test_real_agent_run_publishes_the_resolved_model_to_tracking(
    stack, _client: httpx.Client, cleanup
) -> None:
    """A real graph run's auto resolution reaches the REAL store on the
    session-tracking item before the stage returns: the dashboard can render
    the model in use without waiting for checkpointed state."""
    threads, items = cleanup
    _put(_client, META_NS, "models", {"models": [MODEL_A, MODEL_B]})
    items.append((META_NS, "models"))
    tid = stack.create_thread()
    threads.append(tid)
    config_name = f"it-auto-model-tracking-{tid}"
    config = stack.put_config(config_name, _auto_config(config_name)["stages"])

    stack.start(
        tid,
        "Tracking publishes the resolved model",
        config_name=config_name,
        config=config,
    )
    assert stack.interrupt_kind(tid) == "gate1"
    values = stack.values(tid)
    tracked = _get(_client, [*SESSIONS_NS, tid], "plan")
    assert isinstance(tracked, dict), tracked
    assert tracked["session"] == values["sessions"]["plan"]
    assert tracked["role"] == "dev"
    assert tracked["model"] == MODEL_A
    datetime.fromisoformat(tracked["at"])  # parseable ISO-8601


def test_metadata_row_prefers_the_live_tracked_model(
    stack, _client: httpx.Client, cleanup, page
) -> None:
    """The header's model row merges sources: a newer live tracking item beats
    an older completed ``stage_models`` entry (the exact lag the issue saw)."""
    threads, items = cleanup
    tid = _create_thread(_client)
    threads.append(tid)
    _put(
        _client,
        [*SESSIONS_NS, tid],
        "plan",
        {
            "session": "ses-live",
            "role": "dev",
            "model": LIVE_MODEL,
            "at": "2026-12-21T12:00:00+00:00",
        },
    )
    r = _client.post(
        f"{STACK}/threads/{tid}/state",
        json={
            "values": {
                "title": "Live model metadata",
                "issue": "Seed the metadata merge.",
                "repo": "demo",
                "status": "done",
                "stage_models": {
                    "plan": {"model": OLD_MODEL, "at": "2026-01-01T00:00:00+00:00"}
                },
                "timeline": [],
            }
        },
    )
    assert r.status_code < 300, r.text

    page.goto(f"{DASHBOARD_URL}/issues/{tid}")
    strip = page.locator("div.flex.flex-wrap.items-baseline").first
    strip.wait_for(state="visible", timeout=30_000)
    page.wait_for_function(
        """(model) => document.body.innerText.includes(model)""",
        arg=LIVE_MODEL,
        timeout=20_000,
    )
    text = strip.inner_text()
    assert LIVE_MODEL in text, text
    assert OLD_MODEL not in text, text
    running = page.locator("span[title*='is running on']")
    assert running.count() == 1
    assert running.get_attribute("title") == "Model the plan stage is running on"


# --------------------------------------------------------------------------
# 2. Banner dismissal + active-check-only re-check
# --------------------------------------------------------------------------


def test_banner_model_choice_updates_pin_and_persists_dismissal(
    stack, _client: httpx.Client, cleanup, page
) -> None:
    """Picking a model from the warning banner rewrites the issue's agent-stage
    pin, writes the keyed dismissal, hides the banner, and survives reload.
    The control row is also checked at the required 360px viewport."""
    threads, items = cleanup
    warning_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    _mock_active(
        _client,
        {
            "ses_busy_a": {"providerID": "acme", "id": "auto-a"},
            "ses_busy_b": {"providerID": "acme", "id": "beta"},
        },
    )
    tid = _seed_warning_thread(_client, stack, warning_at=warning_at)
    threads.append(tid)

    page.goto(f"{DASHBOARD_URL}/issues/{tid}")
    banner = page.locator("div.rounded-lg.border-warning\\/40", has_text="Auto model selection")
    banner.wait_for(state="visible", timeout=30_000)
    choice = page.locator("#model-warning-choice")
    choice.wait_for(state="visible", timeout=20_000)

    # Mobile contract: the banner and its controls stay inside a 360px page and
    # interactive targets are at least ~40px tall.
    page.set_viewport_size({"width": 360, "height": 780})
    try:
        metrics = page.evaluate(
            """() => ({scroll: document.documentElement.scrollWidth, inner: window.innerWidth})"""
        )
        assert metrics["scroll"] <= metrics["inner"], metrics
        assert (choice.bounding_box() or {}).get("height", 0) >= 40
        apply_button = banner.locator("button").filter(has_text="Apply")
        assert apply_button.count() == 1, apply_button.count()
        assert (apply_button.bounding_box() or {}).get("height", 0) >= 40
        apply_button_label = apply_button.inner_text()
        choice_accessible_name = choice.evaluate(
            """(el) => el.getAttribute("aria-label")
                || (el.labels && el.labels.length ? el.labels[0].textContent : "")"""
        )
    finally:
        page.set_viewport_size({"width": 1280, "height": 800})

    choice.select_option(MODEL_B)
    apply_button.click()
    page.wait_for_selector("div.rounded-lg.border-warning\\/40", state="detached", timeout=20_000)

    pin = _wait_for(lambda: _get(_client, PINS_NS, tid))
    assert isinstance(pin, dict), pin
    stages = (pin.get("config") or {}).get("stages") or []
    assert [(s.get("id"), (s.get("work") or {}).get("model")) for s in stages] == [
        ("plan", MODEL_B),
        ("gate1", None),
    ], stages

    dismissal = _wait_for(lambda: _get(_client, MODEL_WARNINGS_NS, tid))
    assert isinstance(dismissal, dict), dismissal
    assert dismissal["dismissed_warning_at"] == warning_at
    assert dismissal["model"] == MODEL_B
    assert dismissal["reason"] == "user_choice"
    datetime.fromisoformat(dismissal["dismissed_at"])

    # Display-only: the checkpointed warning remains, but the store-backed
    # dismissal hides it across a reload.
    values = stack.values(tid)
    assert values["model_warning"]["at"] == warning_at
    page.reload()
    page.wait_for_selector("#panel-issue summary", timeout=30_000)
    # The store-backed dismissal read lands just after the state render; wait
    # for it rather than sampling the instant the issue panel appears.
    page.wait_for_selector(
        "div.rounded-lg.border-warning\\/40",
        state="detached",
        timeout=20_000,
    )

    # A LATER warning (new ``at``) must re-surface even though this thread
    # already carries a dismissal for the previous one.
    resurfaced_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    r = _client.post(
        f"{STACK}/threads/{tid}/state",
        json={
            "values": {
                "model_warning": {
                    "node": "plan",
                    "reason": "all_in_use",
                    "model": MODEL_A,
                    "active": 2,
                    "at": resurfaced_at,
                }
            }
        },
    )
    assert r.status_code < 300, r.text
    page.reload()
    page.wait_for_selector("#panel-issue summary", timeout=30_000)
    reappeared = page.locator(
        "div.rounded-lg.border-warning\\/40",
        has_text="Auto model selection",
    )
    reappeared.wait_for(state="visible", timeout=20_000)
    assert stack.values(tid)["model_warning"]["at"] == resurfaced_at

    # The control row must be human-readable AND programmatically named
    # (Modern Web Guidance: every form control needs an accessible label).
    rendering_problems: list[str] = []
    if apply_button_label != "Apply & dismiss":
        rendering_problems.append(f"button text is {apply_button_label!r}")
    if not str(choice_accessible_name).strip():
        rendering_problems.append("the model select has no accessible name")
    assert not rendering_problems, rendering_problems


def test_visible_warning_rechecks_without_generating_and_retires_when_idle(
    stack, _client: httpx.Client, cleanup, page
) -> None:
    """While the banner is visible, the page polls the ACTIVE-session route on
    its short delay. Once a curated model is idle it writes the keyed
    ``recheck_cleared`` dismissal. No model-generation request may occur."""
    threads, items = cleanup
    warning_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    _mock_active(
        _client,
        {
            "ses_busy_a": {"providerID": "acme", "id": "auto-a"},
            "ses_busy_b": {"providerID": "acme", "id": "beta"},
        },
    )
    tid = _seed_warning_thread(_client, stack, warning_at=warning_at)
    threads.append(tid)

    page.goto(f"{DASHBOARD_URL}/issues/{tid}")
    banner = page.locator("div.rounded-lg.border-warning\\/40", has_text="Auto model selection")
    banner.wait_for(state="visible", timeout=30_000)

    # The load eases: only MODEL_B remains running, so MODEL_A is idle.
    _mock_reset(_client)
    _mock_active(_client, {"ses_busy_b": {"providerID": "acme", "id": "beta"}})

    dismissal = _wait_for(lambda: _get(_client, MODEL_WARNINGS_NS, tid), timeout=30.0)
    assert isinstance(dismissal, dict), dismissal
    assert dismissal["dismissed_warning_at"] == warning_at
    assert dismissal["reason"] == "recheck_cleared"
    assert "model" not in dismissal

    page.wait_for_selector("div.rounded-lg.border-warning\\/40", state="detached", timeout=10_000)
    state = stack.values(tid)
    assert state["model_warning"]["at"] == warning_at

    mock_state = stack.mock_state()
    requests = mock_state["requests"]
    assert any("/api/session/active" in request for request in requests), requests
    assert not any("/api/experimental/generate/text" in request for request in requests), requests
    assert mock_state["model_probes"] == [], mock_state["model_probes"]
