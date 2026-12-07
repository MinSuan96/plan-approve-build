"use client";

import { useCallback, useEffect, useState } from "react";
import { storePut, storeSearch } from "@/lib/store";
import { useToast } from "@/components/toast";
import { Spinner } from "@/components/spinner";
import {
  IconAlertTriangle,
  IconCheckCircle,
  IconEye,
  IconEyeOff,
  IconInfo,
  IconXCircle,
} from "@/components/icons";

const SERVERS_NS = ["pipeline", "servers"]; // key: role -> ServerInfo
const GITHUB_NS = ["pipeline", "github"]; // key "config" -> {owner, repo, token}
const META_NS = ["pipeline", "meta"]; // key "default_model" -> "provider/model-id"

type Role = "dev" | "test" | "production";

const ROLES: { role: Role; label: string; stages: string }[] = [
  { role: "dev", label: "Dev server", stages: "plan · implement · verify · review · pr" },
  { role: "test", label: "Testing server", stages: "test (boots the branch for manual testing)" },
  { role: "production", label: "Production server", stages: "deploy" },
];

interface ServerForm {
  url: string;
  password: string;
  repo_directory: string;
  base_branch: string;
}

const EMPTY_SERVER: ServerForm = {
  url: "",
  password: "",
  repo_directory: "",
  base_branch: "",
};

type TestResult = { ok: true; text: string } | { ok: false; error: string } | null;

/** Masked text input with a show/hide toggle (native password input + eye). */
function SecretInput({
  value,
  onChange,
  placeholder,
  id,
}: {
  value: string;
  onChange: (v: string) => void;
  placeholder?: string;
  id: string;
}) {
  const [show, setShow] = useState(false);
  return (
    <div className="relative">
      <input
        id={id}
        type={show ? "text" : "password"}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder}
        autoComplete="off"
        spellCheck={false}
        className="w-full rounded border border-border-strong bg-background px-2.5 py-1.5 pr-9 font-mono text-sm focus:border-accent focus:outline-none"
      />
      <button
        type="button"
        onClick={() => setShow((s) => !s)}
        aria-label={show ? "Hide password" : "Show password"}
        aria-pressed={show}
        className="absolute right-2 top-1/2 -translate-y-1/2 text-muted-foreground hover:text-foreground"
      >
        {show ? <IconEyeOff size={15} /> : <IconEye size={15} />}
      </button>
    </div>
  );
}

function TextInput({
  value,
  onChange,
  placeholder,
  id,
  mono = false,
}: {
  value: string;
  onChange: (v: string) => void;
  placeholder?: string;
  id: string;
  mono?: boolean;
}) {
  return (
    <input
      id={id}
      type="text"
      value={value}
      onChange={(e) => onChange(e.target.value)}
      placeholder={placeholder}
      autoComplete="off"
      spellCheck={false}
      className={`w-full rounded border border-border-strong bg-background px-2.5 py-1.5 text-sm focus:border-accent focus:outline-none ${
        mono ? "font-mono" : ""
      }`}
    />
  );
}

function Field({
  label,
  htmlFor,
  hint,
  children,
}: {
  label: string;
  htmlFor: string;
  hint?: string;
  children: React.ReactNode;
}) {
  return (
    <div className="space-y-1">
      <label htmlFor={htmlFor} className="block text-xs font-medium text-muted-foreground">
        {label}
      </label>
      {children}
      {hint && <p className="text-xs text-muted-foreground/80">{hint}</p>}
    </div>
  );
}

function TestBadge({ result }: { result: TestResult }) {
  if (!result) return null;
  return result.ok ? (
    <p className="flex items-center gap-1.5 text-sm text-success" role="status">
      <IconCheckCircle size={14} />
      {result.text}
    </p>
  ) : (
    <p className="flex items-center gap-1.5 text-sm text-danger" role="status">
      <IconXCircle size={14} />
      {result.error}
    </p>
  );
}

