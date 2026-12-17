"""LIVE integration tests — the retry-cap boundary and the attempt-preserving retry.

Issue "escalate-continue-round-2-10": a failure on round N == max_rounds
(default 3) still BOUNCES — escalation happens only BEYOND the cap (round 4);
the dashboard's Retry (wire action ``continue``) PRESERVES ``state.attempts``,
so the retry runs as attempt n+1 and a beyond-cap escalation re-escalates
immediately; only ``restart`` resets the counts. The unit suite
(``tests/test_graph.py``) pins the four cap comparisons in-process; these
tests prove the SAME contracts through the REAL stack — real Aegra server,
real Postgres checkpointer, real interrupt/resume, real graph factory, real
OpenCode client code over HTTP — and the rendered dashboard against them:

- the verify loop escalates on the FOURTH failure (round 3 bounced), with the
  attempt counts at 4 — the boundary the old ``>=`` got wrong;
- ``continue`` preserves the counts: implement runs attempt 5, verify fails
  again, and the preserved count re-escalates IMMEDIATELY (no fresh budget);
- ``restart`` is the only decision that clears the counts (a fresh ledger at
  the re-paused gate1);
- the gate/escalation interrupt payloads carry NO ``round`` counter;
- the issue page shows the retry target's real ``state.attempts`` count
  ("after 4 attempts"), labels the primary action Retry (the wire action
  stays ``continue``), and the node panels label their counts "attempt N" —
  never a plan-pass/gate-tally "round" — with no horizontal page scroll at
  360 px (AGENTS.md mobile rule).

Scope note: the merge-conflict cap (the fourth comparison) needs the GitHub
API and has no live seam (see tests/live/test_pr_gate_release.py's note), so
it stays unit-side. The test/review caps share this loop's bounce machinery;
their boundaries are pinned in tests/test_graph.py.

Booting: see ``tests/live/conftest.py`` (isolated postgres on 5433, mock
OpenCode on 4100, ``aegra serve`` on 2097, dashboard on 3123, then
``PAB_LIVE=1``).
"""

from __future__ import annotations

import os
import time

import pytest

from tests.live.conftest import STACK_URL as STACK
from tests.live.conftest import dashboard_gate

PLAN_STAGE = {"id": "plan", "kind": "plan"}
GATE1 = {"id": "gate1", "kind": "gate"}
IMPLEMENT_STAGE = {"id": "implement", "kind": "implement"}
VERIFY_STAGE = {"id": "verify", "kind": "verify", "work": {"command": "make test"}}

CONFIG_NAME = "it-retry-cap-boundary"

# CI stays red for the WHOLE run: the loop's only variable is the attempt
# count — the cap boundary under test.
FAIL_SHELL = {"command_contains": "make test", "exit": 1, "output": "FAIL: tests failed"}

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _make_thread(stack) -> str:
    """A thread pinned to the verify-loop config, run to its gate1 pause."""
    config = stack.put_config(
        CONFIG_NAME, [PLAN_STAGE, GATE1, IMPLEMENT_STAGE, VERIFY_STAGE]
    )
    tid = stack.create_thread()
    stack.start(tid, "Retry cap boundary", config_name=config["name"], config=config)
    return tid


def _cleanup(stack, tid: str) -> None:
    """Best-effort teardown: the thread (cancelling live runs first), its
    pin, and the config."""
    client = stack.client
    try:
        r = client.delete(f"{STACK}/threads/{tid}")
        if r.status_code >= 400:
            rr = client.get(f"{STACK}/threads/{tid}/runs")
            for run in rr.json() if rr.status_code < 300 else []:
                client.post(f"{STACK}/threads/{tid}/runs/{run['run_id']}/cancel")
            time.sleep(1)
            client.delete(f"{STACK}/threads/{tid}")
        client.request(
            "DELETE",
            f"{STACK}/store/items",
            json={"namespace": ["pipeline", "pins"], "key": tid},
        )
        client.request(
            "DELETE",
            f"{STACK}/store/items",
            json={"namespace": ["pipeline", "configs"], "key": CONFIG_NAME},
        )
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


def _ci_shells(stack) -> int:
    """How many times the verify command actually ran on the mock server."""
    return sum(
        1
        for s in stack.mock_state()["shells"].values()
        if FAIL_SHELL["command_contains"] in (s.get("command") or "")
    )


def _implement_prompts(stack) -> int:
    """Total prompts the implement agent received across the loop (one
    resumed session: the template + the bounce continuations)."""
    total = 0
    for s in stack.mock_state()["sessions"].values():
        prompts = s.get("prompts") or []
        if prompts and "IMPLEMENTATION stage" in prompts[0]:
            total += len(prompts)
    return total


# --------------------------------------------------------------------------
# 1. HTTP level — the boundary + the attempt-preserving retry on the real stack
# --------------------------------------------------------------------------


