// Delete an issue's worktrees when the issue goes away OUTSIDE the graph:
// thread/issue deletion and config-deletion cancellation. The graph cleans up
// at its own terminal states (done / cancelled / the terminal escalated stage)
// — these exits bypass the graph, so the dashboard does it here.
//
// Best-effort: never throws. The caller reports failures (toasts) if it wants
// to — a cleanup problem must never block a deletion or a cancellation.

import { storeSearch } from "./store";

interface ServerInfo {
  url?: string;
  password?: string;
  workspace?: string;
}

interface IssueValues {
  repo?: string;
  worktree?: string;
  test_worktree?: string;
}

export interface CleanupResult {
  removed: string[];
  failed: { role: string; directory: string; error: string }[];
}

/**
 * Delete the issue's dev + test worktrees. Reads the thread state (BEFORE the
 * thread goes away — it names the worktree dirs) and the server registry,
 * then delegates the OpenCode calls to /api/worktrees/cleanup. Returns null
 * when there was nothing to clean (no state / no worktrees / thread gone);
 * a CleanupResult otherwise (check `failed` for partial failures).
 */
export async function cleanupIssueWorktrees(
  threadId: string,
): Promise<CleanupResult | null> {
  // 1. The thread's state: repo + worktree dirs.
  let values: IssueValues = {};
  try {
    const res = await fetch(`/api/aegra/threads/${threadId}/state`, {
      cache: "no-store",
    });
    if (!res.ok) return null;
    const state = (await res.json()) as { values?: IssueValues };
    values = state.values ?? {};
  } catch {
    return null; // state unreadable (thread gone?): nothing to do
  }
  if (!values.worktree && !values.test_worktree) return null; // never worked

  // 2. The server registry (pipeline/servers — Aegra scopes it per user).
  const servers: Record<string, ServerInfo> = {};
  try {
    const items = await storeSearch(["pipeline", "servers"], 20);
    for (const item of items) {
      if (item.value && typeof item.value === "object") {
        servers[item.key] = item.value as ServerInfo;
      }
    }
  } catch {
    // Server info unreadable: the route reports every target as failed.
  }

  // 3. The cleanup route (server-side OpenCode calls, Basic auth).
  const res = await fetch("/api/worktrees/cleanup", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      repo: values.repo ?? "",
      worktree: values.worktree ?? null,
      testWorktree: values.test_worktree ?? null,
      dev: servers.dev ?? null,
      test: servers.test ?? null,
    }),
  });
  if (!res.ok) {
    return {
      removed: [],
      failed: [
        {
          role: "cleanup",
          directory: "",
          error: `cleanup request failed: ${res.status} ${(await res.text().catch(() => "")).slice(0, 120)}`,
        },
      ],
    };
  }
  return (await res.json()) as CleanupResult;
}
