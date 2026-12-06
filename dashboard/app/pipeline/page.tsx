"use client";

import CodeMirror from "@uiw/react-codemirror";
import { json } from "@codemirror/lang-json";
import { useCallback, useEffect, useState } from "react";
import {
  DEFAULT_PIPELINE_CONFIG,
  PLACEHOLDER_KINDS,
  validatePipelineConfig,
  type PipelineConfig,
} from "@/lib/pipeline";
import { storePut, storeSearch } from "@/lib/store";

const VERSIONS_NS = ["pipeline", "versions"];
const META_NS = ["pipeline", "meta"];

const KIND_STYLES: Record<string, string> = {
  plan: "bg-accent/15 text-accent",
  implement: "bg-muted text-muted-foreground",
  verify: "bg-muted text-muted-foreground",
  review: "bg-muted text-muted-foreground",
  test: "bg-muted text-muted-foreground",
  gate: "bg-warning/15 text-warning",
  escalated: "bg-danger/15 text-danger",
};

export default function PipelinePage() {
  const [config, setConfig] = useState<PipelineConfig | null>(null);
  const [versions, setVersions] = useState<string[]>([]);
  const [latestVersion, setLatestVersion] = useState<number | null>(null);
  const [draft, setDraft] = useState<string>("");
  const [validation, setValidation] = useState<{ ok: boolean; errors: string[] } | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [storeEmpty, setStoreEmpty] = useState(false);

  const load = useCallback(async () => {
    try {
      const metaItems = await storeSearch(META_NS);
      const latest = metaItems.find((i) => i.key === "latest")?.value as
        | { version?: number }
        | undefined;

      const versionItems = await storeSearch(VERSIONS_NS);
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
      setMessage(`Failed to load pipeline config: ${e}`);
    }
  }, []);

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
    if (!parsed) return;
    setBusy(true);
    setMessage(null);
    try {
      // Next version = one above the highest of (stored versions, latest pointer,
      // parsed.version) — append-only, never reuses a number.
      const maxExisting = versions.reduce((m, v) => Math.max(m, Number.parseInt(v.slice(1), 10)), 0);
      const version = Math.max(maxExisting, latestVersion ?? 0, parsed.version) + 1;

      await storePut(VERSIONS_NS, `v${version}`, { ...parsed, version });
      await storePut(META_NS, "latest", { version });
      setMessage(`Saved v${version} — new runs will use it. Existing threads keep their pinned version.`);
      await load();
    } catch (e) {
      setMessage(`Save failed: ${e}`);
    } finally {
      setBusy(false);
    }
  }

  async function useVersion(v: string) {
    setBusy(true);
    setMessage(null);
    try {
      const version = Number.parseInt(v.slice(1), 10);
      await storePut(META_NS, "latest", { version });
      setMessage(`Latest is now ${v}. New runs will use it.`);
      await load();
    } catch (e) {
      setMessage(`Failed: ${e}`);
    } finally {
      setBusy(false);
    }
  }

  async function seedDefault() {
    setBusy(true);
    try {
      await storePut(VERSIONS_NS, "v1", DEFAULT_PIPELINE_CONFIG);
      await storePut(META_NS, "latest", { version: 1 });
      setMessage("Seeded the store with the default pipeline (v1).");
      await load();
    } catch (e) {
      setMessage(`Seed failed: ${e}`);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-6">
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

      {message && (
        <p className="rounded border border-border bg-muted px-3 py-2 text-sm">{message}</p>
      )}

      {storeEmpty && (
        <div className="rounded-lg border border-border bg-card p-4">
          <p className="mb-2 text-sm text-muted-foreground">
            The store is empty — runs are using the built-in default pipeline. Seed it to
            start editing:
          </p>
          <button
            onClick={seedDefault}
            disabled={busy}
            className="rounded bg-accent px-3 py-1.5 text-sm font-medium text-accent-foreground disabled:opacity-50"
          >
            Seed default as v1
          </button>
        </div>
      )}

      {/* Read-only compiled view */}
      {config && (
        <section className="rounded-lg border border-border bg-card p-4">
          <h2 className="mb-2 text-xs font-semibold text-muted-foreground">
            Current pipeline (v{config.version})
          </h2>
          <ol className="space-y-1.5">
            {config.stages.map((stage, i) => (
              <li key={stage.id} className="flex items-center gap-2 text-sm">
                <span className="font-mono text-xs text-muted-foreground">{i + 1}.</span>
                <span className="font-medium">{stage.id}</span>
                <span className={`rounded-full px-2 py-0.5 text-xs font-medium ${KIND_STYLES[stage.kind] ?? ""}`}>
                  {stage.kind}
                  {PLACEHOLDER_KINDS.includes(stage.kind) && " (placeholder)"}
                </span>
                {stage.gate && (
                  <span className="text-xs text-muted-foreground">
                    round cap {stage.gate.round_cap ?? 3}
                    {stage.gate.note_required === false && ", note optional"}
                  </span>
                )}
              </li>
            ))}
          </ol>
        </section>
      )}

      {/* Editor */}
      <section className="space-y-2">
        <div className="flex items-center justify-between">
          <h2 className="text-xs font-semibold text-muted-foreground">Config editor (JSON)</h2>
          <div className="flex gap-2">
            <button
              onClick={validateDraft}
              className="rounded border border-border px-3 py-1 text-xs text-muted-foreground hover:text-foreground"
            >
              Validate
            </button>
            <button
              onClick={save}
              disabled={busy || !draft.trim()}
              className="rounded bg-accent px-3 py-1 text-xs font-medium text-accent-foreground disabled:opacity-50"
            >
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
          />
        </div>
        {validation && !validation.ok && (
          <ul className="rounded border border-danger/40 bg-danger/10 px-3 py-2 text-sm text-danger">
            {validation.errors.map((err, i) => (
              <li key={i}>• {err}</li>
            ))}
          </ul>
        )}
        {validation?.ok && (
          <p className="text-sm text-success">Config is valid.</p>
        )}
      </section>

      {/* Version history */}
      {versions.length > 0 && (
        <section className="rounded-lg border border-border bg-card p-4">
          <h2 className="mb-2 text-xs font-semibold text-muted-foreground">Versions</h2>
          <div className="flex flex-wrap gap-2">
            {versions.map((v) => (
              <button
                key={v}
                onClick={() => useVersion(v)}
                disabled={busy || v === `v${latestVersion}`}
                className={`rounded border px-2 py-1 font-mono text-xs ${
                  v === `v${latestVersion}`
                    ? "border-accent bg-accent/10 text-accent"
                    : "border-border text-muted-foreground hover:text-foreground"
                }`}
                title={v === `v${latestVersion}` ? "current latest" : "make this latest"}
              >
                {v}
                {v === `v${latestVersion}` && " (latest)"}
              </button>
            ))}
          </div>
        </section>
      )}
    </div>
  );
}