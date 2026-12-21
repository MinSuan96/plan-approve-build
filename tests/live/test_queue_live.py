"""LIVE integration tests — issue: "issue processing queue (FIFO + concurrency)".

The unit suite (``tests/test_queue.py``) proves the tick algorithm against a
fake Aegra over a mock transport. These tests prove the SAME queue contract
against the REAL stack — real Aegra server, real Postgres store, real graph
factory, real run execution — with the dashboard's exact call shapes:

- the thread page's START sequence: ``POST /threads/{id}/state`` with
  ``status: "queued"`` (state first) + one queue item under the BARE
  ``pipeline/queue`` namespace (item last) — and the worker's user-scoped
  reads (``users/anonymous/...``) finding the API's auto-scoped writes;
- dispatch: ``QueueWorker.tick()`` over real HTTP creating the OLD Start
  button's run (``assistant_id: "pipeline"``, ``input: {"status":
  "planning"}``) and deleting the queue item;
- FIFO by ``enqueued_at`` + slot accounting: a gate-paused issue RELEASES
  its slot (issue #24 — the oldest waiting issue starts while it is still
  paused); a decision queued on a paused issue (order 0 + the resume
  payload — the dashboard's decide() write) is resumed by the dispatcher
  AT THE TOP, before a FIFO item enqueued earlier, with concurrency
  respected;
- the concurrency setting re-read through the REAL store GET
  (``pipeline/meta`` -> ``queue_concurrency``);
- the pause flag re-read through the REAL store (``pipeline/meta`` ->
  ``queue_paused``): while paused a tick dispatches nothing and items stay
  put; clearing it resumes with the FIFO order untouched;
- stale-item prunes: a queued thread that 404s, and the "Start now" race
  (started by hand, item left behind) — pruned, never double-started;
- the worker's POLL LOOP as a subprocess — the compose service's invocation
  shape (``python -m plan_approve_build.queue_worker`` + env vars) — under
  the pause flag: paused ticks dispatch nothing, resuming starts the oldest;

The mock OpenCode server is the only fake (same pattern as the rest of
``tests/live``). No worker process is needed for the tick tests — they
drive ``QueueWorker.tick()`` directly.

ISOLATION — slot counting is global per user, and the inherited live tests
leave gate-paused threads behind: every test here STARTS by draining all
pipeline threads + queue items + the concurrency setting (``_drain``), so
the slot count always begins clean.

Booting: see ``tests/live/conftest.py`` (isolated postgres on 5433, mock
OpenCode on 4100, ``aegra serve`` on 2097, then ``PAB_LIVE=1``).
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import httpx

from plan_approve_build.queue_worker import QueueWorker
from tests.live.conftest import STACK_URL as STACK

# This checkout's src/ — pinned into the subprocess worker's PYTHONPATH so
# the poll-loop test runs THIS tree's code, not another checkout's install
# (the same guarantee the root conftest.py gives the pytest process).
REPO_SRC = str(Path(__file__).resolve().parents[2] / "src")

QUEUE_NS = ["pipeline", "queue"]  # bare — the dashboard's shape (auto-scoped)
META_NS = ["pipeline", "meta"]

PLAN_STAGE = {"id": "plan", "kind": "plan"}
GATE1 = {"id": "gate1", "kind": "gate"}


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _drain(client: httpx.Client) -> None:
    """Clean slate: delete every pipeline thread, every queue item, and the
    concurrency + pause settings — slot counting starts from zero held slots
    and dispatching from the default (not paused)."""
    r = client.post(
        f"{STACK}/threads/search",
        json={"metadata": {"graph": "pipeline"}, "limit": 1000},
    )
    assert r.status_code < 300, f"thread search failed: {r.status_code} {r.text}"
    for t in r.json():
        tid = t["thread_id"]
        r = client.delete(f"{STACK}/threads/{tid}")
        if r.status_code >= 400:
            # A live run may block the delete — cancel its runs, then retry.
            rr = client.get(f"{STACK}/threads/{tid}/runs")
            for run in (rr.json() if rr.status_code < 300 else []):
                client.post(f"{STACK}/threads/{tid}/runs/{run['run_id']}/cancel")
            time.sleep(1)
            r = client.delete(f"{STACK}/threads/{tid}")
        assert r.status_code < 300, f"thread delete failed: {r.status_code} {r.text}"
    r = client.post(
        f"{STACK}/store/items/search",
        json={"namespace_prefix": QUEUE_NS, "limit": 500},
    )
    assert r.status_code < 300, r.text
    for item in r.json().get("items", []):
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
    client.request(
        "DELETE",
        f"{STACK}/store/items",
        json={"namespace": META_NS, "key": "queue_paused"},
    )


def _seed_draft(stack, tag: str) -> str:
    """A drafted issue in the new-issue flow's shape: thread (graph +
    graph_id metadata) + config pin + draft state write."""
    config = stack.put_config(f"it-queue-{tag}", [PLAN_STAGE, GATE1])
    r = stack.client.post(
        f"{STACK}/threads",
        json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
    )
    assert r.status_code < 300, r.text
    tid = r.json()["thread_id"]
    stack.store_put(["pipeline", "pins"], tid, {"name": config["name"], "config": config})
    r = stack.client.post(
        f"{STACK}/threads/{tid}/state",
        json={"values": {
            "title": f"Queue issue {tag}",
            "issue": f"Queue issue {tag}",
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


def _enqueue(client: httpx.Client, tid: str, enqueued_at: str) -> None:
    """The thread page's Start sequence, verbatim: state draft -> queued
    FIRST, then the queue item (an item only ever exists for a verifiably
    queued thread)."""
    r = client.post(f"{STACK}/threads/{tid}/state", json={"values": {"status": "queued"}})
    assert r.status_code < 300, f"queued state write failed: {r.status_code} {r.text}"
    r = client.put(
        f"{STACK}/store/items",
        json={"namespace": QUEUE_NS, "key": tid, "value": {"enqueued_at": enqueued_at}},
    )
    assert r.status_code < 300, f"queue item write failed: {r.status_code} {r.text}"


def _queue_items(client: httpx.Client) -> dict[str, dict]:
    r = client.post(
        f"{STACK}/store/items/search",
        json={"namespace_prefix": QUEUE_NS, "limit": 500},
    )
    assert r.status_code < 300, r.text
    return {i["key"]: i["value"] for i in r.json().get("items", [])}


def _runs(client: httpx.Client, tid: str) -> list[dict]:
    r = client.get(f"{STACK}/threads/{tid}/runs")
    assert r.status_code < 300, r.text
    return r.json()


def _wait_run(client: httpx.Client, tid: str, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        runs = _runs(client, tid)
        if runs:
            return runs[0]
        time.sleep(1)
    raise AssertionError(f"no run appeared on {tid} within {timeout}s")


def _wait_paused(client: httpx.Client, tid: str, timeout: float = 90.0) -> dict:
    """Poll like the dashboard's poller until the run pauses at its gate.

    The status can flip to ``awaiting_gate``/``escalated`` one poll BEFORE
    the interrupt entry lands in the state read (observed flake under
    full-suite load) — when the status says paused but the list is still
    empty, keep re-reading for a few seconds instead of returning the
    half-landed state. ``done`` is terminal and exits as before."""
    deadline = time.time() + timeout
    state: dict = {}
    while time.time() < deadline:
        r = client.get(f"{STACK}/threads/{tid}/state")
        assert r.status_code < 300, r.text
        state = r.json()
        if state.get("interrupts"):
            return state
        status = (state.get("values") or {}).get("status")
        if status == "done":
            return state
        if status in ("awaiting_gate", "escalated"):
            for _ in range(5):
                time.sleep(1)
                r = client.get(f"{STACK}/threads/{tid}/state")
                assert r.status_code < 300, r.text
                state = r.json()
                if state.get("interrupts"):
                    return state
            # Still empty after the grace: hand the state to the caller —
            # its own assertion decides (a run that never interrupts fails).
            return state
        time.sleep(1)
    raise AssertionError(f"run never paused: last state {state}")


def _tick() -> None:
    """One dispatch pass of the REAL worker against the REAL server."""

    async def _run() -> None:
        async with httpx.AsyncClient(base_url=STACK, timeout=60) as client:
            await QueueWorker(client, "anonymous").tick()

    asyncio.run(_run())


# --------------------------------------------------------------------------
# 1. Start enqueues; the worker's tick dispatches with the Start-button run
# --------------------------------------------------------------------------


def test_start_enqueues_and_worker_dispatches(stack):
    _drain(stack.client)
    tid = _seed_draft(stack, "dispatch")

    # A draft runs nothing (unchanged behavior).
    assert _runs(stack.client, tid) == []

    _enqueue(stack.client, tid, "2026-01-01T00:00:01Z")
    r = stack.client.get(f"{STACK}/threads/{tid}/state")
    assert r.json()["values"]["status"] == "queued"
    assert tid in _queue_items(stack.client)

    # The dispatcher's tick: ONE run, the OLD Start button's exact body,
    # and the queue item gone (dequeue == the dispatch).
    _tick()
    run = _wait_run(stack.client, tid)
    assert run["input"] == {"status": "planning"}, run["input"]
    assert tid not in _queue_items(stack.client)

    # The run executes the real pipeline and pauses at the first gate —
    # the issue now RELEASES its slot (awaiting_gate holds no slot; issue
    # #24 — the queue keeps flowing while a human decides).
    state = _wait_paused(stack.client, tid)
    assert state["values"]["status"] == "awaiting_gate"
    assert stack.interrupt_kind(tid) == "gate1"


# --------------------------------------------------------------------------
# 2. FIFO by enqueued_at; a gate-paused issue RELEASES its slot (issue #24)
# --------------------------------------------------------------------------


def test_fifo_order_and_gate_pause_releases_the_slot(stack):
    """Issue #24's contract flip: a gate-paused issue holds NO slot — the
    oldest WAITING issue starts while it is still paused, and the FIFO
    order among the waiting issues is untouched (b, enqueued before c,
    starts first)."""
    _drain(stack.client)  # no concurrency item -> default 1

    # First issue: dispatched, pauses at gate1 — it holds NO slot.
    a = _seed_draft(stack, "fifo-a")
    _enqueue(stack.client, a, "2026-01-01T00:00:01Z")
    _tick()
    _wait_run(stack.client, a)
    _wait_paused(stack.client, a)

    # Two issues queue up — b enqueued EARLIER than c, created LATER than
    # neither: FIFO must follow enqueued_at, not creation or thread id.
    b = _seed_draft(stack, "fifo-b")
    c = _seed_draft(stack, "fifo-c")
    _enqueue(stack.client, b, "2026-01-01T00:00:00Z")
    _enqueue(stack.client, c, "2026-01-01T00:00:02Z")

    # a's gate pause released the slot -> the OLDEST waiting issue (b)
    # starts even though a is STILL paused; c waits (b is in flight now).
    _tick()
    _wait_run(stack.client, b)
    assert b not in _queue_items(stack.client)
    assert _runs(stack.client, c) == []
    assert c in _queue_items(stack.client)
    _wait_paused(stack.client, b)

    # b's pause released the slot too -> c starts (the queue drains while
    # the paused issues hold nothing).
    _tick()
    _wait_run(stack.client, c)
    assert c not in _queue_items(stack.client)


# --------------------------------------------------------------------------
# 2b. A decision queued on a paused issue (the dashboard's decide() write:
#     order 0 + the resume payload) is resumed by the dispatcher AT THE TOP
#     — before a FIFO item enqueued EARLIER — with concurrency respected
# --------------------------------------------------------------------------


def test_decision_item_resumes_a_paused_issue_at_the_top(stack):
    _drain(stack.client)
    config = stack.put_config("it-queue-resume", [PLAN_STAGE, GATE1])
    a = _seed_draft(stack, "resume-a")
    stack.store_put(
        ["pipeline", "pins"], a, {"name": config["name"], "config": config}
    )
    _enqueue(stack.client, a, "2026-01-01T00:00:01Z")
    _tick()
    _wait_run(stack.client, a)
    _wait_paused(stack.client, a)  # paused at gate1 — slot RELEASED
    assert stack.interrupt_kind(a) == "gate1"

    # A FIFO issue queued BEFORE the decision item's enqueued_at: without
    # the top position it would dispatch first.
    d = _seed_draft(stack, "resume-d")
    _enqueue(stack.client, d, "2026-01-01T00:00:00Z")

    # The dashboard's decide() write, verbatim: order 0 + the resume
    # payload (the decision minus the model — the model rides the pin).
    r = stack.client.put(
        f"{STACK}/store/items",
        json={
            "namespace": QUEUE_NS,
            "key": a,
            "value": {
                "enqueued_at": "2026-01-01T00:00:09Z",
                "order": 0,
                "resume": {"action": "approve", "note": None},
            },
        },
    )
    assert r.status_code < 300, r.text

    runs_before = {run["run_id"] for run in _runs(stack.client, a)}
    # One slot: the dispatcher resumes the DECISION item first (the top
    # position beats the earlier enqueued_at) — and d keeps waiting, so
    # concurrency is respected.
    _tick()
    new_run = None
    deadline = time.time() + 30
    while time.time() < deadline:
        fresh = [
            run
            for run in _runs(stack.client, a)
            if run["run_id"] not in runs_before
        ]
        if fresh:
            new_run = fresh[0]
            break
        time.sleep(1)
    assert new_run is not None, "the dispatcher never resumed the decision"
    assert a not in _queue_items(stack.client), "the decision item is consumed"
    assert d in _queue_items(stack.client), (
        "the older FIFO item must wait — the resume took the only slot"
    )
    # The graph consumed the decision: `a` is out of its gate pause (a
    # malformed resume would leave it paused or error the run).
    status = ""
    deadline = time.time() + 60
    while time.time() < deadline:
        r = stack.client.get(f"{STACK}/threads/{a}/state")
        assert r.status_code < 300, r.text
        status = ((r.json().get("values") or {}).get("status")) or ""
        if status not in ("awaiting_gate", "escalated"):
            break
        time.sleep(1)
    assert status not in ("awaiting_gate", "escalated"), (
        f"the resumed run never consumed the decision (status {status!r})"
    )


# --------------------------------------------------------------------------
# 2c. An ESCALATED issue releases its slot too (issue #24's other half —
#     the gate half is pinned by test_fifo_order_and_gate_pause_releases_the_slot)
# --------------------------------------------------------------------------


def test_escalated_issue_releases_its_slot(stack):
    """A thread escalated over the REAL graph (its stage's agent prompt
    dies -> stage_error escalation) holds NO slot: an issue queued AFTER
    it starts on the next tick while the escalation is still pending —
    under the old contract (escalated held a slot) the second issue would
    wait behind the pending human decision."""
    _drain(stack.client)  # no concurrency item -> default 1
    # Arm BEFORE the dispatch: the plan stage's agent prompt dies like a
    # crashed server -> stage_error escalation -> the run pauses at the
    # escalation decision point (interrupt kind "escalation").
    stack.mock_fail(prompts=1)
    a = _seed_draft(stack, "esc-a")
    _enqueue(stack.client, a, "2026-01-01T00:00:01Z")
    _tick()
    _wait_run(stack.client, a)
    state = _wait_paused(stack.client, a)
    assert state["values"]["status"] == "escalated", state["values"].get("status")
    assert stack.interrupt_kind(a) == "escalation"

    # A second issue queued AFTER the escalation: the paused thread released
    # its slot, so this one starts now — the queue keeps flowing while a
    # human decides.
    b = _seed_draft(stack, "esc-b")
    _enqueue(stack.client, b, "2026-01-01T00:00:02Z")
    _tick()
    _wait_run(stack.client, b)
    assert b not in _queue_items(stack.client)

    # a is STILL escalated (nothing decided — its decision card is the
    # retry path) and holds no slot: the second issue's start above is
    # the proof.
    r = stack.client.get(f"{STACK}/threads/{a}/state")
    assert r.status_code < 300, r.text
    assert ((r.json().get("values") or {}).get("status")) == "escalated"

    # Teardown: cancel any in-flight run first (a run can block the
    # thread delete), terminal-status both threads, drop their queue/pin
    # items, delete the threads (a leaked escalated thread would poison
    # the modules that follow).
    for tid in (a, b):
        rr = stack.client.get(f"{STACK}/threads/{tid}/runs")
        if rr.status_code < 300:
            for run in rr.json():
                stack.client.post(
                    f"{STACK}/threads/{tid}/runs/{run['run_id']}/cancel"
                )
        time.sleep(1)
        stack.client.post(
            f"{STACK}/threads/{tid}/state",
            json={"values": {"status": "cancelled"}},
        )
        for ns in (QUEUE_NS, ["pipeline", "pins"]):
            stack.client.request(
                "DELETE", f"{STACK}/store/items", json={"namespace": ns, "key": tid}
            )
        try:
            stack.client.delete(f"{STACK}/threads/{tid}")
        except Exception:  # noqa: BLE001 - teardown is best effort
            pass


# --------------------------------------------------------------------------
# 2d. The kind guard: a decision item whose action no longer FITS the
#     thread's CURRENT pending interrupt (the interrupt was swapped while
#     the item queued) is pruned loudly — never replayed onto the wrong
#     interrupt (that would consume it, error the run, and brick the
#     thread). The pause flag also holds decision items: the pause gate
#     precedes dispatch for EVERY item kind.
# --------------------------------------------------------------------------


def test_kind_guard_prunes_a_stale_gate_decision_on_a_swapped_interrupt(stack):
    """The race the worker's kind guard exists for, over the REAL graph:
    a gate decision (approve) sits queued while the thread's pending
    interrupt SWAPS to the escalation (the gate node's own ``escalate``
    action — the same move the agent-error pass makes). Replaying the
    stale ``approve`` onto the escalation interrupt must NEVER happen:
    the tick prunes the item (loud server-side log), the thread keeps its
    CURRENT escalation card, and no run is created. And while the queue
    is PAUSED the mismatched item just WAITS — a queued decision honors
    the stop like every other item."""
    _drain(stack.client)  # no concurrency item -> default 1
    a = _seed_draft(stack, "kindguard-a")
    _enqueue(stack.client, a, "2026-01-01T00:00:01Z")
    _tick()
    _wait_run(stack.client, a)
    _wait_paused(stack.client, a)  # paused at gate1
    assert stack.interrupt_kind(a) == "gate1"

    # The swap: the gate's own escalate action moves the thread to the
    # escalation decision point (the pattern test_restart_fresh uses).
    stack.resume(a, {"action": "escalate", "note": None})
    assert stack.state(a)["values"]["status"] == "escalated"
    assert stack.interrupt_kind(a) == "escalation"
    runs_after_swap = len(_runs(stack.client, a))  # the start + the escalate resume

    # The STALE decision item — the decide() write shape for a gate
    # approve that queued BEFORE the swap.
    stack.store_put(
        QUEUE_NS,
        a,
        {
            "enqueued_at": "2026-01-01T00:00:09Z",
            "order": 0,
            "resume": {"action": "approve", "note": None},
        },
    )

    # Paused: the mismatched item WAITS (the pause gate precedes dispatch
    # for every item kind — a decision queued during a stop waits too).
    stack.store_put(META_NS, "queue_paused", {"paused": True})
    try:
        _tick()
        assert a in _queue_items(stack.client), (
            "the pause flag must hold decision items too"
        )
        assert len(_runs(stack.client, a)) == runs_after_swap

        # Cleared: the guard prunes the mismatch (approve does not fit the
        # escalation interrupt) — NO resume run, the item gone, and the
        # thread UNBRICKED: still escalated with its escalation card.
        stack.store_put(META_NS, "queue_paused", {"paused": False})
        _tick()
        assert a not in _queue_items(stack.client), "the guard must prune the mismatch"
        assert len(_runs(stack.client, a)) == runs_after_swap, (
            "the stale gate decision must never reach the graph"
        )
        state = stack.state(a)
        assert state["values"]["status"] == "escalated"
        assert stack.interrupt_kind(a) == "escalation"
    finally:
        stack.client.request(
            "DELETE",
            f"{STACK}/store/items",
            json={"namespace": META_NS, "key": "queue_paused"},
        )
        rr = stack.client.get(f"{STACK}/threads/{a}/runs")
        if rr.status_code < 300:
            for run in rr.json():
                stack.client.post(f"{STACK}/threads/{a}/runs/{run['run_id']}/cancel")
        time.sleep(1)
        stack.client.post(
            f"{STACK}/threads/{a}/state", json={"values": {"status": "cancelled"}}
        )
        for ns in (QUEUE_NS, ["pipeline", "pins"]):
            stack.client.request(
                "DELETE", f"{STACK}/store/items", json={"namespace": ns, "key": a}
            )
        try:
            stack.client.delete(f"{STACK}/threads/{a}")
        except Exception:  # noqa: BLE001 - teardown is best effort
            pass


# --------------------------------------------------------------------------
# 3. The concurrency setting is re-read from the REAL store
# --------------------------------------------------------------------------


def test_concurrency_setting_allows_two(stack):
    _drain(stack.client)
    try:
        stack.store_put(META_NS, "queue_concurrency", {"concurrency": 2})
        d = _seed_draft(stack, "conc-d")
        e = _seed_draft(stack, "conc-e")
        _enqueue(stack.client, d, "2026-01-01T00:00:05Z")
        _enqueue(stack.client, e, "2026-01-01T00:00:02Z")

        # Two slots free -> BOTH start on one tick (the worker read the
        # setting through the real GET /store/items contract).
        _tick()
        _wait_run(stack.client, d)
        _wait_run(stack.client, e)
        assert not ({d, e} & set(_queue_items(stack.client)))
        _wait_paused(stack.client, d)
        _wait_paused(stack.client, e)

        # Lower it back to 1 BEFORE a fresh pair queues: only ONE of them
        # starts on the tick — the setting is re-read every tick, and
        # lowering it just pauses starts. (The gate-paused d+e hold NO
        # slot any more — issue #24 — so they never block a new issue;
        # the slot accounting itself is pinned by the unit suite.)
        stack.store_put(META_NS, "queue_concurrency", {"concurrency": 1})
        f = _seed_draft(stack, "conc-f")
        g = _seed_draft(stack, "conc-g")
        _enqueue(stack.client, f, "2026-01-01T00:00:09Z")
        _enqueue(stack.client, g, "2026-01-01T00:00:10Z")
        _tick()
        _wait_run(stack.client, f)
        assert f not in _queue_items(stack.client)
        assert _runs(stack.client, g) == [], "concurrency 1: g must wait"
        assert g in _queue_items(stack.client)
    finally:
        stack.client.request(
            "DELETE",
            f"{STACK}/store/items",
            json={"namespace": META_NS, "key": "queue_concurrency"},
        )


# --------------------------------------------------------------------------
# 3b. The pause flag ("Stop queue" / "Start queue") is re-read from the
#     REAL store — the dashboard's write shape
# --------------------------------------------------------------------------


def test_pause_flag_blocks_dispatch_and_resume_starts_oldest(stack):
    _drain(stack.client)
    a = _seed_draft(stack, "pause-a")
    b = _seed_draft(stack, "pause-b")
    _enqueue(stack.client, a, "2026-01-01T00:00:01Z")
    _enqueue(stack.client, b, "2026-01-01T00:00:02Z")
    try:
        # The Issues page queue controls' write shape: pipeline/meta -> queue_paused.
        stack.store_put(META_NS, "queue_paused", {"paused": True})

        # Paused: a tick dispatches NOTHING — both items stay put.
        _tick()
        assert _runs(stack.client, a) == []
        assert _runs(stack.client, b) == []
        assert {a, b} <= set(_queue_items(stack.client))

        # Cleared ({"paused": false}): dispatch resumes and the ORDERING
        # contract is untouched — the OLDEST waiting issue starts first.
        stack.store_put(META_NS, "queue_paused", {"paused": False})
        _tick()
        _wait_run(stack.client, a)
        assert a not in _queue_items(stack.client)
        assert _runs(stack.client, b) == []
        assert b in _queue_items(stack.client)
    finally:
        stack.client.request(
            "DELETE",
            f"{STACK}/store/items",
            json={"namespace": META_NS, "key": "queue_paused"},
        )


# --------------------------------------------------------------------------
# 4. Stale items are pruned, never started (404 thread + Start-now race)
# --------------------------------------------------------------------------


def test_stale_queue_items_are_pruned(stack):
    _drain(stack.client)
    # Concurrency raised for the test's duration: the manual start below puts
    # g IN PROGRESS — at the default concurrency of 1 that single active
    # issue would consume the only slot and the dispatch loop would break
    # before reaching the prunes (correct queue behavior, wrong test setup).
    stack.store_put(META_NS, "queue_concurrency", {"concurrency": 20})
    try:
        # A queue item whose thread never existed (404) — pruned on the tick.
        ghost = str(uuid.uuid4())
        stack.store_put(QUEUE_NS, ghost, {"enqueued_at": "2026-01-01T00:00:00Z"})

        # A real issue queued, then started BY HAND (the "Start now"
        # override) with the queue item left behind — the stale-item race.
        g = _seed_draft(stack, "prune")
        _enqueue(stack.client, g, "2026-01-01T00:00:01Z")
        r = stack.client.post(
            f"{STACK}/threads/{g}/runs",
            json={"assistant_id": "pipeline", "input": {"status": "planning"}},
            timeout=120,
        )
        # 2xx: the manual start won. 409: the dispatcher raced us and started
        # it first (thread busy) — either way the item must be pruned, never
        # a second run.
        assert r.status_code < 300 or r.status_code == 409, r.text

        _tick()
        assert ghost not in _queue_items(stack.client), "404 thread's item must be pruned"
        assert g not in _queue_items(stack.client), "non-queued thread's item must be pruned"
        assert len(_runs(stack.client, g)) == 1, "the dispatcher must not double-start"
        _wait_paused(stack.client, g)
    finally:
        stack.client.request(
            "DELETE",
            f"{STACK}/store/items",
            json={"namespace": META_NS, "key": "queue_concurrency"},
        )


# --------------------------------------------------------------------------
# 5. The poll loop itself — the compose service's invocation shape
# --------------------------------------------------------------------------


def test_poll_loop_subprocess_dispatches(stack):
    """``python -m plan_approve_build.queue_worker`` as a subprocess (the
    compose service's command + env), with NO hand-ticking: the loop must
    dispatch the queued issue on its own within a few ticks."""
    _drain(stack.client)
    tid = _seed_draft(stack, "poll-loop")
    _enqueue(stack.client, tid, "2026-01-01T00:00:01Z")

    env = {
        **os.environ,
        "AEGRA_URL": STACK,
        "QUEUE_POLL_INTERVAL": "1",
        "QUEUE_USER_ID": "anonymous",
        "PYTHONPATH": REPO_SRC,
    }
    log_path = Path(tempfile.gettempdir()) / "pab-queue-worker-live.log"
    with open(log_path, "wb") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "plan_approve_build.queue_worker"],
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            run = None
            deadline = time.time() + 45
            while time.time() < deadline:
                runs = _runs(stack.client, tid)
                if runs:
                    run = runs[0]
                    break
                time.sleep(1)
            assert run is not None, (
                "the poll loop never dispatched — worker log:\n"
                + log_path.read_text(errors="replace")[-2000:]
            )
            assert run["input"] == {"status": "planning"}, run["input"]
            assert tid not in _queue_items(stack.client)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def test_poll_loop_respects_pause_flag(stack):
    """The compose service's loop under the pause flag ("Stop queue"):
    with ``queue_paused`` set BEFORE the worker starts, every tick it makes
    dispatches NOTHING (items stay put, no prunes); clearing the flag lets
    the running loop pick the queue back up — oldest first, ordering
    untouched."""
    _drain(stack.client)
    a = _seed_draft(stack, "poll-pause-a")
    b = _seed_draft(stack, "poll-pause-b")
    _enqueue(stack.client, a, "2026-01-01T00:00:01Z")
    _enqueue(stack.client, b, "2026-01-01T00:00:02Z")
    # Pause BEFORE the worker starts: every tick it makes sees the flag.
    stack.store_put(META_NS, "queue_paused", {"paused": True})

    env = {
        **os.environ,
        "AEGRA_URL": STACK,
        "QUEUE_POLL_INTERVAL": "1",
        "QUEUE_USER_ID": "anonymous",
        "PYTHONPATH": REPO_SRC,
    }
    log_path = Path(tempfile.gettempdir()) / "pab-queue-worker-pause-live.log"
    with open(log_path, "wb") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "plan_approve_build.queue_worker"],
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            # Several ticks pass with the flag set — nothing may dispatch.
            time.sleep(7)
            assert _runs(stack.client, a) == [], "paused worker dispatched anyway"
            assert _runs(stack.client, b) == []
            assert {a, b} <= set(_queue_items(stack.client)), (
                "paused worker must not touch the items"
            )

            # Resume: the SAME running loop starts the OLDEST waiting issue
            # (b keeps waiting — one slot) — the ordering contract intact.
            stack.store_put(META_NS, "queue_paused", {"paused": False})
            _wait_run(stack.client, a)
            assert a not in _queue_items(stack.client)
            assert _runs(stack.client, b) == []
            assert b in _queue_items(stack.client)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            stack.client.request(
                "DELETE",
                f"{STACK}/store/items",
                json={"namespace": META_NS, "key": "queue_paused"},
            )