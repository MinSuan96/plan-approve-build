"""Static pin for the escalation card's command-prefill sync (source-level
contract).

The retry command input prefills from ``sourceCommand`` — the command the
shell stage (verify/deploy) actually ran. The source stage resolves from the
pinned topology ASYNCHRONOUSLY (the thread page's state read lands before
``resolveThreadConfig``'s per-item reads), so ``sourceCommand`` usually ARRIVES
AFTER the card mounted: a one-shot ``useState(sourceCommand ?? "")`` init
silently lost the prefill (the input stayed empty while the hint below showed
the command) — and on a thread switch (the page component stays mounted) the
OUTGOING thread's edits leaked into the incoming thread's card. The input must
SYNC with the prop — React's documented adjust-during-render prop-change reset
pattern (keyed on the VALUE: a settled prop never re-triggers, so a user edit
is never clobbered; no effect, so no cascading commit).

The live suite proves the rendered behavior against a booted stack; this pin
catches drift when that gate is closed (the same pattern as
``test_dashboard_attempt_count_source.py``).
"""

from __future__ import annotations

from pathlib import Path

_DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard"
_ESCALATION_CARD = _DASHBOARD / "components" / "escalation-card.tsx"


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
