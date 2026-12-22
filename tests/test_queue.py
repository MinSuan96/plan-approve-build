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
from datetime import datetime, timezone

import httpx

from plan_approve_build.queue_worker import (
    AGENT_ERROR_SCAN_CAP,
    MAX_ATTEMPTS,
    MIRROR_ISSUE_CAP,
    MIRROR_SCAN_CAP,
    QueueWorker,
    ZOMBIE_SCAN_CAP,
    _DEFAULT_KILL_ERROR,
    _DEFAULT_LOST_ERROR,
    _lost_zombie_node,
    _platform_error_text,
)

QUEUE_NS = ("users", "anonymous", "pipeline", "queue")
DRAFTS_NS = ("users", "anonymous", "pipeline", "drafts")
THREADS_NS = ("users", "anonymous", "pipeline", "threads")
PINS_NS = ("users", "anonymous", "pipeline", "pins")
META_NS = ("users", "anonymous", "pipeline", "meta")
EVENTS_NS = ("users", "anonymous", "pipeline", "events")

START_BODY = {"assistant_id": "pipeline", "input": {"status": "planning"}}
# The gate's escalate decision — what the agent-error pass resumes a
# gate-paused thread with (the human still decides at the decision point).
RESUME_ESCALATE = {"assistant_id": "pipeline", "command": {"resume": {"action": "escalate"}}}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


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
        # thread_id -> the run-creation error body for status >= 400 (the
        # stranded-resume 400 carries its "Cannot resume" message; the
        # default body is generic).
        self.run_error: dict[str, dict] = {}
        # thread_id -> the thread's runs (NEWEST first — Aegra orders them so;
        # the watchdog reads the killed run's error text from the head).
        self.run_history: dict[str, list[dict]] = {}
        # thread_ids whose RUNS GET answers 500 (fault injection: the
        # watchdog's best-effort error-text fetch — the path's default text
        # must stand when it fails).
        self.runs_errors: set[str] = set()
        # thread_ids whose state GET answers 500 (fault injection: one bad
        # thread must never block the watchdog's scan).
        self.state_errors: set[str] = set()
        # Recorded thread state updates: (thread_id, values).
        self.state_updates: list[tuple[str, dict]] = []
        # Recorded thread state POSTs with the FULL body (thread_id, body) —
        # the ``as_node`` the watchdog's repair write carries rides here
        # (``state_updates`` keeps the values-only view the older tests read).
        self.state_posts: list[tuple[str, dict]] = []
        # thread_ids whose state POST answers WITHOUT the checkpoint
        # envelope (fault injection: the watchdog's GET fallback must
        # supply the checkpoint id for the resume run).
        self.state_post_no_checkpoint: set[str] = set()
        # thread_ids whose state POST answers 500 WITHOUT applying the
        # write (fault injection: the repair write's raise_for_status
        # failure — the per-thread guard must catch it, log, and the scan
        # must continue to the next thread).
        self.state_post_errors: set[str] = set()
        # thread_ids whose state GET OMITS the checkpoint id (fault
        # injection: response-shape drift on BOTH the POST envelope and
        # the GET fallback — the repair must start no run on a guessed
        # id: a loud log + the manual-start fallback).
        self.state_get_no_checkpoint_id: set[str] = set()
        # Threads DELETED via the API (the zombie sweep's finalization).
        self.deleted_threads: list[str] = []
        # Every state GET the fake ANSWERED, in order (thread_id) — the
        # mirror-gate tests assert on it ("nothing was re-read").
        self.state_reads: list[str] = []
        # thread_ids whose state GET answers 404 even though the thread is in
        # the search results (the deleted-between-search-and-read race).
        self.missing_states: set[str] = set()
        # Every MUTATION (store write / thread state write / thread delete)
        # as (method, path, body) — the write-surface assertions read this.
        # Store writes to the DERIVED thread mirror (THREADS_NS) stay out:
        # they are housekeeping, not the dispatch surface (mirror tests read
        # `store` directly).
        self.mutations: list[tuple[str, str, dict]] = []

    # -- seeding helpers --------------------------------------------------------

    def add_thread(
        self,
        thread_id: str,
        *,
        thread_status: str = "idle",
        pipeline_status: str | None = "queued",
        updated_at: str = "2026-01-01T00:00:00Z",
        extra_values: dict | None = None,
        next_nodes: list[str] | None = None,
        interrupts: list | None = None,
    ) -> None:
        values = {} if pipeline_status is None else {"status": pipeline_status}
        if extra_values:
            values.update(extra_values)
        self.threads[thread_id] = {
            "thread_id": thread_id,
            "status": thread_status,
            "metadata": {"graph": "pipeline"},
            "created_at": updated_at,
            "updated_at": updated_at,
            "values": values,
            "next": list(next_nodes or []),
            "interrupts": list(interrupts or []),
        }

    def enqueue(self, thread_id: str, enqueued_at: str, **extra) -> None:
        self.store[(QUEUE_NS, thread_id)] = {"enqueued_at": enqueued_at, **extra}

    def draft(self, thread_id: str, draft_since: str = "2026-01-01T00:00:00Z", **extra) -> None:
        self.store[(DRAFTS_NS, thread_id)] = {"draft_since": draft_since, **extra}

    def pin(self, thread_id: str, **extra) -> None:
        self.store[(PINS_NS, thread_id)] = {"name": "default", **extra}

    def mirror(
        self,
        thread_id: str,
        *,
        thread_updated_at: str = "2026-01-01T00:00:00Z",
        mirrored_at: str | None = None,
        values: dict | None = None,
        interrupted: bool = False,
    ) -> None:
        """Seed a thread-mirror item. The defaults MATCH ``add_thread``'s
        default ``updated_at`` and stamp ``mirrored_at`` NOW, so a seeded
        mirror reads as gate-fresh + un-aged unless the test overrides it."""
        self.store[(THREADS_NS, thread_id)] = {
            "values": values if values is not None else {"title": "t", "repo": "demo"},
            "interrupted": interrupted,
            "thread_updated_at": thread_updated_at,
            "mirrored_at": mirrored_at if mirrored_at is not None else _now_iso(),
        }

    def set_concurrency(self, value) -> None:
        self.store[(META_NS, "queue_concurrency")] = {"concurrency": value}

    def set_paused(self, value) -> None:
        self.store[(META_NS, "queue_paused")] = {"paused": value}

    def queue_keys(self) -> list[str]:
        return sorted(k for (ns, k) in self.store if ns == QUEUE_NS)

    def draft_keys(self) -> list[str]:
        return sorted(k for (ns, k) in self.store if ns == DRAFTS_NS)

    def pin_keys(self) -> list[str]:
        return sorted(k for (ns, k) in self.store if ns == PINS_NS)

    def mirror_keys(self) -> list[str]:
        return sorted(k for (ns, k) in self.store if ns == THREADS_NS)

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
            # The derived thread mirror is housekeeping, not dispatch
            # surface: it lands in `store` but stays out of `mutations`
            # (see the field comment).
            if tuple(body["namespace"]) != THREADS_NS:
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
                self.state_reads.append(thread_id)
                if thread_id in self.state_errors:
                    return _json({"detail": "boom"}, 500)
                if thread_id in self.missing_states:
                    return _json({"detail": "not found"}, 404)
                t = self.threads.get(thread_id)
                if t is None:
                    return _json({"detail": "not found"}, 404)
                payload = {
                    "values": t["values"],
                    "next": t.get("next") or [],
                    "interrupts": t.get("interrupts") or [],
                }
                # The real ThreadState carries the current checkpoint id
                # (the watchdog repair's fallback) — unless the drift fault
                # is armed for this thread.
                if thread_id not in self.state_get_no_checkpoint_id:
                    payload["checkpoint_id"] = f"ckpt-{thread_id}-current"
                return _json(payload)
            if method == "POST":
                if thread_id in self.state_post_errors:
                    # Fault injection: the write FAILS — nothing applied,
                    # nothing recorded; the worker's raise_for_status
                    # raises into the per-thread guard.
                    return _json({"detail": "boom"}, 500)
                self.mutations.append(("POST", path, body))
                self.state_updates.append((thread_id, body.get("values") or {}))
                self.state_posts.append((thread_id, body))
                t = self.threads.get(thread_id)
                if t is not None:
                    t["values"].update(body.get("values") or {})
                if thread_id in self.state_post_no_checkpoint:
                    # Fault injection: no checkpoint envelope — the
                    # watchdog's GET fallback must supply the id.
                    return _json({"values": body.get("values") or {}})
                # The real endpoint's envelope (ThreadStateUpdateResponse):
                # the checkpoint aupdate_state just created.
                n = sum(1 for tid, _ in self.state_posts if tid == thread_id)
                return _json(
                    {
                        "checkpoint": {
                            "checkpoint_id": f"ckpt-{thread_id}-{n}",
                            "thread_id": thread_id,
                            "checkpoint_ns": "",
                        }
                    }
                )

        if method == "DELETE" and path.startswith("/threads/"):
            # Thread deletion (the zombie sweep's finalization). No body.
            thread_id = path[len("/threads/") :]
            self.mutations.append(("DELETE", path, {}))
            self.deleted_threads.append(thread_id)
            self.threads.pop(thread_id, None)
            return _json(None, 204)

        if method == "GET" and path.endswith("/runs") and path.startswith("/threads/"):
            thread_id = path[len("/threads/") : -len("/runs")]
            if thread_id in self.runs_errors:
                return _json({"detail": "boom"}, 500)
            return _json(self.run_history.get(thread_id) or [])
        if method == "POST" and path.endswith("/runs"):
            thread_id = path[len("/threads/") : -len("/runs")]
            self.runs.append((thread_id, body))
            status = self.run_status.get(thread_id, 200)
            if status == 409:
                return _json({"detail": "Thread is already busy"}, 409)
            if status >= 400:
                return _json(
                    self.run_error.get(thread_id, {"detail": "run creation failed"}),
                    status,
                )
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

    # Slot held -> nothing starts (a running issue holds the slot).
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
# 3c. manual order: an explicit ``order`` beats FIFO; the unordered items
#     follow in the old FIFO order (the queue page's ↑/↓ + the top-of-queue
#     decision items)
# --------------------------------------------------------------------------


