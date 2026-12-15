import { NextRequest, NextResponse } from "next/server";

// Worktree + branch cleanup for the exits that bypass the graph: issue/thread
// deletion and config-deletion cancellation. (The graph cleans up at its own
// terminal states — done / cancelled / the terminal escalated stage — via
// src/plan_approve_build/nodes/agents.py:cleanup_worktrees +
// cleanup_branches; this route is the TS mirror for deletions.)
//
// Mechanics, mirroring the Python helpers:
// - prefer the OpenCode worktree API (DELETE /api/worktree, force) when the
//   repo has a project registration — that is how the worktree was created;
// - otherwise a plain `git worktree remove --force` through the shell API
//   (fresh-clone shell worktrees under <workspace>/.worktrees);
// - after the worktrees go, the issue's BRANCH is deleted too: `git branch -D`
//   on the dev server (plus its origin branch via `git push --delete` when the
//   remote still lists it) and on the testing server (local only — origin is
//   the same GitHub repo);
// - removal is FORCED: uncommitted work is lost by design (the record of a
//   finished issue is the merged PR); best-effort per target — failures are
//   reported, never thrown.
//
// Same trust model as /api/servers/test and /api/github/test: the caller (pages
// that already read the store) passes the server url/password (and the GitHub
// owner/token for the one-shot authenticated remote URL) in the body; the
// browser never talks to the OpenCode servers directly.

interface ServerEntry {
  url?: unknown;
  password?: unknown;
  workspace?: unknown;
}

interface GithubEntry {
  owner?: unknown;
  token?: unknown;
}

