"""LIVE integration test — the platform-kill watchdog's full C loop (plan Part 2).

What only a RUNNING system proves: a run killed by the stack's own
``BG_JOB_TIMEOUT_SECS`` leaves the exact zombie shape the watchdog hunts
(thread ``error`` + the state frozen mid-stage + the pending task kept —
NEVER cancel: cancel finalizes as ``interrupted``, it cannot produce the
zombie this test is about); the REAL ``QueueWorker.tick()`` escalates it
(breadcrumb + ``platform_kill`` marker + command-form recovery run); the
recovery run's node short-circuits to the decision point's REAL interrupt
(the card's payload, timeout reason and all); ``continue`` consumes the
marker so the retried node runs FOR REAL — and gets killed again, which the
watchdog escalates too (the marker state machine's second-kill path); and
``cancel`` ends the thread terminally.

Requires the kill-capable stack (conftest step 5 — its own database, a Redis
broker (the job-timeout kill lives in the Redis worker executor — the local
executor has no cap), a ~20s cap, and a hang-mode mock on its own port).
Without that gate this module SKIPS.
The test measures the kill's SHAPE (error status + the timeout error
message), not the exact cap value, so a somewhat different cap still passes;
both kill cycles fit the 5-minute budget with room at the recipe's 20s.
"""

from __future__ import annotations

import asyncio
import os
import time

import httpx
import pytest

from plan_approve_build.queue_worker import QueueWorker
from tests.live.conftest import REPO, WORKSPACE, Stack, _up

KILL_STACK_URL = os.environ.get("PAB_LIVE_KILL_STACK_URL", "")
KILL_MOCK_URL = os.environ.get("PAB_LIVE_KILL_MOCK_URL", "")

PLAN_STAGE = {"id": "plan", "kind": "plan"}
GATE1 = {"id": "gate1", "kind": "gate"}
CONFIG = "it-watchdog-kill"

SKIP_REASON = (
    "kill-capable stack required: PAB_LIVE_KILL_STACK_URL / "
    "PAB_LIVE_KILL_MOCK_URL unset or unhealthy — boot it per step 5 of "
    "tests/live/conftest.py (own database pab_it_kill, a Redis broker on "
    "6380 — the kill path lives in the Redis worker executor — "
    "BG_JOB_TIMEOUT_SECS~20, hang-mode mock on 4101)"
)


def _kill_gate_open() -> bool:
    return (
        bool(KILL_STACK_URL)
        and bool(KILL_MOCK_URL)
        and _up(KILL_STACK_URL)
        and _up(KILL_MOCK_URL)
    )


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _new_issue(s: Stack) -> str:
    """A fresh pinned thread (the start() shape). Distinct issue titles per
    run: the branch self-heal wall punishes reused branch families."""
    tid = s.create_thread()
    s.put_config(CONFIG, [PLAN_STAGE, GATE1])
    s.store_put(["pipeline", "pins"], tid, {"name": CONFIG})
    return tid


def _start_run(s: Stack, tid: str, issue: str) -> None:
    """Start the thread's run (input form — the Start button's shape) WITHOUT
    waiting: a kill test must not block on runs/wait (the run dies mid-node)."""
    r = s.client.post(
        f"{s.stack_url}/threads/{tid}/runs",
        json={
            "assistant_id": "pipeline",
            "input": {
                "title": issue,
                "issue": issue,
                "repo": REPO,
                "plan": "",
                "gate": None,
                "feedback": None,
                "round": 0,
                "status": "planning",
            },
        },
    )
    assert r.status_code < 300, f"run creation failed: {r.status_code} {r.text[:300]}"


def _resume_run(s: Stack, tid: str, decision: dict) -> None:
    """Resume without waiting (same reason as _start_run)."""
    r = s.client.post(
        f"{s.stack_url}/threads/{tid}/runs",
        json={"assistant_id": "pipeline", "command": {"resume": decision}},
    )
    assert r.status_code < 300, f"resume failed: {r.status_code} {r.text[:300]}"


