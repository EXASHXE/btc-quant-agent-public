# QUANT — Project State & Research Evidence Index

**Verified checkpoint · 2026-12-18 (UTC+08).** Sole authoritative record of verified commits, independent QA verdicts, research findings, open defects, reusable assets, and raw evidence paths. Append-only historical narratives remain in [DECISION_LOG](DECISION_LOG.md) and Git history (`67eb560`, `f5f79df`, `021016c`, `4b99cfb`).

## 1. Core Base, Runtime & Infrastructure 2.0

- **Engineering `main` & `origin/main`:** `5488078ddfaaa797b5ff3a09b183bf1481be5041` — 4-package Core Base (`114` source files, `52,255` LOC at `f0e8e9e` + C03 offline wheel/rollback hygiene; worker-reported `1,416` passed, `2` skipped). Five SHA-256 frozen B2/clock files intact.
- **Installed production runtime:** `v1.3.0-runtime-f0e8e9e` (9 consolidated domain SQLite stores; 16 retired stores archived under `archive/data-consolidation-20261211T111406Z/`). **Legacy Feishu/V6/Hermes is frozen fallback only — all follow-on card/UI/advisory work is retired.**
- **Infrastructure 2.0 (`GATE_G0_OWNER_APPROVED`, [INFRA20_CONTRACTS](../architecture/INFRA20_CONTRACTS.md) `V1.1`, consolidated 3-package queue `INFRA-1` / `INFRA-2` / `PILOT-1`):**
  - `apps/quant_api` (`b241a22` on `5488078`): `WORKER_DELIVERED` (40 offline tests reported); offline QA folded into `INFRA-1`.
  - `apps/terminal` (`88520e3` on `5488078`): `WORKER_DELIVERED` preview-only (21 tests + 8 browser checks reported); live-API integration, strategy-agnostic de-coupling, and R4.2 UI port folded into `INFRA-1`.
  - UI Lab R4.2 (`ui-lab/evidence/PKG-INFRA20-UI-R42-TOTK-POLISH/`, preview `QUANT-R42-TOTK-Mobile-v3.html`): `OWNER_CONFIRMED_DISPLAY_BASELINE` (Daybreak / Ouroboros); functional port into `INFRA-1` and physical Android APK qualification into `INFRA-2`.
  - **INFRA-1 accepted baseline `7176a3a4dd498d08e6d9fa5c7474f4c1a05f14af`** (`feat/infra20-s1-core-surface`, R2 fix over Sol QA **`HOLD`** head `951804f9f923279f402a29a3e743b1edaac2f065`): **`ACCEPT_WITH_ADVISORIES`**. R1 Sol WEB QA (`evidence/QA-INFRA20-S1-SOL-20261218/`) passed `55/55` Python, `27/27` Terminal, `5/5` frozen digests, and flagged 3 P0 (`S1-01..03`) + 5 P1 (`S1-04..08`) + 2 advisories. R2 (`7176a3a`, 17 files) closed all 3 P0, 3 P1 (`S1-05..07`), and both advisories, verified offline by Neon WEB (`59/59` Python, `27/27` Terminal, `ruff`/`tsc`/`eslint`/`vite build`, `5/5` frozen digests, 10/10 `probe.py` counterexamples blocked) and accepted via Sol cross-family incremental code/diff/frozen/`ruff` review (incremental review scope; full independent test rerun not repeated). Remaining partial items (`S1-04` physical device receipt authenticity, `S1-08` runtime producer->`PushNotifier` wiring) are explicitly deferred into `INFRA-2`. Evidence: `evidence/PKG-INFRA20-S1-CORE-SURFACE-20261218/` & `evidence/QA-INFRA20-S1-SOL-20261218/`. No impact on Research `A1`/`J1` or production runtime (`TRADE_MODE=DISABLED`).
  - **INFRA-2 independent repair QA:** `QA-INFRA20-S2-ASTRA` audited exact `0f05e497a0a5ed94cd9b039162d6c6e39aadb133` over `366f257`; `KEEP_HOLD` despite 69/69 offline Python tests, 5/5 frozen files, 4/4 core files and 3/3 receipt hashes. `P0-S2-03`: interrupted ledger persistence can leave a completed command receipt inconsistent with recovered worker state. `P1-S2-04`: newer commands can indefinitely starve an older stop command. J1 kernel acceptance stands; no verified APK or physical-device receipt. Evidence: `QA-INFRA20-S2-ASTRA-20261218/`.

