"use client";

import { useParams, useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import { EscalationCard } from "@/components/escalation-card";
import { GateCard } from "@/components/gate-card";
import { StatusBadge } from "@/components/status-badge";
import { Timeline } from "@/components/timeline";
import { Markdown } from "@/components/markdown";
import { Spinner } from "@/components/spinner";
import { IconAlertTriangle, IconCheckCircle, IconPause, IconX } from "@/components/icons";
import { storeSearch } from "@/lib/store";
import type { PipelineConfig, StageConfig } from "@/lib/pipeline";
import { streamRun } from "@/lib/sse";

interface ThreadState {
  values: {
    issue?: string;
    title?: string;
    repo?: string;
    plan?: string;
    test_output?: string;
    verify_output?: string;
    review_findings?: string[];
    pr_number?: number;
    pr_url?: string;
    deploy_output?: string;
    branch?: string;
    /** OpenCode session ids per stage (review: reviewers are "review:0", …). */
    sessions?: Record<string, string>;
    status?: string;
    round?: number;
    gate?: { action: string; note: string | null } | null;
    feedback?: string | null;
    /** Checkpointed run-activity history (full history, across reloads). */
    timeline?: { node: string; at?: string; delta: Record<string, unknown> }[];
  };
  next: string[];
  interrupts: { id: string; value: Record<string, unknown> }[];
}

// Shown when the pinned config can't be resolved (empty store, store down).
const FALLBACK_STAGES: StageConfig[] = [{ id: "plan", kind: "plan" }];

export default function ThreadDetailPage() {
  const params = useParams<{ id: string }>();
  const router = useRouter();
  const threadId = params.id;

  const [state, setState] = useState<ThreadState | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [acting, setActing] = useState(false);
  const [stages, setStages] = useState<StageConfig[] | null>(null);
  const [configName, setConfigName] = useState<string | null>(null);
  // Server URLs per role (session links) + GitHub owner (commits link).
  const [serverUrls, setServerUrls] = useState<Record<string, string>>({});
  const [ghOwner, setGhOwner] = useState<string | null>(null);
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const actingRef = useRef(false);

  const refresh = useCallback(async () => {
    try {
      const res = await fetch(`/api/aegra/threads/${threadId}/state`);
      if (!res.ok) throw new Error(`state fetch failed: ${res.status}`);
      const next = (await res.json()) as ThreadState;
      setState(next);
      setError(null);
      return next;
    } catch (e) {
      setError(String(e));
      return null;
    }
  }, [threadId]);

  // Load + poll while a run is in flight. The acting ref matters: right after
  // a gate decision the stale state still carries the old interrupt, which
  // would otherwise freeze the poller (and the stage indicator) for the whole
  // reject-loop run.
  useEffect(() => {
    refresh();
    pollRef.current = setInterval(() => {
      setState((cur) => {
        const running =
          actingRef.current ||
          (cur && cur.next.length > 0 && cur.interrupts.length === 0);
        if (running) refresh();
        return cur;
      });
    }, 2_000);
    return () => {
      if (pollRef.current) clearInterval(pollRef.current);
    };
  }, [refresh]);

  // The thread's pipeline config, mirroring the server's resolution order:
  // pinned snapshot > pinned name > legacy version pin > default pointer >
  // legacy latest pointer. Drives the node-name panels.
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const items = await storeSearch(["pipeline"], 300);
        const pin = items.find((i) => i.namespace.includes("pins") && i.key === threadId);
        const pinVal = pin?.value as
          | { name?: string; config?: PipelineConfig; version?: number }
          | undefined;
        let cfg: PipelineConfig | undefined;
        let label: string | null = null;
        if (pinVal?.config) {
          cfg = pinVal.config;
          label = pinVal.config.name ?? null;
        } else if (pinVal?.name) {
          label = pinVal.name;
          cfg = items.find(
            (i) => i.namespace.includes("configs") && i.key === pinVal.name,
          )?.value as PipelineConfig | undefined;
        } else if (pinVal?.version != null) {
          label = `v${pinVal.version}`;
          cfg = items.find(
            (i) => i.namespace.includes("versions") && i.key === `v${pinVal.version}`,
          )?.value as PipelineConfig | undefined;
        } else {
          const defName = (
            items.find(
              (i) => i.namespace.includes("meta") && i.key === "default",
            )?.value as { name?: string } | undefined
          )?.name;
          if (defName) {
            label = defName;
            cfg = items.find(
              (i) => i.namespace.includes("configs") && i.key === defName,
            )?.value as PipelineConfig | undefined;
          } else {
            const legacyV = (
              items.find(
                (i) => i.namespace.includes("meta") && i.key === "latest",
              )?.value as { version?: number } | undefined
            )?.version;
            if (legacyV != null) {
              label = `v${legacyV}`;
              cfg = items.find(
                (i) => i.namespace.includes("versions") && i.key === `v${legacyV}`,
              )?.value as PipelineConfig | undefined;
            }
          }
        }
        if (!cancelled) {
          setStages(cfg?.stages ?? null);
          setConfigName(label);
        }

        // Server URLs (for the session links) + GitHub owner (for the commits
        // link) ride along on the same store read.
        const urls: Record<string, string> = {};
        let owner: string | null = null;
        for (const i of items) {
          const v = (i.value ?? {}) as Record<string, unknown>;
          if (i.namespace.includes("servers") && typeof v.url === "string" && v.url) {
            urls[String(i.key)] = v.url;
          }
          if (i.namespace.includes("github") && i.key === "config" && typeof v.owner === "string") {
            owner = v.owner;
          }
        }
        if (!cancelled) {
          setServerUrls(urls);
          setGhOwner(owner);
        }
      } catch {
        if (!cancelled) {
          setStages(null);
          setConfigName(null);
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [threadId]);

  // One resume channel for both interrupt kinds: gate decisions
  // ({action, note}) and escalation decisions ({action, issue?}).
  async function decide(decision: { action: string; note?: string | null; issue?: string }) {
    setActing(true);
    actingRef.current = true;
    setError(null);
    const controller = new AbortController();
    try {
      // Drain the resumed run's stream: liveness + early error surfacing.
      // Run activity itself comes from the checkpointed state timeline
      // (the poller refreshes while ``actingRef`` is set), so the history
      // survives reloads instead of living only in this browser session.
      for await (const _evt of streamRun(
        threadId,
        { command: { resume: decision } },
        controller.signal,
      )) {
        // intentionally empty — state polling renders the activity
      }
    } catch (e) {
      // Disconnects are normal for long gate waits — fall back to state poll.
      setError(`stream ended: ${e}`);
    } finally {
      controller.abort();
      setActing(false);
      actingRef.current = false;
      await refresh();
    }
  }

  const values = state?.values ?? {};
  const interrupts = state?.interrupts ?? [];
  const interrupt = interrupts[0];

  // Panel highlighting, derived before the early return so the auto-open
  // effect below can run unconditionally:
  // - a pending gate highlights ITS panel and the node it reviews (the stage
  //   compiled right before it) and opens both;
  // - the node currently executing (the run's next node while no interrupt
  //   is up) gets its own accent highlight.
  const stageList = stages ?? FALLBACK_STAGES;
  const interruptKind = interrupt
    ? ((interrupt.value as { kind?: string }).kind ?? null)
    : null;
  const gateIdx =
    interruptKind !== null && interruptKind !== "escalation"
      ? stageList.findIndex((s) => s.kind === "gate" && s.id === interruptKind)
      : -1;
  const pendingGateId = gateIdx >= 0 ? stageList[gateIdx].id : null;
  const pendingSubjectId = gateIdx > 0 ? stageList[gateIdx - 1].id : null;
  const status = values.status ?? "";
  const runningId =
    interrupts.length === 0 && status !== "done" && status !== "cancelled"
      ? (state?.next?.[0] ?? null)
      : null;

  // Auto-open the pending gate's panel AND its subject node's panel, so the
  // decision context is visible without hunting through collapsed panels.
  // Keyed on the interrupt id: collapsing a panel afterwards is respected
  // (the effect only fires when a NEW interrupt arrives / stages load).
  useEffect(() => {
    if (!pendingGateId) return;
    for (const id of [pendingGateId, pendingSubjectId]) {
      if (!id) continue;
      const el = document.getElementById(`panel-${id}`) as HTMLDetailsElement | null;
      if (el) el.open = true;
    }
  }, [interrupt?.id, pendingGateId, pendingSubjectId, stages]);

  if (!state && !error) {
    return (
      <div className="flex items-center justify-center gap-2 py-16 text-sm text-muted-foreground">
        <Spinner label="Loading thread" />
        Loading…
      </div>
    );
  }
  if (error && !state) {
    return (
      <p
        role="alert"
        className="flex items-center gap-2 rounded-lg border border-danger/40 bg-danger/10 px-3 py-2 text-sm text-danger"
      >
        <IconAlertTriangle size={14} />
        {error}
      </p>
    );
  }

  return (
    <div className="mx-auto max-w-5xl space-y-4">
      <div className="flex items-center justify-between gap-3">
        <div className="min-w-0">
          <h1 className="truncate text-lg font-semibold tracking-tight">
            {values.title?.trim() || values.issue?.split("\n")[0]?.trim() || "Issue"}
          </h1>
          <p className="font-mono text-xs text-muted-foreground">{threadId}</p>
        </div>
        <div className="flex items-center gap-2">
          {values.repo && (
            <span
              className="text-xs text-muted-foreground"
              title="Repo this issue works on (workspace-relative)"
            >
              repo: <span className="font-mono">{values.repo}</span>
            </span>
          )}
          {configName && (
            <span
              className="text-xs text-muted-foreground"
              title="Pipeline config this thread runs"
            >
              config: <span className="font-mono">{configName}</span>
            </span>
          )}
          {values.status && <StatusBadge status={values.status} />}
        </div>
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

      {/* Live status for screen readers while a decision runs. */}
      <p aria-live="polite" className="visually-hidden">
        {acting ? "Running" : ""}
      </p>

      <StageIndicator
        values={values}
        next={state?.next ?? []}
        interrupts={interrupts}
        acting={acting}
      />

      {/* Escalation decision point: the pipeline paused waiting for the
          human's call (continue / restart / edit+restart / cancel). */}
      {interrupt &&
        (interrupt.value as { kind?: string }).kind === "escalation" && (
          <EscalationCard
            interruptId={interrupt.id}
            payload={interrupt.value as {
              gate?: string;
              previous?: string;
              node?: string;
              reason?: string;
              error?: string;
              issue?: string;
              round?: number;
            }}
            onDecide={decide}
            onEditIssue={() => router.push(`/issues/new?edit=${threadId}`)}
          />
        )}

      {/* The issue itself — the first "node" panel (minimized by default,
          like the pipeline nodes): title, description, repo. */}
      <details id="panel-issue" className="rounded-lg border border-border bg-card p-4">
        <summary className="cursor-pointer text-sm font-medium">
          <span className="font-mono text-xs text-accent">issue</span>{" "}
          <span className="text-xs font-normal text-muted-foreground">(description)</span>
          {values.title?.trim() && (
            <span className="ms-2 text-xs text-muted-foreground">
              {values.title.trim()}
            </span>
          )}
        </summary>
        <div className="mt-2">
          {values.issue ? (
            <Markdown content={values.issue} />
          ) : (
            <p className="text-sm text-muted-foreground">(no description)</p>
          )}
          {values.repo && (
            <p className="mt-2 text-xs text-muted-foreground">
              repo: <span className="font-mono">{values.repo}</span>
            </p>
          )}
        </div>
      </details>

      {/* One collapsed panel per pipeline node, labeled by node name; the run
          activity below stays expanded. Click a header to maximize. The gate
          decision UI lives inside the gate panel — the indicator's "Open gate"
          button expands it. Nothing jumps between pages. */}
      {(stages ?? FALLBACK_STAGES).map((stage) => {
        const pending = pendingGateId === stage.id;
        const isSubject = pendingGateId !== null && stage.id === pendingSubjectId;
        const isRunning = stage.id === runningId;
        const border =
          pending || isSubject
            ? "border-warning/60"
            : isRunning
              ? "border-accent"
              : "border-border";
        return (
          <details
            key={stage.id}
            id={`panel-${stage.id}`}
            className={`rounded-lg border bg-card p-4 ${border}`}
          >
            <summary className="cursor-pointer text-sm font-medium">
              <span
                className={`me-1.5 inline-block size-2 rounded-full align-middle ${
                  KIND_DOT[stage.kind] ?? "bg-muted-foreground"
                }`}
                title={stage.kind}
                aria-label={`${stage.kind} stage`}
              />
              <span className="font-mono text-xs text-accent">{stage.id}</span>
              {pending && (
                <span className="ms-2 text-xs font-medium text-warning">
                  awaiting decision
                </span>
              )}
              {isSubject && (
                <span className="ms-2 text-xs font-medium text-warning">
                  up for review at {pendingGateId}
                </span>
              )}
              {isRunning && (
                <span className="ms-2 inline-flex items-center gap-1.5 text-xs font-medium text-accent">
                  <span
                    className="inline-block size-1.5 animate-pulse rounded-full bg-accent"
                    aria-hidden="true"
                  />
                  running…
                </span>
              )}
            </summary>
            <div className="mt-2">
              {stage.kind === "plan" &&
                (values.plan ? (
                  <Markdown content={values.plan} />
                ) : (
                  <p className="text-sm text-muted-foreground">(no plan yet)</p>
                ))}
              {stage.kind === "implement" &&
                (values.branch ? (
                  <div className="space-y-1">
                    <p className="text-sm text-muted-foreground">
                      Branch:{" "}
                      <span className="font-mono text-xs text-foreground">{values.branch}</span>{" "}
                      — implementation commits land here (see run activity).
                    </p>
                    {ghOwner && repoBasename(values.repo) && (
                      <p className="text-xs">
                        <a
                          href={`https://github.com/${ghOwner}/${repoBasename(values.repo)}/commits/${encodeURIComponent(values.branch)}`}
                          target="_blank"
                          rel="noreferrer"
                          className="text-accent underline"
                        >
                          View commits on GitHub ↗
                        </a>
                      </p>
                    )}
                  </div>
                ) : (
                  <p className="text-sm text-muted-foreground">(not started)</p>
                ))}
              {stage.kind === "verify" &&
                (values.verify_output ? (
                  <div className="space-y-1">
                    <p className="text-xs text-muted-foreground">Latest CI output (tail):</p>
                    <pre className="overflow-x-auto rounded border border-border bg-muted px-3 py-2 text-xs">
                      {values.verify_output}
                    </pre>
                    <FullOutputSection threadId={threadId} stageId={stage.id} />
                  </div>
                ) : (
                  <p className="text-sm text-muted-foreground">(no CI run yet)</p>
                ))}
              {stage.kind === "review" &&
                (values.review_findings === undefined ? (
                  <p className="text-sm text-muted-foreground">(not reviewed yet)</p>
                ) : values.review_findings.length === 0 ? (
                  <p className="text-sm text-success">Clean review — no findings.</p>
                ) : (
                  <ul className="space-y-1">
                    {values.review_findings.map((finding, i) => (
                      <li key={i} className="text-sm text-muted-foreground">
                        • {finding}
                      </li>
                    ))}
                  </ul>
                ))}
              {stage.kind === "test" &&
                (values.test_output ? (
                  <Markdown content={values.test_output} />
                ) : (
                  <p className="text-sm text-muted-foreground">(no output yet)</p>
                ))}
              {stage.kind === "pr" &&
                (values.pr_url ? (
                  <p className="text-sm">
                    PR:{" "}
                    <a
                      href={values.pr_url}
                      target="_blank"
                      rel="noreferrer"
                      className="text-accent underline"
                    >
                      {values.pr_url}
                    </a>
                  </p>
                ) : (
                  <p className="text-sm text-muted-foreground">(no PR yet)</p>
                ))}
              {stage.kind === "deploy" &&
                (values.deploy_output ? (
                  <div className="space-y-1">
                    <p className="text-xs text-muted-foreground">Deploy output (tail):</p>
                    <pre className="overflow-x-auto rounded border border-border bg-muted px-3 py-2 text-xs">
                      {values.deploy_output}
                    </pre>
                    <FullOutputSection threadId={threadId} stageId={stage.id} />
                  </div>
                ) : (
                  <p className="text-sm text-muted-foreground">(not deployed yet)</p>
                ))}
              {stage.kind === "gate" &&
                (pending && interrupt ? (
                  <GateCard
                    interruptId={interrupt.id}
                    payload={
                      interrupt.value as {
                        kind?: string;
                        round?: number;
                        release?: boolean;
                      }
                    }
                    onDecide={decide}
                  />
                ) : values.gate ? (
                  <p className="text-sm">
                    decision: <strong>{values.gate.action}</strong>
                    {values.gate.note ? ` — “${values.gate.note}”` : ""}
                  </p>
                ) : (
                  <p className="text-sm text-muted-foreground">(no decision yet)</p>
                ))}
              {/* OpenCode web-UI link for this stage's session(s): watch the
                  agent work live (the web UI asks for the server password). */}
              {sessionsForStage(values.sessions, stage.id).length > 0 && (
                <p className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs">
                  <span className="text-muted-foreground">agent session:</span>
                  {sessionsForStage(values.sessions, stage.id).map(([key, sid]) => {
                    const base = serverUrls[roleForStage(stage)];
                    return base ? (
                      <a
                        key={key}
                        href={`${base.replace(/\/$/, "")}/session/${sid}`}
                        target="_blank"
                        rel="noreferrer"
                        className="text-accent underline"
                        title="Opens in the OpenCode web UI (asks for the server password) — watch the agent work live"
                      >
                        {key === stage.id ? "Open session ↗" : `${key} ↗`}
                      </a>
                    ) : (
                      <span
                        key={key}
                        className="font-mono text-muted-foreground"
                        title="No server URL configured for this stage's role"
                      >
                        {sid}
                      </span>
                    );
                  })}
                </p>
              )}
            </div>
          </details>
        );
      })}

      <Timeline entries={state?.values.timeline ?? []} />
    </div>
  );
}

/** Expand a node panel by id and bring it into view (reduced-motion aware). */
function openNodePanel(id: string) {
  const el = document.getElementById(`panel-${id}`) as HTMLDetailsElement | null;
  if (!el) return;
  el.open = true;
  el.scrollIntoView({
    behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth",
    block: "center",
  });
}

/** Kind -> dot color: the panel header shows the node id + this dot instead
 * of the redundant "(kind)" text (the kind stays discoverable via title). */
const KIND_DOT: Record<string, string> = {
  plan: "bg-accent",
  implement: "bg-accent",
  review: "bg-accent",
  test: "bg-accent",
  pr: "bg-accent",
  verify: "bg-success",
  deploy: "bg-success",
  gate: "bg-warning",
  escalated: "bg-danger",
};

/** The server role a stage runs on — mirrors the backend's fixed mapping
 * (agent/shell stages on dev, test on the testing server, deploy on its
 * configured target). */
function roleForStage(stage: StageConfig): string {
  if (stage.kind === "deploy") {
    return stage.work?.server === "testing" ? "test" : "production";
  }
  return stage.kind === "test" ? "test" : "dev";
}

/** Repo basename for GitHub links (state.repo is a bare name or a legacy
 * relative path like "repo/x"). */
function repoBasename(repo: string | undefined): string | null {
  if (!repo) return null;
  const parts = repo.replace(/\\/g, "/").split("/").filter(Boolean);
  return parts.length > 0 ? parts[parts.length - 1] : null;
}

/** This stage's OpenCode session ids (review fans out: "review:0", "review:1"). */
function sessionsForStage(sessions: Record<string, string> | undefined, stageId: string): [string, string][] {
  if (!sessions) return [];
  return Object.entries(sessions).filter(
    ([key]) => key === stageId || key.startsWith(`${stageId}:`),
  );
}

interface FullOutputItem {
  stage: string;
  command?: string | null;
  exit: number;
  output: string;
  truncated: boolean;
  chars: number;
}

/**
 * "View full output" for shell stages: the graph state only keeps the
 * truncated tail (checkpoints stay small); the FULL output lives in a store
 * side item the node wrote (pipeline/outputs/<thread_id> -> <stage_id>).
 */
function FullOutputSection({ threadId, stageId }: { threadId: string; stageId: string }) {
  const [status, setStatus] = useState<"idle" | "loading" | "loaded" | "missing" | "error">("idle");
  const [item, setItem] = useState<FullOutputItem | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function load() {
    setStatus("loading");
    setError(null);
    try {
      const items = await storeSearch(["pipeline", "outputs", threadId], 20);
      const found = items.find((i) => i.key === stageId)?.value as
        | FullOutputItem
        | undefined;
      if (!found || typeof found.output !== "string") {
        setStatus("missing");
        return;
      }
      setItem(found);
      setStatus("loaded");
    } catch (e) {
      setError(String(e));
      setStatus("error");
    }
  }

  if (status === "idle") {
    return (
      <button
        type="button"
        onClick={() => void load()}
        className="mt-2 rounded border border-border-strong px-2 py-1 text-xs text-muted-foreground hover:text-foreground"
      >
        View full output
      </button>
    );
  }
  if (status === "loading") {
    return <p className="mt-2 text-xs text-muted-foreground">Loading full output…</p>;
  }
  if (status === "error") {
    return (
      <p role="alert" className="mt-2 text-xs text-danger">
        {error}
      </p>
    );
  }
  if (status === "missing") {
    return (
      <p className="mt-2 text-xs text-muted-foreground">
        Full output not available for this run.
      </p>
    );
  }
  return (
    <div className="mt-2 space-y-1">
      <p className="flex items-center gap-2 text-xs text-muted-foreground">
        <span>
          Full output — {item?.chars.toLocaleString()} chars
          {item?.truncated ? " (capped at 2MB)" : ""}, exit {item?.exit}
        </span>
        <button
          type="button"
          onClick={() => setStatus("idle")}
          className="text-accent underline underline-offset-2"
        >
          hide
        </button>
      </p>
      <pre className="max-h-96 overflow-auto whitespace-pre-wrap rounded border border-border bg-muted px-3 py-2 text-xs">
        {item?.output}
      </pre>
    </div>
  );
}

/**
 * Current-stage banner: what the pipeline is doing right now, so the page
 * never needs to swap layouts or "jump" when the gate interrupts.
 */
function StageIndicator({
  values,
  next,
  interrupts,
  acting,
}: {
  values: ThreadState["values"];
  next: string[];
  interrupts: ThreadState["interrupts"];
  acting: boolean;
}) {
  const stage = next?.[0];

  if (acting) {
    return (
      <div className="flex items-center gap-2 rounded-lg border border-border bg-card px-3 py-2 text-sm text-muted-foreground">
        <Spinner label="Pipeline running" size="0.875rem" />
        <span>
          {stage && (
            <>
              Current stage:{" "}
              <span className="font-mono text-xs text-foreground">{stage}</span> —{" "}
            </>
          )}
          Running…
        </span>
      </div>
    );
  }

  if (interrupts.length > 0) {
    const kind = (interrupts[0].value as { kind?: string }).kind ?? "gate";
    if (kind === "escalation") {
      // The escalation card renders right below with the actions.
      return (
        <div className="flex items-center gap-2 rounded-lg border border-danger/50 bg-danger/10 px-3 py-2 text-sm text-danger">
          <IconAlertTriangle size={14} />
          <span>Escalated — choose how to proceed below.</span>
        </div>
      );
    }
    return (
      <div className="flex flex-wrap items-center gap-2 rounded-lg border border-warning/50 bg-warning/10 px-3 py-2 text-sm text-warning">
        <IconPause size={14} />
        <span>
          Current stage: <span className="font-mono text-xs">{kind}</span> — awaiting
          your decision.
        </span>
        <button
          type="button"
          onClick={() => openNodePanel(kind)}
          className="ms-auto rounded border border-warning/60 px-2 py-0.5 text-xs font-medium hover:bg-warning/20"
        >
          Open gate
        </button>
      </div>
    );
  }
  if (values.status === "done") {
    return (
      <div className="flex items-center gap-2 rounded-lg border border-success/40 bg-success/10 px-3 py-2 text-sm text-success">
        <IconCheckCircle size={16} />
        Pipeline complete.
      </div>
    );
  }
  if (values.status === "escalated") {
    return (
      <div className="flex items-center gap-2 rounded-lg border border-danger/40 bg-danger/10 px-3 py-2 text-sm text-danger">
        <IconAlertTriangle size={16} />
        <span>Escalated — this issue needs your decision (see the card below).</span>
      </div>
    );
  }
  if (values.status === "cancelled") {
    // Terminal: no spinner — a cancelled issue is closed, not "running".
    return (
      <div className="flex items-center gap-2 rounded-lg border border-border bg-card px-3 py-2 text-sm text-muted-foreground">
        <IconX size={16} />
        <span>Issue cancelled — the pipeline is closed (history kept).</span>
      </div>
    );
  }
  return (
    <div className="flex items-center gap-2 rounded-lg border border-border bg-card px-3 py-2 text-sm text-muted-foreground">
      <Spinner label="Pipeline running" size="0.875rem" />
      <span>
        Current stage:{" "}
        <span className="font-mono text-xs text-foreground">
          {stage ?? values.status ?? "…"}
        </span>{" "}
        — running…
      </span>
    </div>
  );
}