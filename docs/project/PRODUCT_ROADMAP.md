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
| W1 Engine Core | 64/96/168/64/64 finalized bars; 39 GET/57 weight or 63 GET/93 weight; exact B2 32-bar slice; four-dimensional Router V2 and three horizons | dc19a9f3 accepted offline and integrated |
| W1 Risk and Card R2 | STANDARD 2%/6%, CONSERVATIVE_PILOT support 0.25%-0.5%/1%-2%, hard ceilings 4%/10%; sequential reservation and authoritative metadata | integrated at e447fa74, offline accepted; active policy not re-read |
| W1 Research Replay R2 | Donchian+ATR baseline, partition and common-horizon attribution, modeled costs | f0561a5 integrated; BAR_MODELED_REPLAY only |
| W2 Unified Takeover and Release | Unified default-off horizon advisory, native Hermes/Feishu, release and rollback | e447fa74 ACCEPTED_OFFLINE, 1215/1215 per mode; installed |
| SCI-01 | Mechanism failure diagnosis and prioritized experiments | ACCEPTED_DESIGN_ONLY; no empirical outcomes |
| Stage 2/3 and G3 | Live five-symbol recurrence and independent Guardian; actual delivery, human interaction and 7-day evidence | timers active; early observations only, G3 NOT_QUALIFIED |

L1 engineering qualification is not L2 personal advisory authority; L2 explicit opt-in and economic-status disclosure are not L3 economic qualification. No badge grants trade execution. Retain Frozen B2 as control and rollback. Keep Study 1 unchanged and Study 2 separate (at least 120h purge/embargo and applicable execution delay). G5 deferred; ARCH-01 report-only has now been delivered.

## 5. Prior post-release priorities (2026-12-02 snapshot)

1. Operational reliability: review Guardian failed starts, actual candidate-to-Card A delivery receipts, human-origin Feishu ingress and authority binding. Do not confuse a successful service exit or NO_SETUP with end-to-end proof.
2. EXP-0: independent design QA, then separately authorize synthetic admission/funnel implementation and outcome-free coverage if approved. No early empirical search.
3. ARCH-01: independently review three minimal reversible optimization proposals. Only implement separately approved packages preserving byte replay, four-package boundaries and native Hermes.
4. G3 qualification: record cadence, data quality, cache/weight, Guardian, provider cost and delivery; absent natural cases remain NOT_OBSERVED. G5 deferred.

## 6. Earlier three-lane continuation (2026-12-03 morning snapshot)

| Priority | Lane | Next defensible gate |
|---|---|---|
| P0 | Operational reliability | Guardian diagnostic and P0 correction review, sanitized classification, fail-closed snapshot retention, v2 cache rollback, durable candidate custody and exact regression reconciliation; separate release/live proof |
| P0 | ARCH+EXP-0 qualification | Preserve afbf62d9 and main e447fa74; clarify T1 preflight contract; same-SHA native WSL full 1,289-node editable and wheel gates plus manifest; no claim of v1.3.1 release before success |
| P1 | CLIENT-01 | Sol cross-family QA of unified premium V4 card, deterministic geometry and risk, native Runs and update/callback boundaries; then authorized pin/runtime integration; keep current dual-card compatibility and default-off live update |
| P1 | EXP0A science | Neon QA of synthetic causal adapter; independent real-data admission design, authoritative source/runner identities, full outcome-free denominator, no fabricated B2/Sweep/liquidity/OI inputs; Part B and empirical trials separately gated |
| P1 | v1.4 onboarding | Neon QA static two-file preflight; no auto-registration, runtime evaluator or dispatch change; no new eligible strategy |
| P1 | G3 personal pilot | Actual current authorization and recurrence, Guardian reliability, real candidate delivery/human interaction and natural protection evidence; no fabricated trade |
| P2 | G5 | Deferred |

Do not require successful empirical Alpha for offline engineering QA, and do not infer economic eligibility from engineering tests or live timers. All candidate merges, fixes, full gate reruns, operational changes and empirical runs require applicable task authority.

## 7. Science-first v1.4 continuation (current contract-supported overlay)

CONVERGENCE-SOL-NEON-V14-SCIENCE-FIRST-20261203 is the authorization reference in all three sealed SCI-02 task prompts. Full standalone joint review is not locally verified; the current overlay records the actual task contracts rather than reconstructing unseen amendments.

| Lane | Current stage | Next gate |
|---|---|---|
| A | afbf62d9 final WSL 1289/1289 each mode, release manifest verified; supplied acceptance | Retain immutable candidate, no main FF until authorized integration |
| B | 2dc7373 durable, 136 pass/3 fail | Neon review, bounded regression/pin correction, migration rollback and live protection proof |
| C | a59cf916 runtime offline delivered, 373 pass/2 fail/12 deselected | Sol QA; semantic A/C delivery reconciliation and release pins later |
| SCI-02A | Round 1 synthetic, base 016582e | VerifiedTape causal publication, exact attrition/ER diagnostics, disposition contract for Core/Radar |
| SCI-02B | Round 1 report-only, base afbf62d9 | Lock proposal for Study 2, feasibility vs power, falsifiable mechanism hypotheses and finite decision matrix |
| SCI-02C | Round 1 synthetic, base afbf62d9 | Common-entry/exit conformance, cost and portfolio attribution using existing replay |
| Final integration | FINAL-INTEGRATION-ABC-SCI proposed | Review outputs and scientific gate decisions, minimal approved implementation only, complete regression/manifest and separate Owner release authorization |

