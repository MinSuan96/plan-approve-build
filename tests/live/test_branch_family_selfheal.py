"""LIVE integration tests — the deterministic branch-name self-heal + the
cancel branch-family sweep over the REAL stack.

The unit suite (``tests/test_graph.py``) proves the self-heal over a
MemorySaver with a hand-injected ``configurable.thread_id``. These tests
prove the same contracts through the REAL stack — a real Aegra server with a
real Postgres checkpointer, the real factory graph, the real OpenCode client
over HTTP (only the OpenCode server itself is faked, as in every live test) —
and they cover what ONLY the running system can prove here:

- **the real runtime injects the thread's id**: the branch name derives from
  ``config["configurable"]["thread_id"]`` (the issue number); if the runtime
  handed the node anything else — a missing key, a run id — the branch would
  be named differently and the sweep/reset would miss it.
- **the deterministic-name self-heal end to end**: a checkout already holding
  the issue's branch (a leftover of earlier runs of the SAME issue) runs
  without a ``RuntimeError`` — the branch is RESET to the base (or reused if
  a worktree holds it) and the run converges on the one branch.
- **the cancel family sweep end to end**: the issue's branch is deleted by the
  cancel cleanup (local + origin) while the LEGACY unsuffixed ``issue/<slug>``
  primary SURVIVES the sweep (it may belong to a same-title sibling issue),
  and the timeline records the outcome.

The leftover state is staged through ``POST /_mock/seed`` (the mock server's
control endpoint) — the pre-fix world arose from a MISSED best-effort cleanup
(an unreachable GitHub), which no clean pipeline sequence can reproduce.
"""

from __future__ import annotations

import os

from plan_approve_build.nodes.agents import issue_branch_candidates, issue_branch_name

# Same gate defaults as tests/live/conftest.py (kept local so these tests
# carry no import of the conftest module itself).
MOCK_URL = os.environ.get("PAB_LIVE_MOCK_URL", "http://127.0.0.1:4100")

ISSUE = "Add rate limiting to /api/build"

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


def test_self_heal_existing_branch_resets_to_the_base(stack):
    """The deterministic-name self-heal, end to end: the checkout ALREADY holds
    the issue's branch (``issue/<slug>-<number>``, a leftover of earlier runs
    of the SAME issue) when the plan stage runs. The branch is RESET to the
    base and re-pushed clean, and the run converges on the one branch — and
    the branch name proves the real Aegra runtime handed the plan stage THIS
    thread's id (a wrong id would name a different branch and miss the
    reset)."""
    name = "it-selfheal-crash"
    config = stack.put_config(name, _minimal(name))
    tid = stack.create_thread()
    branch = issue_branch_name("", ISSUE, tid)
    # Stage the leftover world: the issue's OWN branch exists locally (it
    # carries earlier runs' work — the reset must not carry it over).
    _seed(stack, branches=[branch])

    stack.start(tid, ISSUE, config_name=name, config=config)

    # No RuntimeError: the run paused at gate1 ON the issue's branch.
    assert stack.interrupt_kind(tid) == "gate1"
    after = stack.values(tid)
    assert after["branch"] == branch
    assert after["worktree"]
    ms = stack.mock_state()
    # The branch stands and was reset to the base + re-pushed clean. The
    # reset targets the issue's START ref — the ``base_branch`` (normalized
    # to the detected default at provisioning; the mock detects "main"),
    # pinned as the remote-tracking ref (unit suite: test_graph.py's
    # self-heal pin).
    assert branch in ms["branches"]
    assert branch in ms["remote_branches"]
    assert any(
        sh["command"] == f"git branch -f {branch} origin/main"
        for sh in ms["shells"].values()
    )


def test_restart_keeps_the_branch_and_resets_in_place(stack):
    """Restart does NOT sweep the branch family anymore — it resets the
    workspace IN PLACE: the issue's branch + dev worktree SURVIVE (hard-reset
    to the fetched start ref + force-pushed), and the timeline records the
    reset. (The family sweep lives on the CANCEL terminal only.)"""
    name = "it-restart-inplace"
    config = stack.put_config(name, _minimal(name))
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=name, config=config)
    assert stack.interrupt_kind(tid) == "gate1"
    before = stack.values(tid)
    branch = before["branch"]
    assert branch == issue_branch_name("", ISSUE, tid)

    stack.resume(tid, {"action": "escalate", "note": None})
    assert stack.interrupt_kind(tid) == "escalation"
    stack.resume(tid, {"action": "restart"})
    assert stack.interrupt_kind(tid) == "gate1"

    after = stack.values(tid)
    ms = stack.mock_state()
    # The branch SURVIVES (never deleted) and the run stands on it ...
    assert branch not in ms["removed_branches"]
    assert after["branch"] == branch
    assert branch in ms["branches"]
    assert branch in ms["remote_branches"]
    # ... after an in-place reset (the workspace outcome rides the timeline).
    esc = _escalated_events(after)
    assert "dev reset" in esc[-1]["delta"]["workspace"]


def test_cancel_sweeps_the_branch_family_too(stack):
    """The terminal CANCEL branch sweeps the issue's branch (local + origin)
    and keeps the LEGACY family boundary honest: the unsuffixed
    ``issue/<slug>`` primary SURVIVES the sweep (it may belong to a same-title
    sibling issue — only ``state.branch`` and this thread's suffixed candidate
    are family), and the issue ends ``cancelled``. Best-effort unchanged — a
    failure there would ride the timeline, never block the cancellation
    (covered in the unit suite; this pins the happy path)."""
    name = "it-cancel-family"
    config = stack.put_config(name, _minimal(name))
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=name, config=config)
    assert stack.interrupt_kind(tid) == "gate1"
    branch = stack.values(tid)["branch"]

    # Under the canonical ``issue/<slug>-<number>`` naming the thread's
    # suffixed ``issue/<slug>`` candidate EQUALS the issue's branch (the same
    # thread produces the same name) — so the sweep's meaningful invariant is
    # the BOUNDARY: seed the UNSUFFIXED legacy primary ``issue/<slug>``
    # (local AND on origin) and assert cancel does NOT touch it (it may
    # belong to a same-title sibling).
    primary = issue_branch_candidates("", ISSUE, tid)[0]
    _seed(stack, branches=[primary], remote_branches=[primary])

    stack.resume(tid, {"action": "escalate", "note": None})
    stack.resume(tid, {"action": "cancel"})

    after = stack.values(tid)
    assert after["status"] == "cancelled"
    ms = stack.mock_state()
    # The issue's branch went — locally AND on origin.
    assert branch in ms["removed_branches"]
    assert branch not in ms["branches"]
    assert branch not in ms["remote_branches"]
    # The unsuffixed primary SURVIVES (not this thread's family member).
    assert primary not in ms["removed_branches"]
    assert primary in ms["branches"]
    assert primary in ms["remote_branches"]
    esc = _escalated_events(after)
    assert esc[-1]["delta"]["branches"] == "removed dev + origin"