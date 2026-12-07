"""IMPLEMENT stage — the agent implements the approved plan in the worktree.

Resumes its own session on retries (gate rejects, CI-red bounces, review
findings) with the feedback appended. The agent commits and pushes; it never
opens a PR (that's the pr stage).
"""

from __future__ import annotations

from langchain_core.runnables import RunnableLambda

from plan_approve_build.nodes import prompts
from plan_approve_build.nodes.agents import (
    bump_attempts,
    ensure_worktree,
    permissions_for,
    run_stage_agent,
    work_node,
)
from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.pipeline_schema import WorkSettings
from plan_approve_build.state import PipelineState


def make_implement_node(
    stage_id: str,
    services,
    work: WorkSettings,
    *,
    next_is_gate: bool,
) -> RunnableLambda:
    def implement(state: PipelineState, config: dict) -> dict:
        thread_id = (config or {}).get("configurable", {}).get("thread_id", "local")
        wt_updates = ensure_worktree(
            state,
            services,
            thread_id=thread_id,
            title=state.get("title", ""),
            issue=state.get("issue", ""),
        )
        worktree = wt_updates.get("worktree", state.get("worktree"))

        prompt = prompts.render(
            work.prompt,
            prompts.IMPLEMENT,
            issue=state.get("issue", ""),
            plan=state.get("plan", ""),
            branch=state.get("branch", ""),
            feedback_section=prompts.feedback_section(
                state.get("feedback"), "feedback to address"
            ),
        )
        _text, _outcome, sess = run_stage_agent(
            state,
            services,
            role="dev",
            stage_id=stage_id,
            prompt=prompt,
            model=work.model,
            directory=worktree,
            permissions=permissions_for("implement"),
            timeout=float(work.timeout) if work.timeout else None,
        )

        status = "awaiting_gate" if next_is_gate else "running"
        return {
            "feedback": None,
            "status": status,
            "attempts": bump_attempts(state, stage_id),
            **wt_updates,
            **sess,
            "timeline": [timeline_event(stage_id, {"status": status})],
        }

    return work_node(stage_id, implement)