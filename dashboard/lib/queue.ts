// Shared queue types + the client mirror of the queue worker's dispatch
// order (src/plan_approve_build/queue_worker.py). The worker sorts queue
// items by an optional integer ``order`` FIRST (the queue page's manual
// ↑/↓ reorder; a decision re-queued at the top carries order 0), then FIFO
// by enqueued_at (the moment Start was pressed) among the items without
// one, tie-break thread id; the consolidated Issues page's displayed queue ranks
// and the thread page's "position N of M" banner BOTH come from here — the
// one place the order is defined, so the page's "#1" always matches what
// the dispatcher starts/resumes next.
//
// Plain module (no "use client"): imported by the /api/queue route handler
// AND by client components.

import type { StageConfig } from "./pipeline";

/** The pipeline statuses that HOLD a concurrency slot — a mirror of
 * SLOT_STATUSES in queue_worker.py: the issue is actively working. A
 * human-waiting issue (awaiting_gate / escalated) does NOT hold one — it
 * consumes zero compute while a human decides (the dashboard's slots-used
 * counter reads this set; the in-flight SECTION renders isInFlightStatus —
 * this set plus the dead "error" runs — so the waiting issues live under
 * "Not in queue" instead). */
export const SLOT_STATUSES = new Set(["planning", "running"]);

/** The pipeline statuses where an issue is PAUSED waiting for a HUMAN
 * decision (a gate pause / an escalation). Such an issue holds NO slot —
 * the run consumes zero compute while the human decides. Display contract
 * (issue #48): it renders under "Not in queue" while it has NO queue item;
 * once its decision is registered the DECISION item puts it under "Waiting
 * in queue" (the badge names the decision). It is NEVER "In flight" in
 * either state. */
export const HUMAN_WAITING_STATUSES = new Set(["awaiting_gate", "escalated"]);

/** True when ``status`` is a human-waiting pause (gate / escalation). */
export function isHumanWaitingStatus(status?: string | null): boolean {
  return HUMAN_WAITING_STATUSES.has(status ?? "");
}

/** True when a snapshot ``active`` row belongs in the in-flight SECTION:
 * ACTUALLY doing work (SLOT_STATUSES) or visibly failed ("error" — a dead
 * run never held a slot but stays visible until it is recovered). A
 * human-waiting pause (awaiting_gate / escalated) is NOT in flight: it
 * waits for a human and lives under "Not in queue" until its decision is
 * registered (issue #48). */
export function isInFlightStatus(status?: string | null): boolean {
  const s = status ?? "";
  return SLOT_STATUSES.has(s) || s === "error";
}

/** The BROAD snapshot candidate set /api/queue lists under ``active`` —
 * issues in progress PLUS the human-waiting ones (gate pauses and
 * escalations; done/cancelled free theirs, error threads never held one).
 * The snapshot keeps this shape for compatibility; the in-flight SECTION
 * renders only the ``isInFlightStatus`` rows (the working ones plus the
 * error visibility exception) — the human-waiting rows belong to "Not in
 * queue" until their decision is registered. The slots-used accounting
 * reads SLOT_STATUSES. */
export const ACTIVE_STATUSES = new Set([
  "planning",
  "running",
  "awaiting_gate",
  "escalated",
]);

/** Gate actions whose decision merges the PR immediately: approve/skip are the
 * current contract, merge/merge_and_deploy are the legacy ship-gate aliases the
 * gate node still accepts (and normalizes to approve). */
export const MERGE_GATE_ACTIONS = new Set([
  "approve",
  "skip",
  "merge",
  "merge_and_deploy",
]);

/** True when ``action`` is a merge-triggering decision at the gate that
 * directly follows a ``pr`` stage. The compiler wires that gate's approve/skip
 * (and the legacy merge aliases) into its internal merge node, so the thread
 * page can resume it immediately instead of writing a decision queue item.
 * Escalation interrupts, unknown/missing gate ids, and gates elsewhere in the
 * topology stay on the queued path. */
