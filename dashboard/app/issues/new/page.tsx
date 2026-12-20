"use client";

import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { Markdown } from "@/components/markdown";
import { IconAlertTriangle } from "@/components/icons";
import { AUTO_MODEL, CuratedModelSelect, useCuratedModels } from "@/components/model-select";
import { storeGet, storePut, storeSearch } from "@/lib/store";
import { syncBaseConfig } from "@/lib/base-sync";
import { createThreadWithNumericId } from "@/lib/thread-id";

type EditorMode = "write" | "preview";

const CONFIGS_NS = ["pipeline", "configs"];
const META_NS = ["pipeline", "meta"];
const PINS_NS = ["pipeline", "pins"];
// The draft index (pipeline/drafts) — one item per draft thread, so the
// Issues page's "Not in queue" list is exhaustive without a thread fan-out.
const DRAFTS_NS = ["pipeline", "drafts"];
// The thread mirror (pipeline/threads) — one item per thread carrying the
// display fields the Issues page's "All issues" list reads (title/issue/
// repo/status/round + the interrupt flag), so listing EVERY issue never
// fans out over thread states. The worker's reconcile pass keeps the items
// converged to the checkpoints; this page upserts its own at create/edit so
// a new issue shows with its title immediately.
const THREADS_NS = ["pipeline", "threads"];
// Mirrors the worker's MIRROR_ISSUE_CAP (queue_worker.py): the list only
// ever displays the issue's first line, and the mirror rides every poll.
const MIRROR_ISSUE_CAP = 2000;
// The stage kinds an issue's model override applies to (the agent stages).
const AGENT_STAGE_KINDS = new Set(["plan", "implement", "review", "test", "pr"]);

