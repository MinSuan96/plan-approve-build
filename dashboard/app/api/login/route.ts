import { NextRequest, NextResponse } from "next/server";
import {
  SESSION_COOKIE,
  cookieSecure,
  sessionCookieOptions,
  signSession,
} from "@/lib/auth";

export async function POST(req: NextRequest) {
  let password: string;
  try {
    ({ password } = await req.json());
  } catch {
    return NextResponse.json({ error: "invalid body" }, { status: 400 });
  }

  const expected = process.env.DASHBOARD_PASSWORD;
  if (!expected || password !== expected) {
    return NextResponse.json({ error: "wrong password" }, { status: 401 });
  }

  const res = NextResponse.json({ ok: true });
  res.cookies.set(
    SESSION_COOKIE,
    await signSession(),
    sessionCookieOptions(cookieSecure(req)),
  );
  return res;
}