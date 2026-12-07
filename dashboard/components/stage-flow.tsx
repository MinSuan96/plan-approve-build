import { IconArrowRight } from "./icons";
import type { PipelineConfig } from "@/lib/pipeline";

const KIND_STYLES: Record<string, string> = {
  plan: "bg-accent/15 text-accent",
  implement: "bg-accent/15 text-accent",
  verify: "bg-success/15 text-success",
  review: "bg-accent/15 text-accent",
  test: "bg-accent/15 text-accent",
  pr: "bg-accent/15 text-accent",
  deploy: "bg-success/15 text-success",
  gate: "bg-warning/15 text-warning",
  escalated: "bg-danger/15 text-danger",
};

/**
 * Read-only compiled view of a pipeline config: stage chips with kind
 * styling, gate settings, and arrows between stages.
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
            </span>
            {stage.gate && (
              <span className="text-xs text-muted-foreground">
                {stage.gate.release ? (
                  <span className="font-medium text-success">release</span>
                ) : (
                  <>
                    cap {stage.gate.round_cap ?? 3}
                    {stage.gate.note_required === false && ", note optional"}
                  </>
                )}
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