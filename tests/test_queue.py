"""Unit tests for the issue queue dispatcher (``queue_worker.py``).

The worker is driven tick-by-tick (no sleeps) against a fake Aegra over
``httpx.MockTransport`` — the same transport-level interception the
OpenCode/GitHub mocks use (``tests/mock_opencode.py``): the real worker
code (URL building, JSON envelopes, the tick algorithm) runs, but no
server is needed. The fake serves the store (get/put/delete/search), the
thread search (honouring the status filter), thread states, and run
creation (scripted 200/409/500).
"""

from __future__ import annotations

import asyncio
import json
import logging

import httpx

from plan_approve_build.queue_worker import MAX_ATTEMPTS, QueueWorker

QUEUE_NS = ("users", "anonymous", "pipeline", "queue")
META_NS = ("users", "anonymous", "pipeline", "meta")

START_BODY = {"assistant_id": "pipeline", "input": {"status": "planning"}}


class FakeAegra:
    """Scriptable Aegra stand-in: store + threads + runs over a mock transport."""

    def __init__(self) -> None:
        # store: (namespace tuple, key) -> value dict
        self.store: dict[tuple[tuple[str, ...], str], dict] = {}
        # threads: thread_id -> {thread_id, status, metadata, updated_at, values}
        self.threads: dict[str, dict] = {}
        # Recorded run-creation ATTEMPTS: (thread_id, request body) — a 409/500
        # attempt lands here too; `started` holds the successful ones.
        self.runs: list[tuple[str, dict]] = []
        self.started: list[str] = []
        # thread_id -> status code the run-creation POST answers (default 200).
        self.run_status: dict[str, int] = {}
        # Recorded thread state updates: (thread_id, values).
        self.state_updates: list[tuple[str, dict]] = []
        # Every MUTATION (store write / thread state write) as
        # (method, path, body) — the write-surface assertions read this.
        self.mutations: list[tuple[str, str, dict]] = []

    # -- seeding helpers --------------------------------------------------------

    def add_thread(
        self,
        thread_id: str,
        *,
        thread_status: str = "idle",
        pipeline_status: str | None = "queued",
        updated_at: str = "2026-01-01T00:00:00Z",
    ) -> None:
        values = {} if pipeline_status is None else {"status": pipeline_status}
        self.threads[thread_id] = {
            "thread_id": thread_id,
            "status": thread_status,
            "metadata": {"graph": "pipeline"},
            "created_at": updated_at,
            "updated_at": updated_at,
            "values": values,
        }

    def enqueue(self, thread_id: str, enqueued_at: str, **extra) -> None:
        self.store[(QUEUE_NS, thread_id)] = {"enqueued_at": enqueued_at, **extra}

    def set_concurrency(self, value) -> None:
        self.store[(META_NS, "queue_concurrency")] = {"concurrency": value}

    def set_paused(self, value) -> None:
        self.store[(META_NS, "queue_paused")] = {"paused": value}

    def queue_keys(self) -> list[str]:
        return sorted(k for (ns, k) in self.store if ns == QUEUE_NS)

    # -- HTTP handling ---------------------------------------------------------

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        try:
            body = json.loads(request.content) if request.content else {}
        except json.JSONDecodeError:
            body = {}

        if method == "POST" and path == "/store/items/search":
            prefix = tuple(body.get("namespace_prefix") or [])
            items = [
                {"key": k, "value": v, "namespace": list(ns)}
                for (ns, k), v in self.store.items()
                if ns[: len(prefix)] == prefix
            ]
            return _json({"items": items, "total": len(items)})
        if method == "PUT" and path == "/store/items":
            self.mutations.append(("PUT", path, body))
            self.store[(tuple(body["namespace"]), body["key"])] = body["value"]
            return _json(None, 204)
        if method == "DELETE" and path == "/store/items":
            self.mutations.append(("DELETE", path, body))
            self.store.pop((tuple(body["namespace"]), body["key"]), None)
            return _json(None, 204)
        if method == "GET" and path == "/store/items":
            ns = tuple(
                p for p in (request.url.params.get("namespace") or "").split(".") if p
            )
            key = request.url.params.get("key") or ""
            value = self.store.get((ns, key))
            if value is None:
                return _json({"detail": "not found"}, 404)
            return _json({"namespace": list(ns), "key": key, "value": value})

        if method == "POST" and path == "/threads/search":
            meta = body.get("metadata") or {}
            status = body.get("status")
            found = [
                t
                for t in self.threads.values()
                if all(t.get("metadata", {}).get(k) == v for k, v in meta.items())
                and (status is None or t["status"] == status)
            ]
            return _json(found)

        if path.startswith("/threads/") and path.endswith("/state"):
            thread_id = path[len("/threads/") : -len("/state")]
            if method == "GET":
                t = self.threads.get(thread_id)
                if t is None:
                    return _json({"detail": "not found"}, 404)
                return _json({"values": t["values"], "next": [], "interrupts": []})
            if method == "POST":
                self.mutations.append(("POST", path, body))
                self.state_updates.append((thread_id, body.get("values") or {}))
                t = self.threads.get(thread_id)
                if t is not None:
                    t["values"].update(body.get("values") or {})
                return _json({"values": body.get("values") or {}})

        if method == "POST" and path.endswith("/runs"):
            thread_id = path[len("/threads/") : -len("/runs")]
            self.runs.append((thread_id, body))
            status = self.run_status.get(thread_id, 200)
            if status == 409:
                return _json({"detail": "Thread is already busy"}, 409)
            if status >= 400:
                return _json({"detail": "run creation failed"}, status)
            self.started.append(thread_id)
            return _json({"run_id": f"run_{thread_id}", "status": "pending"}, status)

        return _json({"detail": f"unmocked route: {method} {path}"}, 404)


