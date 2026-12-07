"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { STATUS_FILTER_OPTIONS, StatusBadge } from "@/components/status-badge";
import { RelativeTime } from "@/components/relative-time";
import { EmptyState } from "@/components/empty-state";
import { Spinner } from "@/components/spinner";
import { ConfirmDialog } from "@/components/confirm-dialog";
import { useToast } from "@/components/toast";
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

// "Needs your attention" dismissals: per-browser, keyed by thread id with the
// status at dismissal time. A dismissal auto-releases when the thread's status
// changes (something happened with it since), so nothing stays hidden forever.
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
  const [showDismissed, setShowDismissed] = useState(false);
  // List filters: free-text title search + status. Live client-side (the
  // rows are already loaded) — no form submission involved.
  const [search, setSearch] = useState("");
  const [statusFilter, setStatusFilter] = useState("all");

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

  function undismiss(threadId: string) {
    setDismissed((prev) => {
      const next = { ...prev };
      delete next[threadId];
      try {
        localStorage.setItem(DISMISS_KEY, JSON.stringify(next));
      } catch {
        /* storage blocked — in-memory only */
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

  async function confirmDelete() {
    const target = deleteTarget;
    // Close the dialog first; the delete runs behind the refreshed list.
    setDeleteTarget(null);
    if (!target) return;
    try {
      const res = await fetch(`/api/aegra/threads/${target.thread_id}`, {
        method: "DELETE",
      });
      if (!res.ok) throw new Error(`delete failed: ${res.status}`);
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

  const attention = (rows ?? []).filter((r) => {
    const st = rowStatus(r);
    const active = st === "awaiting_gate" || st === "escalated" || r.interrupted;
    if (!active) return false;
    const dismissedAt = dismissed[r.thread_id];
    if (dismissedAt === undefined) return true; // never dismissed
    if (dismissedAt !== st) return true; // status changed since — show again
    return showDismissed;
  });
  const dismissedCount = (rows ?? []).filter(
    (r) => dismissed[r.thread_id] !== undefined && dismissed[r.thread_id] === rowStatus(r),
  ).length;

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
          {attention.map((r) => {
            const st = rowStatus(r);
            // Currently dismissed (and visible only because showDismissed is
            // on)? Then the X restores it instead of re-dismissing — a no-op
            // button here was the bug.
            const isDismissed = dismissed[r.thread_id] === st;
            return (
              <div key={r.thread_id} className="entry-rise relative">
                <Link
                  href={`/issues/${r.thread_id}`}
                  className="block rounded-lg border border-warning/40 bg-warning/5 px-4 py-3 hover:border-warning"
                >
                  <div className="flex items-center justify-between gap-3 pe-6">
                    <span className="truncate font-mono text-xs text-muted-foreground">
                      {r.thread_id}
                    </span>
                    <StatusBadge status={st} />
                  </div>
                  {r.values?.issue && (
                    <p className="mt-1 truncate text-sm">
                      <IssueLabel values={r.values} />
                    </p>
                  )}
                </Link>
                <button
                  type="button"
                  onClick={() =>
                    isDismissed ? undismiss(r.thread_id) : dismiss(r.thread_id, st)
                  }
                  aria-label={
                    isDismissed
                      ? `Restore ${labelOf(r.values)} to needs-attention`
                      : `Dismiss ${labelOf(r.values)} from needs-attention`
                  }
                  title={isDismissed ? "Restore to needs-attention" : "Dismiss from needs-attention"}
                  className="absolute end-2 top-2 rounded p-1 text-muted-foreground hover:text-foreground"
                >
                  <IconX size={12} />
                </button>
              </div>
            );
          })}
          {dismissedCount > 0 && (
            <button
              type="button"
              onClick={() => setShowDismissed((v) => !v)}
              className="text-xs text-muted-foreground underline-offset-2 hover:text-foreground hover:underline"
            >
              {showDismissed ? "Hide dismissed" : `Show dismissed (${dismissedCount})`}
            </button>
          )}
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
    </div>
  );
}