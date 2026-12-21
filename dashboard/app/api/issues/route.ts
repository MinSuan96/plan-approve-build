import { NextRequest, NextResponse } from "next/server";
import { configNameOf, defaultConfigName, stageKindOf } from "@/lib/pins";
import { queuedDecisionFromResume } from "@/lib/queue";

// Batched issues list: ONE request from the browser replaces the old N+1
// pattern.
//
// Row data comes from the THREAD MIRROR (pipeline/threads — a derived index
// of the per-thread display fields the queue worker converges to the
// checkpoints every tick, and the dashboard upserts synchronously at
// create / enqueue / demote / delete). This route reads the mirror + the
// thread search (run statuses + ordering) and NEVER fans out over thread
// states: Aegra serves state reads at a bounded, serialized throughput, and
// the fan-out over every thread is what made the cold list take seconds.
// The only state reads left are the capped attention refinements and the
// gap fallback below.
//
// TWO modes — the Issues page lazy-loads its "All issues" section:
//
// - `mode=attention` (the page load + its poll while the section is hidden):
//   the global "needs attention" list ONLY. Candidates come from the (fresh)
//   thread search payload — every thread whose run is paused (`interrupted`)
//   OR dead (`error`: a stranded thread whose interrupt outlived its run) —
//   capped. No rows, no options, no pagination: the load path costs the
//   thread search + the mirror search (+ the pins/meta reads the list needs).
// - `mode=full` (the default; the revealed section + its polls + post-
//   mutation refreshes): the FILTERED, paginated list over EVERY issue —
//   the q/status/repo/config filters are SERVER-SIDE, so a filter matches
//   across ALL threads instead of slicing the current page — plus the
//   attention list and the filter options (derived from the whole index,
//   pre-filter: stable lists, no phantom options).
//
// Mirror gaps FALL BACK, never fail silently: a thread the search knows but
// the mirror has no item for (a raw-API create between reconcile ticks, a
// store blip) gets ONE live state read — the degradation this route had
// before the mirror — instead of a values-less row. On a converged stack
// the gap set is empty (the worker mirrors every thread within a tick), so
// this is ~zero reads in steady state; a failed fallback read still yields
// a values-less row (the table lists it; the reconcile fills the gap).
// Detection never waits on the mirror (candidates are found by the fresh
// search payload): a PAUSED candidate is an attention item unless its
// status says the issue is terminal (the zombie class the sweep deletes) or
// its decision is already queued (it waits for a slot, not for the human);
// a DEAD candidate gets the live refinement the mirror cannot make
// instantly (an interrupt can outlive its run), with the state reads
// capped.

const AEGRA_URL = process.env.AEGRA_URL ?? "http://localhost:2026";
const MAX_LIMIT = 100;
// How many FALLBACK state reads to run concurrently per chunk (bounded so
// a cold-mirror snapshot can't stampede Aegra/Postgres).
const STATE_CHUNK = 40;
// The thread search pulls every pipeline thread id (cheap — ids/metadata
// only) so the endpoint can report `total`, slice any page, and find the
// attention candidates. Aegra's search cap is 1000.
const ID_SEARCH_LIMIT = 1000;
// The mirror holds one item per thread — the same horizon.
const MIRROR_LIMIT = 1000;
// Cap on how many candidate threads the attention list considers (bounds
// the refinement reads on a large paused-gate backlog).
const EXTRA_ATTENTION_CAP = 50;
// Live state reads per request for the stranded (error-run) attention
// candidates — the one refinement the mirror cannot make instantly.
// Newest first; beyond the cap the mirror's own fields decide (degraded by
// at most one reconcile tick).
const ERROR_REFINE_CAP = 5;
// Config pins + meta settings (same caps as /api/queue): the "pipeline type"
// column and its filter options. A failed read here degrades to no names
// (rows show "—", filter options empty) instead of failing the list — the
// thread data is the primary payload, and so is the mirror (a failed mirror
// search degrades to values-less rows).
const PINS_LIMIT = 500;
const META_LIMIT = 100;
// The thread mirror namespace (worker: queue_worker.py's THREADS_NS — the
// server auto-scopes store namespaces to the requesting user).
const THREADS_NS = ["pipeline", "threads"];
// The issue queue: its DECISION items (a ``resume`` payload) mean a paused
// thread's human action has already been taken — the issue waits for a slot,
// not for the user, so it leaves the attention list.
const QUEUE_NS = ["pipeline", "queue"];

