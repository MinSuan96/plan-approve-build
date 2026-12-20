"""LIVE integration tests — the previous-run cards' FULL-output lazy-load on
the paths the node-output-labels suite's seeded thread cannot reach:

- an AGENT-kind stage's (implement) previous-run entry renders its FULL
  output through the MARKDOWN renderer — the kind-driven renderer switch
  (``AGENT_STAGE_KINDS`` -> ``Markdown``, shell kinds -> a wrapping ``<pre>``)
  proven end to end: the entry's content upgrades to real rendered HTML
  (``div.markdown`` + ``<strong>``), never the raw ``**`` text and never the
  shell-kind ``<pre>``;
- the STALE IN-FLIGHT entry: a rerun in flight keeps the SUPERSEDED output
  in the live field (the server's archive commits when the node RETURNS), so
  the card shows it as the newest "Previous runs" entry ("latest completed
  run") — and expanding it lazy-loads the PLAIN ``<stage_id>`` store key (the
  superseded run's item, the latest-run key not yet overwritten) and shows
  that FULL output directly. The window is REAL, not seeded: the deploy
  stage's command is scripted with the mock's ``delay_secs`` knob, holding
  the stage RUNNING while the browser inspects it; when the delayed command
  lands the node returns, the archive commits, the latest-run key is
  overwritten with the new run's full text, and the unarchived entry gives
  way to the archived one (the poller drops it).
- the entry's TRANSFORMATION (unarchived -> archived) when the rerun
  completes under an expanded entry: the entry shows its OWN view (for the
  legacy run-0 archived entry, its inline preview), never the superseded
  run's loaded full text — the hook resets when the entry's storeKey
  changes under the instance. See
  ``test_stale_entry_after_rerun_completes_shows_its_own_preview``.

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
import re
import threading
import time

import httpx
import pytest

from tests.live.conftest import STACK_URL as STACK, dashboard_gate  # noqa: E402

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

TITLE = "IT previous-run cards"

# --- the agent-kind (Markdown renderer) seed -------------------------------
IMPL_STAGE = {
    "id": "impl",
    "kind": "implement",
    "work": {"model": "anthropic/claude-sonnet-4-5"},
}
IMPL_PREVIEW = "…\nimpl run preview tail (seeded)"
# Markdown FORMATTING on purpose — the entry must render it (strong /
# heading), never show the raw asterisks (the fallback <pre> would).
IMPL_FULL = (
    "# Implement report\n\n"
    "**AGENT KIND FULL MARKER** — the implement stage's full output.\n\n"
    "- first bullet\n- second bullet\n"
)
IMPL_CHARS = 4200

# --- the stale in-flight (unarchived) seed --------------------------------
STALE_DEPLOY_CMD = "deploy-stale-window-demo"
# The superseded run: its output is STILL the live field mid-rerun, and the
# plain ``deploy`` store key still holds its FULL item (the archive + the
# new item only land when the node RETURNS).
STALE_PREVIEW = "…\nSTALE LIVE PREVIEW — superseded run's tail"
STALE_SUPERSEDED_FULL = "SUPERSEDED RUN FULL MARKER\n" * 3
STALE_SUPERSEDED_CHARS = len(STALE_SUPERSEDED_FULL)
# The archived older run (per-run key deploy#1) — loads alongside.
STALE_OLD_RUN_FULL = "OLD RUN #1 FULL MARKER\n" * 2
STALE_OLD_RUN_CHARS = len(STALE_OLD_RUN_FULL)
# The NEW run's output (the delayed command's reply) — lands in the store's
# latest-run key when the node returns.
STALE_NEW_FULL = "NEW RUN FULL MARKER\n" + ("filler line\n" * 200)
# The window: long enough for the page to load, open the panel, expand the
# wrapper + BOTH entries and assert (the issue route is pre-warmed below so
# the next-dev compile cannot eat the window).
STALE_DELAY_SECS = 60


def _chars_re(n: int) -> re.Pattern[str]:
    """Match ``n`` rendered by ``Number.toLocaleString()`` with any grouping
    separator (as the labels suite does)."""
    grouped = f"{n:,}".replace(",", "[,.]")
    return re.compile(grouped)


@pytest.fixture(scope="module")
def agent_seed(_client: httpx.Client) -> dict:
    """One thread pinned to an implement-stage pipeline with a live preview,
    one archived run (``run: 1``) and its FULL store side item in the AGENT
    shape (``command``/``exit`` None — agent stages write no command). The
    thread never runs (status done): the page renders the seeded state.
    Teardown removes everything it created."""
    r = _client.post(
        f"{STACK}/threads",
        json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
    )
    assert r.status_code < 300, f"thread create failed: {r.status_code} {r.text}"
    tid = r.json()["thread_id"]
    created: list[tuple[list[str], str]] = []
    try:
        s = _client.post(
            f"{STACK}/threads/{tid}/state",
            json={
                "values": {
                    "title": TITLE,
                    "issue": f"{TITLE} — agent-kind previous-run seed.",
                    "repo": "demo",
                    "plan": "",
                    "gate": None,
                    "feedback": None,
                    "round": 1,
                    "status": "done",
                    "implement_summary": IMPL_PREVIEW,
                    "stage_history": {
                        "impl": [
                            {
                                "at": "2026-12-01T10:00:00+00:00",
                                "output": "…\nOLDER IMPL PREVIEW",
                                "run": 1,
                                "chars": 3000,
                                "truncated": True,
                            },
                        ]
                    },
                    # The attempt log (issue #35): the archived run-1 entry
                    # joins with it by run number — its summary renders
                    # "run 1 · <started> · took 5m".
                    "node_runs": {
                        "impl": [
                            {
                                "run": 1,
                                "started_at": "2026-12-01T09:55:00+00:00",
                                "completed_at": "2026-12-01T10:00:00+00:00",
                                "duration_s": 300.0,
                                "status": "running",
                            },
                        ]
                    },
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
                    "name": "it-prev-runs-card",
                    "config": {"name": "it-prev-runs-card", "stages": [IMPL_STAGE]},
                },
            },
        )
        assert pin.status_code < 300, f"pin put failed: {pin.status_code} {pin.text}"
        created.append((["pipeline", "pins"], tid))

        o = _client.put(
            f"{STACK}/store/items",
            json={
                "namespace": ["pipeline", "outputs", tid],
                "key": "impl#1",
                "value": {
                    "stage": "impl",
                    "command": None,
                    "exit": None,
                    "output": IMPL_FULL,
                    "truncated": False,
                    "chars": IMPL_CHARS,
                },
            },
        )
        assert o.status_code < 300, f"outputs put failed: {o.status_code} {o.text}"
        created.append((["pipeline", "outputs", tid], "impl#1"))
        yield {"thread_id": tid}
    finally:
        for ns, key in created:
            try:
                _client.delete(
                    f"{STACK}/store/items",
                    json={"namespace": ns, "key": key},
                )
            except Exception:  # noqa: BLE001 - teardown is best effort
                pass
        try:
            _client.delete(f"{STACK}/threads/{tid}")
        except Exception:  # noqa: BLE001
            pass


@pytest.fixture(scope="module")
def browser_page(agent_seed):
    """One logged-in browser page for the module (same pattern as the
    labels suite: the shared gate FAILS — never skips — when the dashboard
    setup is missing)."""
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


def _open_panel(page, stage: str) -> None:
    # A RUNNING stage's panel is AUTO-OPENED by the page (the running-stage
    # effect) — clicking blindly would TOGGLE IT SHUT. Poll the open state
    # and click only while closed; the retry also rides out the race with
    # the auto-open effect firing between the check and the click.
    page.wait_for_selector(f"#panel-{stage} summary", timeout=30_000)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if page.locator(f"#panel-{stage}").evaluate("(el) => el.open"):
            return
        page.click(f"#panel-{stage} > summary")
        page.wait_for_timeout(300)
    pytest.fail(f"panel {stage} never opened")


def _previous_run_entries(page, stage: str):
    """Expand the panel's "Previous runs" wrapper and return its <details>
    entries (in render order) — the labels suite's scoping pattern."""
    wrapper = page.locator(f"#panel-{stage} details", has_text="Previous runs (")
    wrapper.wait_for(state="visible", timeout=20_000)
    wrapper.locator("summary").first.click()  # expand the wrapper
    entries = wrapper.locator("details")
    entries.first.wait_for(state="visible", timeout=5_000)
    return entries


