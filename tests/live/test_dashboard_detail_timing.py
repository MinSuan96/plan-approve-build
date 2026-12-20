"""LIVE integration tests — issue #35's detail-page timing UI: the header
meta strip (created / started / took / branch / model), the node cards'
"started" (running, from the live store marker) and "took" (completed, from
the checkpointed ``node_runs``), and the marker's lifecycle on a REAL run.

What only a RUNNING system proves (the unit suite cannot see any of this):

- the meta strip renders the seeded timing metadata end to end (started +
  took 42m, branch with base -> target, the model the stage ACTUALLY ran
  on, and the thread's created_at from the thread row's own GET);
- a completed node's card carries "attempt N · took <duration>" from the
  ``node_runs`` join;
- THE MARKER LIFECYCLE on a real run: the timing wrapper writes
  ``pipeline/nodes/<thread_id>/<stage_id>`` when the node ENTERS (the page's
  running card renders "started <RelativeTime>" from it — the checkpointed
  state only commits when the node RETURNS), and deletes it when the node
  returns; the completed attempt lands in ``node_runs`` with its duration
  and the pipeline's ``completed_at`` (the done node) closes the run.
- the Run activity rows render each event's timestamp (the timeline
  component's issue-#35 change — the data was always checkpointed, never
  shown);
- the dashboard's OWN terminal writer (``closeIssueDirectly`` — the
  stranded-thread fallback) records ``completed_at`` like the graph's
  terminal branches: a stranded escalation cancel through the real UI.

Boot the stack per :mod:`tests.live.conftest` (Postgres 5433, mock OpenCode
4100, Aegra 2097), THEN the dashboard from the checkout under test::

    cd dashboard
    $env:AEGRA_URL="http://127.0.0.1:2097"; $env:DASHBOARD_PASSWORD="<pw>"
    npm run dev -- --port 3123

Run with the live gate open::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run --with playwright pytest tests/live -q
"""

from __future__ import annotations

import os
import threading
import time

import httpx
import pytest

from tests.live.conftest import STACK_URL as STACK, dashboard_gate  # noqa: E402

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

TITLE = "IT detail timing"
STARTED_AT = "2026-01-01T00:00:00+00:00"
COMPLETED_AT = "2026-01-01T00:42:00+00:00"  # took 42m
RUN_MODEL = "anthropic/claude-sonnet-4-5"

# --- the running-node seed --------------------------------------------------
RUN_CMD = "detail-timing-running-demo"
# The window: long enough for the page to load and assert the running card
# (the route is pre-warmed below so the next-dev compile cannot eat it).
RUN_DELAY_SECS = 45


@pytest.fixture(scope="module")
def seeded(_client: httpx.Client) -> dict:
    """A COMPLETED thread with the full timing metadata seeded (status done,
    started/completed, branch selections, one completed implement attempt
    with its duration + resolved model). The thread never runs — the page
    renders the seeded state. Teardown removes it + its pin."""
    r = _client.post(
        f"{STACK}/threads",
        json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
    )
    assert r.status_code < 300, f"thread create failed: {r.status_code} {r.text}"
    tid = r.json()["thread_id"]
    try:
        s = _client.post(
            f"{STACK}/threads/{tid}/state",
            json={
                "values": {
                    "title": TITLE,
                    "issue": f"{TITLE} — seeded for the detail-timing suite.",
                    "repo": "demo",
                    "plan": "",
                    "gate": None,
                    "feedback": None,
                    "round": 1,
                    "status": "done",
                    "started_at": STARTED_AT,
                    "completed_at": COMPLETED_AT,
                    "config_name": "it-detail-timing",
                    "branch": "issue/detail-timing-1",
                    "base_branch": "main",
                    "target_branch": "main",
                    "implement_summary": "…\nseeded implement summary",
                    "attempts": {"impl": 1},
                    "node_runs": {
                        "impl": [
                            {
                                "run": 1,
                                "started_at": "2026-01-01T00:00:05+00:00",
                                "completed_at": "2026-01-01T00:05:05+00:00",
                                "duration_s": 300.0,
                                "status": "running",
                                "model": RUN_MODEL,
                            },
                        ]
                    },
                    "stage_models": {"impl": {"model": RUN_MODEL, "at": "2026-01-01T00:00:05+00:00"}},
                    "timeline": [],
                }
            },
        )
        assert s.status_code < 300, f"state write failed: {s.status_code} {s.text}"
        pin = _client.put(
            f"{STACK}/store/items",
            json={
                "namespace": ["pipeline", "pins"],
                "key": tid,
                "value": {
                    "name": "it-detail-timing",
                    "config": {
                        "name": "it-detail-timing",
                        "stages": [
                            {
                                "id": "impl",
                                "kind": "implement",
                                "work": {"model": RUN_MODEL},
                            }
                        ],
                    },
                },
            },
        )
        assert pin.status_code < 300, f"pin put failed: {pin.status_code} {pin.text}"
        yield {"thread_id": tid}
    finally:
        try:
            _client.delete(
                f"{STACK}/store/items",
                json={"namespace": ["pipeline", "pins"], "key": tid},
            )
        except Exception:  # noqa: BLE001 - teardown is best effort
            pass
        try:
            _client.delete(f"{STACK}/threads/{tid}")
        except Exception:  # noqa: BLE001
            pass


