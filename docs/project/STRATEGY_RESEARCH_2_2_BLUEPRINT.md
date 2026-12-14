# Strategy Research 2.2 V1.2 — Hybrid-ML decisions per opportunity

**Active research design · 2026-12-14 (UTC+08).** The Owner directed this revision and task replan. The aim is to discover executable Alpha and improve net account value. This is a planning decision. No implementation, data access, experiment or dispatch is granted.

**What changes.** V1.2 makes conditional choice of a complete trade plan the central S2 question. Mechanisms supply opportunities, falsifiable information and economic controls. They can also compete on their own merits. A positive standalone rule is unnecessary for investigating conditional value. The first proposed test is a small ETH decision problem in the [S2 work plan](S2_HYBRID_ML_PLAN.md). [ACTIVE_QUEUE](ACTIVE_QUEUE.md) controls task status.

**Lineage.** This revision supersedes V1.1 for research priorities and task sequencing while retaining its three stages, lifecycle, scenario, accounting and confirmation rules. The Owner-ratified V1.1 source in `PKG-R22-PRE0-ASTRA-COMPREHENSIVE-DESIGN` has SHA-256 `ccebd10102c5833170c7c671ea6ccc3c6e0d9de0dff3a1b2cd8e0fb6fe27be11`. Its planning reviews apply to that version only. The original Hybrid-ML design informs the interaction between state, entry, exit, execution and portfolio constraints. Closed results remain closed.

## Reading contract

Use this blueprint and the assigned portion of the work plan. The sealed V1.0 reference (`46cd92215a27db4f930522be1c62670178801e27f2e2077dca751c1370497ce2`) is optional for specific details on lifecycle (C/D), sources (E), mechanisms (F), learning and counterfactuals (G), accounting (H), methods (I), reuse (J), allocation (K) and runtime (L). Its initial sequencing and numerical examples do not control. The [registry](../RESEARCH_REGISTRY.md) governs eligibility.

## 1. What to build toward

Keep one economic contract for discrete trades, continuous exposure and shared capital. D0 applicability, D1 opportunity, D2 entry, D3 sizing, D4 management and D5 exit are decisions that a policy can combine. A strategy can act around the clock on bars, transactions or events. Use the slowest adequate observation and execution resolution for each claim, and investigate faster decisions whenever their information or execution value warrants it.

```text
Available observations → causal state → opportunity or target exposure
    → feasible decisions → reserved orders → fills → positions, cash and NAV
           ↑                                      │
           └──────── current risk and capital ─────┘
```

The target is an economically competitive, eventually autonomous personal trading system, not a conservative validation exercise. Research the attainable net risk-return frontier, capital efficiency and useful Alpha under realistic execution, financing and capital constraints. Risk appetite, leverage, exposure, holding horizon and utility are justified study choices, not universal ceilings. Use the existing asset universe, prioritizing BTCUSDT, ETHUSDT and SOLUSDT; no new-symbol expansion. Independent single-asset, direction- or regime-specific qualification is valid; neither cross-asset profitability nor a universal policy is required. Exploratory conditional discovery is welcome, but retrospective selection is not independent evidence. No universal manual response window, minimum trade count, return, win rate, significance, model/feature/strategy count or experiment cap. Bound individual studies and expand by evidence, not by program-wide quotas.

Keep two views of value. Compare one decision from common feasible pre-action states under a specified continuation. For account claims, run each policy independently over common dates, recomputing occupancy, pending commitments, displaced opportunities, financing and compounding. Preserve flat days and native coverage. A different generator can create a different population. Compare such generators on a common decision clock or account calendar, and use shared events only for explicitly conditional questions.

## 2. S1 · Reuse the accepted offline foundation

S1-A and S1-B were integrated locally at `254da442` over `4a9de232`. Reuse the following contracts within their accepted scope. `Q` is `packages/quant_research/src/quant_research`. The common record carries instrument, source, event or interval time, availability, time unit, value, quality and provenance. Recheck changed semantics and material gaps only.

### S1-A · PKG-R22-S1-A-LIFECYCLE-KERNEL

**Reuse** the synthetic offline replay loop under `Q/r22/` with a policy input, execution adapter and economic state transition. Keep WP1 `Q/v2/economics.py` intact as the Decimal oracle on compatible tapes. Reuse its posting conventions. Start with one linear perpetual and signed quantity changes. A target weight can produce the same order intent as an episode. Add richer exchanges, instruments or order types when a study needs them.

