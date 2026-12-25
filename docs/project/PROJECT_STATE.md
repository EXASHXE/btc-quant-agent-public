# QUANT — Project State & Evidence Index

**Verified checkpoint · 2026-12-25 (UTC+08).** Authoritative registry of verified commits, independent QA verdicts, DEV strategy adjudication, open findings, closed lineage, and local `evidence/` pointers. Full chronological audit narratives remain immutable in [DECISION_LOG](DECISION_LOG.md) and pre-slimming Git history (`ee66c4d`, `4b99cfb`, `021016c`, `67eb560`).

---

## 1. Active Verified Baselines

| Surface | Branch / Release | Exact Commit SHA | Parent | Verified Status & Key Checks |
|---|---|---|---|---|
| **Core Base** | `main` & `origin/main` | `5d9a5640485470e2b1a8dcb7e2fc495bed1eea02` | `5488078` | 4-package Core Base (`AGENTS.md` doc-only refactor over `5488078`); `5/5` frozen B2/clock SHA-256 files intact (`quant_core/{model,engine_v1,strategy_v1,risk_v1}.py`, `quant_transport/clock.py`) |
| **Legacy Installed Runtime** | `v1.3.0-runtime-f0e8e9e` | `f0e8e9e` | — | 9 SQLite stores; frozen fallback until physical Android 15 `T1-T6` passes (zero further Feishu/V6/Hermes work) |
| **Track 1 · Research Chain Head (Global V1)** | `feat/global-revalidation-v1-20261225` | `e252960798c4bef1abb3f18d593ea2c3cf9dcbf3` | `ab5f82c` | Inherits `13f170f -> adb1c4c -> 3193db9 -> 7bade4f -> 829fb68 -> 15d3923 -> 3b5d094 -> 730ac55 -> 15c1134 -> ab5f82c`; `8/8` root seals + Astra `QA-STAGE-CLOSEOUT-ASTRA-20261225` (`3/3`) & `P1-R1` (`25/25` seals); `5/5` frozen Core 0-diff |
| **Track 1 · Data Integrity R1B (Clean Audit Pin)** | `feat/data-integrity-r1b-20261224` | `ab5f82c743a96ed9e7ef0937c6217a4c65a2585f` | `15c1134` | Untouched audit worktree; binds `dev_file_manifest_r1b_repaired.json` (`3934179918db...`, 56 partitions / 7,654 repaired 5m bars) + `studio_ref_panel_v2` (`e6f3fe164462...`, 861,611 rows); `9/9` seals |
| **Track 1 · Wave 2 Legacy Retirement** | `t3/71eaf67c` | `de4b512ded7003ca50f62fd772ec67beee7098bf` | `adb1c4c` + `95949bf` | Separate cleanup lineage (`122/122` tests, `20/20` `-W error`, `INC-HERMES-CUTOVER-CANCEL-RACE` closed with `0` active blast radius) |
| **Track 2 · Stage A Converged + APK** | `feat/infra20-runtime-converged-20261221` | `967fb69` (over `e60f7f3`) | `ae21351` | Converged Stage A runtime + zero-Firebase Capacitor Android UnifiedPush APK (`143/143` Python, `52/52` Terminal Vitest, `Firebase=0/GMS=0`); physical `T1-T6` & VPS deploy pending |
| **Track 2 · Converged Runtime + Stage B + `S2_UPGRADE`** | `t3/7f925b71` | `cdebdff12857f2d8bf61d067812637192a52b6df` | `41cd86e` | Over `37f363c -> 3610f5f -> 41cd86e`; integrates Astra `P1-R1/infra.patch` byte-for-byte; `REPRODUCED_OFFLINE` `261/261` `tests/infra20/` (`45.79s`, `118,764 KiB` RSS, `0` OOM, `0` non-loopback), `9/9` S2 focused, `ruff` clean, `72/72` pure-stdlib Core AST `0` violations, `5/5` frozen Core intact, heartbeat `100755`; `Gate J4` held |
| **Windows Bridge V4.1.0** | Local Bridge | `PKG-BRIDGE-V41-FULL-EXECUTION` | — | `43 PASS / 0 FAIL / 1 BLOCKED` (`A44` cold WSL boot deferred to protect active sessions); report `d75e4ae3...` |

