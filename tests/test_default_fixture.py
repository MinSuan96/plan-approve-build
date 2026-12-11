"""The dashboard's built-in pipeline mirror is a GENERATED fixture
(``dashboard/lib/default-pipeline.json``, via ``plan_approve_build.export_default``)
— the Python ``DEFAULT_PIPELINE_CONFIG`` is the single source of truth. This
test fails when the fixture drifts from the code default, so changing the
baseline pipeline without regenerating the TS mirror cannot pass silently.
Regenerate with:

    uv run python -m plan_approve_build.export_default
"""

from __future__ import annotations

import json

from plan_approve_build.export_default import FIXTURE_PATH, fixture_payload


def test_dashboard_fixture_matches_python_default() -> None:
    assert FIXTURE_PATH.exists(), (
        f"missing {FIXTURE_PATH} — run `uv run python -m plan_approve_build.export_default`"
    )
    stored = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    assert stored == fixture_payload(), (
        "the dashboard fixture drifted from DEFAULT_PIPELINE_CONFIG — run "
        "`uv run python -m plan_approve_build.export_default` and commit the result"
    )
