"""Static pin for the issues page's desktop/mobile pipeline column labels.

The /issues table stacks into cards below 640 px, where each card's label is
injected by ``dashboard/app/globals.css`` via ``::before`` content rules keyed
on the cell's hook class. The issues page's desktop header reads "Pipeline"
(``app/issues/page.tsx``), so its mobile label must too — the original bug had
the stacked card say "Config:" because the cell reused the queue sections'
``col-config`` hook (whose desktop header literally reads "Config").

The live suite (``tests/live/test_dashboard_issue_pipeline_filter.py``) proves
the rendered behavior against a running stack; this test pins the source-level
contract so the hook/label pairing cannot drift when the live gate is closed:

- the issues page's config cell carries ``col-pipeline`` — never ``col-config``;
- globals.css injects "Pipeline: " for ``td.col-pipeline``;
- the consolidated page's queue sections use the SAME ``col-pipeline`` hook +
  "Pipeline: " label — their desktop headers read "Pipeline" (the queue
  sections' old ``col-config`` / "Config:" pairing is retired: no component
  carries the hook anymore).
"""

from __future__ import annotations

import re
from pathlib import Path

_DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard"
_ISSUES_PAGE = _DASHBOARD / "app" / "issues" / "page.tsx"
_QUEUE_COMPONENT = _DASHBOARD / "components" / "issue-queue.tsx"
_GLOBALS_CSS = _DASHBOARD / "app" / "globals.css"


def _before_content(css: str, column: str) -> str | None:
    """The ``content`` string the stacked-card rule injects for ``column``."""
    m = re.search(
        rf'\.table-wrap td\.{column}::before\s*\{{\s*content:\s*"([^"]*)"',
        css,
    )
    return m.group(1) if m else None


def test_issues_page_pipeline_cell_uses_col_pipeline_hook() -> None:
    page = _ISSUES_PAGE.read_text(encoding="utf-8")
    assert 'className="col-pipeline"' in page, (
        "the issues page's config cell must carry the col-pipeline hook — the "
        "stacked-card label is injected via the matching globals.css rule"
    )
    assert "col-config" not in page, (
        "the All issues table must not reuse the queue sections' col-config hook — "
        "that renders the 'Config:' mobile label under the 'Pipeline' header"
    )
    assert '<th scope="col">Pipeline</th>' in page, (
        "the desktop header must read Pipeline — the mobile label matches it"
    )


def test_queue_is_consolidated_into_issues_page() -> None:
    queue_page = (_DASHBOARD / "app" / "queue" / "page.tsx").read_text(encoding="utf-8")
    issues_page = _ISSUES_PAGE.read_text(encoding="utf-8")
    assert 'redirect("/issues#waiting")' in queue_page
    assert '"use client"' not in queue_page
    for heading in ("draft-heading", "all-issues-heading"):
        assert f'id="{heading}"' in issues_page
    queue = _QUEUE_COMPONENT.read_text(encoding="utf-8")
    for heading in ("active-heading", "waiting-heading"):
        assert f'id="{heading}"' in queue
    # The /queue redirect and the thread page's "View the queue" banner both
    # target the fragment #waiting — the Waiting SECTION must carry the id
    # itself (the h2's waiting-heading is for aria-labelledby only). A dangling
    # fragment loads /issues at the top and never scrolls to the section.
    assert 'id="waiting"' in queue
    shell = (_DASHBOARD / "components" / "shell.tsx").read_text(encoding="utf-8")
    assert '{ href: "/queue", label: "Queue" }' not in shell


def test_globals_css_stacked_labels_match_desktop_headers() -> None:
    css = _GLOBALS_CSS.read_text(encoding="utf-8")
    assert _before_content(css, "col-pipeline") == "Pipeline: ", (
        "globals.css must inject 'Pipeline: ' for td.col-pipeline (the issues "
        "page's desktop header)"
    )
    # The consolidated page's queue sections moved onto the same hook and
    # label as the All issues table (their desktop headers read "Pipeline",
    # so their mobile cards must too) — the col-config pairing is retired:
    # no component carries the hook, and globals.css no longer has its
    # stacked-card rule.
    queue = _QUEUE_COMPONENT.read_text(encoding="utf-8")
    assert 'className="col-pipeline"' in queue, (
        "the queue sections' cells must carry the col-pipeline hook"
    )
    assert "col-config" not in queue, (
        "the queue sections must not carry the retired col-config hook — "
        "their desktop headers read Pipeline, so their mobile label comes "
        "from the col-pipeline rule"
    )
    assert '<th scope="col">Pipeline</th>' in queue, (
        "the queue sections' desktop headers read Pipeline"
    )
    assert "col-config" not in css, (
        "globals.css must not keep the col-config stacked-card rule — the "
        "queue sections moved to col-pipeline"
    )