---

## 2. Independent Stage Closeout QA & DEV Strategy Adjudication (`2026-12-25`)

**Consolidated Astra Stage QA (`QA-STAGE-CLOSEOUT-ASTRA-20261225`, `codex / gpt-6.3-astra`, `3/3` seals, report `fdd85442...`) + `P1-R1` Supplement (`25/25` seals, verdict `10f7656f...`):**
- **Pillar Verdicts:** (1) Pack A (`15c1134`) + `SWEEP-R2`: **`ACCEPT_WITH_ADVISORIES`** (`45/45` valid, max target gross `1.848970`, `BAL/DEF` `30/30` exact; prior `V1-V3`, `G2`, `H1`, `F1`, `S1-S2`, `N-RULE-01` closed); (2) Data R1/R1B (`ab5f82c -> e252960`): `Studio` binding passed, Phase 3B breadth consumer `HOLD` -> **closed in `P1-R1`** (`9/9` tamper rejects, `83/83` fresh 3B exact); (3) Global Revalidation V1 (`e252960`): `48` independently replayed jobs matched `0-diff` (incl. `37/37` invalid), mixed window-mean Sharpe `HOLD` -> **closed in `P1-R1`** (`16/16` pooled 992d summaries, `11` Sharpes corrected, `9/54` ranks moved, `123/123` dispositions unchanged); (4) Pack B Infra (`41cd86e`): all prior findings (`SOL-INFRA-01/02`, `N-RULE-01`, `N-INFRA-02/03`, `OPS-01`, `P1-STAGEB-01..04`) passed except existing-cache `S2_UPGRADE` `HOLD` -> **closed in `P1-R1` & integrated at `cdebdff`** (`261/261` verified offline).
- **123-Identity Reconciliation (`0` silent drops):** `52` confirmed valid (incl. `8` indirect components), `4` rescued, `6` degraded, `36` invalid (`100%` ledger-reconciled, max err `5.639e-11 USDT`), `23` negative provenance, `2` deferred. Across `299` Exact-5m jobs (`226` valid, `0` execution errors) and `54/54` fixed controls, **`0` non-SP2 single strategies** clear both `Sharpe >= 1.20` and `max_corr < 0.60` (across `34` valid rows with `Sharpe >= 1.20`, min max signed Pearson correlation is `0.770646`).

| Strategy / Control (`$5,000`, `10 bp/s`, `1x` Funding, `studio_ref_panel_v2`) | Disposition | Key Reproduced Metrics & Basis |
|---|---|---|
| **`SP2_DEFENSIVE_RB5_R1B_3M`** | **`ACCEPT_DEV_FINALIST_FOR_J3_EXPORT`** | Primary `$5k`: **`+154.35%`** net, Sharpe **`1.987`** (`+0.192` vs ES), PeakDD **`6.03%`**, `EARLY` `2.237`, `RECENT` `1.451` vs `1.389` (`$500` DD `+1.67pp`) |
| **`SP2_BALANCED_RB5_R1B_3M`** | **`ACCEPT_DEV_FINALIST_FOR_J3_EXPORT`** | Secondary `$5k`: **`+227.17%`** net (`+18.81pp` vs ES), Sharpe **`1.858`**, PeakDD **`9.22%`** (`RECENT` `1.318` vs ES `1.355`; ES preferred at `$500`) |
| **`SP2_ALPHA_SC4_R1B_3M`** | **`HOLD`** | `+296.88%`, Sharpe `1.668` (`+0.016` vs ES), PeakDD `12.83%`, `RECENT` `1.072` vs `1.136`, DD `23.51%`, `$500` degrades (`1.606` vs ES `1.691`) |
| **`SP2_DEFENSIVE_RB5` / `SP2_BALANCED_RB5` (ES)** | `CONDITIONAL` | Frozen comparators (`DEF +129.07% / 1.795 / 6.05%`, `BAL +208.36% / 1.806 / 9.43%`); `BAL` ES preferable at `$500` |
| **`SP2_ALPHA_SC4` (ES)** | `HOLD` | Benchmark only (`+286.43% / 1.652 / 13.12%`); weak `RECENT` and drawdown |
| **`SPACK1_TA2_REF_3M_H42`** | `CONDITIONAL` | Constituent only (`+164.95%`, Sharpe `1.585`, DD `10.45%`; `15bp` `1.460`, `2xF` `1.560`, `9/9` valid neighbors) |
| **`ABC_PORT_4SYS_15X`** | `CONDITIONAL` | Pooled `1.533` (stress `1.337`/`1.407`); disjoint 3-window history, max corr `0.815` |
| **`S42_W2_B2_OI_CLSR`** | `HOLD` | `6` capacity rejections, latency unverified (`60m` lag `1.444 -> 1.164`) |
| **`S4_FAM12_C3_T26` · `ABC_A2_TOP8_7_14D`** | `DROP` | `C3_T26` invalid/lagged `0.262`; `A2_TOP8` `390` uncapped violations, capped `0.357` |

