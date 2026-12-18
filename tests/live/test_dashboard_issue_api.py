"""LIVE integration tests — the ``/api/issues`` batch contract for pipeline
config names (the API underneath the issues page's Pipeline column/filter).

The UI suite (``test_dashboard_issue_pipeline_filter.py``) proves the page
behaves; these prove the API contract the page depends on, which a browser
test can only see indirectly:

- every row carries ``config`` and the response carries ``configs`` —
  distinct and SORTED, derived from the rows actually returned (the filter
  dropdown's option source; no phantom options for deleted configs);
- every row carries its ``repo`` and the response carries ``repos`` —
  distinct and SORTED, derived from the rows actually returned;
- an UNPINNED thread resolves to the store's DEFAULT pointer
  (``["pipeline","meta"]`` key ``default``) — the shared resolver's fallback
  branch, untestable from the UI suite on a store without a default pointer;
- config names are resolved PER REQUEST, never read from the attention cache:
  re-pinning an OFF-PAGE attention thread shows the new name on the very next
  poll, while the cache still serves the old title/status (the 60 s TTL must
  only ever affect those).

Boot the stack per :mod:`tests.live.conftest` (Postgres 5433, mock OpenCode
4100, Aegra 2097), THEN the dashboard from the checkout under test, pointed
at the SAME stack (see the sibling modules' docstrings for the exact
commands). No browser needed — pure HTTP through the dashboard's login
proxy::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run pytest tests/live/test_dashboard_issue_api.py -q

Without ``PAB_DASHBOARD_PASSWORD`` or a reachable dashboard every test here
FAILS loudly — same gate as the rest of the dashboard live modules.
"""

from __future__ import annotations

import os

import httpx
import pytest

from tests.live.conftest import STACK_URL as STACK, dashboard_gate  # noqa: E402

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

PINS_NS = ["pipeline", "pins"]
META_NS = ["pipeline", "meta"]

# Stage shapes for the real run (same as test_dashboard_queue_page.py):
# the plan stage runs against the mock OpenCode, gate1 interrupts.
PLAN_STAGE = {"id": "plan", "kind": "plan"}
GATE1 = {"id": "gate1", "kind": "gate"}


@pytest.fixture(scope="module")
def api(_client: httpx.Client) -> httpx.Client:
    """The session client, logged into the dashboard (its proxy gates every
    route except the login surface). FAILS (never skips) when the dashboard
    is not reachable or no password is configured — same gate as the UI
    modules."""
    dashboard_gate(DASHBOARD_URL, DASHBOARD_PASSWORD)
    r = _client.post(f"{DASHBOARD_URL}/api/login", json={"password": DASHBOARD_PASSWORD})
    assert r.status_code == 200, f"dashboard login failed: {r.status_code} {r.text[:200]}"
    return _client


def _issues(client: httpx.Client, query: str = "") -> dict:
    r = client.get(f"{DASHBOARD_URL}/api/issues{query}", timeout=60)
    assert r.status_code == 200, f"/api/issues failed: {r.status_code} {r.text[:300]}"
    return r.json()


def _find(data: dict, tid: str) -> dict | None:
    for r in data.get("rows", []) + data.get("attention", []):
        if r["thread_id"] == tid:
            return r
    return None


def _seed_thread(
    client: httpx.Client,
    title: str,
    status: str,
    repo: str = "demo",
) -> str:
    """A pipeline thread with a known title, seeded the way the dashboard's
    own new-issue flow does it (same as the sibling UI modules)."""
    r = client.post(
        f"{STACK}/threads",
        json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
    )
    assert r.status_code < 300, f"thread create failed: {r.status_code} {r.text}"
    tid = r.json()["thread_id"]
    s = client.post(
        f"{STACK}/threads/{tid}/state",
        json={
            "values": {
                "title": title,
                "issue": f"{title} — seeded for the /api/issues contract suite.",
                "repo": repo,
                "plan": "",
                "gate": None,
                "feedback": None,
                "round": 1,
                "status": status,
            }
        },
    )
    assert s.status_code < 300, f"state write failed: {s.status_code} {s.text}"
    return tid


