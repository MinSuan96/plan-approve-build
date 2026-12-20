"""Per-node execution timing: every attempt's start/finish, per stage.

Issue #35's data backbone. The compiler wraps EVERY compiled node (the stage
nodes plus the internal ``merge`` / ``done`` / ``escalated`` ones) with
:func:`with_timing` — the ONE choke point that sees every node entry/exit
across all start paths (dispatcher, Start-now, escalation restart, crash
recovery), retry loops, and gate interrupts, instead of editing each node
implementation.

What it records (into ``state.node_runs`` / ``state.started_at`` /
``state.config_name``):

- on ENTRY: the attempt's ``{run, started_at}`` — appended when the stage's
  last entry is closed, REUSED when the last entry is still open (a gate
  resume or a crash re-run re-executes the node body from the top, but it is
  the SAME attempt) or when the store marker names a newer uncommitted run
  (the interrupted/crashed attempt's marker — its ``started_at`` is the true
  first start, so the human wait / outage time is part of the attempt).
  ``state.started_at`` / ``state.config_name`` are set on the first run.
- on NORMAL RETURN: the entry is closed (``completed_at``, ``duration_s``,
  ``status`` from the returned delta, ``model`` from the returned
  ``stage_models[stage_id]`` when present) and the live marker deleted.
- on ``GraphInterrupt`` (gate / escalation waiting for a human) or ANY
  other raise: the node's updates never commit, so the entry stays open and
  the marker stays — the resume / recovery re-run reuses it.

The live start marker goes to the STORE, not just the checkpointed state:
graph state only commits when a node RETURNS (the established fact the
session tracking documents), so the dashboard can still show "started 2m
ago" on a node that is RUNNING right now via ``pipeline/nodes/<thread_id>``
-> ``<stage_id>`` = ``{run, started_at}``. Best-effort by contract, exactly
like ``_track_session`` — a store failure never breaks a run.
"""

from __future__ import annotations

import inspect
import logging
from datetime import datetime, timezone
from typing import Any, Callable

from langchain_core.runnables import RunnableLambda

from plan_approve_build.state import PipelineState

log = logging.getLogger("plan_approve_build.nodes.timing")

# Per-stage entry cap for ``node_runs`` (mirrors stage_history's HISTORY_KEEP:
# entries carry their own run numbers, so keeping the newest N is display-safe
# — the "Previous runs" join simply misses the capped-out attempts).
NODE_RUNS_KEEP = 6


