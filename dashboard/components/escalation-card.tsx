"use client";

import { useState } from "react";
import { IconAlertTriangle, IconCheckCircle } from "./icons";
import { CuratedModelSelect } from "./model-select";
import { DecisionRegisteredNote, type QueuedDecisionPosition } from "./decision-registered";
import type { QueuedDecision } from "@/lib/queue";

export type EscalationAction = "continue" | "restart" | "cancel" | "done";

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
  };
  /** Per-stage completed execution counts from ``state.attempts``. The card
   * shows the escalation target's count — never the plan-pass counter. */
  attempts?: Record<string, number>;
  /** The model currently in use — the pin's ``work.model`` (may be the
   * "auto" sentinel: the system picks from the Settings priority list) —
   * shown as the picker's default option. */
  currentModel?: string;
  /** A decision already registered for this escalation and waiting for a
   * queue slot. When present, the card drops its danger treatment and names
   * the registered action; the controls stay mounted, but a CHANGE requires
   * the queue to be stopped first (issue #46 — decide() refuses the
   * overwrite while the dispatcher could consume the item; the banner's
   * stop/resume toggle is the protocol's first step). */
  queuedDecision?: (QueuedDecisionPosition & { decision: QueuedDecision }) | null;
  /** Kind of the stage the escalation came from (verify/deploy get the
   * shell-retry UI; agent stages keep the model + feedback block). */
  sourceKind?: string;
  /** The command the shell stage actually ran — prefills the retry command. */
  sourceCommand?: string;
  onDecide: (decision: {
    action: EscalationAction;
    feedback?: string;
    model?: string;
    command?: string;
  }) => Promise<void>;
  /** Opens the issue editor (create page in edit mode) for rewrite & restart. */
  onEditIssue: () => void;
}

/** Human-readable escalation cause (automatic loops + hard failures). */
function reasonText(payload: EscalationCardProps["payload"]): string | null {
  switch (payload.reason) {
    case "verify_failed":
      return "CI kept failing — the implement stage exceeded the retry cap.";
    case "review_findings":
      return "Review findings kept bouncing — the implement stage exceeded the retry cap.";
    case "test_failed":
      return "Integration tests kept failing — the implement stage exceeded the retry cap.";
    case "merge_conflict":
      return "The merge conflict could not be resolved — the pr stage exceeded the retry cap.";
    case "stage_error":
      return payload.error ? `A stage failed: ${payload.error}` : "A stage failed.";
    case "agent_report":
      // The stage did NOT fail: its agent reported (report_error) AFTER the
      // stage's result was recorded — the queue worker's pass brought the
      // thread to this decision point. The message IS why the pipeline
      // stopped; render it (the stage_error case above never applies here).
      return payload.error
        ? `The stage's agent reported after recording its result: ${payload.error}`
        : "The stage's agent reported after recording its result.";
    case "stopped":
      return "You stopped this node — its agent session was interrupted.";
    default:
      return null; // manual gate escalation
  }
}

/**
 * ESCALATION card: the pipeline paused at the escalation decision point —
 * a human escalated at a gate, an automatic loop hit its retry cap
 * (CI red / review findings / test failures / merge conflict), a stage failed
 * hard, or the human STOPPED the running node (same decision point, same
 * options).
 * The card names the node the escalation came from and shows that node's
 * actual ``state.attempts`` count. Ways out:
 * - Retry (wire action ``continue``): retry the triggering node (or return to
 *   the gate for manual escalations) while preserving its attempt count, so a
 *   retry beyond the cap re-escalates rather than receiving a fresh budget. A
 *   SHELL source (verify/deploy) offers a command override instead of the
 *   model + feedback block (the retried stage is a shell command, not an agent
 *   — prefilled with the command that ran); agent sources offer a model
 *   override (applied to the issue's pinned config) and feedback (written to
 *   state.feedback);
 * - restart: full pipeline restart from the first stage;
 * - edit issue & restart: opens the issue editor (create page, edit mode);
 * - mark done: the pipeline counts the issue COMPLETE (terminal ``done`` —
 *   the worktree is cleaned, the branch is retained);
 * - cancel: soft-close the issue (history kept, out of attention).
 *
 * The model picker offers the models curated in Settings plus the "auto"
 * option (the system picks from the priority list — a store read; the
 * thread page calls no model APIs), like the repo picker. Cancel and mark
 * done get their own confirm step — no nested modals.
 */
