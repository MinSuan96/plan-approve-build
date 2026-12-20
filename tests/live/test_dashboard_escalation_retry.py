"""LIVE integration tests — the escalation card's RETRY (the issue's named
flow) end to end: browser click -> decision queue item -> real dispatcher ->
the retried stage consumes the override.

The card's rendering is pinned elsewhere (the prefill suite —
``test_dashboard_escalation_card_prefill.py``; the cap suite —
``test_retry_cap_boundary.py``) and the decide() write shape by the
queue-page suite (the "resume queued" marker). What only a RUNNING system
proves — and what this module pins — is the FULL loop the issue names
("escalation card retry and more"), across every component it touches:

- an AGENT-source escalation (the plan stage's prompt dies -> stage_error):
  typing feedback and clicking Retry writes the DECISION item the worker
  dispatches (``order: 0`` + ``{action: "continue", feedback}`` — the kind
  guard accepts it: continue fits the escalation interrupt), and the RETRIED
  stage's prompt carries the feedback (the escalation node merges it into
  ``state.feedback``; the plan stage renders it into the retry prompt);
- a SHELL-source escalation (the verify stage's CI dies): editing the
  command and clicking Retry writes ``{action: "continue", command}`` — the
  dispatcher resumes, the escalation node carries the override into
  ``retry_command``, the retried verify runs THAT command (not the
  configured one — the mock's shell log records it), consumes it on success
  (``verify_command`` shows the resolved command), and the pipeline
  completes.

How the shell-source escalation shape is built: the same pattern as the
prefill suite — a fresh hard-fail records no command for its own round, so
the recorded command comes from an EARLIER round: round 1 fails CI (exit 1,
scripted) and records ``verify_command``, bouncing to implement; the armed
shell-failure counter then kills a LATER verify round's session-shell POST
(round 2 when the arming lands before its check, round 3 when the bounce loop
outpaces the arming — the counter survives until some shell POST consumes
it) — either way the stage dies into the stage_error escalation carrying
``node: "verify"`` with round 1's command still in state.

Boot the stack per :mod:`tests.live.conftest` (Postgres 5433, mock OpenCode
4100, Aegra 2097) THEN the dashboard from THIS checkout on port 3123, and
run with the gate open::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run --with playwright pytest tests/live -q
"""

from __future__ import annotations

import asyncio
import os
import time

import httpx
import pytest

from plan_approve_build.queue_worker import QueueWorker
from tests.live.conftest import STACK_URL as STACK  # noqa: E402
from tests.live.conftest import dashboard_gate  # noqa: E402

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

QUEUE_NS = ["pipeline", "queue"]
PINS_NS = ["pipeline", "pins"]

PLAN_STAGE = {"id": "plan", "kind": "plan"}
GATE1 = {"id": "gate1", "kind": "gate"}
IMPLEMENT_STAGE = {"id": "implement", "kind": "implement"}
# A distinctive CI command: the mock's default git plumbing never matches it,
# so every session-shell hit on it is the verify stage's round.
VERIFY_COMMAND = "make esc-retry-ci"
VERIFY_STAGE = {"id": "verify", "kind": "verify", "work": {"command": VERIFY_COMMAND}}

CONFIG_NAME = "it-esc-retry"

# The user-typed values the retry decision must carry into the graph.
FEEDBACK_TEXT = "IT retry feedback: keep the limiter config flag."
OVERRIDE_COMMAND = "make esc-retry-override"

# CI stays red for the WHOLE run: every verify round fails and bounces — the
# only variable is which round the armed shell-failure counter kills.
FAIL_SHELL = {
    "command_contains": VERIFY_COMMAND,
    "exit": 1,
    "output": "FAIL: esc retry ci",
}


# --------------------------------------------------------------------------
# helpers (the prefill / queue_live patterns)
# --------------------------------------------------------------------------


