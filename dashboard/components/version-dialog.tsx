"use client";

import { useEffect, useRef } from "react";
import { StageFlow } from "./stage-flow";
import type { PipelineConfig } from "@/lib/pipeline";

interface VersionDialogProps {
  /** Version key to inspect (e.g. "v2"); null closes the dialog. */
  version: string | null;
  config: PipelineConfig | null;
  isLatest: boolean;
  onMakeLatest: () => void;
  onClose: () => void;
}

/**
 * Version inspector: shows a stored pipeline config (stage flow + raw JSON)
 * BEFORE any promotion decision. The "Make latest" action lives inside the
 * dialog, so clicking a version chip only ever opens this preview.
 *
 * Native <dialog>: browser-provided modality, focus containment, Esc and
 * backdrop dismissal (guide: dialog).
 */
export function VersionDialog({
  version,
  config,
  isLatest,
  onMakeLatest,
  onClose,
}: VersionDialogProps) {
  const ref = useRef<HTMLDialogElement>(null);
  const titleId = useRef(`version-title-${Math.random().toString(36).slice(2)}`);
  const open = version !== null;

  useEffect(() => {
    const dlg = ref.current;
    if (!dlg) return;
    if (open && !dlg.open) dlg.showModal();
    if (!open && dlg.open) dlg.close();
  }, [open]);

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

      <div className="mt-5 flex justify-end gap-2">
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
      </div>
    </dialog>
  );
}