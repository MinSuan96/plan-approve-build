"use client";

import { IconCheckCircle } from "./icons";
import { decisionActionLabel, type QueuedDecision } from "@/lib/queue";

/** The queued decision's dispatch position (the thread page's queue-item read). */
export interface QueuedDecisionPosition {
  position: number;
  total: number;
}

/** The persistent receipt shown once a human decision has been registered but
 * before the dispatcher resumes the issue. It deliberately uses the NEUTRAL
 * surface: the issue no longer waits for human attention, it waits for a slot.
 * The decision controls stay mounted below — but CHANGING the registered
 * decision requires the queue to be stopped first (issue #46: the dispatcher
 * can consume the item on any tick; the copy names the protocol). */
export function DecisionRegisteredNote({
  decision,
  position,
  total,
}: QueuedDecisionPosition & { decision: QueuedDecision }) {
  const label = decisionActionLabel(decision.action);
  return (
    <div className="rounded-lg border border-border bg-muted/40 px-3 py-2">
      <p className="flex items-center gap-2 text-sm font-medium text-foreground">
        <IconCheckCircle size={15} className="shrink-0 text-success" aria-hidden="true" />
        <span>Decision registered: {label}</span>
      </p>
      <p className="mt-1 text-xs text-muted-foreground">
        Queued at position {position} of {total} — the pipeline resumes when a
        slot frees. To change this decision, stop the queue first (Stop queue
        on the banner above, or on the Issues page), then choose again below.
      </p>
    </div>
  );
}

/** Compact queue-table badge: names the registered decision instead of the old
 * ambiguous “resume queued” marker. */
export function QueuedDecisionBadge({
  decision,
  className = "",
}: {
  decision: QueuedDecision;
  className?: string;
}) {
  return (
    <span
      className={`inline-flex items-center gap-1 rounded-full bg-accent/15 px-2 py-0.5 text-xs font-medium text-accent ${className}`}
    >
      <IconCheckCircle size={12} aria-hidden="true" />
      Decision: {decisionActionLabel(decision.action)}
    </span>
  );
}
