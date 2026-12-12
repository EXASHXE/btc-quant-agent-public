# QUANT — Active Queue

**As of:** 2026-12-12 (UTC+08), post-R5/9-domain cutover (`f0e8e9e`), finalized Research 2.0 Charter, and Research 2.0 Wave 2 closure / Wave 3 Stage 1 acceptance (local `research/foundation` at `5d04732`). This is the sole live task queue. An entry is not execution authorization.

## P0 — Production Runtime & Operational Follow-Through

| Lane | Current state | Next valid action |
|---|---|---|
| R5 Core Minimization + 9-Domain Consolidation (`f0e8e9e`) | Landed at `f0e8e9e` (ancestor of current `main` and `origin/main` at `5488078`); installed production runtime at `v1.3.0-runtime-f0e8e9e` with 9 active domain SQLite stores and 16 retired files archived (`archive/data-consolidation-20261211T111406Z`). | Verify natural Radar cadence, transport stability, real-card callbacks and four-hour summary `PROVIDER_ACK`. Keep rollback assets; independently verify all-backup preflight and hosted CI before closing R5/consolidation QA. |
| C03 CI & Rollback Hygiene (`PKG-V15-C03-CI-ROLLBACK-HYGIENE`) | `5488078` fast-forwarded to local and GitHub `main`. Both Worker offline install suites reported 1,416 passed and 2 skipped. | Confirm exact-head independent receipt and hosted CI status; no live deployment or rollback acceptance verified. |
| V6.11 Deterministic UI & AI Cost Containment | Deterministic UI `OWNER_ACCEPTED_LIVE` (frozen UI `e7df491`); V3 background advisory and legacy Radar event advisory off; manual V3 entry retained; automatic original-card PATCH off. | Preserve frozen UI and cost-containment switches; verify routine delivery ACK on `v1.3.0-runtime-f0e8e9e`. |
| AI Advisory V3 `B02 / OPS-01` & `G-H5` | NB-03 Sandbox click + verified AI + same-card PATCH ACK accepted in scoped Neon QA (`PARTIAL_ACCEPTANCE`); production automatic pre-click original-card writeback and live idempotency remain disabled/unverified. | Carry native production Manifest generation/consumption, verified automatic original-card writeback, and live idempotency into a separately authorized qualification pass. |

## P1 — Infrastructure 2.0

| Lane | Current state | Next valid action |
|---|---|---|
| Gate G0 | Owner-approved [INFRA20_CONTRACTS](../architecture/INFRA20_CONTRACTS.md). | WP-0 design gate closed; keep implementation and cutover approvals separate. |
| Phase I-1 API/SSE/ntfy (`PKG-INFRA20-P1-API-PUSH`) | Direct WEB Worker delivered local candidate `b241a22` on `5488078`; handoff reports 40 offline tests passed. No T3 execution or production deployment. | Independent Neon QA, including preview contract compatibility and notification evidence. Keep provider ACK distinct from device receipt and human action. |
| Phase I-1 Web Terminal (WP-2) | Direct WEB Worker delivered preview-only `88520e3`; 21 offline tests and 8 desktop/mobile browser checks passed. | Neon exact-head QA and separately authorized WP-1 integration. Verify durable evidence handoff and real account data coverage; fixture P&L is not account evidence. |
| AI, simulation, StrategyPluginV2 and Android cutover | WP-3 through WP-6 remain planned at this checkpoint. | Follow each package's prerequisites and exact task approval. Retain the legacy bridge until device qualification and Owner-approved cutover. |

## P1 — Strategy Research 2.0 Pre-Phase-0 & Phase 0 Gate

