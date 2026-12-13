// Numeric thread creation for the new-issue page: allocate the next free
// number from /api/thread-id (the persisted counter in pipeline/meta), then
// create the thread WITH that explicit id. A 409 — the id was taken between
// allocation and creation by a concurrent submit (or the CLI) — re-allocates
// and retries, bounded. Old threads keep their UUIDs; numbering starts at 1.

const MAX_ATTEMPTS = 5;

/** Create a pipeline thread with a numeric id ("1", "2", ...). Returns the
 * created thread — its `thread_id` is the allocated number. Throws on a
 * genuine failure (allocator unreachable, Aegra error, repeated 409s). */
export async function createThreadWithNumericId(): Promise<{
  thread_id: string;
}> {
  let status = 0;
  for (let attempt = 0; attempt < MAX_ATTEMPTS; attempt++) {
    const aRes = await fetch("/api/thread-id", { method: "POST" });
    if (!aRes.ok) {
      throw new Error(`thread-id allocation failed: ${aRes.status}`);
    }
    const { thread_id } = (await aRes.json()) as { thread_id: string };
    const tRes = await fetch("/api/aegra/threads", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        threadId: thread_id,
        // graph_id at creation: a direct state write on a never-run thread
        // needs the graph associated (see new/page.tsx); `graph` stays the
        // dashboard's own search key for the issues list.
        metadata: { graph: "pipeline", graph_id: "pipeline" },
        ifExists: "raise",
      }),
    });
    if (tRes.ok) return (await tRes.json()) as { thread_id: string };
    // 409 = the id was taken first — re-allocate and retry; anything else
    // fails the submit (the caller surfaces the status).
    status = tRes.status;
    if (status !== 409) break;
  }
  throw new Error(`thread create failed: ${status}`);
}
