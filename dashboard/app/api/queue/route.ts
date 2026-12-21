import { NextResponse } from "next/server";
import {
  ACTIVE_STATUSES,
  compareQueueOrder,
  isPausedMeta,
  type ActiveRow,
  type DraftRow,
  type QueueRow,
} from "@/lib/queue";
import { configNameOf, defaultConfigName, stageKindOf } from "@/lib/pins";

// Batched queue snapshot: ONE request from the browser replaces the old
// fan-out. Display fields come from the THREAD MIRROR (pipeline/threads —
// the derived index the worker's reconcile pass converges to the
// checkpoints every tick, and the dashboard upserts at its own transitions),
// so a snapshot costs a handful of parallel searches instead of a state read
// per queued thread, active candidate AND draft. Aegra serves state reads at
// a bounded, serialized throughput — the per-thread fan-out is what made
// this route take hundreds of ms on a small queue and seconds on a backlog.
//
// Two degradations, both bounded and honest:
//
// - GAP FALLBACK: a thread the search knows but the mirror has no item for
//   yet (a raw-API create between reconcile ticks, a store blip) falls back
//   to ONE live state read — the degradation this route had before the
//   mirror — instead of showing a values-less row. On a converged stack the
//   gap set is empty (the worker mirrors every thread within a tick), so
//   this is ~zero reads in steady state.
// - MEMBERSHIP IS THE 404: a queue/draft item whose thread is absent from
//   the thread search marks the row `missing` (deleted while queued — the
//   page offers a plain remove; the worker prunes the item on its next
//   tick). A failed gap read leaves the row values-less but NOT missing —
//   the same tolerance as before.
//
// Tolerance matches /api/issues: a failed SEARCH/store read fails the whole
// request (502) — a snapshot with silently title-less rows and an empty
// active section is worse than a retryable error.
//
// The DRAFT INDEX (``pipeline/drafts``) still backs the exhaustive "Not in
// queue" list: one store search lists every draft thread; their display
// fields now come from the mirror like everything else.

const AEGRA_URL = process.env.AEGRA_URL ?? "http://localhost:2026";
// How many FALLBACK state reads to run concurrently per chunk (bounded so a
// cold-mirror snapshot can't stampede Aegra/Postgres).
const STATE_CHUNK = 40;
const SEARCH_LIMIT = 1000;
const PINS_LIMIT = 500;
const META_LIMIT = 100;
// The thread mirror namespace (worker: queue_worker.py's THREADS_NS — the
// server auto-scopes store namespaces to the requesting user). One item per
// thread — the same horizon as the search cap.
const THREADS_NS = ["pipeline", "threads"];
const MIRROR_LIMIT = 1000;
// Mirror of the worker's caps (queue_worker.py): the active-candidate count
// one snapshot displays — beyond the cap the rest are skipped (display-only;
// the worker's own counting is its business).
const MAX_ACTIVE_FETCH = 100;

interface ThreadRef {
  thread_id: string;
  updated_at?: string;
  // Thread-level run status ("idle" | "busy" | "interrupted" | "error") —
  // the active-candidate filter reads it. Not the pipeline's own state
  // status (that lives in the mirror / the fallback state read).
  status?: string;
}

// The display fields every section needs — the mirror's `values` shape and
// the fallback state read's shape, narrowed to what the rows use.
// ``started_at``/``completed_at``: the run-timing metadata (issue #35) the
// queue sections' timing cell renders (legacy threads carry neither).
interface DisplayValues {
  status?: string;
  title?: string;
  issue?: string;
  repo?: string;
  started_at?: string;
  completed_at?: string;
}

interface MirrorItem {
  values?: DisplayValues;
}

interface ThreadStateResult {
  values?: DisplayValues;
}

/** One thread's state, for the GAP FALLBACK only (the mirror is the source
 * when it has an item). Any failure leaves the row values-less — `missing`
 * comes from the search membership, never from this read. */
async function fetchThreadState(
  threadId: string,
): Promise<{ thread_id: string } & ThreadStateResult> {
  try {
    const res = await fetch(`${AEGRA_URL}/threads/${threadId}/state`, {
      cache: "no-store",
    });
    if (!res.ok) throw new Error(String(res.status));
    const state = (await res.json()) as { values?: DisplayValues };
    return { thread_id: threadId, values: state.values ?? {} };
  } catch {
    return { thread_id: threadId };
  }
}

/** Fetch states with bounded parallelism (chunked Promise.all). */
async function fetchStatesChunked(ids: string[]): Promise<Map<string, ThreadStateResult>> {
  const out = new Map<string, ThreadStateResult>();
  for (let i = 0; i < ids.length; i += STATE_CHUNK) {
    const chunk = ids.slice(i, i + STATE_CHUNK);
    const results = await Promise.all(chunk.map(fetchThreadState));
    for (const r of results) out.set(r.thread_id, r);
  }
  return out;
}

/** Store search helper: namespace_prefix -> items (throws on failure — the
 * caller fails the whole request, like /api/issues does for its search). */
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

