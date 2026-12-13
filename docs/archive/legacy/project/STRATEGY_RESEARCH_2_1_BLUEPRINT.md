> ARCHIVED HISTORICAL DOCUMENT — Superseded by Strategy Research 2.2 (`docs/project/STRATEGY_RESEARCH_2_2_BLUEPRINT.md`) on 2026-12-14. Retained for Research 2.1 provenance (`NO_NOMINATION / STOP`, `K=0`). Not current instructions.

# Strategy Research 2.1 — Owner-ratified baseline

**PKG-R21-FINAL-CONVERGENCE · 2026-12-13 · R5 Light · Planning only.** Owner ratified the exact reviewed source blueprint on 2026-12-13. This English public edition replaces the Chinese executive summary and private input links only, and adds this status note. Source SHA-256: `e63e376e7203694aa177d6c8a7e9dc3bf5d9d451595ddbce1b50982ece05a7fd`. No policy eligibility, execution result or additional task grant follows from ratification. Earlier planning scope records below describe delivery-time status, not current authorization.

## Executive decision summary

Two co-primary tracks and nine selectable policies: ETH 1h trend pullback and BTC 4h basis shock (bare, rule-filtered and learned variants); BTC daily continuous exposure (fixed risk control, learned risk control and timing). SOL and standalone volatility release are deferred by Owner decision. Zero, one or multiple policies may independently qualify; joint use requires separate portfolio qualification. The exact failed F5 identity remains closed.

WP1 is synthetic accounting only. All 53 months of DEV are exposed. After WP4, select either the existing sealed L3 or a genuinely prospective interval before any reveal, or defer; no pooling or retry. At most one nomination per track. Capital, response schedule, costs, risk tolerance and evidence budgets remain to be fixed before outcomes. All locks remain intact.

## 1 · What earns the first research spend

`D: 00_DIRECTION.md` sets the two questions. `E: 01_EVIDENCE.md` supplies selected DEV leads. `G: 02_ENGINEERING_DATA.md` fixes assets, engineering pins and locks. Both lines use **separate single-symbol accounts** under one accounting rule. No cross-coin context or combined allocation.

| Work order | Proposed DEV design | Reason |
|---|---|---|
| A·ETH | ETHUSDT 1h trend pullback, both sides, 48h maximum | ETH F1 had six positive signs, BTC six negative. Use the middle slope threshold and shorter horizon to limit occupancy. F1_C_96H failed its pooled drawdown check. |
| B·BTC | BTCUSDT daily long-to-cash exposure, 4h trend inputs and 5m variance | X1 trails BTC in native cumulative R but leads on common dates. Both paired lower bounds were negative. Isolate timing and risk on one asset. |
| A·BTC | BTCUSDT 4h entry into an unusual premium or discount, 24h maximum | A second source of opportunities with distinct failure modes. Test immediate price reversal separately from funding receipts. A mark/index spread can normalize without a profitable traded-price move. |

These are correlated DEV leads (E 10–15, 34–39, 47–53). A·BTC uses the same BTC feed. Skip it if basis or settlement lineage fails. **F5_B_96H and its failed LINK verification stay closed**, including reruns, retuning and use as a control. SOL is mixed. Given weak pooled F4 results, use short/long realized-volatility compression as context first. SOL and standalone volatility release remain deferred pending empirical justification and Owner ratification. Also defer spot/OI extensions, DATA-05, X2, multi-leg and portfolio work. No transfer veto.

## 2 · Exactly nine selectable policies

### A · Two immutable opportunity tapes, three actions per tape

Generate raw triggers on contiguous closed bars. Key by rule hash, symbol, decision t and side s (long +1, short −1). C is traded close. Training and replay share one eligibility rule. At t require valid inputs, both decision and actionable open within the operating window (§3), and no open position or pending order in that branch. Becoming free by entry cannot restore eligibility. Reserve orders until fill or cancellation. Recheck validity at the scheduled open, with no catch-up. A 24/7 entry analysis is diagnostic only, excluded from fitting, selection and qualification. Protective exits remain active around the clock.

