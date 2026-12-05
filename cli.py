#!/usr/bin/env python
"""Small CLI for the plan-approve-build pipeline server (Aegra).

Talks to the Agent Protocol REST API (via langgraph-sdk) — exactly the
surface the future dashboard will use. No direct graph imports.

Examples:
    uv run cli.py start --issue "Add rate limiting to /api/build"
    uv run cli.py status <thread_id>
    uv run cli.py approve <thread_id>
    uv run cli.py reject <thread_id> --note "plan misses the retry path"
    uv run cli.py list

Set LANGGRAPH_URL to point at a non-default server (Aegra default is
http://localhost:2026).
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

from langgraph_sdk import get_client
from langgraph_sdk.schema import Command

ASSISTANT = "pipeline"
DEFAULT_URL = os.environ.get("LANGGRAPH_URL", "http://localhost:2026")


def _client(url: str):
    return get_client(url=url)


async def cmd_start(args) -> int:
    client = _client(args.url)
    thread = await client.threads.create(metadata={"graph": ASSISTANT})
    thread_id = thread["thread_id"]
    # wait: the run pauses at GATE 1; wait returns once it is no longer running.
    await client.runs.wait(
        thread_id,
        ASSISTANT,
        input={
            "issue": args.issue,
            "plan": "",
            "gate": None,
            "feedback": None,
            "round": 0,
            "status": "planning",
        },
    )
    print(f"thread_id: {thread_id}")
    state = await client.threads.get_state(thread_id)
    _print_state(state)
    return 0


async def cmd_status(args) -> int:
    client = _client(args.url)
    state = await client.threads.get_state(args.thread_id)
    _print_state(state)
    return 0


async def _resume(args, decision: dict) -> int:
    client = _client(args.url)
    await client.runs.wait(
        args.thread_id,
        ASSISTANT,
        command={"resume": decision},
    )
    state = await client.threads.get_state(args.thread_id)
    _print_state(state)
    return 0


async def cmd_approve(args) -> int:
    return await _resume(args, {"action": "approve", "note": None})


async def cmd_reject(args) -> int:
    if not args.note or not args.note.strip():
        print("error: a rejected gate requires a note (no 'no' without a note)", file=sys.stderr)
        return 2
    return await _resume(args, {"action": "reject", "note": args.note})


async def cmd_list(args) -> int:
    client = _client(args.url)
    threads = await client.threads.search(
        metadata={"graph": ASSISTANT}, limit=args.limit
    )
    if not threads:
        print("no threads")
        return 0
    for t in threads:
        print(f"{t['thread_id']}  created={t.get('created_at', '?')}")
    return 0


def _print_state(state) -> None:
    # Aegra returns a plain dict; the LangGraph SDK TypedDict uses attributes.
    if isinstance(state, dict):
        values = state.get("values") or {}
        next_nodes = state.get("next") or []
        interrupts = state.get("interrupts") or []
    else:
        values = state.values if isinstance(state.values, dict) else {}
        next_nodes = list(state.next or [])
        interrupts = list(state.interrupts or [])

    print(f"status:  {values.get('status', '?')}")
    print(f"round:   {values.get('round', '?')}")
    plan = values.get("plan")
    if plan:
        print("plan:")
        for line in str(plan).splitlines():
            print(f"  {line}")
    gate = values.get("gate")
    if gate:
        print(f"last gate decision: {gate}")
    if next_nodes:
        print(f"next: {list(next_nodes)}")
    for intr in interrupts:
        intr_id = intr.get("id") if isinstance(intr, dict) else getattr(intr, "id", "?")
        intr_val = intr.get("value") if isinstance(intr, dict) else getattr(intr, "value", None)
        print("PENDING GATE INTERRUPT:")
        print(f"  id:    {intr_id}")
        print(f"  value: {intr_val}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=DEFAULT_URL, help="Aegra server URL")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("start", help="create an issue thread and start the pipeline")
    p.add_argument("--issue", required=True, help="the issue text")
    p.set_defaults(func=cmd_start)

    p = sub.add_parser("status", help="show thread state + pending gate")
    p.add_argument("thread_id")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("approve", help="approve the pending gate")
    p.add_argument("thread_id")
    p.set_defaults(func=cmd_approve)

    p = sub.add_parser("reject", help="reject the pending gate (note required)")
    p.add_argument("thread_id")
    p.add_argument("--note", required=True, help="what the resumed agent must address")
    p.set_defaults(func=cmd_reject)

    p = sub.add_parser("list", help="list pipeline threads")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_list)

    args = parser.parse_args()
    return asyncio.run(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())