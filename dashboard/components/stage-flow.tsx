import { IconArrowRight } from "./icons";
import { PLACEHOLDER_KINDS, type PipelineConfig } from "@/lib/pipeline";

const KIND_STYLES: Record<string, string> = {
  plan: "bg-accent/15 text-accent",
  implement: "bg-muted text-muted-foreground",
  verify: "bg-muted text-muted-foreground",
  review: "bg-muted text-muted-foreground",
  test: "bg-muted text-muted-foreground",
  gate: "bg-warning/15 text-warning",
  escalated: "bg-danger/15 text-danger",
};

/**
 * Read-only compiled view of a pipeline config: stage chips with kind
 * styling, gate caps, and arrows between stages.
 */
export function StageFlow({ config }: { config: PipelineConfig }) {
  return (
    <ol className="stage-flow">
      {config.stages.map((stage, i) => (
        <li key={stage.id} className="contents">
          <span className="stage-chip" data-kind={stage.kind}>
            <span className="font-mono text-xs text-muted-foreground">{i + 1}.</span>
            <span className="font-medium">{stage.id}</span>
            <span
              className={`rounded-full px-2 py-0.5 text-xs font-medium ${KIND_STYLES[stage.kind] ?? ""}`}
            >
              {stage.kind}
              {PLACEHOLDER_KINDS.includes(stage.kind) && " (placeholder)"}
            </span>
            {stage.gate && (
              <span className="text-xs text-muted-foreground">
                cap {stage.gate.round_cap ?? 3}
                {stage.gate.note_required === false && ", note optional"}
              </span>
            )}
          </span>
          {i < config.stages.length - 1 && (
            <span className="stage-arrow" aria-hidden="true">
              <IconArrowRight size={14} />
            </span>
          )}
        </li>
      ))}
    </ol>
  );
}