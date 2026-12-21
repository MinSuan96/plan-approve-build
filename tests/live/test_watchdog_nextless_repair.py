"""LIVE integration test — the next-less lost-resume zombie repair (issue 36).

What only a RUNNING system proves: the incident's exact zombie shape — a
resume crashed around the decision, CONSUMING the escalation interrupt
WITHOUT applying its writes (thread row ``error``, state ``running``,
``next`` empty, no interrupt, nothing can decide it) — is faithfully
seedable through the stack's OWN public API, and the REAL
``QueueWorker.tick()`` repairs it end-to-end:

* the repair state write through the lost node's router (``as_node``)
  recomputes ``next`` on the REAL graph (the work router checks
  ``stage_error`` first -> ``escalated``);
* the CHECKPOINT-ONLY resume run — the only form that can drive a
  ``next``-less thread (a command-form ``goto`` re-executes a PENDING
  task; there is none) — lands on the decision node's REAL interrupt,
  so the existing card renders with no dashboard change;
* the escalation context is PRESERVED exactly like the operator's manual
  surgery (the incident report's "Repair applied"): the card keeps the
  ORIGINAL error, and NO ``platform_kill`` marker is written (continue
  must re-run the named node for real);
* a second tick leaves the repaired thread alone (idempotent by the
  status flip);
* the repaired thread is DECIDABLE — the incident's core complaint
  ("can never be decided") is over: a cancel decision through the
  repaired interrupt finalizes the thread (and doubles as the test's
  cleanup).

Seeding — the incident's failure sequence, reproduced deterministically
through public API calls (the operator did the FORWARD surgery by hand in
the incident; this test reverses it to CREATE the shape):

1. a genuine agent failure escalates the thread to the decision point
   (``mock_fail`` -> the plan stage's prompt dies -> ``stage_error`` ->
   the escalated node's interrupt — the escalation context on record);
2. an INVALID decision resume makes the escalated node raise -> the run
   finalizes ``error`` + the thread row ``error`` (the run executor's
   exception path) — the interrupted task survives;
3. a state write through the TERMINAL node (``as_node="done"`` -> END)
   with ``status: running`` clears the pending task AND the interrupt —
   the incident's exact shape: row ``error`` + ``running`` + ``next: []``
   + no interrupt + latest run ``error``.

The unit suite (``tests/test_queue.py`` section 13b) pins the same shapes
over ``FakeAegra``; this module proves them against real Aegra, real
Postgres checkpoints, and the real graph.
"""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from plan_approve_build.queue_worker import QueueWorker
from tests.live.conftest import Stack

PLAN_STAGE = {"id": "plan", "kind": "plan"}
GATE1 = {"id": "gate1", "kind": "gate"}
CONFIG = "it-nextless-repair"


def _new_issue(s: Stack) -> str:
    """A fresh pinned thread (the start() shape)."""
    tid = s.create_thread()
    s.put_config(CONFIG, [PLAN_STAGE, GATE1])
    s.store_put(["pipeline", "pins"], tid, {"name": CONFIG})
    return tid


def _post_run(s: Stack, tid: str, payload: dict) -> None:
    r = s.client.post(f"{s.stack_url}/threads/{tid}/runs", json=payload)
    assert r.status_code < 300, f"run creation failed: {r.status_code} {r.text[:300]}"


def _runs(s: Stack, tid: str) -> list[dict]:
    r = s.client.get(f"{s.stack_url}/threads/{tid}/runs")
    assert r.status_code < 300, r.text
    return r.json() or []


def _thread_status(s: Stack, tid: str) -> str:
    r = s.client.get(f"{s.stack_url}/threads/{tid}")
    assert r.status_code < 300, r.text
    return r.json().get("status") or ""


def _wait_for_row(s: Stack, tid: str, statuses: set[str], timeout: float, what: str) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = _thread_status(s, tid)
        if st in statuses:
            return st
        time.sleep(1)
    pytest.fail(f"thread {tid} never reached {sorted(statuses)} ({what}); last: {_thread_status(s, tid)}")


def _interrupt_payload(s: Stack, tid: str) -> dict:
    interrupts = s.state(tid).get("interrupts") or []
    assert interrupts, f"no interrupt on {tid}"
    return interrupts[0].get("value") or {}


def _tick(s: Stack) -> None:
    """One pass of the REAL queue worker against the stack (the worker's
    production behavior, over real HTTP — the kill test's pattern)."""

    async def _run() -> None:
        async with httpx.AsyncClient(base_url=s.stack_url, timeout=60) as client:
            await QueueWorker(client, "anonymous").tick()

    asyncio.run(_run())