- Track activation, remaining and cumulative filled quantity, cancellation effectiveness, protection, reserved capital and risk. An order cannot consume price movement preceding activation. A cancellation request leaves exposure possible until effective. Protect actual fills, including residuals after a terminal cancel. No full exchange messaging subsystem is needed for a bar claim.
- Apply each fill, fee and settlement once. Mark open exposure, preserve financing on the applicable quantity and charge terminal resolution. Track initial planned risk, confirmed filled risk and peak committed risk including possible pending fills. Keep the original denominator through additions and reductions. Derive detailed attribution on demand.
- Check initial margin and pending commitments before increases. Separately test whether adverse **mark** movement during open exposure could breach maintenance requirements. Use verified terms or identified proxy assumptions. Where exposure timing and intrabar extremes overlap ambiguously, stress plausible orderings. Model forced reduction with gap and execution costs, retain deficits and terminate insolvent paths. Missing mark evidence can leave high-exposure feasibility unresolved. Exact venue tiers and margin modes wait until they affect the decision.

**Accept on synthetic traces** showing WP1 parity for equivalent postings, prefix invariance, a partial fill racing cancellation with remaining protection, competing reservations, settlement versus exit, adverse intrabar margin breach despite a recovered close, gap insolvency and terminal costs. Explain intentional differences outside WP1's grid. Stop affected work on unexplained cash, quantity or timing discrepancies.

### S1-B · PKG-R22-S1-B-DATA-QUALIFICATION

**Reuse** the source-by-study readiness evidence and projection helpers under `Q/r22/market.py` or an equivalent disjoint path. Reuse the DATA-03/04 manifests in V1.0 E.1, Parquet readers and causal joins. Start with metadata. Under explicit non-outcome DEV scope, check bounded projections, gaps, source alignment, release lag, warm-up, boundary behavior and effective instrument filters. Test missing buckets, mixed time units, delayed observations and cutoff rejection.

- Qualify BTC/ETH 1m and Core-3 5m trade, spot, mark, index, premium, funding and derivatives inputs as applicable. Separate 5m OI timestamps from demonstrable availability. Retain field-specific ratio gaps. Check historical tick, lot, fee and settlement assumptions.
- Investigate earlier comparable history, SOL 1m, aggregate and individual trades, bid/ask and selective depth as potential **new information**. Identify archive versus prospective capture, retained IDs, aggressor and sequencing semantics. Use only authorized metadata or bounded probes. Unknown coverage stays unknown. Material downloads belong to targeted S2 work.
- For each proposed expansion report the usable interval, missing fields, claim enabled, measured sample bytes, processing time, peak memory and temporary disk where obtainable. Extrapolate from representative quiet and active partitions, including derived outputs and repeated replay reads. Label estimates and unmeasured costs. V1.0 E.4 ranges are planning examples.

**Accept per claim** as usable, usable under named scenarios, or unsupported with the smallest useful next probe. A supported 5m study can proceed while quote history remains unresolved. S1-B generates no trade outcomes or policy selections.

**Working practice.** Use R5 Light for design, fixtures and metadata where applicable. Use R5 Ordinary admission and the verified exclusive lock for heavy scans or regressions, one heavy group at a time. Apply R4.3 to future executor selection and opposite-family review. Use the offline QA runner for affected tests. Allow ordinary repairs within scope. A consumed single-use grant cannot be retried. Record the rationale and comparisons with the study.

## 3. Resolve ambiguity without building a state tree

WP2 recorded 2,060 off-grid funding timestamps per BTC/ETH symbol. An offset alone establishes no collision or publication time. WP4 ETH had five ambiguous reference labels. Two early failures persisted across fourteen fits. The A0 and AD account tails of 66 and 59 days remain unpriced. These facts explain the change and give no permission to rerun R21.

