import { NextRequest, NextResponse } from "next/server";

// Model listing for an OpenCode server (settings page + the model dropdowns).
// Same proxy + SSRF note as ./test/route.ts.

const BASIC = (password: string) =>
  `Basic ${Buffer.from(`opencode:${password}`).toString("base64")}`;

export interface ModelRef {
  providerID: string;
  id: string;
  name?: string;
}

export async function POST(req: NextRequest) {
  let body: { url?: unknown; password?: unknown };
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
  const password = typeof body.password === "string" ? body.password : "";

  try {
    const res = await fetch(`${raw.replace(/\/$/, "")}/api/model`, {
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
    const payload = (await res.json()) as { data?: unknown };
    const items = Array.isArray(payload.data) ? payload.data : [];
    const models: ModelRef[] = [];
    for (const item of items) {
      if (typeof item !== "object" || item === null) continue;
      const m = item as Record<string, unknown>;
      if (typeof m.providerID !== "string" || typeof m.id !== "string") continue;
      models.push({
        providerID: m.providerID,
        id: m.id,
        name: typeof m.name === "string" ? m.name : undefined,
      });
    }
    return NextResponse.json({ models });
  } catch (err) {
    return NextResponse.json(
      { error: `unreachable: ${err instanceof Error ? err.message : String(err)}` },
      { status: 502 },
    );
  }
}
