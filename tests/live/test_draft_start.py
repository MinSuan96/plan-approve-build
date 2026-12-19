"""LIVE integration tests — issue: "draft issues + manual Start button".

The unit suite (``tests/test_graph.py::test_draft_thread_runs_nothing_until_started``)
proves the start contract in-process over a MemorySaver. These tests prove
the SAME contract through the real stack with the call shapes the dashboard
makes:

- the new-issue flow's DRAFT write: ``POST /threads/{id}/state`` with
  ``status: "draft"`` and NO run — nothing executes, no branch/worktree is
  cut (``ensure_worktree`` only fires inside work nodes);
- the thread page's START button: ``POST /threads/{id}/runs`` with plain
  ``input: {status: "planning"}`` (async, not ``runs/wait``) — the pipeline
  restarts from the first stage, cuts the branch/worktree, pauses at the
  first gate, and appends the timeline events the thread page's
  "node finished" toasts consume.

The mock OpenCode server is the only fake (same pattern as the rest of
``tests/live``).

NOTE — ``test_new_issue_submit_sequence_drafts_the_thread`` replays the
new-issue page's call sequence verbatim. It originally FAILED against a
real Aegra server: a thread is only associated with a graph once a RUN has
been created (Aegra writes ``graph_id`` into the thread metadata in run
preparation), so a state write on a never-run thread was a 400 "has no
associated graph". The draft flow now creates the thread with an explicit
NUMERIC ``threadId`` (allocated from the persisted ``pipeline/meta``
counter, skipping existing numbers) AND ``graph_id`` in its metadata, and
the anchor replays the FIXED sequence — it stays the regression anchor:
drop ``graph_id`` from the creation metadata and it turns red again.
"""

from __future__ import annotations

import time

from plan_approve_build.nodes.agents import issue_branch_name
from tests.live.conftest import STACK_URL as STACK

META_NS = ["pipeline", "meta"]
SEQ_KEY = "thread_seq"

ISSUE = "Add draft-then-start to the dashboard"

PLAN_STAGE = {"id": "plan", "kind": "plan"}
GATE1 = {"id": "gate1", "kind": "gate"}

CONFIG_NAME = "it-draft-start"


def _minimal(name: str) -> list[dict]:
    return [PLAN_STAGE, GATE1]


def _draft_values() -> dict:
    """The exact values shape ``dashboard/app/issues/new/page.tsx`` writes
    on submit (title/issue/repo + the reset fields + status "draft").
    Title == ISSUE so the branch slug the work nodes cut is predictable."""
    return {
        "title": ISSUE,
        "issue": ISSUE,
        "repo": "demo",
        "plan": "",
        "gate": None,
        "feedback": None,
        "round": 0,
        "status": "draft",
    }


def _allocate_number(stack) -> str:
    """What the dashboard's ``/api/thread-id`` route does server-side: the
    persisted counter's (``pipeline/meta`` -> ``thread_seq``) next number,
    incremented past any number whose thread already exists — then the new
    value is persisted (at allocation time). Returns the id as a string."""
    items = stack.store_search(META_NS)
    seq = next((i for i in items if i["key"] == SEQ_KEY), None)
    value = (seq or {}).get("value")
    n = value.get("next") if isinstance(value, dict) else None
    n = n if isinstance(n, int) and n >= 1 else 1
    while stack.client.get(f"{STACK}/threads/{n}").status_code == 200:
        n += 1
    stack.store_put(META_NS, SEQ_KEY, {"next": n + 1})
    return str(n)


def _create_thread(stack, *, with_graph_id: bool) -> str:
    """Create a pipeline thread. ``with_graph_id`` adds the ``graph_id``
    metadata key Aegra needs to resolve the graph for a direct state write
    BEFORE any run exists (run preparation sets it otherwise)."""
    metadata: dict = {"graph": "pipeline"}
    if with_graph_id:
        metadata["graph_id"] = "pipeline"
    r = stack.client.post(f"{STACK}/threads", json={"metadata": metadata})
    assert r.status_code < 300, f"thread create failed: {r.status_code} {r.text}"
    return r.json()["thread_id"]


