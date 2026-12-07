import { NextRequest, NextResponse } from "next/server";

// Connection test for the GitHub config (settings page): verifies the token
// is valid (GET /user). The repo is an issue property now, so there is no
// repo to check here. The token stays server-side (this route) and is never
// echoed back — only success/failure + the account login.

export async function POST(req: NextRequest) {
  let body: { owner?: unknown; token?: unknown };
  try {
    body = await req.json();
  } catch {
    return NextResponse.json({ error: "invalid body" }, { status: 400 });
  }

  const owner = typeof body.owner === "string" ? body.owner.trim() : "";
  const token = typeof body.token === "string" ? body.token.trim() : "";
  if (!owner || !token) {
    return NextResponse.json(
      { ok: false, error: "owner and token are both required" },
      { status: 400 },
    );
  }

  try {
    const res = await fetch("https://api.github.com/user", {
      headers: {
        authorization: `Bearer ${token}`,
        accept: "application/vnd.github+json",
      },
      cache: "no-store",
      signal: AbortSignal.timeout(8000),
    });
    if (res.status === 401) {
      return NextResponse.json({
        ok: false,
        error: "rejected (401) — bad or expired token",
      });
    }
    if (!res.ok) {
      return NextResponse.json({ ok: false, error: `GitHub answered ${res.status}` });
    }
    const data = (await res.json()) as { login?: string };
    return NextResponse.json({
      ok: true,
      login: data.login ?? owner,
      // Warn (but don't fail) when the token's account differs from the
      // configured owner — PRs would be opened under the wrong account.
      owner_matches: (data.login ?? "").toLowerCase() === owner.toLowerCase(),
    });
  } catch (err) {
    return NextResponse.json({
      ok: false,
      error: `unreachable: ${err instanceof Error ? err.message : String(err)}`,
    });
  }
}
