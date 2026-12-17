"""IMPLEMENT stage — the agent implements the approved plan in the worktree.

Resumes its own session on retries (gate rejects, CI-red bounces, review
findings) with a short continuation prompt carrying the feedback — the full
brief is already in the session, never re-injected. The agent commits AND
pushes its own work to the issue branch (tier-2 permissions: the issue
branch only, never the target); it never opens a PR (that's the pr stage).

A failed push is the agent's own failure: it reports through the MCP error
tool and the uniform retry re-runs the node with the error as feedback (the
committed work survives in the worktree either way).
"""

from __future__ import annotations

from langchain_core.runnables import RunnableLambda

from plan_approve_build.nodes import prompts
from plan_approve_build.nodes.agents import (
    bump_attempts,
    ensure_worktree,
    head_commit_url,
    permissions_for,
    prompt_branch_refs,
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

        client = services.client_for("dev")
        # The prompt's branch context + the artifact guard's branch point —
        # ONE resolution (ensure_worktree normalized the selections; the
        # selections are ALWAYS non-empty downstream).
        refs = prompt_branch_refs(client, services, state, worktree, wt_updates)
        base = refs["base_ref"]

        prompt = prompts.render(
            work.prompt,
            prompts.IMPLEMENT,
            issue=state.get("issue", ""),
            plan=state.get("plan", ""),
            branch=branch,
            base_ref=base,
            target_ref=refs["target_ref"],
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
        text, _signal, sess = run_stage_agent(
            state,
            services,
            role="dev",
            stage_id=stage_id,
            prompt=prompt,
            retry_prompt=retry_prompt,
            model=work.model,
            directory=worktree,
            permissions=permissions_for("implement", branch),
            thread_id=thread_id,
            run_id=run_id,
            kind="implement",
        )

        # Artifact guard: the agent must have COMMITTED its work. A stalled
        # agent can "finish" with a sentence and zero changes — that sails
        # through CI and burns review rounds on an empty diff. Fail loudly
        # instead (stage_error escalation: switch model + continue, or cancel).
        # The guard counts the agent's commits on top of the BRANCH POINT —
        # the SAME cut ref the prompt carried (resolved above via
        # prompt_branch_refs), so guard / cut / test-base all agree on the
        # branch point.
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

        # The AGENT pushed its own commits (tier-2 permissions: the issue
        # branch only) — a failed push is the agent's failure: it reports
        # through the MCP error tool and the uniform retry re-runs the node.

        # Display-only commit link (the pr stage's pr_url analogue): HEAD is
        # the commit to show.
        commit_url = head_commit_url(services, state, client, worktree)

        status = "awaiting_gate" if next_is_gate else "running"
        return {
            "feedback": None,
            "status": status,
            # The agent's REPORTED summary (its MCP signal — the implement
            # prompt asks for it); the panel renders it verbatim.
            "implement_summary": text,
            "implement_commit_url": commit_url,
            "attempts": bump_attempts(state, stage_id),
            **wt_updates,
            **sess,
            "timeline": [
                timeline_event(stage_id, {"status": status, "commit": commit_url}),
            ],
        }

    return work_node(stage_id, implement, services, kind="implement")
