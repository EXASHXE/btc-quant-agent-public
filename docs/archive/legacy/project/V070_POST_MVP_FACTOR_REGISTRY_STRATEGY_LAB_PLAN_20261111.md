> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

# Quant v0.7.0 — Post-MVP Factor Registry & Strategy Lab Research Plan

> **LATEST 2026-11-11 OWNER WORKFLOW / MVP CLOSURE:** [Current MVP Home](V070_MVP_CLOSURE_HOME_20261111.md) · [Lean delegated execution](V070_EXECUTION_DELEGATION_POLICY_20261111.md) · [Three Gemini report review and fast roadmap](V070_GEMINI_PREFLIGHT_REVIEW_AND_FAST_MVP_PLAN_20261111.md) · [New 0-C start](../root-prompts/v0.7/V070_NEW_CHAT_CONTROLLER_0C_20261111_MVP_CLOSURE.md). Routine offline coding, mock tests, documentation and Codex/Gemini coordination no longer require approval for every task/SHA. Earlier 2026-11-09 PROMPT-ONLY restrictions are superseded for such work. Actual Source/Feishu external activation and privileged/account/financial actions remain separate gates. Q0BC positive semantic proof is still blocked on Controller provenance; Source remains unqualified.

**Created:** 2026-11-11 (Asia/Singapore)  
**Owner-facing language:** Chinese; **engineering specification:** English  
**Authoring status:** PROPOSAL / DOCUMENTATION ONLY / PROMPT-ONLY / NOT AUTHORIZED FOR EXECUTION  
**Canonical branch:** `docs/engineering` (this document only). **Controller:** 0-C.  
**Scope:** Binance USD-M public read-only advisory; primary 2–12h intended holds; specifically planned overnight extensions generally <=24h. NO account integration, auto-orders, live collection, real Feishu send, testing, dispatch or deployment is authorized by publication.

> **Explicit authorization boundary:** The Owner's 2026-11-11 request authorizes publication of this *documentation-only proposal* to `docs/engineering`. It does **not** authorize executing its embedded task prompt or changing any source, baseline registry, Controller receipt, signed decision, scientific trial, system setting, market access or delivery channel. The 2026-11-09 PROMPT-FIRST supersession remains controlling for all other actions.

## 1. Decision summary: what changes after an independently accepted MVP

The post-MVP research architecture should reuse existing causal factors and Q0B/Program O infrastructure; it must **not** create a second independently authoritative signal engine.

Recommended gated sequence:

1. **M0 – MVP acceptance prerequisite**: trustworthy admitted real Source, independent Controller acceptance of Q0B/Q0C/Q0BC integration and the 4H→1H→closed-15m→fresh-quote product contract, approved bounded Feishu channel, honest NO_SETUP and forward Shadow recording. Economic edge remains separately UNKNOWN.
2. **M1 – Inventory and versioned registry contract**: reconcile 69 reported factor definitions and 28 reported strategy entries, fix their identities, fields, time availability, missingness and provenance without promoting any strategy.
3. **M2 – Frozen A/B/C Strategy Lab offline**: only three predeclared arms; synthetic fixtures prove causality, price/actionability, economics interfaces, crash/restart and cost budgets; no market inference from synthetic tests.
4. **M3 – Separately authorized prospective Shadow**: all screened symbols, eligible/ineligible opportunities, NO_SETUP and SOURCE_BLOCKED denominators, 5/10-minute actionability, stop/target paths, censoring and complete costs.
5. **M4 – Independent economic analysis**: after-cost expectancy R, capital/risk occupancy, clustered uncertainty, multiple-testing controls, drawdown, capacity and robustness. Failing or insufficient support is a legitimate endpoint.
6. **M5 – Restricted challenger expansion/promotion**: only after M2–M4 protocol is closed, explore 2B/123, compression breakout, dynamic exits and other prioritized candidate families under NEW protocols and explicit Owner approval. No automatic live promotion.

**Priority:** First a correct usable MVP, then improve *opportunity discovery, timely executable entries, and risk-controlled exits*. More factor definitions or signal cards are not proof of Alpha.

## 2. Authoritative sources and evidence reconciliation

### 2.1 Canonical sources (must re-check at execution time)

