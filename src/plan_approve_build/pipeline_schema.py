"""Declarative pipeline schema — the config the compiler turns into a graph.

Deliberately constrained: fixed stage kinds, near-linear topology, and exactly
two branch mechanisms (reject-loop, escalation). NOT a general workflow DSL —
keeping it that way is what makes the config editable from the dashboard
without building a months-long graph editor.

Configs are named entities (not numbered versions): the store keeps one item
per name in ``pipeline/configs``; ``pipeline/meta.default`` names the config
used when a run doesn't choose one; each thread pins its config name (and, on
first run, a snapshot of it) so later edits never disturb in-flight issues.

Stage kinds map to fixed OpenCode server roles (except ``deploy``, which may
target the testing or the production server): plan/implement/verify/review/pr
run on the DEV server, test on the TESTING server, deploy on its configured
target. Work stages take a ``work`` settings object (model, commands, ...);
gates take ``gate`` settings. Two topology-derived rules (no config flag):
EVERY ``deploy`` stage is OPTIONAL — the gate before it offers a "skip"
action (at the pr gate skip merges the PR and skips the deploy — merge, don't
ship) — and a gate that directly follows a ``pr`` stage ALWAYS merges the PR
on approve (the compiler wires its internal ``merge`` node after it), then
continues to the gate's next stage.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

from plan_approve_build.state import MAX_ROUNDS

StageKind = Literal[
    "plan", "implement", "verify", "review", "test", "pr", "deploy", "gate", "escalated"
]

# Kinds that run real work (OpenCode agents or shell commands).
WORK_KINDS = ("plan", "implement", "verify", "review", "test", "pr", "deploy")

# Terminal node names the compiler reserves — stage ids may not collide.
# ``merge`` is the compiler-internal PR-merge node (wired after the gate that
# directly follows a pr stage); kept reserved so a user stage can never
# collide with it (old checkpoints/timelines reference the node id, too).
RESERVED_IDS = frozenset({"done", "escalated", "merge"})

STAGE_ID_PATTERN = r"^[a-z][a-z0-9_]*$"

# Config names: lowercase, start with a letter, dashes/underscores allowed.
CONFIG_NAME_PATTERN = r"^[a-z][a-z0-9_-]*$"

# Which ``work`` settings fields each kind may set (the rest must stay unset —
# a misconfigured stage fails loudly at config validation, not at run time).
# ``prompt`` overrides the stage's hardcoded prompt template (variables like
# {issue}/{branch} are still interpolated when present — see prompts.render).
# Timeouts are NOT per-stage anymore: the two named defaults (Settings ->
# pipeline/meta agent_timeout / shell_timeout) apply to every stage of their
# kind. An old pinned config carrying ``work.timeout`` still LOADS (pydantic
# ignores the extra field) — the stale value is simply inert. ``work.base``
# (the removed pr fallback — the issue's ``target_branch`` selection is
# authoritative now, normalized at provisioning) is inert the same way.
_WORK_FIELDS_BY_KIND: dict[str, frozenset[str]] = {
    "plan": frozenset({"model", "prompt"}),
    "implement": frozenset({"model", "prompt"}),
    "verify": frozenset({"command", "cwd"}),
    "review": frozenset({"model", "prompt", "reviewers"}),
    "test": frozenset({"model", "prompt", "command"}),
    "pr": frozenset({"model", "prompt"}),
    "deploy": frozenset({"command", "cwd", "server"}),
}


class GateSettings(BaseModel):
    """A gate's loop settings.

    ``round_cap`` is reserved for future per-gate cap tuning — automatic loops
    (CI red, review findings, test failures, merge conflicts) currently share
    the global ``MAX_ROUNDS`` cap. Manual rejects are unlimited human
    decisions and never auto-escalate.

    ``reject_target`` is the stage a reject loops back to (a stage id). Unset,
    the compiler routes a reject to the nearest preceding implement stage (the
    fix belongs in the code), falling back to the stage right before the gate
    (e.g. gate 1 -> re-plan). Set it to override — e.g. send gate 2's reject
    back to ``review`` instead of ``implement``.

    Two behaviors are TOPOLOGY-derived, not settings: a gate whose next stage
    is a ``deploy`` stage offers "skip" (deploy is always optional), and a gate
    that directly follows a ``pr`` stage merges the PR on approve (the
    compiler's merge node).
    """

    round_cap: int = Field(default=MAX_ROUNDS, ge=1)
    note_required: bool = True  # README: "no 'no' without a note"
    reject_target: str | None = None


class WorkSettings(BaseModel):
    """Per-stage options for work stages. Only the fields valid for the
    stage's kind may be set (validated against ``_WORK_FIELDS_BY_KIND``)."""

    # Agent stages (plan/implement/review/test/pr): model override
    # ("provider/model-id" or {"providerID", "id"}); the "auto" sentinel
    # makes the SYSTEM pick from the Settings priority list
    # (pipeline/meta -> models — opencode/auto_model.py); unset = the
    # server's own default.
    model: str | dict | None = None
    # Agent stages: prompt override — replaces the hardcoded template.
    # Variables ({issue}, {branch}, ...) are still interpolated when present;
    # an override that drops them changes what the agent sees (review/test:
    # the REPORTING contract must be kept — an override that drops the tool
    # contract leaves the agent unable to report, and the stage fails safe to
    # its timeout escalation).
    # The override applies to the stage's FIRST round only: a retry resumes
    # the session with the built-in continuation prompt (just what is new —
    # the feedback / code change), not a re-brief.
    prompt: str | None = None
    # verify: the CI command (default "make test"); deploy: the deploy
    # command (placeholder until configured); test: the boot command (unset =
    # the agent works out how to boot the system from the repo).
    command: str | None = None
    # verify/deploy: working directory (default: the issue worktree on dev,
    # the server's directory elsewhere).
    cwd: str | None = None
    # review: how many parallel read-only reviewers (default 1).
    reviewers: int | None = Field(default=None, ge=1)
    # deploy: target server role (default "production").
    server: Literal["testing", "production"] | None = None


class StageConfig(BaseModel):
    id: str = Field(pattern=STAGE_ID_PATTERN)
    kind: StageKind
    gate: GateSettings | None = None
    work: WorkSettings | None = None
    # An optional stage can be SKIPPED from the gate before it: that gate's
    # decision offers a "skip" action that jumps past this stage AND its gate
    # (the gate that reviews it) to the next work stage. E.g. an optional
    # `test` behind a gate: that gate offers "Skip test", jumping past both.
    # (The base pipeline's stages are all required — test runs before review.)
    # DEPLOY stages are ALWAYS optional regardless of this flag: the compiler
    # derives it from the stage kind, so the gate before a deploy always offers
    # "skip" (merge, don't ship) — setting the flag on deploy is redundant.
    optional: bool = False

    @model_validator(mode="after")
    def _settings_consistency(self) -> "StageConfig":
        if self.kind == "gate":
            if self.gate is None:
                self.gate = GateSettings()
            if self.work is not None:
                raise ValueError(f"stage '{self.id}' (kind=gate) cannot carry work settings")
        elif self.kind == "escalated":
            if self.gate is not None or self.work is not None:
                raise ValueError(f"stage '{self.id}' (kind=escalated) cannot carry settings")
        else:
            if self.gate is not None:
                raise ValueError(
                    f"stage '{self.id}' (kind={self.kind}) cannot carry gate settings"
                )
            if self.work is not None:
                allowed = _WORK_FIELDS_BY_KIND[self.kind]
                set_fields = self.work.model_fields_set
                disallowed = set_fields - allowed
                if disallowed:
                    raise ValueError(
                        f"stage '{self.id}' (kind={self.kind}) cannot set work settings "
                        f"{sorted(disallowed)} (allowed: {sorted(allowed)})"
                    )
        return self


class PipelineConfig(BaseModel):
    name: str = Field(pattern=CONFIG_NAME_PATTERN)
    stages: list[StageConfig] = Field(min_length=1)
    # Cap on automatic retry rounds (verify red / review findings / test
    # failures / merge conflicts bounce through this many rounds; a failure
    # beyond it escalates). Unset = MAX_ROUNDS (3).
    max_rounds: int | None = Field(default=None, ge=1)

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
            if stage.kind == "review" and not any(
                s.kind in ("plan", "implement") for s in self.stages[:i]
            ):
                # The review's subject is DERIVED from the topology (the
                # compiler passes the kind to the node): an implement stage
                # precedes -> the implement diff; else a plan precedes -> the
                # plan's output. A review with neither has nothing to review.
                raise ValueError(
                    f"review stage '{stage.id}' has nothing to review — a 'plan' "
                    "or 'implement' stage must precede it"
                )
            if stage.optional and stage.kind not in WORK_KINDS:
                raise ValueError(
                    f"stage '{stage.id}' (kind={stage.kind}) cannot be optional — "
                    "only work stages can be skipped"
                )
            if stage.kind == "gate" and stage.gate and stage.gate.reject_target:
                target = stage.gate.reject_target
                if target not in ids:
                    raise ValueError(
                        f"gate '{stage.id}' reject_target '{target}' is not a stage id"
                    )
                if ids.index(target) >= i:
                    raise ValueError(
                        f"gate '{stage.id}' reject_target '{target}' must be a "
                        "preceding stage (a reject loops back)"
                    )
            if stage.kind == "escalated" and i != len(self.stages) - 1:
                raise ValueError("an 'escalated' stage must be the last stage")
        # The pr gate: the ONE gate that directly follows a pr stage merges the
        # PR on approve (the compiler wires its internal merge node after it) —
        # a second one would have nowhere to merge (the merge node id is
        # reserved and singular).
        merge_gates = [
            s.id
            for i, s in enumerate(self.stages)
            if s.kind == "gate" and i > 0 and self.stages[i - 1].kind == "pr"
        ]
        if len(merge_gates) > 1:
            raise ValueError(
                "only one gate may directly follow a 'pr' stage (it merges the "
                f"PR): {merge_gates}"
            )
        return self


# The built-in baseline: the full README pipeline (the store's "base" config).
#   plan -> gate1 -> implement -> verify -> test -> review -> gate2
#        -> pr -> gate3 -> deploy
# The review stage comes AFTER testing: its subject is the implement diff
# (derived from the topology), with the test stage's report injected as
# evidence. Automatic loops (verify red / review findings / test failures /
# merge conflict) bounce to the implement stage (pr for conflicts) through
# MAX_ROUNDS; failures beyond that cap escalate. gate3 is a PLAIN gate, but
# both topology rules
# apply to it: it directly follows the pr stage (approve ALWAYS merges the PR
# via the compiler's merge node, then deploys) and it precedes a deploy stage
# (deploy is always optional — skip merges the PR but skips the deploy:
# merge, don't ship).
DEFAULT_PIPELINE_CONFIG = PipelineConfig(
    name="base",
    stages=[
        StageConfig(id="plan", kind="plan"),
        StageConfig(id="gate1", kind="gate"),
        StageConfig(id="implement", kind="implement"),
        StageConfig(id="verify", kind="verify"),
        StageConfig(id="test", kind="test"),
        StageConfig(id="review", kind="review"),
        StageConfig(id="gate2", kind="gate"),
        StageConfig(id="pr", kind="pr"),
        StageConfig(id="gate3", kind="gate"),
        StageConfig(id="deploy", kind="deploy"),
    ],
)