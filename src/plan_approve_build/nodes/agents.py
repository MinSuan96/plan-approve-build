"""Shared helpers for work-stage nodes: sessions, worktrees, error wrapping.

Session semantics (README): each stage creates a FRESH OpenCode session on
its first run and RESUMES that same session on every retry — the agent
remembers what it already did, with feedback/errors/findings appended as new
prompts. Retries use the OLD session: a node that fails hard never RETURNS,
so its session id never reaches ``state.sessions`` — the store-side tracking
(``pipeline/sessions/<thread_id>``, written before the wait) is what the
retry adopts it from. Session ids live in ``state.sessions`` keyed by stage id
(review uses ``<stage>:<reviewer>`` keys for its parallel sessions). The one
exception: an ESCALATED retry of an OPENCODE-class failure (server/session/
agent-runtime error — ``escalation.error_class == "opencode"``) drops the
stage's session and retries in a NEW one (the old session is the broken
component); every other retry keeps the old session.

The SIGNAL contract (the pipeline MCP server, ``mcp_server.py``): an agent
stage's result is NOT its last chat message — it is the signal the agent
reports through the pipeline MCP server (``mcp_signals.py``). Before the
prompt is sent the session is registered in the MCP registry and any stale
signal for the stage key is cleared; the node then waits for the signal:
``complete`` -> the payload IS the stage's output; ``error`` ->
:class:`AgentReportedError` (the node fails into the stage_error escalation);
nothing by the deadline -> :class:`AgentSignalTimeout` (the stage timeout —
an idle session is NOT done: the agent may have delegated the work away).

Worktrees: every dev-server stage runs in the issue's own worktree on the
issue's branch — ``issue/<slug>-<number>`` (the ``issue/`` namespace + the
title's slug + the issue number, :func:`issue_branch_name`), cut from the
issue's start ref
(:func:`issue_start_ref`: the issue's ``base_branch`` — normalized at
provisioning by :func:`normalize_branch_selections`, so ALWAYS non-empty),
created once (by the first dev stage to run) and reused.

Hard failures are caught by :func:`work_node` and converted into escalation
state (``stage_error`` + escalation context, tagged with an ``error_class``:
opencode / github / other) so a crashed agent surfaces at the escalation
decision point instead of killing the run. The retry is UNIFORM: "continue"
re-runs the WHOLE node with the failure's error text as feedback — there are
no per-failure recovery paths. The agents own every git action (fetch/push/
merge/PR); the pipeline's only git network ops are provisioning (publishing
the issue branch) and cleanup (branch deletion, the restart reset). A stop
("stopped by user") interrupts EVERY session the issue owns
(:func:`interrupt_all_sessions`), not just the stopped stage's.

Git credentials: the agents authenticate through the OpenCode servers' git
credential helper (the ``GITHUB_TOKEN`` server env var) — no session ever
receives a token in a command text, URL, or prompt. The pipeline's own git
ops push to the plain ``origin`` remote the same way.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Callable
from uuid import uuid4

from langchain_core.runnables import RunnableLambda

from plan_approve_build.mcp_signals import (
    AGENT_ERROR_KEY,
    CHUNK_SECS,
    FALLBACK_CHUNKS,
    HALT_KEY,
    STATUS_COMPLETE,
    STATUS_DELETED,
    STATUS_ERROR,
    STATUS_STOPPED,
    event_channel,
    poke_message,
)
from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.opencode.auto_model import is_auto_model, resolve_auto_model
from plan_approve_build.opencode.client import (
    OpenCodeError,
    OpenCodeTimeout,
    parse_model_ref,
)
from plan_approve_build.opencode.github import GitHubApiError
from plan_approve_build.state import PipelineState

log = logging.getLogger("plan_approve_build.nodes.agents")

FEEDBACK_TRUNCATE_CHARS = 2_000


# -- small utilities ----------------------------------------------------------


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug[:60]


def tail(text: str, limit: int = FEEDBACK_TRUNCATE_CHARS) -> str:
    text = text or ""
    return text if len(text) <= limit else "…" + text[-limit:]


def bump_attempts(state: PipelineState, stage_id: str) -> dict[str, int]:
    attempts = dict(state.get("attempts") or {})
    attempts[stage_id] = attempts.get(stage_id, 0) + 1
    return attempts


def record_stage_model(state: PipelineState, stage_id: str, model: Any) -> dict[str, dict]:
    """Read-modify-write of ``state.stage_models``: record the model this
    stage's attempt ACTUALLY resolved to (after "auto" resolution — what
    "model chosen" means at run time; the pin's ``work.model`` is only the
    input). Keyed by stage, latest wins; the timing wrapper copies it into the
    attempt's ``node_runs`` entry on return. A missing/empty model records
    nothing (the previous entry stays — never clobber with a blank)."""
    models = {
        key: dict(value)
        for key, value in (state.get("stage_models") or {}).items()
        if isinstance(value, dict)
    }
    if isinstance(model, str) and model.strip():
        models[stage_id] = {
            "model": model,
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
    return models


# The two named timeout defaults (timeout consolidation): one per stage kind,
# both settable in ONE place (Settings -> pipeline/meta agent_timeout /
# shell_timeout). Unset store values fall through to these. The GLOBAL
# platform timeout (Aegra's ``BG_JOB_TIMEOUT_SECS``, deployment-level, not
# user-facing) is a separate layer: a run that exceeds it is killed by the
# platform and the queue worker's watchdog escalates the killed thread —
# that is NOT a stage timeout.
DEFAULT_AGENT_TIMEOUT_SECS = 7200.0  # 2 hours — agent stages' MCP-report wait
DEFAULT_SHELL_TIMEOUT_SECS = 1800.0  # 30 minutes — shell stages' command cap


def _configured_timeout(services: Any, attr: str) -> float | None:
    """The store-configured timeout behind ``attr`` (a valid int >= 1), else
    ``None`` (absent/malformed -> the caller's built-in default applies)."""
    value = getattr(services, attr, None) if services is not None else None
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return float(value)
    return None


def effective_agent_timeout(services: Any) -> float:
    """Agent stages' (plan/implement/review/test/pr) wait cap: the configured
    ``agent_timeout`` (pipeline/meta), else the default (2h). Always a number
    — the signal wait is bounded, never endless."""
    return _configured_timeout(services, "agent_timeout") or DEFAULT_AGENT_TIMEOUT_SECS


def effective_shell_timeout(services: Any) -> float:
    """Shell stages' (verify/deploy) command cap: the configured
    ``shell_timeout`` (pipeline/meta), else the default (30min). Always a
    number — shell commands never run uncapped."""
    return _configured_timeout(services, "shell_timeout") or DEFAULT_SHELL_TIMEOUT_SECS


# The full-output side items written below (``pipeline/outputs``) hold the
# COMPLETE command output — deliberately UN-CAPPED (no truncation anywhere in
# the chain the node card reads; the item's "truncated" flag is False for
# every new write, legacy capped items keep their own ``true`` marker). The
# graph state still keeps only the short preview tail (checkpoints stay lean).

# Work kinds whose node body writes its OWN full-output side item (the RAW
# command output + exit code — richer than the state field's truncated tail):
# the ``work_node`` wrapper must not overwrite those with the tail text.
_SHELL_OUTPUT_KINDS = frozenset({"verify", "deploy"})

# The SHELL stage kinds: their session is a HOST for a command (not an agent —
# ``run_stage_shell``, nothing is ever prompted). The escalation's new-session
# policy (opencode-class failures retry agent stages in a NEW session) keeps
# shell stages on session reuse: a shell session is infrastructure, not a
# broken component.
SHELL_STAGE_KINDS = frozenset({"verify", "deploy"})


def store_full_output(
    services: Any,
    thread_id: str,
    stage_id: str,
    *,
    command: str | None,
    exit_code: int | None,
    output: str,
    run: int | None = None,
) -> None:
    """Best-effort side-item write of a work stage's FULL output.

    The stored text is the COMPLETE output — UN-CAPPED, no truncation (the
    previous-run cards must show the full text, so nothing in the chain may
    cut it). The graph state keeps only the short preview tail (feedback +
    checkpoints stay small); the dashboard reads these items
    back (``pipeline/outputs/<thread_id>``):

    - key ``<stage_id>``: the LATEST run (overwritten each run — what the
      live node panel's full-output view loads);
    - key ``<stage_id>#<run>`` (when ``run`` is given): THIS run's full
      output, kept per run so superseded runs stay viewable from the node
      card's "Previous runs" list — ``stage_history`` entries carry their
      ``run`` number and lazy-load their run's FULL text on expand.

    The item keeps its schema for compatibility: ``truncated`` is False for
    every new write (legacy capped items retain their own ``true`` marker —
    the UI stays honest about them), ``chars`` is the stored length.

    A failed write never fails the stage — the panel just won't offer the
    full text.
    """
    store = getattr(services, "store", None) if services is not None else None
    ns = getattr(services, "outputs_ns", None) if services is not None else None
    if store is None or not ns:
        return
    item = {
        "stage": stage_id,
        "command": command,
        "exit": exit_code,
        "output": output,
        "truncated": False,
        "chars": len(output),
    }
    try:
        store.put(tuple(ns) + (str(thread_id),), stage_id, item)
        if run:
            store.put(tuple(ns) + (str(thread_id),), f"{stage_id}#{run}", item)
    except Exception:  # best-effort by contract
        pass


def load_full_output(
    services: Any, thread_id: str | None, stage_id: str | None
) -> str | None:
    """Read a work stage's FULL output back from its store side item — the
    read half of :func:`store_full_output` (``pipeline/outputs/<thread_id>``
    -> ``<stage_id>``, the latest run's item).

    Best-effort by contract, mirroring the write: ``None`` on any failure (no
    store configured, item missing, store down), so callers fall back to what
    the checkpoint state carries (the short preview tail)."""
    if not thread_id or not stage_id:
        return None
    store = getattr(services, "store", None) if services is not None else None
    ns = getattr(services, "outputs_ns", None) if services is not None else None
    if store is None or not ns:
        return None
    try:
        # Per-run keys accumulate (stages × rounds + the latest-run items),
        # so the limit must cover the whole namespace or the wanted item can
        # be missed entirely.
        for item in store.search(tuple(ns) + (str(thread_id),), limit=500):
            if (item.key or "") != stage_id:
                continue
            value = item.value
            if isinstance(value, dict) and isinstance(value.get("output"), str):
                return value["output"]
            return None
        return None
    except Exception:  # noqa: BLE001 - best-effort by contract
        return None


# -- stage output history -------------------------------------------------------

# Per-entry output cap + per-stage entry cap: a node card shows the latest run
# live and the SUPERSEDED runs collapsed, so history is bounded (checkpoints
# stay lean).
HISTORY_OUTPUT_CAP = 4_000
HISTORY_KEEP = 6


def _archive_stage_output(
    state: PipelineState,
    stage_id: str,
    archive_fields: tuple[str, ...],
    clear_fields: tuple[str, ...],
) -> dict:
    """Archive a stage's CURRENT output before it reruns, so the node card
    minimizes the old output the MOMENT a rerun is in flight — not when the
    new output lands.

    The live fields named in ``archive_fields`` (the stage's output text,
    first non-empty wins) are pushed into ``stage_history[stage_id]`` and
    cleared; ``clear_fields`` are cleared without archiving (e.g. review's
    findings list). Each entry carries the run's FULL-output pointer —
    ``run`` (the attempt count that produced it: the store side item
    ``<stage_id>#<run>`` holds the full text the dashboard lazy-loads), plus
    ``chars``/``truncated`` describing the inline PREVIEW. Dedup guard: a
    thread checkpointed under the older snapshot-on-completion model may
    already hold this exact output as its last history entry — skip the
    append then (the fields still clear)."""
    updates: dict = {}
    output = None
    for key in archive_fields:
        value = state.get(key)
        if isinstance(value, str) and value.strip():
            output = value
            break
    if output is not None:
        history = {k: list(v) for k, v in (state.get("stage_history") or {}).items()}
        entries = history.setdefault(stage_id, [])
        archived = output[:HISTORY_OUTPUT_CAP]
        if not (entries and entries[-1].get("output") == archived):
            entries.append(
                {
                    "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    # Which completed run PRODUCED this output (0 on threads
                    # checkpointed before attempts tracking — the dashboard
                    # then offers no full-output disclosure for the entry).
                    "run": (state.get("attempts") or {}).get(stage_id, 0),
                    "output": archived,
                    "chars": len(output),
                    "truncated": len(output) > len(archived),
                }
            )
            del entries[:-HISTORY_KEEP]  # keep the newest HISTORY_KEEP
        updates["stage_history"] = history
    for key in (*archive_fields, *clear_fields):
        if state.get(key) is not None:
            updates[key] = None
    return updates


# Which state fields hold each work stage's output — the single source of truth
# for archiving. ``archive_fields``: the output text (archived into history +
# cleared on a rerun). ``clear_fields``: cleared without archiving (review's /
# test's findings lists). The pr stage archives NOTHING: its description is PR metadata
# (re-fetched from GitHub on the create path, untouched on conflict resolution),
# not a per-run output. The internal merge node has no stage output either.
_STAGE_OUTPUT_FIELDS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "plan": (("plan",), ()),
    "implement": (("implement_summary",), ()),
    "verify": (("verify_output",), ()),
    "review": (("review_summary",), ("review_findings",)),
    "test": (("test_output",), ("test_findings",)),
    "pr": ((), ()),
    "deploy": (("deploy_output",), ()),
}