SCI-02B must align a seven-calendar-day one-wave time box and Guardian P0 emergency A+B escalation (>10% verified failure rate or live protection blind spot). Treat escalation as a decision trigger, not an automatic deploy; absence of new failure-rate evidence is not recovery. Preserve Study 1, Stage 2A versus 2B separation, prospective power and trial ledger. Any later Gate R3 original EXP-1 enrollment requires explicit authority and reconciled +3 accounting; current M_global remains 19. No research thresholds or exits silently transferred to production. G3 remains open; G5 deferred.

## 8. v1.4 three-wave strategy-line closeout (2026-12-03 planning overlay)

The Owner-supplied Neon/GPT plan targets one seven-day closeout window ending `2026-12-10 UTC`. The detailed canonical package plan is [V14_THREE_WAVE_STRATEGY_EXECUTION_PLAN_20261203](V14_THREE_WAVE_STRATEGY_EXECUTION_PLAN_20261203.md). This overlay changes sequencing, not Owner Roadmap V2.1 product decisions or execution authority.

| Wave | Packages | Objective | Exit gate |
|---|---|---|---|
| Wave 1 — parallel engineering and safety clearance | W1-A SCI-02 DEV bridge; W1-B trial ledger V2 + protocol addendum; W1-C Guardian + CLIENT-01 QA | Close A1/A2/A3/A5 research bridge, atomic trial accounting and operations blockers on mutually exclusive write sets | W1-A and W1-B opposite-family QA accepted; W1-C Guardian/CLIENT-01 reviews closed; one consolidated cross-contract closeout |
| Wave 2 — blinded feasibility and operations pre-integration | W2-A Gate R1/R2; W2-B ABC operations pre-integration | Measure outcome-blind funnel/sample feasibility without consuming a trial; prepare offline A+B+C candidate | W2-A feasible or explicitly INCONCLUSIVE; W2-B clean candidate with pins, dual-mode regression and rollback |
| Wave 3 — separately authorized EXP-1 and final integration | W3-A Gate R3 EXP-1 Stage 2A; W3-B FINAL-INTEGRATION-ABC-SCI | Run only the separately authorized +3 EXP-1 Stage 2A enrollment and close the operations release | Gate R3 decision or Day-7 `NO_STRATEGY_CHANGE`; full WSL dual-mode suite and release manifest; final Owner release authorization |

### Sequencing and design constraints

- W1-A requested route: T3 Codex Sol High/Max, Neon independent QA. W1-B requested route: T3 AGY-B Neon High/XHigh, Sol independent QA. W1-C uses Neon for Guardian audit and Sol for CLIENT-01 QA. Actual provider model/effort must be reported separately from the request.
- W1-A and W1-B are mutually exclusive by exact file path; W1-C is outside `quant_research`. Reconcile the observed W1-A `simple_baseline.py` extra path and missing `test_v14_sci02_dev_bridge.py` before treating its current merge base as a compliant package candidate.
- W1-A A3 `PURE_RANGE` / `DRIFTING_RANGE` and W1-B preregistered A3 must be one identical definition. Preserve the original `567aa5d1` addendum and append R2 only.
- W2-A is outcome-blind and does not change `M_global=19`; W3-A may reserve `S2-EXP1-S01..S03` (+3 to 22) only after a separate Owner Gate R3 authorization and successful atomic reservation.
- The supplied W3-A plan calls for a four-branch decision matrix but names only three dispositions. Define the fourth branch in the sealed task contract before Gate R3.
- The Day-7 timeout default is `NO_STRATEGY_CHANGE`. Unfinished research continues offline; it does not block an otherwise independently qualified operations release. It does not waive Guardian, CLIENT-01, regression, manifest, rollback or final Owner authorization.
- Frozen B2 remains the control/rollback reference; Study 1 remains unchanged; `HOLDOUT=LOCKED`, `F2-B=CLOSED`, `DSR increment=0`, `TRADE=DISABLED`, `S9=DEFAULT_OFF`. No automatic promotion or runtime strategy activation.

The currently observed v1.4 source state is a W1-A base merge at `a46c82cc`, W1-B worktree at `afbf62d9`, Guardian candidate `2dc7373`, and CLIENT-01 candidate `a59cf916`. See [PROJECT_STATE](PROJECT_STATE.md) and [ACTIVE_QUEUE](ACTIVE_QUEUE.md) for evidence-backed statuses. This roadmap overlay does not dispatch tasks.

## 9. Current recovery and closeout sequence (2026-12-03 12:14 UTC)

