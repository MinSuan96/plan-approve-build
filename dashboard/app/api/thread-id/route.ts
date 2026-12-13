import { NextResponse } from "next/server";

// Numeric thread-id allocator (POST -> { thread_id: "<n>" }): thread ids are
// short numbers ("1", "2", ...) supplied at creation time. The "next number"
// counter is persisted in the store (`pipeline/meta` -> `thread_seq` ->
// `{"next": <int>}`) — the same Postgres-backed store as the threads — so
// numbering survives restarts and redeploys. Allocation reads the counter,
// increments PAST any number whose thread already exists (the gap case: the
// counter was ever lost/reset while threads remained), and persists the new
// value at allocation time so concurrent allocators diverge; the creator's
// 409-retry (dashboard/lib/thread-id.ts) remains the final arbiter. Old
// threads keep their UUIDs — numbering starts at 1, no migration. Auth-gated
// by proxy.ts like every other /api route.

const AEGRA_URL = process.env.AEGRA_URL ?? "http://localhost:2026";
const META_NS = ["pipeline", "meta"];
const SEQ_KEY = "thread_seq";
// Safety valve on the skip loop: a pathologically occupied range must not
// wedge the request (the creator's 409-retry would still be correct).
const MAX_SKIP = 10_000;

/** The persisted counter's next value; missing/malformed -> 1 (numbering
 * starts fresh — old UUID threads are never migrated). A failed store read
 * degrades to 1 the same way: the existence check below still keeps the
 * answer correct. */
async function readSeq(): Promise<number> {
  try {
    const res = await fetch(`${AEGRA_URL}/store/items/search`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ namespace_prefix: META_NS, limit: 100 }),
      cache: "no-store",
    });
    if (!res.ok) return 1;
    const data = (await res.json()) as {
      items?: { key: string; value: unknown }[];
    };
    const next = (data.items ?? [])
      .find((i) => i.key === SEQ_KEY)
      ?.value as { next?: unknown } | undefined;
    const n = next?.next;
    return typeof n === "number" && Number.isInteger(n) && n >= 1 ? n : 1;
  } catch {
    return 1;
  }
}

/** The skip loop's existence check: 200 = the number is taken, 404 = free.
 * Anything else (server error, unreachable Aegra) propagates — the allocator
 * never guesses whether a number is free. */
async function threadExists(id: string): Promise<boolean> {
  const res = await fetch(`${AEGRA_URL}/threads/${id}`, { cache: "no-store" });
  if (res.status === 404) return false;
  if (!res.ok) throw new Error(`thread lookup failed: ${res.status}`);
  return true;
}

async function allocate(): Promise<string> {
  let n = await readSeq();
  let skipped = 0;
  while (skipped < MAX_SKIP) {
    if (!(await threadExists(String(n)))) break;
    n += 1;
    skipped += 1;
  }
  if (skipped >= MAX_SKIP) {
    throw new Error(`no free thread id within ${MAX_SKIP} numbers`);
  }
  // Persist at allocation time (best effort — a lost write degrades to a
  // stale counter, which the skip loop + the creator's 409-retry resolve).
  try {
    await fetch(`${AEGRA_URL}/store/items`, {
      method: "PUT",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        namespace: META_NS,
        key: SEQ_KEY,
        value: { next: n + 1 },
      }),
      cache: "no-store",
    });
  } catch {
    /* best effort */
  }
  return String(n);
}

// Serialize allocations within this process: two concurrent POSTs must not
// read the same counter value and hand out the same id. (A multi-instance
// deployment still races ACROSS instances — the creator's 409-retry covers
// that.) A plain promise chain is enough; allocation is a few quick fetches.
let allocChain: Promise<unknown> = Promise.resolve();

export async function POST() {
  const run = allocChain.then(allocate, allocate);
  allocChain = run.catch(() => {});
  try {
    const threadId = await run;
    return NextResponse.json(
      { thread_id: threadId },
      { headers: { "cache-control": "no-store" } },
    );
  } catch (err) {
    return NextResponse.json(
      { error: "thread-id allocation failed", detail: String(err) },
      { status: 502, headers: { "cache-control": "no-store" } },
    );
  }
}
