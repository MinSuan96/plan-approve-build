import { IconInbox } from "./icons";

/**
 * Empty state: icon + message + optional call to action.
 */
export function EmptyState({
  title,
  description,
  action,
}: {
  title: string;
  description?: string;
  action?: React.ReactNode;
}) {
  return (
    <div className="empty-state flex flex-col items-center gap-3 rounded-lg border border-border bg-card px-6 py-12 text-center">
      <span className="text-muted-foreground">
        <IconInbox size={32} />
      </span>
      <div>
        <p className="font-medium">{title}</p>
        {description && (
          <p className="mt-1 text-sm text-muted-foreground">{description}</p>
        )}
      </div>
      {action}
    </div>
  );
}