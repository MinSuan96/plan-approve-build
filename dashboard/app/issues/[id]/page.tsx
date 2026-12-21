"use client";

import { useParams, useRouter } from "next/navigation";
import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";
import { EscalationCard } from "@/components/escalation-card";
import { GateCard } from "@/components/gate-card";
import { StatusBadge } from "@/components/status-badge";
import { Timeline } from "@/components/timeline";
import { Markdown } from "@/components/markdown";
import { MarkdownOutput } from "@/components/markdown-output";
import { CopyButton } from "@/components/copy-button";
import { RelativeTime } from "@/components/relative-time";
import { RunTiming } from "@/components/timing";
import { durationBetween, formatDuration } from "@/lib/duration";
import { Spinner } from "@/components/spinner";
import { IconAlertTriangle, IconArrowRight, IconCheckCircle, IconClock, IconPause, IconTrash, IconX } from "@/components/icons";
import {
  AUTO_MODEL,
  CuratedModelSelect,
} from "@/components/model-select";
import {
  StageSessionLinks,
  useThreadSessions,
  type SessionTracking,
} from "@/components/stage-sessions";
import { storeDelete, storeGet, storePut, storeSearch, type StoreItem } from "@/lib/store";
import {
  dismissModelWarning,
  isWarningDismissed,
  loadModelWarningDismissal,
  MODEL_RECHECK_INTERVAL_MS,
  MODEL_WARNING_NS,
  type ModelWarningDismissal,
  type ModelWarningRecord,
} from "@/lib/model-warning";
import {
  compareQueueOrder,
  decisionActionLabel,
  isEscalateGateDecision,
  isMergeGateDecision,
  isPausedMeta,
  PAUSED_KEY,
  queuedDecisionFromResume,
  type QueuedDecision,
} from "@/lib/queue";
import { cleanupIssueWorktrees } from "@/lib/worktree-cleanup";
import { useToast } from "@/components/toast";
import { playAttentionChime } from "@/lib/notification-sound";
import type { PipelineConfig, StageConfig } from "@/lib/pipeline";
import { resolveThreadConfig } from "@/lib/thread-config";
import { streamRun, RunStreamHttpError } from "@/lib/sse";

interface ThreadState {
  values: {
    issue?: string;
    title?: string;
    repo?: string;
    plan?: string;
    test_output?: string;
    test_findings?: string[];
    verify_output?: string;
    verify_command?: string;
    implement_summary?: string;
    /** GitHub URL of the HEAD commit the implement stage pushed (the panel's
     * commit link); absent when GitHub is unconfigured. */
    implement_commit_url?: string;
    review_summary?: string;
    review_findings?: string[];
    pr_number?: number;
    pr_url?: string;
    pr_description?: string;
    deploy_output?: string;
    deploy_command?: string;
    branch?: string;
    status?: string;
    /** Internal plan-stage pass counter. Node cards use ``attempts`` below;
     * this value is retained only for checkpoint/API compatibility. */
    round?: number;
    /** Per-stage completed-run counts (stage id -> runs); the in-flight run
     * is ``attempts + 1`` (committed when the node finishes). */
    attempts?: Record<string, number>;
    /** Set when a work node fails hard ({node, error}); cleared by the next
     * successful work-node run — drives the node's red "failed" highlight. */
    stage_error?: { node?: string; error?: string } | null;
    /** The latest auto-model resolution's degraded-load warning: set when an
     * "auto" resolution hit the even-split fallback (no usable idle model —
     * every model in use, or every idle model's availability probe failed);
     * the state field is cleared by the next healthy auto resolution (a
     * non-auto stage leaves it untouched). The dashboard adds a separate
     * store-backed DISPLAY dismissal for a manual model choice or an idle-
     * load re-check; the graph never reads either field. */
    model_warning?: {
      node?: string;
      reason?: string;
      model?: string;
      active?: number;
      at?: string;
    } | null;
    gate?: {
      action: string;
      note: string | null;
      /** For a reject: the node the human chose the rejection goes to. */
      reject_target?: string;
    } | null;
    feedback?: string | null;
    /** Merge-conflict context (set while the pr stage resolves a conflict;
     * cleared once the merge succeeds) — the pr panel warns on it. */
    conflict?: string | null;
    /** Per-stage output history: stage id -> [{at, run, output, chars,
     * truncated}] (newest last). A rerun archives the stage's current output
     * here the moment it starts (the update commits when the node finishes),
     * so the node card shows the SUPERSEDED runs collapsed ("previous runs")
     * while the live field holds the current one. ``output`` is an inline
     * PREVIEW (fallback only) — expanding an entry lazy-loads the run's FULL
     * output from the store side item ``<stage_id>#<run>`` (``run`` points
     * at it) and shows that directly. */
    stage_history?: Record<
      string,
      {
        at?: string;
        output: string;
        run?: number;
        chars?: number;
        truncated?: boolean;
      }[]
    >;
    /** Checkpointed run-activity history (full history, across reloads). */
    timeline?: { node: string; at?: string; delta: Record<string, unknown> }[];
    /** Run-timing metadata (issue #35): when the pipeline's first run
     * started, when it reached a terminal status (done/cancelled), and the
     * resolved config's name (durable even if the pin is edited later).
     * Legacy threads carry none of them. */
    started_at?: string;
    completed_at?: string;
    config_name?: string;
    /** Per-stage attempt log (newest last). ``run`` is the 1-based attempt
     * number — it joins with ``stage_history[].run`` and the "attempt N"
     * labels; an entry without ``completed_at`` is the attempt in flight
     * (never committed — the live marker carries it). */
    node_runs?: Record<
      string,
      {
        run?: number;
        started_at?: string;
        completed_at?: string;
        duration_s?: number;
        status?: string;
        model?: string;
      }[]
    >;
    /** Latest resolved model per agent stage (after "auto" resolution — what
     * the stage ACTUALLY ran on). */
    stage_models?: Record<string, { model?: string; at?: string }>;
    /** Branch selections (base -> target) — the header's meta strip. */
    base_branch?: string;
    target_branch?: string;
  };
  next: string[];
  interrupts: { id: string; value: Record<string, unknown> }[];
}

// Transient placeholder for the brief window before the config resolution
// lands (``resolveThreadConfig`` below). NOT a post-resolution state: the
// resolver degrades every store failure through its chain to the built-in
// DEFAULT_PIPELINE_CONFIG, so ``stages`` is never null once loaded — the
// old "[plan] stub" fallback matched no runnable pipeline and is gone.
const FALLBACK_STAGES: StageConfig[] = [{ id: "plan", kind: "plan" }];

// Store namespaces (the server auto-scopes to the user) + the stage kinds an
// escalation model override applies to (the agent stages) + the stage kinds a
// STOP can target (the work stages — gates pause with an interrupt, and
// merge/done are internal, none of them stoppable).
const PINS_NS = ["pipeline", "pins"];
const CONFIGS_NS = ["pipeline", "configs"];
// The issue queue: one item per queued thread, keyed by thread id, value
// {"enqueued_at": ISO-8601} — the moment Start was pressed — plus the
// optional "order" (manual/top rank; sorts first) and "resume" (a
// DECISION item: a paused thread's queued decision, dispatched as a resume
// run). The queue worker (src/plan_approve_build/queue_worker.py) dispatches
// them; decide() below writes decision items for queued decisions. PR-gate
// merge decisions and the gate card's Escalate decision are the exceptions:
// they resume immediately, so they never write (and clear any stale) queue
// item.
const QUEUE_NS = ["pipeline", "queue"];
// The draft index (pipeline/drafts): one item per draft thread, value
// {"draft_since": ISO-8601}. The Issues page's "Not in queue" list is built
// from this index (exhaustive, no thread fan-out); the worker's reconcile
// sweep prunes items that no longer match the checkpoint. Start/Stop keep it
// in sync (enqueue deletes the item, dequeue re-adds it).
const DRAFTS_NS = ["pipeline", "drafts"];
// The thread mirror (pipeline/threads): one item per thread carrying the
// display fields the Issues page's "All issues" list reads (title/issue/
// repo/status/round + the interrupt flag), so listing EVERY issue never
// fans out over thread states. The worker's reconcile pass keeps the items
// converged to the checkpoints; this page patches its own at Start/Stop so
// the list reflects the flip immediately.
const THREADS_NS = ["pipeline", "threads"];
// The pipeline meta settings (pipeline/meta): holds the queue's pause flag
// (key "queue_paused" — written by the Issues page's Stop queue button AND
// the decision-registered banner's stop/resume toggle, issue #46) plus the
// concurrency limit and defaults. The queued banner reads the pause flag so
// it can say the issue won't start until the queue is resumed.
const META_NS = ["pipeline", "meta"];
// Per-thread side items cleaned up when the issue is deleted.
const SESSIONS_NS = ["pipeline", "sessions"];
const OUTPUTS_NS = ["pipeline", "outputs"];
// The timing wrapper's live start markers (nodes/timing.py): one item per
// RUNNING stage under ["pipeline","nodes",<thread_id>] -> <stage_id> =
// {run, started_at} — the node card's "started X ago" while a run is in
// flight (graph state only commits when a node returns). Deleted with the
// thread like the other side items.
const NODES_NS = ["pipeline", "nodes"];
// The halt marker (thread-level): Stop/Delete write ["pipeline","events",
// <thread_id>] -> "halt" = {status, at}. A node blocked in a stage's wait
// loop reads it on every store-check iteration — a mid-wait stop bails in
// milliseconds (event-bus poke) / within the fallback cadence instead of
// spinning to the stage timeout. The follow-up run's entry bail (the
// stop_request flag) remains the authoritative path.
const EVENTS_NS = ["pipeline", "events"];
// The pipeline MCP server's bus items (cleaned up on delete so they never
// accumulate): the session registry (keyed by OpenCode session id — swept by
// value.thread_id) and the per-thread signal items.
const MCP_REGISTRY_NS = ["pipeline", "mcp", "registry"];
const MCP_SIGNALS_NS = ["pipeline", "mcp", "signals"];
const AGENT_STAGE_KINDS = new Set(["plan", "implement", "review", "test", "pr"]);
const WORK_STAGE_KINDS = new Set([
  "plan",
  "implement",
  "verify",
  "review",
  "test",
  "pr",
  "deploy",
]);

// The live state field each work stage's CURRENT output lands in — used to
// drop a history entry that duplicates the live output (threads checkpointed
// under the older snapshot-on-completion model kept the current run as their
// last history entry; the archive-on-rerun model does not).
const STAGE_OUTPUT_FIELD: Record<string, string> = {
  plan: "plan",
  implement: "implement_summary",
  verify: "verify_output",
  review: "review_summary",
  test: "test_output",
  pr: "pr_description",
  deploy: "deploy_output",
};

// Work stages whose output the SERVER archives on a rerun — a mirror of
// ``_STAGE_OUTPUT_FIELDS`` in nodes/agents.py (``pr`` archives NOTHING: its
// description is PR metadata, not per-run output). Only these can go stale
// mid-rerun: the archive+clear update commits when the node RETURNS, so
// while the node runs the live field still holds the superseded output.
const STALE_ON_RERUN_KINDS = new Set([
  "plan",
  "implement",
  "verify",
  "review",
  "test",
  "deploy",
]);

/** The server's error text from a rejection body — Aegra errors are JSON
 * (``{"error": "...", "message": "..."}``), so surface the message; anything
 * else is shown raw (bounded). */
function rejectionText(rejection: { status: number; body: string }): string {
  try {
    const parsed = JSON.parse(rejection.body) as { message?: unknown };
    if (typeof parsed.message === "string" && parsed.message.trim()) {
      return parsed.message.trim();
    }
  } catch {
    // non-JSON body — surface it raw
  }
  return rejection.body.slice(0, 200) || `HTTP ${rejection.status}`;
}

/** The stranded-thread guidance: an earlier run errored while its interrupt
 * stayed pending, so Aegra refuses every resume ("Cannot resume") — the
 * graph can never receive a decision for this thread again, yet the
 * checkpoint still carries the interrupt so the decision card renders. The
 * way out is the direct close (the escalation card's cancel/done bypass the
 * graph) or Delete. Shared by decide()'s stranded pre-check (non-terminal
 * decisions, which never stream) — the signpost the old immediate-resume 400
 * used to surface on-page. */
function strandedGuidance(action: string): string {
  return `This issue's pipeline is stranded (an earlier run errored while it was paused), so it can no longer accept decisions. ${
    action === "continue" || action === "restart"
      ? "Cancel issue or Mark done close it directly; Delete removes it."
      : "Delete the issue to remove it."
  }`;
}

interface StageModelSource {
  stage: string;
  model: string;
  at?: string;
  /** True when the model came from the live store tracking item (written
   *  before the stage waits), false when it came from completed state. */
  live: boolean;
}

/** Merge the two model-metadata sources by their ISO-seconds ``at``: the live
 *  ``pipeline/sessions`` tracking item exposes an in-flight execution's
 *  resolution within the sessions tick, while ``stage_models`` commits only
 *  when the node returns. The newest wins; on an exact tie the live record
 *  wins (the completed record cannot be newer than the tracking write for the
 *  same execution). */
function mergeLatestStageModel(
  completed: ThreadState["values"]["stage_models"],
  tracked: Record<string, SessionTracking>,
): StageModelSource | null {
  const candidates: StageModelSource[] = [];
  for (const [stage, rec] of Object.entries(completed ?? {})) {
    if (rec && typeof rec.model === "string" && rec.model) {
      candidates.push({ stage, model: rec.model, at: rec.at, live: false });
    }
  }
  for (const [key, rec] of Object.entries(tracked)) {
    if (rec && typeof rec.model === "string" && rec.model) {
      // Parallel reviewers use ``<stage>:<reviewer>`` keys; the metadata row
      // is per stage, so both collapse to the same stage label.
      candidates.push({
        stage: key.split(":")[0],
        model: rec.model,
        at: rec.at,
        live: true,
      });
    }
  }
  let best: StageModelSource | null = null;
  for (const candidate of candidates) {
    const at = candidate.at ?? "";
    const bestAt = best?.at ?? "";
    if (!best || at > bestAt || (at === bestAt && candidate.live && !best.live)) {
      best = candidate;
    }
  }
  return best;
}

/** The pause-first guidance (issue #46): decide() refuses to overwrite a
 * REGISTERED decision while the queue runs — the dispatcher can consume the
 * queue item on ANY tick (its pause check happens once per tick), and an
 * overwrite racing that consumption buries the change silently. The user
 * stops the queue first (the decision-registered banner's toggle or the
 * Issues page's queue controls), then chooses again. Surfaced through the
 * pre-flight rejection path (status 0 → setError AFTER the finally's
 * refresh — the decide()/enqueueThread ordering that keeps a refusal
 * visible). */
const PAUSE_FIRST_GUIDANCE =
  "Stop the queue first — the dispatcher can consume the registered decision on any tick. Use Stop queue on the banner above (or the Issues page), then choose the new decision.";

/** The residual-race guidance (issue #46): a dispatcher tick that passed its
 * pause check BEFORE the stop landed could consume the OLD decision within
 * that tick's window — the store offers no conditional writes, so the UI
 * cannot make the two writers atomic. The post-write check on the change
 * path surfaces it (the dequeueThread convention: a race is surfaced, never
 * claimed as a clean change). */
const DECISION_RACE_GUIDANCE =
  "The dispatcher resumed the issue with the previous decision just before your change landed — Stop the running node or handle the issue from its current state.";

