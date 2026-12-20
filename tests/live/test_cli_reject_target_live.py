"""LIVE integration tests — the ``cli.py reject`` surface over the REAL
stack (issue #29 changed it: ``--target`` is now REQUIRED and validated
locally against the pending interrupt's candidate list).

The unit suite cannot reach the CLI; these tests run it as a subprocess
against a live paused thread and prove:

- ``reject`` without ``--target`` fails at the argument parser (the flag is
  required — exit 2);
- an EMPTY note still fails the note rule (exit 2);
- a ``--target`` outside the gate's candidate list is a FRIENDLY local
  error (exit 2, the candidates named) — no resume is sent, the thread
  stays paused;
- a valid ``--target`` resumes the pipeline: the decision records it and
  the loop routes to the chosen node.

Boots per :mod:`tests.live.conftest` (Postgres 5433, mock OpenCode 4100
with --stack-url, Aegra 2097). Run with the live gate open::

    $env:PAB_LIVE="1";
    uv run pytest tests/live/test_cli_reject_target_live.py -q
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from tests.live.conftest import STACK_URL

REPO_ROOT = Path(__file__).resolve().parents[2]
CLI = REPO_ROOT / "cli.py"

# gate2 with three candidates — the local validation has a real list to
# check against, and "plan" is a destination the OLD automatic bounce
# (nearest preceding implement) would never have chosen. The trailing review
# stage gives the local check a real FORWARD stage to refuse.
LOOP_STAGES = [
    {"id": "plan", "kind": "plan"},
    {"id": "gate1", "kind": "gate"},
    {"id": "implement", "kind": "implement"},
    {"id": "gate2", "kind": "gate"},
    {"id": "review", "kind": "review"},
]


def _cli(*args: str, timeout: float = 120.0) -> subprocess.CompletedProcess:
    """Run the CLI as a subprocess against the live stack (the repo's own
    client — the interpreter running pytest carries the project deps)."""
    return subprocess.run(
        [sys.executable, str(CLI), "--url", STACK_URL, *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


@pytest.fixture
def paused_at_gate2(stack):
    """A thread paused at gate2 (three reject candidates), via the stack
    helpers — the CLI's target under test."""
    name = "it-cli-reject-target"
    config = stack.put_config(name, LOOP_STAGES)
    tid = stack.create_thread()
    stack.start(tid, "Add rate limiting to /api/build", config_name=name, config=config)
    stack.resume(tid, {"action": "approve", "note": None})  # gate1 -> gate2
    assert stack.interrupt_kind(tid) == "gate2"
    return tid


def test_cli_reject_requires_target_and_validates_locally(stack, paused_at_gate2):
    """The argument parser REQUIRES --target; an empty note still fails the
    note rule; a --target outside the candidate list is a friendly local
    error (exit 2, the candidates named) — and none of the failures sends a
    resume: the thread stays paused at gate2."""
    tid = paused_at_gate2

    # No --target: argparse rejects (the flag is required).
    r = _cli("reject", tid, "--note", "redo")
    assert r.returncode == 2, f"missing --target must fail at the parser: {r.stderr!r}"
    assert "--target" in r.stderr and "required" in r.stderr.lower()

    # Empty note: the note rule still fires (exit 2).
    r = _cli("reject", tid, "--note", "   ", "--target", "plan")
    assert r.returncode == 2, f"an empty note must fail: {r.stderr!r}"
    assert "note" in r.stderr.lower()

    # A target outside the candidate list: the friendly LOCAL error — the
    # candidates are named, and no resume is sent.
    r = _cli("reject", tid, "--note", "redo", "--target", "nope")
    assert r.returncode == 2, f"a bad target must fail locally: {r.stderr!r}"
    assert "--target must be one of the gate's preceding stages" in r.stderr
    for candidate in ("plan", "gate1", "implement"):
        assert candidate in r.stderr, f"the error must name {candidate}: {r.stderr!r}"
    # A FORWARD stage is outside the list too (a reject loops back).
    r = _cli("reject", tid, "--note", "redo", "--target", "review")
    assert r.returncode == 2
    assert "--target must be one of the gate's preceding stages" in r.stderr

    # None of the failures moved the thread: still paused at gate2, and the
    # recorded decision is still the fixture's gate1 approve.
    assert stack.interrupt_kind(tid) == "gate2"
    assert stack.values(tid)["gate"]["action"] == "approve"


def test_cli_reject_with_valid_target_resumes(stack, paused_at_gate2):
    """A valid --target resumes the pipeline: the decision records it and
    the loop routes to the CHOSEN node (plan — not the old automatic
    bounce, implement)."""
    tid = paused_at_gate2

    r = _cli(
        "reject", tid, "--note", "rethink the approach", "--target", "plan"
    )
    assert r.returncode == 0, f"the valid reject must succeed: {r.stderr!r}"

    # The loop went back to PLAN: plan re-ran and re-paused at gate1.
    assert stack.interrupt_kind(tid) == "gate1"
    values = stack.values(tid)
    assert values["gate"] == {
        "action": "reject",
        "note": "rethink the approach",
        "reject_target": "plan",
    }
    assert values["attempts"] == {"plan": 2, "implement": 1}
    # The CLI prints the resumed state (the user sees the decision).
    assert "reject" in r.stdout