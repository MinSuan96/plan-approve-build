"""Live tests for the thread mirror (``pipeline/threads``) — the derived
index of display fields the issues list reads, so listing every issue costs
one store search instead of a state read per thread.

The IT stack runs no resident queue worker, so these tests drive the REAL
worker's mirror pass directly (``QueueWorker._reconcile_thread_mirrors`` —
the same in-process pattern as ``test_queue_live.py``'s ``_tick()``) and
assert the convergence rules hold against the REAL Aegra server:

- backfill: a thread without a mirror item gets one, carrying exactly the
  display fields (never the full state) and the search's ``updated_at``;
- the gate: a thread whose row MOVES (the metadata PATCH advances
  ``updated_at`` — checkpoint writes do not) is re-read on the next pass;
- orphans: a mirror item whose thread is gone is pruned.

The busy-thread rule and the aged sweep are covered by the unit suite
(tests/test_queue.py) — driving them live would need a real running run /
a 5-minute wait. The READ path (the dashboard serving the list from the
mirror) is covered by the existing dashboard live tests, which render the
All-issues table the mirror feeds.

Booting: see ``tests/live/conftest.py`` (isolated postgres on 5433, mock
OpenCode on 4100, ``aegra serve`` on 2097, then ``PAB_LIVE=1``).
"""

from __future__ import annotations

import asyncio

import httpx

from plan_approve_build.queue_worker import QueueWorker
from tests.live.conftest import STACK_URL as STACK

THREADS_NS = ["pipeline", "threads"]  # bare — the dashboard's shape (auto-scoped)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _reconcile_mirrors() -> None:
    """The REAL worker's mirror pass against the REAL server — housekeeping
    only, no dispatch (the queue must stay untouched)."""

    async def _run() -> None:
        async with httpx.AsyncClient(base_url=STACK, timeout=60) as client:
            await QueueWorker(client, "anonymous")._reconcile_thread_mirrors()

    asyncio.run(_run())


def _seed_thread(
    client: httpx.Client, tid: str, title: str, extra_values: dict | None = None
) -> None:
    """A pipeline thread with an explicit id — the same shape the dashboard's
    new-issue flow writes (graph metadata + a draft state). ``extra_values``
    seeds additional state fields (the run-timing metadata tests)."""
    r = client.post(
        f"{STACK}/threads",
        json={
            "threadId": tid,
            "metadata": {"graph": "pipeline", "graph_id": "pipeline"},
            "ifExists": "raise",
        },
    )
    assert r.status_code < 300, f"thread create failed: {r.status_code} {r.text}"
    values = {
        "title": title,
        "issue": f"{title} — seeded for the thread-mirror suite.",
        "repo": "demo",
        "plan": "",
        "gate": None,
        "feedback": None,
        "round": 0,
        "status": "draft",
    }
    values.update(extra_values or {})
    s = client.post(
        f"{STACK}/threads/{tid}/state",
        json={"values": values},
    )
    assert s.status_code < 300, f"state seed failed: {s.status_code} {s.text}"


def _drop_thread(client: httpx.Client, tid: str) -> None:
    try:
        client.delete(f"{STACK}/threads/{tid}")
        client.request(
            "DELETE",
            f"{STACK}/store/items",
            json={"namespace": THREADS_NS, "key": tid},
        )
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


def _mirror_item(client: httpx.Client, tid: str) -> dict | None:
    r = client.post(
        f"{STACK}/store/items/search",
        json={"namespace_prefix": THREADS_NS, "limit": 500},
    )
    assert r.status_code < 300, r.text
    for item in r.json().get("items", []):
        if item["key"] == tid:
            return item["value"]
    return None


def _thread_updated_at(client: httpx.Client, tid: str) -> str:
    r = client.post(
        f"{STACK}/threads/search",
        json={"metadata": {"graph": "pipeline"}, "limit": 1000},
    )
    assert r.status_code < 300, r.text
    for t in r.json():
        if str(t["thread_id"]) == tid:
            return str(t.get("updated_at") or "")
    raise AssertionError(f"thread {tid} not in the search payload")


# --------------------------------------------------------------------------
# 1. backfill — the item shape against the real server
# --------------------------------------------------------------------------


