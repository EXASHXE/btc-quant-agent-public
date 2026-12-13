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
    BarReplayBundle,
    ExecutionCostSpec,
    OpportunityLogEntry,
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
