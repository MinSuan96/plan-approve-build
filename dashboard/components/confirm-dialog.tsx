"use client";

import { useEffect, useId, useRef, type ReactNode } from "react";

interface ConfirmDialogProps {
  open: boolean;
  title: string;
  description?: string;
  confirmLabel?: string;
  cancelLabel?: string;
  /** Destructive actions get danger styling + Cancel autofocus. */
  destructive?: boolean;
  /** Optional custom content between the description and the buttons (e.g.
   * a list of affected threads). */
  children?: ReactNode;
  onConfirm: () => void;
  onClose: () => void;
}

/**
 * Confirmation dialog built on native <dialog>: the browser provides the
 * modal semantics, focus containment/trap, top layer, ::backdrop, Esc
 * handling and focus return — no hand-rolled equivalents (guide: dialog).
 */
export function ConfirmDialog({
  open,
  title,
  description,
  confirmLabel = "Confirm",
  cancelLabel = "Cancel",
  destructive = false,
  children,
  onConfirm,
  onClose,
}: ConfirmDialogProps) {
  const ref = useRef<HTMLDialogElement>(null);
  // useId, not Math.random: a random id differs between the server render and
  // hydration and trips React's mismatch check on every aria-labelledby/id
  // attribute; useId gives a stable per-instance id (Next guide
  // preserving-ui-state: "useId generates a stable unique ID for each
  // instance").
  const uid = useId();
  const titleId = `confirm-title-${uid}`;

  useEffect(() => {
    const dlg = ref.current;
    if (!dlg) return;
    if (open && !dlg.open) dlg.showModal();
    if (!open && dlg.open) dlg.close();
  }, [open]);

  return (
    <dialog
      ref={ref}
      aria-labelledby={titleId}
      onClose={() => {
        const result = ref.current?.returnValue;
        if (ref.current) ref.current.returnValue = "";
        onClose();
        if (result === "confirm") onConfirm();
      }}
    >
      <h2 id={titleId} className="text-base font-semibold tracking-tight">
        {title}
      </h2>
      {description && (
        <p className="mt-2 text-sm text-muted-foreground">{description}</p>
      )}
      {children}
      <div className="mt-5 flex justify-end gap-2">
        {/* method="dialog" closes natively; value lands in returnValue. */}
        <form method="dialog" className="contents">
          <button
            type="submit"
            name="intent"
            value="cancel"
            // Safe action gets initial focus (guide: destructive confirms).
            autoFocus
            className="rounded border border-border-strong px-3 py-1.5 text-sm font-medium text-muted-foreground hover:text-foreground"
          >
            {cancelLabel}
          </button>
        </form>
        <form method="dialog" className="contents">
          <button
            type="submit"
            name="intent"
            value="confirm"
            className={
              destructive
                ? "rounded bg-danger px-3 py-1.5 text-sm font-medium text-danger-foreground"
                : "rounded bg-accent px-3 py-1.5 text-sm font-medium text-accent-foreground"
            }
          >
            {confirmLabel}
          </button>
        </form>
      </div>
    </dialog>
  );
}