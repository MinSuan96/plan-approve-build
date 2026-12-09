"""TEST stage — an agent on the TESTING server boots the issue's branch.

The agent works in the issue's OWN worktree on the testing server (created by
``ensure_worktree(role="test")`` — fetched from origin, already on the issue
branch), boots the system from it (repo override (Settings) -> ``work.command``
-> its own judgement), verifies it responds on a free port, and reports how to
reach it. The report lands in ``test_output``; the gate after this stage is
where the human tests it themselves. Smoke checks are a later phase.
"""

from __future__ import annotations

from langchain_core.runnables import RunnableLambda

from plan_approve_build.nodes import prompts
from plan_approve_build.nodes.agents import (
    bump_attempts,
    ensure_worktree,
    permissions_for,
    repo_command,
    run_stage_agent,
    sync_worktree,
    work_node,
)
from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.pipeline_schema import WorkSettings
from plan_approve_build.state import PipelineState


def make_test_node(
    stage_id: str,
    services,
    work: WorkSettings,
    *,
    next_is_gate: bool,
) -> RunnableLambda:
    def test(state: PipelineState, config: dict) -> dict:
        thread_id = (config or {}).get("configurable", {}).get("thread_id", "local")
        wt_updates = ensure_worktree(
            state,
            services,
            role="test",
            thread_id=thread_id,
            title=state.get("title", ""),
            issue=state.get("issue", ""),
        )
        directory = wt_updates.get("test_worktree", state.get("test_worktree"))
        # Boot fresh code: a human may have pushed to the issue branch since
        # this worktree was checked out (PAB fetches; the agent never pulls).
        sync_worktree(
            services, "test", state, directory, state.get("branch", "")
        )

        # Boot command resolution: repo override (Settings) -> work.command
        # -> unset (the agent works it out from the repo).
        boot_command = repo_command(services, state, "test") or work.command
        command_section = ""
        if boot_command:
            command_section = f"\n<boot_command>\nRun: {boot_command}\n</boot_command>\n"

        prompt = prompts.render(
            work.prompt,
            prompts.TEST,
            issue=state.get("issue", ""),
            branch=state.get("branch", ""),
            command_section=command_section,
        )
        text, _outcome, sess = run_stage_agent(
            state,
            services,
            role="test",
            stage_id=stage_id,
            prompt=prompt,
            model=work.model,
            directory=directory,
            permissions=permissions_for("test"),
            timeout=work.timeout,
            thread_id=thread_id,
        )

        status = "awaiting_gate" if next_is_gate else "running"
        return {
            "test_output": text,
            "status": status,
            "attempts": bump_attempts(state, stage_id),
            **wt_updates,
            **sess,
            "timeline": [timeline_event(stage_id, {"status": status})],
        }

    return work_node(stage_id, test, services, kind="test")