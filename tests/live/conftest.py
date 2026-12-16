"""Live integration tests: the REAL stack over REAL HTTP.

What the unit suite (``tests/test_graph.py``) cannot see, these prove:
the pipeline graph running inside a real **Aegra server** (real
Postgres checkpointer, real interrupt/resume, real store-backed config
resolution, real OpenCode client code over the network) behaves per the
issue's requirements. Only the OpenCode server itself is faked — by
:mod:`tests.live.mock_opencode_server`, the unit suite's own
``MockOpenCode`` handler wrapped in real HTTP.

The dashboard modules are NOT skippable when the live gate is open: they
FAIL loudly unless the dashboard dev server is booted (step 4) — a missing
dashboard is a setup error, never a silent skip.

Boot the stack (from the repo root; see each command's note). The live
ports are deliberately NOT the deployment ports — 2026/2027/3000/5432/6379
belong to the dev stack; never point these tests at it:

1. PostgreSQL (isolated — never the dev stack's database)::

       docker run -d --name pab-it-postgres -e POSTGRES_USER=pab_it \
         -e POSTGRES_PASSWORD=pab_it -e POSTGRES_DB=pab_it \
         -p 5433:5432 pgvector/pgvector:pg18

2. The mock OpenCode server — ``--stack-url`` points it at the stack's store,
   where the MCP signal bus lives (agent stages report through it; WITHOUT
   it every agent stage waits for a report that never arrives — the fallback
   cap is ~100 minutes and the test just looks hung). The flag also reads
   ``$PAB_LIVE_STACK_URL``; keep both on the SAME stack::

       uv run python tests/live/mock_opencode_server.py --port 4100 --stack-url http://127.0.0.1:2097

3. The Aegra server from THIS checkout (fresh database)::

       $env:POSTGRES_USER="pab_it"; $env:POSTGRES_PASSWORD="pab_it";
       $env:POSTGRES_HOST="localhost"; $env:POSTGRES_PORT="5433";
       $env:POSTGRES_DB="pab_it"; $env:AUTH_TYPE="noop"; $env:PORT="2097";
       $env:REDIS_BROKER_ENABLED="false"
       uv run aegra db upgrade
       uv run aegra serve --port 2097

4. The dashboard from THIS checkout, pointed at the step-3 stack (the
   browser/API modules need it — they FAIL, not skip, without it). First
   ``npm install`` in ``dashboard/`` if node_modules is missing::

       cd dashboard
       $env:AEGRA_URL="http://127.0.0.1:2097"; $env:DASHBOARD_PASSWORD="<pw>"
       npm run dev -- --port 3123

   Wait for ``http://localhost:3123/login`` to answer 200 before running
   pytest — Next dev compiles a page on its FIRST hit.

5. OPTIONAL — the kill-capable stack for the platform-kill watchdog test
   (``test_watchdog_platform_kill``): its OWN database (the store's seeds must
   not collide with the main stack's), a LOW job-timeout cap, and a HANG-MODE
   mock (the signal bus OFF — agent stages wait for reports that never arrive,
   so runs hang mid-node until the platform kills them). Without it that module
   SKIPS:

   a. Its database (same Postgres container):
        docker exec pab-it-postgres psql -U pab_it -c "CREATE DATABASE pab_it_kill"
   b. The hang-mode mock (NO --stack-url):
        uv run python tests/live/mock_opencode_server.py --port 4101
   c. A Redis for the kill stack's broker — the job-timeout kill lives in the
      REDIS worker executor (the local asyncio executor has no cap; without
      the broker a "kill stack" never kills):
        docker run -d --name pab-it-redis-kill -p 6380:6379 redis:7-alpine
   d. The kill-capable Aegra (step 3's recipe + the broker + the low cap +
      the new DB):
        $env:POSTGRES_USER="pab_it"; $env:POSTGRES_PASSWORD="pab_it";
        $env:POSTGRES_HOST="localhost"; $env:POSTGRES_PORT="5433";
        $env:POSTGRES_DB="pab_it_kill"; $env:AUTH_TYPE="noop"; $env:PORT="2098";
        $env:REDIS_BROKER_ENABLED="true"; $env:REDIS_URL="redis://localhost:6380/0";
        $env:BG_JOB_TIMEOUT_SECS="20";
        uv run aegra db upgrade
        uv run aegra serve --port 2098

   Then export the module gate:
       $env:PAB_LIVE_KILL_STACK_URL="http://127.0.0.1:2098";
       $env:PAB_LIVE_KILL_MOCK_URL="http://127.0.0.1:4101";

   Keep the cap >= ~10s (the recipe's 20 is comfortable): the test measures
   the kill's SHAPE, not the exact cap, and both kill cycles must fit the
   5-minute-per-test budget.

Then run the suite with the gate open::

    $env:PAB_LIVE="1";
    $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run pytest tests/live -q

Without ``PAB_LIVE=1`` (and both endpoints healthy) every test here
SKIPS — the unit suite stays server-free by design, exactly like
``tests/test_resume.py``'s server gate. With the gate open every test must
complete within 5 minutes or the run fails (pytest-timeout): on POSIX the
test fails and the run continues; Windows has no SIGALRM, so the thread
method dumps every thread stack and TERMINATES THE PROCESS — a hang aborts
the run loudly instead of freezing it. The endpoints are configurable:
``PAB_LIVE_STACK_URL`` (default http://127.0.0.1:2097),
``PAB_LIVE_MOCK_URL`` (default http://127.0.0.1:4100),
``PAB_DASHBOARD_URL`` (default http://localhost:3123),
``PAB_DASHBOARD_PASSWORD`` (no default — the dashboard modules fail
without it).
"""