@pytest.fixture(scope="module")
def browser_page(seeded):
    """One logged-in browser page for the module (same pattern as the
    previous-runs suite: the shared gate FAILS — never skips — when the
    dashboard setup is missing)."""
    pw = dashboard_gate(DASHBOARD_URL, DASHBOARD_PASSWORD)

    driver = pw.sync_playwright().start()
    browser = driver.chromium.launch(headless=True)
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()
    page.set_default_timeout(15_000)
    page.goto(f"{DASHBOARD_URL}/login")
    page.fill("#password", DASHBOARD_PASSWORD)
    page.click('button[type=submit]')
    try:
        page.wait_for_url("**/issues", timeout=20_000)
    except Exception as exc:  # noqa: BLE001
        browser.close()
        driver.stop()
        pytest.fail(f"dashboard login failed at {DASHBOARD_URL}: {exc}")
    yield page
    ctx.close()
    browser.close()
    driver.stop()


def _open_thread(page, tid: str, stage: str = "impl") -> None:
    page.goto(f"{DASHBOARD_URL}/issues/{tid}")
    page.wait_for_selector(f"#panel-{stage} summary", timeout=30_000)


# --------------------------------------------------------------------------
# 1. The header meta strip + the completed node card (seeded thread)
# --------------------------------------------------------------------------


def test_header_meta_strip_shows_timing_branch_and_model(browser_page, seeded):
    """The meta strip under the title: created (the thread row's own GET),
    started + took (the RunTiming cell), the branch with its base -> target
    selections, and the model the stage ACTUALLY ran on (stage_models)."""
    _open_thread(browser_page, seeded["thread_id"])
    page = browser_page
    # created lands after the thread GET resolves.
    page.wait_for_selector("text=created", timeout=20_000)
    strip = page.locator("div.flex.flex-wrap.items-baseline")
    text = strip.first.inner_text()
    assert "started" in text, text
    assert "took 42m" in text, text
    assert "branch:" in text, text
    assert "issue/detail-timing-1" in text, text
    assert "(main → main)" in text, text
    assert "model:" in text, text
    assert RUN_MODEL in text, text


def test_completed_node_card_shows_took_from_node_runs(browser_page, seeded):
    """The completed node's card: "attempt 1 · took 5m" — the duration from
    the newest closed node_runs entry (the join the node card renders)."""
    _open_thread(browser_page, seeded["thread_id"], stage="impl")
    summary = browser_page.locator("#panel-impl > summary").inner_text()
    assert "attempt 1" in summary, summary
    assert "took 5m" in summary, summary


# --------------------------------------------------------------------------
# 2. The running node: the live marker's lifecycle on a REAL run
# --------------------------------------------------------------------------


