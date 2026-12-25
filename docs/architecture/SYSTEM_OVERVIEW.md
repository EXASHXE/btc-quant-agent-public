# QUANT — System Overview

**Baseline · 2026-12-25 (UTC+08).** Authoritative Dual-Track technical architecture covering the Offline Strategy Research Plane (`quant_research.studio`), the Trading Infrastructure & Automated Execution Plane (`Infra 2.0`), their pure-stdlib handoff bridge, 3-layer API boundaries, and 9+2 SQLite topology. Verified SHAs and QA receipts live in [PROJECT_STATE](../project/PROJECT_STATE.md).

## 1. Dual-Track Architecture

QUANT cleanly separates heavy offline strategy discovery from deterministic pure-stdlib runtime execution:

### Track 1 — Offline Research Plane (`quant_research.studio @ e252960`)
- **Unified 6-module acyclic platform (`adb1c4c -> 15c1134 -> ab5f82c -> e252960`):**
  - `studio/data/`: Causal point-in-time market loader bound to unified `dev_file_manifest_r1b_repaired.json` + `studio_ref_panel_v2` (24-symbol DEV universe `< 2026-04-01 UTC`; Sealed Holdout `>= 2026-05-01 UTC` locked) plus `exogenous.py` (10 sealed S2 series + NYSE session calendar).
  - `studio/sdk/`: Three authoring modes (`System`, `Composable`, `Weight`), reusable primitives/exits (`FOUND-R`), `VENUE_RULES_V1` fail-closed reader, and 3-tier capital defaults (`$5,000` / `$1,000` / `$500`).
  - `studio/engine/`: R3.1 interval scanner & release-indexed tape over accepted PACK-1 R2 exact-5m physics (`3e7e528`) with exact `Decimal` fallback (`0`-diff parity).
  - `studio/compute/`: Local job controller with outer R5 `flock`, empirical RSS admission, checkpoint/resume, and verified `spawn + mmap` concurrency (`workers=4-6`, `0`-diff, `0` OOM).
  - `studio/api/`: JSON CLI and programmatic submit/status/compare/replay API with immutable cryptographic receipts.
  - `studio/export/`: Fail-closed pure-stdlib exporter emitting `candidate_manifest.json` + standalone `StrategyPluginV2` adapter modules.
- **Strict isolation & Wave 2 retirement:** Zero reverse imports from `packages/*` into `quant_research`. Wave 2 legacy code retirement (`95949bf`) merged cleanly with `adb1c4c` at `de4b512` (separate cleanup lineage).

### Track 2 — Runtime & Automated Trading Plane (`Infra 2.0 @ 967fb69` + `cdebdff`)
Production `main` (`5488078`) holds the 4-package Core Base. Under Gate G0 ([INFRA20_CONTRACTS](INFRA20_CONTRACTS.md)), Infra 2.0 converges onto a **pure-stdlib 3-package Core** (`72/72` AST verified `0` third-party / `quant_research` imports) plus clean-slate `apps/`:

| Component | Status | Responsibility & boundary |
|---|---|---|
| `packages/quant_runtime` | Core Base (`main`) | Pure-stdlib config, version-independent paths, `quantctl` |
| `packages/quant_transport` | Core Base + `cdebdff` | Pure-stdlib Layer 1 public GETs, Layer 2 read-only signed GETs, Layer 3 `FixtureExchange` + offline Binance USD-M live adapter (`P1-B` + `E-BRIDGE M2` + bounded 7d `USER_TRADES` pagination, `TRADE_MODE=DISABLED`), clock/budget guards, SQLite utilities |
| `packages/quant_core` | Core Base + `cdebdff` | Pure-stdlib causal market admission, `5/5` SHA-256 frozen B2/clock files, Radar, Guardian, `trade_planner`, `StrategyPluginV2`, `L4 Shadow`, `venue_rules`, and `execution_kernel` (`0dab1f0`) + `automation_policy` |
| `packages/quant_agent_bridge` | **Frozen legacy fallback** | `v1.3.0-runtime-f0e8e9e`; zero further Feishu/V6/Hermes work — archive to `archive/infra-1.0-feishu-final` after physical Android 15 `T1-T6` passes |
| `apps/quant_api` | Converged offline (`cdebdff`) | Loopback `127.0.0.1` FastAPI REST + streaming `fetch` SSE, mandatory remote proxy auth, `ntfy`/UnifiedPush registry, `exogenous_feed.py` (`S2_UPGRADE` per-point `fetched_ms` provenance guard), 6-tool AI Option C-lite, `quant-execution-worker` (`SIMULATION` first) |
| `apps/terminal` | Converged offline (`967fb69`) | Mobile-first Vite/React/TS + TradingView Lightweight Charts (R4.2 TOTK UI) packaged as zero-Firebase Capacitor Android APK with UnifiedPush receiver |

