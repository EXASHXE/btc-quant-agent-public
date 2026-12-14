# QUANT — Active Queue

**As of:** 2026-12-15 (UTC+08), Research 2.2 V1.2 planning review reconciled; infrastructure status retained from last reconciled checkpoint. Sole live queue. Entries do not independently grant execution.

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
| Terminal design exploration (UI Lab) | Owner favors Daybreak and Ouroboros. Direct WEB reports warm Daybreak and a two-theme polish pass: improved contrast, layered glass and equal-height desktop P&L panels. | Compare the refined previews; verify final Owner visual acceptance, independent QA, WP-2 integration and physical Android separately. |
| AI, simulation, StrategyPluginV2 and Android cutover | WP-3 through WP-6 remain planned at this checkpoint. | Follow each package's prerequisites and exact task approval. Retain the legacy bridge until device qualification and Owner-approved cutover. |

## P1 — Strategy Research 2.2 V1.2

**PLANNING REVIEW RECONCILED / NOT DISPATCHED.** [Blueprint](STRATEGY_RESEARCH_2_2_BLUEPRINT.md) · [Task specifications and recommended routing](S2_HYBRID_ML_PLAN.md) · [Evidence](PROJECT_STATE.md). The immediate decision is whether a learned plan adds executable ETH value beyond filtering alone. Neon supplied a favorable planning review of `bec7301`; Sol concurs on the next steps. Prepare H1/H2 and H5-A task contracts on one shared interface. No execution has started.

| Priority and task | Next useful deliverable | Dependency |
|---|---|---|
| P0 · R22-S2-H1 | Common ETH origins, feasible action labels and net risk/cost outcomes | Shared schema and partial-fill fixture; S1 `254da442`, S2-INT `c49baa3`. Astra High. |
| P0 · R22-S2-H2 | Conditional value, downside and explicit no-trade policy with simple controls | Astra High, stagger alongside H1 on disjoint write sets. One combined Neon WEB QA; real fits in H3. |
| P0 · R22-S2-H3 | First chronological DEV report on action lift, independent accounts and net value versus cash | H1 + H2 and a new bounded grant. Combine integration and evidence. |
| P1 · R22-S2-H4 | Joint bracket and size comparison at matched risk, then feasible allocation | Use H3 diagnostics to choose the next decision worth pricing. |
| P1 · R22-S2-H5-A | Light G-T/G-V causal feature adaptation and synthetic checks | AGY-A Neon High (quota rule applies), Sol WEB QA; can overlap H1/H2 after shared interface. Not a pilot dependency. |
| P1 · R22-S2-H5-B | Mechanism and feature ablations, then a native learned challenger | H3 diagnostics and source-specific readiness; Neon High, Sol WEB QA. |
| S3 | Freeze and confirm a supported candidate through one independent route | Candidate evidence and separate authorization. L3 remains sealed. |

### Existing work and disposition

These are selective follow-ups. None gates the first ETH pilot. Preserve all completed and failed attempts. No prior empirical grant transfers to a new study.

| Lane | Disposition | Economic reason or remaining question |
|---|---|---|
| S1-A/B and S2-INT | Reuse scoped offline capabilities. No blanket requalification or foundation merge. | Add evidence only for a changed execution or data assumption. |
| A-ETH | Keep the 144 comparisons and negative absolute result. Reuse origins and the spot/perpetual contrast. | Test whether state-dependent choice captures more than the fixed filter. No retrospective reranking. |
| A-ETH-LOSS and A-BTC | Defer standalone runs. Revisit spot-loss exit or BTC retest only if they distinguish competing plans or provide useful replication. | The unconsumed runs stay paused. Scheduler `6c1fa6f` needs Neon acceptance and unused grants need exact reissue before parallel use. |
| B | Keep `B-HOLD-01`. Reuse learning concepts separately. | Before B execution, resolve pending reduction/cancel handling and split pre-settlement exits on the actual path, verify independently and obtain an exact grant. |
| C and F | Keep C data-only. Suspend F outcomes. | Resolve duplicate/missing UTC partitions and active/silent Mark gaps, require Sol Binder review of `29c9570` or successor before use. Proceed only for an identifiable flow hypothesis. |
| D | Preserve failed zero-OI attempt as inconclusive. | Qualify availability and gaps without inventing OI. Test continuation versus reversal only with supported data and fresh authority. |
| E | Reconcile the 16 accounts once for formal disposition. Recommend STOP / NO_NOMINATION. | Near-total loss and negative base gross value. Retain the common-origin method and negative control. No parameter rescue. |
| G-T/G-V | Reuse causal trend and compression features first. Defer separate strategy builds. | Test incremental value over ETH inputs. Historical G execution still needs its own reviewed binding and authority. |

Closed historical research programs remain archived read-only: Research 2.1 (`NO_NOMINATION / STOP`, `K=0`, WP1–WP4 accepted offline on `4a9de232`, WP5 deferred), Research 2.0 (`F5_B_96H` L2 failed, `M_2.0=1`; DATA-05 paused), and Research 1.0 (`M_global=34`; Stage 2B default-off). Preserve all prior evidence and immutable ledgers (`seq 2–313`, `m_delta=0`). No new trials, Holdout access, data acquisition or production change is authorized by this queue.

## Queue discipline

No duplicate dispatch. No automatic follow-on work, empirical trial, Stage 2B activation, Holdout access, production release, or deployment. Name one accountable Controller, exact executor/account, independent reviewer, baseline, write set, resource class, tests, evidence, and stop conditions in every task contract. Apply R4.3/R5 routing and opposite-family QA. A Worker delivery is not QA acceptance.
