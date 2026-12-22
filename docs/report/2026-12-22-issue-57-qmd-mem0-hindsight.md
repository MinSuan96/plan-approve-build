# Research report — QMD, Mem0, and Hindsight evaluation for PAB (issue 57)

- **Date:** 2026-12-22
- **Repositories inspected:** [tobi/qmd](https://github.com/tobi/qmd) (npm [`@tobilu/qmd`](https://www.npmjs.com/package/@tobilu/qmd)), [mem0ai/mem0](https://github.com/mem0ai/mem0) (npm [`@mem0/opencode-plugin`](https://www.npmjs.com/package/@mem0/opencode-plugin)), [hindsightai/hindsight](https://github.com/hindsightai/hindsight)
- **Versions observed:** `@tobilu/qmd` v2.9.0 · `@mem0/opencode-plugin` 0.4.1 (the in-repo plugin README still prints 0.3.0) · Hindsight `v1.4.0` (released 2026-12-21)
- **Licenses:** QMD MIT · Mem0 Apache-2.0 · Hindsight MIT
- **Scope:** research, plus the optional QMD pilot this issue commits (a disabled-by-default `qmd` entry in `opencode.json`, setup instructions, agent guidance, and a pinning test). No PAB pipeline code, config schema, store layout, or test-suite change beyond that pin.

These are three different tools, not three flavors of "agent memory":

| Tool | What it is | What it is NOT |
|---|---|---|
| **QMD** | an on-device hybrid search engine over curated Markdown (BM25 + vector + local LLM reranking) | a memory system — it stores nothing new, it only finds what is already on disk |
| **Mem0** | a persistent memory layer for agents (hosted service + self-hostable OSS) with a native OpenCode plugin | a search engine — it extracts and retains facts across sessions |
| **Hindsight** | a self-hostable agent-memory system with strict per-repo/per-project banks and a coding-agents integration | a drop-in library — it is a server with its own database and LLM provider |

## Recommendation

The integration boundary for all three is the **OpenCode server/tool layer**, not PAB's graph or store. PAB's Aegra nodes never talk to an LLM directly; they drive OpenCode servers (`run_stage_agent` creates or resumes a named session, registers it on the pipeline MCP signal bus, and waits for the `pipeline_*` report). PAB already owns issue state, checkpoints, queues, gates, retries, sessions, and evidence through Aegra/PostgreSQL/Redis. These tools should supplement agent context only — never become the source of truth.

Recommended order:

1. **Record this comparison** (this document) — PAB already uses dated research reports for architecture decisions, and three overlapping tools should not be treated as one vague "memory feature".
2. **Pilot QMD first** — the lowest-risk option: an optional local documentation-search sidecar. The pilot configuration is committed in this issue (disabled by default).
3. **If cross-session project memory still proves valuable, choose ONE memory system:**
   - Prefer **Hindsight** for PAB: self-hostable, strict per-repo/per-project banks, memory-defense/redaction, and a coding-agent integration aimed exactly at OpenCode/OpenCode 2.
   - Consider **Mem0** instead if managed convenience and its OpenCode plugin matter more than self-hosted control.
4. **Do not run Mem0 and Hindsight simultaneously at first** — their value overlaps, and two memory writers make contamination, retention, and debugging harder.

## 1. What each tool is and the problem it solves

### QMD — "Query Markup Documents" (tobi/qmd)

QMD is an on-device search engine for Markdown: notes, documentation, meeting transcripts, knowledge bases. It combines BM25 full-text search, vector semantic search, and HyDE/query expansion, fuses the results with reciprocal rank fusion, and re-ranks with a local LLM — all running locally via node-llama-cpp GGUF models (defaults: `embeddinggemma-300M` for embeddings, `Qwen3-Reranker-0.6B` for reranking, a 1.7B query-expansion model). It ships a CLI (collections, contexts, `search`/`vsearch`/`query`, `get`/`multi-get`, `update`, `embed`, `status`, `doctor`) and an MCP server exposing `query`, `get`, `multi_get`, `status`, and `metadata`; the server is stdio by default, with an optional HTTP daemon (`qmd mcp --http`, localhost:8181) for a shared long-lived server that avoids reloading the models per client. Output formats (`--json`, `--files`, `--min-score`) are explicitly designed for agentic workflows.

**Problem it solves:** agents repeatedly re-grep and re-discover the same documentation and reports. QMD turns curated prose into a fast local hybrid-search index, on the machine, with nothing sent to a remote service.

**PAB fit:** this repository's `README.md`, `docs/`, and `docs/report/` are exactly the curated prose it indexes well. It complements — it does not replace — CodeGraph: QMD for prose, CodeGraph for code symbols and call paths.

### Mem0 (mem0ai/mem0)

Mem0 is a persistent memory layer for AI agents: add/search/list/update/delete memory operations, entity-aware retrieval, a hosted service (app.mem0.ai), and a self-hostable open-source stack in the repository. The OpenCode integration is a **native plugin** (`@mem0/opencode-plugin`, installed with `opencode plugin @mem0/opencode-plugin`, requiring `MEM0_API_KEY` for the hosted service): 10 memory tools (`add_memory`, `search_memories`, `get_memories`, `get_memory`, `update_memory`, `delete_memory`, `delete_all_memories`, `delete_entities`, `list_entities`, `get_event_status`), lifecycle hooks (auto-search on session start and before each prompt, error-memory lookup, compaction context, secret redaction, and shell exports of `MEM0_USER_ID`/`MEM0_APP_ID`/`MEM0_SESSION_ID`/`MEM0_BRANCH`), 7 `/mem0-*` skills, and three scopes — `project` (default; user + app identity), `session` (adds a run identity), and `global` (user-wide). Automatic capture saves every third qualifying user prompt (redacted) and is documented as explicitly NOT a complete transcript recorder.

**Problem it solves:** agent decisions, preferences, and learnings disappear when a session ends. Mem0 retains selected facts and retrieves them semantically in later sessions.

**PAB fit:** the plugin maps naturally onto PAB's existing identifiers (user/app/run → PAB's user, repository, session/run), and it is the least-PAB-code-change option of the three. Hosted usage sends potentially sensitive repository context outside the machine; the self-hosted OSS stack adds LLM + embedder + vector-store operations to run.

