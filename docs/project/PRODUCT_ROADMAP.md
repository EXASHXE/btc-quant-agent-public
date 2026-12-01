# QUANT — Owner Product Roadmap V2.1

**Effective:** 2026-12-01 UTC. **Authority:** Owner decisions supplied in the current project conversation; converged roadmap reference QA-SOL-NEON-PRODUCT-ROADMAP-FINAL-20261201 as cited by the dispatched fix task. This is the normative product/design baseline, not a new execution grant. PROJECT_STATE and ACTIVE_QUEUE govern observed status and task admission.

## 1. Owner decisions (supersede conflicting earlier peer recommendations)

- Configurable per-trade Fixed-R risk: 2% default, configurable 2–4%, hard ceiling 4%. Aggregate portfolio risk: 6% default, configurable 6–10%, hard ceiling 10%. These are risk budgets, not position notional, margin or leverage targets. Use account equity, protective stop distance, fees and correlation-aware portfolio checks; do not silently substitute missing risk inputs. Return SIZING_UNAVAILABLE when required inputs are unavailable. No order execution.
- Ordinary deterministically admitted opportunities must not be lost because an LLM times out, fails, returns unusable output or exhausts its budget. Send the deterministic Card A with LLM_UNAVAILABLE / DETERMINISTIC_FALLBACK. Critical position/risk alarms bypass the model and are delivered immediately. This supersedes prior LLM-success-only delivery recommendations; it does not bypass deterministic eligibility, freshness, authorized delivery, deduplication or revocation controls. WATCH and NO_SETUP cannot be promoted to EXECUTABLE by the model.
- Owner authorizes disclosure to an authorized model of all relevant non-private market information, sanitized account risk summaries, positions, open orders and trade journals. Never expose API keys, secrets, HMAC signatures, tokens, raw UID, email or other private identifiers. Enforce redaction at the boundary including errors/logs; the data-scope decision is not a grant to activate a live provider, send to an unapproved recipient, read credentials or broaden account permissions.
- Adopt Sol R01–R04: full-portfolio aggregates include all nonzero positions, including off-universe symbols; protective-order reads include both ordinary and conditional/Algo open orders; durable watchlist state is independent of Event Bus TTL; exchange observations, manual journal and prospective scorecard remain distinct sources joined by stable IDs, not forced into one physical database.

## 2. Execution sequence

Development sequence: PKG-L2-LIVE-FIX → II-B1 → II-B2 → II-C strategy core → II-FIX B1 integration. Following Neon WEB's II-FIX offline acceptance, the Owner authorized P1 docs closure and scoped live E2E verification in parallel. See the [ACTIVE_QUEUE](ACTIVE_QUEUE.md) for current assignments. Daily-use and release acceptance have separate gates.

### PKG-L2-LIVE-FIX

Base II-A a780bbe596ce321ab99bc56febbfbabfd4bb7161. Scope: 4 MiB decoded cap only for the three existing Layer 2 signed GET routes (account, balance, positionRisk); bounded compressed wire limit; no change to Layer 1 cap. Ensure gross/net exposure, effective leverage and open-position count cover all nonzero positions; cached projections remain bounded and secret-free. Regression: approximately 1 MiB, 400 symbols, gzip loopback, off-universe position and rejection above 4 MiB. Re-pin intentionally modified sources and run the three targeted test files. Worker performs offline fix only.

Acceptance gate: after reviewed fix and verified code identity, the Owner performs one foreground account-refresh with a valid read-only grant. Require FRESH account and position snapshots, all-position aggregate correctness and zero credential/UID leakage. Neon issued ACCEPTED_WITH_BOUNDED_SCOPE at a795203. The Owner reported `{"layer2": "FRESH"}` from a foreground read-only probe (USER_SUPPLIED). No automatic retry or follow-on dispatch.

### PKG-II-B1 — Core decision and guardian

Sol WEB issued HOLD_CORRECTIONS_REQUIRED (F01–F06) for original B1 at 4ac46a5. The subsequent integration revision 766489c closes those findings within Neon WEB's offline acceptance scope. Sol confirmation remains pending. Original deliverables follow.
1. Deterministic hard admission plus soft ranking, OpportunityAssessmentV1 and retained rejected samples.
2. Portfolio-aware Fixed-R sizing with Owner limits above, correlation and fees; SIZING_UNAVAILABLE on missing data.
3. Native Hermes open-context model routing (zero/fast/strong tiers), numeric binding/validation, deterministic fallback Card A and direct critical alerts. Reuse native Agent Loop, not a second harness; preserve principal, provider authorization, isolation, bounded cost and truthful usage/delivery status.
4. Lightweight REST Position Guardian: GET-only ordinary and Algo/conditional open-order queries, stop protection, liquidation and missing-protection warnings. Extend route allowlists and approval scope explicitly; no order mutation. Missing/unsupported protective-order data is unknown, not proof of protection or its absence.