def test_nextless_zombie_repair_full_loop(stack: Stack):
    s = stack
    issue = f"Nextless repair test {time.time_ns()}"

    # -- 1. the genuine escalation: a failed agent prompt reaches the
    #       decision point with the escalation context on record -----------
    tid = _new_issue(s)
    s.mock_fail(prompts=1)
    s.start(tid, issue)  # runs/wait: back at the escalated interrupt
    assert s.interrupt_kind(tid) == "escalation"
    original_error = (s.values(tid).get("escalation") or {}).get("error") or ""
    assert "agent exploded" in original_error, original_error
    assert _thread_status(s, tid) == "interrupted"

    # -- 2. the crashed resume's stand-in: an INVALID decision makes the
    #       escalated node raise -> run error + thread row error ----------
    _post_run(
        s, tid, {"assistant_id": "pipeline", "command": {"resume": {"action": "bogus-action"}}}
    )
    _wait_for_row(s, tid, {"error"}, 90, "the failed resume's terminal error")
    latest = _runs(s, tid)[0]
    assert latest.get("status") == "error"
    assert "Invalid escalation action" in (latest.get("error_message") or "")

    # -- 3. the surgery that CREATES the incident shape: a state write
    #       through the TERMINAL node (done -> END) clears the pending task
    #       and the interrupt, freezing the status mid-run ---------------
    r = s.client.post(
        f"{s.stack_url}/threads/{tid}/state",
        json={"values": {"status": "running"}, "as_node": "done"},
    )
    assert r.status_code < 300, f"seeding surgery failed: {r.status_code} {r.text[:300]}"
    st = s.state(tid)
    # The incident's exact shape — the state NO other path could see:
    assert st["values"].get("status") == "running"
    assert st.get("next") == [], st.get("next")
    assert not st.get("interrupts"), st.get("interrupts")
    assert _thread_status(s, tid) == "error"
    # The escalation context SURVIVED the crash (the resume's writes were
    # rejected) — the repair must PRESERVE it.
    assert (st["values"].get("escalation") or {}).get("node") == "plan"

    # -- 4. the REAL watchdog repairs it: one tick, no user action --------
    _tick(s)
    values = s.values(tid)
    # The repair write landed: the status flipped back to the decision ...
    assert values.get("status") == "escalated"
    # ... the ORIGINAL context preserved (the card keeps the original
    # error — no fresh stage_error/escalation, no kill marker: continue
    # must re-run the plan node FOR REAL).
    esc = values.get("escalation") or {}
    assert esc.get("node") == "plan"
    assert esc.get("error") == original_error
    assert "platform_kill" not in values
    # The checkpoint-only recovery run reached the decision node's REAL
    # interrupt — the card's payload, all of it (the dashboard needs no
    # changes: this is the interrupt-driven card).
    _wait_for_row(s, tid, {"interrupted"}, 90, "the re-escalation's decision interrupt")
    intr = _interrupt_payload(s, tid)
    assert intr.get("kind") == "escalation"
    assert intr.get("node") == "plan"
    assert intr.get("reason") == "stage_error"
    assert intr.get("error") == original_error
    # The recovery run is the thread's newest run, finalized interrupted.
    newest = _runs(s, tid)[0]
    assert newest.get("status") == "interrupted"
    assert newest.get("run_id") != latest.get("run_id")

    # -- 5. idempotent: the second tick leaves the repaired thread alone --
    runs_before = len(_runs(s, tid))
    _tick(s)
    assert len(_runs(s, tid)) == runs_before
    assert s.values(tid).get("status") == "escalated"
    assert _interrupt_payload(s, tid).get("kind") == "escalation"

    # -- 6. DECIDABLE: the incident's "can never be decided" is over — a
    #       decision through the REPAIRED interrupt finalizes the thread
    #       (cancel: terminal + best-effort cleanup; also this test's
    #       cleanup — the thread leaves every candidate set for good).
    _post_run(s, tid, {"assistant_id": "pipeline", "command": {"resume": {"action": "cancel"}}})
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if s.values(tid).get("status") == "cancelled":
            break
        time.sleep(1)
    else:
        pytest.fail(f"cancel never finalized: {s.values(tid).get('status')!r}")
    newest = _runs(s, tid)[0]
    assert newest.get("status") != "error", newest
    _tick(s)  # the watchdog leaves the cancelled thread alone
    assert s.values(tid).get("status") == "cancelled"
