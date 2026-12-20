# TODO — tracked follow-up ideas

Future-work ideas recorded so they are not lost. Each item gets its own file,
following the repo's [doc convention](../../README.md#doc-conventions): a
high-level "why" for humans, then a technical sketch grounded in the current
code for machines. **Nothing here is committed work** — pick an item, turn it
into an issue, and it goes through the pipeline like any other change.

| Todo | What it is | Status |
| --- | --- | --- |
| [mcp-feature-additions.md](mcp-feature-additions.md) | Extend the pipeline MCP server beyond stage reporting: agents asking questions, submitting multiple plans, attaching CI evidence during implement (so verify can go), and fetching issue-related information | proposed |
| [agents-handle-github-network.md](agents-handle-github-network.md) | Let the agents do the remaining GitHub network operations (merge, close, mergeability) instead of the pipeline holding a token — via a proxy or directly through the CLI | proposed |
| [test-coverage-everything.md](test-coverage-everything.md) | Tests for dashboard, backend, and agents — "literally everything": the inventory of what exists, the gaps, and the proposed shape | proposed |
| [performance-improvements.md](performance-improvements.md) | The known performance observations recorded in the codebase (serialized state reads, cold-list fan-out, sweep costs, wait pacing, output pagination) with current mitigations and candidate improvements | proposed |

Related reading:

- The signal bus the first item extends: [../architecture.md §6 — the reporting contract](../architecture.md#the-reporting-contract-the-mcp-signal-bus)
- The git/network ops the second item moves: [../architecture.md §6–§7](../architecture.md#7-git--workspace-lifecycle)
- The test inventory the third item expands: [../architecture.md §12](../architecture.md#12-testing-strategy)
- The mechanisms the fourth item measures: [../architecture.md §1](../architecture.md#1-system-overview), [§9](../architecture.md#9-store-layout), [§10](../architecture.md#10-dashboard)

Back to the root: [../../README.md](../../README.md)
