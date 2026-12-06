"use client";

import { useRouter } from "next/navigation";
import { useState } from "react";
import { Markdown } from "@/components/markdown";
import { IconAlertTriangle } from "@/components/icons";
import { Spinner } from "@/components/spinner";

type EditorMode = "write" | "preview";

export default function NewIssuePage() {
  const router = useRouter();
  const [title, setTitle] = useState("");
  const [issue, setIssue] = useState("");
  const [mode, setMode] = useState<EditorMode>("write");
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
            title: title.trim(),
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

  const tabClass = (active: boolean) =>
    `rounded-md px-3 py-1 text-sm font-medium ${
      active
        ? "bg-muted text-foreground"
        : "text-muted-foreground hover:text-foreground"
    }`;

  return (
    <form
      onSubmit={submit}
      aria-label="New issue"
      className="flex h-[calc(100dvh-6.25rem)] min-h-[24rem] flex-col gap-3"
    >
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-xl font-semibold tracking-tight">New issue</h1>
        <div
          role="group"
          aria-label="Editor mode"
          className="flex rounded-lg border border-border-strong p-0.5"
        >
          <button
            type="button"
            aria-pressed={mode === "write"}
            onClick={() => setMode("write")}
            className={tabClass(mode === "write")}
          >
            Write
          </button>
          <button
            type="button"
            aria-pressed={mode === "preview"}
            onClick={() => setMode("preview")}
            className={tabClass(mode === "preview")}
          >
            Preview
          </button>
        </div>
      </div>

      <div>
        <label htmlFor="issue-title" className="mb-1 block text-sm font-medium">
          Title
        </label>
        <input
          id="issue-title"
          name="title"
          value={title}
          onChange={(e) => setTitle(e.target.value)}
          placeholder="e.g. Add rate limiting to /api/build"
          className="w-full rounded-lg border border-border-strong bg-card px-3 py-2 text-base outline-none focus:border-accent"
        />
        <p className="mt-1 text-xs text-muted-foreground">
          Optional — shown in issue lists and the thread header; falls back to the
          first line of the description.
        </p>
      </div>

      <div className="flex min-h-0 flex-1 flex-col">
        <label htmlFor="issue" className="mb-1 block text-sm font-medium">
          Issue description
        </label>
        <p id="issue-help" className="mb-1.5 text-xs text-muted-foreground">
          Markdown supported. The agent proposes a plan; you approve it at the gate.
        </p>
        {mode === "write" ? (
          <textarea
            id="issue"
            name="issue"
            value={issue}
            onChange={(e) => setIssue(e.target.value)}
            placeholder={"What should change, and why?\n\n- Acceptance criteria\n- Constraints"}
            required
            aria-describedby="issue-help"
            className="w-full flex-1 resize-vertical rounded-lg border border-border-strong bg-card px-3 py-2 text-sm leading-relaxed outline-none focus:border-accent"
          />
        ) : (
          <div
            aria-label="Markdown preview"
            className="w-full flex-1 overflow-auto rounded-lg border border-border bg-card px-4 py-3"
          >
            {issue.trim() ? (
              <Markdown content={issue} />
            ) : (
              <p className="text-sm text-muted-foreground">(nothing to preview)</p>
            )}
          </div>
        )}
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
  );
}