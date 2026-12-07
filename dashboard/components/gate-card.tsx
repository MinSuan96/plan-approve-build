"use client";

import { useState } from "react";
import { Markdown } from "./markdown";
import { IconAlertTriangle } from "./icons";

interface InterruptPayload {
  kind?: string;
  /** Stage the gate reviews (the node compiled before it), e.g. "plan". */
  after?: string;
  round?: number;
  plan?: string;
  /** Release gate (GATE 4): merge / merge-and-deploy instead of approve. */
  release?: boolean;
}

export type GateAction =
  | "approve"
  | "reject"
  | "escalate"
  | "merge"
  | "merge_and_deploy";

interface GateCardProps {
  interruptId: string;
  payload: InterruptPayload;
  onDecide: (decision: { action: GateAction; note: string | null }) => Promise<void>;
}

/**
 * GATE card: renders the interrupt payload (plan markdown, round) and
 * collects the decision. Reject requires a note; escalate hands the issue
 * to the escalation decision point (no note required).
 *
 * RELEASE gates (payload.release) are the ship-it gate: the approve action
 * becomes "Merge" (merge the PR to the base branch) plus "Merge & deploy"
 * (also run the deploy stage).
 *
 * The heading names the stage the gate reviews (``after``), not the gate id.
 */
export function GateCard({ interruptId, payload, onDecide }: GateCardProps) {
  const [note, setNote] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const release = payload.release === true;

  async function decide(action: GateAction) {
    if (action === "reject" && !note.trim()) {
      setError("A rejected gate requires a note.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await onDecide({ action, note: note.trim() || null });
      // The gate re-pauses for the next round with the same card mounted —
      // clear the note so the next rejection starts from an empty field.
      setNote("");
    } catch (e) {
      // Keep the note on failure so the decision can be retried.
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
        {release ? "Release gate" : "Gate"}: {payload.after ?? payload.kind ?? "approval"} — round{" "}
        {payload.round ?? "?"}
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
        <div className="flex flex-wrap gap-2">
          {release ? (
            <>
              <button
                type="button"
                onClick={() => decide("merge")}
                disabled={busy}
                title="Merge the PR into the base branch — no deployment"
                className="rounded bg-success px-4 py-1.5 text-sm font-medium text-success-foreground disabled:opacity-60"
              >
                {busy ? "Working…" : "Merge"}
              </button>
              <button
                type="button"
                onClick={() => decide("merge_and_deploy")}
                disabled={busy}
                title="Merge the PR, then run the deploy command on the target server"
                className="rounded bg-success px-4 py-1.5 text-sm font-medium text-success-foreground disabled:opacity-60"
              >
                {busy ? "Working…" : "Merge & deploy"}
              </button>
            </>
          ) : (
            <button
              type="button"
              onClick={() => decide("approve")}
              disabled={busy}
              className="rounded bg-success px-4 py-1.5 text-sm font-medium text-success-foreground disabled:opacity-60"
            >
              {busy ? "Working…" : "Approve"}
            </button>
          )}
          <button
            type="button"
            onClick={() => decide("reject")}
            disabled={busy}
            className="rounded bg-danger px-4 py-1.5 text-sm font-medium text-danger-foreground disabled:opacity-60"
          >
            {busy ? "Working…" : "Reject"}
          </button>
          <button
            type="button"
            onClick={() => decide("escalate")}
            disabled={busy}
            title="Hand this issue to the escalation decision point"
            className="rounded border border-warning/60 px-4 py-1.5 text-sm font-medium text-warning hover:bg-warning/10 disabled:opacity-60"
          >
            Escalate
          </button>
        </div>
      </div>
    </div>
  );
}