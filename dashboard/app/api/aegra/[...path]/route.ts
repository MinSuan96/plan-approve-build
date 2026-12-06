import { NextRequest, NextResponse } from "next/server";

// All dashboard API calls go through here: the browser never talks to Aegra
// directly (single origin; the login middleware covers these routes).
// SSE responses are streamed through untouched.

const AEGRA_URL = process.env.AEGRA_URL ?? "http://localhost:2026";

async function proxy(
  req: NextRequest,
  params: { path: string[] },
  method: string,
) {
  const url = req.nextUrl;
  const target = `${AEGRA_URL}/${params.path.join("/")}${url.search}`;

  const headers = new Headers();
  const contentType = req.headers.get("content-type");
  if (contentType) headers.set("content-type", contentType);

  const init: RequestInit = { method, headers, cache: "no-store" };
  if (method !== "GET" && method !== "HEAD") {
    init.body = await req.arrayBuffer();
  }

  try {
    const upstream = await fetch(target, init);
    const resHeaders = new Headers();
    const ct = upstream.headers.get("content-type");
    if (ct) resHeaders.set("content-type", ct);
    resHeaders.set("cache-control", "no-store");
    // Stream the body through (SSE included) — do not buffer.
    return new Response(upstream.body, {
      status: upstream.status,
      headers: resHeaders,
    });
  } catch (err) {
    return NextResponse.json(
      { error: "aegra unreachable", detail: String(err) },
      { status: 502 },
    );
  }
}

type RouteContext = { params: Promise<{ path: string[] }> };

export async function GET(req: NextRequest, ctx: RouteContext) {
  return proxy(req, await ctx.params, "GET");
}
export async function POST(req: NextRequest, ctx: RouteContext) {
  return proxy(req, await ctx.params, "POST");
}
export async function PUT(req: NextRequest, ctx: RouteContext) {
  return proxy(req, await ctx.params, "PUT");
}
export async function PATCH(req: NextRequest, ctx: RouteContext) {
  return proxy(req, await ctx.params, "PATCH");
}
export async function DELETE(req: NextRequest, ctx: RouteContext) {
  return proxy(req, await ctx.params, "DELETE");
}