W1-A/B merged, W1.5 projector accepted by supplied reference. W2-A first blind run failed Stage 0 on +1..16 ms archived funding jitter; W1.5B 2772cbe synthetic correction 261 PASS, Neon QA pending. Recover with fresh Owner W2 grant after QA, then R1/R2 feasibility. Guardian 6a0259c 139 PASS pending QA/rollback, CLIENT-01 a59cf916 Sol QA not reverified; W2-B blocked. W3-A separate R3 admission and W3-B release remain gated; Day-7 NO_STRATEGY_CHANGE remains default if research incomplete. R4.3 balances substantive work across Codex/AGY-A/AGY-B. No change to installed v1.3.0 or scientific eligibility.

## 10. Pragmatic quality governance & Owner-confirmed trading extension (`TRADE-01`, 2026-12-03 12:56 UTC)

Adopted per Owner direction and `PLAN-QA-SOL-NEON-V14-TRADE01-20261203` (superseding the read-only-only product restriction for future offline implementation while keeping live trading disabled by default):

- **Product Scope Expansion (`TRADE-01`):** Add complete human-in-the-loop trading execution before the final general release — Opportunity-card position opening, Market/Limit entries with Owner-editable price/quantity, add/reduce/close position, amend/cancel pending orders, multi-target TP/SL creation/replacement, Position & Order Feishu cards, natural-language `TradeIntentV1` drafting via native Hermes, exchange reconciliation, and actual fill-to-journal linkage. See [TRADE_EXECUTION_CONTRACT](../architecture/TRADE_EXECUTION_CONTRACT.md) for the frozen shared interface, 10-property SQLite state machine, and `TRADE-01A/B/C/INT` write sets.
- **Release Target for `TRADE-01`:** `TRADE_IMPLEMENTED=TRUE`, `TRADE_OFFLINE_QUALIFIED=TRUE`, `TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`, `LIVE_TRADING=FALSE`, `AUTONOMOUS_TRADING=FALSE`. Real trading activation and credential setup remain a separate post-release Owner decision. Autonomous AI trading, automatic strategy execution, automatic leverage/margin changes, autonomous trailing-stop edits, transfers/withdrawals, and non-Binance venues remain deferred.
- **Operational Priority (`P0-A`):** Observed Guardian live exit failure rate (`31/120 = 25.83% > 10%`) elevates bounded `A+B` emergency release evaluation (`afbf62d9` + `6a0259c1`) ahead of `EXP-1` and `TRADE-01` completion; do not delay urgent operational stability fixes for incomplete product/science lanes.
- **Pragmatic Governance:** Use package-level Owner authorization, incremental diff review, accepted-commit reuse, and bounded within-package retry for offline engineering; never block releases on cosmetic lint/format or unrelated host wall-clock jitter. Retain hard boundaries on real-order submission, trial enrollment, Holdout access, deployment, and live trading activation.

## 11. Current four-lane delivery path (2026-12-03 21:25 UTC+08:00 supplied plan)

P0-A emergency A+B release qualification and deployment decision proceeds independently of P0-B research and P1-A product extension. P0-B R2 reported 5/7 admitted; complete Neon/Sol QA and choose R3, at most one permitted pre-outcome RH-1 rerun, or NO_STRATEGY_CHANGE at insufficient feasibility/Day-7 cutoff. P1-A closes the unchanged CLIENT-01 regression, then uses one Owner package-level grant for offline TRADE-01A/B/C on Codex/AGY-A/AGY-B respectively. P1-B performs TRADE-01-INT and FINAL-INTEGRATION-ABC-SCI-TRADE with one pin reconciliation and full WSL dual-mode/manifest release gate. Release keeps trading disabled and keys unconfigured; separate post-release activation decision. See PROJECT_STATE section 22 and the three-wave plan section 10. No execution authorization from this overlay.

## 12. Final master plan and SCI-03 research workshop

The [Final Master Blueprint](V14_MASTER_FINAL_PLAN_20261203.md) adds P0-C SCI-03 before final general-release integration. Read-only scientific workshop (strategy mechanisms, factors, regime learning, ML/DL and execution/portfolio) is required to produce an independently accepted research decision, not a profitable new strategy. See [SCI-03 execution contract](../architecture/SCI03_SWARM_EXECUTION_CONTRACT.md). Phase B optional, separately authorized; no Holdout or live trading. P0-A emergency release remains independent. P1-A TRADE-01 remains offline only with live mode disabled and no key; reuse CLIENT-01 and four packages. At Day-7 science cutoff, retain frozen B2 and carry unqualified candidates to v1.5. This planning overlay supersedes section 11 sequencing; it grants no execution authority.

## 13. v1.5 Science-First Roadmap & Opportunity Attribution / Adaptive Exit Research (2026-12-04)

Following host deployment of v1.4 (`e0ed3b05`), development shifts from infrastructure build-out to a science-first v1.4.x / v1.5 program (`PLAN-SOL-NEON-V15-SCIENCE-FIRST-ROADMAP-20261204`, Neon cross-audit `RECEIPT-NEON-SOL-V15-SCIENCE-FIRST-ROADMAP-20261204 = CONCUR_WITH_AMENDMENTS`):