def test_reconcile_backfills_display_fields(stack):
    tid = "it-mirror-backfill"
    client = stack.client
    _drop_thread(client, tid)  # clean slate (a previous failed run)
    try:
        _seed_thread(client, tid, "Mirror backfill")
        assert _mirror_item(client, tid) is None

        _reconcile_mirrors()

        m = _mirror_item(client, tid)
        assert m is not None, "the reconcile pass did not backfill the item"
        values = m["values"]
        assert values["title"] == "Mirror backfill"
        assert values["issue"].startswith("Mirror backfill —")
        assert values["repo"] == "demo"
        assert values["status"] == "draft"
        assert values["round"] == 0
        assert m["interrupted"] is False
        # The gate record: the search's updated_at AT READ TIME.
        assert m["thread_updated_at"] == _thread_updated_at(client, tid)
        assert m["mirrored_at"]
        # Display fields ONLY — the rest of the state never rides the mirror.
        assert "plan" not in values
        assert "gate" not in values
        assert "feedback" not in values
        # The run-timing metadata is OMITTED when the state has none (the
        # omit-when-absent convention — legacy threads carry neither).
        assert "started_at" not in values
        assert "completed_at" not in values
    finally:
        _drop_thread(client, tid)


# --------------------------------------------------------------------------
# 1b. the run-timing metadata (issue #35) rides the mirror
# --------------------------------------------------------------------------


def test_reconcile_mirrors_run_timing_fields(stack):
    tid = "it-mirror-timing"
    client = stack.client
    _drop_thread(client, tid)
    try:
        _seed_thread(
            client,
            tid,
            "Mirror timing",
            extra_values={
                "started_at": "2026-01-01T00:00:00+00:00",
                "completed_at": "2026-01-01T00:42:00+00:00",
            },
        )
        _reconcile_mirrors()

        m = _mirror_item(client, tid)
        assert m is not None, "the reconcile pass did not backfill the item"
        values = m["values"]
        # The issues list's timing cell renders these — they ride the mirror
        # like every other display field.
        assert values["started_at"] == "2026-01-01T00:00:00+00:00"
        assert values["completed_at"] == "2026-01-01T00:42:00+00:00"
    finally:
        _drop_thread(client, tid)


# --------------------------------------------------------------------------
# 2. the gate — a moved thread row is re-read
# --------------------------------------------------------------------------


def test_reconcile_gate_rereads_when_the_thread_row_moves(stack):
    tid = "it-mirror-gate"
    client = stack.client
    _drop_thread(client, tid)
    try:
        _seed_thread(client, tid, "Mirror gate")
        _reconcile_mirrors()
        first = _mirror_item(client, tid)
        assert first is not None

        # A metadata PATCH moves the thread row (advances updated_at) — the
        # gate sees the mismatch and re-reads on the next pass. (Checkpoint
        # writes do NOT advance updated_at — that is the busy rule's job in
        # production and the sweep's job for idle-thread writes; the unit
        # suite covers both.)
        r = client.patch(f"{STACK}/threads/{tid}", json={"metadata": {"mirror_it": "2"}})
        assert r.status_code < 300, r.text
        assert _thread_updated_at(client, tid) != first["thread_updated_at"]

        _reconcile_mirrors()

        second = _mirror_item(client, tid)
        assert second is not None
        assert second["thread_updated_at"] == _thread_updated_at(client, tid)
    finally:
        _drop_thread(client, tid)


# --------------------------------------------------------------------------
# 3. orphans — an item whose thread is gone is pruned
# --------------------------------------------------------------------------


def test_reconcile_prunes_orphan_items(stack):
    tid = "it-mirror-orphan"
    client = stack.client
    r = client.put(
        f"{STACK}/store/items",
        json={
            "namespace": THREADS_NS,
            "key": tid,
            "value": {
                "values": {"title": "ghost"},
                "interrupted": False,
                "thread_updated_at": "",
                "mirrored_at": "2020-01-01T00:00:00+00:00",
            },
        },
    )
    assert r.status_code < 300, r.text
    try:
        assert _mirror_item(client, tid) is not None
        _reconcile_mirrors()
        assert _mirror_item(client, tid) is None, "the orphan item survived the pass"
    finally:
        _drop_thread(client, tid)
