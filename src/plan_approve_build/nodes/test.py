"""TEST stage — an agent on the TESTING server integration-tests the branch.

The agent works in the issue's OWN worktree on the testing server (created by
``ensure_worktree(role="test")`` — fetched from origin, already on the issue
branch), boots the system from it (repo override (Settings) -> ``work.command``
-> its own judgement), and tests the change as an INTEGRATION and REGRESSION
tester — the unit CI already ran in the verify stage (its command + exit code
ride the prompt as ``<ci_evidence>``: the gap audit's reference, not a verdict
to re-litigate).

It is also a TEST AUTHOR and COVERAGE AUDITOR: it runs the repo's ENTIRE
inherited live suite plus its diff-derived checklist against the booted
system, audits what the CI evidence would have silently missed (coverage
gaps on changed surfaces bounce to implement like any failure), and
commits every test worth keeping — PAB pushes those commits exactly like the
implement stage's (zero commits is a valid outcome; the next issue's testing
stage inherits the suite). New tests stay excluded from the unit suite — the
agent re-runs it once after committing to prove it.

It answers with the verdict contract (``VERDICT: pass`` / ``VERDICT: fail``
+ a ``# Feedback`` section carrying the error codes) written into its SUMMARY
FILE (``.pab/<thread>/<stage>/output<n>.md`` — the node polls for it as the
completion signal and reads it back); a failure bounces to the implement
stage with those items as feedback — up to MAX_ROUNDS, then escalate (reason
``test_failed``). The report lands in ``test_output``; the gate after this
stage is where the human reads the evidence. The test environment is
EPHEMERAL: the agent tears down everything it booted and commits everything
it wrote before reporting (the report carries the teardown confirmation) —
nothing is left running on the testing server.

When PAB's push fails AFTER the agent finished testing, the escalation
carries a resume point (``state.git_resume``): "continue" recovers the
agent's report and re-runs ONLY the push — the verdict routing is unchanged.
"""

from __future__ import annotations

from typing import Any

from langchain_core.runnables import RunnableLambda

from plan_approve_build.nodes import prompts
from plan_approve_build.nodes.agents import (
    _recover_agent_text,
    bump_attempts,
    detect_base_branch,
    ensure_worktree,
    load_full_output,
    parse_test,
    permissions_for,
    persist_summaries,
    push_branch,
    repo_command,
    repo_dir,
    run_stage_agent,
    summary_rel_path,
    sync_worktree,
    tail,
    work_node,
)
from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.pipeline_schema import WorkSettings
from plan_approve_build.state import MAX_ROUNDS, PipelineState

# Cap on the CI evidence the test prompt carries: the store's FULL CI output
# when the verify node's side item is available (the state field is only a
# short preview now), bounded so a runaway CI log can't bloat the prompt.
CI_EVIDENCE_MAX_CHARS = 20_000


def make_test_node(
    stage_id: str,
    services,
    work: WorkSettings,
    *,
    next_is_gate: bool,
    bounce_target: str,
    max_rounds: int = MAX_ROUNDS,
    # The verify stage whose CI evidence the prompt carries (compiler-resolved
    # from the topology): its store side item holds the FULL output the
    # evidence prefers; None (no preceding verify) keeps the state-tail path.
    verify_stage_id: str | None = None,
) -> RunnableLambda:
    def test(state: PipelineState, config: dict) -> dict:
        configurable = (config or {}).get("configurable", {})
        thread_id = configurable.get("thread_id", "local")
        # Aegra's run id (absent in bare/local invocations): the crash-
        # recovery discriminator for the agent stage (see run_stage_agent).
        run_id = configurable.get("run_id")
        wt_updates = ensure_worktree(
            state,
            services,
            role="test",
            thread_id=thread_id,
            title=state.get("title", ""),
            issue=state.get("issue", ""),
        )
        directory = wt_updates.get("test_worktree", state.get("test_worktree"))
        test_client = services.client_for("test")

        # PIPELINE-ONLY RETRY (git_resume marker): a previous attempt of THIS
        # node finished the agent's testing — its tests are committed in the
        # worktree — and died on PAB's push. Recover the agent's report and
        # re-run ONLY the git step (ahead-count + push); the verdict is parsed
        # from the recovered text, so the pass/fail/cap routing is unchanged.
        resume = state.get("git_resume")
        resume = resume if isinstance(resume, dict) else {}
        resume_events: list[dict] = []
        persist_delta: dict = {}
        summary_info: dict | None = None
        text: str | None = None
        sess: dict = {}
        if resume.get("stage") == stage_id and resume.get("op") == "push":
            text = _recover_agent_text(services, thread_id, stage_id, role="test", state=state)
            if text is None:
                # Fallback contract: the tracked session is gone (deleted
                # server-side) — the report can't be recovered. Run the node
                # normally (the agent session is recreated with the full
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
        if text is None:
            # Boot fresh code: a human may have pushed to the issue branch since
            # this worktree was checked out (PAB fetches; the agent never pulls).
            sync_worktree(
                services, "test", state, directory, state.get("branch", "")
            )

            # The diff base: where the issue branch was CUT from (what the change
            # touches) — the issue's explicit base (validated against origin, like
            # review's target), else auto-detected (main/master).
            base = (state.get("base_branch") or "").strip()
            if base:
                code, _ = test_client.run_shell_command(
                    f"git rev-parse --verify --quiet origin/{base}", cwd=directory
                )
                if code != 0:
                    raise RuntimeError(
                        f"base branch '{base}' not found on origin — check the "
                        "issue's base branch selection"
                    )
                base_ref = f"origin/{base}"
            else:
                base_ref = detect_base_branch(test_client, repo_dir(services, "test", state))

            # Boot command resolution: repo override (Settings) -> work.command
            # -> unset (the agent works it out from the repo).
            boot_command = repo_command(services, state, "test") or work.command
            command_section = ""
            if boot_command:
                command_section = f"\n<boot_command>\nRun: {boot_command}\n</boot_command>\n"

            prompt = prompts.render(
                work.prompt,
                prompts.TEST,
                issue=state.get("issue", ""),
                plan=state.get("plan", ""),
                implement_summary=state.get("implement_summary")
                or "(no implement summary)",
                branch=state.get("branch", ""),
                base=base_ref,
                command_section=command_section,
                ci_evidence_section=_ci_evidence_section(
                    state, services, thread_id, verify_stage_id
                ),
            )
            # A retry RESUMES the session (it already carries the brief) — what is
            # new: the implement stage fixed the code since the last round, and
            # the previous round's failed checks (still live in state; the rerun
            # archive clears them only in the RETURNED updates). A (re)created
            # session still gets the full prompt.
            prev_failures = state.get("test_findings") or []
            injected = ""
            if prev_failures:
                injected = (
                    "\n<previous_failures>\n"
                    + "\n".join(prev_failures)
                    + "\n</previous_failures>\n"
                )
            retry_prompt = prompts.continue_prompt(
                "the implement stage fixed the code since your last round — "
                "re-run the ENTIRE live suite and your checklist against the new "
                "head, and confirm each previous finding is addressed",
                injected,
            )
            # The summary file IS the report: attempt-numbered path (the
            # contract carries it; the node polls for it as the completion
            # signal). The agent commits it with its tests; an uncommitted
            # one is committed on its behalf below (push=False — the node's
            # ahead-count push publishes everything).
            attempt = (state.get("attempts") or {}).get(stage_id, 0) + 1
            summary_path = summary_rel_path(thread_id, stage_id, attempt)
            text, _outcome, sess = run_stage_agent(
                state,
                services,
                role="test",
                stage_id=stage_id,
                prompt=prompt,
                retry_prompt=retry_prompt,
                model=work.model,
                directory=directory,
                permissions=permissions_for("test"),
                timeout=work.timeout,
                thread_id=thread_id,
                run_id=run_id,
                summary_path=summary_path,
                summary_commit=prompts.SUMMARY_COMMIT_OWN,
            )
            persist_delta = persist_summaries(
                services,
                "test",
                state,
                directory,
                [summary_path],
                thread_id=thread_id,
                stage_id=stage_id,
                branch=state.get("branch", ""),
                push=False,
            )
            summary_info = {"path": summary_path, "chars": len(text or "")}

        # The test agent authors live tests and commits them (test files are
        # its to write — product code is not). PAB pushes those commits
        # exactly like the implement stage's: the branch is the shared
        # history the next round's worktrees sync from. Zero commits is a
        # valid outcome (a clean pass needs no new tests) — no artifact
        # guard here; an unparseable count falls through to the push, which
        # fails loudly if something is really wrong. A failed push carries
        # the resume point: "continue" retries ONLY this push.
        branch = state.get("branch", "")
        if branch:
            code, count_out = test_client.run_shell_command(
                f"git rev-list --count origin/{branch}..HEAD", cwd=directory
            )
            try:
                ahead = int((count_out or "").strip())
            except ValueError:
                ahead = 0
            if code != 0 or ahead > 0:
                push_branch(
                    services,
                    "test",
                    state,
                    branch,
                    directory,
                    resume={"stage": stage_id, "op": "push", "role": "test"},
                )

        verdict, findings, _summary = parse_test(text)
        attempts = bump_attempts(state, stage_id)
        bounce_attempts = (state.get("attempts") or {}).get(bounce_target, 0)
        capped = verdict == "fail" and bounce_attempts >= max_rounds

        status = "awaiting_gate" if next_is_gate else "running"
        # The summary pointer rides the timeline when THIS run polled the
        # file (the git_resume recovery path reads the previous run's — its
        # own delta keeps recording the resumed push instead).
        pass_delta: dict = {"status": status, "verdict": "pass", **persist_delta}
        fail_delta: dict = {
            "status": status,
            "verdict": "fail",
            "findings": len(findings),
            **persist_delta,
        }
        if summary_info:
            pass_delta["summary"] = summary_info
            fail_delta["summary"] = summary_info

        if verdict == "pass":
            return {
                "test_status": "pass",
                "test_findings": [],
                "test_output": text,
                "feedback": None,
                "status": status,
                "attempts": attempts,
                "git_resume": None,  # consumed on use
                **wt_updates,
                **sess,
                "timeline": [
                    *resume_events,
                    timeline_event(stage_id, pass_delta),
                ],
            }

        if capped:
            status = "escalated"
            fail_delta["status"] = status
        updates: dict = {
            "test_status": "fail_capped" if capped else "fail",
            "test_findings": findings,
            "test_output": text,
            # The bounce package: the failed checks WITH their error codes —
            # the implement stage fixes the code they name.
            "feedback": "Testing failed:\n" + "\n".join(findings),
            "status": status,
            "attempts": attempts,
            # Consumed on use (the fallback path above ran with a marker set).
            "git_resume": None,
            **wt_updates,
            **sess,
            "timeline": [
                *resume_events,
                timeline_event(stage_id, fail_delta),
            ],
        }
        if capped:
            updates["escalation"] = {
                "node": bounce_target,
                "reason": "test_failed",
                "count": len(findings),
            }
        return updates

    return work_node(stage_id, test, services, kind="test")


def _ci_evidence_section(
    state: PipelineState,
    services: Any = None,
    thread_id: str | None = None,
    verify_stage_id: str | None = None,
) -> str:
    """The verify stage's ACTUAL result as display-only context — what CI
    already covered, so the tester audits the gap (what only a running system
    proves, and what a green CI would silently miss) instead of re-litigating
    CI. Omitted when no CI ran (a custom pipeline without a verify stage);
    the verify node owns the CI verdict — nothing here judges it (the test
    agent's own unit-suite run only proves its committed tests stayed
    excluded — not a re-judgement).

    The evidence text PREFERS the store's FULL output (the verify node writes
    it as a side item; the state field is only a short preview now), capped
    for the prompt — falling back to the state tail when the side item is
    missing (no store, write failed, custom stage id), so the checkpoint
    stays small without silently degrading the evidence."""
    command = (state.get("verify_command") or "").strip()
    output = (state.get("verify_output") or "").strip()
    exit_code = state.get("verify_exit")
    status = (state.get("verify_status") or "").strip()
    if not (command or output or status):
        return ""
    full = load_full_output(services, thread_id, verify_stage_id)
    if full and full.strip():
        output = tail(full.strip(), CI_EVIDENCE_MAX_CHARS)
    result = f"exit {exit_code}" if exit_code is not None else (status or "unknown")
    lines = [
        "CI (already run by the verify stage):",
        f"{command or 'unknown command'} — {result}",
    ]
    if output:
        lines.append(output)
    return "\n<ci_evidence>\n" + "\n".join(lines) + "\n</ci_evidence>\n"
