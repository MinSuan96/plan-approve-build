"""Unit-suite bootstrap: keep the summary-file poll FAST.

Every agent stage polls for its summary file (the completion signal) at
``SUMMARY_POLL_INTERVAL`` seconds — 3.0 in production. Unit tests must not
wait seconds per stage, so this autouse fixture drops the interval to 10ms
for every test under ``tests/``. (``tests/live`` runs the pipeline inside the
Aegra SERVER process — the patch can't reach it, and live runs keep the
production cadence on purpose: the poll's real timing is part of what they
prove.)
"""

from __future__ import annotations

import pytest

_FAST_POLL_INTERVAL = 0.01


@pytest.fixture(autouse=True)
def fast_summary_poll(monkeypatch):
    from plan_approve_build.nodes import agents

    monkeypatch.setattr(agents, "SUMMARY_POLL_INTERVAL", _FAST_POLL_INTERVAL)
