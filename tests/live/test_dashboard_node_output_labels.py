"""LIVE integration tests — issue: "remove the redundant output labels and
the duplicated command in the verify/deploy node panels".

What only a RUNNING system proves (CI's unit suite cannot see any of this):
on a real issue page, with real verify/deploy output in the thread state and
real full-output side items in the store —

- the deploy panel shows the ``$ docker compose up -d --build`` command line
  EXACTLY once and NO "Deploy output (truncated — last 2,000 chars):" label;
- the verify panel shows its ``$ <command>`` line exactly once and NO
  "Latest CI output (truncated — last 2,000 chars):" label;
- the removed truncation hint ("truncated — last 2,000 chars") is gone
  page-wide;
- the "Show full output" toggle STILL lazy-loads the full output from the
  store on first expand, and after collapsing its summary keeps the
  ``N chars, exit N`` metadata but NO LONGER repeats the command
  (regression: the command beside "Show full output" was the issue);
- the "Previous runs" → "Full output" disclosure INTENTIONALLY keeps the
  command (it appears nowhere else in that context) — pinned so a future
  cleanup does not silently strip it;
- the mobile layout (AGENTS.md: ~360 px) keeps no horizontal page scroll and
  the toggle stays a >=40px touch target after the element removals.

Boot the stack per :mod:`tests.live.conftest` (Postgres 5433, mock OpenCode
4100, Aegra 2027), THEN the dashboard from the checkout under test, pointed
at the SAME stack::

    cd dashboard
    $env:AEGRA_URL="http://127.0.0.1:2027"; $env:DASHBOARD_PASSWORD="<pw>"
    npm run dev -- --port 3123

One-time browser install (the test needs the ``playwright`` package, which is
deliberately NOT a project dependency)::

    uv run --with playwright playwright install chromium

Run with the live gate open::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run --with playwright pytest tests/live -q

Use ``localhost`` (not 127.0.0.1) for the dashboard URL against ``next dev``:
Next 16 blocks cross-origin dev resources, so 127.0.0.1 breaks the page's
client runtime. Without playwright installed, without
``PAB_DASHBOARD_PASSWORD``, or without a reachable dashboard every test here
SKIPS — the unit suite stays server-free and browser-free by design (same
gate as the rest of tests/live).
"""

from __future__ import annotations

import os
import re

import httpx
import pytest

_pw_module = pytest.importorskip(
    "playwright.sync_api",
    reason="playwright package required (uv run --with playwright pytest ...)",
)

from tests.live.conftest import STACK_URL as STACK  # noqa: E402

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

TITLE = "IT node output labels"

# The commands the seeded config runs (also seeded as the state's command
# fields and the store side items' command — the three places the UI reads).
VERIFY_CMD = "uv run pytest -q"
DEPLOY_CMD = "docker compose up -d --build"

# Distinctive markers so every assertion targets OUR seeded text, never
# incidental page content. The full outputs deliberately do NOT contain the
# command strings — that keeps the "command shown exactly once" counts exact.
VERIFY_PREVIEW = "…\n244 passed, 71 skipped in 6.19s (preview tail)"
DEPLOY_PREVIEW = "…\nContainer pab-api  Started (preview tail)"
VERIFY_FULL = (
    "test session starts\n"
    "platform win32 -- Python 3.13.14\n"
    "244 passed, 71 skipped in 6.19s\n"
    "FULLVERIFYEND-MARKER"
)
DEPLOY_FULL = (
    "Container pab-redis  Healthy\n"
    "Container pab-api  Started\n"
    "FULLDEPLOYEND-MARKER"
)
ARCHIVED_PREVIEW = "…\nARCHIVED RUN MARKER — old deploy tail"
ARCHIVED_FULL = "OLD ARCHIVED FULL OUTPUT MARKER\n" * 3

# Char counts as the UI renders them (toLocaleString — comma-grouped on the
# en locale CI runs; the assertions below accept either separator).
VERIFY_CHARS = 12345
DEPLOY_CHARS = 10636
ARCHIVED_CHARS = 50000


def _chars_re(n: int) -> re.Pattern[str]:
    """Match ``n`` rendered by ``Number.toLocaleString()`` with any grouping
    separator (comma on en, dot on de/it, none on some locales)."""
    grouped = f"{n:,}".replace(",", "[,.]")
    return re.compile(grouped)