* **ETH.** Use the sign of prior `ema_slope_20_atr` as s. Require its magnitude ≥0.35, prior `trend_efficiency_20` ≥0.30, s·(C[t−1]−C[t−2]) < 0, s·(C[t]−C[t−2]) > 0 and rising `rel_trade_count_20`. Invalidate a long at or below the prior low, a short at or above the prior high, checked again at entry. This retains the recovery trigger in Aref `f1_trend_pullback.py:4–17`.
* **BTC.** Let z = (current `mark_index_basis_bps` − prior median)/(1.4826 × prior MAD), using the preceding 42 bars for a weekly reference. Require positive scale. When |z| first crosses from below 2 to at least 2 with sign(basis) = sign(z), set s = −sign(z). Two robust scales define a shock without fitting tails. Fade expansion for at most one day, with no funding-rank trigger. Aref `f5_basis_dislocation.py:35–42` defines the excluded release rule.

| Branch | Rule at t | Learning inputs |
|---|---|---|
| A0 | Take every eligible opportunity | None |
| AD | ETH requires s × taker imbalance > 0. BTC requires −s × latest known daily carry > 0. | Participation confirms recovery, or the fade is on the receiving side at last settlement. |
| AL | Take if predicted net stop-R > 0 | Start with side, estimated round-trip friction divided by planned stop fraction and setup strength (ETH prior absolute slope and efficiency, BTC absolute z). Add the continuous AD variable, `vol_compression_ratio_6_60` and s × current EMA slope for local regime. |

Use `taker_buy_imbalance` and cadence-normalized `funding_event_carry_bps_day` as published by t. Missing trigger inputs suppress generation for all arms. Record missingness by arm and report the common complete-input comparison. No rejection quota or standalone A0 profit gate.

**Training target.** Use AL’s chronological eligible set before filtering. Price eligible signals in isolation, including pre-fit signals (AL flat) and gate declines, only if executable at the scheduled open. Exclude blocked, off-hours, canceled and unfilled events. Labels never change account state. Use S1 fills and exits at reference capital. Divide net P&L by initial quantity × rounded stop distance. Weight overlaps by mean inverse concurrency. Reconcile shared, skipped, blocked and replacement IDs, occupancy, price, costs and carry on the actual account paths.

**Diagnostics only.** Refit without the added context block. Also thin A0 by comparing a uniform hash of event ID to AL’s prior-quarter take fraction before occupancy (first quarter take all). Replay both. Check calibration against mature net R, regime activity and how much gain survives simple inactivity.

### B · Separate the risk forecast from the direction decision

At 00:00 UTC sum squared 5m traded log returns by complete UTC day. V1, V7 and V28 average those sums over the trailing day, week and four weeks. They capture shocks and slower risk. Set b = 1% daily (Xref `signals.py:11–15`) and w(v) = min(1, b/√v) for positive finite variance.

| Selectable | Target fraction of NAV | Question and parent |
|---|---|---|
| BD | w(D), D = (V1 + V7 + V28)/3 | Does faster, fixed risk adjustment improve on M = w(V28)? |
| BL | w(L), learned correction to D | Does learning improve on BD with the same information? |
| BT | g × w(D), g = [1 + tanh(log(C[t]/C[t−28d])/√(28 V28))]/2 | Does slow timing improve on exposure-scaled BD? Use closing 4h prices, no short leg. |

BL predicts y, the sum of squared 5m log open-to-open changes from t+5m to t+24h+5m. Regress log(y/D) on log V1, log V7 and log V28. Set L = D × exp(prediction) × training mean of exp(residual) to restore variance units. Compare log(L) + y/L against log(D) + y/D, calibration and behavior on high-loss days.

**Controls only.** Replay cash, initially fully funded BTC perpetual buy-and-hold, M and each scaled parent. Scale today’s parent by min(1, sum of candidate targets / sum of parent targets) over the **preceding** 28 decisions, using 1 only for initial warm-up with valid inputs. Report residual exposure and beta mismatch. No ex-post volatility scaling. Run g × w(L) against BT for interaction. Repeat BD, BL and BT without the band to measure friction savings. Attribute gross price, signed and absolute time-weighted exposure, realized risk, turnover, financing, downside and net NAV.

