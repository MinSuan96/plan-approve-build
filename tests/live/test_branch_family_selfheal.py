"""LIVE integration tests — the branch-collision self-heal + restart family
sweep over the REAL stack.

The unit suite (``tests/test_graph.py``) proves the self-heal over a
MemorySaver with a hand-injected ``configurable.thread_id``. These tests
prove the same contracts through the REAL stack — a real Aegra server with a
real Postgres checkpointer, the real factory graph, the real OpenCode client
over HTTP (only the OpenCode server itself is faked, as in every live test) —
and they cover what ONLY the running system can prove here:

- **the real runtime injects the thread's id**: the new branch-family code
  derives the suffixed candidate from ``config["configurable"]["thread_id"]``
  (the escalation node reads it; the plan stage hands it to ``_issue_branch``).
  If the runtime handed the node anything else — a missing key, a run id —
  the leftover sweep would silently miss and the crash would survive the fix.
  The unit tests pass the id manually; these tests cannot.
- **the reported crash end to end**: a checkout holding BOTH candidates of
  the issue's title (``issue/<slug>`` AND ``issue/<slug>-<thread8>``) runs
  without the ``RuntimeError`` and converges to the SINGLE primary branch —
  the issue's expected outcome.
- **the restart/cancel family sweep end to end**: a suffixed leftover from
  earlier runs is deleted by the cleanup (never left to collide), and the
  timeline records the sweep.

The leftover state is staged through ``POST /_mock/seed`` (the mock server's
control endpoint) — the pre-fix world arose from a MISSED best-effort cleanup
(an unreachable GitHub), which no clean pipeline sequence can reproduce.
"""

from __future__ import annotations

import os

from plan_approve_build.nodes.agents import issue_branch_candidates

# Same gate defaults as tests/live/conftest.py (kept local so these tests
# carry no import of the conftest module itself).
MOCK_URL = os.environ.get("PAB_LIVE_MOCK_URL", "http://127.0.0.1:4100")

ISSUE = "Add rate limiting to /api/build"
BRANCH = "issue/add-rate-limiting-to-api-build"

PLAN_STAGE = {"id": "plan", "kind": "plan"}
GATE1 = {"id": "gate1", "kind": "gate"}


def _minimal(name: str) -> list[dict]:
    return [PLAN_STAGE, GATE1]


def _escalated_events(values: dict) -> list[dict]:
    return [
        e for e in (values.get("timeline") or []) if e.get("node") == "escalated"
    ]


def _seed(stack, *, branches=(), remote_branches=()) -> None:
    """Stage refs the pipeline did not cut (leftover branch families)."""
    r = stack.client.post(
        f"{MOCK_URL}/_mock/seed",
        json={"branches": list(branches), "remote_branches": list(remote_branches)},
    )
    assert r.status_code == 200, r.text


def test_self_heal_both_candidates_exist_converges_to_the_primary(stack):
    """THE reported crash, end to end: the checkout holds BOTH candidates of
    the title (``issue/<slug>`` + this thread's suffixed leftover) when the
    plan stage cuts the branch. Pre-fix: ``RuntimeError: branch candidates
    ... all exist``. Post-fix: the leftover is deleted, the primary is RESET
    to the base and re-pushed clean, and the run converges to the SINGLE
    primary branch — and the suffix hash proves the real Aegra runtime handed
    the plan stage THIS thread's id (a wrong id would pick a different
    candidate and fail the branch assertion)."""
    name = "it-selfheal-crash"
    config = stack.put_config(name, _minimal(name))
    tid = stack.create_thread()
    primary, leftover = issue_branch_candidates("", ISSUE, tid)
    assert primary == BRANCH
    # Stage the leftover world: both candidates exist locally (the primary
    # carries earlier runs' work — the reset must not carry it over).
    _seed(stack, branches=[primary, leftover])

    stack.start(tid, ISSUE, config_name=name, config=config)

    # No RuntimeError: the run paused at gate1 ON THE PRIMARY branch.
    assert stack.interrupt_kind(tid) == "gate1"
    after = stack.values(tid)
    assert after["branch"] == primary
    assert after["worktree"]
    ms = stack.mock_state()
    # The leftover went (local delete), the primary stands and was re-pushed
    # clean (origin converged), and the reset itself was issued.
    assert leftover in ms["removed_branches"]
    assert primary in ms["branches"]
    assert leftover not in ms["branches"]
    assert primary in ms["remote_branches"]
    assert any(
        sh["command"] == f"git branch -f {primary} main"
        for sh in ms["shells"].values()
    )


def test_restart_sweeps_the_leftover_branch_family(stack):
    """Restart with a leftover family: ``state.branch`` is the primary and a
    suffixed leftover from earlier runs of THIS thread exists (seeded — the
    pre-fix world where a best-effort cleanup missed it). The restart cleanup
    sweeps BOTH (``extra_branches``), the re-run cuts a fresh primary, and
    the timeline records the sweep. The leftover's suffix hashes THIS thread's
    id, so the pass also proves the escalation node received the real
    ``thread_id`` from the runtime (a wrong id sweeps nothing and the
    leftover survives — the assertion catches it)."""
    name = "it-restart-family"
    config = stack.put_config(name, _minimal(name))
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=name, config=config)
    assert stack.interrupt_kind(tid) == "gate1"
    before = stack.values(tid)
    assert before["branch"] == BRANCH

    # The leftover: this thread's suffixed candidate, local AND on origin
    # (an earlier run pushed it — the sweep must take the origin ref too).
    leftover = issue_branch_candidates("", ISSUE, tid)[1]
    _seed(stack, branches=[leftover], remote_branches=[leftover])

    stack.resume(tid, {"action": "escalate", "note": None})
    assert stack.interrupt_kind(tid) == "escalation"
    stack.resume(tid, {"action": "restart"})
    assert stack.interrupt_kind(tid) == "gate1"

    after = stack.values(tid)
    ms = stack.mock_state()
    # Both family members went (dev-local + origin)...
    assert BRANCH in ms["removed_branches"]
    assert leftover in ms["removed_branches"]
    # ...and the re-run cut a fresh single primary (the single-branch state
    # the restart contract promises).
    assert after["branch"] == BRANCH
    assert BRANCH in ms["branches"]
    assert leftover not in ms["branches"]
    assert BRANCH in ms["remote_branches"]
    esc = _escalated_events(after)
    assert esc[-1]["delta"]["branches"] == "removed dev + origin"


def test_cancel_sweeps_the_branch_family_too(stack):
    """The terminal CANCEL branch also sweeps the family (the change touched
    it for consistency): a leftover is deleted with the primary, both ride
    the timeline event, and the issue ends ``cancelled``. Best-effort
    unchanged — a failure there would ride the timeline, never block the
    cancellation (covered in the unit suite; this pins the happy path)."""
    name = "it-cancel-family"
    config = stack.put_config(name, _minimal(name))
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=name, config=config)
    assert stack.interrupt_kind(tid) == "gate1"

    leftover = issue_branch_candidates("", ISSUE, tid)[1]
    _seed(stack, branches=[leftover], remote_branches=[leftover])

    stack.resume(tid, {"action": "escalate", "note": None})
    stack.resume(tid, {"action": "cancel"})

    after = stack.values(tid)
    assert after["status"] == "cancelled"
    ms = stack.mock_state()
    assert BRANCH in ms["removed_branches"]
    assert leftover in ms["removed_branches"]
    assert BRANCH not in ms["branches"]
    assert leftover not in ms["branches"]
    esc = _escalated_events(after)
    assert esc[-1]["delta"]["branches"] == "removed dev + origin"
