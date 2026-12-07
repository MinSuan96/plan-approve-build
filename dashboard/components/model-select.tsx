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
  /** Label for the empty ("no override") option. Defaults to "Keep current
   * config" (thread pages); the create-issue page passes the model currently
   * in use instead. */
  defaultLabel?: string;
}

/**
 * Model picker: the model currently in effect (``defaultLabel``, value "")
 * plus the models curated in Settings (a plain store read — no API call). An
 * empty curated list offers only the default, with a hint to curate in
 * Settings.
 */
export function CuratedModelSelect({
  id,
  value,
  onChange,
  disabled,
  defaultLabel,
}: CuratedModelSelectProps) {
  const { models, loaded } = useCuratedModels();
  return (
    <div>
      <select
        id={id}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        disabled={disabled}
        className="w-full rounded border border-border-strong bg-background px-2.5 py-1.5 font-mono text-xs focus:border-accent focus:outline-none disabled:opacity-60"
      >
        <option value="">{loaded ? (defaultLabel ?? "Keep current config") : "Loading…"}</option>
        {models.map((m) => (
          <option key={m} value={m}>
            {m}
          </option>
        ))}
      </select>
      {loaded && models.length === 0 && (
        <p className="mt-1 text-xs text-muted-foreground">
          No models curated yet — pick some in Settings → Issue model picker.
        </p>
      )}
    </div>
  );
}