"""PLAN stage — the agent reads the repo and writes the plan.

Round 1 creates the stage's OpenCode session; gate rejects resume that SAME
session with the note appended (README: "retries resume the old session").
The session is read-only (no edits, no shell): planning reads code, it never
changes it.

An issue created WITHOUT a title gets one here: the issue's model generates
it from the description (best effort — on failure the run keeps the
first-line-of-the-issue fallbacks).
"""

from __future__ import annotations

from langchain_core.runnables import RunnableLambda

from plan_approve_build.nodes.agents import (
    bump_attempts,
    ensure_worktree,
    generate_title,
    permissions_for,
    run_stage_agent,
    sync_worktree,
    work_node,
)
from plan_approve_build.nodes import prompts
from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.pipeline_schema import WorkSettings
from plan_approve_build.state import PipelineState


def make_plan_node(
    stage_id: str,
    services,
    work: WorkSettings,
    *,
    next_is_gate: bool,
) -> RunnableLambda:
    """Build the plan-stage executor (wrapped so hard failures escalate)."""

    def plan(state: PipelineState, config: dict) -> dict:
        thread_id = (config or {}).get("configurable", {}).get("thread_id", "local")
        # No title given? The issue's model generates one from the description
        # (best effort — a failure leaves the first-line fallbacks in place).
        # Done BEFORE the worktree setup so the generated title feeds the
        # branch slug too. An existing title is never overwritten.
        title = (state.get("title") or "").strip()
        title_updates: dict = {}
        if not title:
            generated = generate_title(
                services,
                model=work.model,
                issue=state.get("issue", ""),
                thread_id=thread_id,
            )
            if generated:
                title = generated
                title_updates["title"] = generated
        wt_updates = ensure_worktree(
            state,
            services,
            role="dev",
            thread_id=thread_id,
            title=title,
            issue=state.get("issue", ""),
        )
        worktree = wt_updates.get("worktree", state.get("worktree"))
        # Fresh code first: a human may have pushed to the issue branch
        # between nodes (PAB fetches; the agent never touches the network).
        sync_worktree(
            services,
            "dev",
            state,
            worktree,
            wt_updates.get("branch") or state.get("branch", ""),
        )

        prompt = prompts.render(
            work.prompt,
            prompts.PLAN,
            issue=state.get("issue", ""),
            feedback_section=prompts.feedback_section(
                state.get("feedback"), "feedback from the previous round"
            ),
        )
        text, _outcome, sess = run_stage_agent(
            state,
            services,
            role="dev",
            stage_id=stage_id,
            prompt=prompt,
            model=work.model,
            directory=worktree,
            permissions=permissions_for("plan"),
            timeout=work.timeout,
            thread_id=thread_id,
        )

        rnd = state.get("round", 0) + 1
        status = "awaiting_gate" if next_is_gate else "running"
        return {
            "plan": text,
            "round": rnd,
            "feedback": None,
            "status": status,
            "attempts": bump_attempts(state, stage_id),
            **title_updates,
            **wt_updates,
            **sess,
            "timeline": [timeline_event(stage_id, {"status": status, "round": rnd})],
        }

    return work_node(stage_id, plan, services, kind="plan")