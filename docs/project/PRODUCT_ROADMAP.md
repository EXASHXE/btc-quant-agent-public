# QUANT — Owner Product Roadmap V2.1 (Current)

**Effective baseline:** Owner decisions through 2026-12-08 (UTC+08). This document governs product design and priority, not task dispatch or live-operation permission. PROJECT_STATE and ACTIVE_QUEUE govern observed status and current work.

## 1. Owner product decisions

- **Fixed-R risk:** 2% default per trade, configurable 2–4%, hard ceiling 4%; aggregate portfolio risk 6% default, configurable 6–10%, hard ceiling 10%. These are risk budgets, not notional, margin, or leverage. Use account equity, protective-stop distance, fees, and correlation-aware portfolio checks. If required inputs are missing, return SIZING_UNAVAILABLE. No order execution is implied.
- **Deterministic fallback:** An ordinarily admitted deterministic opportunity must not be lost because an LLM times out, fails, returns unusable output, or exhausts budget. Send deterministic Card A with LLM_UNAVAILABLE / DETERMINISTIC_FALLBACK. Critical position/risk alarms bypass the model. This does not bypass deterministic eligibility, freshness, authorized delivery, deduplication, or revocation. WATCH and NO_SETUP cannot be promoted to EXECUTABLE by a model.
- **Model disclosure:** Authorized models may receive relevant non-private market information and sanitized account risk summaries, positions, open orders, and trade journals. Never disclose API keys, secrets, HMAC signatures, tokens, raw UID/email, or private identifiers. Redact at boundaries, including errors/logs. This product decision does not grant live provider activation, credential reads, or expanded account permissions.
- **Portfolio and persistence:** Portfolio aggregates include all nonzero positions, including off-universe symbols. Protective-order reads include ordinary and conditional/Algo open orders. Durable watchlist state is independent of Event Bus TTL. Exchange observations, manual journal, and prospective scorecard remain distinct sources joined by stable IDs; do not merge their semantics or force one physical database.

## 2. Product baseline

- Personal local Feishu decision-support workflow with deterministic cards and human-origin interaction; not an autonomous trading bot.
- Four packages: quant_transport, quant_core, quant_agent_bridge, quant_research.
- Default universe BTCUSDT, ETHUSDT, SOLUSDT; HYPEUSDT and LINKUSDT opt-in.
- Timeframe stack: 1D background, 4H regime, 1H setup, 15m trigger, 5m/quote actionability.
- Frozen B2 remains the deterministic engineering/decision baseline. S9 remains SHADOW_ONLY / DEFAULT_OFF. A research candidate cannot silently replace B2 or become production eligible.

## 3. Current product priorities

1. **Personal-use release first:** close V6/V6.1 current work and integrate accepted scope for personal use; data preparation proceeds in parallel. Owner accepted R4 visuals; the subsequent V6.1 product changes require their own device check. Keep Sandbox and production distinct; Hermes remains the single ingress for the shared Feishu application.
2. **Mobile decision terminal:** compact market overview, opportunity center and risk center as peer entry points with full Chinese titles; five-symbol dropdown; single-coin inspection prioritizes actionable information and folds secondary detail. Owner requested folded 4H/1H/15m closed-price history with readable date/time anchors, plus the intended AI icon consistently on first delivery and after callback. Preserve symbol when navigating, distinguish recurring genuine market publications from workspace refresh, and never invent opportunities or freshness.
3. **Release proof:** track authenticated callback round-trip, original-card PATCH, native AI-to-card OPS-01 qualification, and production activation separately. Provider ACK proves delivery only. Confirm Owner release scope and rollback; do not assume OPS-01 can be waived or blocked solely by cosmetic enhancements.
4. Reconcile CLIENT07 exact-scope evidence within release QA. Avoid broad visual redesign without a concrete defect.

## 4. Research and strategy direction

- Trial #30 FLOW_VOL_TREND_V1 is closed L2_FAIL / NO_STRATEGY_CHANGE; do not retune or rerun the same tested variant.
- Trial #31 CROWDING_EXHAUSTION_SWING_REV_V1 is an L2_PASS against a price-only comparator, but not proven superior to Frozen B2 or sustainably profitable. It is only a prospective Stage 2B SHADOW_ONLY candidate.
- S1-R2 01d2cd2b is ACCEPTED_OFFLINE; two P2 provenance/manifest limitations are deferred to any separately authorized Stage 2B wiring. Stage 2B remains default-off.
- S2-R2 d4b4dfaf remains PARTIAL_ACCEPTANCE at its own revision. See PROJECT_STATE and RESEARCH_REGISTRY for current independent QA on the downstream Trial #32 head.
- Trial #32 Option B S02-V2-ATR-FLOOR completed with L2_FAIL / NO_STRATEGY_CHANGE (3/6 positive quarters; primary DSR 0.2081). Do not retry or tune the same variant. Option A VOL_COMP_FLOW_RELEASE_V1 had zero outcome reads and remains untested.
- Any future Stage 2B shadow observation or new empirical trial is a separate decision with its own Owner grant. Preserve preregistration, exact trial accounting, and no post-hoc tuning.
- After the personal-use release, Hybrid ML becomes the principal research-development program; prepare data now. Follow [Hybrid ML roadmap](HYBRID_ML_ROADMAP.md) for data priorities and mechanism-led research. B2 is a comparator, not the sole candidate pool. Avoid disproportionate defensive-engineering work; retain real data quality and scientific validity.
- Research eligibility is controlled by RESEARCH_REGISTRY and the machine-readable registry, not by this roadmap or a narrative result.

## 5. Product and operating boundaries

- PUBLIC_MARKET is bounded to exact approved public routes and budgets.
- PRIVATE_USER_DATA is read-only, sanitized, and default-locked without its exact Owner grant.
- TRADE remains disabled: no trade API key, order route, autonomous order placement, or live trading authority.
- Holdout remains locked; F2-B is closed; no further empirical trial or registry promotion without a separate exact Owner authorization.
- Offline implementation acceptance, model design, deterministic delivery, live provider behavior, mobile rendering, economic qualification, deployment, and trade activation are separate states.
- PWA/native app, richer intelligence, second venue, H4 promotion, and Stage 3 remain deferred until current product and scientific gates justify them.

## 6. Execution and change control

This roadmap does not dispatch work. Use ACTIVE_QUEUE for next tasks, ROLE_AND_DELIVERABLE_CONTRACT for task and QA requirements, AUTHORITY_AND_BOUNDARIES for permissions, MODEL_AND_RESOURCE_ROUTING for executor/resource selection, and the relevant architecture contract for implementation. Preserve accepted evidence and avoid re-auditing unchanged scope.
