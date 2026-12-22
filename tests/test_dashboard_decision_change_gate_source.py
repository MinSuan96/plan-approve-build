"""Static pin for the pause-first decision-change protocol (issue #46).

The problem: a registered decision is ONE store item (``pipeline/queue/
<thread_id>`` carrying ``order: 0`` + a ``resume`` payload) and the queue
worker consumes it non-atomically (list → read value → validate → create
the resume run → delete). A human overwriting the item while the queue
runs can race that consumption — the dispatcher resumes with the OLD
decision and deletes the item, and the change is buried silently.

The protocol this pin keeps (the live suite proves it against a booted
stack — ``tests/live/test_decision_change_requires_pause.py``):

1. ``decide()`` refuses a CHANGE (a fresh queue-item read says a decision
   is already registered) while the queue runs — BEFORE the model
   override (a refused change rewrites no pin) AND before the immediate
   TERMINAL stream (a refused cancel/done creates no resume run) — with
   guidance naming the stop-first protocol.
2. The thread page's decision-registered banner carries the Stop/Start
   queue toggle (the same ``pipeline/meta`` → ``queue_paused`` flag the
   Issues page writes, via the shared ``PAUSED_KEY``).
3. The change path surfaces the residual race (a dispatcher tick that
   passed its pause check before the stop landed could consume the OLD
   decision): a best-effort post-write check (item gone / run started →
   the race guidance, never a clean "Decision changed" toast).
4. Every surface states the protocol — the old free-re-deciding promises
   ("You can change this decision below until then.", "Choose again below
   to change it.", the cards' "controls stay available" docs) are gone.

This pin catches drift when the live gate is closed (the same pattern as
``test_dashboard_escalation_card_source.py``).
"""

from __future__ import annotations

import re
from pathlib import Path

_DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard"
_THREAD_PAGE = _DASHBOARD / "app" / "issues" / "[id]" / "page.tsx"
_DECISION_REGISTERED = _DASHBOARD / "components" / "decision-registered.tsx"
_GATE_CARD = _DASHBOARD / "components" / "gate-card.tsx"
_ESCALATION_CARD = _DASHBOARD / "components" / "escalation-card.tsx"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _decide_src(page_src: str) -> str:
    """decide()'s own source (up to the next top-level function) — the
    ordering pins below must hold INSIDE decide(), not anywhere in the
    file."""
    body = page_src.split("async function decide(", 1)[1]
    return body.split("async function closeIssueDirectly(", 1)[0]


def test_decide_gates_on_fresh_reads_before_the_model_override() -> None:
    page = _read(_THREAD_PAGE)
    decide = _decide_src(page)
    # The gate sits at the TOP of decide()'s try — BEFORE applyModelToPin
    # (a refused change must not rewrite the issue's pinned config either)
    # and before the terminal stream / the queue write.
    gate_read = decide.find("decisionChange = await decisionIsRegistered();")
    gate_refuse = decide.find("if (decisionChange && !(await queueIsStopped())) {")
    model = decide.find("await applyModelToPin(model);")
    put = decide.find("await storePut(QUEUE_NS, threadId, {")
    assert gate_read != -1, "decide() lost its fresh registered-decision read"
    assert gate_refuse != -1, "decide() lost the pause-first refusal"
    assert gate_read < gate_refuse < model < put, (
        "the pause-first gate must run before the model override and the "
        "queue write — a refused change rewrites nothing"
    )
    # The model override is guarded by the gate's rejection.
    assert "if (!rejection && model) {" in decide
    # TERMINAL decisions, immediate PR-gate merges, and gate escalations
    # ride the SAME gate: every immediate path is guarded by the rejection
    # too (a refused cancel/done/merge/escalate creates NO resume run —
    # exactly one resume path exists; the live suites prove the behavior).
    assert (
        "if (!rejection && (terminal || mergeGateDecision || escalateGateDecision)) {"
        in decide
    )
    # The fresh reads themselves: the queue item's parsable resume payload
    # IS the registered state; the meta flag uses the shared literal-true
    # semantics (isPausedMeta — the worker's tolerance).
    assert "const item = (await storeGet(QUEUE_NS, threadId)) as" in page
    assert "return !!item && !!queuedDecisionFromResume(item.resume);" in page
    assert "return isPausedMeta(await storeSearch(META_NS, 100));" in page
    # The guidance copy exists and names the protocol.
    assert "Stop the queue first" in page
    assert (
        "Use Stop queue on the banner above (or the Issues page), "
        "then choose the new decision." in page
    )
    # The refusal rides the pre-flight rejection path (status 0 → the
    # error is set AFTER the finally's refresh — never silently swallowed).
    assert "rejection = { status: 0, body: PAUSE_FIRST_GUIDANCE };" in decide