**J3 Export Scope:** Isolated preparation for `SP2_DEFENSIVE_RB5_R1B_3M` and `SP2_BALANCED_RB5_R1B_3M` only. Must explicitly encode the 3M swap (currently injected in Global V1 `phase3a/run_phase3a_native.py:237-255`), bind verified inputs, and pass pure-stdlib `0`-diff replay. Historical venue rules remain `SAFETY_UNVERIFIED`; zero export, Registry promotion, or live readiness executed.

---

## 3. Open Non-Blocking Findings & Operational Gates

| ID / Area | Severity / State | Scope & Required Action |
|---|---|---|
| **`G1_EPS`** | `P2 · OPEN` | `spack2_portfolio.py` unquantized deadband allows `1e-12` exposure epsilon (`1.8500000000005` synthetic; `0` material breach on 45 cells). Round down at emission or codify tolerance before `J3`. |
| **`FUNDING`** | `P2 · OPEN` | `eval_harness.py` trailing `missing_funding_after` on `SOL` `2h -> 8h` cadence shift (`1668758400016 -> 1668787200000`); all 7 jobs independently invalid via missing marks. Reconcile trailing check. |
| **`BTC_SHARE`** | `P2 · OPEN` | R1B validation table reported `0%` BTC share due to missing fill-qty/price keys; true replayed Alpha `$5k` BTC share is `37.55%` (ES) / `40.81%` (3M). Use `turnover_usdt` fail-closed. |
| **`CLOCK` · `FEES` · `SUMMARY`** | `P2 · OPEN` | Phase 5 BTC day grouping vs close-1ms boundary (`CLOCK`; close-aligned crisis convexity stronger); 5-sleeve `$5k` standalone sum vs single `$5k` portfolio (`FEES`); minor report summary text extrema/counts (`SUMMARY`). |
| **`P1-R1/global.patch`** | `INTEGRATION_CHOICE` | `BREADTH`/`RANK` verified closed offline in `P1-R1` (`25/25` seals); original sealed Global V1 bundle preserved untouched. |
| **Track 2 Hardware & Live Gates** | `OWNER_GATED` | Clean-cache upgrade rehearsal on `cdebdff`, physical Android 15 `T1-T6` on real `ntfy`, private Tailscale Serve VPS deploy, legacy `quant_agent_bridge` archival, real venue-wire/testnet qualification, and Owner-authorized `Gate J4` (`TRADE_MODE=DISABLED`). |
| **Bridge V4.1 `A44`** | `DEFERRED` | Full WSL cold-boot recovery test deferred to avoid disrupting active sessions. |

---

## 4. Confirmed Negative Results & Permanently Closed Campaigns

