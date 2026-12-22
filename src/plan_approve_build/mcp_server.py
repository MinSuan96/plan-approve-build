"""Pipeline MCP server — the agent→system signaling bus (Phase 1).

The agents' primary channel to the system: every agent stage reports its
result THROUGH this server, and the node that runs the stage waits for the
report instead of reading the agent's last chat message (an idle main agent
that delegated its work away is no longer mistaken for a finished stage).

Architecture (``mcp_signals.py`` carries the shared contract):

- Transport: Streamable HTTP (the SDK's ``streamable_http_app``) at ``/mcp``,
  served by uvicorn — the ``pipeline_mcp`` compose service (one ``docker
  compose up -d`` with the rest of the stack). OpenCode connects to it as a
  remote MCP server (``opencode mcp add pipeline --url ... --header
  'Authorization=Bearer {env:PAB_MCP_TOKEN}'`` — see SETUP.md).
- Identity: OpenCode sends the CALLING session's id on every tool call
  (``_meta["ai.opencode/sessionID"]``). The node registers each stage session
  in the store registry BEFORE the prompt is sent; every tool call resolves
  that session to its stage context — unregistered sessions (stray agents,
  subagents' own sessions) are rejected, and a registered one can only signal
  for ITS stage (tool kind vs registry kind).
- The bus itself is the LangGraph STORE: signals are written here (Aegra
  ``/store/items`` — the same routes the queue worker uses, which scope them
  under the authenticated user) and polled by the node via its store client.
  Neither side calls the other; a signal that lands while a node is dead
  survives for the re-enqueued run.
- Auth: a shared Bearer token (``MCP_AUTH_TOKEN``) on the HTTP layer — it
  authenticates the OpenCode server; the session id ROUTES (correlation, not
  auth, per OpenCode's own guidance). Single-tenant posture: the store user
  the HTTP API scopes by must be the pipeline's user (``anonymous`` — like
  the queue worker's ``QUEUE_USER_ID``).

Tools (Phase 1): one per agent stage kind — ``plan_submit``,
``implement_submit``, ``review_submit`` (structured verdict + findings),
``test_submit`` (structured verdict + failed checks), ``pr_submit`` — plus
``report_error`` (any stage). Phase 2 adds ``ask_user``, multi-plan proposals
and the read-only info tools; the registry/signal shapes below already carry
what they need.

Run (compose service, or locally)::

    uv run python -m plan_approve_build.mcp_server

Env: ``AEGRA_URL`` (default ``http://localhost:2026``), ``MCP_AUTH_TOKEN``
(REQUIRED — the service refuses to start without it), ``MCP_PORT``
(default 2027).
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Literal

import httpx
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from starlette.responses import JSONResponse

from plan_approve_build.mcp_signals import (
    AGENT_ERROR_KEY,
    EVENTS_NS,
    REGISTRY_NS,
    SESSION_META_KEY,
    STATUS_ERROR,
    TOOL_KINDS,
    SIGNALS_NS,
    agent_error_payload,
    event_channel,
    complete_payload,
    error_payload,
    now_iso,
    poke_message,
)

log = logging.getLogger("plan_approve_build.mcp_server")

# The server name OpenCode must register it under: the agent sees the tools
# normalized as ``pipeline_plan_submit`` etc. (``<server>_<tool>``) — the
# prompt templates reference those names, and SETUP.md mandates this name.
SERVER_NAME = "pipeline"

INSTRUCTIONS = """Pipeline stage reporting.

Chat is not the result. Call your stage's submit tool ONCE when done; only the FIRST submission is recorded and later submissions are refused. If you cannot finish, or the recorded result is wrong, call `report_error`, then stop. Tools are authorized per OpenCode session."""


# -- the store client -------------------------------------------------------------


class StoreClient:
    """Minimal async client for the Aegra store HTTP API — the same routes
    the queue worker uses (``GET``/``PUT /store/items``). The API scopes every
    namespace under the authenticated user (single-tenant: ``anonymous``),
    which is exactly where the nodes read and write the same items through
    their direct store client."""

    def __init__(self, base_url: str, *, transport: Any = None, timeout: float = 15.0):
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"), timeout=timeout, transport=transport
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def get_item(self, namespace: list[str], key: str) -> dict | None:
        """One store item's value (``None`` when it does not exist)."""
        r = await self._http.get(
            "/store/items", params={"namespace": ".".join(namespace), "key": key}
        )
        if r.status_code == 404:
            return None
        r.raise_for_status()
        value = (r.json() or {}).get("value")
        return value if isinstance(value, dict) else None

    async def put_item(self, namespace: list[str], key: str, value: dict) -> None:
        r = await self._http.put(
            "/store/items", json={"namespace": namespace, "key": key, "value": value}
        )
        r.raise_for_status()