**One learner.** Standardize within each mature training prefix using its fitting weights, normalized to mean one (unit weights for B). With W = Σw, use μ = Σwx/W and population variance Σw(x−μ)²/W. Drop constants. Fit weighted ridge with summed weighted squared error, unpenalized intercept and alpha = W, halving orthogonal standardized slopes. Learn residual correction on training data only. No grids or threshold search. Six A plus three B policies exhaust the budget. Conditional sizing, holding and checkpoint exits remain optional future Hybrid-ML decisions outside these nine. Promoting a diagnostic requires a new registration.

## 3 · One economic replay, two decision rules

**Defaults for Owner review.** Start flat with 10,000 USDT per alternative to expose lot effects, zero idle yield and intended gross ≤1× NAV in linear USD-M perpetuals. A budgets b/2 per stop for gap headroom. Stop risk and daily volatility remain distinct. Verify historical tick, step, minimum notional, fee tier and margin before interpreting feasibility.

**Missing inputs in either line.** Missing, stale or invalid required inputs, unsupported fits and unusable predictions mean **no new risk** for that branch. Block entries and increases while preserving valid reductions and protective exits. No automatic policy switch. Any fallback must be preregistered and economically validated against this default before use. Report reasons, coverage and fallback economics separately. Accounting gaps still invalidate affected spans.

* **A** assumes alerts 00:00–15:59 UTC (08:00–23:59 Shanghai), review by the +15m open, unattended brackets and scheduled expiry. Block while busy at decision. Set d = max(2 × decision-frame `atr_pct_14`, 5 × 0.0013) for two typical ranges with base friction ≤20% of planned stop distance. At decision close P, quantity = floor-to-step of min(NAV/P, 0.005 NAV/(P d)). From entry open set an outward tick-rounded stop d away in fractional terms and one full target two rounded distances away. Use `ExitSpec` with elapsed horizon. Gap stops execute at the worse open, intrabar ties stop first, targets receive no improvement. Exit remaining units at expiry open. Count ambiguities.
* **B** assumes scheduled review and +5m execution. If |target − marked weight| × max(√V28,b) exceeds 0.1b, trade to target using decision NAV and mark, rounding toward zero. Inside this ten-basis-point daily risk tolerance, hold units. Exits and cap reductions override the band.
* **Both** fix orders before the eligible traded 5m open. Reserve costs within available capital. Cancel invalid increases at the open. Log drift, missed orders, dust and limit breaches. Reduce excess at the next actionable review. Insolvency, uncertain margin safety or infeasible protection blocks eligibility. Verify delay, order types and attention prospectively.
* **Costs.** S1 charges 5 bp of fill notional and 1.5 bp adverse slip per side. Replay 1.5× both, adverse-only funding (discard credits), slower action (A +30m, B +15m) and all three together. A +5m is a legacy sensitivity. Freeze scoring rules and base-trained models. Recompute order eligibility, fills, occupancy, sizes and NAV.

**Invariant.** For signed coins q, synthetic cash K and mark m, NAV N = K + q·m. A fill Δq at slipped price p changes K by −Δq·p − fee and q by Δq. Funding changes K by −q·m·rate. Report daily turnover Σ|Δq·p| / opening NAV. Show slippage versus unslipped fills once. Identical fills, settlements and marks must give identical paths. Compare decimal daily r = N_end/N_start − 1, compounded wealth and drawdown. Stop-R and target-vol R remain separate diagnostics.

**Clock.** Process completed-bar protective fills, settle surviving pre-open quantity once, then snapshot midnight NAV. Funding at 00:00 belongs to the day just ended. Decisions see only completed data. Gap stops, expiry and queued fills at that open follow settlement, exits first, in the new interval. Require a closed mark available at valuation and settlement, exact on-grid or under 5m old off-grid. Reject ambiguous off-grid ordering. No stale marks, silent close proxy or inferred zero funding. This resolves Xref `engine.py:60–73` versus F `replay.py:881–896` for new runs.

