# Todo — performance improvements

Status: **planned**. A backlog of candidate performance areas with measurement
ideas. Nothing here is measured yet — the first step for any item is a
baseline measurement on a representative run (one issue, full pipeline, the
live stack). See [architecture.md](../architecture.md) for the mechanics each
item touches.

## Candidates

### 1. Signal-bus wait cadence

The node-side wait listens on the thread's Redis channel and re-reads the
store on every poke; without Redis it falls back to store polling (fallback
cadence = every 2nd 1s window — the old 2s poll).

- **Measure**: time from signal item write to node resume, with and without
  Redis, across the fallback windows.
- **Ideas**: shorter fallback chunks when the store read is cheap; a
  connection-count check on the poke listener; batching the halt-marker read
  into the same store call as the signal read (two reads per iteration today
  could be one).

### 2. Store write/read volume per node

Every node writes timeline events, session tracking, outputs side items, and
reads config/pins/repos. The store is Postgres-backed; volume grows with
issue count and stage count.

- **Measure**: store API calls per node (count via a logging store client in
  a live run), bytes per call.
- **Ideas**: coalesce small writes (timeline + tracking in one batch if the
  store API allows); lazy side-item writes (full outputs only when the
  dashboard asks); TTL/compaction for consumed signal items and stale
  registry entries (the sweep happens on issue delete — orphaned threads
  accumulate until then).

### 3. SSE fan-out & dashboard routes

The `/issues` and `/queue` pages use batched API routes (server-side
fan-out); the thread page streams one run's SSE. N concurrent issues × the
dashboard's polling = proportional store/Aegra load.

- **Measure**: Aegra API request rate with the dashboard open at concurrency
  1 vs N; route handler latency for `/api/issues` / `/api/queue`.
- **Ideas**: increase the threads-page poll interval when a run is
  `busy` with no pending interrupt; cache attention rows harder (already
  cached — verify hit rate); paginate earlier.

### 4. Queue tick interval & store polling

The dispatcher polls every `QUEUE_POLL_INTERVAL` (default 5s): read queue,
read concurrency, count active issues (thread list scan), then start.

- **Measure**: tick cost at queue depth 0 and depth N (the active-count scan
  is the expensive part — it lists threads).
- **Ideas**: skip the scan when the queue is empty and not paused (the common
  case); event-driven dispatch (a Redis poke on enqueue, like the signal
  bus) with the poll as fallback; cache the thread-status snapshot within a
  tick.

### 5. Per-node `sync_worktree` fetch overhead

Every work node fetches origin + `--ff-only` before running — a network round
trip per node even when nothing changed upstream.

- **Measure**: fetch duration per node on a quiet branch (no human pushes).
- **Ideas**: skip the fetch when the last fetch was < N seconds ago AND the
  node is a retry of the same round (the branch cannot have moved without a
  push, and pushes are PAB's own); keep the fetch on first-run-of-node and
  after gate rejects (the human may have pushed).

### 6. Shell-output collection

`run_shell_command` / `run_session_shell_command` collect full output by
following ~64KB cursor pages, capped at 4MB (store side items cap ~2MB with
a `truncated` marker). A chatty CI command means many sequential GETs.

- **Measure**: page count + wall time for a 4MB output; the GET-first
  recovery path's cost on a normal run (one extra GET per shell stage).
- **Ideas**: larger page size if the API allows; stop collecting early when
  the store cap is reached (the `truncated` marker already says so — the
  client could stop paging at ~2MB and save the round trips).

### 7. Timeline / checkpoint growth

`state.timeline` is append-only and checkpointed; every executor appends an
event, and checkpoints grow with rounds (reject loops, capped rounds,
escalations). Long-lived threads with many loops carry large checkpoints in
Postgres.

- **Measure**: checkpoint size growth per round on a loop-heavy thread.
- **Ideas**: cap timeline entries per stage (keep newest N + a summary count);
  move full outputs out of state sooner (already done via side items —
  verify no regression crept back); checkpoint compaction if Aegra exposes
  it.

### 8. GitHub mergeability polling

`mergeable_state` polls until GitHub's async computation settles (≤ 60s;
`"unknown"` past that). The merge node can spend up to a minute per merge.

- **Measure**: mergeability settle time distribution on real PRs.
- **Ideas**: webhook-driven settle notification (needs a public endpoint —
  likely out of scope); exponential backoff on the poll instead of fixed
  cadence; treat `"unknown"` past a shorter threshold as conflict-path
  retry (decision needed — correctness over latency).

### 9. Dashboard render performance

The issues list, thread page node panels (previous runs collapsed), and the
queue table re-render on every SSE event / poll.

- **Measure**: React DevTools profiler on the thread page during a live run;
  Lighthouse on `/issues` at 50+ issues.
- **Ideas**: memoize node panels by stage output identity; virtualize the
  issues list beyond ~100 rows; throttle SSE-driven re-renders to one per
  animation frame.

## Working agreement

Each item: (1) baseline measurement first, (2) a named test or a measured
before/after in the PR, (3) no change lands on a guess — the candidates above
are hypotheses, not findings.