def _pin(client: httpx.Client, tid: str, name: str) -> None:
    r = client.put(
        f"{STACK}/store/items",
        json={"namespace": PINS_NS, "key": tid, "value": {"name": name}},
    )
    assert r.status_code < 300, f"pin write failed: {r.status_code} {r.text}"


def _unpin(client: httpx.Client, tid: str) -> None:
    try:
        client.request("DELETE", f"{STACK}/store/items", json={"namespace": PINS_NS, "key": tid})
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


def _drop_thread(client: httpx.Client, tid: str) -> None:
    try:
        client.delete(f"{STACK}/threads/{tid}")
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


def test_rows_carry_config_and_configs_is_distinct_sorted(api: httpx.Client) -> None:
    """THE contract: every row carries its resolved ``config``; ``configs``
    (the filter dropdown's option source) is distinct, sorted, and holds only
    non-empty strings from the rows actually returned. Two threads pinned to
    the SAME config prove the de-duplication."""
    cfg = "it-issue-api-shared-cfg"
    tids: list[str] = []
    try:
        t1 = _seed_thread(api, "IT issue-api pinned one", "idle")
        tids.append(t1)
        t2 = _seed_thread(api, "IT issue-api pinned two", "idle")
        tids.append(t2)
        _pin(api, t1, cfg)
        _pin(api, t2, cfg)

        data = _issues(api)
        assert _find(data, t1)["config"] == cfg
        assert _find(data, t2)["config"] == cfg

        configs = data.get("configs")
        assert isinstance(configs, list), f"configs missing/not a list: {data.keys()}"
        assert configs == sorted(set(configs)), f"configs not distinct+sorted: {configs}"
        assert all(isinstance(c, str) and c for c in configs), f"phantom entry: {configs}"
        assert cfg in configs
    finally:
        for tid in tids:
            _unpin(api, tid)
            _drop_thread(api, tid)


def test_rows_carry_repo_and_repos_is_distinct_sorted(api: httpx.Client) -> None:
    """The consolidated filter toolbar's repo options come from the same batch
    response: rows expose ``values.repo`` and ``repos`` is distinct, sorted,
    and derived from the rows actually returned."""
    repo = "it-issue-api-repo"
    tid = _seed_thread(api, "IT issue-api repo", "idle", repo)
    try:
        data = _issues(api)
        row = _find(data, tid)
        assert row is not None, "thread missing from /api/issues"
        assert (row.get("values") or {}).get("repo") == repo
        repos = data.get("repos")
        assert isinstance(repos, list), f"repos missing/not a list: {data.keys()}"
        assert repos == sorted(set(repos)), f"repos not distinct+sorted: {repos}"
        assert all(isinstance(r, str) and r for r in repos), f"phantom entry: {repos}"
        assert repo in repos
    finally:
        _drop_thread(api, tid)


def test_unpinned_thread_resolves_the_default_pointer(api: httpx.Client) -> None:
    """The shared resolver's fallback branch, end-to-end through the batch
    route: with no pin, the thread shows the ``["pipeline","meta"]/default``
    pointer's name (the UI suite can only observe this on stores that happen
    to have a default). Teardown deletes the pointer AND verifies it — the
    queue module's contract test requires its absence."""
    default_name = "it-issue-api-default-cfg"
    tid = _seed_thread(api, "IT issue-api unpinned", "idle")
    try:
        r = api.put(
            f"{STACK}/store/items",
            json={"namespace": META_NS, "key": "default", "value": {"name": default_name}},
        )
        assert r.status_code < 300, f"default pointer write failed: {r.status_code} {r.text}"
        data = _issues(api)
        row = _find(data, tid)
        assert row is not None, "unpinned thread missing from /api/issues"
        assert row["config"] == default_name, f"row config {row.get('config')!r}"
        assert default_name in data["configs"]
    finally:
        try:
            api.request(
                "DELETE", f"{STACK}/store/items", json={"namespace": META_NS, "key": "default"}
            )
        except Exception:  # noqa: BLE001
            pass
        _drop_thread(api, tid)
        # Hermeticity guard: later modules (the queue contract test) require
        # the default pointer to be gone — fail loudly if cleanup missed.
        m = api.post(
            f"{STACK}/store/items/search",
            json={"namespace_prefix": META_NS, "limit": 100},
        )
        leftover = [
            i.get("key") for i in m.json().get("items", []) if i.get("key") == "default"
        ]
        assert not leftover, f"default pointer cleanup failed: {leftover}"


