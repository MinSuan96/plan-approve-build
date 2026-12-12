"""Integration tests — the branch-collision self-heal against REAL git.

The unit suite's ``MockOpenCode`` simulates git's shell surface; it can only
fake the behaviors its author anticipated. These tests run the SAME pipeline
functions (:func:`ensure_worktree`, :func:`cleanup_branches`) against real
git repositories in a temp workspace (a bare "origin" + a clone, the shape
``ensure_checkout`` produces), with a client shim that executes the pipeline's
shell commands through a real shell. What that proves the mocks cannot:

- **real git's refusal semantics are what the code assumes**: ``git branch
  -f`` is refused while a branch is checked out in ANY worktree (the
  lingering-worktree escalation fires for real, with a real porcelain
  listing); ``git branch -D`` is refused for a worktree-held branch (the
  leftover-delete escalation fires for real);
- **the reset converges to the base on real refs**: after the self-heal the
  primary points exactly at ``origin/main`` (the issue's expected outcome —
  "a single branch, no change from main branch"), the leftover is gone
  locally AND on origin, and the re-push lands the reset commit;
- **the cleanup family sweep + its best-effort independence hold on real
  git**: a worktree-held leftover fails loudly in the outcome string while
  the rest of the family is still swept (local delete refused ≠ remote
  delete skipped).

No stack needed — these run wherever git does. They live under ``tests/
live`` so the unit suite stays server-free/tool-free by design (the same
collection gate skips them when the live gate is closed).
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from plan_approve_build.nodes.agents import (
    cleanup_branches,
    ensure_worktree,
    issue_branch_candidates,
)
from plan_approve_build.opencode.servers import ServerInfo, ServerRegistry
from plan_approve_build.opencode.services import PipelineServices

GIT = shutil.which("git")

pytestmark = pytest.mark.skipif(GIT is None, reason="git binary not available")

# The reported issue, verbatim in shape: the title's slug and a thread id
# whose first 8 chars are the leftover's suffix.
TITLE = "Merge-and-deploy vs optional deploy"
THREAD = "21a7e41e-abcd-4321-8765-0123456789ab"
PRIMARY, LEFTOVER = issue_branch_candidates(TITLE, TITLE, THREAD)


def _run(args: list[str], cwd: Path) -> str:
    """Setup git command — must succeed."""
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}"
    return proc.stdout.strip()


def _try(args: list[str], cwd: Path) -> tuple[int, str]:
    """Setup git command — result inspected, never asserted."""
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, timeout=60
    )
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def _sha(cwd: Path, ref: str) -> str:
    return _run(["rev-parse", ref], cwd)


def _branch_exists(cwd: Path, branch: str) -> bool:
    code, _ = _try(["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], cwd)
    return code == 0


def _remote_refs(cwd: Path) -> set[str]:
    out = _run(["ls-remote", "--heads", "origin"], cwd)
    return {
        line.split("\t")[-1].removeprefix("refs/heads/")
        for line in out.splitlines()
        if line.strip()
    }


class RealGitClient:
    """The OpenCode client surface ``ensure_worktree``/``cleanup_branches``
    touch, executed against real git. ``find_project`` returns None — the
    fresh-clone shape — so worktrees go through plain ``git worktree add``
    (the path a hand-cloned workspace takes)."""

    def __init__(self) -> None:
        self.commands: list[str] = []

    def run_shell_command(self, command: str, cwd: str | None = None) -> tuple[int, str]:
        self.commands.append(command)
        proc = subprocess.run(
            command, shell=True, cwd=cwd, capture_output=True, text=True, timeout=60
        )
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")

    def find_project(self, directory: str) -> dict | None:
        return None

    def list_worktrees(self, project_id: str) -> list[str]:
        return []

    def create_worktree(self, project_id: str, *, branch: str | None = None, name: str | None = None) -> str:
        raise AssertionError("no project registration — _shell_worktree must be used")


@dataclass
class Harness:
    repo: SimpleNamespace
    services: PipelineServices
    client: RealGitClient


@pytest.fixture
def repo(tmp_path: Path) -> SimpleNamespace:
    """A bare "origin" (with ``main`` at a base commit) + a clone in the
    workspace — the shape ``ensure_checkout`` leaves behind."""
    origin = tmp_path / "origin.git"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    seed = tmp_path / "seed"
    _run(["init", "--bare", "-b", "main", str(origin)], tmp_path)
    _run(["clone", str(origin), str(seed)], tmp_path)
    _run(["config", "user.email", "pab-test@example.com"], seed)
    _run(["config", "user.name", "PAB Test"], seed)
    (seed / "README.md").write_text("# demo\n", encoding="utf-8")
    _run(["add", "README.md"], seed)
    _run(["commit", "-m", "base"], seed)
    _run(["push", "origin", "main"], seed)
    demo = workspace / "demo"
    _run(["clone", str(origin), str(demo)], tmp_path)
    _run(["config", "user.email", "pab-test@example.com"], demo)
    _run(["config", "user.name", "PAB Test"], demo)
    return SimpleNamespace(origin=origin, workspace=workspace, seed=seed, demo=demo)


@pytest.fixture
def harness(repo: SimpleNamespace) -> Harness:
    client = RealGitClient()
    registry = ServerRegistry(
        {
            role: ServerInfo(role=role, url="http://realgit.invalid", workspace=str(repo.workspace))
            for role in ("dev", "test", "production")
        }
    )
    services = PipelineServices(registry=registry, github=None, client_factory=lambda info: client)
    return Harness(repo=repo, services=services, client=client)


def _seed_prior_runs(repo: SimpleNamespace) -> str:
    """The leftover world: BOTH candidates exist locally, one commit ahead of
    the base, both pushed to origin — what earlier runs leave behind when a
    cleanup is missed. The main checkout ends on ``main`` (the issue branch is
    never checked out there — a worktree holds it in the blocked tests)."""
    demo = repo.demo
    _run(["checkout", "-b", PRIMARY], demo)
    (demo / "prior.txt").write_text("earlier run work\n", encoding="utf-8")
    _run(["add", "prior.txt"], demo)
    _run(["commit", "-m", "prior run work"], demo)
    _run(["checkout", "-b", LEFTOVER], demo)
    (demo / "leftover.txt").write_text("older run work\n", encoding="utf-8")
    _run(["add", "leftover.txt"], demo)
    _run(["commit", "-m", "older run work"], demo)
    _run(["push", "origin", PRIMARY], demo)
    _run(["push", "origin", LEFTOVER], demo)
    _run(["checkout", "main"], demo)
    return _sha(demo, "main")


def test_self_heal_resets_primary_to_base_on_real_git(harness: Harness):
    """THE issue's expected outcome on real refs: both candidates exist →
    the run converges to the SINGLE branch ``issue/<slug>`` pointing exactly
    at the base (no change from the main branch), the leftover is gone
    locally AND on origin, the worktree sits on the primary, and the reset
    re-push landed the base commit on origin."""
    repo = harness.repo
    base_sha = _seed_prior_runs(repo)
    # Sanity: the leftover world is staged.
    assert _branch_exists(repo.demo, PRIMARY) and _branch_exists(repo.demo, LEFTOVER)
    assert _sha(repo.demo, PRIMARY) != base_sha

    result = ensure_worktree(
        {"repo": "demo"},
        harness.services,
        role="dev",
        thread_id=THREAD,
        title=TITLE,
        issue=TITLE,
    )

    # Single branch: the primary, reset to the base — the literal contract.
    assert result["branch"] == PRIMARY
    assert not _branch_exists(repo.demo, LEFTOVER)
    assert _sha(repo.demo, PRIMARY) == base_sha
    assert _sha(repo.demo, PRIMARY) == _sha(repo.demo, "origin/main")
    # The worktree materialized ON the primary branch.
    assert result["worktree"]
    assert _run(["branch", "--show-current"], Path(result["worktree"])) == PRIMARY
    # Origin converged: only main + the reset primary; the leftover's remote
    # ref went with the leftover, and the primary's remote ref is the base.
    refs = _remote_refs(repo.demo)
    assert refs == {"main", PRIMARY}
    out = _run(["ls-remote", "--heads", "origin"], repo.demo)
    primary_line = [ln for ln in out.splitlines() if ln.endswith(f"refs/heads/{PRIMARY}")][0]
    assert primary_line.split()[0] == base_sha
    # The reset went through force-update, not a silent reuse.
    assert any(c.startswith(f"git branch -f {PRIMARY} ") for c in harness.client.commands)


def test_reset_blocked_by_lingering_worktree_fails_loudly_real_git(harness: Harness):
    """Real git REFUSES ``git branch -f`` while the branch is checked out in
    a worktree — the reset must fail loudly with the worktree listing (the
    stuck-state contract), never carry the previous run's commits silently."""
    repo = harness.repo
    _seed_prior_runs(repo)
    holder = repo.demo.parent / "wt-p"
    _run(["worktree", "add", str(holder), PRIMARY], repo.demo)

    with pytest.raises(RuntimeError) as excinfo:
        ensure_worktree(
            {"repo": "demo"},
            harness.services,
            role="dev",
            thread_id=THREAD,
            title=TITLE,
            issue=TITLE,
        )
    msg = str(excinfo.value)
    assert f"git branch -f {PRIMARY}" in msg
    assert "held by another worktree" in msg
    # The porcelain listing names who holds it.
    assert "wt-p" in msg
    # Nothing was reset: the primary still carries the prior run's work.
    assert _sha(repo.demo, PRIMARY) != _sha(repo.demo, "main")


