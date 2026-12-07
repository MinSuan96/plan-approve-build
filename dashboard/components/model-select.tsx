"use client";

import { useEffect, useState } from "react";
import { storeSearch } from "@/lib/store";

const META_NS = ["pipeline", "meta"];

/**
 * The curated model list, read from the store (pipeline/meta -> models).
 *
 * Settings owns the list — it is the ONLY page that calls the dev server's
 * model API. The thread pages (gate + escalation cards) read this selection
 * and make no model API calls of their own, mirroring the repo picker.
 */
export function useCuratedModels() {
  const [models, setModels] = useState<string[]>([]);
  const [loaded, setLoaded] = useState(false);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const items = await storeSearch(META_NS, 50);
        const value = (items.find((i) => i.key === "models")?.value ?? {}) as {
          models?: unknown;
        };
        const list = Array.isArray(value.models)
          ? value.models.filter((m): m is string => typeof m === "string")
          : [];
        if (!cancelled) setModels(list);
      } catch {
        // No curated list (or a store hiccup): the picker offers only the
        // current config — curate some in Settings -> Issue model picker.
      } finally {
        if (!cancelled) setLoaded(true);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  return { models, loaded };
}

interface CuratedModelSelectProps {
  id: string;
  value: string;
  onChange: (value: string) => void;
  disabled?: boolean;
  /** The model currently in use. Shown as the default option
   * ("provider/model-id (current)") and filtered out of the curated list so
   * it never appears twice. Unset -> the default option reads "Keep current
   * config" and the curated list is shown as-is. */
  currentModel?: string;
  /** Suffix for the default option: "current" (thread pages — the model this
   * issue runs on) or "default" (create-issue page — the store default). */
  suffix?: "current" | "default";
  /** Override the select's classes (e.g. the create-issue page matches its
   * other fields: rounded-lg / bg-card / text-sm). Defaults to the compact
   * card styling used by the gate/escalation pickers. */
  selectClassName?: string;
}

const DEFAULT_SELECT_CLASS =
  "w-full rounded border border-border-strong bg-background px-2.5 py-1.5 font-mono text-xs focus:border-accent focus:outline-none disabled:opacity-60";

/**
 * Model picker: the model currently in effect (``currentModel``, value "")
 * plus the models curated in Settings (a plain store read — no API call). The
 * current model is filtered out of the curated list (the default option already
 * represents it). An empty curated list offers only the default, with a hint
 * to curate in Settings.
 */
export function CuratedModelSelect({
  id,
  value,
  onChange,
  disabled,
  currentModel,
  suffix = "current",
  selectClassName,
}: CuratedModelSelectProps) {
  const { models, loaded } = useCuratedModels();
  const curated = currentModel ? models.filter((m) => m !== currentModel) : models;
  return (
    <div>
      <select
        id={id}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        disabled={disabled}
        className={selectClassName ?? DEFAULT_SELECT_CLASS}
      >
        <option value="">
          {loaded
            ? currentModel
              ? `${currentModel} (${suffix})`
              : "Keep current config"
            : "Loading…"}
        </option>
        {curated.map((m) => (
          <option key={m} value={m}>
            {m}
          </option>
        ))}
      </select>
      {loaded && curated.length === 0 && (
        <p className="mt-1 text-xs text-muted-foreground">
          No other models curated — pick some in Settings → Issue model picker.
        </p>
      )}
    </div>
  );
}