def _drain(client: httpx.Client) -> None:
    """Clean slate: delete every pipeline thread, every queue item, and the
    concurrency + pause settings (the test_queue_live pattern)."""
    r = client.post(
        f"{STACK}/threads/search",
        json={"metadata": {"graph": "pipeline"}, "limit": 1000},
    )
    assert r.status_code < 300, f"thread search failed: {r.status_code} {r.text}"
    for t in r.json():
        tid = t["thread_id"]
        r = client.delete(f"{STACK}/threads/{tid}")
        if r.status_code >= 400:
            rr = client.get(f"{STACK}/threads/{tid}/runs")
            for run in (rr.json() if rr.status_code < 300 else []):
                client.post(f"{STACK}/threads/{tid}/runs/{run['run_id']}/cancel")
            time.sleep(1)
            r = client.delete(f"{STACK}/threads/{tid}")
        assert r.status_code < 300, f"thread delete failed: {r.status_code} {r.text}"
    r = client.post(
        f"{STACK}/store/items/search",
        json={"namespace_prefix": QUEUE_NS, "limit": 500},
    )
    assert r.status_code < 300, r.text
    for item in r.json().get("items", []):
        client.request(
            "DELETE",
            f"{STACK}/store/items",
            json={"namespace": item["namespace"], "key": item["key"]},
        )
    for key in ("queue_concurrency", "queue_paused"):
        client.request(
            "DELETE",
            f"{STACK}/store/items",
            json={"namespace": ["pipeline", "meta"], "key": key},
        )


def _cleanup(stack, tid: str) -> None:
    """Best-effort teardown: the thread (cancelling live runs first), its
    pin, the config, and any scripted failures (the per-test stack fixture
    resets the mock too — belt and braces)."""
    client = stack.client
    try:
        stack.mock_fail(shells=0, prompts=0)
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass
    try:
        stack.mock_shell_script([])
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass
    try:
        rr = client.get(f"{STACK}/threads/{tid}/runs")
        if rr.status_code < 300:
            for run in rr.json():
                client.post(f"{STACK}/threads/{tid}/runs/{run['run_id']}/cancel")
        time.sleep(1)
        client.delete(f"{STACK}/threads/{tid}")
        for ns in (QUEUE_NS, PINS_NS):
            client.request(
                "DELETE", f"{STACK}/store/items", json={"namespace": ns, "key": tid}
            )
        client.request(
            "DELETE",
            f"{STACK}/store/items",
            json={"namespace": ["pipeline", "configs"], "key": CONFIG_NAME},
        )
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


def _tick() -> None:
    """One dispatch pass of the REAL worker against the REAL server (the
    ``test_agent_error_escalation`` pattern — no worker process needed).

    ``asyncio.run`` needs NO loop on the calling thread — and the browser
    module's Playwright sync API keeps one RUNNING there (its greenlet
    bridge drives the async side on the thread's loop), so when a loop is
    already running the pass goes to a fresh loop in a worker thread
    instead. Both call shapes behave identically."""

    async def _run() -> None:
        async with httpx.AsyncClient(base_url=STACK, timeout=60) as client:
            await QueueWorker(client, "anonymous").tick()

    if asyncio.events._get_running_loop() is not None:
        import concurrent.futures

        def _fresh_loop() -> None:
            loop = asyncio.new_event_loop()
            try:
                loop.run_until_complete(_run())
            finally:
                loop.close()

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(_fresh_loop).result()
    else:
        asyncio.run(_run())


def _wait_escalation(stack, tid: str, timeout: float = 90.0) -> dict:
    """Poll the thread state until the run pauses at an escalation interrupt
    (the status/interrupt visibility race: re-read a few seconds when the
    status says escalated but the list is still empty)."""
    deadline = time.time() + timeout
    state: dict = {}
    while time.time() < deadline:
        state = stack.state(tid)
        interrupts = state.get("interrupts") or []
        if interrupts:
            value = interrupts[0].get("value") or {}
            if value.get("kind") == "escalation":
                return state
        status = (state.get("values") or {}).get("status")
        if status == "escalated":
            for _ in range(5):
                time.sleep(1)
                state = stack.state(tid)
                interrupts = state.get("interrupts") or []
                if interrupts and (interrupts[0].get("value") or {}).get("kind") == "escalation":
                    return state
        time.sleep(0.5)
    pytest.fail(f"the run never paused at an escalation: {state}")


