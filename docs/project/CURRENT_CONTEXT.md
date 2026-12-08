# QUANT — Current Context

**Snapshot:** 2026-12-08 (UTC+08), 20:34 evidence reconciliation. **Purpose:** compact startup context for new Controller and Worker conversations. For exact evidence, read PROJECT_STATE; for live work, read ACTIVE_QUEUE.

## Project identity and baseline

QUANT is a personal, local, noncommercial quantitative decision-support system, not an autonomous trading bot. The four-package architecture is quant_transport, quant_core, quant_agent_bridge, and quant_research. Frozen B2 remains the deterministic production decision baseline; this is an engineering baseline, not proof of sustained Alpha.

The last documented installed/production baseline is v1.5.1, protected main fae80a266c15dbded0f439388b8273a397c98755 (short SHA fae80a2). No newer production deployment is established by this snapshot. Product work on V6 is a candidate lane, not a release.

Default symbols are BTCUSDT, ETHUSDT, SOLUSDT; HYPEUSDT and LINKUSDT are opt-in. Intended timeframe stack: 1D background, 4H regime, 1H setup, 15m trigger, 5m/quote actionability.

## Current product and operations

- Owner direction: close the V6/V6.1 personal-use product release first while data preparation proceeds in parallel, then make Hybrid ML the main research and development program. No new production release is established.
- V6 R4 1155d667: Owner visual acceptance, 6/6 send ACKs. Offline interaction/release head 84489bdd accepted within its scope. U1 S9 facade correction a6c843a is an ancestor of the current V6.1 candidate 89eef907; revised-head independent QA is not established.
- U2 sandbox receipt at 44b254aa confirms provider ACK, durable outbox and idempotent resend, Hermes sole WebSocket consumer. V6.1 candidate 89eef907 is installed in Sandbox per sealed delivery report; 280 regressions reported. Later 20:21 receipt confirms 5-card send, ACK/ledger match and 160 history bars. Owner device acceptance and independent QA remain pending; real callback round-trip and application-initiated original-card PATCH are not established here. Production remains disabled for this candidate.
- CLIENT06C accepted offline; CLIENT07 separate candidate 85165913 needs exact-scope reconciliation against inherited V6 tests. OPS-01 still lacks a verified joined native Hermes AI-to-original-card ACK trace. Do not mistake delivery or deterministic fallback for AI success.
- T3 Connect transport outage was recovered after network/node change; HTTP/2 and MCP model/project queries worked. TUN remains off. No need to reopen the network project absent recurrence.

## Current research and engineering

- Canonical trial accounting is now **M_global=32 / DSR_INCREMENT=+13** relative to M=19. Trial #30 is L2_FAIL / NO_STRATEGY_CHANGE. Trial #31 is L2_PASS only against a price-only comparator and does not establish superiority to Frozen B2.
- **Trial #32 Option B (S02-V2-ATR-FLOOR): L2_FAIL / NO_STRATEGY_CHANGE.** Sol WEB independently supported the negative result (3/6 positive quarters, below 4/6; reported primary DSR 0.2081) but marked the full package PARTIAL_ACCEPTANCE. Keep M_global=32; no retry or strategy change.
- On Trial #32 pre-outcome commit 3d7d605d, S2-F03 is closed within reviewed scope. Downstream ab0a35e2 closes the two reproduced F02 bypasses in scoped Sol technical QA; the simulator caller incompatibility remains. Original pre-run authorization and actual executed provider family remain unverified. No actual Holdout or Option A outcome access was established.
- S1-R2 01d2cd2b is **ACCEPTED_OFFLINE** after independent cross-family QA. Two P2 limitations remain: F02 capture timestamp provenance is incomplete, and HANDOFF.md is absent from SHA256SUMS. Defer both to Stage 2B shadow wiring; do not create separate microtasks.
- S2-R2 d4b4dfaf remains PARTIAL_ACCEPTANCE at that revision. Orthogonal L1 head 549d8353 remains PARTIAL_ACCEPTANCE/HOLD: VOL_COMP drop retained; Structural Coil and Funding Regime Flip are feasibility candidates only, pending practical reader and funding continuity correction. No Trial #33.
- The machine-readable research registry remains v0.3.12 with Runtime eligibility OPPORTUNITY_ONLY; no registry promotion occurred. Wave B residual audit is CLOSED_WITH_HISTORICAL_LIMITATIONS; retain literal-counter, ephemeral-key, and cross-lineage lot_step caveats.
- Trial #32 does not qualify a strategy. CROWDING_EXHAUSTION_SWING_REV_V1 remains a prospective Stage 2B shadow candidate only; Stage 2B stays default-off pending its separate Owner authorization.

## Hybrid ML transition — active data batch

- Owner-authorized DATA-01 (AGY-B Hydrogen Medium) and DATA-02 (AGY-B Neon High) were successfully dispatched at 20:30, both T3 STARTING with workspace ready; actual model execution not yet verified. Sol WEB independent QA for both. DATA-01 inventories reusable local/official history; DATA-02 builds lightweight shared data/feature contracts. DATA-02 requested base ab0a35e2 but created worktree HEAD fae80a2; reconcile the existing task's base before accepting implementation.
- [Hybrid ML roadmap](HYBRID_ML_ROADMAP.md) is the current research-development direction: price/volume and derivatives first, regime/asset/entry/exit interactions, mechanism-specific ML; no full L2 or bulk AggTrades prerequisite. Historical dataset expansion and future collection are separate. DATA-03 and later tasks are planned, not dispatched.
- Owner explicitly prioritizes practical engineering and research over defensive engineering. Retain scientific data correctness, reproducibility and existing production/research boundaries; do not create new security projects, redundant gates or paperwork.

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