def test_change_path_surfaces_the_residual_race() -> None:
    page = _read(_THREAD_PAGE)
    decide = _decide_src(page)
    # The post-write check runs on the CHANGE path only, after the write
    # succeeded (no rejection) — best effort (a failed check never fails
    # the write).
    assert "if (!rejection && decisionChange) {" in decide
    # The item re-read (consumed?) + the runs read (a run started?) — the
    # dequeueThread race-check shape.
    assert "const consumed =\n                !item || !queuedDecisionFromResume(item.resume);" in page
    assert 'r.status === "running" || r.status === "pending"' in decide
    assert "if (consumed || runStarted) {" in decide
    # The race guidance: the pipeline resumed with the PREVIOUS decision —
    # surfaced, never claimed as a clean change.
    assert (
        "The dispatcher resumed the issue with the previous decision just "
        "before your change landed" in page
    )
    assert "rejection = { status: 0, body: DECISION_RACE_GUIDANCE };" in decide


def test_banner_carries_the_stop_resume_toggle() -> None:
    page = _read(_THREAD_PAGE)
    # StageIndicator's contract: the prop + the call-site wiring.
    assert "onToggleQueuePause: () => void;" in page
    assert "onToggleQueuePause={() => void toggleQueuePause()}" in page
    # The toggle renders in the decision-registered banner — both
    # directions, the same flag the Issues page writes (the shared
    # PAUSED_KEY under pipeline/meta).
    assert '{queuePaused ? "Start queue" : "Stop queue"}' in page
    assert "onClick={onToggleQueuePause}" in page
    assert "await storePut(META_NS, PAUSED_KEY, { paused: next });" in page
    # The local flip lands immediately (the banner reacts without waiting
    # for the poller).
    assert "setQueuePaused(next);" in page
    # The banner copy states the protocol in BOTH states.
    assert (
        " To change it, stop the queue first, then decide again below."
        in page
    )
    assert " You can decide again below to change it." in page


def test_every_surface_states_the_protocol() -> None:
    page = _read(_THREAD_PAGE)
    note = _read(_DECISION_REGISTERED)
    gate = _read(_GATE_CARD)
    esc = _read(_ESCALATION_CARD)
    # The success toast's description names the protocol (the change path
    # stops the queue first).
    assert (
        "The decision is queued at the top — the pipeline resumes at the "
        "next free slot. To change it, stop the queue first, then decide "
        "again below." in page
    )
    # The receipt (DecisionRegisteredNote) names the protocol.
    assert "stop the queue first" in note
    assert "then choose again below." in note
    # The cards' queuedDecision docs state the new rule. The comment wraps
    # wherever it wraps — strip the JSDoc line markers and flatten the
    # whitespace so the phrase never depends on a line break.
    for src in (gate, esc):
        flat = re.sub(r"\s+", " ", re.sub(r"(?m)^\s*\*\s?", "", src))
        assert "CHANGE requires the queue to be stopped first" in flat
    # The OLD free-re-deciding promises are GONE (phrases chosen to sit
    # within single source lines — wrapped variants checked too).
    for src in (page, note, gate, esc):
        assert "You can change this decision below until then." not in src
        assert "Choose again below to change it." not in src
        assert "Decide again below to change it." not in src
        assert "stay available so the decision" not in src
        assert "be changed before the dispatcher resumes" not in src
        assert "deciding again overwrites the item" not in src
        assert "Re-deciding" not in src