Acceptance: real LLM + Feishu + read-only account end-to-end under applicable live grants; Core numerical facts immutable; WATCH/NO_SETUP never upgraded; offline pytest green. No implied trade authorization.

### PKG-II-B2 — Personal workflow and review (Daily-Use MVP)

Offline accepted at 272ee55 (Neon QA-RECEIPT-NEON-PKG-II-B2-20261201). Original deliverables follow.
1. Durable Opportunity Watchlist keyed by episode_id, independent of Event Bus expiry, idempotent WATCH/SKIP/INTENDED_ACTION transitions. Intended action is not an exchange fill.
2. Authenticated two-way Feishu interaction: details, track, skip, manual journal and natural-language market/account/journal query.
3. GET-only incremental exchange history reconciliation: userTrades, income and historical orders, with explicit route/approval expansion, pagination and stable IDs. Link separate exchange observations, manual journal and prospective scorecard; distinguish hypothetical outcomes and realized PnL.
4. Bounded personal trade memory/error notebook, retrieved on demand; no automatic strategy/config changes.

Acceptance: usable daily personal decision-support workflow, truthful provenance and strict realized-versus-hypothetical separation.

### PKG-II-C — Multi-strategy core

Neon WEB accepted the scoped strategy core offline at dccb047 under QA-RECEIPT-NEON-PKG-II-C-20261202 (1,072 passes per mode reported, 10/10 targeted reproduced). Static Factor Registry, confirmed-close 1D/4H Regime Router, abstention, S9 shadow-only Sweep+Reclaim and Squeeze+OI, causal prospective observations and B2-only rollback delivered offline. Squeeze+OI abstains with current uncertified OI feed. Certified causal history remains an operational dependency. No unqualified promotion or realized-PnL claim.

### Deferred intelligence and responsive monitoring

The Owner deferred macro/sentiment IntelligenceEventV1, intelligence daily/weekly reports and WS Sentinel from II-C. Revisit WS Sentinel only after observed REST lag or weight pressure. Historical Algo-order reads are outside B2's three history routes and require separate GET-only authority.

### Product capability checkpoint

| Capability | Delivered scope | Remaining product gap |
|---|---|---|
| Timely monitoring/opportunity detection | I/II-A incremental REST, B2 baseline, B1 triage | Live recurrence and latency evidence |
| Feishu and model analysis | B1 advisory V2/fallback and B2 companion offline | Real native Hermes provider, bidirectional gateway and truthful delivery |
| Account tools | Three core reads, ordinary/Algo open orders and three history routes offline. Owner reported one foreground Layer 2 FRESH result. | Scoped E2E and live permission/route checks. Historical Algo orders as needed. |
| Trading management | B2 watchlist, reconciliation, memory | Real workflow, history coverage and daily-use validation |
| Configurable strategies / regime | C static factor and regime routing and two shadow strategies accepted offline | Certified OI and qualified promotion only |
| Multi-symbol / cross-asset | Configurable 1–10 USD-M symbols | Live universe validation; other assets deferred |
| News and sentiment | Existing market-derived OI/funding context only | External macro/sentiment explicitly deferred; wider intelligence Wave III |

### Wave III / IV — Deferred

Only after stable daily use: richer news/on-chain intelligence and portfolio strategy evaluation; extract cross-asset interface after a specific second market is selected. No current implementation burden.

## 3. Non-negotiable boundaries and open verification

Keep frozen B2/clock guard, causal evidence, separate stores, explicit credentials and GET-only account routes, no trade/order mutation, four-package dependency direction, native Hermes, resource bounds, secure storage and no secret disclosure. II-FIX closes F01–F06 offline. Live operating safeguards still require verification under the applicable grants. Retain each receipt against its reviewed revision. Only the named task and current applicable grant authorize execution. See [PROJECT_STATE](PROJECT_STATE.md) and [ACTIVE_QUEUE](ACTIVE_QUEUE.md).
