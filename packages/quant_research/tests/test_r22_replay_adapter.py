"""Dedicated offline synthetic tests for R22 lifecycle seam and bar replay bridge."""

from __future__ import annotations

from dataclasses import replace

import pandas as pd
import pytest
from quant_research._common import DAY, ZERO, D, ResearchError
from quant_research.ml_data.contracts import FRAME_MS
from quant_research.r22.lifecycle import (
    Intent,
    Record,
    Terms,
    replay,
)
from quant_research.r22.market import (
    DEV_CUTOFF_MS,
    DEV_START_MS,
    MarketProvenance,
    MarketQuality,
    MarketRecord,
    project_memory_stream,
)
from quant_research.r22.replay_adapter import (
    BASE_PROXY_COST,
    BTC_TICK_TRANSITION_MS,
    BarReplayBundle,
    ExecutionCostSpec,
    OpportunityLogEntry,
    apply_effective_order_filter,
    build_bar_replay_bundle,
    compare_study_runs,
    detect_ranking_reversal,
    evaluate_replay,
    map_record_quality,
    plan_target_transition,
    preslice_memory_frame,
    records_from_market_records,
    resolve_source_windows,
    verify_conservation,
)
from quant_research.records import ARCHIVE_FINAL_BAR, LookaheadError
from quant_research.v2.economics import Fill, Mark, Settlement, reduce_events

W5 = FRAME_MS["5m"]
BASE_T = DEV_START_MS + 10 * DAY
ETH_TERMS = Terms(D("0.01"), D("0.001"), D("0.10"), D("0.05"), 1_000, 3_000)


def _bar_rows(
    start_ms: int,
    prices: list[tuple[float, float, float, float]],
    *,
    width_ms: int = W5,
    vol: float = 500.0,
    skip_indices: set[int] | None = None,
) -> pd.DataFrame:
    skip = skip_indices or set()
    rows = []
    for idx, (o, h, lo, c) in enumerate(prices):
        if idx in skip:
            continue
        om = start_ms + idx * width_ms
        rows.append(
            {
                "open_ms": om,
                "close_ms": om + width_ms,
                "available_ms": om + width_ms,
                "open": o,
                "high": h,
                "low": lo,
                "close": c,
                "volume": vol,
                "quote_volume": vol * c,
            }
        )
    return pd.DataFrame(rows)


def _simple_bundle(
    prices: list[tuple[float, float, float, float]],
    *,
    mark_prices: list[tuple[float, float, float, float]] | None = None,
    spot_prices: list[tuple[float, float, float, float]] | None = None,
    skip_mark: set[int] | None = None,
    skip_spot: set[int] | None = None,
    funding_rows: list[dict] | None = None,
    terms: Terms = ETH_TERMS,
    eval_start_bar: int = 0,
    observation_lag_ms: int = 0,
    bar_execution_mode: str = "NEXT_OPEN_OR_CLOSE",
    strict_mark_coverage: bool = False,
    capacity_override: D | None = None,
    source_backend: str = "memory",
    term_basis: str = "PROXY_ASSUMPTION",
) -> BarReplayBundle:
    end_ms = BASE_T + (len(prices) + 1) * W5
    perp_df = _bar_rows(BASE_T, prices)
    mark_df = _bar_rows(BASE_T, mark_prices or prices, skip_indices=skip_mark)
    perp_s = project_memory_stream(
        perp_df, instrument="ETHUSDT", dataset="klines", frame="5m", start_ms=BASE_T, end_ms=end_ms
    )
    mark_s = project_memory_stream(
        mark_df,
        instrument="ETHUSDT",
        dataset="mark_klines",
        frame="5m",
        start_ms=BASE_T,
        end_ms=end_ms,
    )
    if source_backend != "memory":
        prov = MarketProvenance(
            source_backend=source_backend,
            source_paths=("/dev/null/fake_dev.parquet",),
            availability_basis=ARCHIVE_FINAL_BAR,
            source_time_unit="ms",
            cutoff_ms=DEV_CUTOFF_MS,
            manifest_sha256="a" * 64,
        )
        perp_s = replace(perp_s, provenance=prov)
        mark_s = replace(mark_s, provenance=prov)

    spot_s = None
    if spot_prices is not None or skip_spot is not None:
        spot_df = _bar_rows(BASE_T, spot_prices or prices, skip_indices=skip_spot)
        spot_s = project_memory_stream(
            spot_df,
            instrument="ETHUSDT",
            dataset="klines",
            frame="5m",
            market_type="spot",
            start_ms=BASE_T,
            end_ms=end_ms,
        )
    fund_s = None
    if funding_rows is not None:
        fund_s = project_memory_stream(
            pd.DataFrame(funding_rows),
            instrument="ETHUSDT",
            dataset="funding",
            frame="settlement",
            start_ms=BASE_T,
            end_ms=end_ms,
        )
    return build_bar_replay_bundle(
        perp_stream=perp_s,
        mark_stream=mark_s,
        spot_stream=spot_s,
        funding_stream=fund_s,
        eval_start_ms=BASE_T + eval_start_bar * W5,
        eval_end_ms=end_ms,
        terms=terms,
        term_basis=term_basis,  # type: ignore[arg-type]
        bar_execution_mode=bar_execution_mode,  # type: ignore[arg-type]
        observation_lag_ms=observation_lag_ms,
        strict_mark_coverage=strict_mark_coverage,
        capacity_override=capacity_override,
    )


def test_certified_dev_quality_not_mislabeled_synthetic_and_unique_sources():
    assert map_record_quality("memory") == "SYNTHETIC"
    assert (
        map_record_quality("data03_r2_parquet", term_basis="PROXY_ASSUMPTION")
        == "CERTIFIED_DEV_SCENARIO"
    )
    assert (
        map_record_quality("data03_r2_parquet", term_basis="VERIFIED_EXCHANGE_SPEC")
        == "CERTIFIED_DEV"
    )
    assert (
        map_record_quality("data04_v2_feature_store", term_basis="VERIFIED_EXCHANGE_SPEC")
        == "CERTIFIED_DEV"
    )
    with pytest.raises(ResearchError, match="Unsupported source_backend"):
        map_record_quality("unknown_backend")

    bundle = _simple_bundle(
        [(100, 102, 99, 101), (101, 103, 100, 102), (102, 104, 101, 103)],
        source_backend="data03_r2_parquet",
        term_basis="PROXY_ASSUMPTION",
    )
    assert bundle.quality == "CERTIFIED_DEV_SCENARIO"
    assert all(r.quality == "CERTIFIED_DEV_SCENARIO" for r in bundle.records)
    sources = [r.source for r in bundle.records]
    assert len(sources) == len(set(sources))

    # Unrecognized quality strings still fail closed in lifecycle.replay.
    bad_rec = replace(bundle.records[0], quality="UNAPPROVED_LABEL")  # type: ignore[arg-type]
    with pytest.raises(ResearchError, match="Invalid or duplicate fixture record"):
        replay(
            (bad_rec, *bundle.records[1:]),
            lambda _r, _s: (),
            cash=D("1000"),
            terms=ETH_TERMS,
            execution=BASE_PROXY_COST.to_lifecycle_execution(),
            funding_times=bundle.funding_times,
            scenario="PROTECTIVE_FIRST",
        )