# -- the event-bus publisher -------------------------------------------------------


class SignalPublisher:
    """Best-effort Redis poke publisher (the event bus's wake-up layer —
    ``mcp_signals.event_channel``): after a store-marker write, tells the
    waiting node "look now". A lost poke only costs latency (the node's
    fallback cadence re-reads the store), so a publish failure is logged,
    never raised. ``redis_url=None`` / no client -> publishing is a no-op
    (the stack runs store-polling, exactly like before the bus)."""

    def __init__(self, redis_url: str | None = None, client: Any = None):
        self._redis = client
        if self._redis is None and redis_url:
            from redis import asyncio as redis_asyncio

            self._redis = redis_asyncio.from_url(redis_url)

    async def publish(
        self, thread_id: str, status: str, stage_key: str | None = None
    ) -> None:
        if self._redis is None or not thread_id:
            return
        try:
            await self._redis.publish(
                event_channel(str(thread_id)),
                json.dumps(poke_message(status, stage_key)),
            )
        except Exception as exc:  # noqa: BLE001 — best effort by contract
            log.warning(
                "signal poke publish failed (thread %s, status %s): %s — the "
                "node's fallback read covers it",
                thread_id,
                status,
                exc,
            )


# -- the tool core ------------------------------------------------------------------


def _session_id(ctx: Context | None) -> str | None:
    """The calling OpenCode session's id — the ``_meta`` the SDK carries per
    request (OpenCode puts it there on every tool call:
    ``CallToolRequest.params._meta["ai.opencode/sessionID"]``). Correlation
    key for the registry lookup; ``None`` when the call carries none."""
    try:
        meta = ctx.request_context.meta if ctx is not None else None
    except Exception:  # noqa: BLE001 — no request context (nested/CLI call)
        meta = None
    if not isinstance(meta, dict):
        return None
    sid = meta.get(SESSION_META_KEY)
    return str(sid) if sid else None


ERROR_DETAIL_MAX_CHARS = 300


def _error_detail(exc: BaseException) -> str:
    """Collapse and bound exception text shown to an agent."""
    text = " ".join(str(exc or "").split())
    if len(text) > ERROR_DETAIL_MAX_CHARS:
        text = text[:ERROR_DETAIL_MAX_CHARS].rstrip() + "…"
    return text