def test_verify_loop_escalates_beyond_cap_and_retry_preserves_attempts(stack):
    """THE issue, end to end over the real API: CI red bounces through the
    default cap — failure round 3 still retries, failure round 4 escalates
    (the old ``>=`` escalated one round early) — and the dashboard's Retry
    (wire action ``continue``) PRESERVES the counts, so the retry is attempt
    5 and re-escalates immediately instead of buying a fresh budget. Only
    ``restart`` clears the ledger."""
    stack.mock_shell_script([FAIL_SHELL])
    tid = _make_thread(stack)
    try:
        # Paused at gate1 — and the gate payload carries NO counter anymore
        # (the dashboard reads the subject's count from state.attempts).
        assert stack.interrupt_kind(tid) == "gate1"
        gate_payload = stack.state(tid)["interrupts"][0]["value"]
        assert gate_payload["after"] == "plan"
        assert "round" not in gate_payload

        # Approve: implement/verify rounds 1..3 BOUNCE (the failure at the
        # cap still retries); round 4 escalates.
        stack.resume(tid, {"action": "approve", "note": None})
        state = stack.state(tid)
        values = state["values"]
        assert values["status"] == "escalated", values.get("status")
        assert values["verify_status"] == "fail_capped"
        assert values["attempts"]["implement"] == 4
        assert values["attempts"]["verify"] == 4
        intr = state["interrupts"][0]["value"]
        assert intr["kind"] == "escalation"
        assert intr["node"] == "implement"
        assert intr["reason"] == "verify_failed"
        assert "round" not in intr, (
            "the escalation payload must not carry a round counter"
        )

        # The loop really ran four rounds: four CI commands, four implement
        # prompts in ONE resumed session.
        assert _ci_shells(stack) == 4
        assert _implement_prompts(stack) == 4

        # Retry (wire action "continue") PRESERVES the counts: implement runs
        # attempt 5, verify fails again, and the preserved count (> cap)
        # re-escalates IMMEDIATELY — no fresh bounce budget.
        stack.resume(tid, {"action": "continue"})
        values = stack.values(tid)
        assert values["status"] == "escalated", values.get("status")
        assert values["attempts"]["implement"] == 5
        assert values["attempts"]["verify"] == 5
        intr = stack.state(tid)["interrupts"][0]["value"]
        assert intr["kind"] == "escalation"
        assert intr["reason"] == "verify_failed"
        assert _ci_shells(stack) == 5
        assert _implement_prompts(stack) == 5

        # Restart is the ONLY decision that clears the counts: the restarted
        # run is back at gate1 with a fresh attempt ledger.
        stack.resume(tid, {"action": "restart"})
        values = stack.values(tid)
        assert stack.interrupt_kind(tid) == "gate1"
        assert values["round"] == 1
        assert values["attempts"] == {"plan": 1}
    finally:
        _cleanup(stack, tid)


# --------------------------------------------------------------------------
# 2. Browser level — the rendered dashboard on a REAL cap escalation
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def page():
    """One logged-in browser page for the module. FAILS (never skips)
    without playwright, a password, or a reachable dashboard — same gate as
    test_issue_stop_edit."""
    pw = dashboard_gate(DASHBOARD_URL, DASHBOARD_PASSWORD)

    driver = pw.sync_playwright().start()
    browser = driver.chromium.launch(headless=True)
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    pg = ctx.new_page()
    pg.set_default_timeout(15_000)
    pg.goto(f"{DASHBOARD_URL}/login")
    pg.fill("#password", DASHBOARD_PASSWORD)
    pg.click("button[type=submit]")
    try:
        pg.wait_for_url("**/issues", timeout=20_000)
    except Exception as exc:  # noqa: BLE001
        browser.close()
        driver.stop()
        pytest.fail(f"dashboard login failed at {DASHBOARD_URL}: {exc}")
    yield pg
    ctx.close()
    browser.close()
    driver.stop()


def test_cap_escalation_card_shows_attempts_and_retry_button(page, stack):
    """The changed dashboard surface against a REAL beyond-cap escalation:
    the gate card names the subject's ``state.attempts`` count (no round),
    the escalation card shows the retry target's real count ("after 4
    attempts" — not a plan-pass/gate-tally round), the primary action reads
    Retry (the wire action stays ``continue``), the node panels label their
    counts "attempt N", and the decision card stays usable at 360 px with no
    horizontal page scroll (AGENTS.md mobile rule)."""
    stack.mock_shell_script([FAIL_SHELL])
    tid = _make_thread(stack)
    try:
        # At gate1 the gate card shows the subject's real attempt count.
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        gate_heading = page.locator("h2", has_text="Gate: plan").first
        gate_heading.wait_for(state="visible", timeout=20_000)
        heading_text = gate_heading.inner_text()
        assert "attempt 1" in heading_text, heading_text
        assert "round" not in heading_text.lower(), heading_text

        # Drive the loop to the beyond-cap escalation (attempts at 4).
        stack.resume(tid, {"action": "approve", "note": None})
        attempts = stack.values(tid)["attempts"]
        assert attempts["implement"] == 4
        assert attempts["verify"] == 4

        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        page.wait_for_selector("text=Escalated — your call", timeout=20_000)

        # The primary action is Retry (wire action stays "continue") ...
        retry_btn = page.get_by_role("button", name="Retry", exact=True)
        retry_btn.wait_for(state="visible", timeout=20_000)
        assert page.get_by_role("button", name="Continue", exact=True).count() == 0
        # ... and the card shows the TARGET's real state.attempts count —
        # never the plan-pass counter or a "round" tally.
        body = page.inner_text("body")
        assert "implement, after 4 attempts" in body
        assert "after round" not in body

        # Node panels label the execution counts "attempt N" — never rounds.
        for stage_id, n in (("plan", 1), ("implement", 4), ("verify", 4)):
            summary = page.locator(f"#panel-{stage_id} > summary").inner_text()
            assert f"attempt {n}" in summary, (stage_id, summary)
            assert "round" not in summary.lower(), (stage_id, summary)

        # Mobile rule: no horizontal page scroll at 360 px; the decision
        # card stays usable.
        page.set_viewport_size({"width": 360, "height": 844})
        try:
            page.wait_for_timeout(250)
            scroll = page.evaluate(
                "() => ({w: document.documentElement.scrollWidth, "
                "c: document.documentElement.clientWidth})"
            )
            assert scroll["w"] <= scroll["c"] + 1, (
                f"horizontal page scroll at 360px: {scroll}"
            )
            assert retry_btn.is_visible()
        finally:
            page.set_viewport_size({"width": 1280, "height": 800})
    finally:
        _cleanup(stack, tid)
