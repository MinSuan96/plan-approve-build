"""PLAN stage — stub.

Produces a canned plan from the issue text. No LLM call yet: the skeleton is
purely about orchestration mechanics. The real engine adapter (OpenCode) slots
in here in a later phase.
"""

from __future__ import annotations

from plan_approve_build.state import PipelineState


def plan(state: PipelineState) -> dict:
    issue = state.get("issue", "")
    feedback = state.get("feedback")
    rnd = state.get("round", 0) + 1

    lines = [
        f"PLAN (round {rnd})",
        f"Issue: {issue}",
        "1. Read the issue and locate the affected code.",
        "2. Make the smallest change that satisfies the issue.",
        "3. Keep the branch disposable; CI is the source of truth.",
    ]
    if feedback:
        lines.append(f"4. Address previous review feedback: {feedback}")

    # status "awaiting_gate" is checkpointed here, before the gate node pauses,
    # so a dashboard reading state mid-wait sees exactly where the issue is.
    return {
        "plan": "\n".join(lines),
        "round": rnd,
        "status": "awaiting_gate",
        "feedback": None,
    }