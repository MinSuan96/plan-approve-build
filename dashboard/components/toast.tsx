"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
} from "react";
import { IconCheckCircle, IconInfo, IconX, IconXCircle } from "./icons";

type ToastVariant = "success" | "error" | "info";

interface ToastData {
  id: number;
  title: string;
  description?: string;
  variant: ToastVariant;
  closing?: boolean;
}

interface ToastApi {
  toast: (t: { title: string; description?: string; variant?: ToastVariant }) => void;
}

const ToastContext = createContext<ToastApi | null>(null);

export function useToast(): ToastApi {
  const ctx = useContext(ToastContext);
  if (!ctx) throw new Error("useToast must be used within ToastProvider");
  return ctx;
}

const VARIANT_ICON: Record<ToastVariant, (p: { size?: number }) => React.ReactElement> = {
  success: IconCheckCircle,
  error: IconXCircle,
  info: IconInfo,
};

export function ToastProvider({ children }: { children: React.ReactNode }) {
  const [toasts, setToasts] = useState<ToastData[]>([]);
  const idRef = useRef(0);
  const liveRef = useRef<HTMLDivElement>(null);
  // window.setTimeout returns a number (Node typings say Timeout — keep it
  // browser-typed since this only ever runs client-side).
  const timersRef = useRef<Map<number, number>>(new Map());

  // Popover polyfill: load ONLY when native support is missing (guide:
  // feature-detect on HTMLElement.prototype, never unconditional).
  useEffect(() => {
    if (typeof HTMLElement !== "undefined" && !Object.hasOwn(HTMLElement.prototype, "popover")) {
      void import("@oddbird/popover-polyfill");
    }
  }, []);

  // Clean up pending timers on unmount.
  useEffect(() => {
    const timers = timersRef.current;
    return () => {
      for (const t of timers.values()) window.clearTimeout(t);
      timers.clear();
    };
  }, []);

  const announce = useCallback((text: string) => {
    const w = window as unknown as { ariaNotify?: (msg: string) => Promise<void> };
    if (typeof w.ariaNotify === "function") {
      void w.ariaNotify(text).catch(() => {});
      return;
    }
    // Fallback: polite live region present since page load.
    const region = liveRef.current;
    if (!region) return;
    region.textContent = "";
    window.setTimeout(() => {
      if (liveRef.current) liveRef.current.textContent = text;
    }, 100);
  }, []);

  const remove = useCallback((id: number) => {
    setToasts((prev) => prev.filter((t) => t.id !== id));
  }, []);

  const dismiss = useCallback(
    (id: number) => {
      const timer = timersRef.current.get(id);
      if (timer) window.clearTimeout(timer);
      timersRef.current.delete(id);

      // Focus management: if focus is inside the toast being dismissed,
      // move it to the next remaining toast's close button (or leave it).
      const el = document.querySelector<HTMLElement>(`[data-toast-id="${id}"]`);
      const focusInside = el?.contains(document.activeElement) ?? false;

      setToasts((prev) => {
        const next = prev.map((t) => (t.id === id ? { ...t, closing: true } : t));
        if (focusInside) {
          const remaining = next.filter((t) => t.id !== id && !t.closing);
          if (remaining.length > 0) {
            const target = remaining[remaining.length - 1];
            window.setTimeout(() => {
              document
                .querySelector<HTMLElement>(`[data-toast-id="${target.id}"] button`)
                ?.focus();
            }, 0);
          }
        }
        return next;
      });

      // Let the exit transition play, then remove from the DOM.
      const removeTimer = window.setTimeout(() => remove(id), 200);
      timersRef.current.set(id, removeTimer);
    },
    [remove],
  );

  const toast = useCallback<ToastApi["toast"]>(
    ({ title, description, variant = "info" }) => {
      const id = ++idRef.current;
      setToasts((prev) => [...prev, { id, title, description, variant }]);

      const spoken =
        title + (description ? `. ${description}` : "") + ". Actions available: close.";
      announce(spoken);

      // Success/info toasts auto-dismiss (low importance); errors persist
      // until dismissed. Never dismiss while focus is inside the toast.
      if (variant !== "error") {
        const timer = window.setTimeout(() => {
          const el = document.querySelector(`[data-toast-id="${id}"]`);
          if (el?.contains(document.activeElement)) return; // pause dismissal
          dismiss(id);
        }, 6000);
        timersRef.current.set(id, timer);
      }
    },
    [announce, dismiss],
  );

  return (
    <ToastContext.Provider value={{ toast }}>
      {children}
      {/* Named region so AT users can locate the notification stack. */}
      <div role="region" aria-label="Notifications">
        {toasts.map((t, index) => {
          const Icon = VARIANT_ICON[t.variant];
          return (
            <div
              key={t.id}
              data-toast-id={t.id}
              data-variant={t.variant}
              data-closing={t.closing ? "true" : undefined}
              popover="manual"
              ref={(el) => {
                if (!el) return;
                // Guard: :popover-open throws where neither native support
                // nor the polyfill is loaded yet (toasts only appear after
                // user interaction, so this is belt-and-braces).
                try {
                  if (el.matches(":popover-open")) return;
                } catch {
                  /* unsupported pseudo — fall through to show */
                }
                try {
                  el.showPopover();
                } catch {
                  el.setAttribute("popover", "manual");
                }
              }}
              className="toast"
              style={{ "--toast-index": index } as React.CSSProperties}
            >
              <span className="toast-icon">
                <Icon size={18} />
              </span>
              <div className="min-w-0 flex-1">
                <p className="text-sm font-medium">{t.title}</p>
                {t.description && (
                  <p className="mt-0.5 text-sm text-muted-foreground">{t.description}</p>
                )}
              </div>
              <button
                type="button"
                onClick={() => dismiss(t.id)}
                className="rounded p-1 text-muted-foreground hover:text-foreground"
                aria-label={`Close notification: ${t.title}`}
              >
                <IconX size={14} />
              </button>
            </div>
          );
        })}
      </div>
      {/* ariaNotify fallback: polite live region, present since load. */}
      <div ref={liveRef} aria-live="polite" className="visually-hidden" />
    </ToastContext.Provider>
  );
}