### Hindsight (hindsightai/hindsight)

Hindsight is an agent-memory system built around temporal, semantic, and entity representations, with three operations — **retain**, **recall**, **reflect**. The unit of isolation is the **memory bank**: a strictly isolated store per user, agent, or project (no cross-bank leakage), creatable from templates and carrying disposition traits. An opt-in **Memory Defense** policy scans every retain against 45 secret/PII patterns and redacts (`[REDACTED:github_token]`) or blocks the item before it reaches storage. Deployment is a server: Docker (embedded Postgres; API on 8888, UI on 9999), external PostgreSQL, pip (`hindsight-api`), Helm, or managed Hindsight Cloud; it works with 25+ LLM providers including fully local ones (ollama, lmstudio, llamacpp).

Its **coding-agents** integration (`@vectorize-io/hindsight-coding-agents`) is aimed exactly at PAB's setup: `npx @vectorize-io/hindsight-coding-agents install opencode` (or `opencode2` for the OpenCode v2 binary) wires a **per-repo bank built automatically from git history and past sessions**, injected into the agent as it starts working, with `hindsight_search_pages`/`hindsight_list_pages`/`hindsight_read_page` tools and a `hindsight` MCP registration. Ingestion is automatic — there is no setup command; a repo's git history and conversations flow into its bank in the background.

**Problem it solves:** long-lived projects lose the "why" — the decision, constraint, or prior investigation behind current code. Hindsight turns repository history and prior agent sessions into searchable project memory.

**PAB fit:** the bank model matches PAB's multi-worktree/multi-user model better than a single global memory pool. It is the heaviest option: a server, a database, an LLM provider, backups, upgrades. Its benchmark claims (LongMemEval state-of-the-art, independently reproduced by Virginia Tech's Sanghani Center and The Washington Post; vendor-reported sdebench numbers for opencode: 1.20 → 0.80 corrections/task, $0.634 → $0.553 cost/task, mean of 3 runs) are not PAB-specific evidence.

## 2. How they could be used in PAB

The integration boundary is the OpenCode layer, per host:

