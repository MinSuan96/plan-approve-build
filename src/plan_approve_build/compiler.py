"""Compile a PipelineConfig into a LangGraph StateGraph.

Topology rules (deliberately narrow):

- stages execute in order;
- a gate approves -> the next stage (or ``done`` when it was the last);
- a gate rejects -> the PREVIOUS stage with feedback (unlimited — manual
  rejects are human decisions and never auto-escalate);
- a RELEASE gate (``gate.release``) merges the PR via the compiler-internal
  ``merge`` node: ``merge`` -> done, ``merge_and_deploy`` -> the deploy stage;
- verify red / review findings / test failures bounce back to the implement
  stage (its old session + the error/findings/failed checks appended) up to
  ``MAX_ROUNDS``, then escalate;
- a merge conflict bounces to the pr stage (its session resolves conflicts,
  round-capped the same way), then escalate;
- a work node's hard failure escalates (``stage_error``) instead of crashing
  the run — "continue" retries exactly the triggering node;
- escalate -> the built-in ``escalated`` decision point: continue (back to
  the triggering node/gate), restart (first stage), cancel / done (END).

``services`` (OpenCode clients + GitHub config) is injected by the graph
factory; without it, work nodes fail per-thread at the escalation decision
point with an actionable message rather than crashing the run.
"""

from __future__ import annotations

from langgraph.graph import END, START, StateGraph

from plan_approve_build.nodes.done import make_done_node, make_escalated_node
from plan_approve_build.nodes.deploy import make_deploy_node
from plan_approve_build.nodes.escalation import make_escalation_node
from plan_approve_build.nodes.gate import make_gate_node
from plan_approve_build.nodes.implement import make_implement_node
from plan_approve_build.nodes.merge import make_merge_node
from plan_approve_build.nodes.plan import make_plan_node
from plan_approve_build.nodes.pr import make_pr_node
from plan_approve_build.nodes.review import make_review_node
from plan_approve_build.nodes.test import make_test_node
from plan_approve_build.nodes.verify import make_verify_node
from plan_approve_build.pipeline_schema import WORK_KINDS, PipelineConfig, StageConfig, WorkSettings
from plan_approve_build.state import MAX_ROUNDS, PipelineState


# -- routing helpers -------------------------------------------------------------


def _bounce_target(stages: list[StageConfig], index: int) -> str:
    """Where a failure or a gate reject bounces: the nearest preceding
    implement stage, else the previous stage, else the first. Used by the
    verify/review/test automatic loops AND the gate reject routing (README:
    the fix belongs in the code — re-reviewing unchanged code changes
    nothing)."""
    for i in range(index - 1, -1, -1):
        if stages[i].kind == "implement":
            return stages[i].id
    if index > 0:
        return stages[index - 1].id
    return stages[0].id


def _skip_target(stages: list[StageConfig], optional_index: int) -> str:
    """Where a gate's "skip" lands: past the optional stage AND the gates that
    review it (a gate corresponds to the node before it, so skipping a stage
    skips its gate too), on to the next work stage. E.g. gate2 -> skip test ->
    past test + gate3 -> pr. Only work stages can be optional (schema), so the
    scan stops at the next non-gate stage."""
    i = optional_index + 1
    while i < len(stages) and stages[i].kind == "gate":
        i += 1
    if i >= len(stages):
        # Nothing but gates after the optional stage — land on "done".
        return "done"
    return stages[i].id


def _find_pr_stage(stages: list[StageConfig], index: int) -> str:
    """The pr stage a release gate merges (nearest preceding pr stage)."""
    for i in range(index - 1, -1, -1):
        if stages[i].kind == "pr":
            return stages[i].id
    raise ValueError("a release gate must be preceded by a 'pr' stage")


