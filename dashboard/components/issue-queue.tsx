"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import {
  type Dispatch,
  type MouseEvent,
  type SetStateAction,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import { StatusBadge } from "@/components/status-badge";
import { RelativeTime } from "@/components/relative-time";
import { RunTiming } from "@/components/timing";
import { EmptyState } from "@/components/empty-state";
import { Spinner } from "@/components/spinner";
import { ConfirmDialog } from "@/components/confirm-dialog";
import { useToast } from "@/components/toast";
import { storeDelete, storePut } from "@/lib/store";
import {
  SLOT_STATUSES,
  queueLabel,
  type QueueRow,
  type QueueSnapshot,
} from "@/lib/queue";
import { IconAlertTriangle, IconPause, IconPlus, IconTrash } from "@/components/icons";

// Store namespaces (the server auto-scopes to the user) — the same items the
// thread page and the queue worker use: the FIFO queue (one item per queued
// thread), the draft index (one item per draft thread — the exhaustive
// "Not in queue" list), and the meta settings (queue_concurrency /
// queue_paused).
const QUEUE_NS = ["pipeline", "queue"];
const DRAFTS_NS = ["pipeline", "drafts"];
const META_NS = ["pipeline", "meta"];
const PAUSED_KEY = "queue_paused";

/** Toast title for a row: its display label (title, else first line). */
function rowLabel(r: { title?: string }): string {
  return queueLabel(r.title);
}

export interface IssueQueueController {
  snapshot: QueueSnapshot | null;
  error: string | null;
  selected: Set<string>;
  setSelected: Dispatch<SetStateAction<Set<string>>>;
  refresh: () => Promise<void>;
  acting: boolean;
  bulkRemoveOpen: boolean;
  setBulkRemoveOpen: Dispatch<SetStateAction<boolean>>;
  togglePaused: () => Promise<void>;
  startNow: (row: QueueRow) => Promise<void>;
  removeOne: (row: QueueRow) => Promise<void>;
  confirmBulkRemove: () => Promise<void>;
  /** Manual reorder (the ↑/↓ controls): swap the row with its neighbor and
   * persist the materialized 1..N order. */
  moveRow: (threadId: string, dir: -1 | 1) => Promise<void>;
}

interface UseIssueQueueOptions {
  /** Called after queue mutations so the consolidated issue list can refresh
   * without waiting for the next poll (remove/start-now change issue status). */
  onQueueMutation?: () => void | Promise<void>;
}

/** The queue snapshot's fetch state. The hook boundary is what the
 * react-hooks effect analysis sees through — a setter it cannot trace — so the
 * consumer's effect calling `refresh` is not flagged as a synchronous setState. */
function useQueueState() {
  const [snapshot, setSnapshot] = useState<QueueSnapshot | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState<Set<string>>(new Set());

  const refresh = useCallback(async () => {
    try {
      const res = await fetch("/api/queue");
      if (!res.ok) throw new Error(`queue fetch failed: ${res.status}`);
      const data = (await res.json()) as QueueSnapshot;
      setSnapshot(data);
      // Drop selections whose item left the queue (dispatched/removed
      // elsewhere) — the poll would otherwise keep a stale id selected.
      setSelected((prev) => {
        if (prev.size === 0) return prev;
        const ids = new Set(data.items.map((r) => r.thread_id));
        const next = new Set([...prev].filter((id) => ids.has(id)));
        return next.size === prev.size ? prev : next;
      });
      setError(null);
    } catch (e) {
      setError(String(e));
    }
  }, []);

  return { snapshot, error, selected, setSelected, refresh };
}