def test_manual_order_sorts_before_fifo_and_orders_among_themselves():
    """Items WITH an ``order`` sort first (by ``order``); items WITHOUT it
    follow, FIFO by ``enqueued_at`` — "manual order wins, new work goes to
    the back"."""
    fake = FakeAegra()
    fake.set_concurrency(1)
    for name in ("a", "b", "c"):
        fake.add_thread(name, pipeline_status="queued")
    # c ordered FIRST (1), a ordered SECOND (2); b carries no order and was
    # enqueued EARLIEST of the three — dispatch order: c, a, b.
    fake.enqueue("a", "2026-01-01T00:00:01Z", order=2)
    fake.enqueue("b", "2026-01-01T00:00:00Z")
    fake.enqueue("c", "2026-01-01T00:00:02Z", order=1)
    tick(fake)
    assert started_ids(fake) == ["c"]
    tick(fake)
    assert started_ids(fake) == ["c", "a"]
    tick(fake)
    assert started_ids(fake) == ["c", "a", "b"]


def test_equal_orders_tie_break_on_enqueued_at():
    # Two top-inserts (both order 0 — two decisions queued in the same
    # second): enqueued_at breaks the tie deterministically.
    fake = FakeAegra()
    fake.set_concurrency(1)
    fake.add_thread("x", pipeline_status="queued")
    fake.add_thread("y", pipeline_status="queued")
    fake.enqueue("x", "2026-01-01T00:00:02Z", order=0)
    fake.enqueue("y", "2026-01-01T00:00:01Z", order=0)
    tick(fake)
    assert started_ids(fake) == ["y"]


def test_malformed_order_is_ignored():
    # A malformed ``order`` (string / bool / non-integer-valued float / null)
    # is NOT a rank — the item falls back to the FIFO block (the worker's
    # malformed-value tolerance, same as the concurrency/pause settings). The
    # dashboard's comparators mirror this EXACTLY (integer-VALUE ranks — an
    # integer-valued float like 2.0 is a rank on BOTH sides; see
    # tests/test_queue_order_parity.py): a rank accepted on one side only
    # would sort the display order against the dispatch order.
    fake = FakeAegra()
    fake.set_concurrency(1)
    fake.add_thread("s", pipeline_status="queued")
    fake.add_thread("f", pipeline_status="queued")
    fake.enqueue("s", "2026-01-01T00:00:02Z", order="1")  # string — malformed
    fake.enqueue("f", "2026-01-01T00:00:01Z")  # FIFO — earlier anyway
    tick(fake)
    assert started_ids(fake) == ["f"]
    fake2 = FakeAegra()
    fake2.set_concurrency(1)
    fake2.add_thread("s", pipeline_status="queued")
    fake2.add_thread("f", pipeline_status="queued")
    fake2.enqueue("s", "2026-01-01T00:00:09Z", order=True)  # bool — malformed
    fake2.enqueue("f", "2026-01-01T00:00:01Z")  # FIFO — earlier enqueued_at
    tick(fake2)
    # If the bool were mistaken for a rank, "s" (order 1) would sort first;
    # malformed means BOTH are unordered and FIFO puts "f" first.
    assert started_ids(fake2) == ["f"]
    fake3 = FakeAegra()
    fake3.set_concurrency(1)
    fake3.add_thread("fl", pipeline_status="queued")
    fake3.add_thread("nl", pipeline_status="queued")
    fake3.add_thread("f", pipeline_status="queued")
    fake3.enqueue("fl", "2026-01-01T00:00:09Z", order=2.5)  # float — malformed
    fake3.enqueue("nl", "2026-01-01T00:00:08Z", order=None)  # null — malformed
    fake3.enqueue("f", "2026-01-01T00:00:01Z")  # FIFO — earliest anyway
    tick(fake3)
    # If 2.5/None were mistaken for ranks, "fl"/"nl" would sort into the
    # ordered block ahead of "f"; malformed means ALL are unordered and FIFO
    # puts "f" (the earliest enqueued_at) first.
    assert started_ids(fake3) == ["f"]
    # Control: a NEGATIVE integer IS a valid rank (integers sort by value —
    # the block is not assumed to start at 0/1).
    fake4 = FakeAegra()
    fake4.set_concurrency(1)
    fake4.add_thread("neg", pipeline_status="queued")
    fake4.add_thread("zero", pipeline_status="queued")
    fake4.enqueue("neg", "2026-01-01T00:00:09Z", order=-5)
    fake4.enqueue("zero", "2026-01-01T00:00:01Z", order=0)
    tick(fake4)
    assert started_ids(fake4) == ["neg"]
    # Control: an INTEGER-VALUED FLOAT is a valid rank too — JSON has a
    # SINGLE Number type, so a raw-written 2.0 arrives here as float 2.0 but
    # in the dashboard's JS as the integer 2 (which it RANKS;
    # Number.isInteger(2)). The worker ranks it too, or the displayed order
    # would disagree with the dispatch order (the TS side cannot tell 2.0
    # from 2 — the worker is the side that relaxes; the parity test in
    # tests/test_queue_order_parity.py pins both sides together).
    fake5 = FakeAegra()
    fake5.set_concurrency(1)
    fake5.add_thread("fltint", pipeline_status="queued")
    fake5.add_thread("fifo", pipeline_status="queued")
    fake5.enqueue("fltint", "2026-01-01T00:00:09Z", order=2.0)
    fake5.enqueue("fifo", "2026-01-01T00:00:01Z")
    tick(fake5)
    # If 2.0 were malformed, BOTH would be unordered and FIFO would put the
    # earlier "fifo" first; ranked, "fltint" (rank 2) sorts ahead of the
    # FIFO block despite the later enqueued_at.
    assert started_ids(fake5) == ["fltint"]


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

    # Non-finite floats (NaN / Infinity — only a raw-API write can store one;
    # JSON's own writers never produce it) are MALFORMED -> 1, never a raise:
    # ``int(nan)`` / ``int(inf)`` throw, and the raise aborts the WHOLE tick —
    # one corrupt settings item would wedge the dispatcher forever. The
    # route's display read treats them the same way (Number.isFinite -> 1).
    for bad in (float("nan"), float("inf"), float("-inf")):
        fake = FakeAegra()
        fake.set_concurrency(bad)
        fake.add_thread("a", pipeline_status="queued")
        fake.add_thread("b", pipeline_status="queued")
        fake.enqueue("a", "2026-01-01T00:00:01Z")
        fake.enqueue("b", "2026-01-01T00:00:02Z")
        tick(fake)  # must not raise
        assert started_ids(fake) == ["a"], f"concurrency {bad} must read as 1"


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
        # The demoted thread is re-indexed as a draft (the exhaustive
        # "Not in queue" list shows it for the manual retry). The sweep ran
        # BEFORE the demote this tick, so the item survives the tick.
        assert fake.draft_keys() == ["poison"]
        assert fake.store[(DRAFTS_NS, "poison")]["draft_since"]
        # The mirror touch-up: the demote is a checkpoint-only write (no
        # updated_at bump — the gate would not notice it), so the demote
        # path refreshes the mirror itself: the issues list shows "draft"
        # immediately, not after a sweep. The empty updated_at marks the
        # item for the next tick's canonical re-read.
        mirror = fake.store[(THREADS_NS, "poison")]
        assert mirror["values"]["status"] == "draft"
        assert mirror["thread_updated_at"] == ""


def test_malformed_attempts_never_wedge_the_tick():
    # A corrupt ``attempts`` value (a raw-API write, store corruption — the
    # worker only ever writes an int) must not RAISE in the failure
    # bookkeeping: the raise would abort the WHOLE tick (the run-loop catches
    # it and retries), so one corrupt item would wedge the dispatcher forever
    # — nothing after it in sort order would ever dispatch. Malformed -> the
    # counter restarts from 0 (the settings-read tolerance), and the tick
    # carries on with the rest of the queue.
    fake = FakeAegra()
    fake.add_thread("bad", thread_status="error", pipeline_status="queued")
    fake.add_thread("good", pipeline_status="queued")
    fake.run_status["bad"] = 500
    # "bad" sorts FIRST (earlier enqueued_at): before the fix its malformed
    # attempts raised mid-tick and "good" never dispatched.
    fake.enqueue("bad", "2026-01-01T00:00:01Z", attempts="boom")
    fake.enqueue("good", "2026-01-01T00:00:02Z")
    tick(fake)  # must not raise
    assert started_ids(fake) == ["good"]
    assert fake.store[(QUEUE_NS, "bad")]["attempts"] == 1  # restarted from 0
    # The normal poison-pill flow then completes from the repaired counter.
    tick(fake)
    assert fake.store[(QUEUE_NS, "bad")]["attempts"] == 2
    tick(fake)
    assert fake.queue_keys() == []
    assert fake.state_updates == [("bad", {"status": "draft"})]
    # A bool counter is malformed too (isinstance(bool, int) is True in
    # Python — the guard excludes it explicitly, like the order check).
    fake2 = FakeAegra()
    fake2.add_thread("b", thread_status="error", pipeline_status="queued")
    fake2.run_status["b"] = 500
    fake2.enqueue("b", "2026-01-01T00:00:01Z", attempts=True)
    tick(fake2)
    assert fake2.store[(QUEUE_NS, "b")]["attempts"] == 1


# --------------------------------------------------------------------------
# 10. slot counting: which threads hold a slot
# --------------------------------------------------------------------------


def _single_candidate(
    thread_status: str,
    pipeline_status: str,
    updated_at: str = "2026-01-01T00:00:00Z",
) -> FakeAegra:
    fake = FakeAegra()
    fake.add_thread(
        "candidate",
        thread_status=thread_status,
        pipeline_status=pipeline_status,
        updated_at=updated_at,
    )
    fake.add_thread("waiting", pipeline_status="queued")
    fake.enqueue("waiting", "2026-01-01T00:00:01Z")
    return fake


def test_busy_planning_holds_the_slot():
    fake = _single_candidate("busy", "planning")
    tick(fake)
    assert fake.runs == []  # no slot free


def test_interrupted_gate_and_escalation_release_their_slot():
    # The contract flip (issue #24): a human-waiting thread consumes zero
    # compute while a human decides — it does NOT hold a slot, and the
    # queue keeps flowing (its decision re-queues the thread at the top
    # instead; see the decision-item tests below).
    for pipeline_status in ("awaiting_gate", "escalated"):
        fake = _single_candidate("interrupted", pipeline_status)
        tick(fake)
        assert started_ids(fake) == ["waiting"], (
            f"{pipeline_status} must release its slot"
        )


