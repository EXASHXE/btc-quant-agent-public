# QUANT — Active Queue

**As of:** 2026-12-15 (UTC+08), Research 2.2 S2 work plan V1.3 reconciled; Phase 1 offline repairs closed; Phase 2 Stage A candidates delivered; independent QA pending. Sole live queue. Entries do not independently grant execution.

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
| Terminal design exploration (UI Lab) | Owner broadly liked the mobile preview and requested closer relic texture, themed tap feedback and darker variants. Direct WEB reports an updated offline mobile fixture. | Verify physical Android feedback and final visuals. Keep third-party texture local pending redistribution rights; no WP-2 integration or cutover. |
| AI, simulation, StrategyPluginV2 and Android cutover | WP-3 through WP-6 remain planned at this checkpoint. | Follow each package's prerequisites and exact task approval. Retain the legacy bridge until device qualification and Owner-approved cutover. |

## P1 — Strategy Research 2.2 V1.3

**PHASE 1 OFFLINE ENGINEERING CLOSED.** [Blueprint](STRATEGY_RESEARCH_2_2_BLUEPRINT.md) · [V1.3 work plan](S2_HYBRID_ML_PLAN.md) · [Evidence](PROJECT_STATE.md). H12 and H5-A repair exact heads have opposite-family offline acceptance. H3 is one logical package; bounded offline/synthetic Stage A PREP/PERF are Owner-authorized parallel workstreams, Stage B DEV remains separately unauthorized.

| Priority and task | Current state | Next valid action |
|---|---|---|
| P0 · `PKG-R22-S2-H3-PREP` | WORKER_DELIVERED at `d877dc7`; opposite-family QA pending. | Neon WEB reviews the exact head: study runner, DATA-03 metadata contract, Oracle and extension seams. Integrate only after the candidate reviews. |
| P0 · `PKG-R22-S2-H3-PERF` | WORKER_DELIVERED at `4dc80d2`; opposite-family QA pending. | Sol WEB reviews the exact head: synthetic benchmark, replay parity, scaling and memory limits. Integrate only after the candidate reviews. |
| P0 · `PKG-R22-S2-H3-DEV` | NOT_AUTHORIZED / NOT_RUN. | After PREP and PERF handoffs plus opposite-family QA, submit an exact outcome-bearing DEV grant to the Owner. No prior grant transfers. |
| P1 · `PKG-R22-S2-H4` | Consolidated bracket/target/horizon and sizing research; conditional on H3 diagnostics. | Select the next informative contrast; report matched-risk decision value separately from size/leverage/exposure attribution. |
| P1 · `PKG-R22-S2-H5-B` | Feature information ablations plus H5 streaming adapter; conditional on H3 diagnostics and H5-A parity. | Resolve H12/H5 namespace and all-missing availability; implement single-pass extraction; prove synthetic parity against H5-A `837cba6` before real ablations; verify DATA-03 bar-span semantics. |
| P1 · `PKG-R22-S2-H6` | Native ML opportunity discovery (`generator_kind="LEARNED"`); proposed, not dispatched. | Use H3 Oracle/population diagnostics to prioritize when hand-built opportunities have a weak ceiling or omit useful states. Does not require a profitable hand-built rule. |
| S3 | Independent candidate confirmation; not started. | Only for a supported frozen candidate with its own exact authorization; Holdout remains sealed. |

### Phase 1 exact-head dispositions

- H12 repair `ef7d79f9fc54dadd8a590b4a937430d41e825bc8` (parent `b9612d2059ba6a4c6a50977f1aa7a127030a749b`, base `c49baa3cf2fd5b71dfcace13af21d92428085737`): Neon opposite-family receipt `QA-NEON-R22-S2-H12-REPAIR-20261215`, `ACCEPTED_OFFLINE`; 91/91 affected offline checks reported reproduced. F-H12-01/02 closed; F-H12-03 and F-H5A-01/02/03 carried to H5-B.
- H5-A repair `837cba6277e7783f8d3915351d3e6d0b85c238f2` (parent `53e62e595472addc78d3af6ec929f7c836dbf7f0`, same base): Sol opposite-family `ACCEPTED_OFFLINE`; 98/98 offline checks and 34/34 synthetic feature parity. Neon same-family audit `AUDIT-NEON-R22-S2-H5A-REPAIR-20261215`, `VERIFIED_CORROBORATED_SAME_FAMILY`. F-H5A-04/05 closed; F-H5A-01/02/03 remain H5-B advisories.

### Existing work and disposition

These are selective follow-ups. None gates the first ETH pilot. Preserve completed and failed attempts. No prior empirical grant transfers to H3.

| Lane | Disposition | Economic reason or remaining question |
|---|---|---|
| S1-A/B and S2-INT | Reuse scoped offline capabilities. No blanket requalification or foundation merge. | Add evidence only for a changed execution or data assumption. |
| A-ETH | Keep the 144 comparisons and negative absolute result. Reuse origins and the spot/perpetual contrast. | Test whether state-dependent choice captures more than the fixed filter. No retrospective reranking. |
| A-ETH-LOSS and A-BTC | Defer standalone runs. | Revisit only if they distinguish competing plans or provide useful replication; unused grants do not transfer. |
| B | Keep `B-HOLD-01`. Reuse learning concepts separately. | Resolve pending reduction/cancel handling and split pre-settlement exits on the actual path before any new authorization. |
| C and F | Keep C data-only. Suspend F outcomes. | Resolve duplicate/missing UTC partitions and active/silent Mark gaps before any identifiable flow hypothesis. |
| D | Preserve failed zero-OI attempt as inconclusive. | Qualify availability and gaps without inventing OI. |
| E | Preserve the negative 16-account result and pending formal disposition. | No parameter rescue or silent rerun. |
| G-T/G-V | Reuse the 17 H5-A causal features as optional pre-decision context. | H5-B tests incremental value on the same ETH origins; no separate strategy build by default. |

H4 and H5-B may develop in parallel after H3 diagnostics using disjoint worktrees/write sets. Their heavy empirical runs must still serialize under R5. A weak or predominantly FLAT H3 Oracle may prioritize H6 or a separately justified population replication rather than mechanically running both H4 and H5-B.

Closed historical research programs remain archived read-only: Research 2.1 (`NO_NOMINATION / STOP`, `K=0`), Research 2.0 (`F5_B_96H` L2 failed, `M_2.0=1`; DATA-05 paused), and Research 1.0 (`M_global=34`; Stage 2B default-off). Preserve prior evidence and immutable ledgers (`seq 2–313`, `m_delta=0`). No new trial, Holdout access, data acquisition, or production change is authorized by this queue.

## Queue discipline

No duplicate dispatch. No automatic follow-on work, empirical trial, Stage 2B activation, Holdout access, production release, or deployment. Name one accountable Controller, exact executor/account, independent reviewer, baseline, write set, resource class, tests, evidence, and stop conditions in every task contract. Apply R4.3/R5 routing and opposite-family QA. A Worker delivery is not QA acceptance.