- **QMD** — a sidecar on each OpenCode host: the CLI plus an optional MCP entry in `opencode.json`. Committed in this issue, **disabled by default**; enabling is a deliberate per-host choice ([setup §11](../setup.md#11-optional-qmd-documentation-search-pilot)).
- **Hindsight** — a pinned self-hosted server beside (not inside) the core PAB stack, plus the coding-agents installer on each OpenCode host. Procedure in §4 below.
- **Mem0** — the OpenCode plugin per host (hosted or self-hosted). Documented fallback, not a parallel rollout.

None of them may write PAB state: Aegra/PostgreSQL/Redis remain authoritative for issue execution, gates, evidence, and pipeline outcomes, and the pipeline MCP reporting contract is unchanged. A memory/search outage must degrade to "no memory / no extra search" — never break a stage.

## 3. Benefits and downsides for PAB

### QMD

| Benefits | Downsides / risks |
|---|---|
| Fast local hybrid retrieval over README/docs/reports, no remote service, nothing leaves the machine | Retrieval, not memory — it does not reduce repeated discovery of code or decisions |
| Improves grounding for documentation questions; agent-friendly `--json`/MCP output | Local GGUF models consume disk/CPU/RAM; a stdio MCP client reloads the models per session |
| Clean complement to CodeGraph (prose vs code) — no duplicated value if scoped | Index can go stale across branches/worktrees; needs the canonical-checkout + refresh policy in setup §11 |
| Optional and off by default; no startup dependency, no hard install requirement | A broad collection can silently index secrets or generated files if curated carelessly (mitigated by the `**/*.md` mask + built-in exclusions) |
| Single npm package, MIT, simple ops (install, `update`, `embed`) | Upstream MCP has concurrency/model-loading quirks (the HTTP daemon exists precisely to avoid repeated model loads) |

### Mem0

| Benefits | Downsides / risks |
|---|---|
| Native OpenCode plugin: memory tools + lifecycle hooks with almost no PAB code change | Hosted usage sends potentially sensitive repository context outside the machine |
| `project`/`session`/`global` scopes map onto PAB's user/repo/run identifiers | Self-hosting the OSS stack adds LLM + embedder + vector-store operations |
| Secret-redaction hook on capture; explicit delete/forget tooling | Memory extraction adds latency and cost; auto-capture retains every third qualifying prompt |
| Persistent cross-session memory with minimal setup | Automatic writes can retain incorrect or stale facts that influence later sessions |
| | Plugin is young (0.x); OpenCode v1/v2 compatibility must be verified against the installed major |
| | Shared or mis-scoped identities can leak memory between users, repositories, or issue worktrees |

### Hindsight

| Benefits | Downsides / risks |
|---|---|
| Self-hostable (MIT) with strict per-repo/per-project banks — no cross-bank leakage | Heaviest option: server + database + LLM provider + backups + upgrades |
| Memory Defense (45 secret/PII patterns, redact or block before storage) is purpose-built for this risk | Automatic git/session ingestion can contaminate a bank with ephemeral or sensitive data |
| Coding-agent integration aimed at OpenCode/OpenCode 2; per-repo bank built from git history + sessions and injected at session start | Configuration lives in user/host configuration rather than the repository — deployment must be deliberate and reproducible |
| Banks give clean tenant separation for PAB's multi-worktree/multi-user model | Published benchmark improvements are vendor-reported and not PAB-specific |
| Recall of prior project decisions at session start directly attacks PAB's repeated-discovery cost | A Hindsight outage must degrade to "no memory" — the fail-open discipline is on PAB's operators, not the tool |

## 4. Decision — what PAB does

1. **QMD: adopt as an optional documentation-search sidecar (pilot, this issue).** Committed: a disabled-by-default `qmd` entry in `opencode.json`, setup instructions ([setup §11](../setup.md#11-optional-qmd-documentation-search-pilot)), agent guidance (root `AGENTS.md`), and a pinning test (`tests/test_opencode_qmd_entry.py`). Enable per host; verdict against the §5 exit criteria.
2. **Hindsight: the next pilot, only after the QMD pilot establishes the operational pattern.** Procedure:
   1. Deploy a pinned self-hosted Hindsight server beside the core PAB stack; prefer external PostgreSQL over the embedded default for anything beyond a single-machine trial.
   2. Configure an approved LLM provider, API authentication, strict bank isolation, and Memory Defense **before enabling writes**.
   3. On each OpenCode host, run the upstream coding-agents installer for the OpenCode major version in use — `npx @vectorize-io/hindsight-coding-agents install opencode` (or `opencode2`) — pointing at the self-hosted API (`--server self-hosted`).
   4. Configure opt-in behavior explicitly: require a Git repository; map the canonical checkout and the issue-worktree path patterns to the intended bank; prevent temporary worktrees and unrelated repositories from creating banks; use separate banks/users for genuinely separate tenants.
   5. Pilot one repository and one ordinary issue through plan/implement/review; verify memory helps without interfering with pipeline MCP registration, stage reports, retries, cancellation, or model selection.
   6. Record the result in this report; decide keep / disable / replace with Mem0.
3. **Mem0: keep as the documented alternative, not a parallel rollout.** If the Hindsight pilot is rejected, repeat the same controlled pilot with the Mem0 OpenCode plugin (self-hosted OSS stack if repository data cannot leave the infrastructure). Verify plugin compatibility with the deployed OpenCode major version, enforce project/user/run scoping, and test deletion/retention.
4. **Do not run Mem0 and Hindsight simultaneously at first.**
5. **No deep PAB integration at this stage.** No memory clients in `PipelineServices`, no memory stages in `PipelineConfig`, no memory writes into Aegra state — the external OpenCode-side integration is sufficient for evaluation and keeps the failure domain separate. If a later pilot demonstrates value, the controlled design is:
   - add optional memory/search configuration under the existing pipeline metadata/store pattern;
   - resolve it in `src/plan_approve_build/opencode/services.py`;
   - inject bounded, redacted recall context into stage prompts through `src/plan_approve_build/nodes/prompts.py` and `run_stage_agent` in `src/plan_approve_build/nodes/agents.py`;
   - persist only curated stage outcomes — never raw transcripts — after a successful structured report;
   - namespace by user, repository, issue, stage, and run;
   - make recall/write failures non-fatal and time-bounded;
   - add audit metadata showing whether memory was used;
   - keep pipeline MCP reports authoritative.

## 5. Pilot exit criteria

**QMD** (verdict to be recorded in this report once a host enables it):

- a known documentation query returns the correct source;
- stage execution is unaffected when QMD is absent or disabled;
- measured query latency and stage duration are no worse than baseline;
- no secrets are indexed (mask + exclusions audited).

**Hindsight:**

- a prior decision is recalled in a later session;
- banks remain isolated across users/repositories/worktrees;
- no secret or generated file is retained;
- a Hindsight outage degrades to "no memory" rather than breaking stage reporting.

## Sources

Upstream, inspected 2026-12-22:

- QMD repository and README: <https://github.com/tobi/qmd>
- `@tobilu/qmd` v2.9.0 on npm (MIT, Node >= 22): <https://www.npmjs.com/package/@tobilu/qmd>
- Mem0 repository (Apache-2.0): <https://github.com/mem0ai/mem0>
- Mem0 OpenCode plugin README: <https://github.com/mem0ai/mem0/blob/main/integrations/opencode-plugin/README.md>
- `@mem0/opencode-plugin` 0.4.1 on npm: <https://www.npmjs.com/package/@mem0/opencode-plugin>
- Hindsight repository (MIT): <https://github.com/hindsightai/hindsight>
- Hindsight `v1.4.0` release (2026-12-21): <https://github.com/hindsightai/hindsight/releases/tag/v1.4.0>
- Hindsight coding-agents integration: <https://hindsight.ai/oss/sdks/integrations/coding-agents>
- Hindsight memory defense: <https://hindsight.ai/oss/developer/memory-defense>
- Paper: <https://arxiv.org/abs/2512.12818> · Benchmarks: <https://benchmarks.hindsight.ai/>

PAB context:

- Sibling evaluation: [2026-12-22-issue-56-tencentdb-agent-memory.md](2026-12-22-issue-56-tencentdb-agent-memory.md)
- `README.md`, `docs/setup.md` (§2, §5, §11), `opencode.json`, root `AGENTS.md`
- `src/plan_approve_build/nodes/agents.py` (`run_stage_agent`), `docs/architecture.md` (§6 — the reporting contract)
