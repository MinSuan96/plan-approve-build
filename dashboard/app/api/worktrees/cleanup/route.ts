import { NextRequest, NextResponse } from "next/server";

// Worktree cleanup for the exits that bypass the graph: issue/thread deletion
// and config-deletion cancellation. (The graph cleans up at its own terminal
// states — done / cancelled / the terminal escalated stage — via
// src/plan_approve_build/nodes/agents.py:cleanup_worktrees; this route is the
// TS mirror for deletions.)
//
// Mechanics, mirroring the Python helper:
// - prefer the OpenCode worktree API (DELETE /api/worktree, force) when the
//   repo has a project registration — that is how the worktree was created;
// - otherwise a plain `git worktree remove --force` through the shell API
//   (fresh-clone shell worktrees under <workspace>/.worktrees);
// - removal is FORCED: uncommitted work is lost by design (the branch is the
//   record); best-effort per worktree — failures are reported, never thrown.
//
// Same trust model as /api/servers/test: the caller (pages that already read
// the store) passes the server url/password in the body; the browser never
// talks to the OpenCode servers directly.

interface ServerEntry {
  url?: unknown;
  password?: unknown;
  workspace?: unknown;
}

interface CleanupBody {
  repo?: unknown;
  worktree?: unknown; // the dev worktree directory (state.worktree)
  testWorktree?: unknown; // the testing-server worktree (state.test_worktree)
  dev?: ServerEntry;
  test?: ServerEntry;
}

interface FailedEntry {
  role: string;
  directory: string;
  error: string;
}

const BASIC = (password: string) =>
  `Basic ${Buffer.from(`opencode:${password}`).toString("base64")}`;

interface Server {
  url: string;
  password: string;
  workspace: string;
}

/** Validate + normalize a store server entry (pipeline/servers -> <role>). */
function toServer(entry: ServerEntry | null | undefined): Server | null {
  const url = typeof entry?.url === "string" ? entry.url.trim() : "";
  if (!url) return null;
  const password = typeof entry?.password === "string" ? entry.password : "";
  const workspace =
    typeof entry?.workspace === "string" ? entry.workspace.trim() : "";
  return { url, password, workspace };
}

/** workspace + repo (relative, slashes either way) -> one path; the separator
 * follows the workspace's own style (mirrors agents.py:_join_path). */
function joinPath(workspace: string, rel: string): string {
  const ws = workspace.replace(/[\\/]+$/, "");
  const r = rel.trim().replace(/^[\\/]+/, "").replace(/[\\/]+$/, "").replace(/\\/g, "/");
  const sep = workspace.includes("\\") ? "\\" : "/";
  return `${ws}${sep}${r.replace(/\//g, sep)}`;
}

async function ocFetch(
  server: Server,
  method: string,
  path: string,
  body?: unknown,
): Promise<Response> {
  const headers: Record<string, string> = {
    authorization: BASIC(server.password),
  };
  if (body !== undefined) headers["content-type"] = "application/json";
  return fetch(`${server.url.replace(/\/$/, "")}${path}`, {
    method,
    headers,
    ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
    cache: "no-store",
    signal: AbortSignal.timeout(15_000),
  });
}

/** The `{data: ...}` envelope the OpenCode API wraps most listings in. */
function unwrap(payload: unknown): unknown {
  if (payload && typeof payload === "object" && "data" in payload) {
    return (payload as { data: unknown }).data;
  }
  return payload;
}

/** Run a command to completion (poll 0.5s, bounded) — mirrors the Python
 * client's run_shell_command. Returns (exit, output). */
async function runShell(
  server: Server,
  command: string,
  cwd: string,
): Promise<{ exit: number; output: string }> {
  const start = await ocFetch(server, "POST", "/api/shell", { command, cwd });
  if (!start.ok) throw new Error(`shell start failed: ${start.status}`);
  const startPayload = unwrap(await start.json()) as { id?: string } | null;
  const id = startPayload?.id;
  if (!id) throw new Error("shell start returned no id");
  for (let i = 0; i < 120; i++) {
    const statusRes = await ocFetch(server, "GET", `/api/shell/${id}`);
    if (statusRes.ok) {
      const status = unwrap(await statusRes.json()) as
        | { status?: string; exit?: number }
        | null;
      if (status?.status === "exited") {
        let output = "";
        const outRes = await ocFetch(server, "GET", `/api/shell/${id}/output`);
        if (outRes.ok) {
          const out = unwrap(await outRes.json()) as { output?: string } | null;
          output = out?.output ?? "";
        }
        return { exit: status.exit ?? 0, output };
      }
    }
    await new Promise((r) => setTimeout(r, 500));
  }
  throw new Error(`shell command timed out: ${command}`);
}

/** The project whose canonical directory matches (mirrors client.find_project). */
async function findProject(
  server: Server,
  directory: string,
): Promise<{ id: string } | null> {
  const res = await ocFetch(server, "GET", "/api/project");
  if (!res.ok) return null;
  const payload = unwrap(await res.json());
  const projects = Array.isArray(payload) ? payload : [];
  const target = directory.replace(/\\/g, "/").replace(/\/$/, "").toLowerCase();
  for (const p of projects) {
    const canonical = String(p?.canonical ?? "")
      .replace(/\\/g, "/")
      .replace(/\/$/, "")
      .toLowerCase();
    if (canonical === target) return { id: String(p?.id ?? "") };
  }
  return null;
}

