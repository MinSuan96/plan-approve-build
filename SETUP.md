# Setup

Environment setup for **plan-approve-build**: Python dependencies via [uv](https://docs.astral.sh/uv/), plus OpenCode tooling — the official LangChain documentation MCP servers and the LangChain agent skills.

These instructions target **OpenCode** as the coding agent.

## 1. Python environment (uv)

The project uses [uv](https://docs.astral.sh/uv/) for dependency and virtual-environment management.

- **Dependencies**: `langgraph`, `langchain`, `langchain-anthropic` (top-level; everything else is pinned transitively in `uv.lock`)
- **Python**: 3.13, pinned in `.python-version`. A standard CPython build is used — the machine default is a free-threaded 3.14 build, which was avoided for wheel compatibility.
- **Files**: `pyproject.toml` and `uv.lock` (both committed)

### Restore and run

```sh
uv sync          # creates .venv (if missing) and installs the locked dependencies
uv run python    # run inside the project environment
```

### Add a dependency

```sh
uv add <package>
```

### Windows note: venv creation can fail (Defender vs. uv)

On Windows with antivirus real-time scanning (here: Windows Defender), `uv venv` — or the venv-creation step of `uv sync` — can fail intermittently with:

```text
error: Failed to update Windows PE resources: ...\Temp\.tmpXXXX\uv-trampoline-NNNN.exe
  Caused by: The system cannot open the device or file specified. (os error -2147024786)
```

Known issue: the AV scanner races with uv's exclusive re-open of the trampoline exe it just wrote ([astral-sh/uv#20792](https://github.com/astral-sh/uv/issues/20792)).

**Workaround**: pre-create the venv with the stdlib `venv` module (no trampolines involved), then let uv install into it:

```powershell
py -3.13 -m venv .venv
uv sync
```

This is how the current `.venv` was created.

### Ignored files

`.venv/` is self-ignoring (it contains its own `.gitignore`); the root `.gitignore` covers `__pycache__/` and `*.py[cod]`.

## 2. LangChain documentation MCP servers (OpenCode)

Two official MCP servers give the agent real-time access to LangChain content. They are registered in the project's OpenCode config — `opencode.json` at the repo root, committed to the repo — so they apply to **this project only** and travel with the clone: anyone who opens the project in OpenCode gets them with no install step.

| Server | URL | Covers |
| --- | --- | --- |
| `docs-langchain` | `https://docs.langchain.com/mcp` | Conceptual guides, how-tos, and tutorials for LangChain, LangGraph, and LangSmith |
| `reference-langchain` | `https://reference.langchain.com/mcp` | API reference: classes, methods, parameters, and signatures |

### Install (already done — the config file is committed)

To (re)add them, run from the project root. Note there is **no `--global` flag** — that would register them machine-wide in `~/.config/opencode/opencode.json` instead of in the project:

```sh
opencode mcp add docs-langchain --url https://docs.langchain.com/mcp
opencode mcp add reference-langchain --url https://reference.langchain.com/mcp
```

This writes remote-server entries under `mcp.servers` in the project's `opencode.json`:

```jsonc
{
  "mcp": {
    "servers": {
      "docs-langchain": {
        "type": "remote",
        "url": "https://docs.langchain.com/mcp"
      },
      "reference-langchain": {
        "type": "remote",
        "url": "https://reference.langchain.com/mcp"
      }
    }
  }
}
```

No sign-in is required (public docs servers). OpenCode hot-reloads config on save — no restart needed.

### Verify

```sh
opencode mcp list
```

Both servers should show `connected`. In a session, they expose doc search/retrieval tools (`docs-langchain`) and API symbol search/lookup tools (`reference-langchain`).

## 3. LangChain agent skills (OpenCode)

[langchain-ai/langchain-skills](https://github.com/langchain-ai/langchain-skills) provides agent skills for building LangChain/LangGraph/Deep Agents applications and for LangSmith tracing and evaluation. Installed **project-scoped** with the [skills](https://github.com/vercel-labs/skills) CLI:

```sh
npx skills add langchain-ai/langchain-skills --agent opencode --skill '*' --yes
```

- Skills land in `.agents/skills/` — a directory OpenCode discovers automatically — and are committed with the repo.
- `skills-lock.json` (committed) pins each skill to its upstream commit. Restore with `npx skills install`; update with `npx skills update`, then start a new session.
- OpenCode picks up new skills live; start a new session for a clean context.

### Installed skills

| Skill | Use for |
| --- | --- |
| `langchain-build-agent` | Building/modifying LLM apps with LangChain, LangGraph, and Deep Agents |
| `langchain-managed-deep-agents` | Managed Deep Agents in LangSmith (`mda` CLI) |
| `langchain-agent-tracing` | LangSmith tracing: instrumentation choice, threads, metadata, sampling, redaction |
| `langchain-agent-experiments` | Offline evals: datasets, evaluators, LLM-judge alignment, experiments |
| `langchain-eval-engineering` | Harbor benchmarks, Task Specs, synthetic data, verifiers |
| `langchain-agent-monitoring` | Production monitoring: online evaluators, alerts, failure analysis |

Note: the skills CLI's security audit (Snyk via skills.sh) flags some content patterns in these skills (e.g., instructions around `langsmith self-update`). Review at <https://skills.sh/langchain-ai/langchain-skills> if that matters to you.

Skills and MCP servers are configured independently — installing the skills does not register the MCP servers, and vice versa. Both are needed for the full setup.

## Verification checklist

```sh
uv run python -c "import langgraph, langchain, langchain_anthropic; print('python deps OK')"
opencode mcp list   # docs-langchain + reference-langchain connected
npx skills list     # 6 langchain-* skills, project scope
```

In an OpenCode session: ask it to look up LangGraph docs (the MCP tools should answer) or mention a skill topic such as tracing — the skill should be offered automatically.
