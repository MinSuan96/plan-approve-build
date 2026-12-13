"""Unit tests for the pipeline MCP server (the agent→system signaling bus).

The Aegra store HTTP API is faked at the transport level (the same routes the
queue worker uses, with its user-scoping emulated): the server's tool core is
exercised end to end — registry resolution, kind validation, signal writes —
without a running stack. The auth middleware and the tool SCHEMAS (what the
model sees) are covered too.

The suite is synchronous (no pytest-asyncio here): each async exercise runs
through ``asyncio.run`` via :func:`_run`.
"""

from __future__ import annotations

import asyncio
import json

import httpx

from plan_approve_build.mcp_server import (
    BearerAuthMiddleware,
    StoreClient,
    _session_id,
    _submit,
    build_server,
)
from plan_approve_build.mcp_signals import REGISTRY_NS, STATUS_COMPLETE, STATUS_ERROR

REGISTRY = ("users", "anonymous", *REGISTRY_NS)  # what the HTTP API scopes to
SIGNALS = ("users", "anonymous", "pipeline", "mcp", "signals")


def _run(coro):
    return asyncio.run(coro)


class FakeAegra:
    """The store API surface the MCP server uses, in memory: GET/PUT
    /store/items with Aegra's user-scoping (everything lands under
    ``users/anonymous``)."""

    def __init__(self):
        self.items: dict[tuple[tuple[str, ...], str], dict] = {}
        self.fail_puts = False

    def seed_registry(self, session_id: str, **overrides) -> None:
        value = {
            "session": session_id,
            "thread_id": "7",
            "user_id": "anonymous",
            "stage_id": "review",
            "stage_key": "review:0",
            "kind": "review",
            "role": "dev",
        }
        value.update(overrides)
        self.items[(REGISTRY, session_id)] = value

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/store/items":
            ns = ("users", "anonymous", *request.url.params["namespace"].split("."))
            key = request.url.params["key"]
            value = self.items.get((ns, key))
            if value is None:
                return httpx.Response(404, json={"detail": "not found"})
            return httpx.Response(200, json={"key": key, "value": value, "namespace": list(ns)})
        if request.method == "PUT" and path == "/store/items":
            if self.fail_puts:
                return httpx.Response(500, json={"detail": "store down"})
            body = json.loads(request.content)
            ns = ("users", "anonymous", *body["namespace"])
            self.items[(ns, body["key"])] = body["value"]
            return httpx.Response(204)
        return httpx.Response(404, json={"detail": f"unmocked {request.method} {path}"})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def signal(self, thread_id: str = "7", stage_key: str = "review:0") -> dict | None:
        return self.items.get(((*SIGNALS, thread_id), stage_key))


class StubCtx:
    """Stand-in for the SDK's Context: the request ``_meta`` is all the tools
    read from it."""

    def __init__(self, meta):
        self.request_context = type("RC", (), {"meta": meta})()


# -- session-id extraction ---------------------------------------------------------


def test_session_id_comes_from_the_request_meta():
    assert _session_id(StubCtx({"ai.opencode/sessionID": "ses_9"})) == "ses_9"
    assert _session_id(StubCtx({})) is None
    assert _session_id(StubCtx(None)) is None
    assert _session_id(None) is None


# -- the tool core -------------------------------------------------------------------


def test_registered_session_submits_its_signal():
    aegra = FakeAegra()
    aegra.seed_registry("ses_1")
    store = StoreClient("http://aegra", transport=aegra.transport())

    async def go():
        return await _submit(
            store, "ses_1", "review_submit", {"status": STATUS_COMPLETE, "output": "report"}
        )

    ack = _run(go())
    assert ack.startswith("Recorded")
    sig = aegra.signal()
    assert sig is not None
    assert sig["status"] == STATUS_COMPLETE
    assert sig["session_id"] == "ses_1"
    assert sig["stage_id"] == "review"
    assert sig["stage_key"] == "review:0"


def test_unregistered_session_is_rejected():
    aegra = FakeAegra()
    store = StoreClient("http://aegra", transport=aegra.transport())

    async def go():
        return await _submit(store, "ses_unknown", "plan_submit", {"status": STATUS_COMPLETE})

    ack = _run(go())
    assert ack.startswith("ERROR")
    assert "not registered" in ack
    assert aegra.signal() is None


def test_missing_session_id_is_rejected():
    aegra = FakeAegra()
    aegra.seed_registry("ses_1")
    store = StoreClient("http://aegra", transport=aegra.transport())

    async def go():
        return await _submit(store, None, "plan_submit", {"status": STATUS_COMPLETE})

    ack = _run(go())
    assert ack.startswith("ERROR")
    assert "no OpenCode session id" in ack


