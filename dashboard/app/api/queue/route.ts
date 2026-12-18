import { NextResponse } from "next/server";
import {
  ACTIVE_STATUSES,
  compareQueueOrder,
  isPausedMeta,
  type ActiveRow,
  type DraftRow,
  type QueueRow,
} from "@/lib/queue";
import { configNameOf, defaultConfigName } from "@/lib/pins";

// Batched queue snapshot: ONE request from the browser replaces the old
// fan-out (queue store search + a /state call per queued thread + the active
// candidates + the draft index + the meta settings). Same pattern as /api/issues: the server
// does the fan-out (parallel, chunked) and returns only the compact fields
// the Issues page's queue sections need. Tolerance matches /api/issues: a failed thread-state
// fetch yields a values-less row (404 marks the thread as deleted) rather
// than dropping it; a failed SEARCH/store read fails the whole request (502).
//
// The DRAFT INDEX (``pipeline/drafts``) backs the exhaustive "Not in queue"
// list: one store search lists every draft thread (no full-thread fan-out —
// drafts are a bounded set), and their states are fetched only for the
// display fields. The worker's reconcile sweep keeps the index honest.

const AEGRA_URL = process.env.AEGRA_URL ?? "http://localhost:2026";
// How many thread-state fetches to run concurrently per chunk (bounded so a
// big queue doesn't stampede Aegra/Postgres).
const STATE_CHUNK = 40;
const SEARCH_LIMIT = 1000;
const PINS_LIMIT = 500;
const META_LIMIT = 100;
// Mirror of the worker's caps (queue_worker.py): the active-candidate search
// cap and how many candidate states one snapshot fetches — beyond the cap
// the rest are skipped (display-only; the worker's own counting is its
// business).
const MAX_ACTIVE_FETCH = 100;

interface ThreadRef {
  thread_id: string;
  updated_at?: string;
}

interface StateValues {
  status?: string;
  title?: string;
  issue?: string;
  repo?: string;
}

interface ThreadStateResult {
  values?: StateValues;
  /** The thread 404s — deleted (while queued, or between search and fetch). */
  missing?: boolean;
}

/** One thread's state, or a values-less result on failure. 404 is distinct
 * (`missing: true` — the Issues page's waiting section offers a plain remove for those); any
 * other failure leaves both unset (the row renders with unknown fields). */
async function fetchThreadState(
  threadId: string,
): Promise<{ thread_id: string } & ThreadStateResult> {
  try {
    const res = await fetch(`${AEGRA_URL}/threads/${threadId}/state`, {
      cache: "no-store",
    });
    if (res.status === 404) return { thread_id: threadId, missing: true };
    if (!res.ok) throw new Error(String(res.status));
    const state = (await res.json()) as { values?: StateValues };
    return { thread_id: threadId, values: state.values ?? {} };
  } catch {
    return { thread_id: threadId };
  }
}

/** Fetch states with bounded parallelism (chunked Promise.all). */
async function fetchStatesChunked(
  ids: string[],
): Promise<Map<string, ThreadStateResult>> {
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

/** Thread search helper (metadata graph=pipeline, optional thread status). */
async function threadSearch(
  status?: string,
): Promise<ThreadRef[]> {
  const res = await fetch(`${AEGRA_URL}/threads/search`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      metadata: { graph: "pipeline" },
      ...(status ? { status } : {}),
      limit: SEARCH_LIMIT,
    }),
    cache: "no-store",
  });
  if (!res.ok) throw new Error(`thread search failed: ${res.status}`);
  return (await res.json()) as ThreadRef[];
}

/** Display label: title, else the issue's first line (undefined if neither). */
function labelOf(values?: StateValues): string | undefined {
  const title = values?.title?.trim();
  if (title) return title;
  const firstLine = values?.issue?.split("\n")[0]?.trim();
  return firstLine || undefined;
}