**Boundaries.** Predeclare common dates per comparison, retain flat days and show native versus synchronized totals. Check gaps **before** intersection. Unresolved gaps affecting held risk, execution or funding invalidate the paired span. Never splice away a loss. Flatten with costs 10m before exclusive end so the fill bar closes strictly inside, then hold cash. Admit A only if the longest delay plus full horizon fits. No refit liquidations.

## 4 · How much can be learned from DEV

**Before outcomes.** DATA-04 counts cover a wider universe (G 4–8). First inventory permitted metadata by symbol, source and frame for hashes, versions, warm-up, ranges, gaps, schedules and tick changes. Later, with L1 permission, measure joint support with DATA-03 on exact UTC grids. Enforce close ≤ available ≤ decision, as-of settlement joins with declared cadence, unique monotone keys and missing flags. Never bridge gaps with shifts. Use existing definitions for necessary rolling inputs. Flag unknown historical availability.

**Chronology.** L1 is [2021-12-01, 2026-05-01) UTC, all exposed. Use December for initial warm-up where sufficient and 2022 for estimation, allowing a full annual cycle before scoring. Start all paired books flat on 2023-01-01. Refit on expanding history each UTC quarter through April 2026, a low-cost cadence allowing multiple slow-risk windows per update. Keep the final stub, positions and costs. No random split or fresh-test claim.

Exclude labels whose full horizon or data availability reaches the fit time, even early winners. Purge the entry delay plus 48h or 24h for A and through next day’s delayed open for B. Recompute weights and transforms inside each prefix. Log training cutoff, model hash and out-of-fold decision before scoring. If disjoint mature spans cannot support the varying columns and intercept, or the fit fails, flag the fold and block new risk under §3. Any tuning needs a new trial and purged inner walk-forward.

**Support audit.** At most 1,612 calendar days and 1,216 scoring days give about 43 disjoint 28-day scoring windows before gaps. E’s 1,222 F1_B_48H trades are pooled under different rules. Count actual triggers, disjoint episodes, weighted effective rows (Σw)²/Σw², fitted degrees of freedom, gate disagreements, target changes and downside clusters by side, quarter and prior-volatility regime. Report block uncertainty and leave-one-quarter-out influence. Missing stress regimes or gains concentrated in one cluster limit inference.

**Earlier era.** Without delaying baseline, check authorized metadata for pre-December 2021 BTC then ETH contract continuity, trades, mark/index, funding, counts and taker fields. Estimate additional usable windows after warm-up. BTC variance training needs prices alone. Net replay still needs execution and financing. Seek narrow approval only if extra history unlocks unsupported fits or adds distinct conditions at reasonable cost. Compare added-prefix versus original training for drift on identical later folds as a registered DEV sensitivity. Dates and usability are unknown. Earlier data cannot confer independence.

## 5 · Decide what claim is worth buying

**Owner choices before outcomes.** Set daily NAV hurdles from minimum useful annual gain and attention or upkeep costs divided by capital and 365, avoiding double charges. Fix meaningful downside reduction, tolerated mean give-up ε, exposure mismatch, drawdown and stressed-loss limits. Define daily excess loss ℓ(r) = max(0, −r − b). Proposed ranking utility U = r − ℓ charges an extra dollar per dollar beyond budget, pending Owner ratification.

| Claim | One-sided prospective comparison on paired days | Limit of inference |
|---|---|---|
| A economic value | Mean r above cash hurdle. AD also clears incremental cost over A0. AL clears incremental upkeep over its frozen primary comparator. | Net policy value and, where tested, filter lift for this asset. |
| BD or BL risk utility | Mean ℓ(scaled parent) − ℓ(candidate) above the loss-reduction hurdle **and** mean r(candidate) − r(unscaled parent) > −ε. | Downside control for an existing BTC exposure objective. No directional Alpha required. |
| BT timing | Mean net r(BT) − r(scaled BD) above the timing hurdle, with positive net value over cash. | Timing relative to that executable control, conditional on adequate exposure match. |

