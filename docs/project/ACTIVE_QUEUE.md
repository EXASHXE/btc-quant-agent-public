# QUANT — Active Queue

**As of 2026-12-16 (UTC+08).** Sole live queue. H3-DEV completed negative. S2 V1.4 (with Astra's 4H/12H/24H/48H 9-action patch) has launched three parallel offline DEV tracks (`PKG-R22-S2-H6`, `PKG-R22-S2-H3-DIAG-H5B`, `PKG-R22-S2-MECH-SCREENS`) on local base `feat/r22-s2-v14-base` (`904ca89`). Existing infrastructure work is unchanged.

## P0 — Production Runtime & Operational Follow-Through

| Lane | Current state | Next valid action |
|---|---|---|
| R5 Core Minimization + 9-Domain Consolidation (`f0e8e9e`) | Landed at `f0e8e9e` (ancestor of current `main` and `origin/main` at `5488078`); installed production runtime at `v1.3.0-runtime-f0e8e9e` with 9 active domain SQLite stores and 16 retired files archived (`archive/data-consolidation-20261211T111406Z`). | Verify natural Radar cadence, transport stability, real-card callbacks and four-hour summary `PROVIDER_ACK`. Keep rollback assets; verify all-backup preflight and hosted CI before closing R5/consolidation QA. |
| C03 CI & Rollback Hygiene (`PKG-V15-C03-CI-ROLLBACK-HYGIENE`) | `5488078` fast-forwarded to local and GitHub `main`. Both Worker offline install suites reported 1,416 passed and 2 skipped. | Confirm hosted CI status; no live deployment or rollback acceptance verified. |
| V6.11 Deterministic UI & AI Cost Containment | Deterministic UI `OWNER_ACCEPTED_LIVE` (frozen UI `e7df491`); V3 background advisory and legacy Radar event advisory off; manual V3 entry retained; automatic original-card PATCH off. | Preserve frozen UI and cost-containment switches; verify routine delivery ACK on `v1.3.0-runtime-f0e8e9e`. |
| AI Advisory V3 `B02 / OPS-01` & `G-H5` | NB-03 Sandbox click + verified AI + same-card PATCH ACK accepted in scoped Neon QA (`PARTIAL_ACCEPTANCE`); production automatic pre-click original-card writeback and live idempotency remain disabled/unverified. | Carry native production Manifest generation/consumption, verified automatic original-card writeback, and live idempotency into a future production qualification pass (explicit Owner approval required for live activation). |

## P1 — Infrastructure 2.0

| Lane | Current state | Next valid action |
|---|---|---|
| Gate G0 | Owner-approved [INFRA20_CONTRACTS](../architecture/INFRA20_CONTRACTS.md). | WP-0 design gate closed; keep live cutover explicitly Owner-approved. |
| Phase I-1 API/SSE/ntfy (`PKG-INFRA20-P1-API-PUSH`) | Direct WEB Worker delivered local candidate `b241a22` on `5488078`; handoff reports 40 offline tests passed. No production deployment. | Verify preview contract compatibility and notification evidence; keep provider ACK distinct from device receipt and human action. |
| Phase I-1 Web Terminal (WP-2) | Direct WEB Worker delivered preview-only `88520e3`; 21 offline tests and 8 desktop/mobile browser checks passed. | Integrate with WP-1 offline and verify real-account data coverage; fixture P&L is not account evidence. |
| Terminal design exploration (UI Lab) | Owner broadly liked the mobile preview and requested closer relic texture, themed tap feedback and darker variants. Direct WEB reports an updated offline mobile fixture. | Verify physical Android feedback and final visuals. Keep third-party texture local pending redistribution rights; no WP-2 cutover yet. |
| AI, simulation, StrategyPluginV2 and Android cutover | WP-3 through WP-6 remain planned at this checkpoint. | Implement offline per roadmap; retain legacy Feishu/Hermes bridge until physical device qualification and Owner-approved cutover. |

## P1 — Strategy Research 2.2 V1.4

[V1.2 scientific charter](STRATEGY_RESEARCH_2_2_BLUEPRINT.md) · [V1.4 work plan](S2_HYBRID_ML_PLAN.md) · [H3 audit](PROJECT_STATE.md#h3-dev-evidence-and-v14-audit)

| Priority and track | Status | Next useful result |
|---|---|---|
| Closed · `PKG-R22-S2-H3-DEV` | Negative DEV at `653894c`. All 128 trading configurations lost, 32 stayed flat. No nomination. | Preserve the outputs. Keep retry provenance, runner custody and ledger notes off the discovery critical path. |
| P0 primary · `PKG-R22-S2-H6` | `IN_PROGRESS` (Codex Astra High; `feat/r22-s2-h6-native-ml-20261216` on `904ca89`) | 4h UTC 9-action (`FLAT` + long/short x 4H/12H/24H/48H) shared-48H-path Native ML on ETH, BTC and SOL independently; head-to-head vs `CASH`, time-block `ACTIVITY_MATCHED`, best fixed horizon, 5-action (4H/12H) and simple peers, plus `dV_{24->48}` and H5-A ablation. |
| P0 parallel · `PKG-R22-S2-H3-DIAG-H5B` | `IN_PROGRESS` (AGY-A Neon High; `feat/r22-s2-h3-diag-h5b-20261216` on `904ca89`) | Single reference reconstruction of `653894c` reconciling 21 selections to 19 fills; AUD-P0-01 gate/utility ablation, AUD-P0-02 rank/shrinkage audit and H5-A (17 features, `837cba6`) ablation -> RETIRE or RETAIN verdict. |
| P1 parallel · `PKG-R22-S2-MECH-SCREENS` | `IN_PROGRESS` (AGY-A Neon xHigh; `feat/r22-s2-mech-screens-20261216` on `904ca89`) | 4h UTC x 4H/12H/24H/48H paired screens for compression breakout, extreme rejection and basis/released-funding dislocation on ETH, BTC and SOL -> Keep-as-Feature / Keep-as-Rule / Drop matrix. |
| P2 conditional · `PKG-R22-S2-H4` | `ON_DEMAND` | Test a specific recoverable exit or size effect at equal risk. No speculative exit grid. |
| S3 · Confirmation | No candidate | Reserve full stress and formal opposite-family QA for supported candidates above CASH in the account and ACTIVITY_MATCHED on paired decisions. Freeze before independent confirmation. Holdout remains sealed. |

All three P0/P1 tracks run concurrently on disjoint write sets (`s2_h6_*`, `s2_h3_diag*`, `s2_mech_*`) over `904ca89` (merging `653894c` and `837cba6`), with heavy real-DEV runs serialized under the shared `flock` lock. Default screens use `BASE_PROXY` and `ADVERSE_PROXY` at 1s (`PROTECTIVE_FIRST`, `LOW_THEN_HIGH`) with targeted checks where ordering or latency matters.

### Existing work and disposition

Retain the accepted H12, H5-A, PREP and PERF work and Stage A3 integration as recorded in [PROJECT_STATE](PROJECT_STATE.md). These follow-ups do not gate H6.

| Lane | Disposition | Economic reason or remaining question |
|---|---|---|
| S1-A/B and S2-INT | Reuse scoped offline capabilities. No blanket requalification or foundation merge. | Add evidence only for a changed execution or data assumption. |
| A-ETH | Keep the original 144 comparisons separate from H3. | Use decision-time attribution in H3-DIAG. Defer cloning ETH recovery onto other assets. |
| A-ETH-LOSS and A-BTC | Defer standalone runs. | Revisit only if they distinguish competing plans or provide useful replication. |
| B | Keep `B-HOLD-01`. Reuse learning concepts separately. | Resolve pending reduction/cancel handling and split pre-settlement exits on the actual path before reuse. |
| C and F | Keep C data-only. Suspend F outcomes. | Resolve duplicate/missing UTC partitions and active/silent Mark gaps before any identifiable flow hypothesis. |
| D | Preserve failed zero-OI attempt as inconclusive. | Qualify availability and gaps without inventing OI. |
| E | Preserve the negative 16-account result and pending formal disposition. | No parameter rescue or silent rerun. |
| G-T/G-V | Reuse the 17 H5-A features by family. | Compare incremental information in H3-DIAG or H6. Check names, missing flags, availability and streaming parity. |

Keep legacy identities and their original evidence intact. A fresh clock alone cannot reopen a closed mechanism.

Closed historical research programs remain archived read-only: Research 2.1 (`NO_NOMINATION / STOP`, `K=0`), Research 2.0 (`F5_B_96H` L2 failed, `M_2.0=1`; DATA-05 paused), and Research 1.0 (`M_global=34`; Stage 2B default-off). Preserve prior evidence and immutable ledgers (`seq 2–313`, `m_delta=0`).

## Queue discipline

Use disjoint write sets and serialize heavy runs under the shared `flock` lock. Within Owner-directed offline exploration use a short `exploration_log.jsonl` record. No per-experiment approval forms or staged sign-offs. The [four hard boundaries](../../AGENTS.md) cover Holdout and promotion, live providers/trading/production changes, private credentials and account data, and external publication.
