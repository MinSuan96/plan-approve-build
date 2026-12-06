"use client";

import { useRouter } from "next/navigation";
import { useRef, useState } from "react";
import { IconAlertTriangle, IconEye, IconEyeOff, IconGitBranch } from "@/components/icons";
import { Spinner } from "@/components/spinner";

export default function LoginPage() {
  const router = useRouter();
  const [password, setPassword] = useState("");
  const [visible, setVisible] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    // Empty is blocked natively by `required`; this handles wrong passwords.
    setBusy(true);
    setError(null);
    try {
      const res = await fetch("/api/login", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ password }),
      });
      if (res.ok) {
        router.push("/issues");
        router.refresh();
      } else {
        setError("Wrong password. Please try again.");
        // Keep focus on the field and select the value for quick retry.
        inputRef.current?.focus();
        inputRef.current?.select();
      }
    } catch {
      setError("Login failed — is the server running?");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="w-full max-w-sm rounded-lg border border-border bg-card p-6 shadow-sm entry-rise">
      <div className="mb-5 flex items-center gap-2">
        <span className="text-accent">
          <IconGitBranch size={22} />
        </span>
        <h1 className="text-lg font-semibold tracking-tight">plan-approve-build</h1>
      </div>
      <p className="mb-4 text-sm text-muted-foreground">Sign in to continue.</p>
      <form onSubmit={submit} className="space-y-3" aria-label="Sign in">
        <div>
          <label htmlFor="password" className="mb-1 block text-sm font-medium">
            Password
          </label>
          <div className="relative">
            <input
              ref={inputRef}
              id="password"
              name="password"
              type={visible ? "text" : "password"}
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              autoComplete="current-password"
              required
              aria-describedby={error ? "login-error" : undefined}
              className="w-full rounded border border-border-strong bg-background px-3 py-2 pr-10 outline-none focus:border-accent"
            />
            <button
              type="button"
              onClick={() => setVisible((v) => !v)}
              aria-pressed={visible}
              aria-label={visible ? "Hide password" : "Show password"}
              className="absolute end-2 top-1/2 -translate-y-1/2 rounded p-1 text-muted-foreground hover:text-foreground"
            >
              {visible ? <IconEyeOff size={16} /> : <IconEye size={16} />}
            </button>
          </div>
          {visible && (
            <p className="visually-hidden">
              Warning: this will display your password on the screen.
            </p>
          )}
        </div>
        {error && (
          <p
            id="login-error"
            role="alert"
            className="flex items-center gap-1.5 rounded border border-danger/40 bg-danger/10 px-3 py-2 text-sm text-danger"
          >
            <IconAlertTriangle size={14} />
            {error}
          </p>
        )}
        <button
          type="submit"
          disabled={busy}
          className="flex w-full items-center justify-center gap-2 rounded bg-accent px-3 py-2 text-sm font-medium text-accent-foreground disabled:opacity-60"
        >
          {busy && <Spinner label="Signing in" size="0.875rem" />}
          {busy ? "Signing in…" : "Sign in"}
        </button>
      </form>
    </div>
  );
}