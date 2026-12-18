# QUANT — Current Context

**Snapshot · 2026-12-18 (UTC+08).** Post-`QA-R22-V21-WAVE2-ASTRA` checkpoint with three-lane contracts prepared for subsequent dispatch. `CASH` remains incumbent; all four hard boundaries remain intact.

## Active pins

| Surface | Branch / Release | Exact Pin | State |
|---|---|---|---|
| **Engineering Core** | `main` & `origin/main` | `5488078` | 4-package Core Base; 5 frozen B2/clock files intact |
| **Installed Runtime** | `v1.3.0-runtime-f0e8e9e` | `f0e8e9e` | 9 consolidated SQLite stores; frozen legacy fallback (Feishu/V6 retired) |
| **Offline Research Base** | `research/foundation` | `254da442` | R2.2 S1 over accepted R2.1 `4a9de232` |
| **Research 2.2 V2.0 Base** | `feat/r22-v20-base` | `25e8a76` | Clean V2.0 base over `SHORT-EXT-72H 3787ea5` (`74h10m` purge fixed) |
| **V2.1 Accepted Research Head** | `t3/sleeve-a-wave2-convergence-2` | `80827d2` | `QA-R22-V21-WAVE2-ASTRA` `ACCEPT_WITH_ADVISORIES` (over W1 `d763011`) |
| **V2.1 EXEC-LAB Safety Fix** | `fix/v21-exec-lab-safety-20261218` | `6a58c34` | **`KEEP_HOLD`** (`QA-R22-V21-A1-ASTRA`: `P1-01` PASS; 5 residual blocks -> R2 fix) |
| **Infra 2.0 INFRA-1** | `feat/infra20-s1-core-surface` | `7176a3a` | **`ACCEPT_WITH_ADVISORIES`** — R2 fixes over `951804f` close 3 P0 + 3 P1 + 2 advisories (`59/59` Python, `27/27` Terminal offline; Sol incremental review PASS); `S1-04`/`S1-08` deferred to `INFRA-2` |

Default universe: `BTCUSDT`, `ETHUSDT`, `SOLUSDT` (`HYPEUSDT`, `LINKUSDT` opt-in). Timeframes: 1D / 4H / 1H / 15m / 5m.

## Strategy Research 2.2 · Post-W2 QA state

- **Primary frozen candidate (`KEEP_PRIMARY_CANDIDATE`, `QA-R22-V21-WAVE2-ASTRA`):** **`PORT_MOD_175+BATCH+SOL_SUB`** (`ETH Q40:X3@24H`, `BTC Q40:X3_PROT@72H`, `SOL Q40:X3_PROT@72H`; `MOD_175` risk, Batch `0.875%` isolated / `1.75%` synced, Sleeve A cap `5.25%`, combined `8.75%`, gross leverage limit `5x`, Owner `2.5%/5x` retained separately as a reference). Official benchmark is **`ADVERSE_PROXY` Taker (`10 bp/s`)**: **`+192.43%` return / `28.16%` MaxDD / `6.83` R/DD / `18.42 bp/s` BE**, `16/16` tested stress paths positive.
- **Confirmed eliminations (do not re-run):** `ML-1` (`KILL_ML1`), `ML-2` Logistic & Tree (`KILL_ML2`), standalone `DD-Throttle`, `P1` 1D filter, legacy & V2.1 3-asset price-only `Sleeve B` (`B1/B2/14T`, `SKIP_V21_B_L3`), hard `FAIL=0` LLM pruning, and same-bar Maker `+275.12%` claim (`HOLD_EXEC_MICRO` on `P1-MICRO-01`).
- **Critical bottlenecks & Shadow status (`SHADOW / SMALL LIVE = NOT_READY`):**
  1. `PKG-V21-EXEC-LAB @ 87fc699` and fix candidate `6a58c34` remain on **`KEEP_HOLD`** (`QA-R22-V21-A1-ASTRA-20261218/`): `P1-EXEC-01` PASS, 37/37 tests & stdlib boundary PASS, but independent adversarial probes reproduced 5 residual blocks (`P0-01` torn-crash journal, `P0-02` wrong-stop replacement & stop race, `P0-03` duplicate-midnight NAV rebase, `P0-04` restart epoch reuse, `P1-02` `process_time < receive_time`). Blocks `PKG-R22-AC-ENGINE` and `Gate J1` (`INFRA-2`); does NOT block `PKG-R22-B-ALPHA` or `INFRA-1`.
  2. Maker-exit fill timing (`640/647` fills on pricing bar `k0`), multi-factor stress (`P1-STRESS-01`), and the uncoupled `3.5%` UTC daily-loss rule (`12` days `>= 3.5%` end-of-day drop, worst `-8.30%`) remain unverified in joint portfolio replay.
  3. Exploratory zero-PnL LLM distillation (`PILOT-R22-V21-A-AI-FILTER-20261218`, 5 models / 3 families + OOF architecture study) shows positive simplified 689-trade blind lift (`BAL_50_50` `t14/t28 = +1.82/+1.88`) but requires exact 5m Decimal shared-margin replay, `ATR4H%` blinding fix for future packs, and independent QA.
