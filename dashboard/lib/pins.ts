// Shared pipeline-config pin resolution. The store holds one pin per thread
// at ["pipeline", "pins"]/<thread_id> (the config snapshot it runs) and a
// default pointer at ["pipeline", "meta"]/default. Both the /api/queue and
// /api/issues batch routes resolve a thread's config name through here, so
// every page shows the same "pipeline type" for the same thread.
//
// Plain module (no "use client"): imported by server route handlers.

/** A store item as returned by the search endpoint (value opaque here). */
export interface StorePinItem {
  key: string;
  value: unknown;
}

/** The pipeline config name a thread runs: pinned name -> the pin's embedded
 * config name -> the default pointer's name (mirrors the thread page's
 * resolution order, minus the legacy version pins — those are migrated). */
export function configNameOf(
  threadId: string,
  pins: StorePinItem[],
  defaultName: string | null,
): string | null {
  const pin = pins.find((p) => p.key === threadId);
  const pinVal = (pin?.value ?? {}) as {
    name?: string;
    config?: { name?: string };
  };
  if (pinVal.config?.name) return pinVal.config.name;
  if (pinVal.name) return pinVal.name;
  return defaultName;
}

/** The default config pointer's name from ["pipeline", "meta"] items (key
 * "default"); null when unset or malformed. */
export function defaultConfigName(metaItems: StorePinItem[]): string | null {
  const val = (metaItems.find((i) => i.key === "default")?.value ?? {}) as {
    name?: string;
  };
  return val.name ?? null;
}

/** The KIND of one stage of a thread's pinned config — the badge labels a
 * live stage by its kind (plan -> "planning", implement -> "implementing",
 * ...). null when the pin or the stage is missing, or the marker names a
 * compiler-internal node (merge/done/escalated): callers fall back to the
 * raw stage id, then to the coarse status. */
export function stageKindOf(
  threadId: string,
  stageId: string | undefined,
  pins: StorePinItem[],
): string | null {
  if (!stageId) return null;
  const pin = pins.find((p) => p.key === threadId);
  const stages = (
    (pin?.value ?? {}) as {
      config?: { stages?: { id?: string; kind?: string }[] };
    }
  ).config?.stages;
  if (!Array.isArray(stages)) return null;
  const found = stages.find((s) => s && s.id === stageId);
  return typeof found?.kind === "string" ? found.kind : null;
}