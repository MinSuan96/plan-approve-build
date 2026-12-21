# TODO — performance improvements

The known performance observations recorded in the codebase, collected in one
place: what is slow, what mitigates it today, and what a future issue could
attack. **No new measurements are claimed here** — every item is an observation
already documented in [../architecture.md §1](../architecture.md#1-system-overview)
(the issue queue), [§9](../architecture.md#9-store-layout) (store layout), or
[§10](../architecture.md#10-dashboard) (dashboard); any work item should start
by measuring the current state before changing anything.

## Why (high level)

The system's hot paths are all reads against the Aegra store and the thread
states — and Aegra serializes state reads at a bounded throughput (~45 ms
each, as recorded in the store-layout reference). Every mechanism below exists
because of that constraint: derived indexes instead of fan-out, capped sweeps
instead of unbounded scans, event-driven wakes instead of polling. The
mitigations work — the cold-list-seconds problem is solved — but several of
them are *caches over a slow source* rather than fixes to the source, and a
few (the sweep costs, the pagination) are load-bearing workarounds that an
upstream change or a design tweak could remove. This file is the backlog for
"make it faster without breaking the invariants."

## 1. Serialized state reads (~45 ms each) — the root constraint

- **What is slow**: Aegra serves thread-state reads at a bounded, serialized
  throughput (~45 ms each — the figure recorded in §9's thread-mirror entry).
  Any code path that reads N thread states pays N × 45 ms; this is what made
  the cold `/api/issues` take seconds and what made the worker's slot count
  expensive under load.
- **Current mitigation**: never fan out. The **thread mirror**
  (`pipeline/threads`) and the **draft index** (`pipeline/drafts`) are derived
  store indexes so listing EVERY issue costs ONE store search (§1, §9); the
  worker's reconcile passes converge them every tick; writers upsert their own
  items synchronously.
- **Candidate improvement**: (a) ask upstream (Aegra) about batched or
  concurrent state reads — the serialization may be a server knob, not a
  property; (b) shrink the fallback: a thread the mirror has no item for costs
  ONE live state read (the pre-mirror degradation, "~zero on a converged
  stack" per §10) — drive the fallback to truly zero with a fuller backfill;
  (c) if reads stay serialized, make the mirror the ONLY read path for listing
  (the attention mode's capped live refinement is the last fan-out left).

## 2. `/api/issues` cold-list fan-out

- **What is slow**: the old N+1 pattern — one state read per thread per page
  load — took seconds cold (§10's `/issues` entry records the history).
- **Current mitigation**: two API modes — `mode=attention` (the page load +
  poll: the global attention list from the fresh search payload's paused /
  stranded candidates, capped) and `mode=full` (filtered + paginated rows from
  the thread mirror, zero thread-state fan-out). Filters are server-side and
  match across EVERY issue.
- **Candidate improvement**: the attention mode still does a capped live-state
  refinement for dead (stranded) candidates — measure whether the refinement
  can ride the mirror's `status` field entirely; and the reveal-on-demand "All
  issues" table is already lazy — verify the first paint never triggers a
  search heavier than one page.

## 3. Zombie-run sweep cost

- **What is slow**: a cancel path that writes a terminal status over a PAUSED
  run leaves the run frozen at `interrupted` forever — the thread sits in
  Aegra's busy/interrupted candidate sets and EVERY state-fetch pass keeps
  paying for it (the worker's slot count, `/api/queue`'s active section, the
  Issues page's attention list); "under load that queue of dead reads is what
  makes `/api/queue` take seconds" (§1).
- **Current mitigation**: three layers — (a) the dashboard's cancel paths
  avoid creating zombies in the first place (cancel-on-config-delete DELETES
  an interrupted thread instead of writing over its frozen run; the issue
  page's direct close cancels non-terminal runs best-effort before its state
  write); (b) `_finalize_zombie_runs` deletes the survivors (signature:
  interrupted + terminal pipeline status + no pending interrupt + stale
  timestamp; guarded, capped, every tick regardless of pause); (c) the sweep
  runs before the slot-count searches so zombies are gone before anything pays
  for them.
- **Candidate improvement**: the root cause is Aegra-side (a cancelled thread's
  frozen run is never finalized) — an upstream issue would remove the need for
  the sweep entirely; locally, the sweep's search is already restricted to
  `interrupted` — measure the candidate-set size under load to see whether the
  cap or the search is the binding cost.

## 4. Capped per-tick scans (the backlog-drain design)

- **What is slow / what it costs**: the worker's housekeeping passes are
  capped per tick — `MIRROR_SCAN_CAP` (mirror backfill/aged sweep),
  `AGENT_ERROR_SCAN_CAP` (the late-report escalation pass), the kill watchdog —
  so a large backlog drains over consecutive ticks instead of one giant tick
  (§1). The cost: convergence latency after a restart or a burst (a mirror
  item ages past `MIRROR_SWEEP_SECS` before the aged sweep re-reads it).
- **Current mitigation**: the caps keep every tick bounded (a pathological
  backlog can't stall the dispatcher); writers upsert synchronously so the
  common path never waits for a sweep.
- **Candidate improvement**: event-driven invalidation instead of polling —
  if the store offered change notifications (or the writers published to the
  existing Redis channel), the reconcile passes could shrink from "scan
  candidates" to "apply deltas"; failing that, make the cap adaptive (raise it
  while the backlog is detectably draining, lower it when converged).

## 5. MCP wait pacing constants

- **What is slow**: the agent-report wait is event-driven — the MCP server
  pokes the thread's Redis channel after every store write, the node wakes in
  milliseconds — but pub/sub has no persistence, so a lost poke only costs
  latency: the wait re-reads the store on a fallback cadence (every 2nd 1s
  window — `CHUNK_SECS` 1.0 / `FALLBACK_CHUNKS` 2; the no-Redis degradation
  floor equals the old 2s poll), and the deadline is checked every window
  (§6). Without Redis, EVERY report lands up to ~2s late.
- **Current mitigation**: the poke-after-write ordering (a publish failure is
  logged, never raised), the fallback cadence, the per-window deadline check.
- **Candidate improvement**: measure the actual poke-loss rate (it should be
  ~zero on a healthy Redis — if it isn't, the publisher or the channel
  subscription is the bug, not the pacing); consider shortening the fallback
  window only if the no-Redis floor matters to a deployment (the floor exists
  to keep the no-Redis degradation at the OLD behavior, not worse — changing
  it trades store load for latency).

## 6. Shell-output pagination (~64 KB pages)

- **What is slow**: OpenCode's shell-output endpoint serves ≈64 KB cursor
  pages; `shell_output_full` follows EVERY page until the cursor is exhausted
  (UN-CAPPED — the store side item's text is the command's full output), so a
  pathological runaway log is bounded by the command timeout, not by a silent
  cut (§8's client entry). The collection is synchronous work inside the stage
  node, and the dashboard lazy-loads the full text on expand (§10).
- **Current mitigation**: the state keeps only a short 2k preview tail (the
  graph checkpoint stays small); the FULL output rides a best-effort store side
  item (`pipeline/outputs`, `truncated` False on every new write); the
  dashboard lazy-loads it per expand.
- **Candidate improvement**: cap the store side item (the legacy capped items
  prove the format supports it — `truncated: true` + `chars`), or page the
  collection itself (collect the first N MB, record the rest as truncated with
  a resume cursor); a deploy log that recreates the orchestrator's own
  container is the realistic worst case — measure its size before deciding.

## 7. The queue worker's poll loop (by design — recorded for completeness)

- **What is slow**: the dispatcher is a stateless poll loop over the Aegra
  REST API (`QUEUE_POLL_INTERVAL`, default 5s): every tick reads the queue,
  the concurrency setting, and counts the active issues (§1). The cost is
  dispatch latency (up to one tick) and steady-state read load.
- **Current mitigation**: the statelessness IS the resilience — a restart
  mid-queue drains in start order; everything is re-derived per tick (no
  bookkeeping to corrupt); the per-tick reads are bounded by the same caps as
  item 4.
- **Candidate improvement**: almost certainly NOT worth changing — Aegra's own
  job queue (Redis broker, lease-based) already exists for runs; the worker
  could in principle ride it (event-driven starts), but that trades the
  stateless-restart property for latency. Record the trade-off; revisit only
  if dispatch latency becomes user-visible.

## Ground rules for any perf work item

1. **Measure first** — the figures above are observations recorded in the
   codebase, not a profile; re-measure on the current stack before changing.
2. **The invariants are load-bearing** — the checkpoint stays the source of
   truth (indexes are derived caches; "never deletes on doubt"), the sweep
   guards (draft/queued never deleted, fresh timestamps left alone), and the
   one-tick-boundedness of every pass. A "fix" that violates one is a
   correctness bug with extra steps.
3. **The tests pin the behavior** — `tests/test_queue.py` pins the sweep
   guards, the caps, and the drain-over-ticks semantics by name; a perf change
   that alters observable behavior must update them deliberately, not by
   accident.
