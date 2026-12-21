"""LIVE integration tests — the escalation card's retry-command prefill.

The card's command input prefills from ``sourceCommand`` — the command the
shell stage actually ran (the verify/deploy evidence). The source stage
resolves from the pinned topology ASYNCHRONOUSLY: the thread page's state
read lands before ``resolveThreadConfig``'s per-item reads, so
``sourceCommand`` usually ARRIVES AFTER the card mounted. A one-shot
``useState(sourceCommand ?? "")`` init silently lost that prefill (the input
stayed empty while the hint below showed the command); the fix is React's
adjust-during-render prop-change reset, keyed on the VALUE (a settled prop
never re-triggers, so a user edit is never clobbered).

What only a RUNNING system proves (the unit suite carries a static source
pin — ``tests/test_dashboard_escalation_card_source.py`` — but cannot see
the rendered input):

- on a REAL verify-stage escalation whose command IS recorded, the rendered
  card's command input carries the recorded command and the hint names it;
- the value-keyed reset never re-triggers on a settled prop: the page's
  state poller re-renders the card and a USER EDIT SURVIVES.

How the escalation shape is built (the only browser-reachable path to a
``sourceCommand``): a verify-failure cap escalation targets the bounce
target (an agent stage — the feedback UI), and a FRESH hard-fail records no
command for its own round — so the recorded command must come from an
earlier round. Round 1 fails CI (exit 1, scripted) and records
``verify_command``, bouncing to implement; the armed shell-failure counter
then kills a LATER verify round's session-shell POST — round 2 when the
arming lands before its check, round 3 when the bounce loop outpaces the
arming (the counter survives until some shell POST consumes it) — either way
the stage dies into the stage_error escalation carrying ``node: "verify"``
with round 1's ``verify_command`` still in state. The mock checks the
failure counter at the session-shell POST's START (before the rule handler),
and the git plumbing runs on the counter-free ``/api/shell`` route, so the
arming can only ever kill a verify round's CI command.

Boot the stack per :mod:`tests.live.conftest` (Postgres 5433, mock OpenCode
4100, Aegra 2097) THEN the dashboard from THIS checkout on port 3123, and
run with the gate open::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run --with playwright pytest tests/live -q
"""

from __future__ import annotations

import os
import time

import pytest

from tests.live.conftest import MOCK_URL as MOCK  # noqa: E402
from tests.live.conftest import STACK_URL as STACK  # noqa: E402
from tests.live.conftest import dashboard_gate  # noqa: E402

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

PLAN_STAGE = {"id": "plan", "kind": "plan"}
GATE1 = {"id": "gate1", "kind": "gate"}
IMPLEMENT_STAGE = {"id": "implement", "kind": "implement"}
# A distinctive CI command: the mock's default git plumbing never matches it,
# so every session-shell hit on it is the verify stage's round.
VERIFY_COMMAND = "make prefill-ci"
VERIFY_STAGE = {"id": "verify", "kind": "verify", "work": {"command": VERIFY_COMMAND}}

CONFIG_NAME = "it-esc-card-prefill"

# CI stays red for the WHOLE run: every verify round fails and bounces — the
# only variable is which round the armed shell-failure counter kills.
FAIL_SHELL = {
    "command_contains": VERIFY_COMMAND,
    "exit": 1,
    "output": "FAIL: prefill ci",
}

# The user edit the poller-survival check types into the prefilled input.
EDITED_COMMAND = "make custom-retry"


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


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