# --------------------------------------------------------------------------
# 1. Agent-kind entry: the FULL output renders as MARKDOWN
# --------------------------------------------------------------------------


def test_agent_kind_entry_renders_full_output_as_markdown(
    browser_page, agent_seed
):
    """The kind-driven renderer switch, end to end: an implement-kind
    previous-run entry lazy-loads its run's store side item and renders the
    FULL output through the MARKDOWN renderer (the shell kinds render a
    wrapping <pre> — proven by the labels suite). The seeded content carries
    markdown FORMATTING: the entry must upgrade to real rendered HTML
    (``div.markdown`` + ``<strong>``), never show the raw ``**`` markers and
    never use the shell-kind ``<pre>``. The metadata line carries the item's
    char count (agent items carry no command/exit)."""
    _open_thread(browser_page, agent_seed["thread_id"])
    _open_panel(browser_page, "impl")
    entries = _previous_run_entries(browser_page, "impl")
    assert entries.count() == 1
    entry = entries.first
    entry.locator("summary").click()
    # The markdown renderer upgrades the entry's content: the pre-hydration
    # plain <pre> fallback becomes div.markdown with REAL html ...
    browser_page.wait_for_function(
        """() => [...document.querySelectorAll("#panel-impl details details")]
               .some(d => d.querySelector(".markdown strong"))""",
        timeout=10_000,
    )
    text = entry.inner_text()
    assert "AGENT KIND FULL MARKER" in text, text
    assert "**" not in text, f"raw markdown markers survived: {text}"
    assert entry.locator(".markdown").count() == 1, text
    # ... NOT the shell-kind full-output <pre> (the kind switch picked
    # Markdown for this agent stage).
    assert entry.locator("pre").count() == 0, text
    # The metadata line: the item's chars (agent items carry no command/exit).
    assert _chars_re(IMPL_CHARS).search(text), text
    assert "exit" not in text, f"agent item has no exit code: {text}"
    # No truncation marker on a current-shape item; the preview is gone.
    assert "(capped at 2MB)" not in text, text
    assert "impl run preview tail" not in text, text