## 2. Strategy Research 2.2 · Current Best Candidate & Verified Findings

**Scope:** Exposed DEV `[2021-12-01, 2026-05-01)` UTC (`7,278` aligned 4H OOS clocks across `2023-01-01..2026-04-27`, `Purge = 74h10m = 267,000,000 ms`, `DATA-03` + `DATA-04 R2` `795` Core-3 partitions). **Sealed Holdout (`>= 2026-05-01 UTC`) strictly unread · `CASH` remains incumbent · `SHADOW / SMALL LIVE = NOT_READY`.**

### 2.1 Current Best Candidate (`KEEP_PRIMARY_CANDIDATE`, `QA-R22-V21-WAVE2-ASTRA`)

| Field | Frozen Specification |
|---|---|
| **Portfolio Identity** | **`PORT_MOD_175+BATCH+SOL_SUB`** (shared `10,000 USDT` account, `<= 5.0x` gross leverage, `<= 8.75%` MOD combined A+B cap per W1 `specs` and `s2_v20_port_risk.py`, 10% applies to AGG_75) |
| **Asset Policies** | `ETHUSDT`: `M1_COMP_BO_Q40:X3@24H` · `BTCUSDT`: `M1_COMP_BO_Q40:X3_PROT@72H` · `SOLUSDT`: `M1_COMP_BO_Q40:X3_PROT@72H` (`1.5x ATR_4H` hard stop) |
| **Risk & Sizing** | `MOD_175` base (`1.75%` synced `batch>=2` / `0.875%` isolated `batch=1`, Sleeve A gross cap `5.25%`; `ML-1 OFF`, `ML-2 OFF`, `DD-Throttle OFF`) |
| **Official Benchmark (`ADVERSE_PROXY`, 10 bp/s Taker)** | **`+192.43%` Net Return · `28.16%` MaxDD · `6.83` R/DD · `18.42 bp/s` BE · `871` fills · 2026 Stub `-15.37% / 26.99% DD`** (`BASE 6.5 bp/s`: `+317.93% / 25.66% DD`) |
| **Tested 16-Path Stress (`STRESS-S3`, `ACCEPT_TESTED_MATRIX`)** | **`16/16` positive** (reproduced by Astra): `15 bp/s` `+79.13% / 36.68% DD`, `+5m` entry delay `+174.11%` (`872` fills), `+50 bp` stop slip `+150.53%`, `2x` funding `+185.43%`, LBWO `+137.50%`, LBYO `+66.58%`, worst single-asset drop (`ex-ETH`) `+57.96%` |
| **Peer Reference (`PORT_MOD_175+BATCH`)** | ADV `+172.28% / 28.13% DD / R/DD 6.13 / BE 17.65 bp/s / 2026 Stub -18.78%` (`889` fills); `SOL_SUB` improves return, R/DD, BE, 2026 stub, and `ex-ETH` without materially raising MaxDD |

### 2.2 Verified Positive Findings & Reusable Assets

