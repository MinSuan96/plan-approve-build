"use client";

import { useState } from "react";
import { IconAlertTriangle } from "./icons";
import { CuratedModelSelect } from "./model-select";
import { DecisionRegisteredNote, type QueuedDecisionPosition } from "./decision-registered";
import type { QueuedDecision } from "@/lib/queue";

interface InterruptPayload {
  kind?: string;
  /** Stage the gate reviews (the node compiled before it), e.g. "plan". */
  after?: string;
  /** The gate's next stage is optional (deploy stages ALWAYS are): "skip"
   * jumps past it (and the gate that reviews it) to the next work stage —
   * e.g. skip test -> pr. At the pr gate skip MERGES the PR and skips the
   * deploy stage (merge, don't ship). */
  skip?: string;
  /** The nodes a REJECT may go to — every stage BEFORE this gate (the
   * pipeline is linear, a reject is a loop back). The human picks one at
   * reject time; the choice is mandatory. */
  reject_targets?: string[];
}

export type GateAction = "approve" | "reject" | "escalate" | "skip";

interface GateCardProps {
  interruptId: string;
  payload: InterruptPayload;
  /** Per-stage completed execution counts from ``state.attempts``. The card
   * shows the gated subject's count — never a gate-tally or plan-pass counter. */
  attempts?: Record<string, number>;
  /** The model currently in use — the pin's ``work.model`` (may be the
   * "auto" sentinel: the system picks from the Settings priority list) —
   * shown as the picker's default option. */
  currentModel?: string;
  /** A decision already registered for this gate and waiting for a queue
   * slot. When present, the card drops its warning treatment and names the
   * registered action; the buttons stay mounted, but a CHANGE requires the
   * queue to be stopped first (issue #46 — decide() refuses the overwrite
   * while the dispatcher could consume the item; the banner's stop/resume
   * toggle is the protocol's first step). */
  queuedDecision?: (QueuedDecisionPosition & { decision: QueuedDecision }) | null;
  /** The gate DIRECTLY FOLLOWS a pr stage (the pr gate): approve merges the
   * PR (the compiler's merge node), then continues to the gate's next stage.
   * Derived from the pinned topology by the issues page. */
  mergeOnApprove?: boolean;
  /** The skippable next stage is a deploy stage — the labels say so
   * (approve = merge + deploy; skip = merge only). */
  skipIsDeploy?: boolean;
  /** `model` (a curated provider/model-id) rewrites the issue's pinned config
   * before the decision resumes — the next agent stages run on it.
   * `reject_target` (a REJECT decision): the node the human chose the
   * rejection goes to (one of ``payload.reject_targets``). */
  onDecide: (decision: {
    action: GateAction;
    note: string | null;
    model?: string;
    reject_target?: string;
  }) => Promise<void>;
}

/**
 * GATE card: the decision UI only — the gated stage's own output (the plan,
 * CI runs, …) renders in that stage's node panel, not duplicated here.
 * Reject requires a note AND a destination (the node the issue goes to after
 * the rejection — any stage before this gate); escalate hands the issue to
 * the escalation decision point (no note required).
 *
 * The pr gate (mergeOnApprove) merges the PR on approve — when its skip
 * target is the deploy stage too, approve is the ship-it button ("Approve &
 * deploy": merge + run the deploy command) and skipping the deploy still
 * MERGES the PR but skips the deploy (merge, don't ship).
 *
 * When the gate's next stage is optional (payload.skip — deploy stages
 * always are), a "Skip <stage>" action jumps past it — and the gate that
 * reviews it — to the next work stage (e.g. gate 2 -> skip test -> pr).
 *
 * The heading names the stage the gate reviews (``after``), not the gate id.
 */