def test_data03_open_vs_data04_availability_window_and_memory_preslice():
    eval_start = DEV_START_MS + 2 * DAY
    eval_end = DEV_START_MS + 5 * DAY
    win = resolve_source_windows(
        eval_start_ms=eval_start, eval_end_ms=eval_end, frame="5m", leading_bars=12
    )
    # B1: DATA-03 open_ms starts one bar earlier than DATA-04 available_ms (close_ms).
    assert win.data04_start_ms == eval_start - 12 * W5
    assert win.data03_start_ms == win.data04_start_ms - W5
    assert win.data03_end_ms == win.data04_end_ms == eval_end

    # Cutoff enforcement fails closed before any read.
    with pytest.raises(LookaheadError, match="cutoff"):
        resolve_source_windows(
            eval_start_ms=DEV_CUTOFF_MS - DAY,
            eval_end_ms=DEV_CUTOFF_MS + W5,
            frame="5m",
            leading_bars=4,
        )

    # B2: Memory pre-slice trims out-of-window rows cleanly without dropping internal gaps.
    raw = _bar_rows(BASE_T - 2 * W5, [(100, 101, 99, 100)] * 8, skip_indices={4})
    sliced = preslice_memory_frame(raw, time_col="open_ms", start_ms=BASE_T, end_ms=BASE_T + 5 * W5)
    assert sliced["open_ms"].min() == BASE_T
    assert sliced["open_ms"].max() == BASE_T + 4 * W5
    # Internal gap at index 4 (BASE_T + 2*W5) is preserved.
    assert len(sliced) == 4


def test_records_from_market_records_bridge_preserves_certified_provenance():
    prov = MarketProvenance(
        source_backend="data03_r2_parquet",
        source_paths=("/dev/null/eth_5m.parquet",),
        availability_basis=ARCHIVE_FINAL_BAR,
        source_time_unit="ms",
        cutoff_ms=DEV_CUTOFF_MS,
        manifest_sha256="b" * 64,
    )
    qual = MarketQuality(is_complete=True)
    perp_recs = []
    mark_recs = []
    for idx in range(4):
        om = BASE_T + idx * W5
        cm = om + W5
        val = {
            "open": 2000.0 + idx,
            "high": 2005.0 + idx,
            "low": 1995.0 + idx,
            "close": 2002.0 + idx,
            "volume": 100.0,
            "quote_volume": 200000.0,
        }
        perp_recs.append(
            MarketRecord(
                "ETHUSDT", "binance/perp/ETHUSDT/klines/5m", cm, cm, "ms", val, qual, prov, om, cm
            )
        )
        mark_recs.append(
            MarketRecord(
                "ETHUSDT",
                "binance/perp/ETHUSDT/mark_klines/5m",
                cm,
                cm,
                "ms",
                val,
                qual,
                prov,
                om,
                cm,
            )
        )
    bundle = records_from_market_records(
        perp_records=perp_recs,
        mark_records=mark_recs,
        frame="5m",
        eval_start_ms=BASE_T + W5,
        eval_end_ms=BASE_T + 5 * W5,
        terms=ETH_TERMS,
        leading_bars=1,
        term_basis="VERIFIED_EXCHANGE_SPEC",
    )
    assert bundle.quality == "CERTIFIED_DEV"
    assert len(bundle.decision_sources) == 3  # 4th bar is terminal flatten


def test_no_preactivation_fill_and_lagged_observation_chronology():
    prices = [
        (100, 101, 99, 100),  # bar 0: decision submits entry at close=BASE_T+W5
        (100, 105, 99, 104),  # bar 1: open=100 (at +1s), close=104 (at +300s)
        (104, 108, 103, 106),  # bar 2: terminal close at 106
    ]
    # Case A: Fast activation (1s) fills at bar 1 open (100).
    bundle_fast = _simple_bundle(prices, terms=ETH_TERMS, observation_lag_ms=0)

    def enter_on_bar0(_b: BarReplayBundle):
        opp_log: list[OpportunityLogEntry] = []

        def pol(row: Record, _s):
            ctx = _b.context_by_source[row.source]
            if ctx.bar_index == 0:
                opp_log.append(
                    OpportunityLogEntry(
                        "ep1", "S", "P", 1, ctx.close_ms, ctx.available_ms, "FILLED", "e1", D("90")
                    )
                )
                return (Intent("e1", D("2"), D("90")),)
            return ()

        return pol, opp_log

    ev_fast = evaluate_replay(
        bundle_fast,
        enter_on_bar0,
        study_id="S",
        policy_id="P",
        initial_cash=D("1000"),
        terms=ETH_TERMS,
        cost_spec=BASE_PROXY_COST,
        scenario="PROTECTIVE_FIRST",
    )
    open_post_fast = [p for s in ev_fast.steps for p in s.postings if p.phase == "OPEN"]
    assert len(open_post_fast) == 1
    assert open_post_fast[0].reference == D("100")  # filled at bar 1 open

    # Case B: Latency stress activation_ms=60s > open_exec_offset_ms=1s -> skips bar 1 open, fills at bar 1 close (104)!
    slow_terms = replace(ETH_TERMS, activation_ms=60_000)
    ev_slow = evaluate_replay(
        bundle_fast,
        enter_on_bar0,
        study_id="S",
        policy_id="P",
        initial_cash=D("1000"),
        terms=slow_terms,
        cost_spec=BASE_PROXY_COST,
        scenario="PROTECTIVE_FIRST",
    )
    open_post_slow = [p for s in ev_slow.steps for p in s.postings if p.phase == "OPEN"]
    assert len(open_post_slow) == 1
    assert open_post_slow[0].reference == D("104")  # no pre-activation fill at bar 1 open!

    # Case C: Lagged observation (observation_lag_ms=5_000 > open_exec_offset_ms=1_000)
    # Bar 0 decision arrives at BASE_T+W5+5_000, AFTER bar 1 open (+1_000) and AFTER off-grid funding (+5ms)!
    bundle_lag = _simple_bundle(
        prices,
        funding_rows=[
            {"funding_time_ms": BASE_T + W5 + 5, "funding_rate": 0.01, "interval_hours": 8}
        ],
        observation_lag_ms=5_000,
    )
    ev_lag = evaluate_replay(
        bundle_lag,
        enter_on_bar0,
        study_id="S",
        policy_id="P",
        initial_cash=D("1000"),
        terms=ETH_TERMS,
        cost_spec=BASE_PROXY_COST,
        scenario="FUNDING_FIRST",
    )
    open_post_lag = [p for s in ev_lag.steps for p in s.postings if p.phase == "OPEN"]
    fund_post_lag = [p for s in ev_lag.steps for p in s.postings if p.phase == "FUNDING"]
    assert len(open_post_lag) == 1 and len(fund_post_lag) == 1
    # Funding settled BEFORE lagged decision arrived, so funding was on 0 quantity and entry skipped bar 1 open!
    assert fund_post_lag[0].funding == ZERO
    assert open_post_lag[0].reference == D("104")