export function EscalationCard({
  interruptId,
  payload,
  attempts,
  currentModel,
  queuedDecision = null,
  sourceKind,
  sourceCommand,
  onDecide,
  onEditIssue,
}: EscalationCardProps) {
  const [confirmCancel, setConfirmCancel] = useState(false);
  const [confirmDone, setConfirmDone] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // Shell-stage sources (verify/deploy) retry with a COMMAND, not an agent:
  // they get the command input instead of the model + feedback block.
  const shellSource = sourceKind === "verify" || sourceKind === "deploy";
  // The displayed count is the RETRY TARGET's actual execution count. Manual
  // gate escalations carry the gated stage in ``previous``; internal targets
  // such as ``merge`` have no state.attempts entry and show no count.
  const attemptTarget = payload.node ?? payload.previous;
  const attemptCount = attemptTarget ? attempts?.[attemptTarget] : undefined;
  // Retry settings (agent sources): model override (applies to continue &
  // restart — the dashboard rewrites the thread's pinned config) and feedback
  // (continue only — the retried node consumes state.feedback like a
  // gate-reject note). Shell sources carry a command instead (continue only,
  // prefilled with the command that ran).
  const [model, setModel] = useState("");
  const [feedback, setFeedback] = useState("");
  const [command, setCommand] = useState(sourceCommand ?? "");
  // The source stage resolves from the pinned topology ASYNCHRONOUSLY — the
  // thread state (and thus the card) usually lands BEFORE the resolver's
  // per-item reads, so ``sourceCommand`` usually ARRIVES after the mount: a
  // one-shot useState init silently loses the prefill (the input stays empty
  // while the hint below shows the command). Adjust during render — React's
  // documented prop-change reset pattern (no effect: no cascading commit) —
  // keyed on the VALUE: a settled prop never re-triggers, so a user edit is
  // never clobbered. The sync is the LATE-ARRIVAL handler within one mount;
  // the THREAD-SWITCH reset is the call site's ``key={threadId}`` remount's
  // job — a value-keyed reset alone only fires when the two threads'
  // commands DIFFER (the common same-repo case is equal), and never touches
  // the model/feedback fields.
  const [prefillSource, setPrefillSource] = useState(sourceCommand);
  if (sourceCommand !== prefillSource) {
    setPrefillSource(sourceCommand);
    setCommand(sourceCommand ?? "");
  }

  async function decide(action: EscalationAction) {
    setBusy(true);
    setError(null);
    try {
      const decision: {
        action: EscalationAction;
        feedback?: string;
        model?: string;
        command?: string;
      } = { action };
      // Only the fields the chosen path actually consumes ride along.
      if (action === "continue" || action === "restart") {
        if (!shellSource && model.trim()) decision.model = model.trim();
      }
      if (action === "continue") {
        if (shellSource) {
          if (command.trim()) decision.command = command.trim();
        } else if (feedback.trim()) {
          decision.feedback = feedback.trim();
        }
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
      className={`entry-rise rounded-lg border bg-card p-4 ${
        queuedDecision ? "border-border" : "border-danger/50"
      }`}
      data-interrupt-id={interruptId}
    >
      <h2
        className={`mb-1 flex items-center gap-2 text-sm font-semibold ${
          queuedDecision ? "text-foreground" : "text-danger"
        }`}
      >
        {queuedDecision ? (
          <IconCheckCircle size={15} className="text-success" aria-hidden="true" />
        ) : (
          <IconAlertTriangle size={15} />
        )}
        {queuedDecision ? "Escalation decision registered" : "Escalated — your call"}
      </h2>
      <p className="mb-1 text-xs text-muted-foreground">
        Escalated from{" "}
        <span className="font-mono font-medium text-foreground">
          {payload.node ?? payload.gate ?? "the pipeline"}
        </span>
        {typeof attemptCount === "number" && attemptCount > 0
          ? `, after ${attemptCount} ${attemptCount === 1 ? "attempt" : "attempts"}`
          : ""}.
        {queuedDecision
          ? " Your decision is registered; the pipeline resumes when a slot frees."
          : " The pipeline is paused until you choose."}
      </p>
      {reasonText(payload) && (
        <p
          className={`mb-3 text-xs font-medium ${
            queuedDecision ? "text-muted-foreground" : "text-danger"
          }`}
        >
          {reasonText(payload)}
        </p>
      )}
      {queuedDecision && (
        <div className="mb-3">
          <DecisionRegisteredNote {...queuedDecision} />
        </div>
      )}

      {/* Retry settings: shell sources (verify/deploy) get a command
          override; agent sources the model picker + feedback (as before). */}
      <div className="mb-3 space-y-2 rounded border border-border bg-muted/50 px-3 py-2">
        {shellSource ? (
          <div>
            <label
              htmlFor="esc-command"
              className="mb-1 block text-xs font-medium text-muted-foreground"
            >
              Command for the retry
            </label>
            <input
              id="esc-command"
              type="text"
              value={command}
              onChange={(e) => setCommand(e.target.value)}
              placeholder="The CI command to re-run"
              className="w-full rounded border border-border-strong bg-background px-2.5 py-1.5 text-xs outline-none focus:border-accent"
            />
            <p className="mt-1 text-xs text-muted-foreground">
              The command the retry runs instead of the configured one
              {sourceCommand ? ` (currently: ${sourceCommand})` : ""}.
            </p>
          </div>
        ) : (
          <>
            <div>
              <label
                htmlFor="esc-model"
                className="mb-1 block text-xs font-medium text-muted-foreground"
              >
                Model for the retry
              </label>
              <CuratedModelSelect
                id="esc-model"
                value={model}
                onChange={setModel}
                disabled={busy}
                currentModel={currentModel}
              />
              <p className="mt-1 text-xs text-muted-foreground">
                Applied to the agent stages of this issue&apos;s config (retry &amp;
                restart); the retried session is recreated on it.
              </p>
            </div>
            <div>
              <label
                htmlFor="esc-feedback"
                className="mb-1 block text-xs font-medium text-muted-foreground"
              >
                Feedback for the retry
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
          </>
        )}
      </div>

      {error && (
        <p role="alert" className="mb-2 flex items-center gap-1.5 text-sm text-danger">
          <IconAlertTriangle size={14} />
          {error}
        </p>
      )}

      {confirmDone ? (
        <div className="space-y-2">
          <p className="text-sm">
            Mark this issue done? The pipeline counts it complete — the worktree
            is removed, the branch is retained.
          </p>
          <div className="flex gap-2">
            <button
              type="button"
              onClick={() => setConfirmDone(false)}
              className="rounded border border-border-strong px-4 py-1.5 text-sm text-muted-foreground hover:text-foreground"
            >
              Keep
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={() => void decide("done")}
              className="rounded bg-accent px-4 py-1.5 text-sm font-medium text-accent-foreground disabled:opacity-60"
            >
              {busy ? "Working…" : "Yes, mark done"}
            </button>
          </div>
        </div>
      ) : confirmCancel ? (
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
            Retry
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
            disabled={busy}
            onClick={() => setConfirmDone(true)}
            title="Mark the issue done — the pipeline counts it complete (worktree removed, branch retained)"
            className="rounded border border-accent/60 px-4 py-1.5 text-sm font-medium text-accent hover:bg-accent/10 disabled:opacity-60"
          >
            Mark done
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