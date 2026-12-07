import { NextRequest, NextResponse } from "next/server";

// Repo picker source (new-issue page): the OpenCode projects a server knows
// about, filtered to those under a workspace directory and returned as
// workspace-relative paths. A repo the pipeline can work on is exactly a
// registered OpenCode project under the workspace (worktree creation requires
// registration), so this list is never bigger than what actually works.
//
// Same proxy + SSRF note as ./test/route.ts.

const BASIC = (password: string) =>
  `Basic ${Buffer.from(`opencode:${password}`).toString("base64")}`;

export async function POST(req: NextRequest) {
  let body: { url?: unknown; password?: unknown; workspace?: unknown };
  try {
    body = await req.json();
  } catch {
    return NextResponse.json({ error: "invalid body" }, { status: 400 });
  }

  const raw = typeof body.url === "string" ? body.url.trim() : "";
  if (!raw || !/^https?:\/\//.test(raw)) {
    return NextResponse.json(
      { error: "url must be an http(s) URL" },
      { status: 400 },
    );
  }
  const workspace =
    typeof body.workspace === "string" ? body.workspace.trim().replace(/[\\/]+$/, "") : "";
  const password = typeof body.password === "string" ? body.password : "";

  try {
    const res = await fetch(`${raw.replace(/\/$/, "")}/api/project`, {
      headers: { authorization: BASIC(password) },
      cache: "no-store",
      signal: AbortSignal.timeout(8000),
    });
    if (!res.ok) {
      return NextResponse.json(
        { error: `server answered ${res.status}` },
        { status: 502 },
      );
    }
    const payload = (await res.json()) as unknown;
    // Envelope inconsistency upstream: /api/project returns a bare list,
    // other endpoints wrap in {data: [...]}. Handle both.
    const items = Array.isArray(payload)
      ? payload
      : Array.isArray((payload as { data?: unknown }).data)
        ? ((payload as { data: unknown[] }).data)
        : [];
    const repos: string[] = [];
    for (const item of items) {
      if (typeof item !== "object" || item === null) continue;
      const rec = item as { canonical?: unknown; vcs?: unknown };
      // Only git checkouts: the project list tags git repos with vcs:"git";
      // plain folders (no vcs key) are not repos the pipeline can work on.
      if (rec.vcs !== "git") continue;
      const canonical = rec.canonical;
      if (typeof canonical !== "string" || !canonical.trim()) continue;
      if (!workspace) {
        // No workspace filter: offer the project path itself.
        repos.push(canonical.trim());
        continue;
      }
      const norm = canonical.replace(/[\\/]+$/, "").toLowerCase();
      const wsNorm = workspace.toLowerCase();
      if (!norm.startsWith(wsNorm + "\\") && !norm.startsWith(wsNorm + "/")) continue;
      const rel = norm.slice(wsNorm.length + 1);
      // Normalize separators to "/" for display and storage.
      repos.push(rel.replace(/\\/g, "/"));
    }
    repos.sort((a, b) => a.localeCompare(b));
    return NextResponse.json({ repos: [...new Set(repos)] });
  } catch (err) {
    return NextResponse.json(
      { error: `unreachable: ${err instanceof Error ? err.message : String(err)}` },
      { status: 502 },
    );
  }
}
