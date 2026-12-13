"""LIVE integration tests — numeric thread ids ("1", "2", "3, ...").

Thread ids are short numeric strings supplied by the client at creation
time. The "next number" counter is persisted in the store
(``pipeline/meta`` -> ``thread_seq``), so numbering survives restarts and
redeployments. These tests prove the contract on the real stack:

- explicit numeric ids are accepted and echoed back; a duplicate id is a
  409 — the server-side guarantee the allocator's retry rides on;
- the allocator's existence-check primitive (``GET /threads/<n>`` ->
  200/404) tells occupied numbers from free ones;
- the CLI's allocator (``cli.py`` — the same allocation the dashboard's
  ``/api/thread-id`` route performs) reads the counter, skips past occupied
  numbers, and persists the new value — including the stale-counter case
  (counter lost/reset while threads remain -> numbering jumps past the
  occupied numbers) and the malformed-counter case (-> 1);
- deleted numbers are never reused (the counter is monotonic).

The mock OpenCode server is the only fake (same pattern as the rest of
``tests/live``). Threads created here are deleted in teardown and every
test seeds the counter itself, so module ordering does not matter.
"""

from __future__ import annotations

import asyncio

from langgraph_sdk import get_client

from cli import _create_thread, _next_thread_number
from tests.live.conftest import STACK_URL as STACK

META_NS = ["pipeline", "meta"]
SEQ_KEY = "thread_seq"


def _drop(stack, tid: str) -> None:
    """Best-effort thread delete (pre-clean / teardown)."""
    try:
        stack.client.delete(f"{STACK}/threads/{tid}")
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


def _seed_seq(stack, n: int) -> None:
    stack.store_put(META_NS, SEQ_KEY, {"next": n})


def _read_seq(stack) -> object:
    items = stack.store_search(META_NS)
    item = next((i for i in items if i["key"] == SEQ_KEY), None)
    return (item or {}).get("value")


def _run(scenario) -> object:
    """Run one async scenario against the live stack with a real SDK client
    (the CLI's allocator helpers are async, exactly like the CLI itself)."""

    async def _go():
        client = get_client(url=STACK)
        try:
            return await scenario(client)
        finally:
            await client.aclose()

    return asyncio.run(_go())


def test_explicit_numeric_ids_are_accepted_and_duplicates_raise_409(stack):
    """The server-side contract: ``POST /threads`` with an explicit numeric
    id creates it (the response echoes it back), and a duplicate id is a
    409 — never a silent overwrite."""
    for tid in ("1", "2"):
        _drop(stack, tid)
    try:
        assert stack.create_thread("1") == "1"
        r = stack.client.post(
            f"{STACK}/threads",
            json={"thread_id": "1", "metadata": {"graph": "pipeline"}},
        )
        assert r.status_code == 409, f"duplicate id must 409, got {r.status_code}"
        assert stack.create_thread("2") == "2"
    finally:
        for tid in ("1", "2"):
            _drop(stack, tid)


def test_existence_check_primitive(stack):
    """The allocator's skip-loop primitive: ``GET /threads/<n>`` — 200 while
    the thread exists, 404 when the number is free (never used or deleted)."""
    tid = "7"
    _drop(stack, tid)
    try:
        assert stack.client.get(f"{STACK}/threads/{tid}").status_code == 404
        stack.create_thread(tid)
        assert stack.client.get(f"{STACK}/threads/{tid}").status_code == 200
        _drop(stack, tid)
        assert stack.client.get(f"{STACK}/threads/{tid}").status_code == 404
    finally:
        _drop(stack, tid)