def _seed_draft(stack, name: str = CONFIG_NAME, *, with_graph_id: bool = True) -> str:
    """Create a thread and write the draft state exactly like the
    new-issue flow (pin the config first — a name+snapshot pin, the shape
    ``pinIssueConfig`` writes WITH a model override; with NO model override
    the dashboard writes a NAME-only pin, which
    ``tests/live/test_draft_queued_pipeline_display.py`` covers). Returns
    the thread id."""
    config = stack.put_config(name, _minimal(name))
    tid = _create_thread(stack, with_graph_id=with_graph_id)
    stack.store_put(["pipeline", "pins"], tid, {"name": name, "config": config})
    r = stack.client.post(f"{STACK}/threads/{tid}/state", json={"values": _draft_values()})
    assert r.status_code < 300, f"draft state write failed: {r.status_code} {r.text}"
    return tid


def _wait_paused(stack, tid: str, timeout: float = 90.0) -> dict:
    """Poll the thread state like the dashboard's 2 s poller until the run
    pauses (bounded — a dead run fails the test instead of hanging it).

    The status can flip to ``awaiting_gate``/``escalated`` one poll BEFORE
    the interrupt entry lands in the state read (observed flake under
    full-suite load) — when the status says paused but the list is still
    empty, keep re-reading for a few seconds instead of returning the
    half-landed state. ``done`` is terminal and exits as before."""
    deadline = time.time() + timeout
    state = stack.state(tid)
    while time.time() < deadline:
        status = (state.get("values") or {}).get("status")
        if state.get("interrupts"):
            return state
        if status == "done":
            return state
        if status in ("awaiting_gate", "escalated"):
            for _ in range(5):
                time.sleep(1)
                state = stack.state(tid)
                if state.get("interrupts"):
                    return state
            # Still empty after the grace: hand the state to the caller —
            # its own assertion decides (a run that never interrupts fails).
            return state
        time.sleep(1)
        state = stack.state(tid)
    raise AssertionError(f"run never paused: last state {state}")


def test_new_issue_submit_sequence_drafts_the_thread(stack):
    """REGRESSION ANCHOR for the new-issue flow: the page's EXACT call
    sequence — allocate a numeric id from the persisted counter, create the
    thread WITH that explicit ``threadId`` AND the graph association
    (``graph`` + ``graph_id`` metadata), then write the draft state with NO
    run in between — must produce a draft thread.

    The ``graph_id`` key is load-bearing: Aegra only writes it into the
    thread metadata when a run is created, and a state write on a
    never-run thread without it is a 400 "Thread ... has no associated
    graph" — the original bug this anchor caught. Dropping it from the
    creation metadata turns this test red again."""
    config = stack.put_config("it-draft-submit", _minimal("it-draft-submit"))
    # EXACTLY the dashboard's sequence (new/page.tsx submit() +
    # lib/thread-id.ts createThreadWithNumericId):
    tid = _allocate_number(stack)
    t = stack.client.post(
        f"{STACK}/threads",
        json={
            "threadId": tid,
            "metadata": {"graph": "pipeline", "graph_id": "pipeline"},
            "ifExists": "raise",
        },
    )
    assert t.status_code < 300, t.text
    assert t.json()["thread_id"] == tid
    stack.store_put(["pipeline", "pins"], tid, {"name": "it-draft-submit", "config": config})
    s = stack.client.post(f"{STACK}/threads/{tid}/state", json={"values": _draft_values()})
    assert s.status_code < 300, (
        f"new-issue draft write failed: {s.status_code} {s.text[:300]} — "
        "a never-run thread has no associated graph; the new-issue flow "
        "must set graph_id metadata at thread creation"
    )
    assert stack.values(tid)["status"] == "draft"


