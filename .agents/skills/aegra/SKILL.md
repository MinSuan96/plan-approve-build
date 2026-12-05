---
name: aegra
description: Use when deploying and managing self-hosted LangGraph agents,
  configuring authentication and authorization, building agent workflows with
  streaming and human-in-the-loop, managing threads and state persistence,
  scheduling cron jobs, or integrating with observability backends.
metadata:
  mintlify-proj: aegra
  version: "1.0"
---

# Aegra Skill

## Product summary

Aegra is an open-source, self-hosted Agent Protocol server for running LangGraph agents on your own infrastructure. It's a drop-in replacement for LangSmith Deployments with the same SDK and APIs. Agents are defined in `aegra.json` as graph imports; the server manages PostgreSQL persistence, streaming via SSE, authentication, and worker job queues. Key files: `aegra.json` (config), `.env` (secrets), `Dockerfile` (container image). CLI commands: `aegra init` (create project), `aegra dev` (local dev), `aegra serve` (production), `aegra up` (Docker Compose stack). Primary docs: https://docs.aegra.dev

## When to use

Reach for this skill when:
- **Deploying agents**: Setting up a production Aegra server, configuring PostgreSQL, Redis, and environment variables
- **Building workflows**: Creating LangGraph graphs with assistants, threads, runs, and state management
- **Streaming and real-time**: Implementing SSE streaming with multiple stream modes, reconnection, and custom events
- **Human-in-the-loop**: Adding approval gates, interrupts, and user intervention points to agent execution
- **Authentication**: Implementing JWT, OAuth, Firebase, or custom auth handlers for API access control
- **Scheduling**: Creating cron jobs to trigger agent runs on a schedule
- **Observability**: Configuring OpenTelemetry tracing to Langfuse, Phoenix, or other OTLP backends
- **Data persistence**: Using threads, checkpoints, and the semantic store for agent memory and knowledge retrieval
- **Custom routes**: Adding FastAPI endpoints alongside the Agent Protocol API

## Quick reference

### CLI commands

| Command | Purpose | When to use |
|---------|---------|------------|
| `aegra init` | Create new project | Starting a new agent project |
| `aegra dev` | Local dev with hot reload | Development; starts PostgreSQL automatically |
| `aegra serve` | Production server | PaaS, Docker, Kubernetes; requires external PostgreSQL |
| `aegra up` | Docker Compose stack | Self-hosted production; starts PostgreSQL + Redis + app |
| `aegra down` | Stop Compose services | Shutting down local or Docker stack |
| `aegra db upgrade` | Apply migrations | Multi-pod deployments; run before rolling out |

### Configuration file (aegra.json)

```json
{
  "graphs": {
    "agent": "./src/agent/graph.py:graph"
  },
  "auth": {
    "path": "./auth.py:auth"
  },
  "http": {
    "app": "./routes.py:app",
    "cors": {
      "allow_origins": ["https://example.com"]
    }
  },
  "store": {
    "index": {
      "dims": 1536,
      "embed": "openai:text-embedding-3-small"
    }
  },
  "checkpointer": {
    "durability": "async",
    "ttl": {
      "strategy": "delete",
      "default_ttl": 43200
    }
  }
}
```

### Environment variables (key ones)

| Variable | Purpose | Example |
|----------|---------|---------|
| `DATABASE_URL` | PostgreSQL connection | `postgresql://user:pass@host:5432/db` |
| `REDIS_BROKER_ENABLED` | Enable job queue | `true` (production) or `false` (dev) |
| `REDIS_URL` | Redis connection | `redis://host:6379/0` |
| `OPENAI_API_KEY` | LLM API key | `sk-...` |
| `AEGRA_CONFIG` | Config file path | `production.json` |
| `AEGRA_CHECKPOINT_DURABILITY` | Default checkpoint mode | `sync`, `async`, or `exit` |
| `AEGRA_THREAD_TTL` | Thread expiry (minutes) | `43200` (30 days) |

### Core API patterns

**Create and stream a run:**
```python
async for chunk in client.runs.stream(
    thread_id=thread_id,
    assistant_id="agent",
    input={"messages": [{"type": "human", "content": "Hello"}]},
    stream_mode=["values", "messages-tuple"],
):
    print(chunk)
```

**Create thread with metadata:**
```python
thread = await client.threads.create(
    metadata={"user_id": "alice", "session": "onboarding"}
)
```