export function isMergeGateDecision(
  action: string,
  interruptKind: string | null | undefined,
  stages: StageConfig[],
): boolean {
  if (!MERGE_GATE_ACTIONS.has(action)) return false;
  if (typeof interruptKind !== "string" || !interruptKind) return false;
  const index = stages.findIndex(
    (stage) => stage.kind === "gate" && stage.id === interruptKind,
  );
  return index > 0 && stages[index - 1]?.kind === "pr";
}

/** True when ``action`` is the gate card's Escalate decision: the resume
 * carries no agent compute — the graph runs the deterministic gate node
 * into the escalation decision point and interrupts again — so the thread
 * page resumes it immediately instead of writing a decision queue item.
 * ANY gate qualifies (every gate offers Escalate — gate.py NORMAL_ACTIONS);
 * the escalation decision point itself and unknown/missing kinds stay on
 * the queued path. */
export function isEscalateGateDecision(
  action: string,
  interruptKind: string | null | undefined,
  stages: StageConfig[],
): boolean {
  if (action !== "escalate") return false;
  if (typeof interruptKind !== "string" || !interruptKind) return false;
  return stages.some(
    (stage) => stage.kind === "gate" && stage.id === interruptKind,
  );
}

/** A queued human decision (the queue item's ``resume`` payload). The dashboard
 * only needs the action to render a receipt; the worker owns validation and
 * consumption of the remaining fields. */
export interface QueuedDecision {
  action: string;
}

/** Parse a queue item's ``resume`` payload into the small shape the dashboard
 * renders. Anything malformed (a non-object, a missing/non-string action) is
 * NOT a decision receipt — the worker prunes those items on its next tick. */
export function queuedDecisionFromResume(resume: unknown): QueuedDecision | null {
  if (!resume || typeof resume !== "object" || Array.isArray(resume)) return null;
  const action = (resume as { action?: unknown }).action;
  if (typeof action !== "string" || !action.trim()) return null;
  return { action };
}

/** Join the queue's parsed DECISION payloads onto their thread ids. Every
 * /issues table uses this one lookup, so a registered decision and the row's
 * status badge can never disagree. Malformed payloads stay absent and fall
 * back to the normal status badge. */
export function queuedDecisionByThread(
  items: { thread_id: string; resume?: unknown }[],
): Map<string, QueuedDecision> {
  const decisions = new Map<string, QueuedDecision>();
  for (const item of items) {
    const decision = queuedDecisionFromResume(item.resume);
    if (decision) decisions.set(item.thread_id, decision);
  }
  return decisions;
}

/** Human-readable decision labels. These match the decision buttons on the
 * thread page's gate/escalation cards, so a receipt names the same action the
 * user clicked. */
export function decisionActionLabel(action: string): string {
  switch (action) {
    case "approve":
      return "Approve";
    case "skip":
      return "Skip";
    case "reject":
      return "Reject";
    case "escalate":
      return "Escalate";
    case "continue":
      return "Retry";
    case "restart":
      return "Restart pipeline";
    case "cancel":
      return "Cancel issue";
    case "done":
      return "Mark done";
    default:
      return action.charAt(0).toUpperCase() + action.slice(1);
  }
}

/** One row of the /api/queue batch response: a queue item
 * (pipeline/queue/<thread_id>) joined with its thread's display fields. */
export interface QueueRow {
  thread_id: string;
  /** Displayed rank — the 1-based index in dispatch order (computed, never
   * stored). */
  position: number;
  enqueued_at: string;
  /** The manual/top rank (the item's ``order`` field) — undefined for the
   * FIFO block (never manually ordered). */
  order?: number;
  /** The queued decision's payload (the item's ``resume`` field) — set
   * when the item is a DECISION item (a gate/escalation decision waiting
   * for a slot); undefined for a plain queued item. */
  resume?: Record<string, unknown>;
  /** True when the item carries a ``resume`` payload (a decision waiting
   * for a slot) — the row's Start now resumes it instead of starting. */
  resume_queued?: boolean;
  /** Poison-pill counter while a dispatch is failing (attempts >= 1). */
  attempts?: number;
  last_error?: string;
  /** Title, else the issue's first line (resolved server-side). */
  title?: string;
  repo?: string;
  status?: string;
  /** Pinned pipeline config name (null/undefined = unresolvable). */
  config?: string | null;
  /** The thread 404s (deleted while queued) — the worker prunes the item on
   * its next tick; the row offers a plain remove. */
  missing?: boolean;
}

