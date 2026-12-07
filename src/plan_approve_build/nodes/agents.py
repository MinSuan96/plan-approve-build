"""Shared helpers for work-stage nodes: sessions, worktrees, error wrapping.

Session semantics (README): each stage creates a FRESH OpenCode session on
its first run and RESUMES that same session on every retry — the agent
remembers what it already did, with feedback/errors/findings appended as new
prompts. Session ids live in ``state.sessions`` keyed by stage id (review
uses ``<stage>:<reviewer>`` keys for its parallel sessions).

Worktrees: every dev-server stage runs in the issue's own worktree on branch
``issue/<slug>``, created once (by the first dev stage to run) and reused.

Hard failures are caught by :func:`work_node` and converted into escalation
state (``stage_error`` + escalation context) so a crashed agent surfaces at
the escalation decision point instead of killing the run.
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from langchain_core.runnables import RunnableLambda

from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.state import PipelineState

DIFF_TRUNCATE_CHARS = 60_000
FEEDBACK_TRUNCATE_CHARS = 2_000


# -- small utilities ----------------------------------------------------------


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug[:60]


def tail(text: str, limit: int = FEEDBACK_TRUNCATE_CHARS) -> str:
    text = text or ""
    return text if len(text) <= limit else "…" + text[-limit:]


def bump_attempts(state: PipelineState, stage_id: str) -> dict[str, int]:
    attempts = dict(state.get("attempts") or {})
    attempts[stage_id] = attempts.get(stage_id, 0) + 1
    return attempts


def effective_timeout(
    value: int | None, services: Any, fallback: float | None = None
) -> float | None:
    """Timeout resolution: ``work.timeout`` -> the services' default timeout
    (pipeline/meta -> default_timeout) -> ``fallback`` -> ``None`` (the
    client's own cap, for agent waits)."""
    if value:
        return float(value)
    default = getattr(services, "default_timeout", None) if services is not None else None
    if default:
        return float(default)
    return float(fallback) if fallback is not None else None


def parse_review(text: str) -> tuple[str, list[str]]:
    """Reviewer output contract -> ("clean"|"findings", findings list).

    Unparseable verdicts are treated as findings (the safe side: the loop
    bounces rather than shipping an unreviewed change)."""
    match = re.search(r"VERDICT:\s*(clean|findings)", text or "", re.IGNORECASE)
    if not match:
        return "findings", [f"(verdict missing) {(text or '').strip()[:800]}"]
    if match.group(1).lower() == "clean":
        return "clean", []
    findings = [line.strip() for line in (text or "").splitlines() if line.strip().startswith("- ")]
    return "findings", findings or [(text or "").strip()[:800]]


# -- permissions ------------------------------------------------------------------


def permissions_for(kind: str) -> list[dict] | None:
    """Per-session permission rulesets (applied on top of the agent's rules).

    Headless pipeline: questions are denied (nobody can answer them); the
    remaining asks come only from .env reads, which are allowed for the stages
    that need them (implement/pr run in the sandbox worktree) and denied for
    the read-only ones (plan/review/test never see secrets).
    """
    deny_env = [
        {"action": "read", "resource": "*.env", "effect": "deny"},
        {"action": "read", "resource": "*.env.*", "effect": "deny"},
    ]
    allow_env = [
        {"action": "read", "resource": "*.env", "effect": "allow"},
        {"action": "read", "resource": "*.env.*", "effect": "allow"},
    ]
    no_questions = [{"action": "question", "resource": "*", "effect": "deny"}]
    deny_edit = {"action": "edit", "resource": "*", "effect": "deny"}
    deny_shell = {"action": "shell", "resource": "*", "effect": "deny"}

    if kind == "plan":
        return [deny_edit, deny_shell, *deny_env, *no_questions]
    if kind == "review":
        return [deny_edit, deny_shell, *deny_env, *no_questions]
    if kind == "test":
        return [deny_edit, *deny_env, *no_questions]
    if kind in ("implement", "pr"):
        return [*allow_env, *no_questions]
    return None  # default policy


# -- worktrees -------------------------------------------------------------------


def detect_base_branch(client: Any, repo_dir: str, configured: str | None = None) -> str:
    if configured:
        return configured
    for candidate in ("main", "master"):
        code, _ = client.run_shell_command(
            f"git rev-parse --verify --quiet {candidate}", cwd=repo_dir
        )
        if code == 0:
            return candidate
    raise RuntimeError(f"no base branch found (tried main, master) in {repo_dir}")


def _branch_exists(client: Any, repo_dir: str, branch: str) -> bool:
    code, _ = client.run_shell_command(
        f"git show-ref --verify --quiet refs/heads/{branch}", cwd=repo_dir
    )
    return code == 0


def _issue_branch(client: Any, repo_dir: str, title: str, issue: str, thread_id: str) -> str:
    slug = slugify(title or (issue or "").split("\n")[0]) or "issue"
    candidates = [f"issue/{slug}"]
    if thread_id:
        candidates.append(f"issue/{slug}-{str(thread_id).replace('-', '')[:8]}")
    for candidate in candidates:
        if not _branch_exists(client, repo_dir, candidate):
            return candidate
    raise RuntimeError(f"branch candidates for '{slug}' all exist: {candidates}")


def _find_worktree(client: Any, project_id: str, repo_dir: str, branch: str) -> str | None:
    repo_norm = repo_dir.replace("\\", "/").rstrip("/").lower()
    for directory in client.list_worktrees(project_id):
        if directory.replace("\\", "/").rstrip("/").lower() == repo_norm:
            continue  # the main checkout itself
        try:
            code, out = client.run_shell_command("git branch --show-current", cwd=directory)
        except Exception:  # noqa: BLE001 - stale worktree listing (dir gone): skip it
            continue
        if code == 0 and out.strip() == branch:
            return directory
    return None


def ensure_worktree(
    state: PipelineState,
    services: Any,
    *,
    thread_id: str,
    title: str,
    issue: str,
) -> dict:
    """The issue's branch + worktree on the dev server (idempotent).

    Returns state updates ({branch, worktree}) — empty when already set up.
    The branch is created from the repo's base branch and pushed best-effort
    (so the testing server can fetch it; a missing remote is not an error —
    the pr stage pushes for real).
    """
    if state.get("branch") and state.get("worktree"):
        return {}
    if services is None:
        raise RuntimeError("OpenCode services not configured — cannot set up the issue worktree")
    info = services.registry.get("dev")
    if not info.repo_directory:
        raise RuntimeError(
            "dev server has no repo_directory configured (pipeline/servers -> dev)"
        )
    client = services.client_for("dev")
    project = client.find_project(info.repo_directory)
    if project is None:
        raise RuntimeError(
            f"repo '{info.repo_directory}' is not registered on the dev server "
            f"(run opencode in it once so the server picks it up)"
        )
    base = detect_base_branch(client, info.repo_directory, info.base_branch)
    branch = _issue_branch(client, info.repo_directory, title, issue, thread_id)
    if not _branch_exists(client, info.repo_directory, branch):
        client.run_shell_command(f"git branch {branch} {base}", cwd=info.repo_directory)
        client.run_shell_command(f"git push -u origin {branch}", cwd=info.repo_directory)
    worktree = _find_worktree(client, project["id"], info.repo_directory, branch)
    if worktree is None:
        worktree = client.create_worktree(project["id"], branch=branch)
    return {"branch": branch, "worktree": worktree}


# -- agent runs ---------------------------------------------------------------------


def run_stage_agent(
    state: PipelineState,
    services: Any,
    *,
    role: str,
    stage_id: str,
    prompt: str,
    model: str | dict | None = None,
    directory: str | None = None,
    permissions: list[dict] | None = None,
    env: dict[str, str] | None = None,
    session_key: str | None = None,
    timeout: float | None = None,
) -> tuple[str, str | None, dict]:
    """Run (or resume) the stage's agent session; returns (text, outcome, updates).

    Round 1 creates the session (with model/permissions/env); retries resume
    the SAME session — README: "retries resume the old session". The model
    resolves as: explicit ``model`` argument -> ``services.default_model`` ->
    the server's own default (unset model).
    """
    if services is None:
        raise RuntimeError("OpenCode services not configured")
    key = session_key or stage_id
    client = services.client_for(role)
    if model is None:
        model = getattr(services, "default_model", None)
    sessions = dict(state.get("sessions") or {})
    session_id = sessions.get(key)
    if not session_id:
        session_id = client.create_session(
            title=stage_id,
            directory=directory,
            model=model,
            permissions=permissions,
            metadata={"pipeline_stage": stage_id},
        )
        sessions[key] = session_id
        if env:
            client.set_session_environment(session_id, env)
    client.send_prompt(session_id, prompt)
    # Timeout resolution: work.timeout -> services.default_timeout -> the
    # client's own cap (None).
    client.wait_until_idle(session_id, timeout=effective_timeout(timeout, services))
    text, outcome = client.get_final_text(session_id)
    return text, outcome, {"sessions": sessions}


def run_parallel(
    prompts: list[tuple[str, Callable[[], tuple[str, str | None, dict]]]],
) -> list[tuple[str, str | None, dict]]:
    """Run ``(session_key, fn)`` pairs concurrently (parallel reviewers)."""
    if len(prompts) == 1:
        return [prompts[0][1]()]
    with ThreadPoolExecutor(max_workers=len(prompts)) as executor:
        futures = [executor.submit(fn) for _, fn in prompts]
        return [future.result() for future in futures]


# -- error wrapping -------------------------------------------------------------------


def work_node(stage_id: str, fn: Callable[[PipelineState, dict], dict]) -> RunnableLambda:
    """Wrap a work-node body: hard failures become escalation state.

    A crashed agent (API error, timeout, missing config) must not kill the
    run — it lands at the escalation decision point with the triggering node
    recorded, so "continue" retries exactly that node.
    """

    def node(state: PipelineState, config: dict) -> dict:
        try:
            result = fn(state, config) or {}
        except Exception as exc:  # noqa: BLE001 - any failure escalates, not crashes
            error = f"{type(exc).__name__}: {exc}"
            return {
                "stage_error": {"node": stage_id, "error": error},
                "escalation": {"node": stage_id, "reason": "stage_error", "error": error},
                "status": "escalated",
                "timeline": [
                    timeline_event(stage_id, {"status": "escalated", "error": tail(error, 300)})
                ],
            }
        # Clear any stale error from a previous failed attempt of this node.
        result.setdefault("stage_error", None)
        return result

    return RunnableLambda(node)