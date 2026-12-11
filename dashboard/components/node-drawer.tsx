"use client";

import { useEffect, useRef, useState } from "react";
import type { StageConfig, StageKind } from "@/lib/pipeline";
import { STAGE_ID_PATTERN, STAGE_KINDS } from "@/lib/pipeline";
import { IconX } from "./icons";

export interface ModelOption {
  providerID: string;
  id: string;
  name?: string;
}

const AGENT_KINDS: StageKind[] = ["plan", "implement", "review", "test", "pr"];

interface NodeDrawerProps {
  /** The stage being edited (a copy — the parent holds the draft). */
  stage: StageConfig;
  /** Model list from the dev server (empty = free text only). */
  models: ModelOption[];
  /** Stage ids BEFORE this one — the valid reject targets for a gate. */
  precedingIds: string[];
  /** Structure-locked config (the base pipeline): id / kind / optional /
   * release / reject-target are fixed — everything that tunes how a stage
   * RUNS (work settings, note_required, round cap) stays editable. */
  lockStructure?: boolean;
  onSave: (stage: StageConfig) => void;
  onClose: () => void;
}

function numField(value: string): number | undefined {
  const n = Number(value);
  return value.trim() !== "" && Number.isInteger(n) && n >= 1 ? n : undefined;
}

/**
 * Per-node settings drawer: kind + the work/gate settings valid for that kind.
 * Built on native <dialog> (top layer, Esc, focus containment/return,
 * ::backdrop) — same pattern as ConfirmDialog.
 */