def test_known_funding_vs_ambiguous_protective_collision_ordering():
    # Bar 0 enters at bar 1 open (100, stop 95). Bar 2 drops to low 92 with off-grid +5ms funding!
    prices = [
        (100, 101, 99, 100),  # bar 0: submit long stop=95
        (100, 102, 98, 101),  # bar 1: fill long at open=100; on-grid funding at close=BASE_T+2*W5
        (101, 102, 92, 96),  # bar 2: off-grid funding at open+5ms collides with low=92 <= stop=95!
        (96, 98, 95, 97),  # bar 3: terminal
    ]
    on_grid_ft = BASE_T + 2 * W5
    off_grid_ft = BASE_T + 2 * W5 + 5
    bundle = _simple_bundle(
        prices,
        funding_rows=[
            {"funding_time_ms": on_grid_ft, "funding_rate": 0.01, "interval_hours": 8},
            {"funding_time_ms": off_grid_ft, "funding_rate": 0.02, "interval_hours": 8},
        ],
    )
    assert off_grid_ft in bundle.off_grid_funding_collision_times
    assert on_grid_ft not in bundle.off_grid_funding_collision_times

    def pol_factory(_b: BarReplayBundle):
        opp = []

        def pol(row: Record, _s):
            ctx = _b.context_by_source[row.source]
            if ctx.bar_index == 0:
                opp.append(
                    OpportunityLogEntry(
                        "ep1", "S", "P", 1, ctx.close_ms, ctx.available_ms, "FILLED", "e1", D("95")
                    )
                )
                return (Intent("e1", D("5"), D("95")),)
            return ()

        return pol, opp

    ev_pf = evaluate_replay(
        bundle,
        pol_factory,
        study_id="S",
        policy_id="P",
        initial_cash=D("1000"),
        terms=ETH_TERMS,
        cost_spec=BASE_PROXY_COST,
        scenario="PROTECTIVE_FIRST",
    )
    ev_ff = evaluate_replay(
        bundle,
        pol_factory,
        study_id="S",
        policy_id="P",
        initial_cash=D("1000"),
        terms=ETH_TERMS,
        cost_spec=BASE_PROXY_COST,
        scenario="FUNDING_FIRST",
    )
    # On-grid funding charged identically on both paths (-5 * 101 * 0.01 = -5.05);
    # Off-grid collision charges -5 * 101 * 0.02 = -10.10 ONLY on FUNDING_FIRST!
    assert ev_pf.account.funding_pnl == D("-5.05")
    assert ev_ff.account.funding_pnl == D("-15.15")
    assert ev_pf.account.final_nav - ev_ff.account.final_nav == D("10.10")


def test_mark_gap_never_substitutes_close_and_flags_unresolved_exposure():
    prices = [
        (100, 102, 99, 101),
        (101, 103, 100, 102),
        (102, 104, 101, 103),  # mark missing here!
        (103, 105, 102, 104),
    ]
    # Strict mode fails closed immediately.
    with pytest.raises(ResearchError, match="Missing contemporaneous mark"):
        _simple_bundle(prices, skip_mark={2}, strict_mark_coverage=True)

    # Non-strict mode omits unpriced bar without substituting perp close, preserves gap_before,
    # and flags mark_gap_exposure_unresolved=True when an open position spans the gap!
    bundle = _simple_bundle(prices, skip_mark={2}, strict_mark_coverage=False)
    assert len(bundle.mark_gap_windows) == 1
    assert bundle.mark_gap_windows[0] == (BASE_T + 2 * W5, BASE_T + 3 * W5)
    # Next priced bar (bar index 2 in priced_bars, originally index 3) has gap_before=True.
    last_ctx = bundle.context_by_source[bundle.records[-1].source]
    assert last_ctx.gap_before is True

    # Flat account across mark gap: unresolved flag is False.
    ev_flat = evaluate_replay(
        bundle,
        lambda _b: (lambda _r, _s: (), []),
        study_id="S",
        policy_id="FLAT",
        initial_cash=D("1000"),
        terms=ETH_TERMS,
        cost_spec=BASE_PROXY_COST,
        scenario="PROTECTIVE_FIRST",
    )
    assert ev_flat.account.mark_gap_exposure_unresolved is False

    # Exposed account across mark gap: unresolved flag is True!
    def open_and_hold(_b: BarReplayBundle):
        def pol(row: Record, _s):
            ctx = _b.context_by_source[row.source]
            if ctx.bar_index == 0:
                return (Intent("e1", D("1"), D("90")),)
            return ()

        return pol, []

    ev_open = evaluate_replay(
        bundle,
        open_and_hold,
        study_id="S",
        policy_id="HOLD",
        initial_cash=D("1000"),
        terms=ETH_TERMS,
        cost_spec=BASE_PROXY_COST,
        scenario="PROTECTIVE_FIRST",
    )
    assert ev_open.account.mark_gap_exposure_unresolved is True
    assert ev_open.account.terminal_flattened is True


