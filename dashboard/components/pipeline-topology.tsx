"use client";

import type { PipelineConfig, StageConfig } from "@/lib/pipeline";
import { KIND_STYLES } from "@/lib/kind-styles";
import { IconArrowRight, IconTrash } from "./icons";

interface PipelineTopologyProps {
  config: PipelineConfig;
  /** Stage id whose drawer is open (highlights the row). */
  selectedId: string | null;
  onSelect: (id: string) => void;
  onMove: (index: number, dir: -1 | 1) => void;
  onRemove: (index: number) => void;
  onAdd: () => void;
  /** Structure-locked baseline config (the README pipeline): no
   * reorder/remove/add — but nodes stay clickable so their settings
   * (model, timeout, command…) can still be edited. */
  readOnly?: boolean;
}

/** One-line summary of a stage's configured settings. */
function stageSummary(stage: StageConfig): string {
  const parts: string[] = [];
  const w = stage.work;
  if (w?.model) {
    parts.push(
      typeof w.model === "string" ? w.model : `${w.model.providerID}/${w.model.id}`,
    );
  }
  if (w?.prompt) parts.push("prompt override");
  if (w?.command) parts.push(w.command);
  if (w?.reviewers) parts.push(`${w.reviewers} reviewer${w.reviewers > 1 ? "s" : ""}`);
  if (w?.review_target && w.review_target !== "diff") {
    parts.push(`reviews: ${w.review_target}`);
  }
  if (w?.timeout) parts.push(`${w.timeout}s`);
  if (w?.server) parts.push(`server: ${w.server}`);
  if (stage.gate?.release) parts.push("release");
  return parts.join(" · ");
}

/**
 * The pipeline as a node chain (node1 -> node2 -> ...): click a node to open
 * its settings drawer, reorder with the arrows, remove with the trash. Edits
 * mutate the draft config; saving writes a new config version (threads in
 * flight keep their pinned snapshot).
 */
export function PipelineTopology({
  config,
  selectedId,
  onSelect,
  onMove,
  onRemove,
  onAdd,
  readOnly = false,
}: PipelineTopologyProps) {
  return (
    <div className="space-y-1">
      <ol className="space-y-1">
        {config.stages.map((stage, i) => {
          const isSelected = stage.id === selectedId;
          const summary = stageSummary(stage);
          return (
            <li key={stage.id}>
              <div
                className={`group flex items-center gap-3 rounded-lg border px-3 py-2 transition-colors ${
                  isSelected
                    ? "border-accent bg-accent/10"
                    : "border-border bg-card hover:border-border-strong"
                }`}
              >
                <span className="w-6 shrink-0 text-right font-mono text-xs text-muted-foreground">
                  {i + 1}
                </span>
                <button
                  type="button"
                  onClick={() => onSelect(stage.id)}
                  className="flex min-w-0 flex-1 items-center gap-2 text-left"
                  title={
                    readOnly
                      ? `${stage.id} — topology is fixed, but node settings are editable`
                      : `Edit ${stage.id}`
                  }
                >
                  <span className="font-mono text-sm font-medium">{stage.id}</span>
                  <span
                    className={`rounded-full px-2 py-0.5 text-xs font-medium ${
                      KIND_STYLES[stage.kind] ?? ""
                    }`}
                  >
                    {stage.kind}
                  </span>
                  {summary && (
                    <span className="truncate text-xs text-muted-foreground">{summary}</span>
                  )}
                </button>
                {!readOnly && (
                  <div className="flex shrink-0 items-center gap-1 opacity-60 group-hover:opacity-100">
                    <button
                      type="button"
                      onClick={() => onMove(i, -1)}
                      disabled={i === 0}
                      aria-label={`Move ${stage.id} up`}
                      className="rounded px-1.5 py-0.5 text-sm text-muted-foreground hover:text-foreground disabled:opacity-30"
                    >
                      ↑
                    </button>
                    <button
                      type="button"
                      onClick={() => onMove(i, 1)}
                      disabled={i === config.stages.length - 1}
                      aria-label={`Move ${stage.id} down`}
                      className="rounded px-1.5 py-0.5 text-sm text-muted-foreground hover:text-foreground disabled:opacity-30"
                    >
                      ↓
                    </button>
                    <button
                      type="button"
                      onClick={() => onRemove(i)}
                      aria-label={`Remove ${stage.id}`}
                      className="rounded px-1.5 py-0.5 text-danger hover:bg-danger/10"
                    >
                      <IconTrash size={14} />
                    </button>
                  </div>
                )}
              </div>
              {i < config.stages.length - 1 && (
                <div className="flex justify-center py-0.5 text-muted-foreground" aria-hidden="true">
                  <span className="rotate-90">
                    <IconArrowRight size={13} />
                  </span>
                </div>
              )}
            </li>
          );
        })}
      </ol>
      {!readOnly && (
        <div className="pt-1">
          <button
            type="button"
            onClick={onAdd}
            className="rounded border border-border-strong px-2.5 py-1 text-xs text-muted-foreground hover:text-foreground"
          >
            + Add node
          </button>
          <p className="mt-2 text-xs text-muted-foreground/80">
            Click a node for its settings (model, prompt, timeout, command…). Automatic loops
            (CI red / review findings / merge conflicts) bounce back to implement — capped by
            the loop cap above.
          </p>
        </div>
      )}
    </div>
  );
}