| Campaign / Identity | Verdict | Core Empirical Reason (Do Not Re-Run Without New Independent Source) |
|---|---|---|
| R1.0 (`M_global=34`), R2.0 (`F5_B_96H`, `M_2.0=1`), R2.1 WP4 (`K=0`) | `CLOSED / NO_NOMINATION` | Failed L2/L3 hurdles; archived read-only (`2c370ae`, `4a9de232`) |
| R2.2 S3 Holdout (`3a89dea`, `PORT_MOD_175+BATCH+SOL_SUB` & `ALPHA_01+04`) | **`DEFER`** | One-shot reveal: `P -32.4960%`, `Joint -32.2735%`, `0/5` economic gates; Sol audit & replay verified |
| R2.2 internal kills (`H3`, `H6R2`, `X4`, `P1`, `B1-B4`, `V21_B1/B2`, `ML-1/2`, `DD-Throttle`, `k0` Maker, LLM Gate A) | `DROPPED / KILLED` | Destroyed right tail, `k0` same-bar fill bias (`98.92%`), or anti-predictive LLM concordance (`0.35-0.37`) |
| Step 4 Swarm (`0e8c0f7`, `C3_T28`) | `ZERO_SURVIVORS` | Astra `REJECT_DEFECT`: invalid delisted-asset exit; 2026Q1 `-2.65%` unconstrained |
| Step 4.2 PACK-2 R1 (`cd054b7`) | `INDEPENDENT_RE_QA_FAIL` | Shared platform defects closed in `Studio V1`; `A1`/`B1` research-only, `A2` negative contrast |
| Swarm R2-B (`829fb68`, 4 proposals) | `DEV_REJECT (0/4)` | `A1-01..03` negative/invalid at Gate 1; `A1-04` invalid (`V=7`, `PkDD 42.55%`, `Recent -34.56%`) |

---

## 5. Authoritative Evidence & QA Receipt Registry

All paths are relative to the local private evidence root (`evidence/`). Complete superseded R2.2 & intermediate logs remain preserved verbatim in Git history (`ee66c4d`, `4b99cfb`).

### Track 1 — Studio V1, Swarm, Data Repair & Global Revalidation