export function useIssueQueue(options: UseIssueQueueOptions = {}): IssueQueueController {
  const { onQueueMutation } = options;
  const { toast } = useToast();
  const { snapshot, error, selected, setSelected, refresh } = useQueueState();
  const [acting, setActing] = useState(false);
  const [bulkRemoveOpen, setBulkRemoveOpen] = useState(false);
  // "Dispatcher started" toasts: the queue ids already seen. The first
  // snapshot seeds the set SILENTLY (a pre-existing queue must not toast);
  // every later one toasts the ids that LEFT the queue into the active
  // section (the worker started them). Ids the user acted on themselves are
  // skipped (their own toast already covers them).
  const seenQueueRef = useRef<Set<string> | null>(null);
  const selfActedRef = useRef<Set<string>>(new Set());

  useEffect(() => {
    void refresh();
    const poll = setInterval(refresh, 10_000);
    const onFocus = () => refresh();
    window.addEventListener("focus", onFocus);
    return () => {
      clearInterval(poll);
      window.removeEventListener("focus", onFocus);
    };
  }, [refresh]);

  // "Dispatcher started" toasts: watch the applied snapshots — the ids that
  // LEFT the queue and now show up among the active issues (the worker
  // started them). The FIRST snapshot seeds the seen-set silently (a
  // pre-existing queue must not toast); every later one toasts the fresh
  // departures. Ids the user acted on themselves are skipped (their own
  // toast already covers them) and keep their mark only while they're still
  // queued (a failed action must not swallow a later dispatch toast).
  useEffect(() => {
    if (!snapshot) return;
    const curIds = new Set(snapshot.items.map((i) => i.thread_id));
    if (seenQueueRef.current === null) {
      seenQueueRef.current = curIds;
      return;
    }
    const seen = seenQueueRef.current;
    const activeIds = new Set(snapshot.active.map((a) => a.thread_id));
    const fresh = [...seen].filter(
      (id) =>
        !curIds.has(id) && activeIds.has(id) && !selfActedRef.current.has(id),
    );
    const CAP = 3;
    for (const id of fresh.slice(0, CAP)) {
      toast({
        variant: "info",
        title: `Started: ${rowLabel(snapshot.active.find((a) => a.thread_id === id) ?? {})}`,
        description: "The dispatcher started it — the run is in progress.",
      });
    }
    if (fresh.length > CAP) {
      toast({
        variant: "info",
        title: `${fresh.length - CAP} more issues were started`,
      });
    }
    // Consume self-acted marks only for ids that are still queued.
    selfActedRef.current = new Set(
      [...selfActedRef.current].filter((id) => curIds.has(id)),
    );
    seenQueueRef.current = curIds;
  }, [snapshot, toast]);

  /** Stop queue / Start queue: write the dispatcher's pause flag
   * (pipeline/meta -> queue_paused — the worker re-reads it every tick).
   * One write; the change takes effect on the dispatcher's next tick
   * (within QUEUE_POLL_INTERVAL). Running issues are unaffected either way. */
  async function togglePaused() {
    setActing(true);
    const next = !(snapshot?.paused ?? false);
    try {
      await storePut(META_NS, PAUSED_KEY, { paused: next });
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
      await onQueueMutation?.();
    }
  }

  /** Start a queued issue NOW (the thread page's "Start now"): delete the
   * queue item (best effort — a lost delete self-heals because the worker
   * prunes stale entries) and run it immediately, bypassing both the
   * concurrency limit and the pause flag (an explicit human override). A
   * DECISION item (``resume_queued``) RESUMES the paused thread with its
   * queued decision instead — the same command the dispatcher would send. */
  async function startNow(row: QueueRow) {
    setActing(true);
    selfActedRef.current.add(row.thread_id);
    try {
      try {
        await storeDelete(QUEUE_NS, row.thread_id);
      } catch {
        /* best effort — the worker prunes stale entries anyway */
      }
      const res = await fetch(`/api/aegra/threads/${row.thread_id}/runs`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(
          row.resume_queued
            ? { assistant_id: "pipeline", command: { resume: row.resume } }
            : { assistant_id: "pipeline", input: { status: "planning" } },
        ),
      });
      if (res.status === 409) {
        // The dispatcher (or another tab) started it just before us — a
        // prune, not a failure; never claim a second start happened.
        toast({
          variant: "info",
          title: "Already running",
          description: "The issue is busy — no second start was made.",
        });
      } else if (!res.ok) {
        throw new Error(
          `start failed: ${res.status} ${(await res.text()).slice(0, 200)}`,
        );
      } else {
        toast({
          variant: "success",
          title: row.resume_queued ? "Resumed now" : "Started now",
          description: rowLabel(row),
        });
      }
    } catch (e) {
      toast({
        variant: "error",
        title: "Start now failed",
        description: String(e),
      });
    } finally {
      setActing(false);
      await refresh();
      await onQueueMutation?.();
    }
  }

  /** Manual reorder (the ↑/↓ controls — the pipeline config's move pattern):
   * swap the row with its neighbor and materialize the FULL displayed order
   * as 1..N, writing ONLY the items whose ``order`` actually changed (a swap
   * among ordered items is 2 writes; the first move writes the whole queue
   * once — queues are tens of items). The PUT replaces the item value, so
   * every other field rides along untouched (enqueued_at / attempts /
   * last_error / resume). New FIFO items carry no ``order`` and keep landing
   * behind the ordered block ("manual order wins, new work goes to the
   * back"). */
  async function moveRow(threadId: string, dir: -1 | 1) {
    const rows = snapshot?.items ?? [];
    const idx = rows.findIndex((r) => r.thread_id === threadId);
    const swap = idx + dir;
    if (idx < 0 || swap < 0 || swap >= rows.length) return;
    const orders = new Map<string, number>();
    rows.forEach((r, i) => orders.set(r.thread_id, i + 1));
    orders.set(threadId, swap + 1);
    orders.set(rows[swap].thread_id, idx + 1);
    setActing(true);
    try {
      for (const r of rows) {
        const next = orders.get(r.thread_id);
        if (next === undefined || r.order === next) continue; // unchanged
        await storePut(QUEUE_NS, r.thread_id, {
          enqueued_at: r.enqueued_at,
          order: next,
          ...(r.resume_queued ? { resume: r.resume } : {}),
          ...(r.attempts !== undefined ? { attempts: r.attempts } : {}),
          ...(r.last_error !== undefined ? { last_error: r.last_error } : {}),
        });
      }
    } catch (e) {
      toast({
        variant: "error",
        title: "Could not reorder the queue",
        description: String(e),
      });
    } finally {
      setActing(false);
      await refresh();
    }
  }

  /** Remove a queued item (the thread page's Stop sequence): state
   * queued -> draft FIRST, item last, race check surfaced — the dispatcher
   * may have started the run in the tick window, and that is never claimed
   * as a clean stop. `silent` suppresses the success toast (bulk mode
   * reports in one combined toast). Resolves to ``{failure?, raced?}`` —
   * no failure means a clean removal. */
  async function dequeue(
    row: QueueRow,
    silent = false,
  ): Promise<{ failure?: string; raced?: boolean }> {
    selfActedRef.current.add(row.thread_id);
    // Deleted thread: no state to guard — just drop the stale item (the
    // worker prunes it on its next tick anyway).
    if (row.missing) {
      try {
        await storeDelete(QUEUE_NS, row.thread_id);
      } catch (e) {
        return { failure: `queue item delete failed: ${e}` };
      }
      if (!silent) {
        toast({
          variant: "success",
          title: "Queue item removed",
          description: "The thread was deleted; the stale queue item is gone.",
        });
      }
      return {};
    }
    // A DECISION item (a paused thread's queued decision): removing it is
    // a PLAIN item drop — no state demote (the thread stays PAUSED at its
    // decision point; the card on its page is the retry path), no draft
    // re-index, no race check (nothing can start the thread from the item
    // alone — the dispatcher only resumes what the item carries).
    if (row.resume_queued) {
      try {
        await storeDelete(QUEUE_NS, row.thread_id);
      } catch (e) {
        return { failure: `queue item delete failed: ${e}` };
      }
      if (!silent) {
        toast({
          variant: "success",
          title: "Queue item removed",
          description:
            "The decision stays pending — the issue's page keeps its decision card.",
        });
      }
      return {};
    }
    // Guard: re-read the state — only a queued issue can be removed (belt
    // and braces against a stale tab or the dispatcher having started it).
    const cur = await fetch(`/api/aegra/threads/${row.thread_id}/state`);
    if (!cur.ok) return { failure: `state fetch failed: ${cur.status}` };
    const curStatus =
      ((await cur.json()) as { values?: { status?: string } }).values
        ?.status ?? "";
    if (curStatus !== "queued") {
      return {
        failure: `cannot remove: the issue's status is "${curStatus || "unknown"}", not queued`,
      };
    }
    // 1. queued -> draft: the demote that makes the queue item stale (the
    //    worker prunes it; the draft's Start button on the thread page is
    //    the re-queue path).
    const sRes = await fetch(`/api/aegra/threads/${row.thread_id}/state`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ values: { status: "draft" } }),
    });
    if (!sRes.ok) {
      return {
        failure: `state update failed: ${sRes.status} ${(await sRes.text()).slice(0, 200)}`,
      };
    }
    // 2. The queue item — best effort: a lost delete self-heals because the
    //    worker prunes non-queued entries on its next tick.
    try {
      await storeDelete(QUEUE_NS, row.thread_id);
    } catch {
      /* best effort */
    }
    // Re-index as a draft (it IS one again) so the exhaustive "Not in
    // queue" list shows it. Best effort: the worker's reconcile sweep only
    // prunes stale items and never creates missing ones, so a failed write
    // leaves the issue out of the draft list until it is touched again (it
    // stays visible in "All issues").
    try {
      await storePut(DRAFTS_NS, row.thread_id, {
        draft_since: new Date().toISOString(),
      });
    } catch {
      /* best effort */
    }
    // 3. Race check: the dispatcher may have slipped past the state guard
    //    and started the run. Surface it, never claim a clean stop.
    try {
      const runsRes = await fetch(`/api/aegra/threads/${row.thread_id}/runs`);
      if (runsRes.ok) {
        const runs = (await runsRes.json()) as { status: string }[];
        if (runs.some((r) => r.status === "running" || r.status === "pending")) {
          return {
            raced: true,
            failure:
              "the dispatcher started the issue just before the removal arrived — stop it on its page if you don't want it",
          };
        }
      }
    } catch {
      /* best effort */
    }
    if (!silent) {
      toast({
        variant: "success",
        title: "Unqueued",
        description:
          "Back to draft — edit it or press Start on its page to queue it again.",
      });
    }
    return {};
  }

  async function removeOne(row: QueueRow) {
    setActing(true);
    try {
      const { failure } = await dequeue(row);
      if (failure) {
        toast({
          variant: "error",
          title: "Could not remove from queue",
          description: failure,
        });
      }
    } catch (e) {
      toast({
        variant: "error",
        title: "Could not remove from queue",
        description: String(e),
      });
    } finally {
      setActing(false);
      await refresh();
      await onQueueMutation?.();
    }
  }

  /** Bulk remove: sequential per-item dequeue; failures counted and reported
   * in one toast (the issues page's bulk pattern). */
  async function confirmBulkRemove() {
    setBulkRemoveOpen(false);
    const rows = (snapshot?.items ?? []).filter((r) => selected.has(r.thread_id));
    setSelected(new Set());
    if (rows.length === 0) return;
    setActing(true);
    let failed = 0;
    let raced = 0;
    for (const row of rows) {
      try {
        const { failure, raced: r } = await dequeue(row, true);
        if (failure) {
          failed += 1;
          if (r) raced += 1;
        }
      } catch {
        failed += 1;
      }
    }
    const ok = rows.length - failed;
    toast(
      failed > 0
        ? {
            variant: "error",
            title: `Removed ${ok} of ${rows.length} item(s)`,
            description:
              raced > 0
                ? `${failed} could not be removed — ${raced} were started by the dispatcher just before the removal (stop them on their pages).`
                : `${failed} could not be removed.`,
          }
        : {
            variant: "success",
            title: `Removed ${rows.length} item(s) from the queue`,
            description:
              "Queued issues are back to draft — press Start on any of them to re-queue. A paused issue's queued decision is dropped — its decision card stays on its page.",
          },
    );
    setActing(false);
    await refresh();
    await onQueueMutation?.();
  }

  return {
    snapshot,
    error,
    selected,
    setSelected,
    refresh,
    acting,
    bulkRemoveOpen,
    setBulkRemoveOpen,
    togglePaused,
    startNow,
    removeOne,
    confirmBulkRemove,
    moveRow,
  };
}

