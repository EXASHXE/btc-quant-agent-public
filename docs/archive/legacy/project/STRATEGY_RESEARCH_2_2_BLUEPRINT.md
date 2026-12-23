> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

# Strategy Research 2.2 V1.2 — Scientific Charter

**Active charter · 2026-12-14 (reconciled 2026-12-18).** Governs causal execution, economic attribution, ambiguity handling, and S3 confirmation for Strategy Research 2.2. Active work plan: [S2_HYBRID_ML_PLAN](S2_HYBRID_ML_PLAN.md) · Verified state & evidence: [PROJECT_STATE](../../../project/PROJECT_STATE.md) · Live queue: [ACTIVE_QUEUE](../../../project/ACTIVE_QUEUE.md) · Eligibility: [RESEARCH_REGISTRY](../../../RESEARCH_REGISTRY.md).

**Lineage.** Supersedes V1.1 for research sequencing while retaining its three stages, lifecycle, scenario, accounting, and confirmation rules. Owner-ratified sealed V1.1 source (`PKG-R22-PRE0-ASTRA-COMPREHENSIVE-DESIGN`): SHA-256 `ccebd10102c5833170c7c671ea6ccc3c6e0d9de0dff3a1b2cd8e0fb6fe27be11`; optional detailed V1.0 reference: SHA-256 `46cd92215a27db4f930522be1c62670178801e27f2e2077dca751c1370497ce2`. Closed historical results remain closed.

## 1. Objective & Unified Economic Contract

Keep one economic contract for discrete trades, continuous exposure, and shared capital across `D0` applicability, `D1` opportunity, `D2` entry, `D3` sizing, `D4` management, and `D5` exit. Use the slowest adequate observation and execution resolution for each claim, and investigate faster decisions whenever information or execution value warrants it.

```text
Available observations -> causal state -> opportunity or target exposure
    -> feasible decisions -> reserved orders -> fills -> positions, cash and NAV
           ^                                      |
           +-------- current risk and capital ----+
```

- **Target:** An economically competitive, eventually autonomous personal trading system under realistic execution, financing, and capital constraints. Prioritize `BTCUSDT`, `ETHUSDT`, and `SOLUSDT`. Independent single-asset, direction-, or regime-specific qualification is valid; cross-asset universality is not required.
- **Two views of value:** (1) Common-state paired comparison of one decision under a specified continuation (`L2`); (2) independent full-account simulation over common dates recomputing occupancy, pending commitments, displaced opportunities, financing, and compounding (`L3`). Preserve flat days and native coverage; compare distinct generators on a common decision clock or account calendar.
- **No arbitrary program quotas:** Bound individual studies by evidence, not universal trade-count, return, or experiment caps. Retrospective selection is never independent evidence.

## 2. S1 Foundation (Integrated & Reused)

Accepted offline foundation is integrated locally at `research/foundation @ 254da442` over R2.1 `4a9de232` (reusing WP1 `Q/v2/economics.py` as Decimal oracle, `Q/r22/lifecycle.py` for order/reservation/fill/funding/margin replay, and `Q/r22/market.py` + `DATA-03`/`DATA-04` manifests for causal projections). Reuse within verified scope; recheck changed semantics and material gaps only:
- Orders cannot consume price movement preceding activation; cancellations leave exposure possible until effective; actual fills (including cancel-race residuals) must be protected.
- Apply each fill, fee, and funding settlement once; preserve the original risk denominator through additions/reductions; test adverse **mark** maintenance-margin breaches separately from close prices and terminate insolvent paths.
- Keep `DATA-03`/`DATA-04` cutoff guards (`< 2026-05-01 UTC`), missingness, release lags, and disclosed proxy assumptions explicit.

## 3. Resolving Ambiguity Without a State Tree

1. Verify source semantics independently of P&L; preserve actual timestamps; use finer observations where they settle ordering (finer bars alone cannot identify an intrabar fill).
2. Discovery may screen one named ordering. When a conclusion depends on an unresolved collision, compare both predeclared full paths (`PROTECTIVE_FIRST` settles funding on residual qty; `FUNDING_FIRST` settles on pre-fill qty). Respect known ordering everywhere else; bar-close decisions never act earlier in that bar.
3. Share only immutable sources and scenario-invariant causal features. Isolate labels, fitting, model updates, policy memory, orders, positions, funding, and NAV; pair candidate and control under the same scenario.
4. Preregistered training-label exclusions may protect fit quality if concentration and adverse sensitivity are checked, but **never remove realized account events or losses**.

## 4. S2 · Decision Value, Attribution & Execution Fidelity

Measure the change in executable account value from choosing feasible plans (including abstention / `CASH`) using causal pre-action state.

- **Separate three evidence layers:** Forecast calibration (`L1`), paired common-state decision lift (`L2`), and continuous account economics (`L3`). A model can improve prediction while destroying net account value through turnover, right-tail pruning, or displacement. Keep the simpler policy when complexity fails to add net value.
- **No hindsight training:** Evaluate feasible alternative replays (including nonfills, expiries, partials, and financing); never train on hindsight winners as observed optimal actions.
- **Fast DEV discipline:** Start with realistic base and informative adverse costs; expand latency, fill, financing, or liquidation stress where rankings could flip. Fit chronologically with full label maturity, training-only transforms, and overlap/group accounting. Measure crossover cost/fill-rate thresholds directly before costly acquisition.
- **Execution fidelity:** Bar, trade/quote, and book-aware simulations are complementary. Preserve event, availability, decision, activation, and fill clocks; price touches alone never prove Maker fills or queue priority. Include spread, fees, slippage, funding, partial fills, expiry, cancellation, adverse selection, and opportunity cost without double-counting.
- **Owner economics:** Report net R per originating opportunity and per filled trade, capital-time, compounded growth, drawdown, recovery, and tail loss. Separate matched-risk attribution from leverage/sizing search; leverage alone earns no Alpha claim. Always preserve the original risk denominator.
- **Record once:** Log meaningful DEV comparisons, failures, and choices in `exploration_log.jsonl` and track evaluated families explicitly (`M_v21`), preserving `M_global=34`, `M_2.0=1`, R2.1 `seq 2-313`, and closed identities.

## 5. S3 · Confirmation, Execution Verification & Boundaries

- **One-shot confirmation:** Before any Holdout reveal, freeze candidate identity, causal eligibility, adaptation procedure, comparator, economic margin, risk/filter assumptions, search family, and reveal rule. Sealed Holdout (`>= 2026-05-01 UTC`) requires explicit Owner approval and stays strictly segregated from forward telemetry; never pool or switch routes after reveal. Exposed DEV remains exposed permanently.
- **Execution qualification:** Before any separately authorized automated use, verify residual protection, stop-first handling, atomic ledger/fill accounting, field-level reconciliation, idempotency, restart recovery, sticky risk halts, stale-data guards, and measured latency. Scientific confirmation, operational qualification, and live authorization remain strictly separate.
- **Hard locks:** R2.1 `NO_NOMINATION / STOP (K=0)`, Holdout `>= 2026-05-01 UTC` sealed, `B2=FROZEN`, `S9=DEFAULT_OFF`, `F2-B=CLOSED`, Registry `v0.3.12 (OPPORTUNITY_ONLY)`, `TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`. Operational rules: [OPERATING_CONTRACT](../../../governance/OPERATING_CONTRACT.md).
