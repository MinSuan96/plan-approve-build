"""IMPLEMENT stage — the agent implements the approved plan in the worktree.

Resumes its own session on retries (gate rejects, CI-red bounces, review
findings) with a short continuation prompt carrying the feedback — the full
brief is already in the session, never re-injected. The agent commits; PAB
pushes — the agent never opens a PR (that's the pr stage).

The stage output is the agent's SUMMARY FILE (``.pab/<thread>/implement/
output<n>.md``, committed by the agent, polled by the node) — read back as
``implement_summary``. The artifact guard EXCLUDES ``.pab/`` commits: summary
bookkeeping must never mask a stalled agent's empty diff.

When PAB's push fails AFTER the agent committed, the escalation carries a
resume point (``state.git_resume``): "continue" re-runs ONLY the push — the
agent's completed work is kept, never re-prompted (the summary file rides the
store-side tracking pointers, so the recovered text IS the file's content).
"""

from __future__ import annotations

from langchain_core.runnables import RunnableLambda

from plan_approve_build.nodes import prompts
from plan_approve_build.nodes.agents import (
    _recover_agent_text,
    bump_attempts,
    detect_base_branch,
    ensure_worktree,
    permissions_for,
    persist_summaries,
    push_branch,
    repo_dir,
    run_stage_agent,
    summary_rel_path,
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

        # PIPELINE-ONLY RETRY (git_resume marker): a previous attempt of THIS
        # node finished the agent's work — the commits are in the worktree —
        # and died on PAB's push. Skip sync + agent + artifact guard entirely
        # (the guard passed before the push failed; the push publishes exactly
        # the HEAD that passed) and re-run ONLY the git step.
        resume = state.get("git_resume")
        resume = resume if isinstance(resume, dict) else {}
        resume_events: list[dict] = []
        if resume.get("stage") == stage_id and resume.get("op") == "push":
            text = _recover_agent_text(services, thread_id, stage_id, role="dev", state=state)
            if text is not None:
                push_branch(
                    services,
                    "dev",
                    state,
                    branch,
                    worktree,
                    resume={"stage": stage_id, "op": "push", "role": "dev"},
                )
                status = "awaiting_gate" if next_is_gate else "running"
                return {
                    "feedback": None,
                    "status": status,
                    "implement_summary": text,
                    "attempts": bump_attempts(state, stage_id),
                    "git_resume": None,  # consumed on use
                    **wt_updates,
                    "timeline": [
                        timeline_event(stage_id, {"status": status, "resumed_push": True})
                    ],
                }
            # Fallback contract: the tracked session is gone (deleted
            # server-side) — the completed work can't be recovered. Run the
            # node normally (the agent session is recreated with the full
            # template); loud via the timeline, never a crash.
            resume_events.append(
                timeline_event(
                    stage_id,
                    {
                        "resumed_push": False,
                        "note": "agent session lost — falling back to a full node run",
                    },
                )
            )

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
        # The summary file IS the stage output: attempt-numbered path (the
        # contract carries it; the node polls for it as the completion signal).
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
            permissions=permissions_for("implement"),
            timeout=work.timeout,
            thread_id=thread_id,
            run_id=run_id,
            summary_path=summary_path,
            summary_commit=prompts.SUMMARY_COMMIT_OWN,
        )
        # Phase-1 bookkeeping: the agent commits its own summary file (the
        # contract); an uncommitted one is committed here on its behalf (the
        # note rides the node's own timeline event). No push — the node's
        # own guarded push below publishes everything.
        persist_delta = persist_summaries(
            services,
            "dev",
            state,
            worktree,
            [summary_path],
            thread_id=thread_id,
            stage_id=stage_id,
            branch=branch,
            push=False,
        )

        # Artifact guard: the agent must have COMMITTED its work. A stalled
        # agent can "finish" with a sentence and zero changes — that sails
        # through CI and burns review rounds on an empty diff. Fail loudly
        # instead (stage_error escalation: switch model + continue, or cancel).
        # The count EXCLUDES .pab/ — summary commits are pipeline bookkeeping;
        # they must never mask a stalled agent's empty diff.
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
            f"git rev-list --count {base}..HEAD -- . ':(exclude).pab'",
            cwd=worktree,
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
        # credentials — a failed push escalates like any hard failure, but
        # carries the resume point: "continue" retries ONLY this push).
        push_branch(
            services,
            "dev",
            state,
            branch,
            worktree,
            resume={"stage": stage_id, "op": "push", "role": "dev"},
        )

        status = "awaiting_gate" if next_is_gate else "running"
        return {
            "feedback": None,
            "status": status,
            # The summary file's content — the agent's summary of what changed
            # (the contract asks for it); the panel renders it verbatim.
            "implement_summary": text,
            "attempts": bump_attempts(state, stage_id),
            # Consumed on use (the fallback path above ran with a marker set).
            "git_resume": None,
            **wt_updates,
            **sess,
            "timeline": [
                *resume_events,
                timeline_event(
                    stage_id,
                    {
                        "status": status,
                        "summary": {"path": summary_path, "chars": len(text)},
                        **persist_delta,
                    },
                ),
            ],
        }

    return work_node(stage_id, implement, services, kind="implement")
