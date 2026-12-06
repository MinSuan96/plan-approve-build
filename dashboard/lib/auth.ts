// Session cookie helpers (jose, edge-compatible).
//
// Single shared password (DASHBOARD_PASSWORD env). On login we sign a 7-day
// HS256 JWT; middleware verifies it on every request.

import { SignJWT, jwtVerify } from "jose";

export const SESSION_COOKIE = "pab_session";
const SESSION_TTL_SECONDS = 7 * 24 * 60 * 60;

function secret(): Uint8Array {
  const password = process.env.DASHBOARD_PASSWORD;
  if (!password) {
    throw new Error("DASHBOARD_PASSWORD is not set");
  }
  return new TextEncoder().encode(password);
}

export async function signSession(): Promise<string> {
  return new SignJWT({ sub: "dashboard" })
    .setProtectedHeader({ alg: "HS256" })
    .setIssuedAt()
    .setExpirationTime(`${SESSION_TTL_SECONDS}s`)
    .sign(secret());
}

export async function verifySession(token: string): Promise<boolean> {
  try {
    await jwtVerify(token, secret(), { algorithms: ["HS256"] });
    return true;
  } catch {
    return false;
  }
}

/**
 * Resolve the cookie's Secure flag for this request.
 *
 * Browsers REJECT Secure cookies over plain http (outside localhost), so a
 * production-hardcoded `secure: true` silently kills sessions for anyone on
 * a LAN/Tailscale address — login appears to do nothing and bounces back to
 * /login. Instead: an explicit DASHBOARD_COOKIE_SECURE env wins; otherwise
 * the flag follows the scheme the request actually arrived with (direct
 * https, or a reverse proxy forwarding x-forwarded-proto).
 */
export function cookieSecure(req: {
  nextUrl: { protocol: string };
  headers: { get(name: string): string | null };
}): boolean {
  const env = process.env.DASHBOARD_COOKIE_SECURE;
  if (env !== undefined) return env === "true";
  return (
    req.nextUrl.protocol === "https:" ||
    req.headers.get("x-forwarded-proto") === "https"
  );
}

export function sessionCookieOptions(secure: boolean) {
  return {
    httpOnly: true,
    sameSite: "lax" as const,
    path: "/",
    maxAge: SESSION_TTL_SECONDS,
    secure,
  };
}