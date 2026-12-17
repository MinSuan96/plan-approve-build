"""LIVE integration tests — issue: "deploy and verify node has 2 outputs, a
minimized output and full output … both of them have the same length".

The unit suite (``tests/test_pipeline.py::test_minimized_output_is_shorter_than_full_output``
and ``tests/test_graph.py::test_ci_evidence_prefers_the_store_full_output``)
proves the truncation contract in-process over fake stores. These tests prove
the SAME contract through the REAL stack — real Aegra server, real Postgres
store + checkpointer, real graph factory (user-scoped services), real OpenCode
client code over the network — which is where three things can still go wrong:

- the factory-injected store is the ASYNC Postgres store: the verify node's
  side-item WRITE and the test node's ``load_full_output`` read both go
  through it from inside a running graph (sync API off the event loop) — a
  failure there is silent by contract (best-effort), so only a real run shows
  whether the state preview and the store full text actually diverge;
- the dashboard's lazy-load source (``pipeline/outputs/<thread_id>`` ->
  ``<stage_id>``, read back through the auto user-scoped HTTP store API — the
  exact call the issue page's toggle makes) holds the FULL text;
- the test prompt's ``<ci_evidence>`` prefers the store's FULL CI output in
  the real runtime (the state field is only the 2K preview now) — line 0 of a
  >2K output sits OUTSIDE the tail window, so its presence in the recorded
  prompt proves the full text was used.

The scripted long outputs need the mock server's ``/_mock/shell`` control
endpoint (see ``tests/live/mock_opencode_server.py``).

Booting: see ``tests/live/conftest.py`` (isolated postgres on 5433, mock
OpenCode on 4100, ``aegra serve`` on 2097, then ``PAB_LIVE=1``).
"""

from __future__ import annotations

from tests.live.conftest import MOCK_URL  # noqa: F401  (documented endpoint home)
from tests.live.conftest import STACK_URL as STACK  # noqa: F401  (same, for readers)


VERIFY_STAGE = {"id": "ci", "kind": "verify", "work": {"command": "make test"}}
DEPLOY_STAGE = {
    "id": "ship",
    "kind": "deploy",
    "work": {"command": "deploy-demo", "server": "testing"},
}
TEST_STAGE = {"id": "qa", "kind": "test"}

# Above the 2K state cap (the minimized preview) — the common case the old
# 20K cap let through UNCHANGED, which is exactly the bug the issue reports.
# The store side item holds ALL of it (uncapped) for the full-output views.
LINES = 500  # ~5.5k chars of numbered lines


def _numbered_lines(prefix: str) -> str:
    """``prefix line <i>`` per line. Line 0 sits OUTSIDE the 2K tail window
    (the LAST ~2K chars), so its presence anywhere but the state proves the
    FULL text was carried."""
    text = "".join(f"{prefix} line {i}\n" for i in range(LINES))
    assert len(text) > 2_000
    return text


def _store_items(stack, tid: str) -> dict[str, dict]:
    """The thread's full-output side items, read back through the HTTP store
    API the dashboard's lazy-load uses (plain namespace — auto user-scoped)."""
    return {
        i["key"]: i["value"]
        for i in stack.store_search(["pipeline", "outputs", tid])
    }


def _assert_preview_is_minimized(preview: str, full: str) -> None:
    """The issue's contract, verbatim: the minimized (state) output is
    ACTUALLY shorter than the full (store) output — a truncated tail ending
    in the full text's end."""
    assert preview.startswith("…")
    assert len(preview) <= 2_001
    assert len(preview) < len(full)  # minimized IS shorter
    assert full.endswith(preview[1:])  # ...the SAME text's tail


# --------------------------------------------------------------------------
# 1. Verify: state preview vs store full text diverge on the real stack
# --------------------------------------------------------------------------


def test_verify_minimized_output_is_shorter_than_full(stack):
    long_output = _numbered_lines("ci")
    stack.mock_shell_script(
        [{"command_contains": "make test", "exit": 0, "output": long_output}]
    )
    config = stack.put_config("it-shell-out-verify", [VERIFY_STAGE])
    tid = stack.create_thread()
    stack.start(
        tid,
        "Minimized verify output",
        config_name=config["name"],
        config=config,
    )

    values = stack.values(tid)
    assert values["status"] == "done", values.get("status")
    assert values["verify_exit"] == 0
    assert values["verify_command"] == "make test"

    # The checkpoint state carries the MINIMIZED preview ...
    _assert_preview_is_minimized(values["verify_output"], long_output)

    # ... while the store side item the panel lazy-loads holds the FULL text
    # (latest-run key AND the per-run key — the "Previous runs" archive).
    items = _store_items(stack, tid)
    assert "ci" in items, "the verify node's side item never landed"
    assert "ci#1" in items, "the per-run side item never landed"
    item = items["ci"]
    assert item["output"] == long_output
    assert item["chars"] == len(long_output)
    assert item["exit"] == 0
    assert item["command"] == "make test"
    assert items["ci#1"] == item


# --------------------------------------------------------------------------
# 2. Deploy: same contract on the real stack
# --------------------------------------------------------------------------


