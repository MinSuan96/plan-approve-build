"""Static pin for the escalation card's state contracts (source-level).

Two independent reset paths, both pinned here (and the rendered behavior is
proven by the live suites against a booted stack):

1. The retry command input prefills from ``sourceCommand`` — the command the
   shell stage (verify/deploy) actually ran. The source stage resolves from
   the pinned topology ASYNCHRONOUSLY (the thread page's state read lands
   before ``resolveThreadConfig``'s per-item reads), so ``sourceCommand``
   usually ARRIVES AFTER the card mounted: a one-shot
   ``useState(sourceCommand ?? "")`` init silently lost the prefill (the
   input stayed empty while the hint below showed the command). The input
   must SYNC with the prop — React's documented adjust-during-render
   prop-change reset pattern (keyed on the VALUE: a settled prop never
   re-triggers, so a user edit is never clobbered; no effect, so no
   cascading commit). This is the LATE-ARRIVAL handler within one mount.

2. The THREAD-SWITCH reset: the card's typed state (feedback/model/command,
   the confirm steps, the error line) must never ride an /issues/A ->
   /issues/B switch into the incoming thread's decision. The call site keys
   the card on the thread id — the explicit contract (the current Next
   version remounts the page on a param switch anyway, verified against dev
   AND prod builds, but the key must not depend on that framework behavior).
   The interrupt id is NOT the discriminator: langgraph derives it from the
   checkpoint namespace — structural, shared across threads and nodes.

This pin catches drift when the live gate is closed (the same pattern as
``test_dashboard_attempt_count_source.py``).
"""

from __future__ import annotations

from pathlib import Path

_DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard"
_ESCALATION_CARD = _DASHBOARD / "components" / "escalation-card.tsx"
_THREAD_PAGE = _DASHBOARD / "app" / "issues" / "[id]" / "page.tsx"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_escalation_card_syncs_the_command_prefill_with_the_prop() -> None:
    src = _read(_ESCALATION_CARD)
    # The command state still initializes from the prop (the mount-time case).
    assert 'const [command, setCommand] = useState(sourceCommand ?? "");' in src
    # The sync tracks the prop's VALUE (the late-arriving case)...
    assert "const [prefillSource, setPrefillSource] = useState(sourceCommand);" in src
    assert "if (sourceCommand !== prefillSource) {" in src
    # ...and resets BOTH states on a change (adjust-during-render: no effect).
    assert "setPrefillSource(sourceCommand);" in src
    assert 'setCommand(sourceCommand ?? "");' in src
    assert "useEffect" not in src
    # The input stays bound to the synced state.
    assert "value={command}" in src
    assert 'onChange={(e) => setCommand(e.target.value)}' in src


def test_escalation_card_is_keyed_on_the_thread_at_the_call_site() -> None:
    src = _read(_THREAD_PAGE)
    assert "<EscalationCard" in src
    # The key is the card's remount contract: EVERY typed field resets on a
    # thread switch (a value-keyed prefill sync alone only fires when the
    # two threads' commands DIFFER — the common same-repo case is equal —
    # and never touches the model/feedback fields). The interrupt id is NOT
    # the discriminator (langgraph derives it from the checkpoint namespace:
    # structural, shared across threads and nodes) — the thread id is.
    tag = src.split("<EscalationCard", 1)[1]
    head = tag.split("onDecide=", 1)[0]
    assert "key={threadId}" in head, (
        "EscalationCard lost its thread key — the page's typed card state "
        "would ride a thread switch into the next thread's decision"
    )
