"""LIVE integration tests — the one-shot submit guard over the REAL protocol.

The unit suite (``tests/test_mcp_server.py``) drives ``_submit`` through a
faked store at the transport level. These tests prove the guard on a RUNNING
system: the REAL pipeline MCP server (this checkout's ``build_app``) served
over TCP, the REAL MCP Streamable-HTTP protocol (the SDK client speaks
JSON-RPC over HTTP exactly like OpenCode does — the calling session's id
rides the request ``_meta``), and the REAL Aegra store (the same HTTP API
the pipeline nodes write through — the registry/signal items both sides meet
at are the real, user-scoped ones).

What only this proves:

- the guard survives the protocol layer: session resolution from ``_meta``,
  the tool handlers, and the Bearer middleware all feed ``_submit`` unchanged
  (the unit tests call ``_submit`` directly);
- the ``submitted_at`` stamp round-trips through the real store API under the
  real user scoping (``users/anonymous/...``) — the same namespace the node's
  ``_register_stage_session`` rewrite (the guard reset) lands in;
- the server ``INSTRUCTIONS`` (what a connecting agent reads at initialize)
  carry the one-report rule;
- the registration check still shadows the guard: an unregistered session
  cannot submit at all (no stamp, no signal).

Boot the stack per ``tests/live/conftest.py`` (Postgres + Aegra + the mock
OpenCode server — the ``stack`` fixture resets it; the dashboard is not used
by this module). The pipeline MCP server is NOT part of the boot recipe —
this module boots it itself (uvicorn in a thread on a free port, ``StoreClient``
pointed at the live stack's store) and tears it down after. Threads created
here are deleted in teardown; the registry and signal items are swept
best-effort.
"""

from __future__ import annotations

import asyncio
import socket
import threading
import time

import httpx
import httpx2
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from plan_approve_build.mcp_server import StoreClient, build_app
from plan_approve_build.mcp_signals import SESSION_META_KEY
from tests.live.conftest import STACK_URL as STACK

REGISTRY_NS = ["pipeline", "mcp", "registry"]
SIGNALS_NS = ["pipeline", "mcp", "signals"]
EVENTS_NS = ["pipeline", "events"]

# The Bearer token the test MCP server authenticates the client with (the
# production token comes from MCP_AUTH_TOKEN — this is test-only wiring).
TOKEN = "pab-it-live-mcp-token"


# -- helpers --------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _register(stack, session_id: str, thread_id: str, **overrides) -> None:
    """The registry entry ``_register_stage_session`` writes BEFORE the prompt
    is sent (same shape, same namespace — the HTTP API scopes it under the
    user, exactly where the MCP server's guard stamp lands)."""
    value = {
        "session": session_id,
        "thread_id": str(thread_id),
        "user_id": "anonymous",
        "stage_id": "test",
        "stage_key": "test:0",
        "kind": "test",
        "role": "test",
        "run_id": "run-1",
        "at": "2026-12-18T00:00:00+00:00",
    }
    value.update(overrides)
    stack.store_put(REGISTRY_NS, session_id, value)


def _registry_item(stack, session_id: str) -> dict | None:
    r = stack.client.get(
        f"{STACK}/store/items",
        params={"namespace": ".".join(REGISTRY_NS), "key": session_id},
    )
    if r.status_code == 404:
        return None
    assert r.status_code == 200, r.text
    return r.json().get("value")


def _signal_item(stack, thread_id: str, stage_key: str = "test:0") -> dict | None:
    r = stack.client.get(
        f"{STACK}/store/items",
        params={"namespace": ".".join([*SIGNALS_NS, str(thread_id)]), "key": stage_key},
    )
    if r.status_code == 404:
        return None
    assert r.status_code == 200, r.text
    return r.json().get("value")


def _agent_error_item(stack, thread_id: str) -> dict | None:
    """The thread's late-report agent-error marker in the REAL store (the
    relative namespace the MCP server writes is auto-scoped under the user,
    exactly like the registry/signal items)."""
    r = stack.client.get(
        f"{STACK}/store/items",
        params={
            "namespace": ".".join([*EVENTS_NS, str(thread_id)]),
            "key": "agent_error",
        },
    )
    if r.status_code == 404:
        return None
    assert r.status_code == 200, r.text
    return r.json().get("value")


def _delete_item(stack, namespace: list[str], key: str) -> None:
    """Best-effort sweep (the dashboard sweeps the same items on thread delete)."""
    try:
        stack.client.delete(f"{STACK}/store/items", json={"namespace": namespace, "key": key})
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