- **Cross-asset synchronization (`Batch-Weight`, `KEEP_BATCH_WEIGHT`):** Causal `same_side_batch >= 2` outperforms isolated `batch == 1` in `4/4` periods and `3/3` assets, cutting NAV-normalized turnover by `-24.4%` and lifting ADV R/DD by `+43.2%` (`MOD_175`) / `+55.6%` (`AGG_75`). Note `2026_stub` `batch == 3` (`N=49`) weakened (`-0.2039 R`).
- **Execution cost is the primary lever:** At `10 bp/s` Taker, friction consumes `~70%` of baseline gross profit (`L3` BE `13.92 -> 18.42 bp/s` with `MOD_175+BATCH+SOL_SUB`). Maker-exit remains a high-leverage execution research target once `P1-MICRO-01` same-bar fill bias is removed.
- **Post-entry exit & stop-geometry headroom (`DIRECTLY_INSPECTED`, `path_diagnostics` / `checkpoints`):** Among `452` frozen `4H HOLD` checkpoints, `269` negative-continuation trades drag `-136.56 R` vs `+237.38 R` from `183` winners; `95.5%` of Top-10% winners (`89` trades) never exceed `-0.50 R` MAE (`97.8%` never exceed `-0.70 R`), while `126` trades reach `MFE >= +0.50 R` before closing negative (`-46.47 R`).
- **Exploratory Zero-PnL LLM Prior Distillation (`PILOT_COMPLETED_LOCAL`, simplified replay only):** Across 5 models / 3 families (`Hydrogen`, `Neon Low/High`, `Sol Instant`, `Claude Opus 5.5 High`, `Astra High`) on `200` blinded DEV cases + `689` remaining DEV trades (cross-year split, now exposed) (`ADVERSE_PROXY`, simplified compounding), linear Ridge (`alpha=20`, 15 clean causal features) beats tree/interaction OOF distillers. Positive-only sizing (`OV4: 1.25x/1.00x/0.50x`) via `ens_dual_family_50_50` reached `+134.4% / 26.4% DD / R/DD 5.10` (`4/4` years over `BATCH_WEIGHT`, `t14/t28 = +1.82 / +1.88`, `HI N=70` positive in `4/4` periods). **Not yet verified in exact 5m Decimal shared-margin replay or opposite-family QA.**
- **Small-account filter feasibility (`QA-R22-V21-WAVE2-ASTRA`, `REPRODUCED_OFFLINE`):** Testing all `871` `MOD_175+BATCH+SOL_SUB` tickets against `EXEC-LAB` filters (fixed NAV, `BTC 100 USDT` min-notional sensitivity) yields `4.13%` rejects at `500 USDT`, `0.69%` at `800 USDT`, `0.11%` (`1` ticket) at `1,000 USDT`, and `0%` at `10,000 USDT` (all rejects on BTC; non-compounding ticket check, live exchange filters unverified).
- **Reusable offline engineering assets:**
  - `research/foundation @ 254da442` (`lifecycle.py` Decimal oracle, `DATA-03`/`DATA-04` qualification).
  - `feat/r22-v20-base @ 25e8a76` (clean V1.5 + 72H replay, `PURGE_72H_MS = 74h10m`, 95/95 tests).
  - `t3/sleeve-a-wave2-convergence-2 @ 80827d2` (parent `d763011`: shared-margin `s2_v21_a_port.py`, dual-path `path_5m/checkpoints`, `s2_v21_a_exec_micro.py`, `s2_v21_a_stress.py`; 70/70 tests reproduced).
  - `PKG-R22-V20-B-PATH-20261217/feature_cache/` (4H/1D `F1-F3` cache, `ACCEPT_WITH_ADVISORIES`).
  - `fix/v21-exec-lab-safety-r2-20261218 @ 0dab1f0` (pure-stdlib 4-module `exec_lab/` accepted kernel baseline over `564cc8c` -> `6a58c34` -> `87fc699`; **`ACCEPT_LIFT_HOLD`** per `QA-R22-V21-A1-ASTRA-R3`: `56/56` tests, `12/12` faults, pure stdlib boundary PASS, **Gate J1 UNLOCKED**; earlier held heads excluded).
  - `feat/r22-b-alpha-20261218 @ ce84884` (`PKG-R22-B-ALPHA`: B0 canonical alignment table + pure `20e8a40` diagnostics + B1/B2 L1/L2 engine; **`ACCEPT_WITH_ADVISORIES`** per Sol QA; `0/6` robust promotions -> keep `P`).
  - `PILOT-R22-V21-A-AI-FILTER-20261218/` (blinding generator, 5-model raw verdicts, `frozen_distill_models_v1.json`, OOF architecture benchmark, 24-file `distill_archive_manifest.json`).

### 2.3 Confirmed Negative Results & Permanently Closed Identities