def _json(payload, status: int = 200) -> httpx.Response:
    if payload is None:
        return httpx.Response(status)
    return httpx.Response(status, json=payload)


# --------------------------------------------------------------------------
# drivers
# --------------------------------------------------------------------------


def tick(fake: FakeAegra, user_id: str = "anonymous") -> None:
    """One dispatch pass against the fake (no sleeps — the tick algorithm
    is fully synchronous from the caller's view)."""

    async def _run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(fake.handle), base_url="http://aegra.test"
        ) as client:
            await QueueWorker(client, user_id).tick()

    asyncio.run(_run())


def started_ids(fake: FakeAegra) -> list[str]:
    """Threads whose run creation SUCCEEDED (failed attempts don't count)."""
    return list(fake.started)


# --------------------------------------------------------------------------
# 1. empty queue
# --------------------------------------------------------------------------


def test_empty_queue_starts_nothing():
    fake = FakeAegra()
    fake.add_thread("t-draft", thread_status="idle", pipeline_status="draft")
    tick(fake)
    assert fake.runs == []
    assert fake.mutations == []


# --------------------------------------------------------------------------
# 2. the happy path: head of the queue starts, item deleted
# --------------------------------------------------------------------------


def test_single_queued_issue_starts_with_the_start_button_body():
    fake = FakeAegra()
    fake.add_thread("t1", thread_status="idle", pipeline_status="queued")
    fake.enqueue("t1", "2026-01-01T00:00:00Z")
    tick(fake)
    # Exactly the run the Start button used to create.
    assert fake.runs == [("t1", START_BODY)]
    # The queue item is gone (dequeue == the dispatch).
    assert fake.queue_keys() == []


# --------------------------------------------------------------------------
# 3. FIFO by start time; a held slot blocks; the oldest starts when it frees
# --------------------------------------------------------------------------


def test_fifo_by_enqueue_time_and_slot_holding():
    fake = FakeAegra()
    fake.set_concurrency(1)
    # One issue in progress holds the only slot.
    fake.add_thread("active", thread_status="busy", pipeline_status="running")
    # Three queued — created in this order, but STARTED (enqueued) in a
    # different one: FIFO follows enqueued_at, not creation.
    fake.add_thread("late-created", pipeline_status="queued")
    fake.add_thread("early-created", pipeline_status="queued")
    fake.add_thread("middle", pipeline_status="queued")
    fake.enqueue("late-created", "2026-01-01T00:00:03Z")
    fake.enqueue("early-created", "2026-01-01T00:00:01Z")
    fake.enqueue("middle", "2026-01-01T00:00:02Z")

    # Slot held -> nothing starts (awaiting/running issues hold slots).
    tick(fake)
    assert fake.runs == []
    assert fake.queue_keys() == ["early-created", "late-created", "middle"]

    # The active issue finishes (done) -> the slot frees; the OLDEST start
    # (earliest enqueued_at) runs next — even though another issue was
    # created earlier.
    fake.threads["active"]["values"]["status"] = "done"
    fake.threads["active"]["status"] = "idle"
    tick(fake)
    assert started_ids(fake) == ["early-created"]
    assert fake.queue_keys() == ["late-created", "middle"]