def test_busy_resume_mid_flight_counts_as_active():
    # A decision resume whose first checkpoint hasn't landed yet: the
    # thread is BUSY but its pipeline status still reads the decision
    # point — the run IS the work, so it counts (the tick window between
    # a resume dispatch and the graph's status write must never
    # over-start).
    fake = FakeAegra()
    fake.set_concurrency(1)
    fake.add_thread("resuming", thread_status="busy", pipeline_status="awaiting_gate")
    fake.add_thread("waiting", pipeline_status="queued")
    fake.enqueue("waiting", "2026-01-01T00:00:01Z")
    tick(fake)
    assert fake.runs == []  # the mid-flight resume holds the only slot


def test_done_candidate_does_not_hold_the_slot():
    # A just-finished run still reports "interrupted"/busy for a moment, but
    # its pipeline status is done — the slot is free. The FRESH timestamp is
    # the point: the zombie sweep skips it (a just-finished run is not a
    # frozen zombie), so the slot count is what this test exercises.
    fresh = datetime.now(timezone.utc).isoformat()
    fake = _single_candidate("interrupted", "done", updated_at=fresh)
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
    fresh = datetime.now(timezone.utc).isoformat()
    for i in range(105):
        fake.add_thread(
            f"cand-{i:03d}",
            thread_status="interrupted",
            pipeline_status="done",
            # FRESH: the just-finished shape the zombie sweep must skip —
            # the overflow counting is what this test exercises.
            updated_at=fresh,
        )
    fake.add_thread("waiting", pipeline_status="queued")
    fake.enqueue("waiting", "2026-01-01T00:00:01Z")
    tick(fake)
    assert fake.runs == []  # active >= 5 > concurrency 1 -> nothing starts


# --------------------------------------------------------------------------
# 11. the write surface: queue items + the demote + the draft index
# --------------------------------------------------------------------------


def test_worker_write_surface_is_bounded():
    fake = FakeAegra()
    fake.set_concurrency(1)
    # A successful start, a stale prune, a poison pill (demote), and a
    # zombie (frozen interrupted run over a terminal status).
    fake.add_thread("ok", pipeline_status="queued")
    fake.enqueue("ok", "2026-01-01T00:00:01Z")
    fake.enqueue("ghost", "2026-01-01T00:00:02Z")  # 404 -> prune
    fake.add_thread("poison", pipeline_status="queued")
    fake.run_status["poison"] = 500
    fake.enqueue("poison", "2026-01-01T00:00:03Z")
    _frozen_zombie(fake, "zombie")
    fake.pin("zombie")  # the pin goes with the deleted thread
    fake.mirror("zombie")  # so does its mirror item
    for _ in range(MAX_ATTEMPTS):
        tick(fake)
    assert started_ids(fake) == ["ok"]

    for method, path, body in fake.mutations:
        if method == "POST":
            # Only the demote-to-draft state update.
            assert path.endswith("/state"), path
            assert body == {"values": {"status": "draft"}}, body
        elif method == "DELETE" and path.startswith("/threads/"):
            # The zombie sweep's thread deletion (no body).
            assert path == "/threads/zombie", path
        elif method in ("PUT", "DELETE"):
            assert path == "/store/items", path
            # Queue-namespace items (prunes / attempt bookkeeping), the
            # draft index (the demote re-indexes), a deleted zombie's pin,
            # or a deleted zombie's thread-mirror item. No other namespace
            # is ever written. (Mirror BACKFILL writes stay out of
            # `mutations` by design — the derived cache is not dispatch
            # surface; the mirror tests read `store` directly.)
            assert tuple(body["namespace"]) in (
                QUEUE_NS,
                DRAFTS_NS,
                PINS_NS,
                THREADS_NS,
            ), body
        else:
            raise AssertionError(f"unexpected mutation: {method} {path}")


# --------------------------------------------------------------------------
# 11b. the draft-index reconcile sweep (housekeeping — runs regardless of pause)
# --------------------------------------------------------------------------


def test_sweep_prunes_draft_item_for_deleted_thread():
    # The thread is gone (state 404) — the index item is an orphan.
    fake = FakeAegra()
    fake.draft("gone")
    tick(fake)
    assert fake.draft_keys() == []


def test_sweep_prunes_draft_item_for_thread_that_left_draft():
    # Started through a path that missed the index write — no longer a draft.
    fake = FakeAegra()
    fake.add_thread("started", thread_status="busy", pipeline_status="running")
    fake.draft("started")
    tick(fake)
    assert fake.draft_keys() == []


def test_sweep_keeps_real_drafts():
    # status == "draft" survives — the sweep never deletes a valid draft.
    fake = FakeAegra()
    fake.add_thread("keep", thread_status="idle", pipeline_status="draft")
    fake.draft("keep")
    tick(fake)
    assert fake.draft_keys() == ["keep"]


def test_sweep_keeps_item_on_transient_state_error():
    # A blip (state GET 500) must never delete on doubt — the item stays.
    fake = FakeAegra()
    fake.add_thread("flaky", thread_status="idle", pipeline_status="draft")
    fake.draft("flaky")
    fake.state_errors.add("flaky")
    tick(fake)
    assert fake.draft_keys() == ["flaky"]


def test_sweep_runs_while_paused():
    # Housekeeping, not dispatch: the sweep prunes orphans even while the
    # queue is paused (the dispatch pass itself stays frozen).
    fake = FakeAegra()
    fake.set_paused(True)
    fake.add_thread("keep", thread_status="idle", pipeline_status="draft")
    fake.draft("keep")
    fake.draft("gone")  # orphan — no thread
    tick(fake)
    assert fake.draft_keys() == ["keep"]
    assert fake.runs == []  # dispatch still frozen


def test_sweep_fault_never_blocks_dispatch():
    # A draft item whose state read blows up is skipped; the dispatch pass
    # still runs (the queued issue starts).
    fake = FakeAegra()
    fake.add_thread("ok", pipeline_status="queued")
    fake.enqueue("ok", "2026-01-01T00:00:01Z")
    fake.add_thread("flaky", thread_status="idle", pipeline_status="draft")
    fake.draft("flaky")
    fake.state_errors.add("flaky")
    tick(fake)
    assert started_ids(fake) == ["ok"]


# --------------------------------------------------------------------------
# 11c. the zombie-run sweep (housekeeping — runs regardless of pause)
# --------------------------------------------------------------------------


def _frozen_zombie(
    fake: FakeAegra,
    thread_id: str = "z1",
    *,
    pipeline_status: str = "cancelled",
    updated_at: str = "2020-01-01T00:00:00Z",
    interrupts: list | None = None,
) -> None:
    """One thread whose run is frozen at "interrupted" while the pipeline
    state is terminal — the shape a cancel path leaves behind when it writes
    a terminal status over a paused run without finalizing it."""
    fake.add_thread(
        thread_id,
        thread_status="interrupted",
        pipeline_status=pipeline_status,
        updated_at=updated_at,
        interrupts=list(interrupts or []),
    )


def test_sweep_deletes_terminal_thread_with_frozen_run():
    # The signature: terminal status + frozen run + old timestamp. The
    # thread is deleted (out of the candidate sets) with its store items —
    # including its thread-mirror item.
    fake = FakeAegra()
    _frozen_zombie(fake)
    fake.pin("z1")
    fake.enqueue("z1", "2020-01-01T00:00:01Z")
    fake.draft("z1")
    fake.mirror("z1")
    tick(fake)
    assert fake.deleted_threads == ["z1"]
    assert "z1" not in fake.threads
    assert fake.pin_keys() == []
    assert fake.queue_keys() == []
    assert fake.draft_keys() == []
    assert fake.mirror_keys() == []


def test_sweep_deletes_done_threads_with_frozen_runs_too():
    fake = FakeAegra()
    _frozen_zombie(fake, pipeline_status="done")
    tick(fake)
    assert fake.deleted_threads == ["z1"]


def test_sweep_keeps_legitimately_interrupted_threads():
    # A decision point (gate/escalation) or live work is NOT a zombie — the
    # frozen-run shape only counts over a TERMINAL status.
    fake = FakeAegra()
    for status in ("awaiting_gate", "escalated", "planning", "running", "draft", "queued"):
        _frozen_zombie(fake, f"keep-{status}", pipeline_status=status)
    tick(fake)
    assert fake.deleted_threads == []


def test_sweep_keeps_fresh_timestamps():
    # A cancel in flight: the terminal status was written moments ago — the
    # run may still finalize on its own (the just-finished shape).
    fake = FakeAegra()
    _frozen_zombie(fake, updated_at=datetime.now(timezone.utc).isoformat())
    tick(fake)
    assert fake.deleted_threads == []


def test_sweep_keeps_pending_interrupts():
    # Terminal status BUT a pending interrupt: ambiguous — leave it (a human
    # may still need the decision point).
    fake = FakeAegra()
    _frozen_zombie(fake, interrupts=[{"id": "int-1", "value": {}}])
    tick(fake)
    assert fake.deleted_threads == []


def test_sweep_never_touches_busy_threads():
    # The sweep searches "interrupted" only — a busy thread with a terminal
    # status (its run is still live) is left to finalize itself.
    fake = FakeAegra()
    fake.add_thread("busy-z", thread_status="busy", pipeline_status="cancelled")
    tick(fake)
    assert fake.deleted_threads == []


def test_sweep_zombie_runs_while_paused():
    # Housekeeping, not dispatch: the sweep deletes zombies even while the
    # queue is paused (the dispatch pass itself stays frozen). (Distinct
    # name from the draft-index sweep's pause test — a duplicate name here
    # SHADOWED it: Python keeps the LAST binding, so the draft-side test
    # never ran.)
    fake = FakeAegra()
    fake.set_paused(True)
    _frozen_zombie(fake)
    fake.add_thread("waiting", pipeline_status="queued")
    fake.enqueue("waiting", "2026-01-01T00:00:01Z")
    tick(fake)
    assert fake.deleted_threads == ["z1"]
    assert fake.runs == []  # dispatch still frozen
    assert fake.queue_keys() == ["waiting"]


def test_sweep_one_bad_thread_never_blocks_the_others():
    # A state read that 500s is logged and skipped — the sweep continues
    # (the bad thread is FIRST: it must never block what follows). No queue
    # items here: the dispatch pass returns before the slot count, which
    # reads candidate states itself (a flaky candidate tripping the tick is
    # the pre-existing retry design, not the sweep's concern).
    fake = FakeAegra()
    fake.state_errors.add("bad")
    _frozen_zombie(fake, "bad")
    _frozen_zombie(fake, "good1")
    _frozen_zombie(fake, "good2")
    tick(fake)
    assert fake.deleted_threads == ["good1", "good2"]