- **v1.4.x Offline Engineering Tracks (0 trials, common base `e0ed3b05`):**
  - **Track A (`PKG-V15-RESEARCH-FOUNDATION`, Codex High / Neon QA):** `A1` (adverse funding stress scaling, Tier 3 all-taker, MTM daily returns, effective-day DSR — directly unblocking `H1`) + `A2` (causal funding & OI unit repairs for dependent strategies).
  - **Track B (`PKG-V15-ADAPTIVE-ROUTER-CORE`, AGY-A High / Sol QA):** Pure-stdlib `regime_router_v3` (`V3-Core` passive shadow; resolves `rolling_cache.py` `1d=45` vs `WARMUP_V3=64` live cache boundary explicitly).
  - **Track C (`PKG-V15-STRATEGY-SCORING-CORE`, AGY-B High / Sol QA):** `OpportunityScoreV2` and versioned candidate specs against a frozen `RegimeSnapshotV3` protocol (zero overlap with Track B).
- **v1.5 Scientific Hypotheses (`SCI-03 H1–H4`, proportional `L1–L4` validation applied uniformly to B2 and new candidates):** `H1` (new reduced two-arm family: Donchian 96h + RH1 Swing Short 48h), `H2` (`PURE_RANGE` Sweep 12h/24h + Price-only Squeeze 48h), `H3` (Router V3 & ScoreV2 incremental telemetry/ablation), and `H4` (conditional lightweight Rung 1 L2 logistic continuous ranker).

### Opportunity Attribution & Adaptive Exit Research (`REPORT-V15-SCI-EXIT-ATTRIBUTION-20261204`)

**Status:** `PROPOSED_FOR_V15_RESEARCH` (Priority P1; zero production change, zero empirical trial burn).

- **Observed Production Funnel Bottleneck (`EXPLORATORY_EVIDENCE`):** Across 59 ACKed production Feishu cards (`36` `NO_SETUP`, `21` `WATCH`, `6` structurally triggered `WATCH`, `2` `INVALID`, `0` `EXECUTABLE`), all `6/6` structurally triggered opportunities failed final qualification. Dominant rejection reasons: TP1 after-cost R:R insufficient (`6/6`), first-obstacle room insufficient (`5/6`), outside entry zone (`2/6`), adverse 5m momentum (`1/6`), reference liquidity insufficient (`1/6`).
- **Exploratory Bar-Modeled Counterfactuals (not alpha evidence):** Using causal confirmed support as target, original structural invalidation as stop, next 5m open entry, 6h cap, and 5 bps taker + 1.5 bps slip/side + conservative funding, 5 modeled runs (with 1 SOL excluded for wrong-side target; overlapping BTC runs share the same market move) yielded `+0.12R` to `+1.17R` (`+0.432%` to `+3.102%`). This identifies fixed-R target vs first-obstacle rigidity in Frozen B2 (`1.25R / 1.85R / 2.60R` fixed targets, `50%/30%/20%` partials, 6h cap) as a high-leverage research target before expanding strategy count.
- **Three Prioritized v1.5 Workstreams:**
  1. **`SCI-EXIT-01` (Opportunity Funnel Attribution):** Quantify attrition across confirmation latency/entry timing, entry-zone rejection, structural stop width, fixed-R target geometry, support/resistance obstacles, and friction/funding; separate directional accuracy from economic viability.
  2. **`SCI-EXIT-02` (Structure-Adaptive Exit):** Matched-entry, equal-initial-risk 4-arm comparison: Arm A (Frozen B2 fixed-R staged exits), Arm B (causal support/resistance targets), Arm C (staged exits + breakeven + ATR trailing), Arm D (structure-based targets + regime-adaptive ATR trailing). Evaluate structure-plus-ATR stops separately from target changes; never relax R:R gates merely to boost trade frequency.
  3. **`SCI-EXIT-03` (Standardized Holding Horizon & Prospective Scorecard):** Replace unequal 5m/15m/55m historical scorecard windows with standardized forward horizons — Intraday (`1h / 4h / 6h / 12h`), Short swing (`24h / 48h`), Medium swing (`72h / 96h / 120h`) — separating MFE/MAE, modeled exit return, hold duration, expiry, and censoring, with episode deduplication and overlapping/correlated-move accounting.
- **Core Research Question & Stopping Discipline:** Evaluate whether improved entry timing, risk geometry, and structure-adaptive exits convert correctly identified market moves into economically viable opportunities without sacrificing after-cost expectancy, drawdown, tail risk, or OOS robustness. Retain Frozen B2 as operational control; require separate Owner authorization and trial-ledger reconciliation before any outcome-bearing run (`M_global=19`, `DSR_INCREMENT=0`, `HOLDOUT=LOCKED`, `TRADE_MODE=DISABLED`).