/** Thread ids whose queue item carries a parsable decision. A failed queue
 * search degrades to the empty set: an undecided issue must never disappear
 * from attention because of a store blip. */
function queuedDecisionIds(
  items: { key: string; value: unknown }[],
): Set<string> {
  const ids = new Set<string>();
  for (const item of items) {
    const value = item.value;
    if (
      value &&
      typeof value === "object" &&
      queuedDecisionFromResume((value as { resume?: unknown }).resume)
    ) {
      ids.add(String(item.key));
    }
  }
  return ids;
}

interface ThreadRef {
  thread_id: string;
  created_at: string;
  // Thread-level run status ("idle" | "busy" | "interrupted" | "error").
  // "interrupted" means the run is paused at an interrupt — for this
  // pipeline, a gate/escalation awaiting a human. "error" means the run
  // died — a stranded thread's interrupt can outlive it. Not the pipeline's
  // own state status.
  status?: string;
}

// The mirror's display fields (worker: _mirror_value) — the same shape the
// rows have always carried, so rowStatus/labelOf/the filters and the page
// are unchanged. Missing optional fields are OMITTED (never null), exactly
// like a values-less row. ``started_at``/``completed_at``: the run-timing
// metadata (issue #35) the page's timing cell renders — legacy threads
// carry neither (the cell falls back to the thread's created_at).
interface MirrorValues {
  title?: string;
  issue?: string;
  repo?: string;
  status?: string;
  round?: number;
  started_at?: string;
  completed_at?: string;
}

interface MirrorItem {
  values?: MirrorValues;
  interrupted?: boolean;
}

interface IssueRow {
  thread_id: string;
  created_at: string;
  values?: MirrorValues;
  interrupted?: boolean;
  /** Pinned pipeline config name (null/undefined = unresolvable). Resolved
   * per request, never mirrored (a cached pin can go stale). */
  config?: string | null;
  /** The LIVE stage marker (pipeline/nodes/<thread_id>): the stage id the
   * thread's running node named — present only while a stage is in flight.
   * The badge shows the stage-level label (implementing / verifying / ...)
   * then; the coarse status stays the filter's vocabulary. */
  stage?: string;
  /** The marker stage's kind (pin-resolved); null when unresolvable — the
   * badge falls back to the raw id, then the coarse status. */
  stage_kind?: string | null;
}

/** A row needs attention when its pipeline state is paused at a gate,
 * escalated, or holds any interrupt. Mirrors the dashboard's original
 * client-side check so the section behaves the same. */
function needsAttention(r: IssueRow): boolean {
  const st = r.values?.status;
  return st === "awaiting_gate" || st === "escalated" || r.interrupted === true;
}

/** The displayed status: the pipeline's own status, else the shape a
 * values-less/interrupted row implies. MIRRORS the issues page's rowStatus
 * — the server-side status filter compares against it. */
function rowStatus(r: IssueRow): string {
  return r.values?.status ?? (r.interrupted ? "awaiting_gate" : "error");
}

/** The displayed label: title, else the issue's first line, else the
 * placeholder. MIRRORS the issues page's labelOf — the server-side q filter
 * compares against it. */
function labelOf(values?: MirrorValues): string {
  return (
    values?.title?.trim() ||
    values?.issue?.split("\n")[0]?.trim() ||
    "untitled issue"
  );
}

/** Store search helper: namespace_prefix -> items (throws on failure — the
 * caller decides whether that fails the request or degrades gracefully). */
async function storeSearch(
  namespace: string[],
  limit: number,
): Promise<{ key: string; value: unknown; namespace: string[] }[]> {
  const res = await fetch(`${AEGRA_URL}/store/items/search`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ namespace_prefix: namespace, limit }),
    cache: "no-store",
  });
  if (!res.ok) throw new Error(`store search failed: ${res.status}`);
  const data = (await res.json()) as {
    items?: { key: string; value: unknown; namespace: string[] }[];
  };
  return data.items ?? [];
}

