# QUANT — Owner Product Roadmap V2.1

**Effective:** 2026-12-01 UTC. **Authority:** Owner decisions supplied in the current project conversation; converged roadmap reference QA-SOL-NEON-PRODUCT-ROADMAP-FINAL-20261201 as cited by the dispatched fix task. This is the normative product/design baseline, not a new execution grant. PROJECT_STATE and ACTIVE_QUEUE govern observed status and task admission.

## 1. Owner decisions (supersede conflicting earlier peer recommendations)

- Configurable per-trade Fixed-R risk: 2% default, configurable 2–4%, hard ceiling 4%. Aggregate portfolio risk: 6% default, configurable 6–10%, hard ceiling 10%. These are risk budgets, not position notional, margin or leverage targets. Use account equity, protective stop distance, fees and correlation-aware portfolio checks; do not silently substitute missing risk inputs. Return SIZING_UNAVAILABLE when required inputs are unavailable. No order execution.
- Ordinary deterministically admitted opportunities must not be lost because an LLM times out, fails, returns unusable output or exhausts its budget. Send the deterministic Card A with LLM_UNAVAILABLE / DETERMINISTIC_FALLBACK. Critical position/risk alarms bypass the model and are delivered immediately. This supersedes prior LLM-success-only delivery recommendations; it does not bypass deterministic eligibility, freshness, authorized delivery, deduplication or revocation controls. WATCH and NO_SETUP cannot be promoted to EXECUTABLE by the model.
- Owner authorizes disclosure to an authorized model of all relevant non-private market information, sanitized account risk summaries, positions, open orders and trade journals. Never expose API keys, secrets, HMAC signatures, tokens, raw UID, email or other private identifiers. Enforce redaction at the boundary including errors/logs; the data-scope decision is not a grant to activate a live provider, send to an unapproved recipient, read credentials or broaden account permissions.
- Adopt Sol R01–R04: full-portfolio aggregates include all nonzero positions, including off-universe symbols; protective-order reads include both ordinary and conditional/Algo open orders; durable watchlist state is independent of Event Bus TTL; exchange observations, manual journal and prospective scorecard remain distinct sources joined by stable IDs, not forced into one physical database.

## 2. Execution sequence

Development sequence: PKG-L2-LIVE-FIX → II-B1 → II-B2 → II-C → II-FIX → P1-B component drill → regime suite → P0/P1 → G0 consolidation. G0 is accepted offline at 69bd108. G2 is accepted offline and fast-forwarded at d90b7810. G1 closeout, G3 operational qualification, and G4 preregistration retain separate gates. G5 remains deferred. See [ACTIVE_QUEUE](ACTIVE_QUEUE.md) for task admission.

### PKG-L2-LIVE-FIX

Base II-A a780bbe596ce321ab99bc56febbfbabfd4bb7161. Scope: 4 MiB decoded cap only for the three existing Layer 2 signed GET routes (account, balance, positionRisk); bounded compressed wire limit; no change to Layer 1 cap. Ensure gross/net exposure, effective leverage and open-position count cover all nonzero positions; cached projections remain bounded and secret-free. Regression: approximately 1 MiB, 400 symbols, gzip loopback, off-universe position and rejection above 4 MiB. Re-pin intentionally modified sources and run the three targeted test files. Worker performs offline fix only.

Acceptance gate: after reviewed fix and verified code identity, the Owner performs one foreground account-refresh with a valid read-only grant. Require FRESH account and position snapshots, all-position aggregate correctness and zero credential/UID leakage. Neon issued ACCEPTED_WITH_BOUNDED_SCOPE at a795203. The Owner reported `{"layer2": "FRESH"}` from a foreground read-only probe (USER_SUPPLIED). No automatic retry or follow-on dispatch.

### PKG-II-B1 — Core decision and guardian

Sol WEB issued HOLD_CORRECTIONS_REQUIRED (F01–F06) for original B1 at 4ac46a5. The subsequent integration revision 766489c closes those findings within Neon WEB's offline acceptance scope. Sol confirmed F01/F02 statically and F03 offline wiring; remaining F04–F06 recheck is open. Original deliverables follow.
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

Neon WEB accepted the scoped strategy core offline at dccb047 under QA-RECEIPT-NEON-PKG-II-C-20261202 (1,072 passes per mode reported, 10/10 targeted reproduced). Static Factor Registry, confirmed-close 1D/4H Regime Router, abstention, S9 shadow-only Sweep+Reclaim and Squeeze+OI, causal prospective observations and B2-only rollback delivered offline. The later regime suite at 4d48c8b adds Trend Pullback, an immutable ten-pair 1D/4H matrix and a synthetic-only routing seam; all three remain SHADOW_ONLY. Squeeze+OI abstains with current uncertified OI feed. Certified causal history remains an operational dependency. No unqualified promotion or realized-PnL claim.

### Deferred intelligence and responsive monitoring

The Owner deferred macro/sentiment IntelligenceEventV1, intelligence daily/weekly reports and WS Sentinel from II-C. Revisit WS Sentinel only after observed REST lag or weight pressure. Historical Algo-order reads are outside B2's three history routes and require separate GET-only authority.

### Product capability checkpoint (accepted audit baseline)

The architecture audit at 766489c was accepted offline; its 11-domain maturity baseline is retained, not silently upgraded by G0. L0 unbuilt, L2 offline verified, L3 live partial, L4 daily-use ready. No L4 yet.

