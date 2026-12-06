"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { StatusBadge } from "@/components/status-badge";

interface ThreadRow {
  thread_id: string;
  status: string;
  created_at: string;
  values?: { status?: string; round?: number; issue?: string };
  interrupted?: boolean;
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
  const rows = await Promise.all(
    threads.slice(0, 50).map(async (t) => {
      try {
        const sres = await fetch(`/api/aegra/threads/${t.thread_id}/state`);
        if (!sres.ok) throw new Error(String(sres.status));
        const state = await sres.json();
        const interrupts = state.interrupts ?? [];
        return {
          thread_id: t.thread_id,
          status: state.values?.status ?? "unknown",
          created_at: t.created_at,
          values: state.values ?? {},
          interrupted: interrupts.length > 0,
        } satisfies ThreadRow;
      } catch {
        return {
          thread_id: t.thread_id,
          status: "error",
          created_at: t.created_at,
        } satisfies ThreadRow;
      }
    }),
  );
  return rows;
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
    (r) => r.status === "awaiting_gate" || r.status === "escalated" || r.interrupted,
  );

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <h1 className="text-xl font-semibold tracking-tight">Issues</h1>
        <Link
          href="/issues/new"
          className="rounded bg-accent px-3 py-1.5 text-sm font-medium text-accent-foreground"
        >
          New issue
        </Link>
      </div>

      {error && (
        <p className="rounded border border-danger/40 bg-danger/10 px-3 py-2 text-sm text-danger">
          {error} — is the Aegra server running?
        </p>
      )}

      {attention.length > 0 && (
        <section className="space-y-2">
          <h2 className="text-sm font-semibold text-warning">
            Needs your attention ({attention.length})
          </h2>
          {attention.map((r) => (
            <Link
              key={r.thread_id}
              href={`/issues/${r.thread_id}`}
              className="block rounded-lg border border-warning/40 bg-warning/5 px-4 py-3 hover:border-warning"
            >
              <div className="flex items-center justify-between gap-3">
                <span className="truncate font-mono text-xs text-muted-foreground">
                  {r.thread_id}
                </span>
                <StatusBadge status={r.status} />
              </div>
              {r.values?.issue && (
                <p className="mt-1 truncate text-sm">{r.values.issue}</p>
              )}
            </Link>
          ))}
        </section>
      )}

      <section className="space-y-2">
        <h2 className="text-sm font-semibold text-muted-foreground">
          All threads ({rows?.length ?? "…"})
        </h2>
        <div className="overflow-hidden rounded-lg border border-border">
          <table className="w-full text-sm">
            <thead className="bg-muted text-xs text-muted-foreground">
              <tr>
                <th className="px-3 py-2 text-left font-medium">Thread</th>
                <th className="px-3 py-2 text-left font-medium">Issue</th>
                <th className="px-3 py-2 text-left font-medium">Status</th>
                <th className="px-3 py-2 text-left font-medium">Round</th>
                <th className="px-3 py-2 text-left font-medium">Created</th>
              </tr>
            </thead>
            <tbody>
              {(rows ?? []).map((r) => (
                <tr key={r.thread_id} className="border-t border-border hover:bg-muted/50">
                  <td className="px-3 py-2">
                    <Link href={`/issues/${r.thread_id}`} className="font-mono text-xs text-accent">
                      {r.thread_id.slice(0, 8)}…
                    </Link>
                  </td>
                  <td className="max-w-xs truncate px-3 py-2">
                    {r.values?.issue ?? <span className="text-muted-foreground">—</span>}
                  </td>
                  <td className="px-3 py-2">
                    <StatusBadge status={r.status} />
                  </td>
                  <td className="px-3 py-2 text-muted-foreground">{r.values?.round ?? "—"}</td>
                  <td className="px-3 py-2 text-xs text-muted-foreground">
                    {new Date(r.created_at).toLocaleString()}
                  </td>
                </tr>
              ))}
              {rows && rows.length === 0 && (
                <tr>
                  <td colSpan={5} className="px-3 py-6 text-center text-muted-foreground">
                    No issues yet — create one.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
}