def test_pending_cancel_before_opposite_target_and_residual_protection():
    # Capacity limited to 2 coins/bar; order wants 6 coins -> partial fill of 2 on bar 1,
    # then policy wants to flip to SHORT on bar 1 close!
    # plan_target_transition MUST cancel pending long FIRST, keep residual 2 coins protected,
    # unwind residual to flat, and ONLY THEN admit opposite short!
    prices = [
        (100, 101, 99, 100),  # bar 0: submit buy 6 stop=90
        (
            100,
            101,
            99,
            100,
        ),  # bar 1: open fills 2, close fills 2 (total 4, 2 remaining) -> want flip -3!
        (100, 101, 99, 100),  # bar 2: cancel effective, residual 4 protected & unwinds
        (100, 101, 99, 100),  # bar 3: flat -> open short -3 stop=110
        (100, 101, 98, 99),  # bar 4: short fills
        (99, 100, 98, 99),  # bar 5: terminal flatten
    ]
    bundle = _simple_bundle(prices, capacity_override=D("2"), bar_execution_mode="CLOSE_ONLY")

    seq = 0

    def flip_factory(_b: BarReplayBundle):
        def pol(row: Record, state):
            nonlocal seq
            ctx = _b.context_by_source[row.source]
            seq += 1
            if ctx.bar_index == 0:
                return plan_target_transition(
                    state, desired_coins=D("6"), desired_stop=D("90"), key_prefix=f"k{seq}"
                )
            if ctx.bar_index >= 1:
                return plan_target_transition(
                    state, desired_coins=D("-3"), desired_stop=D("110"), key_prefix=f"k{seq}"
                )
            return ()

        return pol, []

    ev = evaluate_replay(
        bundle,
        flip_factory,
        study_id="S",
        policy_id="FLIP",
        initial_cash=D("2000"),
        terms=ETH_TERMS,
        cost_spec=BASE_PROXY_COST,
        scenario="PROTECTIVE_FIRST",
    )
    finished_statuses = [f.status for s in ev.steps for f in s.finished]
    assert "CANCELLED" in finished_statuses
    # Verify every single step maintained full residual protection (state.protected == abs(qty)).
    verify_conservation(ev.steps, D("2000"))
    # Verify short position was eventually opened cleanly after residual flattened!
    open_deltas = [p.delta for s in ev.steps for p in s.postings if p.phase == "OPEN"]
    assert any(d > 0 for d in open_deltas) and any(d < 0 for d in open_deltas)


def test_adverse_intrabar_mark_liquidation_despite_recovered_close():
    # High leverage long (9x) with wide stop (70): bar 2 mark drops to 92 (NAV <= maintenance 5%)
    # even though bar 2 closes back at 101 -> forced liquidation triggers on probe_low!
    prices = [
        (100, 101, 99, 100),
        (100, 101, 99, 100),
        (100, 102, 92, 101),  # recovered close 101, adverse intrabar mark_low 92!
        (101, 102, 100, 101),
    ]
    bundle = _simple_bundle(prices)

    def high_lev(_b: BarReplayBundle):
        def pol(row: Record, _s):
            ctx = _b.context_by_source[row.source]
            if ctx.bar_index == 0:
                return (Intent("e1", D("9"), D("70")),)
            return ()

        return pol, []

    ev = evaluate_replay(
        bundle,
        high_lev,
        study_id="S",
        policy_id="LEV",
        initial_cash=D("100"),
        terms=ETH_TERMS,
        cost_spec=BASE_PROXY_COST,
        scenario="PROTECTIVE_FIRST",
    )
    assert ev.account.forced_liquidations == 1
    assert ev.account.forced_gap_cost > ZERO
    assert ev.account.accounting_conservation_error == ZERO


def test_cost_double_count_guard_and_wp1_s1_accounting_parity():
    # Quote reference with non-zero half-spread MUST raise to prevent double-counting.
    with pytest.raises(ResearchError, match="double-counting"):
        ExecutionCostSpec(
            name="BAD_DOUBLE",
            taker_fee_bps=D("5"),
            half_spread_bps=D("1"),
            slippage_bps=D("0.5"),
            forced_gap_bps=D("300"),
            reference_basis="QUOTE_ASK_BID",
        )

    # Verify exact posting parity against WP1 v2.economics.reduce_events on a compatible tape.
    prices = [
        (100, 100, 100, 100),
        (100, 100, 100, 100),
        (110, 110, 110, 110),
        (110, 110, 110, 110),
    ]
    bundle = _simple_bundle(
        prices,
        bar_execution_mode="CLOSE_ONLY",
        funding_rows=[
            {"funding_time_ms": BASE_T + 3 * W5, "funding_rate": 0.01, "interval_hours": 8}
        ],
    )

    def simple_rt(_b: BarReplayBundle):
        def pol(row: Record, _s):
            ctx = _b.context_by_source[row.source]
            if ctx.bar_index == 0:
                return (Intent("in", D("2"), D("80")),)
            if ctx.bar_index == 1:
                return (Intent("out", D("-2")),)
            return ()

        return pol, []

    ev = evaluate_replay(
        bundle,
        simple_rt,
        study_id="S",
        policy_id="PARITY",
        initial_cash=D("1000"),
        terms=ETH_TERMS,
        cost_spec=BASE_PROXY_COST,
        scenario="FUNDING_FIRST",
    )
    # Build equivalent WP1 event tape directly from the postings and verify identical reduction.
    wp1_events = []
    for step in ev.steps:
        for p in step.postings:
            if p.phase == "MARK":
                wp1_events.append(Mark(p.time_ms, p.time_ms, p.reference, p.source))
            elif p.phase == "FUNDING":
                wp1_events.append(Settlement(p.time_ms, p.rate, p.source))
            elif p.phase in ("OPEN", "EXIT", "PROTECTIVE"):
                wp1_events.append(
                    Fill(p.time_ms, p.phase, p.delta, p.reference, p.price, p.fee, p.source)
                )
    oracle = reduce_events(
        wp1_events,
        initial_cash=D("1000"),
        start_ms=BASE_T,
        end_ms=BASE_T + DAY,
        funding_times=bundle.funding_times,
        tick=ETH_TERMS.tick,
        lot_step=ETH_TERMS.lot,
    )
    assert [p for s in ev.steps for p in s.postings] == [p for p in oracle if p.phase != "SNAPSHOT"]
    assert ev.account.accounting_conservation_error == ZERO


