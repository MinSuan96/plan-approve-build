"""REVIEW stage — N parallel READ-ONLY reviewer sessions, findings aggregated.

WHAT is reviewed is derived from the TOPOLOGY (the compiler passes
``review_kind`` — the review's question follows its subject):

- ``"diff"`` (an implement stage precedes): the implement stage's diff. The
  reviewers run ``git diff`` in the issue worktree themselves (the prompt
  tells them which command; the diff is NOT pasted into the prompt), so
  their sessions allow shell but deny edits. When a TEST stage ALSO precedes
  the review (the base flow: implement -> verify -> test -> review), the
  test report is injected into the prompt as evidence — the reviewers judge
  test quality and blind spots against it, never speculating without it.
- ``"plan"`` (no implement, a plan precedes): the plan stage's output —
  injected into the prompt (there is no diff to run); an empty or missing
  plan is itself a finding. PLAN_REVIEW asks whether the plan satisfies the
  issue; REVIEW asks whether the implementation followed the plan AND
  solves the issue.

Both kinds answer with the SAME verdict contract (``VERDICT: clean`` /
``VERDICT: findings`` + a ``# Feedback`` section — one shared template
constant) written into each reviewer's SUMMARY FILE (``.pab/<thread>/
<stage>/output<n>-<i>.md`` — the node polls for them; reviewers do NOT commit
(they share the worktree's git index), the pipeline commits every reviewer's
file once all finish), so ``parse_review`` is kind-agnostic; unparseable
answers count as findings (the safe side). Findings bounce back to the
nearest preceding implement stage (else the previous stage — a plan review
sits after plan, so its findings bounce to plan), then escalate. A clean
review proceeds onward.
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
    persist_summaries,
    repo_dir,
    run_parallel,
    run_stage_agent,
    summary_rel_path,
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
    review_kind: str,
    test_evidence: bool = False,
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
        # may have pushed between nodes). Plan reviews keep the sync too
        # (idempotent; sessions still run IN the worktree).
        sync_worktree(
            services,
            "dev",
            state,
            worktree,
            wt_updates.get("branch") or state.get("branch", ""),
        )

        # What is under review is derived from the TOPOLOGY (the compiler
        # resolved it from the stage list): the implement diff, or — when no
        # implement precedes — the plan's output (no diff to run, so no base
        # resolution at all).
        target = review_kind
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

            # Test evidence (the base flow reviews AFTER testing): the test
            # stage's report rides into the prompt as evidence about the
            # change — labeled as of its last run (the diff is what the
            # reviewer reviews). Empty when no test stage preceded the review
            # or the report is missing.
            test_evidence_section = ""
            if test_evidence:
                report = (state.get("test_output") or "").strip()
                if report:
                    test_evidence_section = (
                        "\n<test_report>\n" + report + "\n</test_report>\n"
                        "The report above is the test stage's evidence about "
                        "this change from its last run — the diff may have "
                        "moved since; the diff is what you review.\n"
                    )
            prompt = prompts.render(
                work.prompt,
                prompts.REVIEW,
                issue=state.get("issue", ""),
                plan=state.get("plan", ""),
                branch=state.get("branch", ""),
                base=base,
                test_evidence_section=test_evidence_section,
                # The latest human gate-reject note (own channel — implement
                # consumes/clears ``feedback`` before review runs): the reviewers
                # check the concern is addressed in the diff, not just the plan.
                gate_feedback_section=gate_feedback_section,
            )
            # A retry RESUMES the reviewer sessions (they already carry the brief)
            # — what is new: the code moved since their last round (re-diff!),
            # the human gate note (if any) and the test evidence (if any). A
            # (re)created session gets the full prompt.
            retry_prompt = prompts.continue_prompt(
                f"the code changed since your last round — re-run "
                f"`git diff {base}...HEAD` and re-review",
                gate_feedback_section + test_evidence_section,
            )
        else:
            # Plan review: the plan stage's OUTPUT is the review subject —
            # injected into the prompt (the diff review's retry says "re-run
            # git diff"; a resumed session here would otherwise re-review a
            # STALE plan, so the continuation carries the CURRENT content).
            # An empty/missing plan gets a placeholder the prompt turns
            # into a finding — the bounce re-runs the plan stage, which
            # fills it; capped by max_rounds like every loop.
            plan = (state.get("plan") or "").strip() or (
                "(no plan produced — the plan stage returned nothing)"
            )
            prompt = prompts.render(
                work.prompt,
                prompts.PLAN_REVIEW,
                issue=state.get("issue", ""),
                plan=plan,
                gate_feedback_section=gate_feedback_section,
            )
            retry_prompt = prompts.continue_prompt(
                "the plan was revised since your last round — re-review it",
                gate_feedback_section + f"\n<plan>\n{plan}\n</plan>\n",
            )

        # The reviewers' summary files — attempt-numbered, sub-keyed per
        # reviewer (parallel sessions share the stage's dir): the contract
        # carries each one's exact path; the node polls for them.
        attempt = (state.get("attempts") or {}).get(stage_id, 0) + 1
        summary_paths = [
            summary_rel_path(thread_id, stage_id, attempt, reviewer=i)
            for i in range(work.reviewers or 1)
        ]
        count = work.reviewers or 1
        tasks = []
        for i in range(count):
            session_key = f"{stage_id}:{i}"
            summary_path = summary_paths[i]

            def make_fn(key: str = session_key, spath: str = summary_path) -> object:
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
                        summary_path=spath,
                        summary_commit=prompts.SUMMARY_COMMIT_REVIEWERS,
                    )

                return fn

            tasks.append((session_key, make_fn()))

        results = run_parallel(tasks)

        sessions = dict(state.get("sessions") or {})
        all_findings: list[str] = []
        all_summaries: list[str] = []
        summary_infos: list[dict] = []
        for index, (_key, _fn), (text, _outcome, updates) in zip(
            range(count), tasks, results
        ):
            sessions.update(updates.get("sessions") or {})
            summary_infos.append(
                {"path": summary_paths[index], "chars": len(text or "")}
            )
            verdict, findings, summary = parse_review(text)
            if verdict != "clean":
                all_findings.extend(f"[reviewer {index + 1}] {f}" for f in findings)
            if summary:
                # Single reviewer: the summary verbatim; parallel reviewers:
                # tagged like the findings (they're separate sessions).
                all_summaries.append(
                    f"[reviewer {index + 1}]\n{summary}" if count > 1 else summary
                )

        # Phase-1 bookkeeping: reviewers do NOT commit (parallel sessions
        # share the worktree's git index) — the pipeline commits every
        # reviewer's file in one commit and pushes it (best-effort). The
        # notes ride the node's OWN timeline event.
        persist_delta = persist_summaries(
            services,
            "dev",
            state,
            worktree,
            summary_paths,
            thread_id=thread_id,
            stage_id=stage_id,
            branch=wt_updates.get("branch") or state.get("branch", ""),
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
                        "summaries": summary_infos,
                        **persist_delta,
                    },
                ),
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