from __future__ import annotations

import os

import httpx
import pytest

STACK_URL = os.environ.get("PAB_LIVE_STACK_URL", "http://127.0.0.1:2097")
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


# Every live test must complete within 5 minutes or the run fails
# (pytest-timeout — see the module docstring for the Windows
# process-termination behavior).
LIVE_TEST_TIMEOUT_SECS = 300


def pytest_collection_modifyitems(config, items):
    """The unit-suite exclusion gate + the 5-minute cap.

    A ``pytestmark`` in THIS file would do nothing (pytest only honours it in
    test modules), so both are collection hooks: unless the gate is open
    (PAB_LIVE=1 + both endpoints healthy), every test under tests/live/ is
    marked skip — ``uv run pytest`` stays server-free and green by design,
    exactly like tests/test_resume.py's server gate. Every live item ALSO
    carries the pytest-timeout marker, so a hung test fails the run within
    5 minutes instead of freezing it."""
    gate_open = _gate_open()
    timeout = pytest.mark.timeout(LIVE_TEST_TIMEOUT_SECS)
    skip = pytest.mark.skip(reason=SKIP_REASON)
    for item in items:
        if str(item.path.parent) != LIVE_DIR:
            continue
        item.add_marker(timeout)
        if not gate_open:
            item.add_marker(skip)


def dashboard_gate(url: str, password: str):
    """The dashboard modules' setup gate — FAILS loudly, never skips.

    Policy (module docstring): with the live gate open the dashboard tests
    MUST run, so a missing dashboard dev server, a missing password, or a
    missing playwright package is a SETUP ERROR — ``pytest.fail``, never
    ``pytest.skip``. Returns the ``playwright.sync_api`` module for the
    browser fixtures; the API-only modules ignore the return value.
    """
    try:
        import playwright.sync_api as pw
    except ImportError:
        pytest.fail(
            "playwright is required for the dashboard live tests — install "
            "it and the browser (`uv run playwright install chromium`); see "
            "tests/live/conftest.py",
            pytrace=False,
        )
    try:
        reachable = httpx.get(f"{url}/login", timeout=5).status_code == 200
    except Exception:  # noqa: BLE001 — any failure == not up
        reachable = False
    if not reachable:
        pytest.fail(
            f"dashboard not reachable at {url} — boot it per step 4 of "
            "tests/live/conftest.py (AEGRA_URL at the live stack, port 3123) "
            "and wait for /login to answer before re-running",
            pytrace=False,
        )
    if not password:
        pytest.fail(
            "PAB_DASHBOARD_PASSWORD not set — export it (matching the "
            "dashboard's DASHBOARD_PASSWORD) per step 4 of "
            "tests/live/conftest.py",
            pytrace=False,
        )
    return pw


# The mock workspace: the same fake paths the unit suite uses, so the
# client's repo/worktree path building runs against familiar shapes.
WORKSPACE = "/repo"
REPO = "demo"

