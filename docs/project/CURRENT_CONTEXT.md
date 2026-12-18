# QUANT — Current Context

**Snapshot · 2026-12-18 (UTC+08).** Stage 1 closed & **Gate J1 UNLOCKED** (`EXEC-LAB @ 0dab1f0` `ACCEPT_LIFT_HOLD`; `B-ALPHA @ ce84884` `ACCEPT_WITH_ADVISORIES`, keep `P`; `INFRA-1 @ 7176a3a` `ACCEPT_WITH_ADVISORIES`). `CASH` remains incumbent; all four hard boundaries remain intact.

## Active pins

| Surface | Branch / Release | Exact Pin | State |
|---|---|---|---|
| **Engineering Core** | `main` & `origin/main` | `5488078` | 4-package Core Base; 5 frozen B2/clock files intact |
| **Installed Runtime** | `v1.3.0-runtime-f0e8e9e` | `f0e8e9e` | 9 consolidated SQLite stores; frozen legacy fallback (Feishu/V6 retired) |
| **Offline Research Base** | `research/foundation` | `254da442` | R2.2 S1 over accepted R2.1 `4a9de232` |
| **Research 2.2 V2.0 Base** | `feat/r22-v20-base` | `25e8a76` | Clean V2.0 base over `SHORT-EXT-72H 3787ea5` (`74h10m` purge fixed) |
| **V2.1 Accepted Research Head** | `t3/sleeve-a-wave2-convergence-2` | `80827d2` | `QA-R22-V21-WAVE2-ASTRA` `ACCEPT_WITH_ADVISORIES` (over W1 `d763011`) |
| **V2.1 EXEC-LAB Accepted Kernel** | `fix/v21-exec-lab-safety-r2-20261218` | `0dab1f0` | **`ACCEPT_LIFT_HOLD`** (`QA-R22-V21-A1-ASTRA-R3`: `56/56` tests, `12/12` faults, pure stdlib; **Gate J1 UNLOCKED**) |
| **V2.2 B-ALPHA Discovery** | `feat/r22-b-alpha-20261218` | `ce84884` | **`ACCEPT_WITH_ADVISORIES`** (Sol QA; `0/6` robust promotions -> keep `P`; `E` exploratory; `M_v21=10`) |
| **Infra 2.0 INFRA-1** | `feat/infra20-s1-core-surface` | `7176a3a` | **`ACCEPT_WITH_ADVISORIES`** — R2 fixes over `951804f` close 3 P0 + 3 P1 + 2 advisories (`59/59` Python, `27/27` Terminal offline; Sol incremental review PASS); `S1-04`/`S1-08` deferred to `INFRA-2` |

Default universe: `BTCUSDT`, `ETHUSDT`, `SOLUSDT` (`HYPEUSDT`, `LINKUSDT` opt-in). Timeframes: 1D / 4H / 1H / 15m / 5m.

## Strategy Research 2.2 · Post-W2 QA state

- **Primary frozen candidate (`KEEP_PRIMARY_CANDIDATE`, `QA-R22-V21-WAVE2-ASTRA`):** **`PORT_MOD_175+BATCH+SOL_SUB`** (`ETH Q40:X3@24H`, `BTC Q40:X3_PROT@72H`, `SOL Q40:X3_PROT@72H`; `MOD_175` risk, Batch `0.875%` isolated / `1.75%` synced, Sleeve A cap `5.25%`, combined `8.75%`, gross leverage limit `5x`, Owner `2.5%/5x` retained separately as a reference). Official benchmark is **`ADVERSE_PROXY` Taker (`10 bp/s`)**: **`+192.43%` return / `28.16%` MaxDD / `6.83` R/DD / `18.42 bp/s` BE**, `16/16` tested stress paths positive.
- **Confirmed eliminations (do not re-run):** `ML-1` (`KILL_ML1`), `ML-2` Logistic & Tree (`KILL_ML2`), standalone `DD-Throttle`, `P1` 1D filter, legacy & V2.1 3-asset price-only `Sleeve B` (`B1/B2/14T`, `SKIP_V21_B_L3`), hard `FAIL=0` LLM pruning, and same-bar Maker `+275.12%` claim (`HOLD_EXEC_MICRO` on `P1-MICRO-01`).
- **Critical bottlenecks & Shadow status (`SHADOW / SMALL LIVE = NOT_READY`):**
  1. **Execution Lab (`GATE J1 UNLOCKED`):** Astra R3 incremental audit (`QA-R22-V21-A1-ASTRA-R3-20261218/`) signed **`ACCEPT_LIFT_HOLD`** on `0dab1f0` (`56/56` tests, `12/12` faults, combined crash+EIO+restart PASS, pure stdlib boundary PASS). Earlier held heads (`87fc699`, `6a58c34`, `564cc8c`) are excluded; `0dab1f0` is the unified accepted kernel baseline for Research `PKG-R22-AC-ENGINE` and Infra `INFRA-2`.
  2. Maker-exit fill timing (`640/647` fills on pricing bar `k0`), multi-factor stress (`P1-STRESS-01`), and the uncoupled `3.5% / 6% / 8% / 10%` UTC daily-loss frontier (`12` EOD drops `>= 3.5%`, worst `-8.30%`) were split between C1 causal execution validation and the still-pending Stage 4 joint stress/daily-loss assessment.
  3. **B-ALPHA (`ce84884`, Sol QA `ACCEPT_WITH_ADVISORIES`):** Zero robust Alpha promotions (`0/6`); forward expanding LLM distillation `D` failed market prediction (`y_4h AUC 0.478`, `-0.630 R` vs matched-risk, `2025+2026 = -0.826 R`) — `D`, `F`, and `Xwait` are closed, and zero additional teacher labeling is warranted. Frozen comparator **`P`** remains unchallenged; `E` (`+2.000 R`), `Clock-Level R`, and `Xfast` L3 turnover remain optional exploratory contrasts only.
