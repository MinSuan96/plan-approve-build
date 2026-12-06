"use client";

import { useParams } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import { GateCard } from "@/components/gate-card";
import { StatusBadge } from "@/components/status-badge";
import { Timeline, type TimelineEntry } from "@/components/timeline";
import { streamRun } from "@/lib/sse";

interface ThreadState {
  values: {
    issue?: string;
    plan?: string;
    status?: string;
    round?: number;
    gate?: { action: string; note: string | null } | null;
    feedback?: string | null;
  };
  next: string[];
  interrupts: { id: string; value: Record<string, unknown> }[];
}

export default function ThreadDetailPage() {
  const params = useParams<{ id: string }>();
  const threadId = params.id;

  const [state, setState] = useState<ThreadState | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [entries, setEntries] = useState<TimelineEntry[]>([]);
  const [acting, setActing] = useState(false);
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null);

  const refresh = useCallback(async () => {
    try {
      const res = await fetch(`/api/aegra/threads/${threadId}/state`);
      if (!res.ok) throw new Error(`state fetch failed: ${res.status}`);
      const next = (await res.json()) as ThreadState;
      setState(next);
      setError(null);
      return next;
    } catch (e) {
      setError(String(e));
      return null;
    }
  }, [threadId]);

  // Load + poll while a run is in flight (next non-empty, no interrupt).
  useEffect(() => {
    refresh();
    pollRef.current = setInterval(() => {
      setState((cur) => {
        const running = cur && cur.next.length > 0 && cur.interrupts.length === 0;
        if (running) refresh();
        return cur;
      });
    }, 2_000);
    return () => {
      if (pollRef.current) clearInterval(pollRef.current);
    };
  }, [refresh]);

  async function decide(decision: { action: "approve" | "reject"; note: string | null }) {
    setActing(true);
    setError(null);
    const controller = new AbortController();
    try {
      // Live: stream the resumed run so the user sees what happens.
      for await (const evt of streamRun(
        threadId,
        { command: { resume: decision } },
        controller.signal,
      )) {
        if (evt.event === "updates" && typeof evt.data === "object") {
          for (const [node, delta] of Object.entries(evt.data as Record<string, unknown>)) {
            setEntries((prev) => [...prev, { node, delta: (delta ?? {}) as Record<string, unknown> }]);
          }
        }
      }
    } catch (e) {
      // Disconnects are normal for long gate waits — fall back to state poll.
      setError(`stream ended: ${e}`);
    } finally {
      controller.abort();
      setActing(false);
      await refresh();
    }
  }

  if (!state && !error) {
    return <p className="text-sm text-muted-foreground">Loading…</p>;
  }
  if (error && !state) {
    return (
      <p className="rounded border border-danger/40 bg-danger/10 px-3 py-2 text-sm text-danger">
        {error}
      </p>
    );
  }

  const values = state?.values ?? {};
  const interrupts = state?.interrupts ?? [];
  const interrupt = interrupts[0];

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between gap-3">
        <div className="min-w-0">
          <h1 className="truncate text-lg font-semibold tracking-tight">
            {values.issue ?? "Issue"}
          </h1>
          <p className="font-mono text-xs text-muted-foreground">{threadId}</p>
        </div>
        <div className="flex items-center gap-2">
          {values.status && <StatusBadge status={values.status} />}
          {typeof values.round === "number" && (
            <span className="text-xs text-muted-foreground">round {values.round}</span>
          )}
        </div>
      </div>

      {error && (
        <p className="rounded border border-danger/40 bg-danger/10 px-3 py-2 text-sm text-danger">
          {error}
        </p>
      )}

      {acting && (
        <p className="text-sm text-muted-foreground">Running… (streaming updates)</p>
      )}

      {interrupt ? (
        <GateCard
          interruptId={interrupt.id}
          payload={interrupt.value as { kind?: string; round?: number; plan?: string }}
          onDecide={decide}
        />
      ) : (
        values.plan && (
          <div className="rounded-lg border border-border bg-card p-4">
            <h3 className="mb-1 text-xs font-medium text-muted-foreground">Current plan</h3>
            <pre className="whitespace-pre-wrap text-sm">{values.plan}</pre>
          </div>
        )
      )}

      {values.gate && (
        <p className="text-xs text-muted-foreground">
          Last decision: {values.gate.action}
          {values.gate.note ? ` — “${values.gate.note}”` : ""}
        </p>
      )}

      <Timeline entries={entries} />

      {values.status === "done" && (
        <p className="rounded border border-success/40 bg-success/10 px-3 py-2 text-sm text-success">
          Approved — pipeline complete.
        </p>
      )}
      {values.status === "escalated" && (
        <p className="rounded border border-danger/40 bg-danger/10 px-3 py-2 text-sm text-danger">
          Escalated: the round cap was hit without approval. This issue needs human
          intervention.
        </p>
      )}
    </div>
  );
}