# --------------------------------------------------------------------------
# 3b. tie-break: numeric ids sort numerically (the TS mirror does the same)
# --------------------------------------------------------------------------


def test_identical_enqueue_time_tie_breaks_numerically_for_numeric_ids():
    """Same enqueued_at: numeric thread ids ("1".."10"..) sort NUMERICALLY —
    "9" before "10", not lexicographically ("10" < "9" as strings). The
    dashboard's compareQueueOrder (dashboard/lib/queue.ts) mirrors this."""
    fake = FakeAegra()
    fake.set_concurrency(1)
    fake.add_thread("9", pipeline_status="queued")
    fake.add_thread("10", pipeline_status="queued")
    fake.add_thread("2", pipeline_status="queued")
    same = "2026-01-01T00:00:00Z"
    for tid in ("9", "10", "2"):
        fake.enqueue(tid, same)
    tick(fake)
    # The numerically smallest ("2") holds the only slot; the rest wait.
    assert started_ids(fake) == ["2"]
    tick(fake)
    tick(fake)
    # Then "9", then "10" — numeric order, not lexicographic.
    assert started_ids(fake) == ["2", "9", "10"]


def test_identical_enqueue_time_falls_back_to_lexicographic_for_ids():
    """Non-numeric ids keep the original lexicographic tie-break ("alpha"
    before "beta") — the numeric rule only applies when BOTH ids are digits."""
    fake = FakeAegra()
    fake.set_concurrency(1)
    fake.add_thread("beta", pipeline_status="queued")
    fake.add_thread("alpha", pipeline_status="queued")
    same = "2026-01-01T00:00:00Z"
    fake.enqueue("beta", same)
    fake.enqueue("alpha", same)
    tick(fake)
    assert started_ids(fake) == ["alpha"]


# --------------------------------------------------------------------------
# 4. concurrency 2 starts the next issues in order
# --------------------------------------------------------------------------


def test_concurrency_two_starts_two_in_enqueue_order():
    fake = FakeAegra()
    fake.set_concurrency(2)
    for name, at in (("a", "…02"), ("b", "…01"), ("c", "…03")):
        fake.add_thread(name, pipeline_status="queued")
        fake.enqueue(name, f"2026-01-01T00:00:{at}")
    tick(fake)
    # Two slots, three queued: the two oldest start, the third waits.
    assert started_ids(fake) == ["b", "a"]
    assert fake.queue_keys() == ["c"]


# --------------------------------------------------------------------------
# 5. concurrency setting: missing / malformed / out of range
# --------------------------------------------------------------------------


def test_concurrency_defaults_and_clamping():
    # Missing item -> 1.
    fake = FakeAegra()
    fake.add_thread("a", pipeline_status="queued")
    fake.add_thread("b", pipeline_status="queued")
    fake.enqueue("a", "2026-01-01T00:00:01Z")
    fake.enqueue("b", "2026-01-01T00:00:02Z")
    tick(fake)
    assert started_ids(fake) == ["a"]

    # Malformed value -> 1.
    fake = FakeAegra()
    fake.set_concurrency("lots")
    fake.add_thread("a", pipeline_status="queued")
    fake.add_thread("b", pipeline_status="queued")
    fake.enqueue("a", "2026-01-01T00:00:01Z")
    fake.enqueue("b", "2026-01-01T00:00:02Z")
    tick(fake)
    assert started_ids(fake) == ["a"]

    # Zero / negative -> clamped to 1.
    for bad in (0, -3):
        fake = FakeAegra()
        fake.set_concurrency(bad)
        fake.add_thread("a", pipeline_status="queued")
        fake.add_thread("b", pipeline_status="queued")
        fake.enqueue("a", "2026-01-01T00:00:01Z")
        fake.enqueue("b", "2026-01-01T00:00:02Z")
        tick(fake)
        assert started_ids(fake) == ["a"], f"concurrency {bad} must clamp to 1"


# --------------------------------------------------------------------------
# 6/7. stale items are pruned, never started
# --------------------------------------------------------------------------


def test_queued_thread_deleted_is_pruned():
    fake = FakeAegra()
    fake.enqueue("ghost", "2026-01-01T00:00:01Z")  # no thread at all (404)
    tick(fake)
    assert fake.runs == []
    assert fake.queue_keys() == []


def test_queued_thread_no_longer_queued_is_pruned():
    fake = FakeAegra()
    # Started by hand ("Start now") — the run already began.
    fake.add_thread("manual", pipeline_status="planning")
    fake.enqueue("manual", "2026-01-01T00:00:01Z")
    tick(fake)
    assert fake.runs == []
    assert fake.queue_keys() == []


