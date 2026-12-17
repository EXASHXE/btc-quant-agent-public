# QUANT — System Overview

**Baseline · 2026-12-17.** Authoritative technical architecture combining the deployed Core Base inventory, 9-domain SQLite topology, INFRA-2.0 target layout, and offline Research boundary. Verified SHAs and live status live in [PROJECT_STATE](../project/PROJECT_STATE.md).

## 1. Current Core Base & INFRA-2.0 Target Topology

Production `main` (`5488078`) holds the 4-package Core Base (`114` source files, `52,255` LOC counted at `f0e8e9e`). Under Gate G0 ([INFRA20_CONTRACTS](INFRA20_CONTRACTS.md)), QUANT transitions to a **pure-stdlib 3-package Core** plus clean-slate `apps/`, with **zero further Feishu card or Hermes bridge development**:

| Component | Source size (`f0e8e9e`) | Responsibility & boundary |
|---|---|---|
| `packages/quant_runtime` | 3 files / 469 LOC | Pure-stdlib config, version-independent paths, `quantctl` |
| `packages/quant_transport` | 13 files / 3,117 LOC | Pure-stdlib Layer 1 public GETs, Layer 2 read-only signed GETs, Layer 3 transport + `FixtureExchange`, clock/budget guards, SQLite helpers |
| `packages/quant_core` | 44 files / 18,236 LOC | Pure-stdlib causal market admission, 5 SHA-256 frozen B2 files, Radar, Guardian, `trade_planner`, `StrategyProtocol` (additive `StrategyPluginV2` in WP-5) |
| `packages/quant_agent_bridge` | 54 files / 30,433 LOC | **Frozen legacy fallback** (`v1.3.0-runtime-f0e8e9e`); no further Feishu/V6/Hermes work — archive at `archive/infra-1.0-feishu-final` upon Android cutover |
| `apps/quant_api` *(INFRA-2.0)* | Clean-slate app | Loopback `127.0.0.1` FastAPI REST + streaming `fetch` SSE, `ntfy` OS push, 6-tool AI Option C-lite, dedicated `quant-execution-worker` (`SIMULATION` first) |
| `apps/terminal` *(INFRA-2.0)* | Clean-slate app | Mobile-first Vite/React/TS + TradingView Lightweight Charts Web UI -> Capacitor Android APK |
| `research/foundation` (`quant_research`) | Separate branch | Strictly offline point-in-time datasets (`ml_data/`), R2.0/R2.1 Decimal oracle (`v2/`), and R2.2 lifecycle/S2 studies (`r22/`); never imported by `packages/*` |

## 2. Three-layer API & authority boundaries

| Layer | Scope | Rule |
|---|---|---|
| **Layer 1 — Public Market** | Binance USD-M klines, ticker, book, approved derivatives | Allowlisted public GETs, request budgets, closed-bar causal admission |
| **Layer 2 — Private User Data** | Read-only positions, fills, PnL, orders, funding | Separate read-only credentials; default-locked absent explicit Owner instruction |
| **Layer 3 — Trade Execution** | Order placement, cancel, Algo TP/SL | `TRADE_MODE=DISABLED` default; offline `SIMULATION` (`FixtureExchange`) only until explicit live activation |

Deterministic `quant_core` owns market state, eligibility, and protective alarms. AI layers are read/draft-only and never promote `WATCH`/`NO_SETUP` to `EXECUTABLE` or submit orders.

## 3. Deployed 9-Domain SQLite Topology (`v1.3.0-runtime-f0e8e9e`)

All existing domains preserve `PRAGMA journal_mode=DELETE` (no blanket WAL migration). Sixteen retired pre-consolidation stores remain backed up under `archive/data-consolidation-20261211T111406Z/`.

| Domain Store (relative to state root) | Scope & single-writer boundary |
|---|---|
| `operator/decision.sqlite` | Authoritative B2/Radar decision ledger (read-only to `apps/quant_api`) |
| `operator/market_evidence.sqlite` | Venue receipts & market publications (read-only to `apps/quant_api`) |
| `operator/bridge_outbox.sqlite` | Legacy delivery outbox (`0x51424F58`, frozen fallback) |
| `operator/manual_trade_journal.sqlite` | Restricted manual trade journal (short `BEGIN IMMEDIATE` writes) |
| `radar/account_context.sqlite` | Restricted Layer 2 read-only account snapshots (isolated from public stores) |
| `radar/radar_ops.sqlite` | Candidate events, telemetry, recurrence (`0x51524F50`) |
| `radar/guardian_ticks.sqlite` | Dedicated Guardian tick history |
| `radar/prospective_scorecard.sqlite` | Hypothetical vs actual reconciliation + future isolated `L4 Shadow` |
| `workspace/workspace_state.sqlite` | Watchlist & Guardian incident state (`0x51575354`; read-only Phase I-1 projection in `quant_api`) |

**Admitted INFRA-2.0 isolated stores:** `terminal/terminal_app.sqlite` (`0x51544150`, exclusively owned by `apps/quant_api` for tokens/push receipts/AI sessions/memory) and `execution/trade_execution.sqlite` (`DELETE` mode, exclusively owned by `quant-execution-worker` in WP-4). `apps/quant_api` always executes short `query_only=ON` reads and closes handles before flushing SSE frames.

## 4. Strategy Runtime & Offline Research Boundary

- **Frozen B2 baseline:** Deterministic reference in `quant_core`; not proof of sustained Alpha. `S9=DEFAULT_OFF`.
- **Research qualification:** `quant_research` on `research/foundation` consumes the pinned Base ABI without reverse imports. Runtime eligibility is governed solely by `configs/research_registry.json` ([RESEARCH_REGISTRY](../RESEARCH_REGISTRY.md)); offline test passes or DEV backtests never promote a strategy.
- **Demand-driven handoff:** Research supplies pinned candidate identity, feature availability, and execution/parity specs; Infrastructure builds additive `StrategyPluginV2` (`quant_core/strategy_v2.py`) and isolated `L4 Forward Shadow` only when a confirmed candidate requires it.
