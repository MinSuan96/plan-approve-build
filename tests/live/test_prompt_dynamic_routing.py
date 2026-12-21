"""LIVE integration tests for the compacted prompt dynamic-field contract.

The unit suite proves prompt rendering in-process. These tests drive the real
Aegra graph and the real OpenCode client over HTTP, so a prompt that is
constructed correctly but never reaches the resumed/recreated session still
fails. They cover the three changed dynamic channels that matter most:

- TEST receives previous failures on an automatic retry and human feedback on
  a gate-directed retry;
- REVIEW emits a gate note once when the gate-note and feedback channels hold
  identical text;
- PR receives its title and actual CI/review/test evidence, and its resumed
  retry receives feedback instead of a stale full brief.
"""

from __future__ import annotations

ISSUE = """Live prompt routing probe

Verify that dynamic prompt sections survive real HTTP session sends.
"""

TEST_FAIL = """VERDICT: fail

## Checked
- The live integration probe failed.

# Feedback
- LIVE_PREVIOUS_FAILURE: the health probe returned 503
"""


def _session_with_first_prompt(stack, marker: str) -> dict:
    sessions = stack.mock_state()["sessions"]
    matches = [
        session
        for session in sessions.values()
        if session["prompts"] and marker in session["prompts"][0]
    ]
    assert len(matches) == 1, f"expected one {marker!r} session, got {len(matches)}"
    return matches[0]


def test_test_retry_receives_previous_failures_then_gate_feedback(stack):
    """A failed TEST bounces through IMPLEMENT; the resumed TEST session must
    still receive the prior finding. A later gate rejection directed at TEST
    must put the human note into the next continuation as well."""
    name = "it-prompt-test-dynamic"
    config = stack.put_config(
        name,
        [
            {"id": "plan", "kind": "plan"},
            {"id": "gate1", "kind": "gate"},
            {"id": "implement", "kind": "implement"},
            {"id": "test", "kind": "test"},
            {"id": "gate2", "kind": "gate"},
        ],
    )
    stack.mock_script(
        [
            {
                "contains": "TESTING stage",
                "ordinal": 1,
                "response": TEST_FAIL,
            }
        ]
    )
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=name, config=config)
    initial = stack.state(tid)
    assert stack.interrupt_kind(tid) == "gate1", (
        initial["values"].get("stage_error"),
        initial["values"].get("escalation"),
    )

    stack.resume(tid, {"action": "approve", "note": None})
    assert stack.interrupt_kind(tid) == "gate2"
    values = stack.values(tid)
    assert values["test_status"] == "pass"
    assert values["attempts"]["test"] == 2

    test_session = _session_with_first_prompt(stack, "TESTING stage")
    prompts = test_session["prompts"]
    assert len(prompts) == 2
    assert "<previous_failures>" not in prompts[0]
    assert prompts[1].startswith("You are being re-run:")
    assert "<previous_failures>" in prompts[1]
    assert "LIVE_PREVIOUS_FAILURE" in prompts[1]

    note = "Re-run the live probes against the current head."
    stack.resume(
        tid,
        {"action": "reject", "note": note, "reject_target": "test"},
    )
    assert stack.interrupt_kind(tid) == "gate2"
    prompts = _session_with_first_prompt(stack, "TESTING stage")["prompts"]
    assert len(prompts) == 3
    assert prompts[2].startswith("You are being re-run:")
    assert "<feedback>" in prompts[2]
    assert note in prompts[2]


def test_review_does_not_duplicate_identical_gate_and_retry_feedback(stack):
    """When gate_note and feedback carry the same rejection text, the resumed
    reviewer receives one tagged feedback section — not two copies."""
    name = "it-prompt-review-dedupe"
    config = stack.put_config(
        name,
        [
            {"id": "plan", "kind": "plan"},
            {"id": "review", "kind": "review"},
            {"id": "gate1", "kind": "gate"},
        ],
    )
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=name, config=config)
    assert stack.interrupt_kind(tid) == "gate1"

    note = "Tighten the rollout plan."
    stack.resume(
        tid,
        {"action": "reject", "note": note, "reject_target": "review"},
    )
    assert stack.interrupt_kind(tid) == "gate1"

    reviewer = _session_with_first_prompt(stack, "READ-ONLY plan reviewer")
    prompts = reviewer["prompts"]
    assert len(prompts) == 2
    assert prompts[1].startswith("You are being re-run:")
    assert prompts[1].count("<feedback>") == 1
    assert prompts[1].count(note) == 1


def test_pr_prompt_carries_title_evidence_and_retry_feedback(stack):
    """The full PR prompt receives the title and status-derived evidence (not
    a stale diffstat). This stack has no GitHub configuration, so the stage
    escalates after the agent reports; continuing must resume the same session
    with a short feedback continuation rather than re-briefing it."""
    name = "it-prompt-pr-dynamic"
    config = stack.put_config(
        name,
        [
            {"id": "plan", "kind": "plan"},
            {"id": "gate1", "kind": "gate"},
            {"id": "implement", "kind": "implement"},
            {"id": "verify", "kind": "verify", "work": {"command": "make test"}},
            {"id": "test", "kind": "test"},
            {"id": "review", "kind": "review"},
            {"id": "pr", "kind": "pr"},
            {"id": "gate3", "kind": "gate"},
        ],
    )
    tid = stack.create_thread()
    title = "Ship the prompt routing fix"
    stack.start(tid, ISSUE, title=title, config_name=name, config=config)
    assert stack.interrupt_kind(tid) == "gate1"

    stack.resume(tid, {"action": "approve", "note": None})
    assert stack.interrupt_kind(tid) == "escalation"
    values = stack.values(tid)
    assert values["verify_status"] == "pass"
    assert values["test_status"] == "pass"
    assert values["review_status"] == "clean"

    pr_session = _session_with_first_prompt(stack, "PULL REQUEST stage")
    first = pr_session["prompts"][0]
    assert f"<title>\n{title}\n</title>" in first
    assert "CI: passed (make test — exit 0)" in first
    assert "Review: clean" in first
    assert "Testing: passed" in first
    assert "<diffstat>" not in first

    feedback = "Use the final PR title before publishing."
    stack.resume(tid, {"action": "continue", "feedback": feedback})
    # The missing GitHub configuration fails the retry the same way, but the
    # prompt contract is already observable on the resumed session.
    prompts = _session_with_first_prompt(stack, "PULL REQUEST stage")["prompts"]
    assert len(prompts) == 2
    assert prompts[1].startswith("You are being re-run:")
    assert "<feedback>" in prompts[1]
    assert feedback in prompts[1]
    assert "PULL REQUEST stage" not in prompts[1]