/** An issue currently holding (or having just lost) a concurrency slot —
 * read-only context on the Issues page's queue section. */
export interface ActiveRow {
  thread_id: string;
  title?: string;
  repo?: string;
  status?: string;
  config?: string | null;
  updated_at?: string;
  /** Run-timing metadata (issue #35): when the run started / completed —
   * the section's timing cell renders them (legacy threads carry neither). */
  started_at?: string;
  completed_at?: string;
  /** The LIVE stage marker (pipeline/nodes/<thread_id>): the stage id the
   * thread's running node named — the timing wrapper writes it on node
   * ENTRY and deletes it on return, so its presence means a stage is in
   * flight right now. Undefined when nothing is running (or the marker is
   * gone); the badge falls back to the coarse status then. */
  stage?: string;
  /** The marker stage's KIND (plan/implement/verify/... resolved from the
   * thread's pin); null when the marker names a compiler-internal node
   * (merge/done/escalated) or the pin is gone — the badge then tries the
   * raw stage id before falling back to the coarse status. */
  stage_kind?: string | null;
}

/** The stage kinds that run real work — a mirror of WORK_KINDS in
 * pipeline_schema.py. Only these are "Stop now"-able: gate/escalation waits
 * are human decisions (resolved on the thread page), not stoppable work. */
export const WORK_STAGE_KINDS = new Set([
  "plan",
  "implement",
  "verify",
  "test",
  "review",
  "pr",
  "deploy",
]);

/** Whether a row's live stage is stoppable work (the Holding a slot
 * section's "Stop now" gate): the marker must name a WORK kind AND the
 * coarse status must still say the run is in flight — a dead "error" run
 * keeps its raised node's marker until recovery, and gate/escalation waits
 * are human decisions (resolved on the thread page), not stoppable work. */
export function canStopRow(row: {
  stage_kind?: string | null;
  status?: string;
}): boolean {
  return (
    WORK_STAGE_KINDS.has(row.stage_kind ?? "") &&
    (row.status === "planning" || row.status === "running")
  );
}

/** One row of the DRAFT INDEX (``pipeline/drafts``): a draft thread joined
 * with its display fields. This backs the DRAFT half of the Issues page's
 * "Not in queue" list (the other half: the unqueued human-waiting rows
 * derived from ``active`` — issue #48) — drafts are a bounded set, so
 * /api/queue reads them from the index instead of fanning out over every
 * thread. The checkpoint (thread state) is the source of truth; the index
 * is a derived cache the worker's reconcile sweep prunes against it. */
export interface DraftRow {
  thread_id: string;
  /** Title, else the issue's first line (resolved server-side). */
  title?: string;
  repo?: string;
  status?: string;
  /** Pinned pipeline config name (null/undefined = unresolvable). */
  config?: string | null;
  /** The moment it became a draft (the index item's ``draft_since``). */
  draft_since?: string;
  /** The thread 404s (deleted while the index item lingers) — the worker's
   * reconcile sweep prunes it on its next tick; the row renders best-effort. */
  missing?: boolean;
}

