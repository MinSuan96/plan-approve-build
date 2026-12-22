"""Pipeline MCP signal bus — the shared contract between the MCP server and the nodes.

The agent→system communication runs through LangGraph STORE items, so neither
side ever calls the other directly:

- **Registry** (``pipeline/mcp/registry``, user-scoped): one item per OpenCode
  session, written by the node the moment a stage session is resolved — BEFORE
  the prompt is sent. Key: the OpenCode session id. Value:
  ``{session, thread_id, user_id, stage_id, stage_key, kind, role, run_id,
  at}``. The MCP server resolves every inbound tool call through it (OpenCode
  sends the calling session's id in the request's ``_meta`` under
  :data:`SESSION_META_KEY`), so an unregistered session — a stray agent, a
  subagent's own session — is rejected, and a registered one can only signal
  for ITS stage. After a stage's FIRST recorded submit the MCP server stamps
  ``submitted_at`` onto the entry — the one-shot guard: a later submit from
  the same session is refused (NOT RECORDED) instead of silently overwriting
  the signal the waiting node has already taken. The node's per-run
  re-registration (``_register_stage_session``) rewrites the entry fresh,
  clearing the guard for the next round.
- **Signals** (``pipeline/mcp/signals/<thread_id>``, user-scoped): one item
  per stage key, written by the MCP server when the agent calls its submit
  (or error) tool and polled by the node that runs the stage. A signal IS the
  stage's result — the agent's last chat message is never read.

Namespaces here are RELATIVE — callers user-scope them like every other
``pipeline/*`` namespace (:func:`plan_approve_build.graph.user_scoped`;
``PipelineServices`` precomputes both). The MCP server reaches the same items
through the Aegra store HTTP API, which scopes by the authenticated identity
(single-tenant: ``anonymous`` — the same posture as the queue worker).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

# Relative namespaces (user-scoped by the callers):
# - registry: key <opencode_session_id> -> the stage context (flat — the MCP
#   server looks a session up WITHOUT knowing its thread);
# - signals: + (<thread_id>,) -> key <stage_key> -> the reported result.
REGISTRY_NS = ("pipeline", "mcp", "registry")
SIGNALS_NS = ("pipeline", "mcp", "signals")

# The ``_meta`` key OpenCode puts the CALLING session's id under on every
# tool call (``CallToolRequest.params._meta["ai.opencode/sessionID"]`` —
# direct tools AND Code Mode, stdio AND Streamable HTTP). Correlation only —
# the Bearer token authenticates; the session id routes.
SESSION_META_KEY = "ai.opencode/sessionID"

# Signal statuses. A node acts ONLY on the two complete statuses; anything
# else (a tombstone from the stale-signal clear, a malformed item) is ignored
# until the deadline.
STATUS_COMPLETE = "complete"
STATUS_ERROR = "error"

# The HALT statuses (thread-level marker ``events_ns/<thread_id> -> halt``):
# the dashboard's Stop / Delete buttons write them; a waiting node reads the
# marker on every store-check iteration. "stopped" bails the stage into the
# "stopped" escalation (the user decision point); "deleted" exits the stage
# quietly (the thread and its checkpoint are gone — an escalation would have
# nowhere to land).
STATUS_STOPPED = "stopped"
STATUS_DELETED = "deleted"

# Relative namespace for the halt marker (user-scoped by the callers, like
# every ``pipeline/*`` namespace): one item per thread, key ``halt``.
EVENTS_NS = ("pipeline", "events")
HALT_KEY = "halt"
# The AGENT-ERROR marker: the thread-level escape hatch of the report bus
# (same namespace as the halt marker, key ``agent_error``). Written by the
# MCP server's ``report_error`` ONLY when the calling session's registry
# entry ALREADY carries ``submitted_at`` — the stage's signal has been
# consumed by its (now-finished) wait, so a signal-only report is dead-
# lettered. The marker carries the reporter's session/stage identity so its
# consumer can escalate from the CALLING stage rather than the node that
# happens to receive the report. Consumers, exactly once per report: the
# queue worker's escalation pass (a thread paused at a gate is resumed with
# ``escalate``), the gate node (merges the message and caller identity into
# the escalation context on the ``escalate`` decision), and the stage wait
# loops (a late report from an earlier stage's agent bails the CURRENT wait
# while preserving the reporter as the escalation source — the marker is
# thread-level, so EVERY wait active when it lands sees it). Cleared by the
# fresh-send clear like the halt marker: a "continue" past the escalation IS
# the human's answer to the report, so a stale request must never re-bail the
# retried stage. LIMIT: the clear cannot tell that case from a marker landing
# BEFORE the next stage's fresh send in a gate-less chain — such a report is
# consumed there and reaches no wait (ARCHITECTURE.md §6).
AGENT_ERROR_KEY = "agent_error"


# -- the event bus (Redis wake-up pokes) ----------------------------------------
#
# The store remains the truth: every marker above is what a node acts on. The
# Redis channel is a WAKE-UP layer — the publisher pokes "look at the store
# now" after writing the marker, and the waiting node listens instead of
# sleeping between polls. Pub/sub has no persistence, so a lost poke only
# costs latency: the wait re-reads the store on every poke AND on a fallback
# cadence (the no-Redis degradation floor equals the old poll interval).

def event_channel(thread_id: str) -> str:
    """The wake-up channel for a thread — every event that can release a
    waiting node on it rides the same channel (the node re-reads the store
    markers, so the message body is never parsed)."""
    return f"pipeline:events:{thread_id}"


# Wait-loop pacing: the node listens for a poke for one CHUNK window (the
# deadline is checked every window — a timeout fires within one chunk), and
# re-reads the store on every FALLBACK_CHUNKS-th idle window when no poke
# arrived (the degradation floor when Redis is down or unconfigured).
CHUNK_SECS = 1.0
FALLBACK_CHUNKS = 2


def poke_message(status: str, stage_key: str | None = None) -> dict[str, Any]:
    """The poke published alongside a store marker: ``{status, stage_key,
    at}``. Nodes treat ANY message on the thread's channel as a wake-up —
    the body is for debuggability, never parsed (the store is the truth)."""
    return {"status": status, "stage_key": stage_key, "at": now_iso()}

# MCP tool name -> the stage kind it belongs to (``None``: ANY registered
# stage may call it). The server validates the calling session's registered
# kind against this — a plan session calling ``review_submit`` is refused.
TOOL_KINDS: dict[str, str | None] = {
    "plan_submit": "plan",
    "implement_submit": "implement",
    "review_submit": "review",
    "test_submit": "test",
    "pr_submit": "pr",
    "report_error": None,
}


def now_iso() -> str:
    """The signal/registry timestamp (ISO-8601 UTC, seconds)."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def complete_payload(
    output: str,
    *,
    session_id: str | None = None,
    stage_id: str | None = None,
    stage_key: str | None = None,
    verdict: str | None = None,
    findings: list[str] | None = None,
    pr_number: int | None = None,
    pr_url: str | None = None,
) -> dict[str, Any]:
    """A COMPLETE signal: ``output`` is the stage's primary text (the plan /
    summary / PR body / report — what the node stores in its state field).
    ``verdict``/``findings`` ride along for the kinds that have them (review:
    clean|findings, test: pass|fail — the machine-read parts, structured
    instead of parsed out of prose); ``pr_number``/``pr_url`` ride along for
    the pr kind (the agent created the PR through the GitHub CLI — the
    pipeline records them for the merge node / dashboard)."""
    payload: dict[str, Any] = {
        "status": STATUS_COMPLETE,
        "output": output,
        "session_id": session_id,
        "stage_id": stage_id,
        "stage_key": stage_key,
        "at": now_iso(),
    }
    if verdict is not None:
        payload["verdict"] = verdict
    if findings is not None:
        payload["findings"] = findings
    if pr_number is not None:
        payload["pr_number"] = pr_number
    if pr_url is not None:
        payload["pr_url"] = pr_url
    return payload