async def _submit(
    store: StoreClient,
    session_id: str | None,
    tool: str,
    payload: dict,
    publisher: SignalPublisher | None = None,
) -> str:
    """Resolve the calling session, authorize it for ``tool``, and record the
    signal. Returns the ack/error string the AGENT sees (a plain string, not a
    protocol error — the model can read it and react: call the right tool,
    retry a failed write, or stop)."""
    if not session_id:
        return (
            "ERROR: no OpenCode session id — cannot identify the reporting stage. "
            "Do not retry; the pipeline MCP server is not connected as expected."
        )
    try:
        reg = await store.get_item(list(REGISTRY_NS), session_id)
    except Exception as exc:  # noqa: BLE001 — a store blip is retryable, not fatal
        log.exception("registry read failed for session %s (%s)", session_id, tool)
        return (
            f"ERROR: the pipeline store is unreachable ({_error_detail(exc)}). "
            "Retry the same tool call."
        )
    if not reg or not reg.get("thread_id") or not reg.get("stage_key"):
        return (
            f"ERROR: OpenCode session {session_id} is not registered with the "
            "pipeline. Do not retry; check MCP registration with `opencode mcp list`."
        )
    expected = TOOL_KINDS.get(tool)
    if expected is not None and reg.get("kind") != expected:
        return (
            f"ERROR: stage '{reg.get('stage_id')}' (kind '{reg.get('kind')}') cannot "
            f"use '{tool}'; it belongs to '{expected}' sessions. Call your stage tool "
            f"or report_error if you cannot finish."
        )
    # The one-shot guard: the waiting node takes the FIRST signal and never
    # re-arms, so refuse later submissions instead of silently ignoring them.
    # A later round re-registers the session and accepts a fresh submission.
    # report_error is exempt (TOOL_KINDS maps it to None).
    if expected is not None and reg.get("submitted_at"):
        log.info(
            "duplicate submit refused: session=%s stage=%s tool=%s",
            session_id,
            reg.get("stage_id"),
            tool,
        )
        return (
            f"NOT RECORDED — stage '{reg.get('stage_id')}' has already reported: "
            "only the FIRST submission is recorded. Do NOT retry this tool. If the "
            "recorded result is wrong, call report_error. A later round accepts a "
            "fresh submission after re-registration."
        )
    payload = {
        **payload,
        "session_id": session_id,
        "stage_id": reg.get("stage_id"),
        "stage_key": reg.get("stage_key"),
    }
    namespace = [*SIGNALS_NS, str(reg["thread_id"])]
    try:
        await store.put_item(namespace, str(reg["stage_key"]), payload)
    except Exception as exc:  # noqa: BLE001 — the agent retries the call
        log.exception("signal write failed for session %s (%s)", session_id, tool)
        return (
            f"ERROR: the result could not be recorded (store write failed: "
            f"{_error_detail(exc)}). Retry the same tool call."
        )
    # The event-bus wake: the marker is in the store (the truth); the poke
    # tells the waiting node to look NOW (best effort — a lost poke only
    # costs the node its fallback-cadence latency).
    if publisher is not None:
        await publisher.publish(
            str(reg["thread_id"]), str(payload.get("status") or ""), reg.get("stage_key")
        )
    # The LATE report's carrier (the escape hatch's second position): the
    # stage ALREADY reported (the one-shot guard is stamped — its signal was
    # consumed by the wait that finished), so this error signal can no longer
    # reach any wait: it would be dead-lettered while the thread sits at a
    # gate (or moves on to a later stage whose wait reads a DIFFERENT stage
    # key). Write the thread-level agent-error marker (events/<thread_id> ->
    # agent_error) next to the signal, including the caller's session/stage
    # identity: the queue worker's escalation pass finds it and brings a
    # paused thread to the escalation decision point, the gate merges the
    # message AND that identity into the escalation context on the ``escalate``
    # decision, and any active stage's wait loop bails on it while preserving
    # the reporter as the escalation source (a marker landing BEFORE the next
    # stage's fresh-send clear is consumed by that clear — the gate-less
    # chain's coverage limit, ARCHITECTURE.md §6). NOT best-effort: a lost
    # marker silently re-creates the reported bug, so a write failure answers
    # the retryable error (safe — report_error never stamps the guard, so the
    # retry never meets it). An UNSTAMPED report_error keeps the signal-only
    # path: the stage's OWN wait is still reading its key and raises directly.
    if payload.get("status") == STATUS_ERROR and reg.get("submitted_at"):
        try:
            await store.put_item(
                [*EVENTS_NS, str(reg["thread_id"])],
                AGENT_ERROR_KEY,
                agent_error_payload(
                    str(payload.get("message") or ""),
                    str(payload.get("kind") or "fatal"),
                    session_id=session_id,
                    stage_id=reg.get("stage_id"),
                    stage_key=reg.get("stage_key"),
                ),
            )
        except Exception as exc:  # noqa: BLE001 — the agent retries the call
            log.exception(
                "agent-error marker write failed for session %s (%s)", session_id, tool
            )
            return (
                f"ERROR: the error report could not be escalated (store write "
                f"failed: {_error_detail(exc)}). Retry the same tool call."
            )
    # Stamp the one-shot guard AFTER the signal write succeeded (stage-submit
    # tools only — report_error never stamps). Ordering matters: a failed
    # signal write above returns "Retry the same tool call" with NO stamp, so
    # the retry never meets the guard; a failed stamp here degrades to
    # last-write-wins (the first report is never lost). The node's per-run
    # re-registration rewrites this entry fresh, resetting the guard for the
    # next round / retry / escalation restart.
    if TOOL_KINDS.get(tool) is not None:
        try:
            await store.put_item(
                list(REGISTRY_NS), session_id, {**reg, "submitted_at": now_iso()}
            )
        except Exception as exc:  # noqa: BLE001 — best effort by design
            log.warning(
                "guard stamp failed for session %s (%s): %s", session_id, tool, exc
            )
    log.info(
        "signal recorded: session=%s stage=%s tool=%s status=%s",
        session_id,
        reg.get("stage_id"),
        tool,
        payload.get("status"),
    )
    if payload.get("status") == STATUS_ERROR:
        if reg.get("submitted_at"):
            return (
                "Recorded — the pipeline is escalating the thread because a "
                "recorded result was reported wrong. Stop working now."
            )
        return (
            "Recorded — the pipeline is failing and escalating this stage. "
            "Stop working now; do not retry or continue."
        )
    return (
        f"Recorded — stage '{reg.get('stage_id')}' result received. "
        "End your turn; do not start new work."
    )