## 14. Delivery refinement: v1.5 foundation, adaptive exits and v1.4.x client polish

The preceding science-first roadmap remains the design baseline. Track A d7c84dc and Track B 26ad71b are delivered pending independent QA. AGY-B delivered CLIENT-02 polish cb5da34 instead of the proposed Track C scoring package in this observed batch. Preserve Track C as planned; check existing authority before any launch. H1 critical path is accepted A1 + preregistration + empirical grant; B/C and UI are independent lanes. No new scientific gate is introduced here.

REPORT-V15-SCI-EXIT-ATTRIBUTION-20261204 evidence detail (historical 2026-12-04, UTC+08:00): 59 provider-ACKed unique cards, 36 NO_SETUP, 21 WATCH (6 TRIGGERED subset), 2 INVALID, zero EXECUTABLE. Five completed historical MFE/MAE observations, sixth expired. Original B2 scorecard starts at the next complete 5m bar and ends at common expiry: 55m for 14:00, 15m for 14:40, 5m for 14:50, zero for 14:55. These are not comparable holding horizons or realized return; all six original TP sets UNESTABLISHED. B2 six-hour horizon is a plan/cost horizon, not proof of a live timed exit.

Exploratory counterfactual: next complete 5m open with modeled adverse entry slippage, original structural invalidation stop, original causally confirmed first support target, 6h maximum, 5 bps taker and 1.5 bps slip each side, adverse funding on crossing, conservative stop-first if simultaneous. Results computed in prior read-only inspection, not rerun in this sync:

| Signal | Entry | Target | Stop | Hold to 5m close | Net return | Net / geometric risk |
|---|---:|---:|---:|---:|---:|---:|
| BTC 14:00 SHORT | 51744.20 | 50818.90 | 53900.40 | 110m | +1.6744% | +0.4018R |
| SOL 14:00 SHORT | 67.05 | 67.35 | 70.20 | no entry | n/a | n/a |
| BTC 14:40 SHORT | 52507.10 | 50818.90 | 53900.40 | 70m | +3.1023% | +1.1691R |
| SOL 14:40 SHORT | 68.21 | 67.35 | 70.20 | 10m | +1.1466% | +0.3930R |
| BTC 14:50 SHORT | 51417.20 | 50818.90 | 53900.40 | 60m | +1.0494% | +0.2173R |
| SOL 14:55 SHORT | 67.72 | 67.35 | 70.20 | 5m | +0.4317% | +0.1179R |

These five modeled exits deliberately bypass original entry eligibility for diagnostic purposes; overlapping BTC signals reuse the same move. No realized trades, independence, expectancy or alpha claim. Fixed 1.25 geometric R comparison: BTC/SOL 14:00 time exits +1.1712%/+0.6510%, BTC 14:40 TP +3.2041% at 70m, other three censored by local data cutoff 20:30. No extrapolation of missing outcomes. The diagnostic is exploratory and informs new preregistration, not an untouched test set. No changes to the previously recorded trial count.

Research sequencing: SCI-EXIT-01/03 A1 helpers now support first-rejection attribution and 1/4/6/12/24/48/72/96/120h forward observations, earliest episode entry, separate excursions/forward returns/exits/holding/censoring. Review first-rejection versus overlapping blockers and actual comparable coverage before empirical use. SCI-EXIT-02 retain the four arms from section 13, isolate target vs stop vs trail effects with matched initial risk and common entry, distinguish a faithful B2 eligibility comparison from a forced-entry exit-only baseline. Define causal support/resistance buffers, wrong-side/no-target handling, partial fills and gap/same-bar policy before outcomes. No automatic lowering of qualification thresholds or promotion from selected examples. Compare after-cost expectancy, capital efficiency, tail risk and regime/OOS robustness. Use existing exit contracts instead of redundant infrastructure.

Operational lane: CLIENT-02 polish is an isolated 290-PASS delivery (not yet installed); verify deterministic V4 rendering without AI, meaningful summary, price formatting, 4H return causal source and actual native advisory delivery. Retain separate Hermes session/memory vs QUANT fact-store design. Product and research may progress independently within current authority.

## 15. v1.5 convergence after H1 S01 and CLIENT-03B (2026-12-05)

Read [PROJECT_STATE](PROJECT_STATE.md) section 26 and [ACTIVE_QUEUE](ACTIVE_QUEUE.md) section 12 for current status. The earlier v1.4 and Wave 1 execution plans are historical. Owner selected bounded Option B; Neon cross-audit RECEIPT-NEON-SOL-V15-CLIENT03C-NATIVE-AI-ADVISORY-20261205 concurs with amendments: one coherent AI-fix package rather than three overlapping lanes; minimal sealed evidence; one consolidated Stage 2 offline integration, then one separately authorized bounded release/canary/plugin switch.