export default function SettingsPage() {
  const { toast } = useToast();
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);

  // Servers
  const [servers, setServers] = useState<Record<Role, ServerForm>>({
    dev: EMPTY_SERVER,
    test: EMPTY_SERVER,
    production: EMPTY_SERVER,
  });
  const [configured, setConfigured] = useState<Record<Role, boolean>>({
    dev: false,
    test: false,
    production: false,
  });
  const [serverTests, setServerTests] = useState<Record<Role, TestResult>>({
    dev: null,
    test: null,
    production: null,
  });

  // GitHub
  const [gh, setGh] = useState({ owner: "", repo: "", token: "" });
  const [ghConfigured, setGhConfigured] = useState(false);
  const [ghTest, setGhTest] = useState<TestResult>(null);

  // Default model + default timeout
  const [defaultModel, setDefaultModel] = useState("");
  const [defaultTimeout, setDefaultTimeout] = useState("");
  const [models, setModels] = useState<{ providerID: string; id: string; name?: string }[]>([]);
  const [modelsLoading, setModelsLoading] = useState(false);
  const [modelsError, setModelsError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const [serverItems, ghItems, metaItems] = await Promise.all([
        storeSearch(SERVERS_NS, 10),
        storeSearch(GITHUB_NS, 5),
        storeSearch(META_NS, 50),
      ]);
      const nextServers: Record<Role, ServerForm> = {
        dev: EMPTY_SERVER,
        test: EMPTY_SERVER,
        production: EMPTY_SERVER,
      };
      const nextConfigured: Record<Role, boolean> = {
        dev: false,
        test: false,
        production: false,
      };
      for (const item of serverItems) {
        const role = String(item.key) as Role;
        const v = (item.value ?? {}) as Record<string, unknown>;
        if (!(role in nextServers)) continue;
        nextServers[role] = {
          url: typeof v.url === "string" ? v.url : "",
          password: typeof v.password === "string" ? v.password : "",
          repo_directory: typeof v.repo_directory === "string" ? v.repo_directory : "",
          base_branch: typeof v.base_branch === "string" ? v.base_branch : "",
        };
        nextConfigured[role] = Boolean(v.url);
      }
      setServers(nextServers);
      setConfigured(nextConfigured);

      const ghItem = ghItems.find((i) => i.key === "config");
      const ghv = (ghItem?.value ?? {}) as Record<string, unknown>;
      setGh({
        owner: typeof ghv.owner === "string" ? ghv.owner : "",
        repo: typeof ghv.repo === "string" ? ghv.repo : "",
        token: typeof ghv.token === "string" ? ghv.token : "",
      });
      setGhConfigured(Boolean(ghv.owner && ghv.repo && ghv.token));

      const metaItem = metaItems.find((i) => i.key === "default_model");
      const mv = metaItem?.value as { model?: string } | undefined;
      setDefaultModel(typeof mv?.model === "string" ? mv.model : "");
      const timeoutItem = metaItems.find((i) => i.key === "default_timeout");
      const tv = timeoutItem?.value as { seconds?: number } | undefined;
      setDefaultTimeout(
        typeof tv?.seconds === "number" && tv.seconds >= 1 ? String(tv.seconds) : "",
      );
    } catch (e) {
      toast({
        variant: "error",
        title: "Failed to load settings",
        description: String(e),
      });
    } finally {
      setLoading(false);
    }
  }, [toast]);

  useEffect(() => {
    void load();
  }, [load]);

  // -- server actions -----------------------------------------------------

  async function saveServer(role: Role) {
    const form = servers[role];
    if (!form.url.trim()) {
      toast({
        variant: "error",
        title: `${role} needs a url`,
        description: "Example: http://host.docker.internal:4097",
      });
      return;
    }
    setBusy(true);
    try {
      const value: Record<string, string> = { url: form.url.trim() };
      if (form.password) value.password = form.password;
      if (form.repo_directory.trim()) value.repo_directory = form.repo_directory.trim();
      if (form.base_branch.trim()) value.base_branch = form.base_branch.trim();
      await storePut(SERVERS_NS, role, value);
      setConfigured((c) => ({ ...c, [role]: true }));
      toast({ variant: "success", title: `Saved ${role} server` });
    } catch (e) {
      toast({ variant: "error", title: `Save failed (${role})`, description: String(e) });
    } finally {
      setBusy(false);
    }
  }

  async function testServer(role: Role) {
    const form = servers[role];
    setServerTests((t) => ({ ...t, [role]: null }));
    setBusy(true);
    try {
      const res = await fetch("/api/servers/test", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ url: form.url, password: form.password }),
      });
      const data = await res.json();
      setServerTests((t) => ({
        ...t,
        [role]: data.ok
          ? { ok: true, text: `reachable — opencode ${data.version}` }
          : { ok: false, error: data.error ?? `failed (${res.status})` },
      }));
    } catch (e) {
      setServerTests((t) => ({ ...t, [role]: { ok: false, error: String(e) } }));
    } finally {
      setBusy(false);
    }
  }

  // -- github actions --------------------------------------------------------

  async function saveGithub() {
    if (!gh.owner.trim() || !gh.repo.trim() || !gh.token.trim()) {
      toast({
        variant: "error",
        title: "GitHub config incomplete",
        description: "owner, repo and token are all required for the release flow.",
      });
      return;
    }
    setBusy(true);
    try {
      await storePut(GITHUB_NS, "config", {
        owner: gh.owner.trim(),
        repo: gh.repo.trim(),
        token: gh.token.trim(),
      });
      setGhConfigured(true);
      toast({ variant: "success", title: "Saved GitHub config" });
    } catch (e) {
      toast({ variant: "error", title: "Save failed", description: String(e) });
    } finally {
      setBusy(false);
    }
  }

  async function testGithub() {
    setGhTest(null);
    setBusy(true);
    try {
      const res = await fetch("/api/github/test", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(gh),
      });
      const data = await res.json();
      setGhTest(
        data.ok
          ? { ok: true, text: `${data.full_name}${data.private ? " (private)" : ""} — token works` }
          : { ok: false, error: data.error ?? `failed (${res.status})` },
      );
    } catch (e) {
      setGhTest({ ok: false, error: String(e) });
    } finally {
      setBusy(false);
    }
  }

  // -- default model -----------------------------------------------------------

  async function loadModels() {
    const dev = servers.dev;
    if (!dev.url.trim()) {
      setModelsError("Save the dev server first — its model list is used here.");
      return;
    }
    setModelsLoading(true);
    setModelsError(null);
    try {
      const res = await fetch("/api/servers/models", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ url: dev.url, password: dev.password }),
      });
      const data = await res.json();
      if (!res.ok) {
        setModelsError(data.error ?? `failed (${res.status})`);
        setModels([]);
      } else {
        setModels(data.models ?? []);
      }
    } catch (e) {
      setModelsError(String(e));
      setModels([]);
    } finally {
      setModelsLoading(false);
    }
  }

  async function saveDefaults() {
    setBusy(true);
    try {
      // Store items must be dicts. Empty timeout -> {"seconds": null}
      // (cleared -> stages fall back to the built-in caps).
      await storePut(META_NS, "default_model", { model: defaultModel.trim() });
      const seconds = Number(defaultTimeout);
      await storePut(META_NS, "default_timeout", {
        seconds: defaultTimeout.trim() !== "" && Number.isInteger(seconds) && seconds >= 1 ? seconds : null,
      });
      toast({
        variant: "success",
        title: "Defaults saved",
        description: defaultModel.trim() || defaultTimeout.trim()
          ? `Model: ${defaultModel.trim() || "(server default)"} · Timeout: ${defaultTimeout.trim() || "(built-in)"}s`
          : "Stages fall back to the server default model and built-in timeouts.",
      });
    } catch (e) {
      toast({ variant: "error", title: "Save failed", description: String(e) });
    } finally {
      setBusy(false);
    }
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center gap-2 py-16 text-sm text-muted-foreground">
        <Spinner label="Loading settings" />
        Loading settings…
      </div>
    );
  }

  return (
    <div className="mx-auto max-w-3xl space-y-6">
      <div>
        <h1 className="text-xl font-semibold tracking-tight">Settings</h1>
        <p className="text-sm text-muted-foreground">
          Infrastructure config: OpenCode servers, GitHub, and the default model. Pipeline
          topology and per-node settings live on the{" "}
          <a href="/pipeline" className="text-accent underline underline-offset-2">
            Pipeline
          </a>{" "}
          page.
        </p>
      </div>

      {/* Section A — OpenCode servers */}
      <section aria-labelledby="servers-heading" className="space-y-3">
        <h2 id="servers-heading" className="flex items-center gap-1.5 text-xs font-semibold text-muted-foreground">
          <IconInfo size={13} />
          OpenCode servers
        </h2>
        <p className="text-sm text-muted-foreground">
          One <span className="font-mono">opencode serve</span> per role. The serve password is
          random per process — if a server restarts, paste the new one here and re-test.
        </p>
        {ROLES.map(({ role, label, stages }) => {
          const form = servers[role];
          return (
            <div
              key={role}
              className={`rounded-lg border p-4 ${
                configured[role] ? "border-border bg-card" : "border-dashed border-border-strong bg-card/50"
              }`}
            >
              <div className="mb-3 flex items-center justify-between gap-2">
                <div>
                  <h3 className="text-sm font-medium">
                    {label}{" "}
                    <span className="font-mono text-xs text-muted-foreground">({role})</span>
                  </h3>
                  <p className="text-xs text-muted-foreground">used by: {stages}</p>
                </div>
                {!configured[role] && (
                  <span className="rounded-full border border-border-strong px-2 py-0.5 text-xs text-muted-foreground">
                    not configured
                  </span>
                )}
              </div>
              <div className="grid gap-3 sm:grid-cols-2">
                <Field label="Url" htmlFor={`${role}-url`} hint="Containers: http://host.docker.internal:4097">
                  <TextInput
                    id={`${role}-url`}
                    value={form.url}
                    onChange={(v) => setServers((s) => ({ ...s, [role]: { ...s[role], url: v } }))}
                    placeholder="http://host:4097"
                    mono
                  />
                </Field>
                <Field label="Password" htmlFor={`${role}-password`}>
                  <SecretInput
                    id={`${role}-password`}
                    value={form.password}
                    onChange={(v) => setServers((s) => ({ ...s, [role]: { ...s[role], password: v } }))}
                  />
                </Field>
                <Field
                  label="Repo directory"
                  htmlFor={`${role}-repo`}
                  hint="Optional — the repo checkout on that server (dev/test roles)"
                >
                  <TextInput
                    id={`${role}-repo`}
                    value={form.repo_directory}
                    onChange={(v) =>
                      setServers((s) => ({ ...s, [role]: { ...s[role], repo_directory: v } }))
                    }
                    placeholder="C:\repos\demo"
                    mono
                  />
                </Field>
                <Field
                  label="Base branch"
                  htmlFor={`${role}-base`}
                  hint="Optional — default: auto-detect (main, then master)"
                >
                  <TextInput
                    id={`${role}-base`}
                    value={form.base_branch}
                    onChange={(v) =>
                      setServers((s) => ({ ...s, [role]: { ...s[role], base_branch: v } }))
                    }
                    placeholder="master"
                    mono
                  />
                </Field>
              </div>
              <div className="mt-3 flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  onClick={() => void saveServer(role)}
                  disabled={busy}
                  className="rounded bg-accent px-3 py-1.5 text-sm font-medium text-accent-foreground disabled:opacity-60"
                >
                  Save
                </button>
                <button
                  type="button"
                  onClick={() => void testServer(role)}
                  disabled={busy || !form.url.trim()}
                  className="rounded border border-border-strong px-3 py-1.5 text-sm text-muted-foreground hover:text-foreground disabled:opacity-60"
                >
                  Test connection
                </button>
                <TestBadge result={serverTests[role]} />
              </div>
            </div>
          );
        })}
      </section>

      {/* Section B — GitHub */}
      <section aria-labelledby="github-heading" className="space-y-3">
        <h2 id="github-heading" className="flex items-center gap-1.5 text-xs font-semibold text-muted-foreground">
          <IconInfo size={13} />
          GitHub
        </h2>
        <p className="text-sm text-muted-foreground">
          Used by the pr stage (the agent opens the PR with this token via its session
          environment) and the pipeline&apos;s own merge (release gate).
        </p>
        <div
          className={`rounded-lg border p-4 ${
            ghConfigured ? "border-border bg-card" : "border-dashed border-border-strong bg-card/50"
          }`}
        >
          {!ghConfigured && (
            <span className="mb-3 inline-block rounded-full border border-border-strong px-2 py-0.5 text-xs text-muted-foreground">
              not configured
            </span>
          )}
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="Owner" htmlFor="gh-owner">
              <TextInput
                id="gh-owner"
                value={gh.owner}
                onChange={(v) => setGh((g) => ({ ...g, owner: v }))}
                placeholder="MinSuan96"
              />
            </Field>
            <Field label="Repo" htmlFor="gh-repo">
              <TextInput
                id="gh-repo"
                value={gh.repo}
                onChange={(v) => setGh((g) => ({ ...g, repo: v }))}
                placeholder="plan-approve-build-demo"
              />
            </Field>
            <div className="sm:col-span-2">
              <Field label="Token" htmlFor="gh-token" hint="A PAT with repo access. Stored in the store; never echoed back.">
                <SecretInput
                  id="gh-token"
                  value={gh.token}
                  onChange={(v) => setGh((g) => ({ ...g, token: v }))}
                  placeholder="ghp_…"
                />
              </Field>
            </div>
          </div>
          <div className="mt-3 flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={() => void saveGithub()}
              disabled={busy}
              className="rounded bg-accent px-3 py-1.5 text-sm font-medium text-accent-foreground disabled:opacity-60"
            >
              Save
            </button>
            <button
              type="button"
              onClick={() => void testGithub()}
              disabled={busy || !gh.owner.trim() || !gh.repo.trim() || !gh.token.trim()}
              className="rounded border border-border-strong px-3 py-1.5 text-sm text-muted-foreground hover:text-foreground disabled:opacity-60"
            >
              Test connection
            </button>
            <TestBadge result={ghTest} />
          </div>
        </div>
      </section>

      {/* Section C — Defaults (model + timeout) */}
      <section aria-labelledby="model-heading" className="space-y-3">
        <h2 id="model-heading" className="flex items-center gap-1.5 text-xs font-semibold text-muted-foreground">
          <IconInfo size={13} />
          Defaults
        </h2>
        <p className="text-sm text-muted-foreground">
          Agent stages (plan / implement / review / test / pr) use the default model when
          their pipeline config doesn&apos;t set <span className="font-mono">work.model</span>,
          and every work stage uses the default timeout when it doesn&apos;t set{" "}
          <span className="font-mono">work.timeout</span>. Per-stage overrides live in the
          node drawer on the Pipeline page.
        </p>
        <div className="rounded-lg border border-border bg-card p-4">
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="Default model" htmlFor="default-model" hint="Format: provider/model-id — empty = the server's own default">
              <TextInput
                id="default-model"
                value={defaultModel}
                onChange={setDefaultModel}
                placeholder="opencode/hy4-flash-free"
                mono
              />
            </Field>
            <Field
              label="Default timeout (seconds)"
              htmlFor="default-timeout"
              hint="Empty = built-in caps (agent wait 1800s, shell commands 600s)"
            >
              <TextInput
                id="default-timeout"
                value={defaultTimeout}
                onChange={setDefaultTimeout}
                placeholder="e.g. 900"
                mono
              />
            </Field>
            <Field label="From the dev server" htmlFor="model-list">
              <div className="flex gap-2">
                <select
                  id="model-list"
                  value=""
                  disabled={modelsLoading || models.length === 0}
                  onChange={(e) => {
                    if (e.target.value) setDefaultModel(e.target.value);
                  }}
                  className="w-full rounded border border-border-strong bg-background px-2.5 py-1.5 text-sm focus:border-accent focus:outline-none disabled:opacity-60"
                >
                  <option value="">
                    {modelsLoading
                      ? "Loading models…"
                      : models.length > 0
                        ? "Pick a model…"
                        : "No list loaded"}
                  </option>
                  {models.map((m) => (
                    <option key={`${m.providerID}/${m.id}`} value={`${m.providerID}/${m.id}`}>
                      {m.name ? `${m.name} — ${m.providerID}/${m.id}` : `${m.providerID}/${m.id}`}
                    </option>
                  ))}
                </select>
                <button
                  type="button"
                  onClick={() => void loadModels()}
                  disabled={modelsLoading}
                  className="shrink-0 rounded border border-border-strong px-3 py-1.5 text-sm text-muted-foreground hover:text-foreground disabled:opacity-60"
                >
                  Load models
                </button>
              </div>
            </Field>
          </div>
          {modelsError && (
            <p className="mt-2 flex items-center gap-1.5 text-sm text-danger" role="alert">
              <IconAlertTriangle size={13} />
              {modelsError}
            </p>
          )}
          <div className="mt-3">
            <button
              type="button"
              onClick={() => void saveDefaults()}
              disabled={busy}
              className="rounded bg-accent px-3 py-1.5 text-sm font-medium text-accent-foreground disabled:opacity-60"
            >
              Save defaults
            </button>
          </div>
        </div>
      </section>
    </div>
  );
}
