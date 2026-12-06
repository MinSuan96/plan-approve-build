"""Placeholder executors for future stage kinds.

implement / verify / review arrive with the engine adapter, CI, and
review-agent phases. Until then they are pass-throughs that keep the status
field coherent, so multi-stage pipeline configs are editable and runnable
end-to-end from the dashboard today.

The ``test`` kind is a working simulation: it waits a few seconds (like a real
test run would) and then reports a canned result in ``test_output``.
"""

from __future__ import annotations

import time

from langchain_core.runnables import RunnableLambda

from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.state import PipelineState

STUB_KINDS = ("implement", "verify", "review", "test")

# How long the simulated test stage waits before reporting.
TEST_STAGE_DELAY_SECONDS = 10.0


def make_stub_node(stage_id: str, kind: str, *, next_is_gate: bool):
    """Build a placeholder executor. ``stage_id`` names this stage in the
    run-activity timeline; ``kind`` selects the simulated behavior."""
    status = "awaiting_gate" if next_is_gate else "running"

    if kind == "test":

        def test_run(state: PipelineState) -> dict:
            # Simulated test run: wait, then emit a result. Sync body inside a
            # RunnableLambda: sync invokes block the caller; async invokes run
            # it in a worker thread — the event loop never blocks.
            time.sleep(TEST_STAGE_DELAY_SECONDS)
            return {
                "status": status,
                "test_output": (
                    "TEST OK (stub): 3/3 checks passed after "
                    f"{TEST_STAGE_DELAY_SECONDS:g}s."
                ),
                "timeline": [timeline_event(stage_id, {"status": status})],
            }

        return RunnableLambda(test_run)

    def stub(state: PipelineState) -> dict:
        # TODO(engine-adapter phase): real work per stage kind.
        return {
            "status": status,
            "timeline": [timeline_event(stage_id, {"status": status})],
        }

    stub.__name__ = f"{kind}_stub"
    return stub