def test_detect_ranking_reversal_across_cost_scenarios():
    prices = [
        (100, 101, 99, 100),
        (100, 101, 99, 100.20),
        (100.20, 101, 99, 100.20),
    ]
    bundle = _simple_bundle(prices)

    # Active trader makes tiny gross edge (+0.20 on 1 coin = +0.20) that beats Cash at low cost
    # but loses to Cash under ADVERSE_PROXY_COST -> ranking reverses!
    def tiny_edge(_b: BarReplayBundle):
        def pol(row: Record, _s):
            ctx = _b.context_by_source[row.source]
            if ctx.bar_index == 0:
                return (Intent("e1", D("1"), D("90")),)
            return ()

        return pol, []

    low_cost = ExecutionCostSpec("LOW", D("1"), D("0.5"), D("0.5"), D("100"))
    high_cost = ExecutionCostSpec("HIGH", D("20"), D("10"), D("10"), D("300"))
    reps = []
    for cs in (low_cost, high_cost):
        c_ev = evaluate_replay(
            bundle,
            tiny_edge,
            study_id="S",
            policy_id="C",
            initial_cash=D("1000"),
            terms=ETH_TERMS,
            cost_spec=cs,
            scenario="PROTECTIVE_FIRST",
        )
        k_ev = evaluate_replay(
            bundle,
            lambda _b: (lambda _r, _s: (), []),
            study_id="S",
            policy_id="K",
            initial_cash=D("1000"),
            terms=ETH_TERMS,
            cost_spec=cs,
            scenario="PROTECTIVE_FIRST",
        )
        reps.append(
            compare_study_runs(
                bundle,
                study_id="S",
                candidate_eval=c_ev,
                control_eval=k_ev,
                initial_cash=D("1000"),
                terms=ETH_TERMS,
                cost_spec=cs,
                scenario="PROTECTIVE_FIRST",
            )
        )
    assert reps[0].account_delta_net_pnl > 0
    assert reps[1].account_delta_net_pnl < 0
    assert detect_ranking_reversal(reps) is True


def test_p1_01_non_grid_mark_precision_eth_and_btc_preserved_and_order_filters_separate():
    # Exact off-order-grid mark values observed on pinned DATA-03 2022-01-01 00:00..01:00 UTC!
    eth_perp = [
        (3689.76, 3698.00, 3688.10, 3697.08),
        (3697.08, 3715.00, 3695.00, 3713.46),
        (3713.46, 3720.00, 3710.00, 3718.00),
    ]
    eth_mark = [
        (3689.7609814, 3698.33879917, 3688.10123456, 3697.08140132),
        (3697.08140132, 3715.12345678, 3695.00987654, 3713.45965456),
        (3713.45965456, 3720.00444444, 3710.00111111, 3718.00888888),
    ]
    eth_bundle = _simple_bundle(eth_perp, mark_prices=eth_mark)
    ctx0 = eth_bundle.context_by_source[eth_bundle.decision_sources[0]]
    assert ctx0.mark_open == D("3689.7609814")
    assert ctx0.mark_high == D("3698.33879917")
    assert ctx0.mark_close == D("3697.08140132")
    ev_eth = evaluate_replay(
        eth_bundle,
        lambda _b: (
            lambda row, _s: (
                (Intent("e1", D("0.1"), D("3650.00")),)
                if _b.context_by_source[row.source].bar_index == 0
                else ()
            ),
            [],
        ),
        study_id="S",
        policy_id="ETH_MARK_EXACT",
        initial_cash=D("10000"),
        terms=ETH_TERMS,
        cost_spec=BASE_PROXY_COST,
        scenario="PROTECTIVE_FIRST",
    )
    assert ev_eth.account.accounting_conservation_error == ZERO
    mark_postings = [p.mark.price for s in ev_eth.steps for p in s.postings if p.phase == "MARK"]
    assert D("3697.08140132") in mark_postings
    assert D("3713.45965456") in mark_postings

    # BTCUSDT with exact 8-decimal DATA-03 mark values AND historical 0.01-grid perp klines.
    btc_perp = [
        (46216.33, 46380.05, 46200.01, 46326.45),
        (46326.45, 46410.05, 46310.05, 46373.79),
        (46373.79, 46420.05, 46350.05, 46390.05),
    ]
    btc_mark = [
        (46216.33098118, 46380.12345678, 46200.01999999, 46326.45174317),
        (46326.45174317, 46410.55555555, 46310.11111111, 46373.78510352),
        (46373.78510352, 46420.77777777, 46350.22222222, 46390.33518375),
    ]
    end_ms = BASE_T + 4 * W5
    btc_p_s = project_memory_stream(
        _bar_rows(BASE_T, btc_perp),
        instrument="BTCUSDT",
        dataset="klines",
        frame="5m",
        start_ms=BASE_T,
        end_ms=end_ms,
    )
    btc_m_s = project_memory_stream(
        _bar_rows(BASE_T, btc_mark),
        instrument="BTCUSDT",
        dataset="mark_klines",
        frame="5m",
        start_ms=BASE_T,
        end_ms=end_ms,
    )
    btc_bundle = build_bar_replay_bundle(
        perp_stream=btc_p_s,
        mark_stream=btc_m_s,
        eval_start_ms=BASE_T,
        eval_end_ms=end_ms,
        terms=ETH_TERMS,
    )
    bctx0 = btc_bundle.context_by_source[btc_bundle.decision_sources[0]]
    assert bctx0.mark_open == D("46216.33098118")
    assert bctx0.mark_close == D("46326.45174317")
    ev_btc = evaluate_replay(
        btc_bundle,
        lambda _b: (
            lambda row, _s: (
                (Intent("b1", D("0.01"), D("45900.05")),)
                if _b.context_by_source[row.source].bar_index == 0
                else ()
            ),
            [],
        ),
        study_id="S",
        policy_id="BTC_MARK_EXACT",
        initial_cash=D("10000"),
        terms=ETH_TERMS,
        cost_spec=BASE_PROXY_COST,
        scenario="PROTECTIVE_FIRST",
    )
    assert ev_btc.account.accounting_conservation_error == ZERO
    btc_marks = [p.mark.price for s in ev_btc.steps for p in s.postings if p.phase == "MARK"]
    assert D("46326.45174317") in btc_marks
    assert D("46373.78510352") in btc_marks

    # Tradable perp price off lifecycle tick MUST still fail closed (never silently rounded!).
    with pytest.raises(ResearchError, match="not a positive multiple of tick"):
        _simple_bundle([(100.001, 101.00, 99.00, 100.50), (100.50, 101.00, 100.00, 100.80)])

    # Effective-dated order filter: BTC uses 0.01 tick before 2022-05-01 and 0.10 from 2022-05-01+,
    # and enforces min_notional ($50) only at order generation time.
    s_early, q_early = apply_effective_order_filter(
        instrument="BTCUSDT",
        ts_ms=BTC_TICK_TRANSITION_MS - W5,
        raw_stop=D("45900.056"),
        raw_qty=D("0.0025"),
        ref_price=D("46000"),
        side=1,
        base_terms=ETH_TERMS,
    )
    assert s_early == D("45900.05") and q_early == D("0.002")
    s_late, q_late = apply_effective_order_filter(
        instrument="BTCUSDT",
        ts_ms=BTC_TICK_TRANSITION_MS + W5,
        raw_stop=D("45900.056"),
        raw_qty=D("0.0025"),
        ref_price=D("46000"),
        side=1,
        base_terms=ETH_TERMS,
    )
    assert s_late == D("45900.00") and q_late == D("0.002")
    # Below $50 min_notional -> rejected (qty == 0)
    _, q_tiny = apply_effective_order_filter(
        instrument="BTCUSDT",
        ts_ms=BTC_TICK_TRANSITION_MS + W5,
        raw_stop=D("45900.00"),
        raw_qty=D("0.001"),
        ref_price=D("40000"),
        side=1,
        base_terms=ETH_TERMS,
    )
    assert q_tiny == ZERO


