# QUANT — Current Context

**Snapshot:** 2026-12-08 (UTC+08), post R2 QA and Trial #32 report. **Purpose:** compact startup context for new Controller and Worker conversations. For exact evidence, read PROJECT_STATE; for live work, read ACTIVE_QUEUE.

## Project identity and baseline

QUANT is a personal, local, noncommercial quantitative decision-support system, not an autonomous trading bot. The four-package architecture is quant_transport, quant_core, quant_agent_bridge, and quant_research. Frozen B2 remains the deterministic production decision baseline; this is an engineering baseline, not proof of sustained Alpha.

The last documented installed/production baseline is v1.5.1, protected main fae80a266c15dbded0f439388b8273a397c98755 (short SHA fae80a2). No newer production deployment is established by this snapshot. Product work on V6 is a candidate lane, not a release.

Default symbols are BTCUSDT, ETHUSDT, SOLUSDT; HYPEUSDT and LINKUSDT are opt-in. Intended timeframe stack: 1D background, 4H regime, 1H setup, 15m trigger, 5m/quote actionability.

## Current product and operations

- V6 R4 candidate 1155d667b6f3a519b1b8ae0e34d0f70134581a54 has 6/6 real Feishu provider acknowledgments. Developer evidence reports 374/374 regression cases and 60/60 browser layouts; manifests verify 7/7 and 29/29 files. Owner phone visual review remains pending. Authenticated callback and application-initiated same-card PATCH were not run. No release or production activation is established.
- CLIENT06C ac501e4c is independently accepted offline. Separate CLIENT07 candidate 85165913 remains Worker-delivered pending independent acceptance; a mock same-card update is not live-update evidence.
- OPS-01 qualification remains open. No joined trace currently proves one authorized native Hermes AI request, accepted verifier response, and provider acknowledgment for the original Feishu card. Keep Guardian capture and critical-delivery denominators separate.

## Current research and engineering

- Canonical trial accounting is now **M_global=32 / DSR_INCREMENT=+13** relative to M=19. Trial #30 is L2_FAIL / NO_STRATEGY_CHANGE. Trial #31 is L2_PASS only against a price-only comparator and does not establish superiority to Frozen B2.
- **Trial #32 Option B (S02-V2-ATR-FLOOR) is Worker-reported COMPLETE**, under the single-use Owner authorization OWNER-AUTH-V15-S02-V2-ATR-FLOOR-TRIAL32-20261208. The sealed report concludes **L2_FAIL / NO_STRATEGY_CHANGE**: 5/5 validity checks pass, 8/9 economic gates pass, but only 3/6 quarters are positive (required >=4/6); primary DSR is 0.2081. No strategy change, retry, or post-hoc tuning. Option A VOL_COMP_FLOW_RELEASE_V1 had zero outcome reads. Independent Sol WEB QA remains pending; provider-reported executed model/effort is UNKNOWN.
- Trial #32 pre-outcome code commit is 3d7d605d9426390eed73ea7f3d7f4427101b8aa0. Its Worker handoff reports the downstream fixes for S2-F02/F03 and 17/17 tests; the trial evidence bundle verifies 7/7 SHA-256 entries, SQLite integrity_check=ok, and zero foreign-key violations. These checks do not replace independent scientific QA.
- S1-R2 01d2cd2b is **ACCEPTED_OFFLINE** after independent cross-family QA. Two P2 limitations remain: F02 capture timestamp provenance is incomplete, and HANDOFF.md is absent from SHA256SUMS. Defer both to Stage 2B shadow wiring; do not create separate microtasks.
- S2-R2 d4b4dfaf remains **PARTIAL_ACCEPTANCE**: 69/69 Worker tests and ruff pass; S2-F01 is closed; S2-F02 and S2-F03 remain two P1 findings at that exact revision. The later Trial #32 pre-outcome commit 3d7d605d reports fixes for both; independent Sol QA is pending.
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
