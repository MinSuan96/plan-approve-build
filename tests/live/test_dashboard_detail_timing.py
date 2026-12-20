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
