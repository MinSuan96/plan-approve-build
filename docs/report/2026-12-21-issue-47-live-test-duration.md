# Investigation report — why the live test suite takes ~19 minutes (issue 47)

- **Reported:** 2026-12-21 (issue 47) — "investigate why live test that requires real server is taking a long time"
- **Measured:** 2026-12-21, two complete runs of the full suite — run 1: 22:50:43–23:10:29 +08:00, run 2 (the final dataset): 23:12:01–23:30:53 +08:00 — on the operator machine: Windows 11 Education (10.0.26200), AMD Ryzen 5 9600X (6 cores / 12 threads), 31 GB RAM; repo at commit `e893651` (`origin/main` head); Python 3.13.14, uv 0.13.13, node v25.8.1, Docker 29.6.1
- **Scope:** `tests/live/` — 50 modules, **261 collected tests**, the FULL suite (nothing deselected). The optional kill-capable stack was booted too, so `test_watchdog_platform_kill` RAN (did not skip).
- **Status:** investigation only — **no code changes**. The speed-up ideas at the end are explicitly observations, not commitments.

## Summary

The live suite — 261 tests over a real Aegra server, real Postgres, a real dashboard in a real browser — takes **~18¾–19¾ minutes wall** (run 2: 1129.97 s, 261/261 passed; run 1: 1183.35 s, 260/261 with one timing flake — see Method) and runs **strictly serially** (no pytest-xdist in the dependency set). The time is not spread evenly: the **25 slowest tests (9.6% of the suite) consume 49.7% of it**, and the **dashboard/browser family — 191 of 261 tests — consumes 79.5%**. The typical test is FAST (median 2.16 s); a minority of window/browser/seed-heavy tests pay for the suite. Six mechanisms explain the total, in measured order of impact:

