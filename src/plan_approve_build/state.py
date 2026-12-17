"""Pipeline state schema.

Kept deliberately stage-oriented so the dashboard can render stage progress
without a schema change: node names map 1:1 to pipeline stages and every gate
interrupt carries its own payload.

OpenCode integration adds: per-stage session ids (round-1 session, resumed on
every retry), per-stage attempt counters (the automatic-loop cap), the issue
branch/worktree, stage outputs (CI, findings, PR, deploy), and the routing
markers the compiler's conditional edges read (verify/review/test status, pr
outcome, merge outcome, stage errors).
"""

from __future__ import annotations

from operator import add
from typing import Annotated, Any, Literal, NotRequired, TypedDict

# Hard cap on automatic retry rounds before escalation (README: loops capped
# at 3): a work stage runs at most MAX_ROUNDS times (initial run + retries);
# a failure beyond the cap escalates instead of bouncing again.
MAX_ROUNDS = 3


class GateDecision(TypedDict):
    """A gate answer. Reject requires a note — "no 'no' without a note".
    Escalate hands the issue to the escalation decision point (no note
    required); manual rejects are unlimited and never auto-escalate.

    ``skip`` is offered when the gate's next stage is optional — or a deploy
    stage (always optional): skipping jumps past it. At the pr gate skip
    MERGES the PR and skips the deploy stage (merge, don't ship). A gate that
    directly follows a pr stage merges the PR on approve (the compiler's merge
    node); the old two-action ship-gate values ``merge`` /
    ``merge_and_deploy`` are gone — stale checkpoints may still hold them
    (they render as history and resume as approve aliases)."""

    action: Literal["approve", "reject", "escalate", "skip"]
    note: str | None
    # For a "skip" decision: the id of the optional stage that was skipped
    # (the dashboard renders it as "approve and skip <stage>" — a skip IS an
    # approval that jumps past the optional stage and its gate).
    skip: NotRequired[str]


class TimelineEvent(TypedDict):
    """One row of run activity, persisted in the checkpoint so history
    survives page reloads and includes the very first run (not just the
    streams observed by a browser)."""

    node: str  # stage id that produced it
    at: str  # ISO-8601 UTC timestamp
    delta: dict[str, Any]  # curated output: status / gate decision / results


