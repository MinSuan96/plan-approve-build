"""LIVE integration tests — issue: "make deploy node always optional, remove
release gate" (unify optional-deploy + release-gate into ONE mechanism).

The unit suite (``tests/test_graph.py``: approve = merge + deploy, skip merges
without deploying, legacy ``merge``/``merge_and_deploy`` resumes,
``test_pipeline.py``: schema tolerance + merge-node wiring) proves the
contracts in-process over a MemorySaver + mock GitHub. These tests prove the
SAME contracts through the REAL stack — real Aegra server, real Postgres
checkpointer + store, real graph factory (store-backed config resolution,
user-scoped services), real OpenCode client code over the network — which is
where the change could still bite:

- the gate payload the dashboard consumes: a deploy stage's gate offers
  ``skip`` with NO config flag (deploy is ALWAYS optional), and the payload
  carries no ``release`` key anymore;
- a STORED config that still carries the removed ``release`` flag still
  validates and compiles (pydantic ignores the field) and the gate behaves
  uniformly — the legacy resume values normalize to ``approve``;
- the new topology validation reaches the real runtime: a config with TWO
  gates directly after pr stages fails loudly (no checkpoint, actionable
  message) instead of compiling;
- the pr stage is a PLAIN work stage now (the ``_pr_router`` special case is
  gone): its hard failure (no GitHub config on this stack) escalates with
  ``stage_error`` through ``_work_router`` — the run never crashes;
- the built-in DEFAULT_PIPELINE_CONFIG (regenerated fixture — gate3 lost
  ``release: true``) compiles inside the real factory and pauses at gate1
  with a release-free payload.

The merge node itself (GitHub API merge, conflict loop) CANNOT run here: the
release flow talks to the real api.github.com (no fake-GitHub seam on the
server side), so it stays covered by the unit suite's MockGitHub over the real
client code. What live adds for the merge wiring: the pr stage's escalation
path above, and the pr-gate config compiling + running up to the pr stage.

Booting: see ``tests/live/conftest.py`` (isolated postgres on 5433, mock
OpenCode on 4100, ``aegra serve`` on 2097, then ``PAB_LIVE=1``).
"""

from __future__ import annotations

import httpx

from tests.live.conftest import STACK_URL as STACK  # noqa: F401  (documented endpoint home)

PLAN_STAGE = {"id": "plan", "kind": "plan"}
DEPLOY_STAGE = {
    "id": "ship",
    "kind": "deploy",
    "work": {"command": "deploy-demo", "server": "testing"},
}

DEPLOY_SHELL = {"command_contains": "deploy-demo", "exit": 0, "output": "shipped-live"}


def _script_deploy(stack) -> None:
    stack.mock_shell_script([DEPLOY_SHELL])


def _deploy_shells(stack) -> list[str]:
    """The recorded shell commands that are the deploy stage's command."""
    return [
        s["command"]
        for s in stack.mock_state()["shells"].values()
        if DEPLOY_SHELL["command_contains"] in (s.get("command") or "")
    ]


# --------------------------------------------------------------------------
# 1. Deploy is ALWAYS optional: the gate before it offers skip, no flag
# --------------------------------------------------------------------------


def test_deploy_always_optional_payload_and_approve_deploys(stack):
    """The gate before a deploy stage offers ``skip`` WITHOUT any config flag
    (the compiler derives it from the stage kind) and the payload no longer
    carries the removed ``release`` key. Approving runs the deploy stage —
    ONE button ships."""
    _script_deploy(stack)
    config = stack.put_config("it-prgate-optional", [PLAN_STAGE, {"id": "gate1", "kind": "gate"}, DEPLOY_STAGE])
    tid = stack.create_thread()
    stack.start(tid, "Deploy always optional", config_name=config["name"], config=config)

    state = stack.state(tid)
    assert state["values"]["status"] == "awaiting_gate"
    payload = state["interrupts"][0]["value"]
    assert payload["kind"] == "gate1"
    assert payload["skip"] == "ship", "the gate before a deploy must offer skip (deploy always optional)"
    assert "release" not in payload, "the release flag is gone from the payload"
    assert payload["after"] == "plan"

    # Approve -> the deploy stage runs its command -> done.
    stack.resume(tid, {"action": "approve", "note": None})
    values = stack.values(tid)
    assert values["status"] == "done", values.get("status")
    assert values["deploy_output"] == "shipped-live"
    assert values["deploy_command"] == "deploy-demo"
    assert _deploy_shells(stack), "the deploy command never ran"


