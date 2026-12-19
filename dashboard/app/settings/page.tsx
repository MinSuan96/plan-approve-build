"use client";

import { useCallback, useEffect, useState } from "react";
import { storeDelete, storePut, storeSearch } from "@/lib/store";
import { useToast } from "@/components/toast";
import { Spinner } from "@/components/spinner";
import {
  IconAlertTriangle,
  IconArrowRight,
  IconCheckCircle,
  IconEye,
  IconEyeOff,
  IconInfo,
  IconX,
  IconXCircle,
} from "@/components/icons";

const SERVERS_NS = ["pipeline", "servers"]; // key: role -> ServerInfo
const GITHUB_NS = ["pipeline", "github"]; // key "config" -> {owner, repo, token}
const META_NS = ["pipeline", "meta"]; // key "models" -> the ordered auto-model priority list
const REPO_COMMANDS_NS = ["pipeline", "repo_commands"]; // key: repo name -> {verify, test, deploy}
// The FIFO issue queue (keyed by thread id) — read here only for the
// "queued right now" count; the concurrency limit lives in
// pipeline/meta -> queue_concurrency.
const QUEUE_NS = ["pipeline", "queue"];

type Role = "dev" | "test" | "production";

const ROLES: { role: Role; label: string; stages: string }[] = [
  { role: "dev", label: "Dev server", stages: "plan · implement · verify · review · pr" },
  { role: "test", label: "Testing server", stages: "test (boots the branch for manual testing)" },
  { role: "production", label: "Production server", stages: "deploy" },
];

interface ServerForm {
  url: string;
  password: string;
  workspace: string;
}

const EMPTY_SERVER: ServerForm = {
  url: "",
  password: "",
  workspace: "",
};

interface RepoCommandForm {
  verify: string;
  test: string;
  deploy: string;
}

