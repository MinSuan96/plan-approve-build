// Duration formatting for the run-timing metadata (issue #35): the issues
// list's timing cell, the queue sections, the node cards and the Previous
// runs entries all render durations through here — one formatter, consistent
// everywhere.
//
// Plain module (no "use client"): imported by client components only, but
// kept framework-free like lib/queue.ts.

/** Format a duration in seconds for display: "12s" / "3m 12s" / "1h 4m" /
 * "2d 3h". Sub-minute durations keep seconds; hour+ durations drop them (the
 * precision that stopped mattering). Non-finite/negative input clamps to
 * "0s" — a bad timestamp never renders a nonsense duration. */
export function formatDuration(secs: number): string {
  if (!Number.isFinite(secs) || secs <= 0) return "0s";
  const total = Math.round(secs);
  if (total < 60) return `${total}s`;
  const minutes = Math.floor(total / 60);
  if (minutes < 60) {
    const rest = total % 60;
    return rest > 0 ? `${minutes}m ${rest}s` : `${minutes}m`;
  }
  const hours = Math.floor(minutes / 60);
  if (hours < 24) {
    const rest = minutes % 60;
    return rest > 0 ? `${hours}h ${rest}m` : `${hours}h`;
  }
  const days = Math.floor(hours / 24);
  const restHours = hours % 24;
  return restHours > 0 ? `${days}d ${restHours}h` : `${days}d`;
}

/** Duration in seconds between two ISO-8601 timestamps (the completed minus
 * the started instant), or null when either side is missing/unparseable or
 * the order is inverted (a clock skew never renders a negative duration). */
export function durationBetween(
  startIso?: string | null,
  endIso?: string | null,
): number | null {
  if (!startIso || !endIso) return null;
  const start = new Date(startIso).getTime();
  const end = new Date(endIso).getTime();
  if (Number.isNaN(start) || Number.isNaN(end) || end < start) return null;
  return (end - start) / 1000;
}

/** Elapsed seconds since an ISO-8601 timestamp (now minus started), or null
 * when unparseable / in the future (clock skew). Clock-dependent: only call
 * from a mounted client component (see useMounted). */
export function elapsedSince(iso?: string | null): number | null {
  if (!iso) return null;
  const start = new Date(iso).getTime();
  if (Number.isNaN(start)) return null;
  const elapsed = (Date.now() - start) / 1000;
  return elapsed < 0 ? 0 : elapsed;
}

/** Absolute local-time rendering for a tooltip ("12/20/2026, 3:04:05 PM");
 * the raw value when unparseable. Mirrors RelativeTime's title format. */
export function formatAbsolute(iso?: string | null): string | null {
  if (!iso) return null;
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
}
