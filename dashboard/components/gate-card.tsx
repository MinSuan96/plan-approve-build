"use client";

import { useState } from "react";
import { Markdown } from "./markdown";
import { IconAlertTriangle } from "./icons";

interface InterruptPayload {
  kind?: string;
  round?: number;
  plan?: string;
}

interface GateCardProps {
  interruptId: string;
  payload: InterruptPayload;
  onDecide: (decision: { action: "approve" | "reject"; note: string | null }) => Promise<void>;
}

/**
 * GATE card: renders the interrupt payload (plan markdown, round) and
 * collects the decision. Reject requires a note — "no 'no' without a note".
 *
 * Diff and Evidence sections are reserved for later phases (empty + disabled).
 */
export function GateCard({ interruptId, payload, onDecide }: GateCardProps) {
  const [note, setNote] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function decide(action: "approve" | "reject") {
    if (action === "reject" && !note.trim()) {
      setError("A rejected gate requires a note (no 'no' without a note).");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await onDecide({ action, note: action === "reject" ? note.trim() : null });
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div
      className="entry-rise rounded-lg border border-warning/50 bg-card p-4"
      data-interrupt-id={interruptId}
    >
      <h2 className="mb-3 text-sm font-semibold text-warning">
        Gate: {payload.kind ?? "approval"} — round {payload.round ?? "?"}
      </h2>

      <div className="mb-3">
        <h3 className="mb-1 text-xs font-medium text-muted-foreground">Plan</h3>
        <div className="rounded border border-border bg-muted px-3 py-2">
          {payload.plan ? (
            <Markdown content={payload.plan} />
          ) : (
            <p className="text-sm text-muted-foreground">(empty plan)</p>
          )}
        </div>
      </div>

      <details className="mb-3">
        <summary className="cursor-pointer text-xs font-medium text-muted-foreground">
          Diff <span className="text-[10px]">(later phase)</span>
        </summary>
        <p className="mt-1 text-xs text-muted-foreground">
          The implementation diff will appear here once the implement/verify stages land.
        </p>
      </details>

      <details className="mb-3">
        <summary className="cursor-pointer text-xs font-medium text-muted-foreground">
          Evidence <span className="text-[10px]">(later phase)</span>
        </summary>
        <p className="mt-1 text-xs text-muted-foreground">
          CI output and review findings will appear here once verification lands.
        </p>
      </details>

      <div className="space-y-2">
        <label htmlFor="gate-note" className="block text-xs font-medium text-muted-foreground">
          Rejection note <span className="text-danger">(required to reject)</span>
        </label>
        <textarea
          id="gate-note"
          value={note}
          onChange={(e) => setNote(e.target.value)}
          placeholder="What must the next round address?"
          rows={3}
          aria-describedby={error ? "gate-note-error" : undefined}
          className="w-full rounded border border-border-strong bg-background px-3 py-2 text-sm outline-none focus:border-accent"
        />
        {error && (
          <p
            id="gate-note-error"
            role="alert"
            className="flex items-center gap-1.5 text-sm text-danger"
          >
            <IconAlertTriangle size={14} />
            {error}
          </p>
        )}
        <div className="flex gap-2">
          <button
            type="button"
            onClick={() => decide("approve")}
            disabled={busy}
            className="rounded bg-success px-4 py-1.5 text-sm font-medium text-success-foreground disabled:opacity-60"
          >
            {busy ? "Working…" : "Approve"}
          </button>
          <button
            type="button"
            onClick={() => decide("reject")}
            disabled={busy}
            className="rounded bg-danger px-4 py-1.5 text-sm font-medium text-danger-foreground disabled:opacity-60"
          >
            {busy ? "Working…" : "Reject with note"}
          </button>
        </div>
      </div>
    </div>
  );
}