def test_p1_03_shared_per_bar_capacity_conservation_adversarial():
    # Case 1: Entry + protective stop inside the SAME bar sharing bar_budget = 5!
    # Bar 0 submits buy 4 (stop=95). Bar 1 open fills 4 (consuming 4 of 5 -> remaining = 1);
    # Bar 1 probe_low hits 90 <= 95 -> MUST fill only 1 protective on Bar 1 (total 4+1=5 == budget!),
    # leaving 3 protected residual that closes on Bar 2!
    prices_same_bar = [
        (100, 101, 99, 100),  # bar 0: submit buy 4 stop=95
        (100, 101, 90, 96),  # bar 1: open fills 4, probe_low triggers stop -> only 1 left!
        (96, 98, 95, 97),  # bar 2: residual 3 closes on Bar 2 open!
        (97, 98, 96, 97),  # bar 3: terminal
    ]
    b1 = _simple_bundle(prices_same_bar, capacity_override=D("5"))
    ev1 = evaluate_replay(
        b1,
        lambda _b: (
            lambda row, _s: (
                (Intent("e1", D("4"), D("95")),)
                if _b.context_by_source[row.source].bar_index == 0
                else ()
            ),
            [],
        ),
        study_id="S",
        policy_id="CAP_SAME_BAR",
        initial_cash=D("2000"),
        terms=ETH_TERMS,
        cost_spec=BASE_PROXY_COST,
        scenario="PROTECTIVE_FIRST",
    )
    assert ev1.account.capacity_audit.capacity_overdraw_violations == 0
    assert ev1.account.capacity_audit.max_bar_budget_utilization == D("1")
    bar1_fills = [
        (p.phase, p.delta)
        for s in ev1.steps
        if b1.source_to_bar_index[s.record.source] == 1
        for p in s.postings
        if p.delta != 0
    ]
    bar2_fills = [
        (p.phase, p.delta)
        for s in ev1.steps
        if b1.source_to_bar_index[s.record.source] == 2
        for p in s.postings
        if p.delta != 0
    ]
    assert bar1_fills == [("OPEN", D("4")), ("PROTECTIVE", D("-1"))]
    assert bar2_fills == [("PROTECTIVE", D("-3"))]

    # Case 2: Off-grid funding collision + stop + close on one bar with budget=3 and qty=5!
    # Bar 2 off-grid funding triggers stop -> fills 3 (exhausting bar 2 budget), probe_low/close fill 0,
    # residual 2 closes on Bar 3!
    prices_coll = [
        (100, 101, 99, 100),  # bar 0: submit buy 5 stop=95
        (100, 101, 99, 100),  # bar 1: open fills 3 (budget=3), close fills 0; next bar needs 2 more
        (100, 101, 99, 100),  # bar 2: open fills remaining 2 (now qty=5, remaining budget=1)
        (
            100,
            101,
            90,
            96,
        ),  # bar 3: off-grid funding collision hits stop -> fills 3 (budget=3), residual 2!
        (96, 98, 95, 97),  # bar 4: residual 2 closes cleanly!
        (97, 98, 96, 97),  # bar 5: terminal
    ]
    b2 = _simple_bundle(
        prices_coll,
        capacity_override=D("3"),
        funding_rows=[
            {"funding_time_ms": BASE_T + 3 * W5 + 5, "funding_rate": 0.01, "interval_hours": 8}
        ],
    )
    for scen in ("PROTECTIVE_FIRST", "FUNDING_FIRST"):
        ev2 = evaluate_replay(
            b2,
            lambda _b: (
                lambda row, _s: (
                    (Intent("e1", D("5"), D("95")),)
                    if _b.context_by_source[row.source].bar_index == 0
                    else ()
                ),
                [],
            ),
            study_id="S",
            policy_id="CAP_COLL",
            initial_cash=D("2000"),
            terms=ETH_TERMS,
            cost_spec=BASE_PROXY_COST,
            scenario=scen,  # type: ignore[arg-type]
        )
        assert ev2.account.capacity_audit.capacity_overdraw_violations == 0
        bar3_prot = sum(
            abs(p.delta)
            for s in ev2.steps
            if b2.source_to_bar_index[s.record.source] == 3
            for p in s.postings
            if p.phase == "PROTECTIVE"
        )
        bar4_prot = sum(
            abs(p.delta)
            for s in ev2.steps
            if b2.source_to_bar_index[s.record.source] == 4
            for p in s.postings
            if p.phase == "PROTECTIVE"
        )
        assert bar3_prot == D("3")
        assert bar4_prot == D("2")

    # Case 3: Multiple competing orders + partial fill racing cancellation on shared bar_budget = 3!
    # Bar 0 submits o1=2 and o2=5 (total 7). Bar 1 open fills o1=2 + o2=1 = 3 (budget exhausted!),
    # Bar 1 close submits Cancel(o2) (effective at +3s). Bar 2 open (+1s < +3s) races cancel and
    # fills 3 more of o2 (exhausting Bar 2 budget=3), then cancel becomes effective at +3s,
    # cancelling o2's remaining 1 coin while keeping all 6 filled coins protected!
    prices_multi = [
        (100, 101, 99, 100),  # bar 0: submit two orders (2 + 5)
        (100, 101, 99, 100),  # bar 1: open fills 2 + 1 = 3 (exhausted!), close fills 0; cancel o2!
        (100, 101, 99, 100),  # bar 2: open (+1s) races cancel (+3s) -> fills 3; cancel finishes 1!
        (100, 101, 99, 100),  # bar 3: terminal closes protected 6 coins
    ]
    b3 = _simple_bundle(prices_multi, capacity_override=D("3"))

    def multi_pol(_b: BarReplayBundle):
        def pol(row: Record, state):
            idx = _b.context_by_source[row.source].bar_index
            if idx == 0:
                return (Intent("o1", D("2"), D("90")), Intent("o2", D("5"), D("90")))
            if idx == 1:
                return plan_target_transition(
                    state, desired_coins=ZERO, desired_stop=None, key_prefix="cx"
                )
            return ()

        return pol, []

    ev3 = evaluate_replay(
        b3,
        multi_pol,
        study_id="S",
        policy_id="MULTI",
        initial_cash=D("2000"),
        terms=ETH_TERMS,
        cost_spec=BASE_PROXY_COST,
        scenario="PROTECTIVE_FIRST",
    )
    # Terminal close of 6 coins exceeds Bar 3 budget (3) by 3 coins -> MUST be counted as a
    # capacity_overdraw_violation AND flag capacity_overflow_unresolved=True (NEVER 0 violations)!
    assert ev3.account.capacity_audit.terminal_overflow_bars == 1
    assert ev3.account.capacity_audit.terminal_overflow_excess_coins == D("3")
    assert ev3.account.capacity_audit.capacity_overdraw_violations == 1
    assert ev3.account.capacity_audit.capacity_overflow_unresolved is True
    assert ev3.account.capacity_overflow_unresolved is True
    for b_idx in (1, 2):
        bar_total = sum(
            abs(p.delta)
            for s in ev3.steps
            if b3.source_to_bar_index[s.record.source] == b_idx
            for p in s.postings
            if p.phase in ("OPEN", "EXIT", "PROTECTIVE")
        )
        assert bar_total == D("3")
    cancelled = [f for s in ev3.steps for f in s.finished if f.status == "CANCELLED"]
    assert len(cancelled) == 1
    assert cancelled[0].intent.key == "o2"
    assert cancelled[0].filled == D("4") and cancelled[0].remaining == D("1")

    # Within-budget terminal close (2 coins on a 3-coin budget) reports 0 violations & unresolved=False!
    ev3_ok = evaluate_replay(
        b3,
        lambda _b: (
            lambda row, _s: (
                (Intent("ok1", D("2"), D("90")),)
                if _b.context_by_source[row.source].bar_index == 0
                else ()
            ),
            [],
        ),
        study_id="S",
        policy_id="TERM_OK",
        initial_cash=D("2000"),
        terms=ETH_TERMS,
        cost_spec=BASE_PROXY_COST,
        scenario="PROTECTIVE_FIRST",
    )
    assert ev3_ok.account.terminal_flattened is True
    assert ev3_ok.account.capacity_audit.terminal_overflow_bars == 0
    assert ev3_ok.account.capacity_audit.terminal_overflow_excess_coins == ZERO
    assert ev3_ok.account.capacity_audit.capacity_overdraw_violations == 0
    assert ev3_ok.account.capacity_overflow_unresolved is False

    # Case 4: Strictly causal per-bar budget (zero current-bar volume lookahead!):
    # Bar 0 has no prior bar -> budget = 0. Bar 1's budget MUST equal raw_cap(0) = 2.0 and be
    # strictly invariant to Bar 1's own final volume (whether Bar 1 ends at 5.0 OR 500.0!).
    end_ms = BASE_T + 4 * W5

    def _causal_bundle(bar1_vol: float) -> BarReplayBundle:
        df = pd.DataFrame(
            [
                {
                    "open_ms": BASE_T,
                    "close_ms": BASE_T + W5,
                    "available_ms": BASE_T + W5,
                    "open": 100,
                    "high": 101,
                    "low": 99,
                    "close": 100,
                    "volume": 20.0,
                    "quote_volume": 2000.0,
                },
                {
                    "open_ms": BASE_T + W5,
                    "close_ms": BASE_T + 2 * W5,
                    "available_ms": BASE_T + 2 * W5,
                    "open": 100,
                    "high": 101,
                    "low": 99,
                    "close": 100,
                    "volume": bar1_vol,
                    "quote_volume": bar1_vol * 100.0,
                },
                {
                    "open_ms": BASE_T + 2 * W5,
                    "close_ms": BASE_T + 3 * W5,
                    "available_ms": BASE_T + 3 * W5,
                    "open": 100,
                    "high": 101,
                    "low": 99,
                    "close": 100,
                    "volume": 30.0,
                    "quote_volume": 3000.0,
                },
            ]
        )
        ps = project_memory_stream(
            df, instrument="ETHUSDT", dataset="klines", frame="5m", start_ms=BASE_T, end_ms=end_ms
        )
        ms = project_memory_stream(
            df,
            instrument="ETHUSDT",
            dataset="mark_klines",
            frame="5m",
            start_ms=BASE_T,
            end_ms=end_ms,
        )
        return build_bar_replay_bundle(
            perp_stream=ps,
            mark_stream=ms,
            eval_start_ms=BASE_T,
            eval_end_ms=end_ms,
            terms=ETH_TERMS,
        )

    b_low = _causal_bundle(5.0)
    b_high = _causal_bundle(500.0)
    assert b_low.bar_budgets_by_index[0] == ZERO
    assert b_high.bar_budgets_by_index[0] == ZERO
    # Bar 1 budget == 10% of Bar 0 (2.0), strictly invariant to Bar 1's own final volume!
    assert b_low.bar_budgets_by_index[1] == D("2.000")
    assert b_high.bar_budgets_by_index[1] == D("2.000")
    # Bar 2 budget reflects Bar 1's completed volume (0.5 vs 50.0) only AFTER Bar 1 finishes.
    assert b_low.bar_budgets_by_index[2] == D("0.500")
    assert b_high.bar_budgets_by_index[2] == D("50.000")

    # Verify Bar 1 open fill is IDENTICAL regardless of whether Bar 1 ends at volume 5 or 500!
    def _buy_five(_b: BarReplayBundle):
        return (
            lambda row, _s: (
                (Intent("b5", D("5"), D("90")),)
                if _b.context_by_source[row.source].bar_index == 0
                else ()
            ),
            [],
        )

    ev_low = evaluate_replay(
        b_low,
        _buy_five,
        study_id="S",
        policy_id="CAUSAL_LO",
        initial_cash=D("2000"),
        terms=ETH_TERMS,
        cost_spec=BASE_PROXY_COST,
        scenario="PROTECTIVE_FIRST",
    )
    ev_high = evaluate_replay(
        b_high,
        _buy_five,
        study_id="S",
        policy_id="CAUSAL_HI",
        initial_cash=D("2000"),
        terms=ETH_TERMS,
        cost_spec=BASE_PROXY_COST,
        scenario="PROTECTIVE_FIRST",
    )
    bar1_low_fill = sum(
        p.delta
        for s in ev_low.steps
        if b_low.source_to_bar_index[s.record.source] == 1
        for p in s.postings
        if p.phase == "OPEN"
    )
    bar1_high_fill = sum(
        p.delta
        for s in ev_high.steps
        if b_high.source_to_bar_index[s.record.source] == 1
        for p in s.postings
        if p.phase == "OPEN"
    )
    assert bar1_low_fill == bar1_high_fill == D("2.000")

    # Case 5: Adversarial FORCED liquidation overflow test:
    # 9x leveraged long (9 coins) fills across Bars 1..2 on budget=5; Bar 3 mark drops to 92
    # triggering FORCED liquidation of all 9 coins (> budget=5 by 4 coins)!
    # Remaining budget on Bar 3 drops to 0, forced_overflow_bars == 1, excess == 4,
    # capacity_overdraw_violations == 1, and capacity_overflow_unresolved is True!
    prices_forced = [
        (100, 101, 99, 100),  # bar 0: submit buy 9 stop=70 (cash=100)
        (100, 101, 99, 100),  # bar 1: open fills 5 (budget=5)
        (100, 101, 99, 100),  # bar 2: open fills 4 (qty=9)
        (100, 102, 92, 101),  # bar 3: probe_low mark=92 -> FORCED 9 coins > budget 5!
        (101, 102, 100, 101),  # bar 4: terminal
    ]
    b_forced = _simple_bundle(prices_forced, capacity_override=D("5"))
    ev_forced = evaluate_replay(
        b_forced,
        lambda _b: (
            lambda row, _s: (
                (Intent("lev9", D("9"), D("70")),)
                if _b.context_by_source[row.source].bar_index == 0
                else ()
            ),
            [],
        ),
        study_id="S",
        policy_id="FORCED_OVF",
        initial_cash=D("100"),
        terms=ETH_TERMS,
        cost_spec=BASE_PROXY_COST,
        scenario="PROTECTIVE_FIRST",
    )
    assert ev_forced.account.forced_liquidations == 1
    assert ev_forced.account.capacity_audit.forced_overflow_bars == 1
    assert ev_forced.account.capacity_audit.forced_overflow_excess_coins == D("4")
    assert ev_forced.account.capacity_audit.capacity_overdraw_violations == 1
    assert ev_forced.account.capacity_audit.capacity_overflow_unresolved is True
    assert ev_forced.account.capacity_overflow_unresolved is True
    # Confirm no subsequent fill occurred on Bar 3 after FORCED exhausted remaining budget.
    bar3_non_forced = [
        p
        for s in ev_forced.steps
        if b_forced.source_to_bar_index[s.record.source] == 3
        for p in s.postings
        if p.delta != 0 and p.phase != "FORCED"
    ]
    assert bar3_non_forced == []


