"""Compile a PipelineConfig into a LangGraph StateGraph.

Topology rules (deliberately narrow):

- stages execute in order;
- a gate approves -> the next stage (or ``done`` when it was the last);
- a gate rejects -> the node the human CHOSE with feedback (the decision
  carries the destination — every stage before the gate is a candidate;
  unlimited — manual rejects are human decisions and never auto-escalate);
- a gate that DIRECTLY FOLLOWS a pr stage (the pr gate) ALWAYS merges the PR
  on approve — via the compiler-internal ``merge`` node — then continues to
  the gate's next stage; a merge conflict bounces to the pr stage (its
  session resolves conflicts, attempt-capped), the gate re-approves, and the
  merge retries; beyond the cap it escalates;
- every DEPLOY stage is OPTIONAL: the gate before it offers ``skip``. At the
  pr gate skip enters the SAME merge node (the PR merges) and the merge router
  lands it past the deploy stage (merge, don't ship); at any other gate it
  jumps past the optional stage (and its gate);
- verify red / review findings / test failures bounce back to the implement
  stage (its old session + the error/findings/failed checks appended) through
  ``MAX_ROUNDS``; a failure beyond that cap escalates;
- a work node's hard failure escalates (``stage_error``) instead of crashing
  the run — "continue" retries exactly the triggering node;
- escalate -> the built-in ``escalated`` decision point: continue (the
  dashboard's retry; back to the triggering node/gate with attempts preserved),
  restart (first stage; the only attempt reset), cancel / done (END).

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
from plan_approve_build.nodes.timing import with_timing
from plan_approve_build.nodes.verify import make_verify_node
from plan_approve_build.pipeline_schema import WORK_KINDS, PipelineConfig, StageConfig, WorkSettings
from plan_approve_build.state import MAX_ROUNDS, PipelineState


# -- routing helpers -------------------------------------------------------------


def _bounce_target(stages: list[StageConfig], index: int) -> str:
    """Where a failure bounces: the nearest preceding implement stage, else
    the previous stage, else the first. Used by the verify/review/test
    AUTOMATIC loops only (README: the fix belongs in the code — re-reviewing
    unchanged code changes nothing). Gate rejects no longer route automatically:
    the human chooses the destination node at reject time."""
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
    past test + gate3 -> pr; gate3 -> skip deploy -> done. Only work stages
    can be skipped (schema — deploy stages are always skippable), so the scan
    stops at the next non-gate stage."""
    i = optional_index + 1
    while i < len(stages) and stages[i].kind == "gate":
        i += 1
    if i >= len(stages):
        # Nothing but gates after the optional stage — land on "done".
        return "done"
    return stages[i].id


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


def _gate_router(
    next_id: str,
    skip_target: str | None = None,
    approve_id: str | None = None,
    skip_id: str | None = None,
    fallback: str | None = None,
):
    """Normal gate: approve -> next (or ``approve_id`` — the pr gate routes
    approve into the merge node instead), skip -> past the optional next stage
    (and its gate), or ``skip_id`` when set (the pr gate routes skip into the
    merge node TOO — the PR merges; the merge router reads the recorded skip
    decision and lands it past the optional stage instead), escalate ->
    decision point, reject -> the node the human CHOSE (the decision's
    ``reject_target`` — the gate node validated it against the gate's
    preceding stages and recorded it; unlimited). ``fallback`` (the gate's
    previous stage) is a defensive last resort only — a recorded reject always
    carries a validated target; the schema forbids a first-stage gate, so a
    previous stage always exists."""

    def route(state: PipelineState) -> str:
        decision = state.get("gate")
        if decision is not None:
            action = decision.get("action")
            if action == "approve":
                return approve_id or next_id
            if action == "skip":
                if skip_id:
                    return skip_id
                if skip_target:
                    return skip_target
            if action == "escalate":
                return "escalated"
        # reject (or no recorded decision — defensive): the destination the
        # human chose, recorded in the decision.
        return (decision or {}).get("reject_target") or fallback

    return route


