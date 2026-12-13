"""LIVE integration tests — the dashboard's ``/api/thread-id`` allocator
route (the numeric thread ids underneath the new-issue flow).

The new-issue page's full call sequence is anchored by
``test_draft_start.py::test_new_issue_submit_sequence_drafts_the_thread``;
these tests prove the ROUTE's contract over HTTP, through the dashboard's
login proxy:

- sequential allocations return the counter's next numbers and PERSIST each
  one (the counter reads ``{"next": 3}`` after allocating 1 and 2 — the
  persistency the issue demands for restarts/redeployments);
- a stale counter (seeded below existing threads) skips past the occupied
  numbers;
- parallel allocations return DISTINCT ids (the route serializes within the
  process — two concurrent requests never read the same counter value);
- a thread created with an allocated id appears correctly in
  ``/api/issues`` (the batch list the issues page uses).

Boot the stack per :mod:`tests.live.conftest` (Postgres 5433, mock OpenCode
4100, Aegra 2027), THEN the dashboard from the checkout under test, pointed
at the SAME stack (see the sibling modules' docstrings for the exact
commands). No browser needed — pure HTTP through the dashboard's login
proxy::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run pytest tests/live/test_dashboard_thread_id_api.py -q

Without ``PAB_DASHBOARD_PASSWORD`` or a reachable dashboard every test here
SKIPS — same gate as the rest of the dashboard live modules.
"""

from __future__ import annotations

import asyncio
import os

import httpx
import pytest

from tests.live.conftest import STACK_URL as STACK  # noqa: E402

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

META_NS = ["pipeline", "meta"]
SEQ_KEY = "thread_seq"
SESSION_COOKIE = "pab_session"


@pytest.fixture(scope="module")
def api(_client: httpx.Client) -> httpx.Client:
    """The session client, logged into the dashboard (its proxy gates every
    route except the login surface). Skips when the dashboard is not
    reachable or no password is configured — same gate as the UI modules."""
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


def _allocate(client: httpx.Client) -> str:
    """One allocation through the route; asserts the id is numeric."""
    r = client.post(f"{DASHBOARD_URL}/api/thread-id", timeout=30)
    assert r.status_code == 200, f"/api/thread-id failed: {r.status_code} {r.text[:300]}"
    tid = r.json()["thread_id"]
    assert isinstance(tid, str) and tid.isdigit(), f"not a numeric id: {tid!r}"
    return tid


def _allocate_parallel(client: httpx.Client, n: int) -> list[str]:
    """n allocations in flight at once (fresh async clients sharing the
    session cookie — the sync client is not a safe fan-out base)."""
    token = client.cookies.get(SESSION_COOKIE)
    assert token, "no session cookie — the api fixture should have logged in"

    async def _go():
        async with httpx.AsyncClient(
            base_url=DASHBOARD_URL,
            cookies={SESSION_COOKIE: token},
            timeout=60,
        ) as hc:

            async def one() -> str:
                r = await hc.post("/api/thread-id")
                assert r.status_code == 200, r.text
                tid = r.json()["thread_id"]
                assert isinstance(tid, str) and tid.isdigit(), tid
                return tid

            return await asyncio.gather(*(one() for _ in range(n)))

    return asyncio.run(_go())


def _read_seq(client: httpx.Client) -> object:
    r = client.post(
        f"{STACK}/store/items/search",
        json={"namespace_prefix": META_NS, "limit": 100},
    )
    assert r.status_code < 300, r.text
    item = next((i for i in r.json().get("items", []) if i["key"] == SEQ_KEY), None)
    return (item or {}).get("value")


def _seed_seq(client: httpx.Client, n: int) -> None:
    r = client.put(
        f"{STACK}/store/items",
        json={"namespace": META_NS, "key": SEQ_KEY, "value": {"next": n}},
    )
    assert r.status_code < 300, f"counter seed failed: {r.status_code} {r.text}"


def _drop_thread(client: httpx.Client, tid: str) -> None:
    try:
        client.delete(f"{STACK}/threads/{tid}")
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


def _seed_thread(client: httpx.Client, tid: str, title: str) -> None:
    """A pipeline thread with an EXPLICIT id, seeded the way the dashboard's
    new-issue flow does it (graph_id metadata + a draft state)."""
    r = client.post(
        f"{STACK}/threads",
        json={
            "threadId": tid,
            "metadata": {"graph": "pipeline", "graph_id": "pipeline"},
            "ifExists": "raise",
        },
    )
    assert r.status_code < 300, f"thread create failed: {r.status_code} {r.text}"
    assert r.json()["thread_id"] == tid
    s = client.post(
        f"{STACK}/threads/{tid}/state",
        json={
            "values": {
                "title": title,
                "issue": f"{title} — seeded for the /api/thread-id suite.",
                "repo": "demo",
                "plan": "",
                "gate": None,
                "feedback": None,
                "round": 0,
                "status": "draft",
            }
        },
    )
    assert s.status_code < 300, f"state write failed: {s.status_code} {s.text}"


