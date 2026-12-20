import {
  IconAlertTriangle,
  IconCheckCircle,
  IconClock,
  IconHelpCircle,
  IconPause,
  IconXCircle,
} from "./icons";

const STATUS_META: Record<
  string,
  { icon: (p: { size?: number }) => React.ReactElement; style: string; label: string }
> = {
  draft: { icon: IconClock, style: "bg-muted text-muted-foreground", label: "draft" },
  queued: { icon: IconClock, style: "bg-accent/15 text-accent", label: "queued" },
  planning: { icon: IconClock, style: "bg-muted text-muted-foreground", label: "planning" },
  running: { icon: IconClock, style: "bg-muted text-muted-foreground", label: "running" },
  awaiting_gate: {
    icon: IconPause,
    style: "bg-warning/15 text-warning",
    label: "waiting",
  },
  done: { icon: IconCheckCircle, style: "bg-success/15 text-success", label: "done" },
  escalated: {
    icon: IconAlertTriangle,
    style: "bg-danger/15 text-danger",
    label: "escalated",
  },
  cancelled: {
    icon: IconXCircle,
    style: "bg-muted text-muted-foreground",
    label: "cancelled",
  },
  error: { icon: IconXCircle, style: "bg-danger/15 text-danger", label: "error" },
};

const UNKNOWN = {
  icon: IconHelpCircle,
  style: "bg-muted text-muted-foreground",
  label: "unknown",
};

// Stage-level badges: the LIVE stage a thread's node is in right now (the
// pipeline/nodes marker the API routes join onto the rows), keyed by the
// stage's KIND — the fine-grained statuses the issues tables show while a
// stage is in flight (planning / implementing / verifying / testing /
// reviewing / pull request / deploying / merging). ``gate`` keeps its
// coarse "waiting" label; the compiler-internal node ids (merge/done/
// escalated) map here too. An entry the map doesn't know falls through to
// the coarse status (a legacy row or a missing pin shows what it always
// did) — StageBadge resolution order: kind -> raw stage id -> status.
const STAGE_META: Record<
  string,
  { icon: (p: { size?: number }) => React.ReactElement; style: string; label: string }
> = {
  plan: { icon: IconClock, style: "bg-muted text-muted-foreground", label: "planning" },
  implement: { icon: IconClock, style: "bg-muted text-muted-foreground", label: "implementing" },
  verify: { icon: IconClock, style: "bg-muted text-muted-foreground", label: "verifying" },
  test: { icon: IconClock, style: "bg-muted text-muted-foreground", label: "testing" },
  review: { icon: IconClock, style: "bg-muted text-muted-foreground", label: "reviewing" },
  pr: { icon: IconClock, style: "bg-muted text-muted-foreground", label: "pull request" },
  deploy: { icon: IconClock, style: "bg-muted text-muted-foreground", label: "deploying" },
  merge: { icon: IconClock, style: "bg-muted text-muted-foreground", label: "merging" },
  gate: { icon: IconPause, style: "bg-warning/15 text-warning", label: "waiting" },
  escalated: { icon: IconAlertTriangle, style: "bg-danger/15 text-danger", label: "escalated" },
  done: { icon: IconCheckCircle, style: "bg-success/15 text-success", label: "done" },
};

/** Status filter options for the issues list (labels match the badges). */
export const STATUS_FILTER_OPTIONS: { value: string; label: string }[] = [
  { value: "draft", label: "draft" },
  { value: "queued", label: "queued" },
  { value: "planning", label: "planning" },
  { value: "running", label: "running" },
  { value: "awaiting_gate", label: "waiting" },
  { value: "done", label: "done" },
  { value: "escalated", label: "escalated" },
  { value: "cancelled", label: "cancelled" },
];

/**
 * Status pill: icon + text + color (never color alone — WCAG 1.4.1).
 *
 * ``stage``/``stageKind``: the thread's LIVE stage (the pipeline/nodes
 * marker joined onto the row by the API routes) — when present and known,
 * the badge shows the stage-level label (implementing / verifying / ...)
 * instead of the coarse status; unknown stages fall through to ``status``.
 */
export function StatusBadge({
  status,
  stage,
  stageKind,
}: {
  status: string;
  stage?: string;
  stageKind?: string | null;
}) {
  const meta =
    (stageKind ? STAGE_META[stageKind] : undefined) ??
    (stage ? STAGE_META[stage] : undefined) ??
    STATUS_META[status] ??
    UNKNOWN;
  const Icon = meta.icon;
  return (
    <span
      className={`inline-flex items-center gap-1.5 rounded-full px-2 py-0.5 text-xs font-medium ${meta.style}`}
    >
      <Icon size={12} />
      {/* Label break rules: a single-word label never wraps (nowrap also
          defeats the cell's inherited overflow-wrap: anywhere, so it can
          never split mid-word); a multi-word label ("pull request" — the
          only one) wraps at its space, never mid-word. */}
      <span
        className={
          meta.label.includes(" ") ? "break-normal" : "whitespace-nowrap"
        }
      >
        {meta.label}
      </span>
    </span>
  );
}