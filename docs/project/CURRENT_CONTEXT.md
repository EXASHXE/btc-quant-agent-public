# QUANT — Current Context

**Snapshot · 2026-12-25 (UTC+08).** **`CASH` remains incumbent** (Registry `v0.3.12` `OPPORTUNITY_ONLY`, `0` qualified Direction engines). **Consolidated Astra Stage QA (`QA-STAGE-CLOSEOUT-ASTRA-20261225`) + `P1-R1` supplement completed:** Pack A (`15c1134`) + Sweep R2 ruled `ACCEPT_WITH_ADVISORIES`; all `3/3` initial P1 blockers (`BREADTH`, `RANK`, `S2_UPGRADE`) closed offline in `P1-R1` (`25/25` seals), with `6` non-blocking P2 items open. **Track 1:** only **`SP2_DEFENSIVE_RB5_R1B_3M`** (primary `$5k`) and **`SP2_BALANCED_RB5_R1B_3M`** (secondary `$5k`) are admitted for isolated `J3` export preparation (`SP2_ALPHA_SC4_R1B_3M` `HOLD`; `0` single-strategy slot replacements). **Track 2:** `P1-R1/infra.patch` (`S2_UPGRADE`) is integrated byte-for-byte at **`cdebdff`** (`261/261` `tests/infra20/` `REPRODUCED_OFFLINE`, `72/72` pure-stdlib AST `0` violations); clean-cache upgrade rehearsal, physical Android 15 `T1-T6`, VPS deploy, and `Gate J4` remain pending. See [ACTIVE_QUEUE](ACTIVE_QUEUE.md) and [PROJECT_STATE](PROJECT_STATE.md).

## Active pins (7 live surfaces)

| Surface | Branch / Release | Exact Pin | State |
|---|---|---|---|
| **Engineering Core** | `main` & `origin/main` | `5d9a564` | 4-package Core Base (`AGENTS.md` doc-only over `5488078`); `5/5` frozen B2/clock files intact |
| **Installed Legacy Runtime** | `v1.3.0-runtime-f0e8e9e` | `f0e8e9e` | 9 SQLite stores; frozen fallback until physical Android `T1-T6` passes |
| **Offline Research (`Studio V1` -> Global V1)** | `feat/global-revalidation-v1-20261225` | `e252960` | Inherits `13f170f -> adb1c4c -> 15c1134 -> ab5f82c`; `8/8` root seals + Astra `P1-R1` (`25/25` seals; `global.patch` held in `P1-R1` to preserve sealed package) |
| **Wave 2 Legacy Retirement** | `t3/71eaf67c` | `de4b512` | Separate cleanup lineage (`95949bf` + `adb1c4c`, `122/122` tests, `INC-HERMES` closed) |
| **Infra 2.0 Stage A Converged + APK** | `feat/infra20-runtime-converged-20261221` | `967fb69` | Converged over `e60f7f3` (`143/143` Python, `52/52` Terminal, `Firebase=0/GMS=0`); physical `T1-T6` & VPS deploy pending |
| **Infra 2.0 Hardened Runtime + Stage B (`P1-B` + `S2_UPGRADE`)** | `t3/7f925b71` | `cdebdff` | Over `41cd86e -> 3610f5f -> 37f363c`; `REPRODUCED_OFFLINE` `261/261` `tests/infra20/`, `9/9` S2 focused, `72/72` stdlib AST clean, `5/5` frozen Core, heartbeat `100755`, `0` OOM; `Gate J4` held |
| **Historical Research Base** | `research/foundation` | `254da442` | Superseded for new research by `quant_research.studio` |

Default universe: `BTCUSDT`, `ETHUSDT`, `SOLUSDT` (24-symbol DEV universe available in `Studio V1`; `HYPEUSDT`, `LINKUSDT` opt-in). Active DEV window: `[2021-12-01, 2026-04-01)` UTC (April 2026 mixed-wall pre-open denied).

## Dual-track state

