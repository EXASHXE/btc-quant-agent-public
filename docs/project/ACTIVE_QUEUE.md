# QUANT — Active Queue

**As of:** 2026-12-12 (UTC+08), post-R5/9-domain cutover (`f0e8e9e`), finalized Research 2.0 Charter, and accepted Option B research slimming (`research/foundation` locally fast-forwarded to `ceb4b9d`). This is the sole live task queue. An entry is not execution authorization.

## P0 — Production Runtime & Operational Follow-Through

| Lane | Current state | Next valid action |
|---|---|---|
| R5 Core Minimization + 9-Domain Consolidation (`f0e8e9e`) | Landed on `main` & `origin/main` (`f0e8e9e`); installed production runtime at `v1.3.0-runtime-f0e8e9e` with 9 active domain SQLite stores and 16 retired files archived (`archive/data-consolidation-20261211T111406Z`). | Verify natural Radar cadence, transport stability, real-card callbacks and four-hour summary `PROVIDER_ACK`. Keep rollback assets; independently verify all-backup preflight and hosted CI before closing R5/consolidation QA. |
| C03 CI & Rollback Hygiene (`PKG-V15-C03-CI-ROLLBACK-HYGIENE`) | R3 Worker handoff sealed; `HOLD`. Ruff and 13 consolidation tests passed, but the full offline suite reported 72 failures. Candidate still at `f0e8e9e` with seven staged paths and no commit. | Compare failures with the same harness on the baseline, check wheel fixture availability, then obtain independent QA before commit or release. Hosted CI and production rollback remain unverified. |
| V6.11 Deterministic UI & AI Cost Containment | Deterministic UI `OWNER_ACCEPTED_LIVE` (frozen UI `e7df491`); V3 background advisory and legacy Radar event advisory off; manual V3 entry retained; automatic original-card PATCH off. | Preserve frozen UI and cost-containment switches; verify routine delivery ACK on `v1.3.0-runtime-f0e8e9e`. |
| AI Advisory V3 `B02 / OPS-01` & `G-H5` | NB-03 Sandbox click + verified AI + same-card PATCH ACK accepted in scoped Neon QA (`PARTIAL_ACCEPTANCE`); production automatic pre-click original-card writeback and live idempotency remain disabled/unverified. | Carry native production Manifest generation/consumption, verified automatic original-card writeback, and live idempotency into a separately authorized qualification pass. |

## P1 — Strategy Research 2.0 Pre-Phase-0 & Phase 0 Gate

| Lane | Current state | Next valid action |
|---|---|---|
| Research 2.0 Charter (`CHARTER-QUANT-RESEARCH-2.0-FINAL`) | `FINALIZED_FOR_ARCHIVE` in [STRATEGY_RESEARCH_2_0_CHARTER](STRATEGY_RESEARCH_2_0_CHARTER.md), including 65-feature production Feature Parity A/B1/B2/C pre-audit and verified live tick/lot specs. | Use as authoritative baseline for Research 2.0 master planning and Phase 0 design; no trial or Holdout grant implied. |
| Option B Research Slimming (`PKG-R20-PRE0-SLIM-RESEARCH`) | **`ACCEPTED_OFFLINE` & locally fast-forwarded (`research/foundation` at `ceb4b9d`).** Neon WEB (`QA-NEON-R20-PRE0-SLIM-RESEARCH-20261212-R2`) verified `10/10` checks (`82/82` reproduced offline tests, Ruff `0.17.0` clean, `5/5` frozen B2 and `5/5` `ExitContract` hashes intact, `ml_data/` byte-identical, `40` Python source files / `17,558` LOC). Owner-authorized `--ff-only` updated local `research/foundation` (`2c370ae -> ceb4b9d`) and removed 5 obsolete worktrees; `main` (`f0e8e9e`) and `archive/research-1.0-v1.5-final` (`2c370ae`) unchanged. | Closed within offline scope. Use slimmed `research/foundation @ ceb4b9d` as the Research 2.0 code baseline (keep `QA-A01` exclusive-end `2026-04-30 23:55Z` bar boundary note in mind for downstream `v2/feed.py`). |
| Research 2.0 Pre-Blueprint Prep (`P-01 / P-02 / P-03`) | Sealed `P-01` blind feature audit and `P-02` pure synthetic engine benchmark delivered on `ceb4b9d`; checksums verified. Neither qualifies a strategy or consumes a trial. `P-03` consolidated briefing delivery not verified. | Review the two reports and carry their limitations into the proposed briefing. No Phase 0 dispatch, empirical trial, or Holdout access implied. |
| Research 2.0 Master Blueprint (GPT-6.3 Astra — Proposed) | Pending GPT-6.3 Astra release. Six high-leverage design domains scoped (Track A/B statistical constants & Cluster-L2WO, F1–F6 orthogonal prototypes, unified 1R & exit checkpoint contract, ML-04..06 anti-overfitting protocol, `v2/runner.py` engine convergence, Phase 4 Holdout & Feature Parity alignment). | Feed finalized Charter + Feature Parity pre-audit + slimmed `17.6k` LOC research tree (`ceb4b9d`) + `P-01/P-02` findings to GPT-6.3 Astra for master blueprint; perform opposite-family review before Phase 0 dispatch. |
| Phase 0 (`PKG-R20-PHASE0-V2-ADAPTER` — Proposed) | Not dispatched. Option B slimming prerequisite is closed (`ceb4b9d`); awaits master blueprint convergence. | Implement thin `quant_research/v2/` adapter (`contracts`, dual-source `feed`, unified `runner`, `metrics`, `ml_lab`, JSONL `ledger`) and pass 100% synthetic parity matrix (`0` real strategy trials). |

