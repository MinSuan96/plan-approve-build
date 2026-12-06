"""Run-activity events: every executor appends one to ``state.timeline``.

The timeline is checkpointed state (append-only reducer), so the dashboard
renders the full history of a thread — first run included — without having
to replay SSE streams.
"""

from __future__ import annotations

from datetime import datetime, timezone


def timeline_event(node: str, delta: dict) -> dict:
    """Build one run-activity row: which stage produced it, when, and its
    curated output (status / gate decision — not full payloads)."""
    return {
        "node": node,
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "delta": delta,
    }