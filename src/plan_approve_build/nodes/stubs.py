"""Placeholder executors for future stage kinds.

implement / verify / review / test arrive with the engine adapter, CI, and
review-agent phases. Until then they are pass-throughs that keep the status
field coherent, so multi-stage pipeline configs are editable and runnable
end-to-end from the dashboard today.
"""

from __future__ import annotations

from plan_approve_build.state import PipelineState

STUB_KINDS = ("implement", "verify", "review", "test")


def make_stub_node(kind: str, *, next_is_gate: bool):
    def stub(state: PipelineState) -> dict:
        # TODO(engine-adapter phase): real work per stage kind.
        return {"status": "awaiting_gate" if next_is_gate else "running"}

    stub.__name__ = f"{kind}_stub"
    return stub