# -- the server ---------------------------------------------------------------------


def build_server(store: StoreClient, publisher: SignalPublisher | None = None) -> MCPServer:
    """The pipeline MCP server: one submit tool per agent stage kind + the
    error reporter. Tool names are BARE (``plan_submit``) — OpenCode
    normalizes them as ``<server>_<tool>`` under the registered server name
    (``pipeline``), which is what the prompt templates reference. The
    ``publisher`` (event bus) is best-effort: every tool pokes the waiting
    node after its store write."""
    server = MCPServer(name=SERVER_NAME, instructions=INSTRUCTIONS)

    @server.tool()
    async def plan_submit(plan: str, ctx: Context) -> str:
        """Submit the PLAN result.
        Signature: `plan_submit(plan: string)` — `plan` is the final plan markdown.
        Call ONCE. Only the FIRST submission is recorded; later submissions are
        refused (NOT RECORDED). If the recorded result is wrong, call `report_error`."""
        return await _submit(
            store, _session_id(ctx), "plan_submit", complete_payload(plan), publisher
        )

    @server.tool()
    async def implement_submit(summary: str, ctx: Context) -> str:
        """Submit the IMPLEMENTATION result.
        Signature: `implement_submit(summary: string)` — `summary` briefly describes
        what changed. Commit and push before calling. Call ONCE. Only the FIRST
        submission is recorded; later submissions are refused (NOT RECORDED). If the
        recorded result is wrong, call `report_error`."""
        return await _submit(
            store,
            _session_id(ctx),
            "implement_submit",
            complete_payload(summary),
            publisher,
        )

    @server.tool()
    async def review_submit(
        verdict: Literal["clean", "findings"],
        findings: list[str] | None = None,
        report: str = "",
        ctx: Context = None,  # type: ignore[assignment]  # injected by annotation
    ) -> str:
        """Submit the REVIEW result.
        Signature: `review_submit(verdict: "clean"|"findings", findings: string[]|null, report: string)`
        — `verdict` is required; `findings` lists actionable issues; `report` is
        review prose. Call ONCE. Only the FIRST submission is recorded; later
        submissions are refused (NOT RECORDED). If the recorded result is wrong,
        call `report_error`."""
        return await _submit(
            store,
            _session_id(ctx),
            "review_submit",
            complete_payload(report, verdict=verdict, findings=findings or []),
            publisher,
        )

    @server.tool()
    async def test_submit(
        verdict: Literal["pass", "fail"],
        findings: list[str] | None = None,
        report: str = "",
        ctx: Context = None,  # type: ignore[assignment]
    ) -> str:
        """Submit the TEST result.
        Signature: `test_submit(verdict: "pass"|"fail", findings: string[]|null, report: string)`
        — `verdict` is required; `findings` lists failed checks with error/exit code
        and key output; `report` records checks, evidence, commits, and teardown.
        Call ONCE. Only the FIRST submission is recorded; later submissions are
        refused (NOT RECORDED). If the recorded result is wrong, call `report_error`."""
        return await _submit(
            store,
            _session_id(ctx),
            "test_submit",
            complete_payload(report, verdict=verdict, findings=findings or []),
            publisher,
        )

    @server.tool()
    async def pr_submit(
        body: str,
        pr_number: int | None = None,
        pr_url: str | None = None,
        ctx: Context = None,  # type: ignore[assignment]  # SDK-injected by annotation
    ) -> str:
        """Submit the PULL REQUEST result.
        Signature: `pr_submit(body: string, pr_number: int|null, pr_url: string|null)`
        — `body` is the PR markdown; `pr_number` and `pr_url` identify the created PR.
        Conflict-resolution runs may send only `body`. Call ONCE. Only the FIRST
        submission is recorded; later submissions are refused (NOT RECORDED). If the
        recorded result is wrong, call `report_error`."""
        return await _submit(
            store,
            _session_id(ctx),
            "pr_submit",
            complete_payload(body, pr_number=pr_number, pr_url=pr_url),
            publisher,
        )

    @server.tool()
    async def report_error(
        message: str,
        kind: str = "fatal",
        ctx: Context = None,  # type: ignore[assignment]  # SDK-injected by annotation
    ) -> str:
        """Report that the stage cannot finish or that its recorded result is wrong.
        Signature: `report_error(message: string, kind: string = "fatal")` — `message`
        explains the problem; `kind` tags it. Allowed for EVERY stage and NEVER
        subject to the one-shot guard. The escalation comes from THIS calling
        stage: before a submit it fails the waiting stage; after a recorded
        submit it carries this stage's identity to the escalation decision
        point, even when a later stage consumes the report. STOP working after
        calling it."""
        return await _submit(
            store,
            _session_id(ctx),
            "report_error",
            error_payload(message, kind or "fatal"),
            publisher,
        )

    @server.custom_route("/health", methods=["GET"])
    async def health(_request):  # pragma: no cover — trivial
        """Liveness for the compose healthcheck (no auth — like the SDK's
        other custom routes)."""
        return JSONResponse({"ok": True, "service": "pipeline-mcp"})

    return server