def _utcnow() -> str:
    """The shared timestamp format (timeline events use the same one)."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _duration_s(started_at: Any, completed_at: str) -> float | None:
    """Whole seconds between two ISO-8601 timestamps (None when either is
    unparseable — a bad marker never fails the stage)."""
    try:
        start = datetime.fromisoformat(str(started_at))
        end = datetime.fromisoformat(completed_at)
    except (TypeError, ValueError):
        return None
    if start.tzinfo is None or end.tzinfo is None:
        return None
    return max(0.0, round((end - start).total_seconds(), 1))


def _wants_config(fn: Any) -> bool:
    """Whether the wrapped callable takes a second (config) argument — the
    node factories hand back both ``RunnableLambda``s (whose ``.func`` is the
    original callable) and bare functions, with arities of one or two."""
    target = getattr(fn, "func", fn)
    try:
        params = inspect.signature(target).parameters.values()
    except (TypeError, ValueError):  # pragma: no cover - exotic callables
        return True
    positional = [
        p for p in params if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
    ]
    return len(positional) >= 2


# -- the live store marker (best-effort, same discipline as _track_session) --


def _write_marker(
    services: Any, thread_id: str | None, stage_id: str, run: int, started_at: str
) -> None:
    store = getattr(services, "store", None)
    ns = getattr(services, "nodes_ns", None)
    if store is None or ns is None or not thread_id:
        return
    try:
        store.put(tuple(ns) + (str(thread_id),), stage_id, {"run": run, "started_at": started_at})
    except Exception:  # noqa: BLE001 - best effort
        pass


def _read_marker(services: Any, thread_id: str | None, stage_id: str) -> dict | None:
    store = getattr(services, "store", None)
    ns = getattr(services, "nodes_ns", None)
    if store is None or ns is None or not thread_id:
        return None
    try:
        item = store.get(tuple(ns) + (str(thread_id),), stage_id)
        value = getattr(item, "value", None)
        return value if isinstance(value, dict) else None
    except Exception:  # noqa: BLE001 - best effort
        return None


def _delete_marker(services: Any, thread_id: str | None, stage_id: str) -> None:
    store = getattr(services, "store", None)
    ns = getattr(services, "nodes_ns", None)
    if store is None or ns is None or not thread_id:
        return
    try:
        store.delete(tuple(ns) + (str(thread_id),), stage_id)
    except Exception:  # noqa: BLE001 - best effort
        pass


# -- the wrapper ----------------------------------------------------------------


def with_timing(
    stage_id: str,
    fn: Callable[..., Any],
    *,
    config_name: str | None = None,
    services: Any = None,
) -> RunnableLambda:
    """Wrap a compiled node so its attempts land in ``state.node_runs``.

    ``stage_id`` is the node id (the stage's id, or a compiler-internal
    ``merge`` / ``done`` / ``escalated``); ``config_name`` is the resolved
    pipeline config's name (recorded once, at the first run); ``services``
    carries the store + ``nodes_ns`` for the live marker (None in tests —
    the marker is then skipped and the checkpointed record is the only one).
    """
    wants_config = _wants_config(fn)
    # The factories hand back RunnableLambdas (invoke, not __call__, in this
    # langchain_core) or bare functions (escalation's decision node) — call
    # each by its own protocol.
    is_runnable = isinstance(fn, RunnableLambda)

    def timed(state: PipelineState, config: dict | None = None) -> dict:
        thread_id = ((config or {}).get("configurable") or {}).get("thread_id")
        now = _utcnow()

        # The stage's committed attempt log (copied — the node bodies never
        # see this field, and the update below is last-write-wins like every
        # other plain state dict; the pipeline is linear, one node at a time).
        node_runs: dict[str, list] = {
            key: list(value)
            for key, value in (state.get("node_runs") or {}).items()
            if isinstance(value, list)
        }
        entries = node_runs.get(stage_id) or []
        last_run = 0
        for entry in entries:
            if isinstance(entry, dict) and isinstance(entry.get("run"), int):
                last_run = max(last_run, entry["run"])

        # Which attempt is this? Three cases:
        # - the last committed entry is still OPEN: a gate resume / crash
        #   re-run of the SAME attempt — reuse it (its started_at stands);
        # - the store marker names a NEWER run than anything committed: the
        #   interrupted/crashed attempt (its updates never committed) —
        #   reuse the marker's run + started_at (the true first start);
        # - otherwise: a NEW attempt — append. The run number continues from
        #   the newest committed run, seeded from ``attempts`` so legacy
        #   threads (checkpointed before node_runs existed) keep joining
        #   with their stage_history run numbers.
        entry: dict | None = None
        append = False
        if entries and isinstance(entries[-1], dict) and not entries[-1].get("completed_at"):
            entry = entries[-1]
        else:
            marker = _read_marker(services, thread_id, stage_id)
            if (
                isinstance(marker, dict)
                and isinstance(marker.get("run"), int)
                and marker["run"] > last_run
            ):
                entry = {
                    "run": marker["run"],
                    "started_at": marker.get("started_at") or now,
                }
                append = True
            else:
                attempts = (state.get("attempts") or {}).get(stage_id, 0)
                entry = {
                    "run": max(last_run, attempts if isinstance(attempts, int) else 0) + 1,
                    "started_at": now,
                }
                append = True

        updates: dict[str, Any] = {}
        if state.get("started_at") is None:
            updates["started_at"] = now
            if config_name is not None and state.get("config_name") is None:
                updates["config_name"] = config_name

        # The live marker: the dashboard's "started X ago" for a node that is
        # RUNNING right now (the state copy only commits on return).
        _write_marker(services, thread_id, stage_id, entry["run"], entry["started_at"])

        # On GraphInterrupt (gate / escalation waiting for a human) or any
        # other raise, NOTHING commits and the marker stays — the entry is
        # open until the resume / recovery re-run reuses it and returns.
        if is_runnable:
            result = fn.invoke(state, config) if wants_config else fn.invoke(state)
        else:
            result = fn(state, config) if wants_config else fn(state)
        if not isinstance(result, dict):  # pragma: no cover - defensive
            result = {}

        # Normal return: close the attempt's entry.
        completed = _utcnow()
        entry["completed_at"] = completed
        duration = _duration_s(entry.get("started_at"), completed)
        if duration is not None:
            entry["duration_s"] = duration
        status = result.get("status")
        if isinstance(status, str) and status:
            entry["status"] = status
        models = result.get("stage_models")
        record = models.get(stage_id) if isinstance(models, dict) else None
        if isinstance(record, dict) and isinstance(record.get("model"), str):
            entry["model"] = record["model"]
        if append:
            entries.append(entry)
            del entries[:-NODE_RUNS_KEEP]  # keep the newest NODE_RUNS_KEEP
        node_runs[stage_id] = entries
        updates["node_runs"] = node_runs
        _delete_marker(services, thread_id, stage_id)
        return {**result, **updates}

    return RunnableLambda(timed)