export function IssueQueueHeader({ queue }: { queue: IssueQueueController }) {
  const { snapshot, error, acting, togglePaused, startNow } = queue;
  const items = snapshot?.items ?? [];
  const active = snapshot?.active ?? [];
  const concurrency = snapshot?.concurrency ?? 1;
  const paused = snapshot?.paused ?? false;
  // Slot accounting counts ONLY the actively-working statuses (SLOT_STATUSES):
  // a human-waiting issue (awaiting_gate / escalated) holds no slot — the
  // queue keeps flowing while a human decides.
  const slotsUsed = active.filter((r) =>
    SLOT_STATUSES.has(r.status ?? ""),
  ).length;
  // The head of the queue ("Start next now" targets it — regardless of the
  // filters; it's what the dispatcher would start next).
  const head = items[0];

  return (
    <>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="text-sm text-muted-foreground">
          {snapshot === null
            ? "…"
            : `${items.length} waiting · ${slotsUsed}/${concurrency} slots used · concurrency ${concurrency}`}
        </p>
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => void togglePaused()}
            disabled={acting || snapshot === null}
            title={
              paused
                ? "Resume dispatching — the worker starts queued issues again from its next tick"
                : "Stop queue — the worker starts nothing new until you resume (running issues are unaffected)"
            }
            className={
              paused
                ? "flex min-h-10 items-center gap-1.5 rounded bg-accent px-3 py-1.5 text-sm font-medium text-accent-foreground disabled:opacity-60"
                : "flex min-h-10 items-center gap-1.5 rounded border border-border-strong px-3 py-1.5 text-sm text-muted-foreground hover:text-foreground disabled:opacity-60"
            }
          >
            <IconPause size={14} />
            {paused ? "Start queue" : "Stop queue"}
          </button>
          <button
            type="button"
            onClick={() => head && void startNow(head)}
            disabled={acting || !head || snapshot === null}
            title="Start the head of the queue immediately, bypassing the concurrency limit (and the pause)"
            className="min-h-10 rounded border border-border-strong px-3 py-1.5 text-sm text-muted-foreground hover:text-foreground disabled:opacity-40"
          >
            Start next now
          </button>
        </div>
      </div>

      {error && (
        <p
          role="alert"
          className="flex items-center gap-2 rounded-lg border border-danger/40 bg-danger/10 px-3 py-2 text-sm text-danger"
        >
          <IconAlertTriangle size={14} />
          {error} — is the Aegra server running?
        </p>
      )}

      {snapshot?.paused && (
        <p
          role="status"
          className="flex items-start gap-2 rounded-lg border border-warning/40 bg-warning/5 px-3 py-2 text-sm text-warning"
        >
          <IconPause size={14} className="mt-0.5 shrink-0" />
          <span>
            Dispatching is paused — the queue worker starts nothing new until
            you resume. Running issues are unaffected, and the paused state
            survives reloads. Takes effect on the dispatcher&apos;s next tick
            (within a few seconds).
          </span>
        </p>
      )}
    </>
  );
}

