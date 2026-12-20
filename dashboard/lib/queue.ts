// Shared queue types + the client mirror of the queue worker's dispatch
// order (src/plan_approve_build/queue_worker.py). The worker sorts queue
// items by enqueued_at (the moment Start was pressed), tie-break thread id;
// the consolidated Issues page's displayed queue ranks and the thread page's "position N of
// M" banner BOTH come from here — the one place the order is defined, so
// the page's "#1" always matches what the dispatcher starts next.
//
// Plain module (no "use client"): imported by the /api/queue route handler
// AND by client components.

/** The pipeline statuses that HOLD a concurrency slot — a mirror of
 * ACTIVE_STATUSES in queue_worker.py (an issue in progress, gate pauses and
 * escalations included; done/cancelled free theirs, error threads never
 * held one). */
export const ACTIVE_STATUSES = new Set([
  "planning",
  "running",
  "awaiting_gate",
  "escalated",
]);

/** One row of the /api/queue batch response: a queue item
 * (pipeline/queue/<thread_id>) joined with its thread's display fields. */
export interface QueueRow {
  thread_id: string;
  /** Displayed rank — the 1-based index in dispatch order (computed, never
   * stored). */
  position: number;
  enqueued_at: string;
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
 * with its display fields. This backs the Issues page's exhaustive "Not in
 * queue" list — drafts are a bounded set, so /api/queue reads them from the
 * index instead of fanning out over every thread. The checkpoint (thread
 * state) is the source of truth; the index is a derived cache the worker's
 * reconcile sweep prunes against it. */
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
  /** Slot-holding issues (statuses ACTIVE_STATUSES, plus dead "error" runs
   * for visibility — those hold no slot). */
  active: ActiveRow[];
  /** Draft threads (the ``pipeline/drafts`` index), newest first — the
   * exhaustive "Not in queue" list. */
  drafts: DraftRow[];
  concurrency: number;
  paused: boolean;
  /** Filter options derived from the data actually present. */
  repos: string[];
  configs: string[];
}

/** The worker's comparator, verbatim: FIFO by enqueued_at (the moment Start
 * was pressed); on a tie, numeric thread ids sort numerically ("9" before
 * "10") and anything else falls back to the lexicographic id compare. */
export function compareQueueOrder(
  aEnqueuedAt: string,
  aId: string,
  bEnqueuedAt: string,
  bId: string,
): number {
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
