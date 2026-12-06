export interface TimelineEntry {
  node: string;
  delta: Record<string, unknown>;
}

/**
 * Live run timeline: one row per node update streamed from the run.
 * New entries animate in (opt-in motion; static under reduced motion).
 */
export function Timeline({ entries }: { entries: TimelineEntry[] }) {
  if (entries.length === 0) return null;

  return (
    <div className="rounded-lg border border-border bg-card p-4">
      <h3 className="mb-2 text-xs font-semibold text-muted-foreground">Run activity</h3>
      <ol className="space-y-1.5">
        {entries.map((entry, i) => {
          const status = entry.delta.status;
          const round = entry.delta.round;
          const gate = entry.delta.gate as { action?: string; note?: string | null } | undefined;
          return (
            <li key={i} className="entry-rise flex items-baseline gap-2 text-sm">
              <span className="font-mono text-xs text-accent">{entry.node}</span>
              {typeof status === "string" && (
                <span className="text-xs text-muted-foreground">→ {status}</span>
              )}
              {typeof round === "number" && (
                <span className="text-xs text-muted-foreground">round {round}</span>
              )}
              {gate?.action && (
                <span className="text-xs text-muted-foreground">
                  gate: {gate.action}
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