interface IssueQueueSectionsProps {
  queue: IssueQueueController;
}

export function IssueQueueSections({ queue }: IssueQueueSectionsProps) {
  const router = useRouter();
  const {
    snapshot,
    error,
    selected,
    setSelected,
    acting,
    bulkRemoveOpen,
    setBulkRemoveOpen,
    startNow,
    removeOne,
    confirmBulkRemove,
    moveRow,
  } = queue;
  const items = snapshot?.items ?? [];
  const active = snapshot?.active ?? [];
  // The in-flight rows waiting for a HUMAN decision (gate / escalation):
  // they hold no concurrency slot — the note under the heading says so.
  const waitingForHuman = active.filter(
    (r) => r.status === "awaiting_gate" || r.status === "escalated",
  ).length;
  const selectAllRef = useRef<HTMLInputElement>(null);

  // The sections render UNFILTERED — the issues page's toolbar belongs to
  // its All issues section (server-side now).
  // --- multi-select over the waiting rows -----------------------------------
  const allItemsSelected =
    items.length > 0 && items.every((r) => selected.has(r.thread_id));
  const someItemsSelected = items.some((r) => selected.has(r.thread_id));

  function toggleAll() {
    setSelected((prev) => {
      const next = new Set(prev);
      if (allItemsSelected) {
        for (const r of items) next.delete(r.thread_id);
      } else {
        for (const r of items) next.add(r.thread_id);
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

  // The header checkbox shows the indeterminate (dash) state when only some
  // rows are selected (set via the DOM property).
  useEffect(() => {
    if (selectAllRef.current) {
      selectAllRef.current.indeterminate = someItemsSelected && !allItemsSelected;
    }
  }, [someItemsSelected, allItemsSelected]);

  // Whole-row click → thread page (the issues page's pattern: the thread-id
  // <Link> stays the accessible path; interactive targets keep theirs).
  function handleRowClick(e: MouseEvent, threadId: string) {
    if (e.defaultPrevented) return;
    if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
    if ((e.target as HTMLElement).closest("a, button, input, label")) return;
    const sel = window.getSelection();
    if (sel && !sel.isCollapsed) return;
    router.push(`/issues/${threadId}`);
  }

  const loading = snapshot === null && !error;

  return (
    <>
      {/* In flight: read-only context — per-issue stop stays on the thread
          page. The section SHOWS every in-flight issue (the display set);
          only the actively-working ones hold a slot (the header's count). */}
      <section aria-labelledby="active-heading" className="scroll-mt-24 space-y-3">
        <h2
          id="active-heading"
          aria-live="polite"
          className="text-sm font-semibold text-muted-foreground"
        >
          In flight ({active.length})
        </h2>
        {waitingForHuman > 0 && (
          <p className="text-xs text-muted-foreground">
            {waitingForHuman} waiting for a human decision — they hold no
            concurrency slot; the queue keeps flowing while you decide.
          </p>
        )}
        {loading && (
          <div className="flex items-center justify-center gap-2 rounded-lg border border-border bg-card py-10 text-sm text-muted-foreground">
            <Spinner label="Loading queue" />
            Loading…
          </div>
        )}
        {snapshot !== null && active.length === 0 && (
          <p className="rounded-lg border border-dashed border-border-strong bg-card/50 px-4 py-6 text-center text-sm text-muted-foreground">
            Nothing is running — the dispatcher starts queued issues as slots
            free.
          </p>
        )}
        {active.length > 0 && (
          <div
            className="table-wrap"
            tabIndex={0}
            role="region"
            aria-label="Issues in flight (working or waiting for a decision)"
          >
            <table>
              <caption className="visually-hidden">
                Pipeline issues in flight — working or waiting for a human
                decision (the human-waiting ones hold no concurrency slot)
              </caption>
              <thead>
                <tr>
                  <th scope="col">Thread</th>
                  <th scope="col">Issue</th>
                  <th scope="col">Repo</th>
                  <th scope="col">Config</th>
                  <th scope="col">Status</th>
                  <th scope="col">Timing</th>
                </tr>
              </thead>
              <tbody>
                {active.map((r) => (
                  <tr
                    key={r.thread_id}
                    onClick={(e) => handleRowClick(e, r.thread_id)}
                  >
                    <th scope="row">
                      <Link
                        href={`/issues/${r.thread_id}`}
                        className="inline-block max-w-24 truncate font-mono text-xs text-accent underline-offset-2 hover:underline"
                        title={r.thread_id}
                      >
                        {r.thread_id}
                      </Link>
                    </th>
                    <td className="col-issue">
                      {r.title ? (
                        <span className="col-issue-text">{r.title}</span>
                      ) : (
                        <span className="text-muted-foreground">—</span>
                      )}
                    </td>
                    <td className="col-repo">
                      {r.repo ? (
                        <span className="font-mono text-xs">{r.repo}</span>
                      ) : (
                        <span className="text-muted-foreground">—</span>
                      )}
                    </td>
                    <td className="col-config">
                      {r.config ? (
                        <span className="font-mono text-xs">{r.config}</span>
                      ) : (
                        <span className="text-muted-foreground">—</span>
                      )}
                    </td>
                    <td className="col-status">
                      {r.status ? (
                        <StatusBadge status={r.status} />
                      ) : (
                        <span className="text-muted-foreground">—</span>
                      )}
                    </td>
                    {/* The timing cell (issue #35): started + took — replaces
                        the old "Updated" column. Legacy rows without
                        started_at fall back to the thread's updated_at. */}
                    <td className="col-timing text-xs text-muted-foreground">
                      <RunTiming
                        startedAt={r.started_at}
                        completedAt={r.completed_at}
                        fallbackAt={r.updated_at}
                        fallbackLabel="updated"
                      />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* Waiting in queue: the dispatcher's order (manual ``order`` first,
          then FIFO by enqueued_at — the ↑/↓ controls reorder it).
          The SECTION carries id="waiting" — the fragment target of the /queue
          compatibility redirect and the thread page's "View the queue" banner
          (the h2's waiting-heading stays for aria-labelledby). Without the id
          the fragment dangles: the browser lands at the top of /issues and
          scroll-mt-24 below never applies. */}
      <section
        id="waiting"
        aria-labelledby="waiting-heading"
        className="scroll-mt-24 space-y-3"
      >
        <h2
          id="waiting-heading"
          aria-live="polite"
          className="text-sm font-semibold text-muted-foreground"
        >
          Waiting in queue ({snapshot === null ? "…" : items.length})
        </h2>

        {loading && !error && (
          <div className="flex items-center justify-center gap-2 rounded-lg border border-border bg-card py-10 text-sm text-muted-foreground">
            <Spinner label="Loading queue" />
            Loading queue…
          </div>
        )}

        {snapshot !== null && items.length === 0 && (
          <EmptyState
            title="The queue is empty"
            description="Press Start on an issue to queue it — the pipeline starts it as a concurrency slot frees."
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

        {items.length > 0 && (
          <div
            className="table-wrap"
            tabIndex={0}
            role="region"
            aria-label="Issues waiting in the queue"
          >
            <table>
              <caption className="visually-hidden">
                Queued issues in dispatch order (manual order first, then
                first in, first out)
              </caption>
              <thead>
                <tr>
                  <th scope="col" className="col-select">
                    <input
                      ref={selectAllRef}
                      type="checkbox"
                      checked={allItemsSelected}
                      onChange={toggleAll}
                      aria-label="Select all queued issues"
                      title="Select all"
                      className="col-select-box size-3.5 cursor-pointer align-middle"
                    />
                  </th>
                  <th scope="col">Position</th>
                  <th scope="col">Issue</th>
                  <th scope="col">Repo</th>
                  <th scope="col">Config</th>
                  <th scope="col">Enqueued</th>
                  <th scope="col">Attempts</th>
                  <th scope="col">
                    <span className="visually-hidden">Actions</span>
                  </th>
                </tr>
              </thead>
              <tbody>
                {items.map((r) => (
                  <tr
                    key={r.thread_id}
                    onClick={(e) => handleRowClick(e, r.thread_id)}
                  >
                    <td className="col-select">
                      <input
                        type="checkbox"
                        checked={selected.has(r.thread_id)}
                        onChange={() => toggleOne(r.thread_id)}
                        aria-label={`Select queued issue: ${rowLabel(r)}`}
                        className="col-select-box size-3.5 cursor-pointer align-middle"
                      />
                    </td>
                    {/* Row header: the displayed rank + the thread link (the
                        accessible navigation path). */}
                    <th scope="row">
                      <span className="font-mono text-xs font-semibold">
                        #{r.position}
                      </span>{" "}
                      {r.missing ? (
                        <span
                          className="inline-block max-w-24 truncate font-mono text-xs text-muted-foreground"
                          title={r.thread_id}
                        >
                          {r.thread_id}
                        </span>
                      ) : (
                        <Link
                          href={`/issues/${r.thread_id}`}
                          className="inline-block max-w-24 truncate font-mono text-xs text-accent underline-offset-2 hover:underline"
                          title={r.thread_id}
                        >
                          {r.thread_id}
                        </Link>
                      )}
                    </th>
                    <td className="col-issue">
                      {r.missing ? (
                        <span className="text-danger">thread deleted</span>
                      ) : r.title ? (
                        <span className="col-issue-text">{r.title}</span>
                      ) : (
                        <span className="text-muted-foreground">
                          untitled issue
                        </span>
                      )}
                      {r.resume_queued && (
                        <span
                          className="ms-2 inline-block shrink-0 rounded-full bg-accent/15 px-2 py-0.5 text-xs text-accent"
                          title="A human decision is queued — the dispatcher resumes the issue at the top when a slot frees"
                        >
                          resume queued
                        </span>
                      )}
                    </td>
                    <td className="col-repo">
                      {r.repo ? (
                        <span className="font-mono text-xs">{r.repo}</span>
                      ) : (
                        <span className="text-muted-foreground">—</span>
                      )}
                    </td>
                    <td className="col-config">
                      {r.config ? (
                        <span className="font-mono text-xs">{r.config}</span>
                      ) : (
                        <span className="text-muted-foreground">—</span>
                      )}
                    </td>
                    <td className="col-enqueued text-xs text-muted-foreground">
                      {r.enqueued_at ? (
                        <RelativeTime iso={r.enqueued_at} />
                      ) : (
                        "—"
                      )}
                    </td>
                    <td className="col-attempts">
                      {r.attempts ? (
                        <span
                          className="inline-flex items-center gap-1 rounded-full bg-warning/15 px-2 py-0.5 text-xs text-warning"
                          title={r.last_error || "run creation failed"}
                        >
                          failed {r.attempts}×
                        </span>
                      ) : (
                        <span className="text-muted-foreground">—</span>
                      )}
                    </td>
                    <td className="col-actions">
                      <div className="flex flex-wrap items-center justify-end gap-1.5">
                        {/* Manual reorder (the pipeline config's ↑/↓ pattern):
                            swaps with the neighbor and persists the
                            materialized 1..N order. */}
                        <button
                          type="button"
                          onClick={() => void moveRow(r.thread_id, -1)}
                          disabled={acting || r.position <= 1}
                          aria-label={`Move ${rowLabel(r)} up`}
                          title="Move up — manual order beats first-in-first-out"
                          className="min-h-10 rounded border border-border-strong px-2 py-1.5 text-xs text-muted-foreground hover:text-foreground disabled:opacity-40"
                        >
                          ↑
                        </button>
                        <button
                          type="button"
                          onClick={() => void moveRow(r.thread_id, 1)}
                          disabled={acting || r.position >= items.length}
                          aria-label={`Move ${rowLabel(r)} down`}
                          title="Move down — manual order beats first-in-first-out"
                          className="min-h-10 rounded border border-border-strong px-2 py-1.5 text-xs text-muted-foreground hover:text-foreground disabled:opacity-40"
                        >
                          ↓
                        </button>
                        {!r.missing && (
                          <button
                            type="button"
                            onClick={() => void startNow(r)}
                            disabled={acting}
                            title={
                              r.resume_queued
                                ? "Resume the issue now with its queued decision, bypassing the queue (and the pause)"
                                : "Start this issue immediately, bypassing the queue (and the pause)"
                            }
                            className="min-h-10 rounded border border-border-strong px-2.5 py-1.5 text-xs text-muted-foreground hover:text-foreground disabled:opacity-40"
                          >
                            {r.resume_queued ? "Resume now" : "Start now"}
                          </button>
                        )}
                        <button
                          type="button"
                          onClick={() => void removeOne(r)}
                          disabled={acting}
                          aria-label={`Remove from queue: ${rowLabel(r)}`}
                          title={
                            r.resume_queued
                              ? "Remove from the queue — the decision stays pending on the issue's page"
                              : "Remove from the queue (back to draft — re-queueable via Start on its page)"
                          }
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

        {/* Bulk-action bar: shown while any waiting item is selected, below
            the table so the selection stays in view while scrolling it. */}
        {selected.size > 0 && (
          <div
            role="status"
            aria-live="polite"
            className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-accent/40 bg-accent/5 px-3 py-2"
          >
            <span className="text-sm">
              <span className="font-medium">{selected.size}</span> item
              {selected.size === 1 ? "" : "s"} selected
            </span>
            <span className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => setSelected(new Set())}
                className="min-h-10 rounded border border-border-strong px-2.5 py-1 text-xs text-muted-foreground hover:text-foreground"
              >
                Clear
              </button>
              <button
                type="button"
                onClick={() => setBulkRemoveOpen(true)}
                disabled={acting}
                className="flex min-h-10 items-center gap-1 rounded bg-danger px-2.5 py-1 text-xs font-medium text-danger-foreground hover:opacity-90 disabled:opacity-60"
              >
                <IconTrash size={12} />
                Remove {selected.size} from queue
              </button>
            </span>
          </div>
        )}
      </section>

      <ConfirmDialog
        open={bulkRemoveOpen}
        title={`Remove ${selected.size} item${selected.size === 1 ? "" : "s"} from the queue?`}
        description="Nothing is deleted — the queued issues go back to draft (Start on its page re-queues them), and a paused issue's queued decision is dropped — its decision card stays on its page."
        confirmLabel={`Remove ${selected.size}`}
        onConfirm={() => void confirmBulkRemove()}
        onClose={() => setBulkRemoveOpen(false)}
      >
        <ul className="mt-3 max-h-56 space-y-1 overflow-y-auto">
          {items
            .filter((r) => selected.has(r.thread_id))
            .map((r) => (
              <li
                key={r.thread_id}
                className="truncate rounded border border-border-strong px-2.5 py-1.5 text-left text-sm"
                title={r.thread_id}
              >
                #{r.position} {rowLabel(r)}
              </li>
            ))}
        </ul>
      </ConfirmDialog>
    </>
  );
}
