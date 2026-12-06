// Client-side mirror of the Python pipeline schema (pipeline_schema.py) for
// editor validation. The server re-validates at run time, so a bad save can
// never silently corrupt runs — it fails loudly on the next run.

export type StageKind =
  | "plan"
  | "implement"
  | "verify"
  | "review"
  | "test"
  | "gate"
  | "escalated";

export interface GateSettings {
  round_cap?: number;
  note_required?: boolean;
}

export interface StageConfig {
  id: string;
  kind: StageKind;
  gate?: GateSettings | null;
}

export interface PipelineConfig {
  name: string;
  stages: StageConfig[];
}

export const RESERVED_IDS = ["done", "escalated"];
const STAGE_ID_PATTERN = /^[a-z][a-z0-9_]*$/;
// Config names: lowercase, start with a letter, dashes/underscores allowed.
const CONFIG_NAME_PATTERN = /^[a-z][a-z0-9_-]*$/;
const STAGE_KINDS: StageKind[] = [
  "plan",
  "implement",
  "verify",
  "review",
  "test",
  "gate",
  "escalated",
];

export interface ValidationResult {
  ok: boolean;
  errors: string[];
}

export function validatePipelineConfig(raw: unknown): ValidationResult {
  const errors: string[] = [];
  if (typeof raw !== "object" || raw === null) {
    return { ok: false, errors: ["config must be a JSON object"] };
  }
  const config = raw as Record<string, unknown>;

  if (typeof config.name !== "string" || !CONFIG_NAME_PATTERN.test(config.name)) {
    errors.push(
      `name must match ${CONFIG_NAME_PATTERN.source} (lowercase, dashes/underscores)`,
    );
  }
  if (!Array.isArray(config.stages)) {
    errors.push("stages must be a non-empty array");
    return { ok: errors.length === 0, errors };
  }
  const stages = config.stages as unknown[];
  if (stages.length === 0) {
    errors.push("stages must be a non-empty array");
    return { ok: errors.length === 0, errors };
  }

  const ids = new Set<string>();
  stages.forEach((stage, i) => {
    if (typeof stage !== "object" || stage === null) {
      errors.push(`stages[${i}]: must be an object`);
      return;
    }
    const s = stage as Record<string, unknown>;
    const id = s.id;
    const kind = s.kind;

    if (typeof id !== "string" || !STAGE_ID_PATTERN.test(id)) {
      errors.push(
        `stages[${i}]: id must match ${STAGE_ID_PATTERN} (lowercase, underscores)`,
      );
    } else {
      if (ids.has(id)) errors.push(`stages[${i}]: duplicate id '${id}'`);
      ids.add(id);
      if (RESERVED_IDS.includes(id)) {
        errors.push(`stages[${i}]: id '${id}' is reserved by the compiler`);
      }
    }

    if (typeof kind !== "string" || !STAGE_KINDS.includes(kind as StageKind)) {
      errors.push(
        `stages[${i}]: kind must be one of ${STAGE_KINDS.join(", ")}`,
      );
    }

    if (kind === "gate") {
      if (i === 0) {
        errors.push("stages[0]: a gate must follow a work stage");
      }
      if (s.gate !== undefined && s.gate !== null) {
        const g = s.gate as Record<string, unknown>;
        if (g.round_cap !== undefined && (typeof g.round_cap !== "number" || g.round_cap < 1)) {
          errors.push(`stages[${i}]: gate.round_cap must be an integer >= 1`);
        }
      }
    } else if (s.gate !== undefined && s.gate !== null) {
      errors.push(`stages[${i}]: only gate stages can carry gate settings`);
    }

    if (kind === "escalated" && i !== stages.length - 1) {
      errors.push(`stages[${i}]: an 'escalated' stage must be the last stage`);
    }
  });

  return { ok: errors.length === 0, errors };
}

// Stage kinds that run real work today vs placeholders (engine/CI/review phases).
export const PLACEHOLDER_KINDS: StageKind[] = [
  "implement",
  "verify",
  "review",
  "test",
];

// Client-side mirror of the Python DEFAULT_PIPELINE_CONFIG (plan -> human gate
// -> simulated test run). Used when the store is empty and to seed the
// "default" config.
export const DEFAULT_PIPELINE_CONFIG: PipelineConfig = {
  name: "default",
  stages: [
    { id: "test_plan", kind: "plan" },
    { id: "gate1", kind: "gate", gate: { round_cap: 3, note_required: true } },
    { id: "test_run", kind: "test" },
  ],
};

// Starter template for "new config" drafts (name is edited by the user).
export const NEW_CONFIG_TEMPLATE: PipelineConfig = {
  name: "my-pipeline",
  stages: [
    { id: "plan", kind: "plan" },
    { id: "gate1", kind: "gate", gate: { round_cap: 3, note_required: true } },
  ],
};