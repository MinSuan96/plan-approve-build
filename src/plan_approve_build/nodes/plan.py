"""PLAN stage — the agent reads the repo and writes the plan.

Round 1 creates the stage's OpenCode session; gate rejects resume that SAME
session with a short continuation prompt carrying the note (the full brief is
already in the session — a retry never re-injects the template). The session
is read-only (no edits, no shell): planning reads code, it never changes it —
the ONE writable path is the summary file (``.pab/`` edit-allow), which the
pipeline commits on the agent's behalf (no shell to commit with).

The plan IS the summary file's content: the node polls for
``.pab/<thread>/plan/output<n>.md`` (the completion signal) and reads it back
as ``state.plan``.
"""

from __future__ import annotations

from langchain_core.runnables import RunnableLambda

from plan_approve_build.nodes.agents import (
    bump_attempts,
    ensure_worktree,
    permissions_for,
    persist_summaries,
    run_stage_agent,
    summary_rel_path,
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
        configurable = (config or {}).get("configurable", {})
        thread_id = configurable.get("thread_id", "local")
        # Aegra's run id (absent in bare/local invocations): the crash-
        # recovery discriminator for the agent stage (see run_stage_agent).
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
        # A retry RESUMES the session (it already carries the brief) — only
        # the note is new. A (re)created session still gets the full prompt.
        retry_prompt = prompts.continue_prompt(
            "your plan was sent back",
            prompts.feedback_section(
                state.get("feedback"), "feedback from the previous round"
            ),
        )
        # The summary file IS the plan: attempt-numbered path (computed
        # BEFORE the prompt — the contract carries it; the node polls it).
        attempt = (state.get("attempts") or {}).get(stage_id, 0) + 1
        summary_path = summary_rel_path(thread_id, stage_id, attempt)
        text, _outcome, sess = run_stage_agent(
            state,
            services,
            role="dev",
            stage_id=stage_id,
            prompt=prompt,
            retry_prompt=retry_prompt,
            model=work.model,
            directory=worktree,
            permissions=permissions_for("plan"),
            timeout=work.timeout,
            thread_id=thread_id,
            run_id=run_id,
            summary_path=summary_path,
            summary_commit=prompts.SUMMARY_COMMIT_PIPELINE,
        )
        # Phase-1 bookkeeping: the plan agent has no shell — the pipeline
        # commits its summary file and pushes it (best-effort). The notes ride
        # the node's OWN timeline event (the timeline stays curated).
        persist_delta = persist_summaries(
            services,
            "dev",
            state,
            worktree,
            [summary_path],
            thread_id=thread_id,
            stage_id=stage_id,
            branch=wt_updates.get("branch") or state.get("branch", ""),
        )

        rnd = state.get("round", 0) + 1
        status = "awaiting_gate" if next_is_gate else "running"
        return {
            "plan": text,
            "round": rnd,
            "feedback": None,
            "status": status,
            "attempts": bump_attempts(state, stage_id),
            **wt_updates,
            **sess,
            "timeline": [
                timeline_event(
                    stage_id,
                    {
                        "status": status,
                        "round": rnd,
                        "summary": {"path": summary_path, "chars": len(text)},
                        **persist_delta,
                    },
                ),
            ],
        }

    return work_node(stage_id, plan, services, kind="plan")