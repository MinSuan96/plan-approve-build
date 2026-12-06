"use client";

import CodeMirror from "@uiw/react-codemirror";
import { json } from "@codemirror/lang-json";
import { useTheme } from "next-themes";
import { useCallback, useEffect, useState } from "react";
import {
  DEFAULT_PIPELINE_CONFIG,
  NEW_CONFIG_TEMPLATE,
  validatePipelineConfig,
  type PipelineConfig,
} from "@/lib/pipeline";
import { storeDelete, storePut, storeSearch } from "@/lib/store";
import { useToast } from "@/components/toast";
import { StageFlow } from "@/components/stage-flow";
import { EmptyState } from "@/components/empty-state";
import { Spinner } from "@/components/spinner";
import { IconAlertTriangle, IconCheckCircle, IconInfo } from "@/components/icons";

const CONFIGS_NS = ["pipeline", "configs"]; // key: config name
const META_NS = ["pipeline", "meta"]; // key "default" -> {name}
const PINS_NS = ["pipeline", "pins"]; // key: thread_id -> {name, config?}
// Legacy (version-number era) namespaces — read for migration + old pins.
const VERSIONS_NS = ["pipeline", "versions"];

export default function PipelinePage() {
  const { toast } = useToast();
  const { resolvedTheme } = useTheme();
  const [configs, setConfigs] = useState<Record<string, PipelineConfig>>({});
  const [names, setNames] = useState<string[]>([]);
  const [defaultName, setDefaultName] = useState<string | null>(null);
  const [legacyKeys, setLegacyKeys] = useState<string[]>([]);
  // The config open in the editor; null means "new config" (unsaved draft).
  const [editingName, setEditingName] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const [validation, setValidation] = useState<{ ok: boolean; errors: string[] } | null>(
    null,
  );
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);

  const load = useCallback(
    async (prefer?: string | null) => {
      try {
        const [configItems, metaItems, legacyItems] = await Promise.all([
          storeSearch(CONFIGS_NS, 300),
          storeSearch(META_NS, 50),
          storeSearch(VERSIONS_NS, 300),
        ]);

        const cfgMap: Record<string, PipelineConfig> = {};
        for (const item of configItems) {
          cfgMap[String(item.key)] = item.value as PipelineConfig;
        }
        const sorted = Object.keys(cfgMap).sort();
        const def = (metaItems.find((i) => i.key === "default")?.value as
          | { name?: string }
          | undefined)?.name;
        const defName = def && cfgMap[def] ? def : null;

        setConfigs(cfgMap);
        setNames(sorted);
        setDefaultName(defName);
        setLegacyKeys(legacyItems.map((i) => String(i.key)).sort());

        // Open the preferred config (just-saved, else default, else first).
        const target =
          (prefer && cfgMap[prefer] ? prefer : null) ?? defName ?? sorted[0] ?? null;
        setEditingName(target);
        setDraft(target ? JSON.stringify(cfgMap[target], null, 2) : "");
        setConfirmDelete(false);
      } catch (e) {
        toast({
          variant: "error",
          title: "Failed to load pipeline configs",
          description: String(e),
        });
      } finally {
        setLoading(false);
      }
    },
    [toast],
  );

  useEffect(() => {
    load();
  }, [load]);

  function validateDraft() {
    let parsed: unknown;
    try {
      parsed = JSON.parse(draft);
    } catch (e) {
      setValidation({ ok: false, errors: [`Invalid JSON: ${e}`] });
      return null;
    }
    const result = validatePipelineConfig(parsed);
    setValidation(result);
    return result.ok ? (parsed as PipelineConfig) : null;
  }

  function selectConfig(name: string) {
    setEditingName(name);
    setDraft(JSON.stringify(configs[name], null, 2));
    setValidation(null);
    setConfirmDelete(false);
  }

  function startNewConfig() {
    setEditingName(null);
    setDraft(JSON.stringify(NEW_CONFIG_TEMPLATE, null, 2));
    setValidation(null);
    setConfirmDelete(false);
  }

  async function save() {
    const parsed = validateDraft();
    if (!parsed) {
      toast({
        variant: "error",
        title: "Config is not valid",
        description: "Fix the listed errors before saving.",
      });
      return;
    }
    setBusy(true);
    try {
      const isNew = !(parsed.name in configs);
      // Saving writes under the draft's name: existing name overwrites in
      // place, a different name creates a new config (the old one stays).
      await storePut(CONFIGS_NS, parsed.name, parsed);
      toast({
        variant: "success",
        title: isNew ? `Created "${parsed.name}"` : `Saved "${parsed.name}"`,
        description: isNew
          ? "Pick it on the new-issue page, or make it the default."
          : "Threads already running keep their pinned snapshot.",
      });
      setValidation(null);
      await load(parsed.name);
    } catch (e) {
      toast({ variant: "error", title: "Save failed", description: String(e) });
    } finally {
      setBusy(false);
    }
  }

  async function setDefault(name: string) {
    setBusy(true);
    try {
      await storePut(META_NS, "default", { name });
      toast({
        variant: "success",
        title: `Default is now "${name}"`,
        description: "Issues that don't pick a config will use it.",
      });
      await load();
    } catch (e) {
      toast({ variant: "error", title: "Failed to set default", description: String(e) });
    } finally {
      setBusy(false);
    }
  }

  /**
   * Permanently delete a named config. Guardrails:
   * - the default config cannot be deleted (set another config as default
   *   first);
   * - configs pinned by live threads cannot be deleted (their resumes would
   *   fall back to a different graph mid-flight). Legacy pins ({version: n})
   *   match a config named v{n} from the migration.
   */
  async function deleteConfig(name: string) {
    if (name === defaultName) {
      toast({
        variant: "error",
        title: `Cannot delete "${name}"`,
        description: "This is the default config — set another config as default first.",
      });
      return;
    }
    try {
      const pins = await storeSearch(PINS_NS, 500);
      const tRes = await fetch("/api/aegra/threads/search", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ metadata: { graph: "pipeline" }, limit: 200 }),
      });
      const threads: { thread_id: string }[] = tRes.ok ? await tRes.json() : [];
      const liveIds = new Set(threads.map((t) => t.thread_id));
      const legacyN = /^v(\d+)$/.exec(name)?.[1];
      const pinned = pins.filter((p) => {
        if (!liveIds.has(String(p.key))) return false;
        const v = p.value as { name?: string; version?: number } | undefined;
        if (v?.name === name) return true;
        return legacyN != null && v?.version === Number(legacyN);
      });
      if (pinned.length > 0) {
        toast({
          variant: "error",
          title: `Cannot delete "${name}"`,
          description: `${pinned.length} thread(s) are pinned to it — deleting would break their resumes.`,
        });
        return;
      }
      await storeDelete(CONFIGS_NS, name);
      toast({ variant: "success", title: `Deleted "${name}"` });
      setConfirmDelete(false);
      await load();
    } catch (e) {
      toast({ variant: "error", title: "Delete failed", description: String(e) });
    }
  }

  /**
   * One-shot migration from the version-number era: copy each legacy v{n}
   * into a named config "v{n}", repoint pins to name+snapshot (so future
   * runs use the named model and the delete guard is uniform), and point
   * "default" at the config that was latest. Legacy entries are kept as a
   * harmless backup; old pins keep resolving via the server's fallback.
   */
  async function migrateLegacy() {
    setBusy(true);
    try {
      const [legacyItems, metaItems, pinItems] = await Promise.all([
        storeSearch(VERSIONS_NS, 300),
        storeSearch(META_NS, 50),
        storeSearch(PINS_NS, 500),
      ]);

      const migrated: Record<string, PipelineConfig> = {};
      for (const item of legacyItems) {
        const key = String(item.key); // e.g. "v3" — matches the name pattern
        // Drop the legacy `version` field so the copy is a clean named config.
        const cfg: Record<string, unknown> = {
          ...(item.value as Record<string, unknown>),
          name: key,
        };
        delete cfg.version;
        migrated[key] = cfg as unknown as PipelineConfig;
        await storePut(CONFIGS_NS, key, cfg);
      }

      let repointed = 0;
      for (const pin of pinItems) {
        const v = pin.value as { name?: string; version?: number } | undefined;
        if (!v || v.name != null || v.version == null) continue;
        const cfg = migrated[`v${v.version}`];
        if (cfg) {
          await storePut(PINS_NS, String(pin.key), { name: `v${v.version}`, config: cfg });
          repointed += 1;
        }
      }

      const latest = (metaItems.find((i) => i.key === "latest")?.value as
        | { version?: number }
        | undefined)?.version;
      const nums = legacyItems
        .map((i) => Number.parseInt(String(i.key).replace(/^v/, ""), 10))
        .filter((n) => Number.isFinite(n));
      const defaultN = latest ?? (nums.length > 0 ? Math.max(...nums) : null);
      if (defaultN != null) {
        await storePut(META_NS, "default", { name: `v${defaultN}` });
      }

      toast({
        variant: "success",
        title: "Migrated legacy configs",
        description: `${Object.keys(migrated).length} config(s) copied, ${repointed} pin(s) repointed. Default: v${defaultN ?? "?"}.`,
      });
      await load(defaultN != null ? `v${defaultN}` : null);
    } catch (e) {
      toast({ variant: "error", title: "Migration failed", description: String(e) });
    } finally {
      setBusy(false);
    }
  }

  async function seedDefault() {
    setBusy(true);
    try {
      await storePut(CONFIGS_NS, "default", DEFAULT_PIPELINE_CONFIG);
      await storePut(META_NS, "default", { name: "default" });
      toast({
        variant: "success",
        title: "Seeded the store",
        description: 'Built-in pipeline saved as the "default" config.',
      });
      await load("default");
    } catch (e) {
      toast({ variant: "error", title: "Seed failed", description: String(e) });
    } finally {
      setBusy(false);
    }
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center gap-2 py-16 text-sm text-muted-foreground">
        <Spinner label="Loading pipeline" />
        Loading pipeline…
      </div>
    );
  }

  const storeEmpty = names.length === 0 && legacyKeys.length === 0;
  const needsMigration = names.length === 0 && legacyKeys.length > 0;

  // Live preview: parse the draft so new-config drafts preview too.
  let preview: PipelineConfig | null = null;
  try {
    const parsed = JSON.parse(draft);
    if (validatePipelineConfig(parsed).ok) preview = parsed as PipelineConfig;
  } catch {
    // invalid JSON — no preview
  }

  const isEditingDefault = editingName !== null && editingName === defaultName;
  const canDeleteEditing = editingName !== null && !isEditingDefault;

  return (
    <div className="mx-auto max-w-5xl space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-xl font-semibold tracking-tight">Pipeline</h1>
          <p className="text-sm text-muted-foreground">
            The pipeline is data: named configs, one default. Pick a config per issue —
            threads in flight keep their pinned snapshot.
          </p>
        </div>
        {defaultName !== null && (
          <span className="rounded-full bg-accent/15 px-3 py-1 text-sm font-medium text-accent">
            default: {defaultName}
          </span>
        )}
      </div>

      {storeEmpty && (
        <EmptyState
          title="The store is empty"
          description="Runs are using the built-in default pipeline. Seed the store to start editing."
          action={
            <button
              type="button"
              onClick={seedDefault}
              disabled={busy}
              className="rounded bg-accent px-3 py-1.5 text-sm font-medium text-accent-foreground disabled:opacity-60"
            >
              Seed default config
            </button>
          }
        />
      )}

      {needsMigration && (
        <section
          aria-label="Migration"
          className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-accent/40 bg-accent/10 px-4 py-3"
        >
          <div>
            <h2 className="text-sm font-medium text-foreground">
              Legacy versioned configs detected ({legacyKeys.join(", ")})
            </h2>
            <p className="text-sm text-muted-foreground">
              Migrate them to named configs. Existing threads keep their pinned config
              either way.
            </p>
          </div>
          <button
            type="button"
            onClick={migrateLegacy}
            disabled={busy}
            className="rounded bg-accent px-3 py-1.5 text-sm font-medium text-accent-foreground disabled:opacity-60"
          >
            {busy ? "Migrating…" : "Migrate to named configs"}
          </button>
        </section>
      )}

      {/* Config list */}
      {names.length > 0 && (
        <section
          aria-labelledby="configs-heading"
          className="rounded-lg border border-border bg-card p-4"
        >
          <div className="mb-2 flex items-center justify-between">
            <h2
              id="configs-heading"
              className="flex items-center gap-1.5 text-xs font-semibold text-muted-foreground"
            >
              <IconInfo size={13} />
              Configs — click to edit
            </h2>
            <button
              type="button"
              onClick={startNewConfig}
              className="rounded border border-border-strong px-2.5 py-1 text-xs text-muted-foreground hover:text-foreground"
            >
              New config
            </button>
          </div>
          <div className="flex flex-wrap gap-2">
            {names.map((name) => {
              const isDefault = name === defaultName;
              const isEditing = name === editingName;
              return (
                <button
                  key={name}
                  type="button"
                  onClick={() => selectConfig(name)}
                  aria-pressed={isEditing}
                  className={`rounded border px-2.5 py-1 font-mono text-xs ${
                    isEditing
                      ? "border-accent bg-accent/10 text-accent"
                      : "border-border-strong text-muted-foreground hover:text-foreground"
                  }`}
                  title={isDefault ? "default config — click to edit" : `Edit ${name}`}
                >
                  {name}
                  {isDefault && " (default)"}
                </button>
              );
            })}
          </div>
        </section>
      )}

      {/* Preview of the config being edited */}
      {preview && (
        <section
          aria-labelledby="preview-heading"
          className="rounded-lg border border-border bg-card p-4"
        >
          <h2
            id="preview-heading"
            className="mb-3 text-xs font-semibold text-muted-foreground"
          >
            Pipeline preview{editingName ? ` — ${editingName}` : " (new)"}
          </h2>
          <StageFlow config={preview} />
        </section>
      )}

      {/* Editor */}
      <section aria-labelledby="editor-heading" className="space-y-2">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 id="editor-heading" className="text-xs font-semibold text-muted-foreground">
            {editingName !== null ? `Editing: ${editingName}` : "New config"}
          </h2>
          <div className="flex flex-wrap items-center gap-2">
            {confirmDelete && editingName !== null ? (
              <>
                <span className="text-sm text-danger">
                  Delete {editingName} permanently?
                </span>
                <button
                  type="button"
                  onClick={() => setConfirmDelete(false)}
                  className="rounded border border-border-strong px-2.5 py-1 text-xs text-muted-foreground hover:text-foreground"
                >
                  Cancel
                </button>
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => void deleteConfig(editingName)}
                  className="rounded bg-danger px-2.5 py-1 text-xs font-medium text-danger-foreground disabled:opacity-60"
                >
                  {busy ? "Deleting…" : `Delete ${editingName}`}
                </button>
              </>
            ) : (
              <>
                {editingName !== null && !isEditingDefault && (
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => void setDefault(editingName)}
                    className="rounded border border-border-strong px-2.5 py-1 text-xs text-muted-foreground hover:text-foreground disabled:opacity-60"
                  >
                    Set as default
                  </button>
                )}
                {canDeleteEditing && (
                  <button
                    type="button"
                    onClick={() => setConfirmDelete(true)}
                    className="rounded border border-danger/50 px-2.5 py-1 text-xs font-medium text-danger hover:bg-danger/10"
                  >
                    Delete
                  </button>
                )}
                <button
                  type="button"
                  onClick={validateDraft}
                  className="rounded border border-border-strong px-2.5 py-1 text-xs text-muted-foreground hover:text-foreground"
                >
                  Validate
                </button>
                <button
                  type="button"
                  onClick={save}
                  disabled={busy || !draft.trim()}
                  className="flex items-center gap-1.5 rounded bg-accent px-2.5 py-1 text-xs font-medium text-accent-foreground disabled:opacity-60"
                >
                  {busy && <Spinner label="Saving" size="0.75rem" />}
                  {busy ? "Saving…" : editingName !== null ? "Save" : "Create config"}
                </button>
              </>
            )}
          </div>
        </div>
        <div className="overflow-hidden rounded-lg border border-border">
          <CodeMirror
            value={draft}
            height="320px"
            extensions={[json()]}
            onChange={setDraft}
            basicSetup={{ lineNumbers: true }}
            theme={resolvedTheme === "dark" ? "dark" : "light"}
          />
        </div>
        {validation && !validation.ok && (
          <ul
            role="alert"
            className="space-y-1 rounded-lg border border-danger/40 bg-danger/10 px-3 py-2 text-sm text-danger"
          >
            {validation.errors.map((err, i) => (
              <li key={i} className="flex items-center gap-1.5">
                <IconAlertTriangle size={13} />
                {err}
              </li>
            ))}
          </ul>
        )}
        {validation?.ok && (
          <p className="flex items-center gap-1.5 text-sm text-success">
            <IconCheckCircle size={14} />
            Config is valid.
          </p>
        )}
      </section>
    </div>
  );
}