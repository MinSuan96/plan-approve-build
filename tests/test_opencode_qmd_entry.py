"""The committed ``opencode.json`` ships the QMD documentation-search MCP
entry OFF by default (issue #57 pilot) — an absent global QMD install must
never make OpenCode attempt to spawn it. OpenCode v2 keeps a configured
server from connecting via the ``disabled`` key (the v2 config schema has
no ``enabled`` property on MCP entries and rejects unknown ones, so an
``"enabled": false`` entry is ignored and the server is still
spawn-attempted — it shows ``failed`` in ``opencode mcp list`` when the
binary is missing). This test pins that invariant: the entry exists, is
the local ``qmd mcp`` server, carries ``disabled: true``, and carries no
dead ``enabled`` key (docs/setup.md §11). Enabling is a per-host choice —
flipping ``disabled`` to false — so committing it on would make QMD a hard
dependency of every OpenCode server in the stack.
"""

from __future__ import annotations

import json
from pathlib import Path

_OPENCODE_JSON = Path(__file__).resolve().parents[1] / "opencode.json"


def test_qmd_mcp_entry_present_and_disabled() -> None:
    config = json.loads(_OPENCODE_JSON.read_text(encoding="utf-8"))
    servers = config.get("mcp", {}).get("servers", {})
    qmd = servers.get("qmd")
    assert qmd is not None, (
        "opencode.json lost its `qmd` MCP entry — the optional QMD pilot "
        "needs the off-by-default entry (docs/setup.md §11)"
    )
    assert qmd.get("type") == "local", (
        "the `qmd` entry must be a local `qmd mcp` server unless a host "
        "deliberately repoints it at a shared HTTP daemon"
    )
    assert qmd.get("command")[:2] == ["qmd", "mcp"], (
        "the `qmd` entry must launch `qmd mcp` (stdio transport)"
    )
    assert qmd.get("disabled") is True, (
        "the `qmd` MCP entry must stay off by default — OpenCode v2 keeps a "
        "configured server from connecting via `disabled: true` "
        "(docs/setup.md §11)"
    )
    assert "enabled" not in qmd, (
        "the `qmd` entry must not carry an `enabled` key — OpenCode v2's "
        "config schema has no such property on MCP entries and ignores it, "
        "so the server would still be spawn-attempted"
    )