const EMPTY_REPO_COMMANDS: RepoCommandForm = { verify: "", test: "", deploy: "" };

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
  type = "text",
  min,
  max,
}: {
  value: string;
  onChange: (v: string) => void;
  placeholder?: string;
  id: string;
  mono?: boolean;
  type?: "text" | "number";
  min?: number;
  max?: number;
}) {
  return (
    <input
      id={id}
      type={type}
      value={value}
      onChange={(e) => onChange(e.target.value)}
      placeholder={placeholder}
      min={min}
      max={max}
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
  const [gh, setGh] = useState({ owner: "", token: "" });
  const [ghConfigured, setGhConfigured] = useState(false);
  const [ghTest, setGhTest] = useState<TestResult>(null);

  // Issue-picker repo curation: the full GitHub list + the checked subset
  // (stored in pipeline/meta -> repos). The issue page reads ONLY the subset.
  const [repoOptions, setRepoOptions] = useState<{ name: string; private: boolean }[]>([]);
  const [repoSelection, setRepoSelection] = useState<string[]>([]);
  const [repoOptionsError, setRepoOptionsError] = useState<string | null>(null);

  // Auto-model priority curation: the ORDERED list of models the system
  // picks from whenever an issue chooses "auto" (stored in
  // pipeline/meta -> models — first = most priority). The gate + escalation
  // cards on the thread pages and the new-issue page read ONLY this subset —
  // no model API calls on those pages.
  const [modelSelection, setModelSelection] = useState<string[]>([]);

  // Per-repo command overrides (pipeline/repo_commands -> repo name): the
  // verify/test/deploy commands that BEAT the config's work.command for that
  // repo. Saved items are listed even for repos no longer in the picker
  // selection, so a saved edit never becomes invisible.
  const [repoCommands, setRepoCommands] = useState<Record<string, RepoCommandForm>>({});

  // Default timeouts (the auto-model list lives above — the default-model
  // setting is gone: the system picks from the priority list for "auto").
  const [defaultTimeout, setDefaultTimeout] = useState("");
  const [defaultShellTimeout, setDefaultShellTimeout] = useState("");
  const [models, setModels] = useState<{ providerID: string; id: string; name?: string }[]>([]);
  const [modelsLoading, setModelsLoading] = useState(false);
  const [modelsError, setModelsError] = useState<string | null>(null);

  // Queue: the concurrency limit (pipeline/meta -> queue_concurrency,
  // default 1) + how many issues are waiting right now (the queue's items).
  const [concurrency, setConcurrency] = useState("1");
  const [queuedCount, setQueuedCount] = useState<number | null>(null);

  const load = useCallback(async () => {
    try {
      const [serverItems, ghItems, metaItems, repoCmdItems, queueItems] = await Promise.all([
        storeSearch(SERVERS_NS, 10),
        storeSearch(GITHUB_NS, 5),
        storeSearch(META_NS, 50),
        storeSearch(REPO_COMMANDS_NS, 100),
        storeSearch(QUEUE_NS, 500),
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
          // Legacy entries carry repo_directory — show it as the workspace.
          workspace:
            typeof v.workspace === "string" && v.workspace
              ? v.workspace
              : typeof v.repo_directory === "string"
                ? v.repo_directory
                : "",
        };
        nextConfigured[role] = Boolean(v.url);
      }
      setServers(nextServers);
      setConfigured(nextConfigured);

      const ghItem = ghItems.find((i) => i.key === "config");
      const ghv = (ghItem?.value ?? {}) as Record<string, unknown>;
      setGh({
        owner: typeof ghv.owner === "string" ? ghv.owner : "",
        token: typeof ghv.token === "string" ? ghv.token : "",
      });
      setGhConfigured(Boolean(ghv.owner && ghv.token));

      // Saved picker selection (a store read — fast). The full GitHub list
      // loads SEPARATELY (loadRepoOptions) so a slow/unreachable GitHub can
      // never block the rest of the settings page.
      const reposItem = metaItems.find((i) => i.key === "repos");
      const savedNames = (reposItem?.value as { names?: string[] } | undefined)?.names;
      setRepoSelection(Array.isArray(savedNames) ? savedNames : []);

      // Saved model-picker selection (pruned against the dev server's list
      // once that loads — see the effect below).
      const modelsItem = metaItems.find((i) => i.key === "models");
      const savedModels = (modelsItem?.value as { models?: unknown } | undefined)?.models;
      setModelSelection(
        Array.isArray(savedModels)
          ? savedModels.filter((m): m is string => typeof m === "string")
          : [],
      );

      // The legacy default-model item is inert (the backend dropped it);
      // it is deleted on the next Defaults save (see saveDefaults).

      // New keys first, legacy ones as display fallback (the backend reads
      // them the same way; the legacy keys go inert on the next save).
      const timeoutItem =
        metaItems.find((i) => i.key === "agent_timeout") ??
        metaItems.find((i) => i.key === "default_timeout");
      const tv = timeoutItem?.value as { seconds?: number } | undefined;
      setDefaultTimeout(
        typeof tv?.seconds === "number" && tv.seconds >= 1 ? String(tv.seconds) : "",
      );
      const shellTimeoutItem =
        metaItems.find((i) => i.key === "shell_timeout") ??
        metaItems.find((i) => i.key === "default_shell_timeout");
      const stv = shellTimeoutItem?.value as { seconds?: number } | undefined;
      setDefaultShellTimeout(
        typeof stv?.seconds === "number" && stv.seconds >= 1 ? String(stv.seconds) : "",
      );

      // Saved per-repo command overrides (one item per repo).
      const nextRepoCommands: Record<string, RepoCommandForm> = {};
      for (const item of repoCmdItems) {
        const v = (item.value ?? {}) as Record<string, unknown>;
        nextRepoCommands[String(item.key)] = {
          verify: typeof v.verify === "string" ? v.verify : "",
          test: typeof v.test === "string" ? v.test : "",
          deploy: typeof v.deploy === "string" ? v.deploy : "",
        };
      }
      setRepoCommands(nextRepoCommands);

      // Queue: the saved concurrency (missing/malformed -> 1, the worker's
      // own default) + the current waiting count.
      const concItem = metaItems.find((i) => i.key === "queue_concurrency");
      const cv = (concItem?.value ?? {}) as { concurrency?: unknown };
      setConcurrency(
        typeof cv.concurrency === "number" && cv.concurrency >= 1
          ? String(Math.floor(cv.concurrency))
          : "1",
      );
      setQueuedCount(queueItems.length);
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

  // The GitHub repo list (the only repo-API call on this page) loads on its
  // own: a 15s cap via AbortController, and failures only affect THIS section
  // — the servers/GitHub/defaults cards render whether or not it succeeds.
  const [repoOptionsLoading, setRepoOptionsLoading] = useState(false);

  const loadRepoOptions = useCallback(async () => {
    setRepoOptionsLoading(true);
    setRepoOptionsError(null);
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 15_000);
    try {
      const ghItems = await storeSearch(GITHUB_NS, 5);
      const token = ((ghItems.find((i) => i.key === "config")?.value ?? {}) as {
        token?: string;
      }).token;
      if (typeof token !== "string" || !token) {
        setRepoOptionsError("configure the GitHub token first");
        return;
      }
      const rres = await fetch("/api/github/repos", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ token }),
        signal: controller.signal,
      });
      if (rres.ok) {
        const rdata = (await rres.json()) as {
          repos?: { name: string; private: boolean }[];
        };
        setRepoOptions(rdata.repos ?? []);
      } else {
        setRepoOptionsError(
          `repo list unavailable: ${(await rres.text()).slice(0, 120)}`,
        );
      }
    } catch (e) {
      setRepoOptionsError(
        e instanceof DOMException && e.name === "AbortError"
          ? "repo list timed out after 15s — the rest of the settings are unaffected"
          : String(e),
      );
    } finally {
      clearTimeout(timer);
      setRepoOptionsLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadRepoOptions();
  }, [loadRepoOptions]);

  // The dev server's model list loads once on mount (once the dev server is
  // known): THIS settings page is the only place that calls the model API —
  // the gate/escalation cards read the curated selection from the store.
  useEffect(() => {
    if (configured.dev) void loadModels();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [configured.dev]);

  // A curated model the dev server no longer offers is dropped from the
  // selection (and the saved list) — the user picks again. Returning `prev`
  // when nothing was pruned is ESSENTIAL: `filter` always allocates a new
  // array, and setting state to a fresh reference re-triggers this effect
  // (modelSelection is a dep) — an infinite render loop that crashes the
  // page (max update depth) and kills client-side navigation.
  useEffect(() => {
    if (models.length === 0) return;
    const ids = new Set(models.map((m) => `${m.providerID}/${m.id}`));
    setModelSelection((prev) => {
      const pruned = prev.filter((m) => ids.has(m));
      if (pruned.length === prev.length) return prev; // same ref -> React bails
      // Persist the pruned list so the thread pages never offer a model
      // the server no longer has (fire-and-forget; idempotent).
      void storePut(META_NS, "models", { models: pruned }).catch(() => {});
      return pruned;
    });
  }, [models, modelSelection]);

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
      if (form.workspace.trim()) value.workspace = form.workspace.trim();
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
    if (!gh.owner.trim() || !gh.token.trim()) {
      toast({
        variant: "error",
        title: "GitHub config incomplete",
        description: "owner and token are both required for the release flow.",
      });
      return;
    }
    setBusy(true);
    try {
      // The repo is an issue property (picked per issue) — not stored here.
      await storePut(GITHUB_NS, "config", {
        owner: gh.owner.trim(),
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
      if (!data.ok) {
        setGhTest({ ok: false, error: data.error ?? `failed (${res.status})` });
      } else {
        setGhTest({
          ok: true,
          text:
            data.owner_matches === false
              ? `token works for @${data.login} — but that account differs from the configured owner`
              : `token works for @${data.login}`,
        });
      }
    } catch (e) {
      setGhTest({ ok: false, error: String(e) });
    } finally {
      setBusy(false);
    }
  }

  async function saveRepoSelection() {
    setBusy(true);
    try {
      await storePut(META_NS, "repos", { names: repoSelection });
      toast({
        variant: "success",
        title: "Picker selection saved",
        description: `${repoSelection.length} repo(s) will show up on the new-issue page.`,
      });
    } catch (e) {
      toast({ variant: "error", title: "Save failed", description: String(e) });
    } finally {
      setBusy(false);
    }
  }

  function toggleRepo(name: string) {
    setRepoSelection((sel) =>
      sel.includes(name) ? sel.filter((n) => n !== name) : [...sel, name],
    );
  }

  // -- per-repo commands ------------------------------------------------------

  async function saveRepoCommands(name: string) {
    const form = repoCommands[name] ?? EMPTY_REPO_COMMANDS;
    // Empty/whitespace-only -> null: the stage falls back to the config's
    // work.command, then the built-in default.
    const value = {
      verify: form.verify.trim() || null,
      test: form.test.trim() || null,
      deploy: form.deploy.trim() || null,
    };
    setBusy(true);
    try {
      if (!value.verify && !value.test && !value.deploy) {
        // All three empty: delete the item instead of storing an empty one
        // (keeps the store clean; the graph reads absent = no override).
        await storeDelete(REPO_COMMANDS_NS, name);
      } else {
        await storePut(REPO_COMMANDS_NS, name, value);
      }
      toast({
        variant: "success",
        title: `Repo commands saved — ${name}`,
        description: value.verify || value.test || value.deploy
          ? "The override beats the pipeline config's command for this repo (from the next node run)."
          : "All overrides cleared — the config's commands (then the defaults) apply again.",
      });
    } catch (e) {
      toast({ variant: "error", title: "Save failed", description: String(e) });
    } finally {
      setBusy(false);
    }
  }

  function toggleModel(id: string) {
    setModelSelection((sel) =>
      sel.includes(id) ? sel.filter((m) => m !== id) : [...sel, id],
    );
  }

  /** Move a selected model up/down in the priority order (the ordered list's
   * row buttons). Out-of-bounds moves are no-ops (the buttons disable at the
   * ends anyway). */
  function moveModel(index: number, delta: number) {
    setModelSelection((sel) => {
      const target = index + delta;
      if (target < 0 || target >= sel.length) return sel;
      const next = [...sel];
      [next[index], next[target]] = [next[target], next[index]];
      return next;
    });
  }

  async function saveModelSelection() {
    setBusy(true);
    try {
      await storePut(META_NS, "models", { models: modelSelection });
      toast({
        variant: "success",
        title: "Auto model priority saved",
        description:
          modelSelection.length > 0
            ? `${modelSelection.length} model(s) — the system picks from this list (in order) whenever an issue chooses "auto".`
            : "The list is empty — the \"auto\" option stays hidden until you pick models.",
      });
    } catch (e) {
      toast({ variant: "error", title: "Save failed", description: String(e) });
    } finally {
      setBusy(false);
    }
  }

  // -- queue ---------------------------------------------------------------------

  /** Save the queue concurrency (pipeline/meta -> queue_concurrency). The
   * worker re-reads it every tick: raising it starts more queued issues on
   * the next tick; lowering it below the active count just pauses starts. */
  async function saveQueue() {
    setBusy(true);
    try {
      const parsed = Math.round(Number(concurrency));
      const n = Number.isFinite(parsed) ? Math.min(20, Math.max(1, parsed)) : 1;
      await storePut(META_NS, "queue_concurrency", { concurrency: n });
      setConcurrency(String(n));
      toast({
        variant: "success",
        title: "Queue saved",
        description: `${n} issue${n === 1 ? "" : "s"} run concurrently.`,
      });
    } catch (e) {
      toast({ variant: "error", title: "Save failed", description: String(e) });
    } finally {
      setBusy(false);
    }
  }

  // -- dev server model list + defaults -------------------------------------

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
      // (cleared -> stages fall back to the built-in defaults: 2h / 30min).
      const nodeSeconds = Number(defaultTimeout);
      await storePut(META_NS, "agent_timeout", {
        seconds:
          defaultTimeout.trim() !== "" && Number.isInteger(nodeSeconds) && nodeSeconds >= 1
            ? nodeSeconds
            : null,
      });
      const shellSeconds = Number(defaultShellTimeout);
      await storePut(META_NS, "shell_timeout", {
        seconds:
          defaultShellTimeout.trim() !== "" &&
          Number.isInteger(shellSeconds) &&
          shellSeconds >= 1
            ? shellSeconds
            : null,
      });
      // One-time migration: the default-model setting is gone (the system
      // picks from the auto model priority list for "auto") — delete the
      // stale store item best-effort (the backend never reads it anyway).
      try {
        await storeDelete(META_NS, "default_model");
      } catch {
        /* best effort — the item is inert; the next save retries */
      }
      toast({
        variant: "success",
        title: "Defaults saved",
        description: defaultTimeout.trim() || defaultShellTimeout.trim()
          ? `Agent: ${defaultTimeout.trim() || "(7200)"}s · Shell: ${defaultShellTimeout.trim() || "(1800)"}s`
          : "Stages fall back to the built-in timeout defaults.",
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

  // Repos offered in "Repo commands": the curated picker selection unioned
  // with the keys of saved override items (a saved edit never becomes
  // invisible when its repo leaves the selection).
  const commandRepos = Array.from(
    new Set([...repoSelection, ...Object.keys(repoCommands)]),
  ).sort();

  // Repos with at least one command override — the badge on the (collapsed by
  // default) section summary: it tells you whether anything is configured
  // without expanding the section.
  const configuredCommandCount = Object.values(repoCommands).filter(
    (f) => f.verify.trim() || f.test.trim() || f.deploy.trim(),
  ).length;

  return (
    <div className="mx-auto max-w-3xl space-y-6">
      <div>
        <h1 className="text-xl font-semibold tracking-tight">Settings</h1>
        <p className="text-sm text-muted-foreground">
          Infrastructure config: OpenCode servers, GitHub, and the auto model
          priority list. Pipeline topology and per-node settings live on the{" "}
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
                  <h3 className="text-sm font-medium">{label}</h3>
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
                  label="Workspace"
                  htmlFor={`${role}-workspace`}
                  hint="Folder the repos live in — issues pick their repo from it (new-issue page)"
                >
                  <TextInput
                    id={`${role}-workspace`}
                    value={form.workspace}
                    onChange={(v) =>
                      setServers((s) => ({ ...s, [role]: { ...s[role], workspace: v } }))
                    }
                    placeholder="C:\repos\work"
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
          environment) and the pipeline&apos;s own merge (the merge node after the pr
          gate). The repo is
          <em> not</em> configured here — each issue picks its repo, and the GitHub repo
          name is its folder name.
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
            <Field label="Token" htmlFor="gh-token" hint="A PAT with repo access. Stored in the store; never echoed back.">
              <SecretInput
                id="gh-token"
                value={gh.token}
                onChange={(v) => setGh((g) => ({ ...g, token: v }))}
                placeholder="ghp_…"
              />
            </Field>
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
              disabled={busy || !gh.owner.trim() || !gh.token.trim()}
              className="rounded border border-border-strong px-3 py-1.5 text-sm text-muted-foreground hover:text-foreground disabled:opacity-60"
            >
              Test connection
            </button>
            <TestBadge result={ghTest} />
          </div>
        </div>
      </section>

      {/* Section: which repos the new-issue page offers */}
      <section aria-labelledby="repos-heading" className="space-y-3">
        <h2
          id="repos-heading"
          className="flex items-center gap-1.5 text-xs font-semibold text-muted-foreground"
        >
          <IconInfo size={13} />
          Issue picker repos
        </h2>
        <p className="text-sm text-muted-foreground">
          Which of your GitHub repos show up in the new-issue repo picker. The
          issue page reads this selection and calls no repo APIs itself; whether
          a picked repo is cloned in a workspace is checked at run time (missing
          repos are cloned on the first stage that needs them).
        </p>
        <div className="rounded-lg border border-border bg-card p-4">
          {repoOptionsError && (
            <p className="mb-2 flex items-center gap-1.5 text-sm text-danger" role="alert">
              <IconAlertTriangle size={13} />
              {repoOptionsError}
            </p>
          )}
          {repoOptionsLoading ? (
            <p className="flex items-center gap-2 text-sm text-muted-foreground">
              <Spinner label="Loading repo list" size="0.875rem" />
              Loading repo list from GitHub… (the rest of the settings work meanwhile)
            </p>
          ) : repoOptions.length > 0 ? (
            <div className="max-h-64 space-y-1 overflow-y-auto pr-1">
              {repoOptions.map((repo) => (
                <label
                  key={repo.name}
                  className="flex items-center gap-2 rounded px-2 py-1 text-sm hover:bg-accent/5"
                >
                  <input
                    type="checkbox"
                    checked={repoSelection.includes(repo.name)}
                    onChange={() => toggleRepo(repo.name)}
                  />
                  <span className="font-mono text-xs">{repo.name}</span>
                  {repo.private && (
                    <span className="text-xs text-muted-foreground">private</span>
                  )}
                </label>
              ))}
            </div>
          ) : (
            !repoOptionsError && (
              <p className="text-sm text-muted-foreground">No repo list loaded.</p>
            )
          )}
          <div className="mt-3 flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={() => void saveRepoSelection()}
              disabled={busy}
              className="rounded bg-accent px-3 py-1.5 text-sm font-medium text-accent-foreground disabled:opacity-60"
            >
              Save selection
            </button>
            <button
              type="button"
              onClick={() => void loadRepoOptions()}
              disabled={repoOptionsLoading}
              className="rounded border border-border-strong px-3 py-1.5 text-sm text-muted-foreground hover:text-foreground disabled:opacity-60"
            >
              Reload list
            </button>
            <span className="text-xs text-muted-foreground">
              {repoSelection.length} selected
            </span>
          </div>
        </div>
      </section>

      {/* Section: per-repo testing/verification/deployment commands — collapsed
          by default (native details/summary disclosure, the same interaction
          as the issue page's node panels). The heading lives INSIDE the
          summary (heading semantics kept; the summary carries the expanded
          state natively) and shows a count badge, so the collapsed section
          still tells you whether anything is configured. */}
      <section aria-labelledby="repo-commands-heading" className="space-y-3">
        <details className="rounded-lg border border-border bg-card">
          <summary className="cursor-pointer px-4 py-3">
            <h2
              id="repo-commands-heading"
              className="inline-flex items-center gap-1.5 text-xs font-semibold text-muted-foreground"
            >
              <IconInfo size={13} />
              Repo commands
            </h2>
            {configuredCommandCount > 0 && (
              <span className="ms-2 rounded-full border border-border-strong px-2 py-0.5 text-xs text-muted-foreground">
                {configuredCommandCount} configured
              </span>
            )}
          </summary>
          <div className="space-y-3 border-t border-border px-4 py-3">
            <p className="text-sm text-muted-foreground">
              Different repos need different commands for testing, verification and
              deployment. An override here <strong>beats</strong> the pipeline
              config&apos;s <span className="font-mono">work.command</span> (set in
              the node drawer on the Pipeline page) for that repo — resolution:
              repo override → config command → built-in default. Overrides apply
              across <em>every</em> config (they&apos;re repo-keyed, not
              config-keyed) and are not pinned: an edit takes effect from the next
              node run. Empty fields fall back; clearing all three deletes the
              repo&apos;s item.
            </p>
            {commandRepos.length === 0 ? (
              <div className="rounded-lg border border-dashed border-border-strong bg-card/50 p-4">
                <p className="text-sm text-muted-foreground">
                  No repos yet — curate the Issue picker repos above (or save an
                  override) to configure per-repo commands.
                </p>
              </div>
            ) : (
              commandRepos.map((name) => {
                const form = repoCommands[name] ?? EMPTY_REPO_COMMANDS;
                const set = (patch: Partial<RepoCommandForm>) =>
                  setRepoCommands((rc) => ({
                    ...rc,
                    [name]: { ...(rc[name] ?? EMPTY_REPO_COMMANDS), ...patch },
                  }));
                return (
                  <div
                    key={name}
                    className={`rounded-lg border p-4 ${
                      form.verify || form.test || form.deploy
                        ? "border-border bg-card"
                        : "border-dashed border-border-strong bg-card/50"
                    }`}
                  >
                    <h3 className="mb-3 font-mono text-sm font-medium">{name}</h3>
                    <div className="grid gap-3">
                      <Field
                        label="CI command (verify)"
                        htmlFor={`rc-${name}-verify`}
                        hint="Empty = the pipeline config's command, then make test"
                      >
                        <TextInput
                          id={`rc-${name}-verify`}
                          value={form.verify}
                          onChange={(v) => set({ verify: v })}
                          placeholder="e.g. pytest -q"
                          mono
                        />
                      </Field>
                      <Field
                        label="Boot command (test)"
                        htmlFor={`rc-${name}-test`}
                        hint="Empty = the pipeline config's command, then the agent works it out"
                      >
                        <TextInput
                          id={`rc-${name}-test`}
                          value={form.test}
                          onChange={(v) => set({ test: v })}
                          placeholder="e.g. npm run dev"
                          mono
                        />
                      </Field>
                      <Field
                        label="Deploy command (deploy)"
                        htmlFor={`rc-${name}-deploy`}
                        hint="Empty = the pipeline config's command, then the built-in placeholder"
                      >
                        <TextInput
                          id={`rc-${name}-deploy`}
                          value={form.deploy}
                          onChange={(v) => set({ deploy: v })}
                          placeholder="e.g. make deploy"
                          mono
                        />
                      </Field>
                    </div>
                    <div className="mt-3">
                      <button
                        type="button"
                        onClick={() => void saveRepoCommands(name)}
                        disabled={busy}
                        className="rounded bg-accent px-3 py-1.5 text-sm font-medium text-accent-foreground disabled:opacity-60"
                      >
                        Save
                      </button>
                    </div>
                  </div>
                );
              })
            )}
          </div>
        </details>
      </section>

      {/* Section: the ORDERED model pool the system picks from for "auto" */}
      <section aria-labelledby="auto-models-heading" className="space-y-3">
        <h2
          id="auto-models-heading"
          className="flex items-center gap-1.5 text-xs font-semibold text-muted-foreground"
        >
          <IconInfo size={13} />
          Auto model priority
        </h2>
        <p className="text-sm text-muted-foreground">
          The pool the system picks from whenever an issue chooses{" "}
          <span className="font-mono">auto</span> (new-issue page, escalation
          card, gate card). The list is <strong>ordered</strong>: first = most
          priority (most used), last = least — at every session create/resume
          the system asks the server which models are busy, probes the idle
          ones for usability, and picks by this order. The thread pages read
          this selection and call no model APIs — this page loads the dev
          server&apos;s list once (the only model-API call in the dashboard).
          A curated model the server no longer offers is dropped
          automatically; pick a replacement.
        </p>
        <div className="rounded-lg border border-border bg-card p-4">
          {modelSelection.length > 0 && (
            <div className="mb-3">
              <p className="mb-1 text-xs font-medium text-muted-foreground">
                Priority order (first = most used):
              </p>
              <ol className="space-y-1">
                {modelSelection.map((id, index) => (
                  <li
                    key={id}
                    className="flex flex-wrap items-center gap-1 rounded border border-border bg-background px-2 py-1"
                  >
                    <span className="text-xs text-muted-foreground">
                      {index + 1}.
                    </span>
                    <span className="min-w-0 flex-1 truncate font-mono text-xs">
                      {id}
                    </span>
                    <button
                      type="button"
                      onClick={() => moveModel(index, -1)}
                      disabled={index === 0}
                      aria-label={`Move ${id} up in priority`}
                      title="Move up in priority"
                      className="inline-flex min-h-10 min-w-10 items-center justify-center rounded border border-border-strong text-muted-foreground hover:text-foreground disabled:opacity-40"
                    >
                      <IconArrowRight size={13} className="-rotate-90" />
                    </button>
                    <button
                      type="button"
                      onClick={() => moveModel(index, 1)}
                      disabled={index === modelSelection.length - 1}
                      aria-label={`Move ${id} down in priority`}
                      title="Move down in priority"
                      className="inline-flex min-h-10 min-w-10 items-center justify-center rounded border border-border-strong text-muted-foreground hover:text-foreground disabled:opacity-40"
                    >
                      <IconArrowRight size={13} className="rotate-90" />
                    </button>
                    <button
                      type="button"
                      onClick={() => toggleModel(id)}
                      aria-label={`Remove ${id} from the priority list`}
                      title="Remove"
                      className="inline-flex min-h-10 min-w-10 items-center justify-center rounded border border-danger/50 text-danger hover:bg-danger/10"
                    >
                      <IconX size={13} />
                    </button>
                  </li>
                ))}
              </ol>
            </div>
          )}
          <p className="mb-1 text-xs font-medium text-muted-foreground">
            Dev server models (check to add / uncheck to remove):
          </p>
          {modelsError && (
            <p className="mb-2 flex items-center gap-1.5 text-sm text-danger" role="alert">
              <IconAlertTriangle size={13} />
              {modelsError}
            </p>
          )}
          {modelsLoading ? (
            <p className="flex items-center gap-2 text-sm text-muted-foreground">
              <Spinner label="Loading model list" size="0.875rem" />
              Loading model list from the dev server…
            </p>
          ) : models.length > 0 ? (
            <div className="max-h-64 space-y-1 overflow-y-auto pr-1">
              {models.map((m) => {
                const id = `${m.providerID}/${m.id}`;
                return (
                  <label
                    key={id}
                    className="flex items-center gap-2 rounded px-2 py-1 text-sm hover:bg-accent/5"
                  >
                    <input
                      type="checkbox"
                      checked={modelSelection.includes(id)}
                      onChange={() => toggleModel(id)}
                    />
                    <span className="font-mono text-xs">{id}</span>
                    {m.name && (
                      <span className="text-xs text-muted-foreground">{m.name}</span>
                    )}
                  </label>
                );
              })}
            </div>
          ) : (
            !modelsError && (
              <p className="text-sm text-muted-foreground">
                No model list loaded — save the dev server, then Reload list.
              </p>
            )
          )}
          <div className="mt-3 flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={() => void saveModelSelection()}
              disabled={busy}
              className="rounded bg-accent px-3 py-1.5 text-sm font-medium text-accent-foreground disabled:opacity-60"
            >
              Save priority list
            </button>
            <button
              type="button"
              onClick={() => void loadModels()}
              disabled={modelsLoading}
              className="rounded border border-border-strong px-3 py-1.5 text-sm text-muted-foreground hover:text-foreground disabled:opacity-60"
            >
              Reload list
            </button>
            <span className="text-xs text-muted-foreground">
              {modelSelection.length} in priority order
            </span>
          </div>
        </div>
      </section>

      {/* Section: the issue queue — FIFO dispatch + concurrency */}
      <section aria-labelledby="queue-heading" className="space-y-3">
        <h2
          id="queue-heading"
          className="flex items-center gap-1.5 text-xs font-semibold text-muted-foreground"
        >
          <IconInfo size={13} />
          Queue
        </h2>
        <p className="text-sm text-muted-foreground">
          Pressing <strong>Start</strong> on an issue queues it (first in,
          first out — ordered by when Start was pressed); the queue worker
          starts queued issues as slots free. An issue holds a slot from its
          first run until it&apos;s <strong>done</strong> or{" "}
          <strong>cancelled</strong> — issues waiting at a gate or an
          escalation hold theirs too. Drafts and queued issues hold nothing.{" "}
          <strong>Start now</strong> on a queued issue bypasses the queue.
        </p>
        <div className="rounded-lg border border-border bg-card p-4">
          <div className="grid gap-3 sm:grid-cols-2">
            <Field
              label="Concurrent issues"
              htmlFor="queue-concurrency"
              hint="How many issues run at once (1–20). 1 = strictly serial: one issue fully processed before the next starts."
            >
              <TextInput
                id="queue-concurrency"
                type="number"
                min={1}
                max={20}
                value={concurrency}
                onChange={setConcurrency}
                placeholder="1"
                mono
              />
            </Field>
            <div className="flex flex-col justify-end gap-1">
              <span className="text-xs font-medium text-muted-foreground">
                Queued right now
              </span>
              <span className="text-sm" role="status">
                {queuedCount === null
                  ? "…"
                  : `${queuedCount} issue${queuedCount === 1 ? "" : "s"} waiting`}
              </span>
            </div>
          </div>
          <div className="mt-3">
            <button
              type="button"
              onClick={() => void saveQueue()}
              disabled={busy}
              className="rounded bg-accent px-3 py-1.5 text-sm font-medium text-accent-foreground disabled:opacity-60"
            >
              Save queue
            </button>
          </div>
        </div>
      </section>

      {/* Section C — Defaults (timeouts; the default-model setting is gone —
          the system picks from the auto model priority list for "auto") */}
      <section aria-labelledby="model-heading" className="space-y-3">
        <h2 id="model-heading" className="flex items-center gap-1.5 text-xs font-semibold text-muted-foreground">
          <IconInfo size={13} />
          Defaults
        </h2>
        <p className="text-sm text-muted-foreground">
          Timeouts are global per stage kind — the two defaults below apply to
          every stage (no per-stage overrides). Agent stages whose pipeline
          config doesn&apos;t set <span className="font-mono">work.model</span>{" "}
          run on the server&apos;s own default; the{" "}
          <span className="font-mono">auto</span> choice resolves from the
          priority list above. A global, non-modifiable platform timeout also
          applies to the whole run; the exact value depends on the
          deployment&apos;s <span className="font-mono">BG_JOB_TIMEOUT_SECS</span>.
          A run exceeding it is killed and escalated with a decision point.
        </p>
        <div className="rounded-lg border border-border bg-card p-4">
          <div className="grid gap-3 sm:grid-cols-2">
            <Field
              label="Default agent timeout (seconds)"
              htmlFor="default-timeout"
              hint="Wait cap for agent stages — empty = 2 hours (7200s)"
            >
              <TextInput
                id="default-timeout"
                value={defaultTimeout}
                onChange={setDefaultTimeout}
                placeholder="e.g. 7200"
                mono
              />
            </Field>
            <Field
              label="Default shell timeout (seconds)"
              htmlFor="default-shell-timeout"
              hint="Command cap for shell stages (verify / deploy) — empty = 30 minutes (1800s)"
            >
              <TextInput
                id="default-shell-timeout"
                value={defaultShellTimeout}
                onChange={setDefaultShellTimeout}
                placeholder="e.g. 1800"
                mono
              />
            </Field>
          </div>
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