/** The /api/queue batch response. */
export interface QueueSnapshot {
  /** Waiting items, in dispatch order (ranks 1..N). */
  items: QueueRow[];
  /** The BROAD active-candidate rows (statuses ACTIVE_STATUSES — in
   * progress PLUS the human-waiting ones, plus dead "error" runs for
   * visibility). The in-flight SECTION renders only the ``isInFlightStatus``
   * rows; the human-waiting ones render under "Not in queue" (no queue
   * item) or "Waiting in queue" (a registered decision). SLOT_STATUSES
   * decides the slots-used count. */
  active: ActiveRow[];
  /** Draft threads (the ``pipeline/drafts`` index), newest first — the
   * draft half of the "Not in queue" list (the unqueued human-waiting
   * rows join it on the Issues page — issue #48). */
  drafts: DraftRow[];
  concurrency: number;
  paused: boolean;
  /** Filter options derived from the data actually present. */
  repos: string[];
  configs: string[];
}

/** The worker's comparator, verbatim (mirror of queue_worker.py's
 * ``_queue_sort_key``): items WITH an integer ``order`` sort first, by
 * ``order`` (the manual/top rank); items WITHOUT it follow, FIFO by
 * ``enqueued_at`` (the moment Start was pressed); on a tie anywhere,
 * numeric thread ids sort numerically ("9" before "10") and anything else
 * falls back to the lexicographic id compare. */
export function compareQueueOrder(
  aEnqueuedAt: string,
  aId: string,
  bEnqueuedAt: string,
  bId: string,
  aOrder?: number | null,
  bOrder?: number | null,
): number {
  // INTEGER ranks — the worker's own tolerance (queue_worker.py's
  // ``_queue_sort_key`` accepts integers AND integer-valued floats): JSON
  // has a SINGLE Number type, so a raw-written 2.0 arrives at the Python
  // worker as float 2.0 but JS's JSON.parse collapses it to the integer 2 —
  // the worker accepts integer-valued floats so the two sides rank the same
  // items. A malformed ``order`` (a non-integer float like 2.5, a string, a
  // bool, null, NaN/Infinity) is NOT a rank on EITHER side — the item falls
  // back to the FIFO block everywhere, so the displayed order can never
  // disagree with the dispatch order. ``Number.isInteger`` is exactly the
  // JS-side half of that rule (it also excludes NaN/Infinity and
  // non-numbers).
  const aHas = typeof aOrder === "number" && Number.isInteger(aOrder);
  const bHas = typeof bOrder === "number" && Number.isInteger(bOrder);
  if (aHas || bHas) {
    if (aHas && bHas) {
      if (aOrder !== bOrder) return (aOrder as number) < (bOrder as number) ? -1 : 1;
    } else if (aHas) {
      return -1; // ordered items sort ahead of the FIFO block
    } else {
      return 1;
    }
  }
  const byTime = aEnqueuedAt.localeCompare(bEnqueuedAt);
  if (byTime !== 0) return byTime;
  if (/^\d+$/.test(aId) && /^\d+$/.test(bId)) {
    const diff = Number(aId) - Number(bId);
    if (diff !== 0) return diff < 0 ? -1 : 1;
  }
  return aId.localeCompare(bId);
}

/** Display label: title, else the issue's first line, else an em dash
 * (mirrors the issues page). */
export function queueLabel(title?: string): string {
  return title?.trim() || "untitled issue";
}

/** The meta key holding the queue's pause flag (value
 * {"paused": boolean}) — written by the Issues page's Stop/Start queue button, read
 * every tick by the worker (queue_worker.py::_paused). */
export const PAUSED_KEY = "queue_paused";

/** The statuses where a run is ACTUALLY in progress (a gate pause /
 * escalation wait for a human instead) — the run-timing cell shows its live
 * "running <elapsed>" line for these only (issues list + queue sections). */
export const RUNNING_STATUSES = new Set(["planning", "running"]);

/** The queue's paused state from pipeline/meta items: ONLY a literal
 * {"paused": true} pauses — missing or malformed means not paused (mirrors
 * queue_worker.py::_paused's tolerance). The one place the semantics live:
 * /api/queue and the thread page's queued banner both read it. */
export function isPausedMeta(items: { key: string; value: unknown }[]): boolean {
  return (
    ((items.find((i) => i.key === PAUSED_KEY)?.value ?? {}) as {
      paused?: unknown;
    }).paused === true
  );
}
