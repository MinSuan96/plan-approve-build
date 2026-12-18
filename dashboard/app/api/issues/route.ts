import { NextRequest, NextResponse } from "next/server";
import { configNameOf, defaultConfigName } from "@/lib/pins";

// Batched issues list: ONE request from the browser replaces the old N+1
// pattern (1 thread search + a /state call per thread). The server does the
// fan-out (parallel, chunked) and returns only the compact fields the issues
// table needs — plus pagination metadata.
//
// TWO modes — the Issues page lazy-loads its "All issues" section:
//
// - `mode=attention` (the page load + its poll while the section is hidden):
//   the global "needs attention" list ONLY. Candidates come from the (fresh)
//   thread search payload — every thread whose run is paused (`interrupted`)
//   OR dead (`error`: a stranded thread whose interrupt outlived its run) —
//   capped, resolved through the row cache, needsAttention-filtered. No
//   rows, no options, no pagination: the load path costs two searches + a
//   handful of cached reads.
// - `mode=full` (the default; the revealed section + its polls + post-
//   mutation refreshes): the FILTERED, paginated list over EVERY issue —
//   the q/status/repo/config filters are SERVER-SIDE now, so a filter
//   matches across ALL threads instead of slicing the current page — plus
//   the attention list and the filter options (derived from the whole
//   index, pre-filter: stable lists, no phantom options).
//
// Both modes' rows come from ONE short-TTL row cache. Detection never waits
// on it (candidates are found by the fresh search payload); the cache only
// ever stores display fields (title/status/repo/interrupts) for the 10s
// polls. Config names are resolved per request from the pins — never cached
// (a cached entry can never carry a stale pin).

const AEGRA_URL = process.env.AEGRA_URL ?? "http://localhost:2026";
// How many thread-state fetches to run concurrently per chunk (bounded so a
// big fan-out doesn't stampede Aegra/Postgres).
const STATE_CHUNK = 40;
const MAX_LIMIT = 100;
// The search pulls every pipeline thread id (cheap — ids/metadata only) so
// the endpoint can report `total`, slice any page, and find the attention
// candidates. Aegra's search cap is 1000.
const ID_SEARCH_LIMIT = 1000;
// Cap on how many candidate threads get their state fetched for the global
// "needs attention" list (bounds the fan-out on a large paused-gate backlog).
const EXTRA_ATTENTION_CAP = 50;
// Config pins + meta settings (same caps as /api/queue): the "pipeline type"
// column and its filter options. A failed read here degrades to no names
// (rows show "—", filter options empty) — thread data is the primary payload.
const PINS_LIMIT = 500;
const META_LIMIT = 100;
// Row cache TTL. The revealed table polls every 10s; 20s keeps its
// status/title fields near-live while bounding the rebuild cost (~one index
// fetch per two polls). Detection is search-driven, so the TTL never delays
// a NEW attention item — it only ever ages display fields. Aegra serves
// state reads at a bounded throughput: caching the repeated fan-out (and
// shrinking it to the candidates in attention mode) is what keeps the
// 10s polls cheap.
const ROWS_TTL_MS = 20_000;