- [Handoff Home](V070_HANDOFF_HOME_20261109.md), [Q0 workpackage status](V070_STATUS_AND_WORKPACKAGES_20261109_Q0.md), [MVP roadmap](V070_MULTISYMBOL_MTF_FEISHU_ROADMAP_20261109.md), [documentation branch policy](V070_DOCUMENTATION_BRANCH_POLICY.md), [post-delivery Controller 0-C instruction](../root-prompts/v0.7/V070_NEW_CHAT_CONTROLLER_0C_20261109_Q0_POST_DELIVERY_READONLY.md).
- [Program O public code review snapshot](https://github.com/EXASHXE/btc-quant-agent-public/tree/review/v070-full-code-review-20261109/v070-app). Especially `src/btc_quant_agent/platform/factors.py`, `regime.py`, `rc_strategy.py`, `strategies.py`, `config.py`, `indicators.py` and `src/program_c/`.
- [Q0 S / Q0B / Q0C public review packages](https://github.com/EXASHXE/btc-quant-agent-public/tree/review/v070-q0-s-mtf-feishu-offline-20261109/review-packages). These are public-safe isolated reviews, not the current accepted integrated application.
- Local authoritative root, only when independently available and approved: `<PRIVATE_LOCAL_PATH>`, especially `multi-strategy-platform-01/artifacts/factor_catalog.json`, exact registered strategy catalog, Program O receipts, Q0B/B-01, Q0C and newer Controller decisions.

### 2.2 Facts vs claims (do not conflate)

| Subject | Status at planning time | Reconciliation obligation |
|---|---|---|
| 69 baseline factor definitions | **Owner-supplied inventory count; original local JSON not inspected in this documentation pass** | Enumerate exact IDs, versions, aliases, formula digests and missing/deprecated IDs from `multi-strategy-platform-01/artifacts/factor_catalog.json`; independently compare Program O `FactorPipeline` and registry |
| 28 strategy entries: 21 `WORKING_BASELINE` + 7 `RESEARCH_ONLY` | **Owner-supplied registry count, not 28 active executable/qualified strategies** | Locate exact manifest/path, verify each status, compatible strategy/version, research qualification and active engine enablement; record discrepancies rather than overwrite |
| Program O | Controller-accepted **offline** deterministic application, 672 distinct relevant regressions in dated status | Do not infer admitted live Source, profitable S1 or production integration |
| Q0B MTF V2 | Worker-delivered; 100 worker-reported tests; previously pending independent formal acceptance | Read any newer actual acceptance receipt; same principle applies to unaccepted B-01 setup identity repair |
| Q0C mock Feishu | Worker-delivered mock-only outbox; no real provider or human-read proof | Preserve provider-acceptance vs human delivery/read distinctions |
| Program S/Q0A Source | Historical offline acceptance and remaining strict Source blockers | Genuine transport != SOURCE_QUALIFIED; original host clock/current/retention/NTFS/deadline gates remain fail-closed absent superseding receipts |
| Q0BC V2 R1.1 design | Later presented proposal: eight Gemini findings `CLOSED_IN_SPEC` and conditional freeze recommendation only | Schema/DDL machine validation, implementation, independent tests, policy approvals and Controller Acceptance remain OPEN/BLOCKED until evidenced |
| Strategy economics | Frozen Program C V1, historical PRIMARY failures/insufficient support, no current proven S1 after-cost edge | Keep all historical negative results and original gates; any C V2 method requires separately preregistered independent review |

The snapshot above is **not** a claim of complete 2026-11-11 local inspection. If later evidence conflicts with 2026-11-09 canonical pages or the 2026-11-10 design notes, record provenance/date and require an exact authoritative receipt before status promotion. No live Source, qualified Shadow, production Feishu or Alpha is asserted here.

**Important:** The public factor catalog in Program O is a *functional baseline*; do not infer that its exposed definitions exactly equal the earlier 69-artifact catalog. The current executable strategy registry, research registry, Q0B MTF engine and this proposed Experimentation Registry are separate authorities with separate scopes.

## 3. High-value technical methods from the trading-book study

These are ideas from the Owner-supplied Chinese crypto trading manual as assessed for the target 2–12h product, **not empirically validated hypotheses**. Do not import advertised success percentages, universal extreme indicator thresholds or discretionary chart anchors as evidence.

| Family / proposed mechanism | Causal pattern and use | Priority after MVP | Main risk / guard |
|---|---|---|---|
| Trend regime and momentum | 4H confirmed structure (HH/HL, LH/LL), EMA slope, ADX level and slope, +/-DI; label emerging/established/exhausting separately | P1 | EMA/ADX lag; do not veto every early reversal merely because 4H has not turned |
| Compression-to-expansion | Rolling prior BB width/Donchian range compression followed by closed 1H breakout and 15m volume/ATR expansion | P1 | Extreme bar, spread, gap and false-break guards |
| 2B false break / sweep-reclaim | Preconfirmed 1H swing level is swept; a subsequent completed 15m bar reclaims it, then fresh quote and cost gates pass | P1 | Sweep alone is WATCH; distinguish same-bar hindsight and liquidity void |
| 123 reversal | Trend break, failed new extreme, subsequently confirmed opposite pivot break; distinct early WATCH vs later confirmed setup | P1 | Pivots become available only after right-hand confirmation |
| Trend continuation / breakdown-retest | 4H aligned regime, 1H break/rejection and genuinely later 15m confirmation; missed entry must not become a stale LIMIT recommendation | P1 | Prevent N/N+1 timestamp confusion, no chasing after confirmation |
| Volume/price effort-result | Relative volume, breakout candle body/ATR and close location; optionally OI/taker evidence | P1/P2 | Correlated volume/momentum features must not count as independent votes |
| Divergence (MACD/RSI/OBV) | Pair strictly confirmed pivots with indicator extrema to flag exhaustion; never a stand-alone entry | P2 | Repeated divergence in strong trends, pivot hindsight |
| FVG retest | Objective three-candle non-overlap zone, only use once formed and observable, then separate later retest | P2 | Gap does not imply no trades or guaranteed fill |
| Second test after liquidation/sweep | First volatility shock, independently observed second test, weaker adverse pressure, later closed-bar reclaim | P2 | Extreme spread, forced-liquidation ambiguity, contaminated fills |
| Structured stop and exit | Structural invalidation +/- ATR buffer, time stop, scenario-dependent TP zones, independently compared partial and trailing policies | P1 | No widening initial downside budget; TP2/3 display != realized partial exits |
| TD Sequential, harmonic patterns, Elliott waves | Discretionary/longer-latency overlays | P3/defer | Selection bias, ambiguous anchor and repaint/lookahead risk |
| Long-cycle on-chain/valuation (Ahr999, CVDD, Mayer, 200W, MVRV-style) | Background only, separate horizon, source and legal controls | Outside MVP Strategy Lab | No short-horizon directional upgrade from long-cycle intuition |

**Mechanism distinction:** 2B = early countertrend structure; 123 = later structural confirmation; compression breakout = early trend emergence; divergence = diagnostic context; dynamic exits = a separate outcome policy. Do not collapse all into a single arbitrary feature-score sum.

## 4. Proposed factor research register — F01–F08 (all RESEARCH_ONLY)

**Qualification label for each:** `RESEARCH_ONLY / NOT_EXECUTABLE / NO_ALPHA_CLAIM`. Existing baseline factor calculations may exist; the *compound hypotheses* below have not gained live eligibility.

| ID | Proposed precise hypothesis / feature family | Data / time | Experiment usage |
|---|---|---|---|
| **F01** | 4H EMA slope/ordering + 4H ADX14 and DI dominance distinguish bearish established/emerging from range/transition; measure incremental conditional diagnostics, not an arbitrary universal threshold | Admitted completed 4H OHLC; enough warmup | 4H context and research stratification; C tests an explicitly preregistered ADX/DI subfilter |
| **F02** | A completed 1H close breaks a *preobservable*, previous-`N`-bar Donchian low; last confirmed pivots support genuine bearish structure; define breakout magnitude normalized by ATR | Completed 1H OHLC, N-bar history, strict pivot availability | B/C primary breakdown setup |
| **F03** | 15m relative volume (previous-window denominator), candle body/ATR and decisive close below frozen structural level predict better post-confirmation actionability/continuation than close alone | Completed 15m OHLCV, ATR, volume warmup | Record all three; C directly gates RVOL; body/ATR/close-quality extensions remain diagnostic unless registered |
| **F04** | Following a **previously closed** 1H breakdown, subsequent 15m retest of breakdown level fails below resistance, relative to contemporaneously available 15m EMA/VWAP | Completed 1H + later 15m; VWAP definition/window must be versioned | Separate later challenger, NOT quietly mixed into B or C |
| **F05** | RSI and trend/exhaustion state condition reversals and fake breaks, but RSI oversold alone does not justify buy | Completed 1H/15m RSI with pivot availability | Stratification/logging only during A/B/C |
| **F06** | OI change + taker buy/sell imbalance conditional on price action may distinguish continuation from short-covering/deleveraging | Separately permitted timestamped derivative fields; unknown coverage is MISSING | Diagnostic RESEARCH_ONLY; no implied current live endpoint/right |
| **F07** | Prior compression (BBW/range percentile) followed by genuine 1H level break, 15m expansion and volume reduces random range-bound triggers | Completed 1H/15m OHLCV with predeclared compression window | Later separate breakout challenger |
| **F08** | Funding/carry stress, actual fresh bid-ask spread and quoted depth determine economic veto even if a chart setup exists | Rights-qualified and fresh funding/book/quote, venue schedule | **Same common cost/risk veto across A/B/C** where observed; missing cost inputs fail closed, not silently zero |

The catalog is **not** a list of eight new guaranteed implementations. Some constituent factors (ADX, DI, EMA, ATR, RSI, Donchian, BB_WIDTH, RVOL, OI, FUNDING, SPREAD) appear in Program O `factors.py`; the cross-timeframe predicates, exact venue availability and admission still require reconciliation.

**Normalization:** Do not count correlated F01/F02/F03 features as statistically independent confirmations. Record direction/side, window, timezone, venue, symbol and as-of availability per observation.

## 5. Versioned Factor Registry V1 — proposed contract, not an implemented schema

Provide a machine-readable, schema-validated future entry with at least the following fields. IDs are immutable within a version; changing formula, warmup, time semantics or missingness requires a new revision, never silent overwriting.

```yaml
registry_schema: V070_FACTOR_REGISTRY_V1_PROPOSED
registry_version: "1.0.0-proposal"
id: F02_DONCHIAN_PIVOT_BREAKDOWN
version: "0.1.0-research"
research_status: RESEARCH_ONLY
qualification_tier: DEFINITION_ONLY
formula_id: prior_donchian_low_and_confirmed_pivot_breakdown
formula_digest: TO_BE_CALCULATED_AFTER_AUTHORIZED_ARTIFACT_FREEZE
formula_units: price_and_atr_multiples
required_fields: [high, low, close, volume, close_time_ms, available_at_ms]
venue: BINANCE_USDM_PUBLIC_READONLY
symbols: SCOPED_PER_AUTHORIZATION
timeframe: 1H
completed_bar_only: true
availability_rule: "decision_ts >= max(required_observation_available_at)"
lookback_bars: "N plus warmup; freeze N before first experiment"
pivot_confirmation: "left=2,right=2; confirmed after right-hand bars"
parameters: {donchian_window: PROPOSED_FREEZE, atr_period: 14}
parameter_bounds: {donchian_window: "finite, preregistered; not fitted on protected history"}
cache_key_components: [registry_version, id, version, formula_digest, venue, symbol, timeframe, params_digest, source_receipt_ids, source_revision, decision_asof_ms]
missingness:
  insufficient_warmup: MISSING
  late_or_revised_bar: BLOCKED
  stale_venue_or_clock: SOURCE_BLOCKED
  missing_required_field: MISSING
  unresolved_duplicate: BLOCKED
prohibited_data:
  protected_history_2024_2025_2026: true
  final_holdout_2026_02_01_to_2026_08_01: true
  unauthorized_2026_11_09_zec: true
  private_account: true
lineage: REQUIRED_IMMUTABLE_SOURCE_RECEIPTS
runtime_eligibility: BLOCKED
```

Required invariants:

- Canonical immutable factor ID, semantic version, deterministic formula/source/config digests, parameter schema/range, time and units. Explicit aliases/deprecations; collisions fail closed.
- Source-specific exchange/venue, symbol scope, legal/rights identifier, data precision and data provenance. No permission inheritance from baseline factor existence.
- Event timestamp, close timestamp, receiver/available time, decision-as-of time, revision and completed-bar proof. Formula cannot access later observations or an unconfirmed pivot.
- Warmup/data gaps and missingness are first-class records: `VALID`, `MISSING`, `STALE`, `BLOCKED`, `UNKNOWN`, as applicable. No unsafe zero-filling, no hidden fallback to synthetic.
- Cache identities include source revision and exact as-of scope; late source changes invalidate dependent features, not frozen historical decision identities.
- **Separate factor-definition status from research qualification**: `WORKING_BASELINE` means a functional definition, not `ECONOMICALLY_VALIDATED` or `LIVE_ELIGIBLE`.
- Qualifier promotion requires independent Controller-reconciled experiment evidence and a separate explicit policy/Owner gate. No registry edit itself authorizes Source, runtime, alert or trading.

## 6. Strategy Composer — proposed gated architecture

**Architecture:** `Regime(4H+1D context) -> Setup(completed 1H) -> Entry(new completed 15m) -> Risk/Cost/Quote(5m/latest) -> WATCH/READY/NO_SETUP/SOURCE_BLOCKED -> Q0BC/Q0C permitted outbox -> Shadow`.

Composition rules:

1. Use a single deterministic venue-source as-of join; each record must carry `event_time`, `closed_at`, `available_at`, `decision_at` and source receipt/revision. A 1H setup cannot use the 15m trigger to revise its past setup facts.
2. Freeze the 1H plan/geometry and setup identity at discovery, then independently evaluate fresh 15m confirmation and 5/10-minute executable price/entry-zone/no-chase/stop/TP/cost policy. Old confirmation cannot become new READY after restart.
3. Reuse `FactorPipeline` and one versioned registry/cache rather than duplicating indicators in Q0B or introducing another authoritative strategy registry.
4. Preserve the **Q0B/B-01 native setup identity** and Q0BC R1.1 design principles: episode identity independent of adapter policy drift; deterministic causes; distinct immutable evaluation observation, notification eligibility and provider-delivery state; cold-start/restart fences; no automatic UNKNOWN retry.
5. Never promote routine `NO_NEW_MATCHING_15M_CONFIRMATION` WATCH into a new transition or automatic withdrawal of a still-valid READY. Separate genuine invalidation, event expiry, source/account veto, quote delay and provider UNKNOWN.
6. Missing cost inputs, stale quotes, unavailable legal source coverage or conflicting confirmed 4H regimes **fail closed** for actionable dispatch. `SOURCE_BLOCKED` is not `NO_SETUP`.
7. Three-arm Strategy Lab has strict experiment IDs, fixed eligibility and preregistration records. Parameter search is bounded and documented; exploratory thresholds cannot be recast as prospective confirmatory results.
8. Strategy output must distinguish plan `TP1/TP2/TP3` from shadow-recorded actual/fill-simulated partial exits; missing structural TP2/TP3 remains `UNKNOWN`, never fabricated.
9. Signals are read-only candidate advisory; no account/order APIs and no actual position management. All exit policy experiments run on **hypothetical Shadow fills** only.

### 6.1 Entry actionability (avoid expired price-zone cards)

Use explicit `WATCH -> ARMED -> ENTRY_READY -> MISSED_ENTRY/INVALIDATED/EXPIRED` only as a proposed domain-layer vocabulary; reconcile actual Q0B/Q0BC state names rather than unilaterally migrating existing stored values.

- On closed-bar confirmation, recompute currently executable entry zone from the *frozen* plan and fresh qualified quote, not from a price available before confirmation.
- Reject if the projected 5- and 10-minute response envelope leaves the no-chase limit or if post-confirmation fee/spread/slippage-adjusted R falls below the frozen policy.
- If a pullback was missed but a genuine continuation setup appears, create a **new family/setup hypothesis** rather than reusing or rekeying the expired episode.
- Log all WATCH→READY, missed-entry and no-fill denominators (including no plan) without converting prior unknown cases to false losses/wins.

### 6.2 Exit Policy Lab, separate from entry-alpha claims

Initial stops: `SL_long = last_confirmed_structural_low - k*ATR`; `SL_short = last_confirmed_structural_high + k*ATR`. The initial downside budget must not be loosened because the position loses. Test, as **separate preregistered policies**, fixed structural TP, fixed horizon/time stop, partial TP and ATR/confirmed-structure trailing stop. Do not confuse a displayed second price target with actually simulated scale-out. Use conservative intrabar ordering, explicit no-fill/censoring and after-cost realized R.

The Exit Lab requires new hypotheses after A/B/C, not a post-hoc search across all entry arms and exit variants.

## 7. Three-arm limited preregistered experiment

**A/B/C are proposed, not released.** The comparable *operational A baseline* is the **Q0B-derived 1H rejection setup + newly completed 15m confirmation** after independent acceptance; the older Program O `rc_strategy.py` primarily triggers from 4H and must not be mislabeled as current integrated 1H/15m S1. Record exact A implementation commit and accepted contract before freezing the study.

| Arm | Discovery and confirmation | Incremental hypothesis | Primary audit |
|---|---|---|---|
| **A — Control S1** | 4H context, completed 1H trend-rejection/pullback setup, independent newly closed 15m confirmation, common quote/risk/cost gates | Accepted S1 serves as operational comparator for rejection-type setups | 5/10m actionability, candidate funnel, loss/censoring, after-cost R |
| **B — Breakdown** | Confirmed bearish 4H structure/context; completed 1H close below **prior** N-bar Donchian support with causal pivot context; subsequent closed 15m downward confirmation; common gates | Detect previously missed early bearish breakdown opportunities | Missed-trend capture, false breaks, no-chase, after-cost R |
| **C — Filtered B** | B plus predeclared **1H ADX14 >= 22**, **1H -DI > +DI**, and **15m RVOL20 >= 1.5** (example frozen candidate thresholds; Owner/science reviewer must freeze before experiment, not optimize on protected history) | Determine if extra trend-strength/volume filtering improves *B* net quality despite fewer opportunities | Incremental B-vs-C effect and coverage/selection tradeoff |

**Comparison caveat:** A and B have different setup mechanisms; A-vs-B is an operational coverage/portfolio comparison, **not** a clean single-factor ablation. B-vs-C is the primary incremental filter comparison. Restrict the confirmatory B/C sample to matched prior-known **bearish 4H** opportunities; report stratification, duplicate/correlated episodes and any symbol restrictions. Common source, risk assumptions, fees, time cutoffs, target rules and quote delays across all arms. No strategy-specific cost shortcut.

Freeze before the prospective start:

- One `experiment_id`, protocol/analysis manifest hashes, exact code/registry/feature versions, venue and legal Source scope.
- Universe discovery/filter and every screened symbol per review window, including `NO_SETUP`, `MISSING`, `SOURCE_BLOCKED` and `DUPLICATE`. No outcome-dependent exclusions or only-successful-alert selection.
- Indicator windows, parameters (including B Donchian N and breakout/retest tolerance), 1H and 15m as-of joins, pivot lag, entry zone/expiry, stop/TP/time stop, funding horizon, fill model, 5m/quote freshness and H5/H10 actionability policies.
- One primary after-cost outcome, prespecified holding horizon and risk/capital assumptions, sample-sufficiency rule, clustering unit, interim checks, multiple-testing plan, and all considered comparisons.
- C may use fixed illustrative thresholds above *only if explicitly preregistered by Controller/Owner*. No retuning after viewing prospective outcomes. F03 body/ATR and F04–F07 are **logged research diagnostics** or separately future experiments, not hidden C gates.

### 7.1 Outcomes and exact denominators

For every scanner decision epoch and eligible screened symbol: `scan_count`, `source_status`, `regime`, `setup_present`, `confirmation_status`, `quote_status`, `actionability_H5/H10`, `alert_eligible`, `provider_status` and reasons. Count eligible NO_SETUP separately from blocked/missing cases.

At opportunity/episode level: unique native identity, side, discovery time, plan expiry, possible fill timestamps, synthetic/real source class, 5/10m fillability, missed-entry/no-fill/censored, stop and TP first-passage, MFE/MAE, execution price assumptions, after-cost realized R, adverse funding, spread, depth and risk occupancy. Same-bar stop/TP ambiguity uses conservative stop-first or better previously approved timestamped path evidence; mark unresolved where neither is valid.

**ZEC 2026-11-09:** may appear solely as a text-only qualitative missed-trend research motivating example. Do not load historical candles, reconstruct outcomes, tune thresholds, count it in A/B/C or backfill `NO_SETUP`. Its narrative is **not** sample evidence.

## 8. Testing and qualification tiers

### Tier 1 — synthetic/fixture correctness (not market validation)

- Reference formula math (EMA/ADX/DI, Donchian with prior bars, ATR, RVOL denominator, RSI, funding units), numerical rounding and period warmups.
- Point-in-time causality across 1D/4H/1H/15m/5m, close/available timestamps, known-lag pivots, data gaps, revised/stale bars, 1H level at 15m confirmation, no forward-features in cached material.
- Missingness and venue/legal gates, hard-stop state, quote/spread/depth freshness, oversized candle, extreme volatility, failed breakout/reclaim, no-chase and fees/funding.
- Native Q0B identity stability, Q0BC eligibility vs event-vs-delivery separation, duplicate causes, change of adapter-only policy, crash/restart cold fencing, outbox exact-once ledger registration and UNKNOWN non-replay.
- Deterministic replay, multi-symbol independence, bounded finite universe/rate/CPU/latency/memory budgets; 5/10m actionability includes full pipeline+notification delay.
- Negative tests for protected-data paths and accidental network, account, webhook, scheduler, deployment or OS access. No real requests in Tier 1.

### Tier 2 — independently authorized forward Shadow

- Start **only after MVP and new exact Source/retention/universe authorization**, with immutable prospective experiment and outcome-start timestamps.
- Append all screened symbols and truthful `NO_SETUP` denominators, even when no trade card appears; separately log blocked/missing and duplicate records.
- Observe H5/H10 post-alert actionability via admitted fresh quotes, stop/no-chase/TP price path, no-fill, realized simulated entry/exit, outlier spread, funding/carry and missing observations.
- Never assume provider ACCEPTED = human delivered/read, or that an actionable card = human executed trade.
- Record confidence/coverage, source gaps, ambiguous intrabar paths, drift, throughput/latency and risk exposure. No retroactive eligibility/policy rekey.

### Tier 3 — independent economic evaluation

- Primary after-cost expectancy in realized **R** with explicit fee, spread, slippage, funding and risk definitions. Include trade frequency, no-fill, capital occupancy, portfolio concentration, drawdown and tail risk.
- Dependence-aware uncertainty: overlapping holdings/episodes, symbol and time clustering; block/bootstrap or a preregistered valid alternative. Validate sample sufficiency. Preserve original Program C V1 frozen calculations; its raised week-connected clustering and ~15,011-cluster power concern are **research questions**, not silently repaired statistics.
- Multiplicity control for A-vs-B and B-vs-C plus any predeclared auxiliary contrasts. F01–F08 diagnostics are not free additional hypothesis tests. No historical winner-picking, unauthorized parameter sweeps or "OOS" language based on repeatedly viewed data.
- Return `SUPPORTED` only if independently reproducible, sufficient, robust and cost-complete; otherwise `FAILED`, `INCONCLUSIVE` or `INSUFFICIENT_SUPPORT`. This does not automatically grant live trading or notification approval.

## 9. Exact integration gaps and owner controls

| Gap | Existing evidence | What must happen later | Stop / block |
|---|---|---|---|
| Catalog reconciliation | Owner claims 69 factor definitions, 28 strategy entries; Program O publicly exposes factor/strategy baselines | Diff local artifact against `FactorPipeline`, names/aliases and active registry | File absent or mismatch with no explanation -> inventory `UNVERIFIED` |
| MTF baseline authority | Program O 4H S1, isolated Q0B proposed 1H/15m, B-01 identity repair | Pin independently accepted Q0B plus actual canonical code digest | B-01 or other Q0B upgrade unaccepted -> no runtime integration |
| Q0BC lifecycle | R1.1 eight findings `CLOSED_IN_SPEC` only; no independent schema/DDL implementation proof | Version-separated adapter and gate tests under separate approval | No silent R1→R1.1 migration; UNKNOWN/outbox shortcuts -> STOP |
| Real source | S/Q0A native custody/clock/retention/access unresolved | Exact newly approved source proof, legal endpoint, elapsed deadlines, origin/UTC | Host/source unqualified -> no live experiment |
| Real Feishu | Q0C mock only | Approved destination/secret/protocol and bounded real provider test | Unknown recipient, unapproved real transport -> STOP |
| Full universe | 3-symbol operational envelope, larger universe planned not source-qualified | Measure official quotas, selected symbols/liquidity and source rights | Unapproved endpoint/symbol expansion -> STOP |
| After-cost exits | S1 initial plan and existing shadow infrastructure | Separate versioned Exit Lab with plausible fill/partial/trailing accounting | Incomplete costs or TP2 displayed-only -> no net PnL claim |
| Statistical protocol | C V1 scientific gaps | Independent C V2 preregistration; do not revise original C V1 | Protected years/holdout or retroactive tuning -> STOP |
| Prior negative results | PRIMARY 01/02/03 negative/inconclusive, direction not qualified | Keep historical ledger; do not relabel new thresholds as independent mechanisms automatically | No implicit ALPHA promotion |
| 2026-11-09 ZEC | Owner observation only | Text-only qualitative miss-case register | Any unauthorized value/backtest reconstruction -> STOP |

No newly proposed factor or strategy may be added to active runtime registry by documentation publication. No synthetic score turns `RESEARCH_ONLY` into `LIVE_ELIGIBLE`.

## 10. Detailed post-MVP staged workplan

| Gate | Scope | Exact deliverables | Exit criteria |
|---|---|---|---|
| **G0: Operational MVP ACCEPTED** | Finish 0-C current P0 first | Authenticated/authorized Source, accepted 4H/1H/15m and quote risk gates, truthful real NO_SETUP/plan, authorized bounded Feishu and Shadow path | Signed independent Controller evidence; not economic claim |
| **G1: Catalog provenance** | Read-only enumerate + design contracts | Factor/strategy census, 69/28 discrepancy table, formula/availability/missingness map, permission matrix, code/receipt pin | No unresolved collisions; statuses remain unchanged |
| **G2: Factor Registry V1 contract** | New versioned schema in isolated worktree only upon approval | Schema, deterministic IDs, cache-key/availability specification, fixture validation and migration rejection policy | Pure offline reproducibility and strict negative gates |
| **G3: Strategy Composer & A/B/C fixtures** | Separate controlled integration approval | Frozen experiment manifests, three pure evaluators using common features and cost checks, latency/NO_SETUP logging | Passing offline tests and Controller sign-off; no new production strategy |
| **G4: Forward Shadow** | Scoped approved native source and experimental data custody | Prospective immutable log with all denominators, H5/H10, no-fill and outcome censoring | Sufficient authenticated coverage and stop/recovery evidence |
| **G5: Independent economics** | Frozen protocol and new statistical authority | After-cost R, uncertainty, exposure/drawdown, robustness and explicit accept/reject/stop | Independent review; `INSUFFICIENT_SUPPORT` permissible |
| **G6: Regime challengers and exits** | New separate preregistrations | 2B/123, compression, second test, divergence/FVG and dynamic exit ablations, prioritized in small batches | Evidence-based promotion only with new Owner policy and product acceptance |

**No new strategy research track should interrupt G0**. Start with a small increment and retain ability to disable proposed lab without mutating Program O/Q0B/Q0C's accepted behavior.

## 11. Small bounded engineering task card — FOR LATER EXPLICIT OWNER APPROVAL ONLY

**Task ID:** `V070-POSTMVP-FRSL-G1-REGISTRY-CENSUS-CONTRACT-01`  
**State now:** `PREPARED_NOT_DISPATCHED / APPROVAL_REQUIRED / G0_PREREQUISITE_REQUIRED`  
**Owner decision required:** After independently accepted operational MVP, authorize exact isolated local package; approval of *this document* is not that approval.

### FULL ENGLISH WORKER PROMPT (copy verbatim when separately approved)

```text
TASK: V070-POSTMVP-FRSL-G1-REGISTRY-CENSUS-CONTRACT-01
ROLE: A bounded offline engineering worker reporting to Controller 0-C.
AUTHORITY: NOT GRANTED BY THIS PROMPT. Run only after new exact Owner approval and Controller dispatch after G0 MVP acceptance.

OBJECTIVE
Inventory the existing factor/strategy definitions, reconcile provenance and design
a versioned Factor Registry V1 + Strategy Lab preregistration contract. Do NOT
implement new live strategies, dispatch signals, conduct market research trials
or add runtime feature gates. Preserve Program O, Q0B/B-01, Q0C/Q0BC R1.1,
research registry and original statistical results unchanged.

INPUTS TO VERIFY READ-ONLY
- Canonical docs/engineering current Handoff, Status, MVP Roadmap and this plan.
- Actual latest local Controller decisions, task locks, accepted code digests and
  approval boundaries; do not rely on public snapshot age as current evidence.
- multi-strategy-platform-01/artifacts/factor_catalog.json (reported 69 definitions).
- Actual manifest of 28 registered strategies (reported 21 WORKING_BASELINE,
  7 RESEARCH_ONLY); independently locate, do not assume those statuses.
- Program O FactorPipeline/caching/strategy registry; Q0B MTF engine/B-01
  setup identity; Q0C mock outbox; Q0BC R1.1 spec and any actual later receipts.

PRECONDITIONS / STOP
- If the exact new approval, G0 acceptance, local input integrity or task
  isolation is absent: STOP and issue a read-only blocker report.
- No access to protected 2024/2025/2026 histories, FINAL_HOLDOUT
  2026-02-01..2026-08-01, or 2026-11-09 ZEC market history.
- No live Binance, account, Feishu, cloud transport, OS or scheduler actions.
- No modification of authoritative Program O/Q0B/Q0C, registry, existing
  strategy code, frozen C or decision/receipt files.

BOUNDED ALLOWED WORK (AFTER APPROVAL ONLY)
1. Create a new isolated G1 work directory declared by Controller; first
   report the exact path and immutable input hash manifest.
2. Produce a read-only 69-factor/28-strategy row-by-row inventory and
   discrepancy ledger: ID/version/formula, required data, timeframe, warmup,
   availability, cache identity, implementation/qualification and provenance.
   Keep a distinct row for any missing, undocumented or duplicate item.
3. Draft V070_FACTOR_REGISTRY_V1_PROPOSED JSON Schema and a future
   strategy-experiment preregistration schema. Both are future contracts,
   not migrations or active-registry writes.
4. Map F01–F08 to existing factor IDs versus genuinely absent compound
   predicates; attach venue permissions and data-missingness requirements.
5. Register A/B/C as RESEARCH_ONLY design manifests only, including precise
   as-of joins, common risk/cost/quote policy, H5/H10, no-setup denominators,
   exclusion rules, fixed parameter slots and prospective statistics.
   No outcome reads, parameter optimization or backtest.
6. Provide a bounded OFFLINE-SYNTHETIC acceptance-test plan, including
   formulas/warmup, PIT/lookahead, cache invalidation, cold restart and dedup,
   blocked missing costs, source rights, latency, and schema invalid cases.
7. Publish only local review artifacts and a signed-off-by-NOBODY handoff
   indicating that Controller approval remains pending; do not push GitHub.

EXPECTED REVIEW PACKAGE
- INVENTORY_FACTORS.csv and INVENTORY_STRATEGIES.csv with exact file references.
- DISCREPANCY_AND_PROVENANCE.md with counts and unverified items.
- factor_registry_v1.schema.json (proposal, no runtime effect).
- strategy_experiment_v1.schema.json (proposal, A/B/C RESEARCH_ONLY).
- F01_F08_MAPPING.md, AB_C_PROTOCOL_DRAFT.md, PIT_CACHE_CONTRACT.md.
- SYNTHETIC_TEST_MATRIX.md, STOP_CONDITIONS.md, MANIFEST_SHA256.json.
- One short Controller handoff with changed-file list, zero network actions,
  zero protected/outcome reads and clear NOT_IMPLEMENTED/NOT_QUALIFIED labels.

ACCEPTANCE CONDITIONS (CONTROLLER ONLY)
- No unaccounted 69/28 census differences; exact evidence for every status.
- Versioned deterministic formula/cache IDs and no future data dependency.
- No change to identity, outbox, sealed baselines or operative source policy.
- All proposed strategies remain RESEARCH_ONLY; no alpha or live claims.
- Complete predeclared A/B/C and negative synthetic test specifications.
- All outputs contained in one new isolated work directory.
STOP on any authorization, provenance, registry-collision, protected-data,
source-time, state migration or unintended network boundary breach.
END TASK. Do not self-accept or start G2.
```

## 12. Acceptance checklist for the future Controller (NOT executed today)

| Requirement | Positive future evidence | Mandatory negative case |
|---|---|---|
| Definition census | Exactly reconciled inventory and formula digests, or explicit unresolved list | 69 or 28 assumed based only on labels |
| Identity / versioning | Stable ID/version and source-asof cache hash | Adapter policy variation rekeys Q0B episode |
| 1H/15m causality | Trigger strictly after source-confirmed setup visibility | Same-bar/revised-bar hindsight |
| Quote actionability | H5/H10 recheck within original plan and actual price bounds | Pre-confirmation entry point used after confirmation |
| Source denial | BLOCKED/UNKNOWN reason retained and isolated | Missing Source becomes NO_SETUP |
| Costs | Fees, spread, slippage, funding, no-fill, conservative R | Missing component silently treated as zero |
| State/restart | Frozen setup, no READY replay, dedup and transactional outbox | Cold restart resends ambiguous alert |
| Experimental discipline | Frozen three arms, primary metric, clustering/multiplicity | Retune using ZEC/protected history or observed outcomes |
| Scope | New isolated local artifacts only on approved task | Runtime/registry/Feishu/GitHub changes |
| Qualification | Synthetic vs Source vs Shadow vs economic independently signed | Worker PASS or mock accepted relabeled as live/Alpha |

### Global STOP conditions — always effective

STOP immediately and preserve evidence if: exact Owner authorization is absent; the MVP has not passed its independent gate; previously consumed grants are reused; real Source/clock/current/retention/endpoint/venue rights are unqualified; protected dates or 2026-11-09 ZEC values are accessed; any existing code, frozen research, database or registry is modified unexpectedly; any real Feishu/network/account action is attempted; unknown delivery is replayed; future data contaminates a signal; unapproved policy silently changes identity/economics; or unregistered experiments are added after outcomes.

**Final status of this document:** `DOCUMENTED_ONLY`. No tests run, local worker dispatched, real collection, Feishu send, active registry modification, backtest, protected data read, Controller Acceptance or economic claim has been performed or granted by this plan.
