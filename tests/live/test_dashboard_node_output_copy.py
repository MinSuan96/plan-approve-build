"""LIVE integration tests — issue: "For agentic node, create a copy button
for the user to copy their text output. And let the user have the ability to
view the raw markdown text for part copy. For non agentic node, create a copy
button for the user to copy the FULL output (not the truncated output), NO
NEED to have the ability to view raw markdown."

What only a RUNNING system proves (CI's unit suite cannot see any of this):
on a real issue page with real seeded outputs —

- each AGENTIC panel's (plan/implement/review/test/pr) Copy button puts the
  FULL markdown text on the clipboard (the state field's complete output —
  exact match, markers included), not a rendered-only or truncated view;
- the agentic "Show raw" toggle reveals the raw markdown SOURCE (syntax
  characters visible, selectable for PART copy) and toggles back to the
  rendered view (aria-pressed flips both ways);
- each SHELL panel's (verify/deploy) "Copy full output" button copies the
  store's FULL output — from the COLLAPSED state without expanding (the
  lazy-load path) AND from the expanded state — never the truncated preview,
  and the click never toggles the clickable output block;
- a shell node whose run has NO store side item (an old thread) reports the
  "Full output not available for this run" failure instead of copying the
  preview;
- the mobile layout (AGENTS.md: ~360 px) keeps no horizontal page scroll and
  the new buttons stay >=40px touch targets.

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

import httpx
import pytest

from tests.live.conftest import STACK_URL as STACK, dashboard_gate  # noqa: E402

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

TITLE = "IT node output copy"

# The commands the seeded config runs (also seeded as the state's command
# fields and the store side items' command).
VERIFY_CMD = "uv run pytest -q"
DEPLOY_CMD = "docker compose up -d --build"

# The agentic outputs: markdown with a heading, bold, a list, a fenced code
# block and a unique END MARKER — the clipboard assertions are exact matches,
# and the markers keep every assertion targeted at OUR seeded text.
PLAN_MD = (
    "## Plan heading\n"
    "\n"
    "Some **bold** text and a list:\n"
    "\n"
    "1. first step\n"
    "2. second step\n"
    "\n"
    "```python\n"
    "print('hello')\n"
    "```\n"
    "\n"
    "PLAN-MD-END-MARKER\n"
)
IMPLEMENT_MD = "## Implement summary\n\n**Changed** the copy buttons.\nIMPLEMENT-MD-END-MARKER\n"
REVIEW_MD = "## Review summary\n\nLooks good overall.\nREVIEW-MD-END-MARKER\n"
TEST_MD = "## Test report\n\nAll checks green.\nTEST-MD-END-MARKER\n"
PR_MD = "## PR description\n\nWhat changed and why.\nPR-MD-END-MARKER\n"

# The shell outputs: the state carries a SHORT PREVIEW (the checkpoint tail);
# the store side items carry the FULL output with distinctive markers. The
# preview tails deliberately do NOT contain the full markers (and vice
# versa), so "copied the FULL text" assertions are unambiguous.
VERIFY_PREVIEW = "…\n244 passed, 71 skipped in 6.19s (VERIFY-PREVIEW-MARKER)"
DEPLOY_PREVIEW = "…\nContainer pab-api  Started (DEPLOY-PREVIEW-MARKER)"
VERIFY_FULL = "test session starts\n244 passed, 71 skipped in 6.19s\nFULLVERIFY-COPY-MARKER\n"
DEPLOY_FULL = "Container pab-redis  Healthy\nContainer pab-api  Started\nFULLDEPLOY-COPY-MARKER\n"

# The five agentic stages and their state field / expected clipboard text.
AGENTIC = [
    ("plan", PLAN_MD),
    ("implement", IMPLEMENT_MD),
    ("review", REVIEW_MD),
    ("test", TEST_MD),
    ("pr", PR_MD),
]


@pytest.fixture(scope="module")
def seeded(_client: httpx.Client) -> dict:
    """One thread pinned to a pipeline with EVERY stage kind that has output:
    the five agentic kinds, verify, deploy — plus a second verify stage
    (``verify2``) whose run has NO store side item (the old-thread copy
    failure). Seeded the way the dashboard's own flows write it — direct
    state write + store puts. Teardown removes everything it created."""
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
                    "issue": f"{TITLE} — seeded for the node-output copy suite.",
                    "repo": "demo",
                    "round": 1,
                    # Terminal: the page must not start its run poller, so the
                    # panels render the seeded live output deterministically.
                    "status": "done",
                    "gate": None,
                    "feedback": None,
                    "branch": "issue/node-output-copy-it",
                    # Agentic outputs — the FULL text IS the state field.
                    "plan": PLAN_MD,
                    "implement_summary": IMPLEMENT_MD,
                    "review_summary": REVIEW_MD,
                    "review_findings": [],
                    "test_output": TEST_MD,
                    "test_findings": [],
                    "pr_url": "https://github.com/demo/demo/pull/1",
                    "pr_description": PR_MD,
                    # Shell outputs — SHORT previews in the state; the FULL
                    # output lives in the store side items below.
                    "verify_command": VERIFY_CMD,
                    "verify_output": VERIFY_PREVIEW,
                    "deploy_command": DEPLOY_CMD,
                    "deploy_output": DEPLOY_PREVIEW,
                    "timeline": [],
                }
            },
        )
        assert s.status_code < 300, f"state write failed: {s.status_code} {s.text}"

        # The pinned config drives the node panels. ``verify2`` is a second
        # verify-kind stage WITHOUT a store side item: its "Copy full output"
        # must report the failure, never silently copy the preview.
        pin = _client.put(
            f"{STACK}/store/items",
            json={
                "namespace": ["pipeline", "pins"],
                "key": tid,
                "value": {
                    "name": "it-node-output-copy",
                    "config": {
                        "name": "it-node-output-copy",
                        "stages": [
                            {"id": "plan", "kind": "plan"},
                            {"id": "implement", "kind": "implement"},
                            {"id": "verify", "kind": "verify",
                             "work": {"command": VERIFY_CMD}},
                            {"id": "verify2", "kind": "verify"},
                            {"id": "review", "kind": "review"},
                            {"id": "test", "kind": "test"},
                            {"id": "pr", "kind": "pr"},
                            {"id": "deploy", "kind": "deploy",
                             "work": {"command": DEPLOY_CMD}},
                        ],
                    },
                },
            },
        )
        assert pin.status_code < 300, f"pin put failed: {pin.status_code} {pin.text}"

        # Full-output side items: pipeline/outputs/<thread_id> -> <stage_id>
        # (the live runs) — lazy-loaded on expand / on copy.
        outputs = [
            ("verify", {
                "stage": "verify", "command": VERIFY_CMD, "exit": 0,
                "output": VERIFY_FULL, "truncated": False,
                "chars": len(VERIFY_FULL),
            }),
            ("deploy", {
                "stage": "deploy", "command": DEPLOY_CMD, "exit": 0,
                "output": DEPLOY_FULL, "truncated": False,
                "chars": len(DEPLOY_FULL),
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
    """One logged-in browser page for the module, WITH clipboard
    read/write permissions (the copy tests read the clipboard back). The
    shared gate FAILS (never skips) when the dashboard setup is missing —
    see the conftest docstring, boot step 4."""
    pw = dashboard_gate(DASHBOARD_URL, DASHBOARD_PASSWORD)

    driver = pw.sync_playwright().start()
    browser = driver.chromium.launch(headless=True)
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    ctx.grant_permissions(["clipboard-read", "clipboard-write"], origin=DASHBOARD_URL)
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
    # The seeded panels exist once the pinned config resolves.
    page.wait_for_selector("#panel-plan summary", timeout=30_000)
    page.wait_for_selector("#panel-deploy summary", timeout=30_000)


def _open_panel(page, stage: str) -> None:
    page.click(f"#panel-{stage} > summary")
    page.wait_for_selector(f"#panel-{stage}[open]", timeout=5_000)


def _clear_clipboard(page) -> None:
    page.evaluate("() => navigator.clipboard.writeText('__CLEARED__')")


def _clipboard(page) -> str:
    """The clipboard text with Windows' CRLF normalization undone. The
    platform clipboard stores CRLF line endings on Windows even when the
    page wrote LF (verified: ``writeText('x1\\nx2')`` reads back
    ``'x1\\r\\nx2'``), so the exact-match assertions compare the
    LF-normalized text — correct on Windows AND Linux alike."""
    return page.evaluate("() => navigator.clipboard.readText()").replace("\r\n", "\n")


def _wait_copy_feedback(page, stage: str, message: str) -> None:
    """Wait for the panel's CopyButton live region to announce ``message``
    (the confirmation lands only AFTER the clipboard write resolved, so the
    clipboard read that follows is safe)."""
    page.wait_for_function(
        """([sel, msg]) => {
            const el = document.querySelector(sel);
            return !!el && el.textContent.includes(msg);
        }""",
        arg=[f"#panel-{stage} [role='status']", message],
        timeout=15_000,
    )


def _toggle_button(page, stage: str):
    # The ShellOutputToggle is the ONLY <button aria-expanded> inside a
    # verify/deploy panel (the copy button carries no aria-expanded).
    return page.locator(f"#panel-{stage} button[aria-expanded]")


def test_agentic_copy_copies_full_markdown(page, seeded):
    """THE issue (agentic node): every agentic panel's Copy button puts the
    FULL markdown text on the clipboard — exact match with the seeded state
    field (headings, bold, code fence, markers all intact)."""
    _open_thread(page, seeded)
    for stage, expected in AGENTIC:
        _open_panel(page, stage)
        btn = page.locator(f"#panel-{stage}").get_by_role("button", name="Copy", exact=True)
        btn.wait_for(state="visible", timeout=10_000)
        _clear_clipboard(page)
        btn.click()
        _wait_copy_feedback(page, stage, "Copied")
        text = _clipboard(page)
        assert text == expected, (
            f"{stage} clipboard mismatch:\n--- got ---\n{text!r}\n--- want ---\n{expected!r}"
        )


def test_agentic_raw_markdown_toggle(page, seeded):
    """THE issue (agentic node): "Show raw" reveals the raw markdown SOURCE
    (syntax characters visible — selectable for PART copy) and toggles back
    to the rendered view; aria-pressed flips both ways."""
    _open_thread(page, seeded)
    _open_panel(page, "plan")
    panel = page.locator("#panel-plan")
    # Rendered by default: the heading is a real <h2>, and NO element shows
    # the raw source (the fenced code block's own <pre> never contains the
    # end marker, so the marker check pins "raw source not shown").
    heading = panel.locator("h2")
    heading.wait_for(state="visible", timeout=10_000)
    assert heading.inner_text().strip() == "Plan heading", heading.inner_text()
    assert not page.evaluate(
        """() => [...document.querySelectorAll("#panel-plan pre")]
                   .some(p => p.textContent.includes("PLAN-MD-END-MARKER"))"""
    ), "rendered mode must not show the raw source"
    raw_btn = panel.get_by_role("button", name="Show raw", exact=True)
    assert raw_btn.get_attribute("aria-pressed") == "false"
    # Show raw: the <pre> carries the EXACT markdown source (## and the code
    # fence visible — the part-copy the issue asks for). Raw mode replaces
    # the rendered view, so the panel's ONLY <pre> is the raw source.
    raw_btn.click()
    raw_pre = panel.locator("pre")
    raw_pre.wait_for(state="visible", timeout=10_000)
    assert panel.locator("pre").count() == 1, "raw mode shows exactly one <pre>"
    assert raw_pre.text_content() == PLAN_MD, raw_pre.text_content()
    # The toggle's label flipped to "Show rendered" (its accessible name
    # changed with the mode — re-resolve by the new name).
    toggle = panel.get_by_role("button", name="Show rendered", exact=True)
    assert toggle.get_attribute("aria-pressed") == "true"
    assert panel.locator("h2").count() == 0, "raw mode must not render the markdown"
    # Back to rendered: the heading returns, the raw source is gone.
    toggle.click()
    heading.wait_for(state="visible", timeout=10_000)
    assert not page.evaluate(
        """() => [...document.querySelectorAll("#panel-plan pre")]
                   .some(p => p.textContent.includes("PLAN-MD-END-MARKER"))"""
    ), "the raw source survived the toggle back"
    back = panel.get_by_role("button", name="Show raw", exact=True)
    assert back.get_attribute("aria-pressed") == "false"


def test_shell_copy_full_output_from_collapsed_state(page, seeded):
    """THE issue (non-agentic node): verify's "Copy full output" copies the
    store's FULL output — from the COLLAPSED state (the lazy-load path,
    nothing expanded first) — never the truncated preview, and the click
    does NOT toggle the clickable output block."""
    _open_thread(page, seeded)
    _open_panel(page, "verify")
    btn = page.locator("#panel-verify").get_by_role(
        "button", name="Copy full output", exact=True
    )
    btn.wait_for(state="visible", timeout=10_000)
    _clear_clipboard(page)
    btn.click()
    _wait_copy_feedback(page, "verify", "Copied full output")
    text = _clipboard(page)
    assert "FULLVERIFY-COPY-MARKER" in text, text
    assert "VERIFY-PREVIEW-MARKER" not in text, (
        f"copied the PREVIEW instead of the full output: {text!r}"
    )
    # The copy click must not have expanded (or toggled) the block.
    assert _toggle_button(page, "verify").get_attribute("aria-expanded") == "false"
    assert not page.evaluate(
        """() => [...document.querySelectorAll("#panel-verify pre")]
                   .some(p => p.textContent.includes("FULLVERIFY-COPY-MARKER"))"""
    ), "the block expanded — the copy click toggled it"


def test_shell_copy_expanded_state_copies_loaded_item(page, seeded):
    """Same contract on deploy, from the EXPANDED state: after the lazy load
    landed, Copy puts the loaded FULL item on the clipboard (exact match)
    and still does not collapse the block."""
    _open_thread(page, seeded)
    _open_panel(page, "deploy")
    toggle = _toggle_button(page, "deploy")
    toggle.click()  # expand — lazy-loads the full text
    page.wait_for_function(
        """() => [...document.querySelectorAll("#panel-deploy pre")]
               .some(p => p.textContent.includes("FULLDEPLOY-COPY-MARKER"))""",
        timeout=10_000,
    )
    btn = page.locator("#panel-deploy").get_by_role(
        "button", name="Copy full output", exact=True
    )
    _clear_clipboard(page)
    btn.click()
    _wait_copy_feedback(page, "deploy", "Copied full output")
    assert _clipboard(page) == DEPLOY_FULL, _clipboard(page)
    assert toggle.get_attribute("aria-expanded") == "true", (
        "the copy click collapsed the block"
    )


def test_shell_copy_missing_side_item_reports_failure(page, seeded):
    """An old thread's run without a store side item (verify2): "Copy full
    output" announces the failure — it never silently copies the preview."""
    _open_thread(page, seeded)
    _open_panel(page, "verify2")
    btn = page.locator("#panel-verify2").get_by_role(
        "button", name="Copy full output", exact=True
    )
    btn.wait_for(state="visible", timeout=10_000)
    _clear_clipboard(page)
    btn.click()
    _wait_copy_feedback(page, "verify2", "Full output not available for this run")
    assert _clipboard(page) == "__CLEARED__", (
        "a missing side item must not copy anything — especially not the preview"
    )


def test_mobile_no_hscroll_touch_targets(page, seeded):
    """AGENTS.md mobile rule at 360 px: with the agentic and shell panels
    open the page never scrolls sideways, and the new buttons (Copy, Show
    raw, Copy full output) stay >=40px touch targets."""
    page.set_viewport_size({"width": 360, "height": 844})
    try:
        _open_thread(page, seeded)
        _open_panel(page, "plan")
        _open_panel(page, "verify")
        _open_panel(page, "deploy")
        scroll = page.evaluate(
            "() => ({w: document.documentElement.scrollWidth, "
            "c: document.documentElement.clientWidth})"
        )
        assert scroll["w"] <= scroll["c"] + 1, f"horizontal page scroll: {scroll}"
        for sel, name in (
            ("#panel-plan", "Copy"),
            ("#panel-plan", "Show raw"),
            ("#panel-verify", "Copy full output"),
            ("#panel-deploy", "Copy full output"),
        ):
            btn = page.locator(sel).get_by_role("button", name=name, exact=True)
            box = btn.bounding_box()
            assert box and box["height"] >= 40, (
                f"{name} in {sel} touch target too small: {box}"
            )
    finally:
        page.set_viewport_size({"width": 1280, "height": 800})