export function NodeDrawer({
  stage,
  models,
  precedingIds,
  lockStructure = false,
  onSave,
  onClose,
}: NodeDrawerProps) {
  const ref = useRef<HTMLDialogElement>(null);
  const titleId = useRef(`node-drawer-title-${Math.random().toString(36).slice(2)}`);

  // Local form state (initialized once — the parent keys the drawer by stage).
  const [id, setId] = useState(stage.id);
  const [kind, setKind] = useState<StageKind>(stage.kind);
  const [model, setModel] = useState(
    typeof stage.work?.model === "string" ? stage.work.model : "",
  );
  const [prompt, setPrompt] = useState(stage.work?.prompt ?? "");
  const [timeout, setTimeoutVal] = useState(
    stage.work?.timeout != null ? String(stage.work.timeout) : "",
  );
  const [command, setCommand] = useState(stage.work?.command ?? "");
  const [cwd, setCwd] = useState(stage.work?.cwd ?? "");
  const [reviewers, setReviewers] = useState(
    stage.work?.reviewers != null ? String(stage.work.reviewers) : "",
  );
  const [reviewTarget, setReviewTarget] = useState(stage.work?.review_target ?? "");
  const [server, setServer] = useState(stage.work?.server ?? "");
  const [base, setBase] = useState(stage.work?.base ?? "");
  const [release, setRelease] = useState(stage.gate?.release ?? false);
  const [noteRequired, setNoteRequired] = useState(stage.gate?.note_required ?? true);
  const [roundCap, setRoundCap] = useState(
    stage.gate?.round_cap != null ? String(stage.gate.round_cap) : "",
  );
  const [optional, setOptional] = useState(stage.optional ?? false);
  const [rejectTarget, setRejectTarget] = useState(stage.gate?.reject_target ?? "");
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const dlg = ref.current;
    if (dlg && !dlg.open) dlg.showModal();
  }, []);

  function handleSave() {
    const trimmedId = id.trim();
    if (!STAGE_ID_PATTERN.test(trimmedId)) {
      setError(`id must match ${STAGE_ID_PATTERN.source} (lowercase, underscores)`);
      return;
    }
    const work: Record<string, unknown> = {};
    if (AGENT_KINDS.includes(kind)) {
      if (model.trim()) work.model = model.trim();
      if (prompt.trim()) work.prompt = prompt;
      const t = numField(timeout);
      if (t != null) work.timeout = t;
    }
    if (kind === "verify" || kind === "deploy") {
      if (command.trim()) work.command = command;
      if (cwd.trim()) work.cwd = cwd;
      const t = numField(timeout);
      if (t != null) work.timeout = t;
    }
    if (kind === "review") {
      const r = numField(reviewers);
      if (r != null) work.reviewers = r;
      if (reviewTarget) work.review_target = reviewTarget;
    }
    if (kind === "test" && command.trim()) work.command = command;
    if (kind === "pr" && base.trim()) work.base = base;
    if (kind === "deploy" && server) work.server = server;

    const next: StageConfig = { id: trimmedId, kind };
    if (Object.keys(work).length > 0) next.work = work as StageConfig["work"];
    if (kind !== "gate" && kind !== "escalated" && optional) {
      next.optional = true;
    }
    if (kind === "gate") {
      const gate: Record<string, unknown> = { release, note_required: noteRequired };
      const cap = numField(roundCap);
      if (cap != null) gate.round_cap = cap;
      if (rejectTarget) gate.reject_target = rejectTarget;
      next.gate = gate as StageConfig["gate"];
    }
    onSave(next);
  }

  const inputCls =
    "w-full rounded border border-border-strong bg-background px-2.5 py-1.5 text-sm focus:border-accent focus:outline-none";
  const labelCls = "block text-xs font-medium text-muted-foreground mb-1";

  return (
    <dialog
      ref={ref}
      aria-labelledby={titleId.current}
      onClose={onClose}
      className="m-0 ml-auto h-dvh max-h-none w-full max-w-md border-l border-border bg-card p-0 text-foreground shadow-2xl backdrop:bg-black/40"
    >
      <div className="flex h-full flex-col">
        <div className="flex items-center justify-between border-b border-border px-4 py-3">
          <h2 id={titleId.current} className="text-base font-semibold tracking-tight">
            Node settings
          </h2>
          <button
            type="button"
            onClick={() => ref.current?.close()}
            aria-label="Close node settings"
            autoFocus
            className="rounded p-1 text-muted-foreground hover:text-foreground"
          >
            <IconX size={16} />
          </button>
        </div>

        <div className="flex-1 space-y-4 overflow-y-auto px-4 py-4">
          <div className="grid grid-cols-2 gap-3">
            <div>
              <label htmlFor="nd-id" className={labelCls}>
                Stage id
              </label>
              <input
                id="nd-id"
                type="text"
                value={id}
                onChange={(e) => setId(e.target.value)}
                disabled={lockStructure}
                spellCheck={false}
                className={`${inputCls} font-mono disabled:opacity-60`}
              />
            </div>
            <div>
              <label htmlFor="nd-kind" className={labelCls}>
                Kind
              </label>
              <select
                id="nd-kind"
                value={kind}
                onChange={(e) => setKind(e.target.value as StageKind)}
                disabled={lockStructure}
                className={`${inputCls} disabled:opacity-60`}
              >
                {STAGE_KINDS.map((k) => (
                  <option key={k} value={k}>
                    {k}
                  </option>
                ))}
              </select>
            </div>
          </div>

          {lockStructure && (
            <p className="text-xs text-muted-foreground/80">
              Part of the base topology — duplicate the config to change it. Work
              settings (model, prompt, timeout, command…) stay editable.
            </p>
          )}

          {/* Agent stages: model / prompt / timeout (+ kind extras) */}
          {AGENT_KINDS.includes(kind) && (
            <>
              <div>
                <label htmlFor="nd-model" className={labelCls}>
                  Model
                </label>
                <input
                  id="nd-model"
                  type="text"
                  value={model}
                  onChange={(e) => setModel(e.target.value)}
                  placeholder={
                    models.length > 0 ? "empty = default model" : "provider/model-id"
                  }
                  list={models.length > 0 ? "nd-models" : undefined}
                  spellCheck={false}
                  className={`${inputCls} font-mono`}
                />
                {models.length > 0 && (
                  <datalist id="nd-models">
                    {models.map((m) => (
                      <option key={`${m.providerID}/${m.id}`} value={`${m.providerID}/${m.id}`}>
                        {m.name ?? ""}
                      </option>
                    ))}
                  </datalist>
                )}
                <p className="mt-1 text-xs text-muted-foreground/80">
                  Empty = the default model (Settings page), then the server default.
                </p>
              </div>
              <div>
                <label htmlFor="nd-prompt" className={labelCls}>
                  Prompt override
                </label>
                <textarea
                  id="nd-prompt"
                  value={prompt}
                  onChange={(e) => setPrompt(e.target.value)}
                  rows={6}
                  spellCheck={false}
                  placeholder="Empty = the built-in prompt. Variables like {issue} or {branch} still interpolate."
                  className={`${inputCls} font-mono leading-relaxed`}
                />
                <p className="mt-1 text-xs text-warning/90">
                  Warning: dropping a contract variable changes what the agent sees —
                  review must keep its VERDICT contract (unparseable answers count as
                  findings), for every review target; a diff-target review also keeps
                  the instruction to run {`git diff {base}...HEAD`} itself.
                </p>
                <p className="mt-1 text-xs text-muted-foreground/80">
                  Applies to the node&apos;s first round; a retry resumes the agent&apos;s
                  session with the built-in continuation (just the new feedback), not a
                  re-brief.
                </p>
              </div>
              <div>
                <label htmlFor="nd-timeout" className={labelCls}>
                  Timeout (seconds)
                </label>
                <input
                  id="nd-timeout"
                  type="number"
                  min={1}
                  value={timeout}
                  onChange={(e) => setTimeoutVal(e.target.value)}
                  placeholder="empty = default timeout (Settings)"
                  className={inputCls}
                />
              </div>
            </>
          )}

          {/* verify / deploy: command + cwd + timeout */}
          {(kind === "verify" || kind === "deploy") && (
            <>
              <div>
                <label htmlFor="nd-command" className={labelCls}>
                  {kind === "verify" ? "CI command" : "Deploy command"}
                </label>
                <input
                  id="nd-command"
                  type="text"
                  value={command}
                  onChange={(e) => setCommand(e.target.value)}
                  placeholder={kind === "verify" ? "make test" : "deploy command"}
                  spellCheck={false}
                  className={`${inputCls} font-mono`}
                />
                <p className="mt-1 text-xs text-muted-foreground/80">
                  A repo override on the Settings page (&quot;Repo commands&quot;)
                  takes precedence for the issue&apos;s repo.
                </p>
              </div>
              <div>
                <label htmlFor="nd-cwd" className={labelCls}>
                  Working directory
                </label>
                <input
                  id="nd-cwd"
                  type="text"
                  value={cwd}
                  onChange={(e) => setCwd(e.target.value)}
                  placeholder="empty = issue worktree / server directory"
                  spellCheck={false}
                  className={`${inputCls} font-mono`}
                />
              </div>
              <div>
                <label htmlFor="nd-timeout2" className={labelCls}>
                  Timeout (seconds)
                </label>
                <input
                  id="nd-timeout2"
                  type="number"
                  min={1}
                  value={timeout}
                  onChange={(e) => setTimeoutVal(e.target.value)}
                  placeholder="empty = default timeout (Settings), then 900"
                  className={inputCls}
                />
              </div>
            </>
          )}

          {/* review extras */}
          {kind === "review" && (
            <div className="space-y-3">
              <div>
                <label htmlFor="nd-reviewers" className={labelCls}>
                  Reviewers (parallel)
                </label>
                <input
                  id="nd-reviewers"
                  type="number"
                  min={1}
                  value={reviewers}
                  onChange={(e) => setReviewers(e.target.value)}
                  placeholder="empty = 1"
                  className={inputCls}
                />
              </div>
              <div>
                <label htmlFor="nd-review-target" className={labelCls}>
                  Review target
                </label>
                <select
                  id="nd-review-target"
                  value={reviewTarget}
                  onChange={(e) => setReviewTarget(e.target.value)}
                  className={inputCls}
                >
                  <option value="">implementation diff (default)</option>
                  <option value="plan">plan</option>
                  <option value="test">test report</option>
                </select>
                <p className="mt-1 text-xs text-muted-foreground/80">
                  What the reviewers review: the implement stage&apos;s diff (they
                  run &quot;git diff&quot; themselves), or the plan / test
                  stage&apos;s output — injected into the prompt (an empty or
                  missing artifact counts as a finding).
                </p>
              </div>
            </div>
          )}

          {/* test extras */}
          {kind === "test" && (
            <div>
              <label htmlFor="nd-boot" className={labelCls}>
                Boot command
              </label>
              <input
                id="nd-boot"
                type="text"
                value={command}
                onChange={(e) => setCommand(e.target.value)}
                placeholder="empty = the agent works it out from the repo"
                spellCheck={false}
                className={`${inputCls} font-mono`}
              />
              <p className="mt-1 text-xs text-muted-foreground/80">
                A repo override on the Settings page (&quot;Repo commands&quot;)
                takes precedence for the issue&apos;s repo.
              </p>
            </div>
          )}

          {/* pr extras */}
          {kind === "pr" && (
            <div>
              <label htmlFor="nd-base" className={labelCls}>
                Base branch
              </label>
              <input
                id="nd-base"
                type="text"
                value={base}
                onChange={(e) => setBase(e.target.value)}
                placeholder="empty = the repo's default branch"
                spellCheck={false}
                className={`${inputCls} font-mono`}
              />
            </div>
          )}

          {/* deploy extras */}
          {kind === "deploy" && (
            <div>
              <label htmlFor="nd-server" className={labelCls}>
                Target server
              </label>
              <select
                id="nd-server"
                value={server}
                onChange={(e) => setServer(e.target.value)}
                className={inputCls}
              >
                <option value="">production (default)</option>
                <option value="testing">testing</option>
              </select>
            </div>
          )}

          {/* work stages: optional (skippable from the gate before it) */}
          {kind !== "gate" && kind !== "escalated" && (
            <label className="flex items-center gap-2 text-sm">
              <input
                type="checkbox"
                checked={optional}
                onChange={(e) => setOptional(e.target.checked)}
                disabled={lockStructure}
              />
              Optional — the gate before it can skip this stage
            </label>
          )}

          {/* gate settings */}
          {kind === "gate" && (
            <div className="space-y-3 rounded-lg border border-border bg-background/40 p-3">
              <label className="flex items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  checked={release}
                  onChange={(e) => setRelease(e.target.checked)}
                  disabled={lockStructure}
                />
                Release gate (merge / merge &amp; deploy actions)
              </label>
              <label className="flex items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  checked={noteRequired}
                  onChange={(e) => setNoteRequired(e.target.checked)}
                />
                Reject requires a note
              </label>
              <div>
                <label htmlFor="nd-cap" className={labelCls}>
                  Round cap (reserved — manual rejects are unlimited)
                </label>
                <input
                  id="nd-cap"
                  type="number"
                  min={1}
                  value={roundCap}
                  onChange={(e) => setRoundCap(e.target.value)}
                  placeholder="empty = 3"
                  className={inputCls}
                />
              </div>
              <div>
                <label htmlFor="nd-reject-target" className={labelCls}>
                  Reject loops back to
                </label>
                <select
                  id="nd-reject-target"
                  value={rejectTarget}
                  onChange={(e) => setRejectTarget(e.target.value)}
                  disabled={lockStructure}
                  className={`${inputCls} disabled:opacity-60`}
                >
                  <option value="">auto (nearest preceding implement)</option>
                  {precedingIds.map((sid) => (
                    <option key={sid} value={sid}>
                      {sid}
                    </option>
                  ))}
                </select>
                <p className="mt-1 text-xs text-muted-foreground/80">
                  Where a reject sends the issue. Empty = the compiler's automatic
                  target (the nearest preceding implement stage).
                </p>
              </div>
              <p className="text-xs text-muted-foreground/80">
                A release gate must sit between a pr stage and a deploy stage.
              </p>
            </div>
          )}

          {kind === "escalated" && (
            <p className="text-sm text-muted-foreground">
              The escalation decision point — no settings. It must be the last stage.
            </p>
          )}

          {error && (
            <p role="alert" className="text-sm text-danger">
              {error}
            </p>
          )}
        </div>

        <div className="flex justify-end gap-2 border-t border-border px-4 py-3">
          <button
            type="button"
            onClick={() => ref.current?.close()}
            className="rounded border border-border-strong px-3 py-1.5 text-sm text-muted-foreground hover:text-foreground"
          >
            Cancel
          </button>
          <button
            type="button"
            onClick={handleSave}
            className="rounded bg-accent px-3 py-1.5 text-sm font-medium text-accent-foreground"
          >
            Apply
          </button>
        </div>
      </div>
    </dialog>
  );
}
