"use client";

import { RelativeTime } from "@/components/relative-time";
import {
  durationBetween,
  elapsedSince,
  formatAbsolute,
  formatDuration,
} from "@/lib/duration";
import { useMounted } from "@/lib/use-mounted";

export interface RunTimingProps {
  /** When the run started (state ``started_at`` / the node's live marker). */
  startedAt?: string | null;
  /** When it completed (state ``completed_at`` / the node_runs entry). */
  completedAt?: string | null;
  /** A pre-computed duration in seconds (a ``node_runs`` entry's
   * ``duration_s``) — preferred over deriving it from the two instants. */
  durationS?: number | null;
  /** The run is in flight (no completion yet): show live elapsed time. */
  active?: boolean;
  /** Fallback instant when ``startedAt`` is missing (never-started rows:
   * drafts, queued issues, legacy threads). */
  fallbackAt?: string | null;
  /** Label for the fallback line ("created" / "updated"). */
  fallbackLabel?: string;
  className?: string;
}

/**
 * The run-timing cell (issue #35): "started <relative>" + "took <duration>"
 * when completed, or a live "running <elapsed>" while active. Absolute
 * timestamps live in the tooltips (created/completed alongside). Missing
 * ``startedAt`` falls back to ``fallbackAt`` (labeled) — legacy threads and
 * never-started rows — and renders an em dash when neither exists.
 *
 * Elapsed time is clock-dependent: it renders only after hydration
 * (``useMounted`` — the same discipline RelativeTime follows, no hydration
 * mismatch); the parent's poll cadence (2s detail / 10s list) is what keeps
 * it fresh.
 */
export function RunTiming({
  startedAt,
  completedAt,
  durationS,
  active = false,
  fallbackAt,
  fallbackLabel = "created",
  className,
}: RunTimingProps) {
  const mounted = useMounted();
  const started = startedAt || null;

  if (!started) {
    if (fallbackAt) {
      return (
        <div className={className}>
          <span className="whitespace-nowrap">
            {fallbackLabel} <RelativeTime iso={fallbackAt} />
          </span>
        </div>
      );
    }
    return (
      <span className={`${className ?? ""} text-muted-foreground`.trim()}>—</span>
    );
  }

  const duration =
    typeof durationS === "number" && Number.isFinite(durationS)
      ? durationS
      : durationBetween(started, completedAt);
  const completedTitle = formatAbsolute(completedAt);

  return (
    <div className={className}>
      <div className="whitespace-nowrap">
        started <RelativeTime iso={started} />
      </div>
      {duration != null ? (
        <div className="whitespace-nowrap" title={completedTitle ?? undefined}>
          took {formatDuration(duration)}
        </div>
      ) : completedAt ? (
        <div className="whitespace-nowrap">
          done <RelativeTime iso={completedAt} />
        </div>
      ) : active ? (
        <div className="whitespace-nowrap">
          {mounted && elapsedSince(started) != null
            ? `running ${formatDuration(elapsedSince(started) as number)}`
            : "running…"}
        </div>
      ) : null}
    </div>
  );
}
