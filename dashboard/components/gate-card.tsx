"use client";

import { useState } from "react";
import { IconAlertTriangle } from "./icons";
import { CuratedModelSelect } from "./model-select";

interface InterruptPayload {
  kind?: string;
  /** Stage the gate reviews (the node compiled before it), e.g. "plan". */
  after?: string;
  round?: number;
  /** Release gate (GATE 4): merge / merge-and-deploy instead of approve. */
  release?: boolean;
  /** The gate's next stage is optional: "skip" jumps past it (and the gate
   * that reviews it) to the next work stage — e.g. skip test -> pr. */
  skip?: string;
}

export type GateAction =
  | "approve"
  | "reject"
  | "escalate"
  | "merge"
  | "merge_and_deploy"
  | "skip";

interface GateCardProps {
  interruptId: string;
  payload: InterruptPayload;
  /** The model currently in use — shown as the picker's default option. */
  currentModel?: string;
  /** `model` (a curated provider/model-id) rewrites the issue's pinned config
   * before the decision resumes — the next agent stages run on it. */
  onDecide: (decision: {
    action: GateAction;
    note: string | null;
    model?: string;
  }) => Promise<void>;
}

/**
 * GATE card: the decision UI only — the gated stage's own output (the plan,
 * CI runs, …) renders in that stage's node panel, not duplicated here.
 * Reject requires a note; escalate hands the issue to the escalation
 * decision point (no note required).
 *
 * RELEASE gates (payload.release) are the ship-it gate: the approve action
 * becomes "Merge" (merge the PR to the base branch) plus "Merge & deploy"
 * (also run the deploy stage).
 *
 * When the gate's next stage is optional (payload.skip), a "Skip <stage>"
 * action jumps past it — and the gate that reviews it — to the next work
 * stage (e.g. gate 2 -> skip test -> pr).
 *
 * The heading names the stage the gate reviews (``after``), not the gate id.
 */
export function GateCard({ interruptId, payload, currentModel, onDecide }: GateCardProps) {
  const [note, setNote] = useState("");
  const [model, setModel] = useState("");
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
      await onDecide({
        action,
        note: note.trim() || null,
        model: model.trim() || undefined,
      });
      // The gate re-pauses for the next round with the same card mounted —
      // clear the note so the next rejection starts from an empty field. The
      // model reset is safe too: a chosen model was already written to the
      // issue's pinned config, so "Keep current config" now means it.
      setNote("");
      setModel("");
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
        <div>
          <label htmlFor="gate-model" className="mb-1 block text-xs font-medium text-muted-foreground">
            Model for the next stages
          </label>
          <CuratedModelSelect
            id="gate-model"
            value={model}
            onChange={setModel}
            disabled={busy}
            currentModel={currentModel}
          />
          <p className="mt-1 text-xs text-muted-foreground">
            Optional: rewrites this issue&apos;s config — the agent stages that
            run after this gate use it (sessions recreate on a new model).
          </p>
        </div>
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
          {payload.skip && (
            <button
              type="button"
              onClick={() => decide("skip")}
              disabled={busy}
              title={`Skip ${payload.skip} — jump past it (and its gate) to the next stage`}
              className="rounded border border-border-strong px-4 py-1.5 text-sm font-medium text-muted-foreground hover:text-foreground disabled:opacity-60"
            >
              {busy ? "Working…" : `Skip ${payload.skip}`}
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