"""PR stage — the agent syncs the branch, pushes it, and creates the PR;
the pipeline only records the result. The MERGE happens in the merge node
after the human gate approves (one of the pipeline's two remaining GitHub
API actions, alongside close-on-cancel in the escalation).

Round 1: the agent (tier-3 permissions) works in the worktree: it fetches
origin, REBASES the issue branch onto its CUT ref (the base branch — where
the issue branch was cut from, ``issue_start_ref``), resolving every
conflict, then MERGES ``origin/<target>`` (the PR's merge target) into it,
resolving every conflict; when any code changed it runs the FULL test suite.
It pushes the result to the issue branch (``--force-with-lease`` when the
rebase/merge rewrote its own history), then CREATES THE PR through the
GitHub CLI (``gh`` — it reads the server's GITHUB_TOKEN env; the agent never
sees the token) and reports the body + pr_number + pr_url through
``pr_submit``. If ``gh`` is unavailable, the agent decides: report through
the MCP error tool (escalate) or fall back to the REST API with curl.

The divergence path (``state.conflict`` — the merge node found the PR dirty
or the merge failed): the SAME unified agent turn (REDO_SYNC — rebase onto
the cut ref, merge the target, test, push) runs in the SAME session; the
agent pushes the result (``--force-with-lease`` — the history may be
rewritten). A resolved divergence is NOT auto-merged: the gate re-approves
it and the merge retries.

CRASH RECOVERY: a worktree left MID-REBASE / MID-MERGE (the run died during
the agent's sync turn) gets the agent's prompt FINISHING the interrupted
operation (:data:`prompts.FINISH_INTERRUPTED`) instead of the full template.

Retry contract: a retry of the drafting round resumes the session with the
short CONTINUE continuation carrying the feedback — the full PR template is
never re-injected (the session already carries the brief; consistent with
every other stage's resume model). The REDO_SYNC / FINISH_INTERRUPTED
prompts are the exception by design: internal new-task recovery prompts,
sent in full on the pr session. One exception to the resume model: an
OPENCODE-class escalation (``error_class == "opencode"``) retries in a NEW
session — the escalation node drops the session — and a fresh session with
feedback gets it appended to the full template (the PR template has no
feedback variable).

Agents hold NO credentials in command texts: git network ops authenticate
through the OpenCode servers' credential helper (the GITHUB_TOKEN server
env var), and ``gh`` reads the same env. A failed push or PR creation is
the AGENT's failure: it reports through the MCP error tool and the uniform
retry re-runs the whole node with the error as feedback (its committed work
survives in the worktree).
"""

from __future__ import annotations

from langchain_core.runnables import RunnableLambda

from plan_approve_build.nodes import prompts
from plan_approve_build.nodes.agents import (
    bump_attempts,
    ensure_worktree,
    issue_start_ref,
    permissions_for,
    repo_dir,
    repo_name,
    run_stage_agent,
    work_node,
)
from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.pipeline_schema import WorkSettings
from plan_approve_build.state import PipelineState


def _git_op_in_progress(client, directory: str) -> str | None:
    """Whether the worktree is MID-rebase or MID-merge (the run died during
    the agent's sync turn): ``"rebase"`` / ``"merge"`` / ``None``. The marker
    file's existence IS the state; ``git rev-parse --git-path`` resolves the
    right gitdir for linked worktrees (theirs has a ``.git`` FILE, not dir)."""
    for marker, name in (("rebase-merge", "rebase"), ("MERGE_HEAD", "merge")):
        code, out = client.run_shell_command(
            f'if [ -e "$(git rev-parse --git-path {marker})" ]; then printf yes; fi',
            cwd=directory,
        )
        if code == 0 and (out or "").strip() == "yes":
            return name
    return None