- Stage 2 delivered at d054f95; five exact accepted tips verified. Worker reports 1227 full phase02 editable and 281 targeted wheel PASS. Sol integrated QA pending; verify semantic G6/V5 merge and six test-file reconciliations, strict Option B, source/cache/UI pins. No new package abstraction.
- Release after QA: immutable artifact identity, rollback, native backend and verified latency/token/accounting, plugin switch quant-s5 -> quant-s5-daily-use (never co-enable), genuine model-to-card receipt and Owner mobile screenshot. Preserve deterministic fallback and trade disabled. Exact live configuration and release authorization not established by planning.
- Science: H1 S01 96h Stage 2A L2 FAIL (-0.065854R WF expectancy, 313 fills); do not promote. S02 exact-cut comparison L1 INCONCLUSIVE (1 pair vs 60). Do not spend another trial to tune exposed results; any revised pairing requires a new preregistered identity and explicit scope. H2 and SCI-EXIT-02 remain useful next research paths. H3 passive V3/ScoreV2 observation is independent of new outcome research. H4 original Donchian-dependent condition failed; defer training.
- Maintain proportional L1-L4 validation, no L4 sample threshold forced onto exploratory L2, no retroactive weakening. The counted trial baseline is now 20, cumulative DSR increment +1 since 19. No new trial in engineering integration. Separate production coverage (five symbols) from research qualification (BTC/ETH/SOL). Frozen B2 remains engineering control, not proven alpha.

## 16. v1.5.1 runtime and v1.5.2 client / Wave B convergence (2026-12-06)

Current status: [PROJECT_STATE](PROJECT_STATE.md) section 27, [ACTIVE_QUEUE](ACTIVE_QUEUE.md) section 13. Stage 2 is closed offline and deployed/superseded by fae80a2; no new full integration needed merely to repeat prior QA.

Product lane: prioritize verified AI delivery and compact, financially correct V5.2 cards. Single-screen decision first: symbol/direction/status, timestamp, primary blocker or qualification, entry/stop, valid targets and net R, risk/sizing status and next condition in L0; collapse technical analysis and audit. Market overview prioritizes breadth, five-symbol radar and primary focus. State-adaptive WATCH/EXECUTABLE/INVALID/NO_SETUP/inspection, explicit missing data, price precision, light/dark and narrow-screen support. Avoid raw reason codes, duplicated unavailable blocks, and claims of fill or guaranteed loss. Existing V5.1 inspection delivery is not Owner viewport acceptance.

CLIENT-05 independent designs bac0a6c and 5a28908 should be reviewed separately before Owner comparison. Compare native payloads, L0/L1/L2, measured browser approximations, exact gross/net R basis and full-precision weighted exits, 6h B2 planning/holding cap vs 4-12h lane, point-in-time OI/spread provenance, explicit AI pending/fallback, callback authentication/dedup/revision and linked response fallback. Verify actual Feishu mobile rendering, action relay and in-place update separately. Do not automatically merge alternatives or expand trade authority. Token issue: actual completed native run had aggregate output 1529 and reasoning 1231 vs visible cap 512; evaluate explicit visible counters, aggregate limit and labeled visible estimates without treating subtraction as authoritative or weakening schema/numeric gates. The two lanes differ in unknown-usage policy; independent QA and Owner choice required.

Science lane: Wave B correction and blind feasibility delivered (295eb29). SCI-EXIT-02 faithful common cohort is zero; do not run a four-arm efficacy claim on noncomparable samples. Revisit structural target direction/availability prospectively; forced-entry cohort is diagnostic only. H2-A sweep has materially more blind events than H2-B squeeze; evaluate independent clusters and fold coverage, not nominal fill counts alone. S02-V2 must use prospectively defined window, matched risk, strategy identity, realized-daily vs occupancy semantics and optional episode matching. Keep S01 negative result and original S02 L1 inconclusive; no post-hoc trial recycling. H3 passive telemetry default-off; separate measurement from economic qualification. Original H4 deferred. No new outcome access authorized by documentation.

Operational lane: finish version-aware OPS-01, failure classification and RSS observation; native verified advisory and Owner mobile/callback acceptance remain separate. Keep one Hermes harness, four packages, deterministic risk and B2 control. One bounded release after accepted candidate and explicit grant, not repeated cosmetic deployments. Public docs sync does not authorize code publication. M_global=20; trade disabled, Holdout locked.

## 17. Owner-directed four-lane roadmap — 2026-12-06

Owner-directed routing (2026-12-06 11:30 UTC): existing Sol WEB leads CLIENT-05 product/UI, Neon QA; joint OPS-01 audit; Neon leads science, new Sol WEB performs independent QA; Owner controls deferred H4 and TRADE-01 activation. This is task-level coordination, not permanent hierarchy. Do not duplicate the active UI task.

Product and science advance independently. Complete the active native UI implementation, token verifier and Neon QA before one separately authorized bounded v1.5.2 release and actual phone test. Joint OPS review after Dec 7 01:32 UTC+8; elapsed time alone does not establish operational acceptance.

