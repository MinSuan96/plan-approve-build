"""Pipeline services: the server registry + GitHub config, injected at compile.

The graph factory builds these from the Aegra store (user-scoped) and passes
them to the compiler, so every agent/shell node gets clients through one
object. Tests inject services backed by mock transports instead.

Store layout (relative namespaces; ``user_scoped`` adds ``users/<id>``):

- ``pipeline/servers``  — keys ``dev`` / ``test`` / ``production`` -> ServerInfo
- ``pipeline/github``   — key ``config`` -> {owner, token} for the release
                          flow (PR merge, conflict checks); the repo is an
                          issue property (state.repo), passed per call
- ``pipeline/meta``     — key ``models`` -> {"models": [...]}: the ORDERED
                          auto-model priority list (first = most priority)
                          the system picks from when a stage's ``work.model``
                          is the ``"auto"`` sentinel (opencode/auto_model.py)
- ``pipeline/meta``     — key ``agent_timeout`` -> {"seconds": n}: the default
                          wait cap for AGENT stages (unset -> 7200s = 2h). The
                          LEGACY key ``default_timeout`` is still read as a
                          fallback (inert once the Settings page saves).
- ``pipeline/meta``     — key ``shell_timeout`` -> {"seconds": n}: the default
                          command timeout for SHELL stages (verify/deploy)
                          (unset -> 1800s = 30min). The LEGACY key
                          ``default_shell_timeout`` is still read as a fallback.
- ``pipeline/repo_commands`` — key ``<repo name>`` -> {"verify", "test",
                          "deploy"}: per-repo command overrides that BEAT
                          the config's ``work.command`` (repo-keyed, shared
                          across configs; curated on the Settings page)

``client_factory`` / ``github_factory`` exist so tests can wire mock
transports; production uses the defaults (real HTTP).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Callable

from plan_approve_build.mcp_signals import (
    CHUNK_SECS,
    EVENTS_NS,
    FALLBACK_CHUNKS,
    REGISTRY_NS,
    SIGNALS_NS,
)
from plan_approve_build.opencode.client import OpenCodeClient
from plan_approve_build.opencode.github import GitHubClient
from plan_approve_build.opencode.servers import ServerInfo, ServerRegistry


@dataclass(frozen=True)
class GitHubConfig:
    """Owner + token only — the repo is an issue property (state.repo), passed
    per call. A stray ``repo`` key in older store entries is ignored."""

    owner: str
    token: str

    @classmethod
    def from_value(cls, value: dict[str, Any]) -> "GitHubConfig":
        owner = value.get("owner")
        token = value.get("token")
        if not (owner and token):
            raise ValueError("github config needs owner and token")
        return cls(owner=str(owner), token=str(token))


@dataclass(frozen=True)
class RepoCommands:
    """Per-repo command overrides for the three command-carrying stage kinds
    (verify / test / deploy), curated on the Settings page
    (``pipeline/repo_commands`` -> repo name). ``None`` = unset: the stage
    falls back to the config's ``work.command``, then the built-in default.

    Overrides are NOT pinned (config pins protect topology/``WorkSettings``
    only) — an edit takes effect from the next run of the node, like the
    auto-model list/timeouts."""

    verify: str | None = None
    test: str | None = None
    deploy: str | None = None

    @classmethod
    def from_value(cls, value: Any, repo: str) -> "RepoCommands":
        """Validate a store item's shape (dict of kind -> string-or-null;
        whitespace-only -> unset). Unknown keys are ignored (forward
        compatible); malformed entries raise, naming the repo."""
        if not isinstance(value, dict):
            raise ValueError(
                f"repo_commands '{repo}' must be a dict "
                '{"verify": ..., "test": ..., "deploy": ...}'
            )
        out: dict[str, str | None] = {}
        for kind in ("verify", "test", "deploy"):
            raw = value.get(kind)
            if raw is None:
                out[kind] = None
            elif isinstance(raw, str):
                out[kind] = raw.strip() or None
            else:
                raise ValueError(
                    f"repo_commands '{repo}' -> {kind} must be a string or null"
                )
        return cls(**out)


@dataclass
class PipelineServices:
    registry: ServerRegistry
    github: GitHubConfig | None = None
    # The ORDERED auto-model priority list (pipeline/meta -> models): the
    # pool the system picks from when a stage's ``work.model`` is the
    # ``"auto"`` sentinel — first entry = most priority (most used), last =
    # least. Empty = "auto" resolves to the server's own default (the UI
    # hides the option then). NOT pinned like the config: an edit takes
    # effect from the next resolution. See opencode/auto_model.py.
    auto_models: list[str] = field(default_factory=list)
    # Default timeout (seconds) for AGENT stages (pipeline/meta ->
    # agent_timeout) — the wait cap on the agent's MCP report. Unset = the
    # built-in 7200s (2h) default.
    agent_timeout: int | None = None
    # Default timeout (seconds) for SHELL command stages (verify/deploy)
    # (pipeline/meta -> shell_timeout). Unset = the built-in 1800s (30min)
    # default.
    shell_timeout: int | None = None
    # Per-repo command overrides (pipeline/repo_commands -> <repo name>):
    # the verify/test/deploy commands that BEAT the config's ``work.command``
    # for that repo — different repos need different commands, and the
    # override is repo-keyed (shared across configs, curated on Settings).
    # Empty = the feature is off (today's behavior: work.command, then the
    # built-in default). Like the defaults above, NOT pinned: an edit takes
    # effect from the next run of the node.
    repo_commands: dict[str, RepoCommands] = field(default_factory=dict)
    # Optional Aegra store + pre-scoped outputs namespace: work stages write
    # their FULL output here as side items (keyed by thread + stage) so the
    # dashboard can offer it — the plain key ``<stage_id>`` is the LATEST run
    # (overwritten each run), ``<stage_id>#<run>`` keeps every superseded run
    # viewable (its ``stage_history`` entry carries the ``run`` number). The
    # graph state keeps only the truncated tail/preview. Tests leave these
    # unset (writes are skipped).
    store: Any = None
    outputs_ns: tuple[str, ...] | None = None
    # Pre-scoped session-tracking namespace: agent stages record each
    # session id here the moment it is created (``pipeline/sessions/
    # <thread_id>`` -> ``<stage_key>``), so a run cancelled mid-stage still
    # leaves an interruptible trail for the Stop button (the graph state only
    # commits on node return). The items double as the crash-recovery intent
    # marker (``run_id`` + ``message_id`` of the in-flight prompt/command):
    # a run re-enqueued after a worker crash recovers its work instead of
    # starting it twice (see nodes/agents.py run_stage_agent/run_stage_shell).
    # Unset in tests (tracking skipped).
    sessions_ns: tuple[str, ...] | None = None
    # Pre-scoped live-node-marker namespace (nodes/timing.py): every wrapped
    # node writes ``pipeline/nodes/<thread_id>/<stage_id>`` = {run, started_at}
    # on entry and deletes it on return, so the dashboard can show "started
    # X ago" for a node that is RUNNING right now — graph state only commits
    # when a node RETURNS. The marker doubles as the crash-recovery intent
    # record for the attempt's true start time. Unset in tests (markers
    # skipped; the checkpointed ``node_runs`` record is the only one).
    nodes_ns: tuple[str, ...] | None = None
    # The store user these namespaces are scoped under (``user_scoped`` root):
    # the registry/signal items the pipeline MCP server reads and writes
    # through the Aegra HTTP API land under the authenticated identity — the
    # two sides meet only when both are the same user (single-tenant:
    # "anonymous", like the queue worker's QUEUE_USER_ID).
    user_id: str = "anonymous"
    # Pre-scoped MCP signal-bus namespaces (mcp_signals.py): agent stages
    # register each session under ``mcp_registry_ns`` (key = OpenCode session
    # id) BEFORE the prompt is sent and wait for the stage's signal under
    # ``signals_ns + (<thread_id>,)`` (key = stage key). Unset -> agent
    # stages fail loudly (the signal bus is mandatory, never optional).
    mcp_registry_ns: tuple[str, ...] | None = None
    signals_ns: tuple[str, ...] | None = None
    # Pre-scoped halt-marker namespace (stop/delete events — mcp_signals.
    # EVENTS_NS): the dashboard's Stop/Delete writes ``events_ns/
    # (<thread_id>,) -> halt``; waiting nodes read it on every store-check
    # iteration (the Redis poke is only the wake-up — the marker is the
    # truth). Unset -> halt reads degrade to "no halt" (the stop still lands
    # through the work_node entry check).
    events_ns: tuple[str, ...] | None = None
    # Seconds between signal polls when the event bus is unavailable (or
    # unconfigured): the store-polling fallback cadence — the degradation
    # floor the event-driven wait falls back to (never worse than polling).
    signal_poll_interval: float = 2.0
    # Event-bus wake pacing (nodes/agents.py:_wait_via_events): the node
    # listens for a Redis poke for ``signal_chunk_secs`` (the deadline is
    # checked every window) and re-reads the store every
    # ``signal_fallback_chunks`` idle windows. Injectable for tests.
    signal_chunk_secs: float = CHUNK_SECS
    signal_fallback_chunks: int = FALLBACK_CHUNKS
    # The Redis event bus (wake-up pokes — mcp_signals.event_channel):
    # ``redis_url`` (env REDIS_URL; the API container already carries it for
    # Aegra's broker) builds a lazy sync client; ``redis`` is an injected
    # client (tests' FakeRedis). Neither -> pure store polling (today's
    # behavior). The store markers remain the truth — Redis only says
    # "look now", so a missing bus degrades, never breaks.
    redis_url: str | None = None
    redis: Any = None
    _lazy_redis: Any = field(default=None, init=False, repr=False)
    client_factory: Callable[[ServerInfo], OpenCodeClient] | None = None
    github_factory: Callable[[GitHubConfig], GitHubClient] | None = None
    _clients: dict[str, OpenCodeClient] = field(default_factory=dict, repr=False)

    def redis_client(self) -> Any | None:
        """The sync Redis client for the event-bus wake-ups (``None`` when
        unconfigured — callers degrade to store polling, never crash)."""
        if self.redis is not None:
            return self.redis
        if not self.redis_url:
            return None
        if self._lazy_redis is None:
            import redis as redis_lib

            self._lazy_redis = redis_lib.Redis.from_url(self.redis_url)
        return self._lazy_redis

    def client_for(self, role: str) -> OpenCodeClient:
        """The (cached) OpenCode client for a server role."""
        client = self._clients.get(role)
        if client is None:
            info = self.registry.get(role)
            if self.client_factory is not None:
                client = self.client_factory(info)
            else:
                client = OpenCodeClient(info.url, info.password)
            self._clients[role] = client
        return client

    def github_client(self) -> GitHubClient:
        """A GitHub client for the release flow. Raises when unconfigured —
        the calling node turns that into an escalation, not a crash. The repo
        is passed per call (state.repo), not here."""
        if self.github is None:
            raise RuntimeError(
                "pipeline/github config missing (owner/token) — "
                "the release flow needs it"
            )
        if self.github_factory is not None:
            return self.github_factory(self.github)
        return GitHubClient(self.github.owner, self.github.token)

    @classmethod
    async def from_store(cls, store: Any, user_id: str) -> "PipelineServices":
        """Resolve services from the store; raises on malformed entries."""
        from plan_approve_build.graph import user_scoped

        registry = await ServerRegistry.from_store(store, user_id)
        github: GitHubConfig | None = None
        gh_item = await store.aget(user_scoped(user_id, ("pipeline", "github")), "config")
        if gh_item is not None and gh_item.value:
            github = GitHubConfig.from_value(gh_item.value)
        # The ORDERED auto-model priority list (pipeline/meta -> models).
        # Tolerant read: a dict value carrying a ``models`` list of
        # non-empty strings; anything malformed degrades to empty (the
        # resolver then resolves "auto" to the server default — a store
        # blip never fails a stage).
        auto_models: list[str] = []
        meta_item = await store.aget(user_scoped(user_id, ("pipeline", "meta")), "models")
        if meta_item is not None and meta_item.value:
            value = meta_item.value
            candidate = value.get("models") if isinstance(value, dict) else value
            if isinstance(candidate, list):
                auto_models = [
                    item.strip() for item in candidate if isinstance(item, str) and item.strip()
                ]
        agent_timeout: int | None = None
        timeout_item = await store.aget(
            user_scoped(user_id, ("pipeline", "meta")), "agent_timeout"
        )
        if timeout_item is None or not timeout_item.value:
            # Legacy fallback: the old key (inert once Settings saves the new one).
            timeout_item = await store.aget(
                user_scoped(user_id, ("pipeline", "meta")), "default_timeout"
            )
        if timeout_item is not None and timeout_item.value:
            value = timeout_item.value
            candidate = value.get("seconds") if isinstance(value, dict) else value
            if isinstance(candidate, int) and candidate >= 1:
                agent_timeout = candidate
        shell_timeout: int | None = None
        shell_item = await store.aget(
            user_scoped(user_id, ("pipeline", "meta")), "shell_timeout"
        )
        if shell_item is None or not shell_item.value:
            shell_item = await store.aget(
                user_scoped(user_id, ("pipeline", "meta")), "default_shell_timeout"
            )
        if shell_item is not None and shell_item.value:
            value = shell_item.value
            candidate = value.get("seconds") if isinstance(value, dict) else value
            if isinstance(candidate, int) and candidate >= 1:
                shell_timeout = candidate
        # Per-repo command overrides (one item per repo). The ASYNC interface
        # comes first: Aegra injects an AsyncPostgresStore whose SYNC API
        # raises InvalidStateError when called from the main event loop — and
        # the graph factory runs there (every state read builds the graph, so
        # a sync call here 500s the issue page). A store double without
        # ``asearch`` falls back to sync ``search``; one without either yields
        # no overrides (the feature degrades to today's behavior). Malformed
        # ENTRIES still raise.
        repo_commands: dict[str, RepoCommands] = {}
        ns = user_scoped(user_id, ("pipeline", "repo_commands"))
        asearch = getattr(store, "asearch", None)
        search = getattr(store, "search", None)
        if callable(asearch):
            items = await asearch(ns, limit=200) or []
        elif callable(search):
            items = search(ns, limit=200) or []
        else:
            items = []
        for item in items:
            key = getattr(item, "key", None)
            if not key:
                continue
            value = getattr(item, "value", None)
            if not value:
                continue  # empty item = no overrides for this repo
            repo_commands[str(key)] = RepoCommands.from_value(value, str(key))
        return cls(
            registry=registry,
            github=github,
            auto_models=auto_models,
            agent_timeout=agent_timeout,
            shell_timeout=shell_timeout,
            repo_commands=repo_commands,
            # Shell stages write their FULL output as side items under this
            # (user-scoped) namespace; the dashboard reads them back.
            store=store,
            outputs_ns=user_scoped(user_id, ("pipeline", "outputs")),
            # Agent stages track their session ids here (per thread + stage)
            # so Stop can interrupt a session whose run was cancelled before
            # the id reached the graph state.
            sessions_ns=user_scoped(user_id, ("pipeline", "sessions")),
            # The timing wrapper's live start markers (per thread + stage):
            # the dashboard's "started X ago" for a RUNNING node (state only
            # commits on node return) and the crash-recovery intent record.
            nodes_ns=user_scoped(user_id, ("pipeline", "nodes")),
            # The MCP signal bus (mcp_signals.py): the session registry the
            # pipeline MCP server resolves tool calls through, and the signals
            # namespace it reports stage results into. Both scoped under the
            # same user root the HTTP API scopes the server's writes by.
            user_id=user_id,
            mcp_registry_ns=user_scoped(user_id, REGISTRY_NS),
            signals_ns=user_scoped(user_id, SIGNALS_NS),
            events_ns=user_scoped(user_id, EVENTS_NS),
            # The event-bus wake-ups: the API container already carries
            # REDIS_URL (Aegra's broker) — unset -> pure store polling.
            redis_url=os.environ.get("REDIS_URL"),
        )