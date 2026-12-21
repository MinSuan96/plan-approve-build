"use client";

import { useEffect, useRef, useState } from "react";
import { buildSessionUrl, copyText, isLoopbackHost } from "@/lib/session-links";
import { storeSearch } from "@/lib/store";
import { IconCheck, IconCopy } from "./icons";

/** One store-tracked session: ``pipeline/sessions/<thread_id>`` -> ``<stage key>``.
 *  Written by the graph the moment a session exists (nodes/agents.py), so it
 *  also covers runs cancelled before the id reached the checkpointed state. */
export interface SessionTracking {
  session: string;
  role: string;
  /** The concrete model this agent execution resolved to (agent stages only;
   *  shell sessions and server-default resolutions carry none). */
  model?: string;
  /** When ``model`` was resolved (ISO-8601 seconds). */
  at?: string;
}

/** Role -> server entry (``pipeline/servers``). */
export interface ServerEntry {
  url: string;
  password?: string;
}

/** Everything the session-link row needs for one thread. */
export interface ThreadSessionData {
  /** stage key -> session (only for the thread currently loaded). */
  sessions: Record<string, SessionTracking>;
  servers: Record<string, ServerEntry>;
  /** Host for loopback rewrites (the dashboard's own page hostname); null =
   *  keep the configured host as-is. */
  linkHost: string | null;
}

const SESSION_LINK_TITLE =
  "Open this session in the OpenCode web UI. It asks for the server password — use Copy password. " +
  "From other machines the OpenCode server must listen on all interfaces " +
  "(opencode serve --hostname 0.0.0.0) with this port allowed through the firewall.";

/**
 * The thread's session-tracking items + server registry + the link host (the
 * page's own hostname), kept fresh while a run is in flight (a stage's link
 * appears as soon as its session is created, not only after the node
 * returns). Store failures are swallowed — session links are a convenience
 * and must never affect the page.
 */
export function useThreadSessions(threadId: string, running: boolean): ThreadSessionData {
  const [tick, setTick] = useState(0);
  const [loadedFor, setLoadedFor] = useState<string | null>(null);
  const [sessions, setSessions] = useState<Record<string, SessionTracking>>({});
  const [servers, setServers] = useState<Record<string, ServerEntry>>({});
  const [linkHost, setLinkHost] = useState<string | null>(null);

  // While a run is in flight, new sessions appear as stages start — bump a
  // tick on a slower cadence than the state poller and let the fetch effect
  // re-run (session ids are stable per stage).
  useEffect(() => {
    if (!running) return;
    const t = window.setInterval(() => setTick((x) => x + 1), 4_000);
    return () => window.clearInterval(t);
  }, [running]);

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const [sessionItems, serverItems] = await Promise.all([
          storeSearch(["pipeline", "sessions", threadId], 200),
          storeSearch(["pipeline", "servers"], 10),
        ]);
        if (cancelled) return;
        // The link host: the hostname this page was opened with. The URL the
        // user reached the dashboard by (Tailscale IP, LAN IP, DNS/mDNS name)
        // is exactly the address the OpenCode server — same machine — is
        // reachable at, so the session links follow it uniformly. Loopback →
        // null: configured urls stay as-is (a localhost link works on the
        // machine itself).
        const host = window.location.hostname;
        setLinkHost(isLoopbackHost(host) ? null : host);

        const nextSessions: Record<string, SessionTracking> = {};
        for (const item of sessionItems) {
          const v = item.value as
            | { session?: unknown; role?: unknown; model?: unknown; at?: unknown }
            | null
            | undefined;
          if (
            v &&
            typeof v.session === "string" &&
            v.session !== "" &&
            typeof v.role === "string" &&
            v.role !== ""
          ) {
            nextSessions[item.key] = {
              session: v.session,
              role: v.role,
              ...(typeof v.model === "string" && v.model !== ""
                ? { model: v.model }
                : {}),
              ...(typeof v.at === "string" && v.at !== "" ? { at: v.at } : {}),
            };
          }
        }
        const nextServers: Record<string, ServerEntry> = {};
        for (const item of serverItems) {
          const v = item.value as { url?: unknown; password?: unknown } | null | undefined;
          if (v && typeof v.url === "string" && v.url !== "") {
            nextServers[item.key] = {
              url: v.url,
              password: typeof v.password === "string" && v.password !== "" ? v.password : undefined,
            };
          }
        }
        setSessions(nextSessions);
        setServers(nextServers);
        // `loadedFor` makes a thread switch drop the OUTGOING thread's
        // sessions immediately instead of showing them until the fetch lands.
        setLoadedFor(threadId);
      } catch {
        // best effort — the panel simply shows no links
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [threadId, tick]);

  return {
    sessions: loadedFor === threadId ? sessions : {},
    servers,
    linkHost,
  };
}