async def _call_tools(url: str, calls: list[tuple[str, str, dict]]):
    """Speak the real MCP protocol to the served app: one session, each call
    carrying its session id in the request ``_meta`` (exactly what OpenCode
    does). Returns ``(initialize_result, [ack_text, ...])``."""
    http = httpx2.AsyncClient(
        headers={"Authorization": f"Bearer {TOKEN}"},
        timeout=httpx2.Timeout(30.0),
    )
    try:
        async with streamable_http_client(f"{url}/mcp", http_client=http) as (read, write):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                acks = []
                for session_id, tool, arguments in calls:
                    result = await session.call_tool(
                        tool, arguments, meta={SESSION_META_KEY: session_id}
                    )
                    text = "".join(
                        block.text for block in result.content if block.type == "text"
                    )
                    assert not result.is_error, f"{tool} returned a protocol error: {text}"
                    acks.append(text)
                return init, acks
    finally:
        await http.aclose()


def _run(calls):
    """Run an MCP coroutine even when a module-scoped Playwright page has
    started its sync-API loop on the calling thread (the same fresh-loop
    pattern as ``test_agent_error_escalation._tick``)."""
    if asyncio.events._get_running_loop() is not None:
        import concurrent.futures

        def _fresh_loop():
            loop = asyncio.new_event_loop()
            try:
                return loop.run_until_complete(calls)
            finally:
                loop.close()

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(_fresh_loop).result()
    return asyncio.run(calls)


@pytest.fixture
def mcp_url(stack):
    """The REAL pipeline MCP server (this checkout's code) on a free TCP port,
    its ``StoreClient`` pointed at the live stack — the registry/signal items
    it reads and writes are the store's real ones, under the same user
    scoping the nodes' items carry."""
    port = _free_port()
    app = build_app(StoreClient(STACK), TOKEN)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        try:
            if httpx.get(f"{url}/health", timeout=1).status_code == 200:
                break
        except Exception:  # noqa: BLE001 - not up yet
            time.sleep(0.1)
    else:
        pytest.fail(f"MCP server did not come up on :{port}")
    yield url
    server.should_exit = True
    thread.join(timeout=10)


# -- the tests ------------------------------------------------------------------------


def test_initialize_advertises_the_one_report_rule(mcp_url):
    """The INSTRUCTIONS change reaches the agent: what a connecting client
    reads at initialize carries the one-report rule and the report_error
    escape hatch, and the tool surface is the six bare names."""
    init, _ = _run(_call_tools(mcp_url, []))
    instructions = init.instructions or ""
    assert "Call your stage's submit tool ONCE" in instructions
    assert "FIRST submission is recorded" in instructions
    assert "later submissions are refused" in instructions
    assert "report_error" in instructions

    # The tool list rides the same protocol (the unit suite checks schemas
    # in-process; this pins them over the wire).
    async def go():
        http = httpx2.AsyncClient(
            headers={"Authorization": f"Bearer {TOKEN}"}, timeout=httpx2.Timeout(30.0)
        )
        try:
            async with streamable_http_client(
                f"{mcp_url}/mcp", http_client=http
            ) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    return {t.name for t in tools.tools}
        finally:
            await http.aclose()

    names = _run(go())
    assert names == {
        "plan_submit",
        "implement_submit",
        "review_submit",
        "test_submit",
        "pr_submit",
        "report_error",
    }


def test_tool_descriptions_carry_the_contract_over_the_wire(mcp_url):
    """Issue item 1 over the REAL protocol: the description text the agent
    reads in ``tools/list`` is the surface that sits next to the tool the
    agent is about to call — every submit tool's description states its
    SIGNATURE (the parameter names) and the ONE-SHOT rule (only the FIRST
    submission is recorded; later ones are refused — point at
    ``report_error``), and ``report_error``'s states its signature, its
    guard exemption, and the escalation outcome. The unit suite pins the
    same contract in-process; this pins it over the wire (the descriptions
    survive the protocol unchanged)."""

    async def go():
        http = httpx2.AsyncClient(
            headers={"Authorization": f"Bearer {TOKEN}"}, timeout=httpx2.Timeout(30.0)
        )
        try:
            async with streamable_http_client(
                f"{mcp_url}/mcp", http_client=http
            ) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    return {t.name: t.description or "" for t in tools.tools}
        finally:
            await http.aclose()

    descs = {name: " ".join(desc.split()) for name, desc in _run(go()).items()}
    submits = {
        "plan_submit": ["plan"],
        "implement_submit": ["summary"],
        "review_submit": ["verdict", "findings", "report"],
        "test_submit": ["verdict", "findings", "report"],
        "pr_submit": ["body", "pr_number", "pr_url"],
    }
    for name, params in submits.items():
        desc = descs[name]
        # The signature: the tool name followed by its parameter list.
        assert f"{name}(" in desc, f"{name}'s wire description lacks its signature"
        for param in params:
            assert param in desc, f"{name}'s wire description lacks '{param}'"
        # The one-shot rule, in the description next to the tool.
        assert "ONCE" in desc, f"{name}'s wire description lacks the one-shot rule"
        assert "FIRST" in desc
        assert "refused" in desc
        assert "NOT RECORDED" in desc
        assert "report_error" in desc

    err = descs["report_error"]
    assert "report_error(" in err  # the signature
    assert "message" in err and "kind" in err
    assert "EVERY stage" in err  # allowed for every stage
    assert "NEVER subject to the one-shot guard" in err  # the exemption
    assert "escalation decision point" in err  # the outcome
    assert "STOP working" in err  # stop after calling


