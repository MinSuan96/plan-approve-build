import { useState } from "react";

interface InterruptPayload {
  kind?: string;
  round?: number;
  plan?: string;
}

interface GateCardProps {
  interruptId: string;
  payload: InterruptPayload;
  onDecide: (decision: { action: "approve" | "reject"; note: string | null }) => Promise<void>;
}

/**
 * GATE card: renders the interrupt payload (plan text, round) and collects the
 * decision. Reject requires a note — "no 'no' without a note".
 *
 * Diff and Evidence sections are reserved for later phases (empty + disabled).
 */
export function GateCard({ interruptId, payload, onDecide }: GateCardProps) {
  const [note, setNote] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [showDiff, setShowDiff] = useState(false);
  const [showEvidence, setShowEvidence] = useState(false);

  async function decide(action: "approve" | "reject") {
    if (action === "reject" && !note.trim()) {
      setError("A rejected gate requires a note (no 'no' without a note).");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await onDecide({ action, note: action === "reject" ? note.trim() : null });
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="rounded-lg border border-warning/50 bg-card p-4" data-interrupt-id={interruptId}>
      <div className="mb-3 flex items-center justify-between">
        <h2 className="text-sm font-semibold text-warning">
          Gate: {payload.kind ?? "approval"} — round {payload.round ?? "?"}
        </h2>
      </div>

      <div className="mb-3">
        <h3 className="mb-1 text-xs font-medium text-muted-foreground">Plan</h3>
        <pre className="whitespace-pre-wrap rounded border border-border bg-muted px-3 py-2 text-sm">
          {payload.plan ?? "(empty plan)"}
        </pre>
      </div>

      <details className="mb-3" open={showDiff} onToggle={(e) => setShowDiff((e.target as HTMLDetailsElement).open)}>
        <summary className="cursor-pointer text-xs font-medium text-muted-foreground">
          Diff <span className="text-[10px]">(later phase)</span>
        </summary>
        <p className="mt-1 text-xs text-muted-foreground">
          The implementation diff will appear here once the implement/verify stages land.
        </p>
      </details>

      <details className="mb-3" open={showEvidence} onToggle={(e) => setShowEvidence((e.target as HTMLDetailsElement).open)}>
        <summary className="cursor-pointer text-xs font-medium text-muted-foreground">
          Evidence <span className="text-[10px]">(later phase)</span>
        </summary>
        <p className="mt-1 text-xs text-muted-foreground">
          CI output and review findings will appear here once verification lands.
        </p>
      </details>

      <div className="space-y-2">
        <label className="block text-xs font-medium text-muted-foreground">
          Rejection note (required to reject)
        </label>
        <textarea
          value={note}
          onChange={(e) => setNote(e.target.value)}
          placeholder="What must the next round address?"
          rows={3}
          className="w-full rounded border border-border bg-background px-3 py-2 text-sm outline-none focus:border-accent"
        />
        {error && <p className="text-sm text-danger">{error}</p>}
        <div className="flex gap-2">
          <button
            onClick={() => decide("approve")}
            disabled={busy}
            className="rounded bg-success px-4 py-1.5 text-sm font-medium text-white disabled:opacity-50"
          >
            {busy ? "…" : "Approve"}
          </button>
          <button
            onClick={() => decide("reject")}
            disabled={busy}
            className="rounded bg-danger px-4 py-1.5 text-sm font-medium text-white disabled:opacity-50"
          >
            {busy ? "…" : "Reject with note"}
          </button>
        </div>
      </div>
    </div>
  );
}