/** Thread search helper: every pipeline thread (ids + created_at + the run
 * status — the attention candidates and the page sort both read it). */
async function threadSearch(): Promise<ThreadRef[]> {
  const res = await fetch(`${AEGRA_URL}/threads/search`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ metadata: { graph: "pipeline" }, limit: ID_SEARCH_LIMIT }),
    cache: "no-store",
  });
  if (!res.ok) throw new Error(`search failed: ${res.status}`);
  return (await res.json()) as ThreadRef[];
}

/** The mirror lookup: key (thread_id) -> item. */
function mirrorIndex(
  items: { key: string; value: unknown }[],
): Map<string, MirrorItem> {
  const m = new Map<string, MirrorItem>();
  for (const item of items) {
    const key = String(item.key ?? "");
    if (key && item.value && typeof item.value === "object") {
      m.set(key, item.value as MirrorItem);
    }
  }
  return m;
}

/** The LIVE stage markers: pipeline/nodes/<thread_id>/<stage_id> = {run,
 * started_at} — the timing wrapper writes one per node on ENTRY and deletes
 * it on return, so an item's presence means that stage is in flight RIGHT
 * NOW (mirrors /api/queue's copy — the two routes have always carried their
 * own helpers). A raised node's marker can linger (a zombie run) — the
 * newest started_at wins. Degrades to empty (badges fall back to the coarse
 * status): the search failure must not sink the list. */
function liveStageIndex(
  items: { key: string; value: unknown; namespace: string[] }[],
): Map<string, string> {
  const best = new Map<string, { id: string; started: string }>();
  for (const item of items) {
    const ns = item.namespace ?? [];
    const threadId = ns.length >= 3 ? String(ns[ns.length - 1] ?? "") : "";
    const stageId = String(item.key ?? "");
    if (!threadId || !stageId) continue;
    const started = String(
      (item.value as { started_at?: string } | null)?.started_at ?? "",
    );
    const cur = best.get(threadId);
    if (!cur || started >= cur.started) best.set(threadId, { id: stageId, started });
  }
  return new Map([...best].map(([threadId, v]) => [threadId, v.id]));
}

interface GapState {
  values?: MirrorValues;
  interrupted?: boolean;
}

/** One thread's state — the GAP FALLBACK only (the mirror is the source
 * when it has an item). Any failure yields a values-less result: the row
 * still renders (the pre-mirror degradation), and the reconcile fills the
 * gap within a tick. */
async function fetchGapState(
  threadId: string,
): Promise<{ thread_id: string } & GapState> {
  try {
    const res = await fetch(`${AEGRA_URL}/threads/${threadId}/state`, {
      cache: "no-store",
    });
    if (!res.ok) throw new Error(String(res.status));
    const state = (await res.json()) as {
      values?: MirrorValues;
      interrupts?: unknown[];
    };
    return {
      thread_id: threadId,
      values: state.values ?? {},
      interrupted: (state.interrupts ?? []).length > 0,
    };
  } catch {
    return { thread_id: threadId };
  }
}

/** Fetch gap states with bounded parallelism (chunked Promise.all). */
async function fetchStatesChunked(
  refs: ThreadRef[],
): Promise<Map<string, GapState>> {
  const out = new Map<string, GapState>();
  for (let i = 0; i < refs.length; i += STATE_CHUNK) {
    const chunk = refs.slice(i, i + STATE_CHUNK);
    const results = await Promise.all(
      chunk.map((t) => fetchGapState(String(t.thread_id))),
    );
    for (const r of results) out.set(r.thread_id, r);
  }
  return out;
}

/** One thread's row from the mirror join: the mirror's display fields, or a
 * values-less row while the mirror has no entry for the thread yet (the
 * worker's reconcile fills the gap within a tick — the same degradation a
 * failed state fetch always had). */
function rowFor(t: ThreadRef, mirrors: Map<string, MirrorItem>): IssueRow {
  const m = mirrors.get(String(t.thread_id));
  return {
    thread_id: t.thread_id,
    created_at: t.created_at,
    values: m?.values,
    interrupted: m?.interrupted,
  };
}

