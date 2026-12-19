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

Both kinds report through the SAME tool (``pipeline_review_submit``: verdict
+ findings + report — one shared contract constant in the prompt template),
so the review node is kind-agnostic. An unusable report counts as findings
(the safe side — the loop bounces rather than shipping an unreviewed change).
Findings bounce back to the nearest preceding
implement stage (else the previous stage — a plan review sits after plan, so
its findings bounce to plan); findings beyond MAX_ROUNDS attempts escalate. A
clean review proceeds onward.
"""

from __future__ import annotations

from langchain_core.runnables import RunnableLambda

from plan_approve_build.nodes import prompts
from plan_approve_build.nodes.agents import (
    bump_attempts,
    ensure_worktree,
    permissions_for,
    prompt_branch_refs,
    run_parallel,
    run_stage_agent,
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

        # What is under review is derived from the TOPOLOGY (the compiler
        # resolved it from the stage list): the implement diff, or — when no
        # implement precedes — the plan's output (no diff to run; the plan
        # review still resolves the branch refs as CONTEXT).
        target = review_kind
        gate_feedback_section = prompts.feedback_section(
            state.get("gate_note"),
            "Human gate feedback — verify it is addressed",
        )
        if target == "diff":
            client = services.client_for("dev")
            # Review diffs against the PR TARGET — what the merge brings in (the
            # PR diff GitHub shows is target...HEAD). The target selection is
            # ALWAYS non-empty (normalized at provisioning) — no fallback.
            resolved = {**state, **(wt_updates or {})}
            target_branch = (resolved.get("target_branch") or "").strip()
            if not target_branch:
                raise RuntimeError(
                    "issue has no target branch — the review diff base cannot "
                    "resolve (the selections are normalized at provisioning)"
                )
            base = f"origin/{target_branch}"
            code, _ = client.run_shell_command(
                f"git rev-parse --verify --quiet {base}", cwd=worktree
            )
            if code != 0:
                raise RuntimeError(
                    f"target branch '{target_branch}' not found on origin — check the "
                    "issue's target branch selection"
                )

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
            # The branch refs are CONTEXT (the reviewer checks the plan
            # against the reality of the branches it lands between).
            refs = prompt_branch_refs(
                services.client_for("dev"), services, state, worktree, wt_updates
            )
            plan = (state.get("plan") or "").strip() or (
                "(no plan produced — the plan stage returned nothing)"
            )
            prompt = prompts.render(
                work.prompt,
                prompts.PLAN_REVIEW,
                issue=state.get("issue", ""),
                plan=plan,
                base_ref=refs["base_ref"],
                target_ref=refs["target_ref"],
                gate_feedback_section=gate_feedback_section,
            )
            retry_prompt = prompts.continue_prompt(
                "the plan was revised since your last round — re-review it",
                gate_feedback_section + f"\n<plan>\n{plan}\n</plan>\n",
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
                        thread_id=thread_id,
                        run_id=run_id,
                        kind="review",
                    )

                return fn

            tasks.append((session_key, make_fn()))

        results = run_parallel(tasks)

        sessions = dict(state.get("sessions") or {})
        all_findings: list[str] = []
        all_summaries: list[str] = []
        # Each reviewer resolves "auto" independently (truly simultaneous
        # probes may pick the same model — accepted race); the LAST
        # resolution's warning is what the state carries (same server, same
        # load — the notes are identical in practice). A non-auto model
        # omits the key (the field stays untouched).
        model_warning = None
        saw_model_warning = False
        for index, (_key, _fn), (_output, payload, updates) in zip(
            range(count), tasks, results
        ):
            sessions.update(updates.get("sessions") or {})
            if "model_warning" in updates:
                saw_model_warning = True
                model_warning = updates["model_warning"]
            verdict, findings = _review_verdict(payload)
            if verdict != "clean":
                all_findings.extend(f"[reviewer {index + 1}] {f}" for f in findings)
            summary = str(payload.get("output") or "").strip()
            if summary:
                # Single reviewer: the summary verbatim; parallel reviewers:
                # tagged like the findings (they're separate sessions).
                all_summaries.append(
                    f"[reviewer {index + 1}]\n{summary}" if count > 1 else summary
                )

        attempts = bump_attempts(state, stage_id)
        bounce_attempts = (state.get("attempts") or {}).get(bounce_target, 0)
        dirty = len(all_findings) > 0
        capped = dirty and bounce_attempts > max_rounds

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
        if saw_model_warning:
            # An auto resolution ran (the key is only ever set there): carry
            # the last reviewer's warning (None = healthy -> clears stale).
            updates_out["model_warning"] = model_warning
        if capped:
            updates_out["escalation"] = {
                "node": bounce_target,
                "reason": "review_findings",
                "count": len(all_findings),
            }
        return updates_out

    return work_node(stage_id, review, services, kind="review")


def _review_verdict(payload: dict) -> tuple[str, list[str]]:
    """The reviewer's reported verdict + findings (the ``review_submit`` tool's
    structured report — the machine-read parts arrive structured, never parsed
    out of prose).

    Safe-side normalization, mirroring the old text contract's behavior: an
    unusable verdict counts as ``findings`` (the loop bounces rather than
    shipping an unreviewed change), and a findings verdict with no items falls
    back to a snippet of the report — the loop still bounces, and the raw text
    still reaches the stage the items go to."""
    verdict = payload.get("verdict")
    findings = [
        f for f in (payload.get("findings") or []) if isinstance(f, str) and f.strip()
    ]
    report = str(payload.get("output") or "").strip()
    if verdict not in ("clean", "findings"):
        return "findings", findings or [f"(verdict missing) {report[:800]}"]
    if verdict == "findings" and not findings:
        return "findings", [report[:800] or "(no findings reported)"]
    return verdict, findings