"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useTheme } from "next-themes";
import { useEffect, useState } from "react";
import { IconGitBranch, IconLogOut, IconMoon, IconSun } from "./icons";
import { useMounted } from "@/lib/use-mounted";

const NAV_LINKS = [
  { href: "/issues", label: "Issues" },
  { href: "/queue", label: "Queue" },
  { href: "/pipeline", label: "Pipeline" },
  { href: "/settings", label: "Settings" },
];

/**
 * Theme toggle per the dark-mode-toggle guide: system is the default;
 * clicking flips to the opposite of what is *currently rendered*; if that
 * target matches the OS preference the stored override is removed (back to
 * system) instead of being pinned invisibly.
 */
function ThemeToggle() {
  const { resolvedTheme, setTheme } = useTheme();
  const mounted = useMounted();
  const [systemDark, setSystemDark] = useState<boolean | null>(null);

  useEffect(() => {
    const mq = window.matchMedia("(prefers-color-scheme: dark)");
    const update = () => setSystemDark(mq.matches);
    update();
    mq.addEventListener("change", update);
    return () => mq.removeEventListener("change", update);
  }, []);

  if (!mounted) {
    // Placeholder keeps layout stable; avoids hydration mismatch.
    return <span className="invisible rounded p-2" aria-hidden="true"><IconMoon size={16} /></span>;
  }

  const isDark = resolvedTheme === "dark";
  const target = isDark ? "light" : "dark";
  const targetIsDark = target === "dark";

  function toggle() {
    if (systemDark !== null && systemDark === targetIsDark) {
      setTheme("system"); // undo the override — follow the OS again
    } else {
      setTheme(target);
    }
  }

  return (
    <button
      type="button"
      onClick={toggle}
      className="rounded border border-border p-2 text-muted-foreground hover:text-foreground"
      aria-label={`Switch to ${target} theme`}
      title={
        systemDark !== null && systemDark === targetIsDark
          ? `Currently following your system (${isDark ? "dark" : "light"}). Click to pin ${target}, click again to return to system.`
          : `Switch to ${target} theme`
      }
    >
      {isDark ? <IconSun size={16} /> : <IconMoon size={16} />}
    </button>
  );
}

export function Shell({ children }: { children: React.ReactNode }) {
  const pathname = usePathname();
  const router = useRouter();

  async function logout() {
    await fetch("/api/logout", { method: "POST" });
    router.push("/login");
    router.refresh();
  }

  if (pathname === "/login") {
    return (
      <main className="flex min-h-screen items-center justify-center p-4">
        {children}
      </main>
    );
  }

  return (
    <div className="min-h-screen">
      <a href="#main" className="skip-link">
        Skip to content
      </a>
      <header className="sticky top-0 z-10 border-b border-border bg-card/85 backdrop-blur">
        <div className="mx-auto flex max-w-5xl flex-wrap items-center gap-3 px-4 py-3 sm:gap-6">
          <Link
            href="/issues"
            className="flex items-center gap-2 font-semibold tracking-tight"
          >
            <span className="text-accent">
              <IconGitBranch size={18} />
            </span>
            plan-approve-build
          </Link>
          <nav aria-label="Main" className="flex items-center gap-1 text-sm">
            {NAV_LINKS.map((link) => {
              const active = pathname.startsWith(link.href);
              return (
                <Link
                  key={link.href}
                  href={link.href}
                  aria-current={active ? "page" : undefined}
                  className={`rounded px-3 py-1.5 ${
                    active
                      ? "bg-muted font-medium text-foreground"
                      : "text-muted-foreground hover:text-foreground"
                  }`}
                >
                  {link.label}
                </Link>
              );
            })}
          </nav>
          <div className="ml-auto flex items-center gap-2">
            <ThemeToggle />
            <button
              type="button"
              onClick={logout}
              className="flex items-center gap-1.5 rounded border border-border px-2.5 py-1.5 text-xs text-muted-foreground hover:text-foreground"
            >
              <IconLogOut size={14} />
              Log out
            </button>
          </div>
        </div>
      </header>
      <main id="main" className="px-4 py-6">{children}</main>
    </div>
  );
}