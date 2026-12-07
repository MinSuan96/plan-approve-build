"use client";

import { useCallback, useEffect, useState } from "react";
import { Markdown } from "./markdown";
import { IconAlertTriangle } from "./icons";
import { storeSearch } from "@/lib/store";

export type EscalationAction = "continue" | "restart" | "cancel";

interface EscalationCardProps {
  interruptId: string;
  payload: {
    gate?: string;
    previous?: string;
    /** Stage "continue" retries (automatic escalations). */
    node?: string;
    /** Why this escalated (automatic escalations). */
    reason?: string;
    error?: string;
    issue?: string;
    round?: number;
  };
  onDecide: (decision: {
    action: EscalationAction;
    issue?: string;
    feedback?: string;
    model?: string;
  }) => Promise<void>;
  /** Opens the issue editor (create page in edit mode) for rewrite & restart. */
  onEditIssue: () => void;
}

/** Human-readable escalation cause (automatic loops + hard failures). */
function reasonText(payload: EscalationCardProps["payload"]): string | null {
  switch (payload.reason) {
    case "verify_failed":
      return "CI kept failing — the implement stage hit the retry cap.";
    case "review_findings":
      return "Review findings kept bouncing — the implement stage hit the retry cap.";
    case "merge_conflict":
      return "The merge conflict could not be resolved — the pr stage hit the retry cap.";
    case "stage_error":
      return payload.error ? `A stage failed: ${payload.error}` : "A stage failed.";
    case "stopped":
      return "You stopped this node — its agent session was interrupted.";
    default:
      return null; // manual gate escalation
  }
}

/**
 * ESCALATION card: the pipeline paused at the escalation decision point —
 * a human escalated at a gate, an automatic loop hit its retry cap
 * (CI red / review findings / merge conflict), a stage failed hard, or the
 * human STOPPED the running node (same decision point, same options).
 * The card names the node the escalation came from. Ways out:
 * - continue: retry the triggering node (or return to the gate for manual
 *   escalations) with a FRESH bounce budget; optionally a model override
 *   (applied to the issue's pinned config — the retried session is recreated
 *   on it) and feedback (written to state.feedback for the retry);
 * - restart: full pipeline restart from the first stage;
 * - edit issue & restart: opens the issue editor (create page, edit mode);
 * - cancel: soft-close the issue (history kept, out of attention).
 *
 * The model picker mirrors the settings page's (dev server's model list) but
 * loads automatically. Cancel gets its own confirm step — no nested modals.
 */