- **Next stage — Stage 1 dispatched (2-round Astra QA: `A1-QA` + unified `FINAL-QA`; [S2_HYBRID_ML_PLAN](S2_HYBRID_ML_PLAN.md), [ACTIVE_QUEUE](ACTIVE_QUEUE.md)):**
  - **Stage 1 (active parallel):** `PKG-V21-EXEC-LAB-SAFETY-FIX-R2` (`AGY-A Neon xhigh` on `6a58c34`, `fix/v21-exec-lab-safety-r2-20261218` closing 5 Astra `KEEP_HOLD` blocks) + `PKG-R22-B-ALPHA` (`AGY-B Neon xhigh` on `80827d2`, `B0+B1+B2` modular Alpha L1/L2).
  - **Stages 2–4 & Unified Final QA:** `PKG-R22-AC-ENGINE` (`A2+C1`, parity-gated) -> `PKG-R22-L3-JOINT` (`C2` with `3.5%/6%/8%/10%` daily-loss frontier + `B3`) -> `PKG-R22-FINAL-QA` (`A3+C1+Q` unified audit, unlocks `Gate J2`/`PILOT-1`).
- **Evidence & accounting:** Full evidence index in [PROJECT_STATE](PROJECT_STATE.md). Immutable counters intact: `M_global=34`, `M_2.0=1`, R2.1 `seq 2-313`, `M_v21=+4` (`V21_B1`, `V21_B2`, `ML2_LOGISTIC`, `ML2_TREE`; W1 `ML-1` pre-screen recorded separately), Registry `v0.3.12` (`OPPORTUNITY_ONLY`, `0` qualified Direction engines).

## Infrastructure 2.0 & hard boundaries

- **Infra 2.0 & Phase II Live Pilot ([INFRA20_CONTRACTS](../architecture/INFRA20_CONTRACTS.md) `V1.1`, [ACTIVE_QUEUE](ACTIVE_QUEUE.md)):** Consolidated **3-package roadmap** aligned 1-to-1 with external gates: **`INFRA-1`** (`PKG-INFRA20-S1-CORE-SURFACE`, **`ACCEPT_WITH_ADVISORIES`** at `7176a3a` — API QA + Terminal/R4.2 TOTK UI `ui-lab/evidence/PKG-INFRA20-UI-R42-TOTK-POLISH/` + `StrategyPluginV2`/Shadow + Option C-lite AI; `S1-04`/`S1-08` deferred to `INFRA-2`) -> **`INFRA-2`** (`PKG-INFRA20-S2-EXEC-ANDROID`, waiting on `Gate J1` — unified `EXEC-LAB`/`TRADE-02` kernel + Sim worker + Step-Up Kill Switch + Capacitor Android APK & legacy Bridge archival) -> **`PILOT-1`** (`PKG-INFRA20-P2-LIVE-PILOT`, post-`Gate J2` — Parity/Shadow/Paper burn-in -> Owner-gated live micro-order acceptance & isolated small-capital Live Pilot). Zero further Feishu/V6/Hermes work.
- **Boundaries & routing:** Four hard boundaries (`Holdout >= 2026-05-01 UTC` 🔒, `TRADE_MODE=DISABLED` ⛔, private credentials/Layer 2 default-locked, no `git push`) and role/R5 rules are governed by [AGENTS](../../AGENTS.md) and [OPERATING_CONTRACT](../governance/OPERATING_CONTRACT.md).