## P2 — Separately Gated Research & Deferred Promotion

| Lane | Current state | Next valid action |
|---|---|---|
| Phase 1–4 Research 2.0 Pipeline (`F1–F6`, `L2 LINK`, `ML-04..06`, `L3 Holdout`, `L4 Shadow`) | `PROPOSED_PLANNING_ID` only. `L2` outcome-bearing validation has not run; `L3 (>= 2026-05-01 UTC)` remains sealed. | Unlock strictly stage-by-stage after Phase 0 synthetic acceptance and separate Owner grants. |
| Prospective Stage 2B Shadow (`CROWDING_EXHAUSTION_SWING_REV_V1`) | Trial #31 limited price-only `L2_PASS`; `S1-R2` (`01d2cd2b`) `ACCEPTED_OFFLINE` with 2 P2 caveats deferred. Remains `DEFAULT_OFF`. | Optional separate Owner grant for 30–60d forward `SHADOW_ONLY` observation; no automatic activation. |
| Trial #34 Provenance Note & R4 Opportunistic Cleanups | Non-blocking hygiene items: (1) append-only provenance note on Trial #34 exit-identity metadata mismatch (no rerun), (2) clean stale doc refs in `infrastructure/s6-radar/RUNBOOK.md` and `infrastructure/feishu-relay/README.md`, (3) verify Hermes skill copy `3.0.1` alignment before manual V3 review. | Address opportunistically during related work; do not spawn unnecessary standalone microtasks. |

## Closed Historical Record (Research 1.0 — Archived Read-Only)

- Research 1.0 codebase archived at Git tag `archive/research-1.0-v1.5-final` (`2c370ae`); legacy 1.0 ledgers preserved read-only (`M_global=34`, `DSR_INCREMENT=+15` vs `M=19`).
- Closed negative empirical trials (no retuning/reruns): Trial #30 (`FLOW_VOL_TREND_V1`), Trial #32 (`S02-V2-ATR-FLOOR` Option B), Trial #33 (`ML-02B`), Trial #34 (`ML-03C`).
- Completed data foundation (`DATA-01..DATA-04 R2` `fc1db68`, Sol `ACCEPTED_OFFLINE`): reused directly as Research 2.0's shared L1/L2 input (`1,119` partitions, `2,815,152` rows, `65` features).
- Completed infrastructure milestones: V6.11 live UI (`OWNER_ACCEPTED_LIVE`), `RADAR-PERF-01` (`07fdf0f`), Hermes Olympus cutover (`G-H3/G-H4`), Global Refactoring R3/R4/R5, and 23-to-9 runtime SQLite consolidation (`f0e8e9e`).

## Queue discipline

No duplicate dispatch. No automatic follow-on work, empirical trial, Stage 2B activation, Holdout access, production release, or deployment. Name one accountable Controller, exact executor/account, independent reviewer, baseline, write set, resource class, tests, evidence, and stop conditions in every task contract. Apply R4.3/R5 routing and opposite-family QA. A Worker delivery is not QA acceptance.