export async function GET() {
  try {
    // 1. Everything the snapshot needs, in parallel: the queue items, the
    //    draft index, the config pins, the meta settings, and the
    //    active-candidate thread searches (busy + interrupted — the worker's
    //    candidate sets).
    const [
      queueItems,
      draftItems,
      pins,
      metaItems,
      busyThreads,
      interruptedThreads,
    ] = await Promise.all([
      storeSearch(["pipeline", "queue"], SEARCH_LIMIT),
      storeSearch(["pipeline", "drafts"], SEARCH_LIMIT),
      storeSearch(["pipeline", "pins"], PINS_LIMIT),
      storeSearch(["pipeline", "meta"], META_LIMIT),
      threadSearch("busy"),
      threadSearch("interrupted"),
    ]);

    // 2. Meta: the concurrency limit (worker's tolerance: missing/malformed
    //    -> 1, clamped >= 1) and the pause flag (shared isPausedMeta — only
    //    a literal {"paused": true} pauses).
    const concVal = (
      metaItems.find((i) => i.key === "queue_concurrency")?.value ?? {}
    ) as { concurrency?: unknown };
    const rawConc = concVal.concurrency;
    const concurrency =
      typeof rawConc === "number" && Number.isFinite(rawConc)
        ? Math.max(1, Math.floor(rawConc))
        : 1;
    const paused = isPausedMeta(metaItems);
    const defaultName = defaultConfigName(metaItems);

    // 3. Queue rows: fetch every queued thread's state (chunked, tolerant),
    //    join, then rank in the worker's dispatch order — FIFO by
    //    enqueued_at, tie-break thread id (the shared comparator; the page's
    //    ranks and the thread page's position banner come from it).
    const states = await fetchStatesChunked(queueItems.map((i) => i.key));
    const rows: QueueRow[] = queueItems
      .map((item) => {
        const value = (item.value ?? {}) as {
          enqueued_at?: string;
          attempts?: number;
          last_error?: string;
        };
        const state = states.get(item.key) ?? {};
        const values = state.values;
        return {
          thread_id: item.key,
          position: 0, // assigned below, after the sort
          enqueued_at: String(value.enqueued_at ?? ""),
          attempts:
            typeof value.attempts === "number" && value.attempts > 0
              ? value.attempts
              : undefined,
          last_error:
            typeof value.last_error === "string" ? value.last_error : undefined,
          title: labelOf(values),
          repo: values?.repo,
          status: values?.status,
          config: configNameOf(item.key, pins, defaultName),
          // 404 (thread deleted while queued) only — a failed state fetch
          // leaves the row values-less but NOT "missing".
          missing: state.missing === true ? true : undefined,
        } satisfies QueueRow;
      })
      .sort((a, b) =>
        compareQueueOrder(a.enqueued_at, a.thread_id, b.enqueued_at, b.thread_id),
      );
    rows.forEach((row, idx) => {
      row.position = idx + 1;
    });

    // 4. Active issues: the worker's candidate sets (busy/interrupted
    //    pipeline threads), most recently updated first, capped like the
    //    worker. The fetched status decides the row: ACTIVE_STATUSES hold a
    //    slot; "error" runs don't but stay visible (their run is dead);
    //    done/cancelled/draft/queued drop out (a just-finished run).
    const candidates = new Map<string, ThreadRef>();
    for (const t of [...busyThreads, ...interruptedThreads]) {
      if (t.thread_id) candidates.set(String(t.thread_id), t);
    }
    const ordered = [...candidates.values()].sort((a, b) =>
      // Most recently updated first (ties fall back to id — the worker's
      // candidate order, which decides what the cap keeps).
      (b.updated_at ?? "").localeCompare(a.updated_at ?? "") ||
      String(b.thread_id ?? "").localeCompare(String(a.thread_id ?? "")),
    );
    const activeStates = await fetchStatesChunked(
      ordered.slice(0, MAX_ACTIVE_FETCH).map((t) => String(t.thread_id)),
    );
    const active: ActiveRow[] = [];
    for (const t of ordered.slice(0, MAX_ACTIVE_FETCH)) {
      const tid = String(t.thread_id);
      const state = activeStates.get(tid);
      const status = state?.values?.status;
      if (!status || !(ACTIVE_STATUSES.has(status) || status === "error")) {
        continue;
      }
      active.push({
        thread_id: tid,
        title: labelOf(state.values),
        repo: state.values?.repo,
        status,
        config: configNameOf(tid, pins, defaultName),
        updated_at: t.updated_at,
      });
    }

    // 4b. Draft rows: the exhaustive "Not in queue" list from the draft index
    // (pipeline/drafts). Display fields come from the thread state (drafts are
    // a bounded set, so this fan-out is cheap); a 404 (a deleted thread whose
    // index item the sweep hasn't pruned yet) marks the row missing rather than
    // dropping it. Newest first by draft_since (ties fall back to thread id).
    const draftStates = await fetchStatesChunked(draftItems.map((i) => i.key));
    const drafts: DraftRow[] = draftItems
      .map((item) => {
        const value = (item.value ?? {}) as { draft_since?: string };
        const state = draftStates.get(item.key) ?? {};
        const values = state.values;
        return {
          thread_id: item.key,
          title: labelOf(values),
          repo: values?.repo,
          status: values?.status,
          config: configNameOf(item.key, pins, defaultName),
          draft_since: value.draft_since,
          missing: state.missing === true ? true : undefined,
        } satisfies DraftRow;
      })
      .sort(
        (a, b) =>
          (b.draft_since ?? "").localeCompare(a.draft_since ?? "") ||
          String(b.thread_id ?? "").localeCompare(String(a.thread_id ?? "")),
      );

    // 5. Filter options derived from the data actually present (no extra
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
