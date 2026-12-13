"""Live integration tests: the REAL stack over REAL HTTP.

What the unit suite (``tests/test_graph.py``) cannot see, these prove:
the pipeline graph running inside a real **Aegra server** (real
Postgres checkpointer, real interrupt/resume, real store-backed config
resolution, real OpenCode client code over the network) behaves per the
issue's requirements. Only the OpenCode server itself is faked — by
:mod:`tests.live.mock_opencode_server`, the unit suite's own
``MockOpenCode`` handler wrapped in real HTTP.

Boot the stack (from the repo root; see each command's note):

1. PostgreSQL (isolated — never the dev stack's database)::

       docker run -d --name pab-it-postgres -e POSTGRES_USER=pab_it \
         -e POSTGRES_PASSWORD=pab_it -e POSTGRES_DB=pab_it \
         -p 5433:5432 pgvector/pgvector:pg18

2. The mock OpenCode server::

       uv run python tests/live/mock_opencode_server.py --port 4100

3. The Aegra server from THIS checkout (fresh database)::

       $env:POSTGRES_USER="pab_it"; $env:POSTGRES_PASSWORD="pab_it";
       $env:POSTGRES_HOST="localhost"; $env:POSTGRES_PORT="5433";
       $env:POSTGRES_DB="pab_it"; $env:AUTH_TYPE="noop"; $env:PORT="2027";
       $env:REDIS_BROKER_ENABLED="false"
       uv run aegra db upgrade
       uv run aegra serve --port 2027

Then run the suite with the gate open::

    $env:PAB_LIVE="1"; uv run pytest tests/live -q

Without ``PAB_LIVE=1`` (and both endpoints healthy) every test here
SKIPS — the unit suite stays server-free by design, exactly like
``tests/test_resume.py``'s server gate. The endpoints are configurable:
``PAB_LIVE_STACK_URL`` (default http://127.0.0.1:2027),
``PAB_LIVE_MOCK_URL`` (default http://127.0.0.1:4100).
"""

from __future__ import annotations

import os

import httpx
import pytest

STACK_URL = os.environ.get("PAB_LIVE_STACK_URL", "http://127.0.0.1:2027")
MOCK_URL = os.environ.get("PAB_LIVE_MOCK_URL", "http://127.0.0.1:4100")

LIVE_DIR = os.path.dirname(os.path.abspath(__file__))
SKIP_REASON = (
    "PAB_LIVE=1 and a booted live stack required "
    f"(stack {STACK_URL}, mock {MOCK_URL} — see tests/live/conftest.py)"
)


def _up(url: str) -> bool:
    try:
        return httpx.get(f"{url}/health", timeout=2).status_code == 200
    except Exception:  # noqa: BLE001 - any failure == not up
        return False


def _gate_open() -> bool:
    return os.environ.get("PAB_LIVE") == "1" and _up(STACK_URL) and _up(MOCK_URL)


def pytest_collection_modifyitems(config, items):
    """The unit-suite exclusion gate.

    A ``pytestmark`` in THIS file would do nothing (pytest only honours it in
    test modules), so the gate is a collection hook: unless the gate is open
    (PAB_LIVE=1 + both endpoints healthy), every test under tests/live/ is
    marked skip — ``uv run pytest`` stays server-free and green by design,
    exactly like tests/test_resume.py's server gate."""
    if _gate_open():
        return
    skip = pytest.mark.skip(reason=SKIP_REASON)
    for item in items:
        if str(item.path.parent) == LIVE_DIR:
            item.add_marker(skip)


# The mock workspace: the same fake paths the unit suite uses, so the
# client's repo/worktree path building runs against familiar shapes.
WORKSPACE = "/repo"
REPO = "demo"