interface CleanupBody {
  repo?: unknown;
  branch?: unknown; // the issue's branch (state.branch) — deleted at terminals
  github?: GithubEntry; // pipeline/github -> config -> {owner, token}
  worktree?: unknown; // the dev worktree directory (state.worktree)
  testWorktree?: unknown; // the testing-server worktree (state.test_worktree)
  dev?: ServerEntry;
  test?: ServerEntry;
  // OpenCode session ids to force-stop BEFORE the worktrees go (the cancel
  // path: the agents must stop editing before the checkout is deleted).
  sessions?: unknown;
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

/** Strip the GitHub token from command output before it reaches the response
 * (git error messages echo the URL they were given) — mirrors agents.py's
 * `_scrub`. */
function scrub(text: string, token: string): string {
  return token ? text.split(token).join("***") : text;
}

/** The repo's basename — the GitHub identity the remote URL needs (mirrors
 * agents.py's `repo_name`). */
function repoBasename(repo: string): string {
  return repo.replace(/\\/g, "/").replace(/\/+$/, "").split("/").pop() ?? "";
}

/** Whether `git show-ref` still lists the local branch (idempotency: a branch
 * already gone counts as removed — mirrors the worktree helper's check). */
async function branchStillExists(
  server: Server,
  repo: string,
  branch: string,
): Promise<boolean> {
  try {
    const { exit } = await runShell(
      server,
      `git show-ref --verify --quiet refs/heads/${branch}`,
      repo,
    );
    return exit === 0;
  } catch {
    return true; // can't verify: never claim a removal
  }
}

/** `git branch -D` in the repo dir; throws on a real failure. A missing branch
 * counts as deleted (a prior cleanup or a manual delete got there first) —
 * mirrors the Python helper's idempotency check. */
async function deleteLocalBranch(
  server: Server,
  repo: string,
  branch: string,
  token: string,
): Promise<void> {
  let result: { exit: number; output: string };
  try {
    result = await runShell(server, `git branch -D ${branch}`, repo);
  } catch (err) {
    throw new Error(err instanceof Error ? err.message : String(err));
  }
  if (result.exit === 0) return;
  if (!(await branchStillExists(server, repo, branch))) return; // already gone
  throw new Error(
    `git branch -D ${branch} failed (exit ${result.exit}): ${scrub(result.output, token).slice(-200)}`,
  );
}

/** Delete the branch on origin: `git ls-remote --heads` first — an empty
 * listing means it is already gone (never pushed, or GitHub auto-deleted it
 * after merge: idempotent success); otherwise `git push --delete`. */
async function deleteOriginBranch(
  server: Server,
  repo: string,
  url: string,
  branch: string,
  token: string,
): Promise<void> {
  let listing: { exit: number; output: string };
  try {
    listing = await runShell(
      server,
      `git ls-remote --heads "${url}" refs/heads/${branch}`,
      repo,
    );
  } catch (err) {
    throw new Error(err instanceof Error ? err.message : String(err));
  }
  if (listing.exit !== 0) {
    throw new Error(
      `git ls-remote failed (exit ${listing.exit}): ${scrub(listing.output, token).slice(-200)}`,
    );
  }
  if (!listing.output.trim()) return; // already gone on the remote
  let result: { exit: number; output: string };
  try {
    result = await runShell(
      server,
      `git push "${url}" --delete refs/heads/${branch}`,
      repo,
    );
  } catch (err) {
    throw new Error(err instanceof Error ? err.message : String(err));
  }
  if (result.exit !== 0) {
    throw new Error(
      `origin branch deletion failed (exit ${result.exit}): ${scrub(result.output, token).slice(-200)}`,
    );
  }
}

/** Force-stop one OpenCode session: interrupt it (stops agent runs) and kill
 * its RUNNING shell commands (the interrupt alone cannot stop a session
 * shell's process — verified against v2.5.0). Mirrors the Python client's
 * ``interrupt_session`` + ``kill_running_session_shells``. Returns true when
 * the session answered on THIS server (so the caller can stop trying the
 * other roles); false when it is gone / unreachable here. Best-effort: a
 * per-shell kill failure never masks the rest. */
async function stopSession(server: Server, sessionId: string): Promise<boolean> {
  let interrupted = false;
  try {
    const res = await ocFetch(server, "POST", `/api/session/${sessionId}/interrupt`, {});
    interrupted = res.ok;
  } catch {
    interrupted = false;
  }
  if (!interrupted) return false; // session not on this server: try the next
  // Kill the session's RUNNING shell commands (location-scoped to its working
  // directory, like the Python client).
  try {
    const sessRes = await ocFetch(server, "GET", `/api/session/${sessionId}`);
    if (!sessRes.ok) return true; // interrupted; the directory is unreadable
    const sess = unwrap(await sessRes.json()) as
      | { location?: { directory?: string } }
      | null;
    const directory = String(sess?.location?.directory ?? "");
    const location = directory
      ? `?location[directory]=${encodeURIComponent(directory)}`
      : "";
    const msgRes = await ocFetch(server, "GET", `/api/session/${sessionId}/message`);
    if (!msgRes.ok) return true;
    const messages = unwrap(await msgRes.json());
    if (!Array.isArray(messages)) return true;
    for (const message of messages) {
      const m = message as { type?: string; status?: string; shellID?: string };
      if (m?.type !== "shell" || m?.status !== "running" || !m.shellID) continue;
      try {
        await ocFetch(server, "DELETE", `/api/shell/${m.shellID}${location}`);
      } catch {
        // best effort per shell — keep killing the rest
      }
    }
  } catch {
    // best effort — the interrupt landed
  }
  return true;
}

export async function POST(req: NextRequest) {
  let body: CleanupBody;
  try {
    body = (await req.json()) as CleanupBody;
  } catch {
    return NextResponse.json({ error: "invalid body" }, { status: 400 });
  }

  const repo = typeof body.repo === "string" ? body.repo.trim() : "";
  const branch = typeof body.branch === "string" ? body.branch.trim() : "";
  const ghOwner =
    typeof body.github?.owner === "string" ? body.github.owner.trim() : "";
  const ghToken =
    typeof body.github?.token === "string" ? body.github.token.trim() : "";
  const testWorktree =
    typeof body.testWorktree === "string" ? body.testWorktree.trim() : "";

  // 0. Force-stop the issue's OpenCode sessions FIRST (the cancel path: the
  // agents must stop editing before the worktrees go). Best-effort — a
  // session on no server (deleted / unreachable) is skipped; a session id
  // lives on exactly one server, so try dev then test until one answers.
  const sessions = Array.isArray(body.sessions)
    ? body.sessions.filter(
        (s): s is string => typeof s === "string" && s.trim().length > 0,
      )
    : [];
  if (sessions.length > 0) {
    const stopServers = [toServer(body.dev), toServer(body.test)].filter(
      (s): s is Server => s !== null,
    );
    for (const sessionId of sessions) {
      for (const server of stopServers) {
        const stopped = await stopSession(server, sessionId);
        if (stopped) break; // the session lives on THIS server
      }
    }
  }

  const targets: { role: string; directory: string; server: Server | null }[] =
    [];
  const pairs: [string, string | undefined, ServerEntry | null | undefined][] = [
    ["dev", typeof body.worktree === "string" ? body.worktree : undefined, body.dev],
    ["test", testWorktree || undefined, body.test],
  ];
  for (const [role, directory, entry] of pairs) {
    if (directory && directory.trim()) {
      targets.push({ role, directory: directory.trim(), server: toServer(entry) });
    }
  }

  const removed: string[] = [];
  const failed: FailedEntry[] = [];
  if (targets.length === 0 && !branch) {
    return NextResponse.json({ removed, failed });
  }
  if (!repo) {
    for (const t of targets) {
      failed.push({ role: t.role, directory: t.directory, error: "issue has no repo" });
    }
    if (branch) {
      failed.push({ role: "dev", directory: branch, error: "issue has no repo" });
    }
    return NextResponse.json({ removed, failed });
  }

  // 1. Worktree removal (forced — uncommitted work is lost by design).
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

  // 2. Branch deletion — AFTER the worktrees (the branch must not be checked
  // out anywhere). dev: the local branch + the origin branch (independent
  // best-effort steps); test: the local branch only (origin is the same GitHub
  // repo — dev already deleted it; guarded by the test worktree field, like
  // the Python helper). One-shot authenticated URL when GitHub is configured,
  // the neutral "origin" otherwise.
  if (branch) {
    const url =
      ghOwner && ghToken
        ? `https://x-access-token:${ghToken}@github.com/${ghOwner}/${repoBasename(repo)}.git`
        : "origin";
    const fail = (role: string, err: unknown) =>
      failed.push({
        role,
        directory: branch,
        error: err instanceof Error ? err.message : String(err),
      });

    const dev = toServer(body.dev);
    let devRepo: string | null = null;
    if (!dev) {
      fail("dev", new Error("no 'dev' server configured (pipeline/servers)"));
    } else {
      try {
        devRepo = await resolveRepoDir(dev, repo);
      } catch (err) {
        fail("dev", err);
      }
    }
    if (dev && devRepo) {
      try {
        await deleteLocalBranch(dev, devRepo, branch, ghToken);
      } catch (err) {
        fail("dev", err);
      }
      try {
        await deleteOriginBranch(dev, devRepo, url, branch, ghToken);
      } catch (err) {
        fail("origin", err);
      }
    }

    if (testWorktree) {
      const test = toServer(body.test);
      if (!test) {
        fail("test", new Error("no 'test' server configured (pipeline/servers)"));
      } else {
        try {
          const repoDir = await resolveRepoDir(test, repo);
          await deleteLocalBranch(test, repoDir, branch, ghToken);
        } catch (err) {
          fail("test", err);
        }
      }
    }
  }
  return NextResponse.json({ removed, failed });
}
