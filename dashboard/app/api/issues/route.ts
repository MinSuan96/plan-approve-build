import { NextRequest, NextResponse } from "next/server";
import { configNameOf, defaultConfigName } from "@/lib/pins";

// Batched issues list: ONE request from the browser replaces the old N+1
// pattern (1 thread search + a /state call per thread). The server does the
// fan-out (parallel, chunked) and returns only the compact fields the issues
// table needs — plus pagination metadata. Supports on-demand pages: the
// caller asks for one [offset, offset+limit) slice and only THAT page's
// thread states are fetched.

const AEGRA_URL = process.env.AEGRA_URL ?? "http://localhost:2026";
// How many thread-state fetches to run concurrently per chunk (bounded so a
// big page doesn't stampede Aegra/Postgres). Sized so a normal request (one
// page + the attention candidates) fits in a single parallel round.
const STATE_CHUNK = 40;
const MAX_LIMIT = 100;
// The search pulls every pipeline thread id (cheap — ids/metadata only) so the
// endpoint can report `total` and slice any page. Aegra's search cap is 1000.
const ID_SEARCH_LIMIT = 1000;
// Cap on how many OFF-PAGE threads get their state fetched for the global
// "needs attention" list (bounds the fan-out on a large paused-gate backlog).
const EXTRA_ATTENTION_CAP = 50;
// Config pins + meta settings (same caps as /api/queue): the "pipeline type"
// column and its filter options. A failed read here degrades to no names
// (rows show "—", filter options empty) — thread data is the primary payload.
const PINS_LIMIT = 500;
const META_LIMIT = 100;
// Attention rows are cached per thread for a short TTL. The candidates
// (threads paused at a gate or abandoned mid-run) change rarely, and
// re-fetching their states on every 10s poll was the main repeated cost —
// Aegra serves state reads at a bounded throughput, so each extra fetch adds
// real latency. Page rows are ALWAYS fresh; only these side rows cache.
const ATTENTION_TTL_MS = 60_000;
const attentionCache = new Map<string, { row: IssueRow; at: number }>();

interface ThreadRef {
  thread_id: string;
  created_at: string;
  // Thread-level status ("idle" | "busy" | "interrupted"). "interrupted" means
  // the run is paused at an interrupt — for this pipeline, a gate/escalation
  // awaiting a human. Not the pipeline's own state status.
  status?: string;
}

interface IssueRow {
  thread_id: string;
  created_at: string;
  values?: {
    status?: string;
    round?: number;
    issue?: string;
    title?: string;
    repo?: string;
  };
  interrupted?: boolean;
  /** Pinned pipeline config name (null/undefined = unresolvable). Resolved
   * per request, never stored in the attention cache. */
  config?: string | null;
}

/** One thread's compact row: its state's display fields + whether it's paused
 * on an interrupt. A failed state fetch yields a values-less row (the table
 * still lists it) rather than dropping the thread. */
async function fetchRow(t: ThreadRef): Promise<IssueRow> {
  try {
    const sres = await fetch(`${AEGRA_URL}/threads/${t.thread_id}/state`, {
      cache: "no-store",
    });
    if (!sres.ok) throw new Error(String(sres.status));
    const state = (await sres.json()) as {
      values?: IssueRow["values"];
      interrupts?: unknown[];
    };
    return {
      thread_id: t.thread_id,
      created_at: t.created_at,
      values: state.values ?? {},
      interrupted: (state.interrupts ?? []).length > 0,
    };
  } catch {
    return { thread_id: t.thread_id, created_at: t.created_at };
  }
}

/** A row needs attention when its pipeline state is paused at a gate,
 * escalated, or holds any interrupt. Mirrors the dashboard's original
 * client-side check so the section behaves the same. */
function needsAttention(r: IssueRow): boolean {
  const st = r.values?.status;
  return st === "awaiting_gate" || st === "escalated" || r.interrupted === true;
}

