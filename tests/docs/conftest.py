"""Docs-integrity tests — a SEPARATE profile from the unit suite.

Same pattern as ``tests/live/conftest.py``: the default ``uv run pytest``
run stays green and docs-free by design, so these pure-file consistency
checks (no servers, no booted stack needed) only run with the explicit
gate ``PAB_DOCS=1``::

    # PowerShell
    $env:PAB_DOCS="1"; uv run pytest tests/docs -q

They pin the invariants the docs-consolidation issue established, so a
later issue cannot silently re-break them:

1. no stale references to the pre-consolidation root-level ``ARCHITECTURE.md``
   / ``SETUP.md`` anywhere in the tracked tree (the tests/docs/ directory
   itself is exempt — the scan's needles necessarily live in it);
2. every local markdown link and anchor across every tracked ``.md`` file
   resolves (GitHub slug rules);
3. every numbered section of ``docs/architecture.md`` keeps the issue's
   human/machine split (``### Overview`` + ``### Details``);
4. the architecture test table covers every unit test module and states the
   live-suite module count that ``tests/live/`` actually has;
5. the docs indexes (``docs/README.md``, ``docs/todo/README.md``) link every
   document they claim to index;
6. ``docs/setup.md`` still covers the topics the issue mandated (unit/live
   tests, dev/test/prod servers, OpenCode configuration, MCP servers).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

DOCS_DIR = str(Path(__file__).resolve().parent)
SKIP_REASON = (
    "docs-integrity profile — set PAB_DOCS=1 to run "
    "(see tests/docs/conftest.py; the unit suite stays docs-free by design)"
)


def pytest_collection_modifyitems(config, items):
    """The unit-suite exclusion gate — same shape as tests/live/conftest.py.

    Unless ``PAB_DOCS=1`` is set, every item under ``tests/docs/`` is marked
    skip, so ``uv run pytest`` neither runs nor fails on them."""
    if os.environ.get("PAB_DOCS") == "1":
        return
    skip = pytest.mark.skip(reason=SKIP_REASON)
    for item in items:
        if str(item.path.parent) != DOCS_DIR:
            continue
        item.add_marker(skip)