interface ThreadRef {
  thread_id: string;
  created_at: string;
  // Thread-level status ("idle" | "busy" | "interrupted" | "error").
  // "interrupted" means the run is paused at an interrupt — for this
  // pipeline, a gate/escalation awaiting a human. "error" means the run
  // died — a stranded thread's interrupt can outlive it. Not the pipeline's
  // own state status.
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
   * per request, never stored in the row cache. */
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

/** The displayed status: the pipeline's own status, else the shape a
 * values-less/interrupted row implies. MIRRORS the issues page's rowStatus
 * — the server-side status filter compares against it. */
function rowStatus(r: IssueRow): string {
  return r.values?.status ?? (r.interrupted ? "awaiting_gate" : "error");
}

/** The displayed label: title, else the issue's first line, else the
 * placeholder. MIRRORS the issues page's labelOf — the server-side q filter
 * compares against it. */
function labelOf(values?: IssueRow["values"]): string {
  return (
    values?.title?.trim() ||
    values?.issue?.split("\n")[0]?.trim() ||
    "untitled issue"
  );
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

const rowsCache = new Map<string, { row: IssueRow; at: number }>();

/** Resolve rows for `refs` through the cache: fresh hits are free, misses
 * are fetched (chunked) and stored. Result order follows `refs`. */
async function resolveRows(refs: ThreadRef[]): Promise<IssueRow[]> {
  const now = Date.now();
  const missing = refs.filter((t) => {
    const hit = rowsCache.get(t.thread_id);
    return !hit || now - hit.at > ROWS_TTL_MS;
  });
  if (missing.length > 0) {
    const fetched = await fetchRowsChunked(missing);
    for (const r of fetched) {
      rowsCache.set(r.thread_id, { row: r, at: now });
    }
  }
  // Bound the cache (Map iterates in insertion order — drop the oldest).
  for (const key of rowsCache.keys()) {
    if (rowsCache.size <= 1500) break;
    rowsCache.delete(key);
  }
  return refs.map((t) => rowsCache.get(t.thread_id)!.row);
}

/** The attention list, shared by BOTH modes: the search payload's paused
 * (`interrupted`) and stranded (`error`) threads — capped, so a large
 * backlog can't fan the state reads out without bound — resolved through
 * the row cache and needsAttention-filtered. `threads` must already be
 * sorted newest-first (the candidate order follows it). */
async function attentionFor(
  threads: ThreadRef[],
  pins: { key: string; value: unknown }[],
  defaultName: string | null,
): Promise<IssueRow[]> {
  const candidates = threads
    .filter((t) => t.status === "interrupted" || t.status === "error")
    .slice(0, EXTRA_ATTENTION_CAP);
  const rows = await resolveRows(candidates);
  return rows
    .map((r) => ({
      ...r,
      config: configNameOf(r.thread_id, pins, defaultName),
    }))
    .filter(needsAttention);
}

export async function GET(req: NextRequest) {
  const sp = req.nextUrl.searchParams;
  const mode = sp.get("mode") === "attention" ? "attention" : "full";
  try {
    // 1. Every pipeline thread (ids + created_at + run status), newest
    //    first — plus the config pins and meta settings, read IN PARALLEL
    //    (the same store reads /api/queue does). Tolerance: a pins/meta
    //    failure degrades to no config names (rows show "—", filter options
    //    empty) instead of failing the list — thread data is the primary
    //    payload here.
    const [threads, pins, metaItems] = await Promise.all([
      threadSearch(),
      storeSearch(["pipeline", "pins"], PINS_LIMIT).catch(() => []),
      storeSearch(["pipeline", "meta"], META_LIMIT).catch(() => []),
    ]);
    const defaultName = defaultConfigName(metaItems);
    threads.sort((a, b) => (b.created_at ?? "").localeCompare(a.created_at ?? ""));

    // 2. The attention list (BOTH modes — the section is always visible;
    //    detection is search-driven, so it is fresh on every poll).
    const attention = await attentionFor(threads, pins, defaultName);

    // 3. Attention-only mode: the page load / hidden-section poll needs
    //    NOTHING else — no rows, no options, no pagination.
    if (mode === "attention") {
      return NextResponse.json(
        { attention },
        { headers: { "cache-control": "no-store" } },
      );
    }

    // 4. Full mode: the rows index over EVERY thread (through the cache),
    //    config names resolved per request, filter options derived from the
    //    whole index (pre-filter — stable lists, no phantom options).
    const allRows = await resolveRows(threads);
    const indexed = allRows.map((r) => ({
      ...r,
      config: configNameOf(r.thread_id, pins, defaultName),
    }));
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