class Stack:
    """HTTP helpers over the Aegra API (Agent Protocol) + the mock server."""

    def __init__(self, client: httpx.Client):
        self.client = client

    # -- store (configs, pins, servers) --------------------------------------

    def store_put(self, namespace: list[str], key: str, value) -> None:
        r = self.client.put(
            f"{STACK_URL}/store/items",
            json={"namespace": namespace, "key": key, "value": value},
        )
        assert r.status_code < 300, f"store put failed: {r.status_code} {r.text}"

    def store_search(self, namespace: list[str]) -> list[dict]:
        r = self.client.post(
            f"{STACK_URL}/store/items/search",
            json={"namespace_prefix": namespace, "limit": 200},
        )
        assert r.status_code < 300, f"store search failed: {r.status_code} {r.text}"
        return r.json().get("items", [])

    # -- mock server controls --------------------------------------------------

    def mock_reset(self) -> dict:
        r = self.client.post(f"{MOCK_URL}/_mock/reset")
        assert r.status_code == 200, r.text
        return {}

    def mock_script(self, rules: list[dict]) -> None:
        r = self.client.post(f"{MOCK_URL}/_mock/script", json={"rules": rules})
        assert r.status_code == 200, r.text

    def mock_shell_script(self, rules: list[dict]) -> None:
        """Script the SHELL replies (the verify/deploy stages' commands):
        ``{"command_contains": str, "exit": int, "output": str}`` — first
        match wins, no match falls through to the mock's default git
        plumbing. Empty rules clear the scripting."""
        r = self.client.post(f"{MOCK_URL}/_mock/shell", json={"rules": rules})
        assert r.status_code == 200, r.text

    def mock_state(self) -> dict:
        r = self.client.get(f"{MOCK_URL}/_mock/state")
        assert r.status_code == 200, r.text
        return r.json()

    def mock_fail(self, *, prompts: int = 0, shells: int = 0) -> None:
        """Arm the hard-failure scripting: the next N agent prompts (or N
        session-shell commands) die like a crashed OpenCode server (the
        failed prompt/command is NOT recorded) — the stage_error escalation
        tests. ``/_mock/reset`` (the per-test fixture) zeroes both."""
        r = self.client.post(
            f"{MOCK_URL}/_mock/fail", json={"prompts": prompts, "shells": shells}
        )
        assert r.status_code == 200, r.text

    # -- threads / runs ----------------------------------------------------------

    def create_thread(self, thread_id: str | None = None) -> str:
        """Create a pipeline thread. ``thread_id`` opts into an explicit
        (numeric) id — the server echoes it back; omit it for a UUID."""
        payload: dict = {"metadata": {"graph": "pipeline"}}
        if thread_id is not None:
            payload["thread_id"] = thread_id
        r = self.client.post(f"{STACK_URL}/threads", json=payload)
        assert r.status_code < 300, f"thread create failed: {r.status_code} {r.text}"
        return r.json()["thread_id"]

    def put_config(self, name: str, stages: list[dict]) -> dict:
        """Seed a pipeline config in the store; returns the config dict."""
        config = {"name": name, "stages": stages}
        self.store_put(["pipeline", "configs"], name, config)
        return config

    def start(
        self,
        thread_id: str,
        issue: str,
        *,
        title: str | None = None,
        repo: str = REPO,
        config_name: str | None = None,
        config: dict | None = None,
    ) -> None:
        """Pin a config (if given) and run the thread until its first
        interrupt (the Agent Protocol's runs/wait blocks until then)."""
        if config_name is not None:
            assert config is not None, "config snapshot required for pinning"
            self.store_put(["pipeline", "pins"], thread_id, {"name": config_name, "config": config})
        payload = {
            "assistant_id": "pipeline",
            "input": {
                "title": title or "",
                "issue": issue,
                "repo": repo,
                "plan": "",
                "gate": None,
                "feedback": None,
                "round": 0,
                "status": "planning",
            },
        }
        self._runs_wait(thread_id, payload)

    def resume(self, thread_id: str, decision: dict) -> None:
        """Resume an interrupted run with a gate/escalation decision."""
        self._runs_wait(
            thread_id,
            {"assistant_id": "pipeline", "command": {"resume": decision}},
        )

    def _runs_wait(self, thread_id: str, payload: dict) -> None:
        r = self.client.post(
            f"{STACK_URL}/threads/{thread_id}/runs/wait",
            json=payload,
            timeout=120,
        )
        assert r.status_code < 300, f"run failed: {r.status_code} {r.text[:500]}"

    def state(self, thread_id: str) -> dict:
        r = self.client.get(f"{STACK_URL}/threads/{thread_id}/state")
        assert r.status_code < 300, f"state read failed: {r.status_code} {r.text[:300]}"
        return r.json()

    def values(self, thread_id: str) -> dict:
        return self.state(thread_id).get("values", {})

    def interrupt_kind(self, thread_id: str) -> str | None:
        interrupts = self.state(thread_id).get("interrupts") or []
        if not interrupts:
            return None
        return (interrupts[0].get("value") or {}).get("kind")


@pytest.fixture(scope="session")
def _client():
    with httpx.Client(timeout=60) as client:
        yield client


@pytest.fixture
def stack(_client):
    """A clean slate per test: mock reset + the server registry seeded to
    point every role at the mock server (the unit suite's mock_services
    shape, over real HTTP)."""
    _client.post(f"{MOCK_URL}/_mock/reset")
    s = Stack(_client)
    for role in ("dev", "test", "production"):
        s.store_put(
            ["pipeline", "servers"],
            role,
            {"url": MOCK_URL, "workspace": WORKSPACE, "password": None},
        )
    yield s