def test_sweep_zombie_gone_before_the_slot_count():
    # The sweep runs BEFORE the dispatch pass in the same tick: the zombie
    # is deleted before the candidate sets are searched for the slot count,
    # and the queued issue starts.
    fake = FakeAegra()
    _frozen_zombie(fake)
    fake.add_thread("ok", pipeline_status="queued")
    fake.enqueue("ok", "2026-01-01T00:00:01Z")
    tick(fake)
    assert fake.deleted_threads == ["z1"]
    assert started_ids(fake) == ["ok"]


def test_sweep_scan_cap_backlog_drains_without_starving():
    # The cap counts ACTED-ON threads: a 60-zombie backlog deletes 50 on the
    # first tick and the remaining 10 on the next — none is stranded.
    fake = FakeAegra()
    for i in range(60):
        _frozen_zombie(fake, f"z{i:02d}")
    tick(fake)
    assert len(fake.deleted_threads) == ZOMBIE_SCAN_CAP
    tick(fake)
    assert len(fake.deleted_threads) == 60


# --------------------------------------------------------------------------
# 11d. the thread-mirror reconcile (housekeeping — runs regardless of pause)
# --------------------------------------------------------------------------


def test_mirror_backfills_display_fields():
    # A thread with no mirror item: one state read, one item with exactly
    # the display fields the issues list needs — never the full state.
    fake = FakeAegra()
    fake.add_thread(
        "t1",
        pipeline_status="awaiting_gate",
        extra_values={"title": "T1", "issue": "first line\nrest", "repo": "demo", "round": 2},
        interrupts=[{"a": 1}],
    )
    tick(fake)
    m = fake.store[(THREADS_NS, "t1")]
    assert m["values"] == {
        "title": "T1",
        "repo": "demo",
        "issue": "first line\nrest",
        "status": "awaiting_gate",
        "round": 2,
    }
    assert m["interrupted"] is True
    assert m["thread_updated_at"] == "2026-01-01T00:00:00Z"
    assert m["mirrored_at"]


def test_mirror_omits_missing_optional_fields():
    # status/round absent from the state are OMITTED (not nulled) — the
    # list's fallbacks see the same shape a values-less row has always had.
    fake = FakeAegra()
    fake.add_thread("t1", pipeline_status=None, extra_values={"title": "T1"})
    tick(fake)
    values = fake.store[(THREADS_NS, "t1")]["values"]
    assert "status" not in values
    assert "round" not in values
    assert values["title"] == "T1"


def test_mirror_gate_skips_unchanged_idle_threads():
    # Fresh mirror (thread_updated_at matches, mirrored_at now) + idle run:
    # the gate skips it — NOT ONE state read. This is what makes the pass
    # cheap in steady state (the 99-idle-threads economy).
    fake = FakeAegra()
    fake.add_thread("t1", thread_status="idle", pipeline_status="done",
                    extra_values={"title": "T1"})
    fake.mirror("t1", values={"title": "OLD"})
    before = dict(fake.store[(THREADS_NS, "t1")])
    tick(fake)
    assert fake.state_reads == []
    assert fake.store[(THREADS_NS, "t1")] == before  # untouched, not rewritten


def test_mirror_rereads_when_the_thread_row_moves():
    # The thread's updated_at differs from the mirror's record (a run
    # started/finalized, a status transition, a metadata edit — anything
    # that touches the thread row): one read, mirror refreshed.
    fake = FakeAegra()
    fake.add_thread("t1", pipeline_status="done", extra_values={"title": "T1", "round": 3})
    fake.mirror("t1", thread_updated_at="2020-01-01T00:00:00Z", values={"title": "OLD"})
    tick(fake)
    assert fake.state_reads == ["t1"]
    m = fake.store[(THREADS_NS, "t1")]
    assert m["values"]["title"] == "T1"
    assert m["values"]["round"] == 3
    assert m["thread_updated_at"] == "2026-01-01T00:00:00Z"


def test_mirror_rereads_busy_threads_every_tick():
    # A busy run's intermediate checkpoint writes do NOT advance the
    # thread's updated_at (the row only moves at run boundaries) — the
    # busy rule re-reads the thread anyway, so stage transitions stay
    # near-live in the mirror.
    fake = FakeAegra()
    fake.add_thread("t1", thread_status="busy", pipeline_status="running",
                    extra_values={"title": "T1"})
    fake.mirror("t1", values={"title": "stale"})  # gate-fresh otherwise
    tick(fake)
    assert fake.state_reads == ["t1"]
    assert fake.store[(THREADS_NS, "t1")]["values"]["title"] == "T1"


def test_mirror_sweep_rereads_aged_items():
    # Gate-fresh but AGED (mirrored_at older than MIRROR_SWEEP_SECS): the
    # convergence sweep re-reads it — the backstop for writes that touch
    # neither the thread row nor a writer's synchronous mirror upsert.
    fake = FakeAegra()
    fake.add_thread("t1", pipeline_status="done", extra_values={"title": "T1"})
    fake.mirror("t1", mirrored_at="2020-01-01T00:00:00Z", values={"title": "OLD"})
    tick(fake)
    assert fake.state_reads == ["t1"]
    assert fake.store[(THREADS_NS, "t1")]["values"]["title"] == "T1"


def test_mirror_scan_cap_drains_a_backlog_over_ticks():
    # The one-time backfill (and any backlog) is capped per tick so it
    # drains over consecutive ticks without stalling dispatch.
    fake = FakeAegra()
    for i in range(MIRROR_SCAN_CAP + 5):
        fake.add_thread(f"t{i}", pipeline_status="done")
    tick(fake)
    assert len(fake.mirror_keys()) == MIRROR_SCAN_CAP
    assert len(fake.state_reads) == MIRROR_SCAN_CAP
    tick(fake)
    assert len(fake.mirror_keys()) == MIRROR_SCAN_CAP + 5
    assert len(fake.state_reads) == MIRROR_SCAN_CAP + 5


def test_mirror_prunes_items_for_deleted_threads():
    # Orphan: a mirror item whose thread is gone from the search.
    fake = FakeAegra()
    fake.mirror("ghost")
    fake.add_thread("t1", pipeline_status="done")
    tick(fake)
    assert fake.mirror_keys() == ["t1"]


def test_mirror_prunes_item_when_the_state_read_404s():
    # The race: the thread was in the search but gone by the read — the
    # item goes with it.
    fake = FakeAegra()
    fake.add_thread("t1", thread_status="busy", pipeline_status="running")
    fake.mirror("t1")
    fake.missing_states.add("t1")
    tick(fake)
    assert fake.mirror_keys() == []


def test_mirror_read_error_keeps_the_item():
    # "Nothing is mutated on doubt": a state-read fault SKIPS the thread —
    # the mirror item stays exactly as it was (the next tick retries).
    fake = FakeAegra()
    fake.add_thread("t1", thread_status="busy", pipeline_status="running",
                    extra_values={"title": "T1"})
    fake.mirror("t1", values={"title": "OLD"})
    fake.state_errors.add("t1")
    tick(fake)
    assert fake.store[(THREADS_NS, "t1")]["values"]["title"] == "OLD"
    assert fake.mirror_keys() == ["t1"]


def test_mirror_caps_the_issue_text():
    # The list only ever displays the issue's first line, and the mirror
    # rides every issues poll — the text is capped.
    fake = FakeAegra()
    fake.add_thread(
        "t1",
        pipeline_status="draft",
        extra_values={"title": "", "issue": "x" * (MIRROR_ISSUE_CAP + 500)},
    )
    tick(fake)
    assert len(fake.store[(THREADS_NS, "t1")]["values"]["issue"]) == MIRROR_ISSUE_CAP


def test_mirror_reconciles_while_the_queue_is_paused():
    # Housekeeping runs REGARDLESS of pause: a paused queue must not freeze
    # the mirror (paused issues are exactly what the list shows) — while
    # dispatch still does nothing.
    fake = FakeAegra()
    fake.set_paused(True)
    fake.add_thread("t1", pipeline_status="queued", extra_values={"title": "T1"})
    tick(fake)
    assert fake.store[(THREADS_NS, "t1")]["values"]["title"] == "T1"
    assert fake.runs == []


# --------------------------------------------------------------------------
# 12. the pause flag ("Stop queue" / "Start queue")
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


# --------------------------------------------------------------------------
# 13. the platform-kill watchdog (BG_JOB_TIMEOUT_SECS zombies)
# --------------------------------------------------------------------------


def _zombie(
    fake: FakeAegra,
    thread_id: str = "z1",
    *,
    pipeline_status: str = "running",
    next_nodes: tuple = ("implement",),
    error_message: str = "Job exceeded maximum execution time",
    **extra_values,
) -> None:
    """One errored thread whose state still claims an in-flight stage — the
    zombie shape a platform kill leaves behind (issue 13)."""
    fake.add_thread(
        thread_id,
        thread_status="error",
        pipeline_status=pipeline_status,
        extra_values=dict(extra_values),
        next_nodes=list(next_nodes),
    )
    fake.run_history[thread_id] = [
        {
            "run_id": f"run_{thread_id}",
            "status": "error",
            "error_message": error_message,
        }
    ]


def test_watchdog_escalates_a_zombie_thread():
    fake = FakeAegra()
    _zombie(fake)
    tick(fake)
    # The kill's job-timeout text arrives TAGGED (the friendly default +
    # the raw text in parentheses — issue 36, recommendation 3: a platform
    # kill must not read like a genuine stage failure on the card).
    tagged = f'{_DEFAULT_KILL_ERROR} ("Job exceeded maximum execution time")'
    # The breadcrumb + the consumable kill marker...
    assert len(fake.state_updates) == 1
    thread_id, values = fake.state_updates[0]
    assert thread_id == "z1"
    assert values["status"] == "escalated"
    assert values["stage_error"] == {"node": "implement", "error": tagged}
    assert values["escalation"] == {
        "node": "implement",
        "reason": "stage_error",
        "error": tagged,
    }
    kill = values["platform_kill"]
    assert kill["node"] == "implement"
    assert kill["run_id"] == "run_z1"
    assert kill["killed_at"]  # ISO timestamp
    assert values["timeline"][0]["node"] == "implement"
    assert values["timeline"][0]["delta"]["status"] == "escalated"
    # ...and the command-form recovery run (re-executes the pending task).
    assert fake.runs == [
        ("z1", {"assistant_id": "pipeline", "command": {"goto": "implement"}})
    ]