| Lineage / Identity | Verdict | Core Empirical Reason (Do Not Re-Run Without New Independent Evidence) |
|---|---|---|
| R1.0 (`M_global=34`), R2.0 (`F5_B_96H`, `M_2.0=1`), R2.1 WP4 (`K=0`) | `CLOSED / NO_NOMINATION` | Historical trials failed L2/L3 hurdles; archived read-only (`2c370ae`, `4a9de232`) |
| R2.2 H3-DEV (`653894c`), V1.4 Round 1 (`08a894b`, `788bde7`), `H6R2` (`43ad406`) | `DROP / CASH` | ETH Joint Selector `-7.52%` (`0/16` paths); `0/54` full-clock native ML configs cleared screen (`rho=0` all 24 outer folds) |
| `V15-CONT` `X4` (`77617c1`); `V15-72H` ETH `M2_FADE_REJ` & SOL bare `X3@72H` (`3787ea5`) | `DROP` | `X4` trailed `X3` on all 3 assets (`ETH -10.6%`, `BTC LBWO -3.4%`, `SOL -30.4%`); ETH M2 was 2025-only; SOL bare 72H failed null/stub DD |
| `V20` `P1` 1D filter (`0bc03dc`); Legacy `B1-B4` (`123934f`) | `KILL_P1` / `SKIP_V20_B_L3` | `P1` passed `0/4` gates across all tiers; `0/50` unique legacy Sleeve B candidates eligible; `0/7` `F1-F3` features passed entry `|t| > 1.3` |
| `V21` `ML-1` entry (`d763011`) & `ML-2` hold Logistic/Tree (`80827d2`) | **`KILL_ML1` / `KILL_ML2`** | Small-sample PnL fitting destroyed right tail (`0/4` folds lifted): `ML-1` deleted `51.95%` top-decile; `ML-2` cut `MOD+BATCH` ADV `+172.28%` -> `+70.11%` / `+12.65%` (`t14 = -2.40 / -3.46`) |
| `V21` standalone `DD-Throttle` (`d763011`) | **`KILL_DD_THROTTLE`** | Strict new-HWM latch throttled `61-68%` of fills, failing `>= 85%` 2023-2025 retention (`67.6%-81.5%`) |
| `V21` `Sleeve B` (`V21_B1`, `V21_B2`, `CTRL_7D_MOM_14T`, `8477ee8`) | **`SKIP_V21_B_L3`** | `V21_B1 -33.05%`, `V21_B2 -19.60%` (`0/4` anti-hindsight), `14T +10.70%` (`NO_TIMING_EDGE`, degraded A+B MaxDD) |
| Hard `FAIL=0` LLM entry pruning (`PILOT-R22-V21-A-AI-FILTER-20261218`) | `REJECTED` | All 4 initial LLM runs killed `6-7/23` right-tail winners or relied on 1 outlier stop (`t14 = -1.01..-1.72`) |
| Same-bar Maker-exit `+275.12%` claim (`80827d2`) | **`HOLD_EXEC_MICRO`** | `640/647 (98.92%)` TTL2 fills occurred on pricing bar `k0` (`P1-MICRO-01`); shifting fill eligibility to `k0+1` cut lift `+42.97% -> +6.42%` |

### 2.4 Open Defects, Boundaries & Unverified Local Candidates