def stage_output_fields(kind: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(archive_fields, clear_fields) for a stage kind — empty for kinds with
    no per-run output (pr, gate, merge, escalated, ...)."""
    return _STAGE_OUTPUT_FIELDS.get(kind, ((), ()))


def _store_run_output(
    services: Any,
    config: dict,
    stage_id: str,
    archive_fields: tuple[str, ...],
    state: PipelineState,
    result: dict,
) -> None:
    """Best-effort per-run store write of an AGENT work stage's full output.

    Shell stages (verify/deploy) write their own raw command output (with the
    exit code) inside the node body; every other work stage's output IS its
    state field's text, so :func:`work_node` writes it here as the run
    completes: the first non-empty ``archive_fields`` value from the result,
    keyed ``<stage_id>#<run>`` (run = the attempt count this run just bumped
    to, falling back to the state's count + 1) alongside the plain
    ``<stage_id>`` latest-run item. A superseded run then stays viewable from
    ``stage_history`` (its entries carry their ``run`` number) after the live
    field moves on. Best-effort by contract — a failed write never fails the
    stage.
    """
    if services is None:
        return
    thread_id = (config or {}).get("configurable", {}).get("thread_id", "local")
    attempts = result.get("attempts")
    run = (attempts or {}).get(stage_id) or (
        (state.get("attempts") or {}).get(stage_id, 0) + 1
    )
    output = None
    for key in archive_fields:
        value = result.get(key)
        if isinstance(value, str) and value.strip():
            output = value
            break
    if output is None:
        return
    store_full_output(
        services, thread_id, stage_id, command=None, exit_code=None, output=output, run=run
    )


# -- the MCP signal bus -----------------------------------------------------------
#
# An agent stage's result is the signal its agent reports through the pipeline
# MCP server (mcp_server.py) — NOT the session's last chat message (an idle
# main agent that delegated its work away is exactly the false-completion this
# replaces). The bus is two store namespaces (mcp_signals.py): the REGISTRY
# (session id -> stage context, written here before the prompt is sent so the
# MCP server can resolve and authorize every tool call) and the SIGNALS
# (stage key -> the reported result, written by the MCP server, polled here).


class AgentReportedError(RuntimeError):
    """The agent reported a failure through the pipeline MCP server
    (``report_error``). The stage fails: ``work_node`` turns this into the
    stage_error escalation — ``message`` rides into the retry feedback (the
    escalation's "continue" injects it) and ``kind`` tags the escalation
    context. ``source_stage_id`` identifies the CALLING stage when the report
    crossed a stage boundary (a late marker); without it the executing node is
    the source. The agent stops after reporting (its prompt says so)."""

    def __init__(
        self,
        message: str,
        kind: str = "fatal",
        *,
        source_stage_id: str | None = None,
        source_stage_key: str | None = None,
        session_id: str | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.kind = kind
        self.source_stage_id = source_stage_id
        self.source_stage_key = source_stage_key
        self.session_id = session_id


class AgentSignalTimeout(RuntimeError):
    """The agent never reported within the stage's timeout. The deadline is
    the ONLY safety net for a stuck or forgetful agent — an idle session is
    NOT a completion (it may have delegated the work to a background agent)."""


class StageStopped(RuntimeError):
    """The thread was stopped while the stage waited (the dashboard's halt
    marker — ``events_ns/<thread_id> -> halt``, status "stopped" — landed
    while this node waited for the report). The node bails into the SAME
    "stopped" escalation work_node's entry check produces: the human gets the
    decision point as always (retry / restart / cancel)."""


class ThreadDeleted(RuntimeError):
    """The thread was DELETED while the stage waited (the dashboard's halt
    marker, status "deleted"). The thread and its checkpoint are gone: an
    escalation would have no audience and continuing would git against a
    deleted worktree — so this one RE-RAISES past work_node's escalation
    wrapper: the run simply ends here (the only failure in the pipeline that
    does not become a decision point, because there is no thread to decide
    on)."""


# The shell-stage halt watchdog's poll interval: the session shell route
# BLOCKS on one POST (no client-side loop to check), so ``run_stage_shell``
# watches the thread's halt marker from a daemon thread at this cadence —
# a Stop/Delete on verify/deploy lands within ~half a second of the marker.
_HALT_WATCH_INTERVAL = 0.5


def _require_signal_bus(services: Any, thread_id: str | None) -> None:
    """The signal bus is MANDATORY for agent stages: without the store the
    node could neither register the session (the MCP server rejects every tool
    call without a registry entry) nor wait for the report. Fail loudly —
    never silently fall back to reading the agent's last message."""
    if (
        services is None
        or getattr(services, "store", None) is None
        or getattr(services, "signals_ns", None) is None
        or getattr(services, "mcp_registry_ns", None) is None
        or not thread_id
    ):
        raise RuntimeError(
            "pipeline MCP signal bus unavailable — the services carry no store "
            "(or the run has no thread id): agent stages report their result "
            "through the pipeline MCP server via store signals and cannot run "
            "without the bus"
        )


def _signal_namespace(services: Any, thread_id: str | None) -> tuple[str, ...] | None:
    """The stage's signals namespace (``signals_ns + (<thread_id>,)``)."""
    ns = getattr(services, "signals_ns", None)
    if ns is None or not thread_id:
        return None
    return tuple(ns) + (str(thread_id),)


def _register_stage_session(
    services: Any,
    thread_id: str | None,
    session_id: str,
    *,
    stage_id: str,
    stage_key: str,
    kind: str | None,
    role: str,
    run_id: str | None,
) -> None:
    """Write the stage's MCP registry entry (session id -> stage context) —
    the MCP server resolves every inbound tool call through it, so this MUST
    happen BEFORE the prompt is sent (the agent can report any time during
    its run). Re-written on every run (retries reuse the session; the fresh
    ``run_id`` refreshes the entry). Best-effort by contract: a store blip
    degrades to "the agent's tool calls are rejected as unregistered" — the
    stage's timeout escalation surfaces it, never a crash."""
    store = getattr(services, "store", None)
    ns = getattr(services, "mcp_registry_ns", None)
    if store is None or ns is None or not thread_id:
        return
    value: dict[str, Any] = {
        "session": session_id,
        "thread_id": str(thread_id),
        "user_id": getattr(services, "user_id", "anonymous"),
        "stage_id": stage_id,
        "stage_key": stage_key,
        "kind": kind,
        "role": role,
        "run_id": run_id,
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    try:
        store.put(tuple(ns), str(session_id), value)
    except Exception:  # noqa: BLE001 — best effort; the timeout escalation surfaces it
        pass


def _clear_signal(services: Any, thread_id: str | None, stage_key: str) -> None:
    """Remove any STALE signal for the stage key before a fresh send — a
    signal from a previous run (same session, adopted on a retry) must never
    be picked up as this run's result — and the thread's HALT marker (a stop
    that landed before this fresh send is consumed here: "continue" after a
    stop must not immediately re-bail — the escalation already happened and
    the continue IS the human's answer to it; the crash-RECOVERY path never
    calls this, so a stop that landed during the outage still applies). The
    AGENT-ERROR marker rides the same lifecycle: a "continue" past the
    escalation IS the human's answer to the late report, so the retried
    stage must never re-bail on it. The clear cannot tell that intended
    case from a marker that landed BEFORE this fresh send in a gate-less
    chain (implement→verify→...): such a late report is consumed here and
    reaches no wait — the documented coverage limit (ARCHITECTURE.md §6);
    an entry check that would close the gap was rejected on precedence (it
    would let a pending marker override a human gate APPROVE that raced the
    worker's tick). Deleted when the store exposes
    ``delete``; otherwise tombstoned (the readers only act on
    complete/error/stopped statuses — and on a marker without the consumed
    flag — so a falsy one is inert). Best-effort by contract."""
    ns = _signal_namespace(services, thread_id)
    store = getattr(services, "store", None)
    if store is None or ns is None:
        return
    try:
        delete = getattr(store, "delete", None)
        if callable(delete):
            delete(ns, stage_key)
        else:
            store.put(ns, stage_key, {"status": None})
        events_ns = getattr(services, "events_ns", None)
        if events_ns is not None and thread_id:
            halt_ns = tuple(events_ns) + (str(thread_id),)
            if callable(delete):
                delete(halt_ns, HALT_KEY)
                delete(halt_ns, AGENT_ERROR_KEY)
            else:
                store.put(halt_ns, HALT_KEY, {"status": None})
                store.put(halt_ns, AGENT_ERROR_KEY, {"consumed": True})
    except Exception:  # noqa: BLE001 — best effort
        pass


def _read_signal(services: Any, thread_id: str | None, stage_key: str) -> dict | None:
    """The stage's current signal payload (``None`` when absent or
    unreadable). Store errors read as "no signal YET" — the wait loop keeps
    polling to the deadline (a store blip must not kill the stage); the
    recovery paths treat it as "nothing recoverable"."""
    ns = _signal_namespace(services, thread_id)
    store = getattr(services, "store", None)
    if store is None or ns is None:
        return None
    try:
        item = store.get(ns, stage_key)
    except Exception:  # noqa: BLE001 — no signal yet; the deadline decides
        return None
    value = getattr(item, "value", None) if item is not None else None
    return value if isinstance(value, dict) else None


def _read_halt(services: Any, thread_id: str | None) -> dict | None:
    """The thread's HALT marker (``events_ns/<thread_id> -> halt``): the
    dashboard's Stop/Delete buttons write it; a waiting node reads it on
    every store-check iteration (status "stopped" -> :class:`StageStopped`,
    "deleted" -> :class:`ThreadDeleted`). Same contract as :func:`_read_signal`:
    ``None`` when absent or unreadable (a store blip reads as "no halt yet")."""
    ns = getattr(services, "events_ns", None)
    store = getattr(services, "store", None)
    if store is None or ns is None or not thread_id:
        return None
    try:
        item = store.get(tuple(ns) + (str(thread_id),), HALT_KEY)
    except Exception:  # noqa: BLE001 — no halt yet; the deadline decides
        return None
    value = getattr(item, "value", None) if item is not None else None
    return value if isinstance(value, dict) else None


def _check_halt(services: Any, thread_id: str | None) -> None:
    """Raise on the thread's halt marker (Stop -> :class:`StageStopped`,
    Delete -> :class:`ThreadDeleted`). Called on every store-check iteration
    of both wait loops, BEFORE the signal read: the user's intent outranks a
    concurrent completion (a stop/delete pressed while the agent's report
    lands still wins)."""
    halt = _read_halt(services, thread_id)
    if halt is None:
        return
    status = halt.get("status")
    if status == STATUS_STOPPED:
        raise StageStopped(
            "stopped by user — the halt marker landed while the stage waited "
            "for its report"
        )
    if status == STATUS_DELETED:
        raise ThreadDeleted(
            "thread deleted by user — the run ends (no escalation: the thread "
            "and its checkpoint are gone)"
        )


def _read_agent_error(services: Any, thread_id: str | None) -> dict | None:
    """The thread's AGENT-ERROR marker (``events_ns/<thread_id> ->
    agent_error``): the LATE report's carrier — the MCP server writes it when
    an agent calls ``report_error`` AFTER its stage already reported (the
    one-shot guard is stamped; the stage's signal can no longer reach a wait).
    Consumers: the queue worker's escalation pass (a paused thread is resumed
    with ``escalate``), the gate node (merges the message into the escalation
    context on the ``escalate`` decision), and the stage wait loops (a late
    report bails the CURRENT wait — the marker is thread-level, so EVERY
    wait active when it lands sees it; a marker landing BEFORE the next
    stage's fresh-send clear is consumed by that clear and reaches no wait
    — the gate-less chain's coverage limit, ARCHITECTURE.md §6). Same
    contract as :func:`_read_halt`: ``None`` when
    absent, unreadable, or consumed (a tombstone reads as "no report")."""
    ns = getattr(services, "events_ns", None)
    store = getattr(services, "store", None)
    if store is None or ns is None or not thread_id:
        return None
    try:
        item = store.get(tuple(ns) + (str(thread_id),), AGENT_ERROR_KEY)
    except Exception:  # noqa: BLE001 — no report yet; the deadline decides
        return None
    value = getattr(item, "value", None) if item is not None else None
    if not isinstance(value, dict) or value.get("consumed"):
        return None
    return value


def _check_agent_error(services: Any, thread_id: str | None) -> None:
    """Raise on the thread's agent-error marker (a LATE ``report_error``
    whose signal could not reach this wait — the reporting stage already
    finished). Called on every store-check iteration of both wait loops,
    right after :func:`_check_halt`: the agent's escalation request outranks
    a concurrent completion (the same precedence rationale — a stop/delete
    pressed while the report lands still wins). The marker is thread-level,
    so EVERY wait active when a report lands bails on it — including an
    earlier stage's agent's late report (whose signal is keyed to the old
    stage key and would otherwise never be read). The marker's caller identity
    rides into the error so ``work_node`` escalates from the REPORTING stage,
    not whichever later node happens to consume the marker. Coverage limit: a
    marker that landed BEFORE this stage's fresh send was already consumed by
    that clear — a gate-less chain drops such reports (ARCHITECTURE.md §6).
    ``work_node`` turns the raise into the standard stage_error escalation —
    the message rides into the retry feedback, the kind tags the context (the
    in-wait error-signal path's outcome, exactly)."""
    reported = _read_agent_error(services, thread_id)
    if reported is None:
        return
    raise AgentReportedError(
        str(reported.get("message") or "the agent reported an error without a message"),
        str(reported.get("kind") or "fatal"),
        source_stage_id=reported.get("stage_id") or None,
        source_stage_key=reported.get("stage_key") or None,
        session_id=reported.get("session_id") or None,
    )


def _clear_agent_error(services: Any, thread_id: str | None) -> None:
    """Consume the thread's agent-error marker (delete when the store
    exposes ``delete``; otherwise tombstone — :func:`_read_agent_error`
    reads a tombstone as "no report", and the queue worker's pass prunes
    tombstones it finds). Best-effort by contract: a lost consume leaves the
    marker for its next consumer (the worker prunes it once the thread
    reaches a decision point or goes terminal)."""
    ns = getattr(services, "events_ns", None)
    store = getattr(services, "store", None)
    if store is None or ns is None or not thread_id:
        return
    try:
        marker_ns = tuple(ns) + (str(thread_id),)
        delete = getattr(store, "delete", None)
        if callable(delete):
            delete(marker_ns, AGENT_ERROR_KEY)
        else:
            store.put(marker_ns, AGENT_ERROR_KEY, {"consumed": True})
    except Exception:  # noqa: BLE001 — best effort
        pass


def _redis_bus_client(services: Any) -> Any | None:
    """The sync Redis client for the event-bus wake-ups (``None`` when the
    services don't provide one — the wait degrades to store polling, never
    crashes)."""
    getter = getattr(services, "redis_client", None)
    if not callable(getter):
        return None
    try:
        return getter()
    except Exception:  # noqa: BLE001 — a broken bus client degrades, never crashes
        return None


def _publish_halt_poke(services: Any, thread_id: str | None) -> None:
    """Best-effort event-bus poke for a halt marker another component wrote
    (the dashboard's Stop button): a node blocked on this thread wakes and
    re-reads the marker at once instead of waiting for its fallback cadence.
    A poke that reaches no subscriber is harmless — the marker is in the
    store and the wait's fallback read finds it (the degradation floor)."""
    client = _redis_bus_client(services)
    if client is None or not thread_id:
        return
    try:
        client.publish(
            event_channel(str(thread_id)),
            json.dumps(poke_message(STATUS_STOPPED)),
        )
    except Exception:  # noqa: BLE001 — best effort by contract
        pass


def _signal_timeout_message(stage_id: str, timeout_secs: float, role: str) -> str:
    return (
        f"stage '{stage_id}' did not report within {timeout_secs:g}s — the agent "
        f"never called its pipeline MCP tool (an idle session is NOT done: the work "
        f"may have been delegated away). Check that the OpenCode server (role "
        f"'{role}') has the pipeline MCP server registered (`opencode mcp list`) "
        "and that the pipeline-mcp service is up."
    )


def _wait_for_signal(
    services: Any,
    thread_id: str | None,
    stage_key: str,
    timeout_secs: float,
    *,
    stage_id: str = "",
    role: str = "",
) -> dict:
    """Wait for the agent's report until the signal or the deadline.

    The session going idle is NOT a completion criterion — the report IS (an
    idle main agent that delegated its work away is the false-completion this
    replaces). Raises :class:`AgentSignalTimeout` past the deadline (the agent
    timeout — the configured ``agent_timeout``, else the 2h default).

    WAKE-UP: with an event bus (Redis) configured, the node listens on the
    thread's channel — publishers poke it after writing the store marker —
    and re-reads the store on every poke (milliseconds). Without pokes (Redis
    down, or unconfigured) it re-reads the store on a fallback cadence: the
    degradation floor equals the old pure-polling interval, never worse."""
    timeout_secs = float(timeout_secs)
    deadline = time.monotonic() + timeout_secs
    client = _redis_bus_client(services)
    if client is not None:
        try:
            return _wait_via_events(
                client,
                services,
                thread_id,
                stage_key,
                deadline,
                timeout_secs,
                stage_id=stage_id,
                role=role,
            )
        except AgentSignalTimeout:
            raise  # the deadline is the deadline — never degrade past it
        except Exception as exc:  # noqa: BLE001 — a bus failure degrades to polling
            log.warning(
                "event-bus wait failed (stage '%s', thread %s): %s — degrading "
                "to store polling",
                stage_id,
                thread_id,
                exc,
            )
    return _wait_via_polling(
        services, thread_id, stage_key, deadline, timeout_secs,
        stage_id=stage_id, role=role,
    )


def _wait_via_events(
    client: Any,
    services: Any,
    thread_id: str | None,
    stage_key: str,
    deadline: float,
    timeout_secs: float,
    *,
    stage_id: str,
    role: str,
) -> dict:
    """The event-driven wait: listen for pokes on the thread's channel; on a
    poke (or every ``signal_fallback_chunks``-th idle window) re-read the
    store — the marker is the truth, the poke body is never parsed. The
    deadline is checked EVERY window, so a timeout fires within one chunk.
    Bus-level failures propagate to :func:`_wait_for_signal`, which degrades
    them to polling."""
    chunk = float(getattr(services, "signal_chunk_secs", CHUNK_SECS) or CHUNK_SECS)
    fallback_every = max(
        1, int(getattr(services, "signal_fallback_chunks", FALLBACK_CHUNKS) or FALLBACK_CHUNKS)
    )
    pubsub = client.pubsub()
    pubsub.subscribe(event_channel(thread_id))
    try:
        idle_windows = 0
        skip_read = False
        while True:
            if skip_read:
                # An idle window not yet due for the fallback read: clock only.
                if time.monotonic() >= deadline:
                    raise AgentSignalTimeout(
                        _signal_timeout_message(stage_id, timeout_secs, role)
                    )
            else:
                _check_halt(services, thread_id)
                _check_agent_error(services, thread_id)
                payload = _read_signal(services, thread_id, stage_key)
                if payload is not None and payload.get("status") in (
                    STATUS_COMPLETE,
                    STATUS_ERROR,
                ):
                    return payload
                if time.monotonic() >= deadline:
                    raise AgentSignalTimeout(
                        _signal_timeout_message(stage_id, timeout_secs, role)
                    )
                idle_windows = 0
            skip_read = False
            msg = pubsub.get_message(timeout=chunk)
            if msg is not None:
                # A poke: re-read the store immediately (also resets the
                # fallback cadence — the poke IS the activity).
                skip_read = False
                idle_windows = 0
                continue
            # Window ended without a poke: schedule the fallback read.
            idle_windows += 1
            if idle_windows >= fallback_every:
                idle_windows = 0
            else:
                skip_read = True
    finally:
        try:
            pubsub.close()
        except Exception:  # noqa: BLE001 — teardown is best effort
            pass


def _wait_via_polling(
    services: Any,
    thread_id: str | None,
    stage_key: str,
    deadline: float,
    timeout_secs: float,
    *,
    stage_id: str,
    role: str,
) -> dict:
    """The store-polling wait — the degradation floor (no event bus
    configured, or the bus failed mid-wait). Identical semantics to the old
    sleep-poll loop."""
    interval = float(getattr(services, "signal_poll_interval", 2.0) or 2.0)
    while True:
        _check_halt(services, thread_id)
        _check_agent_error(services, thread_id)
        payload = _read_signal(services, thread_id, stage_key)
        if payload is not None and payload.get("status") in (STATUS_COMPLETE, STATUS_ERROR):
            return payload
        if time.monotonic() >= deadline:
            raise AgentSignalTimeout(
                _signal_timeout_message(stage_id, timeout_secs, role)
            )
        time.sleep(interval)


def _finish_signal(payload: dict) -> tuple[str, dict]:
    """The wait's result: an ERROR signal raises :class:`AgentReportedError`
    (the node fails into the escalation — the agent's message becomes the
    error text and the payload's stage identity, when present, becomes the
    escalation source); a COMPLETE one yields ``(output, payload)`` —
    ``output`` is the payload's primary text (plan / summary / PR body /
    report)."""
    if payload.get("status") == STATUS_ERROR:
        raise AgentReportedError(
            str(payload.get("message") or "the agent reported an error without a message"),
            str(payload.get("kind") or "fatal"),
            source_stage_id=payload.get("stage_id") or None,
            source_stage_key=payload.get("stage_key") or None,
            session_id=payload.get("session_id") or None,
        )
    return str(payload.get("output") or ""), payload


# -- permissions ------------------------------------------------------------------


def permissions_for(kind: str, branch: str | None = None) -> list[dict] | None:
    """Per-session permission rulesets (applied on top of the agent's rules).

    THREE TIERS — the fence is best-effort (patterns match command TEXT: an
    alias, ``sh -c``, or a full-URL push can dodge them); GitHub branch
    protection on the target branch is the hard backstop:

    - **plan** (tier 1): inspect + ``fetch`` + ``rebase`` ONLY (keep the
      issue branch on the head of the base) — no commit, no push, no merge.
      A catch-all shell deny comes FIRST; the specific git allows after it
      win by last-match, everything else stays denied.
    - **implement / test** (tier 2): the tier-1 git set plus local writes
      (commit, merge — into the issue branch, the prompt's scope; rebase,
      reset, stash, cherry-pick) plus pushes to the ISSUE BRANCH only,
      including ``--force-with-lease`` after the agent's own rebase/amend.
      Plain force, main/master, and every other push target stay denied.
    - **pr** (tier 3): tier 2 plus ``gh`` — the PR is created/updated through
      the GitHub CLI (it reads the server's GITHUB_TOKEN env; the token never
      appears in a command text).

    **review** keeps the read-only shape as before (shell at the server
    default — the reviewer runs ``git diff`` itself; edits denied) with the
    write verbs denied.

    Headless pipeline: questions are denied (nobody can answer them).
    ``.env`` reads are allowed for the stages that need them (implement/pr
    run in the sandbox worktree) and denied for the others (plan/review are
    pure reading; the test stage's committed tests must never embed secrets).

    The agents authenticate git network ops through the OpenCode servers' git
    credential helper (the GITHUB_TOKEN server env var) — no session ever
    receives the token in a command text, URL, or prompt. ``branch`` is the
    issue's branch (``state.branch``): the push rules name it explicitly, so
    "push to the issue branch only" is enforced at the fence.
    """
    deny_env = [
        {"action": "read", "resource": "*.env", "effect": "deny"},
        {"action": "read", "resource": "*.env.*", "effect": "deny"},
    ]
    allow_env = [
        {"action": "read", "resource": "*.env", "effect": "allow"},
        {"action": "read", "resource": "*.env.*", "effect": "allow"},
    ]
    no_questions = [{"action": "question", "resource": "*", "effect": "deny"}]
    deny_edit = {"action": "edit", "resource": "*", "effect": "deny"}

    # Read-only git + fetch — safe for every agent tier.
    git_inspect = [
        {"action": "shell", "resource": "git status *", "effect": "allow"},
        {"action": "shell", "resource": "git diff *", "effect": "allow"},
        {"action": "shell", "resource": "git log *", "effect": "allow"},
        {"action": "shell", "resource": "git show *", "effect": "allow"},
        {"action": "shell", "resource": "git rev-parse *", "effect": "allow"},
        {"action": "shell", "resource": "git rev-list *", "effect": "allow"},
        {"action": "shell", "resource": "git branch *", "effect": "allow"},
        {"action": "shell", "resource": "git remote *", "effect": "allow"},
        {"action": "shell", "resource": "git worktree list *", "effect": "allow"},
        {"action": "shell", "resource": "git fetch *", "effect": "allow"},
    ]

    if kind == "plan":
        # Tier 1: inspect + fetch + rebase ONLY.
        return [
            {"action": "shell", "resource": "*", "effect": "deny"},
            *git_inspect,
            {"action": "shell", "resource": "git rebase *", "effect": "allow"},
            deny_edit,
            *deny_env,
            *no_questions,
        ]

    if kind == "review":
        # Read-only as before (shell at the server default); writes denied.
        return [
            {"action": "shell", "resource": "git push *", "effect": "deny"},
            {"action": "shell", "resource": "git commit *", "effect": "deny"},
            {"action": "shell", "resource": "git merge *", "effect": "deny"},
            {"action": "shell", "resource": "git rebase *", "effect": "deny"},
            deny_edit,
            *deny_env,
            *no_questions,
        ]

    if kind not in ("implement", "test", "pr"):
        return None  # default policy

    # Tiers 2/3: local writes + pushes to the issue branch only.
    rules: list[dict] = [
        *git_inspect,
        {"action": "shell", "resource": "git add *", "effect": "allow"},
        {"action": "shell", "resource": "git commit *", "effect": "allow"},
        {"action": "shell", "resource": "git checkout *", "effect": "allow"},
        {"action": "shell", "resource": "git switch *", "effect": "allow"},
        {"action": "shell", "resource": "git merge *", "effect": "allow"},
        {"action": "shell", "resource": "git rebase *", "effect": "allow"},
        {"action": "shell", "resource": "git reset *", "effect": "allow"},
        {"action": "shell", "resource": "git stash *", "effect": "allow"},
        {"action": "shell", "resource": "git cherry-pick *", "effect": "allow"},
        {"action": "shell", "resource": "git cherry *", "effect": "allow"},
        # Denies FIRST, the branch-specific allows AFTER (last match wins):
        # every push EXCEPT the issue branch's stays denied.
        {"action": "shell", "resource": "git push --force*", "effect": "deny"},
        {"action": "shell", "resource": "git push -f*", "effect": "deny"},
        {"action": "shell", "resource": "git push origin main*", "effect": "deny"},
        {"action": "shell", "resource": "git push origin master*", "effect": "deny"},
        {"action": "shell", "resource": "git push *", "effect": "deny"},
    ]
    if branch:
        rules.extend(
            [
                {"action": "shell", "resource": f"git push origin {branch}", "effect": "allow"},
                {"action": "shell", "resource": f"git push origin {branch} *", "effect": "allow"},
                {"action": "shell", "resource": f"git push -u origin {branch}", "effect": "allow"},
                {
                    "action": "shell",
                    "resource": f"git push --set-upstream origin {branch}",
                    "effect": "allow",
                },
                {
                    "action": "shell",
                    "resource": f"git push --force-with-lease origin {branch}",
                    "effect": "allow",
                },
                {
                    "action": "shell",
                    "resource": f"git push --force-with-lease origin {branch} *",
                    "effect": "allow",
                },
            ]
        )
    if kind == "pr":
        # Tier 3: the PR lifecycle runs through the GitHub CLI (the server's
        # GITHUB_TOKEN env — the token never appears in a command text).
        rules.append({"action": "shell", "resource": "gh *", "effect": "allow"})
    rules.extend(deny_env if kind == "test" else allow_env)
    rules.extend(no_questions)
    return rules


# -- git credentials ---------------------------------------------------------------
#
# The AGENTS own the git network ops (fetch/push/merge/PR) and NEVER hold the
# token in a command text: the OpenCode servers' git credential helper reads
# GITHUB_TOKEN from the server environment, and ``gh`` reads the same env. No
# token in .git/config, session env, prompts, or command texts — the trade-off
# (accepted threat model: accidents, not intent) is that any shell-capable
# session could READ the env var; the scoped, expiring token bounds a leak.


def head_commit_url(services: Any, state: PipelineState, client: Any, directory: str) -> str | None:
    """GitHub URL of the worktree's HEAD commit — the implement stage's commit
    link (the pr stage's pr_url analogue). Display-only: None (never raises)
    when GitHub is unconfigured, the repo is missing, or rev-parse fails."""
    gh = getattr(services, "github", None) if services is not None else None
    if gh is None:
        return None
    try:
        name = repo_name(state)
    except RuntimeError:
        return None
    code, out = client.run_shell_command("git rev-parse HEAD", cwd=directory)
    if code != 0:
        return None
    sha = (out or "").strip().split()[0] if (out or "").strip() else ""
    if not sha:
        return None
    return f"https://github.com/{gh.owner}/{name}/commit/{sha}"


# -- the pipeline's git network ops -----------------------------------------------
#
# The AGENTS own every git action that moves history (fetch/push/merge/PR):
# they authenticate through the OpenCode servers' git credential helper (the
# GITHUB_TOKEN server env var — no token ever appears in a command text, URL,
# or prompt). What REMAINS pipeline-owned is provisioning and cleanup:
# publishing the fresh issue branch (:func:`ensure_worktree`), the restart
# reset (:func:`reset_issue_workspace`), branch deletion (:func:`
# cleanup_branches`), and the deploy target's sync (:func:`sync_deploy_checkout`).
# These run on the plain ``origin`` remote — a failure escalates like any
# other node failure; the uniform retry re-runs the whole node.


def _fetch_origin(client: Any, directory: str) -> None:
    """Fetch origin's branches into ``refs/remotes/origin/*`` (fresh remote
    refs for the restart reset / deploy sync). Plain origin — the server's
    credential helper authenticates. Raises on failure (the caller escalates;
    a transient blip is retried by the node-level retry, never here)."""
    code, out = client.run_shell_command("git fetch origin", cwd=directory)
    if code != 0:
        raise RuntimeError(f"git fetch failed (exit {code}): {tail(out, 400)}")


def push_branch(
    services: Any,
    role: str,
    branch: str,
    directory: str,
    *,
    force: bool = False,
    source: str = "HEAD",
) -> None:
    """Push ``<source>`` to ``origin/<branch>`` — pipeline-owned provisioning/
    cleanup only (publishing the fresh issue branch, the restart reset's
    re-publish): the stage agents push their OWN work.

    Plain origin — the server's credential helper authenticates; no token in
    the command text. ``force``: ``--force-with-lease`` — the rewritten
    history replaces ``origin/<branch>``, but a concurrent push still fails
    loudly (the lease check) instead of being clobbered. ``source``: what to
    push (default HEAD; the branch-only reset path passes the branch name,
    where HEAD would be the repo's default branch instead)."""
    client = services.client_for(role)
    refspec = f"{source}:refs/heads/{branch}"
    command = (
        f"git push --force-with-lease origin {refspec}"
        if force
        else f"git push origin {refspec}"
    )
    code, out = client.run_shell_command(command, cwd=directory)
    if code != 0:
        raise RuntimeError(f"push of {branch} failed (exit {code}): {tail(out, 400)}")


def sync_deploy_checkout(
    services: Any, role: str, state: PipelineState, directory: str
) -> None:
    """Bring a deploy target's checkout up to date with its target branch.

    The deploy runs its command on the target server's checkout — without
    this sync the checkout may trail the just-merged PR (the deploy would
    ship stale code). Fetch origin, then fast-forward the target branch:
    ``git checkout <branch>`` + ``git merge --ff-only origin/<branch>``. A
    diverged or dirty checkout FAILS LOUDLY (stage escalation) instead of
    silently merging or resetting — resolving it is a human decision. The
    deploy stage is a SHELL stage (no agent to sync its own checkout), so
    this stays pipeline-owned — one of the pipeline's few network git ops.

    The target branch is the issue's ``target_branch`` selection — ALWAYS
    non-empty (normalized at provisioning; there is no fallback any more — an
    issue that never ran an agent stage fails loudly instead of guessing). A
    directory that is NOT a git repo (an explicit ``work.cwd`` pointing
    elsewhere) is skipped — the deploy command handles its own checkout. A
    target branch that is not on origin (yet) also deploys the checkout
    as-is: the fetch happened, there is simply nothing to pull.
    """
    client = services.client_for(role)
    if _is_git_repo(client, directory) is not True:
        return
    _fetch_origin(client, directory)
    branch = (state.get("target_branch") or "").strip()
    if not branch:
        raise RuntimeError(
            "issue has no target branch — the deploy checkout cannot sync "
            "(the selections are normalized at provisioning; this issue never "
            "ran an agent stage)"
        )
    if not _ref_exists(client, directory, f"remotes/origin/{branch}"):
        return  # the branch is not on origin (yet) — nothing to pull
    _ensure_checkout_branch(client, directory, branch)
    code, out = client.run_shell_command(
        f"git merge --ff-only origin/{branch}", cwd=directory
    )
    if code != 0:
        raise RuntimeError(
            f"deploy checkout at {directory} is diverged from or dirty against "
            f"origin/{branch} — resolve it manually (git fetch && git status "
            f"in the checkout): {tail(out, 400)}"
        )


# -- worktrees -------------------------------------------------------------------


def detect_base_branch(client: Any, repo_dir: str) -> str:
    for candidate in ("main", "master"):
        code, _ = client.run_shell_command(
            f"git rev-parse --verify --quiet {candidate}", cwd=repo_dir
        )
        if code == 0:
            return candidate
    raise RuntimeError(f"no base branch found (tried main, master) in {repo_dir}")


def _ref_exists(client: Any, repo_dir: str, ref: str) -> bool:
    """``ref`` is a git ref path without the ``refs/`` prefix
    (``heads/issue/x`` or ``remotes/origin/issue/x``)."""
    code, _ = client.run_shell_command(
        f"git show-ref --verify --quiet refs/{ref}", cwd=repo_dir
    )
    return code == 0


def _branch_exists(client: Any, repo_dir: str, branch: str) -> bool:
    return _ref_exists(client, repo_dir, f"heads/{branch}")


def _join_path(workspace: str, repo: str) -> str:
    """workspace + repo (relative, slashes either way) -> one path. The
    separator follows the workspace's own style (Windows vs POSIX)."""
    ws = workspace.rstrip("\\/")
    rel = repo.strip().strip("\\/").replace("\\", "/")
    sep = "\\" if "\\" in workspace else "/"
    return f"{ws}{sep}{rel.replace('/', sep)}"


def repo_dir(services: Any, role: str, state: PipelineState) -> str:
    """The issue's repo checkout directory on a server role's workspace.

    A bare repo name (what the picker stores) resolves in order: the workspace
    root (``workspace/<name>``, where auto-clones land), then the ``repo/``
    subfolder (``workspace/repo/<name>``, where hand-cloned repos live) — the
    first that is a git repo wins. If neither exists the clone target
    (``workspace/<name>``) is returned so ``ensure_checkout`` can clone it.
    A repo value containing a slash is a legacy relative path, used as-is.
    Raises when the repo/workspace is missing — a run without a repo fails
    loudly, never in a wrong directory.
    """
    if services is None:
        raise RuntimeError("OpenCode services not configured")
    repo = (state.get("repo") or "").strip()
    if not repo:
        raise RuntimeError(
            "issue has no repo — pick one when creating the issue (the "
            "new-issue page repo picker sets state.repo)"
        )
    info = services.registry.get(role)
    if not info.workspace:
        raise RuntimeError(
            f"{role} server has no workspace configured (pipeline/servers -> {role})"
        )
    if "/" in repo or "\\" in repo:
        return _join_path(info.workspace, repo)
    client = services.client_for(role)
    flat = _join_path(info.workspace, repo)
    if _is_git_repo(client, flat) is True:
        return flat
    nested = _join_path(info.workspace, f"repo/{repo}")
    if _is_git_repo(client, nested) is True:
        return nested
    return flat  # clone target: neither checkout exists yet


def repo_name(state: PipelineState) -> str:
    """The GitHub repo name for this issue: the basename of the picked repo
    path — the merge/PR target is the same identity the issue picked locally."""
    repo = (state.get("repo") or "").strip().replace("\\", "/").rstrip("/")
    if not repo:
        raise RuntimeError(
            "issue has no repo — pick one when creating the issue (the "
            "new-issue page repo picker sets state.repo)"
        )
    return repo.split("/")[-1]


def repo_command(services: Any, state: PipelineState, kind: str) -> str | None:
    """The per-repo command override for a stage kind (``pipeline/repo_commands``
    -> repo name -> {verify, test, deploy}), curated on the Settings page.

    Resolution (the caller chains the fallbacks): repo override -> the
    config's ``work.command`` -> the built-in default. The override BEATS
    ``work.command`` — otherwise a config that already ships a command would
    never see its repo-specific one. Returns ``None`` when there is no
    override (services/overrides missing, the issue has no repo — the nodes'
    own error paths still fire — or the repo has no entry for ``kind``).
    Overrides are keyed by the repo BASENAME (legacy slash paths match too),
    and are not pinned: an edit takes effect from the next node run."""
    overrides = getattr(services, "repo_commands", None) if services is not None else None
    if not overrides:
        return None
    repo = (state.get("repo") or "").strip().replace("\\", "/").rstrip("/")
    if not repo:
        return None
    entry = overrides.get(repo.split("/")[-1])
    if entry is None:
        return None
    command = getattr(entry, kind, None)
    return command if isinstance(command, str) and command.strip() else None


def _is_git_repo(client: Any, directory: str) -> bool | None:
    """``True`` (git repo), ``False`` (exists, not a repo), ``None`` (the
    directory is missing — spawning a shell there fails on the server)."""
    try:
        code, out = client.run_shell_command(
            "git rev-parse --is-inside-work-tree", cwd=directory
        )
    except Exception:  # noqa: BLE001 - spawn failure == directory missing
        return None
    return code == 0 and (out or "").strip().lower() == "true"


def ensure_checkout(services: Any, role: str, state: PipelineState) -> str:
    """The issue's repo checkout on a server role's workspace — cloning it
    from GitHub when it isn't there yet (token from ``pipeline/github``).

    The picker lists GitHub repos; a picked repo may not exist on the server
    yet, so the first stage that needs it clones it into ``workspace + repo``.
    """
    directory = repo_dir(services, role, state)
    client = services.client_for(role)
    present = _is_git_repo(client, directory)
    if present is True:
        return directory
    if present is False:
        raise RuntimeError(
            f"'{directory}' exists but is not a git repository — pick a repo, "
            f"not a plain folder"
        )
    if services.github is None:
        raise RuntimeError(
            f"repo '{(state.get('repo') or '').strip()}' is not in the {role} "
            f"server's workspace and pipeline/github is not configured — "
            f"clone it manually or configure the GitHub settings"
        )
    name = repo_name(state)
    # PLAIN url — the server's git credential helper authenticates (the
    # GITHUB_TOKEN server env var): no token in the command text, and none
    # persists in .git/config either (origin is the neutral URL).
    url = f"https://github.com/{services.github.owner}/{name}.git"
    code, out = client.run_shell_command(f'git clone "{url}" "{directory}"')
    if code != 0:
        raise RuntimeError(
            f"git clone of {name} failed (exit {code}): {tail(out, 400)}"
        )
    if _is_git_repo(client, directory) is not True:
        raise RuntimeError(
            f"clone of {name} produced no usable git repo at {directory}"
        )
    return directory


def _shell_worktree(
    client: Any, repo_dir: str, branch: str, workspace: str, *, start_point: str | None = None
) -> str:
    """Worktree for a checkout with no OpenCode project registration (a fresh
    clone): plain ``git worktree add`` under ``<workspace>/.worktrees/``.
    Sessions don't need project registration — only the worktree API does.

    The directory is named after the issue's identity (``<repo>--<slug>``) and
    REUSED when already listed (by target path, or — dev role — by the branch
    it holds). ``start_point`` (the test role): the ref the worktree lands on
    instead of ``branch``, DETACHED — provisioning is local-only, so the
    issue branch may not exist locally yet; the agent checks it out itself."""
    name = repo_dir.replace("\\", "/").rstrip("/").split("/")[-1]
    slug = worktree_dir_name(branch)
    target = _join_path(_join_path(workspace, ".worktrees"), f"{name}--{slug}")
    # Reuse an existing worktree for this branch / at this identity's path.
    code, out = client.run_shell_command("git worktree list --porcelain", cwd=repo_dir)
    if code == 0:
        norm_target = target.replace("\\", "/").rstrip("/").lower()
        current: str | None = None
        for line in (out or "").splitlines():
            if line.startswith("worktree "):
                current = line[len("worktree ") :].strip()
                if current.replace("\\", "/").rstrip("/").lower() == norm_target:
                    return current
            elif line.startswith("branch ") and current and start_point is None:
                ref = line[len("branch ") :].strip()
                if ref == f"refs/heads/{branch}":
                    return current
                current = None
    command = (
        f'git worktree add --detach "{target}" "{start_point}"'
        if start_point
        else f'git worktree add "{target}" "{branch}"'
    )
    code, out = client.run_shell_command(command, cwd=repo_dir)
    if code != 0:
        raise RuntimeError(
            f"git worktree add failed (exit {code}): {tail(out, 400)}"
        )
    return target


def issue_branch_name(title: str, issue: str, thread_id: str) -> str:
    """The issue's deterministic branch name: ``issue/<slug>-<number>``.

    ``slug``: the title (or the issue's first line when untitled), slugified
    to ≤60 chars. ``number``: the issue id — the thread's numeric id
    ("1", "2", …, allocated by the dashboard's thread-id counter), unique per
    issue, so names never collide; legacy UUID threads (predating the counter)
    use the first 8 hex chars of the thread id instead. The branch sits under
    the ``issue/`` namespace; the worktree DIRECTORY is named from the same
    name with the slash flattened (:func:`worktree_dir_name`)."""
    slug = slugify(title or (issue or "").split("\n")[0]) or "issue"
    tid = str(thread_id or "").strip()
    if tid.isdigit():
        number = tid
    else:
        number = tid.replace("-", "").replace("_", "")[:8] or "0"
    return f"issue/{slug}-{number}"


def worktree_dir_name(branch: str) -> str:
    """The worktree DIRECTORY name for ``branch``: the branch name with the
    slashes flattened (``issue/<slug>-<number>`` -> ``issue-<slug>-<number>``).
    The slash stays only in the git branch, never in paths — both worktree
    provisioning paths (the OpenCode worktree API and the shell fallback) name
    their directory this way, so the identity is one consistent shape."""
    return branch.replace("/", "-")


def issue_branch_candidates(title: str, issue: str, thread_id: str) -> list[str]:
    """The LEGACY ``issue/<slug>`` branch-name candidates, primary first —
    used ONLY by the cleanup sweep (:func:`plan_approve_build.nodes
    .escalation._family_branches`): threads checkpointed before the
    ``issue/<slug>-<number>`` naming still carry those names, and a cancel's
    family sweep deletes them (the suffixed variant's hash derives from the
    thread's id, so only that thread's cleanup may delete it). With the
    canonical ``issue/<slug>-<number>`` naming the suffixed candidate
    COINCIDES with the canonical name for typical thread ids (numeric ids,
    and UUIDs — both derivations take the same first-8 stripped chars); the
    ``!= state.branch`` guard in :func:`family_branches` is what keeps cancel
    correct either way. New issues never create the unsuffixed primary —
    :func:`issue_branch_name` is deterministic and collision-free by
    construction (the issue number is in the name)."""
    slug = slugify(title or (issue or "").split("\n")[0]) or "issue"
    candidates = [f"issue/{slug}"]
    if thread_id:
        candidates.append(f"issue/{slug}-{str(thread_id).replace('-', '')[:8]}")
    return candidates


def family_branches(state: PipelineState, thread_id: str | None) -> list[str]:
    """The issue's LEGACY branch family for cleanup BEYOND ``state.branch``
    (the cancel/restart cleanup sweeps them): this thread's suffixed
    ``issue/<slug>`` candidates (the suffix hash derives from THIS thread's
    id, so only this thread's cleanup may delete them — a leftover from
    earlier runs must be swept, not left to collide). Under the canonical
    ``issue/<slug>-<number>`` naming the suffixed candidate may EQUAL
    ``state.branch`` (the same name from the same thread) — the ``!= current``
    filter below is what keeps the sweep honest: the branch goes away as
    ``state.branch`` instead, and a same-thread leftover with ``state.branch``
    unset is still swept (that name can only have been produced by THIS
    thread). The canonical primary (``issue/<slug>``) is deliberately NOT
    here: it may belong to another issue with the same title, so cleanup
    deletes it only as ``state.branch``. The ``issue/<slug>-<number>`` names
    are deterministic and unique per issue — never swept as family."""
    current = (state.get("branch") or "").strip()
    candidates = issue_branch_candidates(
        state.get("title") or "", state.get("issue") or "", thread_id or ""
    )
    return [candidate for candidate in candidates[1:] if candidate != current]


def _branch_held_by_worktree(client: Any, repo_dir: str, branch: str) -> bool:
    """Whether ``git worktree list`` shows the branch checked out somewhere
    (the porcelain ``branch refs/heads/<branch>`` lines). An unreadable
    listing counts as "not held" — the reset path's own failure handling
    decides then, loudly."""
    try:
        code, out = client.run_shell_command(
            "git worktree list --porcelain", cwd=repo_dir
        )
    except Exception:  # noqa: BLE001
        return False
    if code != 0:
        return False
    target = f"refs/heads/{branch}"
    for line in (out or "").splitlines():
        if line.startswith("branch ") and line[len("branch ") :].strip() == target:
            return True
    return False


def _issue_branch(
    client: Any,
    services: Any,
    state: PipelineState,
    repo_dir: str,
    title: str,
    issue: str,
    thread_id: str,
) -> tuple[str, bool]:
    """Pick the issue's branch — ``(branch, reset)``, never raises.

    The name is deterministic (:func:`issue_branch_name` — the issue number
    makes it unique per issue), so there is no collision machinery: a fresh
    issue gets ``issue/<slug>-<number>``. When the name already exists locally
    it is an earlier attempt of THIS issue whose state never committed (the
    node failed before returning) or a cleanup leftover:

    - checked out in a worktree: REUSE the branch + worktree (``reset=False``)
      — it is this issue's own in-flight setup (the resume model); git also
      REFUSES a force-update of a checked-out branch, so a reset could never
      succeed anyway;
    - no worktree holds it: a leftover ref — ``ensure_worktree`` RESETS it to
      the start ref (``git branch -f``) instead of crashing, so the run
      converges on the one branch at the base."""
    branch = issue_branch_name(title, issue, thread_id)
    if not _branch_exists(client, repo_dir, branch):
        return branch, False
    if _branch_held_by_worktree(client, repo_dir, branch):
        return branch, False
    return branch, True


def normalize_branch_selections(
    client: Any, directory: str, state: PipelineState
) -> dict:
    """The ONE auto-pick point for the issue's branch selections: an empty
    ``base_branch`` / ``target_branch`` gets the repo's default (``main``,
    else ``master`` — :func:`detect_base_branch`). The values are ALWAYS
    non-empty downstream (prompts, the start-ref resolution, review/pr/deploy)
    — no consumer falls back any more. Explicit selections pass through
    untouched (their existence on origin is validated loudly where they are
    used). Returns the state delta (empty when both are already set) for the
    caller to persist — ``ensure_worktree`` rides it into the node's updates.
    """
    updates: dict = {}
    for field in ("base_branch", "target_branch"):
        if not (state.get(field) or "").strip():
            updates[field] = detect_base_branch(client, directory)
    return updates


def issue_start_ref(
    client: Any, services: Any, state: PipelineState, directory: str
) -> str:
    """The ref the issue branch is cut from — SHARED by every consumer of the
    branch point so they all agree: ``ensure_worktree`` (create + reset), the
    escalation restart's in-place reset (:func:`reset_issue_workspace`), the
    implement artifact guard, the test stage's diff base, and the stage
    prompts.

    The issue's ``base_branch`` — ALWAYS non-empty: an empty selection is
    normalized at provisioning (:func:`normalize_branch_selections` picks the
    detected default, main/master), so there is NO resolution chain here any
    more. STRICT: the remote-tracking ref must exist on origin (a typo fails
    loudly, never a silent fallback).

    Provisioning does NOT fetch: the remote-tracking refs may be stale — the
    stage agents rebase the issue branch onto the head of the base at the
    start of their turn (the prompt's sync block), so a stale cut converges
    on fresh code there. The restart reset / deploy sync fetch first."""
    base = (state.get("base_branch") or "").strip()
    if not base:
        raise RuntimeError(
            "issue has no base branch — provisioning normalizes the "
            "selections (ensure_worktree); this state predates that and never "
            "re-provisioned"
        )
    code, _ = client.run_shell_command(
        f"git rev-parse --verify --quiet origin/{base}",
        cwd=directory,
    )
    if code != 0:
        raise RuntimeError(
            f"base branch '{base}' not found on origin — "
            "check the issue's base branch selection"
        )
    return f"origin/{base}"


def prompt_branch_refs(
    client: Any,
    services: Any,
    state: PipelineState,
    directory: str,
    wt_updates: dict | None = None,
) -> dict[str, str]:
    """The branch refs a stage prompt interpolates — ``base_ref`` (the cut
    ref, :func:`issue_start_ref`) and ``target_ref`` (what the PR merges
    into). The issue's selections are ALWAYS non-empty: ``ensure_worktree``
    normalizes empty ones (the detected default) into ``wt_updates``, which
    the caller passes here so the normalization rides along on the very first
    run. Missing selections fail loudly (a state that predates normalization
    AND never re-provisioned) — there is no fallback."""
    resolved = {**state, **(wt_updates or {})}
    base = (resolved.get("base_branch") or "").strip()
    target = (resolved.get("target_branch") or "").strip()
    if not base:
        raise RuntimeError(
            "issue has no base branch — provisioning normalizes the "
            "selections (ensure_worktree); restart the issue or set its base "
            "branch from the issue page"
        )
    if not target:
        raise RuntimeError(
            "issue has no target branch — provisioning normalizes the "
            "selections (ensure_worktree); restart the issue or set its "
            "target branch from the issue page"
        )
    return {
        "base_ref": issue_start_ref(client, services, resolved, directory),
        "target_ref": f"origin/{target}",
    }


def _ensure_checkout_branch(client: Any, directory: str, branch: str) -> None:
    """Postcondition: ``directory`` is checked out on ``branch``.

    OpenCode's worktree API lands a worktree on a DETACHED HEAD when the
    branch cannot be applied there (e.g. it is already checked out in
    another worktree) — the stage's agent would then commit into a detached
    HEAD (the push still publishes via ``HEAD:refs/heads/<branch>``, but the
    local checkout stays wrong for every later run). Verify, repair with a
    checkout, re-verify; an unrepairable state fails loudly with the
    worktree list so the escalation shows who holds the branch.
    """
    code, out = client.run_shell_command("git branch --show-current", cwd=directory)
    if code == 0 and (out or "").strip() == branch:
        return
    ccode, cout = client.run_shell_command(f"git checkout {branch}", cwd=directory)
    code, out = client.run_shell_command("git branch --show-current", cwd=directory)
    if code == 0 and (out or "").strip() == branch:
        return
    _code, listing = client.run_shell_command(
        "git worktree list --porcelain", cwd=directory
    )
    raise RuntimeError(
        f"worktree at {directory} is not checked out on branch {branch} "
        f"(HEAD: {(out or '').strip()[:80]!r}); checkout repair failed "
        f"(exit {ccode}): {tail(cout, 200)} — the branch is likely held by "
        f"another worktree:\n{tail(listing, 800)}"
    )


def _find_worktree(client: Any, project_id: str, repo_dir: str, branch: str) -> str | None:
    repo_norm = repo_dir.replace("\\", "/").rstrip("/").lower()
    for directory in client.list_worktrees(project_id):
        if directory.replace("\\", "/").rstrip("/").lower() == repo_norm:
            continue  # the main checkout itself
        try:
            code, out = client.run_shell_command("git branch --show-current", cwd=directory)
        except Exception:  # noqa: BLE001 - stale worktree listing (dir gone): skip it
            continue
        if code == 0 and out.strip() == branch:
            return directory
    return None


def _find_worktree_by_name(client: Any, project_id: str, repo_dir: str, name: str) -> str | None:
    """A worktree whose DIRECTORY is named ``name`` — regardless of what it
    has checked out. The test server's worktree is provisioned on the local
    default branch (the agent fetches + checks out the issue branch itself),
    so a branch match misses it; the directory name (set via
    ``create_worktree(name=...)``) is the stable identity."""
    repo_norm = repo_dir.replace("\\", "/").rstrip("/").lower()
    target = name.lower()
    for directory in client.list_worktrees(project_id):
        if directory.replace("\\", "/").rstrip("/").lower() == repo_norm:
            continue
        base = directory.replace("\\", "/").rstrip("/").split("/")[-1].lower()
        # The API path names the directory after ``name``; the shell fallback
        # prefixes it with the repo (``<repo>--<slug>``) — match either.
        if base == target or base.endswith(f"--{target}"):
            return directory
    return None


def ensure_worktree(
    state: PipelineState,
    services: Any,
    *,
    role: str,
    thread_id: str,
    title: str,
    issue: str,
) -> dict:
    """The issue's branch + worktree on a server role (idempotent) — PROVISIONING
    only: clone, branch, worktree, PUBLISHING the branch, and NORMALIZING the
    branch selections (:func:`normalize_branch_selections` — an empty
    base/target gets the detected default, main/master; the fields are ALWAYS
    non-empty downstream). Every other git action (fetch/sync/push/merge)
    belongs to the stage agents.

    - ``dev``: branch ``issue/<slug>-<number>`` (``issue_branch_name`` — the
      issue number makes it unique, so start never collides) cut from the
      start ref
      (``issue_start_ref`` — the issue's ``base_branch``, normalized; the
      LOCAL remote-tracking ref, possibly stale — the agents rebase onto the
      head of the base at the start of their turn) and PUBLISHED immediately
      (``git push origin <branch>``) — REQUIRED: the testing server's stage
      fetches this branch (a test-before-implement topology depends on it),
      so a publish failure fails the node loudly. A leftover of the same name
      from earlier runs is self-healed — RESET to the start ref
      (``git branch -f``) and force-re-published; returns ``{branch, worktree}``
      (+ ``base_branch``/``target_branch`` when normalization filled them).
    - ``test``: the worktree is provisioned on the LOCAL default branch (no
      fetch — provisioning is local-only, and the issue branch may not exist
      locally yet); the test agent's first action fetches origin and checks
      the issue branch out (``git fetch origin && git checkout -B <branch>
      origin/<branch>`` — the worktree is disposable, so a hard reset to
      origin is always safe); returns ``{branch, test_worktree}`` (+ the
      normalized selections).

    Empty when already set up (AND the branch selections are already set — a
    legacy state with empty selections takes the slow path once, so the
    normalization persists them). A missing repo/workspace/registration is an
    actionable error, never a silent wrong-directory run.
    """
    dev = role == "dev"
    selected = bool(state.get("base_branch")) and bool(state.get("target_branch"))
    if dev and state.get("branch") and state.get("worktree") and selected:
        return {}
    if not dev and state.get("branch") and state.get("test_worktree") and selected:
        return {}
    if services is None:
        raise RuntimeError("OpenCode services not configured — cannot set up the issue worktree")
    directory = ensure_checkout(services, role, state)
    client = services.client_for(role)
    # The ONE auto-pick point for the branch selections: empty base/target ->
    # the detected default (main/master). The delta rides the returned updates
    # (the nodes spread them into the state) — everything downstream assumes
    # both are non-empty and never falls back.
    norm = normalize_branch_selections(client, directory, state)
    resolved = {**state, **norm}
    project = client.find_project(directory)

    branch = state.get("branch")
    reset = False
    if dev:
        if not branch:
            branch, reset = _issue_branch(
                client, services, state, directory, title, issue, thread_id
            )
        if not _branch_exists(client, directory, branch):
            # Cut from the start ref — the LOCAL remote-tracking ref (no
            # fetch: provisioning is local-only; a stale cut converges when
            # the agents rebase onto the head of the base).
            start = issue_start_ref(client, services, resolved, directory)
            code, out = client.run_shell_command(
                f"git branch {branch} {start}", cwd=directory
            )
            if code != 0:
                # No fallback: the start ref resolved (issue_start_ref
                # verified it on origin), so a failure here is a genuinely
                # broken state — fail loudly, never cut from a guessed base.
                raise RuntimeError(
                    f"git branch {branch} {start} failed (exit {code}): {tail(out, 200)}"
                )
            # PUBLISH immediately — required (the test stage fetches this
            # branch). A failure fails the node loudly: the only acceptable
            # failure mode is a network blip, and the uniform retry re-runs
            # the whole node (the publish is retried with it). Source: the
            # CUT BRANCH itself (not HEAD — the repo checkout may sit on a
            # different commit than the branch point).
            push_branch(services, "dev", branch, directory, source=branch)
        elif reset:
            # Self-heal (the leftover of an earlier run the selection found):
            # RESET the branch to the start ref — a re-run cuts a FRESH
            # branch position, never carries the previous run's commits — and
            # force-re-publish so origin converges with the reset.
            start = issue_start_ref(client, services, resolved, directory)
            code, out = client.run_shell_command(
                f"git branch -f {branch} {start}", cwd=directory
            )
            if code != 0:
                # The branch is checked out in a lingering worktree (or
                # otherwise held): a genuinely stuck state — fail loudly with
                # the worktree listing so the escalation shows who holds it.
                _code, listing = client.run_shell_command(
                    "git worktree list --porcelain", cwd=directory
                )
                raise RuntimeError(
                    f"git branch -f {branch} {start} failed (exit {code}): "
                    f"{tail(out, 200)} — the branch is likely "
                    f"held by another worktree:\n{tail(listing, 800)}"
                )
            push_branch(services, "dev", branch, directory, force=True, source=branch)
    else:
        if not branch:
            raise RuntimeError(
                "no issue branch in state — the dev stages create it before testing"
            )

    if project is not None:
        if dev:
            worktree = _find_worktree(client, project["id"], directory, branch)
            if worktree is None:
                # The worktree directory is named after the branch (the issue's
                # identity on the server — ``issue/<slug>-<number>``), with the
                # slash flattened so the directory stays flat.
                worktree = client.create_worktree(
                    project["id"], branch=branch, name=worktree_dir_name(branch)
                )
            # The dev worktree must actually BE on the branch (the API can
            # land a detached HEAD when the branch cannot be applied) —
            # verify/repair before any agent runs in it.
            _ensure_checkout_branch(client, worktree, branch)
        else:
            # The test worktree is provisioned on the LOCAL default branch
            # (no fetch): the agent checks the issue branch out itself. Reuse
            # what is already there: a worktree on the issue branch (an
            # earlier run's agent checked it out) first, then the provisioned
            # directory by name.
            base = detect_base_branch(client, directory)
            worktree = _find_worktree(client, project["id"], directory, branch) or (
                _find_worktree_by_name(
                    client, project["id"], directory, worktree_dir_name(branch)
                )
            )
            if worktree is None:
                worktree = client.create_worktree(
                    project["id"], branch=base, name=worktree_dir_name(branch)
                )
    else:
        # Fresh clone: no OpenCode project registration — plain git worktree.
        if dev:
            worktree = _shell_worktree(client, directory, branch, _workspace_of(services, role))
            # The worktree must actually BE on the branch (see above).
            _ensure_checkout_branch(client, worktree, branch)
        else:
            # Detached on the local default branch (the agent checks the
            # issue branch out itself).
            worktree = _shell_worktree(
                client,
                directory,
                branch,
                _workspace_of(services, role),
                start_point=detect_base_branch(client, directory),
            )
    return {
        "branch": branch,
        ("worktree" if dev else "test_worktree"): worktree,
        **norm,
    }


def _workspace_of(services: Any, role: str) -> str:
    info = services.registry.get(role)
    if not info.workspace:
        raise RuntimeError(
            f"{role} server has no workspace configured (pipeline/servers -> {role})"
        )
    return info.workspace


def _worktree_still_listed(client: Any, repo: str, directory: str) -> bool:
    """Whether ``git worktree list`` still shows ``directory`` (path
    comparison normalizes separators/case, as in :func:`_find_worktree`).
    Unreadable listings count as "still present" — never claim a removal
    that can't be verified."""
    try:
        code, out = client.run_shell_command("git worktree list --porcelain", cwd=repo)
    except Exception:  # noqa: BLE001
        return True
    if code != 0:
        return True
    target = directory.replace("\\", "/").rstrip("/").lower()
    for line in (out or "").splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree ") :].strip().replace("\\", "/").rstrip("/").lower()
            if path == target:
                return True
    return False


def _remove_worktree(
    services: Any, role: str, state: PipelineState, field: str
) -> tuple[bool, str | None]:
    """Force-remove one issue worktree on a server role (best-effort).

    Prefers the OpenCode worktree API when the repo has a project
    registration (how the worktree was created — the DELETE also drops any
    server-side registration); otherwise a plain ``git worktree remove
    --force`` through the shell (fresh-clone shell worktrees). Returns
    ``(removed, error)`` — never raises.
    """
    directory = state.get(field)
    if not directory:
        return True, None
    try:
        repo = repo_dir(services, role, state)
        client = services.client_for(role)
    except Exception as exc:  # noqa: BLE001 - missing repo/workspace/server: report
        return False, f"{role}: {exc}"
    api_error: str | None = None
    try:
        project = client.find_project(repo)
    except Exception:  # noqa: BLE001 - API unreachable: the shell path may still work
        project = None
    if project is not None:
        try:
            client.remove_worktree(project["id"], directory, force=True)
            return True, None
        except Exception as exc:  # noqa: BLE001 - fall through to plain git
            api_error = str(exc)
    try:
        code, out = client.run_shell_command(
            f'git worktree remove --force "{directory}"', cwd=repo
        )
    except Exception as exc:  # noqa: BLE001
        return False, f"{role} ({directory}): {api_error or exc}"
    if code == 0:
        return True, None
    # Idempotency: a worktree already gone (removed/pruned by a crashed
    # earlier attempt) counts as removed; anything else (locked, ...) is a
    # real failure worth reporting.
    if not _worktree_still_listed(client, repo, directory):
        return True, None
    return False, (
        f"{role} ({directory}): git worktree remove failed (exit {code}): "
        f"{tail(out, 200)}"
    )


def cleanup_worktrees(services: Any, state: PipelineState) -> tuple[dict, str]:
    """Delete the issue's dev + test worktrees — called at terminal states.

    The worktrees are disposable: when an issue ends (done / cancelled /
    terminal escalated) its checkout on the dev server and on the testing
    server is removed, so the VMs don't accumulate one per issue forever.
    (``cleanup_branches`` deletes the issue's branch next — the merged PR is
    the record.) Removal is FORCED: uncommitted edits are lost by design —
    committed+pushed work lives on the branch.

    Best-effort — never raises: failures come back in the outcome string
    (the terminal node puts it on the timeline), so a cleanup problem can
    never break the terminal transition. Returns ``(updates, outcome)``: the
    updates clear the fields of worktrees that are gone, so a later re-run
    recreates them instead of syncing to a dead directory.
    """
    if services is None:
        return {}, "none (no OpenCode services configured)"
    updates: dict = {}
    removed: list[str] = []
    failed: list[str] = []
    for role, field, label in (
        ("dev", "worktree", "dev"),
        ("test", "test_worktree", "test"),
    ):
        if not state.get(field):
            continue
        ok, error = _remove_worktree(services, role, state, field)
        if ok:
            updates[field] = None
            removed.append(label)
        else:
            failed.append(error or f"{role}: unknown error")
    if not removed and not failed:
        return {}, "none"
    parts: list[str] = []
    if removed:
        parts.append("removed " + " + ".join(removed))
    if failed:
        parts.append("failed: " + "; ".join(failed))
    return updates, "; ".join(parts)


def _delete_local_branch(client: Any, services: Any, repo: str, branch: str) -> None:
    """``git branch -D`` in the repo dir; raises on a real failure.

    Idempotent: a branch that no longer exists counts as deleted (a prior
    cleanup or a manual delete got there first) — mirrors the worktree
    cleanup's "already gone == removed" check (``_branch_exists`` via
    ``git show-ref``)."""
    code, out = client.run_shell_command(f"git branch -D {branch}", cwd=repo)
    if code == 0:
        return
    if not _branch_exists(client, repo, branch):
        return  # already gone — idempotent success
    raise RuntimeError(
        f"git branch -D {branch} failed (exit {code}): {tail(out, 200)}"
    )


def cleanup_branches(
    services: Any,
    state: PipelineState,
    extra_branches: list[str] | None = None,
) -> tuple[dict, str]:
    """Delete the issue's branch — called at terminal states, AFTER
    :func:`cleanup_worktrees` (the worktrees are gone, so the branch is not
    checked out anywhere and deletes cleanly).

    ``extra_branches``: the rest of the issue's branch FAMILY (the restart /
    cancel path passes the title's thread-suffixed candidates,
    :func:`issue_branch_candidates`) — each goes through the same
    best-effort dev-local + origin + test-local steps. The canonical primary
    is deliberately NOT an extra: it may belong to another issue with the
    same title, so it is deleted only as ``state.branch`` (the main target).

    Same best-effort contract — never raises, failures come back in the
    outcome string (the terminal node puts it on the timeline). The record of
    a finished issue is the MERGED PR, not the branch: the local branch goes
    on the dev server (plus its origin branch, when the remote still lists it
    — never pushed / already auto-deleted counts as gone) and on the testing
    server (local only — origin is the same GitHub repo, so dev already
    deleted it).

    ``state.branch`` is deliberately NOT cleared: the dashboard's PR panel
    renders it after the issue is done. Returns ``(updates, outcome)`` —
    ``updates`` is always empty (nothing to clear).
    """
    if services is None:
        return {}, "none (no OpenCode services configured)"
    branch = (state.get("branch") or "").strip()
    targets = [branch] if branch else []
    for extra in extra_branches or []:
        extra = (extra or "").strip()
        if extra and extra not in targets:
            targets.append(extra)
    if not targets:
        return {}, "none"
    removed: list[str] = []
    failed: list[str] = []

    # dev: the local branches + the origin branches (independent best-effort
    # steps — a locked worktree holding the local branch must not spare the
    # remote one).
    try:
        repo = repo_dir(services, "dev", state)
        client = services.client_for("dev")
        for target in targets:
            try:
                _delete_local_branch(client, services, repo, target)
                removed.append("dev")
            except Exception as exc:  # noqa: BLE001
                failed.append(f"dev: {exc}")
            try:
                code, out = client.run_shell_command(
                    f"git ls-remote --heads origin refs/heads/{target}", cwd=repo
                )
                if code != 0:
                    raise RuntimeError(
                        f"git ls-remote failed (exit {code}): {tail(out, 200)}"
                    )
                if (out or "").strip():
                    # The remote still lists the branch — delete it there too.
                    # Empty output = already gone (never pushed, or GitHub
                    # auto-deleted after merge): idempotent success.
                    code, out = client.run_shell_command(
                        f"git push origin --delete refs/heads/{target}", cwd=repo
                    )
                    if code != 0:
                        raise RuntimeError(
                            f"origin branch deletion failed (exit {code}): "
                            f"{tail(out, 200)}"
                        )
                removed.append("origin")
            except Exception as exc:  # noqa: BLE001
                failed.append(f"origin: {exc}")
    except Exception as exc:  # noqa: BLE001 - missing repo/workspace/server: report
        failed.append(f"dev: {exc}")

    # test: the LOCAL branches only. They exist only when the test stage ran —
    # guarded by the test worktree field, like cleanup_worktrees (the field
    # is still set here: callers pass the pre-cleanup state).
    if state.get("test_worktree"):
        try:
            repo = repo_dir(services, "test", state)
            client = services.client_for("test")
            for target in targets:
                try:
                    _delete_local_branch(client, services, repo, target)
                    removed.append("test")
                except Exception as exc:  # noqa: BLE001
                    failed.append(f"test: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed.append(f"test: {exc}")

    if not removed and not failed:
        return {}, "none"
    parts: list[str] = []
    if removed:
        # Family branches repeat the labels — report each once.
        parts.append("removed " + " + ".join(dict.fromkeys(removed)))
    if failed:
        parts.append("failed: " + "; ".join(failed))
    return {}, "; ".join(parts)


def reset_issue_workspace(
    services: Any, state: PipelineState, thread_id: str | None
) -> tuple[dict, str]:
    """The escalation ``restart``'s IN-PLACE workspace reset.

    A restart discards every change and brings the CURRENT branch + worktree
    up to date (not behind) against the issue's start ref
    (:func:`issue_start_ref` — the issue's ``base_branch``, normalized; an
    empty selection is auto-picked here so the reset never skips over it),
    keeping both (the pipeline re-runs from the first stage on a clean
    checkout instead of re-cutting):

    - dev server: fetch origin, then ``git reset --hard <start-ref>`` in the
      worktree — uncommitted edits AND the old run's commits go, the branch
      lands exactly on the fetched ref (clean, not behind) — and force-push
      the reset branch (``--force-with-lease``) so ``origin/<branch>`` matches
      (otherwise the testing server's fetch would diverge — it needs a
      fetchable branch). When the fetch fails or the ref is missing, the
      reset is SKIPPED with a timeline note (the run degrades to
      ``ensure_worktree``'s self-heal). Branch set but worktree missing: the
      branch is reset with ``git branch -f`` instead (the worktree is
      re-created on the next run).
    - test server: the test worktree is removed (forced) and the test-local
      branch deleted — the rebase/reset rewrote the history, and the test
      stage recreates both from the force-pushed ``origin/<branch>``.
    - No branch/worktree (never ran / an earlier cleanup already went): the
      delete-family + clear-branch fallback — the restarted pipeline cuts a
      fresh branch via ``ensure_worktree``.

    Best-effort by contract — never raises; failures ride the outcome string
    (the escalation node puts it on the timeline), so a cleanup problem can
    never break the restart. Returns ``(updates, outcome)``."""
    if services is None:
        return {}, "none (no OpenCode services configured)"
    branch = (state.get("branch") or "").strip()
    worktree = (state.get("worktree") or "").strip()
    updates: dict = {}
    parts: list[str] = []
    if branch:
        # The branch exists: reset it (and the worktree, when there is one)
        # to the freshly fetched start ref — discard every change.
        try:
            directory = repo_dir(services, "dev", state)
            client = services.client_for("dev")
            # Normalize an empty selection first (the detected default) so a
            # restart never skips the reset over a missing base branch; the
            # delta persists with the restart's updates.
            norm = normalize_branch_selections(client, directory, state)
            if norm:
                updates.update(norm)
                state = {**state, **norm}
            fetched = True
            try:
                _fetch_origin(client, directory)
            except RuntimeError as exc:
                fetched = False
                parts.append(f"fetch failed ({tail(str(exc), 160)}) — reset skipped")
            start = None
            if fetched:
                try:
                    start = issue_start_ref(client, services, state, directory)
                except RuntimeError as exc:
                    parts.append(
                        f"start ref unresolved ({tail(str(exc), 160)}) — reset skipped"
                    )
            if start is not None:
                if worktree:
                    code, out = client.run_shell_command(
                        f"git reset --hard {start}", cwd=worktree
                    )
                    if code != 0:
                        raise RuntimeError(
                            f"git reset --hard {start} failed (exit {code}): "
                            f"{tail(out, 200)}"
                        )
                else:
                    # Branch set, worktree gone: reset the branch itself
                    # (ensure_worktree re-creates the worktree on it).
                    code, out = client.run_shell_command(
                        f"git branch -f {branch} {start}", cwd=directory
                    )
                    if code != 0:
                        raise RuntimeError(
                            f"git branch -f {branch} {start} failed (exit {code}): "
                            f"{tail(out, 200)}"
                        )
                # Force-push the reset branch so origin matches (best-effort:
                # a failed push rides the outcome — the run degrades to
                # ensure_worktree's self-heal, never blocks the restart).
                try:
                    push_branch(
                        services,
                        "dev",
                        branch,
                        worktree or directory,
                        force=True,
                        source="HEAD" if worktree else branch,
                    )
                    parts.append(f"dev reset to {start} + force-pushed")
                except RuntimeError as exc:
                    parts.append(f"force-push failed ({tail(str(exc), 160)})")
        except Exception as exc:  # noqa: BLE001 - missing repo/workspace/server: report
            parts.append(f"dev: {exc}")
    else:
        # Never ran (or an earlier cleanup already went): nothing to reset —
        # the delete-family + clear-branch fallback below (fresh cut).
        pass
    # Test server: the rewritten history makes the old test checkout stale —
    # remove it (forced) + delete the test-local branch; the test stage
    # recreates both from the force-pushed origin/<branch>.
    if state.get("test_worktree"):
        ok, error = _remove_worktree(services, "test", state, "test_worktree")
        if ok:
            updates["test_worktree"] = None
            parts.append("test worktree removed")
        else:
            parts.append(f"test: {error or 'unknown error'}")
        try:
            repo = repo_dir(services, "test", state)
            client = services.client_for("test")
            _delete_local_branch(client, services, repo, branch)
        except Exception:  # noqa: BLE001 - best-effort (the test stage re-materializes)
            pass
    if not branch:
        # Fallback path (never ran): sweep the worktrees + the branch family
        # so the restarted run cuts fresh (the terminals' cleanup shape).
        wt_updates, wt_outcome = cleanup_worktrees(services, state)
        br_updates, br_outcome = cleanup_branches(
            services, state, extra_branches=family_branches(state, thread_id)
        )
        updates.update(wt_updates)
        updates.update(br_updates)
        updates["branch"] = None
        parts.append(f"worktrees {wt_outcome}; branches {br_outcome}")
    if not parts:
        return updates, "none"
    return updates, "; ".join(parts)


# -- agent runs ---------------------------------------------------------------------


def _track_session(
    services: Any,
    thread_id: str | None,
    stage_key: str,
    session_id: str,
    role: str,
    run_id: str | None = None,
    message_id: str | None = None,
    *,
    model: str | None = None,
) -> None:
    """Record a stage's session id in the store the moment it exists.

    Graph state only commits when a node RETURNS — a run cancelled mid-stage
    loses the session id, and the stop path (which reads ``state.sessions``)
    then could not interrupt the orphan: the agent kept working after Stop.
    The store copy (``pipeline/sessions/<thread_id>`` -> ``<stage_key>``) is
    written here, before the wait, so Stop can always find the session.

    With ``run_id``/``message_id`` the item doubles as the run's IN-FLIGHT
    intent marker: the work this run started (the agent prompt / shell
    command, identified by its message id). A crash re-run of the SAME run
    (Aegra's lease reaper re-enqueues a run whose worker died; the ``run_id``
    is stable across the re-queue and new for a new run) reads the marker and
    RECOVERS the work instead of starting it twice — see
    :func:`run_stage_agent` / :func:`run_stage_shell`. Omitting ``run_id``
    (re)writes the item WITHOUT the intent fields — that is also how a run
    consumes its marker once the work is in hand.

    ``model`` is the concrete model this agent execution resolved to (the
    dashboard's live "model in use" metadata reads it from the same best-
    effort item). A missing/empty model records nothing, mirroring
    :func:`record_stage_model`: a server-default resolution must never
    clobber a previously resolved model with a blank.
    Best-effort: a store failure never breaks the agent run.
    """
    store = getattr(services, "store", None)
    ns = getattr(services, "sessions_ns", None)
    if store is None or ns is None or not thread_id:
        return
    value: dict[str, Any] = {"session": session_id, "role": role}
    if run_id:
        value["run_id"] = run_id
        value["message_id"] = message_id
    if isinstance(model, str) and model.strip():
        value["model"] = model
        value["at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        store.put(tuple(ns) + (str(thread_id),), stage_key, value)
    except Exception:  # noqa: BLE001 — best effort
        pass


def _tracked_session(
    services: Any, thread_id: str | None, stage_key: str
) -> dict | None:
    """The store-side tracking item for a stage key (None when untracked or
    unavailable) — the read half of :func:`_track_session`. A crash re-run
    uses it to find the session the died node created (its id never reached
    ``state.sessions``). Best-effort: a store failure means no recovery,
    never a broken run."""
    store = getattr(services, "store", None)
    ns = getattr(services, "sessions_ns", None)
    if store is None or ns is None or not thread_id:
        return None
    try:
        for item in store.search(tuple(ns) + (str(thread_id),), limit=50):
            if (item.key or "") == stage_key:
                value = item.value
                return value if isinstance(value, dict) else None
    except Exception:  # noqa: BLE001 — best effort
        pass
    return None


def tracked_stage_keys(services: Any, thread_id: str | None, stage_id: str) -> list[str]:
    """The store-tracked stage keys for a stage: its own key plus every
    ``<stage>:<reviewer>`` parallel key present under the thread's tracking
    namespace — the opencode-error retry's tombstone set (a cancelled run's
    parallel reviewer sessions never reached ``state.sessions``, so the
    tracking scan is what finds them). Falls back to ``[stage_id]`` when the
    store is unavailable."""
    keys = {stage_id}
    store = getattr(services, "store", None)
    ns = getattr(services, "sessions_ns", None)
    if store is not None and ns is not None and thread_id:
        try:
            for item in store.search(tuple(ns) + (str(thread_id),), limit=50):
                key = item.key or ""
                if key == stage_id or key.startswith(f"{stage_id}:"):
                    keys.add(key)
        except Exception:  # noqa: BLE001 — best effort; the state keys still go
            pass
    return sorted(keys)


def clear_tracked_sessions(
    services: Any, thread_id: str | None, keys: list[str] | None = None
) -> None:
    """Wipe the thread's store-side session tracking (``pipeline/sessions/
    <thread_id>``) — the escalation ``restart``'s and the opencode-error
    retry's half of the fresh-session contracts.

    Retries ADOPT the old session from the tracking (see
    :func:`run_stage_agent`), so clearing ``state.sessions`` alone would
    still resurrect the previous run's sessions: the trail goes too, and the
    retried pipeline's stages create genuinely fresh sessions.

    ``keys``: wipe ONLY these stage keys (the opencode-error retry's
    per-stage tombstone — the other stages' tracking survives); ``None`` (the
    restart) wipes every item under the thread's namespace.

    Every targeted item is deleted when the store exposes a ``delete``;
    otherwise each is tombstoned (``{"session": None, "role": ""}`` — the
    established sync-write pattern the nodes use; every reader treats a falsy
    session as "no session"). Best-effort by contract — never raises,
    mirroring :func:`cleanup_worktrees`: a tracking-cleanup failure must
    never block the retry/restart (a stale item degrades to resuming the old
    session on the next retry, never to a crash).
    """
    if services is None or not thread_id:
        return
    store = getattr(services, "store", None)
    ns = getattr(services, "sessions_ns", None)
    if store is None or ns is None:
        return
    namespace = tuple(ns) + (str(thread_id),)
    delete = getattr(store, "delete", None)
    try:
        for item in store.search(namespace, limit=50):
            key = item.key or ""
            if keys is not None and key not in keys:
                continue
            if callable(delete):
                try:
                    delete(namespace, key)
                    continue
                except Exception:  # noqa: BLE001 — fall back to tombstoning
                    pass
            store.put(namespace, key, {"session": None, "role": ""})
    except Exception:  # noqa: BLE001 — best effort by contract
        pass


def _session_alive(client: Any, session_id: str) -> bool:
    """Whether the session still exists. A 404 means it is GONE (recreate);
    transient errors conservatively count as alive (never churn on a flaky
    server) — the send itself fails loudly if the session really is gone."""
    try:
        client.get_session(session_id)
    except OpenCodeError as exc:
        return exc.status != 404
    except Exception:  # noqa: BLE001 — be conservative on unknown failures
        return True
    return True


def run_stage_agent(
    state: PipelineState,
    services: Any,
    *,
    role: str,
    stage_id: str,
    prompt: str,
    model: str | dict | None = None,
    directory: str | None = None,
    permissions: list[dict] | None = None,
    env: dict[str, str] | None = None,
    session_key: str | None = None,
    thread_id: str | None = None,
    retry_prompt: str | None = None,
    run_id: str | None = None,
    kind: str | None = None,
) -> tuple[str, dict, dict]:
    """Run (or resume) the stage's agent session; returns (output, signal, updates).

    Round 1 creates the session (with model/permissions/env); retries resume
    the SAME session — README: "retries resume the old session" — UNLESS the
    resolved model changed since creation (OpenCode pins a session's model and
    ignores patches): the session is then recreated on the new model. The model
    resolves as: the explicit ``model`` argument (the ``auto`` sentinel
    resolves via the Settings priority list — an in-use probe on the stage's
    server, then a short-prompt availability probe on the idle candidates; an
    even-split fallback sets ``model_warning``) -> the server's own default
    (unset model).

    RETRY ADOPTION: a node that fails hard never RETURNS, so its session id
    never reaches ``state.sessions`` — when a retry (a NEW run, or a bare
    re-invocation without a ``run_id``) finds no session in state for this
    key, it ADOPTS the store-tracked one (the failed attempt's trail): the
    retry continues the old session with the continuation, never a fresh
    template run. A tracked session exists only when this thread's stage
    actually ran, and the one intentional fresh start (an escalation
    ``restart``) wipes the tracking first (:func:`clear_tracked_sessions`) —
    so a surviving tracked session is always safe to resume. A tracked
    session gone server-side (404) falls back to fresh creation, and an
    adopted session is interrupted best-effort first (a dead run's agent
    generation may still be in flight).

    A RESUMED session already carries the full stage brief, so it gets
    ``retry_prompt`` (the continuation: only what is new) when the node
    provides one; a (re)created session — a fresh run, or a model change that
    recreated it — always gets the full ``prompt``, never the continuation
    (the new session would have no context).

    ``thread_id`` enables the store-side session tracking (see
    :func:`_track_session`) so a cancelled run's session stays interruptible.

    The RESULT is the agent's MCP SIGNAL, never its last chat message: before
    the prompt is sent the session is registered in the MCP registry (the
    pipeline MCP server rejects tool calls from unregistered sessions) and any
    STALE signal for the stage key is cleared; the run then waits for the
    signal (:func:`_wait_for_signal`). ``complete`` -> ``(output, payload)``;
    ``error`` -> :class:`AgentReportedError`; nothing by the deadline ->
    :class:`AgentSignalTimeout` (the agent timeout — the configured
    ``agent_timeout``, else the 2h default).

    CRASH RECOVERY (``run_id``): a run that died mid-stage is re-enqueued by
    Aegra's lease reaper and the graph resumes at the last checkpoint — the
    node runs again and must NOT start a second agent run for the stage: the
    original prompt may still be generating (or have finished during the
    outage, its signal already on file). The store tracking doubles as the
    in-flight intent marker: when it carries the CURRENT ``run_id`` (stable
    across the re-queue, new for a new run) and the recorded prompt message
    exists, the run waits for the in-flight agent's SIGNAL instead of sending
    anything (the stale-signal clear is SKIPPED — the report may have landed
    during the outage). A prompt that never landed (message 404) or an intent
    from ANOTHER run falls through to the normal send. Recovery takes
    precedence over the adoption above; without a ``run_id`` the adoption
    applies unchanged.
    """
    if services is None:
        raise RuntimeError("OpenCode services not configured")
    # The signal bus is mandatory (fail BEFORE any session is created — an
    # orphan session for a stage that can never report helps nobody).
    _require_signal_bus(services, thread_id)
    key = session_key or stage_id
    client = services.client_for(role)
    # The "auto" sentinel resolves HERE — before the session lookup /
    # adoption / recreate logic — so the resolved concrete model flows into
    # the existing create + _session_model_matches machinery unchanged: a
    # stable load resolves the same idle model again (plain resume, no
    # churn); a shifted load recreates the session on the new model. The
    # resolver never raises (every probe is best effort). Its fallback note
    # rides the updates as ``model_warning`` (the thread page's banner); a
    # healthy auto resolution writes None (clearing a stale warning); a
    # NON-auto model leaves the field untouched (the key is omitted).
    model_updates: dict = {}
    if is_auto_model(model):
        model, note = resolve_auto_model(services, role)
        if note is not None:
            model_updates["model_warning"] = {
                **note,
                "node": stage_id,
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
        else:
            model_updates["model_warning"] = None
    sessions = dict(state.get("sessions") or {})
    session_id = sessions.get(key)
    # The store tracking doubles as the in-flight intent marker — read it for
    # EVERY run: THIS run's work may be in flight in the session the state
    # carries (a later round), the session itself may be missing (the crash
    # happened before the node committed), or a RETRY of a failed attempt (a
    # new run) needs to adopt the session the failed run left behind.
    tracked = _tracked_session(services, thread_id, key) or {}
    recovered = False
    adopted = False
    if (
        not session_id
        and run_id
        and tracked.get("run_id") == run_id
        and tracked.get("session")
    ):
        # Crash re-run: this run's session never reached the state — the
        # intent marker (written BEFORE the wait) identifies it. ONLY a
        # matching intent recovers; anything else falls through to adoption.
        session_id = str(tracked["session"])
        recovered = True
    elif not session_id and tracked.get("session"):
        # Retry adoption: a NEW run (another run_id, or no run id at all)
        # with no session in state for this stage — the failed attempt's node
        # never RETURNED, so its session id only ever lived in the store
        # tracking. Retries always use the old session; the one intentional
        # fresh start (an escalation `restart`) wipes the tracking first
        # (clear_tracked_sessions), so a surviving tracked session is always
        # the right one to resume — with the feedback-only continuation,
        # never the full template.
        session_id = str(tracked["session"])
        adopted = True
    if (recovered or adopted) and not _session_alive(client, session_id):
        # The tracked session is gone (deleted server-side): forget it — the
        # normal flow below creates a fresh one (never a 404 loop).
        session_id = None
        recovered = False
        adopted = False
        tracked = {}
    resumed = session_id is not None
    if session_id and not _session_model_matches(client, session_id, model):
        # The resolved model changed since the session was created (settings
        # default, pin edit). OpenCode pins a session's model at creation and
        # ignores model patches, so resuming would keep the stale model —
        # recreate the session on the new one instead.
        try:
            client.delete_session(session_id)
        except Exception:  # noqa: BLE001 — best effort; creation below fixes state
            pass
        session_id = None
        resumed = False
        recovered = False
        adopted = False
    if not session_id:
        session_id = client.create_session(
            title=stage_id,
            directory=directory,
            model=model,
            permissions=permissions,
            # The metadata doubles as the stage's identity on the OpenCode
            # side (UI links) AND the signal bus's context carrier: the MCP
            # registry (written below) is what authorizes tool calls, but the
            # session metadata keeps the stage resolvable in the web UI.
            metadata={
                "pipeline_stage": stage_id,
                "session_key": key,
                "thread_id": thread_id,
                "kind": kind,
            },
        )
        sessions[key] = session_id
        if env:
            client.set_session_environment(session_id, env)
        resumed = False
        recovered = False
    # A recovered/adopted session rides the result too: from the next round
    # on it is tracked through the state (the store copy stays for the stop
    # path).
    sessions.setdefault(key, session_id)
    if adopted:
        # The previous run may have died while its agent generation was still
        # in flight (the orphan the Stop path handles): interrupt
        # best-effort so this run's prompt never collides with it.
        # Interrupting a completed/idle session is a no-op.
        try:
            client.interrupt_session(session_id)
        except Exception:  # noqa: BLE001 — best effort; the send below decides
            pass
    # -- the signal bus ------------------------------------------------------
    # The stage's result arrives as the agent's MCP report — register the
    # session (the MCP server rejects tool calls from unregistered sessions)
    # BEFORE any prompt is sent, and resolve the wait cap once for both the
    # recovery and the fresh-send path below.
    _register_stage_session(
        services,
        thread_id,
        session_id,
        stage_id=stage_id,
        stage_key=key,
        kind=kind,
        role=role,
        run_id=run_id,
    )
    wait_secs = effective_agent_timeout(services)
    if run_id and tracked.get("run_id") == run_id and tracked.get("message_id"):
        # This run already sent its prompt (the intent marker carries the
        # current run_id — the session may be the state's own (a later
        # round) or the one just recovered): the agent run is in flight — or
        # finished during the outage, its signal already on file. Wait for
        # the SIGNAL; never send twice, and NEVER clear (the report may have
        # landed while this run was dead).
        message_id = str(tracked["message_id"])
        try:
            landed = client.get_message(session_id, message_id) is not None
        except Exception:  # noqa: BLE001 — conservative: assume landed; never double-send
            landed = True
        if landed:
            payload = _wait_for_signal(
                services, thread_id, key, wait_secs, stage_id=stage_id, role=role
            )
            # The marker is consumed: a later round of the SAME run must send
            # its own prompt, not recover this one. The resolved model stays
            # on the tracking item for the dashboard's live metadata.
            _track_session(services, thread_id, key, session_id, role, model=model)
            output, payload = _finish_signal(payload)
            return output, payload, {
                "sessions": sessions,
                "stage_models": record_stage_model(state, stage_id, model),
                **model_updates,
            }
        # 404: the intent was written but the prompt never landed — fall
        # through and send it fresh (the marker is rewritten below).
    # A stale signal (the failed attempt's report, on the SAME adopted
    # session) must never be picked up as THIS run's result: clear before the
    # send, so the next signal on file can only be this run's.
    _clear_signal(services, thread_id, key)
    # Track the session BEFORE the wait: a cancel during the wait would
    # otherwise leave it untracked and unstoppable. With ``run_id`` the
    # intent marker (this run + the prompt's message id) rides the same item
    # — a crash re-run recovers THIS prompt instead of sending a second one.
    # The send is idempotent on that message id (the client's contract): a
    # re-run that somehow re-sends gets the original message back.
    prompt_message_id = f"msg_pab_{uuid4().hex}" if run_id else None
    _track_session(
        services,
        thread_id,
        key,
        session_id,
        role,
        run_id=run_id,
        message_id=prompt_message_id,
        model=model if isinstance(model, str) else None,
    )
    client.send_prompt(
        session_id,
        (retry_prompt or prompt) if resumed else prompt,
        message_id=prompt_message_id,
    )
    # The wait is the SIGNAL, not the session: the agent reports through the
    # pipeline MCP server (the tool call lands in the store); the deadline is
    # the stage timeout — an idle session without a report is NOT done (the
    # agent may have delegated the work away).
    payload = _wait_for_signal(
        services, thread_id, key, wait_secs, stage_id=stage_id, role=role
    )
    if run_id:
        # The work is in hand: clear the intent marker (see above), keeping
        # the resolved model for live display until the next execution.
        _track_session(services, thread_id, key, session_id, role, model=model)
    output, payload = _finish_signal(payload)
    return output, payload, {
        "sessions": sessions,
        "stage_models": record_stage_model(state, stage_id, model),
        **model_updates,
    }


def run_stage_shell(
    state: PipelineState,
    services: Any,
    *,
    stage_id: str,
    role: str,
    command: str,
    cwd: str | None,
    timeout: float,
    thread_id: str | None = None,
    run_id: str | None = None,
) -> tuple[int, str, dict]:
    """Run a SHELL stage's (verify/deploy) command in a tracked OpenCode
    session; returns ``(exit_code, output, updates)``.

    Non-agentic stages still get a session so the command — and its live
    progress — is visible in the OpenCode web UI through the dashboard's
    session link. One session per shell stage per issue:
    ``state.sessions[stage_id]`` is REUSED across rounds (every CI/deploy
    round accumulates in the same session — the agent stages' resume model),
    recreated when the resolved ``cwd`` no longer matches the session's
    working directory (the session-scoped shell route runs the command THERE
    — it takes no cwd of its own).

    No agent is involved and nothing is ever prompted: the exit code and the
    full output come straight from the shell. The session is tracked in the
    store BEFORE the command runs (see :func:`_track_session`), so the
    dashboard shows the link while the command is in flight and a cancelled
    run's session stays findable. ``updates`` carries the ``sessions`` map
    for the node to merge into its result.

    RETRY ADOPTION: same rule as :func:`run_stage_agent` — a failed attempt
    never committed its session to state, so a retry (a new run, or a bare
    re-invocation) with no session in state adopts the store-tracked one:
    every round of the shell stage keeps accumulating in ONE session (the UI
    continuity the resume model is about). A dead run's command may still be
    executing in that session, so an adopted session's running shells are
    killed best-effort before the new command runs. An escalation ``restart``
    wipes the tracking first, so a surviving tracked session is always safe.

    CRASH RECOVERY (``run_id``): same contract as :func:`run_stage_agent` —
    a re-run of a run that died mid-command recovers the command's result
    through the intent marker instead of running the command a second time:
    a STILL-RUNNING command is polled to completion, one that FINISHED
    during the outage is read back (exit code + full output). That is what
    makes a self-deploy survivable: the deploy recreates the orchestrator's
    own container, and the re-enqueued run picks the finished deploy up
    instead of starting it again. Recovery takes precedence over the adoption
    above; without a ``run_id`` the adoption applies unchanged.
    """
    if services is None:
        raise RuntimeError("OpenCode services not configured")
    client = services.client_for(role)
    sessions = dict(state.get("sessions") or {})
    session_id = sessions.get(stage_id)
    # The store tracking doubles as the in-flight intent marker — read it for
    # every run (see run_stage_agent): crash recovery for a matching intent,
    # retry adoption otherwise.
    tracked = _tracked_session(services, thread_id, stage_id) or {}
    adopted = False
    if (
        not session_id
        and run_id
        and tracked.get("run_id") == run_id
        and tracked.get("session")
    ):
        # Crash re-run: this run's session never reached the state — the
        # intent marker (written BEFORE the wait) identifies it.
        session_id = str(tracked["session"])
    elif not session_id and tracked.get("session"):
        # Retry adoption (as in run_stage_agent): the failed attempt's shell
        # stage never committed its session — retries run in the OLD session
        # (nothing is prompted; the rounds keep accumulating in one session).
        # An escalation `restart` wipes the tracking first, so a surviving
        # tracked session is always safe.
        session_id = str(tracked["session"])
        adopted = True
    if session_id and not _session_directory_matches(client, session_id, cwd):
        # The cwd changed under the stage (a work.cwd edit, a new worktree) —
        # or the tracked session is GONE (a 404 reads as a mismatch; this
        # guards the adopted/recovered session the same way run_stage_agent's
        # liveness check guards the agent path): resuming would run the
        # command in the OLD directory.
        try:
            client.delete_session(session_id)
        except Exception:  # noqa: BLE001 — best effort; creation below fixes state
            pass
        session_id = None
        adopted = False
    if not session_id:
        session_id = client.create_session(
            title=stage_id,
            directory=cwd,
            metadata={"pipeline_stage": stage_id, "thread_id": thread_id},
        )
        sessions[stage_id] = session_id
    # A recovered/adopted session rides the result too (as above).
    sessions.setdefault(stage_id, session_id)
    if adopted:
        # A dead run's command may STILL be executing in this session (the
        # state copy died with the run): kill any running shell best-effort
        # so this run's command starts clean — a no-op when nothing runs.
        try:
            client.kill_running_session_shells(session_id)
        except Exception:  # noqa: BLE001 — best effort; the command below runs
            pass
    # Crash recovery: this run's command may already exist — the intent
    # marker carries the current run_id + the shell message id (the session
    # may be the state's own (a later round) or the one just recovered). The
    # client GETs the message FIRST: it recovers the recorded command's
    # result when the message exists (running -> poll; exited/killed -> read
    # back) and only POSTs when it does not (the POST never landed).
    message_id: str | None = None
    recovered = False
    if run_id and tracked.get("run_id") == run_id and tracked.get("message_id"):
        message_id = str(tracked["message_id"])
        recovered = True
    elif run_id:
        message_id = f"msg_shell_{uuid4().hex}"
        # The intent is written BEFORE the POST: a crash in between leaves
        # the marker, and the re-run recovers (GET-first) instead of running
        # the command twice.
        _track_session(
            services,
            thread_id,
            stage_id,
            session_id,
            role,
            run_id=run_id,
            message_id=message_id,
        )
    if not run_id:
        # Track BEFORE the command runs (no intent marker without a run): the
        # link shows while CI/deploy is in flight, and a cancelled run's
        # session stays interruptible.
        _track_session(services, thread_id, stage_id, session_id, role)
    if not recovered:
        # A FRESH command start consumes the thread's stale halt marker — the
        # same lifecycle the agent stages get from their fresh-send clear
        # ("continue" after a stop must not immediately re-bail; the stop
        # already landed as its escalation). Recovery KEEPS the marker: a
        # stop/delete that landed during the outage still applies.
        _clear_signal(services, thread_id, stage_id)
    # The halt watchdog: the session shell route BLOCKS on one POST (no
    # client-side poll loop), so the wait loops' halt check cannot run
    # mid-command — this daemon thread polls the thread's marker instead. On
    # a halt it kills the session's running shells (the POST unwinds with a
    # killed result) and the stage re-raises AFTER the command unwinds, so
    # Stop/Delete ends a verify/deploy stage at once (the same "stopped"
    # escalation / quiet end the agent waits produce) regardless of how the
    # runtime schedules the follow-up run. The command's own result never
    # masks the halt; a client-side failure still propagates unchanged.
    halt_error: list[Exception] = []
    stop_watch = threading.Event()

    def _watch_halt() -> None:
        while not stop_watch.wait(_HALT_WATCH_INTERVAL):
            try:
                _check_halt(services, thread_id)
            except Exception as exc:  # noqa: BLE001 — recorded; raised below
                halt_error.append(exc)
                try:
                    client.kill_running_session_shells(session_id)
                except Exception:  # noqa: BLE001 — best effort; the POST unwinds
                    pass
                return

    watchdog = threading.Thread(
        target=_watch_halt, daemon=True, name=f"halt-watch-{stage_id}"
    )
    watchdog.start()
    try:
        exit_code, output = client.run_session_shell_command(
            session_id, command, cwd=cwd, timeout=timeout, message_id=message_id
        )
    finally:
        stop_watch.set()
        watchdog.join(timeout=2.0)  # best effort — the thread is a daemon
    if halt_error:
        raise halt_error[0]
    if run_id:
        # The result is in hand: clear the intent marker — a later round of
        # the SAME run must run its own command, not recover this one.
        _track_session(services, thread_id, stage_id, session_id, role)
    return exit_code, output, {"sessions": sessions}


def _session_directory_matches(client: Any, session_id: str, cwd: str | None) -> bool:
    """True when the existing session's working directory is ``cwd`` (the
    session-scoped shell route runs the command there — a resumed session
    pointing elsewhere would silently run in the wrong directory).

    Unset ``cwd`` always matches. Transient API errors count as a match
    (never churn on a flaky server); a 404 means the session is gone, so
    recreate it; a session whose location the server doesn't report also
    matches (older servers)."""
    if not cwd:
        return True
    try:
        sess = client.get_session(session_id)
    except OpenCodeError as exc:
        return exc.status != 404
    except Exception:  # noqa: BLE001 — be conservative on unknown failures
        return True
    directory = str((sess.get("location") or {}).get("directory") or "")
    if not directory:
        return True

    def _norm(path: str) -> str:
        return path.replace("\\", "/").rstrip("/").lower()

    return _norm(directory) == _norm(cwd)


def _session_model_matches(client: Any, session_id: str, model: Any) -> bool:
    """True when the existing session's pinned model equals the resolved model.

    ``model`` unset (server default) always matches — there is nothing to
    reconcile. Transient API errors count as a match (never churn on a flaky
    server); a 404 means the session is gone, so recreate it.
    """
    want = parse_model_ref(model) if model else None
    if want is None:
        return True
    try:
        sess = client.get_session(session_id)
    except OpenCodeError as exc:
        return exc.status != 404
    except Exception:  # noqa: BLE001 — be conservative on unknown failures
        return True
    cur = sess.get("model") or {}
    return (
        str(cur.get("providerID") or "") == str(want.get("providerID") or "")
        and str(cur.get("id") or "") == str(want.get("id") or "")
    )


def run_parallel(
    prompts: list[tuple[str, Callable[[], tuple[str, dict, dict]]]],
) -> list[tuple[str, dict, dict]]:
    """Run ``(session_key, fn)`` pairs concurrently (parallel reviewers)."""
    if len(prompts) == 1:
        return [prompts[0][1]()]
    with ThreadPoolExecutor(max_workers=len(prompts)) as executor:
        futures = [executor.submit(fn) for _, fn in prompts]
        return [future.result() for future in futures]


# -- error wrapping -------------------------------------------------------------------


# The OPENCODE-class failures: the OpenCode server/session/agent runtime is
# the broken component — an escalated retry of one creates a NEW agent
# session (the old one may be wedged). Everything else retries in the old
# session.
_OPENCODE_ERRORS = (OpenCodeError, OpenCodeTimeout, AgentSignalTimeout, AgentReportedError)


def _error_class(exc: BaseException) -> str:
    """The escalation context's ``error_class`` — what kind of failure a hard
    failure was (the retry policy reads it):

    - ``"opencode"``: an OpenCode server/session/agent-runtime failure —
      the retry creates a NEW agent session;
    - ``"github"``: a GitHub API failure (the merge node's ops — the retry
      retries the op via the merge node's own idempotency);
    - ``"other"``: everything else (business logic — e.g. the artifact guard,
      a provisioning publish failure — the old session retries with the
      error as feedback).

    An exception may tag itself (a class attribute ``error_class``); the tag
    wins."""
    explicit = getattr(exc, "error_class", None)
    if explicit in ("opencode", "github", "other"):
        return str(explicit)
    if isinstance(exc, _OPENCODE_ERRORS):
        return "opencode"
    if isinstance(exc, GitHubApiError):
        return "github"
    return "other"


def interrupt_all_sessions(
    services: Any, state: PipelineState, thread_id: str | None = None
) -> None:
    """Best-effort interrupt of EVERY OpenCode session this issue owns.

    Cancelling the Aegra run kills the waiting coroutine, not the agent: the
    sessions keep generating (and may keep editing files). A stop must stop
    the work, so EVERY session the issue has — every stage's, across every
    round — gets an interrupt. Shell stages (verify/deploy) run their command
    in a session too: the interrupt pass also KILLS the session's running
    shell commands (``kill_running_session_shells``) — OpenCode's interrupt
    stops agent runs but not a session shell's process (verified against
    v2.5.0), so without the kill a stopped deploy's command would run to
    completion.

    Called by the stop bails (``work_node``: "force stop any opencode agent")
    and the escalation's cancel/restart branches (the agents must stop before
    the worktree goes / is reset). Idempotent: interrupting an idle or
    already-stopped session is a no-op.

    Candidates come from BOTH ``state.sessions`` and the store-side tracking
    (``pipeline/sessions/<thread_id>``): a run cancelled mid-stage never
    committed its session id to state, so the store copy is what makes that
    orphan interruptible (the orphan-stop bug).

    Known limitation: in-flight pipeline network git ops (fetch/push — bare
    shells, seconds long) are not session shells; they complete server-side
    when the run is cancelled (the halt marker + run cancel end the pipeline
    side). The verify/deploy CI shells ARE killable (the session-shell
    watchdog + the kill pass below)."""
    if services is None:
        return
    registry = getattr(services, "registry", None)
    roles = list(getattr(registry, "keys", lambda: [])() or ["dev"])

    candidates: list[str] = []
    for key, session_id in (state.get("sessions") or {}).items():
        if session_id and session_id not in candidates:
            candidates.append(session_id)

    store = getattr(services, "store", None)
    ns = getattr(services, "sessions_ns", None)
    if store is not None and ns is not None and thread_id:
        try:
            for item in store.search(tuple(ns) + (str(thread_id),), limit=50):
                value = item.value or {}
                session_id = value.get("session") if isinstance(value, dict) else None
                if session_id and session_id not in candidates:
                    candidates.append(session_id)
        except Exception:  # noqa: BLE001 — best effort; state copy still applies
            pass

    # A session id lives on exactly one server — try each role until one
    # answers (404 elsewhere, best-effort failures alike).
    for session_id in candidates:
        for role in roles:
            try:
                client = services.client_for(role)
                client.interrupt_session(session_id)
            except Exception:  # noqa: BLE001 — best effort; the stop still escalates
                continue
            # The session lives on THIS server: kill any RUNNING shell command
            # of it too — the interrupt alone cannot stop a session shell
            # (verified against v2.5.0), so a stopped shell stage's CI/deploy
            # command would otherwise run to completion.
            try:
                client.kill_running_session_shells(session_id)
            except Exception:  # noqa: BLE001 — best effort; the interrupt landed
                pass
            break


def work_node(
    stage_id: str,
    fn: Callable[[PipelineState, dict], dict],
    services: Any = None,
    *,
    kind: str | None = None,
) -> RunnableLambda:
    """Wrap a work-node body: hard failures become escalation state.

    A crashed agent (API error, timeout, missing config) must not kill the
    run — it lands at the escalation decision point with the triggering node
    recorded, so "continue" retries exactly that node. A late ``report_error``
    keeps its CALLING stage as that source even when a later node consumes the
    thread-level marker.

    A RERUN archives the stage's CURRENT output first (``kind`` names its
    output fields): the old output collapses into ``stage_history`` and the
    live field clears, so the node card minimizes it the moment the rerun is
    in flight — not when the new output lands. (A gate reject ALSO archives
    the target up front, so the collapse is committed before the target even
    starts; this is the catch-all for the other rerun paths.)

    On SUCCESS an agent stage's full output also lands in the store as a
    per-run side item (``<stage_id>#<run>``), so a superseded run stays
    viewable from ``stage_history`` (whose entries carry their ``run``
    number); shell stages write their own raw-output item in the body.

    A STOP request (``state.stop_request == stage_id``, set by the dashboard's
    stop button on the follow-up run it starts after cancelling the running
    one) bails before any work: EVERY session the issue owns is interrupted
    (force stop any opencode agent) and the node escalates with reason
    "stopped" — the same decision point, so the human gets continue (fresh
    budget) / restart / cancel as always. A flag naming a DIFFERENT stage (a
    stop that raced past its node) is cleared so it can never fire on an
    unrelated later run.

    The dashboard's stop button ALSO writes the thread's halt marker
    (``events_ns/<thread> -> halt``), which the agent stages' wait loops read
    on every store-check iteration: a node blocked mid-wait bails through the
    SAME "stopped" dict below (the event bus's poke wakes it in milliseconds;
    the fallback cadence covers a lost poke). The entry bail publishes a poke
    too (best effort) so a concurrently-blocked original node wakes at once.

    A PLATFORM-KILL marker (``state.platform_kill``, written by the queue
    worker's watchdog when Aegra's job-timeout cap killed the run mid-node)
    naming THIS stage bails the same way — but WITHOUT re-prompting the agent
    (the platform cut the work short; re-running it would just hit the cap
    again): the node returns the escalation dict, and the decision point's
    continue/restart branches clear the marker so the retry executes for real.
    """
    archive_fields, clear_fields = stage_output_fields(kind) if kind else ((), ())

    def node(state: PipelineState, config: dict) -> dict:
        if state.get("stop_request") == stage_id:
            thread_id = (config or {}).get("configurable", {}).get("thread_id")
            # A stop stops the WORK: every session the issue owns is
            # interrupted (force stop any opencode agent — not just this
            # stage's), their running shells killed.
            interrupt_all_sessions(services, state, thread_id)
            # Variant E: wake any node blocked on this thread's halt marker
            # (the follow-up run's entry is where a stop lands when the
            # original node hasn't seen the marker yet).
            _publish_halt_poke(services, thread_id)
            error = "stopped by user"
            return {
                "stage_error": {"node": stage_id, "error": error},
                "escalation": {"node": stage_id, "reason": "stopped", "error": error},
                "status": "escalated",
                "stop_request": None,
                "timeline": [
                    timeline_event(stage_id, {"status": "escalated", "error": error})
                ],
            }
        # Platform-kill recovery (the watchdog's marker): Aegra's job-timeout
        # cap killed the run mid-node — an EXTERNAL teardown, so none of the
        # handlers below ran and the pipeline's own error paths never saw it.
        # The watchdog wrote the marker and started a recovery run; THIS
        # re-execution of the pending task hands the thread straight to the
        # escalation decision point instead of re-prompting an agent for work
        # the platform already cut short (re-running it would just hit the cap
        # again). The dict is deliberately the SAME shape the stop path
        # returns: the router carries it to the decision node identically —
        # one decision point for both stop paths. The decision's continue /
        # restart branches clear the marker (the retry then runs for real);
        # a marker naming a DIFFERENT stage never fires here (node-keyed).
        kill = state.get("platform_kill") or {}
        if kill.get("node") == stage_id:
            thread_id = (config or {}).get("configurable", {}).get("thread_id")
            # The killed run's agent may still be generating (the platform
            # killed the RUN, not the session) — the stop-path treatment
            # (the SAME all-sessions interrupt the stop bails use), best
            # effort by contract.
            interrupt_all_sessions(services, state, thread_id)
            context = state.get("escalation") or {}
            error = context.get("error") or (
                "platform job timeout — the run exceeded the deployment's "
                "job-timeout cap (BG_JOB_TIMEOUT_SECS)"
            )
            return {
                "stage_error": {"node": stage_id, "error": error},
                "escalation": {
                    "node": stage_id,
                    "reason": context.get("reason") or "stage_error",
                    "error": error,
                },
                "status": "escalated",
                "timeline": [
                    timeline_event(stage_id, {"status": "escalated", "error": tail(error, 300)})
                ],
            }
        # A rerun supersedes the current output: archive it NOW (the node card
        # minimizes it while the new run is in flight). The body still runs on
        # the full original state; the fresh result overwrites the cleared
        # fields when it returns.
        archived = _archive_stage_output(state, stage_id, archive_fields, clear_fields)
        try:
            result = fn(state, config) or {}
        except Exception as exc:  # noqa: BLE001 - any failure escalates, not crashes
            if isinstance(exc, ThreadDeleted):
                # The thread (and its checkpoint) is GONE — the dashboard
                # deleted the issue while this node waited. An escalation
                # would have no audience and continuing would git against a
                # deleted worktree: re-raise — the run ends here. The ONLY
                # failure in the pipeline that does not become a decision
                # point (there is no thread left to decide on).
                raise
            if isinstance(exc, StageStopped):
                # The user stopped the thread WHILE this node waited for the
                # report (the halt marker landed mid-wait): interrupt EVERY
                # session the issue owns (the agents may still be generating)
                # and bail with the SAME "stopped" dict the entry check
                # returns — both paths converge on one decision point.
                thread_id = (config or {}).get("configurable", {}).get("thread_id")
                interrupt_all_sessions(services, state, thread_id)
                error = "stopped by user"
                return {
                    "stage_error": {"node": stage_id, "error": error},
                    "escalation": {
                        "node": stage_id,
                        "reason": "stopped",
                        "error": error,
                    },
                    "status": "escalated",
                    "stop_request": None,
                    "timeline": [
                        timeline_event(stage_id, {"status": "escalated", "error": error})
                    ],
                }
            reported_from = None
            if isinstance(exc, AgentReportedError):
                # The agent reported a failure through the pipeline MCP
                # server: its message IS the error (it rides into the retry
                # feedback via the escalation context), its kind tags it. A
                # late marker carries the CALLING stage's identity, so the
                # escalation starts there even though this later node consumed
                # the marker; legacy/unstamped identities fall back to the
                # executing node.
                error = exc.message
                reported_from = exc.source_stage_id
            else:
                error = f"{type(exc).__name__}: {exc}"
            source_node = reported_from or stage_id
            escalation: dict = {"node": source_node, "reason": "stage_error", "error": error}
            if isinstance(exc, AgentReportedError):
                escalation["error_kind"] = exc.kind
            # The failure's class (opencode / github / other) — the
            # escalation's "continue" policy reads it: an OPENCODE-class
            # failure retries in a NEW agent session; the others keep the
            # old one. The retry is UNIFORM either way: the whole node
            # re-runs with the error as feedback (there are no per-failure
            # resume paths — the agents own the git ops).
            escalation["error_class"] = _error_class(exc)
            event_delta: dict = {
                "status": "escalated",
                "error": tail(error, 300),
            }
            if reported_from and reported_from != stage_id:
                # Keep the event on the executing node (that is where the run
                # was when it bailed) while preserving the report's origin in
                # the checkpointed audit trail.
                event_delta["reported_from"] = reported_from
            return {
                "stage_error": {"node": source_node, "error": error},
                "escalation": escalation,
                "status": "escalated",
                "stop_request": None,
                "timeline": [timeline_event(stage_id, event_delta)],
                # The rerun failed: keep the superseded output archived rather
                # than resurrecting it as the live output.
                **archived,
            }
        # Clear any stale error from a previous failed attempt of this node,
        # and any stop flag that raced past its target stage.
        result.setdefault("stage_error", None)
        result.setdefault("stop_request", None)
        # Agent stages: persist THIS run's full output as a per-run store side
        # item (``<stage_id>#<run>``) — the choke point for every non-shell
        # work kind; shell bodies write their own raw-output item instead.
        # Best-effort by contract.
        if archive_fields and kind not in _SHELL_OUTPUT_KINDS:
            _store_run_output(services, config, stage_id, archive_fields, state, result)
        # The archived (superseded) output stays archived; this run's fresh
        # output wins on the fields it produced.
        return {**archived, **result}

    return RunnableLambda(node)