def test_previous_run_entry_joins_node_runs_for_run_number_and_duration(
    browser_page, agent_seed
):
    """Issue #35's Previous-runs join: an archived entry whose ``run`` number
    matches a ``node_runs`` entry renders "run N · <started> · took
    <duration>" — the attempt's OWN timing (its start + how long it took),
    not just the archive's timestamp. Entries with no join (legacy threads,
    capped-out attempts) render their summary as before (pinned by the
    stale-window tests' "latest completed run")."""
    _open_thread(browser_page, agent_seed["thread_id"])
    _open_panel(browser_page, "impl")
    entries = _previous_run_entries(browser_page, "impl")
    assert entries.count() == 1
    summary = entries.first.locator("summary").inner_text()
    assert "run 1" in summary, summary
    assert "took 5m" in summary, summary


# --------------------------------------------------------------------------
# 2. Stale in-flight entry: the PLAIN key's FULL output, in a REAL window
# --------------------------------------------------------------------------


def _begin_stale_window(
    stack, page, delay_secs: int = STALE_DELAY_SECS, extra_values: dict | None = None
):
    """Seed the stale-window thread (a deploy stage with a superseded run),
    warm the issue route, script the deploy command with the mock's
    ``delay_secs`` knob, start the run in a background thread, and wait until
    the run has checkpointed its pending node. Returns
    ``(tid, run_thread, errors, items_ns)`` — the deploy node stays IN FLIGHT
    (the delayed command holds it) for ``delay_secs`` seconds.

    ``extra_values`` merges into the seeded state (e.g. ``attempts`` — the
    rerun then archives the superseded entry with a RUN pointer instead of the
    legacy run-0 shape).

    The route is warmed BEFORE the run: next dev compiles the page on its
    FIRST hit — the compile must not eat the window. The checkpoint wait
    matters too: the page's poller only refreshes while a run is in flight,
    so the page's FIRST fetch must already see the running state (a first
    fetch seeing the seeded quiet state would freeze the poller)."""
    r = stack.client.post(
        f"{STACK}/threads",
        json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
    )
    assert r.status_code < 300, f"thread create failed: {r.status_code} {r.text}"
    tid = r.json()["thread_id"]
    items_ns = ["pipeline", "outputs", tid]
    pins_ns = ["pipeline", "pins"]
    values = {
        "title": f"{TITLE} — stale window",
        "issue": "Stale-window seed: a deploy rerun in flight.",
        "repo": "demo",
        "target_branch": "main",
        "plan": "",
        "gate": None,
        "feedback": None,
        "round": 1,
        # Non-terminal enough for the warm-up render; the run's input flips
        # the status as it starts.
        "status": "done",
        "deploy_command": STALE_DEPLOY_CMD,
        "deploy_output": STALE_PREVIEW,
        "stage_history": {
            "deploy": [
                {
                    "at": "2026-12-01T10:00:00+00:00",
                    "output": "…\nOLD RUN PREVIEW",
                    "run": 1,
                    "chars": 9000,
                    "truncated": True,
                },
            ]
        },
        "timeline": [],
    }
    if extra_values:
        values.update(extra_values)
    s = stack.client.post(
        f"{STACK}/threads/{tid}/state",
        json={"values": values},
    )
    assert s.status_code < 300, f"state write failed: {s.status_code} {s.text}"
    config = {
        "name": "it-stale-window",
        "stages": [
            {
                "id": "deploy",
                "kind": "deploy",
                "work": {"command": STALE_DEPLOY_CMD, "server": "testing"},
            }
        ],
    }
    pin = stack.client.put(
        f"{STACK}/store/items",
        json={
            "namespace": pins_ns,
            "key": tid,
            "value": {"name": config["name"], "config": config},
        },
    )
    assert pin.status_code < 300, f"pin put failed: {pin.status_code} {pin.text}"
    outputs = [
        # The superseded run's item — what the plain key holds mid-rerun
        # and what the unarchived entry must lazy-load.
        ("deploy", {
            "stage": "deploy", "command": STALE_DEPLOY_CMD, "exit": 0,
            "output": STALE_SUPERSEDED_FULL, "truncated": False,
            "chars": STALE_SUPERSEDED_CHARS,
        }),
        # The archived older run's per-run item.
        ("deploy#1", {
            "stage": "deploy", "command": STALE_DEPLOY_CMD, "exit": 0,
            "output": STALE_OLD_RUN_FULL, "truncated": False,
            "chars": STALE_OLD_RUN_CHARS,
        }),
    ]
    for key, value in outputs:
        o = stack.client.put(
            f"{STACK}/store/items",
            json={"namespace": items_ns, "key": key, "value": value},
        )
        assert o.status_code < 300, f"outputs put failed: {o.status_code} {o.text}"

    _open_thread(page, tid, stage="deploy")

    # Hold the deploy stage RUNNING: the scripted command delays its reply
    # (the session-shell POST blocks for the window).
    stack.mock_shell_script([
        {
            "command_contains": STALE_DEPLOY_CMD,
            "exit": 0,
            "output": STALE_NEW_FULL,
            "delay_secs": delay_secs,
        }
    ])
    errors: list[BaseException] = []

    def _run() -> None:
        try:
            stack.start(
                tid,
                f"{TITLE} — stale window",
                config_name=config["name"],
                config=config,
            )
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)

    run_thread = threading.Thread(target=_run, daemon=True)
    run_thread.start()

    # Wait until the run has CHECKPOINTED (``next`` names the deploy node)
    # before the page's first fetch (see the docstring).
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        st = stack.client.get(f"{STACK}/threads/{tid}/state").json()
        if st.get("next"):
            break
        time.sleep(0.5)
    else:
        pytest.fail("the run never checkpointed a pending node")
    return tid, run_thread, errors, items_ns


