"use client";

import { useState } from "react";
import { Markdown } from "./markdown";
import { IconAlertTriangle } from "./icons";

export type EscalationAction = "continue" | "restart" | "cancel";

interface EscalationCardProps {
  interruptId: string;
  payload: { gate?: string; issue?: string; round?: number };
  onDecide: (decision: { action: EscalationAction; issue?: string }) => Promise<void>;
  /** Opens the issue editor (create page in edit mode) for rewrite & restart. */
  onEditIssue: () => void;
}

/**
 * ESCALATION card: the pipeline paused at the escalation decision point
 * (a human escalated at a gate). Four ways out:
 * - continue: one more round at the previous stage, rounds not reset;
 * - restart: full pipeline restart from the first stage;
 * - edit issue & restart: opens the issue editor (create page, edit mode);
 *   submitting there restarts the pipeline with the rewritten issue;
 * - cancel: soft-close the issue (history kept, out of attention).
 *
 * Cancel gets its own confirm step — no nested modals.
 */
export function EscalationCard({ interruptId, payload, onDecide, onEditIssue }: EscalationCardProps) {
  const [confirmCancel, setConfirmCancel] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function decide(action: EscalationAction, issue?: string) {
    setBusy(true);
    setError(null);
    try {
      await onDecide(issue !== undefined ? { action, issue } : { action });
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div
      className="entry-rise rounded-lg border border-danger/50 bg-card p-4"
      data-interrupt-id={interruptId}
    >
      <h2 className="mb-1 flex items-center gap-2 text-sm font-semibold text-danger">
        <IconAlertTriangle size={15} />
        Escalated — your call
      </h2>
      <p className="mb-3 text-xs text-muted-foreground">
        {payload.gate ? `Escalated at gate ${payload.gate}` : "Escalated"}
        {typeof payload.round === "number" ? `, after round ${payload.round}` : ""}.
        The pipeline is paused until you choose.
      </p>

      {payload.issue && (
        <div className="mb-3">
          <h3 className="mb-1 text-xs font-medium text-muted-foreground">Issue</h3>
          <div className="rounded border border-border bg-muted px-3 py-2">
            <Markdown content={payload.issue} />
          </div>
        </div>
      )}

      {error && (
        <p role="alert" className="mb-2 flex items-center gap-1.5 text-sm text-danger">
          <IconAlertTriangle size={14} />
          {error}
        </p>
      )}

      {confirmCancel ? (
        <div className="space-y-2">
          <p className="text-sm text-danger">
            Cancel this issue? The history is kept and it leaves the attention list.
          </p>
          <div className="flex gap-2">
            <button
              type="button"
              onClick={() => setConfirmCancel(false)}
              className="rounded border border-border-strong px-4 py-1.5 text-sm text-muted-foreground hover:text-foreground"
            >
              Keep
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={() => void decide("cancel")}
              className="rounded bg-danger px-4 py-1.5 text-sm font-medium text-danger-foreground disabled:opacity-60"
            >
              {busy ? "Working…" : "Yes, cancel"}
            </button>
          </div>
        </div>
      ) : (
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            disabled={busy}
            onClick={() => void decide("continue")}
            title="One more round at the previous stage — rounds are not reset"
            className="rounded border border-border-strong px-4 py-1.5 text-sm font-medium text-muted-foreground hover:text-foreground disabled:opacity-60"
          >
            Continue
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => void decide("restart")}
            title="Full reset — re-run the pipeline from the first stage"
            className="rounded bg-accent px-4 py-1.5 text-sm font-medium text-accent-foreground disabled:opacity-60"
          >
            Restart pipeline
          </button>
          <button
            type="button"
            onClick={onEditIssue}
            className="rounded border border-accent/60 px-4 py-1.5 text-sm font-medium text-accent hover:bg-accent/10"
          >
            Edit issue &amp; restart
          </button>
          <button
            type="button"
            onClick={() => setConfirmCancel(true)}
            className="ms-auto rounded border border-danger/50 px-4 py-1.5 text-sm font-medium text-danger hover:bg-danger/10"
          >
            Cancel issue
          </button>
        </div>
      )}
    </div>
  );
}