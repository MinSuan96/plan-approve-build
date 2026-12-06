"""Declarative pipeline schema — the config the compiler turns into a graph.

Deliberately constrained: fixed stage kinds, near-linear topology, and exactly
two branch mechanisms (reject-loop, escalation). NOT a general workflow DSL —
keeping it that way is what makes the config editable from the dashboard
without building a months-long graph editor.

Configs are named entities (not numbered versions): the store keeps one item
per name in ``pipeline/configs``; ``pipeline/meta.default`` names the config
used when a run doesn't choose one; each thread pins its config name (and, on
first run, a snapshot of it) so later edits never disturb in-flight issues.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

from plan_approve_build.state import MAX_ROUNDS

StageKind = Literal["plan", "implement", "verify", "review", "test", "gate", "escalated"]

# Terminal node names the compiler reserves — stage ids may not collide.
RESERVED_IDS = frozenset({"done", "escalated"})

STAGE_ID_PATTERN = r"^[a-z][a-z0-9_]*$"

# Config names: lowercase, start with a letter, dashes/underscores allowed.
CONFIG_NAME_PATTERN = r"^[a-z][a-z0-9_-]*$"


class GateSettings(BaseModel):
    """A gate's loop settings.

    ``round_cap`` is reserved for future autonomous (agent-driven) retry
    loops — manual rejections are unlimited human decisions and never
    auto-escalate (escalation is an explicit gate action or a future
    autonomous cap, both handled by the escalation decision point).
    """

    round_cap: int = Field(default=MAX_ROUNDS, ge=1)
    note_required: bool = True  # README: "no 'no' without a note"


class StageConfig(BaseModel):
    id: str = Field(pattern=STAGE_ID_PATTERN)
    kind: StageKind
    gate: GateSettings | None = None

    @model_validator(mode="after")
    def _gate_settings_consistency(self) -> "StageConfig":
        if self.kind == "gate":
            if self.gate is None:
                self.gate = GateSettings()
        elif self.gate is not None:
            raise ValueError(
                f"stage '{self.id}' (kind={self.kind}) cannot carry gate settings"
            )
        return self


class PipelineConfig(BaseModel):
    name: str = Field(pattern=CONFIG_NAME_PATTERN)
    stages: list[StageConfig] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate(self) -> "PipelineConfig":
        ids = [s.id for s in self.stages]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate stage ids")
        reserved = set(ids) & RESERVED_IDS
        if reserved:
            raise ValueError(f"stage ids reserved by the compiler: {sorted(reserved)}")
        for i, stage in enumerate(self.stages):
            if stage.kind == "gate" and i == 0:
                raise ValueError(
                    "gate stages must follow a work stage (nothing to loop back to)"
                )
            if stage.kind == "escalated" and i != len(self.stages) - 1:
                raise ValueError("an 'escalated' stage must be the last stage")
        return self


# The built-in default: a plan stage, a human gate, and a simulated test run.
#   test_plan -> gate1 -> (approve: test_run -> done | reject: loop back to
#   test_plan, then escalated once the round cap is hit)
DEFAULT_PIPELINE_CONFIG = PipelineConfig(
    name="default",
    stages=[
        StageConfig(id="test_plan", kind="plan"),
        StageConfig(id="gate1", kind="gate"),
        StageConfig(id="test_run", kind="test"),
    ],
)