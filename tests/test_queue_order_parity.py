"""Cross-language parity for the queue ORDER rule (ARCHITECTURE.md §Issue
queue: "the rule is identical in all three comparators").

The dispatcher sorts with ``queue_worker.py::_queue_sort_key`` (Python); the
queue page's ranks and the thread page's position banner sort with
``dashboard/lib/queue.ts::compareQueueOrder`` (TypeScript, run under Node's
type stripping — no build step needed). A divergence means the user SEES one
order while the dispatcher runs another — e.g. the malformed-``order``
tolerance: a rank is an integer OR an integer-valued float (JSON has a single
Number type — a raw-written 2.0 reaches Python as float 2.0, which the worker
accepts via ``float.is_integer()``, and JS's JSON.parse as the integer 2,
which the comparator ranks), so a malformed ``order`` (non-integer float /
string / bool / null) must fall to the FIFO block on BOTH sides (before the
fix the TS comparator accepted ANY finite number and sorted ``order: 2.5``
into the ordered block the worker never saw).

The test sorts ONE case list through both comparators and asserts the exact
same dispatch order. Node is a dev dependency of the dashboard — when it is
not on PATH the parity check skips (the Python side keeps its own pin in
``tests/test_queue.py::test_malformed_order_is_ignored``).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from plan_approve_build.queue_worker import _queue_sort_key

_REPO = Path(__file__).resolve().parents[1]
_QUEUE_TS = _REPO / "dashboard" / "lib" / "queue.ts"

# The case list: (store value, thread id). Shapes covered —
# - plain FIFO items (no ``order``), distinct + equal ``enqueued_at``;
# - ordered items: a decision re-queued at the top (order 0 + resume), the
#   materialized 1..N ranks, a negative rank;
# - MALFORMED orders (float / string / bool / null) — not ranks on either
#   side, the items fall to the FIFO block;
# - missing / empty ``enqueued_at``;
# - id shapes the two collations agree on: numeric ("9" before "10"),
#   alphabetic, uuid-shaped (hyphens at fixed positions — production ids;
#   the first difference between two uuids is always a hex char, where
#   ICU's localeCompare and Python's codepoint compare agree).
_CASES: list[tuple[dict, str]] = [
    ({"enqueued_at": "2026-01-01T00:00:03Z"}, "uuid-a1"),
    ({"enqueued_at": "2026-01-01T00:00:01Z"}, "uuid-b2"),
    ({"enqueued_at": "2026-01-01T00:00:02Z"}, "9"),
    ({"enqueued_at": "2026-01-01T00:00:02Z"}, "10"),
    ({"enqueued_at": "2026-01-01T00:00:02Z"}, "abc"),
    # decision items at the top (order 0), tie broken by enqueued_at
    (
        {"enqueued_at": "2026-01-01T00:00:09Z", "order": 0, "resume": {"action": "continue"}},
        "dec9",
    ),
    (
        {"enqueued_at": "2026-01-01T00:00:08Z", "order": 0, "resume": {"action": "approve"}},
        "dec8",
    ),
    # materialized manual ranks + a negative one
    ({"enqueued_at": "2026-01-01T00:00:00Z", "order": 2}, "ord2"),
    ({"enqueued_at": "2026-01-01T00:00:00Z", "order": 1}, "ord1"),
    ({"enqueued_at": "2026-01-01T00:00:00Z", "order": -5}, "ordneg"),
    # an INTEGER-VALUED FLOAT is a rank on BOTH sides: JSON has a single
    # Number type — a raw-write 2.0 reaches Python as float 2.0 (the worker
    # must accept it: ``float.is_integer()``) but JS's JSON.parse collapses
    # it to the integer 2 (which the comparator ranks). The TS side cannot
    # tell 2.0 from 2 — the worker is the side that must relax. Ties with
    # ord2's rank 2 break on enqueued_at (…00 before …09) on BOTH sides.
    ({"enqueued_at": "2026-01-01T00:00:09Z", "order": 2.0}, "fltint"),
    # malformed orders — NOT ranks: these items sort with the FIFO block
    # (2.5 is not integer-valued — malformed on both sides)
    ({"enqueued_at": "2026-01-01T00:00:04Z", "order": 2.5}, "flt"),
    ({"enqueued_at": "2026-01-01T00:00:05Z", "order": "3"}, "str"),
    ({"enqueued_at": "2026-01-01T00:00:06Z", "order": True}, "bool"),
    ({"enqueued_at": "2026-01-01T00:00:07Z", "order": None}, "null"),
    # missing / empty enqueued_at (both stringify to "" — FIFO head ties
    # fall through to the id compare)
    ({}, "nots"),
    ({"enqueued_at": ""}, "ets"),
]

_NODE = shutil.which("node")

# The TS side: the SAME call shape the /api/queue route and the thread page's
# position banner use (stringified enqueued_at, raw ``order`` through the
# comparator's own integer check), sorted with Array#sort (stable, like
# Python's sorted — and every case's key is unique, so stability never
# decides anything). The case list rides a temp file (argv quoting of JSON
# is platform folklore).
_NODE_SCRIPT = """
import { readFileSync } from "node:fs";
import { compareQueueOrder } from "{queue_uri}";
const items = JSON.parse(readFileSync(process.argv[1], "utf8"));
const ordered = [...items].sort((a, b) =>
  compareQueueOrder(
    String(a.value.enqueued_at ?? ""),
    String(a.thread_id),
    String(b.value.enqueued_at ?? ""),
    String(b.thread_id),
    a.value.order,
    b.value.order,
  ),
);
process.stdout.write(JSON.stringify(ordered.map((i) => i.thread_id)));
"""


def _ts_order(cases: list[tuple[dict, str]]) -> list[str]:
    """The case list sorted by the TS comparator (under Node)."""
    # Round-trip through JSON FIRST: both sides must see the exact same
    # values (bool stays bool, None stays null, 2.5 stays a float).
    payload = json.loads(json.dumps([{"value": v, "thread_id": t} for v, t in cases]))
    script = _NODE_SCRIPT.replace("{queue_uri}", _QUEUE_TS.as_uri())
    with tempfile.NamedTemporaryFile(
        "w", suffix=".json", delete=False, encoding="utf-8"
    ) as fh:
        json.dump(payload, fh)
        path = fh.name
    try:
        proc = subprocess.run(  # noqa: S603 — the repo's own TS module, fixed args
            [_NODE, "--input-type=module", "-e", script, path],
            capture_output=True,
            text=True,
            timeout=60,
            cwd=str(_REPO),
        )
        assert proc.returncode == 0, f"node failed: {proc.stderr}"
        return json.loads(proc.stdout)
    finally:
        Path(path).unlink(missing_ok=True)


def _py_order(cases: list[tuple[dict, str]]) -> list[str]:
    """The same case list sorted by the worker's dispatch key."""
    return [
        thread_id
        for thread_id, _ in sorted(
            ((tid, val) for val, tid in cases),
            key=lambda pair: _queue_sort_key(pair[1], pair[0]),
        )
    ]


