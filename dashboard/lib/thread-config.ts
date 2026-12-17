// The thread page's pipeline-config resolver — an EXACT mirror of the
// server's ``_resolve_config`` (src/plan_approve_build/graph.py) so the UI
// can never disagree with what the run will execute:
//
//   pinned snapshot > pinned name > legacy version pin > default pointer >
//   legacy latest pointer > the built-in DEFAULT_PIPELINE_CONFIG.
//
// Why a targeted resolver instead of the old broad search: the thread page
// used ONE capped store search (namespace prefix "pipeline", limit 300) and
// looked for the thread's pin AND (for name-only pins) the config the pin
// points at INSIDE those ≤300 results. Under ``pipeline/*`` live unbounded
// namespaces — outputs/<thread>/<stage>#<run> accumulates per run, sessions
// and pins hold one item per thread ever created, … — so on a real
// deployment the pin or the config can fall outside the returned page and
// the display silently degrades to a stub/default pipeline. Drafts are hit
// hardest: the new-issue page pins them NAME-ONLY (no embedded config — a
// draft follows config edits until start) and the server upgrades the pin to
// a {name, config} snapshot only when the issue STARTS, so the fragile
// second lookup is exactly what a draft/queued issue needs before it runs.
// ``storeGet`` fetches each item by its EXACT namespace+key — no cap, no
// ordering dependence.
//
// Tolerance (mirrors the server): a 404 at any step degrades to the NEXT
// step; a hard store error also degrades through the chain. The resolver
// therefore never lands on a "cannot resolve" stub — the built-in default IS
// what the server runs when the store resolves nothing (an empty store).
//
// This module WRITES NOTHING: a read must never (re-)create a pin — the
// same contract as the server's ``_resolve_config(pin_writes=False)`` (the
// server pins resolved configs only on real runs, ``threads.create_run``).
// The server upgrades a name-only pin to {name, config} at START; until then
// this resolver follows the pin's name LIVE — deliberate: a draft must
// follow config edits (freezing a snapshot at draft time would break the
// edit-then-start flow the new-issue page offers).

import { DEFAULT_PIPELINE_CONFIG, type PipelineConfig } from "./pipeline";
import { storeGet } from "./store";

export interface ResolvedThreadConfig {
  /** Never null — the built-in DEFAULT_PIPELINE_CONFIG is the last resort. */
  config: PipelineConfig;
  /** The config name for the header chip; null only for the built-in
   * fallback (nothing in the store resolved). */
  label: string | null;
  /** True when NOTHING in the store resolved (the built-in is in use). */
  builtin: boolean;
}

/** The pin value's shape (the shapes the server's _resolve_config reads). */
type PinValue = { name?: string; config?: PipelineConfig; version?: number };

/** A config item as stored: lenient on display (the server re-validates at
 * run time, so a bad save fails loudly THERE, not here) — but it must carry
 * a stages array to be usable as the panel source. */
function asConfig(value: unknown): PipelineConfig | null {
  if (typeof value !== "object" || value === null) return null;
  if (!Array.isArray((value as { stages?: unknown }).stages)) return null;
  return value as PipelineConfig;
}

/** Resolve the config a thread runs, in the server's order. ``get`` is
 * injectable for tests; the default is the targeted ``storeGet``. Every read
 * degrades like a 404 on a hard error (see the module docstring), so this
 * promise never rejects. */
export async function resolveThreadConfig(
  threadId: string,
  get: (ns: string[], key: string) => Promise<unknown | null> = storeGet,
): Promise<ResolvedThreadConfig> {
  // A hard store error degrades exactly like a 404: the chain falls through
  // to the next step (ultimately the built-in default).
  const safeGet = async (ns: string[], key: string): Promise<unknown | null> => {
    try {
      return await get(ns, key);
    } catch {
      return null;
    }
  };

  // 1. The thread's pin: embedded snapshot > pinned name > legacy version.
  const pin = (await safeGet(["pipeline", "pins"], threadId)) as PinValue | null;
  if (pin && typeof pin === "object") {
    if (pin.config && typeof pin.config === "object" && Array.isArray(pin.config.stages)) {
      return { config: pin.config, label: pin.config.name ?? null, builtin: false };
    }
    if (typeof pin.name === "string" && pin.name) {
      const cfg = asConfig(await safeGet(["pipeline", "configs"], pin.name));
      if (cfg) return { config: cfg, label: pin.name, builtin: false };
      // Config gone under a name pin (404): fall through, like the server.
    } else if (pin.version != null) {
      const cfg = asConfig(await safeGet(["pipeline", "versions"], `v${pin.version}`));
      if (cfg) return { config: cfg, label: `v${pin.version}`, builtin: false };
    }
  }

  // 2. No usable pin: the store's default pointer -> its config.
  const defMeta = (await safeGet(["pipeline", "meta"], "default")) as
    | { name?: string }
    | null;
  if (defMeta && typeof defMeta.name === "string" && defMeta.name) {
    const cfg = asConfig(await safeGet(["pipeline", "configs"], defMeta.name));
    if (cfg) return { config: cfg, label: defMeta.name, builtin: false };
  }

  // 3. Legacy latest pointer -> version item.
  const latest = (await safeGet(["pipeline", "meta"], "latest")) as
    | { version?: number }
    | null;
  if (latest && latest.version != null) {
    const cfg = asConfig(await safeGet(["pipeline", "versions"], `v${latest.version}`));
    if (cfg) return { config: cfg, label: `v${latest.version}`, builtin: false };
  }

  // 4. Nothing resolved: the built-in baseline — exactly what the server
  // runs when the store resolves nothing (never the old [plan] stub).
  return { config: DEFAULT_PIPELINE_CONFIG, label: null, builtin: true };
}