def _end_stale_window(stack, tid, items_ns) -> None:
    """Best-effort teardown of the stale-window thread + its store items."""
    for ns, key in [
        (["pipeline", "pins"], tid),
        (items_ns, "deploy"),
        (items_ns, "deploy#1"),
        (items_ns, "deploy#2"),
    ]:
        try:
            stack.client.delete(
                f"{STACK}/store/items",
                json={"namespace": ns, "key": key},
            )
        except Exception:  # noqa: BLE001 - teardown is best effort
            pass
    try:
        stack.client.delete(f"{STACK}/threads/{tid}")
    except Exception:  # noqa: BLE001
        pass


def test_stale_inflight_entry_loads_plain_key_full_output(stack, browser_page):
    """THE stale-window contract, on a REAL in-flight rerun: while the deploy
    node runs (its command delayed via the mock's ``delay_secs``), the
    superseded output is STILL the live field and the card shows it as the
    newest "Previous runs" entry ("latest completed run"). Expanding it
    lazy-loads the PLAIN ``<stage_id>`` store key — the superseded run's item
    (the latest-run key is not overwritten until the node RETURNS) — and shows
    that FULL output directly (command/chars/exit metadata; the preview gone;
    no cap marker). The archived run-1 entry loads its own per-run item
    alongside. When the delayed command lands, the node returns: the archive
    commits, the latest-run key holds the NEW run's full text (uncapped
    shape), and the poller drops the unarchived entry.

    The entry's TRANSFORMATION under an expanded entry is pinned separately
    below (it shows its OWN view, never the superseded run's loaded text)."""
    tid, run_thread, errors, items_ns = _begin_stale_window(stack, browser_page)
    try:
        # --- THE WINDOW: the superseded run is the newest previous run ---
        browser_page.reload()
        _open_panel(browser_page, "deploy")
        entries = _previous_run_entries(browser_page, "deploy")
        entries.nth(1).wait_for(state="visible", timeout=10_000)
        assert entries.count() == 2, "expected [run-1 entry, unarchived entry]"
        # The unarchived entry's summary: "latest completed run" (no
        # timestamp — the live field's output, not archived yet).
        assert (
            entries.nth(1).locator("summary").inner_text().strip()
            == "latest completed run"
        )
        entry = entries.nth(1)
        entry.locator("summary").click()
        # The PLAIN key's FULL output renders directly ...
        browser_page.wait_for_function(
            """() => [...document.querySelectorAll("#panel-deploy pre")]
                   .some(p => p.textContent.includes("SUPERSEDED RUN FULL MARKER"))""",
            timeout=15_000,
        )
        text = entry.inner_text()
        assert STALE_DEPLOY_CMD in text, f"metadata lost the command: {text}"
        assert _chars_re(STALE_SUPERSEDED_CHARS).search(text), text
        assert "exit 0" in text, text
        assert "(capped at 2MB)" not in text, text
        # ... and the stale preview is gone once the full text loads.
        assert "STALE LIVE PREVIEW" not in text, text
        # The archived run-1 entry loads ITS per-run item alongside.
        entries.nth(0).locator("summary").click()
        browser_page.wait_for_function(
            """() => [...document.querySelectorAll("#panel-deploy pre")]
                   .some(p => p.textContent.includes("OLD RUN #1 FULL MARKER"))""",
            timeout=15_000,
        )
        assert _chars_re(STALE_OLD_RUN_CHARS).search(entries.nth(0).inner_text())

        # --- THE WINDOW CLOSES: the delayed command lands, the node RETURNS
        # — the archive commits and the latest-run key is overwritten. ---
        run_thread.join(timeout=180)
        assert not run_thread.is_alive(), "the run never finished"
        assert not errors, f"the run failed: {errors!r}"
        values = stack.values(tid)
        assert values["status"] == "done", values.get("status")
        items = {i["key"]: i["value"] for i in stack.store_search(items_ns)}
        item = items["deploy"]
        assert item["output"] == STALE_NEW_FULL, (
            "the latest-run key does not hold the NEW run's full text"
        )
        assert item["truncated"] is False
        assert item["chars"] == len(STALE_NEW_FULL)
        # The page's poller drops the unarchived entry once the run is over
        # (the archived entry replaces it in the list).
        browser_page.wait_for_function(
            """() => !document.querySelector("#panel-deploy")
                       ?.textContent.includes("latest completed run")""",
            timeout=20_000,
        )
    finally:
        _end_stale_window(stack, tid, items_ns)