| Lane | Current state | Next valid action |
|---|---|---|
| Research 2.0 Charter (`CHARTER-QUANT-RESEARCH-2.0-FINAL`) | `FINALIZED_FOR_ARCHIVE` in [STRATEGY_RESEARCH_2_0_CHARTER](STRATEGY_RESEARCH_2_0_CHARTER.md), including 65-feature production Feature Parity A/B1/B2/C pre-audit and verified live tick/lot specs. | Use as authoritative baseline for Research 2.0 master planning and Phase 0 design; no trial or Holdout grant implied. |
| Option B Research Slimming (`PKG-R20-PRE0-SLIM-RESEARCH`) | **`ACCEPTED_OFFLINE` & historically fast-forwarded to `ceb4b9d`.** Neon WEB (`QA-NEON-R20-PRE0-SLIM-RESEARCH-20261212-R2`) verified `10/10` checks (`82/82` reproduced offline tests, Ruff `0.17.0` clean, `5/5` frozen B2 and `5/5` `ExitContract` hashes intact, `ml_data/` byte-identical, `40` Python source files / `17,558` LOC). Owner-authorized `--ff-only` updated local `research/foundation` (`2c370ae -> ceb4b9d`) and removed 5 obsolete worktrees; `main` (`f0e8e9e`) and `archive/research-1.0-v1.5-final` (`2c370ae`) unchanged. | Closed within offline scope. Use `ceb4b9d` as the pre-Phase-0 comparison baseline (keep `QA-A01` exclusive-end `2026-04-30 23:55Z` bar boundary note in mind for downstream `v2/feed.py`). |
| Research 2.0 Pre-Blueprint Prep (`P-01 / P-02 / P-03`) | P-01 blind feature audit, P-02 synthetic engine benchmark, and P-03 consolidated briefing (`BRIEFING-QUANT-R20-ASTRA63-V1`) delivered and checksums verified. | Use the briefing as planning input for A-00; this does not dispatch Phase 0, grant Holdout access, or qualify a strategy. |
| Research 2.0 Master Blueprint (`A-00`) | **`OWNER_LOCKED_BASELINE` (`BLUEPRINT-QUANT-R20-V1.3-FULL`).** Single controlling full technical blueprint in [STRATEGY_RESEARCH_2_0_BLUEPRINT](STRATEGY_RESEARCH_2_0_BLUEPRINT.md), consolidating Astra V1.1, approved V1.2 amendments (`NB-01..06`, `ADV-01`), `DRIFT-01..48` reconciliations, `T0–T8` packages, and `X1 -> X2 -> X5 -> X3 -> X4` direction; independently accepted by Neon (`QA-NEON-R20-BLUEPRINT-V1-3-FULL-20261212-R1`). Superseded V1.0, V1.1, and V1.2 originals archived under `docs/archive/legacy/project/`. | Design all downstream `T0–T8` tasks directly from this single blueprint (without merging archived versions); grants no trials, Holdout access, or live trading. |
| Phase 0 (`PKG-R20-PHASE0-V2-ADAPTER` + `DRIFT-07/09` + Tick Fix) | **`ACCEPTED_OFFLINE` & locally fast-forwarded to `research/foundation` (`5d04732`).** Neon independently accepted `64f907d` (`QA-NEON-R20-PHASE0-DRIFT07-09-PATCH-20261212-R1`, Sol concurred) and `5d04732` (`QA-NEON-R20-PHASE0-TICK-GEOMETRY-FIX-20261212-R1`, `53/131` reproduced). | Closed within offline scope; serves as the unified Phase 0 baseline for Wave 3+. |
| Wave 2A `PKG-R20-W2-T1-F1-F6-L1` (`STAGE2-STUDY-R2`) | **`ACCEPTED_OFFLINE`** at `aab02df` (`QA-NEON-R20-W2-T1-STAGE2-R2-20261212-R1`, `136/214` reproduced, `10/10` seals, `37` ledger rows, `K_explore=36`, `M_2.0=0`). `4/36` Track A survivors (all `F5`), **`F5_B_96H`** sole prospective L2 nominee (`+0.1131R/trade`, `DSR=0.4438`), `0/32` Track B survivors. | L1 discovery closed (no retuning). Advance `F5_B_96H` only through separately authorized `T3` L2 verification. |
| Wave 2B `PKG-R20-W2-T2-X1-CONTINUOUS-L1` (+ Multi-Calendar Addendum) | **`ACCEPTED_OFFLINE`** (`1e69284` + `f469445`, `QA-NEON-R20-W2-T2-MULTICALENDAR-ADDENDUM-20261212-R1`, Sol concurred, `46/124` reproduced, `5/5`+`4/4` seals). Exploratory `X1-T2-12V` only (`M_2.0=0`); archived on original `1e69284` lineage (no blind rebase onto `64f907d`). | Retain as exploratory benchmark; any exact §11.1 or continuous L2 study requires separate prospective registration. |
| Wave 3A `PKG-R20-W3-T3-F5-L2-PREP` (Stage 1 Freeze & Blind Audit) | **`ACCEPTED_OFFLINE`** at `9300f5f` (`QA-NEON-R20-W3-T3-F5-L2-PREP-20261212-R1`, `149/227` reproduced, `4/4` seals, `0` LINK outcomes, `M_2.0=0`). Blind audit verified `539` pre-occupancy signals / `306` 48H clusters; 5 intraday `mark_klines` gaps on `2023-11-10` confirmed non-blocking. | **Ready for Owner single-use grant** to execute `l2_study.py verify` on frozen `9300f5f` (`M_2.0: 0 -> 1`, `--blind-audit-sha256 1182e41e...`). |
| Wave 3C `PKG-R20-W3-T4-DATA05-X2-PREP` (Stage 1 Offline Prep) | **`ACCEPTED_OFFLINE`** at `94e8217` (`QA-NEON-R20-W3-T4-DATA05-X2-PREP-20261212-R1`, `64/142` reproduced, `4/4` seals, `0` live network, `M_2.0=0`). Offline PIT universe, `X2-A/B/C` signals, portfolio evaluator, and 50-slot `DATA-05` plan verified. | **Conditional Go:** Owner grant for Step 2A lightweight Layer 1 historical roster/delisting discovery and validation-split freeze before bulk download. |

