"""Export the built-in pipeline default to the dashboard's JSON fixture.

The dashboard's ``DEFAULT_PIPELINE_CONFIG`` (``dashboard/lib/pipeline.ts``)
is a GENERATED mirror of ``DEFAULT_PIPELINE_CONFIG`` in
``pipeline_schema.py`` — the Python schema is the single source of truth, so
changing the baseline in Python and forgetting the TS side can no longer
happen silently. ``tests/test_default_fixture.py`` fails on drift;
regenerate with:

    uv run python -m plan_approve_build.export_default

The dump excludes ``None`` fields and fields equal to their schema default
(``optional: false``, an all-default ``gate``, ...): the TS schema treats
everything missing as its default, so the fixture stays minimal and
review-friendly. The server re-validates whatever the dashboard writes, so a
malformed fixture fails loudly on the next run instead of corrupting it.
"""

from __future__ import annotations

import json
from pathlib import Path

from plan_approve_build.pipeline_schema import DEFAULT_PIPELINE_CONFIG

# Repo root: <root>/src/plan_approve_build/export_default.py -> parents[2].
_REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_PATH = _REPO_ROOT / "dashboard" / "lib" / "default-pipeline.json"


def fixture_payload() -> dict:
    """The fixture content as JSON-serializable data (shared with the drift
    test, so the dump flags can never diverge between generating and
    checking)."""
    return DEFAULT_PIPELINE_CONFIG.model_dump(
        mode="json", exclude_none=True, exclude_defaults=True
    )


def export_fixture(path: Path | str | None = None) -> Path:
    """Write the fixture (default: ``FIXTURE_PATH``) and return its path."""
    target = Path(path) if path is not None else FIXTURE_PATH
    target.write_text(json.dumps(fixture_payload(), indent=2) + "\n", encoding="utf-8")
    return target


def main() -> None:
    print(f"wrote {export_fixture()}")


if __name__ == "__main__":
    main()
