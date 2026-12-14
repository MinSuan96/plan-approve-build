"""LIVE integration tests — the review node's subject is DERIVED FROM THE
TOPOLOGY: a plan review when no implement stage precedes it, the implement
diff review otherwise — with the test report riding in as EVIDENCE when a
test stage precedes.

The unit suite proves the node's prompt construction in-process; these
tests prove the same through the REAL stack: a real Aegra server (store-
pinned config, real checkpointer), the real client over HTTP — the
reviewer sessions are scripted replies from the mock OpenCode server.

Covers:
- plan review (a review placed after plan, no implement) — the plan's
  output is injected (tagged), the verdict contract is unchanged, findings
  bounce to PLAN, and the reviewer's retry carries the UPDATED plan (never
  a stale artifact);
- implement review AFTER test (the base flow's shape) — the test report is
  injected as EVIDENCE (tagged <test_report>) alongside the diff
  instructions;
- implement review with no test stage — the diff behavior is untouched: the
  reviewer is told to run ``git diff`` itself and no evidence is injected.
"""

from __future__ import annotations

ISSUE = "Add rate limiting to /api/build"

FINDINGS = (
    "VERDICT: findings\n\n"
    "The plan misses the rate-limit window.\n\n"
    "# Feedback\n"
    "- no 429 window specified — the plan never says how long the limiter "
    "window is, so the implement stage would guess"
)
CLEAN = "VERDICT: clean\n\nThe plan is fine — no issues found."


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


def test_plan_review_injects_plan_and_bounces(stack):
    """plan -> review -> gate1 (no implement precedes: the review's subject
    IS the plan), end to end: the reviewer's first prompt carries the plan
    text (tagged) + the verdict contract and NO diff instruction; its
    findings bounce to PLAN; the plan re-runs; the reviewer's retry is a
    continuation carrying the UPDATED plan; clean -> gate1."""
    name = "it-review-plan"
    config = stack.put_config(
        name,
        [
            {"id": "plan", "kind": "plan"},
            {"id": "review", "kind": "review"},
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
    assert "pipeline_review_submit" in first  # the reporting contract
    assert '"clean"' in first and '"findings"' in first
    assert "# Feedback" not in first  # the text-section contract is gone (findings ride the tool call)
    assert "git diff" not in first

    # The findings reached the plan session as feedback (CONTINUE retry) —
    # the bounce went to the subject's producer.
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


def test_test_evidence_rides_into_the_diff_review(stack):
    """plan -> gate1 -> implement -> test -> review -> gate2 (the base
    flow's shape): the review's subject is the DIFF — the reviewer is told
    to run git diff itself — and the test stage's report is injected as
    EVIDENCE (tagged <test_report>)."""
    name = "it-review-evidence"
    config = stack.put_config(
        name,
        [
            {"id": "plan", "kind": "plan"},
            {"id": "gate1", "kind": "gate"},
            {"id": "implement", "kind": "implement"},
            {"id": "test", "kind": "test"},
            {"id": "review", "kind": "review"},
            {"id": "gate2", "kind": "gate"},
        ],
    )
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=name, config=config)
    assert stack.interrupt_kind(tid) == "gate1"

    # Approve gate1 -> implement -> test (the mock's default TESTING report)
    # -> review -> gate2.
    stack.resume(tid, {"action": "approve", "note": None})
    assert stack.interrupt_kind(tid) == "gate2"

    values = stack.values(tid)
    assert values["test_status"] == "pass"
    assert values["review_status"] == "clean"

    # The mock's default test report (what the TESTING stage answered) rides
    # into the reviewer's prompt as evidence — tagged, alongside the diff
    # instructions (the subject is still the diff).
    report = _one(stack, "TESTING stage")["responses"][0]
    assert "Integration probes on the changed surfaces pass" in report
    reviewer = _one(stack, "READ-ONLY code reviewer")
    first = reviewer["prompts"][0]
    assert "Integration probes on the changed surfaces pass" in first
    assert "<test_report>" in first and "</test_report>" in first
    assert report.strip() in first
    assert "git diff" in first  # the subject is the diff
    assert "pipeline_review_submit" in first  # the reporting contract (verdict rides the tool call)

    events = _review_events(values)
    assert events and events[-1]["delta"]["target"] == "diff"


def test_diff_review_without_a_test_stage_gets_no_evidence(stack):
    """plan -> gate1 -> implement -> review -> gate2: no test stage precedes
    the review -> no <test_report> injection; the reviewer is told to run
    ``git diff`` itself (the diff behavior, pinned end to end)."""
    name = "it-review-no-evidence"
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
    assert "<test_report>" not in first  # ... no evidence injection
    events = _review_events(values)
    assert events and events[-1]["delta"]["target"] == "diff"