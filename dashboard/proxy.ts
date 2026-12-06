import { NextRequest, NextResponse } from "next/server";
import { SESSION_COOKIE, verifySession } from "@/lib/auth";

// Next 16: the middleware convention is renamed to proxy.ts.
// Everything except the login surface requires a valid session cookie.
export async function proxy(req: NextRequest) {
  const token = req.cookies.get(SESSION_COOKIE)?.value;
  const ok = token ? await verifySession(token) : false;

  if (!ok) {
    const url = req.nextUrl.clone();
    url.pathname = "/login";
    url.search = "";
    return NextResponse.redirect(url);
  }
  return NextResponse.next();
}

export const config = {
  matcher: [
    // Skip Next.js internals, static files, and the login surface itself.
    "/((?!_next/static|_next/image|favicon.ico|login|api/login).*)",
  ],
};