def test_running_node_shows_started_and_the_marker_lifecycle(stack, browser_page):
    """THE live-marker contract, end to end on a real run: the timing wrapper
    writes ``pipeline/nodes/<thread_id>/<stage_id>`` when the deploy node
    ENTERS — the page's running card renders "started <RelativeTime>" from
    it (the checkpointed state only commits when the node RETURNS) — and
    deletes it when the node returns. The completed attempt lands in
    ``node_runs`` with its duration; the done node's ``completed_at`` closes
    the run."""
    r = stack.client.post(
        f"{STACK}/threads",
        json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
    )
    assert r.status_code < 300, f"thread create failed: {r.status_code} {r.text}"
    tid = r.json()["thread_id"]
    pins_ns = ["pipeline", "pins"]
    nodes_ns = ["pipeline", "nodes", tid]
    try:
        s = stack.client.post(
            f"{STACK}/threads/{tid}/state",
            json={
                "values": {
                    "title": f"{TITLE} — running",
                    "issue": "Running-window seed: a deploy stage in flight.",
                    "repo": "demo",
                    "target_branch": "main",
                    "plan": "",
                    "gate": None,
                    "feedback": None,
                    "round": 1,
                    "status": "done",
                    "timeline": [],
                }
            },
        )
        assert s.status_code < 300, f"state write failed: {s.status_code} {s.text}"
        config = {
            "name": "it-detail-timing-running",
            "stages": [
                {
                    "id": "deploy",
                    "kind": "deploy",
                    "work": {"command": RUN_CMD, "server": "testing"},
                }
            ],
        }
        pin = stack.client.put(
            f"{STACK}/store/items",
            json={"namespace": pins_ns, "key": tid, "value": {"name": config["name"], "config": config}},
        )
        assert pin.status_code < 300, f"pin put failed: {pin.status_code} {pin.text}"

        page = browser_page
        # Pre-warm the route: next dev compiles the page on its FIRST hit —
        # the compile must not eat the window.
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        page.wait_for_selector("#panel-deploy summary", timeout=30_000)

        # Hold the deploy stage RUNNING: the scripted command delays its
        # reply (the session-shell POST blocks for the window).
        stack.mock_shell_script([
            {"command_contains": RUN_CMD, "exit": 0, "output": "deployed ok", "delay_secs": RUN_DELAY_SECS}
        ])
        errors: list[BaseException] = []

        def _run() -> None:
            try:
                stack.start(
                    tid,
                    f"{TITLE} — running",
                    config_name=config["name"],
                    config=config,
                )
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)

        run_thread = threading.Thread(target=_run, daemon=True)
        run_thread.start()

        # Wait until the run has CHECKPOINTED (``next`` names the deploy
        # node) — the page's poller only refreshes while a run is in flight,
        # so the page's first fetch must already see the running state.
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            st = stack.client.get(f"{STACK}/threads/{tid}/state").json()
            if st.get("next"):
                break
            time.sleep(0.5)
        else:
            pytest.fail("the run never checkpointed a pending node")

        # --- THE WINDOW: the marker is on file, the page shows "started" ---
        deadline = time.monotonic() + 15
        marker = None
        while time.monotonic() < deadline:
            items = stack.store_search(nodes_ns)
            found = [i for i in items if i["key"] == "deploy"]
            if found:
                marker = found[0]["value"]
                break
            time.sleep(0.5)
        assert marker is not None, "the running node's live marker never landed"
        assert marker["run"] == 1
        assert marker["started_at"]

        page.reload()
        page.wait_for_selector("#panel-deploy summary", timeout=30_000)
        summary = page.locator("#panel-deploy > summary")
        page.wait_for_function(
            """() => document.querySelector("#panel-deploy > summary")
                       ?.textContent.includes("started") ?? false""",
            timeout=20_000,
        )
        assert "running" in summary.inner_text(), summary.inner_text()
        assert "started" in summary.inner_text(), summary.inner_text()

        # --- THE WINDOW CLOSES: the node RETURNS — the marker is consumed,
        # the attempt lands in node_runs, the done node closes the run. ---
        run_thread.join(timeout=180)
        assert not run_thread.is_alive(), "the run never finished"
        assert not errors, f"the run failed: {errors!r}"
        values = stack.values(tid)
        assert values["status"] == "done", values.get("status")
        assert values["completed_at"], "the done node did not record completed_at"
        deploy_runs = (values.get("node_runs") or {}).get("deploy") or []
        assert len(deploy_runs) == 1, deploy_runs
        assert deploy_runs[0]["run"] == 1
        assert deploy_runs[0]["completed_at"]
        assert isinstance(deploy_runs[0]["duration_s"], (int, float))
        assert deploy_runs[0]["duration_s"] >= 0
        # The marker is gone (deleted on return).
        remaining = [i for i in stack.store_search(nodes_ns) if i["key"] == "deploy"]
        assert remaining == [], f"the marker survived the node's return: {remaining}"
    finally:
        stack.mock_shell_script([])
        for ns, key in [(pins_ns, tid)] + [(nodes_ns, "deploy")]:
            try:
                stack.client.delete(
                    f"{STACK}/store/items", json={"namespace": ns, "key": key}
                )
            except Exception:  # noqa: BLE001 - teardown is best effort
                pass
        try:
            stack.client.delete(f"{STACK}/threads/{tid}")
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------
# 3. Mobile: the new header meta strip stays phone-safe (AGENTS.md rule)
# --------------------------------------------------------------------------


