import { NextRequest, NextResponse } from "next/server";

// Connection test for the GitHub config (settings page): verifies the token
// and that the repo is reachable with it. The token stays server-side (this
// route) and is never echoed back — only a success/failure + repo metadata.

export async function POST(req: NextRequest) {
  let body: { owner?: unknown; repo?: unknown; token?: unknown };
  try {
    body = await req.json();
  } catch {
    return NextResponse.json({ error: "invalid body" }, { status: 400 });
  }

  const owner = typeof body.owner === "string" ? body.owner.trim() : "";
  const repo = typeof body.repo === "string" ? body.repo.trim() : "";
  const token = typeof body.token === "string" ? body.token.trim() : "";
  if (!owner || !repo || !token) {
    return NextResponse.json(
      { ok: false, error: "owner, repo and token are all required" },
      { status: 400 },
    );
  }

  try {
    const res = await fetch(
      `https://api.github.com/repos/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}`,
      {
        headers: {
          authorization: `Bearer ${token}`,
          accept: "application/vnd.github+json",
        },
        cache: "no-store",
        signal: AbortSignal.timeout(8000),
      },
    );
    if (res.status === 401) {
      return NextResponse.json({
        ok: false,
        error: "rejected (401) — bad or expired token",
      });
    }
    if (res.status === 404) {
      return NextResponse.json({
        ok: false,
        error: "repo not found (404) — wrong owner/repo, or the token lacks access",
      });
    }
    if (!res.ok) {
      return NextResponse.json({
        ok: false,
        error: `GitHub answered ${res.status}`,
      });
    }
    const data = (await res.json()) as {
      full_name?: string;
      private?: boolean;
    };
    return NextResponse.json({
      ok: true,
      full_name: data.full_name ?? `${owner}/${repo}`,
      private: data.private ?? false,
    });
  } catch (err) {
    return NextResponse.json({
      ok: false,
      error: `unreachable: ${err instanceof Error ? err.message : String(err)}`,
    });
  }
}
