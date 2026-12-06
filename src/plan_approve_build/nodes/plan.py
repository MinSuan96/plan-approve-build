"""PLAN stage — stub executor factory.

Produces a canned plan from the issue text. No LLM call yet: the skeleton is
purely about orchestration mechanics. The real engine adapter (OpenCode) slots
in here in a later phase.
"""

from __future__ import annotations

from plan_approve_build.state import PipelineState


def make_plan_node(*, next_is_gate: bool):
    """Build the plan-stage executor.

    ``next_is_gate`` is bound at compile time: the status written after the
    plan completes reflects whether a gate interrupts next ("awaiting_gate")
    or more work follows ("running").
    """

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

        # status is checkpointed before the gate node pauses (when a gate
        # follows), so a dashboard reading state mid-wait sees exactly where
        # the issue is.
        return {
            "plan": "\n".join(lines),
            "round": rnd,
            "status": "awaiting_gate" if next_is_gate else "running",
            "feedback": None,
        }

    return plan