def test_detail_page_meta_strip_mobile_no_hscroll(browser_page, seeded):
    """The header meta strip (issue #35: created / started / took / branch /
    model) is NEW UI on the detail page — at 360 px the page must keep NO
    horizontal scroll (the dashboard's AGENTS.md mobile rule): the strip's
    items wrap (flex-wrap), the branch span truncates. The seeded thread
    carries the worst case (timing + branch selections + a long model
    string)."""
    page = browser_page
    page.set_viewport_size({"width": 360, "height": 844})
    try:
        _open_thread(page, seeded["thread_id"])
        # created lands after the thread GET resolves (the strip is rendered).
        page.wait_for_selector("text=created", timeout=20_000)
        scroll = page.evaluate(
            "() => ({w: document.documentElement.scrollWidth, "
            "c: document.documentElement.clientWidth})"
        )
        assert scroll["w"] <= scroll["c"] + 1, (
            f"horizontal page scroll at 360px with the meta strip: {scroll}"
        )
    finally:
        page.set_viewport_size({"width": 1280, "height": 800})


# --------------------------------------------------------------------------
# 4. Run activity: the event timestamps (the timeline component's change)
# --------------------------------------------------------------------------


def test_timeline_rows_render_event_timestamps(_client, browser_page):
    """Issue #35's Run activity change: each timeline event's ``at`` renders
    as a relative time (the absolute instant in the hover title) — the data
    was always checkpointed, the component just never showed it. An event
    WITHOUT ``at`` renders no timestamp (the conditional branch)."""
    ev1 = "2026-01-01T00:00:00+00:00"
    ev2 = "2026-01-01T00:05:00+00:00"
    r = _client.post(
        f"{STACK}/threads",
        json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
    )
    assert r.status_code < 300, f"thread create failed: {r.status_code} {r.text}"
    tid = r.json()["thread_id"]
    try:
        s = _client.post(
            f"{STACK}/threads/{tid}/state",
            json={
                "values": {
                    "title": f"{TITLE} — timeline",
                    "issue": "Seeded for the Run activity timestamp probe.",
                    "repo": "demo",
                    "plan": "",
                    "gate": None,
                    "feedback": None,
                    "round": 1,
                    "status": "done",
                    "timeline": [
                        {"node": "plan", "at": ev1, "delta": {"status": "awaiting_gate"}},
                        {
                            "node": "gate1",
                            "at": ev2,
                            "delta": {"gate": {"action": "approve", "note": None}},
                        },
                        {"node": "done", "delta": {"status": "done"}},
                    ],
                }
            },
        )
        assert s.status_code < 300, f"state write failed: {s.status_code} {s.text}"

        page = browser_page
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        page.locator('h3:text-is("Run activity")').wait_for(timeout=20_000)
        rows = page.locator('h3:text-is("Run activity") + ol > li')
        rows.first.wait_for(timeout=20_000)
        assert rows.count() == 3, f"expected the 3 seeded events, got {rows.count()}"
        # The events carrying ``at`` render their instant as a <time> element
        # (RelativeTime's hydration-safe rendering — the exact dateTime is
        # the assertion, not the relative string).
        for iso in (ev1, ev2):
            stamps = page.locator(
                f'h3:text-is("Run activity") + ol time[datetime="{iso}"]'
            )
            assert stamps.count() == 1, f"no timestamp rendered for {iso}"
        # The event WITHOUT ``at`` renders no timestamp (the conditional).
        no_at = rows.filter(has_text="done")
        assert no_at.count() == 1, f"the ``at``-less event row missing: {no_at.count()}"
        assert no_at.locator("time").count() == 0, "the ``at``-less event rendered a timestamp"
    finally:
        try:
            _client.delete(f"{STACK}/threads/{tid}")
        except Exception:  # noqa: BLE001 - teardown is best effort
            pass


# --------------------------------------------------------------------------
# 5. The dashboard's OWN terminal writer: closeIssueDirectly's completed_at
# --------------------------------------------------------------------------