/** Resolve the repo checkout directory on the server (mirrors repo_dir):
 * a repo with a slash is a legacy relative path (used as-is); a bare name
 * resolves flat (workspace/<name>) first, then nested (workspace/repo/<name>)
 * — the first that is a git repo wins. */
async function resolveRepoDir(
  server: Server,
  repo: string,
): Promise<string> {
  if (!server.workspace) {
    throw new Error("server has no workspace configured");
  }
  const candidates =
    repo.includes("/") || repo.includes("\\")
      ? [joinPath(server.workspace, repo)]
      : [
          joinPath(server.workspace, repo),
          joinPath(server.workspace, `repo/${repo}`),
        ];
  for (const candidate of candidates) {
    try {
      const { exit, output } = await runShell(
        server,
        "git rev-parse --is-inside-work-tree",
        candidate,
      );
      if (exit === 0 && output.trim().toLowerCase() === "true") {
        return candidate;
      }
    } catch {
      // spawn failure == directory missing: try the next candidate
    }
  }
  throw new Error(`no git checkout found for '${repo}' in the server workspace`);
}

/** Whether `git worktree list` still shows the directory (idempotency: a
 * worktree already gone counts as removed — mirrors the Python helper). */
async function worktreeStillListed(
  server: Server,
  repo: string,
  directory: string,
): Promise<boolean> {
  try {
    const { exit, output } = await runShell(
      server,
      "git worktree list --porcelain",
      repo,
    );
    if (exit !== 0) return true; // can't verify: never claim a removal
    const target = directory.replace(/\\/g, "/").replace(/\/$/, "").toLowerCase();
    for (const line of output.split("\n")) {
      if (line.startsWith("worktree ")) {
        const path = line
          .slice("worktree ".length)
          .trim()
          .replace(/\\/g, "/")
          .replace(/\/$/, "")
          .toLowerCase();
        if (path === target) return true;
      }
    }
    return false;
  } catch {
    return true;
  }
}

/** Force-remove one worktree (API when registered, plain git otherwise). */
async function removeWorktree(
  server: Server,
  repo: string,
  directory: string,
): Promise<void> {
  let apiError: string | null = null;
  let project: { id: string } | null = null;
  try {
    project = await findProject(server, repo);
  } catch {
    project = null; // API unreachable: the shell path may still work
  }
  if (project) {
    try {
      const res = await ocFetch(server, "DELETE", "/api/worktree", {
        projectID: project.id,
        directory,
        force: true,
      });
      if (res.ok) return;
      apiError = `worktree API ${res.status}`;
    } catch (err) {
      apiError = `worktree API: ${err instanceof Error ? err.message : String(err)}`;
    }
  }
  let result: { exit: number; output: string };
  try {
    result = await runShell(
      server,
      `git worktree remove --force "${directory}"`,
      repo,
    );
  } catch (err) {
    throw new Error(
      apiError ? `${apiError}; shell: ${String(err)}` : String(err),
    );
  }
  if (result.exit === 0) return;
  if (!(await worktreeStillListed(server, repo, directory))) return;
  throw new Error(
    `git worktree remove failed (exit ${result.exit}): ${result.output.slice(-200)}`,
  );
}

export async function POST(req: NextRequest) {
  let body: CleanupBody;
  try {
    body = (await req.json()) as CleanupBody;
  } catch {
    return NextResponse.json({ error: "invalid body" }, { status: 400 });
  }

  const repo = typeof body.repo === "string" ? body.repo.trim() : "";
  const targets: { role: string; directory: string; server: Server | null }[] =
    [];
  const pairs: [string, string | undefined, ServerEntry | null | undefined][] = [
    ["dev", typeof body.worktree === "string" ? body.worktree : undefined, body.dev],
    ["test", typeof body.testWorktree === "string" ? body.testWorktree : undefined, body.test],
  ];
  for (const [role, directory, entry] of pairs) {
    if (directory && directory.trim()) {
      targets.push({ role, directory: directory.trim(), server: toServer(entry) });
    }
  }

  const removed: string[] = [];
  const failed: FailedEntry[] = [];
  if (targets.length === 0) {
    return NextResponse.json({ removed, failed });
  }
  if (!repo) {
    for (const t of targets) {
      failed.push({ role: t.role, directory: t.directory, error: "issue has no repo" });
    }
    return NextResponse.json({ removed, failed });
  }

  for (const t of targets) {
    if (!t.server) {
      failed.push({
        role: t.role,
        directory: t.directory,
        error: `no '${t.role}' server configured (pipeline/servers)`,
      });
      continue;
    }
    try {
      const repoDir = await resolveRepoDir(t.server, repo);
      await removeWorktree(t.server, repoDir, t.directory);
      removed.push(t.directory);
    } catch (err) {
      failed.push({
        role: t.role,
        directory: t.directory,
        error: err instanceof Error ? err.message : String(err),
      });
    }
  }
  return NextResponse.json({ removed, failed });
}