@pytest.mark.skipif(_NODE is None, reason="node not on PATH (dashboard dev dependency)")
def test_comparators_agree_on_the_dispatch_order() -> None:
    """The worker's and the dashboard's order rules produce the SAME sequence
    for every item shape — ranks first (integer values, int or integer-valued
    float), FIFO by enqueued_at,
    numeric-id tie-breaks, malformed values tolerated identically."""
    ts = _ts_order(_CASES)
    py = _py_order(_CASES)
    assert ts == py, (
        "the dashboard comparator and the worker disagree on the dispatch "
        f"order:\n  ts: {ts}\n  py: {py}"
    )


@pytest.mark.skipif(_NODE is None, reason="node not on PATH (dashboard dev dependency)")
def test_malformed_order_falls_to_the_fifo_block_on_both_sides() -> None:
    """The regression this file exists for: an item whose ``order`` is a
    float (2.5) is NOT a rank — the TS comparator used to accept any finite
    number and sorted it AHEAD of the FIFO block the worker placed it in.
    Both sides must rank it with the unordered items (FIFO by enqueued_at)."""
    cases = [
        ({"enqueued_at": "2026-01-01T00:00:09Z", "order": 2.5}, "flt"),
        ({"enqueued_at": "2026-01-01T00:00:01Z"}, "fifoearly"),
        ({"enqueued_at": "2026-01-01T00:00:05Z"}, "filolate"),
    ]
    assert _ts_order(cases) == _py_order(cases) == ["fifoearly", "filolate", "flt"]
