"use client";

import CodeMirror from "@uiw/react-codemirror";
import { json } from "@codemirror/lang-json";
import { useTheme } from "next-themes";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useState } from "react";
import {
  DEFAULT_PIPELINE_CONFIG,
  NEW_CONFIG_TEMPLATE,
  validatePipelineConfig,
  type PipelineConfig,
  type StageConfig,
} from "@/lib/pipeline";
import { storeDelete, storePut, storeSearch } from "@/lib/store";
import { syncBaseConfig } from "@/lib/base-sync";
import { cleanupIssueWorktrees } from "@/lib/worktree-cleanup";
import { useToast } from "@/components/toast";
import { ConfirmDialog } from "@/components/confirm-dialog";
import { PipelineTopology } from "@/components/pipeline-topology";
import { NodeDrawer, type ModelOption } from "@/components/node-drawer";
import { EmptyState } from "@/components/empty-state";
import { Spinner } from "@/components/spinner";
import { IconAlertTriangle, IconCheckCircle, IconInfo } from "@/components/icons";

const CONFIGS_NS = ["pipeline", "configs"]; // key: config name
const META_NS = ["pipeline", "meta"]; // key "default" -> {name}; "models" -> the ordered auto-model list
const PINS_NS = ["pipeline", "pins"]; // key: thread_id -> {name, config?}
const SERVERS_NS = ["pipeline", "servers"]; // key: role -> ServerInfo (for the model list)
// Legacy (version-number era) namespaces — read for migration + old pins.
const VERSIONS_NS = ["pipeline", "versions"];

/** A unique stage id for a newly added node (node1, node2, ...). */
function nextNodeId(stages: StageConfig[]): string {
  const taken = new Set(stages.map((s) => s.id));
  let n = 1;
  while (taken.has(`node${n}`)) n += 1;
  return `node${n}`;
}

