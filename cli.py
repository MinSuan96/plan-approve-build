#!/usr/bin/env python
"""Small CLI for the plan-approve-build pipeline server (Aegra).

Talks to the Agent Protocol REST API (via langgraph-sdk) — exactly the
surface the future dashboard will use. No direct graph imports.

Examples:
    uv run cli.py start --issue "Add rate limiting to /api/build"
    uv run cli.py status <thread_id>
    uv run cli.py approve <thread_id>
    uv run cli.py reject <thread_id> --note "plan misses the retry path" --target plan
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
from langgraph_sdk.errors import ConflictError, NotFoundError
from langgraph_sdk.schema import Command

ASSISTANT = "pipeline"
DEFAULT_URL = os.environ.get("LANGGRAPH_URL", "http://localhost:2026")

# Numeric thread ids: the "next number" counter lives in the store
# (pipeline/meta -> thread_seq -> {"next": <int>}), so numbering survives
# restarts/redeployments. Old threads keep their UUIDs — numbering starts
# at 1, no migration. Safety valves on the allocator's skip loop and its
# 409-retry budget.
META_NS = ("pipeline", "meta")
SEQ_KEY = "thread_seq"
MAX_ID_SKIP = 10_000
MAX_ID_ATTEMPTS = 5


def _client(url: str):
    return get_client(url=url)


async def _thread_exists(client, thread_id: str) -> bool:
    """The allocator's existence check: GET the thread — 200 means the id is
    taken, 404 means the number is free. Anything else propagates (the
    allocator never guesses whether a number is free)."""
    try:
        await client.threads.get(thread_id)
        return True
    except NotFoundError:
        return False


async def _next_thread_number(client) -> int:
    """The persisted counter's next value, incremented past any number whose
    thread already exists (bounded — a safety valve). Missing/malformed
    counter -> 1: numbering starts at 1 after this change."""
    n = 1
    try:
        item = await client.store.get_item(META_NS, SEQ_KEY)
        n = int((item or {}).get("value", {}).get("next", 1))
    except NotFoundError:
        pass
    except Exception:  # noqa: BLE001 - malformed counter -> start from 1
        n = 1
    if n < 1:
        n = 1
    for _ in range(MAX_ID_SKIP):
        if not await _thread_exists(client, str(n)):
            return n
        n += 1
    raise RuntimeError(f"no free thread id within {MAX_ID_SKIP} numbers")


async def _create_thread(client) -> str:
    """Create a pipeline thread with the next numeric id ("1", "2", ...).
    On 409 — a concurrent creator took the id first — re-allocate and retry.
    The counter is written back after success (best effort: a stale counter
    is self-healing, the skip loop moves past occupied numbers)."""
    for _ in range(MAX_ID_ATTEMPTS):
        n = await _next_thread_number(client)
        try:
            await client.threads.create(
                thread_id=str(n),
                metadata={"graph": ASSISTANT},
                if_exists="raise",
            )
        except ConflictError:
            continue
        try:
            await client.store.put_item(META_NS, SEQ_KEY, {"next": n + 1})
        except Exception:  # noqa: BLE001 - best effort
            pass
        return str(n)
    raise RuntimeError("could not allocate a free thread id")


async def cmd_start(args) -> int:
    client = _client(args.url)
    # The thread gets a NUMERIC id (1, 2, 3, ...) from the persisted counter.
    thread_id = await _create_thread(client)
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
    # The destination is MANDATORY (the human's choice — the gate node
    # validates it against the gate's preceding stages): check it against the
    # pending interrupt's candidate list locally, so a wrong --target is a
    # friendly error here instead of a server ValueError mid-resume. (A
    # thread paused before the candidate list existed carries none — the
    # server validates then.)
    client = _client(args.url)
    value = _pending_interrupt_value(await client.threads.get_state(args.thread_id))
    targets = (value or {}).get("reject_targets") or []
    if targets and args.target not in targets:
        print(
            "error: --target must be one of the gate's preceding stages: "
            + ", ".join(targets),
            file=sys.stderr,
        )
        return 2
    return await _resume(
        args, {"action": "reject", "note": args.note, "reject_target": args.target}
    )


def _pending_interrupt_value(state) -> dict | None:
    """The first pending interrupt's payload (dict or SDK object — Aegra
    returns plain dicts; the SDK may wrap them)."""
    if isinstance(state, dict):
        interrupts = state.get("interrupts") or []
    else:
        interrupts = list(state.interrupts or [])
    for intr in interrupts:
        value = (
            intr.get("value") if isinstance(intr, dict) else getattr(intr, "value", None)
        )
        if isinstance(value, dict):
            return value
    return None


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

    p = sub.add_parser(
        "reject", help="reject the pending gate (note + destination required)"
    )
    p.add_argument("thread_id")
    p.add_argument("--note", required=True, help="what the resumed agent must address")
    p.add_argument(
        "--target",
        required=True,
        help="the node the rejection goes to (one of the gate's preceding stages)",
    )
    p.set_defaults(func=cmd_reject)

    p = sub.add_parser("list", help="list pipeline threads")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_list)

    args = parser.parse_args()
    return asyncio.run(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())