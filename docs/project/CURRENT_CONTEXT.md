# QUANT — Current Context

**Snapshot:** 2026-12-09 (UTC+08), 01:26 evidence reconciliation. **Purpose:** compact startup context for new Controller and Worker conversations. For exact evidence, read PROJECT_STATE; for live work, read ACTIVE_QUEUE.

## Project identity and baseline

QUANT is a personal, local, noncommercial quantitative decision-support system, not an autonomous trading bot. The four-package architecture is quant_transport, quant_core, quant_agent_bridge, and quant_research. Frozen B2 remains the deterministic production decision baseline; this is an engineering baseline, not proof of sustained Alpha.

V6.11 UI is frozen at e7df491. Production route main c84ca117923b08ffbbbd7d4a3254e4206184cc72 is merged, pushed and installed per release receipt; local and remote main match. Hermes ingress and Radar timer active; a subsequent production canary records provider ACK. AI V3 and native original-card PATCH are separate, not enabled by this release.

Default symbols are BTCUSDT, ETHUSDT, SOLUSDT; HYPEUSDT and LINKUSDT are opt-in. Intended timeframe stack: 1D background, 4H regime, 1H setup, 15m trigger, 5m/quote actionability.

## Current product and operations

- Owner accepted V6.11 real-card UI and directed UI freeze, main integration and formal Hermes route. Frozen UI e7df491; release assembly 6dbb830; scanner compatibility delta c84ca11. Base independent ACCEPTED_OFFLINE is cited by release receipt; exact hotfix QA not established.
- Production route active (Hermes sole ingress); OWNER_UI_CANARY_20261209.json records SENT/provider_ack=true, five valid facts and source age 61,742 ms. This is a canary, not proof of routine scheduled delivery or authenticated production callback/PATCH/AI. At sync, ingress and gateway active, Radar timer waiting, oneshot inactive with Result=success. OPS-01 remains open for native AI-to-original-card trace.
- AI Advisory V3 design kickoff 8aad908, isolated worktree, not installed. UI frozen; avoid unrelated redesign. Reconcile CLIENT07 inherited coverage as needed, not a redundant project.
- Original DATA launches failed during the ACP/T3 transport incident; replacement tasks subsequently completed. T3 MCP thread list works at this checkpoint. Prior network rule reload correlated with intermittent T3 Connect failure; specific causality and durable fix remain unverified. TUN stays off; preserve current working network absent recurrence.

## Current research and engineering

- Canonical trial accounting is now **M_global=32 / DSR_INCREMENT=+13** relative to M=19. Trial #30 is L2_FAIL / NO_STRATEGY_CHANGE. Trial #31 is L2_PASS only against a price-only comparator and does not establish superiority to Frozen B2.
- **Trial #32 Option B (S02-V2-ATR-FLOOR): L2_FAIL / NO_STRATEGY_CHANGE.** Sol WEB independently supported the negative result (3/6 positive quarters, below 4/6; reported primary DSR 0.2081) but marked the full package PARTIAL_ACCEPTANCE. Keep M_global=32; no retry or strategy change.
- On Trial #32 pre-outcome commit 3d7d605d, S2-F03 is closed within reviewed scope. Downstream ab0a35e2 closes the two reproduced F02 bypasses in scoped Sol technical QA; the simulator caller incompatibility remains. Original pre-run authorization and actual executed provider family remain unverified. No actual Holdout or Option A outcome access was established.
- S1-R2 01d2cd2b is **ACCEPTED_OFFLINE** after independent cross-family QA. Two P2 limitations remain: F02 capture timestamp provenance is incomplete, and HANDOFF.md is absent from SHA256SUMS. Defer both to Stage 2B shadow wiring; do not create separate microtasks.
- S2-R2 d4b4dfaf remains PARTIAL_ACCEPTANCE at that revision. Orthogonal L1 head 549d8353 remains PARTIAL_ACCEPTANCE/HOLD: VOL_COMP drop retained; Structural Coil and Funding Regime Flip are feasibility candidates only, pending practical reader and funding continuity correction. No Trial #33.
- The machine-readable research registry remains v0.3.12 with Runtime eligibility OPPORTUNITY_ONLY; no registry promotion occurred. Wave B residual audit is CLOSED_WITH_HISTORICAL_LIMITATIONS; retain literal-counter, ephemeral-key, and cross-lineage lot_step caveats.
- Trial #32 does not qualify a strategy. CROWDING_EXHAUSTION_SWING_REV_V1 remains a prospective Stage 2B shadow candidate only; Stage 2B stays default-off pending its separate Owner authorization.

