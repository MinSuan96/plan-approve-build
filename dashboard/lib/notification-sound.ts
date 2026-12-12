/** Audible attention chime: a short two-tone "ding" synthesized with the
 * Web Audio API — no binary audio assets, works offline, keeps the bundle
 * untouched.
 *
 * The sound ACCOMPANIES (never replaces) the visual toast + screen-reader
 * announcement: if ``AudioContext`` is unavailable or the browser blocks
 * playback (autoplay policy), this fails silently and the toast remains the
 * fallback.
 *
 * Autoplay policy: browsers suspend an ``AudioContext`` until a user
 * gesture. The dashboard sits behind a single-password login (a gesture
 * happens every session) and the context is created lazily on the first
 * chime and ``resume()``d before every play, so sound works in all
 * realistic flows; a refused resume simply leaves the notes unsounded.
 */

// Persisted mute preference (default: unmuted). No settings UI yet — the
// flag is exposed so wiring a future toggle is a one-liner.
const MUTE_KEY = "pab_sound_muted";

/** Lazily-created singleton AudioContext (created on the first chime's call
 * stack, which may carry a user gesture; a closed context is recreated). */
let chimeCtx: AudioContext | null = null;

/** Chimes in flight — the idle-suspend timer only releases the context
 * after the LAST chime's tail (a second chime inside the tail window must
 * not get cut off by the first one's timer). */
let inFlightChimes = 0;

/** Window shape with the AudioContext constructors. This TS lib declares
 * ``AudioContext`` as a global ``var`` (not a typed ``Window`` member — it
 * IS a window property at runtime), and the WebKit prefix lives on the
 * window object, so the cast names both explicitly. */
type AudioWindow = Window & {
  AudioContext?: typeof AudioContext;
  webkitAudioContext?: typeof AudioContext;
};

function audioCtor(): typeof AudioContext | null {
  if (typeof window === "undefined") return null;
  const w = window as AudioWindow;
  return w.AudioContext ?? w.webkitAudioContext ?? null;
}

/** One sine note: brief attack, exponential decay to silence. */
function tone(
  ctx: AudioContext,
  freq: number,
  at: number,
  dur: number,
  peak: number,
): void {
  const osc = ctx.createOscillator();
  const gain = ctx.createGain();
  osc.type = "sine";
  osc.frequency.value = freq;
  gain.gain.setValueAtTime(0.0001, at);
  gain.gain.exponentialRampToValueAtTime(peak, at + 0.015);
  gain.gain.exponentialRampToValueAtTime(0.0001, at + dur);
  osc.connect(gain);
  gain.connect(ctx.destination);
  osc.start(at);
  osc.stop(at + dur + 0.02);
}

/** Whether the attention chime is muted (persisted per browser; default
 * off, so the chime sounds out of the box). Never throws — a blocked
 * localStorage reads as "unmuted". */
export function isSoundMuted(): boolean {
  try {
    return localStorage.getItem(MUTE_KEY) === "1";
  } catch {
    return false;
  }
}

/** Persist the mute preference (for a future settings toggle). Never
 * throws. */
export function setSoundMuted(muted: boolean): void {
  try {
    if (muted) localStorage.setItem(MUTE_KEY, "1");
    else localStorage.removeItem(MUTE_KEY);
  } catch {
    /* storage blocked — the preference stays unset for this session */
  }
}

/** Play the brief two-tone chime (A5 → E6, ~120 ms each, gentle ~-12 dB
 * peaks) for an event that needs a human decision: a gate/escalation
 * interrupt arriving on a thread page, or a new "Needs your attention"
 * item on the issues page. Callers own the dedup — this plays on EVERY
 * call. Plays regardless of tab visibility (the sound's purpose is to
 * reach the user even when the tab is in the background). Never throws. */
export function playAttentionChime(): void {
  try {
    if (isSoundMuted()) return;
    const Ctor = audioCtor();
    if (!Ctor) return;
    if (!chimeCtx || chimeCtx.state === "closed") chimeCtx = new Ctor();
    const ctx = chimeCtx;
    // Autoplay policy: a suspended context must be resumed before its
    // notes sound. A refused resume leaves them unsounded (the toast
    // fallback covers it) — never an error.
    void ctx.resume().catch(() => {});
    const t0 = ctx.currentTime + 0.01;
    tone(ctx, 880.0, t0, 0.12, 0.25); // A5
    tone(ctx, 1318.51, t0 + 0.13, 0.14, 0.22); // E6
    inFlightChimes += 1;
    // Release the audio resource after the tail: suspend once the last
    // chime finished (the next chime resumes the context).
    window.setTimeout(() => {
      inFlightChimes = Math.max(0, inFlightChimes - 1);
      if (inFlightChimes === 0) void ctx.suspend().catch(() => {});
    }, 700);
  } catch {
    /* never let an audio failure escape into the caller — the visual
       toast (and the screen-reader announcement) remain the fallback */
  }
}
