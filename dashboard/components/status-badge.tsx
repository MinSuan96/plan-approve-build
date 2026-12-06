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
  planning: { icon: IconClock, style: "bg-muted text-muted-foreground", label: "planning" },
  running: { icon: IconClock, style: "bg-muted text-muted-foreground", label: "running" },
  awaiting_gate: {
    icon: IconPause,
    style: "bg-warning/15 text-warning",
    label: "awaiting gate",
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