/** Fetch rows for `refs` with bounded parallelism (chunked Promise.all). */
async function fetchRowsChunked(refs: ThreadRef[]): Promise<IssueRow[]> {
  const rows: IssueRow[] = [];
  for (let i = 0; i < refs.length; i += STATE_CHUNK) {
    const chunk = refs.slice(i, i + STATE_CHUNK);
    rows.push(...(await Promise.all(chunk.map(fetchRow))));
  }
  return rows;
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

/** Thread search helper: every pipeline thread (ids + created_at only). */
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

/** Resolve attention candidates: fresh cache hits are free, misses are
 * fetched (chunked) and stored. Result order follows `refs`. */
async function resolveExtras(refs: ThreadRef[]): Promise<IssueRow[]> {
  const now = Date.now();
  const missing = refs.filter((t) => {
    const hit = attentionCache.get(t.thread_id);
    return !hit || now - hit.at > ATTENTION_TTL_MS;
  });
  const fetched = await fetchRowsChunked(missing);
  for (const r of fetched) {
    attentionCache.set(r.thread_id, { row: r, at: now });
  }
  // Bound the cache (Map iterates in insertion order — drop the oldest).
  for (const key of attentionCache.keys()) {
    if (attentionCache.size <= 1500) break;
    attentionCache.delete(key);
  }
  return refs.map((t) => attentionCache.get(t.thread_id)!.row);
}

export async function GET(req: NextRequest) {
  const sp = req.nextUrl.searchParams;
  const offset = Math.max(0, parseInt(sp.get("offset") ?? "0", 10) || 0);
  const limit = Math.min(
    MAX_LIMIT,
    Math.max(1, parseInt(sp.get("limit") ?? "20", 10) || 20),
  );

  try {
    // 1. Every pipeline thread (ids + created_at), newest first — plus the
    //    config pins and meta settings, read IN PARALLEL (the same store
    //    reads /api/queue does). Tolerance: a pins/meta failure degrades to
    //    no config names (rows show "—", filter options empty) instead of
    //    failing the list — thread data is the primary payload here.
    const [threads, pins, metaItems] = await Promise.all([
      threadSearch(),
      storeSearch(["pipeline", "pins"], PINS_LIMIT).catch(() => []),
      storeSearch(["pipeline", "meta"], META_LIMIT).catch(() => []),
    ]);
    const defaultName = defaultConfigName(metaItems);
    threads.sort((a, b) => (b.created_at ?? "").localeCompare(a.created_at ?? ""));
    const total = threads.length;
    const page = threads.slice(offset, offset + limit);

    // 2. Fetch this page's states AND the off-page attention candidates in
    //    parallel (they're independent — both only need the search result),
    //    each fan-out chunked.
    //
    // 3. Global "needs attention" list: the on-page rows that need attention,
    //    plus off-page threads whose THREAD status is "interrupted" (paused at
    //    a gate/escalation). The search payload carries that status, so
    //    finding candidates is free — only their states (for title/badge)
    //    cost a fetch, and that's capped. thread.status is only a CANDIDATE
    //    signal though: abandoned runs that were cancelled while paused also
    //    report "interrupted", so fetched rows go through the same
    //    needsAttention check as the page rows before joining the list.
    const pageIds = new Set(page.map((t) => t.thread_id));
    const extra = threads
      .filter((t) => t.status === "interrupted" && !pageIds.has(t.thread_id))
      .slice(0, EXTRA_ATTENTION_CAP);

    const [rows, extraRows] = await Promise.all([
      fetchRowsChunked(page),
      resolveExtras(extra),
    ]);
    // Resolve pipeline config names AFTER the attention cache read: the cache
    // holds values-only rows, so a cached entry can never carry a stale pin /
    // default name (the TTL only affects title/status — accepted).
    const withConfig = (r: IssueRow): IssueRow => ({
      ...r,
      config: configNameOf(r.thread_id, pins, defaultName),
    });
    const pageRows = rows.map(withConfig);
    const attention = [
      ...pageRows.filter(needsAttention),
      ...extraRows.map(withConfig).filter(needsAttention),
    ];

    // Filter options derived from the data actually present (same pattern as
    // /api/queue — no phantom options for deleted configs/repos).
    const repos = new Set<string>();
    const configs = new Set<string>();
    for (const r of [...pageRows, ...attention]) {
      if (r.values?.repo) repos.add(r.values.repo);
      if (r.config) configs.add(r.config);
    }

    return NextResponse.json(
      {
        rows: pageRows,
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