def test_stale_entry_after_rerun_completes_shows_its_own_preview(
    stack, browser_page
):
    """The entry's TRANSFORMATION under an expanded entry: expand the
    unarchived entry during the window (it loads the PLAIN key's FULL text),
    let the rerun complete (the entry transforms into the archived run-0
    entry), and assert the transformed entry shows its OWN view — the
    archived inline preview — and NOT the superseded run's loaded full text.

    REGRESSION (stale-window interaction): ``PreviousRunEntry`` is keyed by
    index, so the component instance — and ``useFullOutput``'s state —
    survives the transformation; the hook now RESETS when the requested
    storeKey changes under the instance (and the entry's load effect refetches
    under the new key when it has one), so the superseded item can never
    render under the transformed entry."""
    tid, run_thread, errors, items_ns = _begin_stale_window(
        stack, browser_page, delay_secs=40
    )
    try:
        browser_page.reload()
        _open_panel(browser_page, "deploy")
        entries = _previous_run_entries(browser_page, "deploy")
        entries.nth(1).wait_for(state="visible", timeout=10_000)
        # Expand the unarchived entry during the window — it loads the plain
        # key's FULL text (the state the transformation then inherits).
        entries.nth(1).locator("summary").click()
        browser_page.wait_for_function(
            """() => [...document.querySelectorAll("#panel-deploy pre")]
                   .some(p => p.textContent.includes("SUPERSEDED RUN FULL MARKER"))""",
            timeout=15_000,
        )
        # Let the window close: the delayed command lands, the node RETURNS,
        # the archive commits, the entry transforms into the archived one.
        run_thread.join(timeout=180)
        assert not run_thread.is_alive(), "the run never finished"
        assert not errors, f"the run failed: {errors!r}"
        # The poller reflects the new state: the unarchived summary is gone.
        browser_page.wait_for_function(
            """() => !document.querySelector("#panel-deploy")
                       ?.textContent.includes("latest completed run")""",
            timeout=20_000,
        )
        # The transformed entry (index 1 — now the LEGACY run-0 archived
        # entry) must show its OWN view: the archived inline preview, NEVER
        # the superseded run's loaded full text.
        text = entries.nth(1).inner_text()
        assert "SUPERSEDED RUN FULL MARKER" not in text, (
            "the transformed entry still shows the superseded run's loaded "
            f"full text: {text}"
        )
        assert "STALE LIVE PREVIEW" in text, (
            f"the transformed entry lost its own preview: {text}"
        )
    finally:
        _end_stale_window(stack, tid, items_ns)


