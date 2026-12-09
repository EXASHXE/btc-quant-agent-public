# QUANT — Current Context

**Snapshot:** 2026-12-09 (UTC+08), three-lane progress reconciliation. **Purpose:** compact startup context. See PROJECT_STATE for evidence and ACTIVE_QUEUE for next actions.

## Project identity and baseline

QUANT is a personal, local, noncommercial quantitative decision-support system, not an autonomous trading bot. The four-package architecture is quant_transport, quant_core, quant_agent_bridge, and quant_research. Frozen B2 remains the deterministic production decision baseline; this is an engineering baseline, not proof of sustained Alpha.

V6.11 UI is frozen at e7df491 and Owner-accepted live. Source main remains c84ca117923b08ffbbbd7d4a3254e4206184cc72 and is untouched; the installed Radar runtime is the separately QA-accepted candidate 07fdf0fb. Its production full-plan canary completed 09:45 with five symbols, PUBLISHED and exact checkpoint hit. Hermes ingress and Radar timer are active. AI V3 and native original-card PATCH remain separate and are not enabled.

Default symbols are BTCUSDT, ETHUSDT, SOLUSDT; HYPEUSDT and LINKUSDT are opt-in. Intended timeframe stack: 1D background, 4H regime, 1H setup, 15m trigger, 5m/quote actionability.

## Current product and operations

- Owner accepted V6.11 real-card UI and directed UI freeze, main integration and formal Hermes route. Frozen UI e7df491; release assembly 6dbb830; scanner compatibility delta c84ca11. Base independent ACCEPTED_OFFLINE is cited by release receipt; exact hotfix QA not established.
- Production V6.11 deterministic UI is OWNER_ACCEPTED_LIVE on c84ca11 after a production send with provider ACK. Preserve frozen UI e7df491. This does not qualify AI, app-initiated original-card PATCH, routine delivery or the compatibility delta for independent QA.
- RADAR-PERF-01 07fdf0f is LIVE in the production Radar runtime after Neon ACCEPTED_OFFLINE and Owner authorization. The 09:45 full plan published five latest cards; journal checkpoint exact-hit, preparation 955ms, 48 attempts, 63 requests / 93 weight, zero retries, 59.566s CPU and 1.4 GiB peak RSS. A fresh systemd process confirmed post-scan exact checkpoint hit in 558ms and DB SHA parity. Timer active; rollback backup retained. No strategy, UI, trade or AI V3 change.
- AI Advisory V3 Stage 1/2 is Neon ACCEPTED_OFFLINE at 3590c1e (101/101 independent regressions); automatic review remains off. The separate Radar + AI integration branch is in progress at eea88d8. B03 path/context verification and B02 Stage 3 live provider, model quality and original-card PATCH remain open; OPS-01 is not closed.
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
- DATA-04 R2 fc1db68 is Sol ACCEPTED_OFFLINE. Full v2 store: 1,119 partitions, 2,815,152 feature rows, 65 features. This is a shared research input, not an efficacy result.
- ML-01 architecture is accepted offline; the draft was partial. ML-02A cross-block sensitivity is Sol ACCEPTED_OFFLINE (zero trial); ML-03A R1.1 remains PARTIAL_ACCEPTANCE. Owner-authorized Gate 2/R1.2 protocol correction is running in the existing thread at readback. No training, outcomes or Trial #33. See [Hybrid ML roadmap](HYBRID_ML_ROADMAP.md).
- Practical data/research first; no indiscriminate bulk AggTrades/full L2, enterprise defensive framework or unnecessary gates. Historical exposed windows remain development evidence.

## Runtime foundation

- Runtime Path & Data Contract Refactoring V1.1 is revised after Neon ACCEPTED_WITH_REVISIONS on V1.0; V1.1 delta review and design freeze are pending. Plan an inventory and minimal Legacy-compatible RuntimePaths slice first; no production path migration now.
- The joint product integration uses existing path interfaces and does not wait for a full portability rewrite. Hybrid ML research on the pinned v2 feature store continues in parallel.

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