def test_watchdog_tags_a_reaper_error_on_the_pending_task_path():
    # The lease reaper's terminal message (a worker-restart orphan's
    # retry-budget exhaustion) no longer reads like a genuine pr-stage
    # failure — and the RAW text rides along inside the tag (the live
    # kill test's substring contract).
    fake = FakeAegra()
    _zombie(fake, error_message="Max retries exceeded after repeated worker failures")
    tick(fake)
    error = fake.state_updates[0][1]["escalation"]["error"]
    assert error == (
        "platform: run lost during a worker restart — the stage never "
        'failed on its own ("Max retries exceeded after repeated worker '
        'failures")'
    )
    assert "Max retries exceeded after repeated worker failures" in error


def test_watchdog_generic_error_text_when_the_kill_text_is_unavailable():
    fake = FakeAegra()
    _zombie(fake)
    fake.run_history["z1"] = []  # the runs fetch comes back empty
    tick(fake)
    values = fake.state_updates[0][1]
    assert "BG_JOB_TIMEOUT_SECS" in values["escalation"]["error"]
    assert values["platform_kill"]["run_id"] is None


def test_watchdog_pending_path_proceeds_when_the_runs_fetch_fails():
    # The runs fetch serves BOTH zombie shapes (it moved ahead of the
    # pending/next-less branch): a 500 there leaves the kill's text and
    # run id unknown — the pending-task path still repairs, on its
    # default text, and the recovery run still starts.
    fake = FakeAegra()
    _zombie(fake)
    fake.runs_errors.add("z1")
    tick(fake)
    values = fake.state_updates[0][1]
    assert values["escalation"]["error"] == _DEFAULT_KILL_ERROR
    assert values["stage_error"]["error"] == _DEFAULT_KILL_ERROR
    assert values["platform_kill"]["run_id"] is None
    assert started_ids(fake) == ["z1"]


def test_watchdog_skips_non_zombie_error_threads():
    # Error threads whose state does NOT claim an in-flight stage are not
    # zombies: terminal/queued statuses and value-less states. A next-less
    # thread (no pending task) is no longer skipped by shape alone (issue
    # 36): it is skipped ONLY when nothing resolves the lost node — the
    # resolvable shapes are repaired (section 13b); this one carries no
    # escalation context, no stage_error, and no timeline.
    fake = FakeAegra()
    for status in ("done", "cancelled", "escalated", "draft", "queued"):
        fake.add_thread(
            f"e-{status}",
            thread_status="error",
            pipeline_status=status,
            next_nodes=["implement"],
        )
    fake.add_thread(
        "e-novalues", thread_status="error", pipeline_status=None, next_nodes=["implement"]
    )
    fake.add_thread("e-nopending", thread_status="error", pipeline_status="running")
    tick(fake)
    assert fake.state_updates == []
    assert fake.runs == []


def test_watchdog_is_idempotent_across_ticks():
    # The escalated status leaves the zombie set: later ticks skip the thread
    # (no second write, no second recovery run).
    fake = FakeAegra()
    _zombie(fake)
    tick(fake)
    tick(fake)
    tick(fake)
    assert len(fake.state_updates) == 1
    assert len(fake.runs) == 1


def test_watchdog_recovery_run_failure_keeps_the_state_write():
    # Loud log, state stays written, no exception, no retry — and the next
    # tick's zombie check skips the thread (escalated status).
    fake = FakeAegra()
    _zombie(fake)
    fake.run_status["z1"] = 500
    tick(fake)
    assert len(fake.state_updates) == 1
    assert fake.started == []
    tick(fake)
    assert len(fake.runs) == 1  # exactly one attempt, no retry loop


def test_watchdog_409_is_tolerated():
    # Something else already started the thread: the marker stands, nothing
    # is started, no exception.
    fake = FakeAegra()
    _zombie(fake)
    fake.run_status["z1"] = 409
    tick(fake)
    assert len(fake.state_updates) == 1
    assert fake.started == []


def test_watchdog_runs_while_paused():
    # Recovery housekeeping is NOT dispatch: the pause flag holds the queue,
    # never the watchdog.
    fake = FakeAegra()
    fake.set_paused(True)
    _zombie(fake)
    fake.add_thread("waiting", pipeline_status="queued")
    fake.enqueue("waiting", "2026-01-01T00:00:01Z")
    tick(fake)
    assert [tid for tid, _ in fake.state_updates] == ["z1"]
    assert started_ids(fake) == ["z1"]  # only the watchdog's recovery run
    assert fake.queue_keys() == ["waiting"]  # the dispatch pass is still paused


def test_watchdog_one_bad_thread_never_blocks_the_others():
    # A state fetch that 500s is logged and skipped — the scan continues
    # (the bad thread is FIRST: it must never block what follows).
    fake = FakeAegra()
    fake.state_errors.add("bad")
    fake.add_thread("bad", thread_status="error", pipeline_status="running", next_nodes=["plan"])
    _zombie(fake, "good1")
    _zombie(fake, "good2")
    tick(fake)
    assert {tid for tid, _ in fake.state_updates} == {"good1", "good2"}


def test_watchdog_scan_cap_backlog_does_not_starve():
    # The cap counts ACTED-ON threads, not examinations: a 60-thread backlog
    # escalates 50 on the first tick and the remaining 10 on the next — no
    # thread is stranded by the slice.
    fake = FakeAegra()
    for i in range(60):
        _zombie(fake, f"z{i:02d}")
    tick(fake)
    assert len(fake.state_updates) == 50
    tick(fake)
    assert len(fake.state_updates) == 60


# --------------------------------------------------------------------------
# 13b. the next-less lost-resume zombie (issue 36): a resume crashed
#      mid-write-application (LangGraph InvalidUpdateError) CONSUMED the
#      escalation interrupt WITHOUT applying its writes — the thread row
#      says error, the pipeline state still claims an in-flight stage, but
#      next is empty, no interrupt remains, and NO component could ever
#      decide it. The watchdog repairs it the way the operator did
#      manually (docs/report/2026-12-21-issue-36-bricked-thread.md): a
#      state write through the lost node's router (as_node) + a
#      checkpoint-only resume run.
# --------------------------------------------------------------------------

# The crash's own error text (the latest run's): a GENUINE graph error —
# the tagger must pass it through verbatim, never reframe it.
_CRASH_ERROR = (
    "InvalidUpdateError: At key 'status': Can receive only one value per step"
)


def test_platform_error_text_tags_the_platform_origins_and_passes_the_rest():
    # reaper: framed honestly, the raw text preserved inside (the live
    # kill test's substring contract depends on it).
    reaper = "Max retries exceeded after repeated worker failures"
    assert _platform_error_text(reaper, _DEFAULT_LOST_ERROR) == (
        "platform: run lost during a worker restart — the stage never "
        f'failed on its own ("{reaper}")'
    )
    # job timeout: the friendly default + the raw text in parentheses.
    timeout = "Job exceeded maximum execution time"
    assert _platform_error_text(timeout, _DEFAULT_LOST_ERROR) == (
        f'{_DEFAULT_KILL_ERROR} ("{timeout}")'
    )
    # A genuine stage/graph error: passed through VERBATIM (the card must
    # keep telling the truth about real failures).
    assert _platform_error_text(_CRASH_ERROR, _DEFAULT_KILL_ERROR) == _CRASH_ERROR
    # Empty/missing: the caller's default stands.
    assert _platform_error_text(None, _DEFAULT_LOST_ERROR) == _DEFAULT_LOST_ERROR
    assert _platform_error_text("   ", _DEFAULT_KILL_ERROR) == _DEFAULT_KILL_ERROR


def _nextless_zombie(
    fake: FakeAegra,
    thread_id: str = "n1",
    *,
    pipeline_status: str = "running",
    latest_run_status: str = "error",
    error_message: str = _CRASH_ERROR,
    **extra_values,
) -> None:
    """One errored thread in the ISSUE 36 shape: the thread row says error,
    the pipeline state still claims an in-flight stage, but the crashed
    resume left NO pending task and NO interrupt — nothing runs, nothing
    polls, no card renders."""
    fake.add_thread(
        thread_id,
        thread_status="error",
        pipeline_status=pipeline_status,
        extra_values=dict(extra_values),
        next_nodes=[],
    )
    fake.run_history[thread_id] = [
        {
            "run_id": f"run_{thread_id}",
            "status": latest_run_status,
            "error_message": error_message,
        }
    ]


def test_watchdog_re_escalates_the_issue_36_incident_shape():
    # The incident: pr escalated on the reaper's message, the user's Retry
    # crashed mid-apply (the interrupt consumed, the writes rejected) —
    # the escalation context SURVIVED (the resume's writes never landed).
    fake = FakeAegra()
    reaper = "Max retries exceeded after repeated worker failures"
    _nextless_zombie(
        fake,
        "n1",
        escalation={"node": "pr", "reason": "stage_error", "error": reaper},
        stage_error={"node": "pr", "error": reaper},
        timeline=[
            # the watchdog's first escalation breadcrumb, then the CRASHED
            # resume's partial write — the last event before the zombie.
            {
                "node": "pr",
                "at": "2026-12-20T16:20:52+00:00",
                "delta": {"status": "escalated", "error": reaper},
            },
            {
                "node": "escalated",
                "at": "2026-12-20T16:21:32+00:00",
                "delta": {"status": "running"},
            },
        ],
    )
    tick(fake)
    # ONE state write: the status flip + a breadcrumb — the escalation
    # context is PRESERVED exactly like the manual repair (the card keeps
    # showing the ORIGINAL error; no fresh stage_error/escalation, no
    # platform_kill marker — the repair run lands directly on the decision
    # node, and continue must re-run pr FOR REAL).
    assert len(fake.state_updates) == 1
    thread_id, values = fake.state_updates[0]
    assert thread_id == "n1"
    assert values["status"] == "escalated"
    assert set(values) == {"status", "timeline"}
    assert values["timeline"][0]["node"] == "pr"
    assert values["timeline"][0]["delta"] == {"status": "escalated"}
    # The write carries the LOST node as ``as_node``: Aegra applies the
    # values as if pr had written them, and pr's router (stage_error ->
    # escalated) recomputes next: ["escalated"].
    assert len(fake.state_posts) == 1
    post_thread_id, post_body = fake.state_posts[0]
    assert post_thread_id == "n1"
    assert post_body["as_node"] == "pr"
    # ...and the recovery run is CHECKPOINT-ONLY: the NEW checkpoint's id
    # from the state write's envelope, input stays None — Pregel resumes
    # from next and the escalated node's REAL interrupt renders the card.
    assert fake.runs == [
        (
            "n1",
            {"assistant_id": "pipeline", "checkpoint": {"checkpoint_id": "ckpt-n1-1"}},
        )
    ]


