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

export const sessionCookieOptions = {
  httpOnly: true,
  sameSite: "lax" as const,
  path: "/",
  maxAge: SESSION_TTL_SECONDS,
  // Secure by default in production; override with DASHBOARD_COOKIE_SECURE
  // for plain-http access from other machines (e.g. LAN VM-A testing).
  secure:
    process.env.DASHBOARD_COOKIE_SECURE !== undefined
      ? process.env.DASHBOARD_COOKIE_SECURE === "true"
      : process.env.NODE_ENV === "production",
};