# Research report — TencentDB Agent Memory evaluation for PAB (issue 56)

- **Date:** 2026-12-22
- **Repository inspected:** <https://github.com/TencentCloud/TencentDB-Agent-Memory>
- **Upstream default branch:** `feat/server_team`
- **Latest release observed:** `v2.0.4` (published 2026-11-19)
- **License:** MIT
- **Scope:** research only. This document is the issue's single change; it does not add or change PAB code, configuration, dependencies, Docker files, or tests.

## Recommendation

TencentDB Agent Memory is technically usable with PAB as an **external sidecar** for the OpenCode servers, but it is not a drop-in replacement for PAB state or pipeline orchestration. The practical integration point is the OpenCode server's model provider: PAB itself does not call an LLM directly.

I recommend a **limited pilot** before broader adoption. The pilot should prove that PAB's headless, programmatically created/resumed sessions can bind to a Team/Agent/Task without the upstream OpenCode adapter's interactive picker, and that the pipeline MCP signal bus still works normally. Per-issue/per-stage Task mapping or direct PAB-to-MemoryCore API calls would be a later, moderate-to-high-effort change.

## 1. What the linked repository is

TencentDB Agent Memory is a TencentCloud open-source project for **team-level memory across AI agents and frameworks**. It packages conversations, documents, code knowledge, and reusable workflows into governed memory assets that can be shared with multiple agents instead of being trapped in one chat session.

The repository provides:

- **Chat Memory**: raw conversations (L0) are distilled into atomic facts (L1), scenario context (L2), and persona/core context (L3).
- **Skill**: versioned, reusable workflows extracted from conversations or tool use, with resources, trigger boundaries, steps, and validation rules.
- **LLM-Wiki**: documentation converted into structured pages with a link graph.
- **CodeGraph**: code indexing for symbols, files, call relationships, and impact paths.
- **MemoryCore**: the memory/data-plane service for storage, retrieval, and processing.
- **Memory Hub/Panel**: web control plane for teams, agents, assets, sharing, ownership, versions, and ACLs.
- **MemoryKnowledge**: the Wiki/CodeGraph service.
- **MemoryProxy**: an LLM request proxy that authenticates a session, binds Team/Agent/Task, injects selected memory/skills/knowledge, records conversations, and forwards requests to the configured upstream model.

The recommended local deployment is a one-command three-container stack: MemoryCore, Memory Hub (Panel + Knowledge), and MemoryProxy. Default ports are 8420, 8125/8424, and 8096. SQLite is the default storage backend; the MongoDB backend is optional and documented as experimental.

## 2. What it does

The project's goal is to reduce repeated agent work: context that has already been explained should not need to be repeated in every new session, documents already read should not be re-ingested from scratch, and a proven workflow should not need to be rediscovered.

It does this by turning work output into reusable assets:

1. **Capture and distill**: conversations are stored as L0 and asynchronously distilled into more useful layers.
2. **Organize knowledge**: documents become Wiki pages; repositories become CodeGraph indexes.
3. **Control access**: assets have owners, visibility (`private`, `team`, `restricted`, or agent-targeted), versions, and bindings to particular agents.
4. **Inject on demand**: the proxy can blend an agent's L2/L3 memory, skills, and knowledge into a request, while knowledge tools remain available for targeted lookup instead of wholesale prompt stuffing.
5. **Cold-start a team**: existing documents, codebases, and supported client conversations can be imported so new agents start from accumulated experience.

In short, it is a memory/knowledge control plane plus retrieval/injection proxy — not an agent framework, workflow engine, or pipeline scheduler.

## 3. Can PAB use it?

**Yes, but at the OpenCode/provider boundary rather than inside PAB's graph.** PAB's Aegra nodes do not talk to an LLM directly. They use `OpenCodeClient` against separate `dev`, `testing`, and `production` OpenCode servers. `run_stage_agent` creates or resumes a named OpenCode session, registers it with the pipeline MCP signal bus, sends the stage prompt, and waits for the agent's `pipeline_*` report.

That architecture matters:

- PAB already owns durable issue state, checkpoints, queues, gates, retries, and evidence through Aegra/PostgreSQL/Redis. Agent Memory should supplement that state, not replace it.
- The cleanest external integration is to point a selected OpenCode server's OpenAI-compatible provider at MemoryProxy. Upstream ships an OpenCode adapter for exactly this traffic path, so no PAB source change is required for a sidecar pilot.
- PAB already uses CodeGraph for per-worktree code intelligence. Adding upstream CodeGraph may duplicate value; the first pilot should focus on cross-session memory, skills, and documents rather than rebuilding PAB's existing code context.
- The main compatibility risk is identity. Upstream's OpenCode adapter first run uses an interactive Team → Agent → Task picker, while PAB sessions are headless and created/resumed programmatically. Upstream also documents a generic header pre-select path (`x-team-id`, `x-agent-id`, `x-task-id`, and `x-conversation-id`), so static identity binding may work. The pilot must verify this for PAB's OpenCode version and provider configuration before relying on it.

