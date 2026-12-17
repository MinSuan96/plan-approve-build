"""Static pin for attempt-count copy and the escalation Retry label.

The live suite proves the rendered behavior against a running stack; this
source-level check keeps the contract pinned when that gate is closed:

- the escalation card receives ``state.attempts``, shows the retry target's
  count (never the interrupt's old ``round`` payload), and labels its primary
  action "Retry" while still sending the compatible ``continue`` wire action;
- the issue page passes ``values.attempts`` to the gate and escalation cards;
- work-node cards label ``state.attempts`` as attempts, not rounds;
- the gate card no longer renders a gate-tally/plan-pass ``round`` payload.
"""

from __future__ import annotations

from pathlib import Path

_DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard"
_PAGE = _DASHBOARD / "app" / "issues" / "[id]" / "page.tsx"
_ESCALATION_CARD = _DASHBOARD / "components" / "escalation-card.tsx"
_GATE_CARD = _DASHBOARD / "components" / "gate-card.tsx"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_escalation_card_renders_attempts_and_retry_label() -> None:
    src = _read(_ESCALATION_CARD)
    assert "attempts?: Record<string, number>" in src
    assert "payload.node ?? payload.previous" in src
    assert "attemptCount" in src
    assert ", after ${attemptCount}" in src
    assert "payload.round" not in src
    assert "exceeded the retry cap" in src
    assert "            Retry\n          </button>" in src
    assert 'decide("continue")' in src
    assert 'export type EscalationAction = "continue"' in src


def test_issue_page_passes_state_attempts_to_decision_cards() -> None:
    page = _read(_PAGE)
    assert page.count("attempts={values.attempts}") == 2
    assert "attempt {stageAttempts + 1} running…" in page
    assert "attempt {stageAttempts}" in page
    assert "round {stageAttempts" not in page
    # ``values.round`` remains a compatibility field, but neither inline
    # interrupt payload asks for a round counter.
    assert page.count("round?: number;") == 1


def test_gate_card_uses_subject_attempts_not_gate_round() -> None:
    src = _read(_GATE_CARD)
    assert "attempts?: Record<string, number>" in src
    assert "payload.after ? attempts?.[payload.after]" in src
    assert "payload.round" not in src
    assert "round{" not in src.replace(" ", "")
    assert "attempt ${subjectAttempts}" in src
