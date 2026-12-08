// OpenCode web-UI session links (client side).
//
// `opencode serve` serves a password-protected web UI on the SAME origin as
// its HTTP API. A session deep link is
//
//     <origin>/server/<serverKey>/session/<sessionId>
//
// where `serverKey` is the base64url (unpadded) of the server URL the web app
// knows itself by. The app registers its single server as `location.origin`
// (verified against opencode v2.4.5's bundled web app), so the key MUST be
// computed from the same origin the link is opened with — a mismatched key
// renders a blank page upstream (anomalyco/opencode#61776). That is also why
// a machine-local url (`localhost`, or Docker's `host.docker.internal` alias,
// which a browser can never resolve) has to be rewritten to the host the
// dashboard was opened with (the page's hostname — Tailscale/LAN/DNS names
// alike) BEFORE the key is computed: the rewritten origin is what the browser
// will see as `location.origin`.
//
// Opening the link shows the web UI's sign-in panel (the server password);
// the dashboard never embeds credentials in the URL — the Copy-password
// button beside the link covers pasting it (and the 30-day session cookie
// means it is only needed once per host:port).

/** Hosts that only resolve on the machine itself. */
const LOOPBACK_HOSTS = new Set(["localhost", "127.0.0.1", "::1", "[::1]", "0.0.0.0"]);

/** Docker/Podman's "the machine I run on" aliases — a BROWSER can never
 *  resolve these (they exist inside containers), so a configured url using
 *  one is unreachable from the dashboard's clients and must be rewritten. */
const CONTAINER_HOST_ALIASES = new Set(["host.docker.internal", "host.containers.internal"]);

/** True when a URL hostname is loopback-only (unreachable from other machines). */
export function isLoopbackHost(hostname: string): boolean {
  return LOOPBACK_HOSTS.has(hostname.toLowerCase());
}

/** base64url without padding — matches the web app's own server-key encoder. */
export function base64UrlEncode(text: string): string {
  // Origins are ASCII (scheme://host:port), so btoa is safe here.
  return btoa(text)
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=+$/g, "");
}

/**
 * The web-UI deep link for one session, or null when the server url is not a
 * usable http(s) url. A machine-local configured host (loopback, or a
 * Docker "host machine" alias the browser can never resolve) is swapped for
 * `linkHost` — the dashboard's own page hostname, i.e. the address the user
 * reached the dashboard from, which the OpenCode server (same machine) is
 * reachable at. With no page signal (dashboard opened on loopback) a loopback
 * url stays as-is and a container alias becomes `localhost` (the best
 * reachable guess on the machine itself). The server key is computed from the
 * FINAL origin, per the note above.
 */
export function buildSessionUrl(
  serverUrl: string,
  sessionId: string,
  linkHost: string | null,
): string | null {
  let url: URL;
  try {
    url = new URL(serverUrl.trim());
  } catch {
    return null;
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") return null;
  if (!sessionId) return null;

  const hostname = url.hostname.toLowerCase();
  let host = url.hostname;
  if (isLoopbackHost(hostname) || CONTAINER_HOST_ALIASES.has(hostname)) {
    if (linkHost !== null && linkHost !== "") {
      host = linkHost;
    } else if (!isLoopbackHost(hostname)) {
      host = "localhost";
    }
  }
  const port = url.port ? `:${url.port}` : "";
  const origin = `${url.protocol}//${host}${port}`;

  return `${origin}/server/${base64UrlEncode(origin)}/session/${encodeURIComponent(sessionId)}`;
}

/**
 * Copy text to the clipboard. `navigator.clipboard` only exists in secure
 * contexts — a dashboard opened over plain http on a LAN ip is NOT one — so
 * the legacy execCommand path (which must run synchronously inside the click
 * handler) is taken first when the async API is missing, and as a last resort
 * when a write is rejected. Returns success.
 */
export async function copyText(text: string): Promise<boolean> {
  if (!navigator.clipboard || typeof navigator.clipboard.writeText !== "function") {
    return legacyCopy(text);
  }
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    return legacyCopy(text);
  }
}

function legacyCopy(text: string): boolean {
  const previousFocus = document.activeElement;
  const field = Object.assign(document.createElement("textarea"), { value: text });
  field.setAttribute("readonly", "");
  field.style.cssText = "position:fixed;inset-block-start:0;opacity:0";
  document.body.append(field);
  field.select();
  try {
    return document.execCommand("copy");
  } finally {
    field.remove();
    // Selecting the temporary field can move focus; restore it either way.
    (previousFocus as HTMLElement | null)?.focus?.({ preventScroll: true });
  }
}
