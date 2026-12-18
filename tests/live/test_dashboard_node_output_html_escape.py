"""LIVE integration tests — coverage for the Markdown component's raw-HTML
escaping contract (the fix for "a bare ``<button>`` in node output breaks the
thread-page rendering, while the quoted ``'<button>'`` form is fine" — issue
12's implement output vs the plan output).

The fix lives in ``dashboard/components/markdown.tsx``: a marked ``html``
renderer hook escapes HTML tokens, so raw tags render as literal text while
code fences and code spans keep their own escaping (they never reach the
hook). The plan-vs-implement difference in the issue was purely CONTENT —
both stages render through the SAME component — so this module pins the
shared contract on BOTH panels:

- **Bare tags render as text.** The implement panel's ``.markdown`` container
  holds NO real ``button`` element (scoped to the container — the page itself
  has many real buttons) and shows the literal ``<button>Click me</button>``
  text. The plan panel, seeded with the same bare-tag shape, behaves
  identically (the parity the issue describes).
- **Code is untouched.** A fenced code block still shows ``<button>`` exactly
  once as code text — no double-escaped ``&lt;`` regression — and a backtick
  code span ``'<button>'`` still renders as ``<code>``.
- **Sanitization still holds.** Seeded ``<script>`` / ``<img onerror>`` active
  content produces no DOM node and the ``window.__PAB_PWNED__`` tripwire stays
  unset — the escaping is the FIRST line; DOMPurify remains defense in depth.
- **Mobile rule.** At 360 px the thread page keeps no horizontal page scroll
  with the tag-laden output rendered (AGENTS.md mobile rule).
- **HTML inside headings and table cells** (testing-stage coverage additions):
  the hook fires for inline HTML nested in a heading and in GFM table cells —
  both render as literal text — and a table whose cells carry raw HTML still
  gets the post-sanitize ``div.markdown-table`` wrap (the escaping hook and
  the table-wrap step meet exactly there).
- **The issue-text render site** (``#panel-issue`` -> the shared component):
  a bare tag in the ISSUE text — not just node output — renders as literal
  text. The component has 7+ call sites; pinning one non-node-panel site
  proves the contract is component-level, not panel-level.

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

TITLE = "IT node output html escape"

# Tripwire global: ANY active content reaching the live DOM sets it.
PWNED = "window.__PAB_PWNED__"

# The issue-12 shape: a bare tag in prose (inline AND block-level), the quoted
# backtick code span that always rendered fine, a fenced code block carrying
# the same tag (the code path must stay untouched), and two active-content
# attempts for the sanitizer regression check.
_IMPLEMENT = (
    "## Implement summary\n"
    "\n"
    "BARE-INLINE-MARKER the fix renders <button>Click me</button> as text.\n"
    "\n"
    "The quoted `'<button>'` form stays a code span.\n"
    "\n"
    "```html\n"
    "<button>Click me</button>\n"
    "```\n"
    "\n"
    f"<script>{PWNED} = 1</script>\n"
    "\n"
    f'<img src=x onerror="{PWNED} = 1">\n'
)

# The plan panel carries the SAME bare-tag shape in prose (parity — the
# issue's plan-vs-implement difference was content, not code path), PLUS the
# two nested-HTML shapes the testing stage audits: inline HTML inside a
# HEADING, and raw HTML inside a GFM TABLE cell (where the escaping hook and
# the post-sanitize table-wrap step meet — the wrap must survive the escaped
# cell text).
_PLAN = (
    "## Plan\n"
    "\n"
    "PLAN-BARE-MARKER a bare tag <button>Plan click</button> in prose.\n"
    "\n"
    "### HEADING-HTML-MARKER a heading carrying <b>bold</b> inline HTML.\n"
    "\n"
    "| Col A | Col B |\n"
    "| --- | --- |\n"
    "| <button>Cell click</button> | TABLECELL-MARKER |\n"
)

# The ISSUE text render site (the thread page's first panel) goes through the
# SAME shared component — a bare tag there must render as literal text too.
_ISSUE = (
    f"{TITLE} — seeded to audit raw-HTML escaping.\n"
    "\n"
    "ISSUE-BARE-MARKER the issue text renders <button>Issue click</button> as text."
)


@pytest.fixture(scope="module")
def seeded(_client: httpx.Client) -> dict:
    """One thread pinned to a plan+implement pipeline whose state carries the
    tag-laden outputs. Seeded the way the dashboard's own flows write it —
    direct state write + pinned config snapshot (the table-wrap suite).
    ``status: "done"`` is terminal so the page never starts its run poller.
    Teardown removes everything it created."""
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
                    "issue": _ISSUE,
                    "repo": "demo",
                    "plan": _PLAN,
                    "implement_summary": _IMPLEMENT,
                    "gate": None,
                    "feedback": None,
                    "round": 1,
                    "status": "done",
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
                    "name": "it-node-output-html-escape",
                    "config": {
                        "name": "it-node-output-html-escape",
                        "stages": [
                            {"id": "plan", "kind": "plan"},
                            {"id": "implement", "kind": "implement"},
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
    page.wait_for_selector("#panel-plan summary", timeout=30_000)
    page.wait_for_selector("#panel-implement summary", timeout=30_000)


def _open_panel(page, stage: str) -> None:
    page.click(f"#panel-{stage} > summary")
    page.wait_for_selector(f"#panel-{stage}[open]", timeout=5_000)


# Audits ONE panel's rendered ``.markdown`` container (scoped — the page
# itself has many real buttons, the toolbar's Copy/Show-raw buttons included;
# only the markdown container's DOM is the contract). ``codes`` carries every
# <code> element's DECODED text (entities like &#39; come back as characters).
_AUDIT_JS = """(selector) => {
    const md = document.querySelector(selector);
    if (!md) return null;
    return {
        realButtons: md.querySelectorAll('button').length,
        bolds: md.querySelectorAll('b').length,
        scripts: md.querySelectorAll('script').length,
        onerror: md.querySelectorAll('[onerror]').length,
        tables: md.querySelectorAll('table').length,
        wrappedTables: md.querySelectorAll('.markdown-table > table').length,
        pwned: window.__PAB_PWNED__ !== undefined,
        text: md.textContent,
        html: md.innerHTML,
        codes: [...md.querySelectorAll('code')].map(c => c.textContent),
    };
}"""


def _audit_markdown(page, stage: str) -> dict:
    """Open the stage's panel, wait for the effect's upgrade from the SSR
    <pre> fallback to the rendered ``.markdown`` div, and audit it."""
    _open_panel(page, stage)
    page.wait_for_selector(f"#panel-{stage} .markdown", timeout=15_000)
    audit = page.evaluate(_AUDIT_JS, f"#panel-{stage} .markdown")
    assert audit is not None, f"no .markdown container in panel-{stage}"
    return audit


def test_implement_panel_bare_tag_renders_as_literal_text(page, seeded):
    """THE issue (implement, issue 12): a bare ``<button>Click me</button>``
    in the output prose renders as LITERAL TEXT — no real ``button`` element
    inside the markdown container — while the backtick code span and the
    fenced code block keep rendering as code (no double-escaping)."""
    _open_thread(page, seeded)
    audit = _audit_markdown(page, "implement")

    # The broken-rendering shape: no live element, the tag visible as text.
    assert audit["realButtons"] == 0, (
        f"real <button> elements in the markdown container: {audit}"
    )
    assert "<button>Click me</button>" in audit["text"], (
        f"literal tag text missing from the panel: {audit['text']!r}"
    )
    assert "BARE-INLINE-MARKER" in audit["text"]

    # Code paths untouched: the fence shows the tag exactly once as code
    # text, the quoted code span renders as <code> — and nothing got double
    # escaped on the way (&amp;lt; in the HTML / &lt; in the decoded text).
    fence_codes = [c for c in audit["codes"] if "<button>Click me</button>" in c]
    assert len(fence_codes) == 1, (
        f"expected the fenced block to carry the tag once as code: {audit['codes']}"
    )
    span_codes = [c for c in audit["codes"] if "<button>" in c and "'" in c]
    assert len(span_codes) == 1, (
        f"expected the quoted '<button>' code span: {audit['codes']}"
    )
    assert "&amp;lt;" not in audit["html"], f"double-escaped HTML: {audit['html']!r}"
    assert "&lt;" not in audit["text"], (
        f"double-escaped literal text: {audit['text']!r}"
    )


def test_plan_panel_bare_tag_renders_as_literal_text(page, seeded):
    """PARITY (the issue's plan-vs-implement observation): the plan output
    goes through the SAME component, so the same bare tag renders as literal
    text there too — no real element, tag text visible."""
    _open_thread(page, seeded)
    audit = _audit_markdown(page, "plan")

    assert audit["realButtons"] == 0, (
        f"real <button> elements in the markdown container: {audit}"
    )
    assert "<button>Plan click</button>" in audit["text"], (
        f"literal tag text missing from the plan panel: {audit['text']!r}"
    )
    assert "PLAN-BARE-MARKER" in audit["text"]


def test_sanitizer_active_content_never_reaches_dom(page, seeded):
    """The sanitizer contract of the changed pipeline: with the escaping hook
    in front, the seeded ``<script>`` and ``<img onerror>`` still produce NO
    DOM node (the tag text is visible instead) and the tripwire global stays
    unset — DOMPurify remains as defense in depth."""
    _open_thread(page, seeded)
    audit = _audit_markdown(page, "implement")

    assert audit["scripts"] == 0, f"script elements in the DOM: {audit}"
    assert audit["onerror"] == 0, f"onerror attributes in the DOM: {audit}"
    assert audit["pwned"] is False, "active content EXECUTED — tripwire set"
    # The escaped active content is visible AS TEXT (the hook's output).
    assert f"<script>{PWNED} = 1</script>" in audit["text"]
    assert f'<img src=x onerror="{PWNED} = 1">' in audit["text"]


def test_thread_page_no_horizontal_scroll_at_360(page, seeded):
    """AGENTS.md mobile rule: with the tag-laden output rendered, the thread
    page keeps no horizontal page scroll at 360 px (the fenced block scrolls
    inside its own ``overflow-x: auto`` container, the escaped prose wraps)."""
    _open_thread(page, seeded)
    page.set_viewport_size({"width": 360, "height": 844})
    try:
        _open_panel(page, "implement")
        page.wait_for_selector("#panel-implement .markdown", timeout=15_000)
        scroll = page.evaluate(
            "() => ({w: document.documentElement.scrollWidth, "
            "c: document.documentElement.clientWidth})"
        )
        assert scroll["w"] <= scroll["c"] + 1, f"horizontal page scroll: {scroll}"
    finally:
        page.set_viewport_size({"width": 1280, "height": 800})


def test_plan_panel_heading_html_renders_as_text(page, seeded):
    """The hook covers inline HTML nested in a HEADING (testing-stage coverage
    addition): ``<b>`` inside a heading renders as LITERAL TEXT — no real
    ``b`` element in the container — while the heading itself still renders
    as a heading carrying the marker."""
    _open_thread(page, seeded)
    # Open+audit FIRST (the panel is a collapsed <details> — its content is
    # hidden until opened, so no inner-element wait may precede _audit_markdown).
    audit = _audit_markdown(page, "plan")

    assert audit["bolds"] == 0, (
        f"real <b> elements in the markdown container: {audit}"
    )
    assert "HEADING-HTML-MARKER" in audit["text"]
    assert "<b>bold</b>" in audit["text"], (
        f"literal heading tag text missing: {audit['text']!r}"
    )
    # The heading renders AS a heading (the hook escapes its inline HTML
    # without demoting the heading token itself).
    heading_text = page.evaluate(
        "() => document.querySelector('#panel-plan .markdown h3')?.textContent"
    )
    assert heading_text is not None and "HEADING-HTML-MARKER" in heading_text, (
        f"heading lost its marker: {heading_text!r}"
    )


def test_plan_panel_table_cell_html_renders_as_text_and_stays_wrapped(
    page, seeded
):
    """HTML inside GFM TABLE CELLS goes through the same hook — AND the
    post-sanitize table-wrap step must still wrap the table (testing-stage
    coverage addition: the escaping hook and the wrap loop meet exactly here;
    escaped cell text must not break ``div.markdown-table > table``)."""
    _open_thread(page, seeded)
    # Open+audit FIRST (the panel is a collapsed <details> — its content is
    # hidden until opened, so no inner-element wait may precede _audit_markdown).
    audit = _audit_markdown(page, "plan")

    assert audit["realButtons"] == 0, (
        f"real <button> elements in the markdown container: {audit}"
    )
    assert "<button>Cell click</button>" in audit["text"], (
        f"literal cell tag text missing: {audit['text']!r}"
    )
    assert "TABLECELL-MARKER" in audit["text"], "table cell content lost"
    assert audit["tables"] >= 1, f"no table rendered: {audit}"
    assert audit["wrappedTables"] == audit["tables"], (
        f"table with HTML cells not wrapped in div.markdown-table: {audit}"
    )


def test_issue_panel_bare_tag_renders_as_literal_text(page, seeded):
    """The ISSUE-text render site (``#panel-issue`` -> the shared Markdown):
    a bare tag in the issue description — not just node output — renders as
    LITERAL TEXT. Pins that the contract is COMPONENT-level (every one of the
    shared component's call sites), not panel-level."""
    _open_thread(page, seeded)
    audit = _audit_markdown(page, "issue")

    assert audit["realButtons"] == 0, (
        f"real <button> elements in the issue markdown: {audit}"
    )
    assert "<button>Issue click</button>" in audit["text"], (
        f"literal tag text missing from the issue panel: {audit['text']!r}"
    )
    assert "ISSUE-BARE-MARKER" in audit["text"]
