"""Integration tests against a running Aegra server (real PostgreSQL
checkpointer) over the Agent Protocol REST API — the same surface the
dashboard will use.

Port map: :2026 is the Aegra server (HTTP API, run natively by `aegra dev`);
:5432 (Docker) is the PostgreSQL the server checkpoints into — tests only
touch the server API, never the database directly.

Skipped automatically when no server is reachable at LANGGRAPH_URL
(default http://localhost:2026). Start the stack with:

    uv run aegra dev
"""

from __future__ import annotations

import asyncio
import os

import httpx
import pytest

URL = os.environ.get("LANGGRAPH_URL", "http://localhost:2026")
ASSISTANT = "pipeline"
ISSUE = "Add rate limiting to /api/build"


def _server_up() -> bool:
    try:
        return httpx.get(f"{URL}/health", timeout=2).status_code == 200
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not _server_up(), reason=f"Aegra server not running at {URL}"
)


def _client():
    from langgraph_sdk import get_client

    return get_client(url=URL)


async def _start_thread(client) -> str:
    thread = await client.threads.create(metadata={"graph": ASSISTANT})
    thread_id = thread["thread_id"]
    # wait: returns once the run pauses at GATE 1 (no longer running).
    await client.runs.wait(
        thread_id,
        ASSISTANT,
        input={
            "issue": ISSUE,
            "plan": "",
            "gate": None,
            "feedback": None,
            "round": 0,
            "status": "planning",
        },
    )
    return thread_id


def test_health():
    assert httpx.get(f"{URL}/health", timeout=5).status_code == 200


def test_start_pauses_at_gate_then_approve_completes():
    async def run():
        client = _client()
        thread_id = await _start_thread(client)

        state = await client.threads.get_state(thread_id)
        assert state["values"]["status"] == "awaiting_gate"
        assert state["interrupts"], "run must be paused at GATE 1"
        assert state["interrupts"][0]["value"]["kind"] == "gate1"

        await client.runs.wait(
            thread_id,
            ASSISTANT,
            command={"resume": {"action": "approve", "note": None}},
        )

        state = await client.threads.get_state(thread_id)
        assert state["values"]["status"] == "done"

    asyncio.run(run())


def test_reject_cycle_persists_across_runs():
    async def run():
        client = _client()
        thread_id = await _start_thread(client)

        await client.runs.wait(
            thread_id,
            ASSISTANT,
            command={"resume": {"action": "reject", "note": "misses the retry path"}},
        )

        state = await client.threads.get_state(thread_id)
        assert state["values"]["status"] == "awaiting_gate"
        assert state["values"]["round"] == 2
        assert "misses the retry path" in state["values"]["plan"]
        assert state["interrupts"], "must be paused at the gate again"

    asyncio.run(run())


def test_threads_are_listed():
    async def run():
        client = _client()
        thread_id = await _start_thread(client)
        found = await client.threads.search(metadata={"graph": ASSISTANT}, limit=50)
        assert any(t["thread_id"] == thread_id for t in found)

    asyncio.run(run())