**Get thread state:**
```python
state = await client.threads.get_state(thread_id)
print(state["values"])  # Current state
print(state["next"])    # Next nodes to execute
```

**Resume from interrupt:**
```python
async for chunk in client.runs.stream(
    thread_id=thread_id,
    assistant_id="agent",
    command={"resume": [{"type": "accept"}]},
):
    print(chunk)
```

**Create cron job:**
```python
cron = await client.crons.create(
    assistant_id="agent",
    schedule="0 9 * * *",  # 9 AM daily
    input={"messages": [{"type": "human", "content": "Daily report"}]},
)
```

## Decision guidance

### When to use each deployment command

| Scenario | Command | Why |
|----------|---------|-----|
| Local development | `aegra dev` | Auto-starts PostgreSQL, hot reload, no Redis needed |
| Self-hosted Docker | `aegra up` | Full stack (PostgreSQL + Redis + app) in Compose |
| PaaS (Railway, Render) | `aegra serve` | No Docker; you provide PostgreSQL and Redis |
| Kubernetes | `aegra serve` | In pod spec; external PostgreSQL and Redis |
| Single-instance prod | `aegra serve` + `REDIS_BROKER_ENABLED=false` | Runs execute in-process; no job queue |

### When to use each stream mode

| Mode | Use when | Example |
|------|----------|---------|
| `values` | You need full state snapshots | Rebuilding UI after each step |
| `updates` | You only want state deltas | Efficient incremental updates |
| `messages` | You want LLM tokens and tool calls | Real-time token streaming |
| `custom` | You emit custom data from nodes | Progress updates, debug info |
| `events` | You need fine-grained LangGraph events | Detailed tracing and debugging |

### When to use each checkpoint durability

| Mode | Latency | Recovery | Use when |
|------|---------|----------|----------|
| `sync` | Slower (wait per step) | Resumes from last completed step | You need strong consistency |
| `async` (default) | Faster (background writes) | Resumes from last finished checkpoint | Balanced for most workloads |
| `exit` | Fastest (one write at end) | Restarts from thread's last state | High-volume runs, no mid-run recovery |

### When to use factory vs static graphs

| Type | Use when | Example |
|------|----------|---------|
| Static graph | Graph logic is fixed | Standard chatbot, fixed tools |
| Factory function | Graph changes per request | User-specific tools, dynamic config |
| Factory with `ServerRuntime[T]` | Graph structure changes per user | Permission-based tool filtering |

## Workflow

### Deploy a new agent to production

1. **Create project locally**: `aegra init` → choose template → configure `.env` with API keys
2. **Build and test**: `aegra dev` → test at `http://localhost:2026/docs`
3. **Prepare config**: Update `aegra.json` with graphs, auth, CORS, store settings
4. **Set up database**: Create PostgreSQL instance (managed or self-hosted)
5. **Set up Redis**: Create Redis instance for job queue and SSE pub/sub
6. **Configure environment**: Set `DATABASE_URL`, `REDIS_URL`, `REDIS_BROKER_ENABLED=true`, API keys
7. **Deploy**: Use `aegra serve` in Docker, PaaS, or Kubernetes; or `aegra up` for Docker Compose
8. **Run migrations**: `aegra db upgrade` (or auto-runs on startup if `RUN_MIGRATIONS_ON_STARTUP=true`)
9. **Verify**: Check `/health`, `/ready`, `/live` endpoints; test with SDK or Agent Chat UI

### Add authentication to your server

1. **Create auth handler**: Write `auth.py` with `@auth.on` decorators for each resource (threads, assistants, crons)
2. **Register in config**: Set `auth.path` in `aegra.json`
3. **Test locally**: `aegra dev` → auth handlers are called on every request
4. **Deploy**: Redeploy with updated config; auth is enforced immediately

### Implement human-in-the-loop approval

1. **Add interrupt in graph**: Call `interrupt(payload)` at decision point; graph pauses
2. **Check thread status**: Poll `client.threads.get_state()` → look for `interrupts` field
3. **Show to user**: Display interrupt payload (what agent wants to do)
4. **Resume with command**: Call `client.runs.stream(..., command={"resume": [...]})` with user's choice
5. **Handle response types**: `accept`, `edit`, `response`, `ignore` → each maps to different graph path

### Set up semantic search in the store