- **Track 1 — Offline Strategy Research ([STEP42_POST_R1_RESEARCH_PLAN](STEP42_POST_R1_RESEARCH_PLAN.md)):**
  - **Platform & Unified Data:** `quant_research.studio` (`spawn + mmap` `workers=4-6` under R5 `flock`, `3.64x` L3 speedup, `0`-diff) pinned to repaired `dev_file_manifest_r1b_repaired.json` (`39341799...`, 56 partitions / 7,654 bars) + `studio_ref_panel_v2` (`e6f3fe16...`, 861,611 rows) + `exogenous_s2_v1`. S4 unstructured news remains strictly future advisory-only.
  - **Global Revalidation V1 & Astra QA (`QA-STAGE-CLOSEOUT-ASTRA-20261225` + `P1-R1`):** Reconciled `123/123` historical identities (`52` confirmed valid, `4` rescued, `6` degraded, `36` invalid [100% reconciled], `23` negative provenance, `2` deferred), `299` Exact-5m jobs (`226` valid, `0` errors), and `54/54` fixed controls. `P1-R1` closed `BREADTH` (`9/9` adversarial rejects, `83/83` fresh 3B exact) and `RANK` (`16/16` pooled 992d summaries, `11` Sharpes corrected, `9/54` ranks moved, `123/123` dispositions unchanged; `0` slot replacements — min max-corr `0.7706 > 0.60`).
  - **Admitted DEV Finalists (isolated `$5k J3` preparation only — zero export/promotion yet):**
    - **`SP2_DEFENSIVE_RB5_R1B_3M` (primary `$5k`):** `+154.35%` net, Sharpe `1.987` (`+0.192` vs ES), PeakDD `6.03%`, `RECENT` `1.451` vs `1.389`.
    - **`SP2_BALANCED_RB5_R1B_3M` (secondary `$5k`):** `+227.17%` net (`+18.81pp` vs ES), Sharpe `1.858`, PeakDD `9.22%` (`RECENT` `1.318` vs ES `1.355`; ES preferred at `$500`).
    - **`SP2_ALPHA_SC4_R1B_3M`: `HOLD`** (`RECENT` `1.072`, DD `23.51%`, `$500` degrades). Six P2 items remain open (`G1_EPS`, `FUNDING`, `BTC_SHARE`, `CLOCK`, `FEES`, `SUMMARY`).
- **Track 2 — Trading Infrastructure ([INFRA20_CONTRACTS](../architecture/INFRA20_CONTRACTS.md)):**
  - **Converged Offline Codebase (`cdebdff`):** Unifies pure-stdlib `quant_core` (`execution_kernel @ 0dab1f0`, `StrategyPluginV2`, `L4 Shadow`), `FOUND-I` venue rules & S2 feed, `E-BRIDGE M2` (`P1-B` live adapter remediations + bounded 7d `USER_TRADES` pagination), and `P1-R1` `S2_UPGRADE` per-observation `fetched_ms` guard (drops legacy cache points lacking fetch provenance until verified post-close refresh). Directly verified `261/261` `tests/infra20/` (`45.79s`, `0` OOM, `0` non-loopback), `72/72` pure-stdlib AST clean, `5/5` frozen Core intact.
  - **Pending Hardware & Live Gates:** Clean-cache upgrade rehearsal, physical Android 15 `T1-T6` on real `ntfy` (legacy `quant-s6-radar`/`hermes` fallback remains active until pass; zero further Feishu/Hermes work), VPS deploy behind private Tailscale Serve, real venue-wire/testnet qualification, and Owner-gated `Gate J4`.
  - **Neon Windows Bridge V4.1.0:** Delivered (`43/44` PASS, `0` FAIL); cold WSL boot `A44` deferred to protect active sessions.

## Closed lineage, immutable counters & hard boundaries

- **Closed campaigns (do not re-run):** R1.0 (`M_global=34`), R2.0 (`M_2.0=1`), R2.1 WP4 (`K=0`), R2.2 one-shot S3 Holdout (`3a89dea`, `DEFER`: `P -32.496%`, `Joint -32.274%`, `0/5` gates), Step 4 (`ZERO_SURVIVORS_CASH_INCUMBENT`), PACK-2 R1 (`cd054b7`, Astra `FAIL`), Swarm R2-B (`0/4`).
- **Immutable counters:** `M_global=34` · `M_2.0=1` · R2.1 `seq 2-313` · `M_v21=16/18` · `ABC=137` · Registry `v0.3.12` (`OPPORTUNITY_ONLY`, `0` qualified Direction engines).
- **Four hard boundaries ([AGENTS](../../AGENTS.md)):** (1) Sealed Holdout `>= 2026-05-01 UTC` & Registry promotion locked; (2) `TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`, no live orders/providers/production service changes; (3) private credentials & Layer 2 reads default-locked; (4) no `git push` or external publication without explicit Owner confirmation.