**Hybrid-ML increments.** For each A setup report AL − A0 (bare) **and** AL − AD (simple filter) on paired calendars, including net return, fees, slippage, funding, turnover, exposure, drawdown and displaced trades. Register the primary rule before WP4. After WP4, freeze the higher S1 DEV mean-r control on common dates (tie to A0) by name before any confirmation access. The secondary contrast informs economics without a separate significance gate. For BL report applicable increments and downside versus buy-and-hold, M and BD. Its primary risk comparisons remain scaled and unscaled BD.

Require the DEV point margins, adequate support, tolerable exposure mismatch and compliance with risk limits under base and stress. For risk nominations also require less downside than the unscaled parent. Unresolved harm versus passive or simple controls blocks advancement. Report block intervals and break-even costs. Finish the slate, then rank within line by mean U on shared dates. Prefer simplicity then lower turnover within the upkeep margin. Nominate at most one per line. Zero, one or multiple policies may qualify independently. Joint use requires separate portfolio qualification covering shared capital, concurrent risk and execution. A broader Alpha claim needs a separately registered exposure benchmark.

**Precision before duration.** Orient each paired daily difference d so higher is better. With null margin h, estimate long-run variance Ω including autocovariances on DEV. Report effective days n·Var(d)/Ω capped at n. Zero variation or too few distinct clusters is unsupported. For a plausible mean above h use

> Calendar days ≈ Ω × (z[1−α*] + z[power])² / (plausible mean d − h)².

Stress costs and shrink stable cross-fold effects toward the hurdle. Include a no-benefit case. As arithmetic only, at one-sided α* = 0.025 and 80% power, excesses of 0.10 and 0.20 paired standard deviations require about 785 and 197 independent days. The roughly 226 elapsed L3 days imply neither usable support nor permission. Lower variance in a paired contrast can shorten a test.

Before freeze, estimate false-positive rate, joint power, minimum detectable benefit and tail support over affordable calendars. Resample synchronized daily vectors in contiguous blocks, recentering differences at null margins or plausible alternatives. Start with at least the holding or risk memory, extend for dependence and check doubled lengths and omitted regimes. Never bridge gaps. Calibrate one-sided studentized block-bootstrap lower bounds and support minima against rare-event instability. Set claim-specific power with Owner from missed-benefit cost, false advancement and time budget. Choose the shortest defensible horizon. If calibration or affordability fails, stay exploratory.

**Evidence ladder and error control**

1. **DEV** supports triage. Log every selector, asset, comparison, ablation, failure and revision. Report simultaneous intervals via paired block maxima across the new selectable contrasts where estimable. Prior selection precludes a clean historical significance claim.
2. **Optional prospective shadow**, only under a new grant, tests timestamps, coverage, actionability, stop handling and parity. It may support a predeclared variance-loss comparison on its own disjoint sample. It cannot certify profitability. A change consumes that stage.
3. **Scientific confirmation.** After WP4 the Owner chooses **one of two mutually exclusive routes** for independent confirmation of the frozen nominations, or defers. Compare independence and contamination history, expected usable support, calibrated power and practical time to decision from authorized provenance and WP4 projections alone. No outcome peek or access is granted here.
   * **Existing sealed L3**, beginning 2026-05-01 UTC. Retain the accumulated interval as an option if independently verified as unexposed and adequate for the claim. Freeze its exact bounds before any authorized opening.
   * **Genuinely prospective interval.** Register a fresh window starting strictly after freeze, disjoint from prior exposure and shadow scoring. Leave accumulated L3 sealed.

   Never pool routes or switch after a reveal. For either route, obtain a separate Owner grant and register dates, warm-up, training sources, hashes, causal updates, controls, margins, tests, support rules and one reveal. No overlapping scored observations, straddling labels, interim results or outcome-driven extensions. Only an isolated evaluator may process sealed inputs. For K frozen nominations propose one-sided family error 5% with α* = 0.05/K, subject to tighter existing limits. Every component of a joint claim must clear its margin at α*. Independently selectable claims or looks need separate allocation before access.
