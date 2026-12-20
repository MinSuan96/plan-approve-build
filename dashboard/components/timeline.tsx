import { RelativeTime } from "@/components/relative-time";

export interface TimelineEntry {
  node: string;
  /** ISO timestamp — rendered as a relative time ("2 h ago", absolute in
   * the hover title); checkpointed events carry it. */
  at?: string;
  delta: Record<string, unknown>;
}

/**
 * Run activity: one row per executor output, rendered from the thread's
 * checkpointed ``timeline`` state — the full history (first run included,
 * across reject loops and page reloads), not just the streams observed by
 * this browser session. Each row carries WHEN it happened (the event's
 * ``at``). New entries animate in (opt-in motion; static under reduced
 * motion).
 */
export function Timeline({ entries }: { entries: TimelineEntry[] }) {
  if (entries.length === 0) return null;

  return (
    <div className="rounded-lg border border-border bg-card p-4">
      <h3 className="mb-2 text-xs font-semibold text-muted-foreground">Run activity</h3>
      <ol className="space-y-1.5">
        {entries.map((entry, i) => {
          const status = entry.delta.status;
          const gate = entry.delta.gate as
            | {
                action?: string;
                note?: string | null;
                skip?: string;
                reject_target?: string;
              }
            | undefined;
          return (
            <li
              key={i}
              className="entry-rise flex flex-wrap items-baseline gap-x-2 gap-y-0.5 text-sm"
            >
              <span className="font-mono text-xs text-accent">{entry.node}</span>
              {entry.at && (
                <RelativeTime iso={entry.at} className="text-xs text-muted-foreground" />
              )}
              {typeof status === "string" && (
                <span className="text-xs text-muted-foreground">→ {status}</span>
              )}
              {gate?.action && (
                <span className="text-xs text-muted-foreground">
                  {gate.action === "skip" ? (
                    <>gate: approve and skip {gate.skip ?? "the optional stage"}</>
                  ) : gate.action === "reject" ? (
                    <>gate: reject → {gate.reject_target ?? "the chosen node"}</>
                  ) : (
                    <>gate: {gate.action}</>
                  )}
                  {gate.note ? ` (“${gate.note}”)` : ""}
                </span>
              )}
            </li>
          );
        })}
      </ol>
    </div>
  );
}