"""LIVE integration tests — Issue 3: the review node reviews what the
config says (``work.review_target``: diff / plan / test).

The unit suite proves the node's prompt construction in-process; these
tests prove the same through the REAL stack: a real Aegra server (store-
pinned config, real checkpointer), the real client over HTTP — the
reviewer sessions are scripted replies from the mock OpenCode server.

Covers:
- ``review_target: "plan"`` — the plan's output is injected (tagged), the
  verdict contract is unchanged, findings bounce to PLAN, and the
  reviewer's retry carries the UPDATED plan (never a stale artifact);
- ``review_target: "test"`` — the test report is injected (tagged);
- the DEFAULT (unset) — the implement-diff behavior is untouched: the
  reviewer is told to run ``git diff`` itself (backward compatibility).
"""

from __future__ import annotations

ISSUE = "Add rate limiting to /api/build"

FINDINGS = (
    "VERDICT: findings\n\n"
    "The plan misses the rate-limit window.\n\n"
    "<findings>\n"
    "[plan-drift] no 429 window specified\n"
    "</findings>"
)
CLEAN = "VERDICT: clean\n\nThe artifact is fine — no issues found."


def _sessions_with_marker(stack, marker: str) -> dict[str, dict]:
    """The mock's sessions whose FIRST prompt (the template) contains
    ``marker`` — round 2+ prompts are CONTINUE continuations."""
    sessions = stack.mock_state()["sessions"]
    return {
        sid: s
        for sid, s in sessions.items()
        if s["prompts"] and marker in s["prompts"][0]
    }


def _one(stack, marker: str) -> dict:
    found = _sessions_with_marker(stack, marker)
    assert len(found) == 1, f"expected exactly one {marker!r} session, got {list(found)}"
    return next(iter(found.values()))


def _review_events(values: dict) -> list[dict]:
    return [e for e in (values.get("timeline") or []) if e.get("node") == "review"]


def test_plan_target_review_injects_plan_and_bounces(stack):
    """plan -> review(review_target=plan) -> gate1, end to end: the
    reviewer's first prompt carries the plan text (tagged) + the verdict
    contract and NO diff instruction; its findings bounce to PLAN; the
    plan re-runs; the reviewer's retry is a continuation carrying the
    UPDATED plan; clean -> gate1."""
    name = "it-review-plan"
    config = stack.put_config(
        name,
        [
            {"id": "plan", "kind": "plan"},
            {"id": "review", "kind": "review", "work": {"review_target": "plan"}},
            {"id": "gate1", "kind": "gate"},
        ],
    )
    stack.mock_script(
        [
            {"contains": "PLANNING stage", "ordinal": 1, "response": "PLAN-V1: add the limiter"},
            {
                "contains": "PLANNING stage",
                "ordinal": 2,
                "response": "PLAN-V2: add the limiter with a 429 window",
            },
            {"contains": "READ-ONLY", "ordinal": 1, "response": FINDINGS},
            {"contains": "READ-ONLY", "ordinal": 2, "response": CLEAN},
        ]
    )
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=name, config=config)

    assert stack.interrupt_kind(tid) == "gate1"
    values = stack.values(tid)
    assert values["review_status"] == "clean"
    assert values["attempts"] == {"plan": 2, "review": 2}

    # The reviewer's FIRST prompt: the plan text injected (tagged) + the
    # contract — and no diff instruction (there is nothing to diff).
    reviewer = _one(stack, "READ-ONLY")
    first = reviewer["prompts"][0]
    assert "PLAN-V1: add the limiter" in first
    assert "<plan>" in first and "</plan>" in first
    assert "VERDICT: clean" in first and "VERDICT: findings" in first
    assert "<findings>" in first  # the machine-read block contract
    assert "git diff" not in first

    # The findings reached the plan session as feedback (CONTINUE retry) —
    # the bounce went to the artifact's producer.
    plan = _one(stack, "PLANNING stage")
    assert len(plan["prompts"]) == 2
    assert "no 429 window specified" in plan["prompts"][1]

    # The reviewer's SECOND prompt: a continuation (no template re-injection)
    # carrying the UPDATED plan — never the stale one.
    second = reviewer["prompts"][1]
    assert "READ-ONLY" not in second
    assert "PLAN-V2: add the limiter with a 429 window" in second
    assert "PLAN-V1" not in second
    assert "git diff" not in second

    # The timeline records what was reviewed.
    events = _review_events(values)
    assert events and events[-1]["delta"]["target"] == "plan"


def test_test_target_review_injects_the_test_report(stack):
    """plan -> gate1 -> test -> review(review_target=test) -> gate2: the
    test stage's report is injected into the reviewer's prompt (tagged
    <test_report>) — no diff instruction."""
    name = "it-review-test"
    config = stack.put_config(
        name,
        [
            {"id": "plan", "kind": "plan"},
            {"id": "gate1", "kind": "gate"},
            {"id": "test", "kind": "test"},
            {"id": "review", "kind": "review", "work": {"review_target": "test"}},
            {"id": "gate2", "kind": "gate"},
        ],
    )
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=name, config=config)
    assert stack.interrupt_kind(tid) == "gate1"

    # Approve gate1 -> test runs (the mock's default TESTING report) ->
    # review(test) -> gate2.
    stack.resume(tid, {"action": "approve", "note": None})
    assert stack.interrupt_kind(tid) == "gate2"

    values = stack.values(tid)
    assert values["test_status"] == "pass"
    assert values["review_status"] == "clean"

    # The mock's default test report (what the TESTING stage answered) is
    # what the reviewer reviews — injected, tagged, no diff instruction.
    report = _one(stack, "TESTING stage")["responses"][0]
    assert "Integration probes on the changed surfaces pass" in report
    reviewer = _one(stack, "READ-ONLY")
    first = reviewer["prompts"][0]
    assert "Integration probes on the changed surfaces pass" in first
    assert "<test_report>" in first and "</test_report>" in first
    assert report.strip() in first
    assert "git diff" not in first
    assert "VERDICT: clean" in first  # the contract, unchanged

    events = _review_events(values)
    assert events and events[-1]["delta"]["target"] == "test"


def test_diff_target_review_is_unchanged(stack):
    """Backward compatibility: a review stage WITHOUT review_target still
    reviews the implement diff — the reviewer is told to run ``git diff``
    itself (the pre-existing behavior, pinned end to end)."""
    name = "it-review-diff"
    config = stack.put_config(
        name,
        [
            {"id": "plan", "kind": "plan"},
            {"id": "gate1", "kind": "gate"},
            {"id": "implement", "kind": "implement"},
            {"id": "review", "kind": "review"},
            {"id": "gate2", "kind": "gate"},
        ],
    )
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=name, config=config)
    stack.resume(tid, {"action": "approve", "note": None})
    assert stack.interrupt_kind(tid) == "gate2"

    values = stack.values(tid)
    assert values["review_status"] == "clean"

    reviewer = _one(stack, "READ-ONLY code reviewer")  # the diff template's role line
    first = reviewer["prompts"][0]
    assert "git diff" in first  # the reviewer runs the diff itself ...
    assert "<test_report>" not in first  # ... no artifact injection
    events = _review_events(values)
    assert events and events[-1]["delta"]["target"] == "diff"
