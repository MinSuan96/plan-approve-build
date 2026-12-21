"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import {
  type MouseEvent,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import { STATUS_FILTER_OPTIONS, StatusBadge } from "@/components/status-badge";
import { RelativeTime } from "@/components/relative-time";
import { RunTiming } from "@/components/timing";
import { EmptyState } from "@/components/empty-state";
import { Spinner } from "@/components/spinner";
import { ConfirmDialog } from "@/components/confirm-dialog";
import {
  IssueQueueHeader,
  IssueQueueSections,
  useIssueQueue,
} from "@/components/issue-queue";
import { useToast } from "@/components/toast";
import { playAttentionChime } from "@/lib/notification-sound";
import {
  canStopRow,
  isHumanWaitingStatus,
  queuedDecisionByThread,
  type ActiveRow,
  type DraftRow,
} from "@/lib/queue";
import { QueuedDecisionBadge } from "@/components/decision-registered";
import { storeDelete, storePut, storeSearch } from "@/lib/store";
import { cleanupIssueWorktrees, type CleanupResult } from "@/lib/worktree-cleanup";
import { IconAlertTriangle, IconPlus, IconTrash, IconX } from "@/components/icons";

interface ThreadRow {
  thread_id: string;
  created_at: string;
  values?: {
    status?: string;
    round?: number;
    issue?: string;
    title?: string;
    repo?: string;
    /** Run-timing metadata (issue #35): when the run started / completed —
     * the timing cell renders them; never-started and legacy rows fall back
     * to ``created_at``. */
    started_at?: string;
    completed_at?: string;
  };
  interrupted?: boolean;
  /** Pinned pipeline config name (null/undefined = unresolvable). */
  config?: string | null;
  /** The LIVE stage marker (pipeline/nodes/<thread_id>): the stage id the
   * thread's running node named — present only while a stage is in flight.
   * The badge shows the stage-level label (implementing / verifying / ...)
   * then; the coarse status stays the filter's vocabulary. */
  stage?: string;
  /** The marker stage's kind (pin-resolved); null/undefined when the marker
   * is gone or unresolvable — the badge falls back to ``status``. */
  stage_kind?: string | null;
}

/** One row of the "Not in queue" table (issue #48): a draft-index entry OR
 * an unqueued human-waiting issue (a gate pause / escalation with NO queue
 * item — once its decision is registered the DECISION item puts it under
 * "Waiting in queue" and the row leaves this section). The union keeps each
 * kind's own timing field: ``draft_since`` for drafts, the thread's
 * ``updated_at`` for decision rows. */
type NotInQueueRow =
  | ({ kind: "draft" } & DraftRow)
  | ({ kind: "decision" } & ActiveRow);

/** Title if set, else the description's first line, else an em dash. */
function labelOf(values?: { title?: string; issue?: string }): string {
  return values?.title?.trim() || values?.issue?.split("\n")[0]?.trim() || "untitled issue";
}

/** Title if set, else the description's first line, else an em dash. The
 * text sits in a .col-issue-text span: the stacked-card layout ellipsizes
 * it on one line (globals.css); elsewhere it is an unstyled inline. */
function IssueLabel({ values }: { values?: { title?: string; issue?: string } }) {
  const text = values?.title?.trim() || values?.issue?.split("\n")[0]?.trim();
  if (!text) return <span className="text-muted-foreground">—</span>;
  return <span className="col-issue-text">{text}</span>;
}

// "Needs your attention" dismissals: per-browser, keyed by thread id. A
// dismissed item is not shown in the attention section anymore (it stays
// visible in the all-threads table below).
const DISMISS_KEY = "pab_attention_dismissed";

type DismissMap = Record<string, string>;

function loadDismissed(): DismissMap {
  try {
    return JSON.parse(localStorage.getItem(DISMISS_KEY) ?? "{}") as DismissMap;
  } catch {
    return {};
  }
}

// Issues per page. The list paginates SERVER-SIDE: the /api/issues batch
// endpoint fetches only the requested page's thread states (no N+1 fan-out in
// the browser), so a page load is one request and switching pages loads just
// that page.
const PAGE_SIZE = 20;

/** Identity of one /api/issues fetch: mode + page + filters. The displayed
 * rows are pending while it differs from the key the last successful fetch
 * stored — covering page changes AND filter changes (server-side now). */
function listKey(
  showAll: boolean,
  page: number,
  search: string,
  status: string,
  repo: string,
  config: string,
): string {
  return `${showAll ? "full" : "att"}|${page}|${search}|${status}|${repo}|${config}`;
}

function rowStatus(r: ThreadRow): string {
  return r.values?.status ?? (r.interrupted ? "awaiting_gate" : "error");
}

/** Toast description for a needs-attention item: the status in plain words
 * (mirrors the attention section's badge). */
function attentionDescription(status: string): string {
  if (status === "awaiting_gate") return "waiting at a gate";
  if (status === "escalated") return "escalated";
  return status;
}

