// Keeps the store's "base" config topology in sync with the built-in default.
//
// The pipeline is data: runs resolve the config from the Aegra store
// (meta.default -> pipeline/configs/<name>), and the dashboard seeds "base"
// from the built-in mirror only when the store is EMPTY. A deploy that
// changes the baseline pipeline therefore leaves an already-seeded store
// stale — the dashboard renders the old topology and NEW issues run it.
// (Threads in flight are unaffected: they pin config snapshots.)
//
// syncBaseConfig() runs on page load (/pipeline, /issues/new): when the
// stored base's TOPOLOGY differs from DEFAULT_PIPELINE_CONFIG it rewrites
// the stored base with the new topology, carrying the user's node settings
// over by stage id. Contract:
//
// - Never creates "base" when absent — the empty-store seed button owns
//   that, and a deliberately deleted base stays deleted.
// - Never touches anything else: pins, duplicated configs, pipeline/meta,
//   pipeline/servers, outputs. The only write is the one PUT to "base".
// - Topology-only diff (stage id/kind/order/optional — exactly the fields
//   the base editor locks): node-setting edits never trigger a write or a
//   toast. (Legacy gate fields removed from the schema — the `release: true`
//   flag and `reject_target` — are part of the signature too, so a stale
//   stored base is rewritten once and the dead fields disappear.)
// - Merge, not overwrite: work settings carry over by stage id (same kind,
//   filtered to the fields valid for that kind — a stale field like the
//   removed `review_target` is dropped, not written back); gate tuning
//   (note_required, round_cap) carries over by stage id. max_rounds carries
//   over. Everything structural (order, kinds, optional) comes from the
//   code default.
// - Idempotent: after one sync the signatures match; steady state is one
//   read and no write. Concurrent tabs converge to the same merge.
// - Never throws: page loads must not break on a sync failure. The result
//   tells the caller what happened; callers decide whether to surface it.

import {
  DEFAULT_PIPELINE_CONFIG,
  WORK_FIELDS_BY_KIND,
  validatePipelineConfig,
  type PipelineConfig,
  type StageConfig,
} from "./pipeline";
import { storePut, storeSearch, type StoreItem } from "./store";

const CONFIGS_NS = ["pipeline", "configs"]; // key: config name (same as the pages)

export type BaseSyncResult = "synced" | "unchanged" | "absent" | "error";

/**
 * The structural shape of a config: what the base editor locks (stage
 * id/kind/order/optional). Node settings are deliberately NOT part of the
 * signature, so a user's edits never trigger a rewrite — only a stale seed
 * does. The legacy gate fields removed from the schema are marked too: the
 * `release` flag (the pr gate merges by TOPOLOGY now) and `reject_target` (a
 * reject's destination is the human's decision now) — a stored base still
 * carrying either differs from the default, so the first sync rewrites it
 * away.
 */
function topologySignature(cfg: PipelineConfig): string {
  return JSON.stringify(
    cfg.stages.map((s) => {
      const gate = s.gate as Record<string, unknown> | null | undefined;
      const legacy = gate?.release === true || gate?.reject_target !== undefined;
      return [s.id, s.kind, s.optional ?? false, legacy ? "legacy" : ""];
    }),
  );
}

/**
 * The current topology from the code default, carrying the stored base's
 * user settings over by stage id (see the merge rules in the header).
 */
export function mergeBaseTopology(stored: PipelineConfig): PipelineConfig {
  const byId = new Map(stored.stages.map((s) => [s.id, s]));
  const merged = structuredClone(DEFAULT_PIPELINE_CONFIG);
  merged.stages = merged.stages.map((next) => {
    const old = byId.get(next.id);
    // No old stage, or the id was recycled for a different kind: the code
    // default (structure AND settings) wins outright.
    if (!old || old.kind !== next.kind) return next;

    if (next.kind === "gate") {
      // Carry the editable gate tuning by stage id (a gate has no role to
      // guard anymore — the merge/skip behaviors are topology-derived).
      const gate: Record<string, unknown> = { ...next.gate };
      if (old.gate?.note_required !== undefined) {
        gate.note_required = old.gate.note_required;
      }
      if (old.gate?.round_cap !== undefined) gate.round_cap = old.gate.round_cap;
      return { ...next, gate: gate as StageConfig["gate"] };
    }

    // Work stage: carry the user's settings, filtered to the fields valid
    // for the kind (drops removed fields like `review_target`).
    const allowed = WORK_FIELDS_BY_KIND[next.kind] ?? [];
    const work: Record<string, unknown> = {};
    for (const [key, value] of Object.entries(old.work ?? {})) {
      if (allowed.includes(key) && value !== undefined && value !== null) {
        work[key] = value;
      }
    }
    return Object.keys(work).length > 0
      ? { ...next, work: work as StageConfig["work"] }
      : next;
  });
  if (stored.max_rounds !== undefined && stored.max_rounds !== null) {
    merged.max_rounds = stored.max_rounds;
  }
  return merged;
}

/**
 * Refresh the stored "base" when its topology differs from the built-in
 * default. Returns what happened; never throws (a sync failure must not
 * break the page that called it).
 */
export async function syncBaseConfig(
  preloaded?: StoreItem[],
): Promise<BaseSyncResult> {
  let items: StoreItem[];
  try {
    items = preloaded ?? (await storeSearch(CONFIGS_NS, 300));
  } catch {
    // Store unreachable — the caller's own load reports that loudly.
    return "error";
  }
  const item = items.find((i) => String(i.key) === "base");
  if (!item) return "absent"; // never create base; the seed button owns that
  try {
    const stored = item.value as PipelineConfig;
    if (
      topologySignature(stored) === topologySignature(DEFAULT_PIPELINE_CONFIG)
    ) {
      return "unchanged";
    }
    const merged = mergeBaseTopology(stored);
    const check = validatePipelineConfig(merged);
    if (!check.ok) return "error"; // never write a config that won't validate
    await storePut(CONFIGS_NS, "base", merged);
    return "synced";
  } catch {
    return "error";
  }
}