def test_p1_03_intrabar_probe_ordering_declared_and_stressable():
    prices = [
        (100, 102, 98, 100),
        (100, 105, 95, 101),
        (101, 102, 100, 101),
    ]
    end_ms = BASE_T + 4 * W5
    df = _bar_rows(BASE_T, prices)
    ps = project_memory_stream(
        df, instrument="ETHUSDT", dataset="klines", frame="5m", start_ms=BASE_T, end_ms=end_ms
    )
    ms = project_memory_stream(
        df, instrument="ETHUSDT", dataset="mark_klines", frame="5m", start_ms=BASE_T, end_ms=end_ms
    )

    b_lh = build_bar_replay_bundle(
        perp_stream=ps,
        mark_stream=ms,
        eval_start_ms=BASE_T,
        eval_end_ms=end_ms,
        terms=ETH_TERMS,
        intrabar_probe_order="LOW_THEN_HIGH",
    )
    b_hl = build_bar_replay_bundle(
        perp_stream=ps,
        mark_stream=ms,
        eval_start_ms=BASE_T,
        eval_end_ms=end_ms,
        terms=ETH_TERMS,
        intrabar_probe_order="HIGH_THEN_LOW",
    )
    lh_probes = [r.source.rsplit(":", 1)[-1] for r in b_lh.records if ":probe_" in r.source]
    hl_probes = [r.source.rsplit(":", 1)[-1] for r in b_hl.records if ":probe_" in r.source]
    assert lh_probes[:2] == ["probe_low", "probe_high"]
    assert hl_probes[:2] == ["probe_high", "probe_low"]


