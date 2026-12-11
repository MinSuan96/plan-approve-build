"""REVIEW stage — N parallel READ-ONLY reviewer sessions, findings aggregated.

What the reviewers review is ``work.review_target``:

- ``"diff"`` (default): the implement stage's diff. The reviewers run
  ``git diff`` in the issue worktree themselves (the prompt tells them which
  command; the diff is NOT pasted into the prompt), so their sessions allow
  shell but deny edits.
- ``"plan"`` / ``"test"``: a stage's OUTPUT (the plan / the test report) —
  injected into the prompt (there is no diff to run); an empty or missing
  artifact is itself a finding.

Each reviewer must answer with the verdict contract (``VERDICT: clean`` /
``VERDICT: findings`` + tagged lines) — identical for both targets, so
``parse_review`` is target-agnostic; unparseable answers count as findings
(the safe side). Findings bounce back to the nearest preceding implement
stage (else the previous stage — a plan-review sits after plan, so its
findings bounce to plan), then escalate. A clean review proceeds onward.
"""

from __future__ import annotations

from langchain_core.runnables import RunnableLambda

from plan_approve_build.nodes import prompts
from plan_approve_build.nodes.agents import (
    bump_attempts,
    detect_base_branch,
    ensure_worktree,
    parse_review,
    permissions_for,
    repo_dir,
    run_parallel,
    run_stage_agent,
    sync_worktree,
    work_node,
)
from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.pipeline_schema import WorkSettings
from plan_approve_build.state import MAX_ROUNDS, PipelineState