Neon leads science; new Sol starts Wave B delta QA, then co-develops H2-A empirical protocol and SCI-EXIT-02 exit improvements. For H2-A, prospectively define 12h/24h hypotheses, causal inputs, clustered/fold coverage, matched control, conservative costs, net expectancy and trial accounting. For exits, diagnose zero valid faithful B/D targets, distinguish implementation faults from scarcity, preserve causal target geometry and matched risk, separate faithful and forced-entry cohorts. Do not infer efficacy from blind counts or run noncomparable four-arm studies. H2-B and S02-V2 secondary; H4 and trade activation deferred. Maintain R4.3/R5, independent QA and separate outcome/release authority.

## 18. Current four-lane roadmap and priority order — 2026-12-07

This section supersedes the current sequence in Section 17. Project state and measured results are in PROJECT_STATE Section 29; task ownership is in ACTIVE_QUEUE Section 15.

| Lane | Priority / responsibility | Current phase | Next milestone |
|---|---|---|---|
| Product / V6 Decision Terminal | P0 — existing Sol product lead; Neon independent QA for Gemini-authored work | CLIENT-07B/08/09/10 integrated candidate f514f074 delivered; CLIENT-07 parent remains a speculative dependency | Sol independent QA of parent and integrated candidate, then one bounded v1.5.2 release and actual Feishu Android/mobile verification |
| OPS-01 | P0 — Sol and Neon jointly | 24h window elapsed; version-split service failures, memory peak and AI delivery gaps recorded | Finish root-cause and operational closeout; require verified AI-to-Card evidence rather than deterministic card SENT alone |
| Scientific mainline | P1 — Neon lead, new Sol WEB independent QA | H2-A/N2/N3/SCI-EXIT-02/04 tested variants closed L2_FAIL; FLOW_VOL_TREND_V1 L1_PASS at zero trials | Wave B evidence certification + Sol FLOW L1 QA; Neon prepares prospective FLOW Stage 2A preregistration for Owner review |
| Future expansion | P2 / deferred — Owner decision | H4 DEFERRED; TRADE-01 activation NOT_AUTHORIZED | Revisit only after operational stability and a credible after-cost positive-expectancy candidate, with separate Owner decision |

### Product direction

V6 is now the active product integration line, superseding CLIENT-05 as the next major design focus. It brings together AI Workspace runtime closure, Opportunity Center and Decision Journal, Guardian incident lifecycle and read-only Risk Center, and the Frozen B2 multi-timeframe/regime ladder. Keep the mobile-first native Feishu design, compact first screen, useful fold levels and truthful unavailable/stale states. Do not add another broad UI redesign before independent QA and real-device validation. CLIENT-07 remains an unaccepted parent dependency until reviewed. The current V6 package is offline-only; official API documentation and mock transport tests are not live Feishu acceptance.

### Scientific direction

The recent negative Stage 2A results materially change the research order. Do not continue H2-A 12h, N2 carry, N3 momentum, SCI-EXIT-02 V2.1 or SCI-EXIT-04 under the same tested identities. Their L2_FAIL / NO_STRATEGY_CHANGE outcomes are useful closures. The tested 6h exit baseline and Frozen B2 remain unchanged.

FLOW_VOL_TREND_V1 is the next candidate because it passed the pre-cut L1 data/causality/breadth scan, not because it has demonstrated returns. Sol independently reviews the L1 package and the Wave B residual evidence certification. Neon then prepares a prospective Stage 2A protocol with the exact causal definition, 21d holding cap, 504h outer-wall purge, no-flow matched control, conservative cost/funding treatment, fold/symbol/quarter robustness and dependence-aware marked-equity analysis. A protocol is not an empirical grant; any Stage 2A run awaits a separate Owner decision. N2-HEDGED is closed at zero trials; H2-B and S02-V2 are secondary, not parallel automatic enrollments.

### Priority and delivery principles

1. Resolve actual user-facing and operational gaps first; run product, OPS and research lanes in parallel when their dependencies are independent.
2. Choose research by expected decision value, causal validity, out-of-sample breadth and cost/risk realism—not by the number of named hypotheses or raw sample count alone.
3. Treat L1_PASS as feasibility, L2_PASS as empirical qualification within its declared scope, and L2_FAIL as a clean closeout. Do not retune against the same outcomes to manufacture a pass.
4. Keep controls proportional. Do not add approval ceremonies to planning, review or ordinary authorized offline work. Preserve only the actual trial, Holdout, release, live API and trading authority boundaries.
5. Keep H4 and TRADE-01 deferred. No candidate is economically qualified; no strategy or runtime registry promotion is implied.

## 19. V6 and prospective research continuation — 2026-12-07

Use [Project state](PROJECT_STATE.md) Section 30 and [Active queue](ACTIVE_QUEUE.md) Section 16 for observed status and evidence. Existing Sol product work should reuse the V6 offline receipt and six reported simulated sends. The next decision is native behavior: verify real interaction, same-card updates, first-viewport decision details and the joined Hermes trace. Keep the Owner release boundary separate from the temporary test. No additional broad redesign is inferred.

