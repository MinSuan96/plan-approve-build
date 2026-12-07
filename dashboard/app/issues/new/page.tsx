"use client";

import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { Markdown } from "@/components/markdown";
import { IconAlertTriangle } from "@/components/icons";
import { storePut, storeSearch } from "@/lib/store";

type EditorMode = "write" | "preview";

interface RepoEntry {
  /** repo name (display) */
  name: string;
  /** workspace-relative path (the value; clone target for new repos) */
  rel: string;
  private: boolean;
  /** already checked out in the workspace */
  cloned: boolean;
}

const CONFIGS_NS = ["pipeline", "configs"];
const META_NS = ["pipeline", "meta"];
const PINS_NS = ["pipeline", "pins"];
const SERVERS_NS = ["pipeline", "servers"];
const GITHUB_NS = ["pipeline", "github"];

export default function NewIssuePage() {
  const router = useRouter();
  const [title, setTitle] = useState("");
  const [issue, setIssue] = useState("");
  const [mode, setMode] = useState<EditorMode>("write");
  const [error, setError] = useState<string | null>(null);
  // Repo picker: GitHub's "my repos" list (GET /user/repos) joined with the
  // workspace's local OpenCode projects — entries are marked cloned or
  // "not cloned — will clone on first run". Value = workspace-relative path.
  const [repoEntries, setRepoEntries] = useState<RepoEntry[]>([]);
  const [repo, setRepo] = useState("");
  const [reposError, setReposError] = useState<string | null>(null);
  // Edit mode (?edit=<thread_id>): prefilled from the thread's state;
  // submitting restarts the pipeline with the edited issue (the thread is
  // paused at an escalation decision point).
  const [editId, setEditId] = useState<string | null>(null);
  const [editLoaded, setEditLoaded] = useState(false);
  // Navigation is instantaneous now; this only blocks a double-click from
  // creating two threads (no busy UI — there is nothing to wait for).
  const submittingRef = useRef(false);

  useEffect(() => {
    const id = new URLSearchParams(window.location.search).get("edit");
    if (!id) return;
    setEditId(id);
    (async () => {
      try {
        const res = await fetch(`/api/aegra/threads/${id}/state`);
        if (!res.ok) throw new Error(`thread state fetch failed: ${res.status}`);
        const st = await res.json();
        setTitle(st.values?.title ?? "");
        setIssue(st.values?.issue ?? "");
        setRepo(st.values?.repo ?? "");
        // Pre-select the thread's current config (pin name, else default).
        // Best-effort: a stale name degrades gracefully (the factory falls
        // through to the store default when a pinned name is missing).
        try {
          const pins = await storeSearch(PINS_NS, 500);
          const pin = pins.find((p) => p.key === id)?.value as
            | { name?: string; config?: { name?: string } }
            | undefined;
          const current = pin?.name ?? pin?.config?.name ?? null;
          if (current) setConfigChoice(current);
        } catch {
          // Pre-selection is best-effort; "" (Default) stays.
        }
        setEditLoaded(true);
      } catch (e) {
        setError(String(e));
        setEditLoaded(true);
      }
    })();
  }, []);

  // Repo options: GitHub's "my repos" list joined with the workspace's local
  // OpenCode projects. Best-effort — an unreachable source just shrinks the
  // picker (the backend fails loudly at run time if a repo is missing).
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const [serverItems, ghItems] = await Promise.all([
          storeSearch(SERVERS_NS, 10),
          storeSearch(GITHUB_NS, 5),
        ]);
        if (cancelled) return;

        // Local checkouts: dev server's OpenCode projects under the workspace.
        const localRels: string[] = [];
        const dev = serverItems.find((i) => i.key === "dev");
        const v = (dev?.value ?? {}) as {
          url?: string;
          password?: string;
          workspace?: string;
          repo_directory?: string;
        };
        if (v.url) {
          const workspace = v.workspace ?? v.repo_directory ?? "";
          const res = await fetch("/api/servers/projects", {
            method: "POST",
            headers: { "content-type": "application/json" },
            body: JSON.stringify({ url: v.url, password: v.password ?? "", workspace }),
          });
          if (res.ok && !cancelled) {
            const data = (await res.json()) as { repos?: string[] };
            localRels.push(...(data.repos ?? []));
          }
        }

        // GitHub's repo list (all repos the token's account owns).
        const token = ((ghItems.find((i) => i.key === "config")?.value ?? {}) as {
          token?: string;
        }).token;
        const ghRepos: { name: string; private: boolean }[] = [];
        if (token) {
          const res = await fetch("/api/github/repos", {
            method: "POST",
            headers: { "content-type": "application/json" },
            body: JSON.stringify({ token }),
          });
          if (res.ok && !cancelled) {
            const data = (await res.json()) as { repos?: { name: string; private: boolean }[] };
            ghRepos.push(...(data.repos ?? []));
          } else if (!cancelled) {
            setReposError(`repo list unavailable: ${(await res.text()).slice(0, 120)}`);
          }
        }

        // Merge: local checkouts keep their relative path; GitHub-only repos
        // get their bare name as the clone target (workspace/<name>).
        const byName = new Map<string, RepoEntry>();
        const basename = (rel: string) => rel.replace(/\\/g, "/").split("/").filter(Boolean).pop() ?? rel;
        for (const rel of localRels) {
          byName.set(basename(rel), { name: basename(rel), rel, private: false, cloned: true });
        }
        for (const r of ghRepos) {
          const existing = byName.get(r.name);
          if (existing) {
            existing.private = r.private;
          } else {
            byName.set(r.name, { name: r.name, rel: r.name, private: r.private, cloned: false });
          }
        }
        if (!cancelled) {
          setRepoEntries([...byName.values()].sort((a, b) => a.name.localeCompare(b.name)));
        }
      } catch (e) {
        if (!cancelled) setReposError(String(e));
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  // Pipeline config choice: "" = follow the store default at run time,
  // otherwise a config name to pin this issue to. In edit mode it pre-selects
  // the thread's current config; submitting restarts with the selection.
  const [configNames, setConfigNames] = useState<string[]>([]);
  const [defaultName, setDefaultName] = useState<string | null>(null);
  const [configChoice, setConfigChoice] = useState("");

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const [cfgItems, metaItems] = await Promise.all([
          storeSearch(CONFIGS_NS, 300),
          storeSearch(META_NS, 50),
        ]);
        if (cancelled) return;
        setConfigNames(cfgItems.map((i) => String(i.key)).sort());
        setDefaultName(
          (metaItems.find((i) => i.key === "default")?.value as
            | { name?: string }
            | undefined)?.name ?? null,
        );
      } catch {
        // Store unreachable: the selector just offers "Default".
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (!issue.trim()) return; // `required` blocks empty natively; belt & braces
    if (repoEntries.length > 0 && !repo) {
      setError("Pick a repo for this issue.");
      return;
    }
    if (submittingRef.current) return;
    submittingRef.current = true;
    setError(null);
    try {
      if (editId) {
        // Edit mode: the thread is paused at the escalation decision point —
        // resume it with restart + the edited issue/title. If the decision
        // point is gone (decided elsewhere), just save the edits.
        const sRes = await fetch(`/api/aegra/threads/${editId}/state`);
        if (!sRes.ok) throw new Error(`state fetch failed: ${sRes.status}`);
        const st = await sRes.json();
        const hasEscalation = (st.interrupts ?? []).some(
          (i: { value?: { kind?: string } }) => i.value?.kind === "escalation",
        );
        if (hasEscalation) {
          // Apply the config selection BEFORE the restart resumes: re-pin
          // the thread (no snapshot — the factory re-resolves and snapshots
          // the chosen config when the restarted run begins). "" = follow
          // the store default.
          const target = configChoice || defaultName;
          if (target) {
            await storePut(PINS_NS, editId, { name: target });
          }
          const rRes = await fetch(`/api/aegra/threads/${editId}/runs/stream`, {
            method: "POST",
            headers: { "content-type": "application/json" },
            body: JSON.stringify({
              assistant_id: "pipeline",
              stream_mode: ["updates"],
              // Run survives the imminent navigation; the thread page polls.
              on_disconnect: "continue",
              command: {
                resume: {
                  action: "restart",
                  issue: issue.trim(),
                  title: title.trim() || undefined,
                  repo: repo || undefined,
                },
              },
            }),
          });
          if (!rRes.ok)
            throw new Error(
              `restart failed: ${rRes.status} ${(await rRes.text()).slice(0, 200)}`,
            );
        } else {
          const uRes = await fetch(`/api/aegra/threads/${editId}/state`, {
            method: "POST",
            headers: { "content-type": "application/json" },
            body: JSON.stringify({
              values: {
                issue: issue.trim(),
                title: title.trim() || undefined,
                repo: repo || undefined,
              },
            }),
          });
          if (!uRes.ok)
            throw new Error(
              `update failed: ${uRes.status} ${(await uRes.text()).slice(0, 200)}`,
            );
        }
        router.push(`/issues/${editId}`);
        return;
      }

      // 1. create the thread
      const tRes = await fetch("/api/aegra/threads", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ metadata: { graph: "pipeline" } }),
      });
      if (!tRes.ok) throw new Error(`thread create failed: ${tRes.status}`);
      const thread = await tRes.json();

      // 2. pin the chosen config BEFORE the run starts, so the factory
      //    snapshots exactly this config for the thread's whole life.
      //    "" = no pin: follow whatever the store default is at run time.
      if (configChoice) {
        await storePut(PINS_NS, thread.thread_id, { name: configChoice });
      }

      // 3. start the run in the background and navigate immediately — the
      //    issue page polls state and shows the stage indicator while it runs
      //    (runs/wait would block here until the gate interrupts).
      const rRes = await fetch(`/api/aegra/threads/${thread.thread_id}/runs`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          assistant_id: "pipeline",
          input: {
            title: title.trim(),
            issue: issue.trim(),
            repo: repo || undefined,
            plan: "",
            gate: null,
            feedback: null,
            round: 0,
            status: "planning",
          },
        }),
      });
      if (!rRes.ok)
        throw new Error(`run start failed: ${rRes.status} ${(await rRes.text()).slice(0, 200)}`);

      router.push(`/issues/${thread.thread_id}`);
    } catch (err) {
      // Re-arm so a failed submit can be retried.
      submittingRef.current = false;
      setError(String(err));
    }
  }

  const tabClass = (active: boolean) =>
    `rounded-md px-3 py-1 text-sm font-medium ${
      active
        ? "bg-muted text-foreground"
        : "text-muted-foreground hover:text-foreground"
    }`;

  return (
    <form
      onSubmit={submit}
      aria-label="New issue"
      className="flex h-[calc(100dvh-6.25rem)] min-h-[24rem] flex-col gap-3"
    >
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold tracking-tight">
            {editId !== null ? "Edit issue" : "New issue"}
          </h1>
          {editId !== null && (
            <p className="text-sm text-muted-foreground">
              Saving restarts the pipeline with the edited issue and the selected
              config.
            </p>
          )}
        </div>
        <div
          role="group"
          aria-label="Editor mode"
          className="flex rounded-lg border border-border-strong p-0.5"
        >
          <button
            type="button"
            aria-pressed={mode === "write"}
            onClick={() => setMode("write")}
            className={tabClass(mode === "write")}
          >
            Write
          </button>
          <button
            type="button"
            aria-pressed={mode === "preview"}
            onClick={() => setMode("preview")}
            className={tabClass(mode === "preview")}
          >
            Preview
          </button>
        </div>
      </div>

      <div>
        <label htmlFor="issue-title" className="mb-1 block text-sm font-medium">
          Title <span className="text-danger" aria-hidden="true">*</span>
        </label>
        <input
          id="issue-title"
          name="title"
          value={title}
          onChange={(e) => setTitle(e.target.value)}
          placeholder="e.g. Add rate limiting to /api/build"
          required
          className="w-full rounded-lg border border-border-strong bg-card px-3 py-2 text-base outline-none focus:border-accent"
        />
      </div>

      <div>
        <label htmlFor="issue-repo" className="mb-1 block text-sm font-medium">
          Repo{" "}
          {repoEntries.length > 0 && (
            <span className="text-danger" aria-hidden="true">
              *
            </span>
          )}
        </label>
        <select
          id="issue-repo"
          name="repo"
          value={repo}
          onChange={(e) => setRepo(e.target.value)}
          className="w-full rounded-lg border border-border-strong bg-card px-3 py-2 text-sm outline-none focus:border-accent"
        >
          <option value="">
            {repoEntries.length > 0 ? "Pick a repo…" : "No repos loaded"}
          </option>
          {repoEntries.map((entry) => (
            <option key={entry.rel} value={entry.rel}>
              {entry.name}
              {entry.private ? " · private" : ""}
              {entry.cloned ? "" : " · not cloned — will clone on first run"}
            </option>
          ))}
          {repo !== "" && !repoEntries.some((e) => e.rel === repo) && (
            <option value={repo}>
              {repo.replace(/\\/g, "/").split("/").filter(Boolean).pop() ?? repo}
            </option>
          )}
        </select>
        <p className="mt-1 text-xs text-muted-foreground">
          Your GitHub repos — cloned ones show their workspace path; others are
          cloned into the workspace on the first run.
          {reposError && <span className="text-danger"> · {reposError}</span>}
        </p>
      </div>

      <div>
        <label htmlFor="config-choice" className="mb-1 block text-sm font-medium">
          Pipeline config
        </label>
        <select
          id="config-choice"
          name="config"
          value={configChoice}
          onChange={(e) => setConfigChoice(e.target.value)}
          className="rounded-lg border border-border-strong bg-card px-3 py-2 text-sm outline-none focus:border-accent"
        >
          <option value="">
            {defaultName ? `Default (${defaultName})` : "Default"}
          </option>
          {configNames.map((name) => (
            <option key={name} value={name}>
              {name}
            </option>
          ))}
        </select>
      </div>

      <div className="flex min-h-0 flex-1 flex-col">
        <label htmlFor="issue" className="mb-1 block text-sm font-medium">
          Issue description
        </label>
        {mode === "write" ? (
          <textarea
            id="issue"
            name="issue"
            value={issue}
            onChange={(e) => setIssue(e.target.value)}
            placeholder={"What should change, and why?\n\n- Acceptance criteria\n- Constraints"}
            required
            className="w-full flex-1 resize-vertical rounded-lg border border-border-strong bg-card px-3 py-2 text-sm leading-relaxed outline-none focus:border-accent"
          />
        ) : (
          <div
            aria-label="Markdown preview"
            className="w-full flex-1 overflow-auto rounded-lg border border-border bg-card px-4 py-3"
          >
            {issue.trim() ? (
              <Markdown content={issue} />
            ) : (
              <p className="text-sm text-muted-foreground">(nothing to preview)</p>
            )}
          </div>
        )}
      </div>

      {error && (
        <p
          role="alert"
          className="flex items-center gap-2 rounded-lg border border-danger/40 bg-danger/10 px-3 py-2 text-sm text-danger"
        >
          <IconAlertTriangle size={14} />
          {error}
        </p>
      )}

      <div className="flex justify-end gap-2">
        <button
          type="button"
          onClick={() => router.back()}
          className="rounded border border-border-strong px-3 py-1.5 text-sm text-muted-foreground hover:text-foreground"
        >
          Cancel
        </button>
        <button
          type="submit"
          disabled={editId !== null && !editLoaded}
          className="rounded bg-accent px-4 py-1.5 text-sm font-medium text-accent-foreground disabled:opacity-60"
        >
          {editId !== null ? "Save & restart" : "Submit issue"}
        </button>
      </div>
    </form>
  );
}