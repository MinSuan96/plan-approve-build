// Client-side mirror of the Python pipeline schema (pipeline_schema.py) for
// editor validation. The server re-validates at run time, so a bad save can
// never silently corrupt runs — it fails loudly on the next run.

export type StageKind =
  | "plan"
  | "implement"
  | "verify"
  | "review"
  | "test"
  | "pr"
  | "deploy"
  | "gate"
  | "escalated";

export interface GateSettings {
  round_cap?: number;
  note_required?: boolean;
  /** Release gate (GATE 4): merge / merge_and_deploy actions; must sit
   * between a pr stage and a deploy stage; only one per pipeline. */
  release?: boolean;
  /** The stage a reject loops back to (a PRECEDING stage id). Unset = the
   * compiler's automatic target (nearest preceding implement, else previous). */
  reject_target?: string | null;
}

export interface WorkSettings {
  /** "provider/model-id" — agent stages only. Unset = the default model
   * (pipeline/meta -> default_model), then the server default. */
  model?: string | { providerID?: string; id?: string };
  /** Agent stages: prompt override — replaces the hardcoded template.
   * Variables ({issue}, {branch}, ...) still interpolate when present. */
  prompt?: string;
  /** verify: CI command; deploy: deploy command; test: boot command. */
  command?: string;
  /** verify/deploy: working directory. */
  cwd?: string;
  /** All work stages: seconds (agent stages: wait cap; shell: command timeout). */
  timeout?: number;
  /** review: parallel reviewer count. */
  reviewers?: number;
  /** deploy: target server role. */
  server?: "testing" | "production";
  /** pr: base branch. */
  base?: string;
}

export interface StageConfig {
  id: string;
  kind: StageKind;
  gate?: GateSettings | null;
  work?: WorkSettings | null;
  /** An optional (skippable) work stage: the gate before it offers a "skip"
   * action that jumps past this stage AND its gate to the next work stage. */
  optional?: boolean;
}

export interface PipelineConfig {
  name: string;
  stages: StageConfig[];
  /** Config-level cap on automatic retry rounds (verify red / review findings
   * / test failures / merge conflicts). Unset = the built-in 3. */
  max_rounds?: number;
}

export const RESERVED_IDS = ["done", "escalated", "merge"];
export const STAGE_ID_PATTERN = /^[a-z][a-z0-9_]*$/;
// Config names: lowercase, start with a letter, dashes/underscores allowed.
const CONFIG_NAME_PATTERN = /^[a-z][a-z0-9_-]*$/;
export const STAGE_KINDS: StageKind[] = [
  "plan",
  "implement",
  "verify",
  "review",
  "test",
  "pr",
  "deploy",
  "gate",
  "escalated",
];

// Which work-setting fields each kind may set (mirrors the Python validator).
const WORK_FIELDS_BY_KIND: Record<string, string[]> = {
  plan: ["model", "prompt", "timeout"],
  implement: ["model", "prompt", "timeout"],
  verify: ["command", "cwd", "timeout"],
  review: ["model", "prompt", "timeout", "reviewers"],
  test: ["model", "prompt", "command", "timeout"],
  pr: ["model", "prompt", "timeout", "base"],
  deploy: ["command", "cwd", "timeout", "server"],
};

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
  if (
    config.max_rounds !== undefined &&
    config.max_rounds !== null &&
    (typeof config.max_rounds !== "number" ||
      !Number.isInteger(config.max_rounds) ||
      config.max_rounds < 1)
  ) {
    errors.push("max_rounds must be an integer >= 1");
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
  let releaseGateSeen = false;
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

    // A review stage needs a producer to review (mirrors the Python schema):
    // its subject is DERIVED from the topology — an implement stage precedes
    // -> the implement diff; else a plan precedes -> the plan's output.
    if (
      kind === "review" &&
      !stages
        .slice(0, i)
        .some((p) => ["plan", "implement"].includes((p as Record<string, unknown>).kind as string))
    ) {
      errors.push(
        `stages[${i}]: review '${String(id)}' has nothing to review — a 'plan' or 'implement' stage must precede it`,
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
        if (g.reject_target !== undefined && g.reject_target !== null) {
          const target = g.reject_target;
          if (typeof target !== "string" || !STAGE_ID_PATTERN.test(target)) {
            errors.push(
              `stages[${i}]: gate.reject_target '${String(target)}' is not a stage id`,
            );
          } else if (!ids.has(target) || target === id) {
            errors.push(
              `stages[${i}]: gate.reject_target '${target}' must be a preceding stage`,
            );
          }
        }
        if (g.release === true) {
          if (releaseGateSeen) {
            errors.push(`stages[${i}]: only one release gate per pipeline`);
          }
          releaseGateSeen = true;
          const next = stages[i + 1] as Record<string, unknown> | undefined;
          if (!next || next.kind !== "deploy") {
            errors.push(`stages[${i}]: a release gate must be followed by a 'deploy' stage`);
          }
          if (!stages.slice(0, i).some((p) => (p as Record<string, unknown>).kind === "pr")) {
            errors.push(`stages[${i}]: a release gate must be preceded by a 'pr' stage`);
          }
        }
      }
    } else if (s.gate !== undefined && s.gate !== null) {
      errors.push(`stages[${i}]: only gate stages can carry gate settings`);
    }

    if (s.optional === true && (kind === "gate" || kind === "escalated")) {
      errors.push(
        `stages[${i}]: '${String(id)}' cannot be optional — only work stages can be skipped`,
      );
    }

    if (s.work !== undefined && s.work !== null) {
      const allowed = WORK_FIELDS_BY_KIND[kind as string];
      if (!allowed) {
        errors.push(
          `stages[${i}]: only work stages can carry work settings`,
        );
      } else {
        const w = s.work as Record<string, unknown>;
        const set = Object.keys(w).filter((k) => w[k] !== undefined && w[k] !== null);
        const disallowed = set.filter((k) => !allowed.includes(k));
        if (disallowed.length > 0) {
          errors.push(
            `stages[${i}] (kind=${kind}): cannot set work settings ${disallowed.join(", ")} (allowed: ${allowed.join(", ")})`,
          );
        }
      }
    }

    if (kind === "escalated" && i !== stages.length - 1) {
      errors.push(`stages[${i}]: an 'escalated' stage must be the last stage`);
    }
  });

  return { ok: errors.length === 0, errors };
}

// Client-side mirror of the Python DEFAULT_PIPELINE_CONFIG — the full README
// pipeline (test runs BEFORE review: the test report rides into the review as
// evidence; every stage required — nothing is optional). Used when the store
// is empty and to seed the "base" config.
export const DEFAULT_PIPELINE_CONFIG: PipelineConfig = {
  name: "base",
  stages: [
    { id: "plan", kind: "plan" },
    { id: "gate1", kind: "gate", gate: { round_cap: 3, note_required: true } },
    { id: "implement", kind: "implement" },
    { id: "verify", kind: "verify", work: { command: "make test" } },
    { id: "test", kind: "test" },
    { id: "review", kind: "review", work: { reviewers: 1 } },
    { id: "gate2", kind: "gate", gate: { round_cap: 3, note_required: true } },
    { id: "pr", kind: "pr" },
    { id: "gate3", kind: "gate", gate: { round_cap: 3, note_required: true, release: true } },
    { id: "deploy", kind: "deploy" },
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