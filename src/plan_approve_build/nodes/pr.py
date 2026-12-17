"""PR stage — the agent syncs the branch (rebase + target merge), the
pipeline opens the PR and verifies it is mergeable.

Round 1: the agent (sync + draft — no GitHub API, no push, no token) works in
the worktree: it REBASES the issue branch onto its CUT ref (the base branch —
where the issue branch was cut from, ``issue_start_ref``), resolving every
conflict, then MERGES ``origin/<target>`` (the PR's merge target) into it,
resolving every conflict; when any code changed it runs the FULL test suite.
It then drafts the PR body from the issue/plan/implement summary/diffstat/
evidence in its prompt. The NODE pushes the result, creates the PR via the
GitHub API (deterministic, auditable — the PR number/url come straight from
the response), and checks the PR's mergeability: a DIRTY PR resumes the SAME
session (the REDO_SYNC prompt) to fix what remains and republishes — bounded
by the round cap. At the cap the node escalates with the PR left OPEN (only a
user cancel closes it — the pipeline never deletes a PR on retry).

The divergence path (``state.conflict`` — the merge node found the PR dirty
or the merge failed): the SAME unified agent turn (REDO_SYNC — rebase onto the
cut ref, merge the target, test, resubmit the body) runs in the SAME session;
the node force-pushes the result (``--force-with-lease`` — the history may be
rewritten). A resolved divergence is NOT auto-merged: the gate re-approves it
and the merge retries.

CRASH RECOVERY: a worktree left MID-REBASE / MID-MERGE (the run died during
the agent's sync turn) skips the ff-only sync (it would fail against that
state) and the agent's prompt FINISHES the interrupted operation
(:data:`prompts.FINISH_INTERRUPTED`) before drafting the body.

Retry contract: a retry of the DRAFTING round resumes the session with the
short CONTINUE continuation carrying the feedback — the full PR template is
never re-injected (the session already carries the brief; consistent with
every other stage's resume model, and with an escalation `continue` after a
hard failure adopting the failed run's session). The REDO_SYNC /
FINISH_INTERRUPTED prompts are the exception by design: internal new-task
recovery prompts, sent in full on the pr session. One exception to the resume
model: an OPENCODE-class escalation (``error_class == "opencode"``) retries in
a NEW session — the escalation node drops the session — and a fresh session
with feedback gets it appended to the full template (the PR template has no
feedback variable).

Agents never hold git credentials: every network git operation (clone/fetch/
push) runs through PAB's one-shot authenticated URLs (nodes/agents.py), and
the PR itself is created through the GitHub API — the agent never sees the
token.

When the post-agent push fails AFTER the sync is committed in the worktree,
the escalation carries a resume point (``state.git_resume``): "continue"
re-runs ONLY the push (then publishes) — the agent is never re-run. When the
PR CREATION (the pipeline's GitHub call) fails, the same resume contract
applies to the create (``op: "create_pull"`` — the drafted body is recovered
from the agent's MCP signal).
"""

from __future__ import annotations

from langchain_core.runnables import RunnableLambda

