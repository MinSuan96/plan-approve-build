"use client";

import { useLayoutEffect, useState } from "react";

/**
 * True only after client-side hydration. Use to render deterministic
 * markup on the server (avoids hydration mismatches for clock/locale/
 * browser-dependent values), then upgrade on the client.
 *
 * Flips via useLayoutEffect (not useEffect): the upgrade runs synchronously
 * after commit and BEFORE paint, so client-mounted content never paints the
 * pre-mount state. That matters for RelativeTime — every freshly mounted row
 * would otherwise first paint the wide absolute timestamp and snap to the
 * narrow relative one a frame later, reflowing the auto-layout table (a
 * visible zig-zag on issues-page pagination).
 */
export function useMounted(): boolean {
  const [mounted, setMounted] = useState(false);
  useLayoutEffect(() => setMounted(true), []);
  return mounted;
}