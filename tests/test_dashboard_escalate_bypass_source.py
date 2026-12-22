"""Static pin for the gate-escalate decision queue bypass (issue #53).

Escalate at a gate carries NO agent compute: the graph runs the
deterministic gate node into the escalation decision point and interrupts
again for a human, so the resume must never wait for a dispatcher slot —
the thread page resumes it immediately, exactly like the PR-gate merge
bypass and the terminal closes. This is the fourth decision class the page
distinguishes:

* terminal cleanup (cancel / done) — immediate stream;
* a gate directly after a ``pr`` stage choosing approve / skip (or a legacy
  merge alias) — immediate stream (``test_dashboard_pr_merge_bypass_source``);
* the gate card's ESCALATE decision at ANY gate — immediate stream (this
  pin; every gate offers Escalate — ``gate.py`` NORMAL_ACTIONS);
* every other gate / escalation decision — the existing order-0 DECISION
  item (gate reject; escalation continue/restart all start agent work and
  stay queued).

This is a source-level pin (the repository has no JavaScript unit runner);
the live suite (``tests/live/test_dashboard_escalate_bypass.py``) proves
the rendered page against a booted stack.
"""

from __future__ import annotations

from pathlib import Path

_DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard"
_QUEUE = _DASHBOARD / "lib" / "queue.ts"
_PAGE = _DASHBOARD / "app" / "issues" / "[id]" / "page.tsx"

_IMMEDIATE_CONDITION = (
    "if (!rejection && (terminal || mergeGateDecision || escalateGateDecision)) {"
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _between(src: str, start: str, end: str) -> str:
    start_at = src.index(start)
    end_at = src.index(end, start_at + len(start))
    return src[start_at:end_at]


def _decide() -> str:
    """decide()'s own source — the pins below must hold INSIDE decide()."""
    return _between(
        _read(_PAGE),
        "async function decide(decision: {",
        "/** Close the issue WITHOUT the graph",
    )


def test_queue_module_defines_the_escalate_gate_policy() -> None:
    src = _read(_QUEUE)
    assert "export function isEscalateGateDecision(" in src
    predicate = _between(
        src,
        "export function isEscalateGateDecision(",
        "/** A queued human decision",
    )
    # Only the escalate action bypasses here, and only at a resolved GATE
    # stage id: the escalation decision point (kind "escalation"), unknown
    # kinds, and missing kinds never match — they stay on the queued path.
    # No ``pr``-predecessor requirement: ANY gate offers Escalate.
    assert 'if (action !== "escalate") return false;' in predicate
    assert 'typeof interruptKind !== "string" || !interruptKind' in predicate
    assert "stages.some(" in predicate
    assert 'stage.kind === "gate" && stage.id === interruptKind' in predicate
    assert 'stages.findIndex(' not in predicate
    # Escalate stays OUT of the merge-gate action set — a separate class.
    actions = _between(src, "export const MERGE_GATE_ACTIONS", "]);")
    assert '"escalate"' not in actions


def test_decide_uses_the_shared_escalate_classifier() -> None:
    page = _read(_PAGE)
    decide = _decide()
    assert "isEscalateGateDecision," in page
    assert "const escalateGateDecision = isEscalateGateDecision(" in decide
    # The same interruptKind / stageList inputs feed both classifiers.
    classifier = _between(
        decide,
        "const escalateGateDecision = isEscalateGateDecision(",
        "const terminal =",
    )
    assert "decision.action," in classifier
    assert "interruptKind," in classifier
    assert "stageList," in classifier
    # The acting label names the immediate path — the generic
    # "Registering Escalate decision…" copy would be wrong for it.
    assert '"Escalating…"' in decide


def test_escalate_gate_decision_resumes_immediately_without_a_queue_item() -> None:
    decide = _decide()
    immediate = _between(decide, _IMMEDIATE_CONDITION, "} else if (!rejection) {")
    # The immediate branch covers escalate alongside the merge bypass...
    assert "escalateGateDecision" in immediate
    # ...keeps the stranded pre-check and the stale-item cleanup (receipt +
    # queue item) BEFORE the stream, and never writes a queue item.
    assert (
        "if ((mergeGateDecision || escalateGateDecision) && (await threadIsStranded()))"
        in immediate
    )
    assert "setDecisionQueued(null);" in immediate
    assert "decisionQueuedRef.current = false;" in immediate
    assert "await storeDelete(QUEUE_NS, threadId);" in immediate
    assert "streamRun(" in immediate
    assert "{ command: { resume: resumeDecision } }," in immediate
    assert immediate.index("await threadIsStranded()") < immediate.index(
        "streamRun("
    )
    assert immediate.index("await storeDelete(QUEUE_NS, threadId);") < immediate.index(
        "streamRun("
    )
    assert "storePut(" not in immediate


def test_other_decisions_keep_the_order_zero_queue_item() -> None:
    decide = _decide()
    queued = _between(decide, "} else if (!rejection) {", "} catch (e) {")
    # The remaining classes (gate reject; escalation continue/restart) still
    # write the order-0 DECISION item — they start agent work, so the wait
    # for a slot stays.
    assert "await storePut(QUEUE_NS, threadId, {" in queued
    assert "order: 0," in queued
    assert "resume: resumeDecision," in queued
    assert "streamRun(" not in queued
    # The queued-decision receipt/toast copy remains for those classes.
    assert "Decision registered:" in decide


def test_escalate_immediate_toast_exists_and_names_no_queue_wait() -> None:
    decide = _decide()
    toast = _between(
        decide,
        "} else if (escalateGateDecision) {",
        "} else if (!terminal) {",
    )
    assert '"Escalated immediately"' in toast
    assert "without waiting for a queue slot" in toast


def test_late_stranded_escalate_rejection_uses_stranded_guidance() -> None:
    decide = _decide()
    # The immediate escalate resume shares the merge bypass's late-400
    # signpost instead of the generic decision-rejection copy.
    assert "if (stranded && (mergeGateDecision || escalateGateDecision))" in decide
    assert "setError(strandedGuidance(decision.action));" in decide