# The agent-stage signal-wait cap seeded into ``pipeline/meta`` (the stack
# fixture): with the bus wired (the mock server's --stack-url) a signal lands
# within the poll cadence, so a minute is pure headroom — and any future
# bus-wiring gap escalates in ~60s instead of hanging to the 2h default
# (DEFAULT_AGENT_TIMEOUT_SECS) with a busy thread nobody can explain.
LIVE_DEFAULT_TIMEOUT_SECS = 60


class Stack:
    """HTTP helpers over the Aegra API (Agent Protocol) + the mock server.

    ``stack_url`` / ``mock_url`` default to the module's main-stack endpoints;
    the platform-kill watchdog test passes its kill-capable stack's OWN
    endpoints (a separate database — the store's seeds must not collide)."""

    def __init__(
        self,
        client: httpx.Client,
        stack_url: str | None = None,
        mock_url: str | None = None,
    ):
        self.client = client
        self.stack_url = stack_url or STACK_URL
        self.mock_url = mock_url or MOCK_URL

    # -- store (configs, pins, servers) --------------------------------------

    def store_put(self, namespace: list[str], key: str, value) -> None:
        r = self.client.put(
            f"{self.stack_url}/store/items",
            json={"namespace": namespace, "key": key, "value": value},
        )
        assert r.status_code < 300, f"store put failed: {r.status_code} {r.text}"

    def store_search(self, namespace: list[str]) -> list[dict]:
        r = self.client.post(
            f"{self.stack_url}/store/items/search",
            json={"namespace_prefix": namespace, "limit": 200},
        )
        assert r.status_code < 300, f"store search failed: {r.status_code} {r.text}"
        return r.json().get("items", [])

    # -- mock server controls --------------------------------------------------

    def mock_reset(self) -> dict:
        r = self.client.post(f"{self.mock_url}/_mock/reset")
        assert r.status_code == 200, r.text
        return {}

    def mock_script(self, rules: list[dict]) -> None:
        r = self.client.post(f"{self.mock_url}/_mock/script", json={"rules": rules})
        assert r.status_code == 200, r.text

    def mock_shell_script(self, rules: list[dict]) -> None:
        """Script the SHELL replies (the verify/deploy stages' commands):
        ``{"command_contains": str, "exit": int, "output": str}`` — first
        match wins, no match falls through to the mock's default git
        plumbing. Empty rules clear the scripting."""
        r = self.client.post(f"{self.mock_url}/_mock/shell", json={"rules": rules})
        assert r.status_code == 200, r.text

    def mock_state(self) -> dict:
        r = self.client.get(f"{self.mock_url}/_mock/state")
        assert r.status_code == 200, r.text
        return r.json()

    def mock_fail(self, *, prompts: int = 0, shells: int = 0) -> None:
        """Arm the hard-failure scripting: the next N agent prompts (or N
        session-shell commands) die like a crashed OpenCode server (the
        failed prompt/command is NOT recorded) — the stage_error escalation
        tests. ``/_mock/reset`` (the per-test fixture) zeroes both."""
        r = self.client.post(
            f"{self.mock_url}/_mock/fail", json={"prompts": prompts, "shells": shells}
        )
        assert r.status_code == 200, r.text

    # -- threads / runs ----------------------------------------------------------

    def create_thread(self, thread_id: str | None = None) -> str:
        """Create a pipeline thread. ``thread_id`` opts into an explicit
        (numeric) id — the server echoes it back; omit it for a UUID."""
        payload: dict = {"metadata": {"graph": "pipeline"}}
        if thread_id is not None:
            payload["thread_id"] = thread_id
        r = self.client.post(f"{self.stack_url}/threads", json=payload)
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
            f"{self.stack_url}/threads/{thread_id}/runs/wait",
            json=payload,
            timeout=120,
        )
        assert r.status_code < 300, f"run failed: {r.status_code} {r.text[:500]}"

    def state(self, thread_id: str) -> dict:
        r = self.client.get(f"{self.stack_url}/threads/{thread_id}/state")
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
    shape, over real HTTP) + the agent-stage wait cap lowered so a missing
    signal escalates instead of hanging."""
    _client.post(f"{self.mock_url}/_mock/reset")
    s = Stack(_client)
    for role in ("dev", "test", "production"):
        s.store_put(
            ["pipeline", "servers"],
            role,
            {"url": MOCK_URL, "workspace": WORKSPACE, "password": None},
        )
    s.store_put(
        ["pipeline", "meta"], "agent_timeout", {"seconds": LIVE_DEFAULT_TIMEOUT_SECS}
    )
    yield s
