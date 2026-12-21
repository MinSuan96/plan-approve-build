import { storeGet, storePut } from "@/lib/store";

/** Display-only dismissal state for the degraded-load model warning.
 *  Keyed by thread (``pipeline/model_warnings/<thread_id>``); the warning's
 *  own ``at`` is the dismissal key, so a later auto resolution re-surfaces. */
export const MODEL_WARNING_NS = ["pipeline", "model_warnings"] as const;

/** The active-session re-check cadence. This probe only queries the OpenCode
 *  server (no model generation), so a minute is a reasonable balance between
 *  honesty and server load. */
export const MODEL_RECHECK_INTERVAL_MS = 60_000;

export interface ModelWarningRecord {
  node?: string;
  reason?: string;
  model?: string;
  active?: number;
  at?: string;
}

export interface ModelWarningDismissal {
  dismissed_warning_at: string;
  model?: string;
  reason: "user_choice" | "recheck_cleared";
  dismissed_at: string;
}

export async function loadModelWarningDismissal(
  threadId: string,
): Promise<ModelWarningDismissal | null> {
  const value = (await storeGet([...MODEL_WARNING_NS], threadId)) as
    | ModelWarningDismissal
    | null;
  if (!value || typeof value !== "object") return null;
  return value;
}

/** Write the dismissal and return the stored record (null when the warning
 *  has no ``at`` — there is then nothing stable to dismiss against). */
export async function dismissModelWarning(
  threadId: string,
  warning: ModelWarningRecord | null | undefined,
  model?: string,
  reason: ModelWarningDismissal["reason"] = "user_choice",
): Promise<ModelWarningDismissal | null> {
  const warningAt = typeof warning?.at === "string" ? warning.at : "";
  if (!warningAt) return null;
  const record: ModelWarningDismissal = {
    dismissed_warning_at: warningAt,
    ...(model ? { model } : {}),
    reason,
    dismissed_at: new Date().toISOString(),
  };
  await storePut([...MODEL_WARNING_NS], threadId, record);
  return record;
}

/** Exact ``at`` match: dismissing one warning must never hide a NEW
 *  auto-resolution warning produced afterwards. */
export function isWarningDismissed(
  warning: ModelWarningRecord | null | undefined,
  dismissal: ModelWarningDismissal | null | undefined,
): boolean {
  const warningAt = typeof warning?.at === "string" ? warning.at : "";
  const dismissedAt =
    typeof dismissal?.dismissed_warning_at === "string"
      ? dismissal.dismissed_warning_at
      : "";
  return !!warningAt && warningAt === dismissedAt;
}