/** `review` -> "Open session"; `review:1` -> "Reviewer 2" (parallel reviewers). */
function entryLabel(key: string): string {
  const sep = key.indexOf(":");
  if (sep === -1) return "Open session";
  const n = Number(key.slice(sep + 1));
  return Number.isInteger(n) && n >= 0 ? `Reviewer ${n + 1}` : "Session";
}

/**
 * The session-link row at the top of an agent stage's panel: one deep link per
 * OpenCode session the stage created, plus the Copy-password button for the
 * role's server (the web UI's sign-in panel needs it; it changes on every
 * `opencode serve` restart).
 */
export function StageSessionLinks({
  stageId,
  data,
}: {
  stageId: string;
  data: ThreadSessionData;
}) {
  const entries = Object.entries(data.sessions)
    .filter(([key]) => key === stageId || key.startsWith(`${stageId}:`))
    .sort(([a], [b]) => a.localeCompare(b));
  if (entries.length === 0) return null;

  // A stage's sessions all live on one server (its kind fixes the role).
  const role = entries[0][1].role;
  const server = data.servers[role];

  return (
    <div className="mb-3 flex flex-wrap items-center gap-x-3 gap-y-1.5 rounded border border-border bg-muted/40 px-3 py-2 text-xs">
      {entries.map(([key, entry]) => {
        const href = buildSessionUrl(server?.url ?? "", entry.session, data.linkHost);
        const label = entryLabel(key);
        return href ? (
          <a
            key={key}
            href={href}
            target="_blank"
            rel="noreferrer"
            title={SESSION_LINK_TITLE}
            className="font-medium text-accent underline underline-offset-2"
          >
            {label} ↗
          </a>
        ) : (
          <span key={key} className="text-muted-foreground" title={SESSION_LINK_TITLE}>
            {label} — the <span className="font-mono">{entry.role}</span> server has no usable url
          </span>
        );
      })}
      <span className="text-muted-foreground">
        OpenCode web UI · <span className="font-mono">{role}</span> server
      </span>
      {server?.password && <CopyPasswordButton role={role} password={server.password} />}
    </div>
  );
}

function CopyPasswordButton({ role, password }: { role: string; password: string }) {
  const [feedback, setFeedback] = useState<{ ok: boolean; message: string } | null>(null);
  const timerRef = useRef<number | null>(null);
  // VoiceOver skips a live-region message identical to the previous one;
  // tracking the last message lets a repeat differ by a no-break space.
  const lastMsgRef = useRef("");

  // Never stack feedback timers; clear the pending one on unmount.
  useEffect(
    () => () => {
      if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    },
    [],
  );

  async function handleCopy() {
    const ok = await copyText(password);
    let message = ok ? "Copied" : "Copy failed — reveal it on Settings and copy manually";
    if (message === lastMsgRef.current) message += "\u00A0";
    lastMsgRef.current = message;
    setFeedback({ ok, message });
    if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    timerRef.current = window.setTimeout(() => {
      setFeedback(null);
      lastMsgRef.current = "";
    }, 2_000);
  }

  return (
    <span className="inline-flex items-center gap-1.5">
      <button
        type="button"
        onClick={() => void handleCopy()}
        aria-label={`Copy password — the ${role} server password`}
        className="inline-flex min-h-6 items-center gap-1 rounded border border-border-strong px-2 py-0.5 font-medium text-muted-foreground hover:text-foreground"
      >
        {feedback?.ok ? <IconCheck size={12} /> : <IconCopy size={12} />}
        {feedback?.ok ? "Copied" : "Copy password"}
      </button>
      {/* The confirmation IS the live region — kept outside the button and
          always in the accessibility tree (empty until a copy), per the
          copy-button guidance; announces success AND failure. */}
      <span role="status" className="text-muted-foreground">
        {feedback?.message ?? ""}
      </span>
    </span>
  );
}
