"""Queue worker — the dispatcher that starts queued issues and resumes
decisions made on paused ones.

Pressing Start on a thread page does NOT run the pipeline directly: it
flips the thread's status ``draft -> queued`` and drops one store item
(``pipeline/queue/<thread_id>`` -> ``{"enqueued_at": <ISO-8601>}``). This
worker polls Aegra and starts queued issues — in queue ORDER (manual
order first, then oldest) — whenever a concurrency slot is free, with
the same run the Start button used to create (``POST /threads/<id>/runs``
with ``assistant_id: "pipeline"`` and ``input: {"status": "planning"}``).
A gate/escalation decision made on a paused thread usually takes the same
path: the dashboard re-queues the thread AT THE TOP (a DECISION item carrying
the decision's ``resume`` payload) and the worker RESUMES it (``command:
{"resume": ...}``) when a slot frees — the thread released its slot the
moment it paused, so a human decision never blocks the queue. Two decisions
are the exceptions the dashboard resumes IMMEDIATELY: PR-gate merge
decisions (approve / skip and the legacy merge aliases), because merging a
PR must never wait in the queue, and gate-escalate decisions, because their
resume carries no agent compute at all — it only lands the thread at the
escalation decision point. Queued DECISION items remain supported for every
other decision and for items registered under the old contract.

Queue contract:

- **Ordering**: items sort by an optional integer ``order`` FIRST (the
  queue page's ↑/↓ reorder materializes the displayed order as 1..N; a
  decision re-queued at the top carries ``order: 0``) — integer-valued
  floats are ranks too (JSON has a single Number type: a raw-written
  ``2.0`` arrives as float 2.0 here but as the integer 2 in the
  dashboard's JS, which ranks it), then FIFO by ``enqueued_at`` (the
  moment Start was pressed) among the items without one. Ties anywhere
  break by ``enqueued_at`` then thread id. The rule is identical in all
  three comparators: this file's ``_queue_sort_key``,
  ``dashboard/lib/queue.ts::compareQueueOrder``, and the ``/api/queue``
  snapshot.
- **Two item kinds**: a PLAIN item (``{"enqueued_at": iso}``) starts a
  ``queued`` thread's fresh run; a DECISION item additionally carries
  ``"resume": {...}`` — the decision (minus the model, which the
  dashboard applies to the pin first). The dispatcher resumes a decision
  item's thread ONLY while it still sits at a decision point
  (``awaiting_gate`` / ``escalated`` — ``RESUMABLE_STATUSES``); a thread
  resumed elsewhere, moved on, or terminal prunes the item (the
  dispatcher never double-resumes). Terminal escalation decisions
  (cancel / done), PR-gate merge decisions, and gate-escalate decisions
  never queue — the dashboard runs them immediately. Other decisions still
  use DECISION items; legacy items (including ``escalate`` decisions
  registered under the old contract) keep this dispatcher's existing
  status/kind guards.
- **Slots**: only ``planning`` / ``running`` hold one
  (``SLOT_STATUSES``) — a human-waiting thread (``awaiting_gate`` /
  ``escalated``) consumes zero compute while a human decides, so it
  RELEASES its slot and the queue keeps flowing. A thread whose run is
  BUSY while its status hasn't caught up yet (a decision resume whose
  first checkpoint is still on its way) counts too — the run IS the
  work, and the tick window must never over-start. ``done`` /
  ``cancelled`` free theirs; ``queued`` / ``draft`` issues hold nothing;
  ``error`` threads don't either (their run is dead — the queue keeps
  moving, and a crashed issue is restartable by hand).
- **Concurrency** is read from the store every tick
  (``pipeline/meta`` key ``queue_concurrency`` -> ``{"concurrency": n}``;
  missing/malformed -> 1; clamped to >= 1), so raising it starts more on
  the next tick and lowering it just pauses starts.
- **Pause** is re-read every tick too (``pipeline/meta`` key
  ``queue_paused`` -> ``{"paused": true}``; missing/malformed -> not
  paused): while paused the worker dispatches NOTHING — queued items stay
  put (no prunes either) and running issues are unaffected. The queue
  page's "Stop queue" / "Start queue" writes the flag.
- **Stateless**: everything is re-derived from the store + Aegra each
  tick — a restart mid-queue drains in start order, and an issue is never
  started twice (the pre-start state check + Aegra's per-thread run mutex
  — 409 on concurrent run creation — make a raced start a prune, not a
  failure).
- **Draft index**: ``pipeline/drafts/<thread_id>`` (``{"draft_since": iso}``)
  is a DERIVED cache of the draft threads, so the dashboard's exhaustive
  "Not in queue" list needs no full-thread fan-out. Writers keep it current
  at the transitions (create / start / stop / delete / demote); the reconcile
  pass (``_reconcile_drafts``, housekeeping — runs every tick regardless of
  pause) prunes items that disagree with the checkpoint (deleted thread, or
  no longer ``draft``). The thread state stays the source of truth.
- **Thread mirror**: ``pipeline/threads/<thread_id>`` is a DERIVED index of
  the per-thread display fields the dashboard's issues list reads (title /
  issue head / repo / status / round / interrupts), so listing EVERY issue
  costs ONE store search instead of a state read per thread — Aegra serves
  state reads at a bounded, serialized throughput, and the fan-out over the
  whole thread list is what made the cold ``/api/issues`` take seconds. The
  reconcile pass (``_reconcile_thread_mirrors``, housekeeping — every tick,
  regardless of pause) converges it to the checkpoint state: a thread is
  re-read when its mirror is missing, when the thread row moved (the search
  ``updated_at`` differs), or while its run is busy (intermediate checkpoint
  writes do NOT bump ``updated_at``); everything else is re-read once the
  mirror ages past ``MIRROR_SWEEP_SECS`` (the backstop for writes that touch
  neither). Writers upsert their own items synchronously at the transitions
  (create / enqueue / demote / delete); the thread state stays the source of
  truth.
- **Platform-kill watchdog**: runs that died from OUTSIDE the graph leave
  threads ZOMBIE — the thread row ``error``, the state still claiming an
  in-flight stage. The watchdog (``_escalate_killed_runs``, housekeeping —
  runs every tick regardless of pause) repairs BOTH shapes: the PENDING-TASK
  kill zombie (issue 13 — the job-timeout cap or the lease reaper killed the
  run, the pending task survived) gets the escalation write + a command-form
  recovery run re-executing the node; the NEXT-LESS lost-resume zombie
  (issue 36 — a resume crashed mid-write-application, CONSUMING the
  escalation interrupt without applying its writes: ``next`` empty, no
  interrupt, nothing can decide the thread) gets the operator's manual
  surgery automated (a state write through the lost node's router —
  ``as_node`` — + a checkpoint-only resume run landing on the decision
  node's real interrupt). Platform-origin error texts (reaper / job
  timeout) are tagged honestly on the card, the raw text riding along.
  Restart hygiene: quiesce in-flight runs BEFORE ``docker compose up
  --build`` — an orphaned run burns the reaper's retry budget fast
  (docs/report/2026-12-21-issue-36-bricked-thread.md).
- **Zombie runs**: a cancel path that writes a terminal status over a paused
  run leaves the run frozen at ``interrupted`` forever — the thread sits in
  Aegra's busy/interrupted candidate sets and EVERY state-fetch pass keeps
  paying for it (the slot count, ``/api/queue``'s active section, the
  attention list). The sweep (``_finalize_zombie_runs``, housekeeping — runs
  every tick regardless of pause) deletes such threads (terminal status +
  frozen run + stale timestamp) together with their directly-keyed store
  items.

Store namespaces are fully user-scoped here (``("users", <user_id>, …)``):
the HTTP API auto-scoping the dashboard relies on doesn't apply to direct
calls — the same prefix ``graph.py:user_scoped`` applies for factory
reads/writes.

Run it (compose service or locally)::

    uv run python -m plan_approve_build.queue_worker

Env: ``AEGRA_URL`` (default ``http://localhost:2026``),
``QUEUE_POLL_INTERVAL`` seconds (default 5), ``QUEUE_USER_ID`` (default
``anonymous`` — Aegra's no-auth mode shares that user).
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
from datetime import datetime, timezone
from typing import Any

import httpx

from plan_approve_build.graph import DEFAULT_USER, user_scoped
from plan_approve_build.mcp_signals import AGENT_ERROR_KEY, EVENTS_NS
from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.nodes.gate import (
    LEGACY_APPROVE_ALIASES,
    NORMAL_ACTIONS as GATE_NODE_ACTIONS,
    SKIP_ACTION as GATE_SKIP_ACTION,
)

ASSISTANT = "pipeline"

# Relative namespaces (user-scoped via ``user_scoped``): the queue itself
# (one item per queued thread), the DRAFT INDEX (one item per draft thread —
# the dashboard's exhaustive "Not in queue" list, so listing drafts never
# fans out over every thread), the THREAD MIRROR (one item per thread — the
# issues list's display fields, so listing every issue never fans out over
# thread states), and the settings item that carries the concurrency limit.
QUEUE_NS = ("pipeline", "queue")  # key: thread_id -> the item (see below)
# Queue item value: {"enqueued_at": iso, "order"?: int|float, "resume"?: dict,
# "attempts"?: int, "last_error"?: str} — ``order`` is the manual/top rank
# (sorts first; an integer-valued FLOAT is a rank too — JSON has a single
# Number type, so a raw-written 2.0 ranks like the integer 2); ``resume``
# makes it a DECISION item (a paused thread's human decision, dispatched as
# a resume run); ``attempts``/``last_error`` are the poison-pill bookkeeping.
DRAFTS_NS = ("pipeline", "drafts")  # key: thread_id -> {"draft_since": iso}
THREADS_NS = ("pipeline", "threads")  # key: thread_id -> the display mirror
PINS_NS = ("pipeline", "pins")  # key: thread_id -> the pinned config snapshot
META_NS = ("pipeline", "meta")  # keys "queue_concurrency" / "queue_paused"
CONCURRENCY_KEY = "queue_concurrency"
PAUSED_KEY = "queue_paused"

# Pipeline statuses that HOLD a concurrency slot: the issue is actively
# working (its run is computing). The human-waiting states — ``awaiting_gate``
# and ``escalated`` — deliberately do NOT: a paused thread consumes zero
# compute while a human decides, so holding a slot would let one decision
# block the whole queue. The dashboard's in-flight section keeps SHOWING
# them (its display set lives in dashboard/lib/queue.ts); the accounting
# counts only this set. ``error`` threads never hold one (their run is
# dead).
SLOT_STATUSES = frozenset({"planning", "running"})

# Pipeline statuses a queued DECISION item (a ``resume`` payload) may
# resume: the two human decision points. Anything else prunes the item —
# a thread resumed from another tab, moved on, or terminal has nothing
# left to resume (the dispatcher never double-resumes).
RESUMABLE_STATUSES = frozenset({"awaiting_gate", "escalated"})

# The resume actions each pending interrupt KIND accepts — the nodes' OWN
# decision sets (gate.py: the normal actions + "skip" + the legacy ship-gate
# merge aliases; escalation.py: its retry actions). ``_dispatch`` checks a
# DECISION item's action against the thread's CURRENT interrupt kind before
# resuming, because while the item sat in the queue another actor can SWAP
# the interrupt: the agent-error pass (``_escalate_one_reported_error``)
# and the kill watchdog resume a gate-paused thread with
# {action: "escalate"}, moving it from the gate to the escalation decision
# point without any knowledge of the queued item. Replaying the gate
# decision (approve/reject/...) onto the escalation interrupt — or an
# escalation decision onto a gate — raises inside the node: the resume
# CONSUMES the interrupt, the run errors, no decision card remains — the
# thread bricks and BOTH decisions are lost. Queueing widens that race
# window from milliseconds (the old immediate resume) to the whole queue
# wait, so the guard lives here, in the one place that dispatches resumes
# (and it covers any other kind-swapping actor and corrupt payloads). A
# mismatch prunes the item with a loud log: the thread page re-renders the
# CURRENT card and the user decides fresh.
#
# The escalation set deliberately EXCLUDES cancel/done (the node's terminal
# actions): the thread page never queues terminal decisions — they stay
# immediate — so a queued cancel/done means a malformed item, pruned and
# logged rather than executed through the queue (the card still offers both
# immediately).
GATE_DECISION_ACTIONS = frozenset(
    {*GATE_NODE_ACTIONS, GATE_SKIP_ACTION, *LEGACY_APPROVE_ALIASES}
)
ESCALATION_DECISION_ACTIONS = frozenset({"continue", "restart"})


def _pending_interrupt_kind(state: dict) -> str | None:
    """The kind of the thread's CURRENT pending interrupt — a gate's stage
    id (the gate payload's ``kind``) or "escalation". ``None`` when the
    state view carries no interrupt (the visibility race's other side: the
    resume attempt then self-resolves — 400 stranded / 409 conflict /
    success — so the kind guard must NOT prune on it)."""
    interrupts = state.get("interrupts") or []
    if not interrupts:
        return None
    payload = (interrupts[0] or {}).get("value") or {}
    kind = payload.get("kind")
    return kind if isinstance(kind, str) else None

# Pipeline statuses that must NOT count while a thread's run is busy: the
# just-finished shapes (``done`` / ``cancelled`` — a terminal status written
# over a run that is still finalizing), the dead run (``error``), and the
# "not started" shapes (``draft`` / ``queued`` — a run in flight on such a
# thread is the manual-start / double-tick anomaly the 409 prune is designed
# for, so it must not consume a slot). Every other busy thread counts —
# including one whose status hasn't caught up with a decision resume yet
# (``awaiting_gate`` / ``escalated`` mid-resume: the run IS the work, and
# without it the tick window between a resume dispatch and the graph's
# first checkpoint write could over-start).
BUSY_NON_SLOT_STATUSES = frozenset(
    {"done", "cancelled", "error", "draft", "queued"}
)

# Aegra's search cap (one page is enough for live candidates) and the cap
# on how many candidate thread states one tick fetches for the slot count:
# candidates beyond it are counted as active WITHOUT fetching —
# conservative, under- rather than over-starting.
SEARCH_LIMIT = 1000
MAX_ACTIVE_FETCH = 100

# Poison-pill guard: after this many consecutive run-creation failures the
# item is dequeued and the thread demoted to ``draft`` — the thread page's
# Start button becomes the manual retry (pressing it re-enqueues).
MAX_ATTEMPTS = 3

# Agent-error escalation cap: threads with a pending agent-error marker the
# pass acts on per tick (same style as the kill watchdog / zombie sweep —
# the backlog drains over consecutive ticks without starving; acted-on
# threads leave the pending set).
AGENT_ERROR_SCAN_CAP = 50

# Watchdog cap: errored threads the platform-kill pass ACTS on per tick. The
# scan examines every errored thread (a state fetch each — error threads are
# rare, and the search is already capped), but a backlog escalates at most
# this many per pass; the write is idempotent, so the rest follow on
# consecutive ticks WITHOUT starving (acting threads leave the zombie set).
KILL_SCAN_CAP = 50

# Platform-origin run-error texts the watchdog FRAMES HONESTLY instead of
# letting them read like genuine stage failures on the escalation card
# (issue 36, recommendation 3): the lease reaper's terminal retry-budget
# message and the job-timeout kill. The RAW text always rides along inside
# the tagged string (the live kill test's substring contract depends on it).
_REAPER_MAX_RETRIES_ERROR = "Max retries exceeded after repeated worker failures"
_JOB_TIMEOUT_ERROR = "Job exceeded maximum execution time"
# The pending-task path's default error text (no run error text available):
# the job-timeout kill is the shape this path was built for (issue 13).
_DEFAULT_KILL_ERROR = (
    "platform job timeout — the run exceeded the deployment's "
    "job-timeout cap (BG_JOB_TIMEOUT_SECS)"
)
# The next-less path's default: the run died AROUND a stage's writes (a
# crashed resume / write application), not on the job-timeout cap.
_DEFAULT_LOST_ERROR = (
    "platform: the run died without a stage failure — the pipeline "
    "crashed around a stage's updates; the stage never failed on its own"
)

# Zombie-run sweep (the interrupt-side twin of the kill watchdog above):
# threads whose RUN is frozen at "interrupted" while the pipeline state is
# terminal — a cancel path wrote the terminal status over a paused run
# without finalizing it. They sit in the busy/interrupted candidate sets
# forever, inflating EVERY state-fetch pass (/api/queue's active section,
# the slot count, /api/issues' attention extras); under load that queue of
# dead reads is what makes /api/queue take seconds. The sweep DELETES them
# (a closed issue with a dead run has no reason to persist). Same cap style
# as the kill watchdog: the backlog drains over consecutive ticks without
# starving (deleted threads leave the zombie set).
ZOMBIE_SCAN_CAP = 50
ZOMBIE_FINAL_STATUSES = frozenset({"cancelled", "done"})
# A zombie's timestamp is frozen at the moment its terminal status was
# written over the paused run. A FRESH timestamp means a cancel may still be
# in flight (the graph writes the status, then its cleanup runs and the run
# finalizes on its own — a just-finished run briefly reports the same
# thread-status shape) — skip it. ``draft``/``queued`` are never terminal
# HERE: a frozen run over unsent issue content must not be deleted.
ZOMBIE_STALE_SECS = 120.0

# Thread-mirror refresh (the derived display index the issues list reads —
# see the module docstring). State reads per tick are CAPPED so the one-time
# backfill and any backlog drain over consecutive ticks without stalling
# dispatch; a mirror older than the sweep age is re-read regardless of the
# gate (the convergence backstop for writes that touch neither the thread
# row nor a writer's synchronous mirror upsert). The issue text is capped —
# the list only ever displays its first line, and the mirror rides every
# issues poll.
MIRROR_SCAN_CAP = 40
MIRROR_SWEEP_SECS = 300.0
MIRROR_ISSUE_CAP = 2000

log = logging.getLogger("plan_approve_build.queue_worker")


def _timestamp_is_old(value: Any, max_age_secs: float = ZOMBIE_STALE_SECS) -> bool:
    """The zombie guard's "frozen" test: an ISO-8601 timestamp that is
    missing, unparseable, or older than ``max_age_secs``. A thread written
    moments ago reads as fresh (a cancel may still be in flight); a frozen
    zombie's timestamp never moves. Unparseable/missing counts as OLD — the
    status + interrupt guards carry the decision, and a platform format
    change must not strand the sweep forever."""
    if not isinstance(value, str) or not value.strip():
        return True
    try:
        ts = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return True
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - ts).total_seconds() >= max_age_secs


def _platform_error_text(message: str | None, default: str) -> str:
    """Frame the latest run's error text for the escalation card. Platform-
    ORIGIN messages read like genuine stage failures when copied verbatim
    (issue 36): the lease reaper's retry-budget exhaustion ("Max retries
    exceeded...") is a LOST-RUN message — a worker restart orphaned the run
    — and the job-timeout kill is a deployment cap, not the stage's doing.
    Keep the raw text (the truth) but tag what the message really is; a
    genuine stage/graph error passes through UNCHANGED; empty/missing falls
    back to the caller's default text."""
    raw = message.strip() if isinstance(message, str) else ""
    if not raw:
        return default
    if raw.startswith(_REAPER_MAX_RETRIES_ERROR):
        return (
            "platform: run lost during a worker restart — the stage never "
            f'failed on its own ("{raw}")'
        )
    if raw.startswith(_JOB_TIMEOUT_ERROR):
        return f'{_DEFAULT_KILL_ERROR} ("{raw}")'
    return raw


def _lost_zombie_node(state: dict) -> str | None:
    """The node whose router recomputes ``next`` for the next-less zombie
    repair (issue 36) — the ``as_node`` of the recovery state write. Aegra
    applies the values as if THAT node had written them, and its router then
    runs: every work-stage router (and the compiler-internal ``merge`` node)
    checks ``stage_error`` FIRST and routes to ``escalated``, so any work
    node is a safe target. Resolution order:

    1. ``escalation.node`` — the incident's path: written when the
       escalation was created; it SURVIVES a crashed resume (the resume's
       writes were rejected).
    2. ``stage_error.node`` — the defensive sibling (always written together
       with ``escalation`` by the stage/stop/watchdog paths).
    3. the last ``timeline`` event's node, scanning backwards — SKIPPING
       terminal nodes (``escalated``/``done``: a crashed resume's partial
       write lands there) and GATE events (their delta carries a ``"gate"``
       key; a gate router follows the recorded decision instead of
       ``stage_error``, so a gate is never a safe ``as_node``).

    ``None`` when nothing resolves — the caller logs loudly and skips the
    thread (no fabrication; the manual API surgery stays the fallback)."""
    values = state.get("values") or {}
    for key in ("escalation", "stage_error"):
        context = values.get(key)
        if isinstance(context, dict):
            node = context.get("node")
            if isinstance(node, str) and node.strip():
                return node.strip()
    for event in reversed(values.get("timeline") or []):
        if not isinstance(event, dict):
            continue
        node = event.get("node")
        delta = event.get("delta")
        if not isinstance(node, str) or not node.strip():
            continue
        if node in ("escalated", "done"):
            continue  # a terminal node — the crashed resume's last write
        if isinstance(delta, dict) and "gate" in delta:
            continue  # a gate decision — never a safe as_node (see above)
        return node.strip()
    return None


def _queue_sort_key(value: Any, thread_id: str) -> tuple:
    """The dispatch sort key — the mirror of ``compareQueueOrder`` in
    ``dashboard/lib/queue.ts``. Three levels:

    1. items WITH an integer ``order`` (the queue page's manual reorder,
       or a decision re-queued at the top) sort FIRST, by ``order`` —
       integer-valued FLOATS are ranks too (see below);
    2. items WITHOUT one follow — FIFO by ``enqueued_at`` (the moment
       Start was pressed), the original contract;
    3. ties anywhere break by ``enqueued_at`` then thread id: numeric
       thread ids sort numerically ("9" before "10") and anything else
       falls back to the lexicographic id compare. Numeric ids sort
       before non-numeric ones on a tie (the 0/1 discriminator keeps the
       tuple types consistent)."""
    value = value if isinstance(value, dict) else {}
    order = value.get("order")
    if isinstance(order, bool):
        rank: int | None = None
    elif isinstance(order, int):
        rank = order
    elif isinstance(order, float) and order.is_integer():
        # An integer-valued FLOAT is a rank too — JSON has a SINGLE Number
        # type: a raw-written 2.0 arrives here as float 2.0, but the
        # dashboard's JSON.parse collapses it to the integer 2 and RANKS it
        # (``Number.isInteger(2)``). The TS side cannot tell 2.0 from 2 —
        # the type info is lost at parse — so the worker is the side that
        # relaxes, and parity holds across the whole value space: NaN/inf
        # are not integer-valued (``is_integer()`` is False — malformed, and
        # ``int()`` would raise on them); -0.0 ranks as 0, matching JS's
        # ``-0 === 0``; a huge int never reaches ``float()`` (no overflow).
        rank = int(order)
    else:
        rank = None
    head: tuple = (0, rank) if rank is not None else (1, 0)
    enqueued_at = str(value.get("enqueued_at") or "")
    if thread_id.isascii() and thread_id.isdigit():
        return (*head, enqueued_at, 0, int(thread_id), "")
    return (*head, enqueued_at, 1, 0, thread_id)


def _mirror_aged(mirrored_at: Any, cutoff: float) -> bool:
    """The mirror sweep's age test: ``mirrored_at`` missing, unparseable, or
    older than the ``cutoff`` (a UNIX timestamp). A mirror written moments
    ago reads as fresh; an old one is due for the convergence re-read. Same
    tolerance as :func:`_timestamp_is_old`: a platform format change must
    never strand the sweep."""
    if not isinstance(mirrored_at, str) or not mirrored_at.strip():
        return True
    try:
        ts = datetime.fromisoformat(mirrored_at.strip().replace("Z", "+00:00"))
    except ValueError:
        return True
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.timestamp() < cutoff


class QueueWorker:
    """One ``tick()`` = one dispatch pass. Stateless by design: every call
    re-derives the queue, the limit, and the slot count from Aegra, so a
    crash/restart mid-queue is safe (and tests drive ``tick()`` directly).
    """

    def __init__(self, client: httpx.AsyncClient, user_id: str = DEFAULT_USER):
        self.client = client
        self.queue_ns = list(user_scoped(user_id, QUEUE_NS))
        self.drafts_ns = list(user_scoped(user_id, DRAFTS_NS))
        self.threads_ns = list(user_scoped(user_id, THREADS_NS))
        self.pins_ns = list(user_scoped(user_id, PINS_NS))
        self.meta_ns = list(user_scoped(user_id, META_NS))
        # The events namespace (the halt + agent-error markers' home —
        # mcp_signals.EVENTS_NS): the agent-error escalation pass searches
        # it for pending markers (one item per thread that reported late).
        self.events_ns = list(user_scoped(user_id, EVENTS_NS))

    # -- the dispatch pass ----------------------------------------------------

    async def tick(self) -> None:
        # The platform-kill watchdog runs FIRST and REGARDLESS of the pause
        # flag: recovering killed runs is housekeeping, not dispatch — a
        # paused queue must not strand escalated threads. Best-effort: a
        # watchdog fault is logged and the dispatch pass below still runs.
        try:
            await self._escalate_killed_runs()
        except Exception:  # noqa: BLE001 — a watchdog fault can never wedge dispatch
            log.exception("platform-kill watchdog pass failed — retrying next tick")
        # The zombie-run sweep is housekeeping too — the interrupt-side twin
        # of the kill watchdog (a terminal status written over a paused run
        # freezes the thread in the candidate sets forever, inflating every
        # state-fetch pass). Same contract: runs REGARDLESS of pause,
        # best-effort, never wedges dispatch.
        try:
            await self._finalize_zombie_runs()
        except Exception:  # noqa: BLE001 — a sweep fault can never wedge dispatch
            log.exception("zombie-run sweep pass failed — retrying next tick")
        # The agent-error escalation is housekeeping too: a LATE report_error
        # (the stage already reported — its signal can no longer reach a wait)
        # sits as a thread-level marker in the store; this pass brings every
        # paused thread that carries one to the escalation decision point.
        # Same contract: runs REGARDLESS of pause, best-effort per thread,
        # never wedges dispatch.
        try:
            await self._escalate_reported_errors()
        except Exception:  # noqa: BLE001 — a pass fault can never wedge dispatch
            log.exception("agent-error escalation pass failed — retrying next tick")
        # The draft-index reconcile is housekeeping too: it runs REGARDLESS
        # of the pause flag (a paused queue must not accumulate orphan draft
        # items) and never blocks dispatch. Best-effort — a fault is logged
        # and retried next tick.
        try:
            await self._reconcile_drafts()
        except Exception:  # noqa: BLE001 — a reconcile fault can never wedge dispatch
            log.exception("draft reconcile pass failed — retrying next tick")
        # The thread-mirror refresh is housekeeping too: it runs EVERY tick
        # regardless of pause (a paused queue must not freeze the mirror —
        # paused issues are exactly what the issues list shows) and never
        # blocks dispatch.
        try:
            await self._reconcile_thread_mirrors()
        except Exception:  # noqa: BLE001 — a mirror fault can never wedge dispatch
            log.exception("thread-mirror pass failed — retrying next tick")
        # "Stop queue": while paused the DISPATCH pass does nothing at all —
        # items stay put (not even prunes), running issues unaffected.
        if await self._paused():
            return
        items = await self._queue_items()
        if not items:
            return
        concurrency = await self._concurrency()
        active = await self._count_active()
        slots = concurrency - active
        # Queue order: manual ``order`` first (the queue page's ↑/↓ and a
        # decision re-queued at the top), then FIFO by start time (the
        # moment Start was pressed); on a tie, numeric ids sort numerically
        # ("9" before "10") — see _queue_sort_key.
        ordered = sorted(
            items,
            key=lambda i: _queue_sort_key(i.get("value"), str(i.get("key") or "")),
        )
        for position, item in enumerate(ordered, start=1):
            if slots <= 0:
                break
            slots -= await self._dispatch(item, position, active, concurrency)

    async def _dispatch(
        self, item: dict, position: int, active: int, concurrency: int
    ) -> int:
        """Try to start one queued item. Returns 1 when a slot was consumed
        (the run started), 0 otherwise (prune / conflict / failure).

        Two item kinds share the queue: a PLAIN item (a ``queued`` thread —
        the run starts fresh) and a DECISION item (a ``resume`` payload —
        an ``escalated``/``awaiting_gate`` thread whose human decision
        re-entered the queue at the top; the run RESUMES the pending
        interrupt instead of starting a new pipeline). A DECISION item is
        dispatched only while its action still FITS the thread's current
        pending interrupt (the kind guard below): an interrupt swapped
        while the item waited — or a corrupt payload — prunes instead of
        bricking the thread."""
        thread_id = str(item.get("key") or "")
        if not thread_id:
            return 0
        value = item.get("value")
        resume = value.get("resume") if isinstance(value, dict) else None
        state = await self._thread_state(thread_id)
        if state is None:
            # Thread deleted while queued — prune the stale entry.
            await self._delete_item(item)
            log.info("pruned queue item %s — thread no longer exists", thread_id)
            return 0
        status = (state.get("values") or {}).get("status")
        if resume is not None:
            if status not in RESUMABLE_STATUSES:
                # Resumed from another tab, moved on, or terminal — prune;
                # the dispatcher never double-resumes.
                await self._delete_item(item)
                log.info(
                    "pruned queue item %s — status is %r, not a decision point",
                    thread_id,
                    status,
                )
                return 0
            # Kind guard (see GATE_DECISION_ACTIONS): the decision must
            # still FIT the thread's CURRENT pending interrupt. The state
            # fetch above already carries the interrupts — no extra round
            # trip. A mismatch (or a payload whose action is not a string
            # at all) prunes with a loud log; no interrupt in the view is
            # NOT a mismatch — the resume attempt self-resolves it.
            action = resume.get("action") if isinstance(resume, dict) else None
            kind = _pending_interrupt_kind(state)
            allowed = (
                ESCALATION_DECISION_ACTIONS
                if kind == "escalation"
                else GATE_DECISION_ACTIONS
            )
            if not isinstance(action, str) or (
                kind is not None and action not in allowed
            ):
                await self._delete_item(item)
                log.error(
                    "pruned queue item %s — queued decision %r does not fit "
                    "the pending interrupt (kind %r accepts: %s) — the "
                    "thread page re-renders the current card for a fresh "
                    "decision",
                    thread_id,
                    action,
                    kind,
                    ", ".join(sorted(allowed)),
                )
                return 0
            outcome = await self._create_resume_run(thread_id, resume)
        else:
            if status != "queued":
                # Started by hand ("Start now"), already running, or otherwise
                # no longer queued — prune; the dispatcher never double-starts.
                await self._delete_item(item)
                log.info("pruned queue item %s — status is %r, not queued", thread_id, status)
                return 0
            outcome = await self._create_run(thread_id)
        if outcome == "started":
            await self._delete_item(item)
            log.info(
                "dispatched %s (queue position %d; %d active of %d allowed)",
                thread_id,
                position,
                active + 1,
                concurrency,
            )
            return 1
        if outcome == "conflict":
            # The thread is already busy — something else started it (the
            # double-tick race, a manual start whose delete was lost, or a
            # decision made from another tab). A prune, never a failure.
            await self._delete_item(item)
            log.info("pruned queue item %s — thread already busy (409)", thread_id)
            return 0
        if outcome == "stranded":
            # Aegra refuses EVERY resume on this thread (an earlier run
            # errored while its interrupt stayed pending) — retrying can
            # never succeed. Prune with a loud log; the thread page's
            # stranded guidance (direct close / delete) is the way out.
            await self._delete_item(item)
            log.error(
                "pruned queue item %s — thread is stranded (Aegra refuses "
                "resumes); the queued decision is lost — close or delete "
                "the issue from its page",
                thread_id,
            )
            return 0
        await self._record_failure(item, thread_id, outcome)
        return 0

    async def _record_failure(self, item: dict, thread_id: str, outcome: str) -> None:
        """Bump the item's attempt counter; past the cap, dequeue — a PLAIN
        item's thread is demoted to ``draft`` (loud log — the queue never
        wedges on one bad issue; the thread page's Start button becomes the
        manual retry). A DECISION item's thread is left PAUSED at its
        decision point instead: it is mid-flight, not a draft — the decision
        card on its page is the manual retry (a fresh decision re-queues)."""
        value = dict(item.get("value") or {})
        # The counter is the worker's OWN bookkeeping (an int it writes) — a
        # malformed stored value (a raw-API write, store corruption) must not
        # raise here: an exception in this pass aborts the WHOLE tick (the
        # run-loop catches it), so one corrupt item would wedge the dispatcher
        # forever. Same tolerance as the settings reads: malformed -> start
        # from 0.
        raw_attempts = value.get("attempts")
        attempts = (
            raw_attempts
            if isinstance(raw_attempts, int) and not isinstance(raw_attempts, bool)
            else 0
        ) + 1
        value["attempts"] = attempts
        value["last_error"] = outcome
        if attempts < MAX_ATTEMPTS:
            try:
                await self._put_item(self.queue_ns, thread_id, value)
            except Exception:  # noqa: BLE001 — best effort; next tick retries
                log.exception("failed to record queue attempt %d for %s", attempts, thread_id)
            log.warning(
                "run creation for %s failed (%s) — attempt %d/%d, will retry",
                thread_id,
                outcome,
                attempts,
                MAX_ATTEMPTS,
            )
            return
        await self._delete_item(item)
        if value.get("resume") is not None:
            # A decision item: NO demote — the thread sits at its decision
            # point (the card stays mounted); dequeuing is the whole story.
            log.error(
                "run creation for decision resume %s failed %d times (%s) — "
                "dequeued; the issue stays paused at its decision point, "
                "its card on the thread page is the manual retry",
                thread_id,
                attempts,
                outcome,
            )
            return
        # Best-effort demote: the thread page's Start button (draft state)
        # becomes the manual retry.
        demoted = False
        try:
            r = await self.client.post(
                f"/threads/{thread_id}/state", json={"values": {"status": "draft"}}
            )
            r.raise_for_status()
            demoted = True
        except Exception:  # noqa: BLE001 — the dequeue above is what matters
            log.exception("failed to demote %s to draft after %d attempts", thread_id, attempts)
        if demoted:
            # Index the demoted thread as a draft (it IS one now) so the
            # dashboard's exhaustive "Not in queue" list shows it for the
            # manual retry. Best effort — the reconcile sweep prunes any
            # index item that disagrees with the checkpoint.
            try:
                await self._put_item(
                    self.drafts_ns,
                    thread_id,
                    {"draft_since": datetime.now(timezone.utc).isoformat(timespec="seconds")},
                )
            except Exception:  # noqa: BLE001 — best effort; the sweep is the backstop
                log.exception(
                    "failed to index demoted thread %s in the draft store", thread_id
                )
            # Touch up the thread mirror: the demote is a checkpoint-only
            # write (no updated_at bump), so the reconcile gate would NOT
            # notice it — without this, the issues list keeps showing the
            # pre-demote status for up to a sweep. Best effort: a lost
            # touch-up converges via the sweep or the thread's next real
            # change. The empty updated_at forces the next tick's gate to
            # canonicalize the item.
            try:
                state = await self._thread_state(thread_id)
                if state is not None:
                    await self._put_item(
                        self.threads_ns,
                        thread_id,
                        self._mirror_value({"updated_at": ""}, state),
                    )
            except Exception:  # noqa: BLE001 — best effort; the sweep is the backstop
                log.exception("failed to touch up the thread mirror for %s", thread_id)
        log.error(
            "run creation for %s failed %d times (%s) — dequeued and demoted "
            "to draft; press Start on its page to retry",
            thread_id,
            attempts,
            outcome,
        )

    # -- the platform-kill watchdog --------------------------------------------

    async def _escalate_killed_runs(self) -> None:
        """Find and repair the platform-killed ZOMBIES: threads whose run
        died from OUTSIDE the graph while the pipeline state still claims an
        in-flight stage (thread row ``error``). TWO shapes — both leave the
        thread unrecoverable through every other path if nothing acts:

        - the PENDING-TASK kill (issue 13): Aegra's job-timeout cap
          (``BG_JOB_TIMEOUT_SECS``) or the lease reaper kills the run — no
          node code runs, the run finalizes ``error``, the PENDING TASK
          survives. The repair: the escalation breadcrumb + a consumable
          kill marker + a command-form run — the re-executed node consumes
          the marker (agents.py's entry check) and returns the escalation
          dict WITHOUT re-prompting the agent.
        - the NEXT-LESS lost resume (issue 36 — a resume crashed mid-write-
          application, CONSUMING the escalation interrupt without applying
          its writes: status frozen mid-run, ``next`` empty, no interrupt,
          nothing can decide the thread). The repair is the operator's
          manual surgery, automated (``_escalate_one_nextless``).

        Either way the existing router carries the graph to the decision
        node, whose real interrupt renders the existing card;
        continue/restart/cancel then work as for any escalation.
        """
        r = await self.client.post(
            "/threads/search",
            json={
                "metadata": {"graph": ASSISTANT},
                "status": "error",
                "limit": SEARCH_LIMIT,
            },
        )
        r.raise_for_status()
        threads = [t for t in (r.json() or []) if t.get("thread_id")]
        acted = 0
        for t in threads:
            if acted >= KILL_SCAN_CAP:
                break
            thread_id = str(t["thread_id"])
            try:
                if await self._escalate_one_killed(thread_id):
                    acted += 1
            except Exception:  # noqa: BLE001 — one bad thread never blocks the rest
                log.exception("watchdog: failed to escalate a killed run on %s", thread_id)

    async def _escalate_one_killed(self, thread_id: str) -> bool:
        """Escalate ONE killed-run thread if it is a zombie. Returns whether
        the pass acted (the caller's cap counts actions, not examinations).
        The zombie's shape decides the repair: a surviving pending task takes
        the command-form path below; the next-less shape (issue 36) goes to
        ``_escalate_one_nextless``."""
        state = await self._thread_state(thread_id)
        if state is None:
            return False  # deleted between search and fetch
        values = state.get("values") or {}
        # Zombie iff the state still claims an in-flight stage. The escalated
        # status written below takes the thread out of this predicate: later
        # ticks skip it (idempotent).
        if values.get("status") not in ("planning", "running"):
            return False
        # The kill's own error text (the runs list is newest-first; best
        # effort — the path's default text stands when the fetch fails).
        raw_message = None
        run_id = None
        latest_status = None
        try:
            rr = await self.client.get(f"/threads/{thread_id}/runs")
            if rr.is_success:
                runs = rr.json() or []
                latest = runs[0] if runs else {}
                if isinstance(latest, dict):
                    run_id = latest.get("run_id")
                    raw_message = latest.get("error_message")
                    latest_status = latest.get("status")
        except Exception:  # noqa: BLE001 — best effort; the default text stands
            pass
        pending = state.get("next") or []
        if not pending:
            # The next-less lost-resume shape (issue 36): no task to
            # re-execute — the repair RE-CREATES the next edge instead.
            return await self._escalate_one_nextless(
                thread_id, state, raw_message, run_id, latest_status
            )
        killed = str(pending[0])
        error = _platform_error_text(raw_message, _DEFAULT_KILL_ERROR)
        # The breadcrumb + the consumable kill marker (the recovery run's node
        # consumes the marker; the decision's continue/restart clear it).
        r = await self.client.post(
            f"/threads/{thread_id}/state",
            json={
                "values": {
                    "status": "escalated",
                    "stage_error": {"node": killed, "error": error},
                    "escalation": {"node": killed, "reason": "stage_error", "error": error},
                    "platform_kill": {
                        "node": killed,
                        "run_id": run_id,
                        "killed_at": datetime.now(timezone.utc).isoformat(
                            timespec="seconds"
                        ),
                    },
                    "timeline": [
                        timeline_event(killed, {"status": "escalated", "error": error})
                    ],
                }
            },
        )
        r.raise_for_status()
        # The recovery run — COMMAND-form: spike-verified accepted on errored
        # threads and re-executing the pending task (the goto value is ignored
        # under current Aegra; if ever honored, goto-to-the-killed-node remains
        # the correct target). A 409 means something else already started the
        # thread — the marker stands; no retry.
        r = await self.client.post(
            f"/threads/{thread_id}/runs",
            json={"assistant_id": ASSISTANT, "command": {"goto": killed}},
        )
        if r.is_success:
            log.warning(
                "watchdog: escalated a platform-killed run on %s (node %s: %s)",
                thread_id,
                killed,
                error,
            )
        elif r.status_code == 409:
            log.info(
                "watchdog: thread %s already busy — kill marker stands, "
                "recovery run skipped",
                thread_id,
            )
        else:
            log.error(
                "watchdog: recovery-run creation for %s failed (HTTP %s) — "
                "escalation state written, no retry; the thread needs a "
                "manual start",
                thread_id,
                r.status_code,
            )
        return True

    async def _escalate_one_nextless(
        self,
        thread_id: str,
        state: dict,
        error: str | None,
        run_id: str | None,
        latest_status: str | None,
    ) -> bool:
        """Repair ONE next-less lost-resume zombie (issue 36 — see
        ``_escalate_killed_runs`` for the shape). ``error`` is the latest
        run's RAW error message (None when the runs fetch failed);
        ``latest_status`` its status (None when the fetch failed). Same
        discipline as the pending-task pass: one state write + one run
        attempt per tick, no retry loops (the returned bool counts toward
        ``KILL_SCAN_CAP``).

        The repair is the operator's manual surgery, automated (the shape
        and both API calls verified against the pinned aegra-api in the
        incident report): ``POST /threads/{id}/state`` with the values +
        ``as_node`` — Aegra applies them as if the node had written them,
        and its router (every work router checks ``stage_error`` FIRST)
        recomputes ``next`` to ``["escalated"]`` — then ``POST
        /threads/{id}/runs`` CHECKPOINT-ONLY (input stays None → Pregel
        resumes from ``next``; the escalated node executes and hits its
        real ``interrupt()`` — the decision card). A command-form run
        CANNOT do this: ``goto`` re-executes a PENDING task — there is
        none."""
        if state.get("interrupts"):
            return False  # a pending interrupt — the card IS the decision
        if latest_status is not None and str(latest_status) != "error":
            # Defensive: the search already filters to error ROWS, but a
            # latest run that is still live or already restored means
            # something else owns the thread — never repair on top of it.
            # The runs-fetch failure leaves it None and proceeds.
            return False
        node = _lost_zombie_node(state)
        if node is None:
            log.error(
                "watchdog: next-less zombie %s — no resolvable node for the "
                "repair write (no escalation context, no stage_error, no "
                "non-gate/non-terminal timeline node): left for manual "
                "repair",
                thread_id,
            )
            return False
        error = _platform_error_text(error, _DEFAULT_LOST_ERROR)
        values = state.get("values") or {}
        if values.get("escalation"):
            # The escalation context SURVIVED the crash (the resume's writes
            # were rejected): PRESERVE it exactly like the manual repair did
            # — the card keeps showing the ORIGINAL error. The breadcrumb
            # records the repair; stage_error is written ONLY when missing
            # (defensive — the routers route on its truthiness).
            write: dict = {
                "status": "escalated",
                "timeline": [timeline_event(node, {"status": "escalated"})],
            }
            if not values.get("stage_error"):
                write["stage_error"] = {"node": node, "error": error}
        else:
            # No escalation context anywhere (a work node's writes were
            # rejected BEFORE any escalation existed): write the FULL set
            # like the pending-task pass — but NO platform_kill marker (the
            # marker exists so a platform-KILLED node short-circuits instead
            # of re-prompting; the repair run lands directly on the decision
            # node, and continue must re-run the named node FOR REAL).
            write = {
                "status": "escalated",
                "stage_error": {"node": node, "error": error},
                "escalation": {
                    "node": node,
                    "reason": "stage_error",
                    "error": error,
                },
                "timeline": [
                    timeline_event(node, {"status": "escalated", "error": error})
                ],
            }
        r = await self.client.post(
            f"/threads/{thread_id}/state",
            json={"values": write, "as_node": node},
        )
        r.raise_for_status()  # a failure propagates to the per-thread guard
        # The NEW checkpoint's id (the state write's envelope) — what the
        # resume run must start from.
        checkpoint_id = None
        try:
            checkpoint = (r.json() or {}).get("checkpoint") or {}
            cid = checkpoint.get("checkpoint_id") if isinstance(checkpoint, dict) else None
            if isinstance(cid, str) and cid.strip():
                checkpoint_id = cid.strip()
        except Exception:  # noqa: BLE001 — the GET fallback below covers it
            pass
        if checkpoint_id is None:
            # One state GET (ThreadState.checkpoint_id) — response-shape
            # drift must not strand the repair.
            try:
                refreshed = await self._thread_state(thread_id)
            except Exception:  # noqa: BLE001 — still nothing: loud skip
                refreshed = None
            if isinstance(refreshed, dict):
                cid = refreshed.get("checkpoint_id")
                if not (isinstance(cid, str) and cid.strip()):
                    checkpoint = refreshed.get("checkpoint")
                    cid = (
                        checkpoint.get("checkpoint_id")
                        if isinstance(checkpoint, dict)
                        else None
                    )
                if isinstance(cid, str) and cid.strip():
                    checkpoint_id = cid.strip()
        if checkpoint_id is None:
            log.error(
                "watchdog: re-escalation state written for %s but no "
                "checkpoint id came back (dead run %s) — the recovery run "
                "was NOT started; the thread needs a manual start",
                thread_id,
                run_id,
            )
            return True  # the status flip at least leaves the zombie set
        # The recovery run — CHECKPOINT-ONLY (input stays None): Pregel
        # resumes from the recomputed ``next`` (["escalated"]) and the
        # decision node's real interrupt renders the card. A 409 means
        # something else already started the thread — the state write
        # stands; no retry.
        r = await self.client.post(
            f"/threads/{thread_id}/runs",
            json={
                "assistant_id": ASSISTANT,
                "checkpoint": {"checkpoint_id": checkpoint_id},
            },
        )
        if r.is_success:
            log.warning(
                "watchdog: re-escalated a next-less zombie on %s (node %s: %s)",
                thread_id,
                node,
                error,
            )
        elif r.status_code == 409:
            log.info(
                "watchdog: thread %s already busy — re-escalation state "
                "stands, recovery run skipped",
                thread_id,
            )
        else:
            log.error(
                "watchdog: re-escalation run creation for %s failed (HTTP %s) "
                "— escalation state written, no retry; the thread needs a "
                "manual start",
                thread_id,
                r.status_code,
            )
        return True

    # -- the zombie-run sweep ---------------------------------------------------

    async def _finalize_zombie_runs(self) -> None:
        """Delete threads whose run is frozen at ``interrupted`` while the
        pipeline state is terminal (``cancelled``/``done``).

        The signature is unambiguous: a terminal status + NO pending
        interrupt + a frozen (old) timestamp. Such a thread is a closed
        issue with a dead run — it sits in Aegra's interrupted candidate set
        forever, and EVERY state-fetch pass keeps paying for it: the slot
        count, ``/api/queue``'s active section, ``/api/issues``' attention
        extras. Deleting the thread (and its directly-keyed store items:
        pin / queue / draft) is the only way out of the candidate sets. The
        guards keep it conservative: a fresh timestamp means a cancel may
        still be in flight; a pending interrupt is left for a human;
        ``draft``/``queued`` are never deleted (unsent issue content).

        Housekeeping: runs every tick regardless of pause, best-effort (one
        bad thread never blocks the rest), capped per tick like the kill
        watchdog — the backlog drains over consecutive ticks without
        starving (deleted threads leave the zombie set)."""
        r = await self.client.post(
            "/threads/search",
            json={
                "metadata": {"graph": ASSISTANT},
                "status": "interrupted",
                "limit": SEARCH_LIMIT,
            },
        )
        r.raise_for_status()
        threads = [t for t in (r.json() or []) if t.get("thread_id")]
        deleted = 0
        for t in threads:
            if deleted >= ZOMBIE_SCAN_CAP:
                break
            thread_id = str(t["thread_id"])
            try:
                if await self._delete_one_zombie(thread_id, t.get("updated_at")):
                    deleted += 1
            except Exception:  # noqa: BLE001 — one bad thread never blocks the rest
                log.exception("zombie sweep: failed on %s", thread_id)

    async def _delete_one_zombie(self, thread_id: str, updated_at: Any) -> bool:
        """Delete ONE thread if it matches the zombie signature. Returns
        whether the pass acted (the caller's cap counts actions, not
        examinations — mirrors ``_escalate_one_killed``)."""
        state = await self._thread_state(thread_id)
        if state is None:
            return False  # deleted between search and fetch — nothing to do
        values = state.get("values") or {}
        if values.get("status") not in ZOMBIE_FINAL_STATUSES:
            return False  # a live decision point or work — not a zombie
        if state.get("interrupts"):
            return False  # a pending interrupt — leave it for a human
        if not _timestamp_is_old(updated_at):
            return False  # fresh writes — a cancel may still be in flight
        r = await self.client.delete(f"/threads/{thread_id}")
        if not r.is_success and r.status_code != 404:
            log.error(
                "zombie sweep: thread delete for %s failed (HTTP %s) — "
                "retrying next tick",
                thread_id,
                r.status_code,
            )
            return False
        # The directly-keyed store items go with the thread (best effort —
        # _delete_item_ns swallows; a lost delete leaves an inert item that
        # nothing re-resolves — the mirror pass prunes it as an orphan).
        for ns in (self.pins_ns, self.queue_ns, self.drafts_ns, self.threads_ns):
            await self._delete_item_ns(ns, thread_id)
        log.warning(
            "zombie sweep: deleted thread %s — pipeline status %r with the "
            "run frozen at interrupted (closed issue, dead run: it is out "
            "of the candidate sets)",
            thread_id,
            values.get("status"),
        )
        return True

    # -- the agent-error escalation --------------------------------------------

    async def _escalate_reported_errors(self) -> None:
        """Bring every thread with a PENDING agent-error marker to the
        escalation decision point.

        The marker (``events/<thread_id>`` -> ``agent_error``,
        ``mcp_signals.AGENT_ERROR_KEY``) is written by the pipeline MCP
        server when an agent calls ``report_error`` AFTER its stage already
        reported (the one-shot guard is stamped): the stage's signal can no
        longer reach a wait — the thread sits paused at a gate (inert: no
        pipeline code runs until the interrupt is resumed), or has moved on
        to a later stage. The worker is the only actor that can move such a
        thread without teaching the MCP server run-control (the store IS the
        bus — neither side calls the other), so this pass does it:

        - thread DELETED / pipeline status TERMINAL -> prune the marker;
        - pending interrupt is the ESCALATION decision (payload ``kind ==
          "escalation"``) -> a human is already deciding: prune the marker,
          never fabricate a decision;
        - any OTHER pending interrupt (a gate) -> resume the thread with the
          gate's ``escalate`` decision (the gate node merges the agent's
          message and caller identity into the escalation context while the
          resumed run executes);
        - no interrupt (running/idle) -> leave the marker: an ACTIVE wait
          of the running stage may still bail on it, or the thread may
          pause at a gate with the marker pending (a later tick's gate
          branch picks it up) — otherwise the next stage's fresh send
          clears it before its wait runs, the gate-less chain's coverage
          limit (ARCHITECTURE.md §6).

        Marker-driven scan (ONE store search — only threads that actually
        carry a pending request are touched; no thread fan-out). The marker
        is NOT deleted after a successful resume: the gate node consumes it
        while the resumed run executes — deleting at POST time would race
        the graph. Housekeeping: runs every tick regardless of pause,
        best-effort per thread (one bad thread never blocks the rest),
        capped per tick like the kill watchdog."""
        r = await self.client.post(
            "/store/items/search",
            json={"namespace_prefix": self.events_ns, "limit": SEARCH_LIMIT},
        )
        r.raise_for_status()
        items = (r.json() or {}).get("items") or []
        acted = 0
        for item in items:
            if acted >= AGENT_ERROR_SCAN_CAP:
                break
            if item.get("key") != AGENT_ERROR_KEY:
                continue  # a halt marker or another events item — not ours
            # The thread id is the namespace element past the prefix.
            ns = item.get("namespace") or []
            if len(ns) <= len(self.events_ns):
                continue
            thread_id = str(ns[len(self.events_ns)])
            value = item.get("value")
            if isinstance(value, dict) and value.get("consumed"):
                # A consumed tombstone (a node-side store without ``delete``
                # tombstoned the marker): garbage — prune it so no later gate
                # pause re-escalates on an answered report.
                await self._delete_item_ns([*self.events_ns, thread_id], AGENT_ERROR_KEY)
                continue
            try:
                if await self._escalate_one_reported_error(thread_id):
                    acted += 1
            except Exception:  # noqa: BLE001 — one bad thread never blocks the rest
                log.exception("agent-error pass: failed on %s", thread_id)

    async def _escalate_one_reported_error(self, thread_id: str) -> bool:
        """Act on ONE thread's pending agent-error marker. Returns whether
        the pass acted (a resume created or the marker pruned) — the
        caller's cap counts actions, not examinations (mirrors
        ``_escalate_one_killed``)."""
        marker_ns = [*self.events_ns, thread_id]

        async def _prune(reason: str) -> bool:
            await self._delete_item_ns(marker_ns, AGENT_ERROR_KEY)
            log.info("agent-error pass: pruned %s — %s", thread_id, reason)
            return True

        state = await self._thread_state(thread_id)
        if state is None:
            return await _prune("thread no longer exists")  # deleted
        values = state.get("values") or {}
        status = values.get("status")
        if status in ZOMBIE_FINAL_STATUSES:
            return await _prune(f"pipeline status is {status!r} (terminal)")
        interrupts = state.get("interrupts") or []
        if interrupts:
            payload = (interrupts[0] or {}).get("value") or {}
            if payload.get("kind") == "escalation":
                # Already at the decision point — a human is deciding (the
                # gate's own merge may still be in flight, or the report
                # landed after a manual escalation). Never fabricate a
                # decision for a human decision point.
                return await _prune("thread is already at the escalation decision point")
            # A gate (any other pending interrupt): resume it with the
            # escalate decision — the thread lands at the escalation
            # decision point, where a HUMAN still decides. The gate node
            # merges the agent's message and caller identity into the
            # escalation context while the resumed run executes (it consumes
            # the marker then).
            r = await self.client.post(
                f"/threads/{thread_id}/runs",
                json={
                    "assistant_id": ASSISTANT,
                    "command": {"resume": {"action": "escalate"}},
                },
            )
            if r.is_success:
                log.warning(
                    "agent-error pass: resumed %s at gate %r with escalate — "
                    "the agent's report brings it to the decision point",
                    thread_id,
                    payload.get("kind"),
                )
                return True
            if r.status_code == 409:
                # A human resumed concurrently (or the thread is busy): the
                # marker stands; the next tick re-evaluates against the
                # thread's new position (terminal/running branches).
                log.info(
                    "agent-error pass: thread %s already busy — marker stands, "
                    "retrying next tick",
                    thread_id,
                )
                return False
            log.error(
                "agent-error pass: resume creation for %s failed (HTTP %s) — "
                "marker stands, retrying next tick",
                thread_id,
                r.status_code,
            )
            return False
        # No interrupt: the thread is running (an ACTIVE wait may still
        # bail on the marker — otherwise the next stage's fresh send
        # clears it before its wait runs: the gate-less chain's coverage
        # limit, ARCHITECTURE.md §6) or idle (a later tick picks it up if
        # the thread pauses at a gate). Leave
        # it — nothing to act on here.
        return False

    async def _reconcile_drafts(self) -> None:
        """Prune the draft index (``pipeline/drafts``) against the checkpoint.

        The index is a derived cache of "which threads are drafts" so the
        dashboard's "Not in queue" list is exhaustive without a full thread
        fan-out. The thread state (``status``) is the source of truth, so
        every item is validated against it and the ones that disagree are
        removed:

        - thread deleted (state 404) -> orphan item -> delete;
        - ``status != "draft"`` (started through a path that missed the index
          write, or otherwise no longer a draft) -> delete;
        - ``status == "draft"`` -> keep. A transient state-read error SKIPS
          the item WITHOUT deleting — nothing is mutated on doubt.

        Housekeeping: runs every tick regardless of pause, best-effort, and
        never blocks dispatch. The writers keep the index current at the
        transitions (create / start / stop / delete / demote); this is the
        backstop for the ones that slip (a failed best-effort delete, a
        raw-API start, a race)."""
        for item in await self._draft_items():
            thread_id = str(item.get("key") or "")
            if not thread_id:
                continue
            try:
                state = await self._thread_state(thread_id)
            except Exception:  # noqa: BLE001 — a blip must never delete on doubt
                log.warning(
                    "draft reconcile: state read failed for %s — keeping the item",
                    thread_id,
                )
                continue
            if state is None:
                await self._delete_item_ns(self.drafts_ns, thread_id)
                log.info("pruned draft item %s — thread no longer exists", thread_id)
                continue
            status = (state.get("values") or {}).get("status")
            if status != "draft":
                await self._delete_item_ns(self.drafts_ns, thread_id)
                log.info(
                    "pruned draft item %s — status is %r, not draft", thread_id, status
                )

    # -- the thread mirror ---------------------------------------------------

    async def _reconcile_thread_mirrors(self) -> None:
        """Converge the thread mirror (``pipeline/threads``) to the checkpoints.

        The mirror is a derived index of the per-thread display fields the
        dashboard's issues list reads, so listing every issue costs ONE store
        search instead of a state read per thread. The thread state stays the
        source of truth; this pass keeps the mirror converged to it every
        tick, cheaply:

        - a thread is re-read when its mirror is MISSING (backfill), when the
          thread row moved (the search's ``updated_at`` differs from the
          mirror's ``thread_updated_at`` — run start/finalize, status
          transitions and metadata edits all advance it), or when the run is
          BUSY (intermediate checkpoint writes inside a run do NOT advance
          ``updated_at`` — the thread row only moves at run boundaries, so a
          running thread is re-read every tick and stage transitions stay
          near-live);
        - everything else is re-read once its mirror AGES past
          ``MIRROR_SWEEP_SECS`` — the convergence backstop for writes that
          touch neither the thread row nor a writer's synchronous mirror
          upsert (a raw-API state write on an idle thread, a lost
          best-effort PUT);
        - a state read that 404s deletes the mirror item (the thread is
          gone); any other read error SKIPS the thread WITHOUT mutating it;
        - mirror items whose thread vanished from the search are deleted
          (orphans).

        Capped per tick (``MIRROR_SCAN_CAP`` state reads): the one-time
        backfill and any backlog drain over consecutive ticks without
        stalling dispatch. Housekeeping: runs every tick regardless of
        pause, best-effort, never wedges dispatch.
        """
        r = await self.client.post(
            "/threads/search",
            json={"metadata": {"graph": ASSISTANT}, "limit": SEARCH_LIMIT},
        )
        r.raise_for_status()
        threads = [t for t in (r.json() or []) if t.get("thread_id")]
        mirrors = {
            str(item.get("key") or ""): item.get("value")
            for item in await self._mirror_items()
            if item.get("key")
        }

        # Orphans: mirror items whose thread is gone (deleted between the
        # search and this pass, or lost by a best-effort writer-side delete).
        known = {str(t["thread_id"]) for t in threads}
        for thread_id in sorted(set(mirrors) - known):
            await self._delete_item_ns(self.threads_ns, thread_id)
            log.info("thread mirror: pruned %s — thread no longer exists", thread_id)

        # Candidates, priority-ordered: must-refresh first (missing / moved /
        # busy), then aged mirrors (the sweep). The sort is stable, so the
        # search order stands within a priority and the cap slices the head.
        cutoff = datetime.now(timezone.utc).timestamp() - MIRROR_SWEEP_SECS
        candidates: list[tuple[int, dict]] = []
        for t in threads:
            thread_id = str(t["thread_id"])
            mirror = mirrors.get(thread_id)
            if not isinstance(mirror, dict):
                candidates.append((0, t))  # missing — backfill
            elif (
                str(mirror.get("thread_updated_at") or "")
                != str(t.get("updated_at") or "")
                or t.get("status") == "busy"
            ):
                candidates.append((0, t))  # thread row moved, or run in flight
            elif _mirror_aged(mirror.get("mirrored_at"), cutoff):
                candidates.append((1, t))  # aged — the convergence sweep
        candidates.sort(key=lambda c: c[0])

        refreshed = 0
        for _priority, t in candidates:
            if refreshed >= MIRROR_SCAN_CAP:
                break
            thread_id = str(t["thread_id"])
            try:
                state = await self._thread_state(thread_id)
                if state is None:
                    # Deleted between the search and the read — the item goes
                    # with it.
                    await self._delete_item_ns(self.threads_ns, thread_id)
                    log.info("thread mirror: pruned %s — state read 404", thread_id)
                    continue
                await self._put_item(self.threads_ns, thread_id, self._mirror_value(t, state))
                refreshed += 1
            except Exception:  # noqa: BLE001 — one bad thread never blocks the rest
                log.exception("thread mirror: failed on %s", thread_id)

    @staticmethod
    def _mirror_value(thread: dict, state: dict) -> dict:
        """One thread's mirror item: the display fields the issues list reads
        (never the full state), the search's ``updated_at`` at read time (the
        reconcile gate), and ``mirrored_at`` (the sweep's age test). Missing
        optional fields are OMITTED rather than nulled — the list's fallbacks
        then see the same shape a values-less row has always had. ``issue``
        is capped: the list only ever displays its first line, and the mirror
        rides every issues poll."""
        values = state.get("values") or {}
        item: dict[str, Any] = {
            "values": {
                "title": values.get("title") or "",
                "repo": values.get("repo") or "",
            },
            "interrupted": bool(state.get("interrupts")),
            "thread_updated_at": str(thread.get("updated_at") or ""),
            "mirrored_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        issue = values.get("issue")
        if isinstance(issue, str):
            item["values"]["issue"] = issue[:MIRROR_ISSUE_CAP]
        # ``started_at``/``completed_at``: the run-timing metadata (issue
        # #35) the issues list's timing cell renders — same omit-when-absent
        # convention as the fields below (legacy threads carry neither).
        for key in ("status", "round", "started_at", "completed_at"):
            if values.get(key) is not None:
                item["values"][key] = values[key]
        return item

    # -- Aegra / store surface -------------------------------------------------

    async def _queue_items(self) -> list[dict]:
        r = await self.client.post(
            "/store/items/search",
            json={"namespace_prefix": self.queue_ns, "limit": SEARCH_LIMIT},
        )
        r.raise_for_status()
        return list((r.json() or {}).get("items") or [])

    async def _draft_items(self) -> list[dict]:
        r = await self.client.post(
            "/store/items/search",
            json={"namespace_prefix": self.drafts_ns, "limit": SEARCH_LIMIT},
        )
        r.raise_for_status()
        return list((r.json() or {}).get("items") or [])

    async def _mirror_items(self) -> list[dict]:
        r = await self.client.post(
            "/store/items/search",
            json={"namespace_prefix": self.threads_ns, "limit": SEARCH_LIMIT},
        )
        r.raise_for_status()
        return list((r.json() or {}).get("items") or [])

    async def _concurrency(self) -> int:
        """The setting, re-read every tick: missing/malformed -> 1, clamped
        to at least 1 (lowering below the active count just pauses starts).
        """
        try:
            r = await self.client.get(
                "/store/items",
                params={"namespace": ".".join(self.meta_ns), "key": CONCURRENCY_KEY},
            )
            if r.status_code == 404:
                return 1
            r.raise_for_status()
            value = (r.json() or {}).get("value")
        except Exception:  # noqa: BLE001 — a store blip must not wedge the queue
            log.exception("failed to read queue concurrency — defaulting to 1")
            return 1
        if not isinstance(value, dict):
            return 1
        n = value.get("concurrency")
        if isinstance(n, bool) or not isinstance(n, (int, float)):
            return 1
        # A non-finite float (NaN / Infinity — only a raw-API write can store
        # one; JSON's own writers never produce it) would RAISE in ``int()``
        # and abort the tick — the same wedge the whole tolerance exists to
        # prevent. The route's display read treats them as malformed too
        # (``Number.isFinite``); malformed -> 1, same as missing.
        if isinstance(n, float) and not math.isfinite(n):
            return 1
        return max(1, int(n))

    async def _paused(self) -> bool:
        """The dispatcher's pause flag (the Issues page queue section's "Stop queue"),
        re-read every tick: missing/malformed -> not paused (only a literal
        ``{"paused": true}`` pauses). A store blip logs and resumes
        dispatching — same tolerance as ``_concurrency``: a blip must never
        wedge the queue."""
        try:
            r = await self.client.get(
                "/store/items",
                params={"namespace": ".".join(self.meta_ns), "key": PAUSED_KEY},
            )
            if r.status_code == 404:
                return False
            r.raise_for_status()
            value = (r.json() or {}).get("value")
        except Exception:  # noqa: BLE001 — a store blip must not wedge the queue
            log.exception("failed to read queue pause flag — defaulting to not paused")
            return False
        if not isinstance(value, dict):
            return False
        return value.get("paused") is True

    async def _count_active(self) -> int:
        """How many issues are in progress right now.

        Candidates: pipeline threads whose THREAD status is ``busy`` or
        ``interrupted`` (the search filters make the fan-out touch only
        live threads, never the draft/terminal backlog). Their pipeline
        status decides: ``SLOT_STATUSES`` (``planning`` / ``running``) hold
        a slot — a human-waiting thread (``awaiting_gate`` / ``escalated``)
        does NOT (it consumes zero compute while a human decides; its
        decision re-queues it at the top instead). A thread whose run is
        BUSY while its status hasn't caught up (a decision resume whose
        first checkpoint is still on its way) counts too — the run IS the
        work — except the shapes that must not count
        (``BUSY_NON_SLOT_STATUSES``: just-finished, dead, and not-started).
        Overflow beyond ``MAX_ACTIVE_FETCH`` candidates counts as active
        without fetching (conservative)."""
        candidates: dict[str, dict] = {}
        for thread_status in ("busy", "interrupted"):
            r = await self.client.post(
                "/threads/search",
                json={
                    "metadata": {"graph": ASSISTANT},
                    "status": thread_status,
                    "limit": SEARCH_LIMIT,
                },
            )
            r.raise_for_status()
            for t in r.json() or []:
                tid = t.get("thread_id")
                if tid:
                    candidates.setdefault(str(tid), t)
        if not candidates:
            return 0
        # Most recently updated first (the overflow we don't fetch should be
        # the stalest); ties fall back to id for a deterministic order.
        ordered = sorted(
            candidates.values(),
            key=lambda t: (str(t.get("updated_at") or ""), str(t.get("thread_id") or "")),
            reverse=True,
        )
        active = max(0, len(ordered) - MAX_ACTIVE_FETCH)
        for t in ordered[:MAX_ACTIVE_FETCH]:
            state = await self._thread_state(str(t["thread_id"]))
            if state is None:
                continue  # deleted between search and fetch — not active
            status = (state.get("values") or {}).get("status")
            if status in SLOT_STATUSES:
                active += 1
            elif t.get("status") == "busy" and status not in BUSY_NON_SLOT_STATUSES:
                # The run is in flight while the pipeline status hasn't
                # caught up (a decision resume mid-flight) — count it.
                active += 1
        return active

    async def _thread_state(self, thread_id: str) -> dict | None:
        """The thread's state, or None when it no longer exists. Any other
        failure raises — the tick is skipped and retried next interval
        (nothing is mutated speculatively)."""
        r = await self.client.get(f"/threads/{thread_id}/state")
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    async def _create_run(self, thread_id: str) -> str:
        """Start the thread's pipeline run. Returns ``"started"``,
        ``"conflict"`` (409 — already busy), or ``"HTTP <status>"``."""
        r = await self.client.post(
            f"/threads/{thread_id}/runs",
            json={
                "assistant_id": ASSISTANT,
                "input": {"status": "planning"},
            },
        )
        if r.is_success:
            return "started"
        if r.status_code == 409:
            return "conflict"
        return f"HTTP {r.status_code}"

    async def _create_resume_run(self, thread_id: str, resume: Any) -> str:
        """Resume the thread's pending interrupt with a queued decision —
        the SAME command shape the thread page's decision card sends.
        Returns ``"started"``, ``"conflict"`` (409 — already busy),
        ``"stranded"`` (400 "Cannot resume" — an earlier run errored while
        the interrupt stayed pending; the thread can NEVER accept a
        decision again, so retrying is pointless), or ``"HTTP <status>"``."""
        r = await self.client.post(
            f"/threads/{thread_id}/runs",
            json={
                "assistant_id": ASSISTANT,
                "command": {"resume": resume},
            },
        )
        if r.is_success:
            return "started"
        if r.status_code == 409:
            return "conflict"
        if r.status_code == 400 and "cannot resume" in (r.text or "").lower():
            return "stranded"
        return f"HTTP {r.status_code}"

    async def _delete_item(self, item: dict) -> None:
        await self._delete_item_ns(self.queue_ns, str(item.get("key") or ""))

    async def _delete_item_ns(self, namespace: list[str], key: str) -> None:
        try:
            r = await self.client.request(
                "DELETE", "/store/items", json={"namespace": namespace, "key": key}
            )
            r.raise_for_status()
        except Exception:  # noqa: BLE001 — a lost delete self-heals: the next
            # tick sees the stale item and prunes it again (or the run's own
            # state check refuses to double-start).
            log.exception("failed to delete queue item %s/%s", namespace, key)

    async def _put_item(self, namespace: list[str], key: str, value: dict[str, Any]) -> None:
        r = await self.client.put(
            "/store/items", json={"namespace": namespace, "key": key, "value": value}
        )
        r.raise_for_status()


async def run(
    url: str | None = None,
    interval: float | None = None,
    user_id: str | None = None,
) -> None:
    """The poll loop: ``tick()`` every ``interval`` seconds. A transient
    Aegra outage logs and retries — it never kills the loop. Quiet when
    idle; every dispatch/prune/demote is logged."""
    url = url or os.environ.get("AEGRA_URL", "http://localhost:2026")
    if interval is None:
        interval = float(os.environ.get("QUEUE_POLL_INTERVAL", "5"))
    user_id = user_id or os.environ.get("QUEUE_USER_ID", DEFAULT_USER)
    async with httpx.AsyncClient(base_url=url, timeout=30.0) as client:
        worker = QueueWorker(client, user_id)
        while True:
            try:
                await worker.tick()
            except Exception:  # noqa: BLE001 — a failed tick is retried, never fatal
                log.exception("queue tick failed — retrying next interval")
            await asyncio.sleep(interval)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s"
    )
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