# --------------------------------------------------------------------------
# 8. 409 (thread already busy) is a prune, not a failure
# --------------------------------------------------------------------------


def test_run_creation_conflict_prunes_without_retry():
    fake = FakeAegra()
    fake.add_thread("racer", thread_status="busy", pipeline_status="queued")
    fake.run_status["racer"] = 409
    fake.enqueue("racer", "2026-01-01T00:00:01Z")
    tick(fake)
    assert fake.runs == [("racer", START_BODY)]
    assert fake.queue_keys() == []
    # No demote, no attempt bookkeeping — a conflict is self-healing.
    assert fake.state_updates == []


# --------------------------------------------------------------------------
# 9. poison pill: repeated failures dequeue + demote to draft
# --------------------------------------------------------------------------


def test_repeated_run_failure_dequeues_and_demotes(caplog):
    fake = FakeAegra()
    fake.add_thread("poison", thread_status="error", pipeline_status="queued")
    fake.run_status["poison"] = 500
    fake.enqueue("poison", "2026-01-01T00:00:01Z")

    with caplog.at_level(logging.ERROR, logger="plan_approve_build.queue_worker"):
        tick(fake)
        # First failure: kept with an attempt counter.
        assert started_ids(fake) == []
        assert fake.queue_keys() == ["poison"]
        assert fake.store[(QUEUE_NS, "poison")]["attempts"] == 1
        assert fake.state_updates == []

        tick(fake)
        assert fake.store[(QUEUE_NS, "poison")]["attempts"] == 2

        tick(fake)
        # Cap reached: dequeued + best-effort demote to draft.
        assert fake.queue_keys() == []
        assert fake.state_updates == [("poison", {"status": "draft"})]
        assert any("demoted" in r.getMessage() for r in caplog.records)


# --------------------------------------------------------------------------
# 10. slot counting: which threads hold a slot
# --------------------------------------------------------------------------


def _single_candidate(thread_status: str, pipeline_status: str) -> FakeAegra:
    fake = FakeAegra()
    fake.add_thread("candidate", thread_status=thread_status, pipeline_status=pipeline_status)
    fake.add_thread("waiting", pipeline_status="queued")
    fake.enqueue("waiting", "2026-01-01T00:00:01Z")
    return fake


def test_busy_planning_holds_the_slot():
    fake = _single_candidate("busy", "planning")
    tick(fake)
    assert fake.runs == []  # no slot free


def test_interrupted_gate_and_escalation_hold_the_slot():
    for pipeline_status in ("awaiting_gate", "escalated"):
        fake = _single_candidate("interrupted", pipeline_status)
        tick(fake)
        assert fake.runs == [], f"{pipeline_status} must hold its slot"


def test_done_candidate_does_not_hold_the_slot():
    # A just-finished run still reports "interrupted"/busy for a moment, but
    # its pipeline status is done — the slot is free.
    fake = _single_candidate("interrupted", "done")
    tick(fake)
    assert started_ids(fake) == ["waiting"]


def test_error_thread_does_not_hold_the_slot():
    # The run is dead (thread status "error"): the queue keeps moving.
    fake = _single_candidate("error", "running")
    tick(fake)
    assert started_ids(fake) == ["waiting"]


def test_draft_and_queued_never_hold_a_slot():
    # They aren't in the busy/interrupted candidate sets at all — but pin it:
    # a mis-set thread status must not consume a slot.
    for pipeline_status in ("draft", "queued"):
        fake = _single_candidate("idle", pipeline_status)
        tick(fake)
        assert started_ids(fake) == ["waiting"], pipeline_status


def test_overflow_candidates_count_as_active_conservatively():
    # >100 candidates: the overflow counts as active WITHOUT fetching (the
    # worker under-starts rather than over-starts). 105 interrupted
    # candidates, all done — the 5 unfetched overflow still block the queue.
    fake = FakeAegra()
    for i in range(105):
        fake.add_thread(
            f"cand-{i:03d}",
            thread_status="interrupted",
            pipeline_status="done",
            updated_at=f"2026-01-01T00:00:{i:02d}",
        )
    fake.add_thread("waiting", pipeline_status="queued")
    fake.enqueue("waiting", "2026-01-01T00:00:01Z")
    tick(fake)
    assert fake.runs == []  # active >= 5 > concurrency 1 -> nothing starts


# --------------------------------------------------------------------------
# 11. the write surface: queue items + the demote only
# --------------------------------------------------------------------------


