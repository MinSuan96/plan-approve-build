"""DEPLOY stage — a shell command on the target server, no agent.

The target is the stage's ``work.server`` (``testing`` or ``production``,
default production). The command runs in ``work.cwd`` (default: the server's
repo directory). A non-zero exit is a hard failure -> escalation; the output
is kept as evidence (``deploy_output``).
"""

from __future__ import annotations

from langchain_core.runnables import RunnableLambda

from plan_approve_build.nodes.agents import (
    effective_shell_timeout,
    ensure_checkout,
    repo_command,
    store_full_output,
    tail,
    work_node,
)
from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.nodes.prompts import DEPLOY_PLACEHOLDER
from plan_approve_build.pipeline_schema import WorkSettings
from plan_approve_build.state import PipelineState

OUTPUT_TRUNCATE_CHARS = 20_000


def make_deploy_node(
    stage_id: str,
    services,
    work: WorkSettings,
    *,
    next_is_gate: bool,
) -> RunnableLambda:
    def deploy(state: PipelineState, config: dict) -> dict:
        thread_id = (config or {}).get("configurable", {}).get("thread_id", "local")
        role = "test" if work.server == "testing" else "production"
        client = services.client_for(role)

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
        exit_code, output = client.run_shell_command(
            command,
            cwd=cwd,
            timeout=effective_shell_timeout(work.timeout, services),
        )
        # Full output goes to a store side item (best-effort) — also on failure,
        # where it's the evidence; state keeps only the truncated tail.
        store_full_output(
            services, thread_id, stage_id, command=command, exit_code=exit_code, output=output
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
            "attempts": _bump(state, stage_id),
            "timeline": [
                timeline_event(stage_id, {"status": status, "exit": exit_code, "server": role})
            ],
        }

    return work_node(stage_id, deploy, services, kind="deploy")


def _bump(state: PipelineState, stage_id: str) -> dict[str, int]:
    from plan_approve_build.nodes.agents import bump_attempts

    return bump_attempts(state, stage_id)