@pytest.fixture(scope="module")
def seeded(_client: httpx.Client) -> dict:
    """One thread pinned to a verify+deploy pipeline with live output in the
    state, full-output side items in the store, and one ARCHIVED deploy run
    (Previous runs). Seeded the way the dashboard's own flows write it —
    direct state write (test_draft_start.py) + store puts. Teardown removes
    everything it created."""
    r = _client.post(
        f"{STACK}/threads",
        json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
    )
    assert r.status_code < 300, f"thread create failed: {r.status_code} {r.text}"
    tid = r.json()["thread_id"]
    outputs: list[tuple[str, dict]] = []
    try:
        s = _client.post(
            f"{STACK}/threads/{tid}/state",
            json={
                "values": {
                    "title": TITLE,
                    "issue": (
                        f"{TITLE} — seeded for the node-output label suite."
                    ),
                    "repo": "demo",
                    "plan": "",
                    "gate": None,
                    "feedback": None,
                    "round": 1,
                    # Terminal: the page must not start its run poller, so the
                    # panels render the seeded live output deterministically.
                    "status": "done",
                    "verify_command": VERIFY_CMD,
                    "verify_output": VERIFY_PREVIEW,
                    "deploy_command": DEPLOY_CMD,
                    "deploy_output": DEPLOY_PREVIEW,
                    # One archived deploy run -> the "Previous runs" list and
                    # its per-run "Full output" disclosure (store key
                    # deploy#1). Its preview must NOT be a prefix of the live
                    # output, or StageHistory drops it as a duplicate.
                    "stage_history": {
                        "deploy": [
                            {
                                "at": "2026-12-01T10:00:00+00:00",
                                "output": ARCHIVED_PREVIEW,
                                "run": 1,
                                "chars": ARCHIVED_CHARS,
                                "truncated": True,
                            }
                        ]
                    },
                    "timeline": [],
                }
            },
        )
        assert s.status_code < 300, f"state write failed: {s.status_code} {s.text}"

        # The pinned config drives the node panels (the page resolves
        # pin-embedded config snapshots directly).
        pin = _client.put(
            f"{STACK}/store/items",
            json={
                "namespace": ["pipeline", "pins"],
                "key": tid,
                "value": {
                    "name": "it-node-output",
                    "config": {
                        "name": "it-node-output",
                        "stages": [
                            {"id": "verify", "kind": "verify",
                             "work": {"command": VERIFY_CMD}},
                            {"id": "deploy", "kind": "deploy",
                             "work": {"command": DEPLOY_CMD}},
                        ],
                    },
                },
            },
        )
        assert pin.status_code < 300, f"pin put failed: {pin.status_code} {pin.text}"

        # Full-output side items: pipeline/outputs/<thread_id> -> <stage_id>
        # (live) and <stage_id>#<run> (archived) — lazy-loaded on expand.
        outputs = [
            ("verify", {
                "stage": "verify", "command": VERIFY_CMD, "exit": 0,
                "output": VERIFY_FULL, "truncated": False,
                "chars": VERIFY_CHARS,
            }),
            ("deploy", {
                "stage": "deploy", "command": DEPLOY_CMD, "exit": 0,
                "output": DEPLOY_FULL, "truncated": False,
                "chars": DEPLOY_CHARS,
            }),
            ("deploy#1", {
                "stage": "deploy", "command": DEPLOY_CMD, "exit": 1,
                "output": ARCHIVED_FULL, "truncated": True,
                "chars": ARCHIVED_CHARS,
            }),
        ]
        for key, value in outputs:
            o = _client.put(
                f"{STACK}/store/items",
                json={
                    "namespace": ["pipeline", "outputs", tid],
                    "key": key,
                    "value": value,
                },
            )
            assert o.status_code < 300, f"outputs put failed: {o.status_code} {o.text}"
        yield {"thread_id": tid}
    finally:
        for key, _ in outputs:
            try:
                _client.delete(
                    f"{STACK}/store/items",
                    json={"namespace": ["pipeline", "outputs", tid], "key": key},
                )
            except Exception:  # noqa: BLE001 - teardown is best effort
                pass
        try:
            _client.delete(
                f"{STACK}/store/items",
                json={"namespace": ["pipeline", "pins"], "key": tid},
            )
        except Exception:  # noqa: BLE001
            pass
        try:
            _client.delete(f"{STACK}/threads/{tid}")
        except Exception:  # noqa: BLE001
            pass