export default function NewIssuePage() {
  const router = useRouter();
  const [title, setTitle] = useState("");
  const [issue, setIssue] = useState("");
  const [mode, setMode] = useState<EditorMode>("write");
  const [error, setError] = useState<string | null>(null);
  // Edit mode (?edit=<thread_id>): prefilled from the thread's state;
  // escalated threads resume with restart on submit (the thread is paused
  // at an escalation decision point), DRAFT threads save in place with the
  // config re-pinned — nothing runs until the issue is queued/started.
  const [editId, setEditId] = useState<string | null>(null);
  const [editLoaded, setEditLoaded] = useState(false);
  // The edited thread's status (edit mode): a DRAFT issue saves in place
  // (config re-pinned, no run), while an escalated one restarts on save.
  const [editStatus, setEditStatus] = useState<string | null>(null);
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
        setBaseBranch(st.values?.base_branch ?? "");
        setTargetBranch(st.values?.target_branch ?? "");
        // The thread's status decides the save behavior (draft = save in
        // place; escalated = restart) and the header/button copy below.
        setEditStatus(st.values?.status ?? "");
        // Pre-select the thread's current config (pin name, else default) and
        // its model override (the pinned snapshot's agent-stage work.model),
        // so resubmitting preserves both. Best-effort: a stale name degrades
        // gracefully (the factory falls through to the store default).
        try {
          const pins = await storeSearch(PINS_NS, 500);
          const pin = pins.find((p) => p.key === id)?.value as
            | {
                name?: string;
                config?: {
                  name?: string;
                  stages?: { kind?: string; work?: { model?: string } }[];
                };
              }
            | undefined;
          const current = pin?.name ?? pin?.config?.name ?? null;
          if (current) setConfigChoice(current);
          const stages = pin?.config?.stages ?? [];
          const agentStage = stages.find((s) => AGENT_STAGE_KINDS.has(String(s.kind)));
          const override = agentStage?.work?.model;
          if (typeof override === "string" && override.trim()) {
            setModelChoice(override.trim());
          }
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

  // Duplicate mode (?duplicate=<thread_id>): pre-fill title/description/repo
  // from an existing (typically cancelled) issue, but as a NEW issue — editId
  // stays null, so submitting creates a fresh thread.
  useEffect(() => {
    const id = new URLSearchParams(window.location.search).get("duplicate");
    if (!id) return;
    (async () => {
      try {
        const res = await fetch(`/api/aegra/threads/${id}/state`);
        if (!res.ok) return;
        const st = await res.json();
        setTitle(st.values?.title ?? "");
        setIssue(st.values?.issue ?? "");
        setRepo(st.values?.repo ?? "");
        setBaseBranch(st.values?.base_branch ?? "");
        setTargetBranch(st.values?.target_branch ?? "");
      } catch {
        // Pre-fill is best-effort; the form stays usable.
      }
    })();
  }, []);

  // Repo picker: the curated selection stored by the settings page
  // (pipeline/meta -> repos). This page makes NO repo API calls — whether a
  // picked repo is cloned in a workspace is checked at run time (missing
  // repos are cloned on the first stage that needs them).
  const [repoNames, setRepoNames] = useState<string[]>([]);
  const [repo, setRepo] = useState("");
  const [reposError, setReposError] = useState<string | null>(null);

  // Branch selections: empty = auto-detect the repo's main/master. The base
  // branch is where the issue branch is cut from; the target is what the PR
  // merges into (review diffs against it). Typos fail loudly at the first
  // work stage (the ref must exist on origin).
  const [baseBranch, setBaseBranch] = useState("");
  const [targetBranch, setTargetBranch] = useState("");

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const metaItems = await storeSearch(META_NS, 50);
        if (cancelled) return;
        const reposItem = metaItems.find((i) => i.key === "repos");
        const names = (reposItem?.value as { names?: string[] } | undefined)?.names;
        setRepoNames(Array.isArray(names) ? names : []);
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

  // Model choice: "" = follow the config (the agent stages' own work.model —
  // unset there = the server's own default); "auto" = the system picks from
  // the Settings priority list; a curated provider/model-id overrides the
  // issue's agent stages (applied to the pinned config on submit).
  const [modelChoice, setModelChoice] = useState("");
  // Issue #34: an UNTOUCHED create-page picker must not sit on a blank
  // option — once the Settings priority list loads it defaults to "auto"
  // (the system picks the least-loaded curated model). The touched flag
  // keeps the default from fighting a deliberate choice (including a
  // deliberate ""); edit mode is exempt (resubmitting preserves the
  // thread's existing pin — never silently re-pins it to auto).
  const [modelTouched, setModelTouched] = useState(false);
  const { models: curatedModels, loaded: curatedLoaded } = useCuratedModels();

  useEffect(() => {
    // Invariant: "auto" is only ever set when the curated list is NON-EMPTY
    // — exactly when CuratedModelSelect renders the auto option — so the
    // controlled select's value always matches a rendered option.
    if (
      !editId &&
      !modelTouched &&
      modelChoice === "" &&
      curatedLoaded &&
      curatedModels.length > 0
    ) {
      setModelChoice(AUTO_MODEL);
    }
  }, [editId, modelTouched, modelChoice, curatedLoaded, curatedModels]);

  // The picker's onChange marks the choice touched so the auto-default
  // effect above never overwrites a deliberate selection.
  function handleModelChange(value: string) {
    setModelTouched(true);
    setModelChoice(value);
  }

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
        // Refresh the stored "base" to the current pipeline default so
        // pinning it on submit resolves the fresh topology (runs read the
        // config from the store at run time). Fire-and-forget: filling the
        // form always takes longer than the sync lands. Silent here — the
        // pipeline page is the surface that reports sync results.
        void syncBaseConfig(cfgItems);
      } catch {
        // Store unreachable: the selector just offers "Default".
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  // Pre-select a config once known (no placeholder option): the pointer
  // target if it exists, else the first config — so the select always shows
  // a real value and submission never carries "".
  useEffect(() => {
    if (!configChoice && configNames.length > 0) {
      const target =
        defaultName && configNames.includes(defaultName)
          ? defaultName
          : configNames[0];
      setConfigChoice(target);
    }
  }, [configNames, defaultName, configChoice]);

  // Pin the issue's config, applying the model choice to the agent stages.
  // "" model = pin by name (the agent stages follow the config — unset
  // work.model there = the server's own default); "auto" pins the sentinel
  // (the system picks from the Settings priority list at every session
  // create/resume); a curated model pins that model on every agent stage,
  // so the factory runs this issue's plan/implement/review/test/pr on it.
  async function pinIssueConfig(threadId: string, configName: string, model: string) {
    if (!configName) return;
    if (!model) {
      await storePut(PINS_NS, threadId, { name: configName });
      return;
    }
    const cfgs = await storeSearch(CONFIGS_NS, 300);
    const cfg = cfgs.find((c) => c.key === configName)?.value as
      | { name?: string; stages?: Record<string, unknown>[] }
      | undefined;
    if (!cfg?.stages) {
      // Config missing — fall back to the name pin (the factory degrades to
      // the store default rather than failing the issue).
      await storePut(PINS_NS, threadId, { name: configName });
      return;
    }
    const stages = cfg.stages.map((s) =>
      AGENT_STAGE_KINDS.has(String(s.kind))
        ? { ...s, work: { ...((s.work as Record<string, unknown>) ?? {}), model } }
        : s,
    );
    await storePut(PINS_NS, threadId, { name: configName, config: { ...cfg, stages } });
  }

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    // Validation failures reveal the offending field: the pickers are hidden
    // in preview mode, so switch to Write before surfacing the error (the
    // `required` textarea is only rendered in Write mode too).
    if (!issue.trim()) {
      setMode("write"); // `required` blocks empty natively; belt & braces
      return;
    }
    if (!repo) {
      setMode("write");
      setError("Pick a repo for this issue.");
      return;
    }
    if (configNames.length > 0 && !configChoice) {
      setMode("write");
      setError("Pick a pipeline config.");
      return;
    }
    if (submittingRef.current) return;
    submittingRef.current = true;
    setError(null);
    try {
      if (editId) {
        // Edit mode: the thread is paused at the escalation decision point —
        // resume it with restart + the edited issue/title. A DRAFT thread
        // saves in place instead (config re-pinned, no run). Anything else
        // (the issue got queued/started elsewhere while the form was open)
        // is refused rather than written blindly.
        const sRes = await fetch(`/api/aegra/threads/${editId}/state`);
        if (!sRes.ok) throw new Error(`state fetch failed: ${sRes.status}`);
        const st = await sRes.json();
        const hasEscalation = (st.interrupts ?? []).some(
          (i: { value?: { kind?: string } }) => i.value?.kind === "escalation",
        );
        const threadStatus: string = st.values?.status ?? "";
        if (hasEscalation) {
          // Apply the config + model selection BEFORE the restart resumes:
          // re-pin the thread so the restarted run uses them. "" model =
          // follow the config + store default.
          const target = configChoice || defaultName;
          if (target) {
            await pinIssueConfig(editId, target, modelChoice);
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
                  base_branch: baseBranch.trim(),
                  target_branch: targetBranch.trim(),
                },
              },
            }),
          });
          if (!rRes.ok)
            throw new Error(
              `restart failed: ${rRes.status} ${(await rRes.text()).slice(0, 200)}`,
            );
        } else if (threadStatus === "draft") {
          // Draft edit: re-pin the config FIRST so a pipeline/model change
          // takes effect when the issue starts (the plain save below never
          // touches `status`, so the issue stays a draft).
          const target = configChoice || defaultName;
          if (target) {
            await pinIssueConfig(editId, target, modelChoice);
          }
          const uRes = await fetch(`/api/aegra/threads/${editId}/state`, {
            method: "POST",
            headers: { "content-type": "application/json" },
            body: JSON.stringify({
              values: {
                issue: issue.trim(),
                title: title.trim() || undefined,
                repo: repo || undefined,
                base_branch: baseBranch.trim(),
                target_branch: targetBranch.trim(),
              },
            }),
          });
          if (!uRes.ok)
            throw new Error(
              `update failed: ${uRes.status} ${(await uRes.text()).slice(0, 200)}`,
            );
          // Mirror the edit (best effort): patch the EXISTING item so the
          // list shows the new title/issue/repo without waiting for the
          // reconcile; `thread_updated_at: ""` forces its next-tick refresh.
          // No item yet — leave it to the reconcile's backfill (a partial
          // item would show fallback fields until the refresh lands).
          try {
            const cur = (await storeGet(THREADS_NS, editId)) as
              | { values?: Record<string, unknown> }
              | null;
            if (cur && typeof cur === "object") {
              await storePut(THREADS_NS, editId, {
                ...cur,
                values: {
                  ...(cur.values ?? {}),
                  issue: issue.trim().slice(0, MIRROR_ISSUE_CAP),
                  ...(title.trim() ? { title: title.trim() } : {}),
                  ...(repo ? { repo } : {}),
                },
                thread_updated_at: "",
                mirrored_at: new Date().toISOString(),
              });
            }
          } catch {
            /* best effort — the reconcile converges */
          }
        } else {
          throw new Error(
            `this issue is no longer a draft (status "${threadStatus || "unknown"}") — stop it from the queue first, or reload the page`,
          );
        }
        router.push(`/issues/${editId}`);
        return;
      }

      // 1. create the thread — with a NUMERIC id (1, 2, 3, ...) from the
      //    persisted counter (lib/thread-id.ts allocates via /api/thread-id
      //    and retries on 409) — and WITH the graph association: Aegra
      //    writes `graph_id` into the thread's metadata only when a RUN is
      //    created, and a direct state write on a never-run thread then
      //    fails 400 ("has no associated graph") — the draft write below
      //    needs the graph associated at CREATION time. (`graph` stays the
      //    dashboard's own search key for the issues list.)
      const thread = await createThreadWithNumericId();

      // 2-3. Pin the config + draft the issue — NO run is created: the
      //    thread stays a draft until the user starts it on the thread page
      //    (Start button), so no stage runs and no branch/worktree is cut
      //    for a submitted-but-unstarted issue. Any failure after the thread
      //    exists cleans the orphan up (best effort) so a failed submit
      //    never litters the issues list.
      try {
        // 2. pin the chosen config + model now, so the factory snapshots
        //    exactly this config (with the model override on the agent
        //    stages) when the thread IS started.
        //    "" config = no pin: follow whatever the store default is at run time.
        if (configChoice) {
          await pinIssueConfig(thread.thread_id, configChoice, modelChoice);
        }

        // 3. draft the issue: write the state directly (the same shape the
        //    run input used to carry, minus the run) with status "draft".
        const sRes = await fetch(`/api/aegra/threads/${thread.thread_id}/state`, {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            values: {
              title: title.trim(),
              issue: issue.trim(),
              repo: repo || undefined,
              base_branch: baseBranch.trim() || undefined,
              target_branch: targetBranch.trim() || undefined,
              plan: "",
              gate: null,
              feedback: null,
              round: 0,
              status: "draft",
            },
          }),
        });
        if (!sRes.ok)
          throw new Error(
            `draft save failed: ${sRes.status} ${(await sRes.text()).slice(0, 200)}`,
          );

        // 4. Index the draft (pipeline/drafts) so the exhaustive "Not in
        // queue" list shows it. State first, item last — the same ceremony
        // as enqueue: a failed item write lands in the catch below, which
        // deletes the orphan thread (and the worker's reconcile sweep prunes
        // any stray item the rollback misses).
        await storePut(DRAFTS_NS, thread.thread_id, {
          draft_since: new Date().toISOString(),
        });

        // 5. Mirror the display fields (pipeline/threads) so the issue shows
        // in "All issues" WITH its title immediately — no waiting for the
        // worker's reconcile. `thread_updated_at: ""` marks it "re-read me":
        // the reconcile's gate sees the mismatch and replaces the item with
        // the canonical values on its next tick. Best effort — a lost write
        // leaves a values-less row until the backfill fills it.
        try {
          await storePut(THREADS_NS, thread.thread_id, {
            values: {
              title: title.trim(),
              issue: issue.trim().slice(0, MIRROR_ISSUE_CAP),
              repo: repo || "",
              status: "draft",
              round: 0,
            },
            interrupted: false,
            thread_updated_at: "",
            mirrored_at: new Date().toISOString(),
          });
        } catch {
          /* best effort — the reconcile backfills the gap */
        }
      } catch (err) {
        try {
          await fetch(`/api/aegra/threads/${thread.thread_id}`, { method: "DELETE" });
        } catch {
          /* best effort — the original error is what the user sees */
        }
        throw err;
      }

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
      className="flex min-h-[max(24rem,calc(100dvh-6.25rem))] flex-col gap-3"
    >
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold tracking-tight">
            {editId !== null ? "Edit issue" : "New issue"}
          </h1>
          {editId !== null && (
            <p className="text-sm text-muted-foreground">
              {editStatus === "draft"
                ? "Saving updates the draft — the pipeline runs the edited issue when it starts."
                : "Saving restarts the pipeline with the edited issue and the selected config."}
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

      {/* Preview mode shows only the title + the description/preview: the
          pickers below stay mounted in React state either way (values are
          kept when toggling back to Write; submit() re-validates them). */}
      {mode === "write" && (
        <>
          <div>
            <label htmlFor="issue-repo" className="mb-1 block text-sm font-medium">
              Repo{" "}
              <span className="text-danger" aria-hidden="true">
                *
              </span>
            </label>
            <select
              id="issue-repo"
              name="repo"
              value={repo}
              onChange={(e) => setRepo(e.target.value)}
              className="w-full rounded-lg border border-border-strong bg-card px-3 py-2 text-sm outline-none focus:border-accent"
            >
              <option value="">
                {repoNames.length > 0 ? "Pick a repo…" : "No repos selected"}
              </option>
              {repoNames.map((name) => (
                <option key={name} value={name}>
                  {name}
                </option>
              ))}
              {repo !== "" && !repoNames.includes(repo) && (
                <option value={repo}>
                  {repo.replace(/\\/g, "/").split("/").filter(Boolean).pop() ?? repo}
                </option>
              )}
            </select>
            <p className="mt-1 text-xs text-muted-foreground">
              Repos curated in Settings → Issue picker repos. Missing repos are
              cloned into the workspace on the first run.
              {reposError && <span className="text-danger"> · {reposError}</span>}
            </p>
          </div>

          <div className="grid gap-3 sm:grid-cols-2">
            <div>
              <label htmlFor="base-branch" className="mb-1 block text-sm font-medium">
                Base branch
              </label>
              <input
                id="base-branch"
                name="base_branch"
                value={baseBranch}
                onChange={(e) => setBaseBranch(e.target.value)}
                placeholder="Auto (main/master)"
                spellCheck={false}
                className="w-full rounded-lg border border-border-strong bg-card px-3 py-2 text-sm outline-none focus:border-accent"
              />
              <p className="mt-1 text-xs text-muted-foreground">
                Where the issue branch is cut from.
              </p>
            </div>
            <div>
              <label htmlFor="target-branch" className="mb-1 block text-sm font-medium">
                Target branch
              </label>
              <input
                id="target-branch"
                name="target_branch"
                value={targetBranch}
                onChange={(e) => setTargetBranch(e.target.value)}
                placeholder="Auto (main/master)"
                spellCheck={false}
                className="w-full rounded-lg border border-border-strong bg-card px-3 py-2 text-sm outline-none focus:border-accent"
              />
              <p className="mt-1 text-xs text-muted-foreground">
                What the PR merges into — review diffs against it. Empty = auto.
              </p>
            </div>
          </div>

          <div className="grid gap-3 sm:grid-cols-2">
            <div>
              <label htmlFor="config-choice" className="mb-1 block text-sm font-medium">
                Pipeline config
              </label>
              <select
                id="config-choice"
                name="config"
                value={configChoice}
                onChange={(e) => setConfigChoice(e.target.value)}
                className="w-full rounded-lg border border-border-strong bg-card px-3 py-2 text-sm outline-none focus:border-accent"
              >
                {configNames.map((name) => (
                  <option key={name} value={name}>
                    {name}
                    {name === defaultName ? " (default)" : ""}
                  </option>
                ))}
              </select>
            </div>
            <div>
              <label htmlFor="model-choice" className="mb-1 block text-sm font-medium">
                Model
              </label>
              <CuratedModelSelect
                id="model-choice"
                value={modelChoice}
                onChange={handleModelChange}
                hideEmptyHint
                selectClassName="w-full rounded-lg border border-border-strong bg-card px-3 py-2 text-sm outline-none focus:border-accent"
              />
              {curatedLoaded && curatedModels.length === 0 ? (
                // Issue #34 (1b): with NO model curated in Settings the
                // "auto" option cannot honestly be offered (no pool to pick
                // from) — warn instead of letting the picker sit on a blank
                // option. Same warning palette as ModelWarningBanner;
                // mobile-safe (flex-wrap + min-w-0, no fixed widths).
                <p
                  role="status"
                  className="mt-1 flex min-w-0 flex-wrap items-center gap-1.5 rounded-lg border border-warning/40 bg-warning/5 px-3 py-2 text-sm text-warning"
                >
                  <IconAlertTriangle size={14} />
                  <span className="min-w-0">
                    No model selected — please select a model in the settings page.
                  </span>
                </p>
              ) : (
                <p className="mt-1 text-xs text-muted-foreground">
                  Models curated in Settings → Auto model priority. The default
                  is &quot;auto&quot; — the system picks the least-loaded model
                  from that list; picking one overrides this issue&apos;s agent
                  stages.
                </p>
              )}
            </div>
          </div>
        </>
      )}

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
            className="w-full min-h-64 flex-1 resize-vertical rounded-lg border border-border-strong bg-card px-3 py-2 text-base leading-relaxed outline-none focus:border-accent"
          />
        ) : (
          <div
            aria-label="Markdown preview"
            className="w-full min-h-64 flex-1 overflow-auto rounded-lg border border-border bg-card px-4 py-3"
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
          {editId !== null
            ? editStatus === "draft"
              ? "Save changes"
              : "Save & restart"
            : "Submit issue"}
        </button>
      </div>
    </form>
  );
}