def test_leftover_delete_blocked_by_worktree_fails_loudly_real_git(harness: Harness):
    """The selection's leftover delete hits a worktree-held branch: real git
    refuses ``git branch -D`` for a branch checked out in ANY worktree —
    the error escalates loudly with the worktree listing, and the primary is
    untouched (no partial self-heal)."""
    repo = harness.repo
    _seed_prior_runs(repo)
    holder = repo.demo.parent / "wt-s"
    _run(["worktree", "add", str(holder), LEFTOVER], repo.demo)

    with pytest.raises(RuntimeError) as excinfo:
        ensure_worktree(
            {"repo": "demo"},
            harness.services,
            role="dev",
            thread_id=THREAD,
            title=TITLE,
            issue=TITLE,
        )
    msg = str(excinfo.value)
    assert "held by another worktree" in msg
    assert "wt-s" in msg
    # The primary stands exactly as the earlier run left it.
    assert _branch_exists(repo.demo, PRIMARY)
    assert _sha(repo.demo, PRIMARY) != _sha(repo.demo, "main")


def test_cleanup_branches_sweeps_the_whole_family_real_git(harness: Harness):
    """The restart/cancel sweep on real refs: the primary (``state.branch``)
    AND the extra family member go locally AND on origin; the outcome keeps
    its documented shape (labels reported once)."""
    repo = harness.repo
    _seed_prior_runs(repo)

    updates, outcome = cleanup_branches(
        harness.services,
        {"repo": "demo", "branch": PRIMARY},
        extra_branches=[LEFTOVER],
    )

    assert updates == {}
    assert outcome == "removed dev + origin"
    assert not _branch_exists(repo.demo, PRIMARY)
    assert not _branch_exists(repo.demo, LEFTOVER)
    assert _remote_refs(repo.demo) == {"main"}


def test_cleanup_partial_failure_is_independent_on_real_git(harness: Harness):
    """Best-effort independence on real git: the leftover is held by a
    worktree — its LOCAL delete is refused (rides the outcome's ``failed:``)
    while the primary is still swept everywhere and the leftover's ORIGIN ref
    is still deleted (a local worktree lock never spares the remote)."""
    repo = harness.repo
    _seed_prior_runs(repo)
    holder = repo.demo.parent / "wt-s"
    _run(["worktree", "add", str(holder), LEFTOVER], repo.demo)

    updates, outcome = cleanup_branches(
        harness.services,
        {"repo": "demo", "branch": PRIMARY},
        extra_branches=[LEFTOVER],
    )

    assert updates == {}
    assert "failed: dev:" in outcome  # the refused local delete, reported
    assert "removed" in outcome
    # The primary: swept everywhere.
    assert not _branch_exists(repo.demo, PRIMARY)
    # The leftover: origin swept, local held by the worktree (still there).
    refs = _remote_refs(repo.demo)
    assert LEFTOVER not in refs
    assert "main" in refs
    assert _branch_exists(repo.demo, LEFTOVER)