def test_first_submit_records_then_second_is_refused(mcp_url, stack):
    """The issue's bug, over the real protocol and the real store: the agent's
    probe submit is the one that lands; the second submit is refused (NOT
    RECORDED, pointing at report_error) — the signal still holds the FIRST
    output and the registry entry carries the guard stamp (with every field
    the node's registration wrote preserved)."""
    thread_id = stack.create_thread()
    try:
        _register(stack, "ses_guard_1", thread_id)

        def go():
            return _run(
                _call_tools(
                    mcp_url,
                    [
                        (
                            "ses_guard_1",
                            "test_submit",
                            {"verdict": "pass", "report": "the real result"},
                        ),
                        (
                            "ses_guard_1",
                            "test_submit",
                            {"verdict": "fail", "report": "a throwaway probe"},
                        ),
                    ],
                )
            )

        _, (first, second) = go()
        assert first.startswith("Recorded"), first
        assert second.startswith("NOT RECORDED"), second
        assert "report_error" in second
        assert "Do NOT retry" in second

        # The signal holds the FIRST report — the refusal wrote nothing.
        sig = _signal_item(stack, thread_id)
        assert sig is not None
        assert sig["output"] == "the real result"
        assert sig["verdict"] == "pass"
        assert sig["session_id"] == "ses_guard_1"

        # The guard stamp round-tripped through the real store API, keeping
        # the registration fields intact (the reset rewrite replaces them all).
        reg = _registry_item(stack, "ses_guard_1")
        assert reg and reg.get("submitted_at")
        assert reg["session"] == "ses_guard_1"
        assert reg["thread_id"] == str(thread_id)
        assert reg["stage_key"] == "test:0"
        assert reg["kind"] == "test"
    finally:
        _sweep(stack, thread_id, ["ses_guard_1"])


def test_guard_reset_by_the_nodes_re_registration(mcp_url, stack):
    """The guard resets exactly when a fresh report is due: the node's
    next-run re-registration rewrites the registry entry fresh (no
    ``submitted_at``) and clears the consumed signal — the next round's first
    submit records again."""
    thread_id = stack.create_thread()
    try:
        _register(stack, "ses_guard_2", thread_id)

        async def go():
            _, (first,) = await _call_tools(
                mcp_url,
                [
                    (
                        "ses_guard_2",
                        "test_submit",
                        {"verdict": "pass", "report": "round 1"},
                    )
                ],
            )
            # The node's next run: a fresh registration (the rewrite
            # ``_register_stage_session`` performs) + the consumed signal gone.
            _register(stack, "ses_guard_2", thread_id, run_id="run-2")
            _delete_item(stack, [*SIGNALS_NS, str(thread_id)], "test:0")
            _, (second,) = await _call_tools(
                mcp_url,
                [
                    (
                        "ses_guard_2",
                        "test_submit",
                        {"verdict": "pass", "report": "round 2"},
                    )
                ],
            )
            return first, second

        first, second = _run(go())
        assert first.startswith("Recorded"), first
        assert second.startswith("Recorded"), second
        sig = _signal_item(stack, thread_id)
        assert sig and sig["output"] == "round 2"
    finally:
        _sweep(stack, thread_id, ["ses_guard_2"])