def _thread_status(s: Stack, tid: str) -> str:
    r = s.client.get(f"{s.stack_url}/threads/{tid}")
    assert r.status_code < 300, r.text
    return r.json().get("status") or ""


def _wait_for(
    s: Stack, tid: str, statuses: set[str], timeout: float, what: str
) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = _thread_status(s, tid)
        if st in statuses:
            return st
        time.sleep(1)
    pytest.fail(
        f"thread {tid} never reached {sorted(statuses)} ({what}); "
        f"last: {_thread_status(s, tid)}"
    )


def _latest_run_error(s: Stack, tid: str) -> str:
    r = s.client.get(f"{s.stack_url}/threads/{tid}/runs")
    assert r.status_code < 300, r.text
    runs = r.json() or []
    if not runs:
        return ""
    return (runs[0] or {}).get("error_message") or ""


def _tick(s: Stack) -> None:
    """One pass of the REAL queue worker against the kill stack (the worker's
    production behavior, over real HTTP)."""

    async def _run() -> None:
        async with httpx.AsyncClient(base_url=s.stack_url, timeout=60) as client:
            await QueueWorker(client, "anonymous").tick()

    asyncio.run(_run())


def _interrupt_payload(s: Stack, tid: str) -> dict:
    interrupts = s.state(tid).get("interrupts") or []
    assert interrupts, f"no interrupt on {tid}"
    return interrupts[0].get("value") or {}


def _assert_kill_zombie(s: Stack, tid: str, frozen_status: str) -> str:
    """The zombie shape: thread error, the state frozen mid-stage, the pending
    task kept, the kill's own error message on the run — and the watchdog's
    discovery (the search) finds it. Returns the kill's error text."""
    _wait_for(s, tid, {"error"}, 150, "the platform kill")
    kill_error = _latest_run_error(s, tid)
    assert "maximum execution time" in kill_error, f"not a timeout kill: {kill_error!r}"
    st = s.state(tid)
    assert st["values"].get("status") == frozen_status, st["values"].get("status")
    assert st["next"], "the killed thread must keep its pending task"
    r = s.client.post(
        f"{s.stack_url}/threads/search",
        json={"metadata": {"graph": "pipeline"}, "status": "error", "limit": 1000},
    )
    assert r.status_code < 300, r.text
    assert any(t["thread_id"] == tid for t in r.json()), "search missed the zombie"
    return kill_error


@pytest.fixture(scope="module")
def kill():
    """The kill-capable stack: gate (skip without it) + clean slate + seeds
    (every role -> the hang-mode mock; the config). Module-scoped: both kill
    cycles share the stack."""
    if not _kill_gate_open():
        pytest.skip(SKIP_REASON)
    with httpx.Client(timeout=60) as client:
        s = Stack(client, stack_url=KILL_STACK_URL, mock_url=KILL_MOCK_URL)
        s.mock_reset()
        # Clean slate: delete every pipeline thread (the isolation rule).
        r = client.post(
            f"{s.stack_url}/threads/search",
            json={"metadata": {"graph": "pipeline"}, "limit": 1000},
        )
        assert r.status_code < 300, r.text
        for t in r.json():
            tid = t["thread_id"]
            rr = client.delete(f"{s.stack_url}/threads/{tid}")
            if rr.status_code >= 400:
                runs = client.get(f"{s.stack_url}/threads/{tid}/runs")
                for run in (runs.json() if runs.status_code < 300 else []):
                    client.post(
                        f"{s.stack_url}/threads/{tid}/runs/{run['run_id']}/cancel"
                    )
                time.sleep(1)
                client.delete(f"{s.stack_url}/threads/{tid}")
        # Seeds: every role -> the hang-mode mock (signal bus OFF — agent
        # stages wait for reports that never arrive, so runs hang mid-node
        # until the platform kills them). No agent_timeout seed: the 2h
        # default sits ABOVE the kill cap, so every wait ends in a kill.
        for role in ("dev", "test", "production"):
            s.store_put(
                ["pipeline", "servers"],
                role,
                {"url": s.mock_url, "workspace": WORKSPACE, "password": None},
            )
        s.put_config(CONFIG, [PLAN_STAGE, GATE1])
        yield s