| ID / Area | Severity / Status | Exact Scope & Required Action |
|---|---|---|
| `P0-EXEC-01..04`, `P1-EXEC-01..02` (`EXEC-LAB`) | **`CLOSED / ACCEPT_LIFT_HOLD` on `0dab1f0` (`QA-R22-V21-A1-ASTRA-R3`)** | All R1 (5 blocks) and R2 (2 blocks: submit-before-ACK crash & `fsync EIO` durability) defects verified closed offline (`56/56` tests, `12/12` faults, combined crash+EIO+restart PASS, pure stdlib boundary PASS). **Gate J1 (`INFRA-2`) & `PKG-R22-AC-ENGINE` UNLOCKED** on `0dab1f0` (earlier held heads `87fc699`/`6a58c34`/`564cc8c` excluded). |
| `P1-MICRO-01` (Maker timing) | `OPEN (Line C)` | Same-bar pricing/fill in `s2_v21_a_exec_micro.py`; requires causal `>= k0+1` simulation & realistic fill/fallback economics. |
| `P1-STRESS-01`, `P2-STRESS-02/03` | `OPEN (Line C)` | 16-path stress lacked simultaneous multi-factor paths (`HIGH_THEN_LOW`, `FUNDING_FIRST`, combined latency+cost+slip), had same-implementation parity calls on delay/slip, and used per-year max DD for LBYO. |
| Daily-loss / portfolio coupling gap | `OPEN (Line C)` | `EXEC-LAB` enforces `3.5%` UTC daily-loss halt, but `MOD_175+BATCH+SOL_SUB` replay had `12` end-of-day drops `>= 3.5%` (worst `-8.30%`, first `2023-04-30`) unsimulated under the halt rule. |
| `V21-W1-QA-FIX` (`20e8a40`, `2f4b89b`) | `LOCAL_UNSEALED` | `20e8a40` targets `P1-A-02/03` (giveback cost separation; over-cap `7,664 -> 0` reproduced locally) + exploratory soft-unlock DD-Throttle; `2f4b89b` targets B-engine `P1-B-01..03` (pair capacity, cross-midnight partial-close NAV, DEV settlement tail). Verification script errored (`KeyError: 'modes'`); unsealed, no exact-head QA yet. |
| LLM distillation blinding & exact replay | `OPEN (Line B)` | Initial blind pack leaked asset identity via static `ATR4H%` (`20/30` asset accuracy; `0/30` event recall) — mandatory rule: strip absolute `ATR4H%` in all future blind packs. Distilled candidates need exact 5m Decimal shared-margin replay & independent QA. |

### 2.5 Authoritative Evidence Bundle & QA Receipt Index

All paths are relative to the local private evidence root (`evidence/`). Superseded pre-V1.5/R2.2 intermediate staging bundles (`9` zero-ref directories) were moved losslessly to `archive/evidence/r22-intermediates-20261218/`.