export default function ThreadDetailPage() {
  const params = useParams<{ id: string }>();
  const router = useRouter();
  const threadId = params.id;
  const { toast } = useToast();

  const [state, setState] = useState<ThreadState | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [acting, setActing] = useState(false);
  /** What the current action is doing — a decision registration must not look
   * like a pipeline run starting. Null falls back to the generic running copy. */
  const [actingLabel, setActingLabel] = useState<string | null>(null);
  const [stages, setStages] = useState<StageConfig[] | null>(null);
  const [configName, setConfigName] = useState<string | null>(null);
  // GitHub owner (commits link on the implement panel).
  const [ghOwner, setGhOwner] = useState<string | null>(null);
  // The model currently in use for this issue (the pinned config's agent-stage
  // override, else the store default) — drives the gate/escalation model
  // pickers so they show the current model, not a generic label.
  const [currentModel, setCurrentModel] = useState<string | null>(null);
  // Display-only dismissal of the latest auto-model warning (store-backed, so
  // it survives a reload). Keyed by the warning's ``at`` in the loader below.
  const [warningDismissal, setWarningDismissal] =
    useState<ModelWarningDismissal | null>(null);
  // Delete-issue flow: a two-step confirm, then the thread + its pin + side
  // items are removed for good.
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const actingRef = useRef(false);
  // One-time auto-maximize: the id of the node whose panel was already
  // auto-opened for its CURRENT run, tagged with the thread it belongs to (a
  // thread switch re-seeds instead of treating the incoming thread's run as
  // seen). Reset to null when nothing is running, so the same node maximizes
  // again on each of its later runs.
  const autoOpenedRunRef = useRef<{ thread: string; id: string | null } | null>(null);
  // "Node finished" toasts: the timeline length last seen for a thread.
  // Seeded SILENTLY on the first fetch / a thread switch (pre-existing
  // history must not toast); every poll that grows the timeline toasts the
  // new events. Per-thread keying, like autoOpenedRunRef.
  const lastTimelineRef = useRef<{ thread: string; len: number } | null>(null);
  // Attention chime (human input needed): the interrupt id last recorded
  // for a thread. Per-thread keying, like lastTimelineRef — a thread's
  // FIRST load seeds SILENTLY (an already-paused thread must not chime on
  // page open); a later poll delivering a NEW interrupt id (gate await or
  // escalation) chimes exactly once per id.
  const chimedInterruptRef = useRef<{ thread: string; id: string | null } | null>(
    null,
  );
  // Queue position while the issue waits (status "queued"): the banner's
  // "position N of M". Fetched on load and refreshed by the poller (a
  // queued thread keeps the poller alive — its phantom `next` is
  // populated), so the banner flips live when the dispatcher starts it.
  const [queuePosition, setQueuePosition] = useState<{
    position: number;
    total: number;
  } | null>(null);
  // Decision registered: the issue is PAUSED at a decision point (escalated /
  // awaiting_gate) and its human decision re-entered the queue at the top (a
  // queue item carrying the resume payload — the thread released its slot when
  // it paused, so the dispatcher resumes it when a slot frees). The state keeps
  // the chosen action so the banner, cards, and node panels can name the
  // registered decision; the poller stays alive until the dispatcher picks the
  // item up.
  const [decisionQueued, setDecisionQueued] = useState<{
    decision: QueuedDecision;
    position: number;
    total: number;
  } | null>(null);
  // The same flag as a REF: the poll interval's callback can't see state
  // commits, and a decision-queued thread must keep the poller alive (its
  // pending interrupt would otherwise freeze it) so the banner flips live
  // when the dispatcher resumes it.
  const decisionQueuedRef = useRef(false);
  // Whether the QUEUE is stopped (pipeline/meta -> queue_paused — the same
  // flag the worker reads, the Issues page's Stop button writes, AND the
  // decision-registered banner's toggle writes (issue #46)): the queued
  // banner must say the issue won't start until the queue is resumed, not
  // promise a start. Same fetch cycle as the position — it flips live too.
  const [queuePaused, setQueuePaused] = useState(false);
  // The thread's created_at (the Aegra thread row — the issue's CREATION
  // time; one GET on mount, hidden on failure): the header meta strip's
  // "created" item. The pipeline's own started_at comes from the state.
  const [createdAt, setCreatedAt] = useState<string | null>(null);
  // The RUNNING stage's live start marker (pipeline/nodes/<thread_id> ->
  // <stage_id> = {run, started_at} — the timing wrapper writes it on node
  // ENTRY; the checkpointed node_runs only commits on return). Refreshed
  // while a run is in flight (the poll cadence), so "started X ago" on the
  // running node's card is fresh. The marker carries the thread+stage it
  // belongs to and the card gates on BOTH (plus the attempt number), so a
  // stale marker — a thread switch, a previous attempt, a failed delete —
  // never renders and the effect never needs to reset it.
  const [nodeMarker, setNodeMarker] = useState<{
    thread: string;
    stage: string;
    run: number;
    started_at: string;
  } | null>(null);
  // The thread the CURRENT `state` was fetched for — on a switch, `state` still
  // holds the previous thread's data for a moment while `threadId` is already
  // the new one; the auto-maximize effect only acts when these match, so it
  // never seeds the outgoing thread's timeline under the incoming thread.
  const stateThreadRef = useRef<string | null>(null);
  // OpenCode session links for the agent stages: per-thread store tracking
  // (session ids + role servers) and the LAN IP for loopback rewrites. Kept
  // fresh while a run is in flight so a stage's link appears the moment its
  // session is created. A DRAFT thread never counts as running: its state
  // write leaves `next` populated (like a direct close), but no run exists —
  // polling/session-tracking must not start for an unstarted issue.
  const runActive =
    state !== null &&
    state.next.length > 0 &&
    state.interrupts.length === 0 &&
    (state.values?.status ?? "") !== "done" &&
    (state.values?.status ?? "") !== "cancelled" &&
    (state.values?.status ?? "") !== "draft";
  const sessionData = useThreadSessions(threadId, runActive);

  const refresh = useCallback(async () => {
    try {
      const res = await fetch(`/api/aegra/threads/${threadId}/state`);
      if (!res.ok) throw new Error(`state fetch failed: ${res.status}`);
      const next = (await res.json()) as ThreadState;
      setState(next);
      // Record which thread this state belongs to (the auto-maximize effect
      // uses it to skip seeding while a thread switch leaves stale state).
      stateThreadRef.current = threadId;
      setError(null);
      return next;
    } catch (e) {
      setError(String(e));
      return null;
    }
  }, [threadId]);

  // Load + poll while a run is in flight. The acting ref matters: right after
  // a gate decision the stale state still carries the old interrupt, which
  // would otherwise freeze the poller (and the stage indicator) for the whole
  // reject-loop run. Terminal statuses stop the poller even with a phantom
  // ``next`` (a direct close's state update leaves the pending node listed —
  // the issue is closed; nothing will ever run for it again). A DRAFT thread
  // likewise stops the poller despite the phantom ``next`` (no run exists
  // until it is queued/started — the enqueue's own refresh covers the
  // handover). A QUEUED thread keeps the poller alive: the dispatcher's run
  // checkpoints flip the status the moment a slot frees, and the page should
  // show it live.
  useEffect(() => {
    refresh();
    pollRef.current = setInterval(() => {
      setState((cur) => {
        const curStatus = cur?.values?.status ?? "";
        const running =
          actingRef.current ||
          decisionQueuedRef.current ||
          (cur &&
            cur.next.length > 0 &&
            cur.interrupts.length === 0 &&
            curStatus !== "done" &&
            curStatus !== "cancelled" &&
            curStatus !== "draft");
        if (running) refresh();
        return cur;
      });
    }, 2_000);
    return () => {
      if (pollRef.current) clearInterval(pollRef.current);
    };
  }, [refresh]);

  // Queue position + pause state: fetch pipeline/meta for the queued, the
  // draft, AND the decision-queued banner (the queue_paused flag warns on
  // all of them — a draft's Start queues into the same queue, and a
  // decision's resume waits for the same slots), and the queue items while
  // queued (the position banner) or paused at a decision point (the
  // decision-queued banner). The queue is sorted with the SHARED comparator
  // (lib/queue.ts — the queue worker's dispatch order, so the banners'
  // "position N of M" always matches the Issues page's queue ranks) and this
  // thread's spot found. A decision-queued thread's banner shows only while
  // its queue item carries a resume payload (the dispatcher deletes the
  // item the moment it resumes the thread). Anything else (stale state from
  // a thread switch, or a status without a banner) shows the defaults.
  useEffect(() => {
    const st = state?.values?.status ?? "";
    const isQueued = st === "queued";
    const isDeciding = st === "escalated" || st === "awaiting_gate";
    if (
      stateThreadRef.current !== threadId ||
      (!isQueued && st !== "draft" && !isDeciding)
    ) {
      setQueuePosition(null);
      setQueuePaused(false);
      setDecisionQueued(null);
      decisionQueuedRef.current = false;
      return;
    }
    let cancelled = false;
    const clear = () => {
      setQueuePosition(null);
      setQueuePaused(false);
      setDecisionQueued(null);
      decisionQueuedRef.current = false;
    };
    (async () => {
      try {
        // Meta for every banner status; queue items only while queued or
        // paused at a decision point (a draft has no position to show).
        const [items, metaItems] = await Promise.all([
          isQueued || isDeciding
            ? storeSearch(QUEUE_NS, 500)
            : Promise.resolve([] as StoreItem[]),
          storeSearch(META_NS, 100),
        ]);
        if (cancelled) return;
        setQueuePaused(isPausedMeta(metaItems));
        const ordered = [...items].sort((a, b) =>
          compareQueueOrder(
            String(
              (a.value as { enqueued_at?: string } | null)?.enqueued_at ?? "",
            ),
            a.key,
            String(
              (b.value as { enqueued_at?: string } | null)?.enqueued_at ?? "",
            ),
            b.key,
            (a.value as { order?: number } | null)?.order,
            (b.value as { order?: number } | null)?.order,
          ),
        );
        const idx = ordered.findIndex((i) => i.key === threadId);
        const spot =
          idx >= 0 ? { position: idx + 1, total: ordered.length } : null;
        if (isQueued) {
          setQueuePosition(spot);
          setDecisionQueued(null);
          decisionQueuedRef.current = false;
          return;
        }
        if (!isDeciding) {
          // A draft: the pause flag alone drives its banner.
          setQueuePosition(null);
          setDecisionQueued(null);
          decisionQueuedRef.current = false;
          return;
        }
        // Paused at a decision point: the banner shows ONLY while the item
        // carries a parsable resume payload (a stray plain item there is
        // garbage the worker prunes — the card stays the only path). The
        // payload's action names the registered decision in the receipt.
        const found = idx >= 0 ? ordered[idx] : null;
        const decision = found
          ? queuedDecisionFromResume(
              (found.value as { resume?: unknown } | null)?.resume,
            )
          : null;
        setDecisionQueued(decision && spot ? { ...spot, decision } : null);
        decisionQueuedRef.current = !!decision && spot !== null;
      } catch {
        // A store blip defaults to not paused — the worker's own tolerance
        // (missing/malformed flag = dispatch normally).
        if (!cancelled) clear();
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [state, threadId]);

  /** Queue a DRAFT issue: Start no longer launches a run directly — it
   * puts the issue into the FIFO queue (status ``draft -> queued`` + one
   * store item) and the queue worker starts it when a concurrency slot
   * frees. State FIRST, item last: an item only ever exists for a thread
   * that is verifiably ``queued``; a failed item write rolls the status
   * back to ``draft`` so the Start button stays the retry. No run is
   * created here — the dispatcher owns starting. */
  async function enqueueThread() {
    setActing(true);
    actingRef.current = true;
    setError(null);
    // Captured, not set directly: refresh() clears the error banner on
    // success, so a failure set inside the catch would be wiped by the
    // finally's refresh — decide()'s ordering (error AFTER the refresh) is
    // what keeps a failed enqueue visible.
    let failure: string | null = null;
    try {
      // Guard: re-read the state — only a draft can be queued (belt and
      // braces against a stale tab / a double press; the button only
      // renders for drafts).
      const cur = await fetch(`/api/aegra/threads/${threadId}/state`);
      if (!cur.ok) throw new Error(`state fetch failed: ${cur.status}`);
      const curStatus =
        ((await cur.json()) as { values?: { status?: string } }).values?.status ?? "";
      if (curStatus !== "draft") {
        throw new Error(
          `cannot queue: the issue's status is "${curStatus || "unknown"}", not draft`,
        );
      }
      // 1. draft -> queued (the same direct state write the new-issue page
      //    uses for drafts).
      const sRes = await fetch(`/api/aegra/threads/${threadId}/state`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ values: { status: "queued" } }),
      });
      if (!sRes.ok) {
        throw new Error(
          `state update failed: ${sRes.status} ${(await sRes.text()).slice(0, 200)}`,
        );
      }
      // 2. The queue item (FIFO key: enqueued_at = the moment Start was
      //    pressed). On failure the status rolls back to draft — the user
      //    sees the error and can press Start again.
      try {
        await storePut(QUEUE_NS, threadId, { enqueued_at: new Date().toISOString() });
      } catch (e) {
        try {
          await fetch(`/api/aegra/threads/${threadId}/state`, {
            method: "POST",
            headers: { "content-type": "application/json" },
            body: JSON.stringify({ values: { status: "draft" } }),
          });
        } catch {
          /* best effort — the error below is what the user sees */
        }
        throw new Error(
          `queue write failed: ${e} — rolled back to draft; press Start to retry`,
        );
      }
      // The thread is queued now, not a draft — drop it from the draft index.
      // Best effort: a lost delete self-heals because the worker's reconcile
      // sweep prunes index items whose thread is no longer "draft".
      try {
        await storeDelete(DRAFTS_NS, threadId);
      } catch {
        /* best effort — the sweep is the backstop */
      }
      // Mirror the status flip (best effort): patch the EXISTING item so
      // "All issues" shows the issue as queued without waiting for the
      // reconcile; `thread_updated_at: ""` forces its next-tick refresh.
      // No item yet — leave it to the reconcile's backfill (a partial item
      // would show fallback fields until the refresh lands).
      try {
        const cur = (await storeGet(THREADS_NS, threadId)) as
          | { values?: Record<string, unknown> }
          | null;
        if (cur && typeof cur === "object") {
          await storePut(THREADS_NS, threadId, {
            ...cur,
            values: { ...(cur.values ?? {}), status: "queued" },
            thread_updated_at: "",
            mirrored_at: new Date().toISOString(),
          });
        }
      } catch {
        /* best effort — the reconcile converges */
      }
      toast({
        variant: "success",
        title: "Queued",
        description: "The pipeline starts when a queue slot frees.",
      });
    } catch (e) {
      failure = String(e);
    } finally {
      setActing(false);
      actingRef.current = false;
      // refresh() clears the error banner on success — the failure is set
      // AFTER it (below), so a failed enqueue is never silently swallowed.
      await refresh();
    }
    if (failure) setError(failure);
  }

  /** Stop a QUEUED issue: unqueue it and demote it back to ``draft`` so the
   * user can edit it or re-queue it later. The mirror of enqueueThread —
   * STATE FIRST, ITEM LAST: the queue worker prunes items whose thread is no
   * longer ``queued``, so a lost delete self-heals on the worker's next tick.
   * If the dispatcher slips past the state guard in the tick window and
   * starts the run anyway, the race is surfaced — never claimed as a clean
   * stop. */
  async function dequeueThread() {
    setActing(true);
    actingRef.current = true;
    setError(null);
    // Captured, not set directly: refresh() clears the error banner on
    // success, so a failure set inside the catch would be wiped by the
    // finally's refresh — decide()'s ordering (error AFTER the refresh) is
    // what keeps a failed stop visible.
    let failure: string | null = null;
    try {
      // Guard: re-read the state — only a queued issue can be stopped (belt
      // and braces against a stale tab or the dispatcher having started it).
      const cur = await fetch(`/api/aegra/threads/${threadId}/state`);
      if (!cur.ok) throw new Error(`state fetch failed: ${cur.status}`);
      const curStatus =
        ((await cur.json()) as { values?: { status?: string } }).values?.status ?? "";
      if (curStatus !== "queued") {
        throw new Error(
          `cannot stop: the issue's status is "${curStatus || "unknown"}", not queued`,
        );
      }
      // 1. queued -> draft: the demote that makes the queue item stale (the
      //    worker prunes it; the draft banner's Edit button comes back).
      const sRes = await fetch(`/api/aegra/threads/${threadId}/state`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ values: { status: "draft" } }),
      });
      if (!sRes.ok) {
        throw new Error(
          `state update failed: ${sRes.status} ${(await sRes.text()).slice(0, 200)}`,
        );
      }
      // 2. The queue item — best effort: a lost delete self-heals because the
      //    worker prunes non-``queued`` entries on its next tick (same
      //    reasoning as startThreadNow's delete).
      try {
        await storeDelete(QUEUE_NS, threadId);
      } catch {
        /* best effort — the worker prunes stale entries anyway */
      }
      // Re-index as a draft (it IS one again) so the exhaustive "Not in
      // queue" list shows it. Best effort: the worker's reconcile sweep only
      // prunes stale items and never creates missing ones, so a failed write
      // leaves the issue out of the draft list until it is touched again (it
      // stays visible in "All issues").
      try {
        await storePut(DRAFTS_NS, threadId, {
          draft_since: new Date().toISOString(),
        });
      } catch {
        /* best effort */
      }
      // Mirror the demotion (best effort): patch the EXISTING item so "All
      // issues" shows the issue as a draft again without waiting for the
      // reconcile; `thread_updated_at: ""` forces its next-tick refresh.
      // No item yet — leave it to the reconcile's backfill.
      try {
        const cur = (await storeGet(THREADS_NS, threadId)) as
          | { values?: Record<string, unknown> }
          | null;
        if (cur && typeof cur === "object") {
          await storePut(THREADS_NS, threadId, {
            ...cur,
            values: { ...(cur.values ?? {}), status: "draft" },
            thread_updated_at: "",
            mirrored_at: new Date().toISOString(),
          });
        }
      } catch {
        /* best effort — the reconcile converges */
      }
      // 3. Race check: the dispatcher may have slipped past the state guard
      //    in the tick window and started the run. Surface it instead of
      //    silently claiming success. Best effort — a failed runs fetch must
      //    not fail the dequeue itself.
      try {
        const runsRes = await fetch(`/api/aegra/threads/${threadId}/runs`);
        if (runsRes.ok) {
          const runs = (await runsRes.json()) as { run_id: string; status: string }[];
          if (runs.some((r) => r.status === "running" || r.status === "pending")) {
            failure =
              "the dispatcher started the issue just before the stop arrived — Stop the running node or delete the issue if you don't want it";
          }
        }
      } catch {
        /* best effort */
      }
      if (!failure) {
        toast({
          variant: "success",
          title: "Unqueued",
          description: "Back to draft — edit it or press Start to queue it again.",
        });
      }
    } catch (e) {
      failure = String(e);
    } finally {
      setActing(false);
      actingRef.current = false;
      // refresh() clears the error banner on success — the failure is set
      // AFTER it (below), so a failed stop is never silently swallowed.
      await refresh();
    }
    if (failure) setError(failure);
  }

  /** Start a QUEUED issue NOW — the explicit human override: delete the
   * queue item (best-effort; a lost delete self-heals because the worker
   * prunes non-``queued`` entries) and start the run immediately,
   * bypassing the concurrency limit. Plain ``input`` restarts from the
   * first stage; wait briefly for the state to flip off "queued" so the
   * poller hands over to the run. */
  async function startThreadNow() {
    setActing(true);
    actingRef.current = true;
    setError(null);
    let failure: string | null = null;
    try {
      try {
        await storeDelete(QUEUE_NS, threadId);
      } catch {
        /* best effort — the worker prunes stale entries anyway */
      }
      const res = await fetch(`/api/aegra/threads/${threadId}/runs`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          assistant_id: "pipeline",
          input: { status: "planning" },
        }),
      });
      if (!res.ok) {
        throw new Error(`start failed: ${res.status} ${(await res.text()).slice(0, 200)}`);
      }
      // Hand the page over to the run: poll until the status flips off
      // "queued" (bounded — a run that died before its first checkpoint
      // leaves the queued banner in place for a retry).
      for (let i = 0; i < 5; i++) {
        await new Promise((r) => setTimeout(r, 600));
        const next = await refresh();
        if (!next || (next.values?.status ?? "") !== "queued") break;
      }
    } catch (e) {
      failure = String(e);
    } finally {
      setActing(false);
      actingRef.current = false;
      await refresh();
    }
    if (failure) setError(failure);
  }

  // The thread's pipeline config — the SAME pipeline the issue will run,
  // including DRAFT and QUEUED issues: their pins are NAME-ONLY until the
  // issue starts (the server snapshots the pin only at start), and the old
  // single broad, CAPPED store search (prefix "pipeline", limit 300) could
  // miss the pin or the config a name-only pin points at once the unbounded
  // pipeline/* namespaces (outputs/sessions/pins/…) grow past the cap — the
  // display silently degraded to a stub/default pipeline "until start".
  // lib/thread-config.ts mirrors the server's resolution order exactly
  // (pinned snapshot > pinned name > legacy version > default pointer >
  // legacy latest > built-in default) with TARGETED per-item reads and
  // writes NOTHING (a read must never re-create a pin). Drives the node
  // panels; the resolver never rejects (every store failure degrades to the
  // built-in default), so ``stages`` is never null after this lands.
  useEffect(() => {
    let cancelled = false;
    (async () => {
      const resolved = await resolveThreadConfig(threadId);
      if (cancelled) return;
      setStages(resolved.config.stages ?? null);
      setConfigName(resolved.label);

      // The model in use: the resolved config's agent-stage work.model ONLY
      // — the store default is gone (the system picks from the Settings
      // priority list when a stage's model is "auto"). A pin carrying
      // "auto" displays as "auto (current)". A store blip here leaves the
      // model unset (the pickers show no model) rather than losing the
      // resolved pipeline.
      const pinModel = resolved.config.stages
        ?.find((s) => AGENT_STAGE_KINDS.has(s.kind) && s.work?.model)?.work?.model;
      if (!cancelled) {
        setCurrentModel(
          (typeof pinModel === "string" && pinModel.trim()) || null,
        );
      }

      // The GitHub owner (commits link on the implement panel) — a targeted
      // read (pipeline/github -> config) replaces the old scan of the broad
      // search results; same tolerance as the model default above.
      let owner: string | null = null;
      try {
        const gh = (await storeGet(["pipeline", "github"], "config")) as
          | { owner?: string }
          | null;
        if (typeof gh?.owner === "string") owner = gh.owner;
      } catch {
        /* leave unset — display tolerance */
      }
      if (!cancelled) {
        setGhOwner(owner);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [threadId]);

  // The stranded shape (see ``strandedGuidance``): an earlier run ERRORED
  // while its interrupt stayed pending, so Aegra refuses every resume. The
  // latest run being "error" IS the shape (Aegra orders runs newest-first);
  // the resume gate it trips is ``thread.status == "interrupted"`` (a run
  // that errored finalizes the thread to "error"). A failed fetch degrades
  // to "not stranded" — the queue + the worker's stranded prune (a loud
  // server-side log) remain the backstop.
  async function threadIsStranded(): Promise<boolean> {
    try {
      const res = await fetch(`/api/aegra/threads/${threadId}/runs`);
      if (!res.ok) return false;
      const runs = (await res.json()) as { status?: string }[];
      return runs[0]?.status === "error";
    } catch {
      return false;
    }
  }

  /** Issue #46 — the pause-first gate's FRESH reads (belt-and-braces against
   * a stale tab / poll — the enqueueThread pattern). ``decisionIsRegistered``:
   * the queue item carrying a parsable ``resume`` payload IS the registered
   * state (the same shape the decision-queued banner reads). A failed read
   * degrades to "not registered" — the write itself fails loudly if the store
   * is down, and a FIRST decision must never be blocked by a store blip.
   * ``queueIsStopped``: the meta flag (literal true — the shared isPausedMeta
   * semantics the worker and the banners use). A failed read degrades to NOT
   * stopped — refusing the change is the safe default (a false refusal is
   * recoverable with a retry; a false allow can bury the decision). */
  async function decisionIsRegistered(): Promise<boolean> {
    try {
      const item = (await storeGet(QUEUE_NS, threadId)) as
        | { resume?: unknown }
        | null;
      return !!item && !!queuedDecisionFromResume(item.resume);
    } catch {
      return false;
    }
  }

  async function queueIsStopped(): Promise<boolean> {
    try {
      return isPausedMeta(await storeSearch(META_NS, 100));
    } catch {
      return false;
    }
  }

  /** Stop / resume the WHOLE queue from the thread page (issue #46) — the
   * same flag the Issues page's queue controls write (pipeline/meta →
   * queue_paused, the shared PAUSED_KEY). The decision-registered banner
   * needs the control right here: changing a registered decision requires
   * the queue to be STOPPED (the dispatcher can consume the item on any
   * tick), so the protocol's first step must be reachable without leaving
   * the decision. The local flip lands IMMEDIATELY — the banner and the
   * copy react without waiting for the poller (the queue-position effect's
   * re-read converges to the same value). */
  async function toggleQueuePause() {
    setActing(true);
    const next = !queuePaused;
    try {
      await storePut(META_NS, PAUSED_KEY, { paused: next });
      setQueuePaused(next);
      toast({
        variant: "success",
        title: next ? "Queue paused" : "Queue resumed",
        description: next
          ? "No new issues will start — running issues are unaffected. Takes effect on the dispatcher's next tick."
          : "The dispatcher starts queued issues again from its next tick.",
      });
    } catch (e) {
      toast({
        variant: "error",
        title: "Could not update the queue",
        description: String(e),
      });
    } finally {
      setActing(false);
      await refresh();
    }
  }

  // One decision channel for both interrupt kinds: gate decisions
  // ({action, note, reject_target?}) and escalation decisions ({action, feedback?, model?,
  // command?}). ``command`` (a shell-stage retry override) passes through to
  // the resume payload untouched — the backend consumes it from state.
  //
  // Most NON-TERMINAL decisions (gate reject; escalation continue/restart)
  // no longer resume the run directly: the paused thread RELEASED its slot
  // the moment it interrupted (a human decision must not hold one), so an
  // immediate resume could push active work past the concurrency limit. The
  // decision instead RE-QUEUES the thread AT THE TOP (order 0 + the resume
  // payload — a DECISION item) and the queue worker resumes it when a slot
  // frees — concurrency respected. CHANGING a registered decision overwrites
  // the item (same key; last decision wins) ONLY with the queue STOPPED —
  // the pause-first gate below (issue #46): the dispatcher can consume the
  // item on any tick, and an overwrite racing that consumption buries the
  // change silently.
  //
  // The PR gate's merge-triggering decisions are the deliberate exception:
  // approve/skip (plus the legacy merge aliases) route into the compiler's
  // internal merge node, so they resume immediately and never wait for a
  // dispatcher slot. A conflicting merge still takes the existing PR-stage
  // bounce/re-approval path; only the pre-merge queue wait is removed.
  //
  // So is the gate card's ESCALATE decision (issue #53): its resume carries
  // NO agent compute — the graph runs the deterministic gate node into the
  // escalation decision point and interrupts again — so escalation is
  // immediate like the merge bypass, never queued behind a dispatcher slot.
  //
  // TERMINAL decisions (escalation cancel / done) keep the immediate
  // stream: closing an issue must never wait behind a full queue, and
  // their resume run only cleans up (no agent compute — terminal at the
  // end, never slot-counted). TERMINAL closes and the immediate PR-gate
  // merge / gate-escalate resumes ride the SAME pause-first gate when a
  // decision is already registered — exactly one resume path exists; the
  // bypass only removes the queue wait.
  async function decide(decision: {
    action: string;
    note?: string | null;
    issue?: string;
    feedback?: string;
    model?: string;
    command?: string;
    reject_target?: string | null;
  }) {
    setActing(true);
    actingRef.current = true;
    setError(null);
    const controller = new AbortController();
    // A rejection the server returned for the run creation itself (the run
    // was never created) — surfaced below, and for terminal escalation
    // decisions converted into a direct close. Anything else thrown
    // mid-stream is the normal disconnect noise the state poll absorbs (the
    // run's outcome renders from the checkpointed state, not this stream).
    let rejection: { status: number; body: string } | null = null;
    // The stranded pre-check caught the shape BEFORE queueing or starting
    // the immediate merge/escalate resume (no new item written, no receipt
    // to revert) — the guidance is set after the finally's refresh (which
    // clears the error banner on success).
    let strandedPre = false;
    // Issue #46: whether THIS call overwrites a REGISTERED decision (the
    // fresh queue-item read at the top of the try) — the residual-race
    // check after the write runs on the change path only.
    let decisionChange = false;
    const stageList = stages ?? FALLBACK_STAGES;
    const pendingInterrupt = state?.interrupts?.[0];
    const interruptKind = pendingInterrupt
      ? ((pendingInterrupt.value as { kind?: string }).kind ?? null)
      : null;
    const mergeGateDecision = isMergeGateDecision(
      decision.action,
      interruptKind,
      stageList,
    );
    const escalateGateDecision = isEscalateGateDecision(
      decision.action,
      interruptKind,
      stageList,
    );
    const terminal = decision.action === "cancel" || decision.action === "done";
    setActingLabel(
      terminal
        ? "Closing issue…"
        : mergeGateDecision
          ? "Merging PR…"
          : escalateGateDecision
            ? "Escalating…"
            : `Registering ${decisionActionLabel(decision.action)} decision…`,
    );
    try {
      // The pause-first gate (issue #46): a decision CHANGE — overwriting a
      // registered decision item — must not race the dispatcher, which can
      // consume the item on ANY tick (its pause check happens once per
      // tick). Refuse the overwrite while the queue runs; the user stops
      // the queue first (the banner's toggle or the Issues page), then
      // chooses again. FRESH reads both (see decisionIsRegistered /
      // queueIsStopped). BEFORE the model override: a refused change must
      // not rewrite the issue's pinned config either. Terminal decisions
      // ride the same gate — exactly one resume path exists.
      decisionChange = await decisionIsRegistered();
      if (decisionChange && !(await queueIsStopped())) {
        rejection = { status: 0, body: PAUSE_FIRST_GUIDANCE };
      }
      // Model override on escalation: rewrite this thread's pinned config
      // snapshot (agent stages' work.model) BEFORE re-queueing/resuming —
      // the factory reads the pin each run, and reused sessions reconcile
      // to the new model. The decision itself carries no model (already
      // applied). Skipped when the pause-first gate refused the change
      // (``rejection`` set — a refused change rewrites nothing).
      const { model, ...resumeDecision } = decision;
      if (!rejection && model) {
        try {
          await applyModelToPin(model);
          // A manual model choice answers the degraded-load warning: record
          // its dismissal (display-level; the state warning itself stays
          // keyed by ``at`` so a LATER auto warning still re-surfaces).
          // Best effort — losing the dismissal must not fail the decision.
          try {
            const dismissed = await dismissModelWarning(
              threadId,
              state?.values?.model_warning,
              model,
              "user_choice",
            );
            setWarningDismissal(dismissed);
          } catch {
            // best effort
          }
        } catch (e) {
          rejection = { status: 0, body: `Model override failed: ${e}` };
        }
      }
      if (!rejection && (terminal || mergeGateDecision || escalateGateDecision)) {
        // Terminal closes, PR-gate merge decisions, and the gate card's
        // Escalate decision share the immediate resume path. A merge decision
        // must not wait for a dispatcher slot: its first graph step is the
        // deterministic merge node; an escalate resume carries NO agent
        // compute — it only moves the thread to the escalation decision
        // point. Keep the stranded pre-check here too — the immediate
        // stream's 400 is the late fallback, not the primary signpost.
        if ((mergeGateDecision || escalateGateDecision) && (await threadIsStranded())) {
          strandedPre = true;
        } else {
          if (mergeGateDecision || escalateGateDecision) {
            // A previous decision may still have a queue item for this
            // thread. Clear the local receipt first, then best-effort delete
            // the item so the dispatcher cannot resume a stale payload after
            // the immediate run has moved on.
            setDecisionQueued(null);
            decisionQueuedRef.current = false;
            try {
              await storeDelete(QUEUE_NS, threadId);
            } catch {
              // Best effort: the immediate resume is the required action. A
              // failed delete leaves the worker's kind/status guards to
              // prune the stale item on its next tick.
            }
          }
          // Drain the resumed run's stream: liveness + early error surfacing.
          // Run activity itself comes from the checkpointed state timeline
          // (the poller refreshes while ``actingRef`` is set), so the history
          // survives reloads instead of living only in this browser session.
          for await (const _evt of streamRun(
            threadId,
            { command: { resume: resumeDecision } },
            controller.signal,
          )) {
            // intentionally empty — state polling renders the activity
          }
        }
      } else if (!rejection) {
        // Stranded pre-check: queueing a decision on a stranded thread
        // would only bounce — the worker's resume gets the 400 "Cannot
        // resume", the item is pruned with a server-side log, and the
        // banner silently reverts with no on-page explanation. Check
        // FIRST and show the guidance instead (the signpost the old
        // immediate-resume 400 used to surface).
        if (await threadIsStranded()) {
          strandedPre = true;
        } else {
          // Queue at the top: one DECISION item (order 0 + the resume
          // payload — the exact shape the worker dispatches). The thread's
          // status stays at its decision point until the dispatcher resumes
          // it; the decision-queued banner takes over from here.
          try {
            await storePut(QUEUE_NS, threadId, {
              enqueued_at: new Date().toISOString(),
              order: 0,
              resume: resumeDecision,
            });
          } catch (e) {
            rejection = { status: 0, body: `queue write failed: ${e}` };
          }
          // Residual race (issue #46) — the CHANGE path only: a dispatcher
          // tick that passed its pause check BEFORE the stop landed could
          // consume the OLD decision within that tick's window (the store
          // is a plain KV — no conditional writes — so the UI cannot make
          // the two writers atomic). Best-effort post-write check (the
          // dequeueThread race-check pattern): if the item is gone or a run
          // started, the pipeline resumed with the PREVIOUS decision —
          // surface it, never claim a clean "Decision changed". A failed
          // check must never fail the write itself.
          if (!rejection && decisionChange) {
            try {
              const item = (await storeGet(QUEUE_NS, threadId)) as
                | { resume?: unknown }
                | null;
              const consumed =
                !item || !queuedDecisionFromResume(item.resume);
              let runStarted = false;
              if (!consumed) {
                const runsRes = await fetch(
                  `/api/aegra/threads/${threadId}/runs`,
                );
                if (runsRes.ok) {
                  const runs = (await runsRes.json()) as { status?: string }[];
                  runStarted = runs.some(
                    (r) => r.status === "running" || r.status === "pending",
                  );
                }
              }
              if (consumed || runStarted) {
                rejection = { status: 0, body: DECISION_RACE_GUIDANCE };
              }
            } catch {
              /* best effort — a failed check must never fail the write */
            }
          }
        }
      }
    } catch (e) {
      if (e instanceof RunStreamHttpError) {
        rejection = { status: e.status, body: e.body };
      }
      // Else: a stream disconnect — normal for long gate waits; the poller
      // renders the run's outcome (deliberately no error noise here).
    } finally {
      controller.abort();
      setActing(false);
      setActingLabel(null);
      actingRef.current = false;
      // refresh() clears the error banner on success — any rejection is set
      // AFTER it (below), so a failed decision is never silently swallowed.
      await refresh();
    }
    if (strandedPre) {
      // The pre-check caught the stranded shape BEFORE queueing or starting
      // the immediate merge — no new item was written and no receipt will
      // revert. Show the guidance (after the finally's refresh, which
      // clears the error banner on success).
      setError(strandedGuidance(decision.action));
      return;
    }
    if (!rejection) {
      if (mergeGateDecision) {
        toast({
          variant: "success",
          title: "Merge started immediately",
          description:
            "The PR gate decision resumed now — the merge is running without waiting for a queue slot.",
        });
      } else if (escalateGateDecision) {
        toast({
          variant: "success",
          title: "Escalated immediately",
          description:
            "The gate decision resumed now — the issue moved to the escalation decision point without waiting for a queue slot.",
        });
      } else if (!terminal) {
        const label = decisionActionLabel(decision.action);
        const previousAction = decisionQueued?.decision.action ?? null;
        toast({
          variant: "success",
          title:
            previousAction && previousAction !== decision.action
              ? `Decision changed: ${label}`
              : `Decision registered: ${label}`,
          description:
            "The decision is queued at the top — the pipeline resumes at the next free slot. To change it, stop the queue first, then decide again below.",
        });
      }
      return;
    }
    if (rejection.status === 0) {
      // Pre-flight failure — the pause-first gate's refusal, the model
      // override, the queue write, or the residual-race check: the decision
      // never reached the pipeline (or the pipeline resumed with the
      // PREVIOUS decision — the race guidance says exactly that).
      setError(rejection.body);
      return;
    }
    // Stranded thread: an earlier run errored while its interrupt stayed
    // pending, so Aegra refuses every resume ("Cannot resume: thread is
    // not in interrupted state"). Queued decisions pre-check the stranded
    // shape BEFORE writing their item (above). The immediate paths reach
    // this 400 only as a late fallback: terminal closes it directly, and a
    // PR-gate merge / gate-escalate resume shows the same guidance a
    // pre-check would have shown instead of the generic rejection copy.
    const stranded = rejection.status === 400 && /cannot resume/i.test(rejection.body);
    if (stranded && (mergeGateDecision || escalateGateDecision)) {
      setError(strandedGuidance(decision.action));
      return;
    }
    if (
      stranded &&
      (decision.action === "cancel" || decision.action === "done")
    ) {
      await closeIssueDirectly(decision.action);
      return;
    }
    setError(`Decision rejected (${rejection.status}): ${rejectionText(rejection)}`);
  }

  /** Close the issue WITHOUT the graph — the stranded-thread fallback for
   * the escalation card's terminal decisions (cancel / mark done). Mirrors
   * the graph's terminal branches as closely as the bypass allows: the same
   * status + escalation_choice, the same cleanup (cancel: worktrees AND
   * branch, like the graph's cancel branch; done: worktrees only — the
   * branch is retained), and a timeline event so Run activity shows the
   * close. The state update writes a fresh checkpoint, which clears the
   * pending interrupt — the decision card disappears. (The pipeline page's
   * cancel-on-config-delete uses the same bypass pattern.) Best-effort:
   * cleanup failures toast, never block the close. */
  async function closeIssueDirectly(action: "cancel" | "done") {
    const status = action === "cancel" ? "cancelled" : "done";
    try {
      // Idempotency: another tab/session may have closed the issue already
      // (the same click can race two clients through the proxy) — a terminal
      // status means there is nothing left to do; the refresh below renders
      // the closed state.
      const cur = await fetch(`/api/aegra/threads/${threadId}/state`);
      if (cur.ok) {
        const curValues = ((await cur.json()) as { values?: { status?: string } })
          .values ?? {};
        if (curValues.status === "cancelled" || curValues.status === "done") {
          return;
        }
      }
      // 1. Stop any active run so nothing keeps writing to the thread. A run
      //    paused at an interrupt is included: the terminal state write below
      //    must not leave it frozen at "interrupted" (that would keep the
      //    thread in Aegra's busy/interrupted candidate sets forever, making
      //    every state-fetch pass pay for it). The cancel is best-effort —
      //    if Aegra refuses an interrupted run, the worker's zombie sweep is
      //    the backstop.
      try {
        const runsRes = await fetch(`/api/aegra/threads/${threadId}/runs`);
        if (runsRes.ok) {
          const runs = (await runsRes.json()) as {
            run_id: string;
            status: string;
          }[];
          const active = runs.find((r) =>
            ["running", "pending", "interrupted"].includes(r.status),
          );
          if (active) {
            await fetch(
              `/api/aegra/threads/${threadId}/runs/${active.run_id}/cancel`,
              { method: "POST" },
            );
          }
        }
      } catch {
        // best effort — the state write below is what matters
      }
      // 2. Clean the workspaces while the state still names them: cancel
      //    force-stops the issue's OpenCode sessions FIRST (the agents must
      //    stop editing), then takes the worktrees AND the branch (the merged
      //    PR is the record); done keeps the branch (the work may be wanted).
      const cleanup = await cleanupIssueWorktrees(threadId, {
        keepBranch: action === "done",
        stopSessions: action === "cancel",
      });
      // 3. Write the terminal state — the timeline channel's `add` reducer
      //    appends the event to the checkpointed history.
      const res = await fetch(`/api/aegra/threads/${threadId}/state`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          values: {
            status,
            escalation_choice: action,
            // Terminal metadata (issue #35): every writer of a terminal
            // status records when it happened — the issue's "time taken".
            completed_at: new Date().toISOString(),
            timeline: [
              {
                node: action === "cancel" ? "escalated" : "done",
                at: new Date().toISOString(),
                delta: {
                  status,
                  note: "closed directly — the pipeline could not be resumed",
                },
              },
            ],
          },
        }),
      });
      if (!res.ok) {
        throw new Error(
          `state update failed: ${res.status} ${(await res.text()).slice(0, 160)}`,
        );
      }
      toast({
        variant: "success",
        title: action === "cancel" ? "Issue cancelled" : "Issue marked done",
        description:
          "The pipeline could not be resumed (an earlier run errored while it was paused), so the issue was closed directly — history kept" +
          (action === "cancel"
            ? ", worktrees and branch removed"
            : ", worktrees removed, branch retained") +
          ".",
      });
      if (cleanup && cleanup.failed.length > 0) {
        toast({
          variant: "error",
          title: "Worktree cleanup failed",
          description: cleanup.failed
            .map((f) => `${f.role} (${f.directory || "?"}): ${f.error}`)
            .join("; "),
        });
      }
    } catch (e) {
      toast({
        variant: "error",
        title: "Could not close the issue",
        description: String(e),
      });
      setError(String(e));
    } finally {
      await refresh();
    }
  }

  /** Escalation model override: rewrite the thread's pinned config snapshot
   * (``work.model`` on every agent stage) so the retry — and later rounds —
   * run on the chosen model. Falls back silently when no config is resolvable
   * (the decision then proceeds on the current model). */
  async function applyModelToPin(model: string) {
    const pins = await storeSearch(PINS_NS, 300);
    const pin = pins.find((i) => i.key === threadId);
    const pinVal = (pin?.value ?? {}) as { name?: string; config?: PipelineConfig };
    let cfg = pinVal.config;
    if (!cfg && pinVal.name) {
      const cfgs = await storeSearch(CONFIGS_NS, 300);
      cfg = cfgs.find((i) => i.key === pinVal.name)?.value as
        | PipelineConfig
        | undefined;
    }
    if (!cfg?.stages) return;
    const stages = cfg.stages.map((s) =>
      AGENT_STAGE_KINDS.has(s.kind)
        ? { ...s, work: { ...(s.work ?? {}), model } }
        : s,
    );
    await storePut(PINS_NS, threadId, {
      name: pinVal.name ?? cfg.name,
      config: { ...cfg, stages },
    });
  }

  /** Stop the running node: cancel the in-flight run, then start a follow-up
   * run carrying ``stop_request`` for the stage. The resumed work node bails
   * before any work (interrupting its OpenCode session) and escalates with
   * reason "stopped" — the SAME decision point as every escalation, so the
   * card below offers retry / restart / cancel as always.
   */
  async function stopNode(stageId: string) {
    setActing(true);
    actingRef.current = true;
    setError(null);
    // Captured, not set directly: refresh() clears the error banner on
    // success, so a failure set inside the catch would be wiped by the
    // finally's refresh — the failure is set AFTER it (decide()'s ordering).
    let failure: string | null = null;
    try {
      // Halt marker FIRST (event bus): the running node's wait loop reads it
      // — a blocked node bails at once instead of spinning to its stage
      // timeout. Best effort: the cancel + follow-up run below remain the
      // authoritative path (the node entry bails on stop_request).
      try {
        await storePut([...EVENTS_NS, threadId], "halt", {
          status: "stopped",
          at: new Date().toISOString(),
        });
      } catch {
        // best effort — the stop below still runs
      }
      // The run to cancel: the only active one on this thread.
      const runsRes = await fetch(`/api/aegra/threads/${threadId}/runs`);
      if (!runsRes.ok) throw new Error(`runs fetch failed: ${runsRes.status}`);
      const runs = (await runsRes.json()) as { run_id: string; status: string }[];
      const active = runs.find((r) => r.status === "running" || r.status === "pending");
      if (active) {
        const cancelRes = await fetch(
          `/api/aegra/threads/${threadId}/runs/${active.run_id}/cancel`,
          { method: "POST" },
        );
        if (!cancelRes.ok && cancelRes.status !== 404) {
          throw new Error(`cancel failed: ${cancelRes.status}`);
        }
      }
      // The stop run: a Command update carrying the flag for the stopped
      // stage. A Command update RESUMES the run's pending task (the node the
      // cancel just rolled back to) with the update applied — unlike plain
      // input, which restarts from the first stage. The resumed work node
      // sees the flag and bails into the escalation decision point.
      // Aegra may still be finalizing the cancel — retry briefly on failure.
      for (let attempt = 0; ; attempt++) {
        const res = await fetch(`/api/aegra/threads/${threadId}/runs`, {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            assistant_id: "pipeline",
            command: { update: { stop_request: stageId } },
          }),
        });
        if (res.ok) break;
        if (attempt >= 3) {
          throw new Error(
            `stop run failed: ${res.status} ${(await res.text()).slice(0, 120)}`,
          );
        }
        await new Promise((r) => setTimeout(r, 700 * (attempt + 1)));
      }
    } catch (e) {
      failure = String(e);
    } finally {
      setActing(false);
      actingRef.current = false;
      // refresh() clears the error banner on success — the failure is set
      // AFTER it (below), so a failed stop is never silently swallowed.
      await refresh();
    }
    if (failure) setError(failure);
  }

  /** Delete the issue for good: cancel any active run, delete its worktrees
   * (the thread state names them — the graph only cleans up at ITS terminal
   * states), delete the thread, and remove its store side items (pin — so a
   * finished/dead thread never stays pinned to a config — plus its queue
   * item, session-tracking, and full-output items). Then leave for the issues
   * list. Best-effort on the side items and the worktrees: a failed cleanup
   * never blocks the deletion itself. */
  async function deleteIssue() {
    setDeleting(true);
    setError(null);
    try {
      // 1. cancel any active run so nothing keeps writing to the thread.
      try {
        const runsRes = await fetch(`/api/aegra/threads/${threadId}/runs`);
        if (runsRes.ok) {
          const runs = (await runsRes.json()) as { run_id: string; status: string }[];
          const active = runs.find((r) => r.status === "running" || r.status === "pending");
          if (active) {
            await fetch(`/api/aegra/threads/${threadId}/runs/${active.run_id}/cancel`, {
              method: "POST",
            });
          }
        }
      } catch {
        // best effort — the thread deletion below is what matters
      }
      // 1a. Halt marker (event bus): a node blocked in a stage's wait loop
      // reads it on its next store-check iteration and ENDS the run (no
      // escalation — the thread is going away) instead of git-ing against
      // the worktree about to be deleted beneath it. Best effort: the
      // deletion below is what matters.
      try {
        await storePut([...EVENTS_NS, threadId], "halt", {
          status: "deleted",
          at: new Date().toISOString(),
        });
      } catch {
        // best effort — the deletion below is what matters
      }
      // 1b. delete the issue's worktrees while the state still names them
      // (best effort — a cleanup failure is reported, never blocking).
      try {
        const cleanup = await cleanupIssueWorktrees(threadId);
        if (cleanup && cleanup.failed.length > 0) {
          toast({
            variant: "error",
            title: "Worktree cleanup failed",
            description: cleanup.failed
              .map((f) => `${f.role} (${f.directory || "?"}): ${f.error}`)
              .join("; "),
          });
        }
      } catch {
        // best effort — the thread deletion below is what matters
      }
      // 2. delete the thread (checkpoints included).
      const res = await fetch(`/api/aegra/threads/${threadId}`, { method: "DELETE" });
      if (!res.ok && res.status !== 404) {
        throw new Error(`thread delete failed: ${res.status} ${(await res.text()).slice(0, 120)}`);
      }
      // 3. remove the pin + per-thread side items (best effort).
      const removeSideItems = async (ns: string[]) => {
        try {
          const items = await storeSearch(ns, 500);
          for (const item of items) {
            if (item.namespace.includes(threadId)) {
              await storeDelete(item.namespace, item.key);
            }
          }
        } catch {
          // best effort
        }
      };
      try {
        await storeDelete(PINS_NS, threadId);
      } catch {
        // best effort
      }
      try {
        // Queue item (if the issue was queued): keeps the store clean
        // immediately — the worker prunes 404s anyway.
        await storeDelete(QUEUE_NS, threadId);
      } catch {
        // best effort
      }
      try {
        // Draft index item (if the issue was a draft): same — the worker's
        // reconcile sweep prunes the 404 anyway.
        await storeDelete(DRAFTS_NS, threadId);
      } catch {
        // best effort
      }
      try {
        // Thread-mirror item (if one existed): same — the worker's mirror
        // pass prunes the orphan anyway.
        await storeDelete(THREADS_NS, threadId);
      } catch {
        // best effort
      }
      await removeSideItems(SESSIONS_NS);
      await removeSideItems(OUTPUTS_NS);
      // The display-only model-warning dismissal (else it accumulates).
      await removeSideItems([...MODEL_WARNING_NS]);
      // The timing wrapper's live start markers (else they accumulate).
      await removeSideItems(NODES_NS);
      // The pipeline MCP bus items for this thread (else they accumulate):
      // the per-thread signals + the halt marker (namespaces carry the
      // thread id), and the session registry (keyed by session id — swept
      // by value.thread_id). Best effort, like everything above.
      await removeSideItems(MCP_SIGNALS_NS);
      await removeSideItems(EVENTS_NS);
      try {
        const regs = await storeSearch(MCP_REGISTRY_NS, 500);
        for (const item of regs) {
          const v = item.value as { thread_id?: string } | null;
          if (v && v.thread_id === threadId) {
            await storeDelete(MCP_REGISTRY_NS, item.key);
          }
        }
      } catch {
        // best effort
      }
      router.push("/issues");
    } catch (e) {
      setError(String(e));
      setDeleting(false);
    }
  }

  const values = state?.values ?? {};
  // A terminal issue never shows a pending decision: the direct close's fresh
  // checkpoint normally clears the interrupt, but should a stale one linger
  // the card must not re-appear over a closed issue — drop it from the view.
  const terminal = values.status === "done" || values.status === "cancelled";
  const interrupts = terminal ? [] : (state?.interrupts ?? []);
  const interrupt = interrupts[0];
  const modelWarning: ModelWarningRecord | null = terminal
    ? null
    : (values.model_warning ?? null);
  const modelWarningAt =
    typeof modelWarning?.at === "string" ? modelWarning.at : "";
  const modelWarningReason =
    typeof modelWarning?.reason === "string" ? modelWarning.reason : "";
  const modelWarningModel =
    typeof modelWarning?.model === "string" ? modelWarning.model : undefined;

  // The model currently in use: merge the LIVE store-tracked resolutions
  // (written before each agent execution waits) with the completed
  // ``stage_models`` state (committed when a node returns), newest ``at``
  // wins. Until the first agent stage resolves, the pin's configured model
  // (what the pickers show) stands in.
  const latestStageModel = mergeLatestStageModel(
    values.stage_models,
    sessionData.sessions,
  );

  // Panel highlighting, derived before the early return so the auto-open
  // effect below can run unconditionally:
  // - a pending gate highlights ITS panel and the node it reviews (the stage
  //   compiled right before it) and opens both;
  // - the node currently executing (the run's next node while no interrupt
  //   is up) gets its own accent highlight.
  const stageList = stages ?? FALLBACK_STAGES;
  const interruptKind = interrupt
    ? ((interrupt.value as { kind?: string }).kind ?? null)
    : null;
  const gateIdx =
    interruptKind !== null && interruptKind !== "escalation"
      ? stageList.findIndex((s) => s.kind === "gate" && s.id === interruptKind)
      : -1;
  const pendingGateId = gateIdx >= 0 ? stageList[gateIdx].id : null;
  const pendingSubjectId = gateIdx > 0 ? stageList[gateIdx - 1].id : null;
  // Escalation: the node the escalation came from (the stage "continue"
  // retries; manual gate escalations point at the gate) gets the same
  // warning highlight + auto-open as a pending gate's panels.
  const escalationValue =
    interruptKind === "escalation"
      ? ((interrupt?.value ?? {}) as { node?: string; gate?: string })
      : null;
  const escalationId = escalationValue
    ? escalationValue.node ?? escalationValue.gate ?? null
    : null;
  // The escalation's source stage — its kind decides the card's retry UI
  // (shell stages verify/deploy offer a command override, agent stages the
  // model picker + feedback), and the resolved command prefills it.
  const escalationSourceStage = escalationId
    ? stageList.find((s) => s.id === escalationId)
    : undefined;
  const escalationSourceCommand =
    escalationSourceStage?.kind === "verify"
      ? values.verify_command
      : escalationSourceStage?.kind === "deploy"
        ? values.deploy_command
        : undefined;
  const status = values.status ?? "";
  // A draft or QUEUED issue never shows a "running" node (its phantom `next`
  // names the first stage, but no run exists until the dispatcher starts it).
  const runningId =
    interrupts.length === 0 &&
    status !== "done" &&
    status !== "cancelled" &&
    status !== "draft" &&
    status !== "queued"
      ? (state?.next?.[0] ?? null)
      : null;
  // Stoppable: a WORK stage is running (gates pause with an interrupt;
  // merge/done/escalated are internal nodes, never targeted by the button).
  const stopTarget =
    runningId && stageList.some((s) => s.id === runningId && WORK_STAGE_KINDS.has(s.kind))
      ? runningId
      : null;

  // The warning's server: prefer the tracked session's role (the stage that
  // actually warned), else derive it from the stage kind (only ``test`` runs
  // on the test server; every agent warning stage otherwise uses dev).
  const warningNode = modelWarning?.node ?? "";
  const warnedStage = stageList.find((s) => s.id === warningNode);
  const warnedRole =
    sessionData.sessions[warningNode]?.role ??
    (warnedStage?.kind === "test" ? "test" : "dev");
  const warnedServer = sessionData.servers[warnedRole];
  const warnedUrl = warnedServer?.url;
  const warnedPassword = warnedServer?.password;
  const warningDismissed = isWarningDismissed(modelWarning, warningDismissal);

  // Load the store-backed dismissal whenever the warned resolution changes.
  // A missing item means "not dismissed"; a store failure degrades to visible
  // (never hide a warning because the dismissal read failed).
  useEffect(() => {
    // No warning: nothing to load. Leaving the previous record in state is
    // harmless (the banner is not rendered) and the next warning reloads by
    // its own ``at``; this keeps the effect free of synchronous renders.
    if (!modelWarningAt) return;
    let cancelled = false;
    void (async () => {
      try {
        const dismissal = await loadModelWarningDismissal(threadId);
        if (!cancelled) setWarningDismissal(dismissal);
      } catch {
        if (!cancelled) setWarningDismissal(null);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [threadId, modelWarningAt]);

  // Re-check the warning while it is on screen: ACTIVE check only (the
  // OpenCode server's running-session listing — no model generation, no
  // prompt-cache cost). When an ``all_in_use`` warning has an idle curated
  // model again, dismiss it; ``idle_unavailable`` would need the expensive
  // availability probe, so it clears on the next resolution or user choice.
  useEffect(() => {
    if (
      !modelWarningAt ||
      modelWarningReason !== "all_in_use" ||
      warningDismissed ||
      terminal ||
      !warnedUrl ||
      warnedPassword === undefined
    ) {
      return;
    }
    let cancelled = false;
    let timeout: number | undefined;

    const recheck = async () => {
      try {
        const [probeRes, metaValue] = await Promise.all([
          fetch("/api/servers/active-sessions", {
            method: "POST",
            headers: { "content-type": "application/json" },
            body: JSON.stringify({
              url: warnedUrl,
              password: warnedPassword,
            }),
          }),
          storeGet(META_NS, "models"),
        ]);
        if (!probeRes.ok) return; // cannot probe — leave the warning honest
        const payload = (await probeRes.json()) as {
          sessions?: { model?: string | null }[];
        };
        const meta = metaValue as { models?: unknown } | null;
        const curated = Array.isArray(meta?.models)
          ? meta.models.filter((m): m is string => typeof m === "string" && m !== "")
          : [];
        if (curated.length === 0) return;
        const counts: Record<string, number> = {};
        for (const session of payload.sessions ?? []) {
          if (session && typeof session.model === "string" && session.model) {
            counts[session.model] = (counts[session.model] ?? 0) + 1;
          }
        }
        const hasIdleModel = curated.some((model) => !counts[model]);
        if (!hasIdleModel || cancelled) return;
        const dismissal = await dismissModelWarning(
          threadId,
          {
            node: warningNode,
            reason: modelWarningReason,
            model: modelWarningModel,
            at: modelWarningAt,
          },
          undefined,
          "recheck_cleared",
        );
        if (!cancelled) setWarningDismissal(dismissal);
      } catch {
        // best effort — a failed probe must never dismiss the warning
      }
    };

    // A short first delay avoids probing the instant the banner lands, then
    // a steady cadence. Recursive scheduling keeps slow probes from stacking.
    const schedule = (delay: number) => {
      timeout = window.setTimeout(async () => {
        await recheck();
        if (!cancelled) schedule(MODEL_RECHECK_INTERVAL_MS);
      }, delay);
    };
    schedule(10_000);
    return () => {
      cancelled = true;
      if (timeout !== undefined) window.clearTimeout(timeout);
    };
  }, [
    threadId,
    modelWarningAt,
    warningNode,
    modelWarningReason,
    modelWarningModel,
    warningDismissed,
    terminal,
    warnedRole,
    warnedUrl,
    warnedPassword,
  ]);

  // The thread's created_at (the Aegra thread row — the issue's CREATION
  // time): ONE GET on mount for the header meta strip; hidden on failure
  // (display tolerance — the pipeline's own timing lives in the state).
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const res = await fetch(`/api/aegra/threads/${threadId}`);
        if (!res.ok) return;
        const thread = (await res.json()) as { created_at?: string };
        if (!cancelled && typeof thread.created_at === "string") {
          setCreatedAt(thread.created_at);
        }
      } catch {
        /* hidden on failure — display tolerance */
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [threadId]);

  // The running stage's live start marker (pipeline/nodes/<thread_id>):
  // refetched while a run is in flight — the `state` dep rides the 2s poll,
  // so the marker flips when the next attempt starts. setState only ever
  // happens in the async callback (never synchronously in the effect body);
  // staleness is gated at render time on the marker's thread+stage identity
  // and attempt number.
  useEffect(() => {
    if (!runActive || !runningId) return;
    let cancelled = false;
    (async () => {
      try {
        const value = (await storeGet([...NODES_NS, threadId], runningId)) as
          | { run?: number; started_at?: string }
          | null;
        if (cancelled) return;
        setNodeMarker(
          value && typeof value.started_at === "string"
            ? {
                thread: threadId,
                stage: runningId,
                run: typeof value.run === "number" ? value.run : -1,
                started_at: value.started_at,
              }
            : null,
        );
      } catch {
        if (!cancelled) setNodeMarker(null);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [runActive, runningId, threadId, state]);

  // DETERMINISTIC silent seed for the attention chime: the moment a
  // thread's first state render lands, record its CURRENT interrupt (if
  // any) as the per-thread mark — an already-paused thread seeds its
  // pending interrupt silently, a quiet thread seeds ``null``. The chime
  // effect below then always has a mark to diff against when an interrupt
  // ARRIVES. Without this dedicated seed, a quiet thread's first load
  // changes NO interrupt-driven effect dep (the interrupt stays undefined),
  // so the mark could go unseeded until some later dep (e.g. the stages
  // store-read) happened to re-run that effect — a millisecond race the
  // first arriving interrupt could fall into and get swallowed as "the
  // thread's first interrupt". Seeds once per thread (a thread switch
  // re-seeds for the incoming thread); the stale-state guard keeps an
  // outgoing thread's state from seeding the incoming one.
  useEffect(() => {
    if (!state) return; // wait for the first load
    if (stateThreadRef.current !== threadId) return; // stale state (thread switch)
    const mark = chimedInterruptRef.current;
    if (mark !== null && mark.thread === threadId) return; // seeded for this thread
    chimedInterruptRef.current = { thread: threadId, id: interrupt?.id ?? null };
  }, [state, threadId, interrupt?.id]);

  // Auto-open the panels a pause needs in view: a pending gate opens its own
  // panel AND its subject node's; an escalation opens its source node's.
  // Keyed on the interrupt id: collapsing a panel afterwards is respected
  // (the effect only fires when a NEW interrupt arrives / stages load).
  useEffect(() => {
    // Attention chime (human input needed): fires when a NEW interrupt id
    // arrives while the page is open — a gate pause or an escalation. The
    // dedicated seed effect above (declared first) has already recorded the
    // thread's interrupt at its first state render — silently for an
    // already-paused thread, ``null`` for a quiet one — so the FIRST
    // interrupt that arrives after the load always chimes. This effect
    // still skips while `state` is stale (a thread switch — the outgoing
    // thread's interrupt must not count as the incoming thread's), keeps
    // the silent-seed fallback for an unseeded mark, chimes exactly once
    // per id (the mark dedups re-runs), and never chimes for a decision
    // clearing the interrupt.
    if (stateThreadRef.current === threadId) {
      const mark = chimedInterruptRef.current;
      const freshThread = mark === null || mark.thread !== threadId;
      const interruptId = interrupt?.id ?? null;
      chimedInterruptRef.current = { thread: threadId, id: interruptId };
      if (!freshThread && interruptId !== null && mark.id !== interruptId) {
        playAttentionChime();
      }
    }
    const ids = pendingGateId
      ? [pendingGateId, pendingSubjectId]
      : escalationId
        ? [escalationId]
        : [];
    for (const id of ids) {
      if (!id) continue;
      const el = document.getElementById(`panel-${id}`) as HTMLDetailsElement | null;
      if (el) el.open = true;
    }
  }, [interrupt?.id, pendingGateId, pendingSubjectId, escalationId, stages, threadId]);

  // Auto-maximize a node WHEN IT STARTS RUNNING: the running node's panel
  // opens exactly once per run; the user can minimize it mid-run and it
  // re-opens only on that node's NEXT run. First load (and a thread switch)
  // opens the node if one is already running — visiting a live thread shows
  // the running node, not a mass-expand of history. Gates/escalations keep
  // the interrupt-driven behavior above.
  useEffect(() => {
    if (!state) return; // wait for the first load
    // Skip while `state` is stale (a thread switch happened but the new state
    // hasn't been fetched yet) — seeding then would record the OUTGOING
    // thread's run under the incoming thread and suppress its first open.
    if (stateThreadRef.current !== threadId) return;
    if (autoOpenedRunRef.current === null || autoOpenedRunRef.current.thread !== threadId) {
      autoOpenedRunRef.current = { thread: threadId, id: null };
    }
    // Nothing running (gate pause / run end): forget the last run so the next
    // run of any node — including the same one — opens its panel again.
    if (!runningId) {
      autoOpenedRunRef.current.id = null;
      return;
    }
    if (autoOpenedRunRef.current.id === runningId) return;
    // Resolve the stage kind; while the stages haven't loaded yet, leave the
    // run unmarked so a later poll handles it.
    const kind = stageList.find((s) => s.id === runningId)?.kind;
    if (!kind) return;
    autoOpenedRunRef.current.id = runningId;
    if (!WORK_STAGE_KINDS.has(kind)) return;
    const el = document.getElementById(`panel-${runningId}`) as HTMLDetailsElement | null;
    if (el) el.open = true;
  }, [state, stages, threadId, runningId, stageList]);

  // "Node finished" toasts: while a run is in flight the poller delivers new
  // timeline events — toast each one that lands (capped per poll, with a
  // summary toast for the rest). The first fetch — and every thread switch —
  // seeds the marker SILENTLY: pre-existing history never toasts. Escalated
  // events go red (carrying the error); everything else is a success toast.
  useEffect(() => {
    if (!state) return; // wait for the first load
    // Skip while `state` is stale (a thread switch happened but the new
    // state hasn't been fetched yet) — same guard as the auto-maximize.
    if (stateThreadRef.current !== threadId) return;
    const timeline = state.values?.timeline ?? [];
    if (lastTimelineRef.current === null || lastTimelineRef.current.thread !== threadId) {
      lastTimelineRef.current = { thread: threadId, len: timeline.length };
      return;
    }
    const seen = lastTimelineRef.current.len;
    if (timeline.length <= seen) return; // no new events (the timeline is append-only)
    lastTimelineRef.current = { thread: threadId, len: timeline.length };
    const fresh = timeline.slice(seen);
    const CAP = 3;
    for (const ev of fresh.slice(0, CAP)) {
      const delta = (ev.delta ?? {}) as { status?: string; error?: string };
      const escalated = delta.status === "escalated";
      toast({
        variant: escalated ? "error" : "success",
        title: `${ev.node} finished`,
        description: escalated
          ? delta.error || "the pipeline needs your decision"
          : undefined,
      });
    }
    if (fresh.length > CAP) {
      toast({
        variant: "info",
        title: `${fresh.length - CAP} more run updates`,
        description: "See Run activity below.",
      });
    }
  }, [state, threadId, toast]);

  if (!state && !error) {
    return (
      <div className="flex items-center justify-center gap-2 py-16 text-sm text-muted-foreground">
        <Spinner label="Loading thread" />
        Loading…
      </div>
    );
  }
  if (error && !state) {
    return (
      <p
        role="alert"
        className="flex items-center gap-2 rounded-lg border border-danger/40 bg-danger/10 px-3 py-2 text-sm text-danger"
      >
        <IconAlertTriangle size={14} />
        {error}
      </p>
    );
  }

  return (
    <div className="mx-auto max-w-5xl space-y-4">
      <div className="flex items-center justify-between gap-3">
        <div className="min-w-0">
          <h1 className="truncate text-lg font-semibold tracking-tight">
            {values.title?.trim() || values.issue?.split("\n")[0]?.trim() || "Issue"}
          </h1>
          <p className="font-mono text-xs text-muted-foreground">{threadId}</p>
        </div>
        <div className="flex flex-wrap items-center justify-end gap-2">
          {values.repo && (
            <span
              className="text-xs text-muted-foreground"
              title="Repo this issue works on (workspace-relative)"
            >
              repo: <span className="font-mono">{values.repo}</span>
            </span>
          )}
          {configName && (
            <span
              className="text-xs text-muted-foreground"
              title="Pipeline config this thread runs"
            >
              config: <span className="font-mono">{configName}</span>
            </span>
          )}
          {values.status && <StatusBadge status={values.status} />}
          {values.status === "cancelled" && (
            <button
              type="button"
              onClick={() => router.push(`/issues/new?duplicate=${threadId}`)}
              className="rounded border border-border-strong px-2.5 py-1 text-xs text-muted-foreground hover:text-foreground"
              title="Start a new issue pre-filled with this one's title, description, and repo"
            >
              Duplicate issue
            </button>
          )}
          {confirmDelete ? (
            <>
              <button
                type="button"
                onClick={() => setConfirmDelete(false)}
                disabled={deleting}
                className="rounded border border-border-strong px-2.5 py-1 text-xs text-muted-foreground hover:text-foreground disabled:opacity-60"
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={() => void deleteIssue()}
                disabled={deleting}
                className="rounded bg-danger px-2.5 py-1 text-xs font-medium text-danger-foreground disabled:opacity-60"
              >
                {deleting ? "Deleting…" : "Confirm delete"}
              </button>
            </>
          ) : (
            <button
              type="button"
              onClick={() => setConfirmDelete(true)}
              className="flex items-center gap-1 rounded border border-danger/50 px-2.5 py-1 text-xs font-medium text-danger hover:bg-danger/10"
              title="Delete this issue for good (thread, pin, and side items)"
            >
              <IconTrash size={13} />
              Delete
            </button>
          )}
        </div>
      </div>

      {/* Metadata strip (issue #35): created / started / took / branch /
          model — flex-wrap, mobile-first. The pipeline's timings come from
          the state (started_at/completed_at); created_at from the thread row
          (one GET on mount, hidden on failure). */}
      {(createdAt ||
        values.started_at ||
        values.branch ||
        latestStageModel ||
        currentModel) && (
        <div className="flex flex-wrap items-baseline gap-x-4 gap-y-1 text-xs text-muted-foreground">
          {createdAt && (
            <span className="whitespace-nowrap">
              created <RelativeTime iso={createdAt} />
            </span>
          )}
          {values.started_at && (
            <RunTiming
              startedAt={values.started_at}
              completedAt={values.completed_at}
              className="flex gap-x-4"
            />
          )}
          {values.branch && (
            <span
              className="min-w-0 truncate"
              title={
                values.base_branch || values.target_branch
                  ? `${values.branch} (${values.base_branch ?? "?"} → ${values.target_branch ?? "?"})`
                  : values.branch
              }
            >
              branch: <span className="font-mono">{values.branch}</span>
              {(values.base_branch || values.target_branch) && (
                <span>
                  {" "}
                  ({values.base_branch ?? "…"} → {values.target_branch ?? "…"})
                </span>
              )}
            </span>
          )}
          {(latestStageModel || currentModel) && (
            <span
              className="whitespace-nowrap"
              title={
                latestStageModel
                  ? latestStageModel.live
                    ? `Model the ${latestStageModel.stage} stage is running on`
                    : `Model the ${latestStageModel.stage} stage actually ran on`
                  : "Model configured for this issue's agent stages"
              }
            >
              model:{" "}
              <span className="font-mono">
                {latestStageModel?.model ?? currentModel}
              </span>
            </span>
          )}
        </div>
      )}

      {error && (
        <p
          role="alert"
          className="flex items-center gap-2 rounded-lg border border-danger/40 bg-danger/10 px-3 py-2 text-sm text-danger"
        >
          <IconAlertTriangle size={14} />
          {error}
        </p>
      )}

      {/* Live status for screen readers while a decision runs or is waiting
       * for a slot after it was registered. */}
      <p aria-live="polite" className="visually-hidden">
        {acting
          ? actingLabel ?? "Running"
          : decisionQueued
            ? `Decision registered: ${decisionActionLabel(
                decisionQueued.decision.action,
              )}. Queued at position ${decisionQueued.position} of ${
                decisionQueued.total
              }.`
            : ""}
      </p>

      <StageIndicator
        values={values}
        next={state?.next ?? []}
        interrupts={interrupts}
        acting={acting}
        actingLabel={actingLabel}
        stopTarget={stopTarget}
        onStop={() => stopTarget && stopNode(stopTarget)}
        draft={status === "draft"}
        onEdit={() => router.push(`/issues/new?edit=${threadId}`)}
        onStart={() => void enqueueThread()}
        queued={status === "queued"}
        queuePosition={queuePosition}
        queuePaused={queuePaused}
        decisionQueued={decisionQueued}
        onStopQueue={() => void dequeueThread()}
        onStartNow={() => void startThreadNow()}
        onToggleQueuePause={() => void toggleQueuePause()}
      />

      {/* The degraded-load warning: the thread's LATEST auto-model
          resolution hit the even-split fallback (no usable idle model), so
          the named stage was placed on the lightest-load model anyway. Live
          indicator: the store-backed dismissal hides it after a model choice
          or an idle-load re-check; a NEW warning (new ``at``) re-surfaces. */}
      {modelWarning && !warningDismissed && (
        <ModelWarningBanner
          warning={modelWarning}
          currentModel={currentModel ?? undefined}
          onApply={async (model) => {
            await applyModelToPin(model);
            try {
              const dismissal = await dismissModelWarning(
                threadId,
                modelWarning,
                model,
                "user_choice",
              );
              setWarningDismissal(dismissal);
            } catch {
              // The pin changed even if the dismissal store write failed —
              // hide it for this page view rather than contradict the
              // user's explicit choice.
              setWarningDismissal({
                dismissed_warning_at: modelWarning.at ?? "",
                model,
                reason: "user_choice",
                dismissed_at: new Date().toISOString(),
              });
            }
          }}
        />
      )}

      {/* Escalation decision point: the pipeline paused waiting for the
          human's call (retry / restart / edit+restart / mark done /
          cancel).
          KEYED ON THE THREAD: the card's typed state (feedback/model/
          command, the confirm steps, the error line) must never ride a
          thread switch — A's edits landing in B's Retry decision is a
          data-integrity path (several issues waiting on a human decision
          is the queue feature's headline scenario). The current Next
          version remounts this page on a dynamic-param switch anyway
          (verified against dev AND prod builds), so the key is the
          EXPLICIT contract rather than a framework dependency: a future
          version that re-renders without remounting still resets the card.
          (The interrupt id is NOT the discriminator — langgraph derives it
          from the checkpoint namespace: structural, shared across threads
          and nodes.) */}
      {interrupt &&
        (interrupt.value as { kind?: string }).kind === "escalation" && (
          <EscalationCard
            key={threadId}
            interruptId={interrupt.id}
            payload={interrupt.value as {
              gate?: string;
              previous?: string;
              node?: string;
              reason?: string;
              error?: string;
              resume?: { stage?: string; op?: string; role?: string };
            }}
            attempts={values.attempts}
            currentModel={currentModel ?? undefined}
            queuedDecision={decisionQueued}
            sourceKind={escalationSourceStage?.kind}
            sourceCommand={escalationSourceCommand}
            onDecide={decide}
            onEditIssue={() => router.push(`/issues/new?edit=${threadId}`)}
          />
        )}

      {/* The issue itself — the first "node" panel (minimized by default,
          like the pipeline nodes): title, description, repo. */}
      <details id="panel-issue" className="rounded-lg border border-border bg-card p-4">
        <summary className="cursor-pointer text-sm font-medium">
          <span className="font-mono text-xs text-accent">issue</span>{" "}
          <span className="text-xs font-normal text-muted-foreground">(description)</span>
          {values.title?.trim() && (
            <span className="ms-2 text-xs text-muted-foreground">
              {values.title.trim()}
            </span>
          )}
        </summary>
        <div className="mt-2">
          {values.issue ? (
            <Markdown content={values.issue} />
          ) : (
            <p className="text-sm text-muted-foreground">(no description)</p>
          )}
          {values.repo && (
            <p className="mt-2 text-xs text-muted-foreground">
              repo: <span className="font-mono">{values.repo}</span>
            </p>
          )}
        </div>
      </details>

      {/* One collapsed panel per pipeline node, labeled by node name; the run
          activity below stays expanded. Click a header to maximize. The gate
          decision UI lives inside the gate panel — the indicator's "Open gate"
          button expands it. Nothing jumps between pages. */}
      {(stages ?? FALLBACK_STAGES).map((stage) => {
        const pending = pendingGateId === stage.id;
        const isSubject = pendingGateId !== null && stage.id === pendingSubjectId;
        const isEscalationSource = escalationId !== null && stage.id === escalationId;
        const isRunning = stage.id === runningId;
        // Each gate shows ITS OWN decision (from the timeline), not the single
        // global values.gate — so gate 3 / gate 4 don't echo an earlier gate.
        const gateDecision =
          stage.kind === "gate" ? latestGateDecision(values.timeline, stage.id) : null;
        // A skip decision IS an approval that jumps past an optional stage:
        // name the stage (recorded in the decision; older decisions predate
        // that field, so fall back to the gate's next stage when optional).
        const gateNext = stageList[stageList.indexOf(stage) + 1];
        const skippedStage =
          gateDecision?.action === "skip"
            ? (gateDecision.skip ?? (gateNext?.optional ? gateNext.id : null))
            : null;
        // A reject's destination candidates: every stage BEFORE this gate.
        // The interrupt payload carries them (server truth); a checkpoint
        // paused before the picker landed has no such field — derive the
        // list from the resolved stage list (the page holds the thread's
        // pinned topology).
        const rejectCandidates =
          stage.kind === "gate"
            ? ((interrupt?.value as { reject_targets?: string[] } | undefined)
                ?.reject_targets ??
              stageList.slice(0, stageList.indexOf(stage)).map((s) => s.id))
            : [];
        // Archived output exists for this stage (a rerun superseded it). While
        // the live field is empty, the panel shows a "rerunning" note instead
        // of a bare "(no output yet)" — the old output is collapsed below.
        const hasPrevRuns = (values.stage_history?.[stage.id] ?? []).length > 0;
        // The stage's CURRENT live output (if any) — StageHistory drops a
        // trailing history entry that duplicates it (old-model checkpoints).
        const outputField = STAGE_OUTPUT_FIELD[stage.kind];
        const liveOutput = outputField
          ? ((values as Record<string, unknown>)[outputField] as string | undefined)
          : undefined;
        // A rerun is in flight and the old output is STILL the live field (the
        // server's archive+clear commits when the node RETURNS): don't pass
        // the stale output off as current — the "Previous runs" list below
        // shows it as the newest entry. ``pr`` never goes stale: its
        // description is metadata the server never archives.
        const staleOutput =
          isRunning &&
          STALE_ON_RERUN_KINDS.has(stage.kind) &&
          (liveOutput ?? "").trim() !== "";
        // Failed hard (the server sets stage_error; it clears on the next
        // successful work-node run) and not running again: red until then.
        const isFailed = values.stage_error?.node === stage.id && !isRunning;
        // Completed runs of this stage (the in-flight run is attempts + 1 —
        // the count commits when the node finishes).
        const stageAttempts = values.attempts?.[stage.id] ?? 0;
        // The stage's completed-attempt log (node_runs — the timing wrapper
        // records start/finish/duration/model per attempt; the in-flight
        // attempt is NOT committed, the live marker carries it). Drives the
        // completed node's "took" line and the Previous-runs join; legacy
        // threads have none (the labels render as today).
        const stageNodeRuns = values.node_runs?.[stage.id] ?? [];
        const lastRunEntry =
          stageNodeRuns.length > 0
            ? stageNodeRuns[stageNodeRuns.length - 1]
            : null;
        const lastRunDuration =
          lastRunEntry && lastRunEntry.completed_at
            ? typeof lastRunEntry.duration_s === "number"
              ? lastRunEntry.duration_s
              : durationBetween(lastRunEntry.started_at, lastRunEntry.completed_at)
            : null;
        // The live start marker counts only while it belongs to THIS thread's
        // running stage AND names the CURRENT attempt (a stale marker from a
        // thread switch or an earlier attempt never renders).
        const runningMarker =
          isRunning &&
          nodeMarker &&
          nodeMarker.thread === threadId &&
          nodeMarker.stage === stage.id &&
          nodeMarker.run === stageAttempts + 1
            ? nodeMarker
            : null;
        // A registered decision no longer needs attention: the gate/escalation
        // panels drop their warning treatment and name the queued action.
        const needsDecision =
          (pending || isSubject || isEscalationSource) && !decisionQueued;
        const border = needsDecision
          ? "border-warning/60"
          : (pending || isSubject || isEscalationSource)
            ? "border-border"
            : isRunning
              ? "border-accent"
              : isFailed
                ? "border-danger"
                : "border-border";
        return (
          <details
            key={stage.id}
            id={`panel-${stage.id}`}
            className={`rounded-lg border bg-card p-4 ${border}`}
          >
            <summary className="cursor-pointer text-sm font-medium">
              <span className="font-mono text-xs text-accent" title={stage.kind}>
                {stage.id}
              </span>
              {pending && (
                <span
                  className={`ms-2 text-xs font-medium ${
                    decisionQueued ? "text-muted-foreground" : "text-warning"
                  }`}
                >
                  {decisionQueued
                    ? `decision registered: ${decisionActionLabel(
                        decisionQueued.decision.action,
                      )}`
                    : "awaiting decision"}
                </span>
              )}
              {isSubject && !decisionQueued && (
                <span className="ms-2 text-xs font-medium text-warning">
                  up for review at {pendingGateId}
                </span>
              )}
              {isEscalationSource && (
                <span
                  className={`ms-2 text-xs font-medium ${
                    decisionQueued ? "text-muted-foreground" : "text-warning"
                  }`}
                >
                  {decisionQueued
                    ? `decision registered: ${decisionActionLabel(
                        decisionQueued.decision.action,
                      )}`
                    : "escalation source"}
                </span>
              )}
              {isFailed && (
                <span
                  className="ms-2 text-xs font-medium text-danger"
                  title={values.stage_error?.error ?? undefined}
                >
                  failed
                </span>
              )}
              {isRunning ? (
                <span className="ms-2 inline-flex flex-wrap items-center gap-x-1.5 text-xs font-medium text-accent">
                  <span
                    className="inline-block size-1.5 animate-pulse rounded-full bg-accent"
                    aria-hidden="true"
                  />
                  attempt {stageAttempts + 1} running…
                  {runningMarker && (
                    <span className="font-normal text-muted-foreground">
                      · started <RelativeTime iso={runningMarker.started_at} />
                    </span>
                  )}
                </span>
              ) : (
                stageAttempts > 0 && (
                  <span
                    className="ms-2 text-xs text-muted-foreground"
                    title="Completed attempts of this node"
                  >
                    attempt {stageAttempts}
                    {lastRunDuration != null && (
                      <> · took {formatDuration(lastRunDuration)}</>
                    )}
                  </span>
                )
              )}
            </summary>
            <div className="mt-2">
              {/* Every stage with a tracked session: the OpenCode web-UI session
                  link(s) + the server password copy button (the UI's sign-in
                  needs it). Shell stages (verify/deploy) run their command in a
                  session too; gates and the issue panel have none — the row
                  renders nothing when a stage has no tracked session. */}
              <StageSessionLinks stageId={stage.id} data={sessionData} />
              {isFailed && values.stage_error?.error && (
                <p role="alert" className="mb-2 text-xs text-danger">
                  {values.stage_error.error}
                </p>
              )}
              {/* The node is rerunning and its OLD output is still the live
                  field (the server's archive commits when the node RETURNS):
                  don't pass the stale output off as current — the "Previous
                  runs" list below includes it as its newest entry. */}
              {staleOutput ? (
                <p className="text-sm text-muted-foreground">
                  (running — previous output collapsed below)
                </p>
              ) : (
                <>
                  {stage.kind === "plan" &&
                    (values.plan ? (
                      <MarkdownOutput content={values.plan} />
                    ) : (
                      <StageEmpty message="(no plan yet)" hasPrev={hasPrevRuns} />
                    ))}
                  {stage.kind === "implement" &&
                    (values.implement_summary || values.branch ? (
                      <div className="space-y-2">
                        {values.branch && (
                          <div className="space-y-1">
                            <p className="text-sm">
                              Branch:{" "}
                              <span className="font-mono text-xs text-foreground">{values.branch}</span>
                            </p>
                            {ghOwner && repoBasename(values.repo) && (
                              <p className="text-xs">
                                <a
                                  href={`https://github.com/${ghOwner}/${repoBasename(values.repo)}/commits/${values.branch
                                    .split("/")
                                    .map(encodeURIComponent)
                                    .join("/")}`}
                                  target="_blank"
                                  rel="noreferrer"
                                  className="text-accent underline"
                                >
                                  View commits on GitHub ↗
                                </a>
                              </p>
                            )}
                            {/* The exact commit implement pushed (state-driven,
                                like the pr panel's PR link) — distinct from the
                                branch history link above. */}
                            {values.implement_commit_url && (
                              <p className="text-xs">
                                <a
                                  href={values.implement_commit_url}
                                  target="_blank"
                                  rel="noreferrer"
                                  className="text-accent underline"
                                  title={values.implement_commit_url}
                                >
                                  View commit {values.implement_commit_url.split("/").pop()?.slice(0, 7)} on
                                  GitHub ↗
                                </a>
                              </p>
                            )}
                          </div>
                        )}
                        {values.implement_summary ? (
                          <MarkdownOutput content={values.implement_summary} />
                        ) : (
                          <StageEmpty message="(no summary yet)" hasPrev={hasPrevRuns} />
                        )}
                      </div>
                    ) : (
                      <p className="text-sm text-muted-foreground">(not started)</p>
                    ))}
                  {stage.kind === "verify" &&
                    (values.verify_output ? (
                      <div className="space-y-1">
                        {values.verify_command && (
                          <p className="font-mono text-xs" title="Command this stage ran">
                            $ {values.verify_command}
                          </p>
                        )}
                        {/* ONE output element: the minimized preview by
                            default, clicking it switches to the full
                            (lazy-loaded) output and back. */}
                        <ShellOutputToggle
                          threadId={threadId}
                          storeKey={stage.id}
                          preview={values.verify_output}
                        />
                      </div>
                    ) : (
                      <StageEmpty message="(no CI run yet)" hasPrev={hasPrevRuns} />
                    ))}
                  {stage.kind === "review" &&
                    (values.review_findings == null ? (
                      <StageEmpty message="(not reviewed yet)" hasPrev={hasPrevRuns} />
                    ) : (
                      <div className="space-y-2">
                        {values.review_summary && (
                          <MarkdownOutput content={values.review_summary} />
                        )}
                        {values.review_findings.length === 0 ? (
                          <p className="text-sm text-success">Clean review — no findings.</p>
                        ) : (
                          <div className="space-y-1">
                            <p className="text-xs font-semibold text-muted-foreground">
                              Findings ({values.review_findings.length})
                            </p>
                            <ul className="space-y-1">
                              {values.review_findings.map((finding, i) => (
                                <li key={i} className="text-sm text-muted-foreground">
                                  • {finding}
                                </li>
                              ))}
                            </ul>
                          </div>
                        )}
                      </div>
                    ))}
                  {stage.kind === "test" &&
                    (values.test_output ? (
                      <div className="space-y-2">
                        <MarkdownOutput content={values.test_output} />
                        {values.test_findings && values.test_findings.length > 0 && (
                          <div className="space-y-1">
                            <p className="text-xs font-semibold text-muted-foreground">
                              Failed checks ({values.test_findings.length})
                            </p>
                            <ul className="space-y-1">
                              {values.test_findings.map((finding, i) => (
                                <li key={i} className="text-sm text-muted-foreground">
                                  • {finding}
                                </li>
                              ))}
                            </ul>
                          </div>
                        )}
                      </div>
                    ) : (
                      <StageEmpty message="(no output yet)" hasPrev={hasPrevRuns} />
                    ))}
                  {stage.kind === "pr" &&
                    (values.pr_url ? (
                      <div className="space-y-2">
                        {values.conflict && (
                          <div className="flex items-start gap-2 rounded border border-warning/50 bg-warning/10 px-3 py-2 text-sm text-warning">
                            <IconAlertTriangle size={16} className="mt-0.5 shrink-0" />
                            <span>
                              Merge conflict — this branch is merging the base and
                              resolving the conflict; the gate re-approves it and
                              the merge retries.
                            </span>
                          </div>
                        )}
                        {values.branch && (
                          <p className="text-sm">
                            Branch:{" "}
                            <span className="font-mono text-xs text-foreground">
                              {values.branch}
                            </span>
                          </p>
                        )}
                        <p className="text-xs">
                          <a
                            href={values.pr_url}
                            target="_blank"
                            rel="noreferrer"
                            className="text-accent underline"
                          >
                            View PR on GitHub ↗
                          </a>
                        </p>
                        {values.pr_description && (
                          <div className="border-t border-border pt-2">
                            <MarkdownOutput content={values.pr_description} />
                          </div>
                        )}
                      </div>
                    ) : (
                      <p className="text-sm text-muted-foreground">(no PR yet)</p>
                    ))}
                  {stage.kind === "deploy" &&
                    (values.deploy_output ? (
                      <div className="space-y-1">
                        {values.deploy_command && (
                          <p className="font-mono text-xs" title="Command this stage ran">
                            $ {values.deploy_command}
                          </p>
                        )}
                        {/* ONE output element: the minimized preview by
                            default, clicking it switches to the full
                            (lazy-loaded) output and back. */}
                        <ShellOutputToggle
                          threadId={threadId}
                          storeKey={stage.id}
                          preview={values.deploy_output}
                        />
                      </div>
                    ) : (
                      <StageEmpty message="(not deployed yet)" hasPrev={hasPrevRuns} />
                    ))}
                  {stage.kind === "gate" &&
                    (pending && interrupt ? (
                      // Same explicit thread-switch reset contract as the
                      // EscalationCard above (full rationale in its comment):
                      // the typed note / model / reject destination must never
                      // ride a switch into another issue; within one thread the
                      // key never changes, so the card's own post-decide clear
                      // still serves the gate's next round.
                      <GateCard
                        key={threadId}
                        interruptId={interrupt.id}
                        payload={{
                          ...(interrupt.value as {
                            kind?: string;
                            after?: string;
                            skip?: string;
                            reject_targets?: string[];
                          }),
                          reject_targets: rejectCandidates,
                        }}
                        attempts={values.attempts}
                        currentModel={currentModel ?? undefined}
                        queuedDecision={decisionQueued}
                        mergeOnApprove={
                          stageList[stageList.indexOf(stage) - 1]?.kind === "pr"
                        }
                        skipIsDeploy={gateNext?.kind === "deploy"}
                        onDecide={decide}
                      />
                    ) : gateDecision ? (
                      <p className="text-sm">
                        decision:{" "}
                        {gateDecision.action === "skip" ? (
                          <>
                            <strong>approve</strong> and skip{" "}
                            <strong>{skippedStage ?? "the optional stage"}</strong>
                          </>
                        ) : gateDecision.action === "reject" ? (
                          <>
                            <strong>reject</strong> →{" "}
                            <strong>
                              {gateDecision.reject_target ?? "the chosen node"}
                            </strong>
                          </>
                        ) : (
                          <strong>{gateDecision.action}</strong>
                        )}
                        {gateDecision.note ? ` — “${gateDecision.note}”` : ""}
                      </p>
                    ) : (
                      <p className="text-sm text-muted-foreground">(no decision yet)</p>
                    ))}
                </>
              )}
              {/* Previous runs (collapsed) — a rerun archives the OLD output
                  here instead of losing it; the live field above is the
                  current run. While a rerun is IN FLIGHT the superseded
                  output isn't archived yet (that commits when the node
                  RETURNS) — it joins this list as the newest entry. A
                  trailing entry duplicating the live output (old-model
                  checkpoints) is dropped. Each entry lazy-loads its run's
                  FULL output from the store on expand (the ``kind`` picks
                  the renderer: agent kinds render markdown, shell kinds a
                  wrapping <pre>). */}
              {WORK_STAGE_KINDS.has(stage.kind) && (
                <StageHistory
                  entries={values.stage_history?.[stage.id] ?? []}
                  nodeRuns={stageNodeRuns}
                  liveOutput={liveOutput}
                  stale={staleOutput}
                  threadId={threadId}
                  stageId={stage.id}
                  kind={stage.kind}
                />
              )}
            </div>
          </details>
        );
      })}

      <Timeline entries={state?.values.timeline ?? []} />
    </div>
  );
}

/** Expand a node panel by id and bring it into view (reduced-motion aware). */
function openNodePanel(id: string) {
  const el = document.getElementById(`panel-${id}`) as HTMLDetailsElement | null;
  if (!el) return;
  el.open = true;
  el.scrollIntoView({
    behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth",
    block: "center",
  });
}

/** Repo basename for GitHub links (state.repo is a bare name or a legacy
 * relative path like "repo/x"). */
function repoBasename(repo: string | undefined): string | null {
  if (!repo) return null;
  const parts = repo.replace(/\\/g, "/").split("/").filter(Boolean);
  return parts.length > 0 ? parts[parts.length - 1] : null;
}

/** A gate's OWN latest decision, from the checkpointed timeline: the most
 * recent event whose ``node`` is this gate and whose delta carries a gate
 * decision. Using the timeline (not the single global ``values.gate``) is what
 * keeps gate 3 / gate 4 from echoing gate 2's decision before they run — an
 * unreached gate has no event and shows "(no decision yet)". */
function latestGateDecision(
  timeline: { node: string; delta: Record<string, unknown> }[] | undefined,
  gateId: string,
): {
  action: string;
  note: string | null;
  skip?: string;
  reject_target?: string;
} | null {
  if (!timeline) return null;
  for (let i = timeline.length - 1; i >= 0; i--) {
    const ev = timeline[i];
    if (ev.node !== gateId) continue;
    const gate = ev.delta?.gate;
    if (gate && typeof gate === "object") {
      return gate as {
        action: string;
        note: string | null;
        skip?: string;
        reject_target?: string;
      };
    }
  }
  return null;
}

/** Empty-state line for a work stage: a bare "(no output yet)" — or, while a
 * rerun is in flight (the old output was archived), a "rerunning" note. */
function StageEmpty({ message, hasPrev }: { message: string; hasPrev: boolean }) {
  return (
    <p className="text-sm text-muted-foreground">
      {hasPrev ? "(rerunning — previous output collapsed below)" : message}
    </p>
  );
}

/**
 * Previous runs of a stage, kept when a node reruns: a rerun archives the
 * stage's CURRENT output into ``stage_history`` the moment it starts (and
 * clears the live field), so every entry here is a SUPERSEDED run — the live
 * field shows the current one. Each old run stays collapsed (expand to view)
 * instead of being lost or lingering as the live output.
 *
 * Expanding an entry lazy-loads that run's FULL output from the store side
 * item (``pipeline/outputs/<thread_id>``) and shows it DIRECTLY — the inline
 * checkpoint text is only a fallback preview, for entries whose full text is
 * unavailable (legacy entries without a ``run`` pointer, a missing store
 * item, or a store error); see ``PreviousRunEntry`` for the store-key rules.
 *
 * ``stale``: a rerun is IN FLIGHT and its superseded output is still the live
 * field (the server's archive only commits when the node RETURNS) — it joins
 * this list as the newest entry, so the panel shows ONE collapsed list
 * instead of a second "previous output" block beside it.
 */
/** One entry of the per-stage attempt log (state ``node_runs``) — joined
 * with a "Previous runs" entry by its ``run`` number (the timing wrapper
 * records every attempt's start/finish/duration; legacy threads and
 * capped-out attempts have no join and render as today). */
interface NodeRunTiming {
  run?: number;
  started_at?: string;
  completed_at?: string;
  duration_s?: number;
  status?: string;
  model?: string;
}

function StageHistory({
  entries,
  nodeRuns,
  liveOutput,
  stale,
  threadId,
  stageId,
  kind,
}: {
  entries: {
    at?: string;
    output: string;
    run?: number;
    chars?: number;
    truncated?: boolean;
  }[];
  /** The stage's node_runs attempt log (the timing join source). */
  nodeRuns?: NodeRunTiming[];
  liveOutput?: string;
  stale?: boolean;
  threadId: string;
  stageId: string;
  kind: StageConfig["kind"];
}) {
  // Drop a trailing entry that duplicates the LIVE output: threads
  // checkpointed under the older snapshot-on-completion model kept the current
  // run as their last history entry (the archive-on-rerun model does not).
  // Archived entries are truncated, so match it as a prefix of the live output.
  let visible: {
    at?: string;
    output: string;
    run?: number;
    chars?: number;
    truncated?: boolean;
    unarchived?: boolean;
  }[] = entries;
  if (
    liveOutput &&
    entries.length > 0 &&
    liveOutput.startsWith(entries[entries.length - 1].output)
  ) {
    visible = entries.slice(0, -1);
  }
  // A rerun in flight: the live field still holds the superseded output (not
  // archived yet) — show it as the newest previous run.
  if (stale && liveOutput) {
    visible = [...visible, { output: liveOutput, unarchived: true }];
  }
  if (visible.length === 0) return null;
  return (
    <details className="mt-2 rounded border border-border bg-muted/40 px-3 py-2">
      <summary className="cursor-pointer text-xs text-muted-foreground hover:text-foreground">
        Previous runs ({visible.length})
      </summary>
      <div className="mt-2 space-y-2">
        {visible.map((entry, i) => (
          <PreviousRunEntry
            key={i}
            entry={entry}
            timing={
              entry.run
                ? (nodeRuns ?? []).find((nr) => nr && nr.run === entry.run)
                : undefined
            }
            index={i}
            threadId={threadId}
            stageId={stageId}
            kind={kind}
          />
        ))}
      </div>
    </details>
  );
}

/**
 * ONE "Previous runs" entry. On expand it lazy-loads that run's FULL output
 * from its store side item and shows it DIRECTLY — un-truncated, the whole
 * point of the card is to show the complete output. The inline checkpoint
 * text is only the fallback preview (shown while loading and when the full
 * text is unavailable).
 *
 * Store-key rules: an archived entry with a ``run`` pointer loads
 * ``<stage_id>#<run>``; a stale in-flight entry (``unarchived`` — the
 * superseded output is still the live field, not archived yet) loads the
 * plain ``<stage_id>`` key (during the stale window that key holds the
 * superseded run's item); legacy entries (``run`` 0/absent — threads
 * checkpointed before per-run items existed) never fetch and keep the
 * preview, with an honest note when the preview was truncated.
 *
 * The entry's IDENTITY can transform under this instance without a remount
 * (keyed by index): when the rerun completes, the stale in-flight entry
 * becomes the archived entry at the same index. The hook resets on the
 * storeKey change, so the entry NEVER shows the superseded run's loaded
 * text — it shows its OWN view (its preview, and its own run's full text
 * auto-loaded when it has one).
 *
 * The renderer follows the stage kind: agent kinds (plan/implement/review/
 * test/pr) go through the plain ``Markdown`` renderer, shell kinds
 * (verify/deploy) through a wrapping ``<pre>`` (like the live full-output
 * view — no horizontal scroll on narrow viewports).
 */
function PreviousRunEntry({
  entry,
  timing,
  index,
  threadId,
  stageId,
  kind,
}: {
  entry: {
    at?: string;
    output: string;
    run?: number;
    chars?: number;
    truncated?: boolean;
    unarchived?: boolean;
  };
  /** The attempt's node_runs entry (joined by run number; undefined = no
   * join — legacy / capped-out entries render their summary as today). */
  timing?: NodeRunTiming;
  index: number;
  threadId: string;
  stageId: string;
  kind: StageConfig["kind"];
}) {
  const storeKey = entry.unarchived
    ? stageId
    : entry.run
      ? `${stageId}#${entry.run}`
      : null;
  const { status, item, error, load } = useFullOutput(threadId, storeKey ?? "");
  // The <details>'s open state mirrored into React state so the lazy-load
  // lives in an effect keyed on (open, storeKey): the FIRST expand triggers
  // the load (collapsing again keeps what we have — no refetch), AND an entry
  // whose identity TRANSFORMS under this instance (the stale in-flight entry
  // becomes the archived entry at the same index when the rerun completes —
  // the hook resets on the storeKey change) loads its OWN run's item right
  // away instead of sitting on the preview until a manual re-expand.
  const [open, setOpen] = useState(false);

  useEffect(() => {
    // Lazy-load the run's FULL text while expanded; legacy entries (no store
    // key) never fetch.
    if (open && status === "idle" && storeKey) void load();
  }, [open, status, storeKey, load]);

  // The attempt's timing (node_runs join): the summary becomes
  // "run N · <started> · took <duration>" — the attempt's START is the
  // informative instant (the archive's own ``at`` is ≈ its finish). No join
  // -> the summary renders exactly as it did before the metadata.
  const timingDuration =
    timing && typeof timing.duration_s === "number"
      ? timing.duration_s
      : timing
        ? durationBetween(timing.started_at, timing.completed_at)
        : null;
  const timingStarted = timing?.started_at || entry.at;

  return (
    <details
      className="rounded border border-border bg-background px-2 py-1"
      onToggle={(e) => setOpen((e.currentTarget as HTMLDetailsElement).open)}
    >
      <summary className="cursor-pointer text-xs text-muted-foreground hover:text-foreground">
        {timing ? (
          <>
            {typeof timing.run === "number" ? `run ${timing.run} · ` : ""}
            {timingStarted ? (
              <RelativeTime iso={timingStarted} />
            ) : (
              `Run ${index + 1}`
            )}
            {timingDuration != null && (
              <> · took {formatDuration(timingDuration)}</>
            )}
          </>
        ) : entry.at ? (
          <RelativeTime iso={entry.at} />
        ) : entry.unarchived ? (
          "latest completed run"
        ) : (
          `Run ${index + 1}`
        )}
      </summary>
      <div className="mt-1">
        {status === "loaded" && item ? (
          <>
            <p className="mb-1 text-xs text-muted-foreground">
              {item.command ? `${item.command} — ` : ""}
              {item.chars.toLocaleString()} chars
              {typeof item.exit === "number" ? `, exit ${item.exit}` : ""}
              {/* Legacy items written under the old store cap keep their
                  honest marker; new items are never truncated. */}
              {item.truncated ? " (capped at 2MB)" : ""}
            </p>
            {AGENT_STAGE_KINDS.has(kind) ? (
              <Markdown content={item.output} />
            ) : (
              <pre className="max-h-96 overflow-auto whitespace-pre-wrap rounded border border-border bg-muted px-3 py-2 text-xs">
                {item.output}
              </pre>
            )}
          </>
        ) : (
          <>
            {status === "loading" && (
              <p className="text-xs text-muted-foreground">Loading full output…</p>
            )}
            {status === "error" && (
              <p role="alert" className="text-xs text-danger">
                {error}
              </p>
            )}
            {/* Fallback: the inline checkpoint preview, while loading and
                whenever the full text is unavailable. */}
            <Markdown content={entry.output} />
            {(status === "missing" || status === "error") && (
              <p className="mt-1 text-xs text-muted-foreground">
                Full output not available for this run.
              </p>
            )}
            {status === "idle" && !storeKey && entry.truncated && (
              // Legacy entry (no run pointer) whose preview was cut: say so
              // instead of silently truncating.
              <p className="mt-1 text-xs text-muted-foreground">
                Preview truncated — the full output of this run is not
                available.
              </p>
            )}
          </>
        )}
      </div>
    </details>
  );
}

interface FullOutputItem {
  stage: string;
  command?: string | null;
  /** Shell stages carry the command's exit code; agent-stage items don't. */
  exit?: number | null;
  output: string;
  truncated: boolean;
  chars: number;
}

/** Lazy-load a run's FULL output from the store side item
 * (``pipeline/outputs/<thread_id>`` -> ``storeKey``). Shared by the live
 * panel's output toggle and the "Previous runs" entries: the FIRST expand
 * triggers the load, the loaded item sticks (no refetch when it collapses and
 * expands again). ``load()`` RESOLVES to the loaded item (or ``null`` on
 * missing/error) so callers — e.g. the copy-full-output button — can copy the
 * fresh text without waiting for the state update.
 *
 * When the requested key CHANGES under the instance, the state resets: a
 * "Previous runs" entry's identity can transform in place (the stale in-flight
 * entry becomes the archived entry at the same index when the rerun completes)
 * — the loaded item belongs to the OLD key and must NEVER render under the
 * new one. The reset is a render-time state adjustment (React re-renders
 * before painting — no stale frame); the caller's load effect then refetches
 * under the new key when the entry is open. The live panel toggle's key is
 * stable, so the reset never fires there.
 *
 * The reset also bumps a load GENERATION: an in-flight load started under the
 * OLD key can resolve AFTER the transformation (the uncapped store items make
 * each namespace search heavier — a wider race window) and must drop its
 * result: committing it would render the superseded run's output under the
 * new key, and a stale 'loaded' commit would also occupy the state the fresh
 * fetch's idle gate checks — blocking the refetch for the page's lifetime.
 * ``load`` captures the generation at start and skips ALL state commits when
 * it is no longer current, so a stale result can neither commit under the new
 * key nor block the fresh fetch. */
function useFullOutput(threadId: string, storeKey: string) {
  const [status, setStatus] = useState<"idle" | "loading" | "loaded" | "missing" | "error">("idle");
  const [item, setItem] = useState<FullOutputItem | null>(null);
  const [error, setError] = useState<string | null>(null);

  const generation = useRef(0);
  const [trackedKey, setTrackedKey] = useState(storeKey);
  if (storeKey !== trackedKey) {
    setTrackedKey(storeKey);
    generation.current += 1;
    setStatus("idle");
    setItem(null);
    setError(null);
  }

  const load = useCallback(async (): Promise<FullOutputItem | null> => {
    // The generation this load belongs to: a key change under the instance
    // (the reset above) bumps it, and this load's result then drops — it
    // belongs to the OLD key and must never commit here.
    const gen = generation.current;
    const dropped = () => gen !== generation.current;
    setStatus("loading");
    setError(null);
    try {
      // Per-run keys accumulate (stages × rounds + the latest-run item), so
      // the limit must cover the whole namespace or the wanted item can be
      // missed entirely.
      const items = await storeSearch(["pipeline", "outputs", threadId], 500);
      if (dropped()) return null;
      const found = items.find((i) => i.key === storeKey)?.value as
        | FullOutputItem
        | undefined;
      if (!found || typeof found.output !== "string") {
        setStatus("missing");
        return null;
      }
      setItem(found);
      setStatus("loaded");
      return found;
    } catch (e) {
      if (dropped()) return null;
      setError(String(e));
      setStatus("error");
      return null;
    }
  }, [threadId, storeKey]);

  return { status, item, error, load };
}

/**
 * A verify/deploy node's LIVE output — ONE element that toggles between the
 * MINIMIZED preview (the state field's short tail — what the checkpoint
 * carries) and the FULL output (lazy-loaded from the store side item on the
 * first expand; the loaded text sticks, so collapsing and re-expanding never
 * refetches). The whole block is clickable — the header button (real
 * ``<button>``, ``aria-expanded``, ≥40px) is the keyboard/tap affordance; a
 * drag-select inside the output is never hijacked into a toggle.
 *
 * The header row also carries a "Copy full output" button (both collapsed
 * and expanded): it copies the FULL store side item — never the truncated
 * preview — lazy-loading it first when it isn't loaded yet, and its click
 * stops at the button so copying never toggles the block. No raw-markdown
 * view here: the output is plain text already.
 */
function ShellOutputToggle({
  threadId,
  storeKey,
  preview,
}: {
  threadId: string;
  storeKey: string;
  preview: string;
}) {
  const { status, item, error, load } = useFullOutput(threadId, storeKey);
  const [expanded, setExpanded] = useState(false);

  function toggle() {
    // First expand lazy-loads the full text; later expands reuse it.
    if (!expanded && status === "idle") void load();
    setExpanded((v) => !v);
  }

  function onBlockClick() {
    // A click that ends a text selection inside the output must not toggle
    // (selecting a line to copy it is not a request to expand).
    const selection = window.getSelection();
    if (selection && !selection.isCollapsed) return;
    toggle();
  }

  // The FULL output — never the truncated preview: the loaded item's text,
  // lazy-loading the store side item first when it isn't loaded yet.
  async function getFullOutput(): Promise<string | null> {
    if (status === "loaded" && item) return item.output;
    const it = await load();
    return it?.output ?? null;
  }

  const loading = status === "loading";

  return (
    <div
      onClick={onBlockClick}
      className="cursor-pointer overflow-hidden rounded border border-border bg-muted"
    >
      <div className="flex flex-wrap items-center gap-x-1 gap-y-1 pe-2">
        <button
          type="button"
          aria-expanded={expanded}
          className="flex min-h-10 min-w-0 flex-1 flex-wrap items-center gap-x-2 gap-y-1 px-3 py-2 text-start text-xs text-muted-foreground hover:text-foreground"
        >
          <IconArrowRight
            size={14}
            className={`shrink-0 transition-transform ${expanded ? "rotate-90" : ""}`}
          />
          <span className="font-medium">
            {expanded ? "Show less" : "Show full output"}
          </span>
          {item && (
            <span className="min-w-0 truncate">
              {item.chars.toLocaleString()} chars
              {typeof item.exit === "number" ? `, exit ${item.exit}` : ""}
              {item.truncated ? " (capped at 2MB)" : ""}
            </span>
          )}
        </button>
        <CopyButton
          getText={getFullOutput}
          label={loading ? "Loading…" : "Copy full output"}
          successMessage="Copied full output"
          failureMessage="Full output not available for this run"
          stopPropagation
          disabled={loading}
        />
      </div>
      {expanded ? (
        <div className="border-t border-border px-3 py-2">
          {status === "loading" && (
            <p className="text-xs text-muted-foreground">Loading full output…</p>
          )}
          {status === "error" && (
            <p role="alert" className="text-xs text-danger">
              {error}
            </p>
          )}
          {status === "missing" && (
            <p className="text-xs text-muted-foreground">
              Full output not available for this run.
            </p>
          )}
          {status === "loaded" && item && (
            <pre className="max-h-96 overflow-auto whitespace-pre-wrap rounded border border-border bg-background px-3 py-2 text-xs">
              {item.output}
            </pre>
          )}
        </div>
      ) : (
        <pre className="max-h-48 overflow-x-auto border-t border-border bg-background/60 px-3 py-2 text-xs">
          {preview}
        </pre>
      )}
    </div>
  );
}

/**
 * The degraded-load warning banner: the thread's LATEST auto-model
 * resolution hit the even-split fallback (no usable idle model — every
 * model in use, or every idle model's availability check failed), so the
 * named stage was placed on the lightest-load model anyway. A LIVE indicator,
 * not a log: the caller hides it through the store-backed dismissal after a
 * manual model choice or an idle-load re-check, while a NEW warning (new
 * ``at``) re-surfaces. The picker applies to the issue's agent stages; the
 * running stage keeps its pinned model until its next execution recreates it.
 * Warning palette like the queue-paused banner; controls wrap at 360px.
 */
function ModelWarningBanner({
  warning,
  currentModel,
  onApply,
}: {
  warning: NonNullable<ThreadState["values"]["model_warning"]>;
  currentModel?: string;
  onApply: (model: string) => Promise<void>;
}) {
  const [selected, setSelected] = useState("");
  const [applying, setApplying] = useState(false);
  const node = warning.node ? `stage ${warning.node}` : "the stage";
  const active =
    typeof warning.active === "number"
      ? `, ${warning.active} active session${warning.active === 1 ? "" : "s"}`
      : "";
  const canApply = selected !== "" && selected !== AUTO_MODEL;

  async function apply() {
    if (!canApply || applying) return;
    setApplying(true);
    try {
      await onApply(selected);
      setSelected("");
    } catch {
      // The caller surfaces pin-write failures; keep the choice so the user
      // can retry without picking again.
    } finally {
      setApplying(false);
    }
  }

  return (
    <div className="rounded-lg border border-warning/40 bg-warning/5 px-3 py-2 text-sm text-warning">
      <p role="status" className="flex items-center gap-2">
        <IconAlertTriangle size={14} className="shrink-0" />
        <span className="min-w-0">
          {warning.reason === "all_in_use" ? (
            <>
              Auto model selection: every model on the server is busy — {node}{" "}
              was placed on{" "}
              <span className="font-mono text-xs">{warning.model}</span> (lightest
              load{active}). It rebalances automatically as models free up.
            </>
          ) : (
            <>
              Auto model selection: no idle model is usable right now
              (availability checks failed) — {node} was placed on{" "}
              <span className="font-mono text-xs">{warning.model}</span> (lightest
              load). The next session re-checks.
            </>
          )}
        </span>
      </p>
      <div className="mt-2 flex flex-wrap items-center gap-2">
        <div className="min-w-0 flex-1 sm:max-w-sm">
          <CuratedModelSelect
            id="model-warning-choice"
            value={selected}
            onChange={setSelected}
            disabled={applying}
            currentModel={currentModel}
            ariaLabel="Model to apply to this issue's agent stages"
            selectClassName="min-h-10 w-full rounded border border-warning/40 bg-background px-2.5 py-1.5 font-mono text-xs focus:border-accent focus:outline-none disabled:opacity-60"
          />
        </div>
        <button
          type="button"
          onClick={() => void apply()}
          disabled={!canApply || applying}
          className="min-h-10 rounded border border-warning/50 px-3 py-1.5 text-xs font-medium hover:bg-warning/10 disabled:opacity-60"
        >
          {applying ? "Applying…" : "Apply & dismiss"}
        </button>
        <span className="min-w-0 text-xs">
          Applies to the agent stages of this issue; the running stage switches
          when it next executes.
        </span>
      </div>
    </div>
  );
}

/**
 * Current-stage banner: what the pipeline is doing right now, so the page
 * never needs to swap layouts or "jump" when the gate interrupts. A running
 * WORK stage carries the Stop button (two-step confirm — stopping interrupts
 * the node's agent session and escalates to the decision point). A DRAFT
 * issue carries the Edit + Start buttons: nothing runs until it is queued,
 * so the description and pipeline config are still editable. A QUEUED issue
 * carries its queue position, a Stop button that unqueues it back to draft,
 * and a "Start now" override that begins the run immediately, bypassing the
 * concurrency limit. A DECISION-QUEUED issue (paused at a gate/escalation
 * with its decision re-queued at the top) carries the decision's queue
 * position — the dispatcher resumes it when a slot frees. When the QUEUE is
 * stopped (queue_paused), every waiting banner says the issue won't start
 * until the queue is resumed — they switch to the warning palette and link
 * to the Issues page's queue section.
 */
function StageIndicator({
  values,
  next,
  interrupts,
  acting,
  actingLabel,
  stopTarget,
  onStop,
  draft,
  onEdit,
  onStart,
  queued,
  queuePosition,
  queuePaused,
  decisionQueued,
  onStopQueue,
  onStartNow,
  onToggleQueuePause,
}: {
  values: ThreadState["values"];
  next: string[];
  interrupts: ThreadState["interrupts"];
  acting: boolean;
  /** The pending action's own label — a decision registration must not be
   * mistaken for the pipeline starting to run. */
  actingLabel?: string | null;
  stopTarget: string | null;
  onStop: () => void;
  draft: boolean;
  onEdit: () => void;
  onStart: () => void;
  queued: boolean;
  queuePosition: { position: number; total: number } | null;
  /** The QUEUE is stopped (pipeline/meta -> queue_paused): the banners must
   * say nothing starts until the queue is resumed. */
  queuePaused: boolean;
  /** A decision on this PAUSED issue is registered and queued at the top (its
   * resume payload waits for a slot): the interrupt banners carry the chosen
   * action and the queue position. */
  decisionQueued: {
    decision: QueuedDecision;
    position: number;
    total: number;
  } | null;
  onStopQueue: () => void;
  onStartNow: () => void;
  /** Stop / resume the WHOLE queue from the decision-registered banner
   * (issue #46): changing a registered decision requires the queue to be
   * stopped first, so the control lives right where the decision does. */
  onToggleQueuePause: () => void;
}) {
  const stage = next?.[0];
  const stopButton = stopTarget ? (
    <StopButton target={stopTarget} onStop={onStop} />
  ) : null;

  if (acting) {
    return (
      <div className="flex items-center gap-2 rounded-lg border border-border bg-card px-3 py-2 text-sm text-muted-foreground">
        <Spinner label={actingLabel ?? "Pipeline running"} size="0.875rem" />
        <span>
          {actingLabel ? (
            actingLabel
          ) : (
            <>
              {stage && (
                <>
                  Current stage:{" "}
                  <span className="font-mono text-xs text-foreground">{stage}</span> —{" "}
                </>
              )}
              Running…
            </>
          )}
        </span>
        {stopButton}
      </div>
    );
  }

  if (draft) {
    return (
      <div className="flex flex-wrap items-center gap-2 rounded-lg border border-border bg-card px-3 py-2 text-sm text-muted-foreground">
        <IconClock size={14} className="shrink-0" />
        <span className="min-w-0">
          Not started — Start queues it{queuePaused
            ? ", but the queue is stopped, so nothing will start until you resume the queue."
            : "; the pipeline runs when a slot frees."}
        </span>
        <button
          type="button"
          onClick={onEdit}
          title="Edit the description, branches, and pipeline config — nothing runs yet"
          className="ms-auto inline-flex min-h-10 shrink-0 items-center rounded border border-border-strong px-3 text-sm font-medium hover:bg-muted"
        >
          Edit
        </button>
        <button
          type="button"
          onClick={onStart}
          title="Queue the issue — the dispatcher starts it (first-in, first-out) when a concurrency slot frees"
          className="inline-flex min-h-10 shrink-0 items-center rounded bg-accent px-4 text-sm font-medium text-accent-foreground hover:opacity-90"
        >
          Start
        </button>
      </div>
    );
  }

  if (queued) {
    const positionSuffix = queuePosition
      ? ` — position ${queuePosition.position} of ${queuePosition.total}`
      : "";
    return (
      <div
        className={
          queuePaused
            ? "flex flex-wrap items-center gap-2 rounded-lg border border-warning/40 bg-warning/5 px-3 py-2 text-sm text-warning"
            : "flex flex-wrap items-center gap-2 rounded-lg border border-border bg-card px-3 py-2 text-sm text-muted-foreground"
        }
      >
        {queuePaused ? (
          <IconPause size={14} className="shrink-0" />
        ) : (
          <IconClock size={14} className="shrink-0" />
        )}
        <span className="min-w-0">
          In queue{positionSuffix} —
          {queuePaused ? (
            <>
              {" "}the queue is stopped, so this issue won&apos;t start until the
              queue is resumed.{" "}
              <Link
                href="/issues#waiting"
                className="font-medium underline underline-offset-2 hover:opacity-80"
              >
                View the queue
              </Link>
            </>
          ) : (
            " the pipeline starts when a slot frees."
          )}
        </span>
        <button
          type="button"
          onClick={onStopQueue}
          disabled={acting}
          title="Leave the queue — the issue goes back to draft so you can edit it"
          className="ms-auto inline-flex min-h-10 shrink-0 items-center gap-1 rounded border border-danger/50 px-2.5 text-xs font-medium text-danger hover:bg-danger/10 disabled:opacity-60"
        >
          <IconPause size={13} />
          {acting ? "Stopping…" : "Stop"}
        </button>
        <button
          type="button"
          onClick={onStartNow}
          title="Start immediately — bypasses the queue and the concurrency limit"
          className="inline-flex min-h-10 shrink-0 items-center rounded bg-success px-4 text-sm font-medium text-success-foreground hover:opacity-90"
        >
          Start now
        </button>
      </div>
    );
  }

  if (interrupts.length > 0) {
    const kind = (interrupts[0].value as { kind?: string }).kind ?? "gate";
    // A registered decision no longer asks for human attention: the banner
    // drops the gate/escalation warning palette and names the queued action.
    // The card below stays mounted — but CHANGING the registered decision
    // requires the queue to be STOPPED (issue #46: the dispatcher can
    // consume the item on any tick and bury the change), so the banner
    // carries the stop/resume toggle — the protocol's first step, right
    // where the change happens.
    const pausedSuffix = queuePaused
      ? " The queue is stopped, so nothing resumes until you resume the queue."
      : "";
    if (decisionQueued) {
      const label = decisionActionLabel(decisionQueued.decision.action);
      return (
        <div className="flex flex-wrap items-center gap-2 rounded-lg border border-border bg-card px-3 py-2 text-sm text-muted-foreground">
          <IconCheckCircle size={14} className="shrink-0 text-success" aria-hidden="true" />
          <span className="min-w-0">
            <span className="font-medium text-foreground">
              Decision registered: {label}
            </span>{" "}
            — queued at position {decisionQueued.position} of{" "}
            {decisionQueued.total}; the pipeline resumes at the next free
            slot.{pausedSuffix}
            {queuePaused
              ? " You can decide again below to change it."
              : " To change it, stop the queue first, then decide again below."}
          </span>
          <button
            type="button"
            onClick={onToggleQueuePause}
            title={
              queuePaused
                ? "Resume dispatching — the worker starts queued issues again from its next tick"
                : "Stop queue — the worker starts nothing new until you resume (running issues are unaffected). Changing the registered decision requires the stopped queue."
            }
            className={
              queuePaused
                ? "ms-auto inline-flex min-h-10 shrink-0 items-center gap-1.5 rounded bg-accent px-3 text-sm font-medium text-accent-foreground hover:opacity-90"
                : "ms-auto inline-flex min-h-10 shrink-0 items-center gap-1.5 rounded border border-border-strong px-3 text-sm font-medium hover:bg-muted"
            }
          >
            <IconPause size={14} />
            {queuePaused ? "Start queue" : "Stop queue"}
          </button>
          {kind !== "escalation" && (
            <button
              type="button"
              onClick={() => openNodePanel(kind)}
              className="min-h-10 rounded border border-border-strong px-2.5 text-xs font-medium hover:bg-muted"
            >
              Open gate
            </button>
          )}
        </div>
      );
    }
    if (kind === "escalation") {
      // The escalation card renders right below with the actions.
      return (
        <div className="flex items-center gap-2 rounded-lg border border-danger/50 bg-danger/10 px-3 py-2 text-sm text-danger">
          <IconAlertTriangle size={14} />
          <span className="min-w-0">Escalated — choose how to proceed below.</span>
        </div>
      );
    }
    return (
      <div className="flex flex-wrap items-center gap-2 rounded-lg border border-warning/50 bg-warning/10 px-3 py-2 text-sm text-warning">
        <IconPause size={14} />
        <span className="min-w-0">
          Current stage: <span className="font-mono text-xs">{kind}</span> —
          awaiting your decision.
        </span>
        <button
          type="button"
          onClick={() => openNodePanel(kind)}
          className="ms-auto min-h-10 rounded border border-warning/60 px-2.5 py-1 text-xs font-medium hover:bg-warning/20"
        >
          Open gate
        </button>
      </div>
    );
  }
  if (values.status === "done") {
    return (
      <div className="flex items-center gap-2 rounded-lg border border-success/40 bg-success/10 px-3 py-2 text-sm text-success">
        <IconCheckCircle size={16} />
        Pipeline complete.
      </div>
    );
  }
  if (values.status === "escalated") {
    return (
      <div className="flex items-center gap-2 rounded-lg border border-danger/40 bg-danger/10 px-3 py-2 text-sm text-danger">
        <IconAlertTriangle size={16} />
        <span>Escalated — this issue needs your decision (see the card below).</span>
      </div>
    );
  }
  if (values.status === "cancelled") {
    // Terminal: no spinner — a cancelled issue is closed, not "running".
    return (
      <div className="flex items-center gap-2 rounded-lg border border-border bg-card px-3 py-2 text-sm text-muted-foreground">
        <IconX size={16} />
        <span>Issue cancelled — the pipeline is closed (history kept).</span>
      </div>
    );
  }
  return (
    <div className="flex items-center gap-2 rounded-lg border border-border bg-card px-3 py-2 text-sm text-muted-foreground">
      <Spinner label="Pipeline running" size="0.875rem" />
      <span>
        Current stage:{" "}
        <span className="font-mono text-xs text-foreground">
          {stage ?? values.status ?? "…"}
        </span>{" "}
        — running…
      </span>
      {stopButton}
    </div>
  );
}

/**
 * Stop button for the running banner: two-step confirm (stopping interrupts
 * the node's agent session mid-work), then the stop flow cancels the run and
 * escalates — the confirmation step disarms itself after a few seconds.
 */
function StopButton({ target, onStop }: { target: string; onStop: () => void }) {
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!confirm) return;
    const t = setTimeout(() => setConfirm(false), 4_000);
    return () => clearTimeout(t);
  }, [confirm]);

  return (
    <button
      type="button"
      disabled={busy}
      onClick={() => {
        if (!confirm) {
          setConfirm(true);
          return;
        }
        setBusy(true);
        onStop();
      }}
      title={`Stop the ${target} node (interrupts its agent session)`}
      className="ms-auto shrink-0 rounded border border-danger/60 px-2 py-0.5 text-xs font-medium text-danger hover:bg-danger/10 disabled:opacity-60"
    >
      {busy ? "Stopping…" : confirm ? `Confirm stop ${target}?` : "Stop"}
    </button>
  );
}