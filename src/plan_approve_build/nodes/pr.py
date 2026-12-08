"""PR stage — the agent creates the pull request; the pipeline merges it.

Round 1: the agent pushes the branch and opens the PR via the GitHub API
(token injected into the session environment — never in prompt text). The
node then finds the PR deterministically by branch (no parsing the agent's
prose). On gate-4 merge conflicts the SAME session is resumed to resolve
them (round 2+): merge the base in, fix conflicts, re-run tests, push.

``work.prompt`` overrides the PR-CREATION prompt only — conflict resolution
keeps the built-in CONFLICT template (it's an internal recovery prompt).
"""

from __future__ import annotations

from langchain_core.runnables import RunnableLambda

from plan_approve_build.nodes import prompts
from plan_approve_build.nodes.agents import (
    bump_attempts,
    detect_base_branch,
    ensure_worktree,
    permissions_for,
    repo_dir,
    repo_name,
    run_stage_agent,
    work_node,
)
from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.pipeline_schema import WorkSettings
from plan_approve_build.state import PipelineState


def make_pr_node(
    stage_id: str,
    services,
    work: WorkSettings,
    *,
    next_is_gate: bool,
) -> RunnableLambda:
    def pr(state: PipelineState, config: dict) -> dict:
        thread_id = (config or {}).get("configurable", {}).get("thread_id", "local")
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

        dev_client = services.client_for("dev")
        base = work.base or detect_base_branch(dev_client, repo_dir(services, "dev", state))

        if state.get("conflict"):
            # Round 2+: resolve the merge conflict in the SAME session.
            prompt = prompts.CONFLICT.format(
                issue=state.get("issue", ""),
                branch=branch,
                base=base,
            )
            _text, _outcome, sess = run_stage_agent(
                state,
                services,
                role="dev",
                stage_id=stage_id,
                prompt=prompt,
                model=work.model,
                directory=worktree,
                permissions=permissions_for("pr"),
                timeout=work.timeout,
                thread_id=thread_id,
            )
            return {
                "pr_outcome": "resolved",
                "conflict": None,
                "status": "running",
                "attempts": bump_attempts(state, stage_id),
                **wt_updates,
                **sess,
                "timeline": [timeline_event(stage_id, {"status": "running", "resolved": True})],
            }

        # Round 1: create the PR.
        gh = services.github_client()  # raises when unconfigured -> escalation

        verify_summary = (
            "CI passed" if state.get("verify_status") == "pass" else "see CI output"
        )
        findings = state.get("review_findings") or []
        review_summary = "clean" if not findings else f"{len(findings)} findings addressed"
        test_summary = "see test report" if state.get("test_output") else "not run"

        prompt = prompts.render(
            work.prompt,
            prompts.PR,
            issue=state.get("issue", ""),
            plan=state.get("plan", ""),
            branch=branch,
            base=base,
            owner=services.github.owner,
            repo=repo_name(state),
            verify_summary=verify_summary,
            review_summary=review_summary,
            test_summary=test_summary,
        )
        _text, _outcome, sess = run_stage_agent(
            state,
            services,
            role="dev",
            stage_id=stage_id,
            prompt=prompt,
            model=work.model,
            directory=worktree,
            permissions=permissions_for("pr"),
            env={"GITHUB_TOKEN": services.github.token},
            timeout=work.timeout,
            thread_id=thread_id,
        )

        pull = gh.find_pull_by_branch(repo_name(state), branch)
        if pull is None:
            raise RuntimeError(
                f"agent finished but no open PR found for branch {branch} — "
                f"did it create one?"
            )
        status = "awaiting_gate" if next_is_gate else "running"
        return {
            "pr_number": pull["number"],
            "pr_url": pull.get("html_url"),
            # The PR's body as created on GitHub (the agent wrote it) — the
            # panel renders it so the description is visible without opening
            # the PR.
            "pr_description": pull.get("body"),
            "pr_outcome": "created",
            "status": status,
            "attempts": bump_attempts(state, stage_id),
            **wt_updates,
            **sess,
            "timeline": [
                timeline_event(stage_id, {"status": status, "pr": pull.get("html_url")})
            ],
        }

    return work_node(stage_id, pr, services, kind="pr")