"""Pipeline services: the server registry + GitHub config, injected at compile.

The graph factory builds these from the Aegra store (user-scoped) and passes
them to the compiler, so every agent/shell node gets clients through one
object. Tests inject services backed by mock transports instead.

Store layout (relative namespaces; ``user_scoped`` adds ``users/<id>``):

- ``pipeline/servers``  — keys ``dev`` / ``test`` / ``production`` -> ServerInfo
- ``pipeline/github``   — key ``config`` -> {owner, token} for the release
                          flow (PR merge, conflict checks); the repo is an
                          issue property (state.repo), passed per call
- ``pipeline/meta``     — key ``default_model`` -> {"model": "provider/model-id"}
                          used when a stage's ``work.model`` is unset
- ``pipeline/meta``     — key ``default_timeout`` -> {"seconds": n}: the
                          default wait cap for AGENT stages whose
                          ``work.timeout`` is unset
- ``pipeline/meta``     — key ``default_shell_timeout`` -> {"seconds": n}:
                          the default command timeout for SHELL stages
                          (verify/deploy) whose ``work.timeout`` is unset

``client_factory`` / ``github_factory`` exist so tests can wire mock
transports; production uses the defaults (real HTTP).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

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


@dataclass
class PipelineServices:
    registry: ServerRegistry
    github: GitHubConfig | None = None
    # Default model for agent stages whose ``work.model`` is unset
    # (pipeline/meta -> default_model). Unset = the server's own default.
    default_model: str | None = None
    # Default timeout (seconds) for AGENT stages whose ``work.timeout`` is
    # unset (pipeline/meta -> default_timeout) — the wait cap on the agent
    # session. Unset = the client's own cap.
    default_timeout: int | None = None
    # Default timeout (seconds) for SHELL command stages (verify/deploy) whose
    # ``work.timeout`` is unset (pipeline/meta -> default_shell_timeout).
    # Unset = the built-in 600s fallback.
    default_shell_timeout: int | None = None
    # Optional Aegra store + pre-scoped outputs namespace: shell stages write
    # their FULL command output here as side items (keyed by thread + stage)
    # so the dashboard can offer it — the graph state keeps only the
    # truncated tail. Tests leave these unset (writes are skipped).
    store: Any = None
    outputs_ns: tuple[str, ...] | None = None
    # Pre-scoped session-tracking namespace: agent stages record each
    # session id here the moment it is created (``pipeline/sessions/
    # <thread_id>`` -> ``<stage_key>``), so a run cancelled mid-stage still
    # leaves an interruptible trail for the Stop button (the graph state only
    # commits on node return). Unset in tests (tracking skipped).
    sessions_ns: tuple[str, ...] | None = None
    client_factory: Callable[[ServerInfo], OpenCodeClient] | None = None
    github_factory: Callable[[GitHubConfig], GitHubClient] | None = None
    _clients: dict[str, OpenCodeClient] = field(default_factory=dict, repr=False)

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
        default_model: str | None = None
        meta_item = await store.aget(user_scoped(user_id, ("pipeline", "meta")), "default_model")
        if meta_item is not None and meta_item.value:
            # Store items must be dicts: {"model": "provider/model-id"}.
            value = meta_item.value
            candidate = value.get("model") if isinstance(value, dict) else value
            if isinstance(candidate, str) and candidate.strip():
                default_model = candidate.strip()
        default_timeout: int | None = None
        timeout_item = await store.aget(user_scoped(user_id, ("pipeline", "meta")), "default_timeout")
        if timeout_item is not None and timeout_item.value:
            value = timeout_item.value
            candidate = value.get("seconds") if isinstance(value, dict) else value
            if isinstance(candidate, int) and candidate >= 1:
                default_timeout = candidate
        default_shell_timeout: int | None = None
        shell_item = await store.aget(
            user_scoped(user_id, ("pipeline", "meta")), "default_shell_timeout"
        )
        if shell_item is not None and shell_item.value:
            value = shell_item.value
            candidate = value.get("seconds") if isinstance(value, dict) else value
            if isinstance(candidate, int) and candidate >= 1:
                default_shell_timeout = candidate
        return cls(
            registry=registry,
            github=github,
            default_model=default_model,
            default_timeout=default_timeout,
            default_shell_timeout=default_shell_timeout,
            # Shell stages write their FULL output as side items under this
            # (user-scoped) namespace; the dashboard reads them back.
            store=store,
            outputs_ns=user_scoped(user_id, ("pipeline", "outputs")),
            # Agent stages track their session ids here (per thread + stage)
            # so Stop can interrupt a session whose run was cancelled before
            # the id reached the graph state.
            sessions_ns=user_scoped(user_id, ("pipeline", "sessions")),
        )