from plan_approve_build.nodes import prompts
from plan_approve_build.nodes.agents import (
    _ensure_checkout_branch,
    _fetch_origin,
    _recover_signal,
    bump_attempts,
    detect_base_branch,
    ensure_worktree,
    issue_start_ref,
    permissions_for,
    push_branch,
    repo_dir,
    repo_name,
    run_stage_agent,
    sync_worktree,
    work_node,
)
from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.opencode.github import GitHubApiError
from plan_approve_build.pipeline_schema import WorkSettings
from plan_approve_build.state import MAX_ROUNDS, PipelineState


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
    mid-rebase / mid-merge: fail loudly (the push would publish a broken
    state) — the human resolves it (the same philosophy as the old
    rebase-failure abort: no silent recovery of a half-done operation)."""
    op = _git_op_in_progress(client, directory)
    if op:
        raise RuntimeError(
            f"the pr stage's agent ended its turn with the worktree still "
            f"MID-{op.upper()} — resolve it manually (git fetch && git status "
            f"in the worktree) before retrying"
        )


def _head_sha(client, directory: str) -> str:
    """The worktree's HEAD commit sha (the push-mode discriminator: HEAD
    moved during the agent's turn -> the history was rewritten -> the push
    must be a ``--force-with-lease``)."""
    code, out = client.run_shell_command("git rev-parse HEAD", cwd=directory)
    if code != 0:
        raise RuntimeError(f"git rev-parse HEAD failed (exit {code})")
    return (out or "").strip().split()[0] if (out or "").strip() else ""


def _repair_test_checkout(services, state: PipelineState) -> None:
    """Best-effort: bring the testing server's checkout back to the
    pushed branch. A rebase/merge REWRITES or extends the issue branch — the
    test worktree's checkout would otherwise diverge and fail the next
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
        # Target resolution (the PR BASE — what the PR merges into): the
        # issue's explicit selection wins, then the stage config (work.base),
        # then auto-detection (main/master). The CUT ref (the rebase source)
        # resolves separately, below — the two branches CAN differ.
        target = (
            (state.get("target_branch") or "").strip()
            or work.base
            or detect_base_branch(dev_client, repo_dir(services, "dev", state))
        )
        target_ref = f"origin/{target}"

        if state.get("conflict"):
            # DIVERGENCE RESOLUTION (the merge node bounced): the SAME unified
            # agent turn as round 1's retry — rebase onto the cut ref, merge
            # the target, test, resubmit the body. The force-push
            # (``--force-with-lease``) publishes whatever the worktree now
            # holds — a human's concurrent push still fails the lease check
            # loudly instead of being clobbered.
            _fetch_origin(dev_client, services, state, worktree)
            _ensure_checkout_branch(dev_client, worktree, branch)

            # PIPELINE-ONLY RETRY (git_resume marker): a previous attempt's
            # resolution is committed in the worktree — the force-push died.
            # Skip the agent entirely and re-push only (the force: the
            # history may be rewritten).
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

            # Both refs, FRESHLY resolved (the base ref is re-resolved every
            # run — never a stale round's names). A typo fails loudly here,
            # not as a GitHub 422 at PR creation.
            cut_ref = issue_start_ref(
                dev_client, services, state, repo_dir(services, "dev", state)
            )
            code, _ = dev_client.run_shell_command(
                f"git rev-parse --verify --quiet {target_ref}", cwd=worktree
            )
            if code != 0:
                raise RuntimeError(
                    f"target branch '{target}' not found on origin — check the "
                    "issue's target branch selection / the pr stage's work.base"
                )

            # The unified retry prompt — GIT language only (the agent has no
            # GitHub access and never learns a PR number). A worktree left
            # mid-rebase/mid-merge (the run died during the previous
            # resolution turn) FINISHES the interrupted operation instead.
            in_progress = _git_op_in_progress(dev_client, worktree)
            prompt = (
                prompts.FINISH_INTERRUPTED.format(operation=in_progress, target_ref=target_ref)
                if in_progress
                else prompts.render(
                    None, prompts.REDO_SYNC, base_ref=cut_ref, target_ref=target_ref
                )
            )
            # The resolution agent STILL reports through the signal bus (its
            # prompt says so) — the node waits for the report even though the
            # diverge path discards the text (the push publishes the work).
            _text, _signal, sess = run_stage_agent(
                state,
                services,
                role="dev",
                stage_id=stage_id,
                prompt=prompt,
                model=work.model,
                directory=worktree,
                permissions=permissions_for("pr"),
                thread_id=thread_id,
                run_id=run_id,
                kind="pr",
            )
            _assert_op_finished(dev_client, worktree)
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

        # Round 1: sync the branch (the agent) — the node pushes, opens the
        # PR, and verifies it is mergeable. CRASH RECOVERY FIRST: a worktree
        # left MID-REBASE / MID-MERGE (the run died during the sync turn)
        # must NOT see the ff-only sync — fetch only; the agent's prompt
        # FINISHES the interrupted operation.
        in_progress = _git_op_in_progress(dev_client, worktree)
        if in_progress:
            _fetch_origin(dev_client, services, state, worktree)
            _ensure_checkout_branch(dev_client, worktree, branch)
        else:
            # Fresh code first (a human may have pushed between nodes).
            sync_worktree(services, "dev", state, worktree, branch)

        # The CUT ref (the rebase source — issue_start_ref: base_branch ->
        # target_branch -> auto-detect) and the TARGET ref must both exist
        # before anything depends on them — a typo fails loudly here, not as
        # a GitHub 422 at PR creation.
        cut_ref = issue_start_ref(
            dev_client, services, state, repo_dir(services, "dev", state)
        )
        code, _ = dev_client.run_shell_command(
            f"git rev-parse --verify --quiet {target_ref}", cwd=worktree
        )
        if code != 0:
            raise RuntimeError(
                f"target branch '{target}' not found on origin — check the "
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
        head_sha = _head_sha(dev_client, worktree)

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
                    repo_name(state), title=title, head=branch, base=target, body=body or ""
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
                # The body the agent drafted (what GitHub shows — a fix round's
                # resubmission replaced it) — the panel renders it so the
                # description is visible without opening the PR.
                "pr_description": body or pull.get("body"),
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

        def publish(body: str, *, events: list[dict], sess: dict) -> dict:
            """Create (find-or-create) the PR, then VERIFY it is mergeable: a
            dirty PR resumes the SAME session (REDO_SYNC — git language, never
            a PR number) to fix what remains and republishes — bounded by the
            round cap. The PR is NEVER deleted on retry (only a user cancel
            closes it); at the cap the node escalates with the PR open. A
            non-dirty verdict (clean/unknown/settling) publishes as-is — the
            merge node re-checks at merge time regardless."""
            pull = open_pull(body)
            pr_number = pull.get("number")
            if not pr_number:
                raise RuntimeError(
                    f"GitHub accepted the PR creation but returned no number for "
                    f"{branch} — response: {str(pull)[:200]!r}"
                )
            mergeable = gh.mergeable_state(repo_name(state), pr_number)
            retries = 0
            while mergeable == "dirty":
                used = (state.get("attempts") or {}).get(stage_id, 0)
                if used + retries >= MAX_ROUNDS:
                    error = (
                        f"PR #{pr_number} is still not mergeable after "
                        f"{MAX_ROUNDS} attempt(s) — the branch still conflicts "
                        f"with {target}. The PR is left open; it is closed only "
                        "when the issue is cancelled."
                    )
                    return {
                        "pr_number": pr_number,
                        "pr_url": pull.get("html_url"),
                        "pr_description": pull.get("body") or body,
                        "pr_outcome": "created",
                        "status": "escalated",
                        "stage_error": {"node": stage_id, "error": error},
                        "escalation": {
                            "node": stage_id,
                            "reason": "pr_not_mergeable",
                            "error": error,
                            "pr": pr_number,
                        },
                        "attempts": bump_attempts(state, stage_id),
                        "git_resume": None,
                        **wt_updates,
                        **sess,
                        "timeline": [
                            *events,
                            timeline_event(
                                stage_id,
                                {"status": "escalated", "pr": pr_number, "error": error},
                            ),
                        ],
                    }
                retries += 1
                redo_prompt = prompts.render(
                    None, prompts.REDO_SYNC, base_ref=cut_ref, target_ref=target_ref
                )
                pre_sha = _head_sha(dev_client, worktree)
                # Carry the session across rounds (the node's result dict
                # merges it only at the END — the retry needs it NOW).
                live = {**state, **sess}
                body, _signal, sess = run_stage_agent(
                    live,
                    services,
                    role="dev",
                    stage_id=stage_id,
                    prompt=redo_prompt,
                    model=work.model,
                    directory=worktree,
                    permissions=permissions_for("pr"),
                    thread_id=thread_id,
                    run_id=run_id,
                    kind="pr",
                )
                _assert_op_finished(dev_client, worktree)
                post_sha = _head_sha(dev_client, worktree)
                push_branch(
                    services,
                    "dev",
                    live,
                    branch,
                    worktree,
                    force=post_sha != pre_sha,
                    resume={"stage": stage_id, "op": "push", "role": "dev"},
                )
                _repair_test_checkout(services, live)
                if body:
                    _update_pull_body(gh, live, pr_number, body)
                mergeable = gh.mergeable_state(repo_name(live), pr_number)
            return created_result(pull, body, events=events, sess=sess)

        def _update_pull_body(gh, state: PipelineState, pr_number: int, body: str) -> None:
            """Best-effort: publish the fix round's resubmitted body on the
            open PR (cosmetic — the mergeability verdict is what matters)."""
            try:
                gh.update_pull(repo_name(state), pr_number, body)
            except GitHubApiError:
                pass

        # PIPELINE-ONLY RETRY (git_resume markers): a previous attempt's agent
        # work is already done — the sync commits sit in the worktree (the
        # push died) or the PR was drafted but its creation failed. Retry ONLY
        # the failed op; the agent is never re-prompted.
        resume = state.get("git_resume")
        resume = resume if isinstance(resume, dict) else {}
        resume_events: list[dict] = []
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
            signal = _recover_signal(services, thread_id, stage_id)
            if signal is not None:
                return publish(str(signal.get("output") or ""), events=[], sess={})
            # Fallback contract: the draft is missing (the signal was never
            # made / cleared) — the agent's work can't be recovered. Run the
            # node normally (the session is recreated with the full template);
            # loud via the timeline, never a crash.
            resume_events.append(
                timeline_event(
                    stage_id,
                    {
                        "resumed_push": False,
                        "note": "agent draft lost — falling back to a full node run",
                    },
                )
            )
        elif resume.get("stage") == stage_id and resume.get("op") == "create_pull":
            signal = _recover_signal(services, thread_id, stage_id)
            if signal is not None:
                body = str(signal.get("output") or "")
                return publish(body, events=[], sess={})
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
            f"git diff --stat {target_ref}...HEAD", cwd=worktree
        )
        if diffstat_code != 0:
            diffstat = f"(diffstat unavailable: exit {diffstat_code})"

        verify_summary = (
            "CI passed" if state.get("verify_status") == "pass" else "see CI output"
        )
        findings = state.get("review_findings") or []
        review_summary = "clean" if not findings else f"{len(findings)} findings addressed"
        test_summary = "see test report" if state.get("test_output") else "not run"

        # A (re)created session has no history to lean on: when feedback is
        # set (an opencode-class escalation retry, a model change), the PR
        # template has NO feedback variable — append it so a FRESH session
        # still sees the guidance. A resumed session gets the CONTINUE
        # continuation instead (below), so the append only matters for fresh
        # sends. CRASH RECOVERY: a worktree left mid-rebase/mid-merge gets
        # the FINISH prompt instead of the template — the agent completes
        # the interrupted operation first (the template would re-brief a
        # rebase/merge that is ALREADY half-done in the worktree); a resumed
        # session gets it too (retry_prompt).
        if in_progress:
            prompt = prompts.FINISH_INTERRUPTED.format(
                operation=in_progress, target_ref=target_ref
            )
            retry_prompt = prompt
        else:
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
                base_ref=cut_ref,
                target_ref=target_ref,
            )
            prompt += prompts.feedback_section(state.get("feedback"), "feedback to address")
            # A retry RESUMES the session (it already carries the brief) —
            # only the feedback is new. A (re)created session still gets the
            # full prompt.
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
            thread_id=thread_id,
            run_id=run_id,
            kind="pr",
        )
        # The turn ended with a report but left the worktree mid-rebase /
        # mid-merge: fail loudly — the push would publish a broken state.
        _assert_op_finished(dev_client, worktree)
        # Push the sync result: force-with-lease when the agent rewrote or
        # extended the history (rebase/merge commits), a plain push otherwise.
        # The failure carries the resume point: "continue" retries ONLY the
        # push (then publishes) — the agent is never re-run.
        post_sha = _head_sha(dev_client, worktree)
        push_branch(
            services,
            "dev",
            state,
            branch,
            worktree,
            force=post_sha != head_sha,
            resume={"stage": stage_id, "op": "push", "role": "dev"},
        )
        if post_sha != head_sha:
            _repair_test_checkout(services, state)
        return publish(body, events=resume_events, sess=sess)

    return work_node(stage_id, pr, services, kind="pr")