def _wait_for_ci_round(stack, timeout: float = 90.0) -> None:
    """Wait until verify round 1's CI command has RUN AND BEEN RECORDED on
    the mock (exit 1 — the scripted red CI). The arming must not land before
    this: a counter armed before round 1's POST check would kill round 1
    itself — the round that records ``verify_command``."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        shells = stack.mock_state()["shells"].values()
        if any(
            VERIFY_COMMAND in (s.get("command") or "") and s.get("exit") == 1
            for s in shells
        ):
            return
        time.sleep(0.25)
    pytest.fail(f"verify round 1 never recorded the CI command ({VERIFY_COMMAND})")


def _wait_verify_escalation(stack, tid: str, timeout: float = 150.0) -> dict:
    """Poll the thread state until the run pauses at the stage_error
    escalation carrying ``node: "verify"`` — the shape whose source stage is
    the shell stage (the card's shell-retry UI + the prefill)."""
    deadline = time.time() + timeout
    state: dict = {}
    while time.time() < deadline:
        state = stack.state(tid)
        interrupts = state.get("interrupts") or []
        if interrupts:
            value = interrupts[0].get("value") or {}
            if value.get("kind") == "escalation" and value.get("node") == "verify":
                return state
        time.sleep(0.5)
    pytest.fail(
        f"the run never paused at the verify-stage escalation: {state}"
    )


# --------------------------------------------------------------------------
# the rendered card against a REAL verify-stage escalation
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def page():
    """One logged-in browser page for the module. FAILS (never skips)
    without playwright, a password, or a reachable dashboard — the shared
    gate (tests/live/conftest.py's ``dashboard_gate``)."""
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


def test_escalation_card_prefills_the_recorded_retry_command(page, stack):
    """The prefill fix against the real rendered dashboard: the card's
    command input carries the command the shell stage recorded (the prop
    arrives AFTER the card mounts — the late-arrival case the one-shot init
    lost), the hint names it, and a user edit survives the page's state
    poller (the value-keyed reset never re-triggers on a settled prop)."""
    config = stack.put_config(
        CONFIG_NAME, [PLAN_STAGE, GATE1, IMPLEMENT_STAGE, VERIFY_STAGE]
    )
    tid = stack.create_thread()
    stack.start(tid, "Escalation card prefill", config_name=config["name"], config=config)
    try:
        assert stack.interrupt_kind(tid) == "gate1"
        stack.mock_shell_script([FAIL_SHELL])

        # Approve WITHOUT blocking (the queue worker's dispatch shape): the
        # run advances through the bounce loop on its own, and the test must
        # arm the hard failure BETWEEN verify rounds — a runs/wait resume
        # would block until the escalation and leave no window.
        r = stack.client.post(
            f"{STACK}/threads/{tid}/runs",
            json={
                "assistant_id": "pipeline",
                "command": {"resume": {"action": "approve", "note": None}},
            },
            timeout=30,
        )
        assert r.status_code < 300, r.text

        # Round 1 recorded (verify_command in state) before the arming — the
        # counter may only ever kill a LATER round's CI command.
        _wait_for_ci_round(stack)
        stack.mock_fail(shells=1)

        # The stage_error escalation on the verify stage (round 2, or round
        # 3 when the bounce loop outpaced the arming — same shape either way).
        state = _wait_verify_escalation(stack, tid)
        assert state["values"].get("verify_command") == VERIFY_COMMAND, state["values"]

        # The rendered card: the command input is prefilled with the recorded
        # command (the late-arriving prop — the regression this pins), and
        # the hint below names it.
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        page.wait_for_selector("text=Escalated — your call", timeout=20_000)
        cmd_input = page.locator("#esc-command")
        cmd_input.wait_for(state="visible", timeout=20_000)
        assert cmd_input.input_value() == VERIFY_COMMAND, (
            "the retry-command input was not prefilled with the recorded "
            "command — the late-arriving sourceCommand prop was dropped "
            "(the prefill regression)"
        )
        assert f"(currently: {VERIFY_COMMAND})" in page.inner_text("body")

        # The value-keyed reset never re-triggers on a settled prop: the
        # page's 2s state poller re-renders the card — the user edit survives
        # (two poll cycles' worth of wait).
        cmd_input.fill(EDITED_COMMAND)
        page.wait_for_timeout(4_500)
        assert cmd_input.input_value() == EDITED_COMMAND, (
            "a user edit was clobbered by the prop-change reset — the "
            "value-keyed reset re-triggered on a settled prop"
        )
    finally:
        # Disarm the scripted failure for whatever runs next (the per-test
        # stack fixture resets the mock too — belt and braces).
        try:
            stack.mock_fail(shells=0, prompts=0)
        except Exception:  # noqa: BLE001 - teardown is best effort
            pass
        _cleanup(stack, tid)