export function GateCard({
  interruptId,
  payload,
  attempts,
  currentModel,
  queuedDecision = null,
  mergeOnApprove = false,
  skipIsDeploy = false,
  onDecide,
}: GateCardProps) {
  const [note, setNote] = useState("");
  const [model, setModel] = useState("");
  // The reject destination: the human's choice, mandatory to reject. A single
  // candidate preselects it (a plan -> gate pipeline then still sends an
  // explicit, valid choice — without pointless friction).
  const candidates = payload.reject_targets ?? [];
  const [rejectTarget, setRejectTarget] = useState(
    candidates.length === 1 ? candidates[0] : "",
  );
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // The gate reviews the stage compiled before it; its panel shows that
  // stage's real execution count from state.attempts.
  const subjectAttempts = payload.after ? attempts?.[payload.after] : undefined;

  async function decide(action: GateAction) {
    if (action === "reject" && !note.trim()) {
      setError("A rejected gate requires a note.");
      return;
    }
    if (action === "reject" && !rejectTarget) {
      setError("Choose where the rejection goes.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await onDecide({
        action,
        note: note.trim() || null,
        model: model.trim() || undefined,
        ...(action === "reject" ? { reject_target: rejectTarget } : {}),
      });
      // The gate re-pauses for the next round with the same card mounted —
      // clear the note so the next rejection starts from an empty field. The
      // model reset is safe too: a chosen model was already written to the
      // issue's pinned config, so leaving the picker at its default now
      // means it. The destination resets the same way (the next rejection
      // chooses again — a single candidate stays preselected).
      setNote("");
      setModel("");
      setRejectTarget(candidates.length === 1 ? candidates[0] : "");
    } catch (e) {
      // Keep the note on failure so the decision can be retried.
      setError(String(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div
      className={`entry-rise rounded-lg border bg-card p-4 ${
        queuedDecision ? "border-border" : "border-warning/50"
      }`}
      data-interrupt-id={interruptId}
    >
      <h2
        className={`mb-3 text-sm font-semibold ${
          queuedDecision ? "text-foreground" : "text-warning"
        }`}
      >
        Gate: {payload.after ?? payload.kind ?? "approval"}
        {typeof subjectAttempts === "number" && subjectAttempts > 0
          ? ` — attempt ${subjectAttempts}`
          : ""}
      </h2>

      {queuedDecision && (
        <div className="mb-3">
          <DecisionRegisteredNote {...queuedDecision} />
        </div>
      )}

      <div className="space-y-2">
        <label htmlFor="gate-note" className="block text-xs font-medium text-muted-foreground">
          Rejection note <span className="text-danger">(required to reject)</span>
        </label>
        <textarea
          id="gate-note"
          value={note}
          onChange={(e) => setNote(e.target.value)}
          placeholder="What must the next attempt address?"
          rows={3}
          aria-describedby={error ? "gate-note-error" : undefined}
          className="w-full rounded border border-border-strong bg-background px-3 py-2 text-sm outline-none focus:border-accent"
        />
        <div>
          <label
            htmlFor="gate-reject-target"
            className="block text-xs font-medium text-muted-foreground"
          >
            Reject destination{" "}
            <span className="text-danger">(required to reject)</span>
          </label>
          <select
            id="gate-reject-target"
            value={rejectTarget}
            onChange={(e) => setRejectTarget(e.target.value)}
            disabled={busy}
            className="w-full rounded border border-border-strong bg-background px-3 py-2 text-sm outline-none focus:border-accent disabled:opacity-60"
          >
            <option value="">Choose a node…</option>
            {candidates.map((sid) => (
              <option key={sid} value={sid}>
                {sid}
              </option>
            ))}
          </select>
          <p className="mt-1 text-xs text-muted-foreground">
            Where the issue goes after a rejection — any stage before this gate.
          </p>
        </div>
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
          <button
            type="button"
            onClick={() => decide("approve")}
            disabled={busy}
            title={
              mergeOnApprove && skipIsDeploy
                ? "Merge the PR, then run the deploy command on the target server"
                : mergeOnApprove
                  ? "Merge the PR, then continue to the next stage"
                  : undefined
            }
            className="rounded bg-success px-4 py-1.5 text-sm font-medium text-success-foreground disabled:opacity-60"
          >
            {busy
              ? "Working…"
              : mergeOnApprove && skipIsDeploy
                ? "Approve & deploy"
                : "Approve"}
          </button>
          {payload.skip && (
            <button
              type="button"
              onClick={() => decide("skip")}
              disabled={busy}
              title={
                mergeOnApprove && skipIsDeploy
                  ? `Skip ${payload.skip} — merge the PR but don't deploy`
                  : `Skip ${payload.skip} — jump past it (and its gate) to the next stage`
              }
              className="rounded bg-success px-4 py-1.5 text-sm font-medium text-success-foreground disabled:opacity-60"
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