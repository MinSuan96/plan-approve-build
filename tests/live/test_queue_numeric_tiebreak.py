"""LIVE — the queue snapshot's NUMERIC tie-break (``compareQueueOrder``).

The worker's dispatch sort (``queue_worker.py::_queue_sort_key``) and the
dashboard's client mirror (``dashboard/lib/queue.ts::compareQueueOrder``)
must agree: on an identical ``enqueued_at``, numeric thread ids sort
NUMERICALLY ("9" before "10" — not lexicographically), anything else falls
back to the lexicographic id compare. The PYTHON side is unit-tested in
``tests/test_queue.py``; this module pins the TS side over HTTP — the
``/api/queue`` route ranks items with the comparator, and the queue page's
"#N" position badges (and the thread page's "position N of M" banner) come
from those same ranks.

Boot the stack per :mod:`tests.live.conftest`, THEN the dashboard from the
checkout under test pointed at the SAME stack::

    cd dashboard
    $env:AEGRA_URL="http://127.0.0.1:2027"; $env:DASHBOARD_PASSWORD="<pw>"
    npm run dev -- --port 3123

Run with the live gate open::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run pytest tests/live/test_queue_numeric_tiebreak.py -q

Skips without ``PAB_DASHBOARD_PASSWORD`` or a reachable dashboard — the
same gate as the other dashboard live modules. No browser needed: the
comparator runs in the route handler, so plain HTTP through the login proxy
covers it.
"""

from __future__ import annotations

import os

import httpx
import pytest

from tests.live.conftest import STACK_URL as STACK

QUEUE_NS = ["pipeline", "queue"]
# One FIXED, old timestamp for every seeded item: the ranking then depends
# ONLY on the id tie-break (everything else sorts after the current-time
# items any earlier test might have left behind — which we remove anyway).
SAME = "2026-01-01T00:00:00Z"

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

SESSION_COOKIE = "pab_session"


@pytest.fixture(scope="module")
def api(_client: httpx.Client) -> httpx.Client:
    """The session client, logged into the dashboard (the proxy gates every
    route except the login surface). Skips when the dashboard is not
    reachable or no password is configured — same gate as the sibling
    dashboard modules."""
    try:
        probe = httpx.get(f"{DASHBOARD_URL}/login", timeout=5)
        reachable = probe.status_code == 200
    except Exception:  # noqa: BLE001
        reachable = False
    if not reachable:
        pytest.skip(f"dashboard not reachable at {DASHBOARD_URL} — see module docstring")
    if not DASHBOARD_PASSWORD:
        pytest.skip("PAB_DASHBOARD_PASSWORD not set — see module docstring")
    r = _client.post(f"{DASHBOARD_URL}/api/login", json={"password": DASHBOARD_PASSWORD})
    assert r.status_code == 200, f"dashboard login failed: {r.status_code} {r.text[:200]}"
    return _client


# -- helpers -------------------------------------------------------------------


def _clear_queue(client: httpx.Client) -> None:
    """Remove every queue item (the suite runs sequentially and no worker
    runs against this stack, so a clean namespace makes the ranks absolute)."""
    r = client.post(f"{STACK}/store/items/search", json={"namespace_prefix": QUEUE_NS, "limit": 500})
    assert r.status_code < 300, r.text
    for item in r.json().get("items", []):
        client.request("DELETE", f"{STACK}/store/items", json={"namespace": QUEUE_NS, "key": item["key"]})


def _drop_thread(client: httpx.Client, tid: str) -> None:
    try:
        client.delete(f"{STACK}/threads/{tid}")
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


def _seed_queued(client: httpx.Client, tid: str) -> None:
    """A pipeline thread + its queue item, both under the given id."""
    _drop_thread(client, tid)
    r = client.post(
        f"{STACK}/threads",
        json={"threadId": tid, "metadata": {"graph": "pipeline", "graph_id": "pipeline"}, "ifExists": "raise"},
    )
    assert r.status_code < 300, f"thread create failed: {r.status_code} {r.text}"
    s = client.post(
        f"{STACK}/threads/{tid}/state",
        json={"values": {"title": f"IT tie-break {tid}", "issue": "Seeded.", "repo": "demo", "status": "queued"}},
    )
    assert s.status_code < 300, f"state write failed: {s.status_code} {s.text}"
    q = client.put(
        f"{STACK}/store/items",
        json={"namespace": QUEUE_NS, "key": tid, "value": {"enqueued_at": SAME}},
    )
    assert q.status_code < 300, f"queue item write failed: {q.status_code} {q.text}"


def _ranks(client: httpx.Client) -> dict[str, int]:
    r = client.get(f"{DASHBOARD_URL}/api/queue", timeout=60)
    assert r.status_code == 200, f"/api/queue failed: {r.status_code} {r.text[:300]}"
    return {row["thread_id"]: row["position"] for row in r.json().get("items", [])}


# -- the contract --------------------------------------------------------------


def test_identical_enqueue_time_numeric_ids_rank_numerically(api: httpx.Client) -> None:
    """THE tie-break: identical ``enqueued_at`` — the numeric ids "9" and
    "10" rank NUMERICALLY ("9" position 1, "10" position 2), not
    lexicographically ("10" would win that compare as a string)."""
    ids = ["9", "10"]
    _clear_queue(api)
    for tid in ids:
        _seed_queued(api, tid)
    try:
        ranks = _ranks(api)
        assert ranks.get("9") == 1, ranks
        assert ranks.get("10") == 2, ranks
    finally:
        for tid in ids:
            api.request("DELETE", f"{STACK}/store/items", json={"namespace": QUEUE_NS, "key": tid})
            _drop_thread(api, tid)


def test_identical_enqueue_time_non_numeric_ids_keep_lexicographic_rank(api: httpx.Client) -> None:
    """The fallback branch: non-numeric ids on an identical ``enqueued_at``
    keep the lexicographic tie-break ("alpha" before "beta") — the numeric
    rule applies only when BOTH ids are digits."""
    ids = ["alpha", "beta"]
    _clear_queue(api)
    for tid in ids:
        _seed_queued(api, tid)
    try:
        ranks = _ranks(api)
        assert ranks.get("alpha") == 1, ranks
        assert ranks.get("beta") == 2, ranks
    finally:
        for tid in ids:
            api.request("DELETE", f"{STACK}/store/items", json={"namespace": QUEUE_NS, "key": tid})
            _drop_thread(api, tid)