def _merge_router(pr_stage_id: str, next_id: str, skip_target: str | None = None):
    """After the merge node (the pr gate's merge step): merged -> the pr
    gate's next stage — UNLESS the gate's decision was a skip (recorded as
    ``gate.skip``), in which case the merge lands on ``skip_target`` instead
    (the optional stage is skipped: merge, don't ship); conflict -> the pr
    stage (its session resolves, then the gate RE-APPROVES before the merge
    retries); capped -> escalated; hard failure -> escalated."""

    def route(state: PipelineState) -> str:
        if state.get("stage_error"):
            return "escalated"
        outcome = state.get("merge_outcome")
        if outcome == "merged":
            decision = state.get("gate") or {}
            if skip_target and decision.get("action") == "skip" and decision.get("skip"):
                return skip_target
            return next_id
        if outcome == "conflict_capped":
            return "escalated"
        return pr_stage_id  # "conflict"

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


def _escalation_router(stages: list[StageConfig], merge_available: bool = False):
    """Routing after the escalation decision point: cancel / done -> END
    (terminal — done completes the pipeline, cancel soft-closes it),
    continue -> the TRIGGERING node (escalation.node) or the gate it came
    from, restart -> the first stage. ``merge_available``: when a pr gate
    exists, the compiler-internal ``merge`` node is a legal continue target —
    a failed MERGE op retries the merge itself (idempotent: the
    already-merged check leads), never the first stage."""
    first = stages[0].id
    ids = {s.id for s in stages}
    if merge_available:
        ids.add("merge")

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
        # If the NEXT stage is optional — or a DEPLOY stage (always optional) —
        # this gate offers "skip" (the payload names it so the dashboard can
        # label the button).
        next_stage = stages[index + 1] if index + 1 < len(stages) else None
        skip_stage = (
            next_stage.id
            if (next_stage and (next_stage.optional or next_stage.kind == "deploy"))
            else None
        )
        # A REJECT's destination is the human's decision: every stage BEFORE
        # the gate is a candidate (the pipeline is linear — a reject is a loop
        # back), the interrupt payload offers them, and the decision carries
        # the choice. The gate archives the CHOSEN target's output AT the
        # reject (so its node card is minimized before the rerun node starts) —
        # ``stage_kinds`` maps the target id to its kind for that.
        reject_targets = [s.id for s in stages[:index]]
        return make_gate_node(
            stage.id,
            stage.gate,
            previous,
            skip_stage=skip_stage,
            reject_targets=reject_targets,
            stage_kinds={s.id: s.kind for s in stages},
            services=services,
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
    # The resolved config's name — recorded in the state at the first run
    # (durable display identity even if the pin is edited later). Every node
    # is wrapped with the timing wrapper below, which writes it.
    config_name = getattr(config, "name", None)

    # The pr gate: the ONE gate that directly follows a pr stage (the schema
    # enforces at most one). Approving it ALWAYS merges the PR — the
    # compiler-internal merge node is wired after it, bound to that pr stage
    # (whose session resolves conflicts), then continues to the gate's next
    # stage. Deploy stages are separately ALWAYS optional: the gate before a
    # deploy offers "skip" (below) — at the pr gate skip enters the SAME merge
    # node (the PR merges) and the merge router lands it past the deploy stage
    # (merge, don't ship).
    merge_index = next(
        (
            i
            for i, s in enumerate(stages)
            if s.kind == "gate" and i > 0 and stages[i - 1].kind == "pr"
        ),
        None,
    )
    merge_pr_stage: str | None = None
    merge_skip_target: str | None = None
    if merge_index is not None:
        merge_pr_stage = stages[merge_index - 1].id
        # Where a SKIP at the pr gate lands AFTER the merge: the gate's skip
        # target (the deploy stage is skipped — merge, don't ship; "done" in
        # the base pipeline). None when the gate's next stage is not
        # skippable (no skip offered — e.g. the pr gate is the last stage).
        pr_gate_next = stages[merge_index + 1] if merge_index + 1 < len(stages) else None
        if pr_gate_next is not None and (
            pr_gate_next.optional or pr_gate_next.kind == "deploy"
        ):
            merge_skip_target = _skip_target(stages, merge_index + 1)
        builder.add_node(
            "merge",
            with_timing(
                "merge",
                make_merge_node(services, merge_pr_stage, max_rounds),
                config_name=config_name,
                services=services,
            ),
        )

    for index, stage in enumerate(stages):
        builder.add_node(
            stage.id,
            with_timing(
                stage.id,
                _executor_for(index, stage, stages, services, max_rounds),
                config_name=config_name,
                services=services,
            ),
        )
    builder.add_node(
        "done",
        with_timing(
            "done", make_done_node(services), config_name=config_name, services=services
        ),
    )
    # The built-in "escalated" node is the escalation DECISION point (not
    # terminal): it interrupts, and the router below picks the target from
    # the applied choice. Its cancel branch cleans up the issue's worktrees.
    # ``stage_kinds`` powers the opencode-error new-session policy: SHELL
    # stages (verify/deploy) stay on session reuse (their session is a command
    # host, not an agent), agent stages retry fresh.
    stage_kinds = {s.id: s.kind for s in stages}
    builder.add_node(
        "escalated",
        with_timing(
            "escalated",
            make_escalation_node(stages[0].id, services, stage_kinds),
            config_name=config_name,
            services=services,
        ),
    )

    builder.add_edge(START, stages[0].id)

    for index, stage in enumerate(stages):
        next_stage = stages[index + 1] if index + 1 < len(stages) else None
        next_id = next_stage.id if next_stage is not None else "done"

        if stage.kind == "gate":
            # A REJECT's destination is the human's decision: every stage
            # BEFORE the gate is a candidate (the pipeline is linear — a reject
            # is a loop back), the interrupt payload offers them, and the
            # router follows the choice the gate node recorded. The schema
            # forbids a gate as the first stage, so a candidate always exists.
            reject_targets = [s.id for s in stages[:index]]
            previous_id = stages[index - 1].id
            # A gate whose NEXT stage is optional — or a DEPLOY stage (always
            # optional) — offers "skip": jump past the optional stage AND the
            # gates that review it -> the next work stage (e.g. gate2 -> skip
            # test -> past test + gate3 -> pr). At the PR gate skip enters the
            # merge node instead (the PR merges; the merge router reads the
            # recorded skip decision and skips the deploy stage: merge, don't
            # ship).
            skip_target = (
                _skip_target(stages, index + 1)
                if next_stage is not None
                and (next_stage.optional or next_stage.kind == "deploy")
                else None
            )
            if index == merge_index:
                # The pr gate: approve AND skip both enter the merge node.
                # Approve merges then continues to the gate's next stage;
                # skip merges then lands on the skip target (the deploy is
                # skipped). Either way the gate ALWAYS merges.
                router = _gate_router(
                    next_id,
                    skip_target,
                    approve_id="merge",
                    skip_id="merge",
                    fallback=previous_id,
                )
                # No id collisions: the candidates all PRECEDE the gate, while
                # merge/escalated are compiler-internal and the next/skip
                # targets always FOLLOW it.
                targets = {sid: sid for sid in reject_targets}
                targets["merge"] = "merge"
                targets["escalated"] = "escalated"
            else:
                router = _gate_router(next_id, skip_target, fallback=previous_id)
                targets = {sid: sid for sid in reject_targets}
                targets[next_id] = next_id
                targets["escalated"] = "escalated"
                if skip_target:
                    targets[skip_target] = skip_target
            builder.add_conditional_edges(stage.id, router, targets)
        elif stage.kind == "escalated":
            # terminal: the escalated executor sets status; go straight to END
            builder.add_edge(stage.id, END)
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

    # The merge node's outgoing edges (only when a pr gate exists): merged ->
    # the pr gate's NEXT stage (the deploy stage in the base pipeline; "done"
    # when the gate was last) — or the gate's SKIP target when the decision was
    # a skip (the deploy stage is skipped: merge, don't ship); conflict -> the
    # pr stage (resolve in its session, then the gate re-approves); capped /
    # hard failure -> escalated.
    if merge_index is not None and merge_pr_stage is not None:
        gate_next = stages[merge_index + 1] if merge_index + 1 < len(stages) else None
        merge_next_id = gate_next.id if gate_next is not None else "done"
        merge_targets = {
            merge_next_id: merge_next_id,
            merge_pr_stage: merge_pr_stage,
            "escalated": "escalated",
        }
        if merge_skip_target:
            merge_targets[merge_skip_target] = merge_skip_target
        builder.add_conditional_edges(
            "merge",
            _merge_router(merge_pr_stage, merge_next_id, merge_skip_target),
            merge_targets,
        )

    builder.add_edge("done", END)
    escalation_targets = {s.id: s.id for s in stages}
    escalation_targets[END] = END
    if merge_index is not None:
        # A failed merge op retries the merge node itself (idempotent — the
        # already-merged check leads), not the first stage.
        escalation_targets["merge"] = "merge"
    builder.add_conditional_edges(
        "escalated",
        _escalation_router(stages, merge_index is not None),
        escalation_targets,
    )

    return builder.compile(checkpointer=checkpointer)