"use client";

import { useMounted } from "@/lib/use-mounted";

function formatAbsolute(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
}

function formatRelative(iso: string): string | null {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return null;
  const seconds = Math.round((Date.now() - d.getTime()) / 1000);
  if (seconds < 60) return "just now";
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) {
    const restMinutes = minutes % 60;
    return restMinutes > 0 ? `${hours}h ${restMinutes}m ago` : `${hours}h ago`;
  }
  const days = Math.floor(hours / 24);
  if (days < 30) {
    const restHours = hours % 24;
    return restHours > 0 ? `${days}d ${restHours}h ago` : `${days}d ago`;
  }
  const months = Math.floor(days / 30);
  if (months < 12) return `${months}mo ago`;
  return `${Math.floor(months / 12)}y ago`;
}

/**
 * Timestamp: relative on the client ("2h 5m ago"), absolute on the server
 * and in the hover title — no hydration mismatch, full precision on demand.
 */
export function RelativeTime({ iso, className }: { iso: string; className?: string }) {
  const mounted = useMounted();
  const relative = mounted ? formatRelative(iso) : null;
  return (
    <time dateTime={iso} title={formatAbsolute(iso)} className={className}>
      {relative ?? formatAbsolute(iso)}
    </time>
  );
}