def test_skip_deploy_ships_nothing(stack):
    """Skipping at the gate before a deploy runs NOTHING past it: no deploy
    command, no deploy output — the run is done. (This config has NO pr stage,
    so there is no merge node — skip simply jumps past the deploy. At the PR
    gate the skip MERGES the PR first — pinned unit-side; this stack has no
    GitHub, so the live half is: the stage past the gate never runs.)"""
    _script_deploy(stack)
    config = stack.put_config("it-prgate-skip", [PLAN_STAGE, {"id": "gate1", "kind": "gate"}, DEPLOY_STAGE])
    tid = stack.create_thread()
    stack.start(tid, "Skip deploy ships nothing", config_name=config["name"], config=config)
    payload = stack.state(tid)["interrupts"][0]["value"]
    assert payload["skip"] == "ship"

    stack.resume(tid, {"action": "skip", "note": None})
    values = stack.values(tid)
    assert values["status"] == "done", values.get("status")
    # The decision records WHICH stage was skipped ("approve and skip deploy").
    assert values["gate"] == {"action": "skip", "note": None, "skip": "ship"}
    # Nothing shipped: no deploy command ran, no deploy output.
    assert _deploy_shells(stack) == []
    assert values.get("deploy_output") is None


# --------------------------------------------------------------------------
# 2. Legacy compat: stored `release: true` configs + stale resume values
# --------------------------------------------------------------------------


def test_legacy_release_flag_config_runs_uniform(stack):
    """A STORED config still carrying the removed ``release`` flag validates
    (pydantic ignores the unknown field) and compiles to a UNIFORM gate —
    this config would have been REJECTED by the old schema (a release gate
    must be preceded by a pr stage). The legacy ship-gate resume values
    ``merge`` / ``merge_and_deploy`` are accepted as ``approve`` aliases and
    recorded normalized."""
    for legacy_action in ("merge", "merge_and_deploy"):
        _script_deploy(stack)
        config = stack.put_config(
            f"it-prgate-legacy-{legacy_action}",
            [
                PLAN_STAGE,
                {"id": "gate1", "kind": "gate", "gate": {"release": True}},
                DEPLOY_STAGE,
            ],
        )
        tid = stack.create_thread()
        stack.start(tid, f"Legacy release {legacy_action}", config_name=config["name"], config=config)

        state = stack.state(tid)
        assert state["values"]["status"] == "awaiting_gate", "the legacy-flag config must compile and run"
        payload = state["interrupts"][0]["value"]
        # Uniform gate: no release key, deploy still skippable (topology rule).
        assert "release" not in payload
        assert payload["skip"] == "ship"

        # The stale client's ship-gate action resumes as approve ...
        stack.resume(tid, {"action": legacy_action, "note": None})
        values = stack.values(tid)
        assert values["status"] == "done", values.get("status")
        # ... recorded NORMALIZED as approve (the dashboard shows the truth) ...
        assert values["gate"] == {"action": "approve", "note": None}
        # ... and the pipeline moved on: the deploy stage ran.
        assert _deploy_shells(stack), f"the {legacy_action} alias never continued to the deploy stage"


# --------------------------------------------------------------------------
# 3. The new topology validation reaches the real runtime
# --------------------------------------------------------------------------


