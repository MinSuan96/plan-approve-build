"""IMPLEMENT stage — the agent implements the approved plan in the worktree.

Resumes its own session on retries (gate rejects, CI-red bounces, review
findings) with a short continuation prompt carrying the feedback — the full
brief is already in the session, never re-injected. The agent commits; PAB
pushes — the agent never opens a PR (that's the pr stage).
"""

from __future__ import annotations

from langchain_core.runnables import RunnableLambda

from plan_approve_build.nodes import prompts
from plan_approve_build.nodes.agents import (
    bump_attempts,
    detect_base_branch,
    ensure_worktree,
    permissions_for,
    push_branch,
    repo_dir,
    run_stage_agent,
    sync_worktree,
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
        branch = wt_updates.get("branch") or state.get("branch", "")
        # Fresh code first: a human may have pushed to the issue branch
        # between nodes (PAB fetches; the agent never touches the network).
        sync_worktree(services, "dev", state, worktree, branch)

        prompt = prompts.render(
            work.prompt,
            prompts.IMPLEMENT,
            issue=state.get("issue", ""),
            plan=state.get("plan", ""),
            branch=branch,
            feedback_section=prompts.feedback_section(
                state.get("feedback"), "feedback to address"
            ),
        )
        # A retry RESUMES the session (it already carries the brief) — only
        # the feedback is new. A (re)created session still gets the full prompt.
        retry_prompt = prompts.continue_prompt(
            "your implementation was sent back",
            prompts.feedback_section(state.get("feedback"), "feedback to address"),
        )
        text, _outcome, sess = run_stage_agent(
            state,
            services,
            role="dev",
            stage_id=stage_id,
            prompt=prompt,
            retry_prompt=retry_prompt,
            model=work.model,
            directory=worktree,
            permissions=permissions_for("implement"),
            timeout=work.timeout,
            thread_id=thread_id,
            run_id=run_id,
        )

        # Artifact guard: the agent must have COMMITTED its work. A stalled
        # agent can "finish" with a sentence and zero changes — that sails
        # through CI and burns review rounds on an empty diff. Fail loudly
        # instead (stage_error escalation: switch model + continue, or cancel).
        client = services.client_for("dev")
        # The guard counts the agent's commits on top of the branch point:
        # the issue's explicit base (origin ref, validated at branch creation)
        # when set, else the auto-detected base.
        explicit_base = (state.get("base_branch") or "").strip()
        base = (
            f"origin/{explicit_base}"
            if explicit_base
            else detect_base_branch(client, repo_dir(services, "dev", state))
        )
        code, count_out = client.run_shell_command(
            f"git rev-list --count {base}..HEAD", cwd=worktree
        )
        try:
            commits = int((count_out or "").strip())
        except ValueError:
            commits = -1
        if code != 0 or commits <= 0:
            raise RuntimeError(
                "implement produced no commits on "
                f"{state.get('branch', '?')} (base {base}: "
                f"{(count_out or '').strip()[:120]!r}) — the agent made no "
                "changes; switch the model (Settings default, or the "
                "escalation dialog) and continue"
            )

        # PAB pushes the agent's commits (the agent never holds git
        # credentials — a failed push escalates like any hard failure).
        push_branch(services, "dev", state, branch, worktree)

        status = "awaiting_gate" if next_is_gate else "running"
        return {
            "feedback": None,
            "status": status,
            # The agent's final message — its summary of what changed (the
            # IMPLEMENT prompt asks for it); the panel renders it verbatim.
            "implement_summary": text,
            "attempts": bump_attempts(state, stage_id),
            **wt_updates,
            **sess,
            "timeline": [timeline_event(stage_id, {"status": status})],
        }

    return work_node(stage_id, implement, services, kind="implement")