1. **Intentional real-time windows** — four tests script the mock OpenCode server's `delay_secs` knob to hold a pipeline stage RUNNING for 40–60 s of real time while the browser inspects it: **192.22 s of call time, 17.0% of the suite** (run 2).
2. **Browser/dashboard overhead** — per-module Playwright chromium boots, real-form logins, Next-dev first-hit route compilation, poller-cycle and 15–30 s navigation waits across ~30 modules; **79.5% of all time lives in this family**, and its texture is waiting.
3. **N sequential store round-trips** — seeding/teardown loops issue one HTTP call per item at ~50 ms each (one module's 350-item filler seed + delete costs 76.26 s for its 2 tests alone); Aegra serializes state/store reads at a documented ~45 ms each.
4. **The agent-stage signal-wait floor** — the live mock's signal bus runs with `redis=None`, so every agent stage of every pipeline run waits on a ~2 s store-poll cadence instead of an event-bus poke (up to ~2 s of pure waiting per agent stage, multiplied by multi-round tests).
5. **The suite shape** — 261 serial tests, each paying a per-test fixture (mock reset + server-role seeds + meta seed ≈ 0.2 s → ~33 s total) plus 33 module-scoped fixture boots (browser + seeds, 49.77 s total), and real HTTP → real Aegra → real Postgres checkpoint work per step.
6. **By-design slowpokes** — the platform-kill watchdog test waits for TWO real ~20 s job-timeout kills inside one test (46.45 s — the 3rd slowest); the queue pause test sleeps 7 s by design (9.69 s measured).

The single slowest test is `test_previous_runs_card.py::test_stale_inflight_entry_loads_plain_key_full_output` at **62.11 s** — a 60 s deliberate window plus browser work. Nothing hung: the 300 s per-test cap was nowhere near reached (max observed: 62.11 s), and both runs completed in one piece.

## What was measured (method)

**Boot** — the repo's own recipe (`tests/live/conftest.py` module docstring), with issue-47-dedicated ports because the recipe's default ports were occupied by ANOTHER worktree's running stack at measurement time (same machine, different ports, idle during both runs — noted for honesty; the numbers describe this machine, not a benchmark VM):

| Role | Recipe default | Measured runs used | Notes |
|---|---|---|---|
| PostgreSQL | container `pab-it-postgres` : 5433 | same container, **fresh databases** `pab_it_47` + `pab_it_kill_47` | the recipe's isolated container, not the dev stack's 5432 |
| Mock OpenCode (bus-wired) | : 4100 | **: 4087** `--stack-url http://127.0.0.1:2087` | the flag is load-bearing (signal bus → stack store) |
| Aegra server | : 2097 | **: 2087** | `AUTH_TYPE=noop`, `REDIS_BROKER_ENABLED=false`, fresh DB, `aegra db upgrade` first |
| Dashboard dev server | : 3123 | **: 3147** | `AEGRA_URL` at the 2087 stack; `/login` waited for 200 before pytest |
| Kill stack (optional) | DB `pab_it_kill`, mock : 4101, Redis : 6380, Aegra : 2098 | DB `pab_it_kill_47`, mock **: 4088** (hang-mode, NO `--stack-url`), Redis **: 6387**, Aegra **: 2088** (`REDIS_BROKER_ENABLED=true`, `BG_JOB_TIMEOUT_SECS=20`) | booted, so the watchdog test RAN |

**Command** (gate env: `PAB_LIVE=1`, `PAB_LIVE_STACK_URL` / `PAB_LIVE_MOCK_URL` / `PAB_DASHBOARD_URL` / `PAB_DASHBOARD_PASSWORD` / `PAB_LIVE_KILL_STACK_URL` / `PAB_LIVE_KILL_MOCK_URL` at the ports above):

```
uv run --with playwright pytest tests/live -q --durations=0
```

`--durations=0` makes pytest print EVERY test's duration (setup/call/teardown phases), sorted slowest-first — the primary dataset. Collection confirmed **261 tests** (`pytest --collect-only -q`); note `docs/setup.md`'s "~48 modules" figure is stale — the suite is 50 modules.

**Runs:**

- **Run 1** (22:50:43 → 23:10:29 +08:00): `1 failed, 260 passed in 1183.35s (0:19:43)`. The failure — `test_thread_config_resolver_paths.py::test_escalation_card_shows_the_issue_model_as_current` — was a 30 s Playwright selector timeout on the escalation card after the decision + worker tick. Re-run IN ISOLATION it **passed in 8.35 s** (5.72 s call) — a timing-sensitive flake under full-suite load, not a product failure and not a hang. It is kept in the record as evidence of the suite's timing sensitivity (§Why it is slow, 2).
- **Run 2** (23:12:01 → 23:30:53 +08:00) — **the final, coherent dataset**: `261 passed in 1129.97s (0:18:49)`. The flaked test passed here too (8.14 s — matching its isolated re-run). Every number below is from run 2 unless marked otherwise; run 1's totals (1180.50 s of test time, same top-5 order) corroborate it.

**Duration accounting:** the report's per-test numbers are pytest's own phase durations summed per test (setup + call + teardown). Run 2's per-test sum is 1127.76 s against the 1129.97 s wall — the ~2 s delta is collection/summary overhead. Both runs hid the same 274 sub-5 ms phase entries (irrelevant at this scale).

## Time consumed — sorted list

### Shape of the distribution (run 2)

| Bucket | Tests | Share of tests | Time | Share of time |
|---|---|---|---|---|
| < 1 s | 63 | 24.1% | 34.21 s | 3.0% |
| 1–5 s | 144 | 55.2% | 349.62 s | 31.0% |
| 5–10 s | 36 | 13.8% | 248.31 s | 22.0% |
| 10–30 s | 11 | 4.2% | 179.77 s | 15.9% |
| 30–60 s | 6 | 2.3% | 253.74 s | 22.5% |
| ≥ 60 s | 1 | 0.4% | 62.11 s | 5.5% |

Mean 4.32 s · median **2.16 s** · p90 8.05 s · max 62.11 s. The tail is the story: the **top 10 tests = 34.5%** of all time, the **top 25 = 49.7%**, the top 50 = 64.1%. The 17 slowest tests (6.5% of the suite) alone sum to 485.11 s of the 1,127.76 s measured per-test total — **43.0%** (ranks 1–17 of Appendix A; all percentages in this report use that same denominator).

### Phase split (run 2)

| Phase | Time | Share |
|---|---|---|
| call (the test body) | 982.56 s | 87.1% |
| setup (fixtures, browser boots) | 82.80 s | 7.3% |
| teardown (cleanup, filler deletes) | 62.40 s | 5.5% |

### Category rollup (module family, run 2)

| Category | Tests | Time | Share |
|---|---|---|---|
| dashboard-browser (modules that boot a real browser) | 191 | 896.30 s | 79.5% |
| pipeline-run (graph over real HTTP, no browser) | 43 | 114.47 s | 10.2% |
| watchdog (platform-kill / zombie repair) | 2 | 53.09 s | 4.7% |
| queue-worker | 14 | 52.82 s | 4.7% |
| api-only | 11 | 11.08 s | 1.0% |

### Top 25 slowest tests (run 2, setup+call+teardown per test)

| Rank | Test | Seconds | Category | What dominates it |
|---|---|---|---|---|
| 1 | `tests/live/test_previous_runs_card.py::test_stale_inflight_entry_loads_plain_key_full_output` | 62.11 | dashboard/browser | 60 s deliberate `delay_secs` window |
| 2 | `tests/live/test_dashboard_detail_timing.py::test_running_node_shows_started_and_the_marker_lifecycle` | 46.86 | dashboard/browser | 45 s deliberate `delay_secs` window |
| 3 | `tests/live/test_watchdog_platform_kill.py::test_platform_kill_watchdog_full_c_loop` | 46.45 | watchdog | TWO real ~20 s platform-kill cycles |
| 4 | `tests/live/test_previous_runs_card.py::test_stale_entry_transform_autoloads_its_own_run_item` | 42.17 | dashboard/browser | 40 s deliberate `delay_secs` window |
| 5 | `tests/live/test_previous_runs_card.py::test_stale_entry_after_rerun_completes_shows_its_own_preview` | 42.00 | dashboard/browser | 40 s deliberate `delay_secs` window |
| 6 | `tests/live/test_draft_queued_pipeline_display.py::test_queued_thread_page_shows_the_pinned_config_pipeline` | 39.76 | dashboard/browser | 350 filler PUTs + 350 DELETEs (~50 ms each) |
| 7 | `tests/live/test_draft_queued_pipeline_display.py::test_draft_thread_page_shows_the_pinned_config_pipeline` | 36.50 | dashboard/browser | 350 filler PUTs + 350 DELETEs (~50 ms each) |
| 8 | `tests/live/test_attention_sound.py::test_existing_backlog_seeds_silently` | 28.05 | dashboard/browser | poller-cycle waits (chime contract) |
| 9 | `tests/live/test_attention_sound.py::test_new_attention_item_chimes_once_and_stays_flat` | 24.09 | dashboard/browser | poller-cycle waits (chime contract) |
| 10 | `tests/live/test_attention_sound.py::test_muted_preference_silences_chime_until_cleared` | 21.28 | dashboard/browser | poller-cycle waits (chime contract) |
| 11 | `tests/live/test_attention_sound.py::test_batch_of_new_attention_items_chimes_once` | 18.26 | dashboard/browser | poller-cycle waits (chime contract) |
| 12 | `tests/live/test_gate_reject_dashboard_live.py::test_gate_card_picker_blocks_without_destination_and_sends_the_choice` | 14.03 | dashboard/browser | browser flow + graph run |
| 13 | `tests/live/test_attention_sound.py::test_gate_decision_clearing_interrupt_stays_silent` | 13.84 | dashboard/browser | poller-cycle waits (chime contract) |
| 14 | `tests/live/test_queue_float_rank_dispatch.py::test_float_rank_dispatch_and_api_positions_agree` | 13.71 | dashboard/browser | worker dispatch + browser assertions |
| 15 | `tests/live/test_dashboard_issue_rows.py::test_attention_card_opens_thread_and_dismiss_does_not` | 13.13 | dashboard/browser | browser flow + seeded threads |
| 16 | `tests/live/test_retry_cap_boundary.py::test_cap_escalation_card_shows_attempts_and_retry_button` | 11.48 | dashboard/browser | multi-round retry loop + browser |
| 17 | `tests/live/test_dashboard_escalation_card_prefill.py::test_escalation_card_prefills_the_recorded_retry_command` | 11.39 | dashboard/browser | browser flow + graph run |
| 18 | `tests/live/test_thread_config_resolver_paths.py::test_gate_decision_model_contract_through_the_picker` | 10.51 | dashboard/browser | browser flow + graph run |
| 19 | `tests/live/test_dashboard_escalation_retry.py::test_agent_retry_feedback_rides_the_queued_decision_to_the_retried_stage` | 9.76 | dashboard/browser | queued decision + dispatcher + browser |
| 20 | `tests/live/test_queue_live.py::test_poll_loop_respects_pause_flag` | 9.69 | queue/worker | 7 s sleep BY DESIGN + worker subprocess |
| 21 | `tests/live/test_dashboard_issue_table_no_hscroll.py::test_mobile_360_stacked_page_no_hscroll` | 9.35 | dashboard/browser | browser flow + seeded rows |
| 22 | `tests/live/test_retry_cap_boundary.py::test_verify_loop_escalates_beyond_cap_and_retry_preserves_attempts` | 9.34 | dashboard/browser | multi-round retry loop |
| 23 | `tests/live/test_dashboard_draft_section.py::test_title_search_narrows_all_issues_only` | 9.11 | dashboard/browser | browser search flow |
| 24 | `tests/live/test_dashboard_escalation_retry.py::test_shell_retry_command_override_runs_through_the_dispatcher` | 9.03 | dashboard/browser | queued decision + dispatcher + browser |
| 25 | `tests/live/test_thread_config_resolver_paths.py::test_escalation_card_shows_the_issue_model_as_current` | 8.14 | dashboard/browser | decision → tick → card swap (run 1's flake; passed here) |

### Per-module rollup (top 15 by summed time, run 2)

| Module | Tests | Sum (s) | Mean (s) | % of total |
|---|---|---|---|---|
| `test_previous_runs_card.py` | 5 | 151.21 | 30.24 | 13.4% |
| `test_attention_sound.py` | 7 | 115.73 | 16.53 | 10.3% |
| `test_dashboard_queue_page.py` | 21 | 83.34 | 3.97 | 7.4% |
| `test_draft_queued_pipeline_display.py` | 2 | 76.26 | 38.13 | 6.8% |
| `test_dashboard_detail_timing.py` | 6 | 59.04 | 9.84 | 5.2% |
| `test_queue_live.py` | 10 | 49.18 | 4.92 | 4.4% |
| `test_watchdog_platform_kill.py` | 1 | 46.45 | 46.45 | 4.1% |
| `test_dashboard_issue_rows.py` | 13 | 37.81 | 2.91 | 3.4% |
| `test_thread_config_resolver_paths.py` | 14 | 36.48 | 2.61 | 3.2% |
| `test_issue_stop_edit.py` | 13 | 31.79 | 2.45 | 2.8% |
| `test_dashboard_draft_section.py` | 5 | 29.43 | 5.89 | 2.6% |
| `test_gate_reject_dashboard_live.py` | 5 | 26.25 | 5.25 | 2.3% |
| `test_dashboard_escalation_retry.py` | 3 | 24.31 | 8.10 | 2.2% |
| `test_gate_reject_destination_live.py` | 5 | 22.80 | 4.56 | 2.0% |
| `test_auto_model_dashboard_live.py` | 11 | 21.70 | 1.97 | 1.9% |

The top 5 modules alone are 43.1% of the suite's time. The FULL sorted list of all 261 tests is in [Appendix A](#appendix-a--full-sorted-test-list-run-2); all 50 modules in [Appendix B](#appendix-b--per-module-rollup-all-50-modules-run-2).

## Why it is slow

### 1. The suite is 261 tests running strictly serially

No pytest-xdist (or any parallel runner) is in the dependency set (`pyproject.toml` carries `pytest` + `pytest-timeout` only), and the tests SHARE one stack (one Aegra + one Postgres + one mock + one dashboard) — they cannot trivially run in parallel workers without per-worker stacks. At a 2.16 s median, even the fast 144 tests in the 1–5 s bucket consume ~350 s together; the serial shape turns every per-test cost below into a suite-wide one.

### 2. Browser/dashboard overhead — 79.5% of all time lives in this family

~30 of the 50 modules boot a REAL chromium through Playwright, log in through the real form, and drive the dashboard against the real stack (module-scoped fixtures, e.g. `tests/live/test_dashboard_queue_page.py:155-180`). Their costs compound:

- **Per-module browser boot + login** — the 33 module-scoped fixture boots (browser + seeds) measured **49.77 s** of setup time (1.03–2.90 s each).
- **Next-dev first-hit compilation** — `next dev` compiles a route on its FIRST hit (`tests/live/conftest.py:50-51`); the boot recipe warms `/login`, but each new route's first navigation still compiles.
- **Generous waits** — 15 s default Playwright timeout, 20–30 s URL/selector waits (`test_dashboard_queue_page.py:166,172,185-188`), and the page's own poller cycles. Tests that must watch the poller observe a state change pay the poller's cadence, not just the assertion — the four slowest `test_attention_sound.py` tests (28.05 / 24.09 / 21.28 / 18.26 s) are all chime contracts that wait for poll cycles to land.
- **Timing sensitivity under load** — run 1's only failure was a 30 s selector timeout in a browser test that passes in isolation (5.72 s call; 8.14 s in run 2). The waits are generous BY DESIGN (they absorb dev-server slowness) — and they are also where flakes hide, and where a slow moment costs 30 s of suite time.

### 3. Intentional real-time windows — 192.22 s of call time (17.0%) in four tests

The mock OpenCode server's shell scripting has a `delay_secs` knob: a matching command's reply sleeps that long BEFORE answering, holding the pipeline stage RUNNING in real time (`tests/live/mock_opencode_server.py:176-209` — "the caller's blocking POST stays in flight — the stage stays RUNNING for the window"). Four tests use it as the measurement window itself — they must WATCH a rerun in flight, so the wall time IS the product under test (run 2 call times):

| Test | Window | Measured call |
|---|---|---|
| `test_previous_runs_card.py::test_stale_inflight_entry_loads_plain_key_full_output` | `STALE_DELAY_SECS = 60` | 61.90 s |
| `test_dashboard_detail_timing.py::test_running_node_shows_started_and_the_marker_lifecycle` | `RUN_DELAY_SECS = 45` | 46.67 s |
| `test_previous_runs_card.py::test_stale_entry_transform_autoloads_its_own_run_item` | `delay_secs=40` | 41.84 s |
| `test_previous_runs_card.py::test_stale_entry_after_rerun_completes_shows_its_own_preview` | `delay_secs=40` | 41.81 s |

The measured times track the windows almost exactly (window + ~2 s of browser work), and each test then `run_thread.join(timeout=180)` for the run to finish — the join returns when the delayed command lands, i.e. after the full window. This is the single largest identifiable block of suite time, and it is deliberate: the contracts (stale in-flight entry, entry transformation, running-node marker lifecycle) only exist DURING the window.

### 4. N sequential store round-trips — ~50 ms per item, paid in loops

Aegra serves store/state operations at a serialized, bounded throughput — the repo's own performance notes record **~45 ms per state read** (`docs/todo/performance-improvements.md` §1). Loops that seed or clean up item-by-item pay it per item:

- `test_draft_queued_pipeline_display.py` seeds **350 filler items** with 350 sequential PUTs per test and deletes all 350 with 350 sequential DELETEs in teardown (`tests/live/test_draft_queued_pipeline_display.py:107-128`) — measured 17.78–18.52 s per call + 16.95–21.98 s per teardown ≈ **76.26 s for the module's 2 tests** (6.8% of the suite from ~1400 sequential round-trips at ~50 ms each).
- the per-test `stack` fixture itself is 5 round-trips (mock reset + 3 server-role seeds + the agent-timeout meta seed, `tests/live/conftest.py:366-383`) — measured ~0.2 s per test; the per-test fixture setups total **~33 s** across the suite.
- the queue tests' `_drain` deletes EVERY pipeline thread before each queue test (`tests/live/test_queue_live.py:78-118`) — the cost grows as threads accumulate across the suite.

### 5. The agent-stage signal-wait floor — up to ~2 s per agent stage, per run

Every agent stage (plan/implement/verify/test/review/pr) waits for the agent's report through the signal bus. In production the MCP server pokes a Redis channel after writing the store marker, and the waiting node wakes in milliseconds. The LIVE mock's bus is wired with **`redis=None`** (`tests/live/mock_opencode_server.py:145-156` — "No Redis client -> the bus skips the poke; the node's store-poll floor (~2s) picks the signal up"), so every wait degrades to the polling floor:

- the cadence is `signal_poll_interval = 2.0` s (`src/plan_approve_build/opencode/services.py:185`),
- the wait loop re-reads the store and sleeps one interval per cycle (`src/plan_approve_build/nodes/agents.py:850-874`),
- with a real bus the chunk pacing would be 1 s windows × 2 fallback chunks (`src/plan_approve_build/mcp_signals.py:104-109`) — the no-bus floor equals the old 2 s poll (`docs/todo/performance-improvements.md` §5: "Without Redis, EVERY report lands up to ~2s late").

Every pipeline-run test pays this per agent stage it passes through — a plan→gate run pays once, a retry-cap test's multi-round loop pays it per round per stage. It compounds with the rest of the run's real work: `runs/wait` blocks until the interrupt with a 120 s httpx timeout (`tests/live/conftest.py:337-343`), and every step is real HTTP → real Aegra → real Postgres checkpoint writes.

### 6. By-design slowpokes and the queue/worker tests

- **`test_watchdog_platform_kill.py::test_platform_kill_watchdog_full_c_loop` — 46.45 s, the 3rd slowest test.** It waits for TWO real platform kills (`BG_JOB_TIMEOUT_SECS=20` on the kill stack; `_assert_kill_zombie` allows 150 s per kill, `tests/live/test_watchdog_platform_kill.py:153-169`) inside one test — slow BY CONSTRUCTION (two ~20 s timeout cycles + watchdog recovery between them). The planning hypothesis had it as the top candidate; the measurement puts it 3rd — the delay-window tests are slower.
- **The queue poll-loop tests** spawn a REAL worker subprocess (`QUEUE_POLL_INTERVAL=1`, waits up to 45 s, `tests/live/test_queue_live.py:677-721`); measured 2.57 s — dispatch is quick when the worker starts clean. The pause test sleeps 7 s by design (`test_queue_live.py:724-780`) — measured 9.69 s. `_wait_paused` polls up to 90 s (`test_queue_live.py:187-218`) but normally returns in ~1 s.
- **The 300 s per-test cap** (`tests/live/conftest.py:135-159`) was nowhere near reached — the max test time was 62.11 s. (On Windows a >300 s hang dumps every thread stack and TERMINATES the pytest process — it did not happen in either run.)

## The slowest tests, explained

Walking the top of the sorted list (run 2 totals):

1. **62.11 s — `test_previous_runs_card.py::test_stale_inflight_entry_loads_plain_key_full_output`**: a 60 s deliberate `delay_secs` window (mechanism 3) + panel/entry expansion waits + the 180 s-bounded join for the run to finish. ~97% of the test IS the window.
2. **46.86 s — `test_dashboard_detail_timing.py::test_running_node_shows_started_and_the_marker_lifecycle`**: the 45 s `RUN_DELAY_SECS` window (mechanism 3) + running-card assertions.
3. **46.45 s — `test_watchdog_platform_kill.py::test_platform_kill_watchdog_full_c_loop`**: two real ~20 s platform-kill cycles + watchdog escalation + decision restore (mechanism 6) — the suite's only test that deliberately lets the platform KILL its runs.
4. **42.17 s / 42.00 s — the other two `test_previous_runs_card.py` stale-window tests**: 40 s windows each (mechanism 3).
5. **39.76 s / 36.50 s — `test_draft_queued_pipeline_display.py`'s two tests**: 350-item filler PUT loops in the call (17.78/18.52 s) + 350-item filler DELETE loops in teardown (21.98/16.95 s) — sequential round-trips at ~50 ms each (mechanism 4). The actual browser assertion is seconds.
6. **28.05 / 24.09 / 21.28 / 18.26 s — the four slowest `test_attention_sound.py` tests**: browser + poller-cycle waits — each chime test must watch the page's poller observe a state change over several poll cycles (mechanism 2).
7. **9.69 s — `test_queue_live.py::test_poll_loop_respects_pause_flag`**: a 7 s sleep BY DESIGN while the paused worker ticks (mechanism 6) + subprocess spawn/terminate.
8. **8.14 s — `test_thread_config_resolver_paths.py::test_escalation_card_shows_the_issue_model_as_current`**: run 1's flake (30 s selector timeout → 35.81 s there); in run 2 and in isolation it runs ~8 s — decision → worker tick → card swap (mechanism 2's timing sensitivity).

## Observations — potential speed-ups (NOT implemented — this issue asks for no code change)

Recorded for a follow-up issue, in rough order of leverage:

1. **Attack the tail, not the middle**: the top 25 tests are half the suite's time. Tagging the intentional-window tests (`delay_secs` families) with a marker (e.g. `@pytest.mark.slow_window`) would let CI run a fast subset while a nightly/full job keeps the window coverage.
2. **Parallelize with per-worker stacks**: pytest-xdist is the obvious lever, but the tests SHARE one stack — parallel workers would need their own Aegra/mock/dashboard (or state-partitioned stores). The suite's serial shape is a design choice, not an oversight; changing it is a real project.
3. **Shrink the windows**: the `delay_secs` values (40–60 s) exist to give the browser time to observe the in-flight state. Event-driven waits (assert the moment the state lands, instead of a fixed window + join) could cut most of the ~192 s — at the cost of the tests' "watch it happen in real time" character.
4. **Bulk store seeding**: the 350-item filler loops (~75 s) could seed via fewer/bigger writes if Aegra offers a batch path — the cap being tested is a SEARCH-page cap, so the items must be real, but one bulk endpoint would collapse the round-trips.
5. **Give the mock's signal bus a Redis poke**: the live mock already talks HTTP to the stack's store; publishing the same poke the real MCP server publishes (or lowering `signal_poll_interval` for live runs) would remove up to ~2 s of pure waiting per agent stage per run.
6. **A production dashboard build for browser tests**: `next dev` compiles routes on first hit; `next build && next start` would remove the per-route compile cost from every browser module's first navigation.
7. **Trim the generous waits once warm**: the 15–30 s Playwright timeouts absorb dev-server slowness; with a warmed/production dashboard they could shrink (keeping headroom for load) — this also shrinks the flake blast radius (run 1's 30 s timeout cost 30 s of suite time).

None of these is committed to — the issue asks for the investigation, and each item above trades coverage, realism, or complexity against time.

## Evidence appendix

- **Raw durations excerpt (run 2, top of the `--durations=0` block — pytest sorts phases, so a teardown can outrank a call):**

```
============================== slowest durations ==============================
61.90s call     tests/live/test_previous_runs_card.py::test_stale_inflight_entry_loads_plain_key_full_output
46.67s call     tests/live/test_dashboard_detail_timing.py::test_running_node_shows_started_and_the_marker_lifecycle
45.58s call     tests/live/test_watchdog_platform_kill.py::test_platform_kill_watchdog_full_c_loop
41.84s call     tests/live/test_previous_runs_card.py::test_stale_entry_transform_autoloads_its_own_run_item
41.81s call     tests/live/test_previous_runs_card.py::test_stale_entry_after_rerun_completes_shows_its_own_preview
27.74s call     tests/live/test_attention_sound.py::test_existing_backlog_seeds_silently
22.60s call     tests/live/test_attention_sound.py::test_new_attention_item_chimes_once_and_stays_flat
21.98s teardown tests/live/test_draft_queued_pipeline_display.py::test_queued_thread_page_shows_the_pinned_config_pipeline
20.96s call     tests/live/test_attention_sound.py::test_muted_preference_silences_chime_until_cleared
18.52s call     tests/live/test_draft_queued_pipeline_display.py::test_draft_thread_page_shows_the_pinned_config_pipeline
17.95s call     tests/live/test_attention_sound.py::test_batch_of_new_attention_items_chimes_once
```

- **Summary lines:**
  - Run 1: `1 failed, 260 passed in 1183.35s (0:19:43)` (START 2026-12-21T22:50:43+08:00, END 23:10:29+08:00)
  - Run 2 (final dataset): `261 passed in 1129.97s (0:18:49)` (START 2026-12-21T23:12:01+08:00, END 23:30:53+08:00)
  - Isolated re-run of run 1's failure: `1 passed in 8.35s` (5.72 s call)
- **Log files** (operator machine): `%TEMP%\opencode\issue47-live-run.log` (run 1, full output), `%TEMP%\opencode\issue47-live-run2.log` (run 2).
- **Analysis artifacts** (temp, not committed): `issue47-analyze.py` (durations parser → sorted list + rollup), `issue47-stats.py` (distribution buckets), `issue47-phases.py` (phase/category totals), `issue47-tables.py` (report tables), `issue47-classify.py` (module classification).
- **Boot recipe:** `tests/live/conftest.py` module docstring (the authoritative steps; this report's port table maps them 1:1).
- **Related reading:** `docs/todo/performance-improvements.md` §1 (serialized state reads ~45 ms), §5 (MCP wait pacing — the 2 s no-Redis floor), §7 (the queue worker's poll loop).

## Appendix A — full sorted test list (run 2)

All 261 tests, slowest first (setup+call+teardown per test; pytest hides 274 sub-5 ms phase entries — they are folded into the totals below as ~0).

| Rank | Test | Seconds |
|---|---|---|
| 1 | `tests/live/test_previous_runs_card.py::test_stale_inflight_entry_loads_plain_key_full_output` | 62.11 |
| 2 | `tests/live/test_dashboard_detail_timing.py::test_running_node_shows_started_and_the_marker_lifecycle` | 46.86 |
| 3 | `tests/live/test_watchdog_platform_kill.py::test_platform_kill_watchdog_full_c_loop` | 46.45 |
| 4 | `tests/live/test_previous_runs_card.py::test_stale_entry_transform_autoloads_its_own_run_item` | 42.17 |
| 5 | `tests/live/test_previous_runs_card.py::test_stale_entry_after_rerun_completes_shows_its_own_preview` | 42.00 |
| 6 | `tests/live/test_draft_queued_pipeline_display.py::test_queued_thread_page_shows_the_pinned_config_pipeline` | 39.76 |
| 7 | `tests/live/test_draft_queued_pipeline_display.py::test_draft_thread_page_shows_the_pinned_config_pipeline` | 36.50 |
| 8 | `tests/live/test_attention_sound.py::test_existing_backlog_seeds_silently` | 28.05 |
| 9 | `tests/live/test_attention_sound.py::test_new_attention_item_chimes_once_and_stays_flat` | 24.09 |
| 10 | `tests/live/test_attention_sound.py::test_muted_preference_silences_chime_until_cleared` | 21.28 |
| 11 | `tests/live/test_attention_sound.py::test_batch_of_new_attention_items_chimes_once` | 18.26 |
| 12 | `tests/live/test_gate_reject_dashboard_live.py::test_gate_card_picker_blocks_without_destination_and_sends_the_choice` | 14.03 |
| 13 | `tests/live/test_attention_sound.py::test_gate_decision_clearing_interrupt_stays_silent` | 13.84 |
| 14 | `tests/live/test_queue_float_rank_dispatch.py::test_float_rank_dispatch_and_api_positions_agree` | 13.71 |
| 15 | `tests/live/test_dashboard_issue_rows.py::test_attention_card_opens_thread_and_dismiss_does_not` | 13.13 |
| 16 | `tests/live/test_retry_cap_boundary.py::test_cap_escalation_card_shows_attempts_and_retry_button` | 11.48 |
| 17 | `tests/live/test_dashboard_escalation_card_prefill.py::test_escalation_card_prefills_the_recorded_retry_command` | 11.39 |
| 18 | `tests/live/test_thread_config_resolver_paths.py::test_gate_decision_model_contract_through_the_picker` | 10.51 |
| 19 | `tests/live/test_dashboard_escalation_retry.py::test_agent_retry_feedback_rides_the_queued_decision_to_the_retried_stage` | 9.76 |
| 20 | `tests/live/test_queue_live.py::test_poll_loop_respects_pause_flag` | 9.69 |
| 21 | `tests/live/test_dashboard_issue_table_no_hscroll.py::test_mobile_360_stacked_page_no_hscroll` | 9.35 |
| 22 | `tests/live/test_retry_cap_boundary.py::test_verify_loop_escalates_beyond_cap_and_retry_preserves_attempts` | 9.34 |
| 23 | `tests/live/test_dashboard_draft_section.py::test_title_search_narrows_all_issues_only` | 9.11 |
| 24 | `tests/live/test_dashboard_escalation_retry.py::test_shell_retry_command_override_runs_through_the_dispatcher` | 9.03 |
| 25 | `tests/live/test_thread_config_resolver_paths.py::test_escalation_card_shows_the_issue_model_as_current` | 8.14 |
| 26 | `tests/live/test_dashboard_queue_page.py::test_dispatcher_started_toast_when_item_leaves_queue` | 8.08 |
| 27 | `tests/live/test_dashboard_issues_consolidation.py::test_start_next_now_header_button_starts_queue_head` | 8.05 |
| 28 | `tests/live/test_dashboard_draft_section.py::test_status_filter_draft_narrows_all_issues_only` | 7.81 |
| 29 | `tests/live/test_dashboard_queue_page.py::test_bulk_unqueue_select_rows_and_unqueue` | 7.63 |
| 30 | `tests/live/test_dashboard_queue_page.py::test_resume_row_renders_and_starts_now_resumes` | 7.48 |
| 31 | `tests/live/test_dashboard_issue_table_no_hscroll.py::test_desktop_tables_never_scroll_horizontally[1280x800]` | 7.34 |
| 32 | `tests/live/test_dashboard_queue_page.py::test_remove_on_a_decision_row_is_a_plain_drop` | 7.32 |
| 33 | `tests/live/test_dashboard_queue_page.py::test_start_now_creates_run_and_leaves_queue` | 7.29 |
| 34 | `tests/live/test_attention_sound.py::test_thread_page_chimes_once_when_gate_arrives` | 7.22 |
| 35 | `tests/live/test_watchdog_nextless_repair.py::test_nextless_zombie_repair_full_loop` | 6.64 |
| 36 | `tests/live/test_dashboard_node_output_copy.py::test_agentic_raw_view_falls_back_when_content_changes` | 6.60 |
| 37 | `tests/live/test_dashboard_queue_page.py::test_in_flight_lists_human_waiting_without_counting_slots` | 6.49 |
| 38 | `tests/live/test_dashboard_issues_consolidation.py::test_remove_refreshes_draft_section_without_reload` | 6.31 |
| 39 | `tests/live/test_issue_stop_edit.py::test_edit_escalated_issue_still_restarts` | 6.28 |
| 40 | `tests/live/test_dashboard_draft_section.py::test_all_issues_table_keeps_draft_and_queued_rows` | 6.13 |
| 41 | `tests/live/test_queue_live.py::test_escalated_issue_releases_its_slot` | 6.09 |
| 42 | `tests/live/test_gate_reject_destination_live.py::test_reject_without_destination_fails_loudly` | 6.08 |
| 43 | `tests/live/test_queue_live.py::test_concurrency_setting_allows_two` | 5.88 |
| 44 | `tests/live/test_dashboard_detail_timing.py::test_close_issue_directly_records_completed_at` | 5.77 |
| 45 | `tests/live/test_agent_error_escalation.py::test_escalation_card_shows_the_late_agent_report` | 5.55 |
| 46 | `tests/live/test_dashboard_escalation_retry.py::test_thread_switch_resets_the_card_inputs` | 5.52 |
| 47 | `tests/live/test_cli_reject_target_live.py::test_cli_reject_requires_target_and_validates_locally` | 5.52 |
| 48 | `tests/live/test_gate_reject_dashboard_live.py::test_single_candidate_gate_preselects_the_destination` | 5.49 |
| 49 | `tests/live/test_queue_live.py::test_fifo_order_and_gate_pause_releases_the_slot` | 5.40 |
| 50 | `tests/live/test_gate_reject_destination_live.py::test_reject_unknown_and_forward_destinations_fail` | 5.29 |
| 51 | `tests/live/test_queue_live.py::test_decision_item_resumes_a_paused_issue_at_the_top` | 5.25 |
| 52 | `tests/live/test_pr_gate_release.py::test_legacy_release_flag_config_runs_uniform` | 5.14 |
| 53 | `tests/live/test_restart_fresh.py::test_restart_removes_the_test_worktree_too` | 5.12 |
| 54 | `tests/live/test_dashboard_issue_bulk_delete.py::test_mobile_bulk_delete_cancel_then_confirm_deletes_both` | 5.12 |
| 55 | `tests/live/test_queue_live.py::test_kind_guard_prunes_a_stale_gate_decision_on_a_swapped_interrupt` | 4.97 |
| 56 | `tests/live/test_dashboard_queue_page.py::test_move_buttons_reorder_the_queue` | 4.93 |
| 57 | `tests/live/test_cli_reject_target_live.py::test_cli_reject_with_valid_target_resumes` | 4.86 |
| 58 | `tests/live/test_retry_adopts_old_session.py::test_gate_reject_after_new_session_retry_still_resumes` | 4.66 |
| 59 | `tests/live/test_dashboard_queue_page.py::test_api_queue_malformed_order_is_not_a_rank` | 4.63 |
| 60 | `tests/live/test_dashboard_queue_page.py::test_remove_row_unqueues_back_to_draft` | 4.53 |
| 61 | `tests/live/test_dashboard_issue_rows.py::test_timing_cell_gated_row_shows_started` | 4.28 |
| 62 | `tests/live/test_agent_error_escalation.py::test_late_report_via_the_real_protocol_escalates` | 4.25 |
| 63 | `tests/live/test_dashboard_queue_page.py::test_terminal_decision_resumes_immediately_without_queueing` | 4.23 |
| 64 | `tests/live/test_dashboard_issue_pipeline_filter.py::test_attention_card_shows_config_chip` | 4.02 |
| 65 | `tests/live/test_review_targets.py::test_test_evidence_rides_into_the_diff_review` | 4.00 |
| 66 | `tests/live/test_dashboard_detail_timing.py::test_header_meta_strip_shows_timing_branch_and_model` | 3.99 |
| 67 | `tests/live/test_restart_fresh.py::test_restart_after_gate_reject_starts_fresh` | 3.95 |
| 68 | `tests/live/test_dashboard_draft_section.py::test_draft_lists_under_not_in_queue_not_waiting` | 3.91 |
| 69 | `tests/live/test_gate_reject_destination_live.py::test_legacy_reject_target_setting_is_inert` | 3.88 |
| 70 | `tests/live/test_gate_reject_destination_live.py::test_gate2_reject_to_chosen_node_routes_and_records` | 3.84 |
| 71 | `tests/live/test_auto_model_dashboard_live.py::test_create_page_edit_mode_preserves_the_pins_model` | 3.77 |
| 72 | `tests/live/test_gate_reject_destination_live.py::test_reject_archives_the_chosen_target_output` | 3.71 |
| 73 | `tests/live/test_queue_live.py::test_stale_queue_items_are_pruned` | 3.68 |
| 74 | `tests/live/test_pipeline_delete_config_timing.py::test_delete_config_cancels_the_thread_with_completed_at` | 3.63 |
| 75 | `tests/live/test_previous_runs_card.py::test_agent_kind_entry_renders_full_output_as_markdown` | 3.61 |
| 76 | `tests/live/test_dashboard_queue_page.py::test_escalation_decision_writes_a_queue_item_not_a_run` | 3.59 |
| 77 | `tests/live/test_auto_model_dashboard_live.py::test_create_page_deliberate_choice_is_never_overwritten` | 3.55 |
| 78 | `tests/live/test_issue_stop_edit.py::test_edit_draft_saves_in_place_and_re_pins` | 3.53 |
| 79 | `tests/live/test_retry_adopts_old_session.py::test_opencode_error_continue_creates_a_new_session` | 3.50 |
| 80 | `tests/live/test_auto_model_live.py::test_warning_banner_when_every_model_is_busy` | 3.49 |
| 81 | `tests/live/test_retry_adopts_old_session.py::test_restart_wipes_the_store_tracking` | 3.48 |
| 82 | `tests/live/test_issue_stop_edit.py::test_start_now_still_starts_run_after_recolour` | 3.41 |
| 83 | `tests/live/test_agent_error_escalation.py::test_late_report_escalates_a_gate_paused_thread` | 3.38 |
| 84 | `tests/live/test_dashboard_issue_table_no_hscroll.py::test_desktop_tables_never_scroll_horizontally[768x800]` | 3.35 |
| 85 | `tests/live/test_dashboard_queue_page.py::test_api_queue_integer_valued_float_order_is_a_rank` | 3.29 |
| 86 | `tests/live/test_gate_reject_dashboard_live.py::test_gate_card_mobile_360` | 3.22 |
| 87 | `tests/live/test_retry_adopts_old_session.py::test_verify_stage_error_continue_reuses_the_old_session` | 3.20 |
| 88 | `tests/live/test_review_targets.py::test_plan_review_injects_plan_and_bounces` | 3.18 |
| 89 | `tests/live/test_dashboard_issue_card_mobile.py::test_mobile_360_checkbox_gap_and_title_truncation` | 3.16 |
| 90 | `tests/live/test_review_targets.py::test_diff_review_without_a_test_stage_gets_no_evidence` | 3.12 |
| 91 | `tests/live/test_issue_stop_edit.py::test_queued_banner_says_queue_stopped_when_paused` | 3.09 |
| 92 | `tests/live/test_branch_family_selfheal.py::test_restart_keeps_the_branch_and_resets_in_place` | 3.09 |
| 93 | `tests/live/test_dashboard_issue_rows.py::test_plain_row_click_opens_thread` | 3.05 |
| 94 | `tests/live/test_queue_live.py::test_pause_flag_blocks_dispatch_and_resume_starts_oldest` | 3.04 |
| 95 | `tests/live/test_attention_sound.py::test_thread_page_chimes_when_escalation_arrives` | 2.99 |
| 96 | `tests/live/test_restart_fresh.py::test_restart_with_rewritten_title_keeps_the_branch` | 2.94 |
| 97 | `tests/live/test_restart_fresh.py::test_restart_resets_the_workspace_in_place` | 2.93 |
| 98 | `tests/live/test_dashboard_issue_pipeline_filter.py::test_repo_filter_narrows_all_issues` | 2.91 |
| 99 | `tests/live/test_dashboard_queue_page.py::test_stop_all_and_start_queue_write_the_pause_flag` | 2.90 |
| 100 | `tests/live/test_issue_stop_edit.py::test_draft_banner_shows_edit_and_start` | 2.89 |
| 101 | `tests/live/test_gate_reject_dashboard_live.py::test_base_sync_purges_legacy_reject_target` | 2.88 |
| 102 | `tests/live/test_dashboard_issue_pipeline_filter.py::test_status_filter_narrows_all_issues` | 2.87 |
| 103 | `tests/live/test_dashboard_issues_consolidation.py::test_nav_offers_no_queue_entry` | 2.81 |
| 104 | `tests/live/test_dashboard_node_output_copy.py::test_agentic_copy_copies_full_markdown` | 2.77 |
| 105 | `tests/live/test_queue_live.py::test_poll_loop_subprocess_dispatches` | 2.76 |
| 106 | `tests/live/test_auto_model_live.py::test_auto_skips_the_busy_model_on_retry` | 2.74 |
| 107 | `tests/live/test_thread_config_resolver_paths.py::test_gate_card_shows_an_auto_pin_as_current_without_a_duplicate_option` | 2.73 |
| 108 | `tests/live/test_auto_model_dashboard_live.py::test_settings_priority_list_orders_reorders_and_saves` | 2.65 |
| 109 | `tests/live/test_implement_commit_link.py::test_implement_records_commit_url_and_timeline` | 2.64 |
| 110 | `tests/live/test_pr_gate_release.py::test_deploy_always_optional_payload_and_approve_deploys` | 2.61 |
| 111 | `tests/live/test_auto_model_dashboard_live.py::test_idle_unavailable_warning_banner` | 2.60 |
| 112 | `tests/live/test_implement_commit_link.py::test_implement_commit_url_none_when_rev_parse_fails` | 2.60 |
| 113 | `tests/live/test_draft_start.py::test_start_button_run_executes_pipeline_and_cuts_branch` | 2.56 |
| 114 | `tests/live/test_thread_config_resolver_paths.py::test_snapshot_pin_renders_its_stages` | 2.56 |
| 115 | `tests/live/test_implement_commit_link.py::test_implement_commit_url_none_when_github_unconfigured` | 2.55 |
| 116 | `tests/live/test_pr_gate_release.py::test_pr_stage_without_github_escalates_via_work_router` | 2.48 |
| 117 | `tests/live/test_dashboard_draft_section.py::test_queued_thread_is_not_listed_as_draft` | 2.47 |
| 118 | `tests/live/test_auto_model_dashboard_live.py::test_auto_option_hidden_when_curated_list_empty` | 2.46 |
| 119 | `tests/live/test_dashboard_issue_pipeline_filter.py::test_pipeline_column_shows_pinned_config` | 2.46 |
| 120 | `tests/live/test_queue_paused_banner.py::test_draft_banner_warns_when_queue_stopped` | 2.44 |
| 121 | `tests/live/test_queue_live.py::test_start_enqueues_and_worker_dispatches` | 2.42 |
| 122 | `tests/live/test_dashboard_issue_rows.py::test_mobile_stacked_card_clicks_and_no_hscroll` | 2.41 |
| 123 | `tests/live/test_dashboard_issue_pipeline_filter.py::test_pipeline_filter_narrows_and_clear_restores` | 2.35 |
| 124 | `tests/live/test_implement_commit_link.py::test_issue_page_shows_commit_link_beside_branch_link` | 2.33 |
| 125 | `tests/live/test_dashboard_node_output_labels.py::test_deploy_panel_command_shown_once_no_label` | 2.31 |
| 126 | `tests/live/test_dashboard_issue_api.py::test_attention_row_config_is_resolved_per_request` | 2.29 |
| 127 | `tests/live/test_branch_family_selfheal.py::test_cancel_sweeps_the_branch_family_too` | 2.25 |
| 128 | `tests/live/test_dashboard_new_issue_numeric_id.py::test_submit_lands_on_a_numeric_thread_id` | 2.25 |
| 129 | `tests/live/test_dashboard_node_output_html_escape.py::test_implement_panel_bare_tag_renders_as_literal_text` | 2.20 |
| 130 | `tests/live/test_thread_config_resolver_paths.py::test_gate_card_picker_is_empty_without_a_pinned_model` | 2.17 |
| 131 | `tests/live/test_branch_self_heal_realgit.py::test_self_heal_resets_branch_to_base_on_real_git` | 2.16 |
| 132 | `tests/live/test_dashboard_issue_card_mobile.py::test_desktop_1280_titles_keep_wrapping` | 2.15 |
| 133 | `tests/live/test_auto_model_live.py::test_warning_banner_when_the_sole_idle_model_is_unusable` | 2.15 |
| 134 | `tests/live/test_dashboard_markdown_table_wrap.py::test_sanitize_wrap_pipeline_active_content_never_reaches_dom` | 2.14 |
| 135 | `tests/live/test_shell_output_live.py::test_ci_evidence_carries_the_store_full_output` | 2.13 |
| 136 | `tests/live/test_dashboard_issue_rows.py::test_status_cell_click_opens_thread` | 2.06 |
| 137 | `tests/live/test_restart_fresh.py::test_escalation_continue_keeps_the_checkout` | 2.06 |
| 138 | `tests/live/test_thread_config_resolver_paths.py::test_curated_list_offers_auto_in_the_gate_card_model_picker` | 2.05 |
| 139 | `tests/live/test_dashboard_queue_page.py::test_mobile_stacked_card_pipeline_label_matches_desktop_header` | 2.04 |
| 140 | `tests/live/test_dashboard_queue_page.py::test_queue_url_redirects_to_consolidated_issues_page` | 2.04 |
| 141 | `tests/live/test_pr_gate_release.py::test_skip_deploy_ships_nothing` | 2.03 |
| 142 | `tests/live/test_dashboard_queue_page.py::test_thread_page_banner_agrees_with_queue_ranks` | 2.01 |
| 143 | `tests/live/test_issue_stop_edit.py::test_dequeue_sequence_unqueues_back_to_draft` | 2.00 |
| 144 | `tests/live/test_dashboard_new_issue_numeric_id.py::test_second_submit_takes_the_next_number` | 2.00 |
| 145 | `tests/live/test_thread_config_resolver_paths.py::test_pin_model_is_the_pickers_current_model` | 1.97 |
| 146 | `tests/live/test_dashboard_issue_rows.py::test_delete_button_opens_dialog_without_navigating` | 1.86 |
| 147 | `tests/live/test_issue_stop_edit.py::test_mobile_queued_banner_wraps_without_hscroll` | 1.85 |
| 148 | `tests/live/test_dashboard_issue_rows.py::test_checkbox_toggles_without_navigating` | 1.84 |
| 149 | `tests/live/test_branch_self_heal_realgit.py::test_cleanup_partial_failure_is_independent_on_real_git` | 1.82 |
| 150 | `tests/live/test_dashboard_issue_pipeline_filter.py::test_mobile_stacked_card_pipeline_label_no_hscroll` | 1.78 |
| 151 | `tests/live/test_dashboard_plan_table_mobile.py::test_desktop_table_fits_without_wrapper_scroll` | 1.78 |
| 152 | `tests/live/test_dashboard_issue_rows.py::test_drag_selection_does_not_navigate` | 1.73 |
| 153 | `tests/live/test_issue_stop_edit.py::test_stop_button_unqueues_back_to_draft` | 1.72 |
| 154 | `tests/live/test_branch_self_heal_realgit.py::test_cleanup_branches_sweeps_the_whole_family_real_git` | 1.66 |
| 155 | `tests/live/test_thread_config_resolver_paths.py::test_draft_display_follows_a_config_repin` | 1.63 |
| 156 | `tests/live/test_auto_model_live.py::test_auto_skips_the_unusable_model` | 1.63 |
| 157 | `tests/live/test_dashboard_issue_rows.py::test_timing_cell_replaces_the_created_column` | 1.62 |
| 158 | `tests/live/test_auto_model_dashboard_live.py::test_create_page_untouched_default_pins_auto` | 1.61 |
| 159 | `tests/live/test_dashboard_issue_rows.py::test_timing_cell_running_row_shows_started_without_a_completion_line` | 1.61 |
| 160 | `tests/live/test_auto_model_live.py::test_auto_picks_top_priority_and_probes_both` | 1.61 |
| 161 | `tests/live/test_dashboard_issue_rows.py::test_modified_click_does_not_navigate` | 1.60 |
| 162 | `tests/live/test_dashboard_issue_rows.py::test_thread_link_click_navigates_exactly_once` | 1.59 |
| 163 | `tests/live/test_issue_stop_edit.py::test_queued_banner_stop_and_recoloured_start_now` | 1.59 |
| 164 | `tests/live/test_issue_stop_edit.py::test_dequeue_lost_queue_delete_selfheals_on_worker_tick` | 1.56 |
| 165 | `tests/live/test_issue_stop_edit.py::test_edit_button_opens_prefilled_draft_editor` | 1.55 |
| 166 | `tests/live/test_auto_model_dashboard_live.py::test_create_page_auto_pins_the_sentinel_on_agent_stages` | 1.52 |
| 167 | `tests/live/test_issue_stop_edit.py::test_edit_guard_refuses_when_issue_left_draft` | 1.51 |
| 168 | `tests/live/test_draft_start.py::test_started_draft_does_not_stay_a_draft` | 1.49 |
| 169 | `tests/live/test_thread_config_resolver_paths.py::test_default_pointer_renders_without_pin_and_writes_no_pin` | 1.47 |
| 170 | `tests/live/test_shell_output_live.py::test_verify_full_output_above_old_store_cap_lands_unchanged` | 1.46 |
| 171 | `tests/live/test_shell_output_live.py::test_deploy_minimized_output_is_shorter_than_full` | 1.45 |
| 172 | `tests/live/test_branch_family_selfheal.py::test_self_heal_existing_branch_resets_to_the_base` | 1.43 |
| 173 | `tests/live/test_dashboard_queue_page.py::test_issues_page_contains_all_queue_sections` | 1.42 |
| 174 | `tests/live/test_dashboard_new_issue_numeric_id.py::test_waiting_queue_shows_the_full_numeric_id` | 1.42 |
| 175 | `tests/live/test_pr_gate_release.py::test_builtin_default_config_pauses_at_gate1_without_release_key` | 1.41 |
| 176 | `tests/live/test_queue_paused_banner.py::test_queued_banner_paused_without_queue_item` | 1.40 |
| 177 | `tests/live/test_branch_self_heal_realgit.py::test_held_branch_is_reused_not_reset_on_real_git` | 1.38 |
| 178 | `tests/live/test_shell_output_live.py::test_verify_minimized_output_is_shorter_than_full` | 1.33 |
| 179 | `tests/live/test_previous_runs_card.py::test_previous_run_entry_joins_node_runs_for_run_number_and_duration` | 1.32 |
| 180 | `tests/live/test_queue_numeric_tiebreak.py::test_identical_enqueue_time_numeric_ids_rank_numerically` | 1.29 |
| 181 | `tests/live/test_queue_paused_banner.py::test_api_queue_paused_flag_shapes` | 1.27 |
| 182 | `tests/live/test_dashboard_new_issue_numeric_id.py::test_issues_page_shows_the_full_numeric_id` | 1.25 |
| 183 | `tests/live/test_mcp_one_shot_guard.py::test_report_error_escape_hatch_over_the_real_protocol` | 1.25 |
| 184 | `tests/live/test_dashboard_new_issue_numeric_id.py::test_issues_page_at_360_shows_full_id_without_page_scroll` | 1.22 |
| 185 | `tests/live/test_mcp_one_shot_guard.py::test_late_report_writes_the_agent_error_marker` | 1.22 |
| 186 | `tests/live/test_dashboard_issue_api.py::test_rows_carry_config_and_configs_is_distinct_sorted` | 1.20 |
| 187 | `tests/live/test_thread_mirror_live.py::test_reconcile_gate_rereads_when_the_thread_row_moves` | 1.20 |
| 188 | `tests/live/test_auto_model_dashboard_live.py::test_create_page_duplicate_mode_gets_the_auto_default` | 1.20 |
| 189 | `tests/live/test_dashboard_detail_timing.py::test_timeline_rows_render_event_timestamps` | 1.14 |
| 190 | `tests/live/test_mcp_one_shot_guard.py::test_guard_reset_by_the_nodes_re_registration` | 1.11 |
| 191 | `tests/live/test_numeric_thread_ids.py::test_cli_start_allocates_numeric_id_and_pauses_at_a_decision_point` | 1.09 |
| 192 | `tests/live/test_thread_mirror_live.py::test_reconcile_backfills_display_fields` | 1.07 |
| 193 | `tests/live/test_mcp_one_shot_guard.py::test_first_submit_records_then_second_is_refused` | 1.07 |
| 194 | `tests/live/test_dashboard_node_output_labels.py::test_deploy_toggle_lazy_loads_and_summary_drops_command` | 1.05 |
| 195 | `tests/live/test_auto_model_dashboard_live.py::test_settings_defaults_save_deletes_stale_default_model` | 1.04 |
| 196 | `tests/live/test_dashboard_node_output_copy.py::test_shell_copy_missing_side_item_reports_failure` | 1.03 |
| 197 | `tests/live/test_dashboard_issue_rows.py::test_keyboard_enter_on_thread_link_opens_thread` | 1.03 |
| 198 | `tests/live/test_thread_config_resolver_paths.py::test_missing_name_pin_falls_through_to_the_default_pointer` | 1.02 |
| 199 | `tests/live/test_queue_numeric_tiebreak.py::test_identical_enqueue_time_non_numeric_ids_keep_lexicographic_rank` | 0.97 |
| 200 | `tests/live/test_dashboard_queue_page.py::test_mobile_no_horizontal_scroll` | 0.95 |
| 201 | `tests/live/test_dashboard_detail_timing.py::test_completed_node_card_shows_took_from_node_runs` | 0.94 |
| 202 | `tests/live/test_dashboard_issues_consolidation.py::test_mobile_360_consolidated_page_no_hscroll` | 0.94 |
| 203 | `tests/live/test_dashboard_queue_page.py::test_waiting_list_renders_in_fifo_order` | 0.92 |
| 204 | `tests/live/test_thread_config_resolver_paths.py::test_builtin_default_renders_when_store_resolves_nothing` | 0.92 |
| 205 | `tests/live/test_thread_config_resolver_paths.py::test_legacy_version_pin_renders_and_is_not_upgraded` | 0.86 |
| 206 | `tests/live/test_dashboard_issue_api.py::test_configs_has_no_phantom_options_after_unpin` | 0.85 |
| 207 | `tests/live/test_mcp_one_shot_guard.py::test_unregistered_session_cannot_submit` | 0.83 |
| 208 | `tests/live/test_mcp_one_shot_guard.py::test_initialize_advertises_the_one_report_rule` | 0.82 |
| 209 | `tests/live/test_dashboard_queue_page.py::test_api_queue_snapshot_contract` | 0.82 |
| 210 | `tests/live/test_issue_stop_edit.py::test_edit_draft_sequence_saves_in_place_and_re_pins` | 0.81 |
| 211 | `tests/live/test_thread_mirror_live.py::test_reconcile_mirrors_run_timing_fields` | 0.80 |
| 212 | `tests/live/test_dashboard_queue_page.py::test_api_queue_flags_deleted_threads` | 0.75 |
| 213 | `tests/live/test_numeric_thread_ids.py::test_allocation_sequence_persists_the_counter` | 0.71 |
| 214 | `tests/live/test_mcp_one_shot_guard.py::test_tool_descriptions_carry_the_contract_over_the_wire` | 0.69 |
| 215 | `tests/live/test_auto_model_dashboard_live.py::test_create_page_empty_list_warning_is_mobile_safe` | 0.69 |
| 216 | `tests/live/test_numeric_thread_ids.py::test_deleted_numbers_are_not_reused` | 0.66 |
| 217 | `tests/live/test_dashboard_node_output_labels.py::test_mobile_panels_no_hscroll_touch_targets` | 0.64 |
| 218 | `tests/live/test_gate_reject_dashboard_live.py::test_node_drawer_has_no_reject_loops_back_setting` | 0.63 |
| 219 | `tests/live/test_implement_commit_link.py::test_commit_link_no_horizontal_scroll_at_360px` | 0.63 |
| 220 | `tests/live/test_dashboard_node_output_copy.py::test_shell_copy_disabled_while_loading_then_copies_delayed_text` | 0.61 |
| 221 | `tests/live/test_auto_model_dashboard_live.py::test_create_page_empty_curated_list_shows_warning` | 0.61 |
| 222 | `tests/live/test_thread_mirror_live.py::test_reconcile_prunes_orphan_items` | 0.57 |
| 223 | `tests/live/test_numeric_thread_ids.py::test_stale_counter_skips_existing_threads` | 0.56 |
| 224 | `tests/live/test_dashboard_issue_api.py::test_unpinned_thread_resolves_the_default_pointer` | 0.55 |
| 225 | `tests/live/test_dashboard_node_output_labels.py::test_previous_run_legacy_truncated_item_keeps_capped_marker` | 0.54 |
| 226 | `tests/live/test_dashboard_node_output_html_escape.py::test_issue_panel_bare_tag_renders_as_literal_text` | 0.54 |
| 227 | `tests/live/test_dashboard_thread_id_api.py::test_numeric_thread_appears_in_issues_api` | 0.53 |
| 228 | `tests/live/test_dashboard_node_output_copy.py::test_agentic_raw_markdown_toggle` | 0.53 |
| 229 | `tests/live/test_dashboard_node_output_copy.py::test_shell_copy_expanded_state_copies_loaded_item` | 0.51 |
| 230 | `tests/live/test_dashboard_thread_id_api.py::test_sequential_allocations_return_1_and_2_and_persist` | 0.50 |
| 231 | `tests/live/test_dashboard_plan_table_mobile.py::test_mobile_wide_table_scrolls_inside_card_no_page_hscroll` | 0.49 |
| 232 | `tests/live/test_draft_start.py::test_new_issue_submit_sequence_drafts_the_thread` | 0.48 |
| 233 | `tests/live/test_draft_start.py::test_draft_write_creates_no_run_and_no_side_effects` | 0.48 |
| 234 | `tests/live/test_dashboard_node_output_copy.py::test_shell_copy_store_failure_reports_failure` | 0.46 |
| 235 | `tests/live/test_dashboard_issue_api.py::test_rows_carry_repo_and_repos_is_distinct_sorted` | 0.46 |
| 236 | `tests/live/test_dashboard_thread_id_api.py::test_stale_counter_skips_existing_threads` | 0.45 |
| 237 | `tests/live/test_dashboard_node_output_html_escape.py::test_plan_panel_table_cell_html_renders_as_text_and_stays_wrapped` | 0.45 |
| 238 | `tests/live/test_dashboard_node_output_labels.py::test_previous_run_missing_store_item_falls_back_to_preview` | 0.45 |
| 239 | `tests/live/test_dashboard_thread_id_api.py::test_parallel_allocations_return_distinct_ids` | 0.43 |
| 240 | `tests/live/test_dashboard_node_output_labels.py::test_verify_toggle_summary_drops_command_keeps_metadata` | 0.43 |
| 241 | `tests/live/test_implement_commit_link.py::test_issue_page_omits_commit_link_when_field_absent` | 0.43 |
| 242 | `tests/live/test_numeric_thread_ids.py::test_malformed_counter_starts_at_one` | 0.42 |
| 243 | `tests/live/test_dashboard_node_output_copy.py::test_shell_copy_full_output_from_collapsed_state` | 0.42 |
| 244 | `tests/live/test_dashboard_node_output_copy.py::test_mobile_no_hscroll_touch_targets` | 0.42 |
| 245 | `tests/live/test_dashboard_node_output_labels.py::test_previous_run_legacy_entry_falls_back_to_preview` | 0.40 |
| 246 | `tests/live/test_dashboard_node_output_labels.py::test_previous_run_entry_shows_full_output_directly` | 0.40 |
| 247 | `tests/live/test_dashboard_node_output_labels.py::test_truncation_hint_absent_page_wide` | 0.36 |
| 248 | `tests/live/test_dashboard_detail_timing.py::test_detail_page_meta_strip_mobile_no_hscroll` | 0.34 |
| 249 | `tests/live/test_pr_gate_release.py::test_two_gates_after_pr_fail_loudly` | 0.34 |
| 250 | `tests/live/test_numeric_thread_ids.py::test_explicit_numeric_ids_are_accepted_and_duplicates_raise_409` | 0.34 |
| 251 | `tests/live/test_dashboard_node_output_html_escape.py::test_thread_page_no_horizontal_scroll_at_360` | 0.33 |
| 252 | `tests/live/test_dashboard_node_output_html_escape.py::test_sanitizer_active_content_never_reaches_dom` | 0.33 |
| 253 | `tests/live/test_dashboard_node_output_labels.py::test_verify_panel_command_shown_once_no_label` | 0.33 |
| 254 | `tests/live/test_thread_config_resolver_paths.py::test_new_issue_page_picker_defaults_to_auto` | 0.32 |
| 255 | `tests/live/test_dashboard_node_output_html_escape.py::test_plan_panel_bare_tag_renders_as_literal_text` | 0.31 |
| 256 | `tests/live/test_dashboard_node_output_html_escape.py::test_plan_panel_heading_html_renders_as_text` | 0.30 |
| 257 | `tests/live/test_dashboard_markdown_table_wrap.py::test_new_issue_preview_route_wraps_table_no_page_hscroll` | 0.30 |
| 258 | `tests/live/test_numeric_thread_ids.py::test_existence_check_primitive` | 0.28 |
| 259 | `tests/live/test_dashboard_thread_id_api.py::test_malformed_counter_starts_at_one` | 0.13 |
| 260 | `tests/live/test_thread_config_resolver_paths.py::test_store_get_wire_format_through_the_dashboard_proxy` | 0.13 |
| 261 | `tests/live/test_dashboard_thread_id_api.py::test_counter_ahead_of_threads_is_not_rewound` | 0.12 |

## Appendix B — per-module rollup (all 50 modules, run 2)

| Module | Tests | Sum (s) | Mean (s) | % of total |
|---|---|---|---|---|
| `test_previous_runs_card.py` | 5 | 151.21 | 30.24 | 13.4% |
| `test_attention_sound.py` | 7 | 115.73 | 16.53 | 10.3% |
| `test_dashboard_queue_page.py` | 21 | 83.34 | 3.97 | 7.4% |
| `test_draft_queued_pipeline_display.py` | 2 | 76.26 | 38.13 | 6.8% |
| `test_dashboard_detail_timing.py` | 6 | 59.04 | 9.84 | 5.2% |
| `test_queue_live.py` | 10 | 49.18 | 4.92 | 4.4% |
| `test_watchdog_platform_kill.py` | 1 | 46.45 | 46.45 | 4.1% |
| `test_dashboard_issue_rows.py` | 13 | 37.81 | 2.91 | 3.4% |
| `test_thread_config_resolver_paths.py` | 14 | 36.48 | 2.61 | 3.2% |
| `test_issue_stop_edit.py` | 13 | 31.79 | 2.45 | 2.8% |
| `test_dashboard_draft_section.py` | 5 | 29.43 | 5.89 | 2.6% |
| `test_gate_reject_dashboard_live.py` | 5 | 26.25 | 5.25 | 2.3% |
| `test_dashboard_escalation_retry.py` | 3 | 24.31 | 8.10 | 2.2% |
| `test_gate_reject_destination_live.py` | 5 | 22.80 | 4.56 | 2.0% |
| `test_auto_model_dashboard_live.py` | 11 | 21.70 | 1.97 | 1.9% |
| `test_retry_cap_boundary.py` | 2 | 20.82 | 10.41 | 1.8% |
| `test_dashboard_issue_table_no_hscroll.py` | 3 | 20.04 | 6.68 | 1.8% |
| `test_dashboard_issues_consolidation.py` | 4 | 18.11 | 4.53 | 1.6% |
| `test_restart_fresh.py` | 5 | 17.00 | 3.40 | 1.5% |
| `test_dashboard_issue_pipeline_filter.py` | 6 | 16.39 | 2.73 | 1.5% |
| `test_retry_adopts_old_session.py` | 4 | 14.84 | 3.71 | 1.3% |
| `test_pr_gate_release.py` | 6 | 14.01 | 2.33 | 1.2% |
| `test_queue_float_rank_dispatch.py` | 1 | 13.71 | 13.71 | 1.2% |
| `test_dashboard_node_output_copy.py` | 9 | 13.35 | 1.48 | 1.2% |
| `test_agent_error_escalation.py` | 3 | 13.18 | 4.39 | 1.2% |
| `test_auto_model_live.py` | 5 | 11.62 | 2.32 | 1.0% |
| `test_dashboard_escalation_card_prefill.py` | 1 | 11.39 | 11.39 | 1.0% |
| `test_implement_commit_link.py` | 6 | 11.18 | 1.86 | 1.0% |
| `test_cli_reject_target_live.py` | 2 | 10.38 | 5.19 | 0.9% |
| `test_review_targets.py` | 3 | 10.30 | 3.43 | 0.9% |
| `test_dashboard_new_issue_numeric_id.py` | 5 | 8.14 | 1.63 | 0.7% |
| `test_branch_self_heal_realgit.py` | 4 | 7.02 | 1.75 | 0.6% |
| `test_mcp_one_shot_guard.py` | 7 | 6.99 | 1.00 | 0.6% |
| `test_dashboard_node_output_labels.py` | 10 | 6.91 | 0.69 | 0.6% |
| `test_branch_family_selfheal.py` | 3 | 6.77 | 2.26 | 0.6% |
| `test_watchdog_nextless_repair.py` | 1 | 6.64 | 6.64 | 0.6% |
| `test_shell_output_live.py` | 4 | 6.37 | 1.59 | 0.6% |
| `test_dashboard_issue_api.py` | 5 | 5.35 | 1.07 | 0.5% |
| `test_dashboard_issue_card_mobile.py` | 2 | 5.31 | 2.66 | 0.5% |
| `test_dashboard_issue_bulk_delete.py` | 1 | 5.12 | 5.12 | 0.5% |
| `test_queue_paused_banner.py` | 3 | 5.11 | 1.70 | 0.5% |
| `test_draft_start.py` | 4 | 5.01 | 1.25 | 0.4% |
| `test_dashboard_node_output_html_escape.py` | 7 | 4.46 | 0.64 | 0.4% |
| `test_numeric_thread_ids.py` | 7 | 4.06 | 0.58 | 0.4% |
| `test_thread_mirror_live.py` | 4 | 3.64 | 0.91 | 0.3% |
| `test_pipeline_delete_config_timing.py` | 1 | 3.63 | 3.63 | 0.3% |
| `test_dashboard_markdown_table_wrap.py` | 2 | 2.44 | 1.22 | 0.2% |
| `test_dashboard_plan_table_mobile.py` | 2 | 2.27 | 1.14 | 0.2% |
| `test_queue_numeric_tiebreak.py` | 2 | 2.26 | 1.13 | 0.2% |
| `test_dashboard_thread_id_api.py` | 6 | 2.16 | 0.36 | 0.2% |