export default function PipelinePage() {
  const { toast } = useToast();
  const router = useRouter();
  const { resolvedTheme } = useTheme();
  const [configs, setConfigs] = useState<Record<string, PipelineConfig>>({});
  const [names, setNames] = useState<string[]>([]);
  const [defaultName, setDefaultName] = useState<string | null>(null);
  const [legacyKeys, setLegacyKeys] = useState<string[]>([]);
  // The config open in the editor; null means "new config" (unsaved draft).
  const [editingName, setEditingName] = useState<string | null>(null);
  // Draft as an object (topology edits mutate it); the JSON editor keeps its
  // own text and applies it back when valid.
  const [draft, setDraft] = useState<PipelineConfig | null>(null);
  const [mode, setMode] = useState<"topology" | "json">("topology");
  const [jsonText, setJsonText] = useState("");
  const [validation, setValidation] = useState<{ ok: boolean; errors: string[] } | null>(
    null,
  );
  const [drawerIndex, setDrawerIndex] = useState<number | null>(null);
  // Delete-config dialog: the config to delete + the threads pinned to it.
  // `live` threads (not done/cancelled) are terminated on confirm and listed
  // in the popup (clickable -> thread page): running/idle ones get CANCELLED,
  // ones paused at an interrupt get DELETED (their frozen run cannot be
  // finalized); finished pins are just unpinned and only counted.
  const [deleteDialog, setDeleteDialog] = useState<{
    name: string;
    live: { id: string; title: string }[];
    finishedCount: number;
  } | null>(null);
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  // Model list for the node drawer's model field (best-effort from the dev
  // server; free text works without it).
  const [models, setModels] = useState<ModelOption[]>([]);

  const load = useCallback(
    async (prefer?: string | null) => {
      try {
        const [initialItems, metaItems, legacyItems] = await Promise.all([
          storeSearch(CONFIGS_NS, 300),
          storeSearch(META_NS, 50),
          storeSearch(VERSIONS_NS, 300),
        ]);

        // The store's "base" may predate this build's pipeline default; the
        // sync rewrites its topology (keeping the user's node settings — see
        // lib/base-sync) so the page and NEW issues render/run the current
        // pipeline. Steady state: one signature compare, no write.
        const syncResult = await syncBaseConfig(initialItems);
        let configItems = initialItems;
        if (syncResult === "synced") {
          toast({
            variant: "success",
            title: "Base config updated",
            description:
              "The topology was refreshed to the current pipeline — your node settings were kept.",
          });
          configItems = await storeSearch(CONFIGS_NS, 300);
        } else if (syncResult === "error") {
          toast({
            variant: "error",
            title: "Base sync failed",
            description:
              "The stored base config could not be refreshed; it will retry on the next load.",
          });
        }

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
        setDraft(target ? cfgMap[target] : null);
        setJsonText(target ? JSON.stringify(cfgMap[target], null, 2) : "");
        setValidation(null);
        setDrawerIndex(null);
        setDeleteDialog(null);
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
    void load();
  }, [load]);

  // Best-effort model list from the dev server (for the drawer's model field).
  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const items = await storeSearch(SERVERS_NS, 10);
        const dev = items.find((i) => i.key === "dev");
        const v = (dev?.value ?? {}) as { url?: string; password?: string };
        if (!v.url || cancelled) return;
        const res = await fetch("/api/servers/models", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ url: v.url, password: v.password ?? "" }),
        });
        if (!res.ok || cancelled) return;
        const data = (await res.json()) as { models?: ModelOption[] };
        if (!cancelled) setModels(data.models ?? []);
      } catch {
        // free-text model input still works
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  // -- mode switching ---------------------------------------------------------

  function switchMode(next: "topology" | "json") {
    if (next === mode) return;
    if (next === "json") {
      setJsonText(draft ? JSON.stringify(draft, null, 2) : "");
      setMode("json");
      return;
    }
    // Back to topology: apply the JSON text when it parses and validates, so
    // edits made there are not silently dropped.
    try {
      const parsed = JSON.parse(jsonText);
      const result = validatePipelineConfig(parsed);
      setValidation(result);
      if (result.ok) setDraft(parsed as PipelineConfig);
    } catch {
      // invalid JSON: keep the last valid draft; the error is already shown
    }
    setMode("topology");
  }

  function onJsonChange(text: string) {
    setJsonText(text);
    try {
      const parsed = JSON.parse(text);
      const result = validatePipelineConfig(parsed);
      setValidation(result);
      if (result.ok) setDraft(parsed as PipelineConfig);
    } catch (e) {
      setValidation({ ok: false, errors: [`Invalid JSON: ${e}`] });
    }
  }

  // -- topology edits (mutate the draft object) ---------------------------------

  function mutateDraft(fn: (cfg: PipelineConfig) => PipelineConfig) {
    setDraft((d) => (d ? fn(d) : d));
    setValidation(null);
  }

  function onMove(index: number, dir: -1 | 1) {
    mutateDraft((cfg) => {
      const stages = [...cfg.stages];
      const target = index + dir;
      if (target < 0 || target >= stages.length) return cfg;
      [stages[index], stages[target]] = [stages[target], stages[index]];
      return { ...cfg, stages };
    });
  }

  function onRemove(index: number) {
    mutateDraft((cfg) => ({
      ...cfg,
      stages: cfg.stages.filter((_, i) => i !== index),
    }));
    setDrawerIndex(null);
  }

  function onAdd() {
    mutateDraft((cfg) => {
      const stages = [...cfg.stages];
      // Insert before a trailing 'escalated' node (it must stay last).
      const at = stages[stages.length - 1]?.kind === "escalated" ? stages.length - 1 : stages.length;
      stages.splice(at, 0, { id: nextNodeId(stages), kind: "plan" });
      return { ...cfg, stages };
    });
  }

  function onDrawerSave(stage: StageConfig) {
    if (drawerIndex == null) return;
    mutateDraft((cfg) => {
      const stages = [...cfg.stages];
      stages[drawerIndex] = stage;
      return { ...cfg, stages };
    });
    setDrawerIndex(null);
  }

  function onMaxRoundsChange(value: string) {
    mutateDraft((cfg) => {
      const n = Number(value);
      return { ...cfg, max_rounds: value.trim() !== "" && Number.isInteger(n) && n >= 1 ? n : undefined };
    });
  }

  /** The config name — ONE input for both flows: a new unsaved draft
   * (editingName === null — "Create config" stores it under this name) and
   * an existing config (editingName !== null — saving renames the config,
   * the store/default/pin repointing handled by save()). Topology mode
   * only: in JSON mode the name is edited inside the JSON (its source of
   * truth — re-serializing from an input would reformat the user's JSON). */
  function onNameChange(name: string) {
    mutateDraft((cfg) => ({ ...cfg, name }));
  }

  // -- save / validate -----------------------------------------------------------

  /** The config the Save/Validate buttons act on: the parsed JSON text in
   * JSON mode, the draft object in topology mode. */
  function currentConfig(): { config: PipelineConfig | null; errors: string[] } {
    if (mode === "json") {
      try {
        const parsed = JSON.parse(jsonText);
        const result = validatePipelineConfig(parsed);
        return { config: result.ok ? (parsed as PipelineConfig) : null, errors: result.errors };
      } catch (e) {
        return { config: null, errors: [`Invalid JSON: ${e}`] };
      }
    }
    if (!draft) return { config: null, errors: ["No config loaded"] };
    const result = validatePipelineConfig(draft);
    return { config: result.ok ? draft : null, errors: result.errors };
  }

  function validateDraft() {
    const { errors } = currentConfig();
    setValidation({ ok: errors.length === 0, errors });
  }

  async function save() {
    const { config, errors } = currentConfig();
    if (!config) {
      setValidation({ ok: false, errors });
      toast({
        variant: "error",
        title: "Config is not valid",
        description: "Fix the listed errors before saving.",
      });
      return;
    }
    const oldName = editingName; // null = new config (unsaved draft)
    const newName = config.name;
    if (newName === "base" && oldName !== "base") {
      toast({
        variant: "error",
        title: 'Cannot rename into "base"',
        description: "The base config is the read-only README baseline — duplicate it to customize.",
      });
      return;
    }
    // The name is the config's identity: an edited name renames the config
    // in place (below). Renaming into — or creating over — an existing
    // name is refused instead of clobbering the other config.
    if (newName !== oldName && newName in configs) {
      toast({
        variant: "error",
        title: `A config named "${newName}" already exists`,
        description: "Pick a different name, or delete that config first.",
      });
      return;
    }
    setBusy(true);
    try {
      const isRename = oldName !== null && oldName !== newName;
      await storePut(CONFIGS_NS, newName, config);
      if (isRename) {
        await storeDelete(CONFIGS_NS, oldName);
        // The default pointer is a name: follow the rename, or the server
        // would fall back to the built-in pipeline for new issues.
        if (defaultName === oldName) {
          await storePut(META_NS, "default", { name: newName });
        }
        // Pins follow too — label only. Each pin keeps its embedded config
        // snapshot, so running threads are unaffected; the delete dialog
        // finds them under the new name.
        const pins = await storeSearch(PINS_NS, 500);
        for (const pin of pins) {
          const v = pin.value as { name?: string; config?: PipelineConfig } | undefined;
          if (v?.name === oldName) {
            await storePut(PINS_NS, String(pin.key), { ...v, name: newName });
          }
        }
      }
      toast({
        variant: "success",
        title: isRename
          ? `Renamed "${oldName}" to "${newName}"`
          : oldName === null
            ? `Created "${newName}"`
            : `Saved "${newName}"`,
        description:
          oldName === null
            ? "Pick it on the new-issue page, or make it the default."
            : "Threads already running keep their pinned snapshot.",
      });
      setValidation(null);
      await load(newName);
    } catch (e) {
      toast({ variant: "error", title: "Save failed", description: String(e) });
    } finally {
      setBusy(false);
    }
  }

  function selectConfig(name: string) {
    setEditingName(name);
    setDraft(configs[name]);
    setJsonText(JSON.stringify(configs[name], null, 2));
    setValidation(null);
    setDrawerIndex(null);
    setDeleteDialog(null);
  }

  function startNewConfig() {
    setEditingName(null);
    setDraft(NEW_CONFIG_TEMPLATE);
    setJsonText(JSON.stringify(NEW_CONFIG_TEMPLATE, null, 2));
    setValidation(null);
    setDrawerIndex(null);
    setDeleteDialog(null);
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
   * Open the delete-config popup for `name`. Collects the threads pinned to
   * the config (pin value points at it; legacy {version: n} pins match a
   * config named v{n} from the migration) and splits them into LIVE (not
   * done/cancelled — these are terminated on confirm and listed in the
   * popup) and finished (just unpinned, counted only).
   */
  async function openDeleteDialog(name: string) {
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
      const legacyN = /^v(\d+)$/.exec(name)?.[1];
      const pinnedIds = pins
        .filter((p) => {
          const v = p.value as { name?: string; version?: number } | undefined;
          if (v?.name === name) return true;
          return legacyN != null && v?.version === Number(legacyN);
        })
        .map((p) => String(p.key));
      // Fetch each pinned thread's state to classify live vs finished and
      // grab the title for the popup list (best effort, in parallel).
      const states = await Promise.all(
        pinnedIds.map(async (id) => {
          try {
            const res = await fetch(`/api/aegra/threads/${id}/state`);
            if (!res.ok) return null;
            const st = (await res.json()) as { values?: Record<string, unknown> };
            const values = st.values ?? {};
            const status = values.status as string | undefined;
            const title =
              (values.title as string)?.trim() ||
              (values.issue as string)?.split("\n")[0]?.trim() ||
              id.slice(0, 8);
            return { id, status, title };
          } catch {
            return null;
          }
        }),
      );
      const live: { id: string; title: string }[] = [];
      let finishedCount = 0;
      for (const s of states) {
        if (!s) {
          // State unreadable (deleted thread?): treat as finished/unpin-only.
          finishedCount += 1;
          continue;
        }
        if (s.status === "done" || s.status === "cancelled") finishedCount += 1;
        else live.push({ id: s.id, title: s.title });
      }
      setDeleteDialog({ name, live, finishedCount });
    } catch (e) {
      toast({ variant: "error", title: "Could not check pins", description: String(e) });
    }
  }

  /**
   * Confirm the delete: every LIVE thread pinned to the config is terminated
   * (active run stopped, its worktrees deleted — the cancellation bypasses
   * the graph, which only cleans up at ITS terminal states): a running/idle
   * thread gets status "cancelled"; a thread paused at an interrupt is
   * DELETED instead, because its frozen run cannot be finalized — writing a
   * terminal state over it would leave the run at "interrupted" forever and
   * the thread in the busy/interrupted candidate sets, making every
   * state-fetch pass pay for it. ALL pinned threads are unpinned (a
   * finished/cancelled issue should never stay pinned to a config), then the
   * config is removed.
   */
  async function performDelete() {
    const target = deleteDialog;
    if (!target) return;
    const { name, live } = target;
    setDeleteDialog(null);
    setBusy(true);
    let cancelled = 0;
    let deleted = 0;
    let unpinned = 0;
    let cleanupFailed = 0;
    try {
      // Re-collect ALL pinned ids (finished ones were not listed in the
      // popup but still need unpinning).
      const pins = await storeSearch(PINS_NS, 500);
      const legacyN = /^v(\d+)$/.exec(name)?.[1];
      const pinnedIds = pins
        .filter((p) => {
          const v = p.value as { name?: string; version?: number } | undefined;
          if (v?.name === name) return true;
          return legacyN != null && v?.version === Number(legacyN);
        })
        .map((p) => String(p.key));
      const liveIds = new Set(live.map((t) => t.id));
      for (const threadId of pinnedIds) {
        try {
          if (liveIds.has(threadId)) {
            const runsRes = await fetch(`/api/aegra/threads/${threadId}/runs`);
            let frozen = false;
            if (runsRes.ok) {
              const runs = (await runsRes.json()) as { run_id: string; status: string }[];
              const active = runs.find((r) => r.status === "running" || r.status === "pending");
              if (active) {
                await fetch(`/api/aegra/threads/${threadId}/runs/${active.run_id}/cancel`, {
                  method: "POST",
                });
              }
              // A run paused at an interrupt is NOT finalized by the cancel
              // above (Aegra cancels running/pending runs only): writing the
              // terminal state over it would leave the run frozen at
              // "interrupted" forever — the thread would sit in Aegra's
              // busy/interrupted candidate sets and EVERY state-fetch pass
              // (/api/queue's active section, the worker's slot count, the
              // attention list) would keep paying for it. DELETE the thread
              // instead (the issue is terminated either way; the worker's
              // zombie sweep is the backstop for any other path).
              frozen = runs.some((r) => r.status === "interrupted");
            }
            // The issue's worktrees go with it (best effort — while the
            // thread state still names them; in the frozen branch that means
            // BEFORE the delete, which removes the state).
            try {
              const cleanup = await cleanupIssueWorktrees(threadId);
              if (cleanup && cleanup.failed.length > 0) {
                cleanupFailed += cleanup.failed.length;
              }
            } catch {
              cleanupFailed += 1;
            }
            if (frozen) {
              await fetch(`/api/aegra/threads/${threadId}`, { method: "DELETE" });
              deleted += 1;
            } else {
              // Terminal metadata (issue #35): EVERY writer of a terminal
              // status records when it happened — or the issue's "time taken"
              // silently disappears on that path (same invariant as the
              // escalation's cancel branch and the thread page's direct
              // close).
              await fetch(`/api/aegra/threads/${threadId}/state`, {
                method: "POST",
                headers: { "content-type": "application/json" },
                body: JSON.stringify({
                  values: {
                    status: "cancelled",
                    completed_at: new Date().toISOString(),
                  },
                }),
              });
              cancelled += 1;
            }
          }
          await storeDelete(PINS_NS, threadId);
          unpinned += 1;
        } catch {
          // best effort per thread — keep going
        }
      }
      await storeDelete(CONFIGS_NS, name);
      toast({
        variant: "success",
        title: `Deleted "${name}"`,
        description:
          unpinned > 0 || deleted > 0
            ? `${cancelled} thread(s) cancelled` +
              (deleted > 0
                ? `, ${deleted} deleted (a paused run cannot be finalized)`
                : "") +
              `, ${unpinned} unpinned.` +
              (cleanupFailed > 0
                ? ` ${cleanupFailed} worktree cleanup failure(s) — remove them manually.`
                : "")
            : undefined,
      });
      await load();
    } catch (e) {
      toast({ variant: "error", title: "Delete failed", description: String(e) });
    } finally {
      setBusy(false);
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

  /** Duplicate a config (how you customize the read-only baseline): creates
   * "<name>-copy" (or -copy-2, ...) as a new editable config. */
  async function duplicateConfig(name: string) {
    const src = configs[name];
    if (!src) return;
    setBusy(true);
    try {
      let copyName = `${name}-copy`;
      let n = 2;
      while (copyName in configs) {
        copyName = `${name}-copy-${n}`;
        n += 1;
      }
      await storePut(CONFIGS_NS, copyName, { ...src, name: copyName });
      toast({
        variant: "success",
        title: `Duplicated as "${copyName}"`,
        description: "The copy is fully editable; the base topology stays fixed.",
      });
      await load(copyName);
    } catch (e) {
      toast({ variant: "error", title: "Duplicate failed", description: String(e) });
    } finally {
      setBusy(false);
    }
  }

  async function seedDefault() {
    setBusy(true);
    try {
      await storePut(CONFIGS_NS, "base", DEFAULT_PIPELINE_CONFIG);
      await storePut(META_NS, "default", { name: "base" });
      toast({
        variant: "success",
        title: "Seeded the store",
        description:
          "Built-in pipeline saved as the base config — topology fixed, node settings editable.",
      });
      await load("base");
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

  const isEditingDefault = editingName !== null && editingName === defaultName;
  const canDeleteEditing = editingName !== null && !isEditingDefault;
  // The config named "base" IS the README pipeline: its TOPOLOGY is fixed
  // (no reorder/add/remove; the drawer's structure fields are locked) but
  // node settings are editable — duplicate it for full control. Deletion was
  // already guarded.
  const readOnly = editingName === "base";
  const drawerStage =
    drawerIndex != null && draft ? draft.stages[drawerIndex] ?? null : null;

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
                  title={
                    name === "base"
                      ? "base — fixed topology, editable node settings"
                      : isDefault
                        ? "default config — followed by new issues"
                        : `Edit ${name}`
                  }
                >
                  {name}
                  {isDefault && " (default)"}
                </button>
              );
            })}
          </div>
        </section>
      )}

      {/* Editor: topology (primary) + JSON (advanced) */}
      {draft && (
        <section aria-labelledby="editor-heading" className="space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            {/* The ONE config-name input — identical for a new unsaved draft
                (editingName === null: "Create config" stores it under this
                name) and an existing config (editingName !== null: editing
                it renames the config). The section keeps its accessible name
                via the label / heading id. JSON mode edits the name inside
                the JSON (its source of truth), so it keeps the static
                heading there. */}
            <div className="w-full sm:min-w-0 sm:flex-1">
              {mode === "topology" ? (
                <>
                  <label
                    id="editor-heading"
                    htmlFor="config-name"
                    className="mb-1 block text-xs font-semibold text-muted-foreground"
                  >
                    Config name
                  </label>
                  <input
                    id="config-name"
                    type="text"
                    value={draft.name}
                    onChange={(e) => onNameChange(e.target.value)}
                    disabled={readOnly}
                    placeholder="my-pipeline"
                    spellCheck={false}
                    aria-describedby="config-name-hint"
                    className="w-full rounded border border-border-strong bg-background px-2.5 py-2 font-mono text-sm focus:border-accent focus:outline-none disabled:opacity-60 sm:w-64"
                  />
                  <p
                    id="config-name-hint"
                    className="mt-1 text-xs text-muted-foreground/80"
                  >
                    The name is the config&apos;s identity — changing it on an
                    existing config renames it; threads in flight keep their
                    pinned snapshot.
                  </p>
                </>
              ) : (
                <h2
                  id="editor-heading"
                  className="text-xs font-semibold text-muted-foreground"
                >
                  {editingName !== null ? `Editing: ${editingName}` : "New config"}
                </h2>
              )}
            </div>
            <div className="flex flex-wrap items-center gap-2">
              {/* Mode toggle */}
              <div
                role="group"
                aria-label="Editor mode"
                className="flex overflow-hidden rounded border border-border-strong"
              >
                <button
                  type="button"
                  onClick={() => switchMode("topology")}
                  aria-pressed={mode === "topology"}
                  className={`px-2.5 py-1 text-xs ${
                    mode === "topology"
                      ? "bg-accent/15 font-medium text-accent"
                      : "text-muted-foreground hover:text-foreground"
                  }`}
                >
                  Topology
                </button>
                <button
                  type="button"
                  onClick={() => switchMode("json")}
                  aria-pressed={mode === "json"}
                  className={`px-2.5 py-1 text-xs ${
                    mode === "json"
                      ? "bg-accent/15 font-medium text-accent"
                      : "text-muted-foreground hover:text-foreground"
                  }`}
                >
                  Edit JSON
                </button>
              </div>
              {/* Config-level loop cap — editable even on base (it tunes
                  behavior, not topology). */}
              <label className="flex items-center gap-1.5 text-xs text-muted-foreground">
                Loop cap
                <input
                  type="number"
                  min={1}
                  value={draft.max_rounds ?? ""}
                  onChange={(e) => onMaxRoundsChange(e.target.value)}
                  placeholder="3"
                  title="Automatic retry rounds (verify red / review findings / test failures / merge conflicts) before escalation. Empty = 3."
                  className="w-14 rounded border border-border-strong bg-background px-1.5 py-1 text-xs focus:border-accent focus:outline-none"
                />
              </label>
            </div>
          </div>

          {mode === "topology" ? (
            <PipelineTopology
              config={draft}
              selectedId={drawerIndex != null ? draft.stages[drawerIndex]?.id ?? null : null}
              onSelect={(id) => {
                const idx = draft.stages.findIndex((s) => s.id === id);
                setDrawerIndex(idx >= 0 ? idx : null);
              }}
              onMove={onMove}
              onRemove={onRemove}
              onAdd={onAdd}
              readOnly={readOnly}
            />
          ) : (
            <div className="overflow-hidden rounded-lg border border-border">
              <CodeMirror
                value={jsonText}
                height="380px"
                extensions={[json()]}
                onChange={onJsonChange}
                basicSetup={{ lineNumbers: true }}
                theme={resolvedTheme === "dark" ? "dark" : "light"}
                readOnly={readOnly}
              />
            </div>
          )}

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

          {/* Actions — base keeps topology-locked, but node settings and the
              loop cap are editable, so it gets Validate + Save too. */}
          <div className="flex flex-wrap items-center justify-end gap-2">
            {readOnly && (
              <span className="me-auto text-xs text-muted-foreground">
                Base topology is fixed — node settings are editable. Duplicate for full
                control.
              </span>
            )}
            {!readOnly && editingName !== null && !isEditingDefault && (
              <button
                type="button"
                disabled={busy}
                onClick={() => void setDefault(editingName)}
                className="rounded border border-border-strong px-2.5 py-1 text-xs text-muted-foreground hover:text-foreground disabled:opacity-60"
              >
                Set as default
              </button>
            )}
            {!readOnly && canDeleteEditing && (
              <button
                type="button"
                disabled={busy}
                onClick={() => void openDeleteDialog(editingName)}
                className="rounded border border-danger/50 px-2.5 py-1 text-xs font-medium text-danger hover:bg-danger/10 disabled:opacity-60"
              >
                Delete
              </button>
            )}
            {readOnly && (
              <button
                type="button"
                disabled={busy}
                onClick={() => void duplicateConfig("base")}
                className="rounded border border-border-strong px-2.5 py-1 text-xs text-muted-foreground hover:text-foreground disabled:opacity-60"
              >
                Duplicate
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
              onClick={() => void save()}
              disabled={busy}
              className="flex items-center gap-1.5 rounded bg-accent px-2.5 py-1 text-xs font-medium text-accent-foreground disabled:opacity-60"
            >
              {busy && <Spinner label="Saving" size="0.75rem" />}
              {busy ? "Saving…" : editingName !== null ? "Save" : "Create config"}
            </button>
          </div>
        </section>
      )}

      {/* Node settings drawer */}
      {drawerStage && (
        <NodeDrawer
          key={drawerIndex}
          stage={drawerStage}
          models={models}
          lockStructure={readOnly}
          onSave={onDrawerSave}
          onClose={() => setDrawerIndex(null)}
        />
      )}

      {/* Delete-config confirmation: lists the LIVE threads pinned to the
          config (these get terminated — the paused ones are DELETED, their
          frozen run cannot be finalized); click one to open its thread page.
          Finished/cancelled pins are not listed (nothing to terminate). */}
      <ConfirmDialog
        open={deleteDialog !== null}
        destructive
        title={deleteDialog ? `Delete "${deleteDialog.name}"?` : ""}
        description={
          deleteDialog
            ? deleteDialog.live.length > 0
              ? `Deleting this pipeline cancels the ${deleteDialog.live.length} thread(s) below (they are unpinned too). Threads paused at a gate or escalation are deleted instead — their frozen run cannot be cancelled.`
              : deleteDialog.finishedCount > 0
                ? `No active threads will be cancelled — ${deleteDialog.finishedCount} finished thread(s) pinned to it will just be unpinned.`
                : "This config is not pinned by any threads."
            : undefined
        }
        confirmLabel={
          deleteDialog && deleteDialog.live.length > 0
            ? `Delete and cancel ${deleteDialog.live.length}`
            : "Delete"
        }
        onConfirm={() => void performDelete()}
        onClose={() => setDeleteDialog(null)}
      >
        {deleteDialog && deleteDialog.live.length > 0 && (
          <ul className="mt-3 max-h-64 space-y-1 overflow-y-auto">
            {deleteDialog.live.map((t) => (
              <li key={t.id}>
                <button
                  type="button"
                  onClick={() => router.push(`/issues/${t.id}`)}
                  className="block w-full truncate rounded border border-border-strong px-2.5 py-1.5 text-left text-sm hover:border-accent hover:text-foreground"
                  title={t.id}
                >
                  {t.title}
                </button>
              </li>
            ))}
          </ul>
        )}
      </ConfirmDialog>
    </div>
  );
}