def test_watchdog_nextless_repair_writes_a_fresh_context_when_none_exists():
    # No escalation context anywhere (a work node's writes were rejected
    # BEFORE any escalation existed): the write carries the FULL set — a
    # fresh stage_error + escalation + the breadcrumb with the error note.
    # The crash's genuine error text passes through the tagger VERBATIM.
    fake = FakeAegra()
    _nextless_zombie(fake, "n2", stage_error={"node": "implement", "error": "boom"})
    tick(fake)
    values = fake.state_updates[0][1]
    assert values["status"] == "escalated"
    assert values["stage_error"] == {"node": "implement", "error": _CRASH_ERROR}
    assert values["escalation"] == {
        "node": "implement",
        "reason": "stage_error",
        "error": _CRASH_ERROR,
    }
    assert values["timeline"][0]["node"] == "implement"
    assert values["timeline"][0]["delta"] == {
        "status": "escalated",
        "error": _CRASH_ERROR,
    }
    # NO kill marker: continue must re-run the named node FOR REAL (the
    # marker would short-circuit it back to the decision).
    assert "platform_kill" not in values
    assert fake.state_posts[0][1]["as_node"] == "implement"
    assert len(fake.runs) == 1


def test_watchdog_nextless_repair_resolves_the_node_from_the_timeline():
    # No context at all: the backward timeline scan skips the terminal
    # node (the crashed resume's last write) and the GATE event (a gate
    # router follows the recorded decision, not stage_error — never a
    # safe as_node) and lands on the work stage.
    fake = FakeAegra()
    _nextless_zombie(
        fake,
        "n3",
        timeline=[
            {
                "node": "implement",
                "at": "2026-12-20T16:10:00+00:00",
                "delta": {"status": "running"},
            },
            {
                "node": "gate1",
                "at": "2026-12-20T16:15:00+00:00",
                "delta": {"gate": {"action": "approve", "note": None}},
            },
            {
                "node": "escalated",
                "at": "2026-12-20T16:21:32+00:00",
                "delta": {"status": "running"},
            },
        ],
    )
    tick(fake)
    assert fake.state_posts[0][1]["as_node"] == "implement"
    assert len(fake.runs) == 1


def test_lost_zombie_node_resolution_order():
    # escalation context wins; stage_error is the defensive sibling; the
    # timeline is the last resort (terminal nodes and gate events skipped).
    assert (
        _lost_zombie_node(
            {
                "values": {
                    "escalation": {"node": "pr"},
                    "stage_error": {"node": "plan"},
                }
            }
        )
        == "pr"
    )
    assert _lost_zombie_node({"values": {"stage_error": {"node": "plan"}}}) == "plan"
    assert (
        _lost_zombie_node(
            {
                "values": {
                    "timeline": [
                        {"node": "gate1", "delta": {"gate": {"action": "approve"}}},
                        {"node": "verify", "delta": {"status": "pass"}},
                        {"node": "escalated", "delta": {"status": "running"}},
                    ]
                }
            }
        )
        == "verify"
    )
    # Nothing resolvable -> None (the caller skips the thread, never
    # fabricates a write).
    assert _lost_zombie_node({"values": {}}) is None
    assert (
        _lost_zombie_node(
            {"values": {"timeline": [{"node": "done", "delta": {"status": "done"}}]}}
        )
        is None
    )


def test_watchdog_nextless_with_no_resolvable_node_is_skipped():
    # No escalation context, no stage_error, and a timeline that is
    # missing / empty / gate-only / terminal-only: the thread is left for
    # manual repair (a loud log) — never a fabricated write, no exception.
    for timeline in (
        None,
        [],
        [{"node": "gate1", "at": "t", "delta": {"gate": {"action": "approve"}}}],
        [{"node": "escalated", "at": "t", "delta": {"status": "running"}}],
        [{"node": "done", "at": "t", "delta": {"status": "done"}}],
    ):
        fake = FakeAegra()
        extra = {} if timeline is None else {"timeline": timeline}
        _nextless_zombie(fake, "n4", **extra)
        tick(fake)
        assert fake.state_updates == []
        assert fake.state_posts == []
        assert fake.runs == []


def test_watchdog_nextless_skips_a_pending_interrupt():
    # A pending interrupt: the card IS the decision point — the repair
    # only fires when NOTHING can decide the thread.
    fake = FakeAegra()
    _nextless_zombie(
        fake,
        "n5",
        escalation={"node": "pr", "reason": "stage_error", "error": "boom"},
        stage_error={"node": "pr", "error": "boom"},
    )
    fake.threads["n5"]["interrupts"] = [{"id": "i1", "value": {"kind": "escalation"}}]
    tick(fake)
    assert fake.state_updates == []
    assert fake.runs == []


def test_watchdog_nextless_skips_when_the_latest_run_is_not_errored():
    # Defensive: the search filters to error ROWS, but a latest run that
    # is still live (busy) or already restored (interrupted) means
    # something else owns the thread — never repair on top of it.
    for status in ("busy", "interrupted"):
        fake = FakeAegra()
        _nextless_zombie(
            fake,
            "n6",
            latest_run_status=status,
            escalation={"node": "pr", "reason": "stage_error", "error": "boom"},
        )
        tick(fake)
        assert fake.state_updates == []
        assert fake.runs == []


def test_watchdog_nextless_proceeds_when_the_runs_fetch_fails():
    # The runs fetch is best effort: a failure leaves the latest status
    # UNKNOWN — the thread-row search already filtered to error rows, so
    # the repair proceeds with the path's default text.
    fake = FakeAegra()
    _nextless_zombie(fake, "n7", stage_error={"node": "pr", "error": "boom"})
    fake.runs_errors.add("n7")
    tick(fake)
    assert len(fake.state_updates) == 1
    values = fake.state_updates[0][1]
    assert values["escalation"]["error"] == _DEFAULT_LOST_ERROR
    assert len(fake.runs) == 1


def test_watchdog_nextless_repair_is_idempotent_across_ticks():
    # The escalated status leaves the zombie set: later ticks skip the
    # thread (no second write, no second recovery run).
    fake = FakeAegra()
    _nextless_zombie(
        fake,
        "n8",
        escalation={"node": "pr", "reason": "stage_error", "error": "boom"},
        stage_error={"node": "pr", "error": "boom"},
    )
    tick(fake)
    tick(fake)
    tick(fake)
    assert len(fake.state_updates) == 1
    assert len(fake.runs) == 1


def test_watchdog_nextless_409_is_tolerated():
    # Something else already started the thread: the repair state stands,
    # nothing is started, no exception.
    fake = FakeAegra()
    _nextless_zombie(
        fake,
        "n9",
        escalation={"node": "pr", "reason": "stage_error", "error": "boom"},
        stage_error={"node": "pr", "error": "boom"},
    )
    fake.run_status["n9"] = 409
    tick(fake)
    assert len(fake.state_updates) == 1
    assert fake.started == []


def test_watchdog_nextless_run_failure_keeps_the_state_write():
    # Loud log, state stays written, no exception, no retry — and the next
    # tick's zombie check skips the thread (escalated status).
    fake = FakeAegra()
    _nextless_zombie(
        fake,
        "n10",
        escalation={"node": "pr", "reason": "stage_error", "error": "boom"},
        stage_error={"node": "pr", "error": "boom"},
    )
    fake.run_status["n10"] = 500
    tick(fake)
    assert len(fake.state_updates) == 1
    assert fake.started == []
    tick(fake)
    assert len(fake.runs) == 1  # exactly one attempt, no retry loop


def test_watchdog_nextless_falls_back_to_the_state_get_for_the_checkpoint_id():
    # The state POST's envelope is Aegra's response shape — if it ever
    # drifts (no checkpoint id), ONE state GET supplies the current
    # checkpoint id for the resume run.
    fake = FakeAegra()
    _nextless_zombie(
        fake,
        "n11",
        escalation={"node": "pr", "reason": "stage_error", "error": "boom"},
        stage_error={"node": "pr", "error": "boom"},
    )
    fake.state_post_no_checkpoint.add("n11")
    tick(fake)
    assert fake.runs == [
        (
            "n11",
            {
                "assistant_id": "pipeline",
                "checkpoint": {"checkpoint_id": "ckpt-n11-current"},
            },
        )
    ]


def test_watchdog_nextless_state_post_failure_does_not_block_the_scan():
    # The repair write's raise_for_status failure propagates to the
    # per-thread guard: the bad thread is logged and skipped (nothing
    # applied), the scan continues to the good one — one bad thread never
    # blocks the rest, on the next-less path too.
    fake = FakeAegra()
    fake.state_post_errors.add("bad")
    _nextless_zombie(
        fake,
        "bad",
        escalation={"node": "pr", "reason": "stage_error", "error": "boom"},
        stage_error={"node": "pr", "error": "boom"},
    )
    _nextless_zombie(
        fake,
        "good",
        escalation={"node": "pr", "reason": "stage_error", "error": "boom"},
        stage_error={"node": "pr", "error": "boom"},
    )
    tick(fake)
    # The bad thread: the fake answers 500 BEFORE any mutation — no write,
    # no run. The good one still got the full repair.
    assert [tid for tid, _ in fake.state_posts] == ["good"]
    assert fake.state_posts[0][1]["as_node"] == "pr"
    assert fake.runs == [
        (
            "good",
            {
                "assistant_id": "pipeline",
                "checkpoint": {"checkpoint_id": "ckpt-good-1"},
            },
        )
    ]


def test_watchdog_nextless_without_any_checkpoint_id_writes_but_starts_no_run():
    # Response-shape drift on BOTH sources — the POST envelope gone AND
    # the GET fallback's id gone (drift must not strand the repair with a
    # GUESSED id): the escalation state still lands (the status flip takes
    # the thread out of the zombie set), but NO run is started — a loud
    # log + the manual-start fallback is the contract.
    fake = FakeAegra()
    _nextless_zombie(
        fake,
        "n12",
        escalation={"node": "pr", "reason": "stage_error", "error": "boom"},
        stage_error={"node": "pr", "error": "boom"},
    )
    fake.state_post_no_checkpoint.add("n12")
    fake.state_get_no_checkpoint_id.add("n12")
    tick(fake)
    assert len(fake.state_updates) == 1
    assert fake.state_updates[0][1]["status"] == "escalated"
    assert fake.runs == []
    assert fake.started == []
    # The next tick leaves the thread alone (the status flipped).
    tick(fake)
    assert len(fake.state_updates) == 1


