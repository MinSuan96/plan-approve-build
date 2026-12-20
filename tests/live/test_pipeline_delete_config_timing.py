"""LIVE integration tests — the pipeline page's delete-config flow records
``completed_at`` (issue #35's terminal-writer invariant, review fix bd8c9a7).

Deleting a config CANCELS every live thread pinned to it — one of the
dashboard's terminal-status writers OUTSIDE the graph (it writes
``{status: "cancelled"}`` straight to the thread state, bypassing the graph).
The metadata change's invariant: EVERY writer of a terminal status records
WHEN it happened, or the issue's "time taken" silently disappears on that
path. This module proves the fix end to end through the real UI: a draft
thread pinned to the config (no runs — the cancel branch, not the frozen
delete branch) is cancelled WITH a parseable ``completed_at``, the config
and its pin are removed, and the thread's detail page renders the completion
line (the "took" half of the timing cell — without completed_at it would
show "started X ago" forever).

(The FROZEN branch — a thread paused at an interrupt — DELETES the thread
instead of writing a terminal status: nothing to record there; pre-existing
behavior, unchanged by the fix.)

Boot the stack per :mod:`tests.live.conftest` (Postgres 5433, mock OpenCode
4100, Aegra 2097), THEN the dashboard from the checkout under test::

    cd dashboard
    $env:AEGRA_URL="http://127.0.0.1:2097"; $env:DASHBOARD_PASSWORD="<pw>"
    npm run dev -- --port 3123

Run with the live gate open::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run --with playwright pytest tests/live/test_pipeline_delete_config_timing.py -q
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from tests.live.conftest import STACK_URL as STACK, dashboard_gate  # noqa: E402

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

CONFIG_NAME = "it-delete-cancel-timing"
TITLE = "IT delete-config cancel"


@pytest.fixture(scope="module")
def seeded(_client: httpx.Client) -> dict:
    """A DRAFT thread pinned to a dedicated config — the cancel branch's
    subject: no runs at all (the frozen branch needs an interrupted run), a
    non-terminal status (live), and a ``started_at`` for the completed_at
    ordering assertion. The config lives in pipeline/configs, the pin in
    pipeline/pins — the shapes the pipeline page reads. The thread never
    RUNS, so no mock/server wiring is needed. Teardown removes everything
    (thread included — it survives the delete as cancelled)."""
    config = {
        "name": CONFIG_NAME,
        "stages": [
            {"id": "plan", "kind": "plan"},
            {"id": "gate1", "kind": "gate"},
        ],
    }
    c = _client.put(
        f"{STACK}/store/items",
        json={"namespace": ["pipeline", "configs"], "key": CONFIG_NAME, "value": config},
    )
    assert c.status_code < 300, f"config put failed: {c.status_code} {c.text}"
    r = _client.post(
        f"{STACK}/threads",
        json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
    )
    assert r.status_code < 300, f"thread create failed: {r.status_code} {r.text}"
    tid = r.json()["thread_id"]
    started = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(
        timespec="seconds"
    )
    s = _client.post(
        f"{STACK}/threads/{tid}/state",
        json={
            "values": {
                "title": TITLE,
                "issue": f"{TITLE} — seeded for the delete-config probe.",
                "repo": "demo",
                "plan": "",
                "gate": None,
                "feedback": None,
                "round": 0,
                "status": "draft",
                "started_at": started,
            }
        },
    )
    assert s.status_code < 300, f"state write failed: {s.status_code} {s.text}"
    pin = _client.put(
        f"{STACK}/store/items",
        json={
            "namespace": ["pipeline", "pins"],
            "key": tid,
            "value": {"name": CONFIG_NAME, "config": config},
        },
    )
    assert pin.status_code < 300, f"pin put failed: {pin.status_code} {pin.text}"
    yield {"thread_id": tid, "started_at": started}
    # Teardown: the thread (cancelled by the test or still draft), its pin,
    # and the config — best effort (a leaked pin/config would poison later
    # modules' config lists).
    try:
        _client.delete(f"{STACK}/threads/{tid}")
    except Exception:  # noqa: BLE001
        pass
    for ns, key in [(["pipeline", "pins"], tid), (["pipeline", "configs"], CONFIG_NAME)]:
        try:
            _client.delete(f"{STACK}/store/items", json={"namespace": ns, "key": key})
        except Exception:  # noqa: BLE001
            pass


@pytest.fixture(scope="module")
def browser_page(seeded):
    """One logged-in browser page for the module (the shared gate FAILS —
    never skips — when the dashboard setup is missing)."""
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


def test_delete_config_cancels_the_thread_with_completed_at(seeded, browser_page, _client):
    """The delete-config flow (the pipeline page's config deletion) cancels
    the live thread pinned to the config AND records ``completed_at`` — the
    review fix's invariant: every terminal-status writer records when it
    happened. End to end through the real UI: select the config, Delete,
    confirm — then the state carries cancelled + completed_at (>= the seeded
    started_at), the config and the pin are gone, and the thread page
    renders the completion line (the timing cell's "took" half)."""
    page = browser_page
    tid = seeded["thread_id"]

    page.goto(f"{DASHBOARD_URL}/pipeline")
    # The config list: click the config's button to load it into the editor.
    config_btn = page.get_by_role("button", name=CONFIG_NAME, exact=True)
    config_btn.wait_for(timeout=30_000)
    config_btn.click()
    # The editor loaded the config: in topology mode (the default) its name
    # rides the config-name INPUT (the "Editing: X" heading is the JSON
    # mode's) — wait for the input to carry OUR config's name.
    page.wait_for_function(
        """(name) => {
            const el = document.getElementById("config-name");
            return !!el && el.value === name;
        }""",
        arg=CONFIG_NAME,
        timeout=20_000,
    )
    # -> its Delete button appears (not the default, not base -> deletable).
    delete_btn = page.get_by_role("button", name="Delete", exact=True)
    delete_btn.wait_for(timeout=20_000)
    delete_btn.click()

    # The confirmation dialog lists the ONE live thread; confirm the cancel.
    confirm = page.get_by_role("button", name="Delete and cancel 1")
    confirm.wait_for(timeout=20_000)
    confirm.click()

    # The cancel lands in the thread state WITH the terminal metadata...
    deadline = time.monotonic() + 30
    values: dict = {}
    while time.monotonic() < deadline:
        r = _client.get(f"{STACK}/threads/{tid}/state")
        assert r.status_code < 300, r.text
        values = (r.json() or {}).get("values") or {}
        if values.get("status") == "cancelled":
            break
        time.sleep(0.5)
    assert values.get("status") == "cancelled", values.get("status")
    completed = values.get("completed_at")
    assert completed, "the cancel-on-config-delete path did not record completed_at"
    stamp = datetime.fromisoformat(completed)
    assert stamp >= datetime.fromisoformat(seeded["started_at"]), (
        f"completed_at {completed} precedes started_at {seeded['started_at']}"
    )

    # ...the config + the pin are removed (performDelete unpin + deletes the
    # config right after the thread loop — poll, don't race it)...
    deadline = time.monotonic() + 15
    pins, configs = [], []
    while time.monotonic() < deadline:
        pins = _client.post(
            f"{STACK}/store/items/search",
            json={"namespace_prefix": ["pipeline", "pins"], "limit": 500},
        ).json().get("items", [])
        configs = _client.post(
            f"{STACK}/store/items/search",
            json={"namespace_prefix": ["pipeline", "configs"], "limit": 500},
        ).json().get("items", [])
        pin_gone = all(i["key"] != tid for i in pins)
        config_gone = all(i["key"] != CONFIG_NAME for i in configs)
        if pin_gone and config_gone:
            break
        time.sleep(0.5)
    assert all(i["key"] != tid for i in pins), f"the pin survived: {pins}"
    assert all(i["key"] != CONFIG_NAME for i in configs), "the config survived"

    # ...the UI side: the config disappears from the list (the page reloads
    # after the delete)...
    page.reload()
    page.wait_for_selector('section[aria-labelledby="configs-heading"]', timeout=30_000)
    assert (
        page.get_by_role("button", name=CONFIG_NAME, exact=True).count() == 0
    ), "the deleted config is still listed"

    # ...and the thread's detail page renders the completion line: the meta
    # strip's timing cell shows "started" AND "took" (without completed_at
    # the cell would show the started line alone — the regression this fix
    # closes).
    page.goto(f"{DASHBOARD_URL}/issues/{tid}")
    strip = page.locator("div.flex.flex-wrap.items-baseline")
    strip.first.wait_for(timeout=20_000)
    text = strip.first.inner_text()
    assert "started" in text, text
    assert "took" in text, f"the cancelled thread shows no completion line: {text}"