def _find_verify_stage(stages: list[StageConfig], index: int) -> str | None:
    """The verify stage whose CI evidence feeds a test stage's prompt (the
    nearest preceding verify stage — its output is what ``verify_output``
    carries, and its store side item holds the FULL text). None when no verify
    precedes: a custom pipeline without CI — the test prompt then omits
    ``<ci_evidence>``."""
    for i in range(index - 1, -1, -1):
        if stages[i].kind == "verify":
            return stages[i].id
    return None


def _gate_router(reject_target: str, next_id: str, skip_target: str | None = None):
    """Normal gate: approve -> next, skip -> past the optional next stage (and
    its gate), escalate -> decision point, reject -> the bounce target
    (unlimited). The reject target is the gate's configured ``reject_target``
    or, unset, the nearest preceding implement stage (README: "disapproving at
    gate 2 goes back to implementation, not review"); the compiler falls back
    to the previous stage when no implement precedes the gate (gate 1 ->
    re-plan)."""

    def route(state: PipelineState) -> str:
        decision = state.get("gate")
        if decision is not None:
            action = decision.get("action")
            if action == "approve":
                return next_id
            if action == "skip" and skip_target:
                return skip_target
            if action == "escalate":
                return "escalated"
        return reject_target

    return route


def _release_gate_router(reject_target: str):
    """Release gate: merge / merge_and_deploy -> the merge node, escalate ->
    decision point, reject -> the bounce target (nearest preceding implement —
    the fix-and-reship loop; the old target, the pr stage, just re-found the
    existing PR and returned straight here)."""

    def route(state: PipelineState) -> str:
        decision = state.get("gate") or {}
        action = decision.get("action")
        if action in ("merge", "merge_and_deploy"):
            return "merge"
        if action == "escalate":
            return "escalated"
        return reject_target

    return route


def _merge_router(pr_stage_id: str, deploy_id: str):
    """After the merge node: merged -> deploy (merge_and_deploy) or done;
    conflict -> the pr stage (resolve in its session); capped -> escalated."""

    def route(state: PipelineState) -> str:
        if state.get("stage_error"):
            return "escalated"
        outcome = state.get("merge_outcome")
        if outcome == "merged":
            decision = state.get("gate") or {}
            return deploy_id if decision.get("action") == "merge_and_deploy" else "done"
        if outcome == "conflict_capped":
            return "escalated"
        return pr_stage_id  # "conflict"

    return route


def _pr_router(gate_id: str):
    """After the pr stage: BOTH a fresh PR and a conflict resolution go back to
    the gate — a resolved conflict is NOT auto-merged; the release gate
    re-approves it (merge / merge_and_deploy) before the merge node retries."""

    def route(state: PipelineState) -> str:
        if state.get("stage_error"):
            return "escalated"
        return gate_id

    return route


def _work_router(kind: str, next_id: str, bounce_target: str | None = None):
    """Work stages: hard failure -> escalated; verify/review/test add their
    loop markers (pass/clean -> next; fail/findings -> bounce or escalated
    when the node already recorded the cap)."""

    def route(state: PipelineState) -> str:
        if state.get("stage_error"):
            return "escalated"
        if kind == "verify":
            status = state.get("verify_status")
            if status == "pass":
                return next_id
            if status == "fail_capped":
                return "escalated"
            return bounce_target or next_id
        if kind == "review":
            status = state.get("review_status")
            if status == "clean":
                return next_id
            if status == "findings_capped":
                return "escalated"
            return bounce_target or next_id
        if kind == "test":
            status = state.get("test_status")
            if status == "pass":
                return next_id
            if status == "fail_capped":
                return "escalated"
            return bounce_target or next_id
        return next_id

    return route


def _escalation_router(stages: list[StageConfig]):
    """Routing after the escalation decision point: cancel / done -> END
    (terminal — done completes the pipeline, cancel soft-closes it),
    continue -> the TRIGGERING node (escalation.node) or the gate it came
    from, restart -> the first stage."""
    first = stages[0].id
    ids = {s.id for s in stages}

    def route(state: PipelineState) -> str:
        choice = state.get("escalation_choice")
        if choice in ("cancel", "done"):
            return END
        if choice == "continue":
            context = state.get("escalation") or {}
            for key in ("node", "gate", "previous"):
                target = context.get(key)
                if target in ids:
                    return target
            return first
        return first

    return route