def _assert_op_finished(client, directory: str) -> None:
    """The agent's turn ended with a report but the worktree is STILL
    mid-rebase / mid-merge: fail loudly (the branch would carry a broken
    state) — the human resolves it (no silent recovery of a half-done
    operation)."""
    op = _git_op_in_progress(client, directory)
    if op:
        raise RuntimeError(
            f"the pr stage's agent ended its turn with the worktree still "
            f"MID-{op.upper()} — resolve it manually (git fetch && git status "
            f"in the worktree) before retrying"
        )


def make_pr_node(
    stage_id: str,
    services,
    work: WorkSettings,
    *,
    next_is_gate: bool,
) -> RunnableLambda:
    def pr(state: PipelineState, config: dict) -> dict:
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
        # The merged state: ensure_worktree's updates (the normalized branch
        # selections) may not be in `state` yet on this very run.
        resolved = {**state, **(wt_updates or {})}

        dev_client = services.client_for("dev")
        # The PR BASE — what the PR merges into: the issue's target branch
        # selection, ALWAYS non-empty (normalized at provisioning — no
        # fallback any more). The CUT ref (the rebase source — the base
        # branch) resolves separately, below; the two CAN differ.
        target = (resolved.get("target_branch") or "").strip()
        if not target:
            raise RuntimeError(
                "issue has no target branch — the pr stage cannot resolve the "
                "PR base (the selections are normalized at provisioning)"
            )
        target_ref = f"origin/{target}"

        if state.get("conflict"):
            # DIVERGENCE RESOLUTION (the merge node bounced): the SAME unified
            # agent turn as round 1's retry — rebase onto the cut ref, merge
            # the target, test, PUSH (``--force-with-lease`` when the history
            # was rewritten — the agent pushes its own resolution; the
            # pipeline never pushes here).
            cut_ref = issue_start_ref(
                dev_client, services, resolved, repo_dir(services, "dev", state)
            )
            feedback_section = prompts.feedback_section(
                state.get("feedback"), "feedback to address"
            )

            # The unified retry prompt — a worktree left mid-rebase/mid-merge
            # (the run died during the previous resolution turn) FINISHES the
            # interrupted operation instead.
            in_progress = _git_op_in_progress(dev_client, worktree)
            prompt = (
                prompts.FINISH_INTERRUPTED.format(
                    operation=in_progress,
                    target_ref=target_ref,
                    branch=branch,
                    feedback_section=feedback_section,
                )
                if in_progress
                else prompts.render(
                    None,
                    prompts.REDO_SYNC,
                    base_ref=cut_ref,
                    target_ref=target_ref,
                    branch=branch,
                    feedback_section=feedback_section,
                )
            )
            # The resolution agent STILL reports through the signal bus (its
            # prompt says so) — the node waits for the report even though the
            # diverge path discards the text (the agent's push publishes the
            # work before it reports).
            _text, _signal, sess = run_stage_agent(
                state,
                services,
                role="dev",
                stage_id=stage_id,
                prompt=prompt,
                model=work.model,
                directory=worktree,
                permissions=permissions_for("pr", branch),
                thread_id=thread_id,
                run_id=run_id,
                kind="pr",
            )
            _assert_op_finished(dev_client, worktree)
            return {
                "pr_outcome": "resolved",
                "conflict": None,
                "status": "running",
                "attempts": bump_attempts(state, stage_id),
                **wt_updates,
                **sess,
                "timeline": [
                    timeline_event(stage_id, {"status": "running", "resolved": True})
                ],
            }

        # Round 1: the agent syncs the branch, pushes, creates the PR, and
        # reports. The CUT ref (the rebase source — issue_start_ref: the
        # issue's base_branch, normalized) resolves locally (the agent fetches
        # before rebasing, so a stale local ref converges).
        in_progress = _git_op_in_progress(dev_client, worktree)
        cut_ref = issue_start_ref(
            dev_client, services, resolved, repo_dir(services, "dev", state)
        )
        title = (state.get("title") or "").strip()
        if not title:
            title = next(
                (line.strip() for line in (state.get("issue") or "").splitlines() if line.strip()),
                "",
            )

        verify_command = (state.get("verify_command") or "").strip()
        verify_exit = state.get("verify_exit")
        verify_detail = " — ".join(
            part
            for part in (verify_command, f"exit {verify_exit}" if verify_exit is not None else "")
            if part
        )
        verify_status = (state.get("verify_status") or "").strip()
        if verify_status == "pass":
            verify_summary = f"passed ({verify_detail})" if verify_detail else "passed"
        elif verify_status in ("fail", "fail_capped"):
            verify_summary = f"failed ({verify_detail})" if verify_detail else "failed"
        else:
            verify_summary = "not run"

        findings = state.get("review_findings") or []
        review_status = (state.get("review_status") or "").strip()
        if review_status == "clean":
            review_summary = "clean"
        elif findings or review_status in ("findings", "findings_capped"):
            review_summary = f"{len(findings)} findings reported" if findings else "findings reported"
        else:
            review_summary = "not run"

        test_status = (state.get("test_status") or "").strip()
        if test_status == "pass":
            test_summary = "passed"
        elif test_status in ("fail", "fail_capped"):
            test_summary = "failed"
        else:
            test_summary = "not run"

        feedback_section = prompts.feedback_section(
            state.get("feedback"), "feedback to address"
        )
        # Crash recovery finishes the interrupted operation; every other fresh
        # session receives the full template. Both paths carry feedback.
        if in_progress:
            prompt = prompts.FINISH_INTERRUPTED.format(
                operation=in_progress,
                target_ref=target_ref,
                branch=branch,
                feedback_section=feedback_section,
            )
            retry_prompt = prompt
        else:
            prompt = prompts.render(
                work.prompt,
                prompts.PR,
                issue=state.get("issue", ""),
                plan=state.get("plan", ""),
                implement_summary=state.get("implement_summary") or "(no implement summary)",
                title=title,
                verify_summary=verify_summary,
                review_summary=review_summary,
                test_summary=test_summary,
                base_ref=cut_ref,
                target_ref=target_ref,
                branch=branch,
                feedback_section=feedback_section,
            )
            retry_prompt = prompts.continue_prompt(
                "your pull-request was sent back",
                feedback_section,
            )
        body, signal, sess = run_stage_agent(
            state,
            services,
            role="dev",
            stage_id=stage_id,
            prompt=prompt,
            retry_prompt=retry_prompt,
            model=work.model,
            directory=worktree,
            permissions=permissions_for("pr", branch),
            thread_id=thread_id,
            run_id=run_id,
            kind="pr",
        )
        # The turn ended with a report but left the worktree mid-rebase /
        # mid-merge: fail loudly — the branch would carry a broken state.
        _assert_op_finished(dev_client, worktree)

        # The PR the agent created: its signal carries the number/url (the
        # agent created it through ``gh``); when the agent forgot to report
        # them, fall back to a branch lookup (GitHubClient stays in the
        # pipeline for the merge / close ops).
        pr_number = signal.get("pr_number")
        pr_url = signal.get("pr_url")
        if not pr_number:
            pull = services.github_client().find_pull_by_branch(repo_name(state), branch) or {}
            pr_number = pull.get("number")
            pr_url = pr_url or pull.get("html_url")
        if not pr_number:
            raise RuntimeError(
                f"the pr stage's agent completed without creating a PR for "
                f"{branch} (none is open for the branch either) — if gh was "
                f"unavailable the agent should have reported it through the "
                f"MCP error tool; retry the stage"
            )

        status = "awaiting_gate" if next_is_gate else "running"
        return {
            "pr_number": pr_number,
            "pr_url": pr_url,
            # The body the agent drafted (what GitHub shows — the PR was
            # created with it) — the panel renders it so the description is
            # visible without opening the PR.
            "pr_description": body or None,
            "pr_outcome": "created",
            "status": status,
            "attempts": bump_attempts(state, stage_id),
            **wt_updates,
            **sess,
            "timeline": [
                timeline_event(stage_id, {"status": status, "pr": pr_url}),
            ],
        }

    return work_node(stage_id, pr, services, kind="pr")