<!-- CODEGRAPH_START -->
## CodeGraph

In repositories indexed by CodeGraph (a `.codegraph/` directory exists at the repo root), reach for it BEFORE grep/find or reading files when you need to understand or locate code:

- **MCP tool** (when available): `codegraph_codegraph_explore` answers most code questions in one call — the relevant symbols' verbatim source plus the call paths between them, including dynamic-dispatch hops grep can't follow. Name a file or symbol in the query to read its current line-numbered source. If it's listed but deferred, load it by name via tool search.
- **Shell** (always works): `codegraph explore "<symbol names or question>"` prints the same output.

If there is no `.codegraph/` directory, skip CodeGraph entirely — indexing is the user's decision.

OpenCode puts the MCP server's key in front of each tool's name, so it lists this tool as `codegraph_codegraph_explore` where other agents list `codegraph_explore`; if the server is registered under another key, that key replaces the first `codegraph_`.
<!-- CODEGRAPH_END -->

## Documentation search (QMD, optional)

QMD is an optional, on-device hybrid search engine over this repository's
curated Markdown (README, `docs/`, reports). When it is installed and
enabled on the host, use it for **prose** lookups — "what does the doc say
about X" — via the `qmd` MCP tools (`query`, `get`, `status`) or the
`qmd` CLI. Use **CodeGraph** (above) for **code** — symbols, call paths,
blast radius. QMD is OFF by default in `opencode.json`; if the tools are
absent, fall back to reading the docs directly. Setup and the pilot's exit
criteria: [docs/setup.md §11](docs/setup.md#11-optional-qmd-documentation-search-pilot).