Two integration levels are possible:

1. **External sidecar pilot (recommended):** deploy the memory stack beside the OpenCode hosts, provision identities, route selected provider traffic through MemoryProxy, and leave PAB unchanged.
2. **Deep integration (future):** call MemoryCore/Knowledge APIs from PAB for explicit recall/capture, or map every issue/stage to upstream Team/Agent/Task objects. This would require new PAB code, identity plumbing, error handling, and governance decisions.

## 4. Benefits and downsides for PAB

| Benefits | Downsides / risks |
|---|---|
| Persistent context across OpenCode sessions and agent roles, reducing repeated project explanation. | Adds a three-service stack with its own storage, credentials, backups, upgrades, and monitoring. |
| Reusable skills and governed team sharing can make successful workflows available to later agents. | MemoryProxy sits in the model request path, adding latency and a new failure domain for every stage that uses it. |
| Wiki and selective knowledge injection can reduce repeated document discovery. | Full prompts/completions and tool/code context may be recorded, so data retention, secrets, and prompt-injection review are required. |
| Ownership, version, visibility, and ACL controls can make shared memory auditable. | Stale, incorrect, or injected malicious memory can contaminate later runs and increase token cost. |
| Cold-start import can seed useful documents/code assets instead of forcing every issue to rediscover them. | Headless PAB sessions may not satisfy the upstream adapter's interactive session binding; provider/model/auto-model behavior needs validation. |
| The same memory can serve multiple agents/frameworks, not only one OpenCode session. | Upstream is evolving quickly; the benchmark is vendor-reported and not PAB-specific evidence, and the MongoDB backend is experimental. |
| It can complement, rather than replace, PAB's existing durable pipeline state. | Some value overlaps with PAB's current CodeGraph and evidence/session tracking, so benefit must be measured rather than assumed. |

The most important PAB-specific caution is reliability: a memory outage or bad binding can affect many stages. The pilot should therefore be limited, observable, and easy to bypass by restoring the original provider configuration.

## 5. Implementation complexity and changes needed

Complexity estimates:

- **This research document:** low.
- **External sidecar pilot for selected OpenCode servers:** low-to-moderate operations effort, with no PAB source change, assuming static identity/header binding works.
- **Per-issue/per-stage Task binding, direct API recall/capture, dashboard integration, or production-grade failover:** moderate-to-high, because PAB would need new code and identity/state mapping.

Brief changes needed for a real sidecar pilot:

1. Deploy the upstream memory stack separately from PAB's compose stack.
2. Provision the team, business user, and agents (and optionally tasks) in the Panel.
3. Import only documents/code assets that are actually useful; avoid duplicate CodeGraph ingestion at first.
4. Configure the selected OpenCode server's provider to use MemoryProxy and verify headless session binding.
5. Run one controlled PAB issue through plan/implement/review and confirm the pipeline MCP signal bus and stage reports still behave normally.

None of those changes belongs in issue 56: the constraint is a single document change with no code.

## Sources

Upstream inspected on 2026-12-22:

- Repository README: <https://github.com/TencentCloud/TencentDB-Agent-Memory/blob/feat/server_team/README.md>
- Installation guide: <https://github.com/TencentCloud/TencentDB-Agent-Memory/blob/feat/server_team/INSTALL.md>
- Three-container local deployment: <https://github.com/TencentCloud/TencentDB-Agent-Memory/tree/feat/server_team/deploy/global-images>
- Client adapters and header pre-select: <https://github.com/TencentCloud/TencentDB-Agent-Memory/tree/feat/server_team/agents>
- OpenCode adapter: <https://github.com/TencentCloud/TencentDB-Agent-Memory/blob/feat/server_team/adapters/opencode/README.md>
- `v2.0.4` release: <https://github.com/TencentCloud/TencentDB-Agent-Memory/releases/tag/v2.0.4>

PAB context:

- `README.md`
- `docs/setup.md`
- `docs/architecture.md` (§1, §6, §8)
- `src/plan_approve_build/nodes/agents.py` (`run_stage_agent`)
- `src/plan_approve_build/opencode/client.py` (`OpenCodeClient`)