# --------------------------------------------------------------------------
# the full C loop: kill -> watchdog -> short-circuit -> continue -> kill again
# --------------------------------------------------------------------------


def test_platform_kill_watchdog_full_c_loop(kill):
    s = kill
    issue = f"Watchdog kill test {time.time_ns()}"

    # -- 1. the faithful kill: a run hanging mid-node dies at the cap -------
    tid = _new_issue(s)
    _start_run(s, tid, issue)
    kill_error = _assert_kill_zombie(s, tid, "planning")

    # -- 2. the watchdog pass: breadcrumb + marker + command-form run -------
    _tick(s)
    values = s.values(tid)
    assert values.get("status") == "escalated"
    assert values.get("stage_error", {}).get("node") == "plan"
    escalation = values.get("escalation") or {}
    assert escalation.get("node") == "plan"
    assert escalation.get("reason") == "stage_error"
    assert kill_error in escalation.get("error", ""), escalation.get("error")
    marker = values.get("platform_kill") or {}
    assert marker.get("node") == "plan"
    assert marker.get("killed_at")

    # The recovery run: its short-circuit ends at the decision point's REAL
    # interrupt — the card's payload (the dashboard needs NO changes: this is
    # the interrupt-driven card, timeout reason and all).
    _wait_for(s, tid, {"interrupted"}, 90, "the recovery run's decision interrupt")
    intr = _interrupt_payload(s, tid)
    assert intr.get("kind") == "escalation"
    assert intr.get("node") == "plan"
    assert intr.get("reason") == "stage_error"
    assert kill_error in intr.get("error", ""), intr.get("error")
    # The marker stands while the decision waits (continue/restart consume it).
    assert (s.values(tid).get("platform_kill") or {}).get("node") == "plan"

    # -- 3. continue: the marker is consumed; the node runs FOR REAL --------
    # The proof: the retried plan does NOT short-circuit back (a stale marker
    # would flip it to escalated + an interrupt within seconds) — it goes
    # busy and waits for the signal that never arrives…
    _resume_run(s, tid, {"action": "continue", "feedback": "retry after the kill"})
    deadline = time.monotonic() + 30
    st: dict = {}
    while time.monotonic() < deadline:
        st = s.state(tid)
        v = st["values"]
        if v.get("status") == "running" and v.get("platform_kill") is None:
            break
        if _thread_status(s, tid) == "interrupted":
            pytest.fail(
                "the retried node short-circuited again (stale marker) — "
                f"interrupt: {_interrupt_payload(s, tid)}"
            )
        time.sleep(1)
    else:
        pytest.fail(
            f"the retry never reached running: {st.get('values', {}).get('status')!r}"
        )
    assert not (st.get("interrupts") or []), "the retried node must NOT interrupt again"

    # -- 4. …and gets killed again: the SECOND kill re-escalates -------------
    # (the post-continue status "running" keeps the zombie predicate matching)
    _assert_kill_zombie(s, tid, "running")
    _tick(s)
    values = s.values(tid)
    assert values.get("status") == "escalated"
    marker = values.get("platform_kill") or {}
    assert marker.get("node") == "plan"
    _wait_for(s, tid, {"interrupted"}, 90, "the second decision interrupt")
    intr = _interrupt_payload(s, tid)
    assert intr.get("kind") == "escalation"
    assert intr.get("node") == "plan"

    # -- 5. cancel: terminal — the thread leaves the zombie set for good ----
    _resume_run(s, tid, {"action": "cancel"})
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if s.values(tid).get("status") == "cancelled":
            break
        time.sleep(1)
    else:
        pytest.fail(f"cancel never finalized: {s.values(tid).get('status')!r}")
    _tick(s)  # the watchdog leaves the cancelled thread alone
    assert s.values(tid).get("status") == "cancelled"
