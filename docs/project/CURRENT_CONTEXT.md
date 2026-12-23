# QUANT — Current Context

**Snapshot · 2026-12-23 (UTC+08) · Dual-Track Baseline.** **`CASH` remains incumbent** (`0` qualified Direction engines; Registry `v0.3.12` `OPPORTUNITY_ONLY`). **Track 1 (Offline Research):** `PKG-QUANT-STUDIO-V1` (`13f170f`) passed independent opposite-family Neon QA (`QA-QUANT-STUDIO-V1-NEON-20261223`, `ACCEPT_WITH_ADVISORIES`, `5/5` pillars, `0` P0/P1, `5` P2, `workers=1` default); `PKG-QUANT-STUDIO-HISTORY-INVENTORY-20261223` completed (52 strategies classified: 17 Tier 1, 12 Tier 2, 23 Tier 3 closed); Wave 1 lossless worktree/orphan/temp cleanup completed (`4.62 GiB` reclaimed), with Wave 2 legacy cleanup queued after Batch 1 reproduction. **Track 2 (Trading Infra):** `Infra 2.0` Stage A converged runtime + Android UnifiedPush APK (`967fb69` over `e60f7f3`) is offline-delivered (physical Android 15 `T1–T6`, VPS deploy, and live burn-in pending); decoupled offline Layer 3 Binance USD-M live adapter (`P1-B @ 37f363c`, Astra) is delivered with Neon opposite-family QA pending. See [ACTIVE_QUEUE](ACTIVE_QUEUE.md) and [PROJECT_STATE](PROJECT_STATE.md).

## Active pins (6 live surfaces)

Superseded R2.2 and intermediate Infra 2.0 commits remain indexed in [PROJECT_STATE](PROJECT_STATE.md).

| Surface | Branch / Release | Exact Pin | State |
|---|---|---|---|
| **Engineering Core** | `main` & `origin/main` | `5488078` | 4-package Core Base; 5 SHA-256 frozen B2/clock files intact |
| **Installed Legacy Runtime** | `v1.3.0-runtime-f0e8e9e` | `f0e8e9e` | 9 SQLite stores; frozen fallback until physical Android `T1–T6` cutover |
| **Offline Research Platform (`Studio V1`)** | `feat/quant-studio-v1-20261223` | `13f170f` | **`ACCEPT_WITH_ADVISORIES` offline** (`QA-QUANT-STUDIO-V1-NEON-20261223`, over PACK-1 R2 `3e7e528`, `workers=1` default, `$5,000 / $1,000 / $500` tiers, `672/672` `StrategyPluginV2` export decisions `0`-diff) |
| **Infra 2.0 Stage A Converged Runtime + APK** | `feat/infra20-runtime-converged-20261221` | `967fb69` | Offline converged over `e60f7f3` (`143/143` Python, `52/52` Terminal Vitest, `Firebase=0/GMS=0`); physical Android 15 `T1–T6`, VPS deploy & live burn-in pending |
| **Infra 2.0 Stage B Live Adapter (`P1-B`)** | `feat/infra20-stage-b-adapter-20261221` | `37f363c` | **`WORKER_DELIVERED`** offline by Astra (`TRADE_MODE=DISABLED`); Neon opposite-family QA pending |
| **Offline Research Foundation Base** | `research/foundation` | `254da442` | Historical foundation base; superseded for new research by `Studio V1` (`13f170f`) |

Default universe: `BTCUSDT`, `ETHUSDT`, `SOLUSDT` (24-symbol point-in-time DEV universe available in `Studio V1`; `HYPEUSDT`, `LINKUSDT` opt-in). Timeframes: 1D / 4H / 1H / 15m / 5m.

## Dual-track state

- **Track 1 — Offline Strategy Research ([STEP42_POST_R1_RESEARCH_PLAN](STEP42_POST_R1_RESEARCH_PLAN.md)):** Unified 6-module `quant_research.studio` (`data`, `sdk`, `engine`, `compute`, `api`, `export`) over accepted PACK-1 R2 exact-5m physics (`3e7e528`). Measured independent QA baselines (`QA-QUANT-STUDIO-V1-NEON-20261223`): `A1 Full 1000` audit `33.33s / 564 MiB`, fast `16.07s / 468 MiB`, `B1 Early` audit `6.53s`, 60-variant warm L2 `4.90s`. Standard 3-tier capital evaluation convention: **`$5,000` primary objective acceptance / `$1,000` intermediate scaling / `$500` micro live-pilot (shadow-replacement)** (`$500` micro-skip alone is not an alpha veto). Immediate priority: Batch 1 Tier 1 exact-5m reproduction leaderboard (`9` ABC-RESEARCH candidates + `6` built-in PACK-2 baselines) -> Wave 2 legacy cleanup -> Post-R1 (`R1–R8`) discovery.
- **Track 2 — Trading Infra & Automated Execution ([INFRA20_CONTRACTS](../architecture/INFRA20_CONTRACTS.md)):** Pure-stdlib `quant_core` (`execution_kernel @ 0dab1f0`, `StrategyPluginV2`, `L4 Shadow`) + clean-slate `apps/quant_api` & `apps/terminal` (Capacitor Android UnifiedPush APK `967fb69`) + decoupled offline `P1-B` live adapter (`37f363c`). Handoff bridge: `studio.export` -> `candidate_manifest.json` + pure-stdlib `StrategyPluginV2` -> `J3` `0`-diff parity -> `L4 Shadow` / `$500` micro live-pilot -> Owner-authorized `Stage B`. Legacy `quant-s6-radar`/`hermes` fallback stays active until physical Android 15 `T1–T6` passes; zero further Feishu/V6/Hermes work.

## Closed provenance, immutable counters & hard boundaries

- **Closed campaigns (do not re-run):** R2.2 one-shot S3 Holdout (`3a89dea`) sealed **`DEFER`** (`P -32.4960%`, `Joint -32.2735%`, M1–M5 fail; Sol audit & replay verified); Step 4 DEV closed **`ZERO_SURVIVORS_CASH_INCUMBENT`** (`C3_T28 @ 0e8c0f7` rejected by Astra); PACK-2 R1 (`cd054b7`) failed Astra Final Re-QA (shared platform defects closed in `Studio V1`; `A1`/`B1` research-only, `A2` negative contrast).
- **Immutable counters:** `M_global=34`, `M_2.0=1`, R2.1 `seq 2-313`, `M_v21=16/18`, `ABC=137` (consumed DEV hourly fast-eval), Registry `v0.3.12` (`OPPORTUNITY_ONLY`, `0` qualified Direction engines). Full evidence pins live in [PROJECT_STATE](PROJECT_STATE.md).
- **Four hard boundaries ([AGENTS](../../AGENTS.md), [OPERATING_CONTRACT](../governance/OPERATING_CONTRACT.md)):** (1) Sealed Holdout `>= 2026-05-01 UTC` & Registry promotion locked; (2) `TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`, no live orders/providers/production service changes; (3) private credentials & Layer 2 reads default-locked; (4) no `git push` or external publication without explicit Owner confirmation.
