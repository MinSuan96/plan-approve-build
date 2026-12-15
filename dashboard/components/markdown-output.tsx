"use client";

import { useState } from "react";
import { CopyButton } from "@/components/copy-button";
import { Markdown } from "@/components/markdown";

/**
 * An agentic node's markdown output with a toolbar above it: a Copy button
 * (the FULL raw text — the state field carries the complete output, so this
 * is never a truncated view) and a "Show raw" / "Show rendered" toggle.
 *
 * Rendered mode is the default (the shared ``Markdown`` renderer, unchanged).
 * Raw mode shows the markdown SOURCE in a wrapping ``<pre>`` — natively
 * selectable for PARTIAL copy (the issue's ask) — wrapping instead of
 * scrolling sideways so the ~360px no-page-scroll rule holds.
 */
export function MarkdownOutput({ content }: { content: string }) {
  // Raw mode remembers WHICH content it was toggled on: when the content
  // changes (a new run's text lands) the remembered value no longer matches,
  // so the view falls back to rendered automatically — no reset effect, no
  // cascading renders.
  const [rawFor, setRawFor] = useState<string | null>(null);
  const raw = rawFor === content;

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center gap-2">
        <CopyButton getText={() => content} title="Copy the full output text" />
        <button
          type="button"
          aria-pressed={raw}
          onClick={() => setRawFor(raw ? null : content)}
          className="inline-flex min-h-10 items-center rounded border border-border-strong px-2.5 text-xs font-medium text-muted-foreground hover:text-foreground"
        >
          {raw ? "Show rendered" : "Show raw"}
        </button>
      </div>
      {raw ? (
        <pre className="whitespace-pre-wrap break-words rounded border border-border bg-muted px-3 py-2 text-xs">
          {content}
        </pre>
      ) : (
        <Markdown content={content} />
      )}
    </div>
  );
}