def test_close_issue_directly_records_completed_at(stack, browser_page):
    """The stranded-thread fallback (the dashboard's closeIssueDirectly —
    the ONE terminal-status writer outside the graph) must record
    ``completed_at`` like the graph's terminal branches, or the issue's
    "time taken" silently disappears on that path.

    End to end through the real UI: run to a gate pause, escalate to the
    escalation decision point, fail a resume (the node raises on the invalid
    action — the platform then STRANDS the thread: Aegra refuses every
    subsequent resume while the checkpoint still carries the interrupt),
    then click Cancel issue on the stranded escalation card. The resume
    comes back 400 "cannot resume", the stranded handler closes the issue
    directly — and the state must carry status=cancelled + a parseable
    completed_at."""
    config_name = "it-detail-timing-stranded"
    config = {
        "name": config_name,
        "stages": [
            {"id": "plan", "kind": "plan"},
            {"id": "gate1", "kind": "gate"},
        ],
    }
    r = stack.client.post(
        f"{STACK}/threads",
        json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
    )
    assert r.status_code < 300, f"thread create failed: {r.status_code} {r.text}"
    tid = r.json()["thread_id"]
    page = browser_page
    try:
        pin = stack.client.put(
            f"{STACK}/store/items",
            json={
                "namespace": ["pipeline", "pins"],
                "key": tid,
                "value": {"name": config_name, "config": config},
            },
        )
        assert pin.status_code < 300, f"pin put failed: {pin.status_code} {pin.text}"

        stack.start(
            tid,
            "Stranded-cancel seed.",
            title=f"{TITLE} — stranded",
            config_name=config_name,
            config=config,
        )
        assert stack.interrupt_kind(tid) == "gate1"
        # The Aegra factory resolved the pin: the REAL run records the
        # config's name in the state (the durable display identity, issue
        # #35) — the factory -> compile -> wrapper -> state chain.
        assert stack.values(tid).get("config_name") == config_name
        # Escalate -> the escalation decision point interrupts.
        stack.resume(tid, {"action": "escalate"})
        assert stack.interrupt_kind(tid) == "escalation"

        # A failed resume: the node raises on the invalid action. The
        # platform strands the thread (the documented pattern: Aegra refuses
        # every subsequent resume while the checkpoint keeps the interrupt).
        def _resume(action: str) -> httpx.Response:
            return stack.client.post(
                f"{STACK}/threads/{tid}/runs/wait",
                json={"assistant_id": "pipeline", "command": {"resume": {"action": action}}},
                timeout=120,
            )

        bad = _resume("bogus")
        assert bad.status_code >= 400 or "__error__" in bad.text, (
            f"the invalid action must fail loudly: {bad.status_code} {bad.text[:300]!r}"
        )
        # The stranding probe — ANOTHER invalid action: on a healthy platform
        # the node raises again (no mutation); on a stranded one the platform
        # refuses BEFORE the node runs (400 "cannot resume"). The probe can
        # never cancel the thread.
        probe = _resume("bogus")
        assert probe.status_code == 400 and "cannot resume" in probe.text.lower(), (
            "the thread must be stranded after the failed resume: "
            f"{probe.status_code} {probe.text[:200]!r}"
        )

        # --- THE UI: the stranded escalation card -> Cancel issue ----------
        page.goto(f"{DASHBOARD_URL}/issues/{tid}")
        cancel_btn = page.get_by_role("button", name="Cancel issue")
        cancel_btn.wait_for(timeout=30_000)
        cancel_btn.click()
        confirm = page.get_by_role("button", name="Yes, cancel")
        confirm.wait_for(timeout=10_000)
        confirm.click()

        # The close lands (the page refreshes into the cancelled state)...
        page.wait_for_selector("text=the pipeline is closed", timeout=30_000)
        # ...and the state carries the terminal metadata like the graph's
        # terminal branches do.
        deadline = time.monotonic() + 20
        values: dict = {}
        while time.monotonic() < deadline:
            values = stack.values(tid)
            if values.get("status") == "cancelled":
                break
            time.sleep(0.5)
        assert values.get("status") == "cancelled", values.get("status")
        completed = values.get("completed_at")
        assert completed, "closeIssueDirectly did not record completed_at"
        from datetime import datetime

        stamp = datetime.fromisoformat(completed)
        started = values.get("started_at")
        assert started, "the run never recorded started_at"
        assert stamp >= datetime.fromisoformat(started), (
            f"completed_at {completed} precedes started_at {started}"
        )
        assert values.get("escalation_choice") == "cancel"
    finally:
        try:
            stack.client.delete(
                f"{STACK}/store/items",
                json={"namespace": ["pipeline", "pins"], "key": tid},
            )
        except Exception:  # noqa: BLE001 - teardown is best effort
            pass
        # Cancel any live/interrupted run first (a run can block the delete).
        try:
            rr = stack.client.get(f"{STACK}/threads/{tid}/runs")
            if rr.status_code < 300:
                for run in rr.json():
                    stack.client.post(
                        f"{STACK}/threads/{tid}/runs/{run['run_id']}/cancel"
                    )
        except Exception:  # noqa: BLE001 - teardown is best effort
            pass
        try:
            stack.client.delete(f"{STACK}/threads/{tid}")
        except Exception:  # noqa: BLE001
            pass