def test_watchdog_nextless_proceeds_when_the_runs_list_is_empty():
    # An errored row with NO runs at all: the latest status stays unknown
    # (the thread-row search already filtered to error rows) — the repair
    # proceeds on the path's default text, with a FRESH context (no
    # escalation context anywhere to preserve).
    fake = FakeAegra()
    _nextless_zombie(fake, "n13", stage_error={"node": "pr", "error": "boom"})
    fake.run_history["n13"] = []
    tick(fake)
    values = fake.state_updates[0][1]
    assert values["escalation"]["error"] == _DEFAULT_LOST_ERROR
    assert fake.state_posts[0][1]["as_node"] == "pr"
    assert len(fake.runs) == 1


def test_watchdog_nextless_preserve_variant_adds_a_missing_stage_error():
    # The escalation context SURVIVED but stage_error did NOT (the
    # stage/stop/watchdog paths always write the pair together — but the
    # repair must not TRUST that): the write adds stage_error back,
    # because the as_node router routes to "escalated" ONLY on its
    # truthiness — without it the repair would recompute next to the
    # FOLLOWING stage instead of the decision point.
    fake = FakeAegra()
    _nextless_zombie(
        fake,
        "n14",
        escalation={"node": "pr", "reason": "stage_error", "error": "boom"},
    )
    tick(fake)
    values = fake.state_updates[0][1]
    assert values["status"] == "escalated"
    assert values["stage_error"] == {"node": "pr", "error": _CRASH_ERROR}
    # The surviving escalation context is NOT overwritten (PRESERVED —
    # the write carries only the flip, the defensive stage_error, and
    # the breadcrumb).
    assert "escalation" not in values
    assert fake.state_posts[0][1]["as_node"] == "pr"
    assert len(fake.runs) == 1


# --------------------------------------------------------------------------
# 14. the agent-error escalation pass (a LATE report_error — the stage
#     already recorded its submit; the thread-level marker is the carrier)
# --------------------------------------------------------------------------


def _seed_agent_error(fake: FakeAegra, thread_id: str, **extra) -> None:
    """Seed a pending agent-error marker (what the MCP server's late-report
    write lands: ``events/<thread_id>`` -> ``agent_error``)."""
    value = {
        "message": "the recorded result is wrong",
        "kind": "blocked",
        "session_id": "ses_1",
        "stage_id": "plan",
        "stage_key": "plan",
        "at": "2026-12-19T00:00:00+00:00",
    }
    value.update(extra)
    fake.store[((*EVENTS_NS, thread_id), "agent_error")] = value


def _gate_thread(
    fake: FakeAegra, thread_id: str = "g1", interrupt_kind: str = "gate1"
) -> None:
    """A thread paused at a GATE interrupt (the reported scenario: the stage
    recorded its submit, the graph moved on to the gate, the agent escalated
    late)."""
    fake.add_thread(
        thread_id,
        thread_status="interrupted",
        pipeline_status="awaiting_gate",
        interrupts=[{"id": "int-1", "value": {"kind": interrupt_kind}}],
    )


def test_agent_error_resumes_a_gate_paused_thread():
    fake = FakeAegra()
    _gate_thread(fake)
    _seed_agent_error(fake, "g1")
    tick(fake)
    # ONE resume run with the gate's escalate decision — the thread lands at
    # the escalation decision point, where a HUMAN still decides.
    assert fake.runs == [("g1", RESUME_ESCALATE)]
    assert fake.started == ["g1"]
    # The marker is NOT deleted by the worker: the gate node merges + consumes
    # it while the resumed run executes (deleting at POST time would race the
    # graph).
    assert ((*EVENTS_NS, "g1"), "agent_error") in fake.store


def test_agent_error_origin_does_not_change_the_workers_gate_resume():
    """A review-origin marker found at a later gate still resumes only that
    GATE. Rewriting the resume target here would race the graph; the gate node
    owns origin attribution when it consumes the marker."""
    fake = FakeAegra()
    _gate_thread(fake, "g-later", interrupt_kind="gate2")
    _seed_agent_error(
        fake,
        "g-later",
        session_id="ses_review",
        stage_id="review",
        stage_key="review:0",
    )
    tick(fake)
    assert fake.runs == [("g-later", RESUME_ESCALATE)]
    marker = fake.store[(((*EVENTS_NS, "g-later"), "agent_error"))]
    assert marker["stage_id"] == "review"
    assert marker["stage_key"] == "review:0"


def test_agent_error_at_the_escalation_decision_is_pruned():
    # The thread is ALREADY at the decision point (a human is deciding — the
    # gate's own merge may still be in flight, or the report landed after a
    # manual escalation): the worker never fabricates a decision; the marker
    # is consumed.
    fake = FakeAegra()
    fake.add_thread(
        "e1",
        thread_status="interrupted",
        pipeline_status="escalated",
        interrupts=[{"id": "int-2", "value": {"kind": "escalation"}}],
    )
    _seed_agent_error(fake, "e1")
    tick(fake)
    assert fake.runs == []
    assert ((*EVENTS_NS, "e1"), "agent_error") not in fake.store


def test_agent_error_on_a_running_thread_is_left_alone():
    # No interrupt (running/idle): a stage's wait loop bails on the marker,
    # or the next decision point consumes it — the worker leaves it.
    fake = FakeAegra()
    fake.add_thread("r1", thread_status="busy", pipeline_status="running")
    _seed_agent_error(fake, "r1")
    tick(fake)
    assert fake.runs == []
    assert ((*EVENTS_NS, "r1"), "agent_error") in fake.store


def test_agent_error_pruned_for_terminal_and_missing_threads():
    fake = FakeAegra()
    fake.add_thread("d1", thread_status="idle", pipeline_status="done")
    _seed_agent_error(fake, "d1")
    fake.add_thread("c1", thread_status="idle", pipeline_status="cancelled")
    _seed_agent_error(fake, "c1")
    # The marker-driven scan finds the marker even when the thread is GONE
    # (state 404) — the item is pruned with it.
    _seed_agent_error(fake, "gone")
    tick(fake)
    assert fake.runs == []
    assert ((*EVENTS_NS, "d1"), "agent_error") not in fake.store
    assert ((*EVENTS_NS, "c1"), "agent_error") not in fake.store
    assert ((*EVENTS_NS, "gone"), "agent_error") not in fake.store


def test_agent_error_resume_conflict_keeps_the_marker():
    # A human resumed concurrently (or the thread is busy): 409 — the marker
    # stands; the next tick re-evaluates against the thread's new position.
    fake = FakeAegra()
    _gate_thread(fake)
    _seed_agent_error(fake, "g1")
    fake.run_status["g1"] = 409
    tick(fake)
    assert fake.started == []
    assert ((*EVENTS_NS, "g1"), "agent_error") in fake.store
    # The thread moved on (the human's resume landed — it is now at the
    # escalation decision point): the next tick prunes the marker, no second
    # resume.
    fake.run_status.pop("g1")
    fake.threads["g1"]["interrupts"] = [
        {"id": "int-2", "value": {"kind": "escalation"}}
    ]
    fake.threads["g1"]["values"]["status"] = "escalated"
    tick(fake)
    assert len(fake.runs) == 1  # exactly the 409 attempt — no second resume
    assert ((*EVENTS_NS, "g1"), "agent_error") not in fake.store


def test_agent_error_scan_cap_drains_a_backlog():
    # The cap counts ACTED-ON threads (resumes + prunes): a 60-thread backlog
    # resumes 50 on the first tick; the acted-on threads' markers are consumed
    # by the resumed runs (the gate's merge — simulated here) and the rest
    # follow on the next tick — no thread is stranded by the slice.
    fake = FakeAegra()
    for i in range(60):
        _gate_thread(fake, f"t{i:02d}")
        _seed_agent_error(fake, f"t{i:02d}")
    tick(fake)
    assert [tid for tid, _ in fake.runs] == [
        f"t{i:02d}" for i in range(AGENT_ERROR_SCAN_CAP)
    ]
    for i in range(AGENT_ERROR_SCAN_CAP):
        fake.store.pop(((*EVENTS_NS, f"t{i:02d}"), "agent_error"), None)
    tick(fake)
    assert len(fake.runs) == 60
    assert fake.runs[AGENT_ERROR_SCAN_CAP][0] == f"t{AGENT_ERROR_SCAN_CAP:02d}"


def test_agent_error_one_bad_thread_never_blocks_the_others():
    # A state fetch that 500s is logged and skipped — the scan continues (the
    # bad thread is FIRST: it must never block what follows).
    fake = FakeAegra()
    fake.state_errors.add("bad")
    _gate_thread(fake, "bad")
    _seed_agent_error(fake, "bad")
    _gate_thread(fake, "good")
    _seed_agent_error(fake, "good")
    tick(fake)
    assert fake.runs == [("good", RESUME_ESCALATE)]


def test_agent_error_pass_runs_while_paused():
    # Recovery housekeeping is NOT dispatch: the pause flag holds the queue,
    # never the agent-error pass — and the pass never touches the dispatch
    # surface (the queued item stays put).
    fake = FakeAegra()
    fake.set_paused(True)
    _gate_thread(fake)
    _seed_agent_error(fake, "g1")
    fake.add_thread("waiting", pipeline_status="queued")
    fake.enqueue("waiting", "2026-01-01T00:00:01Z")
    tick(fake)
    assert fake.runs == [("g1", RESUME_ESCALATE)]  # only the pass's resume
    assert fake.queue_keys() == ["waiting"]  # the dispatch pass is still paused


def test_agent_error_pass_prunes_consumed_tombstones():
    # A node-side store without ``delete`` tombstones the consumed marker
    # ({"consumed": true}): garbage — the pass prunes it so no later gate
    # pause re-escalates on an answered report.
    fake = FakeAegra()
    _gate_thread(fake)
    _seed_agent_error(fake, "g1", consumed=True)
    tick(fake)
    assert fake.runs == []  # a consumed report never re-escalates
    assert ((*EVENTS_NS, "g1"), "agent_error") not in fake.store


# --------------------------------------------------------------------------
# 15. decision items: a human decision on a paused thread re-enters the
#     queue (order 0 + a ``resume`` payload) and the dispatcher RESUMES the
#     thread with it instead of starting a fresh pipeline (issue #24)
# --------------------------------------------------------------------------