| Package / QA Receipt | Commit (Parent) | Verdict & Seal Summary | Evidence Directory (`evidence/...`) |
|---|---|---|---|
| **`QA-STAGE-CLOSEOUT-ASTRA-20261225` + `P1-R1`** | Audits `15c1134`, `ab5f82c`, `e252960`, `41cd86e` | **Original `HOLD` (`0` P0 / `3` P1 / `6` P2) -> `P1-R1` `3/3` P1 `CLOSED_OFFLINE`** (`3/3` + `25/25` seals; report `fdd85442...`, supplement `10f7656f...`; `DEF-3M`/`BAL-3M` admitted for isolated `J3` prep) | `QA-STAGE-CLOSEOUT-ASTRA-20261225/` |
| **`PKG-STUDIO-GLOBAL-STRATEGY-REVALIDATION-V1`** | `e252960` (`ab5f82c`) | `8/8` root + sub-package seals (`0e0253f3...`); `123/123` reconciled, `299` jobs (`226` valid), `54/54` controls; corrected via `P1-R1` | `PKG-STUDIO-GLOBAL-STRATEGY-REVALIDATION-V1-20261225/` |
| **`PKG-STUDIO-DATA-INTEGRITY-R1` & `R1B`** | `ab5f82c` (`15c1134`) | R1 `11/11`, R1B `9/9` seals (`8f2e2c58...`); 56 partitions / 7,654 repaired 5m bars (`39341799...`) + `studio_ref_panel_v2` (`e6f3fe16...`), `93/93` valid replays | `PKG-STUDIO-DATA-INTEGRITY-R1-20261224/`, `PKG-STUDIO-DATA-INTEGRITY-R1B-20261224/` |
| **`PKG-HARDEN-R1-RESEARCH` + `SWEEP-R2`** | `15c1134` (`730ac55`) | **`ACCEPT_WITH_ADVISORIES`** (`QA-STAGE-CLOSEOUT-ASTRA-20261225`); `293` passed, `3/3` Sweep R2 seals (`78a4df25...`), `45/45` valid, `G1` breach remediated (`max <= 1.849x`) | `PKG-HARDEN-R1-20261224/`, `PKG-STUDIO-SPACK2-SWEEP-R2-20261224/` |
| **`S-PACK-2` Core/Sweep & `QA-SPACK2-ASTRA`** | `d090962 -> 730ac55` (`3b5d094`) | `FOUND-R`/`S-PACK-1-FIX` `ACCEPT_WITH_ADVISORIES`, `S-PACK-2` `HOLD` (closed in `15c1134`); `2/2` QA seals (`37a50e76...`) | `PKG-STUDIO-SPACK2-CORE-20261224/`, `PKG-STUDIO-SPACK2-SWEEP-20261224/`, `QA-SPACK2-ASTRA-20261224/` |
| **`FOUND-R` + `S-PACK-1` & `QA-SPACK1-ASTRA`** | `bfc3e88 -> 15d3923 -> 3b5d094` | `PASS_WITH_CONDITIONS` -> `ACCEPT_WITH_ADVISORIES` (`3/3` QA seals `fa9adc3e...`, `30/30` exact) | `PKG-STUDIO-SPACK1-20261224/`, `QA-SPACK1-ASTRA-20261224/` |
| **`Swarm R2-A/B` & `QA-SWARM-R2-ASTRA`** | `adc4668 -> 829fb68` (`7bade4f`) | `PASS_DEV / J3_HOLD` (`14/14` + `3/3` + `3/3` QA seals `9562391c...`; `36/36` X matched, `105` reconciled, R2-B `0/4`) | `PKG-STUDIO-SWARM-R2-20261224/`, `PKG-STUDIO-SWARM-R2B-20261224/`, `QA-SWARM-R2-ASTRA-20261224/` |
| **`R2-PREPATCH` & `QA-STUDIO-R2-PREPATCH-NEON`** | `7bade4f` (`3193db9`) | **`ACCEPTED_OFFLINE`** (`2/2` + `1/1` seals, `187/187` tests) | `PKG-STUDIO-R2-PREPATCH-20261224/`, `QA-STUDIO-R2-PREPATCH-NEON-20261224/` |
| **`Swarm R1` & `QA-SWARM-R1-ASTRA`** | `3193db9` (`adb1c4c`) | `GO_BOUNDED_DEV / NO_GO_LIVE` (`22/22` + `4/4` QA seals `46db92b9...`; `180/180` FLAT_CLEAN) | `PKG-STUDIO-SWARM-R1-20261224/`, `QA-SWARM-R1-ASTRA-20261224/` |
| **`PKG-STUDIO-HARDEN-PERF` + Wave 2 Merge** | `adb1c4c` -> `de4b512` (`8ede1d6`) | **`ACCEPTED_OFFLINE`** (`16/16` seals, `122/122` tests, `spawn + mmap` `3.64x` L3 `0`-diff); Wave 2 `INC-HERMES` closed & merged at `de4b512` | `PKG-STUDIO-HARDEN-PERF-20261223/`, `PKG-QUANT-WAVE2-CLEANUP-ARCHIVE-20261223/` |
| **`Studio V1` + Batch 1 + Exogenous S2** | `13f170f -> 9d4aa49 / ea61dd2` | **`ACCEPT_WITH_ADVISORIES`** (`413/413` + `18/18` QA seals `8f4db410...`; Batch 1 `4/4`, S2 `4/4` + `11/11` data) | `PKG-QUANT-STUDIO-V1-20261223/`, `QA-QUANT-STUDIO-V1-NEON-20261223/` |
| **PACK-1 R2 Exact-5m Physics & Astra QA** | `3e7e528` (`1bf1c20`) | **`INDEPENDENT_QA_PASS`** (`12/12` + `13/13` QA seals; `63` checks + `43` regressions) | `PKG-STEP42-ENG-FIX-R2-20261222/`, `PKG-STEP42-PHYSICS-QA-ASTRA-R2-20261222/` |

### Track 2 — Infrastructure 2.0, Live Adapter & Bridge

