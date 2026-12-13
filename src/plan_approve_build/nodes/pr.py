"""PR stage — the agent drafts the PR body; the pipeline opens the PR.

Round 1: the agent (draft-only — no GitHub API, no push, no token) writes the
PR body into its SUMMARY FILE (``.pab/<thread>/pr/output<n>.md`` — the node
polls for it as the completion signal and reads it back) from the
issue/plan/implement summary/diffstat/evidence in its prompt; the NODE creates
the PR via the GitHub API (deterministic, auditable — the PR number/url come
straight from the response). Round 2+ (merge conflicts — the merge node after
the pr gate found the PR dirty): the SAME session is resumed to resolve them
(the resolution notes go to the next attempt-numbered summary file) — PAB has
fetched, the agent merges and resolves LOCALLY (tests included), and the node
pushes. A resolved conflict is NOT auto-merged: the gate re-approves it and
the merge retries.

Retry contract: a retry of the DRAFTING round resumes the session with the
short CONTINUE continuation carrying the feedback — the full PR template is
never re-injected (the session already carries the brief; consistent with
every other stage's resume model, and with an escalation `continue` after a
hard failure adopting the failed run's session). The CONFLICT prompt is the
exception by design: an internal new-task recovery prompt, sent in full on
the pr session (its session always exists by then — conflicts only exist
after PR creation).

Agents never hold git credentials: every network git operation (clone/fetch/
push) runs through PAB's one-shot authenticated URLs (nodes/agents.py).

When the conflict-resolution push fails AFTER the agent committed the
resolution, the escalation carries a resume point (``state.git_resume``):
"continue" re-runs ONLY the push — the resolution agent is never re-run.

``work.prompt`` overrides the PR-DRAFTING prompt only — conflict resolution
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
    persist_summaries,
    push_branch,
    repo_dir,
    repo_name,
    run_stage_agent,
    summary_rel_path,
    sync_worktree,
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

        # The summary file's path (attempt-numbered): the DRAFTING round's PR
        # body AND the conflict round's resolution notes are written there (the
        # contract carries the path; the node polls for it as the completion
        # signal). Round 1 -> output1.md; a conflict rerun -> output2.md ...
        attempt = (state.get("attempts") or {}).get(stage_id, 0) + 1
        summary_path = summary_rel_path(thread_id, stage_id, attempt)

        dev_client = services.client_for("dev")
        # Target resolution: the issue's explicit selection wins, then the
        # stage config (work.base), then auto-detection (main/master).
        base = (
            (state.get("target_branch") or "").strip()
            or work.base
            or detect_base_branch(dev_client, repo_dir(services, "dev", state))
        )

        # Fresh code first (a human may have pushed between nodes); on the
        # conflict path this is also the fetch the agent's merge builds on.
        sync_worktree(services, "dev", state, worktree, branch)

        # The target must exist on origin before anything depends on it — a
        # typo fails loudly here, not as a GitHub 422 at PR creation.
        code, _ = dev_client.run_shell_command(
            f"git rev-parse --verify --quiet origin/{base}", cwd=worktree
        )
        if code != 0:
            raise RuntimeError(
                f"target branch '{base}' not found on origin — check the "
                "issue's target branch selection / the pr stage's work.base"
            )

        if state.get("conflict"):
            # PIPELINE-ONLY RETRY (git_resume marker): a previous attempt's
            # agent already merged, resolved, and COMMITTED the conflict
            # resolution locally — it died on PAB's push. Skip the CONFLICT
            # agent run entirely and re-push only (the resolution is in the
            # worktree's HEAD).
            resume = state.get("git_resume")
            resume = resume if isinstance(resume, dict) else {}
            if resume.get("stage") == stage_id and resume.get("op") == "push":
                push_branch(
                    services,
                    "dev",
                    state,
                    branch,
                    worktree,
                    resume={"stage": stage_id, "op": "push", "role": "dev"},
                )
                return {
                    "pr_outcome": "resolved",
                    "conflict": None,
                    "status": "running",
                    "attempts": bump_attempts(state, stage_id),
                    "git_resume": None,  # consumed on use
                    **wt_updates,
                    "timeline": [
                        timeline_event(
                            stage_id,
                            {"status": "running", "resolved": True, "resumed_push": True},
                        )
                    ],
                }
            # Round 2+: resolve the merge conflict in the SAME session —
            # locally (the base is already fetched); PAB pushes after (a
            # failed push carries the resume point: "continue" retries ONLY
            # the push, never re-runs the resolution agent).
            prompt = prompts.CONFLICT.format(
                issue=state.get("issue", ""),
                branch=branch,
                base=base,
            )
            # The resolution notes land in the summary file (informational —
            # the node's outcome is the resolved marker); the agent commits
            # it with the resolution, an uncommitted one is committed here
            # (the note rides the node's own timeline event).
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
                run_id=run_id,
                summary_path=summary_path,
                summary_commit=prompts.SUMMARY_COMMIT_OWN,
            )
            persist_delta = persist_summaries(
                services,
                "dev",
                state,
                worktree,
                [summary_path],
                thread_id=thread_id,
                stage_id=stage_id,
                branch=branch,
                push=False,  # the resume-marked push below publishes everything
            )
            push_branch(
                services,
                "dev",
                state,
                branch,
                worktree,
                resume={"stage": stage_id, "op": "push", "role": "dev"},
            )
            return {
                "pr_outcome": "resolved",
                "conflict": None,
                "status": "running",
                "attempts": bump_attempts(state, stage_id),
                "git_resume": None,  # consumed on use
                **wt_updates,
                **sess,
                "timeline": [
                    timeline_event(
                        stage_id,
                        {
                            "status": "running",
                            "resolved": True,
                            "summary": {"path": summary_path},
                            **persist_delta,
                        },
                    ),
                ],
            }

        # Round 1: draft the body (agent) — the node opens the PR. The github
        # client is resolved FIRST: without the config the stage fails loudly
        # (escalation) before anything else runs.
        gh = services.github_client()

        # Defensive push (normally a no-op: implement pushed, sync ff-only'd)
        # so the head branch exists on origin when the PR is created.
        push_branch(services, "dev", state, branch, worktree)

        diffstat_code, diffstat = dev_client.run_shell_command(
            f"git diff --stat {base}...HEAD", cwd=worktree
        )
        if diffstat_code != 0 and not base.startswith("origin/"):
            # The bare ref may not exist locally (an explicit target/base is
            # only guaranteed as origin/<ref> after the sync fetch).
            diffstat_code, diffstat = dev_client.run_shell_command(
                f"git diff --stat origin/{base}...HEAD", cwd=worktree
            )
        if diffstat_code != 0:
            diffstat = f"(diffstat unavailable: exit {diffstat_code})"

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
            implement_summary=state.get("implement_summary") or "(no implement summary)",
            diffstat=diffstat,
            verify_summary=verify_summary,
            review_summary=review_summary,
            test_summary=test_summary,
        )
        # A retry RESUMES the session (it already carries the brief) — only
        # the feedback is new. A (re)created session still gets the full prompt.
        retry_prompt = prompts.continue_prompt(
            "your pull-request body draft was sent back",
            prompts.feedback_section(state.get("feedback"), "feedback to address"),
        )
        # The drafted body IS the summary file's content: the agent writes it
        # there (and commits it); the node reads it back and posts it. An
        # uncommitted file is committed on the agent's behalf, then pushed
        # (best-effort) so the repo record carries it before the PR opens.
        body, _outcome, sess = run_stage_agent(
            state,
            services,
            role="dev",
            stage_id=stage_id,
            prompt=prompt,
            retry_prompt=retry_prompt,
            model=work.model,
            directory=worktree,
            permissions=permissions_for("pr"),
            timeout=work.timeout,
            thread_id=thread_id,
            run_id=run_id,
            summary_path=summary_path,
            summary_commit=prompts.SUMMARY_COMMIT_OWN,
        )
        persist_delta = persist_summaries(
            services,
            "dev",
            state,
            worktree,
            [summary_path],
            thread_id=thread_id,
            stage_id=stage_id,
            branch=branch,
        )

        title = (
            state.get("title")
            or (state.get("issue") or "").split("\n")[0].strip()
            or f"Issue {branch}"
        )
        # Crash recovery: a re-run may find the PR an earlier attempt already
        # opened (the node died before the number reached the state) — reuse
        # it instead of failing on GitHub's duplicate-PR 422.
        pull = gh.find_pull_by_branch(repo_name(state), branch) or gh.create_pull(
            repo_name(state), title=title, head=branch, base=base, body=body or ""
        )
        pr_number = pull.get("number")
        if not pr_number:
            raise RuntimeError(
                f"GitHub accepted the PR creation but returned no number for "
                f"{branch} — response: {str(pull)[:200]!r}"
            )
        status = "awaiting_gate" if next_is_gate else "running"
        return {
            "pr_number": pr_number,
            "pr_url": pull.get("html_url"),
            # The body the agent drafted in its summary file (what GitHub
            # shows) — the panel renders it so the description is visible
            # without opening the PR.
            "pr_description": pull.get("body") or body,
            "pr_outcome": "created",
            "status": status,
            "attempts": bump_attempts(state, stage_id),
            # Consumed on use (a stale marker naming this stage must not
            # linger past a successful run).
            "git_resume": None,
            **wt_updates,
            **sess,
            "timeline": [
                timeline_event(
                    stage_id,
                    {
                        "status": status,
                        "pr": pull.get("html_url"),
                        "summary": {"path": summary_path, "chars": len(body or "")},
                        **persist_delta,
                    },
                ),
            ],
        }

    return work_node(stage_id, pr, services, kind="pr")
