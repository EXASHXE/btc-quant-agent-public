# QUANT — Owner Product Roadmap V2.1 (Current)

**Effective baseline:** Owner decisions through 2026-12-12 (UTC+08), including Gate G0 approval of INFRA-2.0 ([INFRA20_CONTRACTS](../architecture/INFRA20_CONTRACTS.md)). This document governs product design and priority, not task dispatch or live-operation permission. PROJECT_STATE and ACTIVE_QUEUE govern observed status and current work.

## 1. Owner product decisions

- **Fixed-R risk:** 2% default per trade, configurable 2–4%, hard ceiling 4%; aggregate portfolio risk 6% default, configurable 6–10%, hard ceiling 10%. These are risk budgets, not notional, margin, or leverage. Use account equity, protective-stop distance, fees, and correlation-aware portfolio checks. If required inputs are missing, return SIZING_UNAVAILABLE. No order execution is implied.
- **Deterministic fallback:** An ordinarily admitted deterministic opportunity must not be lost because an LLM times out, fails, returns unusable output, or exhausts budget. Send deterministic Card A with LLM_UNAVAILABLE / DETERMINISTIC_FALLBACK. Critical position/risk alarms bypass the model. This does not bypass deterministic eligibility, freshness, authorized delivery, deduplication, or revocation. WATCH and NO_SETUP cannot be promoted to EXECUTABLE by a model.
- **Model disclosure:** Authorized models may receive relevant non-private market information and sanitized account risk summaries, positions, open orders, and trade journals. Never disclose API keys, secrets, HMAC signatures, tokens, raw UID/email, or private identifiers. Redact at boundaries, including errors/logs. This product decision does not grant live provider activation, credential reads, or expanded account permissions.
- **Portfolio and persistence:** Portfolio aggregates include all nonzero positions, including off-universe symbols. Protective-order reads include ordinary and conditional/Algo open orders. Durable watchlist state is independent of Event Bus TTL. Exchange observations, manual journal, and prospective scorecard remain distinct sources joined by stable IDs; do not merge their semantics or force one physical database.

## 2. Product baseline

- Personal local Feishu decision-support workflow with deterministic cards and human-origin interaction; not an autonomous trading bot.
- Production Core Base: quant_runtime, quant_transport, quant_core, quant_agent_bridge. Offline quant_research lives only on research/foundation against the Base ABI.
- Default universe BTCUSDT, ETHUSDT, SOLUSDT; HYPEUSDT and LINKUSDT opt-in.
- Timeframe stack: 1D background, 4H regime, 1H setup, 15m trigger, 5m/quote actionability.
- Frozen B2 remains the deterministic engineering/decision baseline. S9 remains SHADOW_ONLY / DEFAULT_OFF. A research candidate cannot silently replace B2 or become production eligible.

## 3. Current product priorities

1. **V6.11 deterministic UI accepted live:** preserve frozen e7df491 and the Owner-approved production scope at c84ca11. The Owner directed separate Radar performance and AI Advisory V3 work after the production card check; track routine delivery and exact-head engineering QA separately.
2. **V6.11 UI + AI integration:** preserve deterministic UI and fallback while qualifying the merged integration on Hermes. Manual Advisory V3 remains available within its existing scope; background automatic advisory and production original-card PATCH remain off. OPS-01 requires verified production original-card delivery. Qualify the Hermes version upgrade separately from QUANT plugin deployment.
3. Mobile terminal: concise KPI-first overview, five-symbol selector, market/inspection/opportunity/risk navigation, real price history and progressive disclosure. Avoid reopening frozen design absent concrete issue or Owner request.
4. Continue Hybrid ML as principal research-development lane on the delivered data foundation. No production promotion implied.
5. **Runtime portability:** standardize paths and data contracts for repeatable install/update without moving current state now. Advance this in parallel with Hybrid ML; prioritize the minimal compatible slice, preserve history and isolation, and defer a broad migration.

## 4. Research and strategy direction

Use the [Owner-ratified Research 2.2 blueprint (V1.1)](STRATEGY_RESEARCH_2_2_BLUEPRINT.md): a three-stage capability-driven lifecycle discovery program (S1 minimal kernel & data qualification, parallel S2 mechanisms including native learned discovery, execution/management/sizing/routing, and S3 independent confirmation & candidate-specific parity) built on `research/foundation` (`4a9de232`). Research qualification is controlled by RESEARCH_REGISTRY and machine-readable eligibility. No trial, data acquisition, shadow, Holdout, trade or deployment authorization follows from this roadmap.

## 5. Product and operating boundaries

- PUBLIC_MARKET is bounded to exact approved public routes and budgets.
- PRIVATE_USER_DATA is read-only, sanitized, and default-locked without its exact Owner grant.
- TRADE remains disabled: no trade API key, order route, autonomous order placement, or live trading authority. Offline `TRADE-02` simulation-only timeout automation design is approved under Gate G0 (`TRADE_MODE=DISABLED` release default); live activation and real-account calibration remain separate explicit Owner decisions.
- Holdout remains locked; F2-B is closed; no further empirical trial or registry promotion without a separate exact Owner authorization.
- Offline implementation acceptance, model design, deterministic delivery, live provider behavior, mobile rendering, economic qualification, deployment, and trade activation are separate states.
- **INFRA-2.0 Client & Architecture Transition (`GATE_G0_OWNER_APPROVED`):** Evolve from the legacy Feishu/Hermes bridge to a **3-package pure-stdlib Core Base** (`quant_runtime`, `quant_transport`, `quant_core`) paired with clean-slate `apps/quant_api` (private-network loopback REST/SSE gateway, OS push via self-hosted `ntfy`, pluggable AI Option C-lite, dedicated simulation execution worker) and `apps/terminal` (mobile-first Web -> **Capacitor Android** native APK), per [INFRA20_CONTRACTS](../architecture/INFRA20_CONTRACTS.md). Legacy `packages/quant_agent_bridge/` remains frozen during transition and is retired/archived read-only (`archive/infra-1.0-feishu-final`) only after Owner-verified Android `ntfy` device qualification. No WeChat or permanent Feishu fallback is retained after cutover.
- Second venue, richer macro intelligence, H4 promotion, and Stage 3 remain deferred until current product and scientific gates justify them.

During transition, continue the existing Feishu/Hermes workflow until Android delivery and fallback/rollback are verified on the target device and the Owner approves cutover. Keep the same deterministic opportunity semantics in both surfaces. Infrastructure 2.0 owns transport, presentation and runtime compatibility; [Research 2.2](STRATEGY_RESEARCH_2_2_BLUEPRINT.md) owns offline evidence and strategy qualification. Integration uses the additive StrategyPluginV2 boundary (deferred until a confirmed candidate requires it); no automatic promotion or live execution.

**Terminal visual direction:** The Owner prefers A+C: a premium finance framework for layout, typography and account presentation, with familiar exchange-style components for positions, orders and trading previews. Support full dark and light themes. For R4.2 design exploration, the Owner requested a matching light option for the relic-inspired theme. Keep it an alternative for review, not a replacement for the existing light theme or a release decision. Final desktop and mobile visual acceptance remains separate from engineering, data and device qualification.

## 6. Execution and change control

This roadmap does not dispatch work. Use ACTIVE_QUEUE for next tasks, ROLE_AND_DELIVERABLE_CONTRACT for task and QA requirements, AUTHORITY_AND_BOUNDARIES for permissions, MODEL_AND_RESOURCE_ROUTING for executor/resource selection, and the relevant architecture contract for implementation. Preserve accepted evidence and avoid re-auditing unchanged scope.