def _decision(
    fake: FakeAegra,
    thread_id: str,
    *,
    thread_status: str = "interrupted",
    pipeline_status: str = "escalated",
) -> None:
    """One thread parked at a decision point with its decision queued at
    the top (the dashboard's decide() write shape: order 0 + resume)."""
    fake.add_thread(
        thread_id,
        thread_status=thread_status,
        pipeline_status=pipeline_status,
    )
    fake.enqueue(
        thread_id,
        "2026-01-01T00:00:01Z",
        order=0,
        resume={"action": "continue"},
    )


def test_decision_item_resumes_an_escalated_thread():
    fake = FakeAegra()
    _decision(fake, "e1")
    tick(fake)
    # The SAME command shape the thread page's card sends — never the
    # fresh-start input.
    assert fake.runs == [
        ("e1", {"assistant_id": "pipeline", "command": {"resume": {"action": "continue"}}})
    ]
    assert fake.started == ["e1"]
    assert fake.queue_keys() == []  # the dispatch consumed the item


def test_decision_item_resumes_an_awaiting_gate_thread():
    fake = FakeAegra()
    _decision(
        fake,
        "g1",
        pipeline_status="awaiting_gate",
    )
    fake.store[(QUEUE_NS, "g1")]["resume"] = {"action": "approve", "note": None}
    tick(fake)
    assert fake.runs == [
        ("g1", {"assistant_id": "pipeline", "command": {"resume": {"action": "approve", "note": None}}})
    ]
    assert fake.queue_keys() == []


def test_decision_item_on_a_non_decision_point_is_pruned():
    # The thread moved on (its status is no longer a decision point —
    # resumed from another tab, started by hand, terminal): prune, never
    # resume. The dispatcher never double-resumes.
    for status in ("queued", "running", "done"):
        fake = FakeAegra()
        fake.add_thread("t1", pipeline_status=status)
        fake.enqueue(
            "t1", "2026-01-01T00:00:01Z", order=0, resume={"action": "continue"}
        )
        tick(fake)
        assert fake.runs == [], status
        assert fake.queue_keys() == [], status


def test_decision_item_on_a_deleted_thread_is_pruned():
    fake = FakeAegra()
    fake.enqueue(
        "ghost", "2026-01-01T00:00:01Z", order=0, resume={"action": "continue"}
    )
    tick(fake)
    assert fake.runs == []
    assert fake.queue_keys() == []


def test_decision_item_conflict_prunes_without_retry():
    # Something else already resumed the thread (409): a prune, never a
    # failure — no demote, no attempt bookkeeping.
    fake = FakeAegra()
    _decision(fake, "e1")
    fake.run_status["e1"] = 409
    tick(fake)
    assert len(fake.runs) == 1
    assert fake.queue_keys() == []
    assert fake.state_updates == []


def test_decision_item_stranded_thread_is_pruned_loudly(caplog):
    # Aegra refuses EVERY resume on the thread (an earlier run errored
    # while its interrupt stayed pending — the stranded shape): retrying
    # can never succeed. Prune with a loud log, never demote — the thread
    # page's stranded guidance (direct close / delete) is the way out.
    fake = FakeAegra()
    fake.add_thread("s1", thread_status="error", pipeline_status="escalated")
    fake.run_status["s1"] = 400
    fake.run_error["s1"] = {
        "message": "Cannot resume: thread is not in interrupted state"
    }
    fake.enqueue(
        "s1", "2026-01-01T00:00:01Z", order=0, resume={"action": "continue"}
    )
    with caplog.at_level(logging.ERROR, logger="plan_approve_build.queue_worker"):
        tick(fake)
    assert len(fake.runs) == 1
    assert fake.queue_keys() == []
    assert fake.state_updates == []  # no demote — the thread is mid-flight
    assert any("stranded" in r.getMessage() for r in caplog.records)


def test_decision_item_attempt_cap_dequeues_without_demote(caplog):
    # The poison pill on a DECISION item: past the cap the item is
    # dequeued, but the thread is NOT demoted to draft — it sits at its
    # decision point; the card on its page is the manual retry (a fresh
    # decision re-queues).
    fake = FakeAegra()
    _decision(fake, "e1")
    fake.run_status["e1"] = 500
    with caplog.at_level(logging.ERROR, logger="plan_approve_build.queue_worker"):
        for _ in range(MAX_ATTEMPTS):
            tick(fake)
        # The attempt bookkeeping still rode the item while it waited.
        assert fake.queue_keys() == []
    assert fake.state_updates == []  # NO demote
    assert fake.draft_keys() == []  # no draft index entry either
    assert any("manual retry" in r.getMessage() for r in caplog.records)


def test_decision_item_at_top_dispatches_before_older_fifo_items():
    """The decision re-queues its thread AT THE TOP (order 0): it resumes
    before FIFO items enqueued EARLIER — and the concurrency is still
    respected (one slot -> one dispatch, the older item waits)."""
    fake = FakeAegra()
    fake.set_concurrency(1)
    fake.add_thread("old", pipeline_status="queued")
    fake.add_thread("decided", thread_status="interrupted", pipeline_status="escalated")
    fake.enqueue("old", "2026-01-01T00:00:00Z")  # enqueued FIRST
    fake.enqueue(
        "decided",
        "2026-01-01T00:00:09Z",
        order=0,
        resume={"action": "continue"},
    )
    tick(fake)
    # The top item wins despite the later enqueued_at...
    assert started_ids(fake) == ["decided"]
    # ...and the older FIFO item waits for the freed-then-refilled slot.
    assert fake.queue_keys() == ["old"]


def test_decision_item_kind_mismatch_is_pruned(caplog):
    """THE race the kind guard exists for: a gate decision (approve) sits
    queued while the agent-error pass escalates the thread — the pending
    interrupt swaps from the gate to the escalation. Replaying
    {action: approve} onto the ESCALATION interrupt raises inside the node
    (the resume CONSUMES the interrupt, the run errors, no decision card
    remains — the thread bricks and BOTH decisions are lost). The mismatch
    prunes with a loud log instead; the thread page re-renders the CURRENT
    card and the user decides fresh."""
    fake = FakeAegra()
    fake.add_thread(
        "swapped",
        thread_status="interrupted",
        pipeline_status="escalated",  # the pass moved it gate -> escalation
        interrupts=[{"id": "int-2", "value": {"kind": "escalation"}}],
    )
    fake.enqueue(
        "swapped",
        "2026-01-01T00:00:01Z",
        order=0,
        resume={"action": "approve", "note": None},  # decided at the GATE
    )
    with caplog.at_level(logging.ERROR, logger="plan_approve_build.queue_worker"):
        tick(fake)
    assert fake.runs == []  # never replayed onto the wrong interrupt
    assert fake.queue_keys() == []
    assert any("does not fit" in r.getMessage() for r in caplog.records)


def test_escalation_decision_on_a_swapped_gate_interrupt_is_pruned(caplog):
    """The reverse swap: an escalation retry (continue) was queued while
    the thread sat escalated, but a manual resume from another tab moved
    it ON to a gate (retry -> the pipeline re-runs -> pauses at a gate).
    {action: continue} does not fit a gate interrupt — prune, don't brick."""
    fake = FakeAegra()
    fake.add_thread(
        "moved-on",
        thread_status="interrupted",
        pipeline_status="awaiting_gate",
        interrupts=[{"id": "int-3", "value": {"kind": "gate1"}}],
    )
    fake.enqueue(
        "moved-on",
        "2026-01-01T00:00:01Z",
        order=0,
        resume={"action": "continue"},
    )
    with caplog.at_level(logging.ERROR, logger="plan_approve_build.queue_worker"):
        tick(fake)
    assert fake.runs == []
    assert fake.queue_keys() == []


def test_queued_terminal_escalation_action_is_pruned(caplog):
    """cancel/done are the escalation node's TERMINAL actions — the thread
    page never queues them (terminal decisions stay immediate). A queued
    one is malformed: pruned loudly, never executed through the queue."""
    for action in ("cancel", "done"):
        fake = FakeAegra()
        fake.add_thread(
            "t",
            thread_status="interrupted",
            pipeline_status="escalated",
            interrupts=[{"id": "i", "value": {"kind": "escalation"}}],
        )
        fake.enqueue(
            "t", "2026-01-01T00:00:01Z", order=0, resume={"action": action}
        )
        with caplog.at_level(logging.ERROR, logger="plan_approve_build.queue_worker"):
            tick(fake)
        assert fake.runs == [], action
        assert fake.queue_keys() == [], action


def test_decision_item_malformed_payload_is_pruned(caplog):
    """A corrupt item (no action / a non-string action / a non-dict
    resume) fits NOTHING — pruned loudly instead of POSTed to the graph
    (the node would raise on it and brick the thread)."""
    for resume in ({}, {"note": "n"}, {"action": ["approve"]}, "approve"):
        fake = FakeAegra()
        fake.add_thread(
            "bad",
            thread_status="interrupted",
            pipeline_status="awaiting_gate",
            interrupts=[{"id": "i", "value": {"kind": "gate1"}}],
        )
        fake.enqueue("bad", "2026-01-01T00:00:01Z", order=0, resume=resume)
        with caplog.at_level(logging.ERROR, logger="plan_approve_build.queue_worker"):
            tick(fake)
        assert fake.runs == [], resume
        assert fake.queue_keys() == [], resume


def test_decision_item_matching_interrupt_kinds_dispatch():
    """The guard passes what it should: a gate decision on a gate interrupt
    and a retry decision on an escalation interrupt both dispatch — and so
    do the gate's skip + legacy merge alias (the node's own action sets)."""
    for tid, kind, pipeline_status, action in (
        ("gate", "gate1", "awaiting_gate", "approve"),
        ("gate-skip", "gate1", "awaiting_gate", "skip"),
        ("gate-legacy", "gate1", "awaiting_gate", "merge"),
        ("gate-escalate", "gate1", "awaiting_gate", "escalate"),
        ("esc", "escalation", "escalated", "continue"),
        ("esc-restart", "escalation", "escalated", "restart"),
    ):
        fake = FakeAegra()
        fake.add_thread(
            tid,
            thread_status="interrupted",
            pipeline_status=pipeline_status,
            interrupts=[{"id": f"i-{tid}", "value": {"kind": kind}}],
        )
        fake.enqueue(tid, "2026-01-01T00:00:01Z", order=0, resume={"action": action})
        tick(fake)
        assert started_ids(fake) == [tid], action
        assert fake.queue_keys() == [], action
