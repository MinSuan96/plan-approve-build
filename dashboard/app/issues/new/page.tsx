"use client";

import { useRouter } from "next/navigation";
import { useState } from "react";
import { IconAlertTriangle } from "@/components/icons";
import { Spinner } from "@/components/spinner";

export default function NewIssuePage() {
  const router = useRouter();
  const [issue, setIssue] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!issue.trim()) return; // `required` blocks empty natively; belt & braces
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
      if (!rRes.ok)
        throw new Error(`run failed: ${rRes.status} ${(await rRes.text()).slice(0, 200)}`);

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
      <form onSubmit={submit} className="space-y-3 entry-rise" aria-label="New issue">
        <div>
          <label htmlFor="issue" className="mb-1 block text-sm font-medium">
            Issue description
          </label>
          <p id="issue-help" className="mb-1.5 text-xs text-muted-foreground">
            Markdown supported. Be specific about the desired outcome.
          </p>
          <textarea
            id="issue"
            name="issue"
            value={issue}
            onChange={(e) => setIssue(e.target.value)}
            placeholder="e.g. Add rate limiting to /api/build"
            required
            aria-describedby="issue-help"
            className="autosize w-full rounded-lg border border-border-strong bg-card px-3 py-2 text-sm outline-none focus:border-accent"
            autoFocus
          />
        </div>
        {error && (
          <p
            role="alert"
            className="flex items-center gap-2 rounded-lg border border-danger/40 bg-danger/10 px-3 py-2 text-sm text-danger"
          >
            <IconAlertTriangle size={14} />
            {error}
          </p>
        )}
        <div className="flex justify-end gap-2">
          <button
            type="button"
            onClick={() => router.back()}
            className="rounded border border-border-strong px-3 py-1.5 text-sm text-muted-foreground hover:text-foreground"
          >
            Cancel
          </button>
          <button
            type="submit"
            disabled={busy}
            className="flex items-center gap-2 rounded bg-accent px-4 py-1.5 text-sm font-medium text-accent-foreground disabled:opacity-60"
          >
            {busy && <Spinner label="Planning" size="0.875rem" />}
            {busy ? "Planning…" : "Submit issue"}
          </button>
        </div>
      </form>
    </div>
  );
}