# QUANT — Active Queue

**As of 2026-12-17 (UTC+08).** Sole live queue. Research 2.2 S2 V1.5 has closed all three P0 tracks (`PATH bcb5be1`, `EXIT 9c864ac`, `H6R2 43ad406`, integrated at `7e4ca6d`), closed **`PKG-R22-V15-RISK-REVALIDATION`** (`e7880e6`, **`2.5% NAV / 5.0x`** adopted), and closed **`PKG-R22-V15-CONT`** (`77617c1`, Codex Astra xHigh, Neon opposite-family QA **`ACCEPTED_OFFLINE`**: **DROP `X4`** across ETH/BTC/SOL; retain `X3` as sole adaptive exit alongside `X0` and `CASH`). **`PKG-R22-V15-JOINT`** (`IN_PROGRESS` on `77617c1`, `feat/r22-v15-joint-20261217`, Codex Astra xHigh, `2.5% NAV / 5.0x`) is running under the Owner-approved layered **Asset-specific Hybrid-ML Policy** progression (`V15-JOINT` -> `V1.6` -> `Portfolio`). `CASH` remains incumbent. Infrastructure is unchanged.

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

## P1 — Strategy Research 2.2 V1.5

[V1.2 scientific charter](STRATEGY_RESEARCH_2_2_BLUEPRINT.md) · [V1.5 work plan](S2_HYBRID_ML_PLAN.md) · [V1.5 adjudication](PROJECT_STATE.md#s2-v15-adjudication-and-local-base-assembly-2026-12-16) · [H3 audit](PROJECT_STATE.md#h3-dev-evidence-and-v14-audit)

| Priority and track | Status | Next useful result |
|---|---|---|
| Closed · V1.4 Round 1 (`08a894b`, `90645c4`, `788bde7`) | Dual-Controller audits closed (Sol + Neon); no nomination. `ETH_RECOVERY_V1` retired from active tuning (non-Registry; 48H tail observation preserved). `08a894b` + `788bde7` merged into local base `feat/r22-s2-v15-base` (`68cdbcc`). | Preserve Round-1 evidence and caches read-only; fix `P1-H6-01` and harmonize risk/controls in V1.5. |
| P0 · `PKG-R22-V15-PATH` | `ACCEPTED_OFFLINE` on `bcb5be1` (Sol opposite-family QA + Neon corroboration; 20/20 offline tests). Integrated in `7e4ca6d`. | Diagnostic evidence complete: `1.5x ATR` retained over equal-risk `2.0x ATR`; `M2_CONT_REJ` carried as candidate entry into `V15-JOINT`. |
| P0 · `PKG-R22-V15-EXIT` | `ACCEPTED_OFFLINE` on `9c864ac` (Sol opposite-family QA + Neon corroboration; 21/21 offline tests); canonical shared `X0` READY. Integrated in `7e4ca6d`. | `X3` leads as adaptive exit challenger; retain all entry arms and both `X0` baselines for `V15-JOINT`. No nomination. |
| P0 · `PKG-R22-V15-H6R2` | `ACCEPTED_OFFLINE` on `43ad406` (Neon opposite-family QA; 20/20 offline tests, 384/384 exact X0 parity via unified EXIT L3 engine, 1,272 weekly-NAV reconciliations). Integrated in `7e4ca6d`. | `CASH` retains incumbency (0/54 learned configs passed full screen; all 24 outer `rho=0`; Ridge won 212/216 folds). Reuse unified `EXIT` L3 adapter and uniform OOS cutoff in `V15-JOINT`. |
| P0.5 · `PKG-R22-V15-RISK-REVALIDATION` | `VERIFIED_CORROBORATED_SAME_FAMILY` on `e7880e6` (parent `7e4ca6d`; AGY-A Hydrogen High; Neon QA: 57 passed / 9 skipped, Ruff clean, 0 PATH flips, 0% cap/capacity clipping, `V15-CONT` gate 100% preserved, H6R2 `CASH` incumbent; 2 minor advisories `P2-REVAL-01/02`). | Closed. **`2.5% NAV / 5.0x`** (`V15_RISK_25_LEV_5`) approved as the updated baseline for `CONT` and `JOINT`; isolated `cache_25_5x` preserved read-only. |
| P1 conditional · `PKG-R22-V15-CONT` | `ACCEPTED_OFFLINE` on `77617c1` (parent `e7880e6`; Codex `gpt-6.3-astra` xHigh; Neon opposite-family QA: 18/18 offline tests, Ruff clean, 6/6 output + 4/4 input manifest SHA-256 matched, strict `< 2026-05-01 UTC` bounds, origin-grouped `50h10m` purge & causal checkpoint logic verified). | Closed. **DROP `X4` across ETH, BTC, and SOL** (`ETH -10.6%` vs `X3 +69.3%`, `BTC +10.6%` / LBWO `-3.4%` vs `X3 +33.5%`, `SOL -30.4%` / `0` HOLDs vs `X3 +22.7%`). Retain `X0`, `X3`, and `CASH` as `V15-JOINT` comparators. |
| Closeout · `PKG-R22-V15-JOINT` | `IN_PROGRESS` on `77617c1` (Codex Astra xHigh; `feat/r22-v15-joint-20261217`; write set `s2_v15_joint_*`; **`2.5% NAV / 5.0x`** baseline; `X4` dropped; uniform `7,284`-origin OOS calendar through `2026-04-28`) | Asset-specific recombination (#1), **3-paradigm entry comparison (Rule-based vs Native ML vs Hybrid Meta-Policy)**, and end-to-end managed-outcome refit (#4): cross `M1` (`GV`/`Q40`/unfiltered), `M2_CONT_REJ`, `H6R2` learned, and setup-conditioned ML meta-filters with `X0` and `X3` on one uniform OOS cutoff (`7,284` origins, through `2026-04-28`); return simplest supported policy per asset or `CASH`. |
| Next · `V1.6` Asset-Specific Model & Full-Lifecycle Adaptation | `PLANNED` (post-`V15-JOINT`) | (a) Three-architecture comparison (#3: asset-independent vs pooled shared vs shared-backbone + asset-specific heads); (b) full-lifecycle adaptive parameters (#2: regime-adaptive entry thresholds, conditional initial stop distance, dynamic TP/partial scale-out, dynamic horizon, 1H/15m entry timing refinement, and D3 dynamic risk allocation) on positive-expectancy survivors. |
| Future · Portfolio Optimization | `PLANNED` (independent stage post-`V1.6`) | Cross-asset opportunity ranking, shared-capital dynamic allocation, and concurrent correlation risk caps (#5) once >= 1–2 single-asset policies clear the screen. |
| S3 · Confirmation | No candidate | Reserve full 16-path stress, formal opposite-family QA and S3 freeze for survivors beating `CASH` and simple peers in L3 (positive adverse lead ex-best-week) and `CASH` + 19-shift `ACTIVITY_MATCHED` (> 1 weekly SE) in L2. Holdout remains sealed. |

All V1.5 P0 deliveries are cleanly integrated at local branch `feat/r22-v15-p0-integrated` (`7e4ca6d`, 22 files, 61/61 combined offline tests passing, OOM=0), with heavy real-DEV runs serialized under the shared `flock` lock (`10,000 USDT / 1%` pre-order NAV risk, `BASE_PROXY` + paired `ADVERSE_PROXY`, 1s activation, prior-completed-bar 10% volume cap, `PROTECTIVE_FIRST`, `LOW_THEN_HIGH`).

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