1. **Configure in aegra.json**: Add `store.index` with `dims`, `embed` model, and `fields`
2. **Set API key**: Add embedding provider key to `.env` (e.g., `OPENAI_API_KEY`)
3. **Use in graph**: Call `store.put()` to save items; `store.search()` to query by meaning
4. **Verify**: Check that items are embedded and searchable via `/store/items/search` endpoint

### Schedule a recurring agent task

1. **Create cron**: `client.crons.create(assistant_id="agent", schedule="0 9 * * *", input={...})`
2. **Set webhook** (optional): Add `webhook` URL to receive run results
3. **Monitor**: Search crons with `client.crons.search()` → check `next_run_date`
4. **Update**: Modify schedule or input with `client.crons.update(cron_id, ...)`
5. **Delete**: `client.crons.delete(cron_id)` when no longer needed

## Common gotchas

- **Always install `aegra-cli`, not `aegra`**: The `aegra` package on PyPI is a wrapper that doesn't support version pinning.
- **PostgreSQL must have pgvector**: Use `pgvector/pgvector:pg18` image; Aegra won't start without it.
- **Redis is optional but recommended**: Without `REDIS_BROKER_ENABLED=true`, runs execute in-process and don't survive crashes.
- **Migrations hang on multi-pod startup**: Set `RUN_MIGRATIONS_ON_STARTUP=false` and run `aegra db upgrade` once per release from a Job or init container.
- **Thread IDs and assistant IDs are limited to 255 chars**: Longer values are rejected with 422 before hitting the database.
- **Checkpoint durability is per-run**: Set on the run, or via `AEGRA_CHECKPOINT_DURABILITY` env var, or `checkpointer.durability` in config. Runs don't inherit from crons.
- **Interrupts are not cooperative**: `cancel` and `interrupt` both stop the run immediately; the graph doesn't get a chance to clean up.
- **Cron metadata is not copied to runs**: Metadata on the cron is stored on the cron record only; runs fired by the cron don't inherit it.
- **Stateless runs delete their thread by default**: Pass `on_completion="keep"` to preserve the thread after a stateless run.
- **Auth handlers run once per resource**: A request touching multiple resources (e.g., creating a cron) checks auth for each one separately.
- **Custom routes don't get auth by default**: Set `http.enable_custom_route_auth=true` to require Aegra auth on FastAPI routes.
- **Webhook URLs are validated at creation time and before every call**: A URL that fails the policy check returns 422; loopback and private IPs are blocked by default.
- **Stream mode `debug` is always sent internally**: Only include it in `stream_mode` if you want to see checkpoint and task events.
- **SSE events are stored for 10 minutes**: After a run completes, you can reconnect with `Last-Event-ID` to resume streaming for 10 minutes.

## Verification checklist

Before deploying or submitting work:

- [ ] **Config is valid**: Run `aegra dev` or `aegra serve` locally; server starts without errors
- [ ] **Graphs load**: Check `/info` endpoint; all graphs are listed
- [ ] **Database is reachable**: `/health` returns 200 with all components healthy
- [ ] **Auth is configured** (if needed): Test with a token; verify handlers are called
- [ ] **Migrations are applied**: Check database schema; no "relation does not exist" errors
- [ ] **Environment variables are set**: All required keys (API keys, database URL, Redis URL) are present
- [ ] **Streaming works**: Test with `client.runs.stream()` → events arrive in real time
- [ ] **Threads persist**: Create a thread, run an agent, retrieve state → state is saved
- [ ] **Checkpoints work**: Resume from a checkpoint → run continues from that point
- [ ] **Interrupts work** (if using HITL): Trigger interrupt → thread status is `interrupted` → resume with command
- [ ] **Crons fire** (if using scheduling): Create cron → wait for next run time → check that run was created
- [ ] **Store works** (if using semantic search): Put an item → search by meaning → results are returned
- [ ] **Health checks pass**: `/health`, `/ready`, `/live` all return 200
- [ ] **Logs are clean**: No warnings about missing dependencies, unset variables, or failed imports

## Resources

- **Full documentation**: https://docs.aegra.dev/llms.txt — comprehensive page-by-page navigation for all agents
- **Configuration reference**: https://docs.aegra.dev/reference/configuration — complete aegra.json schema
- **API reference**: https://docs.aegra.dev/api-reference/assistants/list-assistants — REST endpoints for assistants, threads, runs, crons, store
- **Deployment guide**: https://docs.aegra.dev/guides/deployment — Docker, PaaS, Kubernetes, migrations

---

> For additional documentation and navigation, see: https://docs.aegra.dev/llms.txt