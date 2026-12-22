# Research report — quant frameworks with a relaxed broker set (issue 58)

- **Date:** 2026-12-22 (all star counts, release dates, and `pushed_at` values below were observed on this date via the GitHub API; star counts move, so re-check before acting)
- **Repositories inspected:** [freqtrade/freqtrade](https://github.com/freqtrade/freqtrade), [hummingbot/hummingbot](https://github.com/hummingbot/hummingbot), [vnpy/vnpy](https://github.com/vnpy/vnpy), [mementum/backtrader](https://github.com/mementum/backtrader), [QuantConnect/Lean](https://github.com/QuantConnect/Lean) (+ its first-party `Lean.Brokerages.*` plugin repos), [microsoft/qlib](https://github.com/microsoft/qlib), [openbq-org/OpenBB](https://github.com/openbq-org/OpenBB), [polakowo/vectorbt](https://github.com/polakowo/vectorbt), [ccxt/ccxt](https://github.com/ccxt/ccxt), [nautechsystems/nautilus_trader](https://github.com/nautechsystems/nautilus_trader), [quantopian/zipline](https://github.com/quantopian/zipline), [AI4Finance-Foundation/FinRL](https://github.com/AI4Finance-Foundation/FinRL), [TauricResearch/TradingAgents](https://github.com/TauricResearch/TradingAgents), and the broker SDKs listed in §3
- **Versions observed:** Freqtrade `2026.11` (2026-11-30) · Hummingbot `v2.18.0` (2026-11-18) · vn.py `4.6.0` (2026-12-22) · Backtrader latest tag `1.94.15.104` (no GitHub Releases; last push 2024-08-19) · LEAN pushed 2026-12-22 (its GitHub Releases list stops at `v2.4.0.1` from 2017 — use push date / Docker image, not Releases, for LEAN) · Qlib `v0.9.8` (2026-10-08) · OpenBB `openbb-v5.0.0` (2026-09-30) · VectorBT `v1.2.2` (2026-11-28) · CCXT `v4.5.98` (2026-12-17) · NautilusTrader `v2.0.0rc11` (2026-12-14) · Zipline `1.4.1` (2020-10-05) · FinRL last push 2026-12-15 · TradingAgents last push 2026-12-15
- **Licenses:** Freqtrade GPL-3.0 · Hummingbot Apache-2.0 · vn.py MIT · Backtrader GPL-3.0 · LEAN Apache-2.0 · Qlib MIT · OpenBB Apache-2.0 (the LICENSE file states Apache-2.0 even though the GitHub API reports `NOASSERTION`) · VectorBT Apache-2.0 **with the Commons Clause** (see §4.7 — no right to "Sell" it) · CCXT MIT · NautilusTrader LGPL-3.0 · Zipline Apache-2.0 · FinRL MIT · TradingAgents Apache-2.0
- **Scope:** research only. One new report, no PAB code, config, dependency, Docker, or test changes. **This report authorises no live-money trading and no PAB integration.** The next step, if any, is the paper-trading-only pilot in §7.
- **Missing predecessor:** the first report, `docs/quant-framework-research.md`, does **not** exist in this worktree, is not in `git log --all` history, and no file in the repo mentions quant / moomoo / backtest. Its findings, candidate set, and scoring therefore could not be recovered or delta-checked. This report is self-contained and derives its criteria solely from this issue; if the first report lands later, re-run the §2 rubric against it rather than assuming agreement.

## Recommendation

Relaxing "moomoo only" to "at least one of moomoo, Webull, Alpaca, IBKR" changes the answer materially: the strongest framework is no longer the one with the best (stale) moomoo path. It is the one with maintained, first-party live execution for the two brokers that have clean, well-documented public APIs.

1. **Primary: QuantConnect LEAN — if the priority is US equities / options / futures via Alpaca or Interactive Brokers.** LEAN is the only ≥10k-star candidate with first-party, recently-pushed live brokerage plugins for *two* of the four brokers (`QuantConnect/Lean.Brokerages.Alpaca`, pushed 2026-12-21; `QuantConnect/Lean.Brokerages.InteractiveBrokers`, Apache-2.0, pushed 2026-12-21), plus native backtesting, native charting (`QCAlgorithm.Plotting` / `Chart`), Python *and* C# strategies, and Docker deployment. It has **no moomoo path** and only a brokerage *model* (fees / order properties) for Webull — no Webull execution plugin was found — so it is a US-broker pick, not a moomoo pick.
2. **Runner-up: vn.py (VeighNa) — if moomoo / Hong Kong access matters.** vn.py's requirement-6 pass rests on the recent third-party IBKR gateway (`vnpy/vnpy_ib`, MIT, pushed 2026-10-05) only. Its Futu/moomoo gateway, `veighna-global/vnpy_futu`, is **stale** (last push 2022-11-09, Python 3.7–3.10 badges) and predates vn.py 4.6.0 (Python 3.13/3.14), so moomoo is a port/repair work item (shown as `B` in §5), not a maintained integration. vn.py also has no Alpaca or Webull gateway; both would be new `GatewayBase` work. Pick it only if the moomoo/HK requirement is real, and budget for the Futu port.
3. **Conditional alternative: NautilusTrader — if deterministic, event-driven, production-grade execution matters more than a GUI or charting.** It has a native Interactive Brokers adapter (`crates/adapters/interactive_brokers`, with live example notebooks) and a unified backtest/live engine, but **no Alpaca, moomoo, or Webull adapter**, **no native charting**, a Rust core with Python as control plane, and a steep learning curve. It is an IBKR-first, build-the-rest-yourself pick.

Do **not** pick Freqtrade, Hummingbot, Backtrader, Qlib, OpenBB, VectorBT, Zipline, FinRL, or TradingAgents as the primary framework for this requirement set, for the gate reasons in §5 — several are excellent at one thing (Freqtrade/Hummingbot crypto trading, VectorBT backtesting, Qlib research), but each fails at least one hard gate below, most commonly the broker gate or the live-trading gate.

---

## 1. The six requirements, operationalised

| # | Requirement (from the issue) | Interpretation frozen for this report |
|---|---|---|
| 1 | Live trading using own strategy | A custom strategy can be authored freely — Python class/file, DSL, or rule builder — without forking the core, and can run live (not only in a simulator). The old "existing Python strategy script" constraint is dropped, per the issue. |
| 2 | Open source, self hosted | Permissive or otherwise inspectable OSS licence (Commons Clause / "Sell" restrictions flagged, not silently passed), runs locally or on own infrastructure (ideally Docker); no hosted-only SaaS dependency for trading. |
| 3 | Backtest support | Native backtest, or a credible build-ourselves path (documented extension point + data source + effort estimate in §6). |
| 4 | Graph support for backtest or live | **Charting is the primary meaning**: price/candle charts, indicators, equity / drawdown curves, live or backtest. A workflow / state graph (experiment DAG, node graph) is *not* the same thing and is noted separately where a framework has one; the two are never conflated. |
| 5 | ≥ 10k GitHub stars | Hard gate, count recorded 2026-12-22 via the GitHub API. Sub-10k candidates are listed in §2.2, not silently dropped. |
| 6 | Native integration with ≥1 of moomoo / Webull / Alpaca / IBKR | **Native** = first-party connector in the core repo, or a first-party plugin repo under the same organisation, maintained (recent push). **Third-party OSS** = separate repo, licence + last push checked. **Buildable** = a documented broker/exchange/connector extension point *plus* a reachable broker API (§3). A model-only stub (fees / order properties with no execution code) does **not** count as native. |

### Hard gates vs scored dimensions

Hard gates: ≥10k stars, OSS licence, self-hostable, freely authorable custom strategy, ≥1 broker path (native / third-party OSS / buildable). Failing any hard gate excludes a candidate from the primary recommendation, however good its other features.

Scored dimensions (only for gate survivors, §5): backtest depth, charting, broker quality, maintenance / project health, and build effort for gaps (lower is better). Scores are ordinal judgements on the evidence cited, not precise measurements — the evidence, not the score, is the decision input.

### Evidence standard

Every gate decision cites a primary source: the repo's README / LICENSE / file tree via the GitHub API, a broker's own API docs or official SDK repo, or a `gh api` star/release record dated 2026-12-22. No blog or second-hand claim decides a gate. Where a claim could not be verified from a primary source (e.g. Webull paper-trading availability), the report says so instead of asserting it.

---

## 2. Candidate universe and the ≥10k-star gate

The pool below was checked uniformly (GitHub API: stars, licence, archived, `pushed_at`, latest release) before any feature assessment.

### 2.1 Passing the star gate

| Candidate | Stars (2026-12-22) | Licence | Archived? | Last push | Latest release |
|---|---:|---|---|---|---|
| TauricResearch/TradingAgents | 127,026 | Apache-2.0 | No | 2026-12-15 | — |
| openbq-org/OpenBB | 76,759 | Apache-2.0* | No | 2026-11-29 | `openbb-v5.0.0` (2026-09-30) |
| freqtrade/freqtrade | 58,184 | GPL-3.0 | No | 2026-12-22 | `2026.11` (2026-11-30) |
| microsoft/qlib | 51,298 | MIT | No | 2026-12-09 | `v0.9.8` (2026-10-08) |
| vnpy/vnpy | 46,832 | MIT | No | 2026-12-21 | `4.6.0` (2026-12-22) |
| ccxt/ccxt | 45,316 | MIT | No | 2026-12-21 | `v4.5.98` (2026-12-17) |
| nautechsystems/nautilus_trader | 32,538 | LGPL-3.0 | No | 2026-12-22 | `v2.0.0rc11` (2026-12-14) |
| mementum/backtrader | 23,962 | GPL-3.0 | No | **2024-08-19** | tag `1.94.15.104`, no GitHub Releases |
| hummingbot/hummingbot | 21,834 | Apache-2.0 | No | 2026-12-17 | `v2.18.0` (2026-11-18) |
| QuantConnect/Lean | 23,129 | Apache-2.0 | No | 2026-12-22 | `v2.4.0.1` (2017 — stale Releases list; see header) |
| quantopian/zipline | 20,337 | Apache-2.0 | No | **2024-02-13** | `1.4.1` (2020-10-05) |
| AI4Finance-Foundation/FinRL | 17,370 | MIT | No | 2026-12-15 | — |
| polakowo/vectorbt | 10,255 | Apache-2.0 + Commons Clause | No | 2026-11-28 | `v1.2.2` (2026-11-28) |

\* OpenBB's GitHub API licence field reads `NOASSERTION`, but the repository LICENSE file itself states Apache-2.0. VectorBT's `NOASSERTION` resolves to "Apache 2.0 with Commons Clause" in `LICENSE.md` — the Commons Clause removes the right to *Sell* the software (including fee-based hosting/consulting whose value derives from it). That is a commercial-use restriction, not a research/self-host blocker, but it is flagged here rather than passed silently.

### 2.2 Excluded by the star gate (recorded, not omitted)

| Candidate | Stars (2026-12-22) | Why it was considered |
|---|---:|---|
| Drakkar-Software/OctoBot | 7,065 | Crypto trading bot with a UI, similar shape to Freqtrade |
| jesse-ai/jesse | 8,931 | Python trading bot with backtesting |
| kernc/backtesting.py | 9,456 | Popular single-file backtesting library |
| Superalgos/Superalgos | 5,865 | Visual bot designer + charting + backtesting (last release 2024-11-02) |
| AI4Finance-Foundation/FinRL-Trading | 4,048 | The production/live successor FinRL points to — below gate, so FinRL's live story inherits this failure |

Passing the star gate does not imply passing the other gates. CCXT, for example, is a unified exchange-API *library*, not a strategy framework; TradingAgents is an agentic research terminal; OpenBB is a data platform. §4 assesses each survivor against all six requirements.

---

## 3. The four brokers, verified independently

Requirement 6 cannot be scored until the broker side is verified: a framework connector is only as good as the API it wraps.

### 3.1 Moomoo (and Futu)

- **Official API exists.** Moomoo publishes an OpenAPI with official documentation at `openapi.moomoo.com/moomoo-api-doc/` and an official Python SDK, `MooMooOpen/py-moomoo-api` (47 stars, Apache-2.0, last push 2026-04-01, `pip install moomoo-api`). Its Futu sister project, `FutunnOpen/py-futu-api` (1,338 stars, Apache-2.0), is the same architecture under the Futu brand.
- **Architecture caveat — a vendor gateway is mandatory.** Python scripts do not talk to the broker directly: a local **moomoo OpenD** (or FutuOpenD) gateway client must be running first, and the SDK talks to it on `127.0.0.1:11111` over JSON/Protobuf. Market data, K-line, order-book and trade APIs are exposed through quote/trade contexts; the README example uses `TrdEnv.SIMULATE` for a paper-style environment and `unlock_trade(password=...)` before ordering.
- **Scope:** Hong Kong, US, and (data) China markets are the documented focus. Account eligibility, market-data subscription, and whether an OpenD build exists for the host OS are broker-side gates to confirm at pilot time — the SDK README alone does not settle them.
- **Verdict:** reachable, but through a vendor binary gateway, not a pure cloud REST API. Any framework integration inherits that dependency.

### 3.2 Webull

- **An official API exists now — this was the riskiest assumption, and it is confirmed.** `webull-inc/webull-openapi-python-sdk` (87 stars, Apache-2.0, release `3.1.3` on 2026-12-14) states it applies to Webull Hong Kong, US, JP, SG, TH, AU, MY, UK, BR, MX, ZA, and EU customers. It exposes HTTP, gRPC (order-status push), and MQTT (real-time market data) protocols for order create/modify/cancel, market data, and account/position queries, and requires an app key/secret generated in the broker's web console. Per-region developer docs are linked from the SDK README.
- **Unverified:** whether the current SDK offers a paper/simulation environment. The README inspected does not state one. Do not assume paper trading for Webull — check the regional developer docs before any pilot that needs a non-live environment.
- **Verdict:** a real, first-party, recently-released API — usable as a buildable target. Young (87 stars, first releases in late 2026), so expect thin third-party coverage and regional variation.

### 3.3 Alpaca

- **Mature official API, free paper trading.** The official Python SDK `alpacahq/alpaca-py` (1,641 stars, Apache-2.0, `v0.45.0` on 2026-11-05, Python 3.11+) covers REST, WebSocket, and SSE for trading and market data. (The older `alpaca-trade-api-python` is archived; do not build on it.) Paper and live are separate API keys / environments, which is why Alpaca is the easiest broker to pilot safely.
- **Scope:** US equities, options, and crypto via the US brokerage; market data via the data API. This is the most framework-friendly of the four brokers.

### 3.4 Interactive Brokers (IBKR)

- **TWS API via a local gateway.** Trading requires a running Trader Workstation (TWS) or IB Gateway; the official TWS API is a socket protocol, wrapped in Python by `ib-api-reloaded/ib_async` (1,841 stars, BSD-2-Clause, last push 2026-12-15; the predecessor `erdewit/ib_insync` is archived). The `ib_async` README notes IBKR requires TWS / IB Gateway 10.50.1+ from 15 December 2026, speaking protobuf server versions 226+.
- **Paper trading** is available through TWS/IB Gateway paper accounts. Markets are global: equities, futures, options, FX, crypto (via IB's offering).
- **Verdict:** fully reachable, but it drags a Java gateway process into the deployment and its API versions move on IBKR's schedule — a recurring maintenance cost for every framework that wraps it.

**Broker-side summary:** all four brokers have a usable public API today. The risk ranking is Webull (youngest SDK, paper unconfirmed) > moomoo (vendor gateway binary) > IBKR (gateway process + version churn) > Alpaca (cleanest REST/WebSocket, free paper). No framework should be rejected on the grounds that "the broker has no API" — rejection must come from the framework side.

---

## 4. Per-candidate deep dives

Each section follows the same shape: what it is / strategy authoring / self-hosting / backtest / graph / brokers / build gaps / benefits & downsides. "Native" for brokers uses the §1 definition.

### 4.1 QuantConnect LEAN — primary recommendation

- **What it is / strategy:** an event-driven algorithmic trading engine in C# with a Python strategy API (`QCAlgorithm`, `Algorithm.Python/` in the tree). Strategies are ordinary Python or C# classes; indicators, order types, and portfolio handling are built in. Live trading runs the same algorithm through the LEAN CLI, not a separate code path.
- **Self-hosting:** Apache-2.0, runs on Linux/macOS/Windows via `Dockerfile` / `DockerfileJupyter` / devcontainer in the repo; self-hosted data via LEAN's data providers (QuantConnect's own data is licensed separately — budget for data, the engine is free).
- **Backtest:** native, event-driven, multi-asset (equities, options, futures, FX, crypto), with commissions, slippage models, and a `BacktestingBrokerage` in core. This is the strongest backtest in the set for US multi-asset work.
- **Graph:** native charting — `Common/Chart.cs`, `Algorithm/QCAlgorithm.Plotting.cs`, `Algorithm.Python/CustomChartingAlgorithm.py`, plus `Report/ReportCharts.py` for post-backtest reports. Candles, indicators, and equity/drawdown series are first-class. No workflow/state graph is offered — and none is needed; do not mistake the engine's event pipeline for a user workflow graph.
- **Brokers:** **Alpaca — first-party plugin** `QuantConnect/Lean.Brokerages.Alpaca` (18 stars, pushed 2026-12-21; note: no LICENSE file detected in the API for this repo — confirm licence terms before redistributing the plugin). **IBKR — first-party plugin** `QuantConnect/Lean.Brokerages.InteractiveBrokers` (85 stars, Apache-2.0, pushed 2026-12-21). **Webull — model only**: `Common/Brokerages/WebullBrokerageModel.cs`, `WebullFeeModel`, `WebullOrderProperties` exist in core, but no `Lean.Brokerages.Webull` execution plugin was found (404) — fees/validation without execution is not a broker integration. **Moomoo — no path found.**
- **Build gaps:** Webull execution = implement a `Brokerage` plugin from `QuantConnect/Lean.Brokerages.Template` against the Webull OpenAPI SDK, effort **M–L** in C#, main risk is the young Webull SDK and unconfirmed paper environment. Moomoo = same pattern plus the OpenD gateway dependency, effort **L**. Neither is needed to pass requirement 6 via Alpaca/IBKR.
- **Benefits:** only candidate with two maintained first-party live plugins; best-in-set US backtest + charting; Python strategy authoring without forking.
- **Downsides:** C# core means plugin work is C#, not Python; data licensing is a separate cost; LEAN's GitHub Releases list is misleadingly stale (2017) — judge by push date and Docker image; Webull/moomoo absent.

### 4.2 vn.py (VeighNa) — runner-up, moomoo/HK pick

- **What it is / strategy:** a Python quant-trading framework (v4.6.0) organised around a `MainEngine` + pluggable gateways, with CTA, portfolio, and spread strategies, plus an `vnpy/alpha` ML/research module. Strategies are Python classes registered against a gateway; the GUI (VeighNa Trader) is the usual front end.
- **Self-hosting:** MIT, Windows/Linux/macOS, Python 3.13/3.14. No `Dockerfile` was found in the repo — self-hosting is a native/desktop install, not a one-command container. That is a deployment disadvantage vs LEAN/Freqtrade.
- **Backtest:** native — `examples/cta_backtesting/`, `examples/portfolio_backtesting/`, `examples/spread_backtesting/`, `vnpy/alpha/strategy/backtesting.py`, with notebooks.
- **Graph:** native charting — `vnpy/chart/` (axis/item/manager/widget) and `examples/candle_chart/`, plus the GUI's candle-chart widget. Live and backtest charts are both covered.
- **Brokers:** **Moomoo/Futu — third-party OSS, stale.** `veighna-global/vnpy_futu` (58 stars, MIT, `FutuGateway(BaseGateway)` over `futu-api`) was last pushed **2022-11-09** with Python 3.7–3.10 badges — it predates vn.py 4.x and will not be assumed to install or work on vn.py 4.6.0. A newer fork, `hexonal/vnpy_futu` (0 stars, pushed 2026-08-10), targets a *fork* of vnpy, not upstream — unproven. **IBKR — third-party OSS, recent.** `vnpy/vnpy_ib` (83 stars, MIT, pushed 2026-10-05, based on TWS API `ibapi` 10.45.1.1). **Alpaca — no path found** (no `vnpy_alpaca`, no search hit). **Webull — no path found.**
- **Build gaps:** Futu gateway port/repair to vn.py 4.6.0 + current `moomoo-api`/`futu-api`, effort **M** if the gateway's API surface maps cleanly, **L** if vn.py's gateway contract changed materially since 2022 (verify in the pilot, do not assume). Alpaca gateway = new `GatewayBase` subclass (`vnpy/trader/gateway.py`) over `alpaca-py`, effort **M–L**. Webull = same pattern over the Webull OpenAPI SDK, effort **M–L**, gated on Webull paper availability.
- **Benefits:** only framework with any moomoo/Futu gateway at all (stale — to be ported, §5); strong China/HK futures + equities heritage; native charting and backtesting; MIT.
- **Downsides:** Futu gateway is the exact thing the old moomoo-only requirement wanted, and it is stale; GUI/desktop-centred, no Docker in-repo; China-futures origin means US equity/options ergonomics are weaker than LEAN's; gateway plugins live outside the core repo.

### 4.3 NautilusTrader — conditional alternative

- **What it is / strategy:** a Rust-native, deterministic event-driven engine; Python is the control plane for strategy logic and configuration, Rust for the core. The same strategy code runs in backtest and live (`crates/backtest`, `crates/live`).
- **Self-hosting:** LGPL-3.0, Linux (x86_64/ARM64), macOS (ARM64), Windows, Python 3.13–3.15, with Dockerfiles under `.docker/`. LGPL is copyleft for the Rust core — fine for self-hosted use, a consideration if the engine were redistributed.
- **Backtest:** native, deterministic, multi-venue, tick-level; `examples/backtest/` plus notebooks.
- **Graph:** **no native charting found** — a tree search for plot/chart returns only two Deribit test-data JSON files. Visualisation is bring-your-own (notebooks, Plotly/matplotlib over exported results). Build effort **M** for a live candle/equity dashboard.
- **Brokers:** **IBKR — native**: `crates/adapters/interactive_brokers/` (data + execution, symbology, account handling) with `examples/live/interactive_brokers/*.py` (bracket, OCA, reconciliation, option-chain examples). **Alpaca — no adapter** (tree search: 0 hits); only `mutn3ja/nautilus-alpaca` (0 stars, pushed 2026-05-30, unproven). **Moomoo / Webull — no adapter found.**
- **Build gaps:** Alpaca / moomoo / Webull adapters follow the documented adapter pattern (`crates/adapters/*` — data client, execution client, config, symbology), effort **L** each in Rust/Python, main risk is matching the engine's deterministic data/execution contracts, not the broker API. Charting **M** (own UI, see above).
- **Benefits:** highest performance and determinism claims in the set, backed by a real IBKR adapter; unified backtest/live semantics reduce deployment divergence.
- **Downsides:** no charting, no Alpaca/moomoo/Webull adapter, Rust learning curve, currently `v2.0.0rc*` (pre-1.0/2.0 release-candidate line at inspection).

### 4.4 Freqtrade — excellent crypto bot, fails the broker gate

- **What it is / strategy:** a free, open-source **crypto** trading bot (GPL-3.0). Strategies are Python `IStrategy` subclasses in `user_data/strategies`; `dry-run` mode simulates without spending money.
- **Self-hosting:** Docker quickstart is the documented path; Windows/macOS/Linux; SQLite persistence; freqUI web UI + Telegram + REST API.
- **Backtest:** native and deep — `freqtrade backtesting` with fees, protections, hyperopt, lookahead/recursive analysis, daily/weekly/monthly breakdowns. Documented in detail on the Freqtrade docs site.
- **Graph:** native — `freqtrade plot-dataframe` / `plot-profit`, freqUI charts, and a `docker/Dockerfile.plot` variant.
- **Brokers:** **none of the four.** The README's supported-exchanges lists are crypto spot/futures venues reached through CCXT; no stock-broker support (Alpaca, IBKR, moomoo, Webull) appears in the exchange list or the tree. CCXT does not cover these stock brokers, so the "CCXT exchange plugin" extension point does not transfer to stock trading.
- **Build gaps:** a stock-broker adapter would be a new asset-class path, not a configuration change — effort **L**, main risk is that Freqtrade's pair/order model assumes crypto spot/futures semantics. There is no documented stock-broker extension point, so under the §1 definition this is **not** a "buildable" pass. This is the clearest consequence of relaxing the broker set: Freqtrade passes requirements 1–5 strongly, and fails 6 outright on scope.
- **Benefits:** best-in-set crypto backtesting, plotting, hyperopt, and dry-run discipline.
- **Downsides:** crypto-only; GPL-3.0; no path to any of the four required brokers.

### 4.5 Hummingbot — crypto/HFT framework, brokers only buildable

- **What it is / strategy:** an Apache-2.0 framework for designing and deploying automated trading bots across 140+ crypto/CEX/DEX venues; Python strategies and executors, `hbot` CLI, web dashboard, Telegram.
- **Self-hosting:** conda-based install; Docker images are distributed, but the repo's install path is conda-first.
- **Backtest:** native — `hummingbot/strategy_v2/backtesting/` (engine, data provider, executor simulators) plus `scripts/backtest_*.py`.
- **Graph:** **no native charting found** (tree search for plot/chart: 0 hits). The dashboard shows status/PnL, not candle/indicator charts. Build effort **S–M**: plot trade logs / executor results with Plotly or matplotlib, or front the existing API with a charting UI.
- **Brokers:** **none of the four natively** — connectors are crypto exchanges/DEXes (`hummingbot/connector/*`). The documented extension point is `ConnectorBase` (`hummingbot/connector/connector_base.pyx`); wrapping `alpaca-py`, `ib_async`, `moomoo-api`, or the Webull SDK behind it is possible in principle, effort **L** per broker, main risk is that stock-broker order/account/streaming semantics do not map onto an exchange-connector model. Counted as *buildable* under the §1 definition (documented extension point + reachable broker API), but weakly — this is a build project, not an integration.
- **Benefits:** strong multi-venue crypto execution, backtesting, and a mature connector framework.
- **Downsides:** crypto-only scope; no charting; no stock-broker path without substantial new connector work.

### 4.6 Backtrader — usable, stale

- **What it is / strategy:** a Python live-trading and backtesting platform (GPL-3.0), `Cerebro` + `Strategy` classes, indicators and analysers built in.
- **Self-hosting:** pip install; no Docker in the repo. Self-hostable, but maintenance is the issue: last push **2024-08-19**, no GitHub Releases (latest tag `1.94.15.104`).
- **Backtest:** native, event-driven, multi-feed/multi-timeframe, with resampling and replay.
- **Graph:** native — `backtrader/plot/` (`cerebro.plot()`), plus analysers (Sharpe, drawdown, SQN, returns).
- **Brokers:** **IBKR — built-in but stale-core, plus a recent third-party wrapper.** `backtrader/brokers/ibbroker.py` (needs `IbPy`) is in the core repo, but the core's last push was 2024-08-19, so under the §1 definition (native = first-party *and maintained*) it does not count as maintained native; the pass rests on the third-party `ultra1971/backtrader_ib_insync` (79 stars, GPL-3.0, pushed 2026-02-28), with older `hackingthemarkets/backtrader-interactive-brokers` (51 stars) as background. **Alpaca — third-party OSS** `alpacahq/alpaca-backtrader-api` (709 stars, Apache-2.0, pushed 2026-06-23) with a paper/live toggle — but it sits on the **archived** `alpaca-trade-api` (v3), so the foundation is stale even though the wrapper is recent. **Moomoo / Webull — no path found.**
- **Build gaps:** moomoo/Webull = new `Broker` + `DataFeed` subclasses over `moomoo-api` / the Webull SDK, effort **M–L**, main risk is Backtrader's unmaintained core (Python-version and dependency drift).
- **Benefits:** simple, well-understood API; a built-in (stale-core) IBKR broker plus a recent `ib_insync` wrapper; native plotting.
- **Downsides:** effectively unmaintained (2024); GPL-3.0; Alpaca path rests on an archived SDK; IBKR path rests on `IbPy` / a third-party `ib_insync` wrapper.

### 4.7 VectorBT — superb backtest/chart tool, not a live-trading framework

- **What it is / strategy:** a Python research engine for vectorised backtesting (NumPy/Numba, optional Rust engine). Strategies are signal/indicator functions over arrays, not event-driven live strategy classes.
- **Self-hosting:** pip / Docker (`polakowo/vectorbt` image). Licence is **Apache-2.0 with the Commons Clause** — no right to Sell it (see §2.1); self-hosted research use is unaffected, commercial resale/hosting is not.
- **Backtest:** native and the fastest in the set — vectorised, parameter sweeps, portfolio-level fees/drawdowns, QuantStats integration.
- **Graph:** native and excellent — interactive Plotly charts for prices, indicators, trades, and portfolio performance.
- **Brokers:** **none, and no live execution layer** (tree search for live: 0 hits). VectorBT generates signals; turning a signal into a live order means writing your own execution loop around `alpaca-py` / `ib_async` / `moomoo-api` / the Webull SDK, with your own position reconciliation and error handling. Effort **L** for a production live loop; there is no documented execution extension point in the repo to build on, so this own-loop work is **not** a §1 "buildable" pass — the matrix (§5) therefore records `—` for all four brokers, exactly as for Qlib.
- **Verdict:** passes 2–5 (with the licence caveat), fails 1 and 6 as a framework. Use it as a backtesting/charting *component* feeding a real execution engine (e.g. LEAN or Nautilus), not as the framework itself.

### 4.8 Qlib — research platform, not a trading engine

- **What it is / strategy:** Microsoft's MIT-licensed AI-oriented quant investment platform: data handling, ML/RL modelling, `qlib/backtest/` (account, exchange, executor, report), and the RD-Agent R&D loop. Strategies are model/signal-driven, configured largely through YAML workflows.
- **Self-hosting:** pip (`pyqlib`), Linux/Windows/macOS; a data-server component can be self-hosted.
- **Backtest:** native, including high-frequency trading tests — but it is a *simulator* (`qlib/backtest/exchange.py`, `executor.py`, `qlib/rl/simulator.py`).
- **Graph:** research/notebook visualisation only (backtest reports, notebook plots); no live charting UI found in the tree.
- **Brokers:** **none found** — a tree search for live/broker/trading finds only data-collector and high-frequency backtest files. There is no broker gateway extension point; live execution would mean building a separate execution layer that consumes Qlib signals, effort **L**, with no documented broker hook to build on.
- **Verdict:** passes 2, 3 (simulator), and 5; fails 1 (no live trading) and 6. Its `vnpy/alpha` sibling in vn.py shows the same ML-research DNA — Qlib is the research half, not the execution half.

### 4.9 OpenBB — data platform, not a trading engine

- **What it is / strategy:** the Open Data Platform (Apache-2.0, `openbq-org/OpenBB`): "connect once, consume everywhere" data integration — Python, REST API, MCP servers, Excel, and the hosted OpenBB Workspace UI. It aggregates market data; it does not author or execute trading strategies.
- **Self-hosting:** `pip install openbb`, local `openbb-api` server. The Workspace UI itself is a hosted enterprise product — the self-hostable part is the data backend.
- **Backtest / graph / brokers:** no backtest engine, no order execution, and no broker integration (trade execution is outside the platform's model). Charting is data visualisation in Workspace, not trading charts.
- **Verdict:** passes 2 and 5 only. A useful *data* complement to a trading framework, not a candidate framework. (The old OpenBB Platform / Terminal repo lineage is superseded by this ODP repo at inspection.)

### 4.10 CCXT — library, not a framework

- CCXT (45,316 stars, MIT) is a unified API for 100+ crypto exchanges. It has no strategy model, no backtest, and no charting, and it does not cover Alpaca, IBKR, moomoo, or Webull. It matters here only as a building block: Freqtrade and other crypto bots ride on it, and a crypto-only use of it would still fail requirement 6 for this issue. Excluded as a framework; retained in Sources as the crypto-broker baseline.

### 4.11 Zipline, FinRL, TradingAgents — gate failures worth recording

- **Zipline** (`quantopian/zipline`, 20,337 stars, Apache-2.0): backtest-only, no live broker execution in the original; last push 2024-02-13, last release 2020-10-05. The actively maintained `zipline-reloaded` successor is a separate, sub-10k-star project (no canonical ≥10k repo found at inspection). Fails 1, 4 (no native trading charts), and 6.
- **FinRL** (17,370 stars, MIT): an RL train-test-trade research framework. It has Alpaca *paper* trading (`finrl/meta/paper_trading/alpaca.py`) but no moomoo/Webull/IBKR path and no general free-form custom-strategy authoring; its README directs live/production work to `FinRL-Trading`, which has 4,048 stars and fails the gate. Fails 1 (as a general framework) and 6 (live, not paper-only).
- **TradingAgents** (127,026 stars, Apache-2.0): an agentic *finance research* terminal (LLM agents answering research questions). A tree search for broker/live/backtest finds only an interactive CLI file. No execution, no backtest engine, no broker integration. Star count does not make it a trading framework; fails 1, 3, and 6. Its high star count is a warning against star-count-only screening, which is why §1 freezes hard gates before scoring.

---

## 5. Broker × framework matrix

**N** = native (first-party, maintained) · **T** = third-party OSS (separate repo, licence + last push checked) · **B** = buildable (documented extension point + reachable broker API, §6) · **—** = no path found · **M** = model/stub only (fees/order properties, no execution — not a pass)

| Framework | Moomoo | Webull | Alpaca | IBKR | Req 6 verdict |
|---|---|---|---|---|---|
| LEAN | — | M (model only) | **N** (first-party plugin) | **N** (first-party plugin) | **Pass** — 2 native |
| vn.py | B (port; stale T 2022) | B | B | T (2026-10-05) | **Pass** — via IBKR T only |
| NautilusTrader | B | B | B (T unproven) | **N** (adapter) | **Pass** — 1 native |
| Backtrader | B | B | T (archived-SDK base) | N (stale core) + T (2026-02-28) | **Pass** — via recent T; built-in N is stale-core |
| Freqtrade | — | — | — | — | **Fail** — crypto only |
| Hummingbot | B | B | B | B | **Pass (weak)** — build-only |
| Qlib | — | — | — | — | **Fail** — no live execution |
| OpenBB | — | — | — | — | **Fail** — no execution |
| VectorBT | — | — | — | — | **Fail as framework** — no execution extension point |
| Zipline | — | — | — | — | **Fail** |
| FinRL | — | — | T, paper only | — | **Fail** — paper-only, live successor <10k |
| TradingAgents | — | — | — | — | **Fail** |
| CCXT | — | — | — | — | **Fail** — library, crypto only |

"B" for Hummingbot and the no-path cells of vn.py/Nautilus means the work is real and estimated in §6 — it is not a synonym for "easy". A framework whose only pass is "B" should be treated as a build project, not a turnkey integration. VectorBT and Qlib have no documented execution extension point (§4.7, §4.8), so their cells are `—`, not `B` — writing an own execution loop around a broker SDK is work, but it is not a §1 buildable pass.

## 6. Scoring and build-ourselves assessment

Scores: 0 = absent, 1 = partial / build-required, 2 = native and strong. **Only gate survivors are scored** — frameworks passing every hard gate in §5 (LEAN, vn.py, NautilusTrader, Backtrader, Hummingbot). The **Build effort for gaps** column is qualitative (S/M/L) and is *not* scored, so there is deliberately no Total column: a total would require an unstated mapping from S/M/L to points and would not be reproducible. Read the four scored columns directly, in order of importance for this issue (broker quality first, then backtest/graph, then maintenance).

| Framework | Backtest | Graph (charting) | Broker quality | Maintenance | Build effort for gaps (not scored) |
|---|---:|---:|---:|---:|---|
| LEAN | 2 | 2 | 2 (Alpaca + IBKR native) | 2 | S (Webull/moomoo only if needed) |
| vn.py | 2 | 2 | 1 (IBKR T only; moomoo is a port) | 2 | M (Futu port) |
| NautilusTrader | 2 | 0 | 1 (IBKR native only) | 2 | L (adapters) + M (charts) |
| Backtrader | 2 | 2 | 1 (IBKR via recent T; Alpaca stale base) | 0 (stale 2024) | M–L |
| Hummingbot | 2 | 0 | 0 (crypto only; build-only) | 2 | L (stock connectors) |

Not scored — hard-gate failures (listed here, not given scores, so a strong backtest/graph score cannot mask a gate failure): Freqtrade (gate 6 — none of the four brokers); VectorBT (gates 1, 6 — no live execution, no execution extension point); Qlib (gates 1, 6 — simulator only, no broker path); OpenBB (gates 1, 3, 6 — data platform); Zipline (gates 1, 6, stale); FinRL (gates 1, 6 — paper-only Alpaca, live successor below the star gate); TradingAgents (gates 1, 3, 6 — research terminal); CCXT (not a framework — crypto-only library).

### Build-feasibility notes (only where the extension point was verified in code/docs)

| Gap | Extension point (verified) | Effort | Main risk |
|---|---|---|---|
| LEAN + Webull | `QuantConnect/Lean.Brokerages.Template` → `Brokerage` plugin; `WebullBrokerageModel` already defines fees/order properties | M–L | Young Webull SDK; paper availability unconfirmed (§3.2) |
| LEAN + Moomoo | Same template, plus moomoo OpenD gateway dependency | L | Vendor binary gateway; account/market eligibility |
| vn.py + Futu (port) | `FutuGateway(BaseGateway)` pattern in `veighna-global/vnpy_futu`; `vnpy/trader/gateway.py` contract | M (verify) | Gateway contract may have changed since 2022 — confirm against vn.py 4.6.0 before estimating further |
| vn.py + Alpaca / Webull | New `GatewayBase` subclass over `alpaca-py` / Webull OpenAPI SDK | M–L | No existing gateway to copy; streaming/reconnect semantics are new work |
| Nautilus + Alpaca / Moomoo / Webull | `crates/adapters/*` pattern (data client, execution client, config, symbology) | L each | Deterministic data/execution contracts; Rust core |
| Nautilus + charting | Exported results → own Plotly/matplotlib dashboard | M | No in-engine charting to extend |
| Hummingbot + any stock broker | `ConnectorBase` (`hummingbot/connector/connector_base.pyx`) | L | Exchange-connector model vs stock-broker semantics |
| Backtrader + Moomoo / Webull | `Broker` + `DataFeed` subclasses over `moomoo-api` / Webull SDK | M–L | Unmaintained core / dependency drift |
| Qlib / VectorBT + live execution | **None documented** — signal files / arrays only (not a §1 buildable pass; hence `—` in §5) | L if built from scratch | Reconciliation, fills, and error handling are entirely yours |

A capability is counted as buildable above only where the extension point was seen in the repo tree or docs. "It could be built" without a named extension point is not a pass for requirements 3, 4, or 6.

## 7. Decision and paper-trading-only pilot

**Decision (conditional on broker priority):**

- **US equities / options / futures, Alpaca or IBKR → LEAN.** Paper-first, Python strategies, native backtest + charts. This is the only recommendation that needs no broker build work.
- **Moomoo / Hong Kong matters → vn.py**, accepting the Futu-gateway port as the first work item and IBKR (`vnpy_ib`) as the fallback broker.
- **Determinism / performance over usability, IBKR only → NautilusTrader**, accepting no charting and a Rust adapter path for anything beyond IBKR.
- **Crypto only → Freqtrade or Hummingbot** (both fail this issue's broker gate, but would be the right answer for a crypto-scoped follow-up issue).
- **Backtest research only → VectorBT** as a component, feeding signals into one of the engines above.

**Pilot — LEAN, paper only (no live money, no PAB code):**

1. Run LEAN in Docker (official `Dockerfile` / `lean.docker` image path) with a Python SMA-crossover strategy on a single US equity (e.g. AAPL), first in **backtest** mode.
2. Verify the backtest report and `Chart` output (equity + price/indicator chart) before connecting any broker.
3. Connect **Alpaca paper** via `QuantConnect/Lean.Brokerages.Alpaca` (separate paper API keys). If Alpaca paper is unavailable, use LEAN's in-core `PaperBrokerage` first and defer the plugin until keys exist.
4. Run the paper strategy for at least one full trading session; confirm order submission, fill reporting, position and cash reconciliation in the LEAN log, and that killing/restarting the run does not double-submit.
5. Only if 1–4 pass, decide whether an IBKR paper session (TWS/IB Gateway paper account + `Lean.Brokerages.InteractiveBrokers`) is worth a second pilot.

**Success criteria:** backtest completes with a chart and report; paper orders execute and reconcile with no manual intervention; a restart is idempotent; no live API keys are used at any point. **Exit:** if the Alpaca plugin fails criteria 3–4, fall back to the in-core `PaperBrokerage` for validation and treat the plugin as a bug to report upstream — do not route around it with live keys.

**vn.py pilot variant (moomoo priority only):** install vn.py 4.6.0 in an isolated environment; first prove `vnpy_ib` (IBKR paper) works, then attempt the Futu gateway — prefer the `hexonal/vnpy_futu` fork only as an experiment, and treat `veighna-global/vnpy_futu` as a reference implementation to port, not as installable. Success = a Futu/moomoo paper (`SIMULATE`) quote + order round-trip against a local OpenD. Do not attempt live moomoo orders in the pilot.

**Explicitly out of scope:** live-money trading, modifying PAB, adopting any framework into this repository, and the Webull SDK until its paper/simulation story is confirmed from regional developer docs.

---

## Sources

Inspected 2026-12-22 (GitHub API / `gh api` for stars, licences, `pushed_at`, releases, and file trees; READMEs and LICENSE files via the GitHub raw API; Freqtrade backtesting docs via the docs site):

**Frameworks**

- Freqtrade: <https://github.com/freqtrade/freqtrade> · Backtesting: <https://www.freqtrade.io/en/stable/backtesting/>
- Hummingbot: <https://github.com/hummingbot/hummingbot>
- vn.py: <https://github.com/vnpy/vnpy> · Futu gateway: <https://github.com/veighna-global/vnpy_futu> · IBKR gateway: <https://github.com/vnpy/vnpy_ib> · newer Futu fork: <https://github.com/hexonal/vnpy_futu>
- Backtrader: <https://github.com/mementum/backtrader> · Alpaca wrapper: <https://github.com/alpacahq/alpaca-backtrader-api> · IBKR wrapper: <https://github.com/ultra1971/backtrader_ib_insync>
- LEAN: <https://github.com/QuantConnect/Lean> · Alpaca plugin: <https://github.com/QuantConnect/Lean.Brokerages.Alpaca> · IBKR plugin: <https://github.com/QuantConnect/Lean.Brokerages.InteractiveBrokers> · Brokerage template: <https://github.com/QuantConnect/Lean.Brokerages.Template>
- Qlib: <https://github.com/microsoft/qlib>
- OpenBB: <https://github.com/openbq-org/OpenBB>
- VectorBT: <https://github.com/polakowo/vectorbt>
- CCXT: <https://github.com/ccxt/ccxt>
- NautilusTrader: <https://github.com/nautechsystems/nautilus_trader>
- Zipline: <https://github.com/quantopian/zipline>
- FinRL: <https://github.com/AI4Finance-Foundation/FinRL> · FinRL-Trading: <https://github.com/AI4Finance-Foundation/FinRL-Trading>
- TradingAgents: <https://github.com/TauricResearch/TradingAgents>
- Excluded by star gate: <https://github.com/Drakkar-Software/OctoBot> · <https://github.com/jesse-ai/jesse> · <https://github.com/kernc/backtesting.py> · <https://github.com/Superalgos/Superalgos>

**Brokers**

- Moomoo OpenAPI: <https://openapi.moomoo.com/moomoo-api-doc/> · Python SDK: <https://github.com/MooMooOpen/py-moomoo-api> · Futu SDK: <https://github.com/FutunnOpen/py-futu-api>
- Webull OpenAPI: <https://github.com/webull-inc/webull-openapi-python-sdk> · US developer docs: <https://developer.webull.com/apis/docs>
- Alpaca: <https://github.com/alpacahq/alpaca-py> · API reference: <https://docs.alpaca.markets/reference>
- IBKR: TWS API docs via <https://ibkrcampus.com/ibkr-api-page/twsapi-doc/> · Python wrapper: <https://github.com/ib-api-reloaded/ib_async>

**Repo context**

- Predecessor `docs/quant-framework-research.md`: not present in the worktree or `git log --all` history (verified 2026-12-22) — see the header note.
- Sibling evaluations: [2026-12-22-issue-56-tencentdb-agent-memory.md](2026-12-22-issue-56-tencentdb-agent-memory.md), [2026-12-22-issue-57-qmd-mem0-hindsight.md](2026-12-22-issue-57-qmd-mem0-hindsight.md)