def test_adv_02_passive_buy_hold_complete_costed_account_vs_price_only_reference():
    prices = [
        (100, 101, 99, 100),
        (100, 105, 99, 104),
        (104, 112, 103, 110),
        (110, 111, 109, 110),
    ]
    bundle = _simple_bundle(
        prices,
        funding_rows=[
            {"funding_time_ms": BASE_T + 2 * W5, "funding_rate": 0.005, "interval_hours": 8}
        ],
    )
    flat_ev = evaluate_replay(
        bundle,
        lambda _b: (lambda _r, _s: (), []),
        study_id="S",
        policy_id="FLAT",
        initial_cash=D("1000"),
        terms=ETH_TERMS,
        cost_spec=BASE_PROXY_COST,
        scenario="PROTECTIVE_FIRST",
    )
    rep = compare_study_runs(
        bundle,
        study_id="S",
        candidate_eval=flat_ev,
        control_eval=flat_ev,
        initial_cash=D("1000"),
        terms=ETH_TERMS,
        cost_spec=BASE_PROXY_COST,
        scenario="PROTECTIVE_FIRST",
        include_passive_buy_hold=True,
    )
    assert rep.passive_buy_hold_account is not None
    assert rep.passive_price_only_reference_return == D("0.10")
    pbh = rep.passive_buy_hold_account
    # Complete executable account pays entry fees, spread/slippage, funding, and terminal flatten!
    assert pbh.accounting_conservation_error == ZERO
    assert pbh.fee_cost > ZERO
    assert pbh.spread_proxy_cost > ZERO
    assert pbh.slippage_cost > ZERO
    assert pbh.funding_pnl < ZERO
    assert pbh.terminal_flattened is True
    assert pbh.compounded_return < rep.passive_price_only_reference_return