@pytest.fixture(scope="module")
def page(seeded):
    """One logged-in browser page for the module. Skips (not fails) when the
    dashboard is not reachable or the password does not fit it."""
    try:
        probe = httpx.get(f"{DASHBOARD_URL}/login", timeout=5)
        reachable = probe.status_code == 200
    except Exception:  # noqa: BLE001
        reachable = False
    if not reachable:
        pytest.skip(f"dashboard not reachable at {DASHBOARD_URL} — see module docstring")
    if not DASHBOARD_PASSWORD:
        pytest.skip("PAB_DASHBOARD_PASSWORD not set — see module docstring")

    driver = _pw_module.sync_playwright().start()
    browser = driver.chromium.launch(headless=True)
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()
    page.set_default_timeout(15_000)
    # Log in through the real login form (the proxy gates every other route).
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


def _open_thread(page, seeded) -> None:
    page.goto(f"{DASHBOARD_URL}/issues/{seeded['thread_id']}")
    # Both node panels exist once the pinned config resolves.
    page.wait_for_selector("#panel-verify summary", timeout=30_000)
    page.wait_for_selector("#panel-deploy summary", timeout=30_000)


def _open_panel(page, stage: str) -> None:
    page.click(f"#panel-{stage} > summary")
    page.wait_for_selector(f"#panel-{stage}[open]", timeout=5_000)


def _toggle_button(page, stage: str):
    # The ShellOutputToggle is the ONLY <button aria-expanded> inside a
    # verify/deploy panel (session links render none without sessions).
    return page.locator(f"#panel-{stage} button[aria-expanded]")


def test_deploy_panel_command_shown_once_no_label(page, seeded):
    """THE issue (deploy): the ``$ <command>`` line stays — exactly once —
    and the "Deploy output (truncated — last 2,000 chars):" label is gone."""
    _open_thread(page, seeded)
    _open_panel(page, "deploy")
    panel = page.locator("#panel-deploy")
    # The command line is still there (the single place the command shows).
    cmd = panel.locator('p[title="Command this stage ran"]')
    cmd.wait_for(state="visible", timeout=10_000)
    assert cmd.inner_text().strip() == f"$ {DEPLOY_CMD}", cmd.inner_text()
    # The removed label (and the whole page it sits on) is gone.
    assert "Deploy output" not in panel.inner_text()
    assert panel.inner_text().count(DEPLOY_CMD) == 1, (
        f"deploy command shown {panel.inner_text().count(DEPLOY_CMD)}x "
        "in the panel (expected exactly 1)"
    )


def test_verify_panel_command_shown_once_no_label(page, seeded):
    """THE issue (verify node): same removal — the "Latest CI output
    (truncated — last 2,000 chars):" label is gone, the ``$ <command>`` line
    stays exactly once."""
    _open_thread(page, seeded)
    _open_panel(page, "verify")
    panel = page.locator("#panel-verify")
    cmd = panel.locator('p[title="Command this stage ran"]')
    cmd.wait_for(state="visible", timeout=10_000)
    assert cmd.inner_text().strip() == f"$ {VERIFY_CMD}", cmd.inner_text()
    assert "Latest CI output" not in panel.inner_text()
    assert panel.inner_text().count(VERIFY_CMD) == 1, (
        f"verify command shown {panel.inner_text().count(VERIFY_CMD)}x "
        "in the panel (expected exactly 1)"
    )


def test_truncation_hint_absent_page_wide(page, seeded):
    """The truncation hint the labels carried ("truncated — last 2,000
    chars") must not survive anywhere on the issue page — neither panel nor
    any other block."""
    _open_thread(page, seeded)
    _open_panel(page, "verify")
    _open_panel(page, "deploy")
    body = page.locator("body").inner_text()
    assert "Deploy output" not in body
    assert "Latest CI output" not in body
    assert "truncated — last 2,000 chars" not in body