/** Thread search helper (metadata graph=pipeline): EVERY pipeline thread —
 * the active-candidate filter AND the queue/draft membership check (the
 * `missing` 404 replacement) both read it. */
async function threadSearch(): Promise<ThreadRef[]> {
  const res = await fetch(`${AEGRA_URL}/threads/search`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ metadata: { graph: "pipeline" }, limit: SEARCH_LIMIT }),
    cache: "no-store",
  });
  if (!res.ok) throw new Error(`thread search failed: ${res.status}`);
  return (await res.json()) as ThreadRef[];
}

/** Display label: title, else the issue's first line (undefined if neither). */
function labelOf(values?: DisplayValues): string | undefined {
  const title = values?.title?.trim();
  if (title) return title;
  const firstLine = values?.issue?.split("\n")[0]?.trim();
  return firstLine || undefined;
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
 * started_at} — the timing wrapper (nodes/timing.py) writes one per node on
 * ENTRY and deletes it on return, so an item's presence means that stage is
 * in flight RIGHT NOW (the thread page reads the same marker for its "started
 * X ago"). A raised node's marker can linger (a zombie run) — the newest
 * started_at wins. Degrades to empty (badges fall back to the coarse status):
 * the search failure must not sink the whole snapshot. */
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

export async function GET() {
  try {
    // 1. Everything the snapshot needs, in parallel: the queue items, the
    //    draft index, the thread mirror, the config pins, the meta settings,
    //    the FULL thread search (run statuses for the active-candidate
    //    filter + membership for the missing check), and the LIVE stage
    //    markers (the fine-grained status badges — degrades to empty).
    const [
      queueItems,
      draftItems,
      mirrorItems,
      pins,
      metaItems,
      allThreads,
      nodeItems,
    ] = await Promise.all([
      storeSearch(["pipeline", "queue"], SEARCH_LIMIT),
      storeSearch(["pipeline", "drafts"], SEARCH_LIMIT),
      storeSearch(THREADS_NS, MIRROR_LIMIT),
      storeSearch(["pipeline", "pins"], PINS_LIMIT),
      storeSearch(["pipeline", "meta"], META_LIMIT),
      threadSearch(),
      storeSearch(["pipeline", "nodes"], SEARCH_LIMIT).catch(() => []),
    ]);

    // 2. Meta: the concurrency limit (worker's tolerance: missing/malformed
    //    -> 1, clamped >= 1) and the pause flag.
    const rawConc = (
      (metaItems.find((i) => i.key === "queue_concurrency")?.value ?? {}) as {
        concurrency?: unknown;
      }
    ).concurrency;
    const concurrency =
      typeof rawConc === "number" && Number.isFinite(rawConc)
        ? Math.max(1, Math.floor(rawConc))
        : 1;
    const paused = isPausedMeta(metaItems);
    const defaultName = defaultConfigName(metaItems);

    const mirrors = mirrorIndex(mirrorItems);
    const known = new Set(allThreads.map((t) => String(t.thread_id)));
    const liveStages = liveStageIndex(nodeItems);

    // 3. Active candidates FIRST (they decide part of the fallback set):
    //    the worker's candidate sets (busy/interrupted run statuses), most
    //    recently updated first, capped like the worker.
    const candidates = new Map<string, ThreadRef>();
    for (const t of allThreads) {
      if (t.thread_id && (t.status === "busy" || t.status === "interrupted")) {
        candidates.set(String(t.thread_id), t);
      }
    }
    const ordered = [...candidates.values()].sort((a, b) =>
      // Most recently updated first (ties fall back to id — the worker's
      // candidate order, which decides what the cap keeps).
      (b.updated_at ?? "").localeCompare(a.updated_at ?? "") ||
      String(b.thread_id ?? "").localeCompare(String(a.thread_id ?? "")),
    );
    const capped = ordered.slice(0, MAX_ACTIVE_FETCH).map((t) => String(t.thread_id));

    // 4. The GAP FALLBACK set: queue items, capped active candidates and
    //    draft items the search knows but the mirror has no item for — ONE
    //    chunked batch. Absent-from-search ids are not read (a ghost is
    //    missing by membership; a 404 read would say nothing new).
    const gapIds = [
      ...new Set(
        [...queueItems.map((i) => String(i.key ?? "")), ...capped, ...draftItems.map((i) => String(i.key ?? ""))]
          .filter((id) => id && known.has(id) && !mirrors.has(id)),
      ),
    ];
    const gapStates = gapIds.length > 0 ? await fetchStatesChunked(gapIds) : new Map<string, ThreadStateResult>();

    /** The display values for one thread: the mirror first, the fallback
     * read next, undefined when neither has anything (values-less row). */
    const valuesFor = (id: string): DisplayValues | undefined =>
      mirrors.get(id)?.values ?? gapStates.get(id)?.values;

    // 5. Queue rows: join, then rank in the worker's dispatch order — manual
    //    ``order`` first, then FIFO by enqueued_at, tie-break thread id (the
    //    shared comparator; the page's ranks and the thread page's position
    //    banner come from it).
    const rows: QueueRow[] = queueItems
      .map((item) => {
        const value = (item.value ?? {}) as {
          enqueued_at?: string;
          order?: number;
          resume?: Record<string, unknown>;
          attempts?: number;
          last_error?: string;
        };
        const id = String(item.key ?? "");
        const values = valuesFor(id);
        return {
          thread_id: id,
          position: 0, // assigned below, after the sort
          enqueued_at: String(value.enqueued_at ?? ""),
          order:
            // INTEGER ranks — the worker's tolerance (queue_worker.py's
            // ``_queue_sort_key`` accepts integers AND integer-valued floats;
            // JSON has a single Number type, so a raw-written 2.0 reaches JS
            // as the integer 2 and is a rank HERE too). A malformed ``order``
            // (non-integer float / string / bool / null / NaN / Infinity) is
            // not a rank; the row carries none and sorts with the FIFO block,
            // exactly where the dispatcher puts it.
            typeof value.order === "number" && Number.isInteger(value.order)
              ? value.order
              : undefined,
          resume:
            value.resume && typeof value.resume === "object"
              ? value.resume
              : undefined,
          resume_queued:
            !!value.resume && typeof value.resume === "object",
          attempts:
            typeof value.attempts === "number" && value.attempts > 0
              ? value.attempts
              : undefined,
          last_error:
            typeof value.last_error === "string" ? value.last_error : undefined,
          title: labelOf(values),
          repo: values?.repo,
          status: values?.status,
          config: configNameOf(id, pins, defaultName),
          // Deleted while queued — membership says so (the fallback read
          // never does: a failed read leaves the row values-less, NOT
          // missing, exactly like the old 404-less fetch failure).
          missing: known.has(id) ? undefined : true,
        } satisfies QueueRow;
      })
      .sort((a, b) =>
        compareQueueOrder(
          a.enqueued_at,
          a.thread_id,
          b.enqueued_at,
          b.thread_id,
          a.order,
          b.order,
        ),
      );
    rows.forEach((row, idx) => {
      row.position = idx + 1;
    });

    // 6. Active rows: the fetched status decides the row — ACTIVE_STATUSES
    //    (the DISPLAY set: in progress PLUS the human-waiting ones, which
    //    hold no slot) stay visible; "error" runs don't hold a slot but
    //    stay visible too (their run is dead); done/cancelled/draft/queued
    //    drop out (a just-finished run). No values at all (mirror gap +
    //    failed fallback read) -> the row is skipped, exactly like the old
    //    values-less skip.
    const active: ActiveRow[] = [];
    for (const t of ordered.slice(0, MAX_ACTIVE_FETCH)) {
      const tid = String(t.thread_id);
      const values = valuesFor(tid);
      const status = values?.status;
      if (!status || !(ACTIVE_STATUSES.has(status) || status === "error")) {
        continue;
      }
      // The live stage (if any): the raw marker id + its pin-resolved kind —
      // the badge shows the stage-level label while a stage is in flight.
      const stage = liveStages.get(tid);
      active.push({
        thread_id: tid,
        title: labelOf(values),
        repo: values?.repo,
        status,
        config: configNameOf(tid, pins, defaultName),
        updated_at: t.updated_at,
        started_at: values?.started_at,
        completed_at: values?.completed_at,
        stage,
        stage_kind: stageKindOf(tid, stage, pins),
      });
    }

    // 7. Draft rows: the exhaustive "Not in queue" list from the draft
    //    index (pipeline/drafts), display fields from the mirror like
    //    everything else. An item whose thread is gone from the search (the
    //    index sweep hasn't pruned it yet) marks the row missing rather
    //    than dropping it. Newest first by draft_since (ties fall back to
    //    thread id).
    const drafts: DraftRow[] = draftItems
      .map((item) => {
        const value = (item.value ?? {}) as { draft_since?: string };
        const id = String(item.key ?? "");
        const values = valuesFor(id);
        return {
          thread_id: id,
          title: labelOf(values),
          repo: values?.repo,
          status: values?.status,
          config: configNameOf(id, pins, defaultName),
          draft_since: value.draft_since,
          missing: known.has(id) ? undefined : true,
        } satisfies DraftRow;
      })
      .sort(
        (a, b) =>
          (b.draft_since ?? "").localeCompare(a.draft_since ?? "") ||
          String(b.thread_id ?? "").localeCompare(String(a.thread_id ?? "")),
      );

    // 8. Filter options derived from the data actually present (no extra
    //    reads).
    const repos = new Set<string>();
    const configs = new Set<string>();
    for (const row of [...rows, ...active, ...drafts]) {
      if (row.repo) repos.add(row.repo);
      if (row.config) configs.add(row.config);
    }

    return NextResponse.json(
      {
        items: rows,
        active,
        drafts,
        concurrency,
        paused,
        repos: [...repos].sort(),
        configs: [...configs].sort(),
      },
      { headers: { "cache-control": "no-store" } },
    );
  } catch (err) {
    return NextResponse.json(
      { error: "failed to load queue", detail: String(err) },
      { status: 502, headers: { "cache-control": "no-store" } },
    );
  }
}