| Capability | Maturity baseline | G0 improvement / remaining qualification |
|---|---|---|
| Market perception | L3 | Incremental REST + nominal plan; bounded cold scan; recurrence, warm-cache and universe qualification open |
| Model analysis | L3 | V2 typed refs, metered tokens, fallback; native production wiring and sustained budgets open |
| Feishu interaction | L3 | Signed callback seam, durable outbox; real authenticated inbound round trip open |
| Account understanding | L3 | Core FRESH, NORMAL/ALGO R2 OK, individual history SYNC_COMPLETE; aggregate verdict and standing authorization open |
| Trade management | L2 | Full journal lifecycle, daily/weekly attribution, read projection; real linked fills/cost coverage open |
| Risk management | L3 | Fixed-R and Guardian; independent cadence, nonzero protection, pending exposure and input qualification open |
| Strategy runtime | L2 | S9 and cycle lineage; B2 sole eligible; S9 default-off |
| Dynamic strategy | L2 | Three shadow families; certified OI and empirical qualification open |
| Scientific feedback | L2 | Matched prospective comparison; actual causal economic qualification open |
| Market intelligence | L0 | Deferred macro/sentiment/IntelligenceEventV1 |
| Multi-market | L0 | USD-M configurable symbols only; second venue deferred |

### G0–G5 forward gates (proposed planning; no operating authority)

| Gate | Scope and acceptance boundary |
|---|---|
| G0 — Consolidation | Offline accepted 69bd108, P0/P1 parents retained, 1127 tests/mode, frozen paths unchanged; not deployment |
| G1 — Read-only qualification | Step 2 aggregate discrepancy reconciled as a probe enum mismatch. Static CA pin, route semantics, natural nonzero-position protection and real history attribution remain gated under exact grants. |
| G2 — Native daily-use runtime | ACCEPTED_OFFLINE and fast-forwarded to d90b7810. Native Hermes V2, authenticated Feishu callback/text ingress, independent lightweight Guardian, release identity, default-off controls and bounded rollback. 39-GET three-symbol default, 63-GET five-symbol opt-in. |
| G3 — Operational qualification | Path B (`PKG-G3-STATIC-CA-5SYM-PREFLIGHT-PLAN-20261202`) is OWNER_AUTHORIZED / RUNNING for offline planning. The prior planning baseline proposed a seven-day, three-symbol window. Path B is evaluating five-symbol preflight. Operational qualification requires separate authorization and measures cadence, freshness, actual weights, breaker recovery, provider cost/latency, human callbacks and natural opportunity/position evidence. Absent scenarios remain NOT_VERIFIED. |
| G4 — Scientific qualification | OI provenance and preregistration design ACCEPTED_DESIGN_ONLY, with four non-blocking pre-enrollment notes. Verify point-in-time timestamp and unit semantics and causal execution tape, and secure Owner approval before enrollment. |
| G5 — Wave III/IV | Defer intelligence and second market until stable daily use; WS only after measured REST bottleneck |

### Wave III / IV — Deferred

Only after stable daily use: richer news/on-chain intelligence and portfolio strategy evaluation; extract cross-asset interface after a specific second market is selected. No current implementation burden.

## 3. Non-negotiable boundaries and open verification

Keep frozen B2/clock guard, causal evidence, separate stores, explicit credentials and GET-only account routes, no trade/order mutation, four-package dependency direction, native Hermes, resource bounds, secure storage and no secret disclosure. II-FIX closes F01–F06 offline. Live operating safeguards still require verification under the applicable grants. Retain each receipt against its reviewed revision. Only the named task and current applicable grant authorize execution. See [PROJECT_STATE](PROJECT_STATE.md) and [ACTIVE_QUEUE](ACTIVE_QUEUE.md).

## 4. v1.3 scientific enhancement and personal advisory roadmap (current overlay)

Joint review CONCUR_WITH_AMENDMENTS under QA-RECEIPT-NEON-PROPOSAL-G4R-V2-20261202; Wave 1 adopted by the Owner per sealed handoffs. This overlay supersedes the earlier zero-weight warm-up proposal and permanent exclusive B2 routing as a future design constraint, not current live eligibility.

| Package / milestone | Scope | Gate |
|---|---|---|
| W1 Engine Core | 64/96/168/64/64 finalized bars (1D/4H/1H/15m/5m), 39 GET/57 weight or 63 GET/93 weight; B2 exact 32-bar slice; four-dimensional sparse Router V2; 4-12h / 24-48h / 72-120h lanes | dc19a9f3 ACCEPTED_OFFLINE; full integration tests pending |
| W1 Risk and Card R2 | STANDARD 2%/6% and proposed CONSERVATIVE_PILOT 0.25%-0.5%/1%-2%; hard ceilings 4%/10%; cross-horizon conflict and sequential reservation, pending exposure, lifecycle, qualification badges and trusted local policy | a3c5362 Worker delivered; Sol QA pending |
| W1 Research Replay R2 | Donchian+ATR baseline, common-horizon attribution, causal partition binding, modeled fees/funding and bar replay | f0561a5 Worker delivered; Sol QA pending; not observed-cost evidence |
| W2 Unified Takeover and Release | Reconcile branches/pins, full dual-mode tests including Radar, native Hermes/Feishu integration, exact release/rollback identity, default-off advisory policy | planned, exact Owner grant required after R2 QA |
| SCI-01 | Mechanism failure diagnosis and prioritized experiments | report-only authorized, no empirical outcomes |
| Stage 2/3 and G3 | Chosen release, protected static CA/config, separate scoped preflight, actual human round trip and 7-day operational evidence | pending applicable grants; absent natural scenarios NOT_OBSERVED |

L1 engineering qualification is not L2 personal advisory authority; L2 explicit opt-in and economic-status disclosure are not L3 economic qualification. No new strategy becomes EXECUTABLE or orders enabled by a badge. Retain Frozen B2 as reference and rollback. Keep Study 1 unchanged and separate multi-horizon Study 2 (at least 120h purge/embargo, execution delay accounted for). ARCH-01 and G5 remain deferred.
