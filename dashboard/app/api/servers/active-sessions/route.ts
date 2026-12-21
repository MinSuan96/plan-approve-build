import { NextRequest, NextResponse } from "next/server";

// Active-session listing for an OpenCode server (the thread page's
// degraded-load warning re-check). This route deliberately exposes SESSION
// LISTING routes only: the expensive model-availability probe stays solely in
// the backend resolver, where it is gated on models the active check shows
// idle. Never add a generation endpoint here.
//
// NOTE (accepted trade-off, see ./test/route.ts): an authenticated dashboard
// user can make the server fetch an arbitrary http(s) URL (SSRF-ish against
// the dashboard host's network). Fine for a personal single-password tool;
// revisit before exposing the dashboard to untrusted networks.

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

function refOf(model: unknown): string | null {
  if (!model || typeof model !== "object") return null;
  const record = model as Record<string, unknown>;
  const provider =
    typeof record.providerID === "string" && record.providerID
      ? record.providerID
      : typeof record.provider === "string" && record.provider
        ? record.provider
        : "";
  const id =
    typeof record.id === "string" && record.id
      ? record.id
      : typeof record.model === "string" && record.model
        ? record.model
        : "";
  return provider && id ? `${provider}/${id}` : null;
}

function activeIds(payload: unknown): string[] {
  const data =
    payload && typeof payload === "object" && "data" in payload
      ? (payload as { data: unknown }).data
      : payload;
  if (Array.isArray(data)) {
    return data
      .map((item) =>
        typeof item === "string"
          ? item
          : item && typeof item === "object" && typeof item.id === "string"
            ? item.id
            : "",
      )
      .filter(Boolean);
  }
  if (data && typeof data === "object") return Object.keys(data);
  return [];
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
      { error: "url must be an http(s) URL" },
      { status: 400 },
    );
  }
  const password = typeof body.password === "string" ? body.password : "";

  try {
    const activeRes = await fetch(`${url.origin}/api/session/active`, {
      headers: { authorization: BASIC(password) },
      cache: "no-store",
      signal: AbortSignal.timeout(8000),
    });
    if (activeRes.status === 401) {
      return NextResponse.json(
        {
          error:
            "rejected (401) — wrong password? opencode serve prints a NEW random password on every restart.",
        },
        { status: 401 },
      );
    }
    if (!activeRes.ok) {
      return NextResponse.json(
        { error: `server answered ${activeRes.status}` },
        { status: 502 },
      );
    }

    const activePayload = await activeRes.json();
    const ids = activeIds(activePayload);
    const sessions = await Promise.all(
      ids.map(async (id) => {
        const res = await fetch(
          `${url.origin}/api/session/${encodeURIComponent(id)}`,
          {
            headers: { authorization: BASIC(password) },
            cache: "no-store",
            signal: AbortSignal.timeout(8000),
          },
        );
        if (!res.ok) {
          throw new Error(`session ${id} answered ${res.status}`);
        }
        const session = (await res.json()) as { data?: unknown };
        const value =
          session && typeof session === "object" && "data" in session
            ? session.data
            : session;
        const model =
          value && typeof value === "object"
            ? refOf((value as Record<string, unknown>).model)
            : null;
        return { id, model };
      }),
    );
    return NextResponse.json({ sessions });
  } catch (err) {
    return NextResponse.json(
      {
        error: `unreachable: ${err instanceof Error ? err.message : String(err)}`,
      },
      { status: 502 },
    );
  }
}