### Research -> Infra Handoff Bridge
`quant_research.studio.export` -> `candidate_manifest.json` + pure-stdlib `StrategyPluginV2` adapter -> `J3` `0`-diff Research↔Runtime parity in `-I -S -B` stdlib isolation -> `L4 Shadow` / `$500` micro live-pilot -> Owner-authorized `Stage B` automated execution (`J4 -> J5`). Runtime eligibility is governed solely by `configs/research_registry.json` ([RESEARCH_REGISTRY](../RESEARCH_REGISTRY.md)); offline QA never promotes a strategy.

## 2. Three-Layer API & Authority Boundaries

| Layer | Scope | Rule |
|---|---|---|
| **Layer 1 — Public Market** | Binance USD-M klines, ticker, book, approved derivatives | Allowlisted public GETs, request budgets, closed-bar causal admission |
| **Layer 2 — Private User Data** | Read-only positions, fills, PnL, orders, funding | Separate read-only credentials; default-locked absent explicit Owner instruction |
| **Layer 3 — Trade Execution** | Order placement, cancel, Algo TP/SL | `TRADE_MODE=DISABLED` default; offline `SIMULATION` (`FixtureExchange`) only until explicit Owner live authorization |

Deterministic `quant_core` owns market state, eligibility, and protective alarms. AI layers are read/draft-only and never promote `WATCH`/`NO_SETUP` to `EXECUTABLE` or submit orders.

## 3. Deployed 9+2 SQLite Single-Writer Topology

All existing domains preserve `PRAGMA journal_mode=DELETE` (no blanket WAL migration). Sixteen retired stores remain archived under `archive/data-consolidation-20261211T111406Z/`.

| Domain Store (relative to state root) | Scope & single-writer boundary |
|---|---|
| `operator/decision.sqlite` | Authoritative B2/Radar decision ledger (read-only to `apps/quant_api`) |
| `operator/market_evidence.sqlite` | Venue receipts & market publications (read-only to `apps/quant_api`) |
| `operator/bridge_outbox.sqlite` | Legacy delivery outbox (`0x51424F58`, frozen fallback) |
| `operator/manual_trade_journal.sqlite` | Restricted manual trade journal (short `BEGIN IMMEDIATE` writes) |
| `radar/account_context.sqlite` | Restricted Layer 2 read-only account snapshots (isolated from public stores) |
| `radar/radar_ops.sqlite` | Candidate events, telemetry, recurrence (`0x51524F50`) |
| `radar/guardian_ticks.sqlite` | Dedicated Guardian tick history |
| `radar/prospective_scorecard.sqlite` | Hypothetical vs actual reconciliation + isolated `L4 Shadow` |
| `workspace/workspace_state.sqlite` | Watchlist & Guardian incident state (`0x51575354`; read-only projection in `quant_api`) |
| `terminal/terminal_app.sqlite` *(Infra 2.0)* | Exclusively owned by `apps/quant_api` (tokens, push receipts, AI sessions, memory) |
| `execution/trade_execution.sqlite` *(Infra 2.0)* | `DELETE` mode, exclusively owned by `quant-execution-worker` |

`apps/quant_api` executes short `query_only=ON` reads and closes SQLite handles before flushing SSE frames.
