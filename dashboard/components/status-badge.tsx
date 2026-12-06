const STATUS_STYLES: Record<string, string> = {
  planning: "bg-muted text-muted-foreground",
  running: "bg-muted text-muted-foreground",
  awaiting_gate: "bg-warning/15 text-warning",
  done: "bg-success/15 text-success",
  escalated: "bg-danger/15 text-danger",
};

export function StatusBadge({ status }: { status: string }) {
  const style = STATUS_STYLES[status] ?? "bg-muted text-muted-foreground";
  return (
    <span className={`inline-block rounded-full px-2 py-0.5 text-xs font-medium ${style}`}>
      {status}
    </span>
  );
}