1. Verify source semantics independently of P&L. Preserve actual timestamps. Use finer observations where they can settle the ordering. A more precise clock alone cannot identify an intrabar fill.
2. If either event could have occurred first, run two predeclared full paths. At unresolved collisions, `PROTECTIVE_FIRST` settles funding on the residual quantity and `FUNDING_FIRST` settles on the pre-fill quantity. Respect known ordering everywhere else. An already active protective order may execute. A decision using the bar close cannot act earlier in that bar.
3. Share only immutable sources and scenario-invariant causal features. Isolate labels, fitting, model updates, policy memory, orders, positions, funding and NAV. Pair candidate and control under the same scenario. Report ranking changes. Two paths measure sensitivity and provide no exhaustive bound. If no credible path exists, mark the affected claim unsupported.

A preregistered local training-label exclusion can preserve a usable fit. Retain the reason, measure concentration by side, volatility, regime and financing proximity, and test plausible adverse values if exclusions could change the conclusion. Never remove realized account events or losses. Common-state decision comparisons remain useful without a general fork-and-merge engine.

## 4. S2 · Learn which plan adds net value

**Primary result.** Measure the change in executable account value from choosing different plans for different opportunities. At each decision, use information available then to choose no trade or a plan specifying direction, entry timing and expiry, size, protective stop, profit target and holding limit. The plan may include a conditional entry and predetermined exit rules. Repeated optimization while holding a position is optional and needs its own incremental case.

### Three parallel lines of work

| Line | Reusable output | Economic test |
|---|---|---|
| Mechanisms and factors | Causal opportunity streams, including declines, interpretable state features and simple executable peers | Does an additional observation change a decision profitably on the same population? |
| Economic labels | Feasible alternative outcomes from the same pre-action state under specified execution and continuation | Can the difference in action value be identified after costs and missed alternatives? |
| Hybrid-ML decisions, primary | Conditional outcome estimates and a constrained choice of plan, including abstention | Does the policy beat cash and relevant fixed or simpler adaptive peers at comparable risk? |

Start learning and label work against one shared example while mechanisms supply inputs. Extend a mechanism through the same replay and reporting interfaces. Build a separate complete strategy only when it answers a distinct question. The [first pilot and subsequent contrasts](S2_HYBRID_ML_PLAN.md) can proceed independently of legacy lane closeout.

### From forecasts to orders

1. Form a causal state from market observations, current portfolio commitments and the origin's history. Support `generator_kind = DETERMINISTIC | LEARNED`. A native learner may emit long, short or flat directly on an eligible clock. Preserve the full risk set so a successful trigger never defines its own evaluation population.
2. Compare a small set of feasible, economically distinct plans. Use the observed action and supported alternative replays, including nonfills, expiries, partials and financing. Mark unknown paths explicitly. Never train on the hindsight winner as if it were an observed optimal decision.
3. Estimate the conditional distribution of net outcomes given state and plan. Use its mean, downside, fill probability and capital time only where they inform the choice. Choose the highest-value feasible plan under stated risk and liquidity constraints. Retain cash when there is no credible positive alternative. Count execution costs once. Test learnable differences before adding model complexity.
4. Attribute selection, timing, stop/target, duration and sizing gains against progressively simpler executable peers. Evaluate plan interactions directly when informative. Price size changes through fills and margin. At equal initial risk, distinguish useful information from extra exposure. Then test the best feasible capital allocation against volatility sizing, equal risk or priority rules as appropriate.

**Evidence.** Separate forecast calibration, paired decision lift and complete account economics. A model can improve prediction while destroying value through turnover or displacement. Report all three levels. Group related events, preserve informative missingness and compare on common dates when generators differ. If one component suffices, keep the simpler policy. A smaller loss is useful attribution, with no positive Alpha claim. A repeated failure to clear observable friction should redirect research to different information.

**Fast DEV.** Begin with a realistic base and an informative adverse case. Add fill, latency, financing or liquidation variations where they could change a decision. Fit chronologically with full label maturity, training-only transformations and appropriate overlap handling. Report distinct episodes, disagreements, concentration and paired economics. Use heavier inference, censoring adjustments, sequence models or sequential learning where support and identification justify them. Preserve all meaningful alternatives. Expand a promising branch, buy information for a decision-sensitive uncertainty, or close a low-value branch. A useful acquisition test is the fill rate, cost or latency at which the preferred action changes. Measure that variable first if the crossover falls inside its plausible range.

**Execution fidelity.** Bar, trade/quote and book-aware simulation are complementary, not sequential gates. Preserve event, publication/availability, decision, activation and fill clocks; price touches alone do not establish actual maker fills or queue priority. Include spread, fees, slippage, funding, partial fills, expiry, cancellation, adverse selection, latency and opportunity cost as material, without double-counting. Test feasibility under historical instrument terms or disclosed scenarios. Use prospective collection where archival data cannot identify the claim.