- **Next stage — Stage 1 closed & Gate J1 unlocked (2-round Astra QA: `A1-QA` PASSED + unified `FINAL-QA`; [S2_HYBRID_ML_PLAN](S2_HYBRID_ML_PLAN.md), [ACTIVE_QUEUE](ACTIVE_QUEUE.md)):**
  - **Stage 1 (`COMPLETED`):** `PKG-R22-A1-QA` **`ACCEPT_LIFT_HOLD`** (`0dab1f0`); `PKG-R22-B-ALPHA` **`ACCEPT_WITH_ADVISORIES`** (`ce84884`, keep `P`).
  - **Stage 2 delivered:** `PKG-R22-AC-ENGINE @ d8d9c4a` matched frozen `P` on 871/871 trades in each proxy. C1 found zero same-bar fills but insufficient robust Maker-exit advantage; retain Taker for Stage 4. Controller checks are same-family; opposite-family exact-head QA remains folded into final QA.
  - **Next:** `PKG-R22-L3-JOINT` (Taker-only DEV; dispatch not verified), then unified `FINAL-QA` for J2.
- **Evidence & accounting:** Full evidence index in [PROJECT_STATE](PROJECT_STATE.md). Immutable counters intact: `M_global=34`, `M_2.0=1`, R2.1 `seq 2-313`, `M_v21=10` (prior `4` + B-ALPHA `+6` across `D, R, F, E, Xfast, Xwait`; `H` & conditional exit `+0`), Registry `v0.3.12` (`OPPORTUNITY_ONLY`, `0` qualified Direction engines).

## Infrastructure 2.0 & hard boundaries

- **Infra 2.0 & Phase II Live Pilot ([INFRA20_CONTRACTS](../architecture/INFRA20_CONTRACTS.md) `V1.1`, [ACTIVE_QUEUE](ACTIVE_QUEUE.md)):** Consolidated **3-package roadmap** aligned 1-to-1 with external gates: **`INFRA-1`** (`PKG-INFRA20-S1-CORE-SURFACE`, **`ACCEPT_WITH_ADVISORIES`** at `7176a3a` — API QA + Terminal/R4.2 TOTK UI `ui-lab/evidence/PKG-INFRA20-UI-R42-TOTK-POLISH/` + `StrategyPluginV2`/Shadow + Option C-lite AI; `S1-04`/`S1-08` deferred to `INFRA-2`) -> **`INFRA-2`** (`PKG-INFRA20-S2-EXEC-ANDROID`, **`KEEP_HOLD` at `0f05e49` for command durability and starvation; J1 remains unlocked at `0dab1f0`** — unified `EXEC-LAB`/`TRADE-02` kernel + Sim worker + Step-Up Kill Switch + Capacitor Android APK & legacy Bridge archival) -> **`PILOT-1`** (`PKG-INFRA20-P2-LIVE-PILOT`, post-`Gate J2` — Parity/Shadow/Paper burn-in -> Owner-gated live micro-order acceptance & isolated small-capital Live Pilot). Zero further Feishu/V6/Hermes work.
- **Boundaries & routing:** Four hard boundaries (`Holdout >= 2026-05-01 UTC` 🔒, `TRADE_MODE=DISABLED` ⛔, private credentials/Layer 2 default-locked, no `git push`) and role/R5 rules are governed by [AGENTS](../../AGENTS.md) and [OPERATING_CONTRACT](../governance/OPERATING_CONTRACT.md).
