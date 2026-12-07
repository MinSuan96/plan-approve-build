"""TEST stage — an agent on the TESTING server boots the issue's branch.

The agent checks out the branch, boots the system (``work.command`` or its
own judgement from the repo), verifies it responds, and reports how to reach
it. The report lands in ``test_output``; the gate after this stage is where
the human tests it themselves. Smoke checks are a later phase.
"""

from __future__ import annotations

from langchain_core.runnables import RunnableLambda

from plan_approve_build.nodes import prompts
from plan_approve_build.nodes.agents import (
    bump_attempts,
    permissions_for,
    run_stage_agent,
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
        info = services.registry.get("test")
        directory = info.repo_directory or None

        command_section = ""
        if work.command:
            command_section = f"\n## Boot command\nRun: {work.command}\n"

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
            timeout=float(work.timeout or 600),
        )

        status = "awaiting_gate" if next_is_gate else "running"
        return {
            "test_output": text,
            "status": status,
            "attempts": bump_attempts(state, stage_id),
            **sess,
            "timeline": [timeline_event(stage_id, {"status": status})],
        }

    return work_node(stage_id, test)