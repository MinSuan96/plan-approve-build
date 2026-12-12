"""VERIFY stage — plain CI: a shell command on the dev server, no agent.

README: "Verification is plain CI/CD today — exit code and raw output are
the evidence." The command runs in the issue's worktree, resolved as
repo override (Settings) -> ``work.command`` -> ``make test`` — through a
tracked OpenCode session (``run_stage_shell``), so the command and its live
progress are visible in the web UI like any agent stage's. Red CI
bounces back to the implement stage with the output appended — up to
MAX_ROUNDS, then escalate.
"""

from __future__ import annotations

from langchain_core.runnables import RunnableLambda

from plan_approve_build.nodes.agents import (
    bump_attempts,
    effective_shell_timeout,
    ensure_worktree,
    repo_command,
    run_stage_shell,
    store_full_output,
    sync_worktree,
    tail,
    work_node,
)
from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.pipeline_schema import WorkSettings
from plan_approve_build.state import MAX_ROUNDS, PipelineState

DEFAULT_VERIFY_COMMAND = "make test"
# The state field is the dashboard's MINIMIZED output — a short preview tail
# (matching FEEDBACK_TRUNCATE_CHARS): the FULL command output goes to the
# store side item (store_full_output), which the panel lazy-loads on expand.
OUTPUT_TRUNCATE_CHARS = 2_000


def make_verify_node(
    stage_id: str,
    services,
    work: WorkSettings,
    *,
    next_is_gate: bool,
    bounce_target: str,
    max_rounds: int = MAX_ROUNDS,
) -> RunnableLambda:
    def verify(state: PipelineState, config: dict) -> dict:
        configurable = (config or {}).get("configurable", {})
        thread_id = configurable.get("thread_id", "local")
        # Aegra's run id (absent in bare/local invocations): the crash-
        # recovery discriminator for the shell stage (see run_stage_shell).
        run_id = configurable.get("run_id")
        wt_updates = ensure_worktree(
            state,
            services,
            role="dev",
            thread_id=thread_id,
            title=state.get("title", ""),
            issue=state.get("issue", ""),
        )
        worktree = wt_updates.get("worktree", state.get("worktree"))
        # CI must run on fresh code (a human may have pushed between nodes).
        sync_worktree(
            services,
            "dev",
            state,
            worktree,
            wt_updates.get("branch") or state.get("branch", ""),
        )

        # Command resolution: an escalation retry's explicit command
        # (``retry_command``) -> repo override (Settings) -> work.command ->
        # the built-in default. The resolved command is what the evidence
        # (verify_command + the store side item) shows.
        command = (
            state.get("retry_command")
            or repo_command(services, state, "verify")
            or work.command
            or DEFAULT_VERIFY_COMMAND
        )
        cwd = work.cwd or worktree
        # Runs in a tracked OpenCode session (no agent — the session exists so
        # the command + its progress are visible in the web UI); the session
        # is reused across rounds.
        exit_code, output, session_updates = run_stage_shell(
            state,
            services,
            stage_id=stage_id,
            role="dev",
            command=command,
            cwd=cwd,
            timeout=effective_shell_timeout(work.timeout, services),
            thread_id=thread_id,
            run_id=run_id,
        )

        attempts = bump_attempts(state, stage_id)
        evidence = tail(output, OUTPUT_TRUNCATE_CHARS)
        bounce_attempts = (state.get("attempts") or {}).get(bounce_target, 0)
        # Full output goes to store side items (best-effort): the plain key
        # (latest run — the live panel's "Full output") AND this run's key
        # (``<stage_id>#<run>`` — what the archived history entry points at
        # once a rerun supersedes this run). State keeps only the tail.
        store_full_output(
            services,
            thread_id,
            stage_id,
            command=command,
            exit_code=exit_code,
            output=output,
            run=attempts[stage_id],
        )

        if exit_code == 0:
            status = "awaiting_gate" if next_is_gate else "running"
            return {
                "verify_status": "pass",
                "verify_output": evidence,
                "verify_command": command,
                "verify_exit": exit_code,
                "feedback": None,
                # Consumed: the override ran once (a FAILURE deliberately
                # keeps it — a later retry without a new command re-runs it).
                "retry_command": None,
                "status": status,
                "attempts": attempts,
                **wt_updates,
                **session_updates,
                "timeline": [
                    timeline_event(stage_id, {"status": status, "exit": exit_code})
                ],
            }

        capped = bounce_attempts >= max_rounds
        status = "escalated" if capped else ("awaiting_gate" if next_is_gate else "running")
        updates: dict = {
            "verify_status": "fail_capped" if capped else "fail",
            "verify_output": evidence,
            "verify_command": command,
            "verify_exit": exit_code,
            "feedback": f"CI failed (exit {exit_code}):\n{tail(output)}",
            "status": status,
            "attempts": attempts,
            **wt_updates,
            **session_updates,
            "timeline": [
                timeline_event(
                    stage_id, {"status": status, "exit": exit_code, "capped": capped}
                )
            ],
        }
        if capped:
            updates["escalation"] = {
                "node": bounce_target,
                "reason": "verify_failed",
                "exit": exit_code,
            }
        return updates

    return work_node(stage_id, verify, services, kind="verify")