4. **Disposition.** Low support or inadequate precision is inconclusive. Contamination voids the interval. Preserve failures and consumed identities. No recycling, retry or fallback claim. A changed hypothesis needs new approval, accounting and disjoint evidence. Operational eligibility separately requires feature and signal parity, demonstrated latency and protective execution, risk checks, review and Owner grant. No scientific verdict enables L4, paper or trading.

## 6 · Smallest implementation and release sequence

**WP1 is implementable upon approval.** Work from isolated F. Port formulas selectively. No wholesale merges, second simulator, new store, production ABI or changes to archived semantics. Q = `packages/quant_research/src/quant_research`. Tests live in `packages/quant_research/tests`. All scopes below are prospective.

### WP1 · Copy-ready task contract · Synthetic accounting only

```text
PKG-R21-FINAL-CONVERGENCE / WP1 · R5 Light · Requires explicit Owner grant
Work from isolated foundation 5d0473242d5a9b69a210406912e7d73dcab319d4.
Only create these two files
  packages/quant_research/src/quant_research/v2/economics.py
  packages/quant_research/tests/test_v2_economics.py

Implement one in-memory Decimal reducer for synthetic fills, settlements and marks.
Trace time, phase, signed quantity, cash, fee, reference, source and NAV. Convert
FillEvent by Δq = side × qty_delta (entry positive even on shorts). For identical
fills compare episode and target paths. Post −Δq × slipped price − fee to cash,
settle −q × mark × rate once and value NAV as cash + q × mark. Process completed
protective fills, funding, midnight snapshot, then open fills with exits first.

Synthetic inputs only. No policy logic, models, readers, market or holdout access,
sweeps, registry, artifact writer, production or canonical edits. Preserve all locks.

* Hand-check longs, shorts, partial reductions, reversals and terminal paths.
  Start with 1,000 cash, buy two at 100, mark 110, settle +1% and sell at 110.
  Zero friction gives 1,017.80 on both paths or 982.20 for the opposite trade.
  New entries at settlement pay zero then. Repeat with negative rates, fees and
  slip. Reconcile daily P&L exactly to terminal NAV change.
* Test midnight, partial before settlement, gap after settlement, tie, delayed fill,
  reversal, stale/missing marks, duplicate or disordered events, missing funding,
  wrong tick/lot, cutoff and terminal costs. Changing future exits must leave prior
  size and NAV unchanged. Flat NAV stays constant. Compare shared semantics with
  the foundation synthetic replay oracle. Explain intentional clock/mark differences.
* Run focused synthetic tests, then synthetic-safe execution/metrics regressions
  and applicable repository checks with real-data access denied. Stop on unexplained
  divergence, forbidden I/O or regression. Return diff, fixture traces and results
  for independent review. No self-acceptance or follow-on dispatch.
```

### Subsequent grants in dependency order

| Package | Depends on and allowed change | Exit evidence |
|---|---|---|
| WP2 · Feasibility | WP1. Read approved metadata first, then separately allowed L1 support only. New coverage report and minimal Q/v2 feed adapter with tests. | Lineage, early-era decision, cost/attention assumptions, coverage masks and stop/go per study. No outcomes. |
| WP3 · Policies | WP2. Narrow Q/v2 runner integration and episode/target rules, labels and fold driver with package tests. Reuse the event reducer. | Meet the synthetic criteria below plus prefix invariance, expiry and gap ties, replacement trades, band drift, availability, calendar intersection, label purge, deterministic hashes and ledger compatibility. |
| WP4 · DEV | WP3, frozen protocol and explicit empirical grant. Append only approved trial records and immutable run evidence. | Run A·ETH, B·BTC, then feasible A·BTC. One full comparison each including ablations and stress. Return economics, sensitivity, nomination or stop and estimates of support, power and duration for both confirmation routes. |
| WP5 · Confirmation | WP4, independent review and separate grants per stage. Isolated evidence only. | Follow the Owner-selected route in §5. Any future production parity work uses additive stdlib StrategyPluginV2, CausalMarketFrameV2 and StrategySignalV2 with a thin V1 adapter. Preserve the five frozen files and no core → research import. |

**WP3 acceptance only.** Require synthetic fixtures for each item below.