## Hybrid ML transition — data foundation delivered

- DATA-01 inventory and DATA-02 R2 foundation delivered; replacement T3 threads completed. DATA-02 R2 8daa587 has correct ab0a35e2 ancestry per handoff, 49 Worker tests, manifest adapter, row-wise availability and duplicate conflict fixes. Do not reuse the failed original worktree.
- DATA-03 R2 bff3d95 repaired the major timestamp gaps, published 44 logical entries in active inventory; its ACCEPTED_OFFLINE/27 tests are cited by DATA-04 R2 handoff. Exact QA receipt not re-opened here. Four SOL index 5m bars remain genuinely missing per backfill report.
- DATA-04 R2 fc1db68 COMPLETE, pending independent Sol QA. Full v2 store: 1,119 partitions, 2,815,152 rows, 65 features, five symbols, five frames, 2021-12 through 2026-04 subject to listing dates. Manifest hash independently matched; Worker 64-test suite and full-store validation reported. Native DuckDB unavailable; PyArrow fallback verified in report.
- ML-01 design COMPLETE, independent QA pending; proposed ML-PILOT-01 VOL_COMPRESSION_RELEASE_POOL_V1, not authorized. No ML-02A feasibility scan, labels, models, new trials or promotion authorized by this sync. Next reconcile exact QA for DATA04 R2 and ML01, then Owner decides a bounded feasibility step. See [Hybrid ML roadmap](HYBRID_ML_ROADMAP.md).
- Practical data/research first; no indiscriminate bulk AggTrades/full L2, enterprise defensive framework or unnecessary gates. Historical exposed windows remain development evidence.

## Non-negotiable invariants

- HOLDOUT=LOCKED; B2=FROZEN; S9=DEFAULT_OFF; F2-B=CLOSED.
- TRADE_MODE=DISABLED; TRADE_API_KEY=NOT_CONFIGURED. No order route or live trade authority.
- No further strategy promotion, registry eligibility change, outcome-bearing trial, Stage 2B activation, production deployment, or live provider action without its exact separate Owner authorization.
- Layer 1 public market data is bounded to approved routes. Layer 2 private user data is read-only and default-locked absent its exact grant. Layer 3 trade remains disabled.
- Preserve sealed evidence, immutable trial accounting, exact source pins, and cross-family QA.

## Roles and execution defaults

Sol WEB and Neon WEB are coequal Controllers; name one accountable Controller per task. Workers cannot self-accept, grant authority, or dispatch follow-on work. Default is read-only audit/planning and NO_AUTO_DISPATCH. Independent QA is cross-family: Codex/OpenAI-family work to Neon; Gemini/AGY work to Sol, subject to actual executed-family verification.

For parallel work, use the routing contract: stagger task launches; group multiple AGY tasks on one available AGY account within a batch when feasible; rebalance AGY-A/B over successive batches; preserve long-run approximate 1:1:1 substantive workload across Codex, AGY-A, and AGY-B. Prefix-cache reuse is provider-managed and unguaranteed. Do not trade correctness or useful parallelism for speculative cache savings.

## Read next

- [Active queue](ACTIVE_QUEUE.md) for current task ownership and next actions.
- [Project state](PROJECT_STATE.md) for evidence details and exact limitations.
- [Product roadmap](PRODUCT_ROADMAP.md) for Owner product decisions.
- [Research registry](../RESEARCH_REGISTRY.md) for research eligibility.
- [Hybrid ML roadmap](HYBRID_ML_ROADMAP.md) for historical data and multi-mechanism model research.
- Governance and architecture documents only when the task requires them.
