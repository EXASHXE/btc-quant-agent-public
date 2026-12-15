# QUANT — Active Queue

**As of:** 2026-12-15 (UTC+08), Governance slimmed to four hard boundaries + default-allow offline R&D (`98bd6a1`); Research 2.2 H3 Stage A (PREP + PERF + A3 integration `653894c`) complete offline; H3-DEV ready to run on exposed local DEV. Sole live queue. Local offline R&D runs directly under Owner direction; the four hard boundaries (Holdout, live/prod, private data, external push) remain gated.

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

## P1 — Strategy Research 2.2 V1.3

**STAGE A (PREP + PERF + A3) COMPLETE OFFLINE.** [Blueprint](STRATEGY_RESEARCH_2_2_BLUEPRINT.md) · [V1.3 work plan](S2_HYBRID_ML_PLAN.md) · [Evidence](PROJECT_STATE.md). Phase 1 (`H12`, `H5-A`) and Phase 2 Stage A (`H3-PREP`, `H3-PERF`, `Stage A3`) are integrated locally at `653894c`. H3-DEV is ready to run directly on local exposed DEV (`[2021-12-01, 2026-05-01) UTC`) under Owner direction — no formal grant JSON required.

| Priority and task | Current state | Next valid action |
|---|---|---|
| P0 · `PKG-R22-S2-H3-PREP` | **`ACCEPTED_OFFLINE`** at `d877dc7799e1bae074b780b2dc9be98b783afa69` (Neon `QA-NEON-R22-S2-H3-PREP-20261215` + Sol `QA_RECEIPT.md`; GPT-6.3 Astra). | Merged into Stage A3 (`653894c`). |
| P0 · `PKG-R22-S2-H3-PERF` | **`ACCEPTED_OFFLINE`** at `4dc80d28c5aadc072166771a0f55ce60a57f6f8e` (Sol `QA_RECEIPT.md`; AGY-A Gemini 4 Neon High). | Merged into Stage A3 (`653894c`). |
| P0 · Stage A3 integration | **`INTEGRATED_OFFLINE`** on `feat/r22-s2-h3-stage-a3` at **`653894cf65cf37224ef430defbcc3d56edddc1e1`** (merge parent `a7f14f5`). Wired grouped `labels_for_scenarios` + shared `TapeIndex`, `account_fast`, and bounded `<=4` independent-account workers (`MAX_ACCOUNT_WORKERS=4`, strictly sequential per account). Verified 113/113 affected offline tests under exclusive R5 lock and exact 16-scenario × 160-account byte-match parity. | Use `653894c` directly as the H3-DEV baseline (reconciled 160-account estimate: `~47–56 min` full 16 paths; `~24–28 min` H12 core + `~23–28 min` 32 original-A runs). |
| P0 · `PKG-R22-S2-H3-DEV` | **`READY_TO_RUN`** (not yet executed). | Execute directly on local `DATA-03` ETHUSDT (`[2021-12-01, 2026-05-01) UTC`, strictly `< 2026-05-01 UTC`) from `653894c` under the shared `flock` lock (either a fast 1-path primary check `BASE_PROXY + 1s` first or full 16-path × 160-account run) and report L1/L2/L3 + Oracle diagnostics. |
| P1 · `PKG-R22-S2-H4` | Consolidated bracket/target/horizon and sizing research; conditional on H3 diagnostics. | Select the next informative contrast from H3 diagnostics; report matched-risk decision value separately from size/leverage/exposure attribution. |
| P1 · `PKG-R22-S2-H5-B` | Feature information ablations plus H5 streaming adapter; conditional on H3 diagnostics and H5-A parity. | Resolve H12/H5 namespace and all-missing availability; implement single-pass extraction; prove synthetic parity against H5-A `837cba6` before real ablations; verify DATA-03 bar-span semantics. |
| P1 · `PKG-R22-S2-H6` | Native ML opportunity discovery (`generator_kind="LEARNED"`); ready to prioritize if H3 Oracle ceiling is weak. | Use H3 Oracle/population diagnostics to prioritize directly if hand-built opportunities are the bottleneck. Does not require a profitable hand-built rule. |
| S3 | Independent candidate confirmation; not started. | Only for a supported frozen candidate with explicit Owner approval (Hard Boundary #1: Holdout `>= 2026-05-01 UTC` stays sealed). |

### Phase 1 & Phase 2 Stage A exact-head dispositions

- **H12 repair** `ef7d79f9fc54dadd8a590b4a937430d41e825bc8` (parent `b9612d20`, base `c49baa3c`): Neon opposite-family receipt `QA-NEON-R22-S2-H12-REPAIR-20261215`, `ACCEPTED_OFFLINE` (91/91 offline checks). F-H12-01/02 closed; F-H12-03 carried to H5-B.
- **H5-A repair** `837cba6277e7783f8d3915351d3e6d0b85c238f2` (parent `53e62e59`, base `c49baa3c`): Sol opposite-family `ACCEPTED_OFFLINE` (98/98 checks, 34/34 synthetic feature parity); Neon corroboration `AUDIT-NEON-R22-S2-H5A-REPAIR-20261215`. F-H5A-04/05 closed; F-H5A-01/02/03 carried to H5-B.
- **H3-PREP** `d877dc7799e1bae074b780b2dc9be98b783afa69` (parent `ef7d79f9`): Neon opposite-family receipt `QA-NEON-R22-S2-H3-PREP-20261215` (101/101 checks, 6 adversarial probes, 6 metadata files / 0 Parquet) and Sol `ACCEPTED_OFFLINE` (`evidence/PKG-R22-S2-H3-QA-20261215/QA_RECEIPT.md`).
- **H3-PERF** `4dc80d28c5aadc072166771a0f55ce60a57f6f8e` (parent `ef7d79f9`): Sol opposite-family `ACCEPTED_OFFLINE` (`evidence/PKG-R22-S2-H3-QA-20261215/QA_RECEIPT.md`; 11/11 hashes verified; 4.4-year synthetic all-16-path labels 112.42s, peak PSS 4,357.56 MiB, OOM delta 0).
- **Stage A3 integration** `653894cf65cf37224ef430defbcc3d56edddc1e1` (`feat/r22-s2-h3-stage-a3`, merge parent `a7f14f5`): Direct Neon WEB integration of `d877dc7` + `4dc80d2`. Passed 113/113 affected offline tests under exclusive R5 lock (`flock`) plus exact 16-scenario × 160-account serialized byte-match (`report_sha256: 833f92d8...`, OOM delta 0). Non-blocking carry notes: unused `labels_for_scenarios.chunk_size`, Python 3.12 multithreaded-`fork()` warnings, and real `DATA-03` partition/projection verification at H3-DEV runtime.

### Existing work and disposition

These are selective follow-ups. None gates the first ETH pilot. Preserve completed and failed attempts.

| Lane | Disposition | Economic reason or remaining question |
|---|---|---|
| S1-A/B and S2-INT | Reuse scoped offline capabilities. No blanket requalification or foundation merge. | Add evidence only for a changed execution or data assumption. |
| A-ETH | Keep the 144 comparisons and negative absolute result. Reuse origins and the spot/perpetual contrast. | Test whether state-dependent choice captures more than the fixed filter. No retrospective reranking. |
| A-ETH-LOSS and A-BTC | Defer standalone runs. | Revisit only if they distinguish competing plans or provide useful replication. |
| B | Keep `B-HOLD-01`. Reuse learning concepts separately. | Resolve pending reduction/cancel handling and split pre-settlement exits on the actual path before reuse. |
| C and F | Keep C data-only. Suspend F outcomes. | Resolve duplicate/missing UTC partitions and active/silent Mark gaps before any identifiable flow hypothesis. |
| D | Preserve failed zero-OI attempt as inconclusive. | Qualify availability and gaps without inventing OI. |
| E | Preserve the negative 16-account result and pending formal disposition. | No parameter rescue or silent rerun. |
| G-T/G-V | Reuse the 17 H5-A causal features as optional pre-decision context. | H5-B tests incremental value on the same ETH origins; no separate strategy build by default. |

H4 and H5-B may develop in parallel after H3 diagnostics using disjoint worktrees/write sets; heavy empirical runs serialize under the shared `flock` lock. A weak or predominantly FLAT H3 Oracle may prioritize H6 directly rather than mechanically running both H4 and H5-B.

Closed historical research programs remain archived read-only: Research 2.1 (`NO_NOMINATION / STOP`, `K=0`), Research 2.0 (`F5_B_96H` L2 failed, `M_2.0=1`; DATA-05 paused), and Research 1.0 (`M_global=34`; Stage 2B default-off). Preserve prior evidence and immutable ledgers (`seq 2–313`, `m_delta=0`).

## Queue discipline

No duplicate dispatch; keep parallel writes in disjoint worktrees. Enforce the four hard boundaries (Holdout `>= 2026-05-01 UTC` & registry promotion; live trading/providers/production runtime; private credentials/Layer 2; external `git push`). Default-allow local offline R&D under Owner direction, serialize heavy 8 GB WSL runs under the shared `flock` lock, and reserve formal opposite-family QA for major scientific claims, core engines, strategy nominations, or production cutovers.