def test_deploy_toggle_lazy_loads_and_summary_drops_command(page, seeded):
    """REGRESSION for the toggle itself: it STILL lazy-loads the full output
    from the store on first expand (the store wiring survived the edit), and
    the collapsed summary keeps ``N chars, exit N`` but NO LONGER repeats the
    command beside "Show full output"."""
    _open_thread(page, seeded)
    _open_panel(page, "deploy")
    btn = _toggle_button(page, "deploy")
    # Before the first load: the bare label (no metadata, no command).
    assert btn.inner_text().strip() == "Show full output", btn.inner_text()
    # First expand lazy-loads the FULL text from the store side item.
    btn.click()
    page.wait_for_selector("#panel-deploy pre", timeout=10_000)
    # ANY pre in the panel carrying the marker — a closed <details> can keep
    # a hidden pre in the DOM, so never querySelector a single one.
    page.wait_for_function(
        """() => [...document.querySelectorAll("#panel-deploy pre")]
               .some(p => p.textContent.includes("FULLDEPLOYEND-MARKER"))""",
        timeout=10_000,
    )
    assert btn.get_attribute("aria-expanded") == "true"
    # Collapse: the preview returns and the summary now carries the metadata.
    btn.click()
    page.wait_for_selector("#panel-deploy pre", timeout=5_000)
    preview = page.locator("#panel-deploy pre").inner_text()
    assert "Container pab-api  Started (preview tail)" in preview, preview
    text = btn.inner_text()
    assert "Show full output" in text, text
    assert _chars_re(DEPLOY_CHARS).search(text), f"chars metadata missing: {text}"
    assert "exit 0" in text, f"exit metadata missing: {text}"
    assert DEPLOY_CMD not in text, f"command still repeated in summary: {text}"


def test_verify_toggle_summary_drops_command_keeps_metadata(page, seeded):
    """Same toggle contract on the verify node (the shared component): the
    collapsed summary keeps ``12,345 chars, exit 0`` without the command."""
    _open_thread(page, seeded)
    _open_panel(page, "verify")
    btn = _toggle_button(page, "verify")
    btn.click()
    page.wait_for_function(
        """() => [...document.querySelectorAll("#panel-verify pre")]
               .some(p => p.textContent.includes("FULLVERIFYEND-MARKER"))""",
        timeout=10_000,
    )
    btn.click()  # collapse — the summary metadata renders now
    text = btn.inner_text()
    assert "Show full output" in text, text
    assert _chars_re(VERIFY_CHARS).search(text), f"chars metadata missing: {text}"
    assert "exit 0" in text, f"exit metadata missing: {text}"
    assert VERIFY_CMD not in text, f"command still repeated in summary: {text}"


def test_previous_runs_full_output_keeps_command(page, seeded):
    """INTENTIONALLY-KEPT anchor: the "Previous runs" per-run "Full output"
    disclosure is the ONLY place that old run's command can appear — the
    issue's removal must NOT have reached it (the command is not redundant
    there)."""
    _open_thread(page, seeded)
    _open_panel(page, "deploy")
    # The archived run is listed under "Previous runs (1)".
    prev = page.locator("#panel-deploy >> text=Previous runs (1)")
    prev.wait_for(state="visible", timeout=10_000)
    prev.click()  # expand the wrapper
    # Expand the archived entry, then its "Full output" disclosure (lazy load).
    page.locator("#panel-deploy details details > summary").first.click()
    full = page.locator("#panel-deploy details details details").first
    full.locator("summary").click()
    page.wait_for_function(
        """() => [...document.querySelectorAll("#panel-deploy pre")]
               .some(p => p.textContent.includes("OLD ARCHIVED FULL OUTPUT MARKER"))""",
        timeout=10_000,
    )
    summary = full.locator("summary").inner_text()
    assert DEPLOY_CMD in summary, f"previous-run summary lost its command: {summary}"
    assert _chars_re(ARCHIVED_CHARS).search(summary), summary
    assert "exit 1" in summary, summary
    assert "(capped at 2MB)" in summary, summary


def test_mobile_panels_no_hscroll_touch_targets(page, seeded):
    """AGENTS.md mobile rule at 360 px: with both panels open the page never
    scrolls sideways after the element removals, and the toggle stays a
    >=40px touch target."""
    page.set_viewport_size({"width": 360, "height": 844})
    try:
        _open_thread(page, seeded)
        _open_panel(page, "verify")
        _open_panel(page, "deploy")
        scroll = page.evaluate(
            "() => ({w: document.documentElement.scrollWidth, "
            "c: document.documentElement.clientWidth})"
        )
        assert scroll["w"] <= scroll["c"] + 1, f"horizontal page scroll: {scroll}"
        for stage in ("verify", "deploy"):
            btn = _toggle_button(page, stage)
            box = btn.bounding_box()
            assert box and box["height"] >= 40, (
                f"{stage} toggle touch target too small: {box}"
            )
            # The command line and the toggle are both visible, not clipped.
            page.locator(
                f"#panel-{stage} p[title='Command this stage ran']"
            ).wait_for(state="visible", timeout=5_000)
    finally:
        page.set_viewport_size({"width": 1280, "height": 800})