export default function IssuesPage() {
  const { toast } = useToast();
  const router = useRouter();
  const [rows, setRows] = useState<ThreadRow[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  // Server-side pagination: the current page (0-based) + the FILTERED total
  // (from the batch endpoint) driving the page controls.
  const [page, setPage] = useState(0);
  const [total, setTotal] = useState(0);
  // The "All issues" section (toolbar + table) is lazy-loaded: hidden on
  // every load behind a reveal button at the page bottom. While hidden the
  // page polls /api/issues in its cheap attention mode; revealing switches
  // to the full mode (server-side-filtered rows + options) and the list
  // fetches on demand. NOT persisted — every load starts hidden.
  const [showAll, setShowAll] = useState(false);
  // Global "needs attention" list from the batch endpoint — covers threads
  // on EVERY page (the endpoint finds paused/stranded ones via the search
  // payload's thread status), not just the current page's rows.
  const [attentionRows, setAttentionRows] = useState<ThreadRow[]>([]);
  // Identity of the displayed rows (see `listKey`). While it differs from
  // the key the last successful fetch stored, the table shows a pending
  // state instead of pretending stale rows are current.
  const [loadedKey, setLoadedKey] = useState<string | null>(null);
  // Request sequencing: only the MOST RECENT refresh may apply its response.
  // Overlapping fetches (a 10s poll in flight when the user changes page, or
  // rapid page clicks) can resolve out of order — without this guard a stale
  // response would snap the table back to an older page's rows (visible
  // zig-zag) until the next poll corrected it, and could flash a stale error.
  const reqSeq = useRef(0);
  // The single-delete confirm target — generalized to every section's rows
  // (queue rows carry their label directly; All issues derives it from the
  // thread's values).
  const [deleteTarget, setDeleteTarget] = useState<{
    thread_id: string;
    label: string;
  } | null>(null);
  // The bulk-delete confirm request — ONE dialog serves every section's
  // selection (the rows resolve when the dialog opens).
  const [bulkDelete, setBulkDelete] = useState<{
    section: "all" | "active" | "items" | "drafts";
    rows: { thread_id: string; label: string }[];
  } | null>(null);
  // The stop-now confirmations: stop interrupts live work, so it confirms
  // like delete does (single + bulk).
  const [stopTarget, setStopTarget] = useState<ActiveRow | null>(null);
  const [bulkStopOpen, setBulkStopOpen] = useState(false);
  const [dismissed, setDismissed] = useState<DismissMap>({});
  // "New needs-attention" toasts: the attention thread ids already reported.
  // The FIRST successful fetch seeds the set silently (an existing backlog
  // must not toast on page load); every later poll toasts the items that
  // NEWLY entered the set. `dismissedRef` keeps the dismissal map fresh for
  // the memoized refresh callback without re-memoizing it (dismissed items
  // never re-toast).
  const seenAttentionRef = useRef<Set<string> | null>(null);
  const dismissedRef = useRef<DismissMap>({});
  // List filters: free-text title search + status + repo + pipeline config.
  // SERVER-SIDE now (the /api/issues full mode applies them across EVERY
  // issue before paginating — not just the loaded page). They apply to the
  // All issues section ONLY; the lifecycle sections render unfiltered.
  const [search, setSearch] = useState("");
  const [statusFilter, setStatusFilter] = useState("all");
  const [repoFilter, setRepoFilter] = useState("all");
  const [configFilter, setConfigFilter] = useState("all");
  // The search input is controlled; the FETCH uses the debounced value (a
  // server round trip per keystroke would be wasteful). The selects apply
  // immediately.
  const [debouncedSearch, setDebouncedSearch] = useState("");
  // Filter options — derived server-side from the rows' resolved config/repo
  // names (no phantom options for deleted configs/repos).
  const [repoOptions, setRepoOptions] = useState<string[]>([]);
  const [configOptions, setConfigOptions] = useState<string[]>([]);
  // Multi-select: thread ids checked in the table (survives filter changes).
  // The bulk bar's Delete button opens the shared bulk-delete dialog.
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const selectAllRef = useRef<HTMLInputElement>(null);
  // The "Not in queue" table's select-all checkbox (its rows live in the
  // queue hook's draftsSelected).
  const draftSelectAllRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    setDismissed(loadDismissed());
  }, []);

  // Keep the dismissal map fresh for the polling toast diff.
  useEffect(() => {
    dismissedRef.current = dismissed;
  }, [dismissed]);

  function dismiss(threadId: string, status: string) {
    setDismissed((prev) => {
      const next = { ...prev, [threadId]: status };
      try {
        localStorage.setItem(DISMISS_KEY, JSON.stringify(next));
      } catch {
        /* storage blocked — dismissal stays in-memory for this session */
      }
      return next;
    });
  }

  const refresh = useCallback(async () => {
    const seq = ++reqSeq.current;
    const key = listKey(
      showAll,
      page,
      debouncedSearch,
      statusFilter,
      repoFilter,
      configFilter,
    );
    try {
      // The mode follows the section: hidden → the cheap attention-only
      // fetch (no rows/options — the load path stays light); revealed → the
      // full mode (server-side filters + pagination + options).
      const params = new URLSearchParams();
      if (showAll) {
        params.set("mode", "full");
        params.set("offset", String(page * PAGE_SIZE));
        params.set("limit", String(PAGE_SIZE));
        const q = debouncedSearch.trim();
        if (q) params.set("q", q);
        if (statusFilter !== "all") params.set("status", statusFilter);
        if (repoFilter !== "all") params.set("repo", repoFilter);
        if (configFilter !== "all") params.set("config", configFilter);
      } else {
        params.set("mode", "attention");
      }
      const res = await fetch(`/api/issues?${params.toString()}`);
      if (!res.ok) throw new Error(`issues fetch failed: ${res.status}`);
      const data = (await res.json()) as {
        rows?: ThreadRow[];
        total?: number;
        attention?: ThreadRow[];
        repos?: string[];
        configs?: string[];
      };
      // Superseded by a newer request (page/filter/mode changed mid-flight)
      // — drop it.
      if (seq !== reqSeq.current) return;
      if (showAll) {
        setRows(data.rows ?? []);
        setTotal(data.total ?? 0);
        setRepoOptions(data.repos ?? []);
        setConfigOptions(data.configs ?? []);
      }
      setLoadedKey(key);
      const attention = data.attention ?? [];
      setAttentionRows(attention);
      // "New needs-attention" toasts: diff the attention set against the
      // seen-set. The first successful fetch seeds silently (an existing
      // backlog must not toast on page load); every later poll toasts the
      // items that NEWLY entered the set — skipping dismissed threads (the
      // user silenced them) — then re-seeds: ids that left attention drop
      // out of the seen-set, so a re-pause re-notifies. The toast mirrors
      // exactly what the attention section shows (same data, same
      // needsAttention semantics), so the two never disagree.
      if (seenAttentionRef.current === null) {
        seenAttentionRef.current = new Set(attention.map((r) => r.thread_id));
      } else {
        const seen = seenAttentionRef.current;
        const fresh = attention.filter(
          (r) =>
            !seen.has(r.thread_id) &&
            dismissedRef.current[r.thread_id] === undefined,
        );
        const CAP = 3;
        for (const r of fresh.slice(0, CAP)) {
          toast({
            variant: "info",
            title: `Needs attention: ${labelOf(r.values)}`,
            description: attentionDescription(rowStatus(r)),
          });
        }
        if (fresh.length > CAP) {
          toast({
            variant: "info",
            title: `${fresh.length - CAP} more issues need attention`,
          });
        }
        // Audible alert for the same event: ONE chime per poll cycle that
        // carried at least one new attention item (a batch chimes once,
        // like the capped toasts above). Dismissed items and re-poll
        // repeats stay silent, exactly like the toast diff.
        if (fresh.length > 0) playAttentionChime();
        seenAttentionRef.current = new Set(attention.map((r) => r.thread_id));
      }
      setError(null);
    } catch (e) {
      // Stale failures are ignored too — don't flash the error banner for a
      // request the user already moved past.
      if (seq !== reqSeq.current) return;
      setError(String(e));
    }
  }, [
    showAll,
    page,
    debouncedSearch,
    statusFilter,
    repoFilter,
    configFilter,
    toast,
  ]);

  // Queue state/actions live in a colocated hook so queue polling/mutations
  // stay independent from issue-list polling. A queue mutation changes issue
  // status (remove/start-now), so refresh the consolidated issue list too.
  const handleQueueMutation = useCallback(() => {
    void refresh();
  }, [refresh]);
  const queue = useIssueQueue({ onQueueMutation: handleQueueMutation });
  // The same parsed queue decisions the queue sections use, joined onto the
  // exhaustive All issues rows. This is presentation only: filtering and
  // pagination still use the underlying pipeline status.
  const decisionByThread = queuedDecisionByThread(queue.snapshot?.items ?? []);

  useEffect(() => {
    refresh();
    const poll = setInterval(refresh, 10_000);
    const onFocus = () => refresh();
    window.addEventListener("focus", onFocus);
    return () => {
      clearInterval(poll);
      window.removeEventListener("focus", onFocus);
    };
  }, [refresh]);

  // The search input debounces into the fetch (server-side filtering — a
  // request per keystroke would be wasteful). A search change that lands in
  // the fetch identity resets to page 0 (the match set changed underneath
  // the pagination); the selects reset it directly in their handlers.
  useEffect(() => {
    const t = setTimeout(() => {
      if (search !== debouncedSearch) setPage(0);
      setDebouncedSearch(search);
    }, 300);
    return () => clearTimeout(t);
  }, [search, debouncedSearch]);

  // Revealing scrolls the section into view (the button sits at the page
  // bottom; the expanded block renders above it).
  const allIssuesRef = useRef<HTMLElement | null>(null);
  useEffect(() => {
    if (showAll) {
      allIssuesRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  }, [showAll]);

  // Clamp to the last page when the total shrinks (deletes) so we never sit on
  // a now-empty page. `pageCount` also drives the pagination controls below.
  const pageCount = Math.max(1, Math.ceil(total / PAGE_SIZE));
  useEffect(() => {
    if (page > pageCount - 1) setPage(pageCount - 1);
  }, [page, pageCount]);

  /** Delete one thread + its store side items (pin — else it orphans and
   * blocks config deletes — plus its queue item, session-tracking,
   * full-output, and pipeline-MCP bus items). A HALT marker goes down FIRST:
   * a node blocked in a stage's wait loop ends its run on its next store-check
   * read instead of git-ing against the worktree about to be deleted beneath
   * it. The issue's WORKTREES are deleted next (the thread state names them;
   * cleanup is best-effort and never blocks the deletion — failures come back
   * in the result for the caller to report). Side-item cleanup is best-effort
   * too; a thread-delete failure propagates. */
  async function deleteThreadSafely(
    threadId: string,
  ): Promise<CleanupResult | null> {
    let cleanup: CleanupResult | null = null;
    try {
      await storePut(["pipeline", "events", threadId], "halt", {
        status: "deleted",
        at: new Date().toISOString(),
      });
    } catch {
      /* best effort — the deletion below is what matters */
    }
    try {
      cleanup = await cleanupIssueWorktrees(threadId);
    } catch {
      /* best effort — the deletion below is what matters */
    }
    const res = await fetch(`/api/aegra/threads/${threadId}`, { method: "DELETE" });
    if (!res.ok && res.status !== 404) throw new Error(`delete failed: ${res.status}`);
    try {
      await storeDelete(["pipeline", "pins"], threadId);
    } catch {
      /* best effort */
    }
    try {
      // Queue item (if the issue was queued) — the worker prunes 404s
      // anyway; this keeps the store clean immediately.
      await storeDelete(["pipeline", "queue"], threadId);
    } catch {
      /* best effort */
    }
    try {
      // Draft index item (if the issue was a draft) — the worker's reconcile
      // sweep prunes the 404 anyway; this keeps the store clean immediately.
      await storeDelete(["pipeline", "drafts"], threadId);
    } catch {
      /* best effort */
    }
    try {
      // Thread-mirror item (if one existed) — the worker's mirror pass
      // prunes the orphan anyway; same ceremony as the items above.
      await storeDelete(["pipeline", "threads"], threadId);
    } catch {
      /* best effort */
    }
    // Session/output/warning-dismissal/signal/halt/node-marker items live at
    // <ns>/<thread_id> with the stage (or "halt") as the KEY — delete via the
    // item's own (full) namespace, not the bare prefix (the bare prefix + key
    // would delete the wrong item or nothing).
    for (const ns of [
      ["pipeline", "sessions"],
      ["pipeline", "outputs"],
      ["pipeline", "model_warnings"],
      ["pipeline", "mcp", "signals"],
      ["pipeline", "events"],
      ["pipeline", "nodes"],
    ] as const) {
      try {
        const items = await storeSearch([...ns], 500);
        for (const item of items) {
          if (item.namespace.includes(threadId)) {
            await storeDelete(item.namespace, item.key);
          }
        }
      } catch {
        /* best effort */
      }
    }
    // The MCP registry is keyed by SESSION id (no thread in the namespace) —
    // swept by value.thread_id, so a deleted issue never leaves orphans.
    try {
      const regs = await storeSearch(["pipeline", "mcp", "registry"], 500);
      for (const item of regs) {
        const v = item.value as { thread_id?: string } | null;
        if (v && v.thread_id === threadId) {
          await storeDelete(["pipeline", "mcp", "registry"], item.key);
        }
      }
    } catch {
      /* best effort */
    }
    return cleanup;
  }

  /** Toast when a worktree cleanup partially failed (the deletion itself
   * succeeded — the leftovers need a manual `git worktree remove`). */
  function reportCleanupFailures(cleanup: CleanupResult | null) {
    if (cleanup && cleanup.failed.length > 0) {
      toast({
        variant: "error",
        title: "Issue deleted — worktree cleanup failed",
        description: cleanup.failed
          .map((f) => `${f.role} (${f.directory || "?"}): ${f.error}`)
          .join("; "),
      });
    }
  }

  async function confirmDelete() {
    const target = deleteTarget;
    // Close the dialog first; the delete runs behind the refreshed list.
    setDeleteTarget(null);
    if (!target) return;
    try {
      const cleanup = await deleteThreadSafely(target.thread_id);
      toast({
        variant: "success",
        title: "Issue deleted",
        description: target.label,
      });
      reportCleanupFailures(cleanup);
    } catch (e) {
      toast({ variant: "error", title: "Delete failed", description: String(e) });
    } finally {
      await refresh();
      await queue.refresh();
    }
  }

  /** Delete every selected issue of ANY section (one dialog, many threads).
   * Failures are counted and reported; the section's selection clears. */
  async function confirmBulkDelete() {
    const req = bulkDelete;
    setBulkDelete(null);
    if (!req || req.rows.length === 0) return;
    let failed = 0;
    const cleanupFailures: CleanupResult["failed"] = [];
    for (const row of req.rows) {
      try {
        const cleanup = await deleteThreadSafely(row.thread_id);
        cleanupFailures.push(...(cleanup?.failed ?? []));
      } catch {
        failed += 1;
      }
    }
    const ok = req.rows.length - failed;
    toast(
      failed > 0
        ? {
            variant: "error",
            title: `Deleted ${ok} of ${req.rows.length} issue(s)`,
            description: `${failed} could not be deleted.`,
          }
        : {
            variant: "success",
            title: `Deleted ${req.rows.length} issue(s)`,
          },
    );
    // One combined toast for every worktree cleanup failure (a per-issue
    // toast would spam the stack on a bulk delete).
    if (cleanupFailures.length > 0) {
      reportCleanupFailures({ removed: [], failed: cleanupFailures });
    }
    // Clear the section the selection belonged to.
    if (req.section === "all") setSelected(new Set());
    else if (req.section === "active") queue.setActiveSelected(new Set());
    else if (req.section === "items") queue.setSelected(new Set());
    else queue.setDraftsSelected(new Set());
    await refresh();
    await queue.refresh();
  }

  /** Open the bulk-delete dialog for a section's CURRENT selection (the
   * rows resolve now — the dialog lists exactly what will be deleted). */
  function requestBulkDelete(section: "all" | "active" | "items" | "drafts") {
    let rows: { thread_id: string; label: string }[] = [];
    if (section === "all") {
      rows = filtered
        .filter((r) => selected.has(r.thread_id))
        .map((r) => ({ thread_id: r.thread_id, label: labelOf(r.values) }));
    } else {
      const snap = queue.snapshot;
      if (snap) {
        const source =
          section === "active" ? snap.active : section === "items" ? snap.items : snap.drafts;
        const sel =
          section === "active"
            ? queue.activeSelected
            : section === "items"
              ? queue.selected
              : queue.draftsSelected;
        rows = source
          .filter((r) => sel.has(r.thread_id))
          .map((r) => ({
            thread_id: r.thread_id,
            label: r.title?.trim() || r.thread_id,
          }));
      }
    }
    setBulkDelete({ section, rows });
  }

  /** Stop now (single): the dialog confirmed — run the stop sequence. */
  async function confirmStop() {
    const target = stopTarget;
    setStopTarget(null);
    if (!target) return;
    await queue.stopNow(target);
  }

  // True while the displayed rows don't match the CURRENT fetch identity
  // (a page/filter/mode-change fetch is in flight). Same-identity polls
  // never trigger it.
  const rowsKey = listKey(
    showAll,
    page,
    debouncedSearch,
    statusFilter,
    repoFilter,
    configFilter,
  );
  const rowsStale = rows !== null && loadedKey !== rowsKey;

  // Needs attention: the batch endpoint computes this globally (every thread
  // paused at a gate/escalation, whatever page it's on); this page only applies
  // the per-browser dismissals. A dismissal is final — the item stays out of
  // this section (it remains visible in the all-threads table below).
  const attention = attentionRows.filter(
    (r) => dismissed[r.thread_id] === undefined,
  );

  const filterActive =
    search.trim() !== "" ||
    statusFilter !== "all" ||
    repoFilter !== "all" ||
    configFilter !== "all";
  // The rows ARE the filtered page: filtering is SERVER-SIDE now (the
  // /api/issues full mode applies q/status/repo/config across EVERY issue
  // before paginating). `filtered` stays the table/selection's row set.
  const filtered = rows ?? [];
  // "Not in queue" (issue #48): every issue that holds NO queue item and is
  // not being worked — the draft index (pipeline/drafts) PLUS the unqueued
  // human-waiting rows (a gate pause / escalation whose decision has NOT
  // been registered yet; a registered DECISION item joins snapshot.items and
  // the row leaves this section for "Waiting in queue"). One union so both
  // row kinds share the table markup; the timing fields stay their own
  // (draft_since vs the thread's updated_at). The section renders UNFILTERED
  // (the toolbar belongs to the All issues section); the hidden All issues
  // list still contains every draft and every other issue.
  const snapshot = queue.snapshot;
  const draftRows = snapshot?.drafts ?? [];
  // The thread ids that HAVE a queue item — a paused issue whose decision
  // is registered lives under "Waiting in queue", never here.
  const queuedThreadIds = new Set(
    (snapshot?.items ?? []).map((r) => r.thread_id),
  );
  const decisionRows = (snapshot?.active ?? [])
    .filter(
      (r) => isHumanWaitingStatus(r.status) && !queuedThreadIds.has(r.thread_id),
    )
    .map((row) => ({ kind: "decision" as const, ...row }));
  const decisionThreadIds = new Set(decisionRows.map((r) => r.thread_id));
  const notInQueueRows: NotInQueueRow[] = [
    // A stale draft-index item whose thread already paused mid-pipeline
    // loses to the decision row (the index lags the state until the worker's
    // next reconcile sweep) — one row per thread, always.
    ...draftRows
      .filter((row) => !decisionThreadIds.has(row.thread_id))
      .map((row) => ({ kind: "draft" as const, ...row })),
    ...decisionRows,
  ];

  function clearFilters() {
    setSearch("");
    setStatusFilter("all");
    setRepoFilter("all");
    setConfigFilter("all");
    setPage(0);
  }

  // --- multi-select over the "Not in queue" drafts -------------------------
  // The selection lives in the queue hook — drafts come from the queue
  // snapshot, and the poll prunes stale ids there. Only DRAFT rows are
  // selectable: a human-waiting decision row is not queueable, so it never
  // joins the selection ("Queue N" must never silently skip a selected
  // item); its row offers Open decision + Delete instead.
  const allDraftsSelected =
    draftRows.length > 0 &&
    draftRows.every((r) => queue.draftsSelected.has(r.thread_id));
  const someDraftsSelected = draftRows.some((r) =>
    queue.draftsSelected.has(r.thread_id),
  );

  function toggleAllDrafts() {
    queue.setDraftsSelected((prev) => {
      const next = new Set(prev);
      if (allDraftsSelected) {
        for (const r of draftRows) next.delete(r.thread_id);
      } else {
        for (const r of draftRows) next.add(r.thread_id);
      }
      return next;
    });
  }

  function toggleOneDraft(id: string) {
    queue.setDraftsSelected((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  // The header checkbox shows the indeterminate (dash) state when only some
  // rows are selected (set via the DOM property).
  useEffect(() => {
    if (draftSelectAllRef.current) {
      draftSelectAllRef.current.indeterminate =
        someDraftsSelected && !allDraftsSelected;
    }
  }, [someDraftsSelected, allDraftsSelected]);

  // The stoppable rows behind the bulk-stop dialog: only rows with live WORK
  // are stoppable (gate/escalation waits are decided on the thread page).
  const bulkStopRows = (queue.snapshot?.active ?? []).filter(
    (r) => queue.activeSelected.has(r.thread_id) && canStopRow(r),
  );

  // Reveal/hide the lazy-loaded All issues section. Revealing clears the
  // rows: whatever the hidden page last loaded is stale by definition —
  // the spinner shows until the fresh full-mode fetch lands.
  function toggleShowAll() {
    const next = !showAll;
    if (next) setRows(null);
    setShowAll(next);
  }

  // Whole-row click → thread page. The thread-id <Link> stays the accessible
  // (keyboard/SR) path; this pointer-level handler just makes the rest of the
  // row/card (which stacks into cards on narrow viewports) clickable too —
  // without wrapping the row in a link, since the row contains a checkbox and
  // a delete button (invalid inside an <a>).
  function handleRowClick(e: MouseEvent, threadId: string) {
    if (e.defaultPrevented) return;
    // Don't hijack modified clicks (open in new tab/window, add to selection).
    if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
    // Interactive targets keep their own behavior: the thread-id link
    // navigates itself; the select checkbox and delete button must not.
    if ((e.target as HTMLElement).closest("a, button, input, label")) return;
    // Drag-to-select text in a row shouldn't navigate on mouseup.
    const sel = window.getSelection();
    if (sel && !sel.isCollapsed) return;
    router.push(`/issues/${threadId}`);
  }

  // --- Multi-select over the filtered rows ---
  const allFilteredSelected =
    filtered.length > 0 && filtered.every((r) => selected.has(r.thread_id));
  const someFilteredSelected = filtered.some((r) => selected.has(r.thread_id));

  function toggleAll() {
    setSelected((prev) => {
      const next = new Set(prev);
      if (allFilteredSelected) {
        for (const r of filtered) next.delete(r.thread_id);
      } else {
        for (const r of filtered) next.add(r.thread_id);
      }
      return next;
    });
  }

  function toggleOne(id: string) {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  function clearSelection() {
    setSelected(new Set());
  }

  // The header checkbox shows the indeterminate (dash) state when only some
  // filtered rows are selected — set via the DOM property (no HTML attribute).
  useEffect(() => {
    if (selectAllRef.current) {
      selectAllRef.current.indeterminate = someFilteredSelected && !allFilteredSelected;
    }
  }, [someFilteredSelected, allFilteredSelected]);

  // Drop selections whose thread no longer exists (deleted elsewhere) — the
  // poll would otherwise keep a stale id selected. Returns `prev` unchanged
  // when nothing was pruned so this never loops.
  useEffect(() => {
    if (!rows) return;
    setSelected((prev) => {
      if (prev.size === 0) return prev;
      const ids = new Set(rows.map((r) => r.thread_id));
      const next = new Set([...prev].filter((id) => ids.has(id)));
      return next.size === prev.size ? prev : next;
    });
  }, [rows]);

  return (
    <div className="mx-auto max-w-5xl space-y-6">
      <div className="flex items-center justify-between">
        <h1 className="text-xl font-semibold tracking-tight">Issues</h1>
        <Link
          href="/issues/new"
          className="flex items-center gap-1.5 rounded bg-accent px-3 py-1.5 text-sm font-medium text-accent-foreground"
        >
          <IconPlus size={14} />
          New issue
        </Link>
      </div>

      <IssueQueueHeader queue={queue} />

      {error && (
        <p
          role="alert"
          className="flex items-center gap-2 rounded-lg border border-danger/40 bg-danger/10 px-3 py-2 text-sm text-danger"
        >
          <IconAlertTriangle size={14} />
          {error} — is the Aegra server running?
        </p>
      )}

      {attention.length > 0 && (
        <section aria-labelledby="attention-heading" className="space-y-2">
          <h2 id="attention-heading" className="text-sm font-semibold text-warning">
            Needs your attention ({attention.length})
          </h2>
          {attention.map((r) => (
            <div key={r.thread_id} className="entry-rise relative">
              <Link
                href={`/issues/${r.thread_id}`}
                className="block rounded-lg border border-warning/40 bg-warning/5 px-4 py-3 hover:border-warning"
              >
                <div className="flex items-center justify-between gap-3 pe-6">
                  <span className="truncate font-mono text-xs text-muted-foreground">
                    {r.thread_id}
                  </span>
                  <span className="flex shrink-0 items-center gap-2">
                    {r.config && (
                      <span className="font-mono text-xs text-muted-foreground">
                        {r.config}
                      </span>
                    )}
                    <StatusBadge status={rowStatus(r)} />
                  </span>
                </div>
                {r.values?.issue && (
                  <p className="mt-1 truncate text-sm">
                    <IssueLabel values={r.values} />
                  </p>
                )}
              </Link>
              <button
                type="button"
                onClick={() => dismiss(r.thread_id, rowStatus(r))}
                aria-label={`Dismiss ${labelOf(r.values)} from needs-attention`}
                title="Dismiss from needs-attention"
                className="absolute end-2 top-2 rounded p-1 text-muted-foreground hover:text-foreground"
              >
                <IconX size={12} />
              </button>
            </div>
          ))}
        </section>
      )}

      <IssueQueueSections
        queue={queue}
        onStopRequest={(r) => setStopTarget(r)}
        onBulkStopRequest={() => setBulkStopOpen(true)}
        onDeleteRequest={(r) =>
          setDeleteTarget({
            thread_id: r.thread_id,
            label: r.title?.trim() || r.thread_id,
          })
        }
        onBulkDeleteRequest={(section) => requestBulkDelete(section)}
      />

      {/* Not in queue: every issue that holds NO queue item and is not being
          worked — the draft index (pipeline/drafts) PLUS the unqueued
          human-waiting rows (a gate pause / escalation whose decision has
          not been registered yet; issue #48). Unfiltered (the toolbar
          belongs to the All issues section); the hidden All issues list
          still contains every draft and every other issue. */}
      <section aria-labelledby="draft-heading" className="scroll-mt-24 space-y-3">
        <h2
          id="draft-heading"
          aria-live="polite"
          className="text-sm font-semibold text-muted-foreground"
        >
          Not in queue ({queue.snapshot === null ? "…" : notInQueueRows.length})
        </h2>

        {queue.snapshot === null && !queue.error && (
          <div className="flex items-center justify-center gap-2 rounded-lg border border-border bg-card py-10 text-sm text-muted-foreground">
            <Spinner label="Loading issues" />
            Loading issues…
          </div>
        )}

        {/* Truly empty: nothing outside the queue — the section is UNFILTERED,
            so there is exactly ONE empty state (the heading never renders
            without a body). */}
        {queue.snapshot !== null && notInQueueRows.length === 0 && (
            <EmptyState
              title="No drafts or pending decisions"
              description="Draft issues and issues paused at a gate or escalation (awaiting a human decision) appear here. Create an issue when you're ready to start it."
              action={
                <Link
                  href="/issues/new"
                  className="flex min-h-10 items-center gap-1.5 rounded bg-accent px-3 py-1.5 text-sm font-medium text-accent-foreground"
                >
                  <IconPlus size={14} />
                  New issue
                </Link>
              }
            />
          )}

        {notInQueueRows.length > 0 && (
          <div
            className="table-wrap"
            tabIndex={0}
            role="region"
            aria-label="Issues not in the queue"
          >
            <table>
              <caption className="visually-hidden">
                Issues not in the queue — drafts and issues paused for a human
                decision
              </caption>
              <thead>
                <tr>
                  <th scope="col" className="col-select">
                    <input
                      ref={draftSelectAllRef}
                      type="checkbox"
                      checked={allDraftsSelected}
                      onChange={toggleAllDrafts}
                      disabled={draftRows.length === 0}
                      aria-label="Select all drafts"
                      title="Select all drafts"
                      className="col-select-box size-3.5 cursor-pointer align-middle"
                    />
                  </th>
                  <th scope="col">Thread</th>
                  <th scope="col">Issue</th>
                  <th scope="col">Repo</th>
                  <th scope="col">Pipeline</th>
                  <th scope="col">Status</th>
                  <th scope="col">Timing</th>
                  <th scope="col">
                    <span className="visually-hidden">Actions</span>
                  </th>
                </tr>
              </thead>
              <tbody>
                {notInQueueRows.map((r) => (
                  <tr
                    key={r.thread_id}
                    onClick={(e) => handleRowClick(e, r.thread_id)}
                  >
                    <td className="col-select">
                      {/* Only drafts are selectable (the bulk Queue flow);
                          a decision row is not queueable — it offers Open
                          decision + Delete instead. */}
                      {r.kind === "draft" ? (
                        <input
                          type="checkbox"
                          checked={queue.draftsSelected.has(r.thread_id)}
                          onChange={() => toggleOneDraft(r.thread_id)}
                          aria-label={`Select draft: ${r.title?.trim() || r.thread_id}`}
                          className="col-select-box size-3.5 cursor-pointer align-middle"
                        />
                      ) : null}
                    </td>
                    <th scope="row" className="col-thread">
                      <Link
                        href={`/issues/${r.thread_id}`}
                        className="inline-block max-w-24 truncate font-mono text-xs text-accent underline-offset-2 hover:underline"
                        title={r.thread_id}
                      >
                        {r.thread_id}
                      </Link>
                    </th>
                    <td className="col-issue">
                      <IssueLabel values={{ title: r.title }} />
                    </td>
                    <td className="col-repo">
                      {r.repo ? (
                        <span className="font-mono text-xs">{r.repo}</span>
                      ) : (
                        <span className="text-muted-foreground">—</span>
                      )}
                    </td>
                    <td className="col-pipeline">
                      {r.config ? (
                        <span className="font-mono text-xs">{r.config}</span>
                      ) : (
                        <span className="text-muted-foreground">—</span>
                      )}
                    </td>
                    {/* The status column (standardized across the sections):
                        the row's own status — "draft" for a draft row, the
                        pause it waits at ("waiting" / "escalated") for a
                        human-waiting one, whatever the state says when the
                        row is stale. */}
                    <td className="col-status">
                      {r.status ? (
                        <StatusBadge status={r.status} />
                      ) : (
                        <span className="text-muted-foreground">—</span>
                      )}
                    </td>
                    {/* The timing cell: when it became a draft (the draft
                        index's draft_since); for a human-waiting row the
                        thread's updated_at (the pause's last touch) — an em
                        dash when neither exists. */}
                    <td className="col-timing text-xs text-muted-foreground">
                      {(() => {
                        const at =
                          r.kind === "draft" ? r.draft_since : r.updated_at;
                        const label =
                          r.kind === "draft" ? "draft since" : "updated";
                        return at ? (
                          <span className="whitespace-nowrap">
                            {label} <RelativeTime iso={at} />
                          </span>
                        ) : (
                          "—"
                        );
                      })()}
                    </td>
                    <td className="col-actions">
                      <div className="flex items-center justify-end gap-1.5">
                        {r.kind === "draft" ? (
                          <button
                            type="button"
                            onClick={() => void queue.queueNow(r)}
                            disabled={queue.acting || r.missing}
                            aria-label={`Queue now: ${r.title?.trim() || r.thread_id}`}
                            title="Queue this issue now — it joins the waiting queue; the dispatcher starts it when a slot frees"
                            className="min-h-10 rounded border border-border-strong px-2.5 py-1.5 text-xs text-muted-foreground hover:text-foreground disabled:opacity-40"
                          >
                            Queue now
                          </button>
                        ) : (
                          <button
                            type="button"
                            onClick={() => router.push(`/issues/${r.thread_id}`)}
                            aria-label={`Open decision: ${r.title?.trim() || r.thread_id}`}
                            title="Open the issue's page — its decision card (gate / escalation) is there"
                            className="min-h-10 rounded border border-border-strong px-2.5 py-1.5 text-xs text-muted-foreground hover:text-foreground"
                          >
                            Open decision
                          </button>
                        )}
                        <button
                          type="button"
                          onClick={() =>
                            setDeleteTarget({
                              thread_id: r.thread_id,
                              label: r.title?.trim() || r.thread_id,
                            })
                          }
                          disabled={queue.acting}
                          aria-label={`Delete issue: ${r.title?.trim() || r.thread_id}`}
                          title="Delete the issue completely (thread, checkpoints, run history)"
                          className="min-h-10 rounded p-1.5 text-muted-foreground hover:text-danger disabled:opacity-40"
                        >
                          <IconTrash size={14} />
                        </button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}

        {/* Bulk-action bar: shown while any draft is selected. Queue is one
            click (reversible via Unqueue); Delete confirms. */}
        {queue.draftsSelected.size > 0 && (
          <div
            role="status"
            aria-live="polite"
            className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-accent/40 bg-accent/5 px-3 py-2"
          >
            <span className="text-sm">
              <span className="font-medium">{queue.draftsSelected.size}</span>{" "}
              draft{queue.draftsSelected.size === 1 ? "" : "s"} selected
            </span>
            <span className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => queue.setDraftsSelected(new Set())}
                className="min-h-10 rounded border border-border-strong px-2.5 py-1 text-xs text-muted-foreground hover:text-foreground"
              >
                Clear
              </button>
              <button
                type="button"
                onClick={() => void queue.bulkQueueNow()}
                disabled={queue.acting}
                className="min-h-10 rounded border border-border-strong px-2.5 py-1 text-xs text-muted-foreground hover:text-foreground disabled:opacity-60"
              >
                Queue {queue.draftsSelected.size}
              </button>
              <button
                type="button"
                onClick={() => requestBulkDelete("drafts")}
                disabled={queue.acting}
                className="flex min-h-10 items-center gap-1 rounded bg-danger px-2.5 py-1 text-xs font-medium text-danger-foreground hover:opacity-90 disabled:opacity-60"
              >
                <IconTrash size={12} />
                Delete {queue.draftsSelected.size}
              </button>
            </span>
          </div>
        )}
      </section>

      {/* The "All issues" section + its toolbar: lazy-loaded and hidden on
          every load behind the reveal button at the page bottom — the load
          path never fetches or renders it. Revealing switches /api/issues
          to its full mode: the q/status/repo/config filters are SERVER-SIDE
          and match across EVERY issue (not just the loaded page). */}
      {showAll && (
        <section
          ref={allIssuesRef}
          id="all-issues"
          aria-labelledby="all-issues-heading"
          className="scroll-mt-24 space-y-3"
        >
          <h2
            id="all-issues-heading"
            aria-live="polite"
            className="text-sm font-semibold text-muted-foreground"
          >
            {filterActive
              ? `All issues (${rows === null ? "…" : `${total} matching`})`
              : `All issues (${rows === null ? "…" : total})`}
          </h2>

          {/* The filter toolbar — serves THIS section only (server-side). */}
          <search aria-label="Filter issues" className="flex flex-wrap items-end gap-3">
            <div className="flex min-w-52 flex-1 flex-col gap-1">
              <label
                htmlFor="issue-search"
                className="text-xs font-medium text-muted-foreground"
              >
                Search by title
              </label>
              <input
                id="issue-search"
                type="search"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="Filter by issue title…"
                autoComplete="off"
                spellCheck={false}
                className="w-full rounded-lg border border-border-strong bg-card px-3 py-1.5 text-sm outline-none focus:border-accent"
              />
            </div>
            <div className="flex min-w-52 flex-1 flex-col gap-1">
              <label
                htmlFor="status-filter"
                className="text-xs font-medium text-muted-foreground"
              >
                Status
              </label>
              <select
                id="status-filter"
                value={statusFilter}
                onChange={(e) => {
                  setStatusFilter(e.target.value);
                  setPage(0);
                }}
                className="w-full rounded-lg border border-border-strong bg-card px-3 py-1.5 text-sm outline-none focus:border-accent"
              >
                <option value="all">All statuses</option>
                {STATUS_FILTER_OPTIONS.map((o) => (
                  <option key={o.value} value={o.value}>
                    {o.label}
                  </option>
                ))}
              </select>
            </div>
            <div className="flex min-w-52 flex-1 flex-col gap-1">
              <label
                htmlFor="issue-repo-filter"
                className="text-xs font-medium text-muted-foreground"
              >
                Repo
              </label>
              <select
                id="issue-repo-filter"
                value={repoFilter}
                onChange={(e) => {
                  setRepoFilter(e.target.value);
                  setPage(0);
                }}
                className="w-full rounded-lg border border-border-strong bg-card px-3 py-1.5 text-sm outline-none focus:border-accent"
              >
                <option value="all">All repos</option>
                {repoOptions.map((r) => (
                  <option key={r} value={r}>
                    {r}
                  </option>
                ))}
              </select>
            </div>
            <div className="flex min-w-52 flex-1 flex-col gap-1">
              <label
                htmlFor="issue-config-filter"
                className="text-xs font-medium text-muted-foreground"
              >
                Pipeline
              </label>
              <select
                id="issue-config-filter"
                value={configFilter}
                onChange={(e) => {
                  setConfigFilter(e.target.value);
                  setPage(0);
                }}
                className="w-full rounded-lg border border-border-strong bg-card px-3 py-1.5 text-sm outline-none focus:border-accent"
              >
                <option value="all">All pipelines</option>
                {configOptions.map((c) => (
                  <option key={c} value={c}>
                    {c}
                  </option>
                ))}
              </select>
            </div>
            {filterActive && (
              <button
                type="button"
                onClick={clearFilters}
                className="min-h-10 rounded border border-border-strong px-3 py-1.5 text-sm text-muted-foreground hover:text-foreground"
              >
                Clear filters
              </button>
            )}
          </search>

          {rows === null && !error && (
            <div className="flex items-center justify-center gap-2 rounded-lg border border-border bg-card py-10 text-sm text-muted-foreground">
              <Spinner label="Loading issues" />
              Loading issues…
            </div>
          )}

          {rows !== null && rows.length === 0 && !filterActive && (
            <EmptyState
              title="No issues yet"
              description="Write an issue and the agent will propose a plan for your approval."
              action={
                <Link
                  href="/issues/new"
                  className="flex items-center gap-1.5 rounded bg-accent px-3 py-1.5 text-sm font-medium text-accent-foreground"
                >
                  <IconPlus size={14} />
                  Create your first issue
                </Link>
              }
            />
          )}

          {rows !== null && rows.length === 0 && filterActive && (
            <div className="rounded-lg border border-border bg-card px-4 py-8 text-center">
              <p className="text-sm text-muted-foreground">
                No issues match your filters.
              </p>
              <button
                type="button"
                onClick={clearFilters}
                className="mt-2 rounded border border-border-strong px-3 py-1.5 text-sm text-muted-foreground hover:text-foreground"
              >
                Clear filters
              </button>
            </div>
          )}

          {filtered.length > 0 && (
            <div
              className={`table-wrap transition-opacity${rowsStale ? " opacity-60" : ""}`}
              tabIndex={0}
              role="region"
              aria-label="All pipeline issues"
              aria-busy={rowsStale || undefined}
            >
              <table>
                <caption className="visually-hidden">
                  Pipeline issues with their status and run timing
                </caption>
                <thead>
                  <tr>
                    <th scope="col" className="col-select">
                      <input
                        ref={selectAllRef}
                        type="checkbox"
                        checked={allFilteredSelected}
                        onChange={toggleAll}
                        aria-label="Select all issues"
                        title="Select all"
                        className="col-select-box size-3.5 cursor-pointer align-middle"
                      />
                    </th>
                    <th scope="col">Thread</th>
                    <th scope="col">Issue</th>
                    <th scope="col">Repo</th>
                    <th scope="col">Pipeline</th>
                    <th scope="col">Status</th>
                    <th scope="col">Timing</th>
                    <th scope="col">
                      <span className="visually-hidden">Actions</span>
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {filtered.map((r) => (
                    <tr
                      key={r.thread_id}
                      onClick={(e) => handleRowClick(e, r.thread_id)}
                    >
                      <td className="col-select">
                        <input
                          type="checkbox"
                          checked={selected.has(r.thread_id)}
                          onChange={() => toggleOne(r.thread_id)}
                          aria-label={`Select issue: ${labelOf(r.values)}`}
                          className="col-select-box size-3.5 cursor-pointer align-middle"
                        />
                      </td>
                      <th scope="row" className="col-thread">
                        <Link
                          href={`/issues/${r.thread_id}`}
                          className="inline-block max-w-24 truncate font-mono text-xs text-accent underline-offset-2 hover:underline"
                          title={r.thread_id}
                        >
                          {r.thread_id}
                        </Link>
                      </th>
                      <td className="col-issue">
                        <IssueLabel values={r.values} />
                      </td>
                      <td className="col-repo">
                        {r.values?.repo ? (
                          <span className="font-mono text-xs">{r.values.repo}</span>
                        ) : (
                          <span className="text-muted-foreground">—</span>
                        )}
                      </td>
                      <td className="col-pipeline">
                        {r.config ? (
                          <span className="font-mono text-xs">{r.config}</span>
                        ) : (
                          <span className="text-muted-foreground">—</span>
                        )}
                      </td>
                      <td className="col-status">
                        {/* A registered decision replaces the ambiguous waiting
                            badge. Otherwise the live-stage join (the API
                            routes' marker lookup) shows the stage-level label
                            while a stage is in flight, then the coarse status. */}
                        {(() => {
                          const decision = decisionByThread.get(r.thread_id);
                          if (decision) {
                            return <QueuedDecisionBadge decision={decision} />;
                          }
                          return (
                            <StatusBadge
                              status={rowStatus(r)}
                              stage={r.stage}
                              stageKind={r.stage_kind}
                            />
                          );
                        })()}
                      </td>
                      {/* The timing cell (issue #35): started + took —
                          replaces the old "Created" column. Rows that never
                          started (draft/queued, legacy threads) fall back to
                          the thread's created_at. */}
                      <td className="col-timing text-xs text-muted-foreground">
                        <RunTiming
                          startedAt={r.values?.started_at}
                          completedAt={r.values?.completed_at}
                          fallbackAt={r.created_at}
                          fallbackLabel="created"
                        />
                      </td>
                      <td className="col-actions">
                        <button
                          type="button"
                          onClick={() =>
                            setDeleteTarget({
                              thread_id: r.thread_id,
                              label: labelOf(r.values),
                            })
                          }
                          aria-label={`Delete issue: ${labelOf(r.values)}`}
                          title="Delete the issue completely (thread, checkpoints, run history)"
                          className="min-h-10 rounded p-1.5 text-muted-foreground hover:text-danger"
                        >
                          <IconTrash size={14} />
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          {/* Pagination: server-side pages. Previous/Next fetch the adjacent
              page (only that page's thread states load — nothing is prefetched). */}
          {rows !== null && pageCount > 1 && (
            <div className="flex flex-wrap items-center justify-between gap-3">
              <span className="text-xs text-muted-foreground">
                Showing {page * PAGE_SIZE + 1}–
                {Math.min((page + 1) * PAGE_SIZE, total)} of {total}
              </span>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => setPage((p) => Math.max(0, p - 1))}
                  disabled={page === 0}
                  aria-label="Previous page"
                  className="rounded border border-border-strong px-2.5 py-1 text-xs text-muted-foreground hover:text-foreground disabled:opacity-40"
                >
                  ‹ Previous
                </button>
                <span className="flex items-center gap-1.5 text-xs text-muted-foreground">
                  Page {page + 1} of {pageCount}
                  {/* Reserved-size slot: the spinner appearing/disappearing must
                      not shift the controls horizontally. */}
                  <span
                    className="inline-flex h-3 w-3 items-center justify-center"
                    aria-hidden={!rowsStale}
                  >
                    {rowsStale && <Spinner label="Loading page" size="0.75rem" />}
                  </span>
                </span>
                <button
                  type="button"
                  onClick={() => setPage((p) => Math.min(pageCount - 1, p + 1))}
                  disabled={page >= pageCount - 1}
                  aria-label="Next page"
                  className="rounded border border-border-strong px-2.5 py-1 text-xs text-muted-foreground hover:text-foreground disabled:opacity-40"
                >
                  Next ›
                </button>
              </div>
            </div>
          )}

          {/* Bulk-action bar: shown while any issue is selected, below the
              table so the selection stays in view while scrolling it. */}
          {selected.size > 0 && (
            <div
              role="status"
              aria-live="polite"
              className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-accent/40 bg-accent/5 px-3 py-2"
            >
              <span className="text-sm">
                <span className="font-medium">{selected.size}</span> issue
                {selected.size === 1 ? "" : "s"} selected
              </span>
              <span className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={clearSelection}
                  className="rounded border border-border-strong px-2.5 py-1 text-xs text-muted-foreground hover:text-foreground"
                >
                  Clear
                </button>
                <button
                  type="button"
                  onClick={() => requestBulkDelete("all")}
                  className="flex min-h-10 items-center gap-1 rounded bg-danger px-2.5 py-1 text-xs font-medium text-danger-foreground hover:opacity-90"
                >
                  <IconTrash size={12} />
                  Delete {selected.size}
                </button>
              </span>
            </div>
          )}
        </section>
      )}

      {/* The reveal control for the lazy-loaded All issues section above —
          hidden on every load; revealing fetches the list on demand. */}
      <div className="flex justify-center">
        <button
          type="button"
          onClick={toggleShowAll}
          aria-expanded={showAll}
          className="min-h-10 rounded-lg border border-border-strong px-4 py-2 text-sm text-muted-foreground hover:text-foreground"
        >
          {showAll ? "Hide all issues" : "Show all issues"}
        </button>
      </div>

      <ConfirmDialog
        open={deleteTarget !== null}
        destructive
        title="Delete issue?"
        description={
          deleteTarget
            ? `Permanently delete "${deleteTarget.label}"? The thread, its checkpoints and run history will be gone.`
            : undefined
        }
        confirmLabel="Delete"
        onConfirm={confirmDelete}
        onClose={() => setDeleteTarget(null)}
      />

      <ConfirmDialog
        open={bulkDelete !== null}
        destructive
        title={`Delete ${bulkDelete?.rows.length ?? 0} issue${bulkDelete?.rows.length === 1 ? "" : "s"}?`}
        description="The selected threads, their checkpoints, run history, and pins will be permanently deleted. Running work is halted first."
        confirmLabel={`Delete ${bulkDelete?.rows.length ?? 0}`}
        onConfirm={() => void confirmBulkDelete()}
        onClose={() => setBulkDelete(null)}
      >
        <ul className="mt-3 max-h-56 space-y-1 overflow-y-auto">
          {(bulkDelete?.rows ?? []).map((r) => (
            <li
              key={r.thread_id}
              className="truncate rounded border border-border-strong px-2.5 py-1.5 text-left text-sm"
              title={r.thread_id}
            >
              {r.label}
            </li>
          ))}
        </ul>
      </ConfirmDialog>

      {/* Stop now (single): interrupts the live work and escalates the issue
          for the human decision point on its page. */}
      <ConfirmDialog
        open={stopTarget !== null}
        destructive
        title="Stop issue?"
        description={
          stopTarget
            ? `The running work of "${stopTarget.title?.trim() || stopTarget.thread_id}" is interrupted and the issue escalates for your decision — retry, restart or cancel — on its page.`
            : undefined
        }
        confirmLabel="Stop"
        onConfirm={() => void confirmStop()}
        onClose={() => setStopTarget(null)}
      />

      {/* Stop N (bulk): the same stop sequence per selected issue — only the
          rows with live work are stoppable (the count reflects those). */}
      <ConfirmDialog
        open={bulkStopOpen}
        destructive
        title={`Stop ${bulkStopRows.length} issue${bulkStopRows.length === 1 ? "" : "s"}?`}
        description="Each issue's running work is interrupted and escalates for your decision (retry / restart / cancel) on its page."
        confirmLabel={`Stop ${bulkStopRows.length}`}
        onConfirm={() => {
          setBulkStopOpen(false);
          void queue.bulkStopNow();
        }}
        onClose={() => setBulkStopOpen(false)}
      >
        <ul className="mt-3 max-h-56 space-y-1 overflow-y-auto">
          {bulkStopRows.map((r) => (
            <li
              key={r.thread_id}
              className="truncate rounded border border-border-strong px-2.5 py-1.5 text-left text-sm"
              title={r.thread_id}
            >
              {r.title?.trim() || r.thread_id}
            </li>
          ))}
        </ul>
      </ConfirmDialog>
    </div>
  );
}