def test_two_gates_after_pr_fail_loudly(stack):
    """Two gates directly after pr stages is invalid (the compiler's merge node
    is singular): the run FAILS LOUDLY with the validation message — no
    checkpoint, no half-run — exactly the "a bad save must fail loudly on the
    next run" contract, through the real factory."""
    config = stack.put_config(
        "it-prgate-two-merge-gates",
        [
            {"id": "pr1", "kind": "pr"},
            {"id": "g1", "kind": "gate"},
            {"id": "pr2", "kind": "pr"},
            {"id": "g2", "kind": "gate"},
        ],
    )
    tid = stack.create_thread()
    stack.store_put(["pipeline", "pins"], tid, {"name": config["name"], "config": config})
    r = stack.client.post(
        f"{STACK}/threads/{tid}/runs/wait",
        json={
            "assistant_id": "pipeline",
            "input": {
                "title": "Two merge gates", "issue": "Two merge gates", "repo": "demo",
                "plan": "", "gate": None, "feedback": None, "round": 0, "status": "planning",
            },
        },
        timeout=120,
    )
    assert r.status_code < 300, r.text
    body = r.json()
    assert "__error__" in body, f"the invalid config must fail the run, got: {body}"
    message = body["__error__"].get("message", "")
    assert "only one gate may directly follow" in message, message
    # Nothing ran — and the thread stays loudly broken: every state read
    # rebuilds the graph from the pinned config, so it fails the SAME way
    # (the factory re-validates; no half-run checkpoint exists).
    sr = stack.client.get(f"{STACK}/threads/{tid}/state")
    assert sr.status_code >= 400, f"the broken thread must not serve state, got {sr.status_code}"
    assert "only one gate may directly follow" in sr.text, sr.text[:300]


def test_pr_stage_without_github_escalates_via_work_router(stack):
    """The pr stage is a PLAIN work stage now (the ``_pr_router`` special case
    is gone — its next stage IS the gate, so ``_work_router`` routes both the
    fresh PR and conflict resolutions identically). On this stack the release
    flow has no GitHub config, so the pr stage's hard failure escalates with
    ``stage_error`` — the run never crashes, and the decision point carries
    the actionable message."""
    config = stack.put_config(
        "it-prgate-no-github",
        [
            PLAN_STAGE,
            {"id": "gate1", "kind": "gate"},
            {"id": "pr", "kind": "pr"},
            {"id": "gate3", "kind": "gate"},
            DEPLOY_STAGE,
        ],
    )
    tid = stack.create_thread()
    stack.start(tid, "PR stage without GitHub", config_name=config["name"], config=config)
    assert stack.interrupt_kind(tid) == "gate1"

    stack.resume(tid, {"action": "approve", "note": None})
    state = stack.state(tid)
    values = state["values"]
    assert values["status"] == "escalated", values.get("status")
    error = values.get("stage_error") or {}
    assert error.get("node") == "pr", error
    assert "pipeline/github" in error.get("error", ""), error
    # The decision point names the trigger + carries the message for the card.
    intr = state["interrupts"][0]["value"]
    assert intr["kind"] == "escalation"
    assert intr["node"] == "pr"
    assert intr["reason"] == "stage_error"
    assert "pipeline/github" in intr.get("error", "")


# --------------------------------------------------------------------------
# 4. The regenerated built-in default compiles on the real server
# --------------------------------------------------------------------------


def test_builtin_default_config_pauses_at_gate1_without_release_key(stack):
    """Empty default pointer + no pin -> the factory falls back to the
    built-in DEFAULT_PIPELINE_CONFIG (the regenerated fixture: gate3 lost
    ``release: true``). It compiles inside the real server, the plan stage
    runs against the mock OpenCode server, and the run pauses at gate1 with a
    release-free payload."""
    # Hermetic: no default pointer may redirect resolution (best-effort —
    # 404 when it never existed).
    stack.client.request(
        "DELETE", f"{STACK}/store/items", json={"namespace": ["pipeline", "meta"], "key": "default"}
    )
    tid = stack.create_thread()
    # NO pin — the factory resolves the built-in default.
    r = stack.client.post(
        f"{STACK}/threads/{tid}/runs/wait",
        json={
            "assistant_id": "pipeline",
            "input": {
                "title": "Built-in default", "issue": "Built-in default", "repo": "demo",
                "plan": "", "gate": None, "feedback": None, "round": 0, "status": "planning",
            },
        },
        timeout=180,
    )
    assert r.status_code < 300, r.text
    assert "__error__" not in r.json(), r.text

    state = stack.state(tid)
    values = state["values"]
    assert values["status"] == "awaiting_gate", values.get("status")
    assert values["plan"], "the plan stage must have run (the plan came from the agent)"
    payload = state["interrupts"][0]["value"]
    assert payload["kind"] == "gate1"
    assert "release" not in payload, "the built-in default must compile release-free"