def error_payload(
    message: str,
    kind: str = "fatal",
    *,
    session_id: str | None = None,
    stage_id: str | None = None,
    stage_key: str | None = None,
) -> dict[str, Any]:
    """An ERROR signal: the agent reports it cannot complete the stage. The
    node raises (:class:`~plan_approve_build.nodes.agents.AgentReportedError`)
    — ``message`` rides into the retry feedback, ``kind`` tags the escalation
    context, and the stamped stage identity identifies the reporting stage
    (informational in Phase 1; the escalation decision stays human)."""
    return {
        "status": STATUS_ERROR,
        "message": message,
        "kind": kind,
        "session_id": session_id,
        "stage_id": stage_id,
        "stage_key": stage_key,
        "at": now_iso(),
    }


def agent_error_payload(
    message: str,
    kind: str = "fatal",
    *,
    session_id: str | None = None,
    stage_id: str | None = None,
    stage_key: str | None = None,
) -> dict[str, Any]:
    """The thread-level AGENT-ERROR marker (``events/<thread_id>`` ->
    :data:`AGENT_ERROR_KEY`): the LATE report's carrier — written by
    ``report_error`` when the stage ALREADY reported (its one-shot guard is
    stamped; the signal can no longer reach a wait). Same shape as
    :func:`error_payload` minus the signal ``status``: ``message`` rides into
    the escalation context, ``kind`` tags it, and the stage identity identifies
    WHO reported so consumers escalate from the calling stage rather than the
    consuming node. Consumed exactly once per report (the queue worker's
    escalation pass / the gate's escalate merge / the wait loops — see the
    lifecycle comment at :data:`AGENT_ERROR_KEY`)."""
    return {
        "message": message,
        "kind": kind,
        "session_id": session_id,
        "stage_id": stage_id,
        "stage_key": stage_key,
        "at": now_iso(),
    }
