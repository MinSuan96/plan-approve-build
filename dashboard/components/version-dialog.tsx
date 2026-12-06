"use client";

import { useEffect, useRef, useState } from "react";
import { StageFlow } from "./stage-flow";
import type { PipelineConfig } from "@/lib/pipeline";

interface VersionDialogProps {
  /** Version key to inspect (e.g. "v2"); null closes the dialog. */
  version: string | null;
  config: PipelineConfig | null;
  isLatest: boolean;
  /** Whether the page allows offering delete (latest versions: no). */
  canDelete: boolean;
  /** Permanent delete; the page runs guards + toast + refresh. */
  onDelete: () => Promise<void>;
  onMakeLatest: () => void;
  onClose: () => void;
}

/**
 * Version inspector: shows a stored pipeline config (stage flow + raw JSON)
 * BEFORE any promotion decision. The "Make latest" action lives inside the
 * dialog, so clicking a version chip only ever opens this preview.
 *
 * Deletion is two-step inline (confirm in place) — no nested modals.
 *
 * Native <dialog>: browser-provided modality, focus containment, Esc and
 * backdrop dismissal (guide: dialog).
 */
export function VersionDialog({
  version,
  config,
  isLatest,
  canDelete,
  onDelete,
  onMakeLatest,
  onClose,
}: VersionDialogProps) {
  const ref = useRef<HTMLDialogElement>(null);
  const titleId = useRef(`version-title-${Math.random().toString(36).slice(2)}`);
  const open = version !== null;
  const [confirming, setConfirming] = useState(false);
  const [deleting, setDeleting] = useState(false);

  useEffect(() => {
    const dlg = ref.current;
    if (!dlg) return;
    if (open && !dlg.open) dlg.showModal();
    if (!open && dlg.open) dlg.close();
  }, [open]);

  // Reset the confirm step whenever a different version is inspected.
  useEffect(() => {
    setConfirming(false);
    setDeleting(false);
  }, [version]);

  async function runDelete() {
    setDeleting(true);
    try {
      await onDelete();
    } finally {
      setDeleting(false);
    }
  }

  return (
    <dialog ref={ref} aria-labelledby={titleId.current} onClose={onClose}>
      <h2 id={titleId.current} className="text-base font-semibold tracking-tight">
        Version {version}
        {isLatest && (
          <span className="ms-2 rounded-full bg-accent/15 px-2 py-0.5 text-xs font-medium text-accent">
            latest
          </span>
        )}
      </h2>

      {config ? (
        <>
          <div className="mt-3">
            <h3 className="mb-1.5 text-xs font-semibold text-muted-foreground">
              Stages
            </h3>
            <StageFlow config={config} />
          </div>
          <div className="mt-3">
            <h3 className="mb-1.5 text-xs font-semibold text-muted-foreground">
              Config JSON
            </h3>
            <pre className="max-h-64 overflow-auto rounded border border-border bg-muted p-3 font-mono text-xs whitespace-pre-wrap break-words">
              {JSON.stringify(config, null, 2)}
            </pre>
          </div>
        </>
      ) : (
        <p className="mt-3 text-sm text-muted-foreground">
          Config not found in the store.
        </p>
      )}

      <div className="mt-5 flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          {canDelete && !confirming && (
            <button
              type="button"
              onClick={() => setConfirming(true)}
              className="rounded border border-danger/50 px-3 py-1.5 text-sm font-medium text-danger hover:bg-danger/10"
            >
              Delete
            </button>
          )}
          {confirming && (
            <span className="text-sm text-danger">Delete {version} permanently?</span>
          )}
        </div>
        <div className="flex gap-2">
          {confirming ? (
            <>
              <button
                type="button"
                onClick={() => setConfirming(false)}
                className="rounded border border-border-strong px-3 py-1.5 text-sm text-muted-foreground hover:text-foreground"
              >
                Cancel
              </button>
              <button
                type="button"
                disabled={deleting}
                onClick={runDelete}
                className="rounded bg-danger px-3 py-1.5 text-sm font-medium text-danger-foreground disabled:opacity-60"
              >
                {deleting ? "Deleting…" : `Delete ${version}`}
              </button>
            </>
          ) : (
            <>
              <button
                type="button"
                onClick={onClose}
                className="rounded border border-border-strong px-3 py-1.5 text-sm text-muted-foreground hover:text-foreground"
              >
                Close
              </button>
              {!isLatest && config && (
                <button
                  type="button"
                  onClick={onMakeLatest}
                  className="rounded bg-accent px-3 py-1.5 text-sm font-medium text-accent-foreground"
                >
                  Make {version} latest
                </button>
              )}
            </>
          )}
        </div>
      </div>
    </dialog>
  );
}