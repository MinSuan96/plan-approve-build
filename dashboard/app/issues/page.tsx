"use client";

import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";
import { STATUS_FILTER_OPTIONS, StatusBadge } from "@/components/status-badge";
import { RelativeTime } from "@/components/relative-time";
import { EmptyState } from "@/components/empty-state";
import { Spinner } from "@/components/spinner";
import { ConfirmDialog } from "@/components/confirm-dialog";
import { useToast } from "@/components/toast";
import { storeDelete, storeSearch } from "@/lib/store";
import { IconAlertTriangle, IconPause, IconPlus, IconTrash, IconX } from "@/components/icons";

interface ThreadRow {
  thread_id: string;
  created_at: string;
  values?: { status?: string; round?: number; issue?: string; title?: string };
  interrupted?: boolean;
}

/** Title if set, else the description's first line, else an em dash. */
function labelOf(values?: { title?: string; issue?: string }): string {
  return values?.title?.trim() || values?.issue?.split("\n")[0]?.trim() || "untitled issue";
}

function IssueLabel({ values }: { values?: { title?: string; issue?: string } }) {
  const text = values?.title?.trim() || values?.issue?.split("\n")[0]?.trim();
  if (!text) return <span className="text-muted-foreground">—</span>;
  return <>{text}</>;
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

async function fetchRows(): Promise<ThreadRow[]> {
  const res = await fetch("/api/aegra/threads/search", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ metadata: { graph: "pipeline" }, limit: 50 }),
  });
  if (!res.ok) throw new Error(`search failed: ${res.status}`);
  const threads: { thread_id: string; created_at: string }[] = await res.json();

  // Values aren't in the search payload — fetch state per thread (capped).
  return Promise.all(
    threads.slice(0, 50).map(async (t) => {
      try {
        const sres = await fetch(`/api/aegra/threads/${t.thread_id}/state`);
        if (!sres.ok) throw new Error(String(sres.status));
        const state = await sres.json();
        const interrupts = state.interrupts ?? [];
        return {
          thread_id: t.thread_id,
          created_at: t.created_at,
          values: state.values ?? {},
          interrupted: interrupts.length > 0,
        } satisfies ThreadRow;
      } catch {
        return { thread_id: t.thread_id, created_at: t.created_at } satisfies ThreadRow;
      }
    }),
  );
}

function rowStatus(r: ThreadRow): string {
  return r.values?.status ?? (r.interrupted ? "awaiting_gate" : "error");
}

