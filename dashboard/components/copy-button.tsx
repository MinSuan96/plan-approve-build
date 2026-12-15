"use client";

import { useEffect, useRef, useState, type MouseEvent } from "react";
import { IconCheck, IconCopy } from "@/components/icons";
import { copyText } from "@/lib/session-links";

export interface CopyButtonProps {
  /** The text to copy. Returning ``null`` (sync or async — e.g. the shell
   *  nodes' lazy-loaded full output) means the text is unavailable: the
   *  failure message is announced instead of copying. */
  getText: () => string | null | Promise<string | null>;
  /** Idle-state label (default "Copy"); a successful copy swaps in "Copied". */
  label?: string;
  ariaLabel?: string;
  title?: string;
  /** Announced on success (default "Copied"). */
  successMessage?: string;
  /** Announced when ``getText`` yields null (default "Copy failed — try
   *  again"). */
  failureMessage?: string;
  disabled?: boolean;
  /** Inside a clickable block (the shell output toggle): a copy click must
   *  never also toggle the block — stop the click at the button. */
  stopPropagation?: boolean;
}

/**
 * A copy-to-clipboard button with an always-mounted ``role="status"`` live
 * region announcing success AND failure (the CopyPasswordButton pattern in
 * stage-sessions.tsx): 2s feedback reset with timer cleanup on unmount, and
 * a no-break-space suffix so a repeated identical announcement isn't skipped
 * by screen readers. ``min-h-10`` keeps the >=40px touch target (the
 * dashboard/AGENTS.md mobile rule).
 */
export function CopyButton({
  getText,
  label = "Copy",
  ariaLabel,
  title,
  successMessage = "Copied",
  failureMessage = "Copy failed — try again",
  disabled = false,
  stopPropagation = false,
}: CopyButtonProps) {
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

  async function handleCopy(event: MouseEvent<HTMLButtonElement>) {
    if (stopPropagation) event.stopPropagation();
    const text = await getText();
    const ok = text !== null && (await copyText(text));
    let message = ok ? successMessage : failureMessage;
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
        onClick={(e) => void handleCopy(e)}
        aria-label={ariaLabel}
        title={title}
        disabled={disabled}
        className="inline-flex min-h-10 items-center gap-1.5 rounded border border-border-strong px-2.5 text-xs font-medium text-muted-foreground hover:text-foreground disabled:opacity-50"
      >
        {feedback?.ok ? <IconCheck size={12} /> : <IconCopy size={12} />}
        {feedback?.ok ? "Copied" : label}
      </button>
      {/* The confirmation IS the live region — kept outside the button and
          always in the accessibility tree (empty until a copy), per the
          copy-button guidance; announces success AND failure. */}
      <span role="status" className="text-xs text-muted-foreground">
        {feedback?.message ?? ""}
      </span>
    </span>
  );
}