// Delete an issue's worktrees AND branch when the issue goes away OUTSIDE the
// graph: thread/issue deletion and config-deletion cancellation. The graph
// cleans up at its own terminal states (done / cancelled / the terminal
// escalated stage) — these exits bypass the graph, so the dashboard does it
// here.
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
  branch?: string;
  worktree?: string;
  test_worktree?: string;
}

interface GithubConfig {
  owner?: string;
  token?: string;
}

export interface CleanupResult {
  removed: string[];
  failed: { role: string; directory: string; error: string }[];
}

/**
 * Delete the issue's dev + test worktrees and its branch. Reads the thread
 * state (BEFORE the thread goes away — it names the worktree dirs and the
 * branch) and the server registry + GitHub config, then delegates the
 * OpenCode calls to /api/worktrees/cleanup. Returns null when there was
 * nothing to clean (no state / no worktrees and no branch / thread gone); a
 * CleanupResult otherwise (check `failed` for partial failures).
 *
 * ``keepBranch`` cleans the worktrees but RETAINS the branch — mirroring the
 * graph's terminal ``done`` branch (the work may be wanted); the default
 * deletes the branch too, like the graph's ``cancel``/delete cleanup.
 */
export async function cleanupIssueWorktrees(
  threadId: string,
  opts?: { keepBranch?: boolean },
): Promise<CleanupResult | null> {
  // 1. The thread's state: repo + branch + worktree dirs.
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
  const branch = values.branch?.trim() || "";
  const keepBranch = opts?.keepBranch === true;
  if (!values.worktree && !values.test_worktree && (!branch || keepBranch))
    return null; // never worked (or nothing to clean once the branch is retained)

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

  // 3. The GitHub config (pipeline/github -> config -> {owner, token}) — the
  // route builds the one-shot authenticated remote URL for the branch
  // deletion (same trust model as /api/github/test: the token rides the
  // request body, never the browser).
  let github: GithubConfig | null = null;
  try {
    const items = await storeSearch(["pipeline", "github"], 5);
    for (const item of items) {
      if (item.key === "config" && item.value && typeof item.value === "object") {
        github = item.value as GithubConfig;
      }
    }
  } catch {
    // Config unreadable: the route falls back to the neutral "origin" remote.
  }

  // 4. The cleanup route (server-side OpenCode calls, Basic auth).
  const res = await fetch("/api/worktrees/cleanup", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      repo: values.repo ?? "",
      branch: keepBranch ? null : branch || null,
      github: github && github.owner && github.token ? github : null,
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