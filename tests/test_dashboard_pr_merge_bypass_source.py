"""Static pin for the PR-gate decision queue bypass.

The thread page must distinguish four decision classes:

* terminal cleanup (cancel / done) — immediate stream, unchanged;
* a gate directly after a ``pr`` stage choosing approve / skip (or one of the
  legacy merge aliases) — immediate stream, because merging a PR must never
  wait for a dispatcher slot;
* the gate card's Escalate decision at ANY gate — immediate stream (its own
  pin: ``test_dashboard_escalate_bypass_source.py``); the resume carries no
  agent compute, it only moves the thread to the escalation decision point;
* every other gate / escalation decision — the existing order-0 DECISION item.

This is a source-level pin (the repository has no JavaScript unit runner);
the live suites continue to prove the rendered page and graph behavior.
"""

from __future__ import annotations

from pathlib import Path

_DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard"
_QUEUE = _DASHBOARD / "lib" / "queue.ts"
_PAGE = _DASHBOARD / "app" / "issues" / "[id]" / "page.tsx"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _between(src: str, start: str, end: str) -> str:
    start_at = src.index(start)
    end_at = src.index(end, start_at + len(start))
    return src[start_at:end_at]


def test_queue_module_defines_the_merge_gate_policy() -> None:
    src = _read(_QUEUE)
    assert 'import type { StageConfig } from "./pipeline";' in src
    assert "export const MERGE_GATE_ACTIONS = new Set([" in src

    actions = _between(src, "export const MERGE_GATE_ACTIONS", "]);")
    for action in ("approve", "skip", "merge", "merge_and_deploy"):
        assert f'"{action}"' in actions
    for action in ("reject", "escalate", "continue", "restart"):
        assert f'"{action}"' not in actions

    assert "export function isMergeGateDecision(" in src
    predicate = _between(
        src,
        "export function isMergeGateDecision(",
        "/** A queued human decision",
    )
    # Only merge actions can bypass, and only at a gate whose resolved
    # predecessor is a pr stage. Missing/unknown kinds and escalation do not
    # match because the predicate requires a gate stage id in ``stages``.
    assert "MERGE_GATE_ACTIONS.has(action)" in predicate
    assert 'typeof interruptKind !== "string" || !interruptKind' in predicate
    assert 'stage.kind === "gate" && stage.id === interruptKind' in predicate
    assert 'index > 0 && stages[index - 1]?.kind === "pr"' in predicate


def test_decide_uses_the_shared_merge_gate_classifier() -> None:
    page = _read(_PAGE)
    assert "isMergeGateDecision," in page
    decide = _between(
        page,
        "async function decide(decision: {",
        "/** Close the issue WITHOUT the graph",
    )
    assert "const stageList = stages ?? FALLBACK_STAGES;" in decide
    assert "const pendingInterrupt = state?.interrupts?.[0];" in decide
    assert "const interruptKind = pendingInterrupt" in decide
    assert "const mergeGateDecision = isMergeGateDecision(" in decide
    assert "decision.action," in decide
    assert "interruptKind," in decide
    assert "stageList," in decide
    assert '"Merging PR…"' in decide


def test_merge_gate_decision_resumes_immediately_without_a_queue_item() -> None:
    page = _read(_PAGE)
    decide = _between(
        page,
        "async function decide(decision: {",
        "/** Close the issue WITHOUT the graph",
    )
    immediate = _between(
        decide,
        "if (!rejection && (terminal || mergeGateDecision || escalateGateDecision)) {",
        "} else if (!rejection) {",
    )

    # The model override must land before either resume path.
    assert "await applyModelToPin(model);" in decide
    assert decide.index("await applyModelToPin(model);") < decide.index(
        "streamRun("
    )
    # The immediate merge branch keeps the stranded pre-check and clears any
    # stale decision receipt/item before streaming the resume command.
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


def test_other_non_terminal_decisions_keep_the_order_zero_queue_item() -> None:
    page = _read(_PAGE)
    decide = _between(
        page,
        "async function decide(decision: {",
        "/** Close the issue WITHOUT the graph",
    )
    queued = _between(decide, "} else if (!rejection) {", "} catch (e) {")
    assert "await threadIsStranded()" in queued
    assert "await storePut(QUEUE_NS, threadId, {" in queued
    assert "order: 0," in queued
    assert "resume: resumeDecision," in queued
    assert "streamRun(" not in queued

    # Terminal cleanup remains an immediate-stream class, and its receipt is
    # not replaced by the queued-decision toast.
    assert 'const terminal = decision.action === "cancel" || decision.action === "done";' in decide
    assert "if (!rejection && (terminal || mergeGateDecision || escalateGateDecision))" in decide
    assert "if (mergeGateDecision || escalateGateDecision)" in decide
    assert "Merge started immediately" in decide
    assert "Decision registered:" in decide


def test_late_stranded_merge_rejection_uses_stranded_guidance() -> None:
    page = _read(_PAGE)
    decide = _between(
        page,
        "async function decide(decision: {",
        "/** Close the issue WITHOUT the graph",
    )
    assert "const stranded = rejection.status === 400" in decide
    assert "if (stranded && (mergeGateDecision || escalateGateDecision))" in decide
    assert "setError(strandedGuidance(decision.action));" in decide
    # The queued-decision branch still pre-checks before writing.
    assert "if (await threadIsStranded())" in decide