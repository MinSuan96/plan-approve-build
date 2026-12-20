"""Integration tests against a running Aegra server (real PostgreSQL
checkpointer) over the Agent Protocol REST API — the same surface the
dashboard will use.

Port map: :2026 is the Aegra server (HTTP API, run natively by `aegra dev`);
:5432 (Docker) is the PostgreSQL the server checkpoints into — tests only
touch the server API, never the database directly.

Skipped automatically when no server is reachable at LANGGRAPH_URL
(default http://localhost:2026). Start the stack with:

    uv run aegra dev

The full pipeline needs an OpenCode server configured in the store
(``pipeline/servers``); pipeline-dependent tests additionally require
PAB_OPENCODE_URL to be set (the store entry must point at it).
"""

from __future__ import annotations

import asyncio
import os

import httpx
import pytest

URL = os.environ.get("LANGGRAPH_URL", "http://localhost:2026")
ASSISTANT = "pipeline"
ISSUE = "Add rate limiting to /api/build"
OPENCODE_URL = os.environ.get("PAB_OPENCODE_URL", "")


def _server_up() -> bool:
    try:
        return httpx.get(f"{URL}/health", timeout=2).status_code == 200
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not _server_up(), reason=f"Aegra server not running at {URL}"
)
requires_opencode = pytest.mark.skipif(
    not OPENCODE_URL, reason="PAB_OPENCODE_URL not set (store needs pipeline/servers)"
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
            "repo": os.environ.get("PAB_REPO", "repo/plan-approve-build-demo"),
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


@requires_opencode
def test_start_pauses_at_gate():
    async def run():
        client = _client()
        thread_id = await _start_thread(client)

        state = await client.threads.get_state(thread_id)
        assert state["values"]["status"] == "awaiting_gate"
        assert state["interrupts"], "run must be paused at GATE 1"
        assert state["interrupts"][0]["value"]["kind"] == "gate1"
        # The plan came from the agent (not a stub).
        assert state["values"]["plan"]

    asyncio.run(run())


@requires_opencode
def test_reject_cycle_persists_across_runs():
    async def run():
        client = _client()
        thread_id = await _start_thread(client)

        await client.runs.wait(
            thread_id,
            ASSISTANT,
            command={
                "resume": {
                    "action": "reject",
                    "note": "misses the retry path",
                    "reject_target": "plan",
                }
            },
        )

        state = await client.threads.get_state(thread_id)
        assert state["values"]["status"] == "awaiting_gate"
        assert state["values"]["round"] == 2
        assert state["interrupts"], "must be paused at the gate again"

    asyncio.run(run())


@requires_opencode
def test_threads_are_listed():
    async def run():
        client = _client()
        thread_id = await _start_thread(client)
        found = await client.threads.search(metadata={"graph": ASSISTANT}, limit=50)
        assert any(t["thread_id"] == thread_id for t in found)

    asyncio.run(run())