## P2 — Separately Gated Research & Deferred Promotion

| Lane | Current state | Next valid action |
|---|---|---|
| Wave 3B / Wave 4 Expansion (`T3` L2 Verify, `T4` `DATA-05` + `X2`, `T5` `ML-04/05` + `X3`, `T6` `ML-06` + `X4/X5`, `T7` `L3` Holdout, `T8` Parity & `L4` Shadow) | Planned under locked [STRATEGY_RESEARCH_2_0_BLUEPRINT](STRATEGY_RESEARCH_2_0_BLUEPRINT.md) (`X1 -> X2 -> X5 -> X3 -> X4`). `L2` outcome-bearing verification has not run (`M_2.0=0`); `L3 (>= 2026-05-01 UTC)` remains sealed. | Advance strictly gate-by-gate under separate Owner grants: `T3` Stage 2 single-use L2 (`F5_B_96H`) -> conditional `T5` (`ML-04/05` + `X3`) in parallel with `T4` (`DATA-05` roster -> download -> `X2` L1/val) -> `T6` portfolio/X5 -> `T7` single-use `L3` -> `T8` Parity & `L4` Shadow. |
| Prospective Stage 2B Shadow (`CROWDING_EXHAUSTION_SWING_REV_V1`) | Trial #31 limited price-only `L2_PASS`; `S1-R2` (`01d2cd2b`) `ACCEPTED_OFFLINE` with 2 P2 caveats deferred. Remains `DEFAULT_OFF`. | Optional separate Owner grant for 30–60d forward `SHADOW_ONLY` observation; no automatic activation. |
| Trial #34 Provenance Note & R4 Opportunistic Cleanups | Non-blocking hygiene items: (1) append-only provenance note on Trial #34 exit-identity metadata mismatch (no rerun), (2) clean stale doc refs in `infrastructure/s6-radar/RUNBOOK.md` and `infrastructure/feishu-relay/README.md`, (3) verify Hermes skill copy `3.0.1` alignment before manual V3 review. | Address opportunistically during related work; do not spawn unnecessary standalone microtasks. |

## Closed Historical Record (Research 1.0 — Archived Read-Only)

- Research 1.0 codebase archived at Git tag `archive/research-1.0-v1.5-final` (`2c370ae`); legacy 1.0 ledgers preserved read-only (`M_global=34`, `DSR_INCREMENT=+15` vs `M=19`).
- Closed negative empirical trials (no retuning/reruns): Trial #30 (`FLOW_VOL_TREND_V1`), Trial #32 (`S02-V2-ATR-FLOOR` Option B), Trial #33 (`ML-02B`), Trial #34 (`ML-03C`).
- Completed data foundation (`DATA-01..DATA-04 R2` `fc1db68`, Sol `ACCEPTED_OFFLINE`): reused directly as Research 2.0's shared L1/L2 input (`1,119` partitions, `2,815,152` rows, `65` features).
- Completed infrastructure milestones: V6.11 live UI (`OWNER_ACCEPTED_LIVE`), `RADAR-PERF-01` (`07fdf0f`), Hermes Olympus cutover (`G-H3/G-H4`), Global Refactoring R3/R4/R5, and 23-to-9 runtime SQLite consolidation (`f0e8e9e`).

## Queue discipline

No duplicate dispatch. No automatic follow-on work, empirical trial, Stage 2B activation, Holdout access, production release, or deployment. Name one accountable Controller, exact executor/account, independent reviewer, baseline, write set, resource class, tests, evidence, and stop conditions in every task contract. Apply R4.3/R5 routing and opposite-family QA. A Worker delivery is not QA acceptance.