def _issues(client: httpx.Client) -> dict:
    r = client.get(f"{DASHBOARD_URL}/api/issues", timeout=60)
    assert r.status_code == 200, f"/api/issues failed: {r.status_code} {r.text[:300]}"
    return r.json()


def _find(data: dict, tid: str) -> dict | None:
    for r in data.get("rows", []) + data.get("attention", []):
        if r["thread_id"] == tid:
            return r
    return None


# -- the contract --------------------------------------------------------------


def test_sequential_allocations_return_1_and_2_and_persist(api: httpx.Client) -> None:
    """THE contract: with numbering starting fresh (counter reset to 1, no
    leftover numeric threads), sequential allocations return "1" then "2",
    and each allocation PERSISTS — the counter reads ``{"next": 3}``
    afterwards, so a restart/redeploy continues the numbering instead of
    restarting it at 1."""
    for tid in ("1", "2"):
        _drop_thread(api, tid)
    _seed_seq(api, 1)
    try:
        first = _allocate(api)
        second = _allocate(api)
        assert first == "1", first
        assert second == "2", second
        assert _read_seq(api) == {"next": 3}, _read_seq(api)
    finally:
        for tid in ("1", "2"):
            _drop_thread(api, tid)


def test_stale_counter_skips_existing_threads(api: httpx.Client) -> None:
    """The persistency safety net: the counter says 1 but threads "1" and
    "2" exist — the allocator increments past the occupied numbers and
    returns "3" (persisting ``{"next": 4}``)."""
    for tid in ("1", "2"):
        _drop_thread(api, tid)
    _seed_seq(api, 1)
    try:
        _seed_thread(api, "1", "IT thread-id stale one")
        _seed_thread(api, "2", "IT thread-id stale two")
        tid = _allocate(api)
        assert tid == "3", tid
        assert _read_seq(api) == {"next": 4}, _read_seq(api)
    finally:
        for tid in ("1", "2"):
            _drop_thread(api, tid)


def test_parallel_allocations_return_distinct_ids(api: httpx.Client) -> None:
    """Concurrency: several allocations in flight at once all return
    DISTINCT ids — the route serializes within the process, so no two
    requests read the same counter value (the creator-side 409 retry covers
    the cross-instance case)."""
    ids = _allocate_parallel(api, 4)
    assert len(set(ids)) == 4, f"collisions under parallel allocation: {ids}"
    # Monotonic run: the four ids are consecutive numbers (nothing else
    # allocates between them in a sequential suite).
    nums = sorted(int(i) for i in ids)
    assert nums == list(range(nums[0], nums[0] + 4)), ids


def test_numeric_thread_appears_in_issues_api(api: httpx.Client) -> None:
    """The allocated id is a first-class thread id end-to-end: a thread
    created WITH it (the new-issue flow's shape) is listed by /api/issues
    under that numeric id, with its draft state."""
    tid = _allocate(api)
    try:
        _seed_thread(api, tid, "IT thread-id numeric issue")
        row = _find(_issues(api), tid)
        assert row is not None, f"numeric thread {tid} missing from /api/issues"
        assert (row.get("values") or {}).get("status") == "draft"
    finally:
        _drop_thread(api, tid)


def test_malformed_counter_starts_at_one(api: httpx.Client) -> None:
    """The route's readSeq degradation: a malformed persisted counter (not an
    int >= 1) reads as 1 — numbering starts fresh rather than wedging or
    crashing. Same contract the CLI helper's module pins; this is the ROUTE's
    own read path, over HTTP."""
    _drop_thread(api, "1")
    r = api.put(
        f"{STACK}/store/items",
        json={"namespace": META_NS, "key": SEQ_KEY, "value": {"next": "lots"}},
    )
    assert r.status_code < 300, f"counter seed failed: {r.status_code} {r.text}"
    try:
        tid = _allocate(api)
        assert tid == "1", tid
        assert _read_seq(api) == {"next": 2}, _read_seq(api)
    finally:
        _drop_thread(api, "1")


def test_counter_ahead_of_threads_is_not_rewound(api: httpx.Client) -> None:
    """Monotonic numbering at the route level: a counter AHEAD of every
    thread (e.g. left behind by deleted issues) is not rewound to a "free"
    lower number — the allocation returns the counter's number."""
    _drop_thread(api, "5")
    _seed_seq(api, 5)
    try:
        tid = _allocate(api)
        assert tid == "5", tid
        assert _read_seq(api) == {"next": 6}, _read_seq(api)
    finally:
        _drop_thread(api, "5")