def test_attention_row_config_is_resolved_per_request(api: httpx.Client, stack) -> None:
    """The never-stale guarantee: config names are applied AFTER the attention
    cache read, so re-pinning an OFF-PAGE attention thread is visible on the
    very next poll — the 60 s cache TTL may only ever stale title/status.
    (Regression anchor: an implementation that cached whole rows with their
    config would keep serving the old pin name here.)"""
    old_name = "it-issue-api-stale-old"
    new_name = "it-issue-api-stale-new"
    config = stack.put_config(old_name, [PLAN_STAGE, GATE1])
    paused = stack.create_thread()
    filler = None
    try:
        stack.store_put(
            PINS_NS, paused, {"name": config["name"], "config": config}
        )
        # Run until the gate interrupt -> the thread's run is interrupted, so
        # the issues route lists it in `attention` even off-page (cached).
        stack.start(paused, "IT issue-api stale pin", config_name=config["name"], config=config)
        # A NEWER thread keeps the paused one off the page (?limit=1), so its
        # row can only arrive via the cached extras path.
        r = api.post(
            f"{STACK}/threads",
            json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
        )
        assert r.status_code < 300, f"filler thread create failed: {r.status_code} {r.text}"
        filler = r.json()["thread_id"]

        data = _issues(api, "?limit=1")
        row = next((x for x in data.get("attention", []) if x["thread_id"] == paused), None)
        assert row is not None, (
            "paused thread not in attention with ?limit=1 — the off-page "
            f"candidate path did not pick it up (data: {data})"
        )
        assert row["config"] == old_name, f"first poll config {row.get('config')!r}"

        # Re-pin to a new config; the next poll must show it IMMEDIATELY even
        # though the attention cache still holds this thread's row. (The pin's
        # EMBEDDED config name wins in resolution order, so the re-pin carries
        # a config that actually bears the new name.)
        new_config = stack.put_config(new_name, [PLAN_STAGE, GATE1])
        stack.store_put(PINS_NS, paused, {"name": new_name, "config": new_config})
        data2 = _issues(api, "?limit=1")
        row2 = next((x for x in data2.get("attention", []) if x["thread_id"] == paused), None)
        assert row2 is not None, "paused thread vanished from attention after re-pin"
        assert row2["config"] == new_name, (
            f"stale config {row2.get('config')!r} — the attention cache served "
            "a config name instead of resolving per request"
        )
    finally:
        _unpin(api, paused)
        _drop_thread(api, paused)
        if filler:
            _drop_thread(api, filler)


def test_configs_has_no_phantom_options_after_unpin(api: httpx.Client) -> None:
    """No phantom options: once the only thread pinned to a config is gone
    (and no default points at it), that name disappears from `configs` —
    the dropdown never offers a config no visible thread runs."""
    cfg = "it-issue-api-phantom-cfg"
    tid = _seed_thread(api, "IT issue-api phantom", "idle")
    try:
        _pin(api, tid, cfg)
        assert cfg in _issues(api)["configs"]
        _unpin(api, tid)
        data = _issues(api)
        mine = [r for r in data["rows"] + data.get("attention", []) if r["thread_id"] == tid]
        if mine:  # thread still listed (unpinned): it must NOT carry the old name
            assert mine[0]["config"] != cfg
        # The name may legitimately persist only if another thread or the
        # default pointer resolves to it; on this suite's store nothing does.
        assert cfg not in data["configs"], f"phantom option survived: {data['configs']}"
    finally:
        _unpin(api, tid)
        _drop_thread(api, tid)
