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
 */
export function StatusBadge({ status }: { status: string }) {
  const meta = STATUS_META[status] ?? UNKNOWN;
  const Icon = meta.icon;
  return (
    <span
      className={`inline-flex items-center gap-1.5 rounded-full px-2 py-0.5 text-xs font-medium ${meta.style}`}
    >
      <Icon size={12} />
      {meta.label}
    </span>
  );
}