"""Static pins for the notification-sound feature (issue: notification sounds).

Two dashboard events chime — both need a human decision and may arrive while
the user is away from the page:

1. the thread page (``app/issues/[id]/page.tsx``): a NEW interrupt arrives
   (gate await or escalation decision point) — chime exactly once per
   interrupt id, seeded silently on a thread's first load;
2. the issues page (``app/issues/page.tsx``): items NEWLY enter "Needs your
   attention" — one chime per poll cycle that carries at least one.

The live suite (``tests/live/test_attention_sound.py``) proves the rendered
behavior against a running stack; these source-level pins keep the contract
from drifting while the live gate is closed:

- ``lib/notification-sound.ts`` exists, exports the chime + the mute
  preference helpers, feature-detects the WebKit-prefixed AudioContext, and
  never throws into callers;
- both pages call ``playAttentionChime()`` from the diff logic that already
  produces the toasts (thread page: behind the stale-state guard + a
  per-thread dedup ref; issues page: gated on ``fresh.length > 0``);
- SCOPE: nothing else imports the utility — the node-finished, queue-
  dispatcher and action-result toasts stay visual-only.
"""

from __future__ import annotations

from pathlib import Path

_DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard"
_SOUND_LIB = _DASHBOARD / "lib" / "notification-sound.ts"
_THREAD_PAGE = _DASHBOARD / "app" / "issues" / "[id]" / "page.tsx"
_ISSUES_PAGE = _DASHBOARD / "app" / "issues" / "page.tsx"

_IMPORT = 'import { playAttentionChime } from "@/lib/notification-sound";'


def test_sound_lib_contract() -> None:
    src = _SOUND_LIB.read_text(encoding="utf-8")
    for export in (
        "export function playAttentionChime",
        "export function isSoundMuted",
        "export function setSoundMuted",
    ):
        assert export in src, f"notification-sound.ts must export: {export}"
    assert "pab_sound_muted" in src, (
        "the mute preference must persist under the pab_sound_muted key"
    )
    assert "webkitAudioContext" in src, (
        "the AudioContext must be feature-detected incl. the WebKit prefix"
    )
    assert "ctx.resume()" in src, (
        "the context must be resumed before each play (autoplay policy)"
    )
    assert src.count("catch") >= 3, (
        "every audio path must fail silently — the toast is the fallback"
    )


def test_thread_page_chimes_on_new_interrupt() -> None:
    page = _THREAD_PAGE.read_text(encoding="utf-8")
    assert _IMPORT in page, "the thread page must use the shared chime utility"
    assert "chimedInterruptRef" in page, (
        "the chime needs a per-thread dedup ref — one chime per interrupt id"
    )
    # The per-thread mark must be seeded DETERMINISTICALLY when the thread's
    # first state render lands (a dedicated effect keyed on state) — the
    # interrupt-driven effect's deps alone leave a quiet thread's first load
    # unseeded, and the first arriving interrupt falls into the silent
    # fresh-thread branch (the seed race the live run exposed).
    assert (
        "chimedInterruptRef.current = { thread: threadId, id: interrupt?.id ?? null };"
        in page
    ), "the dedicated seed effect must record the current interrupt at the first state render"
    assert "}, [state, threadId, interrupt?.id]);" in page, (
        "the seed effect must run when the thread's state lands"
    )
    # The chime sits in the interrupt-driven effect and only fires behind
    # the stale-state guard (a thread switch must not seed the outgoing
    # thread's interrupt under the incoming one).
    assert "stateThreadRef.current === threadId" in page
    chime_at = page.index("playAttentionChime()")
    guard_at = page.rindex("stateThreadRef.current === threadId", 0, chime_at)
    assert guard_at > 0, "the chime call must sit behind the stale-state guard"


def test_issues_page_chimes_once_per_poll_cycle() -> None:
    page = _ISSUES_PAGE.read_text(encoding="utf-8")
    assert _IMPORT in page, "the issues page must use the shared chime utility"
    assert "if (fresh.length > 0) playAttentionChime();" in page, (
        "the chime must fire once per poll cycle carrying a new attention "
        "item — never per item, never for dismissed/repeated items"
    )


def test_chime_scope_is_exactly_the_two_attention_events() -> None:
    """The recommendation the issue rests on: sound ONLY for the two events
    that need a human decision. The other toast producers (toast component,
    Issues page queue section, action-result toasts across the app) must stay silent."""
    importers = {
        p.relative_to(_DASHBOARD).as_posix()
        for p in (_DASHBOARD / "app").rglob("*.tsx")
        if "notification-sound" in p.read_text(encoding="utf-8")
    } | {
        p.relative_to(_DASHBOARD).as_posix()
        for p in (_DASHBOARD / "components").rglob("*.tsx")
        if "notification-sound" in p.read_text(encoding="utf-8")
    }
    assert importers == {
        "app/issues/page.tsx",
        "app/issues/[id]/page.tsx",
    }, (
        "playAttentionChime must be called from exactly the two attention "
        f"events, found: {sorted(importers)}"
    )
