"use client";

import DOMPurify from "dompurify";
import { marked } from "marked";
import { useEffect, useState } from "react";

marked.setOptions({ gfm: true, breaks: true });

/** Escapes the characters that would turn text back into markup — ``&``
 * first, so the entities this creates are never re-escaped. */
function escapeHtml(text: string): string {
  return text
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;");
}

// Output contract: agent/issue text is MARKDOWN, never HTML — a raw tag like
// ``<button>`` must show up as literal text, not a live element. marked's
// default ``html`` renderer passes HTML tokens through verbatim and DOMPurify's
// default allow-list keeps benign tags like ``<button>`` (it only strips
// dangerous ones), so a bare tag in an output became a REAL interactive element
// inside the node card and broke the panel's layout/clicks (the quoted
// ``'<button>'`` form looked fine only because it sat in a code span).
// Escaping at the TOKEN level covers block- and inline-level HTML alike; code
// fences and code spans never reach this hook (the code renderer escapes code
// itself), so ``<button>`` inside a fence still renders as code text.
marked.use({
  renderer: {
    html(token) {
      return escapeHtml(token.text);
    },
  },
});

/**
 * Markdown renderer for issue/plan text.
 *
 * Agent/issue output is treated as MARKDOWN, never as HTML: raw tags in the
 * content render as literal text (the ``html`` renderer hook above escapes
 * them before DOMPurify ever sees them).
 *
 * Sanitization happens client-side only (DOMPurify needs a DOM): the server
 * and first client paint render plain escaped text, then the effect upgrades
 * to sanitized HTML. No hydration mismatch, no XSS (guide: forms §8). DOMPurify
 * stays as defense in depth on top of the escaping.
 */
export function Markdown({ content, className }: { content: string; className?: string }) {
  const [html, setHtml] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    const raw = marked.parse(content, { async: false }) as string;
    const clean = DOMPurify.sanitize(raw);
    // Wide GFM tables scroll INSIDE their own container (AGENTS.md mobile
    // rule): without the wrapper a table's intrinsic min-content width can
    // exceed the card/page and paint past the border (the mobile layout
    // bug). Done AFTER sanitization — only a benign <div> is added, so the
    // security posture is unchanged.
    const template = document.createElement("template");
    template.innerHTML = clean;
    for (const table of template.content.querySelectorAll("table")) {
      const wrap = document.createElement("div");
      wrap.className = "markdown-table";
      table.replaceWith(wrap);
      wrap.appendChild(table);
    }
    if (!cancelled) setHtml(template.innerHTML);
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