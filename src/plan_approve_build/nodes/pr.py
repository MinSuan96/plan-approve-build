"""PR stage — the agent drafts the PR body; the pipeline opens the PR.

Round 1: the agent (draft-only — no GitHub API, no push, no token) writes the
PR body from the issue/plan/implement summary/diffstat/evidence in its prompt;
the NODE creates the PR via the GitHub API (deterministic, auditable — the PR
number/url come straight from the response). Round 2+ (divergence — the merge
node found the PR dirty OR the target branch simply has new commits): the
PIPELINE rebases the branch onto ``origin/<target>`` itself — a clean rebase
needs NO agent (the node force-pushes the rewritten history); only a rebase
that hits CONFLICTS resumes the SAME session to resolve them (locally, tests
included), and the node force-pushes the resolution. A resolved divergence is
NOT auto-merged: the gate re-approves it and the merge retries.

Retry contract: a retry of the DRAFTING round resumes the session with the
short CONTINUE continuation carrying the feedback — the full PR template is
never re-injected (the session already carries the brief; consistent with
every other stage's resume model, and with an escalation `continue` after a
hard failure adopting the failed run's session). The REBASE prompt is the
exception by design: an internal new-task recovery prompt, sent in full on
the pr session (its session always exists by then — divergences only exist
after PR creation). One exception to the resume model: an OPENCODE-class
escalation (``error_class == "opencode"``) retries in a NEW session — the
escalation node drops the session — and a fresh session with feedback gets
it appended to the full template (the PR template has no feedback variable).

Agents never hold git credentials: every network git operation (clone/fetch/
push) runs through PAB's one-shot authenticated URLs (nodes/agents.py), and
the PR itself is created through the GitHub API — the agent never sees the
token.

When the divergence-resolution push fails AFTER the rebase/resolution is
committed in the worktree, the escalation carries a resume point
(``state.git_resume``): "continue" re-runs ONLY the force-push — the agent
(and the rebase itself) is never re-run. When the PR CREATION (the pipeline's
GitHub call) fails after the agent drafted the body, the same resume contract
applies to the create (``op: "create_pull"`` — the drafted body is recovered
from the agent's MCP signal).
"""

from __future__ import annotations

from langchain_core.runnables import RunnableLambda

from plan_approve_build.nodes import prompts
from plan_approve_build.nodes.agents import (
    _abort_in_progress_rebase,
    _ensure_checkout_branch,
    _fetch_origin,
    _recover_signal,
    _scrub,
    bump_attempts,
    detect_base_branch,
    ensure_worktree,
    permissions_for,
    push_branch,
    repo_dir,
    repo_name,
    run_stage_agent,
    sync_worktree,
    tail,
    work_node,
)
from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.opencode.github import GitHubApiError
from plan_approve_build.pipeline_schema import WorkSettings
from plan_approve_build.state import PipelineState


class PrCreateError(RuntimeError):
    """The PR creation (the pipeline's GitHub API call) failed AFTER the
    agent drafted the body — the work that is already done is the DRAFT, not
    a git state.

    Carries the ``resume`` payload (``{stage, op: "create_pull", role}``) so
    the escalation's "continue" retries ONLY the create — the drafted body is
    recovered from the agent's MCP signal, the agent is never re-prompted.
    Tagged ``error_class = "github"`` (a GitHub op failure, like the raw
    :class:`GitHubApiError`)."""

    error_class = "github"

    def __init__(self, message: str, resume: dict):
        super().__init__(message)
        self.resume = resume


def _is_rebase_conflict(output: str | None) -> bool:
    """Whether a failed ``git rebase`` hit merge conflicts (the worktree is
    mid-rebase — the agent's job) rather than failing for some other reason
    (the node aborts the rebase and fails loudly — no agent involved)."""
    hay = (output or "").lower()
    return "conflict" in hay or "could not apply" in hay