def test_deploy_minimized_output_is_shorter_than_full(stack):
    long_output = _numbered_lines("deploy")
    stack.mock_shell_script(
        [{"command_contains": "deploy-demo", "exit": 0, "output": long_output}]
    )
    config = stack.put_config("it-shell-out-deploy", [DEPLOY_STAGE])
    # The deploy node syncs its checkout to the issue's ``target_branch``
    # (ALWAYS non-empty downstream — a deploy-only issue seeds its own
    # target; without it the sync fails loudly and escalates). Seed it with a
    # direct state write — which needs the graph_id association at creation
    # (the new-issue flow's shape, see test_draft_start.py).
    r = stack.client.post(
        f"{STACK}/threads",
        json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
    )
    assert r.status_code < 300, f"thread create failed: {r.status_code} {r.text}"
    tid = r.json()["thread_id"]
    s = stack.client.post(
        f"{STACK}/threads/{tid}/state",
        json={"values": {"target_branch": "main"}},
    )
    assert s.status_code < 300, f"state write failed: {s.status_code} {s.text}"
    stack.start(
        tid,
        "Minimized deploy output",
        config_name=config["name"],
        config=config,
    )

    values = stack.values(tid)
    assert values["status"] == "done", values.get("status")
    _assert_preview_is_minimized(values["deploy_output"], long_output)

    items = _store_items(stack, tid)
    assert "ship" in items, "the deploy node's side item never landed"
    item = items["ship"]
    assert item["output"] == long_output
    assert item["chars"] == len(long_output)
    assert item["exit"] == 0
    assert item["command"] == "deploy-demo"


# --------------------------------------------------------------------------
# 3. The CI-evidence guard: the test prompt carries the store's FULL output
# --------------------------------------------------------------------------


def test_ci_evidence_carries_the_store_full_output(stack):
    """The evidence guard's REAL-runtime half: verify -> test on the real
    stack, the test agent's prompt ``<ci_evidence>`` carries the store's
    FULL CI output (line 0 — outside the 2K state tail window — included),
    while the checkpoint keeps only the short preview. The in-process unit
    test covers the fallback half (no store item -> state tail)."""
    long_output = _numbered_lines("ci")
    stack.mock_shell_script(
        [{"command_contains": "make test", "exit": 0, "output": long_output}]
    )
    config = stack.put_config("it-shell-out-evidence", [VERIFY_STAGE, TEST_STAGE])
    tid = stack.create_thread()
    stack.start(
        tid,
        "CI evidence from the store",
        config_name=config["name"],
        config=config,
    )

    values = stack.values(tid)
    assert values["status"] == "done", values.get("status")
    # The checkpoint keeps the SHORT preview ...
    assert values["verify_output"].startswith("…")
    assert len(values["verify_output"]) <= 2_001

    # ... while the test agent's prompt carries the FULL CI output.
    sessions = stack.mock_state()["sessions"]
    evidence = [
        s["prompts"][0]
        for s in sessions.values()
        if s.get("prompts") and "<ci_evidence>" in s["prompts"][0]
    ]
    assert len(evidence) == 1, "exactly one session should carry <ci_evidence>"
    prompt = evidence[0]
    assert "ci line 0\n" in prompt, (
        "the evidence fell back to the 2K state tail — the store's full "
        "output was not read (line 0 only exists in the FULL text)"
    )
    assert f"ci line {LINES - 1}" in prompt  # the tail's end is there too


# --------------------------------------------------------------------------
# 4. The UNCAPPED chain end-to-end: an above-old-cap output lands unchanged
# --------------------------------------------------------------------------


def test_verify_full_output_above_old_store_cap_lands_unchanged(stack):
    """The issue's core promise on the REAL stack: nothing in the chain
    truncates. A verify output ABOVE the old ~2MB store cap (~2.55M chars —
    the old code cut it at FULL_OUTPUT_STORE_CAP and cut the collection at
    4MB) lands in the store UNCHANGED: the real client's cursor pagination
    walks ~40 pages of ~64KB over real HTTP, the real async Postgres store
    keeps the whole text on BOTH keys (the latest-run item AND the per-run
    archive), ``truncated`` is False, ``chars`` the full length. The
    checkpoint state still carries only the short preview tail (the archive
    stays lean by design)."""
    big_output = "ci line output\n" * 150_000  # ~2.55M chars: > the old 2MB cap
    assert len(big_output) > 2_000_000
    stack.mock_shell_script(
        [{"command_contains": "make test", "exit": 0, "output": big_output}]
    )
    config = stack.put_config("it-shell-out-bigcap", [VERIFY_STAGE])
    tid = stack.create_thread()
    stack.start(
        tid,
        "Uncapped store item",
        config_name=config["name"],
        config=config,
    )

    values = stack.values(tid)
    assert values["status"] == "done", values.get("status")
    # The checkpoint keeps the MINIMIZED preview (unchanged contract) ...
    _assert_preview_is_minimized(values["verify_output"], big_output)

    # ... while the store side items hold the COMPLETE text, UNCHANGED —
    # above the old cap, no truncation marker, the exact char count.
    items = _store_items(stack, tid)
    assert "ci" in items, "the verify node's side item never landed"
    assert "ci#1" in items, "the per-run side item never landed"
    item = items["ci"]
    assert item["output"] == big_output, (
        "the store item was truncated — the full-output chain cut it"
    )
    assert item["truncated"] is False
    assert item["chars"] == len(big_output)
    assert item["exit"] == 0
    assert items["ci#1"] == item, (
        "the per-run archive item differs from the latest-run item"
    )