| Package / QA Receipt | Commit (Parent) | Verdict & Seal Summary | Evidence Directory (`evidence/...`) |
|---|---|---|---|
| **Pack B `PKG-HARDEN-R1-INFRA` + `P1-R1` Integration** | `41cd86e -> cdebdff` (`3610f5f`) | **`REPRODUCED_OFFLINE` at `cdebdff`** (Astra `P1-R1/infra.patch` integrated byte-for-byte: `261/261` `tests/infra20/`, `9/9` S2 focused, `72/72` stdlib AST clean, `5/5` frozen Core, heartbeat `100755`; clean-cache upgrade, `T1-T6`, VPS & `J4` pending) | `PKG-HARDEN-R1-20261224/`, `QA-STAGE-CLOSEOUT-ASTRA-20261225/P1-R1/` |
| **`FOUND-I` + `E-BRIDGE M2` & Sol WEB QA** | `9428371 -> 7f58737 -> 3610f5f` | `E-BRIDGE M2 PARTIAL_PASS` (`7/7` Stage B probes, `123/123` focused), `FOUND-I` `HOLD` (closed in `41cd86e -> cdebdff`); `3/3` QA seals (`c5679a95...`) | `PKG-EBRIDGE-M2-20261224/`, `QA-INFRA20-FOUND-I-EBRIDGE-SOL-20261224/` |
| **`P1-B` Stage B Live Adapter & Neon QA** | `37f363c` (`25745ef`) | **`ACCEPT_WITH_ADVISORIES` offline / `J4_HOLD`** (`2/2` + `3/3` QA seals `9ca6d7ef...`; `283/283` tests; `P1-STAGEB-01..04` closed in `3610f5f`) | `PKG-INFRA20-STAGE-B-ADAPTER-20261221/`, `QA-INFRA20-STAGE-B-ADAPTER-NEON-20261224/` |
| **Stage A Converged Runtime + Android APK** | `e60f7f3 -> 967fb69` | `WORKER_DELIVERED` offline (`3/3` seals, `143/143` Python, `52/52` Terminal, `Firebase=0/GMS=0`); includes `P0-C` (`8d2b7a8`) & `P1-A` (`45e416e`) | `PKG-INFRA20-STAGE-A-CONVERGED-APK-20261221/`, `PKG-INFRA20-ANDROID-PUSH-R3-20261221/`, `PKG-INFRA20-VPS-DEPLOY-20261221/` |
| **`INFRA-1`, `INFRA-2`, Gate `J1` Kernel** | `7176a3a`, `839756c`/`d81c292`, `0dab1f0` | **`ACCEPT_WITH_ADVISORIES` / `ACCEPT_LIFT_HOLD`** (`Gate J1 UNLOCKED` on `0dab1f0`, `56/56` tests, `12/12` faults; `INFRA-2` R3 Astra QA `72/72` tests) | `QA-INFRA20-S1-SOL-20261218/`, `QA-INFRA20-S2-ASTRA-R3-20261218/`, `QA-R22-V21-A1-ASTRA-R3-20261218/` |
| **Neon Windows Bridge V4.1.0** | Local Bridge | `43 PASS / 0 FAIL / 1 BLOCKED` (`A44` cold boot deferred); report `d75e4ae3...` | `PKG-BRIDGE-V41-FULL-EXECUTION/` |
| **Archived R2.2 S3 One-Shot Reveal** | `3a89dea` | **`DEFER`** (Sol audit + `3/3` replay verified; `CASH` incumbent) | `PKG-R22-S3-HOLDOUT-REVEAL-20261221/`, `QA-R22-S3-ADJUDICATION-SOL-20261221/` |

---

## 6. Invariants & Immutable Trial Accounting

`HOLDOUT=LOCKED (>= 2026-05-01 UTC)` · `B2=FROZEN` · `S9=DEFAULT_OFF` · `F2-B=CLOSED` · `TRADE_MODE=DISABLED` · `TRADE_API_KEY=NOT_CONFIGURED` · `RESEARCH_REGISTRY=v0.3.12 (OPPORTUNITY_ONLY, 0 qualified Direction engines)` · `M_global=34` · `M_2.0=1` · R2.1 WP4 `seq 2-313` (`m_delta=0`, `K=0`) · `M_v21=16/18` (`4+6+2+4`) · `ABC=137` (`136` unique IDs).
