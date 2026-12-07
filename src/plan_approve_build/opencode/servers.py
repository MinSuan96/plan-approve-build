"""Server registry: which OpenCode server each pipeline role lives on.

Three roles, fixed by stage kind (the compiler's mapping):

- ``dev``        — plan / implement / verify / review / pr stages
- ``test``       — test stage (boots the issue's branch for manual testing)
- ``production`` — deploy stage (default target; the deploy stage can instead
                   target ``test`` via its config)

Entries live in the ``pipeline/servers`` store namespace (user-scoped), one
item per role key:

    {"url": "http://host:4097", "password": "...",   # serve password
     "workspace": "C:\\repos\\work"}                 # folder the repos live in

A server hosts a WORKSPACE (a folder containing many repos); which repo an
issue works on is an issue property (``state.repo``, picked on the new-issue
page), resolved as ``workspace + repo``. The legacy ``repo_directory`` field
is still read as the workspace fallback; ``base_branch`` is gone (the base
branch is auto-detected per repo).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

ROLES = ("dev", "test", "production")


@dataclass(frozen=True)
class ServerInfo:
    role: str
    url: str
    password: str | None = None
    workspace: str | None = None

    @classmethod
    def from_value(cls, role: str, value: dict[str, Any]) -> "ServerInfo":
        url = value.get("url")
        if not url:
            raise ValueError(f"server '{role}' has no url")
        workspace = value.get("workspace") or value.get("repo_directory")
        return cls(
            role=role,
            url=str(url),
            password=value.get("password"),
            workspace=str(workspace) if workspace else None,
        )


class ServerRegistry:
    """Role -> ServerInfo lookups with actionable errors."""

    def __init__(self, servers: dict[str, ServerInfo]):
        self._servers = dict(servers)

    def __bool__(self) -> bool:
        return bool(self._servers)

    def get(self, role: str) -> ServerInfo:
        info = self._servers.get(role)
        if info is None:
            known = ", ".join(sorted(self._servers)) or "none"
            raise LookupError(
                f"no OpenCode server configured for role '{role}' "
                f"(configured: {known}) — add it in the pipeline/servers store"
            )
        return info

    @classmethod
    async def from_store(cls, store: Any, user_id: str) -> "ServerRegistry":
        """Read ``pipeline/servers`` (user-scoped) — one fixed key per role."""
        from plan_approve_build.graph import user_scoped

        namespace = user_scoped(user_id, ("pipeline", "servers"))
        servers: dict[str, ServerInfo] = {}
        for role in ROLES:
            item = await store.aget(namespace, role)
            if item is not None and item.value:
                servers[role] = ServerInfo.from_value(role, item.value)
        return cls(servers)
