"""DEPLOY stage — a shell command on the target server, no agent.

The target is the stage's ``work.server`` (``testing`` or ``production``,
default production). The command runs in ``work.cwd`` (default: the server's
repo directory) through a tracked OpenCode session (``run_stage_shell``), so
the command and its progress are visible in the web UI. A non-zero exit is a
hard failure -> escalation; the output is kept as evidence
(``deploy_output``).

Before the command, the checkout is synced to its target branch
(``sync_deploy_checkout``): fetch origin, then fast-forward the branch — the
deploy ships the latest merged code, never a stale checkout. A diverged or
dirty checkout fails loudly (escalation); a non-git ``work.cwd`` is skipped.
"""

from __future__ import annotations

from langchain_core.runnables import RunnableLambda

from plan_approve_build.nodes.agents import (
    effective_shell_timeout,
    ensure_checkout,
    repo_command,
    run_stage_shell,
    store_full_output,
    sync_deploy_checkout,
    tail,
    work_node,
)
from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.nodes.prompts import DEPLOY_PLACEHOLDER
from plan_approve_build.pipeline_schema import WorkSettings
from plan_approve_build.state import PipelineState

# The state field is the dashboard's MINIMIZED output — a short preview tail
# (matching FEEDBACK_TRUNCATE_CHARS): the FULL command output goes to the
# store side item (store_full_output), which the panel lazy-loads on expand.
OUTPUT_TRUNCATE_CHARS = 2_000


def make_deploy_node(
    stage_id: str,
    services,
    work: WorkSettings,
    *,
    next_is_gate: bool,
) -> RunnableLambda:
    def deploy(state: PipelineState, config: dict) -> dict:
        configurable = (config or {}).get("configurable", {})
        thread_id = configurable.get("thread_id", "local")
        # Aegra's run id (absent in bare/local invocations): the crash-
        # recovery discriminator for the shell stage (see run_stage_shell).
        run_id = configurable.get("run_id")
        role = "test" if work.server == "testing" else "production"

        # Command resolution: an escalation retry's explicit command
        # (``retry_command``) -> repo override (Settings) -> work.command ->
        # the placeholder. The resolved command is what the evidence
        # (deploy_command + the store side item) shows.
        command = (
            state.get("retry_command")
            or repo_command(services, state, "deploy")
            or work.command
            or DEPLOY_PLACEHOLDER
        )
        cwd = work.cwd or ensure_checkout(services, role, state)
        # Ship the target branch's latest code: fetch origin + fast-forward
        # the checkout (a diverged/dirty checkout escalates — never a silent
        # merge; a non-git cwd is skipped, the command handles itself).
        sync_deploy_checkout(services, role, state, cwd)
        # Runs in a tracked OpenCode session (no agent — the session exists so
        # the command + its progress are visible in the web UI).
        exit_code, output, session_updates = run_stage_shell(
            state,
            services,
            stage_id=stage_id,
            role=role,
            command=command,
            cwd=cwd,
            timeout=effective_shell_timeout(work.timeout, services),
            thread_id=thread_id,
            run_id=run_id,
        )
        attempts = _bump(state, stage_id)
        # Full output goes to store side items (best-effort) — also on failure,
        # where it's the evidence (written BEFORE the raise so a failed
        # deploy's log stays viewable); state keeps only the truncated tail.
        # The plain key is the latest run; ``<stage_id>#<run>`` keeps this run
        # viewable after a later deploy supersedes it.
        store_full_output(
            services,
            thread_id,
            stage_id,
            command=command,
            exit_code=exit_code,
            output=output,
            run=attempts[stage_id],
        )
        if exit_code != 0:
            raise RuntimeError(
                f"deploy command failed (exit {exit_code}): {tail(output)}"
            )

        status = "awaiting_gate" if next_is_gate else "running"
        return {
            "deploy_output": tail(output, OUTPUT_TRUNCATE_CHARS),
            "deploy_command": command,
            # Consumed: the override ran once (a FAILURE raises before this,
            # so it survives for a later retry without a new command).
            "retry_command": None,
            "status": status,
            "attempts": attempts,
            **session_updates,
            "timeline": [
                timeline_event(stage_id, {"status": status, "exit": exit_code, "server": role})
            ],
        }

    return work_node(stage_id, deploy, services, kind="deploy")


def _bump(state: PipelineState, stage_id: str) -> dict[str, int]:
    from plan_approve_build.nodes.agents import bump_attempts

    return bump_attempts(state, stage_id)