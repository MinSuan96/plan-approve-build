import { NextRequest, NextResponse } from "next/server";

// Connection test for an OpenCode server (settings page). The dashboard proxy
// makes this same-origin + session-authed; the browser never talks to the
// OpenCode server directly.
//
// NOTE (accepted trade-off, see plan/settings-config.md): an authenticated
// dashboard user can make the server fetch an arbitrary http(s) URL (SSRF-ish
// against the dashboard host's network). Fine for a personal single-password
// tool; revisit before exposing the dashboard to untrusted networks.

const BASIC = (password: string) =>
  `Basic ${Buffer.from(`opencode:${password}`).toString("base64")}`;

function validUrl(raw: unknown): URL | null {
  if (typeof raw !== "string" || !raw.trim()) return null;
  try {
    const url = new URL(raw.trim());
    return url.protocol === "http:" || url.protocol === "https:" ? url : null;
  } catch {
    return null;
  }
}

export async function POST(req: NextRequest) {
  let body: { url?: unknown; password?: unknown };
  try {
    body = await req.json();
  } catch {
    return NextResponse.json({ error: "invalid body" }, { status: 400 });
  }

  const url = validUrl(body.url);
  if (!url) {
    return NextResponse.json(
      { ok: false, error: "url must be an http(s) URL" },
      { status: 400 },
    );
  }
  const password = typeof body.password === "string" ? body.password : "";

  try {
    const res = await fetch(`${url.origin}/api/info`, {
      headers: { authorization: BASIC(password) },
      cache: "no-store",
      signal: AbortSignal.timeout(8000),
    });
    if (res.status === 401) {
      return NextResponse.json({
        ok: false,
        error: "rejected (401) — wrong password? opencode serve prints a NEW random password on every restart.",
      });
    }
    if (!res.ok) {
      return NextResponse.json({
        ok: false,
        error: `server answered ${res.status}`,
      });
    }
    const info = (await res.json()) as { version?: string };
    return NextResponse.json({ ok: true, version: info.version ?? "?" });
  } catch (err) {
    return NextResponse.json({
      ok: false,
      error: `unreachable: ${err instanceof Error ? err.message : String(err)}`,
    });
  }
}
