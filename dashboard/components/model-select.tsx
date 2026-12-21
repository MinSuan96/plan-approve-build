"use client";

import { useEffect, useState } from "react";
import { storeSearch } from "@/lib/store";

const META_NS = ["pipeline", "meta"];

/** The sentinel value a stage's model carries to ask the SYSTEM to pick:
 * the backend resolves it from the Settings priority list (an in-use probe
 * on the stage's server, then an availability probe on the idle candidates —
 * see src/plan_approve_build/opencode/auto_model.py). */
export const AUTO_MODEL = "auto";

/**
 * The curated model list, read from the store (pipeline/meta -> models).
 *
 * Settings owns the list — it is the ONLY page that calls the dev server's
 * model API. The thread pages (gate + escalation cards) and the new-issue
 * page read this selection and make no model API calls of their own,
 * mirroring the repo picker.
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
        // current config — curate some in Settings -> Auto model priority.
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
   * it never appears twice. Unset -> the default option is empty (nothing
   * selected) and the curated list is shown as-is. "auto" is shown as-is (the
   * system picks from the Settings priority list) and the extra "Auto"
   * option is skipped (the default option already represents it). */
  currentModel?: string;
  /** Suffix for the default option: "current" (thread pages — the model this
   * issue runs on). */
  suffix?: "current";
  /** Override the select's classes (e.g. the create-issue page matches its
   * other fields: rounded-lg / bg-card / text-sm). Defaults to the compact
   * card styling used by the gate/escalation pickers. */
  selectClassName?: string;
  /** Suppress the built-in "No other models curated" hint. The create-issue
   * page renders its OWN warning under the picker in that state (issue #34 —
   * "no model selected" copy); the gate/escalation cards keep the hint. */
  hideEmptyHint?: boolean;
  /** Programmatic accessible name for callers without a visible ``<label>``
   * (the warning banner's compact control row). Callers with a visible label
   * should keep using ``id`` + ``htmlFor`` instead. */
  ariaLabel?: string;
}

const DEFAULT_SELECT_CLASS =
  "w-full rounded border border-border-strong bg-background px-2.5 py-1.5 font-mono text-xs focus:border-accent focus:outline-none disabled:opacity-60";

/**
 * Model picker: the model currently in effect (``currentModel``, value "")
 * plus the models curated in Settings (a plain store read — no API call). The
 * current model is filtered out of the curated list (the default option already
 * represents it). An empty curated list offers only the default, with a hint
 * to curate in Settings (``hideEmptyHint`` suppresses it — the create-issue
 * page renders its own warning there, issue #34).
 *
 * The "Auto — system picks" option (value ``AUTO_MODEL``) is offered ONLY
 * when a priority list is curated (an empty list would make "auto" resolve
 * to the server default — the option would promise a choice that isn't
 * there), and skipped when the current model IS "auto" (no duplicate).
 *
 * The component itself never selects a default: the caller owns ``value``.
 * The create-issue page (issue #34) lifts its default selection to
 * ``AUTO_MODEL`` once the curated list loads; the gate/escalation cards keep
 * the "" default (= no override — the issue's current model).
 */
export function CuratedModelSelect({
  id,
  value,
  onChange,
  disabled,
  currentModel,
  suffix = "current",
  selectClassName,
  hideEmptyHint,
  ariaLabel,
}: CuratedModelSelectProps) {
  const { models, loaded } = useCuratedModels();
  const curated = currentModel ? models.filter((m) => m !== currentModel) : models;
  const showAuto = models.length > 0 && currentModel !== AUTO_MODEL;
  return (
    <div>
      <select
        id={id}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        disabled={disabled}
        aria-label={ariaLabel}
        className={selectClassName ?? DEFAULT_SELECT_CLASS}
      >
        <option value="">
          {loaded
            ? currentModel
              ? `${currentModel} (${suffix})`
              : ""
            : "Loading…"}
        </option>
        {showAuto && <option value={AUTO_MODEL}>Auto — system picks</option>}
        {curated.map((m) => (
          <option key={m} value={m}>
            {m}
          </option>
        ))}
      </select>
      {loaded && !hideEmptyHint && curated.length === 0 && (
        <p className="mt-1 text-xs text-muted-foreground">
          No other models curated — pick some in Settings → Auto model priority.
        </p>
      )}
    </div>
  );
}