def test_report_error_escape_hatch_over_the_real_protocol(mcp_url, stack):
    """The refusal points at report_error — over the real protocol it is the
    escape hatch both ways: it LANDS after a recorded submit (overwriting the
    signal with the error payload) and it stamps NO guard (a session whose
    first call was an error report can still submit)."""
    thread_id = stack.create_thread()
    try:
        _register(stack, "ses_guard_3", thread_id)
        _register(stack, "ses_guard_4", thread_id)

        async def go():
            _, (first, err) = await _call_tools(
                mcp_url,
                [
                    (
                        "ses_guard_3",
                        "test_submit",
                        {"verdict": "pass", "report": "x"},
                    ),
                    ("ses_guard_3", "report_error", {"message": "wrong result"}),
                ],
            )
            # Read the signal BETWEEN the batches: the later submits write the
            # same stage key (same thread) and would overwrite it.
            sig_after_err = _signal_item(stack, thread_id)
            _, (err2,) = await _call_tools(
                mcp_url,
                [("ses_guard_4", "report_error", {"message": "blocked"})],
            )
            # report_error stamps NO guard — read the registry BEFORE any
            # stage-submit of this session could stamp it.
            reg_after_err = _registry_item(stack, "ses_guard_4")
            _, (after,) = await _call_tools(
                mcp_url,
                [
                    (
                        "ses_guard_4",
                        "test_submit",
                        {"verdict": "pass", "report": "changed my mind"},
                    )
                ],
            )
            return first, err, err2, after, sig_after_err, reg_after_err

        first, err, err2, after, sig, reg = _run(go())
        assert first.startswith("Recorded")
        assert "escalating the thread" in err
        # The error report overwrote the signal (the escape hatch lands).
        assert sig and sig["status"] == "error"
        assert sig["message"] == "wrong result"
        # report_error stamps no guard: the later submit still records.
        assert err2.startswith("Recorded"), err2
        assert not reg.get("submitted_at")
        assert after.startswith("Recorded"), after
    finally:
        _sweep(stack, thread_id, ["ses_guard_3", "ses_guard_4"])


def test_late_report_writes_the_agent_error_marker(mcp_url, stack):
    """The escape hatch's second position, over the real protocol and the
    real store: a STAMPED session's report_error (the stage already recorded
    its submit — the one-shot guard is stamped; the signal can no longer
    reach a wait) lands the thread-level agent-error marker in the real
    user-scoped events namespace, carrying the report + the stage identity.
    An UNSTAMPED session's report writes NO marker (its own wait still reads
    the signal directly — a marker there would be a stale request)."""
    thread_id = stack.create_thread()
    other_id = stack.create_thread()
    try:
        _register(stack, "ses_late_1", thread_id)
        _register(stack, "ses_unstamped", other_id)

        async def go():
            _, (first, err) = await _call_tools(
                mcp_url,
                [
                    (
                        "ses_late_1",
                        "test_submit",
                        {"verdict": "pass", "report": "x"},
                    ),
                    (
                        "ses_late_1",
                        "report_error",
                        {"message": "wrong result", "kind": "blocked"},
                    ),
                ],
            )
            _, (err2,) = await _call_tools(
                mcp_url,
                [("ses_unstamped", "report_error", {"message": "blocked"})],
            )
            return first, err, err2

        first, err, err2 = _run(go())
        assert first.startswith("Recorded")
        assert "escalating the thread" in err
        assert err2.startswith("Recorded")

        # The stamped session's late report landed the marker — in the real,
        # user-scoped events namespace, with the report + stage identity.
        marker = _agent_error_item(stack, thread_id)
        assert marker is not None
        assert marker["message"] == "wrong result"
        assert marker["kind"] == "blocked"
        assert marker["session_id"] == "ses_late_1"
        assert marker["stage_id"] == "test"
        assert marker["stage_key"] == "test:0"
        assert marker["at"]  # ISO timestamp
        # The unstamped session's report wrote NO marker.
        assert _agent_error_item(stack, other_id) is None
    finally:
        _sweep(stack, thread_id, ["ses_late_1"])
        _sweep(stack, other_id, ["ses_unstamped"])


def test_unregistered_session_cannot_submit(mcp_url, stack):
    """The registration check still shadows the guard: an unknown session id
    is refused (no signal, no stamp) — the one-shot guard never becomes the
    first line of defense."""
    thread_id = stack.create_thread()
    try:
        def go():
            return _run(
                _call_tools(
                    mcp_url,
                    [
                        (
                            "ses_stranger",
                            "test_submit",
                            {"verdict": "pass", "report": "who am I"},
                        )
                    ],
                )
            )

        _, (ack,) = go()
        assert ack.startswith("ERROR"), ack
        assert "not registered" in ack
        assert _signal_item(stack, thread_id) is None
        assert _registry_item(stack, "ses_stranger") is None
    finally:
        _sweep(stack, thread_id, [])


def _sweep(stack, thread_id, session_ids) -> None:
    """Best-effort cleanup: the registry items, this thread's signal items,
    and the agent-error marker (the late-report carrier)."""
    for sid in session_ids:
        _delete_item(stack, REGISTRY_NS, sid)
    for key in ("test:0",):
        _delete_item(stack, [*SIGNALS_NS, str(thread_id)], key)
    _delete_item(stack, [*EVENTS_NS, str(thread_id)], "agent_error")
    try:
        stack.client.delete(f"{STACK}/threads/{thread_id}")
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass
