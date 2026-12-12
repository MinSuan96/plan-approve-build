"""Static pin for the issues page's desktop/mobile pipeline column labels.

The /issues table stacks into cards below 640 px, where each card's label is
injected by ``dashboard/app/globals.css`` via ``::before`` content rules keyed
on the cell's hook class. The issues page's desktop header reads "Pipeline"
(``app/issues/page.tsx``), so its mobile label must too — the original bug had
the stacked card say "Config:" because the cell reused the queue page's
``col-config`` hook (whose desktop header literally reads "Config").

The live suite (``tests/live/test_dashboard_issue_pipeline_filter.py``) proves
the rendered behavior against a running stack; this test pins the source-level
contract so the hook/label pairing cannot drift when the live gate is closed:

- the issues page's config cell carries ``col-pipeline`` — never ``col-config``;
- globals.css injects "Pipeline: " for ``td.col-pipeline``;
- the queue page keeps ``col-config`` + "Config: " (its headers say "Config").
"""

from __future__ import annotations

import re
from pathlib import Path

_DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard"
_ISSUES_PAGE = _DASHBOARD / "app" / "issues" / "page.tsx"
_QUEUE_PAGE = _DASHBOARD / "app" / "queue" / "page.tsx"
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
        "the issues page must not reuse the queue page's col-config hook — "
        "that renders the 'Config:' mobile label under the 'Pipeline' header"
    )
    assert '<th scope="col">Pipeline</th>' in page, (
        "the desktop header must read Pipeline — the mobile label matches it"
    )


def test_globals_css_stacked_labels_match_desktop_headers() -> None:
    css = _GLOBALS_CSS.read_text(encoding="utf-8")
    assert _before_content(css, "col-pipeline") == "Pipeline: ", (
        "globals.css must inject 'Pipeline: ' for td.col-pipeline (the issues "
        "page's desktop header)"
    )
    # The queue page keeps its own hook and label: its desktop headers say
    # "Config", so its mobile card must keep saying "Config:".
    queue = _QUEUE_PAGE.read_text(encoding="utf-8")
    assert 'className="col-config"' in queue, (
        "the queue page's cells must keep the col-config hook"
    )
    assert '<th scope="col">Config</th>' in queue, (
        "the queue page's desktop headers read Config"
    )
    assert _before_content(css, "col-config") == "Config: ", (
        "the queue page's 'Config:' mobile label must stay untouched — the "
        "issues-page fix is scoped via its own col-pipeline rule"
    )