**Owner economics.** Show net R per originating opportunity and per filled trade, capital-time used, growth, drawdown, recovery and tail loss. Include zero trading P&L for unfilled orders and measure missed value against a feasible alternative. Compare risk controls against a matched parent and disclose return sacrificed. Separate matched-risk attribution from the search for better feasible sizing, including higher leverage. All V1.0 return, exposure, risk, effect-size and compute examples are illustrative. Choose practical margins for the particular use and capital before confirmation. Leverage alone earns no Alpha claim. For dynamic sizing report planned/filled, incremental and peak committed risk, residual exposure and capital-time; preserve the original risk basis and never attribute extra exposure to Alpha merely through a small initial denominator. Define a comparable ex-ante risk basis for policies without a fixed stop. Low standalone utilization is not a veto on unit-risk edge; any shared-capital benefit needs its own account evidence.

**Record once.** Generate a compact run record from configuration and execution with parent, identity, brief mechanism rationale, hashes and source pins, calendar, folds, scenarios, selectable choices, attempts, outcomes and status. Derive compatible ledger rows automatically where required. Preserve negatives, failed accesses and genuine search branches. Distinguish identical retries from new choices. Keep `M_global=34`, `M_2.0=1` and the immutable chain through WP4 sequence 313. Recheck the parent before appending. State DEV counting in each empirical grant. Add a prospective pool only if needed. No silent rerun of F5_B_96H, H33/H34 or R21 F1. For a stopped family record a distinct ID, genuinely independent source and written rationale inline. A new model or clock alone cannot reopen it.

## 5. S3 · Confirm valuable candidates and verify execution

Freeze the candidate, causal eligibility, adaptation procedure, comparator, economic margin, risk assumptions, search family, support plan and reveal rule. Choose one verified independent route before reveal under a separate grant. Use a genuinely prospective interval or a verified uncontaminated sealed interval. Address actual selection, dependence and multiplicity. Never pool or switch routes after reveal. Exposed DEV remains exposed, including new sources on previously seen dates.

Build candidate-specific feature, decision and simulated execution parity when useful. Defer the full runtime ABI, export infrastructure, gateway and operational state machine until there is a real consumer. Before future automated use, verify residual protection, stop-first handling, reconciliation, idempotency, restart, stale data and measured latency. Scientific confirmation, operational qualification and live authorization remain separate.

## 6. Review disposition and boundaries

Historical planning reviews `QA-SOL-R22-ASTRA-DESIGN-V1-20261213`, `QA-NEON-R22-PRE0-ASTRA-V10-20261214` and `QA-NEON-R22-ASTRA-V11-DELTA-20261214` cover the earlier design and amendment. See [PROJECT_STATE](PROJECT_STATE.md) for scope. Neon WEB subsequently supplied a favorable V1.2 planning review on docs `bec7301`, reporting direct document and reference-code inspection and successful document validation. Sol WEB concurs with proceeding to H1/H2 task preparation, incorporating the review refinements in the S2 work plan. This is planning concurrence, not implementation QA or economic acceptance. See [PROJECT_STATE](PROJECT_STATE.md).

**Judgment.** Adopt the three-stage plan. Allocate effort by decision value even when several lanes can start together. Preserve common-state attribution alongside independent uncertainty paths. If plausible costs, event orderings or margin terms reverse the ranking, withhold the superiority claim and identify the measurement that would resolve it. Continue other supported work. Optional features, a full book simulator, universal sample thresholds and a production platform are unnecessary for starting discovery.

R21 stays `NO_NOMINATION / STOP`, K=0. L3 from 2026-05-01 UTC stays sealed. Frozen B2, S9 DEFAULT_OFF, F2-B CLOSED, registry v0.3.12 OPPORTUNITY_ONLY, TRADE_MODE DISABLED and TRADE_API_KEY NOT_CONFIGURED stand. This baseline authorizes no dispatch, implementation, acquisition, experiment, integration, promotion or trading. The next step is the shared H1/H2 interface and parallel task preparation, including optional H5-A light feature adaptation; H3 is the first bounded economic comparison.
