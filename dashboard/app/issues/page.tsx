"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { StatusBadge } from "@/components/status-badge";
import { RelativeTime } from "@/components/relative-time";
import { EmptyState } from "@/components/empty-state";
import { Spinner } from "@/components/spinner";
import { IconAlertTriangle, IconPause, IconPlus } from "@/components/icons";

interface ThreadRow {
  thread_id: string;
  created_at: string;
  values?: { status?: string; round?: number; issue?: string; title?: string };
  interrupted?: boolean;
}

/** Title if set, else the description's first line, else an em dash. */
function IssueLabel({ values }: { values?: { title?: string; issue?: string } }) {
  const text = values?.title?.trim() || values?.issue?.split("\n")[0]?.trim();
  if (!text) return <span className="text-muted-foreground">—</span>;
  return <>{text}</>;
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
  const [rows, setRows] = useState<ThreadRow[] | null>(null);
  const [error, setError] = useState<string | null>(null);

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

  const attention = (rows ?? []).filter(
    (r) =>
      r.values?.status === "awaiting_gate" ||
      r.values?.status === "escalated" ||
      r.interrupted,
  );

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
            <Link
              key={r.thread_id}
              href={`/issues/${r.thread_id}`}
              className="entry-rise block rounded-lg border border-warning/40 bg-warning/5 px-4 py-3 hover:border-warning"
            >
              <div className="flex items-center justify-between gap-3">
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
          ))}
        </section>
      )}

      <section aria-labelledby="all-threads-heading" className="space-y-2">
        <h2 id="all-threads-heading" className="text-sm font-semibold text-muted-foreground">
          All threads ({rows?.length ?? "…"})
        </h2>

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

        {rows !== null && rows.length > 0 && (
          <div
            className="table-wrap"
            tabIndex={0}
            role="region"
            aria-label="All pipeline threads"
          >
            <table>
              <caption className="visually-hidden">
                All pipeline threads with their status, round and creation time
              </caption>
              <thead>
                <tr>
                  <th scope="col">Thread</th>
                  <th scope="col">Issue</th>
                  <th scope="col">Status</th>
                  <th scope="col">Round</th>
                  <th scope="col">Created</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((r) => (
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
                    <td className="col-round text-muted-foreground">
                      {r.values?.round ?? "—"}
                    </td>
                    <td className="col-created text-xs text-muted-foreground">
                      <RelativeTime iso={r.created_at} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}