def test_stale_entry_transform_autoloads_its_own_run_item(stack, browser_page):
    """The PRODUCTION-relevant transformation: with attempts tracked, the
    superseded in-flight entry becomes an archived entry carrying a RUN
    pointer (run=1 -> store key ``deploy#1``), not the legacy run-0 shape.
    The transformed entry is STILL OPEN, so the hook's reset on the storeKey
    change (``deploy`` -> ``deploy#1``) must be followed by its load effect
    refetching under the NEW key — the entry auto-loads its OWN run's full
    item (``deploy#1``), never the superseded run's loaded text.

    Complements the run-0 test above (which covers the reset landing on the
    preview): this is the fix's headline behaviour — a transformed OPEN entry
    with a run pointer shows its own full output right away, with no manual
    re-expand."""
    tid, run_thread, errors, items_ns = _begin_stale_window(
        stack, browser_page, delay_secs=40, extra_values={"attempts": {"deploy": 1}}
    )
    try:
        browser_page.reload()
        _open_panel(browser_page, "deploy")
        entries = _previous_run_entries(browser_page, "deploy")
        entries.nth(1).wait_for(state="visible", timeout=10_000)
        # Expand the unarchived entry during the window — it loads the plain
        # key's FULL text (the state the transformation then inherits).
        entries.nth(1).locator("summary").click()
        browser_page.wait_for_function(
            """() => [...document.querySelectorAll("#panel-deploy pre")]
                   .some(p => p.textContent.includes("SUPERSEDED RUN FULL MARKER"))""",
            timeout=15_000,
        )
        # Close the window: the node RETURNS, the archive commits the superseded
        # output as a run-1 entry, the entry transforms under the open instance.
        run_thread.join(timeout=180)
        assert not run_thread.is_alive(), "the run never finished"
        assert not errors, f"the run failed: {errors!r}"
        # The transformed entry (index 1 — now archived, run=1) AUTO-LOADS its
        # own run's item (deploy#1) under the new key — the superseded run's
        # loaded text is gone and its own full text renders instead.
        browser_page.wait_for_function(
            """() => [...document.querySelectorAll("#panel-deploy pre")]
                   .some(p => p.textContent.includes("OLD RUN #1 FULL MARKER"))""",
            timeout=20_000,
        )
        text = entries.nth(1).inner_text()
        assert "OLD RUN #1 FULL MARKER" in text, (
            f"the transformed entry did not auto-load its own run item: {text}"
        )
        assert "SUPERSEDED RUN FULL MARKER" not in text, (
            "the transformed entry still shows the superseded run's loaded "
            f"full text: {text}"
        )
        assert _chars_re(STALE_OLD_RUN_CHARS).search(text), text
    finally:
        _end_stale_window(stack, tid, items_ns)