def _repair_test_checkout(services, state: PipelineState) -> None:
    """Best-effort: bring the testing server's checkout back to the
    force-pushed branch. A rebase REWRITES the issue branch — the test
    worktree's checkout would otherwise diverge and fail the next
    ``sync_worktree`` ff-only. Fetch + hard-reset to ``origin/<branch>``; no
    test worktree / any failure -> no-op (the test stage's own error paths
    remain the safety net)."""
    test_wt = (state.get("test_worktree") or "").strip()
    branch = (state.get("branch") or "").strip()
    if services is None or not test_wt or not branch:
        return
    try:
        client = services.client_for("test")
        _fetch_origin(client, services, state, test_wt)
        client.run_shell_command(f"git reset --hard origin/{branch}", cwd=test_wt)
    except Exception:  # noqa: BLE001 - best-effort by contract
        pass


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

        dev_client = services.client_for("dev")
        # Target resolution: the issue's explicit selection wins, then the
        # stage config (work.base), then auto-detection (main/master).
        base = (
            (state.get("target_branch") or "").strip()
            or work.base
            or detect_base_branch(dev_client, repo_dir(services, "dev", state))
        )

        if state.get("conflict"):
            # DIVERGENCE RESOLUTION (the rebase flow) — runs BEFORE the
            # ff-merge sync: a rebase REWRITES the branch history, and the
            # sync's ff-only merge against the pre-push origin/<branch> would
            # fail against the rewritten (unpushed) head. The fetch still
            # happens here (the rebase builds on the fresh origin refs), and
            # the force-push (``--force-with-lease``) publishes whatever the
            # worktree now holds — a human's concurrent push still fails the
            # lease check loudly instead of being clobbered.
            #
            # A PREVIOUS run's conflicting rebase may have died before
            # `rebase --continue`, leaving the worktree MID-REBASE (empty
            # `git branch --show-current`, checkout blocked) — abort it first
            # so the checkout postcondition below AND the fresh rebase run
            # from a clean state instead of wedging (best-effort: a no-op when
            # no rebase is in progress).
            _abort_in_progress_rebase(dev_client, worktree)
            _fetch_origin(dev_client, services, state, worktree)
            _ensure_checkout_branch(dev_client, worktree, branch)

            # PIPELINE-ONLY RETRY (git_resume marker): a previous attempt's
            # rebase (or the agent's conflict resolution on top of it) is
            # committed in the worktree — the force-push died. Skip the
            # rebase AND the agent entirely and re-push only (the force: the
            # history was rewritten).
            resume = state.get("git_resume")
            resume = resume if isinstance(resume, dict) else {}
            if resume.get("stage") == stage_id and resume.get("op") == "push":
                push_branch(
                    services,
                    "dev",
                    state,
                    branch,
                    worktree,
                    force=True,
                    resume={"stage": stage_id, "op": "push", "role": "dev"},
                )
                _repair_test_checkout(services, state)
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

            # The target must exist on origin before the rebase depends on it
            # — a typo fails loudly here, not as a GitHub 422 at PR creation.
            code, _ = dev_client.run_shell_command(
                f"git rev-parse --verify --quiet origin/{base}", cwd=worktree
            )
            if code != 0:
                raise RuntimeError(
                    f"target branch '{base}' not found on origin — check the "
                    "issue's target branch selection / the pr stage's work.base"
                )

            # The pipeline runs the rebase itself (deterministic): a CLEAN
            # rebase needs NO agent — force-push the rewritten history.
            code, out = dev_client.run_shell_command(
                f"git rebase origin/{base}", cwd=worktree
            )
            if code == 0:
                push_branch(
                    services,
                    "dev",
                    state,
                    branch,
                    worktree,
                    force=True,
                    resume={"stage": stage_id, "op": "push", "role": "dev"},
                )
                _repair_test_checkout(services, state)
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
                            {"status": "running", "resolved": True, "rebased": True},
                        )
                    ],
                }
            if _is_rebase_conflict(out):
                # MID-REBASE with conflicts: the pr session resolves them in
                # the SAME session (the worktree is mid-rebase); PAB
                # force-pushes after (a failed push carries the resume point:
                # "continue" retries ONLY the push, never re-runs the agent).
                prompt = prompts.REBASE.format(
                    issue=state.get("issue", ""),
                    branch=branch,
                    base=base,
                )
                # The resolution agent STILL reports through the signal bus
                # (its prompt says so) — the node waits for the report even
                # though the diverge path discards the text (the push
                # publishes the work).
                _text, _signal, sess = run_stage_agent(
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
                    kind="pr",
                )
                push_branch(
                    services,
                    "dev",
                    state,
                    branch,
                    worktree,
                    force=True,
                    resume={"stage": stage_id, "op": "push", "role": "dev"},
                )
                _repair_test_checkout(services, state)
                return {
                    "pr_outcome": "resolved",
                    "conflict": None,
                    "status": "running",
                    "attempts": bump_attempts(state, stage_id),
                    "git_resume": None,  # consumed on use
                    **wt_updates,
                    **sess,
                    "timeline": [
                        timeline_event(stage_id, {"status": "running", "resolved": True})
                    ],
                }
            # Any other failure: abort the rebase (leave the worktree clean)
            # and fail loudly — the agent hasn't run, so a full re-run is the
            # correct retry (no resume marker; same philosophy as the
            # round-1 defensive push).
            dev_client.run_shell_command("git rebase --abort", cwd=worktree)
            raise RuntimeError(
                f"git rebase onto origin/{base} failed (exit {code}): "
                f"{tail(_scrub(out, services), 300)}"
            )

        # Round 1: draft the body (agent) — the node opens the PR. Fresh code
        # first (a human may have pushed between nodes).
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

        # The github client is resolved FIRST: without the config the stage
        # fails loudly (escalation) before anything else runs.
        gh = services.github_client()
        title = (
            state.get("title")
            or (state.get("issue") or "").split("\n")[0].strip()
            or f"Issue {branch}"
        )

        def open_pull(body: str) -> dict:
            """Find-or-create the PR through the GitHub API. Crash recovery:
            a re-run may find the PR an earlier attempt already opened (the
            node died before the number reached the state) — reuse it instead
            of failing on GitHub's duplicate-PR 422. Either pipeline op
            failing wraps the error with the resume point: "continue"
            retries ONLY the create (the draft is recovered from the agent's
            signal, never re-prompted)."""
            try:
                return gh.find_pull_by_branch(repo_name(state), branch) or gh.create_pull(
                    repo_name(state), title=title, head=branch, base=base, body=body or ""
                )
            except GitHubApiError as exc:
                raise PrCreateError(
                    f"PR creation for {branch} failed: {exc}",
                    resume={"stage": stage_id, "op": "create_pull", "role": "dev"},
                ) from exc

        def created_result(pull: dict, body: str, *, events: list[dict], sess: dict) -> dict:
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
                # The body the agent drafted (what GitHub shows) — the panel
                # renders it so the description is visible without opening the PR.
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
                    *events,
                    timeline_event(stage_id, {"status": status, "pr": pull.get("html_url")}),
                ],
            }

        # PIPELINE-ONLY RETRY (create_pull marker): a previous attempt's agent
        # already drafted the body — its report is on file — and the PR
        # creation (the pipeline's GitHub call) failed. Skip the agent AND the
        # defensive push; retry ONLY the create.
        resume = state.get("git_resume")
        resume = resume if isinstance(resume, dict) else {}
        resume_events: list[dict] = []
        if resume.get("stage") == stage_id and resume.get("op") == "create_pull":
            signal = _recover_signal(services, thread_id, stage_id)
            if signal is not None:
                body = str(signal.get("output") or "")
                return created_result(open_pull(body), body, events=[], sess={})
            # Fallback contract: the draft is missing (the signal was never
            # made / cleared) — the agent's work can't be recovered. Run the
            # node normally (the session is recreated with the full template);
            # loud via the timeline, never a crash.
            resume_events.append(
                timeline_event(
                    stage_id,
                    {
                        "resumed_create": False,
                        "note": "agent draft lost — falling back to a full node run",
                    },
                )
            )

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
        # A (re)created session has no history to lean on: when feedback is
        # set (an opencode-class escalation retry, a model change), the PR
        # template has NO feedback variable — append it so a FRESH session
        # still sees the guidance. A resumed session gets the CONTINUE
        # continuation instead (below), so the append only matters for fresh
        # sends.
        prompt += prompts.feedback_section(state.get("feedback"), "feedback to address")
        # A retry RESUMES the session (it already carries the brief) — only
        # the feedback is new. A (re)created session still gets the full prompt.
        retry_prompt = prompts.continue_prompt(
            "your pull-request body draft was sent back",
            prompts.feedback_section(state.get("feedback"), "feedback to address"),
        )
        body, _signal, sess = run_stage_agent(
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
            kind="pr",
        )
        return created_result(
            open_pull(body), body, events=resume_events, sess=sess
        )

    return work_node(stage_id, pr, services, kind="pr")