def _wait_verify_escalation(stack, tid: str, timeout: float = 150.0) -> dict:
    """Poll until the run pauses at the stage_error escalation carrying
    ``node: "verify"`` — the shell-source shape (the card's command UI)."""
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
    pytest.fail(f"the run never paused at the verify-stage escalation: {state}")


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


def _wait_decision_item(stack, tid: str, timeout: float = 20.0) -> dict:
    """Poll the store until the thread page's decide() has written the
    DECISION item (order 0 + the resume payload) and return its value."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = stack.client.post(
            f"{STACK}/store/items/search",
            json={"namespace_prefix": QUEUE_NS, "limit": 500},
        )
        assert r.status_code < 300, r.text
        for item in r.json().get("items", []):
            if item["key"] == tid and (item.get("value") or {}).get("resume") is not None:
                return item["value"]
        time.sleep(0.5)
    pytest.fail(f"the Retry click never wrote a decision queue item for {tid}")


def _queue_items(client: httpx.Client) -> dict[str, dict]:
    r = client.post(
        f"{STACK}/store/items/search",
        json={"namespace_prefix": QUEUE_NS, "limit": 500},
    )
    assert r.status_code < 300, r.text
    return {i["key"]: i["value"] for i in r.json().get("items", [])}


def _wait_status(stack, tid: str, status: str, timeout: float = 90.0) -> dict:
    deadline = time.time() + timeout
    state: dict = {}
    while time.time() < deadline:
        state = stack.state(tid)
        if ((state.get("values") or {}).get("status")) == status:
            return state
        time.sleep(1)
    pytest.fail(f"{tid} never reached status {status!r}: {state}")


def _all_prompts(stack) -> list[str]:
    """Every agent prompt the mock recorded (across sessions)."""
    prompts: list[str] = []
    for sess in stack.mock_state()["sessions"].values():
        prompts.extend(sess.get("prompts") or [])
    return prompts


@pytest.fixture(scope="module")
def page():
    """One logged-in browser page for the module. FAILS (never skips)
    without playwright, a password, or a reachable dashboard — the shared
    gate (tests/live/conftest.py)."""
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


# --------------------------------------------------------------------------
# the retry loop, end to end
# --------------------------------------------------------------------------


def test_agent_retry_feedback_rides_the_queued_decision_to_the_retried_stage(page, stack):
    """The AGENT-source retry: the plan stage's prompt dies (stage_error
    escalation) -> the card's feedback box + Retry -> the DECISION item
    (order 0 + {action: continue, feedback}) -> the real dispatcher's kind
    guard accepts it (continue fits the escalation interrupt) -> the resumed
    run retries the plan stage, whose prompt CARRIES the typed feedback (the
    escalation node merged it into state.feedback; the plan stage renders
    it). The thread ends paused at its gate — out of the escalation."""
    _drain(stack.client)
    config = stack.put_config(CONFIG_NAME, [PLAN_STAGE, GATE1])
    tid = stack.create_thread()
    # Arm BEFORE the start: the plan stage's agent prompt dies like a
    # crashed server -> stage_error escalation (interrupt kind "escalation",
    # an AGENT source — the card's feedback UI).
    stack.mock_fail(prompts=1)
    stack.start(
        tid,
        "Escalation retry feedback",
        config_name=config["name"],
        config=config,
    )
    try:
        state = _wait_escalation(stack, tid)
        assert state["values"]["status"] == "escalated"

        # The rendered card: type the feedback, click Retry.
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        page.wait_for_selector("text=Escalated — your call", timeout=20_000)
        fb = page.locator("#esc-feedback")
        fb.wait_for(state="visible", timeout=20_000)
        fb.fill(FEEDBACK_TEXT)
        page.get_by_role("button", name="Retry", exact=True).click()

        # The decide() write: a DECISION item at the top (order 0) carrying
        # the feedback — the exact shape the worker dispatches.
        item = _wait_decision_item(stack, tid)
        assert item["order"] == 0, item
        assert item["resume"] == {"action": "continue", "feedback": FEEDBACK_TEXT}, item

        # The dispatcher: the kind guard accepts continue on the escalation
        # interrupt — the item is consumed and the resume run starts.
        _tick()
        assert tid not in _queue_items(stack.client), (
            "the dispatcher never consumed the decision item"
        )

        # The retried plan stage runs the feedback: the thread leaves the
        # escalation and pauses at its gate; the typed feedback rode into the
        # RETRIED STAGE'S PROMPT (the escalation node merged it into
        # state.feedback; the plan stage renders it — the round-1 prompt died
        # unrecorded, so every prompt in the mock's log is the retry's). The
        # state field itself is NOT the proof: the consuming node clears
        # ``feedback`` (one-shot — plan.py returns ``feedback: None``), so by
        # the gate pause it is gone BY DESIGN.
        state = _wait_status(stack, tid, "awaiting_gate")
        assert stack.interrupt_kind(tid) == "gate1"
        prompts = _all_prompts(stack)
        assert any(FEEDBACK_TEXT in p for p in prompts), (
            f"the retried stage's prompt never carried the feedback: {prompts}"
        )
    finally:
        _cleanup(stack, tid)


def test_shell_retry_command_override_runs_through_the_dispatcher(page, stack):
    """The SHELL-source retry: the verify stage's CI dies (stage_error
    escalation, ``node: "verify"``) -> the card's command box (prefilled —
    pinned by the prefill suite) is EDITED and Retry clicked -> the DECISION
    item carries the override -> the dispatcher resumes -> the escalation
    node carries it into ``retry_command`` -> the retried verify runs THAT
    command (the mock's shell log records it; the scripted CI rule matches
    only the configured command, so the override passes via the default
    plumbing) -> the override is consumed on success (``verify_command``
    shows it) and the pipeline completes (verify is the last stage)."""
    _drain(stack.client)
    config = stack.put_config(
        CONFIG_NAME, [PLAN_STAGE, GATE1, IMPLEMENT_STAGE, VERIFY_STAGE]
    )
    tid = stack.create_thread()
    stack.start(
        tid,
        "Escalation retry command override",
        config_name=config["name"],
        config=config,
    )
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

        # The rendered card: edit the command, click Retry.
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        page.wait_for_selector("text=Escalated — your call", timeout=20_000)
        cmd = page.locator("#esc-command")
        cmd.wait_for(state="visible", timeout=20_000)
        cmd.fill(OVERRIDE_COMMAND)
        page.get_by_role("button", name="Retry", exact=True).click()

        # The decide() write: the override rides the DECISION item.
        item = _wait_decision_item(stack, tid)
        assert item["order"] == 0, item
        assert item["resume"] == {"action": "continue", "command": OVERRIDE_COMMAND}, item

        # The dispatcher consumes it (continue fits the escalation interrupt).
        _tick()
        assert tid not in _queue_items(stack.client), (
            "the dispatcher never consumed the decision item"
        )

        # The escalation node carries the override into retry_command; the
        # retried verify runs THAT command (the mock records it).
        deadline = time.time() + 120
        ran = False
        while time.time() < deadline:
            shells = stack.mock_state()["shells"].values()
            if any(OVERRIDE_COMMAND in (s.get("command") or "") for s in shells):
                ran = True
                break
            time.sleep(1)
        assert ran, "the retried verify never ran the override command"

        # The override was consumed on success (the evidence shows the
        # resolved command) and the pipeline completed — verify is the last
        # stage, so the thread reaches done.
        state = _wait_status(stack, tid, "done", timeout=120)
        assert state["values"].get("verify_command") == OVERRIDE_COMMAND, state["values"]
    finally:
        _cleanup(stack, tid)