/** The attention list, shared by BOTH modes. Detection is search-driven and
 * immediate (candidates come from the fresh run statuses — the mirror never
 * gates it): a PAUSED candidate (run "interrupted") is an attention item
 * unless its status says the issue is terminal (the zombie class the sweep
 * deletes) — the mirror's status can lag the pause by a reconcile tick, the
 * run status cannot; a DEAD candidate (run "error") gets the live refinement
 * the mirror cannot make instantly (an interrupt can outlive its run), with
 * the state reads CAPPED — beyond the cap the mirror's fields decide. A
 * candidate the mirror has no item for falls back to a live read (the gap
 * fallback — bounded by the candidate cap; ~never on a converged stack).
 * `threads` must already be sorted newest-first (the candidate order follows
 * it). */
async function attentionFor(
  threads: ThreadRef[],
  mirrors: Map<string, MirrorItem>,
  pins: { key: string; value: unknown }[],
  defaultName: string | null,
  decidedQueueIds: Set<string>,
): Promise<IssueRow[]> {
  const candidates = threads
    .filter((t) => t.status === "interrupted" || t.status === "error")
    .slice(0, EXTRA_ATTENTION_CAP);
  const out: IssueRow[] = [];
  let refinements = 0;
  for (const t of candidates) {
    const paused = t.status === "interrupted";
    const mirrored = mirrors.get(String(t.thread_id));
    if (!mirrored) {
      // Gap fallback: no mirror item — judge on a live read.
      const live = await fetchGapState(String(t.thread_id));
      const row: IssueRow = {
        thread_id: t.thread_id,
        created_at: t.created_at,
        values: live.values,
        interrupted: live.interrupted,
      };
      const st = row.values?.status;
      const keep = paused
        ? st !== "done" &&
          st !== "cancelled" &&
          !decidedQueueIds.has(String(t.thread_id))
        : needsAttention(row) &&
          !decidedQueueIds.has(String(t.thread_id));
      if (keep) out.push(row);
      continue;
    }
    if (paused) {
      const st = mirrored.values?.status;
      if (
        st !== "done" &&
        st !== "cancelled" &&
        !decidedQueueIds.has(String(t.thread_id))
      ) {
        out.push(rowFor(t, mirrors));
      }
      continue;
    }
    // An error-run candidate: the stranded refinement needs the LIVE state.
    if (refinements < ERROR_REFINE_CAP) {
      refinements += 1;
      const live = await fetchGapState(String(t.thread_id));
      if (live.values) {
        const row: IssueRow = {
          thread_id: t.thread_id,
          created_at: t.created_at,
          values: live.values,
          interrupted: live.interrupted,
        };
        if (
          needsAttention(row) &&
          !decidedQueueIds.has(String(t.thread_id))
        ) {
          out.push(row);
        }
        continue;
      }
      // A failed read degrades to the mirror's judgment below.
    }
    const mirroredRow = rowFor(t, mirrors);
    if (
      needsAttention(mirroredRow) &&
      !decidedQueueIds.has(String(t.thread_id))
    ) {
      out.push(mirroredRow);
    }
  }
  return out.map((r) => ({
    ...r,
    config: configNameOf(r.thread_id, pins, defaultName),
  }));
}