class PipelineState(TypedDict, total=False):
    issue: str  # the issue text, set at thread start
    title: str  # human-readable title for lists/headers (optional; falls back to issue's first line)
    repo: str | None  # the issue's repo: workspace-relative path, picked on the new-issue page
    plan: str  # plan-stage output (agent-written)
    test_output: str  # test-stage report: verdict, checklist, advisory CI gaps, committed tests, teardown
    verify_output: str  # latest CI output (evidence for the PR)
    verify_command: str | None  # the CI command verify ran (panel evidence)
    verify_exit: int | None  # the CI command's exit code (the test stage shows
    # it as its gap-audit reference — its own unit-suite run only proves its
    # committed tests stayed excluded, never to re-judge CI)
    implement_summary: str | None  # implement stage's final agent message (what changed)
    # GitHub URL of the HEAD commit the implement stage pushed (the panel's
    # commit link — the pr stage's pr_url analogue). Display-only metadata:
    # None when GitHub is unconfigured or the sha is unavailable — never fatal.
    implement_commit_url: str | None
    review_summary: str | None  # reviewers' summary prose (verdict contract + summary)
    review_findings: list[str]  # aggregated reviewer findings (empty = clean)
    pr_number: int | None  # GitHub PR number (pr stage)
    pr_url: str | None  # GitHub PR URL
    pr_description: str | None  # the PR's body (markdown) as created on GitHub
    deploy_output: str | None  # deploy-stage command output
    deploy_command: str | None  # the deploy command that ran (panel evidence)
    # Per-stage output history: stage_id -> [{"at": iso, "run": int,
    # "output": str, "chars": int, "truncated": bool}, ...] (newest last).
    # ``output`` is an inline PREVIEW; the run's FULL text lives in the store
    # side item ``<stage_id>#<run>`` (``run`` = the attempt count that
    # produced it), which the dashboard lazy-loads per entry. A RERUN archives
    # the stage's CURRENT output here (and clears the live field) the moment
    # the rerun starts, so the node card minimizes the old output immediately
    # — it never lingers as the live output until the new run lands. Bounded
    # per entry (preview) and per stage (capped) so checkpoints stay lean.
    stage_history: dict[str, list[dict]]
    gate: GateDecision | None  # last gate decision
    feedback: str | None  # note/error/findings fed into the next work stage
    # The latest human gate-REJECT note, on its own channel: ``feedback`` is
    # consumed (and cleared) by the implement stage before review runs, so the
    # REVIEW stage reads THIS to check the human's concern is addressed. Set on
    # any gate reject; cleared on the next gate approve/skip (kept on
    # escalate), so it never leaks stale into later stages.
    gate_note: str | None
    # Command override for the next verify/deploy run: the escalation card's
    # "command for the retry" (shell-stage escalations) — set by the escalate
    # node's ``continue`` decision, consumed (cleared) by the shell stage that
    # runs it. A shell failure leaves it set so a later retry without a new
    # command re-runs the same command.
    retry_command: str | None
    # Consumed-on-use resume marker for pipeline-only op retries: set by the
    # escalation's ``continue`` when the escalated failure was a PIPELINE op
    # (a git push, or the PR creation) AFTER the node's agent work was already
    # done — the ``{stage, op, role}`` payload of a PipelineGitError /
    # PrCreateError (``op``: "push" | "create_pull"). The named stage's
    # resume path retries ONLY that op (no agent rerun, no artifact guard)
    # and clears it on success; it is honored ONLY by the stage it names
    # (cleared by an escalation restart — a fresh start — so a stale
    # marker can never fire on an unrelated later run).
    git_resume: dict | None
    round: int  # plan-stage pass counter (informational; manual loops are uncapped)
    gate_attempts: dict[str, int]  # per-gate reject tally, keyed by stage id (informational)
    # OpenCode session per stage: created on the stage's first run, resumed on
    # every retry (README: "retries resume the old session").
    sessions: dict[str, str]
    # Per-stage execution count — the automatic-loop cap reads this: a stage
    # runs at most MAX_ROUNDS times before its failure escalates.
    attempts: dict[str, int]
    branch: str | None  # the issue's branch (<slug>-<number>) on the dev server
    # Branch selections from the new-issue page (empty = auto-detect the
    # repo's main/master): base_branch is where the issue branch is CUT from;
    # target_branch is what the PR MERGES into — and what review diffs
    # against (the PR diff is target...HEAD). Resolved in ensure_worktree /
    # review / pr; work.base (pr stage config) is the fallback for target.
    base_branch: str | None
    target_branch: str | None
    worktree: str | None  # the issue's worktree directory on the dev server
    test_worktree: str | None  # the issue's worktree directory on the TESTING server
    conflict: str | None  # divergence context for pr retries (the merge node found a dirty PR or the merge failed — the pr stage re-syncs the branch in its session)
    pr_outcome: str | None  # "created" (-> gate) | "resolved" (-> gate — re-approved before the merge retries)
    verify_status: str | None  # "pass" | "fail" | "fail_capped" (verify stage)
    review_status: str | None  # "clean" | "findings" | "findings_capped" (review stage)
    test_status: str | None  # "pass" | "fail" | "fail_capped" (test stage)
    test_findings: list[str]  # failed test checks (empty = pass); each line
    # carries its error code / exit code — they ride ``feedback`` into the
    # implement stage when a failure bounces
    merge_outcome: str | None  # "merged" | "conflict" | "conflict_capped" (the pr gate's merge node)
    stage_error: dict | None  # {node, error} set when a work node fails hard
    # ``draft``: the issue was submitted but NOT started — no run was
    # created, so no stage ran and no branch/worktree exists. The
    # dashboard's new-issue flow writes this status directly; the thread
    # page's Start button enqueues the issue (status -> ``queued``), and
    # the queue dispatcher creates the first run (plain input, which
    # restarts from the first stage) when a slot frees — the pipeline
    # proceeds as usual.
    # ``queued``: Start was pressed — the issue awaits a dispatcher slot
    # in the FIFO queue (``pipeline/queue``); no run exists yet, so no
    # stage has run and no branch/worktree exists. The graph never
    # branches on it: by the time a run starts, the status is
    # ``planning`` (the run's input).
    status: Literal[
        "draft",
        "queued",
        "planning",
        "running",
        "awaiting_gate",
        "done",
        "escalated",
        "cancelled",
    ]
    # Escalation decision point context: {gate, previous} for manual gate
    # escalations, {node, reason} for automatic ones (reason: verify_failed /
    # review_findings / test_failed / merge_conflict / stage_error / stopped).
    # ``node`` is the stage "continue" retries (or the compiler-internal
    # "merge" node for a failed merge op); ``error_class`` (opencode / github
    # / git / other) tags a hard failure — an OPENCODE-class failure retries
    # in a NEW agent session, the others keep the old one; ``resume`` (when
    # present) carries the pipeline-op retry point; ``escalation_choice`` is
    # the resume decision.
    escalation: dict | None
    escalation_choice: str | None
    # Stop request: the stage id a "stop" button targeted. The dashboard
    # cancels the running run, then starts a follow-up run carrying this flag
    # as input; the resumed work node bails immediately (interrupting EVERY
    # OpenCode session the issue owns — force stop any opencode agent) and
    # escalates with reason "stopped" — the same decision point every
    # escalation uses. Consumed by the node it names (or cleared by the next
    # work node that runs, so a raced stop never fires on an unrelated later
    # retry).
    stop_request: str | None
    # Platform-kill marker (the queue worker's WATCHDOG writes it when Aegra's
    # job-timeout cap (BG_JOB_TIMEOUT_SECS) killed a run mid-node — an external
    # teardown no node code sees, leaving the thread a zombie: state frozen at
    # planning/running, no interrupt, no decision point). Shape: {node, run_id,
    # killed_at}. The recovery run the watchdog starts re-executes the pending
    # task; the node it names consumes the marker on entry (returning the
    # escalation dict WITHOUT re-prompting the agent), and the decision point's
    # continue/restart branches clear it — a stale marker can never short-circuit
    # an unrelated later run (the entry check is node-keyed).
    platform_kill: dict | None
    # Append-only run-activity history (the reducer merges node writes).
    timeline: Annotated[list[TimelineEvent], add]