"""OpenCode server integration: HTTP client, server registry, pipeline services.

The pipeline talks to OpenCode servers over their HTTP API (verified against
opencode v2.5.0): sessions run the agents, the session-scoped shell route runs
the CI/deploy commands (so those stages get a visible session too), the
worktree API gives each issue its own checkout, and per-session permission
rulesets enforce review read-only-ness.

Authentication: ``opencode serve`` prints a server password at startup; the
API accepts HTTP Basic auth (``Authorization: Basic base64(opencode:<password>)``).
Passwords live in the ``pipeline/servers`` store namespace (see servers.py).
"""

from plan_approve_build.opencode.client import OpenCodeClient, OpenCodeError, parse_model_ref
from plan_approve_build.opencode.github import GitHubClient
from plan_approve_build.opencode.servers import ServerInfo, ServerRegistry
from plan_approve_build.opencode.services import GitHubConfig, PipelineServices

__all__ = [
    "GitHubClient",
    "GitHubConfig",
    "OpenCodeClient",
    "OpenCodeError",
    "PipelineServices",
    "ServerInfo",
    "ServerRegistry",
    "parse_model_ref",
]