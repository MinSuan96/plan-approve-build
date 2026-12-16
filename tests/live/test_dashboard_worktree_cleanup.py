"""LIVE integration tests — the dashboard worktree-cleanup route's SESSION
FORCE-STOP path (the cancel contract's dashboard mirror).

The graph's cancel branch force-stops EVERY issue session before the
worktrees go (``interrupt_all_sessions`` — "the agents must stop editing
before the checkout goes"). The dashboard mirrors that on the exits that
bypass the graph (issue/thread deletion, config-deletion cancellation, the
stranded-thread direct close): ``lib/worktree-cleanup.ts`` passes the thread
state's session ids + ``stopSessions`` to ``/api/worktrees/cleanup``, whose
``stopSession`` helper interrupts each session AND kills its running shell
commands (mirroring the Python client's ``interrupt_session`` +
``kill_running_session_shells``) before the worktrees are removed.

These tests pin that path over the REAL dashboard + the mock OpenCode server
(a browser test can only see it indirectly):

- the route force-stops the sessions it is given (both recorded as interrupted
  on the mock);
- a session the DEV server can't reach falls back to the TEST server (the
  route tries dev, gets no answer, then stops it on test);
- garbage input degrades to 200 (a non-array ``sessions`` field, a no-sessions
  body) — nothing stopped, never a crash.

Boot the stack per :mod:`tests.live.conftest` (Postgres 5433, mock OpenCode
4100, Aegra 2097), THEN the dashboard from the checkout under test, pointed
at the SAME stack. No browser needed — pure HTTP through the dashboard's
login proxy::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run pytest tests/live/test_dashboard_worktree_cleanup.py -q

Without ``PAB_DASHBOARD_PASSWORD`` or a reachable dashboard every test here
FAILS loudly — same gate as the rest of the dashboard live modules.
"""

from __future__ import annotations

import os

import httpx
import pytest

from tests.live.conftest import MOCK_URL, dashboard_gate

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

CLEANUP_ROUTE = f"{DASHBOARD_URL}/api/worktrees/cleanup"

# A URL that actively REFUSES a connection (nothing listens on port 1) — the
# route's interrupt POST fails immediately and falls through to the next
# server. (The route also caps each call at a 15s AbortSignal timeout, so even
# a filtered port would degrade to the fallback within the test's 5-min cap.)
UNREACHABLE = {"url": "http://127.0.0.1:1", "workspace": "/repo", "password": ""}


@pytest.fixture(scope="module")
def api(_client: httpx.Client) -> httpx.Client:
    """The session client, logged into the dashboard (its proxy gates every
    route except the login surface). FAILS (never skips) when the dashboard
    is not reachable or no password is configured — same gate as the UI
    modules."""
    dashboard_gate(DASHBOARD_URL, DASHBOARD_PASSWORD)
    r = _client.post(f"{DASHBOARD_URL}/api/login", json={"password": DASHBOARD_PASSWORD})
    assert r.status_code == 200, f"dashboard login failed: {r.status_code} {r.text[:200]}"
    return _client


@pytest.fixture(autouse=True)
def clean_mock(_client):
    """A clean slate per test: reset the mock so a previous test's recorded
    interrupts (or sessions) never leak into the next."""
    _client.post(f"{MOCK_URL}/_mock/reset")
    yield


def _mock_state(client: httpx.Client) -> dict:
    r = client.get(f"{MOCK_URL}/_mock/state")
    assert r.status_code == 200, r.text
    return r.json()


def _create_session(client: httpx.Client) -> str:
    """Create a session on the mock OpenCode server; return its id. The route
    interrupts by id, so the session must exist for the full stop path (the
    interrupt + the session/message readback) to run."""
    r = client.post(f"{MOCK_URL}/api/session", json={})
    assert r.status_code < 300, f"session create failed: {r.status_code} {r.text[:200]}"
    return r.json()["data"]["id"]


def _mock_server_entry() -> dict:
    """A ``pipeline/servers``-shaped entry pointing at the mock OpenCode server
    (the route sends Basic ``opencode:<password>``; the mock ignores auth)."""
    return {"url": MOCK_URL, "workspace": "/repo", "password": ""}


def _cleanup(client: httpx.Client, body: dict) -> httpx.Response:
    return client.post(CLEANUP_ROUTE, json=body, timeout=60)


def test_cleanup_route_force_stops_the_sessions(api):
    """The cancel contract, live: the cleanup route force-stops the issue's
    OpenCode sessions (interrupt) BEFORE the worktrees go. Two sessions on the
    mock -> BOTH recorded as interrupted."""
    sid1 = _create_session(api)
    sid2 = _create_session(api)

    r = _cleanup(api, {"sessions": [sid1, sid2], "dev": _mock_server_entry()})
    assert r.status_code == 200, r.text
    # Nothing to remove (no worktree/branch in the body) — the route stops the
    # sessions and returns an empty result.
    body = r.json()
    assert body == {"removed": [], "failed": []}, body

    interrupts = _mock_state(api)["interrupts"]
    assert sid1 in interrupts, f"{sid1} was not interrupted: {interrupts}"
    assert sid2 in interrupts, f"{sid2} was not interrupted: {interrupts}"


def test_cleanup_route_session_falls_back_to_the_test_server(api):
    """A session the DEV server can't reach falls back to the TEST server: the
    route tries dev (unreachable — the interrupt POST fails), gets no answer,
    then stops the session on test (the mock). The dev->test fallback keeps a
    cancel from orphaning a session when its server role is down."""
    sid = _create_session(api)

    r = _cleanup(
        api,
        {"sessions": [sid], "dev": UNREACHABLE, "test": _mock_server_entry()},
    )
    assert r.status_code == 200, r.text
    # Stopped on the TEST server (the fallback) — recorded on the mock.
    assert sid in _mock_state(api)["interrupts"]


def test_cleanup_route_garbage_sessions_degrade(api):
    """Garbage input degrades to 200 (never a crash, never a spurious
    interrupt): a NON-ARRAY ``sessions`` field is filtered to [] (nothing
    stopped), and a NO-SESSIONS body stops nothing — both answer 200 with an
    empty result."""
    # non-array sessions -> filtered to [] -> nothing stopped.
    r = _cleanup(api, {"sessions": "not-an-array", "dev": _mock_server_entry()})
    assert r.status_code == 200, r.text
    assert r.json() == {"removed": [], "failed": []}, r.text
    assert _mock_state(api)["interrupts"] == []

    # no sessions key -> nothing stopped.
    r = _cleanup(api, {"dev": _mock_server_entry()})
    assert r.status_code == 200, r.text
    assert r.json() == {"removed": [], "failed": []}, r.text
    assert _mock_state(api)["interrupts"] == []
