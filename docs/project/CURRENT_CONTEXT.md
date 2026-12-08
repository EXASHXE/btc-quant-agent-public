# QUANT — Current Context

**Snapshot:** 2026-12-08 (UTC+08), 15:00 evidence reconciliation. **Purpose:** compact startup context for new Controller and Worker conversations. For exact evidence, read PROJECT_STATE; for live work, read ACTIVE_QUEUE.

## Project identity and baseline

QUANT is a personal, local, noncommercial quantitative decision-support system, not an autonomous trading bot. The four-package architecture is quant_transport, quant_core, quant_agent_bridge, and quant_research. Frozen B2 remains the deterministic production decision baseline; this is an engineering baseline, not proof of sustained Alpha.

The last documented installed/production baseline is v1.5.1, protected main fae80a266c15dbded0f439388b8273a397c98755 (short SHA fae80a2). No newer production deployment is established by this snapshot. Product work on V6 is a candidate lane, not a release.

Default symbols are BTCUSDT, ETHUSDT, SOLUSDT; HYPEUSDT and LINKUSDT are opt-in. Intended timeframe stack: 1D background, 4H regime, 1H setup, 15m trigger, 5m/quote actionability.

## Current product and operations

- V6 R4 1155d667 received 6/6 Feishu send acknowledgments and the Owner confirmed the visuals meet expectations. True interaction remains open. Unified Feishu ingress U1 3182577f was delivered offline but is HOLD at Controller review on one P1 S9 activation-boundary finding; independent Neon QA and live U2 are pending.
- CLIENT06C ac501e4c is independently accepted offline. Separate CLIENT07 candidate 85165913 remains Worker-delivered pending independent acceptance; a mock same-card update is not live-update evidence.
- OPS-01 qualification remains open. No joined trace currently proves one authorized native Hermes AI request, accepted verifier response, and provider acknowledgment for the original Feishu card. Keep Guardian capture and critical-delivery denominators separate.

## Current research and engineering

- Canonical trial accounting is now **M_global=32 / DSR_INCREMENT=+13** relative to M=19. Trial #30 is L2_FAIL / NO_STRATEGY_CHANGE. Trial #31 is L2_PASS only against a price-only comparator and does not establish superiority to Frozen B2.
- **Trial #32 Option B (S02-V2-ATR-FLOOR): L2_FAIL / NO_STRATEGY_CHANGE.** Sol WEB independently supported the negative result (3/6 positive quarters, below 4/6; reported primary DSR 0.2081) but marked the full package PARTIAL_ACCEPTANCE. Keep M_global=32; no retry or strategy change.
- On Trial #32 pre-outcome commit 3d7d605d, S2-F03 is closed within the reviewed scope, S2-F02 remains P1, and the original pre-run authorization record and actual executed provider family remain unverified. No actual Holdout or Option A outcome access was established by the audit.
- S1-R2 01d2cd2b is **ACCEPTED_OFFLINE** after independent cross-family QA. Two P2 limitations remain: F02 capture timestamp provenance is incomplete, and HANDOFF.md is absent from SHA256SUMS. Defer both to Stage 2B shadow wiring; do not create separate microtasks.
- S2-R2 d4b4dfaf remains PARTIAL_ACCEPTANCE at that exact revision. Separate outcome-blind L1 results report two candidate passes pending QA; this is not efficacy or research eligibility. See RESEARCH_REGISTRY.
- The machine-readable research registry remains v0.3.12 with Runtime eligibility OPPORTUNITY_ONLY; no registry promotion occurred. Wave B residual audit is CLOSED_WITH_HISTORICAL_LIMITATIONS; retain literal-counter, ephemeral-key, and cross-lineage lot_step caveats.
- Trial #32 does not qualify a strategy. CROWDING_EXHAUSTION_SWING_REV_V1 remains a prospective Stage 2B shadow candidate only; Stage 2B stays default-off pending its separate Owner authorization.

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
- Governance and architecture documents only when the task requires them.