# -- executor factory ----------------------------------------------------------------


def _executor_for(
    index: int,
    stage: StageConfig,
    stages: list[StageConfig],
    services,
    max_rounds: int,
):
    next_stage = stages[index + 1] if index + 1 < len(stages) else None
    next_is_gate = next_stage is not None and next_stage.kind == "gate"
    work = stage.work or WorkSettings()

    if stage.kind == "plan":
        return make_plan_node(stage.id, services, work, next_is_gate=next_is_gate)
    if stage.kind == "implement":
        return make_implement_node(stage.id, services, work, next_is_gate=next_is_gate)
    if stage.kind == "verify":
        return make_verify_node(
            stage.id, services, work,
            next_is_gate=next_is_gate,
            bounce_target=_bounce_target(stages, index),
            max_rounds=max_rounds,
        )
    if stage.kind == "review":
        # The review's subject follows the TOPOLOGY (the schema guarantees a
        # plan or implement precedes every review): an implement stage
        # precedes -> the implement diff (REVIEW); else the plan's output
        # (PLAN_REVIEW). A test stage before the review (the base flow:
        # implement -> verify -> test -> review) -> the test report rides
        # into the prompt as evidence.
        prior_kinds = [s.kind for s in stages[:index]]
        return make_review_node(
            stage.id, services, work,
            next_is_gate=next_is_gate,
            bounce_target=_bounce_target(stages, index),
            max_rounds=max_rounds,
            review_kind="diff" if "implement" in prior_kinds else "plan",
            test_evidence="test" in prior_kinds,
        )
    if stage.kind == "test":
        return make_test_node(
            stage.id, services, work,
            next_is_gate=next_is_gate,
            bounce_target=_bounce_target(stages, index),
            max_rounds=max_rounds,
            # The CI evidence the prompt carries resolves through THIS verify
            # stage's store side item (the state field is only a preview).
            verify_stage_id=_find_verify_stage(stages, index),
        )
    if stage.kind == "pr":
        return make_pr_node(stage.id, services, work, next_is_gate=next_is_gate)
    if stage.kind == "deploy":
        return make_deploy_node(stage.id, services, work, next_is_gate=next_is_gate)
    if stage.kind == "gate":
        previous = stages[index - 1].id if index > 0 else None
        # If the NEXT stage is optional, this gate offers "skip" (the payload
        # names it so the dashboard can label the button).
        next_stage = stages[index + 1] if index + 1 < len(stages) else None
        skip_stage = next_stage.id if (next_stage and next_stage.optional) else None
        # The stage a reject loops back to (configured target, else the
        # automatic bounce). The gate archives its output AT the reject, so the
        # node card is minimized before the rerun node starts.
        reject_target = (
            stage.gate.reject_target if stage.gate else None
        ) or _bounce_target(stages, index)
        target_stage = next((s for s in stages if s.id == reject_target), None)
        return make_gate_node(
            stage.id,
            stage.gate,
            previous,
            skip_stage=skip_stage,
            reject_target=reject_target,
            reject_target_kind=target_stage.kind if target_stage else None,
        )
    if stage.kind == "escalated":
        return make_escalated_node(services)
    raise ValueError(f"unhandled stage kind: {stage.kind}")  # pragma: no cover


# -- compiler ----------------------------------------------------------------------------