| Package / Receipt ID | Git Commit (Parent) | Verified Status | Evidence Directory (`evidence/...`) |
|---|---|---|---|
| **Astra A1 R3 EXEC-LAB QA Receipt** | `0dab1f0` (`564cc8c`) | **`ACCEPT_LIFT_HOLD`** (**Gate J1 UNLOCKED**; `56/56` tests, `12/12` faults, `5/5` `SHA256SUMS`) | `QA-R22-V21-A1-ASTRA-R3-20261218/` (`QA-R22-V21-A1-ASTRA-R3.md`, `recheck.py`, `result.json`) |
| **`PKG-V21-EXEC-LAB-SAFETY-FIX-R3`** | `0dab1f0` (`564cc8c`) | **`ACCEPTED_OFFLINE` (`ACCEPT_LIFT_HOLD`)** (`12/12` `SHA256SUMS`, unified kernel baseline) | `PKG-V21-EXEC-LAB-SAFETY-FIX-R3-20261218/` |
| **Astra A1 R2 EXEC-LAB QA & Fix R2** | `564cc8c` (`6a58c34`) | **`KEEP_HOLD`** (superseded by `0dab1f0`; `5/5` QA / `11/11` R2 `SHA256SUMS`) | `QA-R22-V21-A1-ASTRA-R2-20261218/` · `PKG-V21-EXEC-LAB-SAFETY-FIX-R2-20261218/` |
| **`PKG-R22-B-ALPHA`** | `ce84884` (`80827d2`) | **`ACCEPT_WITH_ADVISORIES`** (Sol QA; `0/6` robust -> keep `P`, `E` exploratory; `7/7` `SHA256SUMS`, `M_v21 +6`) | `PKG-R22-B-ALPHA-20261218/` |
| **Astra A1 R1 EXEC-LAB QA Receipt** | `6a58c34` (`87fc699`) | **`KEEP_HOLD`** (superseded by `0dab1f0`; `P1-01` PASS, 5 blocks; `9/9` `SHA256SUMS`) | `QA-R22-V21-A1-ASTRA-20261218/` (`QA-R22-V21-A1-ASTRA.md`, `probe.py`, `new.json`) |
| **Astra V2.1 Design & W1/W2 QA Receipts** | Covers `123934f`, `d763011`, `8477ee8`, `80827d2`, `87fc699` | `INDEPENDENT_QA_COMPLETED` (`4/4` `SHA256SUMS`) | `QA-R22-V21-ASTRA-20261218/` (`ARCH-QA`, `DESIGN`, `QA-WAVE1`, `QA-WAVE2`) |
| **`PKG-V21-EXEC-LAB-SAFETY-FIX`** | `6a58c34` (`87fc699`) | **`KEEP_HOLD`** (`7/7` manifest; audited by `QA-R22-V21-A1-ASTRA`) | `PKG-V21-EXEC-LAB-SAFETY-FIX-20261218/` |
| **`PILOT-R22-V21-A-AI-FILTER`** | Offline scripts + data | `PILOT_COMPLETED_LOCAL` (`24/24` manifest + 3-family/OOF JSONs) | `PILOT-R22-V21-A-AI-FILTER-20261218/` |
| **`PKG-R22-V21-A-WAVE2`** | `80827d2` (`d763011`) | `ACCEPT_WITH_ADVISORIES` (`KILL_ML2`, `HOLD_EXEC_MICRO`, `ACCEPT_TESTED_MATRIX`, `4/4` manifest) | `PKG-R22-V21-A-WAVE2-20261218/` |
| **`PKG-R22-V21-EXEC-LAB`** | `87fc699` (`d763011`) | `HOLD` (`P0-EXEC-01..04`, `P1-EXEC-01..02`, `7/7` manifest) | `PKG-R22-V21-EXEC-LAB-20261218/` |
| **`PKG-R22-V21-A-WAVE1`** | `d763011` (`0bc03dc`) | `ACCEPT_WITH_ADVISORIES` (`P1-PORT-01` fixed, `KEEP_BATCH_WEIGHT`, `KILL_ML1`, `8/8` manifest) | `PKG-R22-V21-A-WAVE1-20261218/` |
| **`PKG-R22-V21-B-WAVE1`** | `8477ee8` (`123934f`) | `P0_RESOLVED / PARTIAL_HOLD` (`SKIP_V21_B_L3`, `4/4` manifest) | `PKG-R22-V21-B-WAVE1-20261218/` |
| **`PKG-R22-V21-W1-QA-FIX`** | `20e8a40` / `2f4b89b` | `LOCAL_UNSEALED` (partial run; script error on B) | `PKG-R22-V21-W1-QA-FIX-20261218/` |
| **`PKG-R22-V20-PORT-BASE`** | `0bc03dc` (`25e8a76`) | `ACCEPT_WITH_ADVISORIES` (Neon QA; `KILL_P1`, `4/4` manifest) | `PKG-R22-V20-PORT-BASE-20261217/` · `AUDIT-R22-V20-WAVE1-NEON-20261217/` |
| **`PKG-R22-V20-B-PATH`** | `123934f` (`25e8a76`) | Engine `HOLD` (fixed in `8477ee8`); `F1-F3` cache `ACCEPT_WITH_ADVISORIES` (`10/10` manifest) | `PKG-R22-V20-B-PATH-20261217/` |
| **`PKG-R22-V15-SHORT-EXT-72H`** | `3787ea5` -> `25e8a76` | `ACCEPT_WITH_ADVISORIES` (Astra QA; `P2-72H-01` fixed in `25e8a76`, 95/95 tests) | `PKG-R22-V15-SHORT-EXT-72H-20261217/` |
| **`PKG-R22-V15-JOINT` & `CONT` & `REVAL`** | `066ba5b` / `77617c1` / `e7880e6` | `ACCEPTED_OFFLINE` (Neon QA; `2.5%/5x` approved, `X4` dropped, rules cleared V1.5) | `PKG-R22-V15-JOINT-20261217/` · `PKG-R22-V15-CONT-20261217/` · `PKG-R22-V15-RISK-REVALIDATION-20261217/` |
| **`PKG-R22-V15` P0 Base** | `7e4ca6d` (`bcb5be1`+`9c864ac`+`43ad406`) | `ACCEPTED_OFFLINE` (61/61 tests; canonical `X0` cache) | `PKG-R22-V15-SHARED-X0-20261216/` · `PKG-R22-V15-EXIT-20261216/` · `PKG-R22-V15-H6R2-20261216/` · `PKG-R22-V15-PATH-20261216/` |