def test_draft_write_creates_no_run_and_no_side_effects(stack):
    """Submitting an issue drafts it: the state write lands, NO run exists,
    and the mock server saw NOTHING — no agent session, no branch, no
    worktree. (The branch/worktree are cut only inside work nodes; with no
    run there is no work node.)"""
    tid = _seed_draft(stack)
    branch = issue_branch_name(ISSUE, ISSUE, tid)

    # The draft values landed verbatim.
    values = stack.values(tid)
    assert values["status"] == "draft"
    assert values["issue"] == ISSUE
    assert values["title"] == ISSUE
    assert values["round"] == 0

    # NO run exists on the thread — the whole point of the draft flow.
    r = stack.client.get(f"{STACK}/threads/{tid}/runs")
    assert r.status_code < 300, r.text
    assert r.json() == [], f"draft thread must have no runs, got: {r.text}"

    # The mock OpenCode server recorded nothing at all.
    mock = stack.mock_state()
    assert mock["sessions"] == {}, f"draft ran an agent session: {mock['sessions']}"
    assert mock["worktrees"] == []
    assert branch not in mock["branches"]
    assert branch not in mock["remote_branches"]

    # A draft is NOT a needs-attention item: no interrupt holds it (the
    # dashboard's attention list keys on interrupts / gate+escalation
    # statuses).
    state = stack.state(tid)
    assert state["interrupts"] == []


def test_start_button_run_executes_pipeline_and_cuts_branch(stack):
    """The Start button's exact call — ``POST /threads/{id}/runs`` with
    plain ``input: {status: "planning"}`` (async run, then polling) — starts
    the pipeline from the first stage: the plan node runs, the
    branch/worktree are cut (they did NOT exist on the draft), the run
    pauses at the first gate, and the timeline carries the node-finished
    events the thread page toasts on."""
    tid = _seed_draft(stack)
    branch = issue_branch_name(ISSUE, ISSUE, tid)

    # Pre-condition: still nothing on the mock after the draft write.
    assert stack.mock_state()["sessions"] == {}
    assert branch not in stack.mock_state()["branches"]

    # EXACTLY what startThread() posts (dashboard/app/issues/[id]/page.tsx).
    r = stack.client.post(
        f"{STACK}/threads/{tid}/runs",
        json={"assistant_id": "pipeline", "input": {"status": "planning"}},
        timeout=120,
    )
    assert r.status_code < 300, f"start failed: {r.status_code} {r.text}"

    state = _wait_paused(stack, tid)
    values = state["values"]
    # The pipeline ran from the FIRST stage and paused at gate 1.
    assert values["status"] == "awaiting_gate", values["status"]
    assert stack.interrupt_kind(tid) == "gate1"
    assert values["sessions"].get("plan"), "the plan stage never ran"

    # ...and only NOW do the branch/worktree exist (ensure_worktree runs
    # inside the work nodes — the draft never reached them).
    mock = stack.mock_state()
    assert branch in mock["branches"]
    assert branch in mock["remote_branches"]
    assert mock["worktrees"], "no worktree was cut on start"

    # The thread page's "node finished" toasts fire on NEW timeline events:
    # the started run must have appended at least the plan's event.
    timeline = values.get("timeline") or []
    nodes = [e.get("node") for e in timeline]
    assert "plan" in nodes, f"no plan timeline event to toast on: {nodes}"


def test_started_draft_does_not_stay_a_draft(stack):
    """Regression anchor for the Start button's idempotency assumption:
    the thread page only offers Start while ``status === "draft"``, and
    its draft-exclusions (poller / runningId / runActive) freeze the page
    while the status says "draft". Once a start run has begun, the status
    MUST flip off "draft" — otherwise the page would never poll and the
    run would look frozen."""
    tid = _seed_draft(stack, "it-draft-start-2")
    r = stack.client.post(
        f"{STACK}/threads/{tid}/runs",
        json={"assistant_id": "pipeline", "input": {"status": "planning"}},
        timeout=120,
    )
    assert r.status_code < 300, r.text

    deadline = time.time() + 90
    status = None
    while time.time() < deadline:
        status = (stack.values(tid) or {}).get("status")
        if status not in (None, "draft"):
            break
        time.sleep(1)
    assert status != "draft", (
        "status stuck on 'draft' after a start — the thread page's "
        "draft-exclusions (poller/runningId/runActive) would freeze the page"
    )