export async function GET(req: NextRequest) {
  const sp = req.nextUrl.searchParams;
  const mode = sp.get("mode") === "attention" ? "attention" : "full";
  try {
    // 1. Everything at once: the thread search (run statuses + ordering),
    //    the display mirror, the config pins, the meta settings and the LIVE
    //    stage markers (the fine-grained status badges). The
    //    pins/meta/mirror/nodes reads degrade gracefully (no config names;
    //    values-less rows; coarse badges) — the thread search is the
    //    primary payload.
    const [threads, mirrorItems, pins, metaItems, nodeItems, queueItems] =
      await Promise.all([
        threadSearch(),
        storeSearch(THREADS_NS, MIRROR_LIMIT).catch(() => []),
        storeSearch(["pipeline", "pins"], PINS_LIMIT).catch(() => []),
        storeSearch(["pipeline", "meta"], META_LIMIT).catch(() => []),
        storeSearch(["pipeline", "nodes"], ID_SEARCH_LIMIT).catch(() => []),
        storeSearch(QUEUE_NS, ID_SEARCH_LIMIT).catch(() => []),
      ]);
    const defaultName = defaultConfigName(metaItems);
    threads.sort((a, b) => (b.created_at ?? "").localeCompare(a.created_at ?? ""));
    const mirrors = mirrorIndex(mirrorItems);
    const liveStages = liveStageIndex(nodeItems);
    const decided = queuedDecisionIds(queueItems);

    // 2. The attention list (BOTH modes — the section is always visible;
    //    detection is search-driven, so it is fresh on every poll). A paused
    //    thread whose decision is already queued is NOT awaiting human input:
    //    it waits for a concurrency slot, so it leaves this list.
    const attention = await attentionFor(threads, mirrors, pins, defaultName, decided);

    // 3. Attention-only mode: the page load / hidden-section poll needs
    //    NOTHING else — no rows, no options, no pagination.
    if (mode === "attention") {
      return NextResponse.json(
        { attention },
        { headers: { "cache-control": "no-store" } },
      );
    }

    // 4. Full mode: the mirror-joined rows over EVERY thread — threads the
    //    mirror has no item for (the gap) get ONE chunked batch of fallback
    //    state reads (~empty on a converged stack), config names resolved
    //    per request, filter options derived from the whole index
    //    (pre-filter — stable lists, no phantom options).
    const gaps = threads.filter((t) => !mirrors.has(String(t.thread_id)));
    const gapStates =
      gaps.length > 0
        ? await fetchStatesChunked(gaps)
        : new Map<string, GapState>();
    const indexed = threads.map((t) => {
      const base = rowFor(t, mirrors);
      const g = gapStates.get(String(t.thread_id));
      const filled =
        base.values === undefined && g?.values
          ? { ...base, values: g.values, interrupted: g.interrupted }
          : base;
      // The live stage join (if any): the raw marker id + its pin-resolved
      // kind — the badge shows the stage-level label while a stage runs.
      const stage = liveStages.get(String(t.thread_id));
      return {
        ...filled,
        config: configNameOf(t.thread_id, pins, defaultName),
        stage,
        stage_kind: stageKindOf(String(t.thread_id), stage, pins),
      };
    });
    const repos = new Set<string>();
    const configs = new Set<string>();
    for (const r of indexed) {
      if (r.values?.repo) repos.add(r.values.repo);
      if (r.config) configs.add(r.config);
    }

    // 5. Server-side filters (AND-ed) over the WHOLE index, THEN the page
    //    slice. `total` is the FILTERED count — the page controls paginate
    //    the match set, not the raw thread list.
    const q = (sp.get("q") ?? "").trim().toLowerCase();
    const statusFilter = sp.get("status") ?? "all";
    const repoFilter = sp.get("repo") ?? "all";
    const configFilter = sp.get("config") ?? "all";
    const filtered = indexed.filter((r) => {
      if (statusFilter !== "all" && rowStatus(r) !== statusFilter) return false;
      if (repoFilter !== "all" && (r.values?.repo ?? "") !== repoFilter) return false;
      if (configFilter !== "all" && (r.config ?? "") !== configFilter) return false;
      if (q && !labelOf(r.values).toLowerCase().includes(q)) return false;
      return true;
    });
    const total = filtered.length;
    const offset = Math.max(0, parseInt(sp.get("offset") ?? "0", 10) || 0);
    const limit = Math.min(
      MAX_LIMIT,
      Math.max(1, parseInt(sp.get("limit") ?? "20", 10) || 20),
    );

    return NextResponse.json(
      {
        rows: filtered.slice(offset, offset + limit),
        total,
        offset,
        limit,
        attention,
        repos: [...repos].sort(),
        configs: [...configs].sort(),
      },
      { headers: { "cache-control": "no-store" } },
    );
  } catch (err) {
    return NextResponse.json(
      { error: "failed to load issues", detail: String(err) },
      { status: 502, headers: { "cache-control": "no-store" } },
    );
  }
}