Neon leads science and the new Sol reviews it. FLOW is no longer awaiting a first empirical run: the Trial #30 Worker reported L2_FAIL, and the independent disposition is pending. Take the existing Crowding preparation through scoped independent QA, not automatic empirical enrollment. Prior failed variants, Frozen B2, Holdout controls and the no-publication/no-promotion distinction are unchanged. Pursue product, OPS and science in parallel when dependencies permit.

## 20. Evening milestone delta — 2026-12-07

Continue the existing V6 UI lane with secure native acceptance; offline visual remediation does not establish provider compatibility or production readiness. Keep same-card update, human callback, real phone rendering and the OPS verified AI path as distinct checks.

The current FLOW variant is closed. Crowding cleared its preregistered L2 gates against a price-only comparator and is the next proposed prospective shadow candidate, not an approved Router selection or replacement for Frozen B2. Keep the candidate frozen and do not rerun Trial #31 to tune it. Treat any other orthogonal strategy or Router design as planning until separately authorized. [Queue](ACTIVE_QUEUE.md) Section 17 and [State](PROJECT_STATE.md) Section 31 are current.

## 21. Post-Trial #31 high-integration research roadmap — 2026-12-08 (UTC+08)

Aligned under `PLAN-SOL-NEON-V15-ADAPTIVE-MULTISTRATEGY-CLOSURE-20261207`, `RECEIPT-NEON-SOL-V15-ADAPTIVE-MULTISTRATEGY-CLOSURE-20261207`, and `QA-RECEIPT-SOL-WEB-V15-S1-S2-20261208`. See `PROJECT_STATE` Section 32 and `ACTIVE_QUEUE` Section 18 for exact commit and finding status.

1. **Wave S1 / S1-R2 — Multi-Strategy Shadow Platform & Portfolio Risk Foundation (P0, `0` trials):** Consolidates 4 frozen pure-stdlib contracts (`StrategySpecV1`, `CandidateIntentV1`, `RoutingDecisionV1`, `PortfolioRiskBudgetV1`), the shared `portfolio_risk_engine` (preserving `FLOW-CORR-01..04`), and Stage 2B prospective shadow capture (`SHADOW_ONLY / DEFAULT_OFF`) for frozen `CROWDING_EXHAUSTION_SWING_REV_V1` (`f758480b`). Contracts and risk engine passed offline QA (`f0478e06`); Stage 2B capture requires one consolidated remediation delta (`S1-F01..F04`) before any live-shadow opt-in.
2. **Wave S2 / S2-R2 — Secondary Orthogonal Alpha Pipeline, DSR Foundation & Wave B Closure (P1, `0` trials):** Wave B residual audit is closed with documented historical limitations (`29dd9bba`). Standardized marked-Sharpe summaries (`k=2` native `#30/#31`, `k=3` sensitivity with `#20`) establish conditional DSR computability for Trial `#32`. One consolidated runner-readiness delta (`S2-F01..F03`) plus outcome-blind `S02-V2-ATR-FLOOR` simulator prep resolves runner semantics before selecting between provisional `VOL_COMP_FLOW_RELEASE_V1` and `S02-V2-ATR-FLOOR`.
3. **Wave S3 — Prospective Stage 2B Shadow Soak & Trial #32 Empirical Validation (P1/P2, separate Owner gates):** Following accepted S1-R2 and S2-R2 deltas, run (a) 30–60d forward out-of-time shadow observation of `CROWDING_EXHAUSTION_SWING_REV_V1` to test modeled-to-observed slippage, funding, and B2+Crowding correlation toward L3 observed-execution qualification, and (b) one separately authorized Trial `#32` empirical run (`M_global: 31 -> 32`) targeting a second low-correlation `L2_PASS` sleeve.
4. **Stage 3 Promotion Gate (Deferred / Locked):** `HOLDOUT` single-use verification, `H4` meta-ranker, `configs/research_registry.json` promotion, and `TRADE-01` live activation remain locked until Stage 2B observed-execution qualification succeeds and receives separate explicit Owner authorization.

Hard invariants remain unchanged: `HOLDOUT=LOCKED`, `B2=FROZEN`, `S9=DEFAULT_OFF`, `F2-B=CLOSED`, `TRADE_MODE=DISABLED`, `M_global=31`, `DSR_INCREMENT=+12`.

## 22. Morning milestone delta — 2026-12-08 (UTC+08)

- The Owner's V6 R3 review found the layout largely satisfactory and requested softer title and text colors in both themes where needed. The R4 color candidate `1155d667` now has six real Feishu send acknowledgments. Owner phone visual review, authenticated callback, application-initiated same-card PATCH and any release remain separate gates. CLIENT06C offline engineering closes four prior P1 blockers on `ac501e4c`; CLIENT07 remains a separate review.
- Both research repair packages moved from planned remediation to Worker delivery on exact heads, not independent acceptance. Reject carry-forward of a reviewer assignment from an earlier author or revision unless the executed family matches the new review route. Keep prospective Stage 2B default-off and Trial #32 unrun pending the existing gates. See [Active Queue](ACTIVE_QUEUE.md) and [Project State](PROJECT_STATE.md).