* **Eligibility.** Match pre-filter eligibility IDs for AL training and replay on the same prefix. Test operating-hour edges, pending orders or positions at t even if clear by entry, missed opens, cancellations and rejection of new risk on missing inputs or failed fits. A 24/7 diagnostic must not alter training or replay.
* **Stops and invalidation.** Exercise both sides of d = max(2 × ATR fraction, 0.0065). Floor order quantity to step at decision. From actual unslipped entry open, round stops outward (long down, short up), recompute distance and round the 2× target outward. Test non-grid prices and ETH prior-low/high invalidation at decision and entry, distinct from the stop. BTC has no ETH structural veto.
* **BTC horizon.** Document why the entry shock should reverse in traded price soon enough to cover friction and funding. The 24h cap allows six 4h periods while limiting trend, carry and displaced-trade risk as the shock ages. This is a hypothesis. Test expiry exactly 24h from fill across midnight, with scheduled synthetic settlements and no profit credited solely for basis normalization.
* **Ridge.** Test unequal weights, dropped constants and future outliers. For x = (0, 2) with weights proportional to (1, 3), require μ = 1.5 and population variance 0.75. With one standardized predictor and alpha = W the fitted slope must halve versus unpenalized weighted regression. Validation rows cannot change training transforms or coefficients.

**Migration seams.** Reuse F `v2/feed.py:40–68,94–143` and boundary-enforcing readers. Enforce mark and funding completeness over optional inputs and avoid mandatory ATR in B. Separate `v2/runner.py:96–137` scheduling from sizing and daily posting. Reuse `ml_research/empirical/replay.py:381–475,617–711` exit and funding logic with a single cash posting. Preserve archived entry points. Adapt `v2/metrics.py:44–62,106–122` gap, calendar and block primitives to NAV. Use empirical `models.py:41–75,426–452` for weighting and ridge without pilot purge or selection defaults.

**Identity.** Keep F `v2/ledger.py:10–92` and all 13 fields. Link immutable manifests by evidence path and hash, including parent shards, inputs, policy, opportunity set, fits, scenarios and attempts. Validate sequence and identities across shards. Preserve archived M_global = 34, consumed M_2.0 ≥ 1, 36 discrete and 12 continuous searches plus controls. Exploration changes no M. Reserve frozen identities before reveal and count once under the authorized continuation. No reset or repurposed pool.

### Owner decision checklist

- [ ] Decide canonical freeze and whether to grant WP1 alone after review.
- [ ] Before WP4 ratify the nine-policy scope, operating window, capital, costs, risk limits, utility, margins, comparator rule and any preregistered, validated fallback. Grant each package separately.
- [ ] After WP4 select zero or more nominations within the per-line cap. Freeze primary comparators and claims. Choose sealed L3, a new prospective interval or deferral using §5. Authorize any confirmation separately.

## 7 · Scope record

The original planning pass verified the package SHA256SUMS including the task prompt by hash. Research reads were D, E and G plus local Git identity/tree metadata and targeted source excerpts or symbol lists at G 11–16. Main resolved to `5488078ddfaaa797b5ff3a09b183bf1481be5041`. F = `5d0473242d5a9b69a210406912e7d73dcab319d4` (v2 contracts, exits, feed, runner, metrics, ledger, ml_data features, readers and feature-store interfaces, empirical replay, evaluation and models). Aref = `aab02df02e262f87ad73a2ae4039fd3003e25946` (alphas common, F1, F4, F5). Xref = `f4694451b7067c02abaedbb077daefe27a2fefa3` (x1 signals and engine).

This revision used the sealed blueprint and its checksum. Writes are limited to `output/FINAL_BLUEPRINT.md` and `output/SHA256SUMS`. No raw data, holdout, new outcomes or historical plans read. No trials, fits, acquisition, code or canonical changes, dispatch or execution. HOLDOUT from 2026-05-01 UTC stays locked, B2 frozen, S9 default off, F2-B closed and TRADE_MODE disabled. Coverage, actual costs, attention, power and usefulness remain unknown. The next decision is whether to authorize WP1 alone.
