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
- a "Previous runs" entry shows the run's FULL output DIRECTLY on expand
  (lazy-loaded from the per-run store side item, un-truncated — no nested
  "Full output" disclosure): the metadata line above the output keeps the
  command (it appears nowhere else in that context); an entry WITHOUT a
  run pointer (legacy) or with a missing store item falls back to the
  preview with an honest note, and a legacy capped item keeps its
  "(capped at 2MB)" marker;
- the mobile layout (AGENTS.md: ~360 px) keeps no horizontal page scroll and
  the toggle stays a >=40px touch target after the element removals.

Boot the stack per :mod:`tests.live.conftest` (Postgres 5433, mock OpenCode
4100, Aegra 2097), THEN the dashboard from the checkout under test, pointed
at the SAME stack::

    cd dashboard
    $env:AEGRA_URL="http://127.0.0.1:2097"; $env:DASHBOARD_PASSWORD="<pw>"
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
FAILS loudly — a missing dashboard setup is a setup ERROR, never a
silent skip (shared gate: ``dashboard_gate`` in tests/live/conftest.py).
"""

from __future__ import annotations

import os
import re

import httpx
import pytest

from tests.live.conftest import STACK_URL as STACK, dashboard_gate  # noqa: E402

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

# The fallback/legacy previous-run cases: a LEGACY entry without a run
# pointer, an entry whose store item never landed, and a LEGACY capped
# store item (truncated: true — the old ~2MB writes).
LEGACY_PREVIEW = "…\nLEGACY RUN PREVIEW MARKER"
MISSING_ITEM_PREVIEW = "…\nMISSING ITEM RUN PREVIEW MARKER"
CAPPED_ITEM_PREVIEW = "…\nCAPPED ITEM RUN PREVIEW MARKER"
CAPPED_ITEM_FULL = "OLD CAPPED FULL OUTPUT MARKER\n" * 2

# Char counts as the UI renders them (toLocaleString — comma-grouped on the
# en locale CI runs; the assertions below accept either separator).
VERIFY_CHARS = 12345
DEPLOY_CHARS = 10636
ARCHIVED_CHARS = 50000
LEGACY_CHARS = 30000
MISSING_ITEM_CHARS = 40000
CAPPED_ITEM_CHARS = 2500000


def _chars_re(n: int) -> re.Pattern[str]:
    """Match ``n`` rendered by ``Number.toLocaleString()`` with any grouping
    separator (comma on en, dot on de/it, none on some locales)."""
    grouped = f"{n:,}".replace(",", "[,.]")
    return re.compile(grouped)


@pytest.fixture(scope="module")
def seeded(_client: httpx.Client) -> dict:
    """One thread pinned to a verify+deploy pipeline with live output in the
    state, full-output side items in the store, and archived deploy runs
    (Previous runs) covering every render path: a normal run whose FULL item
    exists (shown directly), a LEGACY entry without a run pointer (preview
    fallback), an entry whose store item never landed (preview + note), and
    a run whose item is a LEGACY capped write ("(capped at 2MB)" marker).
    Seeded the way the dashboard's own flows write it — direct state write
    (test_draft_start.py) + store puts. Teardown removes everything it
    created."""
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
                    # Archived deploy runs -> the "Previous runs" list. No
                    # entry's preview may be a prefix of the live output, or
                    # StageHistory drops the trailing one as a duplicate.
                    "stage_history": {
                        "deploy": [
                            # Run 1: store item deploy#1 exists (current,
                            # un-capped shape) — expanding shows the FULL
                            # output directly.
                            {
                                "at": "2026-12-01T10:00:00+00:00",
                                "output": ARCHIVED_PREVIEW,
                                "run": 1,
                                "chars": ARCHIVED_CHARS,
                                "truncated": True,
                            },
                            # Legacy entry WITHOUT a run pointer (a thread
                            # checkpointed before per-run items): never
                            # fetches — preview + "Preview truncated" note.
                            {
                                "at": "2026-12-05T10:00:00+00:00",
                                "output": LEGACY_PREVIEW,
                                "chars": LEGACY_CHARS,
                                "truncated": True,
                            },
                            # Run 2: store item deploy#2 deliberately NEVER
                            # lands (the best-effort write failed) — preview
                            # + "Full output not available" note.
                            {
                                "at": "2026-12-08T10:00:00+00:00",
                                "output": MISSING_ITEM_PREVIEW,
                                "run": 2,
                                "chars": MISSING_ITEM_CHARS,
                                "truncated": True,
                            },
                            # Run 3: store item deploy#3 is a LEGACY capped
                            # write (truncated: true) — the loaded full text
                            # keeps the honest "(capped at 2MB)" marker.
                            {
                                "at": "2026-12-10T10:00:00+00:00",
                                "output": CAPPED_ITEM_PREVIEW,
                                "run": 3,
                                "chars": CAPPED_ITEM_CHARS,
                                "truncated": True,
                            },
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
        # (live) and <stage_id>#<run> (archived runs) — lazy-loaded on
        # expand. deploy#1 carries the CURRENT un-capped shape (truncated
        # False); deploy#3 is a LEGACY capped write (truncated True — the
        # old ~2MB cap). deploy#2 deliberately does NOT exist.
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
                "output": ARCHIVED_FULL, "truncated": False,
                "chars": ARCHIVED_CHARS,
            }),
            ("deploy#3", {
                "stage": "deploy", "command": DEPLOY_CMD, "exit": 2,
                "output": CAPPED_ITEM_FULL, "truncated": True,
                "chars": CAPPED_ITEM_CHARS,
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
    """One logged-in browser page for the module. The shared gate FAILS
    (never skips) when the dashboard setup is missing — see the conftest
    docstring, boot step 4."""
    pw = dashboard_gate(DASHBOARD_URL, DASHBOARD_PASSWORD)

    driver = pw.sync_playwright().start()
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


def _previous_run_entries(page, stage: str = "deploy"):
    """Expand the panel's "Previous runs" wrapper and return its <details>
    entries (in seed order). The wrapper is the panel's ONLY details whose
    text contains "Previous runs (" — entries never do, so the scope is
    unambiguous."""
    wrapper = page.locator(f"#panel-{stage} details", has_text="Previous runs (")
    wrapper.wait_for(state="visible", timeout=10_000)
    wrapper.locator("summary").first.click()  # expand the wrapper
    entries = wrapper.locator("details")
    entries.first.wait_for(state="visible", timeout=5_000)
    return entries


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


def test_previous_run_entry_shows_full_output_directly(page, seeded):
    """THE issue (previous-run cards): expanding an archived run shows that
    run's FULL output DIRECTLY — lazy-loaded from the per-run store side
    item on expand, un-truncated, with NO nested "Full output" disclosure.
    The metadata line above the output keeps the command (DEPLOY_CMD — the
    ONLY place it appears in this context), the char count and the exit
    code; the truncated preview is NOT shown once the full text loads, and
    a current-shape item never carries the "(capped at 2MB)" marker."""
    _open_thread(page, seeded)
    _open_panel(page, "deploy")
    entries = _previous_run_entries(page)
    entry = entries.nth(0)  # run 1 — deploy#1 exists (current shape)
    entry.locator("summary").click()
    # The FULL marker renders directly in the entry (lazy load landed) ...
    page.wait_for_function(
        """() => [...document.querySelectorAll("#panel-deploy pre")]
               .some(p => p.textContent.includes("OLD ARCHIVED FULL OUTPUT MARKER"))""",
        timeout=10_000,
    )
    text = entry.inner_text()
    # ... with the metadata line (command + chars + exit) ...
    assert DEPLOY_CMD in text, f"previous-run entry lost its command: {text}"
    assert _chars_re(ARCHIVED_CHARS).search(text), text
    assert "exit 1" in text, text
    # ... NO nested "Full output" disclosure (the entry IS the view) ...
    assert "Full output" not in text, f"nested Full output disclosure survived: {text}"
    assert entry.locator("details").count() == 0
    # ... no truncation marker on a current-shape item ...
    assert "(capped at 2MB)" not in text, text
    # ... and the truncated preview is gone once the full text loads.
    assert "ARCHIVED RUN MARKER" not in text, text


def test_previous_run_legacy_entry_falls_back_to_preview(page, seeded):
    """A LEGACY entry WITHOUT a run pointer (a thread checkpointed before
    per-run items) never fetches: it keeps the inline preview, with the
    honest note when the preview was truncated — there is no store item to
    load for it."""
    _open_thread(page, seeded)
    _open_panel(page, "deploy")
    entries = _previous_run_entries(page)
    entry = entries.nth(1)  # the legacy entry (no run pointer)
    entry.locator("summary").click()
    page.wait_for_function(
        """() => [...document.querySelectorAll("#panel-deploy details")]
               .some(d => d.textContent.includes(
                 "Preview truncated — the full output of this run is not available."))""",
        timeout=5_000,
    )
    text = entry.inner_text()
    assert "LEGACY RUN PREVIEW MARKER" in text, text
    assert (
        "Preview truncated — the full output of this run is not available."
        in text
    ), text
    # No fetch ever runs for it: no loading state, no missing-item note.
    assert "Loading full output" not in text, text
    assert "Full output not available for this run." not in text, text


def test_previous_run_missing_store_item_falls_back_to_preview(page, seeded):
    """An entry WITH a run pointer whose store side item never landed (the
    best-effort write failed): expanding lazy-loads, finds nothing, and
    falls back to the preview with the "not available" note."""
    _open_thread(page, seeded)
    _open_panel(page, "deploy")
    entries = _previous_run_entries(page)
    entry = entries.nth(2)  # run 2 — deploy#2 deliberately absent
    entry.locator("summary").click()
    # The lazy load runs, misses, and the note appears ...
    page.wait_for_function(
        """() => [...document.querySelectorAll("#panel-deploy details")]
               .some(d => d.textContent.includes(
                 "Full output not available for this run."))""",
        timeout=10_000,
    )
    text = entry.inner_text()
    assert "MISSING ITEM RUN PREVIEW MARKER" in text, text
    assert "Full output not available for this run." in text, text
    assert "Loading full output" not in text, text  # the load finished


def test_previous_run_legacy_truncated_item_keeps_capped_marker(page, seeded):
    """A LEGACY store item (written under the old ~2MB cap — ``truncated:
    true``) that still loads keeps the honest "(capped at 2MB)" marker on
    its metadata line; new items are never truncated, so they never carry
    it (the run-1 entry asserts its absence)."""
    _open_thread(page, seeded)
    _open_panel(page, "deploy")
    entries = _previous_run_entries(page)
    entry = entries.nth(3)  # run 3 — deploy#3 is the legacy capped item
    entry.locator("summary").click()
    page.wait_for_function(
        """() => [...document.querySelectorAll("#panel-deploy pre")]
               .some(p => p.textContent.includes("OLD CAPPED FULL OUTPUT MARKER"))""",
        timeout=10_000,
    )
    text = entry.inner_text()
    assert "(capped at 2MB)" in text, text
    assert DEPLOY_CMD in text, text
    assert _chars_re(CAPPED_ITEM_CHARS).search(text), text
    assert "exit 2" in text, text
    # The full text is shown — the preview is gone.
    assert "CAPPED ITEM RUN PREVIEW MARKER" not in text, text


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