export function EscalationCard({ interruptId, payload, onDecide, onEditIssue }: EscalationCardProps) {
  const [confirmCancel, setConfirmCancel] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // Retry settings: model override (applies to continue & restart — the
  // dashboard rewrites the thread's pinned config) and feedback (continue
  // only — the retried node consumes state.feedback like a gate-reject note).
  const [model, setModel] = useState("");
  const [feedback, setFeedback] = useState("");
  // Model list: the dev server's models, auto-loaded (settings-page picker
  // parity, minus the manual "Load models" click).
  const [models, setModels] = useState<{ providerID: string; id: string; name?: string }[]>([]);
  const [modelsLoading, setModelsLoading] = useState(false);
  const [modelsError, setModelsError] = useState<string | null>(null);

  // Loads the dev server's model list. Auto-runs once when the card opens
  // (the effect below); a transient failure (store/API hiccup) is retried
  // once automatically so a momentary blip never forces a manual Reload —
  // the Reload button stays only as a manual fallback. A hard failure (no
  // dev server configured) surfaces the error instead of retrying.
  const loadModels = useCallback(async (attempt = 0) => {
    setModelsLoading(true);
    setModelsError(null);
    try {
      const items = await storeSearch(["pipeline", "servers"], 10);
      const dev = items.find((i) => i.key === "dev");
      const v = (dev?.value ?? {}) as { url?: string; password?: string };
      if (!v.url) {
        setModelsError("no dev server configured");
        return;
      }
      const res = await fetch("/api/servers/models", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ url: v.url, password: v.password ?? "" }),
      });
      if (!res.ok) {
        throw new Error(`model list unavailable: ${(await res.text()).slice(0, 120)}`);
      }
      const data = (await res.json()) as {
        models?: { providerID: string; id: string; name?: string }[];
      };
      setModels(data.models ?? []);
    } catch (e) {
      if (attempt < 1) {
        // Transient — retry once after a short pause, no user action needed.
        await new Promise((r) => setTimeout(r, 800));
        return loadModels(attempt + 1);
      }
      setModelsError(String(e));
    } finally {
      setModelsLoading(false);
    }
  }, []);

  // Auto-load once when the card opens.
  useEffect(() => {
    void loadModels();
  }, [loadModels]);

  async function decide(action: EscalationAction, issue?: string) {
    setBusy(true);
    setError(null);
    try {
      const decision: {
        action: EscalationAction;
        issue?: string;
        feedback?: string;
        model?: string;
      } = { action };
      if (issue !== undefined) decision.issue = issue;
      if (action !== "cancel") {
        if (model.trim()) decision.model = model.trim();
        if (action === "continue" && feedback.trim()) decision.feedback = feedback.trim();
      }
      await onDecide(decision);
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
      <p className="mb-1 text-xs text-muted-foreground">
        Escalated from{" "}
        <span className="font-mono font-medium text-foreground">
          {payload.node ?? payload.gate ?? "the pipeline"}
        </span>
        {typeof payload.round === "number" ? `, after round ${payload.round}` : ""}.
        The pipeline is paused until you choose.
      </p>
      {reasonText(payload) && (
        <p className="mb-3 text-xs font-medium text-danger">{reasonText(payload)}</p>
      )}

      {payload.issue && (
        <div className="mb-3">
          <h3 className="mb-1 text-xs font-medium text-muted-foreground">Issue</h3>
          <div className="rounded border border-border bg-muted px-3 py-2">
            <Markdown content={payload.issue} />
          </div>
        </div>
      )}

      {/* Retry settings (continue / restart) */}
      <div className="mb-3 space-y-2 rounded border border-border bg-muted/50 px-3 py-2">
        <div>
          <label
            htmlFor="esc-model"
            className="mb-1 block text-xs font-medium text-muted-foreground"
          >
            Model for the retry
          </label>
          <div className="flex gap-2">
            <select
              id="esc-model"
              value={model}
              onChange={(e) => setModel(e.target.value)}
              disabled={modelsLoading}
              className="w-full rounded border border-border-strong bg-background px-2.5 py-1.5 font-mono text-xs focus:border-accent focus:outline-none disabled:opacity-60"
            >
              <option value="">
                {modelsLoading
                  ? "Loading models…"
                  : models.length > 0
                    ? "Keep current config"
                    : modelsError
                      ? "No list loaded"
                      : "Keep current config"}
              </option>
              {models.map((m) => (
                <option key={`${m.providerID}/${m.id}`} value={`${m.providerID}/${m.id}`}>
                  {m.name ? `${m.name} — ${m.providerID}/${m.id}` : `${m.providerID}/${m.id}`}
                </option>
              ))}
            </select>
            <button
              type="button"
              onClick={() => void loadModels()}
              disabled={modelsLoading}
              className="shrink-0 rounded border border-border-strong px-2 py-1 text-xs text-muted-foreground hover:text-foreground disabled:opacity-60"
              title="Reload the model list from the dev server"
            >
              Reload
            </button>
          </div>
          {modelsError && (
            <p role="alert" className="mt-1 text-xs text-danger">
              {modelsError}
            </p>
          )}
          <p className="mt-1 text-xs text-muted-foreground">
            Applied to the agent stages of this issue&apos;s config (continue &amp;
            restart); the retried session is recreated on it.
          </p>
        </div>
        <div>
          <label
            htmlFor="esc-feedback"
            className="mb-1 block text-xs font-medium text-muted-foreground"
          >
            Feedback for the retry <span className="font-normal">(continue)</span>
          </label>
          <textarea
            id="esc-feedback"
            value={feedback}
            onChange={(e) => setFeedback(e.target.value)}
            placeholder="What must the retry address? (the implement stage picks it up)"
            rows={2}
            className="w-full rounded border border-border-strong bg-background px-2.5 py-1.5 text-xs outline-none focus:border-accent"
          />
        </div>
      </div>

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
            title="Retry the stage that triggered this escalation (manual escalations return to the gate)"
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