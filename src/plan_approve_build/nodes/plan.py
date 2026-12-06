"""PLAN stage — stub executor factory.

Produces canned plan steps. No LLM call yet: the skeleton is purely about
orchestration mechanics. The real engine adapter (OpenCode) slots in here in a
later phase. The issue text is not echoed into the plan — dashboards show the
issue title instead.
"""

from __future__ import annotations

import time

from langchain_core.runnables import RunnableLambda

from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.state import PipelineState

TEST_STAGE_DELAY_SECONDS = 10.0


def make_plan_node(stage_id: str, *, next_is_gate: bool):
    """Build the plan-stage executor.

    ``stage_id`` names this stage in the run-activity timeline;
    ``next_is_gate`` is bound at compile time: the status written after the
    plan completes reflects whether a gate interrupts next ("awaiting_gate")
    or more work follows ("running").
    """

    def plan(state: PipelineState) -> dict:
        feedback = state.get("feedback")
        rnd = state.get("round", 0) + 1

        time.sleep(TEST_STAGE_DELAY_SECONDS)

        lines = [
            "1. Read the issue and locate the affected code.",
            "2. Make the smallest change that satisfies the issue.",
            "3. Keep the branch disposable; CI is the source of truth.",
        ]
        if feedback:
            lines.append(f"4. Address previous review feedback: {feedback}")

        # status is checkpointed before the gate node pauses (when a gate
        # follows), so a dashboard reading state mid-wait sees exactly where
        # the issue is.
        status = "awaiting_gate" if next_is_gate else "running"
        return {
            "plan": "\n".join(lines),
            "round": rnd,
            "status": status,
            "feedback": None,
            "timeline": [timeline_event(stage_id, {"status": status})],
        }

    # Sync body inside a RunnableLambda: sync invokes block the caller; async
    # invokes run it in a worker thread — the event loop never blocks.
    return RunnableLambda(plan)