"use client";

import { useEffect, useState } from "react";

/**
 * True only after client-side hydration. Use to render deterministic
 * markup on the server (avoids hydration mismatches for clock/locale/
 * browser-dependent values), then upgrade on the client.
 */
export function useMounted(): boolean {
  const [mounted, setMounted] = useState(false);
  useEffect(() => setMounted(true), []);
  return mounted;
}