export default function IssuesPage() {
  const { toast } = useToast();
  const [rows, setRows] = useState<ThreadRow[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<ThreadRow | null>(null);
  const [dismissed, setDismissed] = useState<DismissMap>({});
  // List filters: free-text title search + status. Live client-side (the
  // rows are already loaded) — no form submission involved.
  const [search, setSearch] = useState("");
  const [statusFilter, setStatusFilter] = useState("all");
  // Multi-select: thread ids checked in the table (survives filter changes);
  // bulkDeleteOpen drives the confirm dialog for deleting them together.
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [bulkDeleteOpen, setBulkDeleteOpen] = useState(false);
  const selectAllRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    setDismissed(loadDismissed());
  }, []);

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
    try {
      setRows(await fetchRows());
      setError(null);
    } catch (e) {
      setError(String(e));
    }
  }, []);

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

  /** Delete one thread + its store side items (pin — else it orphans and
   * blocks config deletes — plus session-tracking and full-output items).
   * Side-item cleanup is best-effort; a thread-delete failure propagates. */
  async function deleteThreadSafely(threadId: string) {
    const res = await fetch(`/api/aegra/threads/${threadId}`, { method: "DELETE" });
    if (!res.ok && res.status !== 404) throw new Error(`delete failed: ${res.status}`);
    try {
      await storeDelete(["pipeline", "pins"], threadId);
    } catch {
      /* best effort */
    }
    // Session/output items live at <ns>/<thread_id> with the stage as the
    // KEY — delete via the item's own (full) namespace, not the bare prefix
    // (the bare prefix + stage key would delete the wrong item or nothing).
    for (const ns of [["pipeline", "sessions"], ["pipeline", "outputs"]] as const) {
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
  }

  async function confirmDelete() {
    const target = deleteTarget;
    // Close the dialog first; the delete runs behind the refreshed list.
    setDeleteTarget(null);
    if (!target) return;
    try {
      await deleteThreadSafely(target.thread_id);
      toast({
        variant: "success",
        title: "Issue deleted",
        description: labelOf(target.values),
      });
    } catch (e) {
      toast({ variant: "error", title: "Delete failed", description: String(e) });
    } finally {
      await refresh();
    }
  }

  /** Delete every selected issue (one dialog, many threads). Failures are
   * counted and reported; selection clears regardless. */
  async function confirmBulkDelete() {
    setBulkDeleteOpen(false);
    const ids = Array.from(selected);
    setSelected(new Set());
    if (ids.length === 0) return;
    let failed = 0;
    for (const id of ids) {
      try {
        await deleteThreadSafely(id);
      } catch {
        failed += 1;
      }
    }
    const ok = ids.length - failed;
    toast(
      failed > 0
        ? {
            variant: "error",
            title: `Deleted ${ok} of ${ids.length} issue(s)`,
            description: `${failed} could not be deleted.`,
          }
        : {
            variant: "success",
            title: `Deleted ${ids.length} issue(s)`,
          },
    );
    await refresh();
  }

  // Needs attention: active (waiting / escalated / interrupted) and not
  // dismissed. A dismissal is final — the item stays out of this section
  // (it remains visible in the all-threads table below).
  const attention = (rows ?? []).filter((r) => {
    const st = rowStatus(r);
    const active = st === "awaiting_gate" || st === "escalated" || r.interrupted;
    if (!active) return false;
    if (dismissed[r.thread_id] !== undefined) return false;
    return true;
  });

  const filterActive = search.trim() !== "" || statusFilter !== "all";
  const filtered = (rows ?? []).filter((r) => {
    if (statusFilter !== "all" && rowStatus(r) !== statusFilter) return false;
    const q = search.trim().toLowerCase();
    if (!q) return true;
    // Matches the displayed label: title, else the issue's first line.
    return labelOf(r.values).toLowerCase().includes(q);
  });

  function clearFilters() {
    setSearch("");
    setStatusFilter("all");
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
                  <StatusBadge status={rowStatus(r)} />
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

      <section aria-labelledby="all-threads-heading" className="space-y-3">
        <h2
          id="all-threads-heading"
          aria-live="polite"
          className="text-sm font-semibold text-muted-foreground"
        >
          {filterActive
            ? `Issues (${filtered.length} of ${rows?.length ?? 0})`
            : `All threads (${rows?.length ?? "…"})`}
        </h2>

        {/* Filter toolbar (live, client-side). <search> wrapper + labeled
            controls per the forms guide; type="search" gives the native
            clear affordance. */}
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
          <div className="flex flex-col gap-1">
            <label
              htmlFor="status-filter"
              className="text-xs font-medium text-muted-foreground"
            >
              Status
            </label>
            <select
              id="status-filter"
              value={statusFilter}
              onChange={(e) => setStatusFilter(e.target.value)}
              className="rounded-lg border border-border-strong bg-card px-3 py-1.5 text-sm outline-none focus:border-accent"
            >
              <option value="all">All statuses</option>
              {STATUS_FILTER_OPTIONS.map((o) => (
                <option key={o.value} value={o.value}>
                  {o.label}
                </option>
              ))}
            </select>
          </div>
        </search>

        {rows === null && !error && (
          <div className="flex items-center justify-center gap-2 rounded-lg border border-border bg-card py-10 text-sm text-muted-foreground">
            <Spinner label="Loading issues" />
            Loading issues…
          </div>
        )}

        {rows !== null && rows.length === 0 && (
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

        {rows !== null && rows.length > 0 && filtered.length === 0 && (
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
            className="table-wrap"
            tabIndex={0}
            role="region"
            aria-label="All pipeline threads"
          >
            <table>
              <caption className="visually-hidden">
                Pipeline threads with their status and creation time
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
                  <th scope="col">Status</th>
                  <th scope="col">Created</th>
                  <th scope="col">
                    <span className="visually-hidden">Actions</span>
                  </th>
                </tr>
              </thead>
              <tbody>
                {filtered.map((r) => (
                  <tr key={r.thread_id}>
                    <td className="col-select">
                      <input
                        type="checkbox"
                        checked={selected.has(r.thread_id)}
                        onChange={() => toggleOne(r.thread_id)}
                        aria-label={`Select issue: ${labelOf(r.values)}`}
                        className="col-select-box size-3.5 cursor-pointer align-middle"
                      />
                    </td>
                    <th scope="row">
                      <Link
                        href={`/issues/${r.thread_id}`}
                        className="font-mono text-xs text-accent underline-offset-2 hover:underline"
                      >
                        {r.thread_id.slice(0, 8)}…
                      </Link>
                    </th>
                    <td className="col-issue max-w-xs truncate">
                      <IssueLabel values={r.values} />
                    </td>
                    <td className="col-status">
                      <StatusBadge status={rowStatus(r)} />
                    </td>
                    <td className="col-created text-xs text-muted-foreground">
                      <RelativeTime iso={r.created_at} />
                    </td>
                    <td className="col-actions">
                      <button
                        type="button"
                        onClick={() => setDeleteTarget(r)}
                        aria-label={`Delete issue: ${labelOf(r.values)}`}
                        title="Delete issue"
                        className="rounded p-1.5 text-muted-foreground hover:text-danger"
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
                onClick={() => setBulkDeleteOpen(true)}
                className="flex items-center gap-1 rounded bg-danger px-2.5 py-1 text-xs font-medium text-danger-foreground hover:opacity-90"
              >
                <IconTrash size={12} />
                Delete {selected.size}
              </button>
            </span>
          </div>
        )}
      </section>

      <ConfirmDialog
        open={deleteTarget !== null}
        destructive
        title="Delete issue?"
        description={
          deleteTarget
            ? `Permanently delete “${labelOf(deleteTarget.values)}”? The thread, its checkpoints and run history will be gone.`
            : undefined
        }
        confirmLabel="Delete"
        onConfirm={confirmDelete}
        onClose={() => setDeleteTarget(null)}
      />

      <ConfirmDialog
        open={bulkDeleteOpen}
        destructive
        title={`Delete ${selected.size} issue${selected.size === 1 ? "" : "s"}?`}
        description="The selected threads, their checkpoints, run history, and pins will be permanently deleted."
        confirmLabel={`Delete ${selected.size}`}
        onConfirm={() => void confirmBulkDelete()}
        onClose={() => setBulkDeleteOpen(false)}
      >
        <ul className="mt-3 max-h-56 space-y-1 overflow-y-auto">
          {(rows ?? [])
            .filter((r) => selected.has(r.thread_id))
            .map((r) => (
              <li
                key={r.thread_id}
                className="truncate rounded border border-border-strong px-2.5 py-1.5 text-left text-sm"
                title={r.thread_id}
              >
                {labelOf(r.values)}
              </li>
            ))}
        </ul>
      </ConfirmDialog>
    </div>
  );
}