## 3. Invariants & Immutable Trial Accounting

`HOLDOUT=LOCKED (>= 2026-05-01 UTC)` · `B2=FROZEN` · `S9=DEFAULT_OFF` · `F2-B=CLOSED` · `TRADE_MODE=DISABLED` · `TRADE_API_KEY=NOT_CONFIGURED` · `RESEARCH_REGISTRY=v0.3.12 (OPPORTUNITY_ONLY, 0 qualified Direction engines)` · `M_global=34` · `M_2.0=1` · R2.1 WP4 `seq 2-313` (`m_delta=0`) · `M_v21=10` (prior `+4`: `V21_B1`, `V21_B2`, `V21_ML2_LOGISTIC`, `V21_ML2_TREE`; B-ALPHA `+6`: `D`, `R`, `F`, `E`, `Xfast`, `Xwait`; `H` & conditional exit `+0`; W1 `ML-1` pre-screen recorded separately).

### Stage 2: unified replay and causal Maker-exit bounds

- **AC-ENGINE `d8d9c4abe94d86083c7fd852c80061ac39ba0534` over `92ee85f`:** Neon delivered `PKG-R22-AC-ENGINE-20261218/` (5/5 sealed files). Frozen `P` BASE and ADVERSE each matched 871/871 trades with zero NAV diff. C1 observed zero `k0` fills; positive optimistic Maker-exit economics did not survive conservative queue/adverse-selection/zero-fill bounds, so `CONDITIONAL_KEEP_TAKER` applies to Stage 4. Maker entry was not evaluated by this verdict. Controller same-family corroboration reported 75/75 tests; opposite-family exact-head acceptance is not yet verified. No strategy or deployment change.

### Stage 1 closeout: execution kernel accepted (`J1` unlocked) & Alpha screen completed

- **A1 R3 independent decision (`ACCEPT_LIFT_HOLD`):** `QA-R22-V21-A1-ASTRA-R3` (`5/5` `SHA256SUMS OK`) formally accepted `0dab1f0dbc01f0dc7a522002ede5f593d695beff` (parent `564cc8c`), closing both R2 blockers (`P0-EXEC-04` submit-before-ACK crash recovery and `P0-EXEC-01` `fsync EIO` durability fail-closed) plus a combined disconnect + late-fill + EIO + repeated-restart fault trace. `56/56` offline tests, `12/12` fault matrix, `12/12` R3 bundle hashes, and the 4-module pure-stdlib core boundary passed offline. **Gate J1 (`INFRA-2`) and Research `PKG-R22-AC-ENGINE` are both unlocked on `0dab1f0`** (earlier held heads `87fc699`, `6a58c34`, `564cc8c` excluded; no R4 required; scope is offline engineering integration only).
- **B-ALPHA closeout (`ACCEPT_WITH_ADVISORIES`, Sol QA):** Neon xHigh delivered `ce84884624287faed9d66a76b351a697db365b82` (parent `80827d2`; `7/7` `SHA256SUMS OK`). `0/6` candidates passed simultaneous robustness bounds; comparator `P` retained unchallenged (`D`, `F`, `Xwait` closed; zero additional LLM teacher labeling). B0 flagged `74` shared decision clocks across the legacy `200/689` split. Rejection wait `E` (`+2.000 R`, `9/9` avoided traps, `s2_v22_b1_signal.py:2117` `po.filled` state advisory resolved natively in `a2_engine`), `Clock-Level R` (`+4.557 R` uniform clock uplift), and `Xfast` L3 turnover (`40` freed opportunities / `2,654h` saved) remain optional exploratory L3 contrasts. `M_v21` updated `+6` to `10` cumulative; 1,742 native replay parity checks remain worker-reported pending downstream final QA.
