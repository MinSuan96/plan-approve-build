"use client";

import { useRouter } from "next/navigation";
import { useState } from "react";

export default function NewIssuePage() {
  const router = useRouter();
  const [issue, setIssue] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!issue.trim()) return;
    setBusy(true);
    setError(null);
    try {
      // 1. create the thread
      const tRes = await fetch("/api/aegra/threads", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ metadata: { graph: "pipeline" } }),
      });
      if (!tRes.ok) throw new Error(`thread create failed: ${tRes.status}`);
      const thread = await tRes.json();

      // 2. start the run (waits until it settles — the gate interrupts fast)
      const rRes = await fetch(`/api/aegra/threads/${thread.thread_id}/runs/wait`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          assistant_id: "pipeline",
          input: {
            issue: issue.trim(),
            plan: "",
            gate: null,
            feedback: null,
            round: 0,
            status: "planning",
          },
        }),
      });
      if (!rRes.ok) throw new Error(`run failed: ${rRes.status} ${(await rRes.text()).slice(0, 200)}`);

      router.push(`/issues/${thread.thread_id}`);
    } catch (err) {
      setError(String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="mx-auto max-w-2xl space-y-4">
      <h1 className="text-xl font-semibold tracking-tight">New issue</h1>
      <p className="text-sm text-muted-foreground">
        Describe the change. The agent proposes a plan; you approve it at the gate.
      </p>
      <form onSubmit={submit} className="space-y-3">
        <textarea
          value={issue}
          onChange={(e) => setIssue(e.target.value)}
          placeholder="e.g. Add rate limiting to /api/build"
          rows={6}
          className="w-full rounded-lg border border-border bg-card px-3 py-2 text-sm outline-none focus:border-accent"
          autoFocus
        />
        {error && (
          <p className="rounded border border-danger/40 bg-danger/10 px-3 py-2 text-sm text-danger">
            {error}
          </p>
        )}
        <div className="flex justify-end gap-2">
          <button
            type="button"
            onClick={() => router.back()}
            className="rounded border border-border px-3 py-1.5 text-sm text-muted-foreground hover:text-foreground"
          >
            Cancel
          </button>
          <button
            type="submit"
            disabled={busy || !issue.trim()}
            className="rounded bg-accent px-4 py-1.5 text-sm font-medium text-accent-foreground disabled:opacity-50"
          >
            {busy ? "Planning…" : "Submit issue"}
          </button>
        </div>
      </form>
    </div>
  );
}