# -- the HTTP app --------------------------------------------------------------------


class BearerAuthMiddleware:
    """Pure-ASGI Bearer auth for everything except the exempt paths (the
    health route). The token authenticates the OpenCode server; the tool-call
    session id (resolved through the registry) routes — correlation, not
    auth, per OpenCode's guidance on ``_meta`` session ids."""

    def __init__(
        self,
        app: Any,
        token: str,
        exempt_paths: frozenset[str] = frozenset({"/health"}),
    ):
        self._app = app
        self._token = token
        self._exempt = exempt_paths

    async def __call__(self, scope, receive, send) -> None:  # noqa: ANN001
        if scope["type"] == "http" and scope.get("path", "") not in self._exempt:
            headers = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in scope.get("headers", [])
            }
            if headers.get("authorization", "") != f"Bearer {self._token}":
                body = b'{"error":"unauthorized"}'
                await send(
                    {
                        "type": "http.response.start",
                        "status": 401,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode()),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
        await self._app(scope, receive, send)


def build_app(
    store: StoreClient, token: str, publisher: SignalPublisher | None = None
):
    """The served app: the MCP Streamable HTTP endpoint (``/mcp``) + the
    health route, behind the Bearer middleware."""
    server = build_server(store, publisher)
    # host="0.0.0.0" (not the SDK's default "127.0.0.1") so the SDK does NOT
    # auto-enable DNS-rebinding protection, which would reject any request
    # whose Host header is not loopback (e.g. clients connecting via the
    # Tailscale/LAN IP → 421 Invalid Host header). The Bearer token below is
    # the gate; uvicorn binds 0.0.0.0 in main() anyway.
    mcp_app = server.streamable_http_app(host="0.0.0.0")
    return BearerAuthMiddleware(mcp_app, token)


def main() -> None:  # pragma: no cover — the process entrypoint
    import uvicorn

    token = os.environ.get("MCP_AUTH_TOKEN", "").strip()
    if not token:
        raise SystemExit(
            "MCP_AUTH_TOKEN is required — the OpenCode servers authenticate "
            "with it (see .env.example / SETUP.md)"
        )
    url = os.environ.get("AEGRA_URL", "http://localhost:2026")
    port = int(os.environ.get("MCP_PORT", "2027"))
    logging.basicConfig(level=os.environ.get("MCP_LOG_LEVEL", "INFO").upper())
    store = StoreClient(url)
    # The event bus (Redis wake-up pokes): unset -> store-polling only.
    publisher = SignalPublisher(os.environ.get("REDIS_URL"))
    log.info("pipeline MCP server on :%d/mcp (Aegra: %s)", port, url)
    uvicorn.run(build_app(store, token, publisher), host="0.0.0.0", port=port)


if __name__ == "__main__":  # pragma: no cover
    main()
