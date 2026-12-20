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

# Cap on automatic retry rounds (README: three automatic retry rounds by
# default): failures through MAX_ROUNDS bounce; a failure on a round BEYOND
# the cap (round 4 by default) escalates instead of bouncing again.
MAX_ROUNDS = 3


class GateDecision(TypedDict):
    """A gate answer. A reject requires a note AND a destination — "no 'no'
    without a note", and no rejection without somewhere to go. Escalate hands
    the issue to the escalation decision point (no note required); manual
    rejects are unlimited and never auto-escalate.

    ``reject_target`` (a REJECT decision): the stage the human chose to go to
    (one of the gate's PRECEDING stages — validated by the gate node against
    the candidate list in its interrupt payload; mandatory for a reject).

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
    # For a "reject" decision: the stage the human chose to go to (one of
    # the gate's PRECEDING stages — the gate node validates it against the
    # candidate list; the compiler's gate router follows it).
    reject_target: NotRequired[str]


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
    # Run-timing metadata (issue #35). ``started_at``: when the pipeline's
    # FIRST run entered its first node (ISO-8601 UTC, same format as the
    # timeline events). ``completed_at``: when the pipeline reached a terminal
    # status (done/cancelled) — the issue's "time taken" is
    # ``completed_at - started_at`` (wall time; the per-node entries below let
    # the UI show where the time went). ``config_name``: the resolved pipeline
    # config's name, recorded at the first run — durable display identity even
    # if the pin is edited later. Both are OPTIONAL: legacy threads have
    # neither and every reader tolerates the absence (no migration).
    started_at: str | None
    completed_at: str | None
    config_name: str | None
    # Per-stage attempt log: stage_id -> [{"run": int, "started_at": str,
    # "completed_at"?: str, "duration_s"?: float, "status"?: str,
    # "model"?: str}, ...] (newest last). ``run`` is the 1-based attempt
    # number — it joins with ``stage_history[].run`` and the "attempt N"
    # labels (an archived entry with ``run: N`` was produced by attempt N).
    # An entry without ``completed_at`` is the attempt IN FLIGHT (written on
    # node entry, closed on return). Capped per stage (newest kept — entries
    # carry their own run numbers, so capping is display-safe), like
    # ``stage_history``. Written by the compiler's timing wrapper
    # (nodes/timing.py) — the sole writer, the same discipline stage_history
    # follows (the pipeline is linear: one node at a time).
    node_runs: dict[str, list[dict]]
    # Latest resolved model per AGENT stage: stage_id -> {"model": str,
    # "at": str}. The CONCRETE model the stage's attempt actually ran on —
    # after "auto" resolution (what "model chosen" means at run time; the
    # pin's ``work.model`` is only the input). Shell stages have no model.
    stage_models: dict[str, dict]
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
    round: int  # plan-stage pass counter (informational; manual loops are uncapped)
    gate_attempts: dict[str, int]  # per-gate reject tally, keyed by stage id (informational)
    # OpenCode session per stage: created on the stage's first run, resumed on
    # every retry (README: "retries resume the old session").
    sessions: dict[str, str]
    # Per-stage execution count — the automatic-loop cap reads this. Failures
    # through MAX_ROUNDS bounce; a failure when the count exceeds the cap
    # escalates. Escalation retry preserves these counts (restart resets them).
    attempts: dict[str, int]
    branch: str | None  # the issue's branch (issue/<slug>-<number>) on the dev server
    # Branch selections from the new-issue page — ALWAYS non-empty downstream:
    # an empty selection is normalized at provisioning (ensure_worktree picks
    # the repo's default, main/master) and persisted, so no consumer falls
    # back any more. base_branch is where the issue branch is CUT from;
    # target_branch is what the PR MERGES into — and what review diffs
    # against (the PR diff is target...HEAD), what deploy syncs.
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
    # The latest auto-model resolution's degraded-load warning: set by an
    # auto resolution that hit the even-split fallback (no usable idle
    # model — every model in use, or every idle model's availability probe
    # failed). Shape: {node, reason ("all_in_use" | "idle_unavailable"),
    # model ("provider/id"), active (its active-session count), at (iso)}.
    # Plain overwrite semantics (like stage_error/conflict): a HEALTHY auto
    # resolution writes None (clearing a stale warning); a NON-auto
    # resolution omits the key (the last auto warning stays visible until
    # the next auto resolution). Display-only — the thread page's warning
    # banner reads it; the graph never branches on it.
    model_warning: dict | None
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
    # A gate escalation carrying a late agent report (report_error after the
    # stage's recorded submit — the queue worker's pass resumed it with
    # escalate) adds ``reason: "agent_report"`` + the report's ``error`` /
    # ``error_kind``: the stage did NOT fail, its agent reported after
    # recording — the dashboard's escalation card renders the message.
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