def compile_pipeline(config: PipelineConfig, checkpointer=None, services=None):
    stages = config.stages
    builder = StateGraph(PipelineState)
    # Config-level cap on automatic retry rounds (unset -> the built-in 3).
    max_rounds = config.max_rounds or MAX_ROUNDS

    # The release merge node exists when a release gate is present.
    release_index = next(
        (i for i, s in enumerate(stages) if s.kind == "gate" and s.gate and s.gate.release),
        None,
    )
    merge_pr_stage: str | None = None
    if release_index is not None:
        merge_pr_stage = _find_pr_stage(stages, release_index)
        builder.add_node("merge", make_merge_node(services, merge_pr_stage, max_rounds))

    for index, stage in enumerate(stages):
        builder.add_node(stage.id, _executor_for(index, stage, stages, services, max_rounds))
    builder.add_node("done", make_done_node(services))
    # The built-in "escalated" node is the escalation DECISION point (not
    # terminal): it interrupts, and the router below picks the target from
    # the applied choice. Its cancel branch cleans up the issue's worktrees.
    builder.add_node("escalated", make_escalation_node(stages[0].id, services))

    builder.add_edge(START, stages[0].id)

    for index, stage in enumerate(stages):
        next_stage = stages[index + 1] if index + 1 < len(stages) else None
        next_id = next_stage.id if next_stage is not None else "done"

        if stage.kind == "gate":
            # Reject loops back to the gate's configured reject_target, else
            # the nearest preceding implement stage (the fix belongs in the
            # code — README), else the previous stage (gate 1 -> re-plan). The
            # schema forbids a gate as the first stage, so a backward target
            # always exists.
            reject_target = (stage.gate.reject_target if stage.gate else None) or _bounce_target(
                stages, index
            )
            # A gate whose NEXT stage is optional offers "skip": jump past the
            # optional stage AND the gates that review it -> the next work
            # stage (e.g. gate2 -> skip test -> past test + gate3 -> pr).
            skip_target = (
                _skip_target(stages, index + 1)
                if next_stage is not None and next_stage.optional
                else None
            )
            if stage.gate and stage.gate.release:
                router = _release_gate_router(reject_target)
                targets = {reject_target: reject_target, "merge": "merge", "escalated": "escalated"}
            else:
                router = _gate_router(reject_target, next_id, skip_target)
                targets = {
                    reject_target: reject_target,
                    next_id: next_id,
                    "escalated": "escalated",
                }
                if skip_target:
                    targets[skip_target] = skip_target
            builder.add_conditional_edges(stage.id, router, targets)
        elif stage.kind == "escalated":
            # terminal: the escalated executor sets status; go straight to END
            builder.add_edge(stage.id, END)
        elif stage.kind == "pr" and merge_pr_stage == stage.id:
            # the release PR: a fresh PR AND a conflict resolution both go back
            # to the gate (a resolved conflict is re-approved, not auto-merged)
            router = _pr_router(next_id)
            builder.add_conditional_edges(
                stage.id, router, {next_id: next_id, "escalated": "escalated"}
            )
        elif stage.kind in WORK_KINDS:
            bounce = (
                _bounce_target(stages, index)
                if stage.kind in ("verify", "review", "test")
                else None
            )
            router = _work_router(stage.kind, next_id, bounce)
            targets = {next_id: next_id, "escalated": "escalated"}
            if bounce:
                targets[bounce] = bounce
            builder.add_conditional_edges(stage.id, router, targets)
        else:
            builder.add_edge(stage.id, next_id)

    # The merge node's outgoing edges (only when a release gate exists).
    if release_index is not None and merge_pr_stage is not None:
        deploy_stage = stages[release_index + 1]  # schema guarantees it's a deploy stage
        builder.add_conditional_edges(
            "merge",
            _merge_router(merge_pr_stage, deploy_stage.id),
            {
                deploy_stage.id: deploy_stage.id,
                "done": "done",
                merge_pr_stage: merge_pr_stage,
                "escalated": "escalated",
            },
        )

    builder.add_edge("done", END)
    escalation_targets = {s.id: s.id for s in stages}
    escalation_targets[END] = END
    builder.add_conditional_edges("escalated", _escalation_router(stages), escalation_targets)

    return builder.compile(checkpointer=checkpointer)