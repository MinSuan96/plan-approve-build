"""Static pins for the /issues registered-decision status contract.

The live suite (``tests/live/test_dashboard_queue_page.py``) proves the
rendered queue and All issues tables against a running stack. These source
pins keep the presentation contract from drifting when that gate is closed:

- the queue tables that CAN carry a registered decision (Waiting in queue +
  All issues) share the one parsed queued-decision lookup — the In flight
  table renders no decision badge anymore (issue #48: a human-waiting issue
  is not in flight; a registered decision lives under "Waiting in queue");
- a Waiting-in-queue DECISION row shows its badge in the Status column, not
  beside the issue title;
- the lazy-loaded All issues table gives the registered decision precedence
  over the underlying awaiting_gate status; and
- status filtering still reads the pipeline status through ``rowStatus``.
"""

from __future__ import annotations

from pathlib import Path

_DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard"
_QUEUE_LIB = _DASHBOARD / "lib" / "queue.ts"
_QUEUE_COMPONENT = _DASHBOARD / "components" / "issue-queue.tsx"
_ISSUES_PAGE = _DASHBOARD / "app" / "issues" / "page.tsx"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _between(source: str, start: str, end: str) -> str:
    start_at = source.index(start)
    end_at = source.index(end, start_at + len(start))
    return source[start_at:end_at]


def test_queue_tables_share_one_decision_lookup() -> None:
    lib = _read(_QUEUE_LIB)
    component = _read(_QUEUE_COMPONENT)

    assert "export function queuedDecisionByThread(" in lib
    assert "queuedDecisionFromResume(item.resume)" in lib
    assert "const decisionByThread = queuedDecisionByThread(items)" in component
    # ONE lookup site in the queue component: the Waiting-in-queue table.
    # The In flight table renders no decision badge (issue #48: its rows are
    # working/error only — a registered decision's row lives under
    # "Waiting in queue").
    assert component.count("decisionByThread.get(r.thread_id)") == 1


def test_waiting_decision_badge_is_the_status_not_the_issue() -> None:
    source = _read(_QUEUE_COMPONENT)
    waiting = source[source.index('id="waiting"') :]
    issue_cell = _between(
        waiting,
        '<td className="col-issue">',
        '<td className="col-repo">',
    )
    status_cell = _between(
        waiting,
        '<td className="col-status">',
        '<td className="col-timing',
    )

    assert "QueuedDecisionBadge" not in issue_cell
    assert "QueuedDecisionBadge" in status_cell
    assert "StatusBadge" in status_cell
    assert status_cell.index("<QueuedDecisionBadge") < status_cell.index(
        "<StatusBadge"
    )


def test_all_issues_status_prefers_registered_decision_then_row_status() -> None:
    page = _read(_ISSUES_PAGE)
    all_issues = page[page.index('id="all-issues"') :]
    status_cell = _between(
        all_issues,
        '<td className="col-status">',
        '<td className="col-timing',
    )

    assert "const decision = decisionByThread.get(r.thread_id);" in all_issues
    assert "<QueuedDecisionBadge decision={decision} />" in status_cell
    assert "<StatusBadge" in status_cell
    assert status_cell.index("<QueuedDecisionBadge") < status_cell.index(
        "<StatusBadge"
    )
    # The displayed decision is presentation only; filtering and pagination
    # continue to use the underlying pipeline status.
    assert 'status={rowStatus(r)}' in status_cell
    assert "function rowStatus(r: ThreadRow): string" in page
