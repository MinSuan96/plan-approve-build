# Todo — MCP hard requirements (provisioning, verification, enforcement)

Status: **planned**. The system treats three MCP servers as hard requirements —
`pipeline`, `playwright`, `codegraph`. One is fully implemented; two have
entries in the project config but no provisioning/verification story. This
document records the gap and the acceptance criteria. See also
[setup.md §7](../setup.md#7-mcp-servers--requirements) (current state) and
[mcp-feature-additions.md](mcp-feature-additions.md) (new capabilities on the
same server).

## What exists today

| Server | What exists | What is missing |
| --- | --- | --- |
| `pipeline` (agent→system signal bus) | Implemented end-to-end: `pipeline_mcp` compose service (`docker-compose.override.yml`), the store-backed bus (`mcp_server.py` / `mcp_signals.py`), registration instructions in [setup.md §7](../setup.md#7-mcp-servers--requirements), fail-loud behavior (a stage without the bus times out and escalates with a message pointing at `opencode mcp list`) | Automated registration/verification per OpenCode server (today it is a manual one-time step per machine); no health gate before a run starts |
| `playwright` (test-stage UI checks) | Entry in the project `opencode.json` (`npx @playwright/mcp@latest --headless`); the test-stage prompt prefers browser checks and falls back to HTTP/CLI probes; a check that cannot run fails the stage | Per-testing-server provisioning/verification is NOT enforced; PAB cannot tell whether a testing server actually has Playwright; the "hard requirement" is aspirational, not checked anywhere |
| `codegraph` (agent code intelligence) | Entry in the project `opencode.json` (`codegraph serve --mcp`); the `codegraph` CLI is documented as optional tooling in setup.md | Per-repo/workspace indexing (`codegraph init`) is not set up anywhere; no verification that the server a stage runs against has an index for the issue's repo; no failure messaging when it is absent |

## Acceptance criteria

### pipeline

- [ ] A pre-flight check (dashboard Settings "test connection", or a run-start
      gate) verifies the pipeline MCP server is reachable from EACH registered
      OpenCode server, and surfaces a per-role result.
- [ ] The stage-timeout escalation message already points at `opencode mcp
      list`; extend it with the exact registration command (from setup.md) so
      the fix is one paste away.

### playwright

- [ ] Every OpenCode server registered with the `test` role is verified to have
      a connected `playwright` MCP server (Settings test-connection extended,
      or a probe at registration time).
- [ ] A test stage on a server WITHOUT playwright fails loudly with an
      actionable message ("register playwright MCP on the testing server — see
      docs/setup.md §7"), instead of silently degrading to non-browser probes.
      (Decision needed: degrade-with-warning vs hard-fail — the issue text
      says hard requirement, so hard-fail is the target; the fallback stays as
      an explicitly-configured opt-out at most.)
- [ ] The project `opencode.json` entry stays as the development-machine
      default; production/test servers get their own registration documented
      per machine.

### codegraph

- [ ] Each repo a pipeline issue can target has a `codegraph` index
      (`codegraph init` in the repo/workspace), and the document says who runs
      it (repo owner at clone time; a setup script is acceptable).
- [ ] Agents' `codegraph_explore` calls against a repo without an index get an
      actionable error (the tool itself should say `codegraph init`); the
      stage prompt mentions codegraph as the first-choice exploration tool.
- [ ] Verification: a settings-page or pre-flight probe reports per-repo index
      presence (nice-to-have, behind the playwright criteria).

## Security todo — hardcoded MCP token (blocks the above)

The committed files carry a hardcoded bearer token (`pab96`):

- `opencode.json` — the `pipeline` server entry's
  `Authorization: Bearer pab96` header (plus a machine-specific Tailscale URL).
- `docker-compose.override.yml` — `MCP_AUTH_TOKEN=pab96` on the `pipeline_mcp`
  service (the `.env.example` default is `change-me`; the override hardcodes
  the real value, so the stack's actual secret is in git history).

Fix:

- [ ] Move the token to an env/secret reference on both sides
      (`opencode.json`: `{env:PAB_MCP_TOKEN}` in the header — the pattern
      setup.md already documents; compose: `${MCP_AUTH_TOKEN:?...}` with the
      value from the root `.env`, which is gitignored).
- [ ] Rotate the token (it is in git history — treat it as compromised).
- [ ] Replace the committed `pipeline` entry's hardcoded URL with an
      env-reference or document per-machine override (the URL is
      deployment-specific, like the token).
- [ ] Add a check to the verification checklist (`docs/setup.md`): grep the
      committed files for literal tokens — none should remain.