def test_wrong_tool_for_the_stage_is_rejected():
    aegra = FakeAegra()
    aegra.seed_registry("ses_1", kind="plan", stage_id="plan", stage_key="plan")
    store = StoreClient("http://aegra", transport=aegra.transport())

    async def go():
        return await _submit(store, "ses_1", "review_submit", {"status": STATUS_COMPLETE})

    ack = _run(go())
    assert ack.startswith("ERROR")
    assert "belongs to 'review' sessions" in ack


def test_report_error_is_allowed_for_any_stage():
    aegra = FakeAegra()
    aegra.seed_registry("ses_1", kind="plan", stage_id="plan", stage_key="plan")
    store = StoreClient("http://aegra", transport=aegra.transport())

    async def go():
        return await _submit(
            store,
            "ses_1",
            "report_error",
            {"status": STATUS_ERROR, "message": "no access", "kind": "blocked"},
        )

    ack = _run(go())
    assert "failing and escalating" in ack
    sig = aegra.signal(stage_key="plan")
    assert sig["status"] == STATUS_ERROR
    assert sig["message"] == "no access"
    assert sig["kind"] == "blocked"


def test_failed_store_write_tells_the_agent_to_retry():
    """The registry read lands but the signal write fails (a store blip): the
    agent is told to RETRY the same call — the report is not lost."""
    aegra = FakeAegra()
    aegra.seed_registry("ses_1")
    aegra.fail_puts = True
    store = StoreClient("http://aegra", transport=aegra.transport())

    async def go():
        return await _submit(
            store, "ses_1", "review_submit", {"status": STATUS_COMPLETE, "output": "x"}
        )

    ack = _run(go())
    assert ack.startswith("ERROR")
    assert "Retry the same tool call" in ack
    assert aegra.signal() is None


# -- the server: tool schemas --------------------------------------------------------


def test_tool_schemas_hide_the_context_and_expose_the_contract():
    aegra = FakeAegra()
    store = StoreClient("http://aegra", transport=aegra.transport())
    server = build_server(store)

    async def go():
        return {t.name: t for t in await server.list_tools()}

    tools = _run(go())
    assert set(tools) == {
        "plan_submit",
        "implement_submit",
        "review_submit",
        "test_submit",
        "pr_submit",
        "report_error",
    }
    for name, tool in tools.items():
        props = tool.input_schema.get("properties") or {}
        assert "ctx" not in props, f"context leaked into {name}'s schema"
    assert sorted(tools["plan_submit"].input_schema["properties"]) == ["plan"]
    assert sorted(tools["implement_submit"].input_schema["properties"]) == ["summary"]
    assert sorted(tools["pr_submit"].input_schema["properties"]) == ["body"]
    review = tools["review_submit"].input_schema["properties"]["verdict"]
    assert sorted(review["enum"]) == ["clean", "findings"]
    test = tools["test_submit"].input_schema["properties"]["verdict"]
    assert sorted(test["enum"]) == ["fail", "pass"]
    assert "kind" in tools["report_error"].input_schema["properties"]


def test_call_without_a_request_context_degrades_gracefully():
    """A call that carries no request context (no ``_meta`` session id) gets
    the actionable error string — never a crash."""
    aegra = FakeAegra()
    store = StoreClient("http://aegra", transport=aegra.transport())
    server = build_server(store)

    async def go():
        return await server.call_tool("plan_submit", {"plan": "x"}, context=None)

    result = _run(go())
    text = result.content[0].text if result.content else ""
    assert text.startswith("ERROR")


# -- the auth middleware ---------------------------------------------------------------


class _EchoApp:
    """Downstream stand-in: 200 for anything that reaches it."""

    async def __call__(self, scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


def _call(app: object, path: str, auth: str | None) -> int:
    """Drive the ASGI app directly; returns the response status."""
    headers = [] if auth is None else [(b"authorization", auth.encode())]
    scope = {"type": "http", "path": path, "method": "POST", "headers": headers}
    status: dict = {}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            status["code"] = message["status"]

    asyncio.run(app(scope, receive, send))  # type: ignore[arg-type]
    return status.get("code", 0)


def test_bearer_middleware_gates_everything_but_health():
    app = BearerAuthMiddleware(_EchoApp(), "tok")
    assert _call(app, "/mcp", None) == 401
    assert _call(app, "/mcp", "Bearer wrong") == 401
    assert _call(app, "/mcp", "Basic tok") == 401
    assert _call(app, "/mcp", "Bearer tok") == 200
    assert _call(app, "/health", None) == 200