def make_review_node(
    stage_id: str,
    services,
    work: WorkSettings,
    *,
    next_is_gate: bool,
    bounce_target: str,
    max_rounds: int = MAX_ROUNDS,
) -> RunnableLambda:
    def review(state: PipelineState, config: dict) -> dict:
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
        # Fresh code first: the reviewer diffs what origin now has (a human
        # may have pushed between nodes). Artifact reviews keep the sync too
        # (idempotent; sessions still run IN the worktree).
        sync_worktree(
            services,
            "dev",
            state,
            worktree,
            wt_updates.get("branch") or state.get("branch", ""),
        )

        # What is under review (work.review_target): the implement diff
        # (default) or a stage's output (plan / test report — injected into
        # the prompt; no diff to run, so no base resolution at all).
        target = work.review_target or "diff"
        gate_feedback_section = prompts.feedback_section(
            state.get("gate_note"),
            "Human gate feedback — verify it is addressed",
        )
        if target == "diff":
            client = services.client_for("dev")
            # Review diffs against the PR TARGET — what the merge brings in (the
            # PR diff GitHub shows is target...HEAD); auto-detect when the issue
            # didn't pick one.
            target_branch = (state.get("target_branch") or "").strip()
            if target_branch:
                base = f"origin/{target_branch}"
                code, _ = client.run_shell_command(
                    f"git rev-parse --verify --quiet {base}", cwd=worktree
                )
                if code != 0:
                    raise RuntimeError(
                        f"target branch '{target_branch}' not found on origin — check the "
                        "issue's target branch selection"
                    )
            else:
                base = detect_base_branch(client, repo_dir(services, "dev", state))

            prompt = prompts.render(
                work.prompt,
                prompts.REVIEW,
                issue=state.get("issue", ""),
                plan=state.get("plan", ""),
                branch=state.get("branch", ""),
                base=base,
                # The latest human gate-reject note (own channel — implement
                # consumes/clears ``feedback`` before review runs): the reviewers
                # check the concern is addressed in the diff, not just the plan.
                gate_feedback_section=gate_feedback_section,
            )
            # A retry RESUMES the reviewer sessions (they already carry the brief)
            # — what is new: the code moved since their last round (re-diff!) and
            # the human gate note, if any. A (re)created session gets the full prompt.
            retry_prompt = prompts.continue_prompt(
                f"the code changed since your last round — re-run "
                f"`git diff {base}...HEAD` and re-review",
                gate_feedback_section,
            )
        else:
            # Artifact target: the stage's OUTPUT is the review subject —
            # injected into the prompt (the diff target's retry says "re-run
            # git diff"; a resumed session here would otherwise re-review a
            # STALE artifact, so the continuation carries the CURRENT content).
            # An empty/missing artifact gets a placeholder the prompt turns
            # into a finding — the bounce re-runs the artifact's producer
            # (plan / test), which fills it; capped by max_rounds like every
            # loop.
            if target == "plan":
                artifact_label, artifact_tag = "plan", "plan"
                artifact = (state.get("plan") or "").strip() or (
                    "(no plan produced — the plan stage returned nothing)"
                )
            else:  # "test"
                artifact_label, artifact_tag = "test report", "test_report"
                artifact = (state.get("test_output") or "").strip() or (
                    "(no test report produced — the test stage returned nothing)"
                )
            prompt = prompts.render(
                work.prompt,
                prompts.REVIEW_ARTIFACT,
                issue=state.get("issue", ""),
                artifact_label=artifact_label,
                artifact_tag=artifact_tag,
                artifact=artifact,
                gate_feedback_section=gate_feedback_section,
            )
            retry_prompt = prompts.continue_prompt(
                f"the {artifact_label} was revised since your last round — "
                "re-review it",
                gate_feedback_section
                + f"\n<{artifact_tag}>\n{artifact}\n</{artifact_tag}>\n",
            )

        count = work.reviewers or 1
        tasks = []
        for i in range(count):
            session_key = f"{stage_id}:{i}"

            def make_fn(key: str = session_key) -> object:
                def fn():
                    return run_stage_agent(
                        state,
                        services,
                        role="dev",
                        stage_id=stage_id,
                        prompt=prompt,
                        retry_prompt=retry_prompt,
                        model=work.model,
                        directory=worktree,
                        permissions=permissions_for("review"),
                        session_key=key,
                        timeout=work.timeout,
                        thread_id=thread_id,
                        run_id=run_id,
                    )

                return fn

            tasks.append((session_key, make_fn()))

        results = run_parallel(tasks)

        sessions = dict(state.get("sessions") or {})
        all_findings: list[str] = []
        all_summaries: list[str] = []
        for index, (_key, _fn), (text, _outcome, updates) in zip(
            range(count), tasks, results
        ):
            sessions.update(updates.get("sessions") or {})
            verdict, findings, summary = parse_review(text)
            if verdict != "clean":
                all_findings.extend(f"[reviewer {index + 1}] {f}" for f in findings)
            if summary:
                # Single reviewer: the summary verbatim; parallel reviewers:
                # tagged like the findings (they're separate sessions).
                all_summaries.append(
                    f"[reviewer {index + 1}]\n{summary}" if count > 1 else summary
                )

        attempts = bump_attempts(state, stage_id)
        bounce_attempts = (state.get("attempts") or {}).get(bounce_target, 0)
        dirty = len(all_findings) > 0
        capped = dirty and bounce_attempts >= max_rounds

        if not dirty:
            review_status = "clean"
            feedback = None
            status = "awaiting_gate" if next_is_gate else "running"
        elif capped:
            review_status = "findings_capped"
            feedback = "Review findings:\n" + "\n".join(all_findings)
            status = "escalated"
        else:
            review_status = "findings"
            feedback = "Review findings:\n" + "\n".join(all_findings)
            status = "awaiting_gate" if next_is_gate else "running"

        updates_out: dict = {
            "review_status": review_status,
            "review_findings": all_findings,
            "review_summary": "\n\n".join(all_summaries) or None,
            "feedback": feedback,
            "status": status,
            "sessions": sessions,
            "attempts": attempts,
            **wt_updates,
            "timeline": [
                timeline_event(
                    stage_id,
                    {
                        "status": status,
                        "reviewers": count,
                        "findings": len(all_findings),
                        "target": target,
                    },
                )
            ],
        }
        if capped:
            updates_out["escalation"] = {
                "node": bounce_target,
                "reason": "review_findings",
                "count": len(all_findings),
            }
        return updates_out

    return work_node(stage_id, review, services, kind="review")