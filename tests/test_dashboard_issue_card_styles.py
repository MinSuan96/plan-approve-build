"""Static pins for issue #26's two issue-card fixes (source-level contract).

The live suite (``tests/live/test_dashboard_issue_card_mobile.py``) proves
the rendered behavior against a booted stack at 360 px and 1280 px; these
pins catch drift when the live gate is closed:

- the stacked-card select checkbox keeps a comfortable gap from the card's
  right border (issue #26: the 0.75rem inset + cell padding hugged the
  rounded corner) — the inset must stay >= 1rem;
- the single-line truncation rule for ``td.col-issue > .col-issue-text``
  lives INSIDE the ``@container (width < 640px)`` block (nowrap + ellipsis +
  ``min-inline-size: 0``) and nowhere outside it: the desktop table keeps
  PR #47's wrapping behavior (nowrap there re-stretched the auto-layout
  table — the no-horizontal-scroll regression);
- every long-title render site wraps its text in the ``.col-issue-text``
  hook (IssueLabel covers the All-issues/drafts/attention tables; the queue
  component's Active + Waiting tables render their titles directly).
"""

from __future__ import annotations

import re
from pathlib import Path

_DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard"
_ISSUES_PAGE = _DASHBOARD / "app" / "issues" / "page.tsx"
_QUEUE_COMPONENT = _DASHBOARD / "components" / "issue-queue.tsx"
GLOBALS_CSS = _DASHBOARD / "app" / "globals.css"


def _container_block(css: str) -> tuple[str, str]:
    """(body, rest) of the ``@container (width < 640px)`` block — the body
    holds the stacked-card rules, ``rest`` is the css outside the block
    (brace-matched, so nested rules do not confuse the split)."""
    start = css.index("@container (width < 640px)")
    open_brace = css.index("{", start)
    depth = 0
    for i in range(open_brace, len(css)):
        if css[i] == "{":
            depth += 1
        elif css[i] == "}":
            depth -= 1
            if depth == 0:
                return css[open_brace + 1 : i], css[:start] + css[i + 1 :]
    raise AssertionError("unbalanced @container block in globals.css")


def _rule_body(css: str, selector: str) -> str:
    """The declaration block of ``selector`` (first match), braces stripped."""
    m = re.search(rf"{re.escape(selector)}\s*\{{([^}}]*)\}}", css)
    assert m, f"no rule for {selector!r} in the stacked-card css"
    return m.group(1)


def test_stacked_checkbox_inset_keeps_gap_from_card_border() -> None:
    block, _ = _container_block(GLOBALS_CSS.read_text(encoding="utf-8"))
    # The selector must match the desktop column rule's specificity
    # (.table-wrap tbody td.col-select) so the overrides below win the
    # cascade — the bare .table-wrap td.col-select loses to it.
    body = _rule_body(block, ".table-wrap tbody td.col-select")
    m = re.search(r"inset-inline-end:\s*([\d.]+)rem", body)
    assert m, (
        "the stacked-card checkbox rule must position itself with "
        "inset-inline-end (the logical property the card layout uses)"
    )
    inset = float(m.group(1))
    assert inset >= 1.0, (
        f"the stacked-card checkbox sits {inset}rem from the card's right "
        "edge — issue #26: it hugged the rounded corner at 0.75rem; keep "
        "the inset >= 1rem"
    )
    # The desktop column rule's inline-size: 1% would collapse the
    # absolutely positioned cell to its padding (border-box) and let the
    # checkbox overflow it — the stacked rule must reset the width.
    assert "inline-size: auto" in body, (
        "the stacked-card checkbox rule must reset inline-size to auto — "
        "the desktop column's 1% collapses the cell and overflows the "
        "checkbox past its padding"
    )


def test_stacked_title_truncation_scoped_to_container_block() -> None:
    css = GLOBALS_CSS.read_text(encoding="utf-8")
    block, rest = _container_block(css)
    body = _rule_body(block, ".table-wrap td.col-issue > .col-issue-text")
    for declaration in (
        "min-inline-size: 0",
        "white-space: nowrap",
        "overflow: hidden",
        "text-overflow: ellipsis",
    ):
        assert declaration in body, (
            f"the card title truncation rule is missing '{declaration}' — "
            "the long title must ellipsize on ONE line inside the card"
        )
    # Desktop regression guard (PR #47): the truncation must not leak
    # outside the stacked-card container — nowrap on the desktop table
    # would re-stretch the auto-layout columns.
    assert ".col-issue-text" not in rest, (
        "the title truncation must stay inside @container (width < 640px) — "
        "the desktop table keeps its wrapping behavior"
    )


def test_long_title_sites_wrap_in_col_issue_text_hook() -> None:
    page = _ISSUES_PAGE.read_text(encoding="utf-8")
    queue = _QUEUE_COMPONENT.read_text(encoding="utf-8")
    # IssueLabel renders every All-issues/drafts/attention title through the
    # hook — one span covers all three tables.
    assert '<span className="col-issue-text">{text}</span>' in page, (
        "IssueLabel must wrap its text in the .col-issue-text hook — the "
        "stacked-card rule has nothing to truncate otherwise"
    )
    # The queue sections render their titles directly: the Active table and
    # the Waiting table (the fixed short fallbacks need no hook).
    assert queue.count('<span className="col-issue-text">{r.title}</span>') == 2, (
        "the Active + Waiting tables must wrap their r.title branches in "
        "the .col-issue-text hook"
    )