def test_worker_writes_only_queue_items_and_demotions():
    fake = FakeAegra()
    fake.set_concurrency(1)
    # A successful start, a stale prune, and a poison pill (demote).
    fake.add_thread("ok", pipeline_status="queued")
    fake.enqueue("ok", "2026-01-01T00:00:01Z")
    fake.enqueue("ghost", "2026-01-01T00:00:02Z")  # 404 -> prune
    fake.add_thread("poison", pipeline_status="queued")
    fake.run_status["poison"] = 500
    fake.enqueue("poison", "2026-01-01T00:00:03Z")
    for _ in range(MAX_ATTEMPTS):
        tick(fake)
    assert started_ids(fake) == ["ok"]

    for method, path, body in fake.mutations:
        if method == "POST":
            # Only the demote-to-draft state update.
            assert path.endswith("/state"), path
            assert body == {"values": {"status": "draft"}}, body
        elif method in ("PUT", "DELETE"):
            assert path == "/store/items", path
            # Only queue-namespace items (prunes / attempt bookkeeping).
            assert tuple(body["namespace"]) == QUEUE_NS, body
        else:
            raise AssertionError(f"unexpected mutation: {method} {path}")


# --------------------------------------------------------------------------
# 12. the pause flag ("Stop all queue" / "Start queue")
# --------------------------------------------------------------------------


def test_pause_blocks_a_tick_entirely():
    # While paused NOTHING happens: no run, items untouched — not even
    # prunes (the tick returns before touching the queue at all).
    fake = FakeAegra()
    fake.set_paused(True)
    fake.add_thread("a", pipeline_status="queued")
    fake.enqueue("a", "2026-01-01T00:00:01Z")
    fake.enqueue("ghost", "2026-01-01T00:00:02Z")  # would be pruned if not paused
    tick(fake)
    assert fake.runs == []
    assert fake.queue_keys() == ["a", "ghost"]
    assert fake.mutations == []


def test_malformed_pause_value_behaves_as_not_paused():
    # Only a literal {"paused": true} pauses; everything else is the default.
    for bad in (False, "yes", 1, None, ["paused"], {}):
        fake = FakeAegra()
        fake.set_paused(bad)
        fake.add_thread("a", pipeline_status="queued")
        fake.enqueue("a", "2026-01-01T00:00:01Z")
        tick(fake)
        assert started_ids(fake) == ["a"], f"pause value {bad!r} must not pause"

    # A non-dict store value is malformed too.
    fake = FakeAegra()
    fake.store[(META_NS, "queue_paused")] = "paused"
    fake.add_thread("a", pipeline_status="queued")
    fake.enqueue("a", "2026-01-01T00:00:01Z")
    tick(fake)
    assert started_ids(fake) == ["a"]


def test_clearing_the_pause_flag_resumes_dispatch():
    fake = FakeAegra()
    fake.add_thread("a", pipeline_status="queued")
    fake.add_thread("b", pipeline_status="queued")
    fake.enqueue("a", "2026-01-01T00:00:01Z")
    fake.enqueue("b", "2026-01-01T00:00:02Z")

    fake.set_paused(True)
    tick(fake)
    assert fake.runs == []
    assert fake.queue_keys() == ["a", "b"]

    # {"paused": false} resumes (the item may also be deleted entirely —
    # a missing key means not paused, covered by every other test here).
    fake.set_paused(False)
    tick(fake)
    assert started_ids(fake) == ["a"]
    assert fake.queue_keys() == ["b"]


def test_pause_mid_queue_drains_in_fifo_order_on_resume():
    # The pause only holds dispatches — the ordering contract is untouched:
    # on resume the queue still drains oldest-first.
    fake = FakeAegra()
    fake.set_concurrency(1)
    fake.add_thread("a", pipeline_status="queued")
    fake.add_thread("b", pipeline_status="queued")
    fake.add_thread("c", pipeline_status="queued")
    fake.enqueue("a", "2026-01-01T00:00:01Z")
    fake.enqueue("b", "2026-01-01T00:00:02Z")
    fake.enqueue("c", "2026-01-01T00:00:03Z")

    tick(fake)  # not paused yet: a starts (the only slot)
    assert started_ids(fake) == ["a"]

    fake.set_paused(True)
    tick(fake)
    assert started_ids(fake) == ["a"]  # b waits despite the free slot
    assert fake.queue_keys() == ["b", "c"]

    fake.set_paused(False)
    tick(fake)
    assert started_ids(fake) == ["a", "b"]
    assert fake.queue_keys() == ["c"]
