"use client";

import CodeMirror from "@uiw/react-codemirror";
import { json } from "@codemirror/lang-json";
import { useTheme } from "next-themes";
import { useCallback, useEffect, useState } from "react";
import {
  DEFAULT_PIPELINE_CONFIG,
  validatePipelineConfig,
  type PipelineConfig,
} from "@/lib/pipeline";
import { storeDelete, storePut, storeSearch } from "@/lib/store";
import { useToast } from "@/components/toast";
import { VersionDialog } from "@/components/version-dialog";
import { StageFlow } from "@/components/stage-flow";
import { EmptyState } from "@/components/empty-state";
import { Spinner } from "@/components/spinner";
import { IconAlertTriangle, IconCheckCircle, IconInfo } from "@/components/icons";

const VERSIONS_NS = ["pipeline", "versions"];
const META_NS = ["pipeline", "meta"];
const PINS_NS = ["pipeline", "pins"];

export default function PipelinePage() {
  const { toast } = useToast();
  const { resolvedTheme } = useTheme();
  const [config, setConfig] = useState<PipelineConfig | null>(null);
  const [configs, setConfigs] = useState<Record<string, PipelineConfig>>({});
  const [versions, setVersions] = useState<string[]>([]);
  const [latestVersion, setLatestVersion] = useState<number | null>(null);
  const [draft, setDraft] = useState<string>("");
  const [validation, setValidation] = useState<{ ok: boolean; errors: string[] } | null>(null);
  const [busy, setBusy] = useState(false);
  const [storeEmpty, setStoreEmpty] = useState(false);
  const [loading, setLoading] = useState(true);
  const [previewTarget, setPreviewTarget] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const metaItems = await storeSearch(META_NS);
      const latest = metaItems.find((i) => i.key === "latest")?.value as
        | { version?: number }
        | undefined;

      const versionItems = await storeSearch(VERSIONS_NS);
      const cfgMap: Record<string, PipelineConfig> = {};
      for (const item of versionItems) {
        cfgMap[String(item.key)] = item.value as PipelineConfig;
      }
      setConfigs(cfgMap);
      const nums = versionItems
        .map((i) => Number.parseInt(String(i.key).replace(/^v/, ""), 10))
        .filter((n) => Number.isFinite(n))
        .sort((a, b) => a - b);
      setVersions(nums.map((n) => `v${n}`));

      const target = latest?.version ?? nums[nums.length - 1] ?? null;
      setLatestVersion(target);

      if (target === null) {
        setStoreEmpty(true);
        setConfig(null);
        setDraft(JSON.stringify(DEFAULT_PIPELINE_CONFIG, null, 2));
        return;
      }
      setStoreEmpty(false);

      const item = versionItems.find((i) => i.key === `v${target}`);
      if (item) {
        const cfg = item.value as PipelineConfig;
        setConfig(cfg);
        setDraft(JSON.stringify(cfg, null, 2));
      }
    } catch (e) {
      toast({
        variant: "error",
        title: "Failed to load pipeline config",
        description: String(e),
      });
    } finally {
      setLoading(false);
    }
  }, [toast]);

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
      // Next version = one above the highest of (stored versions, latest
      // pointer, parsed.version) — append-only, never reuses a number.
      const maxExisting = versions.reduce((m, v) => Math.max(m, Number.parseInt(v.slice(1), 10)), 0);
      const version = Math.max(maxExisting, latestVersion ?? 0, parsed.version) + 1;

      await storePut(VERSIONS_NS, `v${version}`, { ...parsed, version });
      await storePut(META_NS, "latest", { version });
      toast({
        variant: "success",
        title: `Saved v${version}`,
        description: "New runs will use it. Existing threads keep their pinned version.",
      });
      setValidation(null);
      await load();
    } catch (e) {
      toast({ variant: "error", title: "Save failed", description: String(e) });
    } finally {
      setBusy(false);
    }
  }

  async function useVersion(v: string) {
    setBusy(true);
    try {
      const version = Number.parseInt(v.slice(1), 10);
      await storePut(META_NS, "latest", { version });
      toast({
        variant: "success",
        title: `Latest is now ${v}`,
        description: "New runs will use it.",
      });
      await load();
    } catch (e) {
      toast({ variant: "error", title: "Failed to switch version", description: String(e) });
    } finally {
      setBusy(false);
      setPreviewTarget(null);
    }
  }

  async function seedDefault() {
    setBusy(true);
    try {
      await storePut(VERSIONS_NS, "v1", DEFAULT_PIPELINE_CONFIG);
      await storePut(META_NS, "latest", { version: 1 });
      toast({
        variant: "success",
        title: "Seeded the store",
        description: "Default pipeline saved as v1.",
      });
      await load();
    } catch (e) {
      toast({ variant: "error", title: "Seed failed", description: String(e) });
    } finally {
      setBusy(false);
    }
  }

  /**
   * Permanently delete a stored config version. Guardrails:
   * - the latest version cannot be deleted (move latest elsewhere first);
   * - versions pinned by live threads cannot be deleted (their resumes would
   *   fall back to a different graph mid-flight).
   */
  async function deleteVersion(v: string) {
    const n = Number.parseInt(v.slice(1), 10);
    if (latestVersion === n) {
      toast({
        variant: "error",
        title: `Cannot delete ${v}`,
        description: "This is the latest version — move latest elsewhere first.",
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
      const pinned = pins.filter(
        (p) =>
          liveIds.has(String(p.key)) &&
          (p.value as { version?: number } | undefined)?.version === n,
      );
      if (pinned.length > 0) {
        toast({
          variant: "error",
          title: `Cannot delete ${v}`,
          description: `${pinned.length} thread(s) are pinned to it — deleting would break their resumes.`,
        });
        return;
      }
      await storeDelete(VERSIONS_NS, v);
      toast({ variant: "success", title: `Deleted ${v}` });
      setPreviewTarget(null);
      await load();
    } catch (e) {
      toast({ variant: "error", title: "Delete failed", description: String(e) });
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

  return (
    <div className="mx-auto max-w-5xl space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-xl font-semibold tracking-tight">Pipeline</h1>
          <p className="text-sm text-muted-foreground">
            The pipeline is data: edit the JSON config, save a new version, and new runs
            compile it. Threads in flight keep their pinned version.
          </p>
        </div>
        {latestVersion !== null && (
          <span className="rounded-full bg-accent/15 px-3 py-1 text-sm font-medium text-accent">
            latest: v{latestVersion}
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
              Seed default as v1
            </button>
          }
        />
      )}

      {/* Read-only compiled view — stage flow */}
      {config && (
        <section aria-labelledby="current-pipeline-heading" className="rounded-lg border border-border bg-card p-4">
          <h2 id="current-pipeline-heading" className="mb-3 text-xs font-semibold text-muted-foreground">
            Current pipeline (v{config.version})
          </h2>
          <StageFlow config={config} />
        </section>
      )}

      {/* Editor */}
      <section aria-labelledby="editor-heading" className="space-y-2">
        <div className="flex items-center justify-between">
          <h2 id="editor-heading" className="text-xs font-semibold text-muted-foreground">
            Config editor (JSON)
          </h2>
          <div className="flex gap-2">
            <button
              type="button"
              onClick={validateDraft}
              className="rounded border border-border-strong px-3 py-1 text-xs text-muted-foreground hover:text-foreground"
            >
              Validate
            </button>
            <button
              type="button"
              onClick={save}
              disabled={busy || !draft.trim()}
              className="flex items-center gap-1.5 rounded bg-accent px-3 py-1 text-xs font-medium text-accent-foreground disabled:opacity-60"
            >
              {busy && <Spinner label="Saving" size="0.75rem" />}
              {busy ? "Saving…" : "Save as new version"}
            </button>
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

      {/* Version history */}
      {versions.length > 0 && (
        <section aria-labelledby="versions-heading" className="rounded-lg border border-border bg-card p-4">
          <h2 id="versions-heading" className="mb-2 flex items-center gap-1.5 text-xs font-semibold text-muted-foreground">
            <IconInfo size={13} />
            Versions — click to inspect
          </h2>
          <div className="flex flex-wrap gap-2">
            {versions.map((v) => {
              const isLatest = v === `v${latestVersion}`;
              return (
                <button
                  key={v}
                  type="button"
                  onClick={() => setPreviewTarget(v)}
                  className={`rounded border px-2 py-1 font-mono text-xs ${
                    isLatest
                      ? "border-accent bg-accent/10 text-accent"
                      : "border-border-strong text-muted-foreground hover:text-foreground"
                  }`}
                  title={isLatest ? "current latest — click to inspect" : `Inspect ${v}`}
                >
                  {v}
                  {isLatest && " (latest)"}
                </button>
              );
            })}
          </div>
        </section>
      )}

      <VersionDialog
        version={previewTarget}
        config={previewTarget ? (configs[previewTarget] ?? null) : null}
        isLatest={previewTarget === `v${latestVersion}`}
        canDelete={previewTarget !== null && previewTarget !== `v${latestVersion}`}
        onDelete={() =>
          previewTarget ? deleteVersion(previewTarget) : Promise.resolve()
        }
        onMakeLatest={() => {
          if (previewTarget) void useVersion(previewTarget);
        }}
        onClose={() => setPreviewTarget(null)}
      />
    </div>
  );
}