def test_allocation_sequence_persists_the_counter(stack):
    """The CLI allocator end-to-end (the same allocation the dashboard's
    ``/api/thread-id`` route performs): from a counter of 1, two
    allocations-with-create return "1" then "2", the threads exist under
    those ids, and the persisted counter reads ``{"next": 3}`` afterwards —
    the persistency the issue demands for restarts/redeployments."""
    for tid in ("1", "2"):
        _drop(stack, tid)
    _seed_seq(stack, 1)
    try:

        async def scenario(client):
            first = await _create_thread(client)
            second = await _create_thread(client)
            return first, second

        first, second = _run(scenario)
        assert first == "1"
        assert second == "2"
        assert stack.client.get(f"{STACK}/threads/1").status_code == 200
        assert stack.client.get(f"{STACK}/threads/2").status_code == 200
        assert _read_seq(stack) == {"next": 3}
    finally:
        for tid in ("1", "2"):
            _drop(stack, tid)


def test_stale_counter_skips_existing_threads(stack):
    """The restart/redeploy safety net: the counter says 1 but threads "1"
    and "2" exist (the counter was lost/reset while threads remained) — the
    allocator increments past the occupied numbers and returns 3."""
    for tid in ("1", "2"):
        _drop(stack, tid)
    _seed_seq(stack, 1)
    try:
        stack.create_thread("1")
        stack.create_thread("2")

        async def scenario(client):
            return await _next_thread_number(client)

        assert _run(scenario) == 3
    finally:
        for tid in ("1", "2"):
            _drop(stack, tid)


def test_malformed_counter_starts_at_one(stack):
    """A malformed counter value (not an int >= 1) degrades to 1 — numbering
    starts fresh rather than wedging or crashing the allocator."""
    _drop(stack, "1")
    stack.store_put(META_NS, SEQ_KEY, {"next": "lots"})
    try:

        async def scenario(client):
            return await _next_thread_number(client)

        assert _run(scenario) == 1
    finally:
        _drop(stack, "1")


def test_deleted_numbers_are_not_reused(stack):
    """Numbering is monotonic: a thread deleted AFTER allocation does not
    free its number — the next allocation takes "2", never the deleted "1"
    (gaps are accepted; reuse is not)."""
    for tid in ("1", "2"):
        _drop(stack, tid)
    _seed_seq(stack, 1)
    try:

        async def scenario(client):
            first = await _create_thread(client)
            _drop(stack, first)
            second = await _create_thread(client)
            return first, second

        first, second = _run(scenario)
        assert first == "1"
        assert second == "2"
    finally:
        for tid in ("1", "2"):
            _drop(stack, tid)


def test_cli_start_allocates_numeric_id_and_pauses_at_a_decision_point(stack, capsys):
    """The CLI's REAL command path end-to-end: ``cli.py start`` (cmd_start —
    the full wiring, not just the allocator helpers) allocates the counter's
    next number from a fresh counter of 1, creates the thread under that
    explicit numeric id, runs the pipeline against the mock OpenCode server,
    and prints the numeric thread id — the issue's "start from 1" on the CLI
    surface. The counter is written back after the create (``{"next": 2}``).

    The run pauses at a decision point (an interrupt); WHICH one depends on
    the issue's repo — cmd_start's run input predates the repo picker and
    carries none, so the plan stage's worktree setup fails loudly and lands
    at the ESCALATION decision point (pre-existing CLI behavior, untouched
    by this change — the gate-pause path with a repo is proven by the queue
    and draft modules). The numeric-id contract is what this test pins."""
    _drop(stack, "1")
    _seed_seq(stack, 1)
    try:
        import argparse

        import cli

        args = argparse.Namespace(url=STACK, issue="Add a numeric-id smoke check")
        rc = asyncio.run(cli.cmd_start(args))
        assert rc == 0
        out = capsys.readouterr().out
        assert "thread_id: 1" in out, out
        assert stack.client.get(f"{STACK}/threads/1").status_code == 200
        st = stack.state("1")
        interrupts = st.get("interrupts") or []
        assert len(interrupts) == 1, f"run should pause at a decision point: {st}"
        # The allocator wrote the counter back after the successful create.
        assert _read_seq(stack) == {"next": 2}, _read_seq(stack)
    finally:
        _drop(stack, "1")
