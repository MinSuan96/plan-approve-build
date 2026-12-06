"use client";

import DOMPurify from "dompurify";
import { marked } from "marked";
import { useEffect, useState } from "react";

marked.setOptions({ gfm: true, breaks: true });

/**
 * Markdown renderer for issue/plan text.
 *
 * Sanitization happens client-side only (DOMPurify needs a DOM): the server
 * and first client paint render plain escaped text, then the effect upgrades
 * to sanitized HTML. No hydration mismatch, no XSS (guide: forms §8).
 */
export function Markdown({ content, className }: { content: string; className?: string }) {
  const [html, setHtml] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    const raw = marked.parse(content, { async: false }) as string;
    const clean = DOMPurify.sanitize(raw);
    if (!cancelled) setHtml(clean);
    return () => {
      cancelled = true;
    };
  }, [content]);

  if (html === null) {
    // Plain-text fallback (SSR + pre-hydration): safe, unstyled.
    return (
      <pre className={`whitespace-pre-wrap font-sans text-sm ${className ?? ""}`}>
        {content}
      </pre>
    );
  }

  return (
    <div
      className={`markdown text-sm ${className ?? ""}`}
      dangerouslySetInnerHTML={{ __html: html }}
    />
  );
}