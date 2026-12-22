"""The committed ``opencode.json`` ships the QMD documentation-search MCP
entry DISABLED by default (issue #57 pilot) — an absent global QMD install
must never break OpenCode startup or a stage. This test pins that invariant:
the entry exists, is the local ``qmd mcp`` server, and stays off unless a
host enables it deliberately (docs/setup.md §11). Enabling is a per-host
choice; committing it enabled would make QMD a hard dependency of every
OpenCode server in the stack.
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
        "needs the disabled-by-default entry (docs/setup.md §11)"
    )
    assert qmd.get("type") == "local", (
        "the `qmd` entry must be a local `qmd mcp` server unless a host "
        "deliberately repoints it at a shared HTTP daemon"
    )
    assert qmd.get("command")[:2] == ["qmd", "mcp"], (
        "the `qmd` entry must launch `qmd mcp` (stdio transport)"
    )
    assert qmd.get("enabled") is False, (
        "the `qmd` MCP entry must stay disabled by default — enabling it "
        "is a deliberate per-host choice (docs/setup.md §11)"
    )
