"""Synthetic deterministic tests for v1.3 Wave 1 Track 3 research replay & attribution harness."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, localcontext

import pytest

from quant_research._common import (
    CONTEXT,
    DAY,
    FRAMES,
    FUNDING_WIDTH,
    HOUR,
    MINUTE,
    ZERO,
    D,
    ResearchError,
)
from quant_research.attribution_diagnostics import (
    ATTRIBUTION_REPORT_SCHEMA,
    COMBINATION_METHODOLOGY_LABEL,
    EVIDENCE_UNAVAILABLE_OR_CENSORED,
    EVIDENCE_VERIFIED_NO_ENTRY,
    INCOMPATIBLE_COMPARISON,
    TradeDiagnosticContext,
    build_b2_attribution_report,
    check_comparison_compatibility,
    compare_against_anchor,
    compute_trailing_oi_change_zscore,
    render_attribution_markdown,
    summarize_strategy_performance,
)
from quant_research.costs import CostModel
from quant_research.data_store import MarketTape
from quant_research.interfaces import (
    Decision,
    EntrySignal,
    ExitPlan,
    StrategySpec,
    Target,
    TradeIntent,
)
from quant_research.multi_horizon_replay import (
    INTRADAY,
    INTRADAY_STAGED_EXIT_V1,
    REPLAY_FIDELITY_BAR_MODELED,
    REPLAY_QUALIFICATION_PARTITIONED,
    REPLAY_QUALIFICATION_SYNTHETIC,
    SWING_MEDIUM,
    SWING_MEDIUM_STAGED_EXIT_V1,
    SWING_SHORT,
    SWING_SHORT_STAGED_EXIT_V1,
    MultiHorizonReplayEngine,
    assert_horizon_purge_embargo,
    build_horizon_validation_plan,
    classify_horizon_bucket,
    run_fixed_episode_friction_stress,
)
from quant_research.records import Funding, Kline, LookaheadError, MarketSlice, OpenInterest
from quant_research.simple_baseline import (
    DONCHIAN_ATR_COMMON_HORIZON_PREFIX,
    LOCKED_ATR_PERIOD,
    LOCKED_DONCHIAN_LOOKBACK,
    LOCKED_MAX_HOLD_HOURS,
    LOCKED_SIGNAL_FRAME,
    SIMPLE_DONCHIAN_ATR_BASELINE_ID,
    ZERO_R_REFERENCE_ID,
    CommonHorizonDonchianComparator,
    SimpleDonchianAtrBaseline,
    ZeroRReferenceStrategy,
    build_common_horizon_donchian_comparator,
    zero_r_reference_summary,
)
from quant_research.simulator import (
    CLOSED_5M_REFERENCE,
    FIXED_INITIAL_RISK,
    NEXT_BAR_OPEN,
    SimulationConfig,
    SimulationDataGap,
    Simulator,
)
from quant_research.validation import SplitConfig, split_chronologically

# Anchor timestamp strictly inside 2025 development window (far from sealed 2026-05 holdout).
BASE_MS = 1_735_689_600_000  # 2025-01-01T00:00:00Z


DEFAULT_VOLUME = D("100")


def _make_kline(
    symbol: str,
    frame: str,
    close_ms: int,
    opened: Decimal,
    high: Decimal,
    low: Decimal,
    close: Decimal,
    volume: Decimal = DEFAULT_VOLUME,
) -> Kline:
    width = FRAMES[frame]
    return Kline(
        symbol=symbol,
        frame=frame,
        open_ms=close_ms - width,
        close_ms=close_ms,
        available_ms=close_ms,
        open=opened,
        high=high,
        low=low,
        close=close,
        volume=volume,
    )


def _build_5m_and_4h_tape(
    symbol: str,
    *,
    start_ms: int,
    end_ms: int,
    warmup_4h: int = 30,
    price_fn=None,
    funding_rates: dict[int, Decimal] | None = None,
    skip_funding_at: set[int] | None = None,
    oi_series: tuple[OpenInterest, ...] = (),
) -> MarketTape:
    """Build deterministic aligned 5m, 15m, 1h, and 4h klines + 8h funding on a MarketTape."""
    if price_fn is None:

        def price_fn(close_ms: int):
            return (D("100"), D("100.5"), D("99.5"), D("100"))

    skip_funding_at = skip_funding_at or set()
    funding_rates = funding_rates or {}

    bar_start = start_ms - warmup_4h * FRAMES["4h"]
    bars_5m: list[Kline] = []
    t = (bar_start // FRAMES["5m"]) * FRAMES["5m"] + FRAMES["5m"]
    while t <= end_ms:
        o, h, l, c = price_fn(t)
        bars_5m.append(_make_kline(symbol, "5m", t, o, h, l, c))
        t += FRAMES["5m"]

    def aggregate(frame: str) -> tuple[Kline, ...]:
        width = FRAMES[frame]
        buckets: dict[int, list[Kline]] = {}
        for row in bars_5m:
            bucket_close = ((row.close_ms - 1) // width + 1) * width
            buckets.setdefault(bucket_close, []).append(row)
        expected_children = width // FRAMES["5m"]
        out: list[Kline] = []
        for close_ms in sorted(buckets):
            children = buckets[close_ms]
            if len(children) != expected_children:
                continue
            out.append(
                _make_kline(
                    symbol,
                    frame,
                    close_ms,
                    children[0].open,
                    max(row.high for row in children),
                    min(row.low for row in children),
                    children[-1].close,
                    sum((row.volume for row in children), ZERO),
                )
            )
        return tuple(out)

    funding_rows: list[Funding] = []
    f_start = ((bar_start // FUNDING_WIDTH) + 1) * FUNDING_WIDTH
    f_t = f_start
    while f_t <= end_ms:
        if f_t not in skip_funding_at:
            rate = funding_rates.get(f_t, D("0.0001"))
            _, _, _, mark = price_fn(f_t)
            funding_rows.append(
                Funding(
                    symbol=symbol,
                    funding_time_ms=f_t,
                    available_ms=f_t,
                    rate=rate,
                    mark_price=mark,
                    interval_hours=8,
                )
            )
        f_t += FUNDING_WIDTH

    return MarketTape(
        symbol=symbol,
        bars={
            "5m": tuple(bars_5m),
            "15m": aggregate("15m"),
            "1h": aggregate("1h"),
            "4h": aggregate("4h"),
        },
        funding=tuple(funding_rows),
        oi=oi_series,
    )


@dataclass
class _ScheduledIntentStrategy:
    """Deterministic test strategy emitting pre-constructed TradeIntents at exact timestamps."""

    strategy_id: str
    schedule: dict[tuple[str, int], TradeIntent]
    warmup: dict[str, int]

    def __post_init__(self):
        self.spec = StrategySpec(
            strategy_id=self.strategy_id,
            version="1",
            regime="SYNTHETIC_REGIME_V1",
            factors=("SYNTHETIC_FACTOR_V1",),
            entry="SYNTHETIC_ENTRY_V1",
            exit="SYNTHETIC_EXIT_V1",
            parameters={"strategy_id": self.strategy_id},
            warmup_bars=self.warmup,
        )

    def reset(self, symbol: str) -> None:
        return None

    def accepts_decision_time(self, decision_ms: int) -> bool:
        return any(ts == decision_ms for _, ts in self.schedule)

    def evaluate(self, market: MarketSlice) -> tuple[Decision, ...]:
        intent = self.schedule.get((market.symbol, market.decision_ms))
        if intent is None:
            return ()
        return (
            Decision(
                symbol=market.symbol,
                decision_ms=market.decision_ms,
                code="EXECUTABLE",
                reasons=("SYNTHETIC_SCHEDULED",),
                episode_id=intent.entry.signal_id,
                intent=intent,
            ),
        )


def test_simple_donchian_atr_baseline_parameter_lock_symmetry_and_zero_r_reference():
    baseline = SimpleDonchianAtrBaseline()
    params = baseline.spec.parameters["locked_parameters"]
    assert baseline.spec.strategy_id == SIMPLE_DONCHIAN_ATR_BASELINE_ID
    assert params["parameter_locked"] is True
    assert params["optimization_allowed"] is False
    assert params["signal_frame"] == LOCKED_SIGNAL_FRAME == "4h"
    assert params["donchian_lookback"] == LOCKED_DONCHIAN_LOOKBACK == 20
    assert params["atr_period"] == LOCKED_ATR_PERIOD == 14
    assert params["max_hold_hours"] == LOCKED_MAX_HOLD_HOURS == 96
    assert params["horizon_bucket"] == SWING_MEDIUM
    assert baseline.spec.parameters["cost_model"]["taker_fee"] == "0.0005"

    # Build a clean 4h Donchian LONG breakout slice and its exact SHORT mirror around 200.
    decision_ms = BASE_MS + 30 * FRAMES["4h"]
    long_bars = []
    short_bars = []
    for idx in range(24):
        close_ms = decision_ms - (23 - idx) * FRAMES["4h"]
        if idx < 23:
            o, h, l, c = D("100.00"), D("101.00"), D("99.00"), D("100.00")
        else:
            # Close breaks strictly above 20-bar channel high (101.00).
            o, h, l, c = D("100.50"), D("103.50"), D("100.20"), D("103.00")
        long_bars.append(_make_kline("BTCUSDT", "4h", close_ms, o, h, l, c))
        short_bars.append(
            _make_kline("BTCUSDT", "4h", close_ms, D(200) - o, D(200) - l, D(200) - h, D(200) - c)
        )

    bar_5m_long = (_make_kline("BTCUSDT", "5m", decision_ms, D("102.8"), D("103.2"), D("102.7"), D("103.0")),)
    bar_5m_short = (_make_kline("BTCUSDT", "5m", decision_ms, D("97.2"), D("97.3"), D("96.8"), D("97.0")),)
    funding_long = tuple(
        Funding("BTCUSDT", decision_ms - k * FUNDING_WIDTH, decision_ms - k * FUNDING_WIDTH, D("0.0001"), D("100"), 8)
        for k in (2, 1, 0)
    )
    funding_short = tuple(
        Funding("BTCUSDT", decision_ms - k * FUNDING_WIDTH, decision_ms - k * FUNDING_WIDTH, D("-0.0001"), D("100"), 8)
        for k in (2, 1, 0)
    )

    long_slice = MarketSlice("BTCUSDT", decision_ms, {"4h": tuple(long_bars), "5m": bar_5m_long}, funding_long)
    short_slice = MarketSlice("BTCUSDT", decision_ms, {"4h": tuple(short_bars), "5m": bar_5m_short}, funding_short)

    long_dec = baseline.evaluate(long_slice)
    short_dec = baseline.evaluate(short_slice)
    assert len(long_dec) == 1 and long_dec[0].code == "EXECUTABLE"
    assert len(short_dec) == 1 and short_dec[0].code == "EXECUTABLE"

    li, si = long_dec[0].intent, short_dec[0].intent
    assert li.entry.direction == "LONG" and si.entry.direction == "SHORT"
    assert li.exit.hard_stop + si.exit.hard_stop == D("200.00")
    assert li.exit.targets[0].price + si.exit.targets[0].price == D("200.00")
    assert li.exit.targets[1].price + si.exit.targets[1].price == D("200.00")
    assert li.exit.max_hold_ms == 96 * HOUR
    assert li.exit.trailing is not None and li.exit.trailing.activate_after_target == "TP1"

    # Fail-closed on missing funding and 4h data gap.
    no_funding_slice = MarketSlice("BTCUSDT", decision_ms, {"4h": tuple(long_bars), "5m": bar_5m_long}, ())
    assert baseline.evaluate(no_funding_slice)[0].reasons == ("MISSING_FUNDING_HISTORY",)
    gapped_bars = tuple(long_bars[:-3] + long_bars[-2:])
    gapped_slice = MarketSlice("BTCUSDT", decision_ms, {"4h": gapped_bars, "5m": bar_5m_long}, funding_long)
    assert baseline.evaluate(gapped_slice)[0].reasons == ("FEATURE_WARMUP:4h",)

    # 0R reference strategy & canonical summary.
    zero_strat = ZeroRReferenceStrategy()
    assert zero_strat.spec.strategy_id == ZERO_R_REFERENCE_ID
    assert zero_strat.accepts_decision_time(decision_ms) is False
    assert zero_strat.evaluate(long_slice) == ()

    zero_summary = zero_r_reference_summary(
        start_ms=BASE_MS, end_ms=BASE_MS + 10 * DAY, symbols=("BTCUSDT", "ETHUSDT")
    )
    assert zero_summary["trade_count"] == 0
    assert zero_summary["cumulative_net_r"] == ZERO
    assert zero_summary["max_drawdown_r"] == ZERO
    assert zero_summary["calendar_days"] == 10


def test_multi_horizon_replay_multi_8h_funding_crossings_and_signed_reconciliation():
    start_ms = BASE_MS
    end_ms = BASE_MS + 5 * DAY
    entry_dec_ms = BASE_MS + 4 * HOUR  # 04:00Z, entry fills at 04:05Z (CLOSED_5M_REFERENCE)

    # Funding settlements at 08:00Z (+0.0005 adverse), 16:00Z (-0.0002 favorable),
    # 24:00Z (+0.0004 adverse), 32:00Z (+0.0003 adverse after TP1 partial reduces qty by 50%).
    f1 = BASE_MS + 8 * HOUR
    f2 = BASE_MS + 16 * HOUR
    f3 = BASE_MS + 24 * HOUR
    f4 = BASE_MS + 32 * HOUR
    tp1_hit_ms = BASE_MS + 28 * HOUR

    def price_fn(close_ms: int):
        if close_ms == tp1_hit_ms:
            return (D("100.5"), D("103.5"), D("100.4"), D("102.0"))
        if close_ms > tp1_hit_ms:
            # Stay near watermark (103.5) and below TP2 (106.00) so trailing stop never triggers before 72h time exit.
            return (D("103.2"), D("103.4"), D("103.0"), D("103.2"))
        return (D("100.0"), D("100.4"), D("99.6"), D("100.0"))

    tape = _build_5m_and_4h_tape(
        "BTCUSDT",
        start_ms=start_ms,
        end_ms=end_ms,
        warmup_4h=25,
        price_fn=price_fn,
        funding_rates={
            f1: D("0.0005"),
            f2: D("-0.0002"),
            f3: D("0.0004"),
            f4: D("0.0003"),
        },
    )

    exit_plan = SWING_MEDIUM_STAGED_EXIT_V1.build_exit_plan(
        ref_entry=D("100.00"),
        hard_stop=D("98.00"),
        risk_per_base=D("2.20"),
        sign=1,
    )
    # Override max_hold to 72h (still SWING_MEDIUM) so time exit closes runner cleanly before end_ms.
    exit_plan = ExitPlan(
        hard_stop=exit_plan.hard_stop,
        targets=exit_plan.targets,
        risk_per_base=exit_plan.risk_per_base,
        max_hold_ms=72 * HOUR,
        trailing=exit_plan.trailing,
    )
    intent = TradeIntent(
        entry=EntrySignal(
            signal_id="funding-reconcile-1",
            symbol="BTCUSDT",
            decision_ms=entry_dec_ms,
            direction="LONG",
            family="TREND_SWING_MEDIUM",
            regime="TREND_UP",
            entry_low=D("99.00"),
            entry_high=D("101.00"),
            expires_ms=entry_dec_ms + 2 * HOUR,
        ),
        exit=exit_plan,
    )

    def factory():
        return _ScheduledIntentStrategy("TEST_FUNDING_SWING", {("BTCUSDT", entry_dec_ms): intent}, {"4h": 20, "5m": 1})

    engine = MultiHorizonReplayEngine(
        SimulationConfig(start_ms=start_ms, end_ms=end_ms, quantity=D("1.0"))
    )
    replay = engine.replay(
        [tape], factory, horizon_bucket=SWING_MEDIUM, allow_synthetic_unpartitioned=True
    )

    assert len(replay.baseline_result.trades) == 1
    rec = replay.funding_reconciliation
    # Held from 04:05Z for 72h -> crosses 9 settlements (08, 16, 24, 32, 40, 48, 56, 64, 72h).
    assert rec.crossing_count == 9
    assert rec.adverse_crossing_count == 8
    assert rec.favorable_crossing_count == 1
    assert rec.adverse_funding_debit_usdt > 0
    assert rec.favorable_funding_credit_usdt > 0
    assert rec.reconciliation_exact is True
    assert rec.signed_funding_pnl_usdt == rec.favorable_funding_credit_usdt - rec.adverse_funding_debit_usdt
    assert rec.signed_reconciliation_delta_usdt == rec.favorable_funding_credit_usdt

    audit = replay.trade_audits[0]
    assert audit.partial_exit_count == 1  # TP1 hit at 28h
    assert audit.adverse_funding_net_r < audit.signed_net_r
    # Verify remaining quantity after TP1 (0.5) was used for the 32h funding crossing.
    f4_row = next(row for row in replay.baseline_result.trades[0].funding if row.time_ms == f4)
    assert f4_row.quantity == D("0.5")

    # Missing 8h funding crossing during open hold must fail closed with SimulationDataGap.
    gapped_tape = _build_5m_and_4h_tape(
        "BTCUSDT",
        start_ms=start_ms,
        end_ms=end_ms,
        warmup_4h=25,
        price_fn=price_fn,
        skip_funding_at={f3},
    )
    with pytest.raises(SimulationDataGap, match="Missing observed-cadence funding"):
        engine.replay(
            [gapped_tape], factory, horizon_bucket=SWING_MEDIUM, allow_synthetic_unpartitioned=True
        )


def test_multi_horizon_staged_partial_exits_trailing_hard_stop_gap_and_time_exits():
    start_ms = BASE_MS
    end_ms = BASE_MS + 4 * DAY

    # Scenario A: SWING_SHORT staged TP1 + TP2 + trailing stop exit on runner.
    dec_a = BASE_MS + 4 * HOUR
    tp1_a = BASE_MS + 8 * HOUR
    tp2_a = BASE_MS + 12 * HOUR
    trail_hit_a = BASE_MS + 16 * HOUR + 5 * MINUTE

    def price_a(close_ms: int):
        if close_ms == tp1_a:
            return (D("101.0"), D("103.5"), D("100.8"), D("103.2"))
        if tp1_a < close_ms < tp2_a:
            return (D("103.2"), D("103.4"), D("103.0"), D("103.2"))
        if close_ms == tp2_a:
            return (D("103.2"), D("106.5"), D("103.0"), D("106.0"))
        if tp2_a < close_ms < trail_hit_a:
            return (D("106.0"), D("106.2"), D("105.8"), D("106.0"))
        if close_ms >= trail_hit_a:
            return (D("105.0"), D("105.1"), D("100.1"), D("100.5"))
        return (D("100.0"), D("100.4"), D("99.6"), D("100.0"))

    tape_a = _build_5m_and_4h_tape("BTCUSDT", start_ms=start_ms, end_ms=end_ms, warmup_4h=25, price_fn=price_a)
    plan_a = SWING_SHORT_STAGED_EXIT_V1.build_exit_plan(
        ref_entry=D("100.00"), hard_stop=D("98.00"), risk_per_base=D("2.20"), sign=1
    )
    intent_a = TradeIntent(
        EntrySignal("staged-trail-1", "BTCUSDT", dec_a, "LONG", "TREND", "UP", D("99"), D("101"), dec_a + HOUR),
        plan_a,
    )
    engine = MultiHorizonReplayEngine(SimulationConfig(start_ms=start_ms, end_ms=end_ms, quantity=D("1.0")))
    res_a = engine.replay(
        [tape_a],
        lambda: _ScheduledIntentStrategy("STAGED_TRAIL", {("BTCUSDT", dec_a): intent_a}, {"1h": 20, "5m": 1}),
        horizon_bucket=SWING_SHORT,
        allow_synthetic_unpartitioned=True,
    )
    assert res_a.exit_breakdown["trades_with_partial_exits"] == 1
    assert res_a.exit_breakdown["total_partial_exit_fills"] == 2
    assert res_a.exit_breakdown["trailing_stop_exits"] == 1
    assert res_a.trade_audits[0].exit_reasons == ("TP1", "TP2", "TRAILING_STOP")

    # Scenario B: Hard stop with observed gap pricing (5m bar opens at 95.00 below 98.00 hard stop).
    gap_bar_ms = BASE_MS + 6 * HOUR

    def price_b(close_ms: int):
        if close_ms == gap_bar_ms:
            return (D("95.00"), D("95.50"), D("94.50"), D("95.20"))
        return (D("100.0"), D("100.3"), D("99.7"), D("100.0"))

    tape_b = _build_5m_and_4h_tape("BTCUSDT", start_ms=start_ms, end_ms=end_ms, warmup_4h=20, price_fn=price_b)
    plan_b = INTRADAY_STAGED_EXIT_V1.build_exit_plan(
        ref_entry=D("100.00"), hard_stop=D("98.00"), risk_per_base=D("2.10"), sign=1
    )
    intent_b = TradeIntent(
        EntrySignal("gap-stop-1", "BTCUSDT", dec_a, "LONG", "TREND", "UP", D("99"), D("101"), dec_a + HOUR),
        plan_b,
    )
    res_b = engine.replay(
        [tape_b],
        lambda: _ScheduledIntentStrategy("GAP_STOP", {("BTCUSDT", dec_a): intent_b}, {"15m": 20, "5m": 1}),
        horizon_bucket=INTRADAY,
        allow_synthetic_unpartitioned=True,
    )
    assert res_b.exit_breakdown["hard_stop_exits"] == 1
    assert res_b.exit_breakdown["hard_stop_gap_through_exits"] == 1
    assert res_b.baseline_result.trades[0].exits[0].reference_price == D("95.00")
    assert res_b.trade_audits[0].stop_gap_adverse_price_delta == D("3.00")

    # Scenario C: Time exit (flat price until 12h max_hold_ms expires).
    tape_c = _build_5m_and_4h_tape("BTCUSDT", start_ms=start_ms, end_ms=end_ms, warmup_4h=20)
    res_c = engine.replay(
        [tape_c],
        lambda: _ScheduledIntentStrategy("TIME_EXIT_STRAT", {("BTCUSDT", dec_a): intent_b}, {"15m": 20, "5m": 1}),
        horizon_bucket=INTRADAY,
        allow_synthetic_unpartitioned=True,
    )
    assert res_c.exit_breakdown["time_exits"] == 1
    assert res_c.trade_audits[0].time_exit is True
    assert res_c.trade_audits[0].holding_hours == D("12")

    # Horizon mismatch must fail closed when enforce_horizon_bounds=True.
    with pytest.raises(ResearchError, match="exceeds declared horizon"):
        engine.replay(
            [tape_c],
            lambda: _ScheduledIntentStrategy("MISMATCH", {("BTCUSDT", dec_a): intent_b}, {"15m": 20, "5m": 1}),
            horizon_bucket=SWING_MEDIUM,
            allow_synthetic_unpartitioned=True,
        )
    assert classify_horizon_bucket(8 * HOUR) == INTRADAY
    assert classify_horizon_bucket(36 * HOUR) == SWING_SHORT
    assert classify_horizon_bucket(96 * HOUR) == SWING_MEDIUM


def test_fixed_episode_friction_stress_1x_1_5x_2x_exact_parity():
    start_ms = BASE_MS
    end_ms = BASE_MS + 3 * DAY
    dec_ms = BASE_MS + 4 * HOUR
    tp_ms = BASE_MS + 10 * HOUR

    def price_fn(close_ms: int):
        if close_ms == tp_ms:
            return (D("101.0"), D("106.0"), D("100.8"), D("105.0"))
        return (D("100.0"), D("100.2"), D("99.8"), D("100.0"))

    tape = _build_5m_and_4h_tape("BTCUSDT", start_ms=start_ms, end_ms=end_ms, warmup_4h=20, price_fn=price_fn)
    # Tight entry_high (100.03) so 1x entry (100.02) fills, whereas a naive 2x re-simulation (100.04) would cancel!
    plan = ExitPlan(
        hard_stop=D("98.00"),
        targets=(Target("TP1", D("104.00"), D("1.0")),),
        risk_per_base=D("2.10"),
        max_hold_ms=12 * HOUR,
    )
    intent = TradeIntent(
        EntrySignal("fixed-ep-1", "BTCUSDT", dec_ms, "LONG", "TREND", "UP", D("99.95"), D("100.03"), dec_ms + HOUR),
        plan,
    )
    base_cfg = SimulationConfig(
        start_ms=start_ms,
        end_ms=end_ms,
        costs=CostModel(
            maker_fee=D("0.0002"),
            taker_fee=D("0.0005"),
            entry_slippage_bps=D(2),
            exit_slippage_bps=D(2),
        ),
        quantity=D("1.0"),
    )
    engine = MultiHorizonReplayEngine(base_cfg)
    replay = engine.replay(
        [tape],
        lambda: _ScheduledIntentStrategy("FIXED_EP", {("BTCUSDT", dec_ms): intent}, {"5m": 1}),
        horizon_bucket=INTRADAY,
        allow_synthetic_unpartitioned=True,
    )
    stress = replay.friction_stress
    assert tuple(stress.keys()) == ("1x", "1.5x", "2x", "tier_3_all_taker_18bps")

    s1, s15, s2 = stress["1x"], stress["1.5x"], stress["2x"]
    assert s1.fixed_episode_parity and s15.fixed_episode_parity and s2.fixed_episode_parity
    assert s1.episode_ids == s15.episode_ids == s2.episode_ids == ("fixed-ep-1",)
    assert s1.gross_pnl_usdt == s15.gross_pnl_usdt == s2.gross_pnl_usdt
    assert (
        s1.funding_reconciliation.signed_funding_pnl_usdt
        == s15.funding_reconciliation.signed_funding_pnl_usdt
        == s2.funding_reconciliation.signed_funding_pnl_usdt
    )
    assert s15.slippage_usdt == s1.slippage_usdt * D("1.5")
    assert s2.slippage_usdt == s1.slippage_usdt * D("2")
    assert s1.fees_usdt < s15.fees_usdt < s2.fees_usdt
    assert s1.signed_cumulative_net_r > s15.signed_cumulative_net_r > s2.signed_cumulative_net_r
    assert s1.adverse_funding_cumulative_net_r > s15.adverse_funding_cumulative_net_r > s2.adverse_funding_cumulative_net_r

    # Direct helper check matches engine output.
    direct = run_fixed_episode_friction_stress(replay.baseline_result)
    assert direct["2x"].ledger_hash == s2.ledger_hash


def test_horizon_matched_chronological_purge_and_embargo_enforcement():
    boundaries = (
        "2024-01-01T00:00:00Z",
        "2024-06-01T00:00:00Z",
        "2024-09-01T00:00:00Z",
        "2024-12-01T00:00:00Z",
        "2025-03-01T00:00:00Z",
    )
    plan_intra = build_horizon_validation_plan(horizon_bucket=INTRADAY, utc_boundaries=boundaries)
    plan_short = build_horizon_validation_plan(horizon_bucket=SWING_SHORT, utc_boundaries=boundaries)
    plan_med = build_horizon_validation_plan(horizon_bucket=SWING_MEDIUM, utc_boundaries=boundaries)

    assert plan_intra.purge_hours == 12 and plan_intra.embargo_hours == 12
    assert plan_short.purge_hours == 48 and plan_short.embargo_hours == 48
    assert plan_med.purge_hours == 120 and plan_med.embargo_hours == 120

    # Verify adjacent windows for SWING_MEDIUM have >= 240h total separation (120h purge + 120h embargo)
    # and holdout boundary has >= 120h purge.
    assert plan_med.plan.walk_forward[0].start_ms - plan_med.plan.train.end_ms == 240 * HOUR
    assert plan_med.plan.final_holdout.start_ms - plan_med.plan.walk_forward[-1].end_ms == 120 * HOUR
    with pytest.raises(ResearchError, match="holdout is sealed"):
        plan_med.plan.select("final_holdout")

    # Explicitly reject intraday 4h or legacy 24h purge/embargo for SWING_MEDIUM.
    with pytest.raises(ResearchError, match="requires integer purge_hours"):
        build_horizon_validation_plan(
            horizon_bucket=SWING_MEDIUM, utc_boundaries=boundaries, purge_hours=4, embargo_hours=4
        )
    with pytest.raises(ResearchError, match="requires integer purge_hours"):
        build_horizon_validation_plan(
            horizon_bucket=SWING_MEDIUM, utc_boundaries=boundaries, purge_hours=24, embargo_hours=24
        )

    # Legacy 24h ValidationPlan must fail assert_horizon_purge_embargo for SWING_SHORT and SWING_MEDIUM.
    legacy_24h = split_chronologically(SplitConfig.from_calendar(boundaries))
    assert_horizon_purge_embargo(legacy_24h, horizon_bucket=INTRADAY)
    with pytest.raises(ResearchError, match="intraday purge assumptions cannot be inherited"):
        assert_horizon_purge_embargo(legacy_24h, horizon_bucket=SWING_SHORT)
    with pytest.raises(ResearchError, match="intraday purge assumptions cannot be inherited"):
        assert_horizon_purge_embargo(legacy_24h, horizon_bucket=SWING_MEDIUM)

    # Holdout guard must reject replay windows overlapping 2026-05-01+ final holdout.
    holdout_start = 1_777_593_600_000  # 2026-05-01T00:00:00Z
    with pytest.raises(ResearchError, match="sealed final holdout"):
        MultiHorizonReplayEngine(SimulationConfig(start_ms=holdout_start, end_ms=holdout_start + DAY))


def test_b2_attribution_diagnostics_overlap_exclusive_full_calendar_metrics_and_strata():
    start_ms = BASE_MS
    end_ms = BASE_MS + 10 * DAY

    # Price path with deterministic win/loss/partial outcomes across 10 days.
    t1 = BASE_MS + 4 * HOUR
    t2 = BASE_MS + 2 * DAY
    t3 = BASE_MS + 4 * DAY
    t4 = BASE_MS + 6 * DAY
    t5 = BASE_MS + 8 * DAY

    def price_fn(close_ms: int):
        # Move up after t1 -> LONG wins, SHORT loses.
        if t1 + HOUR <= close_ms < t1 + 6 * HOUR:
            return (D("100.0"), D("105.0"), D("99.8"), D("104.0"))
        # Move down after t2 -> LONG hits stop (loss), SHORT wins.
        if t2 + HOUR <= close_ms < t2 + 6 * HOUR:
            return (D("100.0"), D("100.2"), D("95.0"), D("96.0"))
        # Move up after t3 -> LONG wins.
        if t3 + HOUR <= close_ms < t3 + 6 * HOUR:
            return (D("100.0"), D("105.0"), D("99.8"), D("104.0"))
        # Move up after t4 -> LONG wins.
        if t4 + HOUR <= close_ms < t4 + 6 * HOUR:
            return (D("100.0"), D("105.0"), D("99.8"), D("104.0"))
        # Move down after t5 -> LONG loses.
        if t5 + HOUR <= close_ms < t5 + 6 * HOUR:
            return (D("100.0"), D("100.2"), D("95.0"), D("96.0"))
        return (D("100.0"), D("100.2"), D("99.8"), D("100.0"))

    # Trailing OI series for Squeeze diagnostic: 25 steady steps then a clear +5% surge at t4, and flush at t5.
    oi_rows = []
    oi_val = D("10000")
    step_ms = FRAMES["5m"]
    for idx in range(30):
        ts = t4 - (29 - idx) * step_ms
        if idx < 29:
            oi_val += D(10) if idx % 2 == 0 else D(-5)
        else:
            oi_val *= D("1.05")  # +5% OI surge at t4
        oi_rows.append(OpenInterest("BTCUSDT", ts, ts, oi_val))
    oi_t5_base = D("10000")
    for idx in range(30):
        ts = t5 - (29 - idx) * step_ms
        if idx < 29:
            oi_t5_base += D(10) if idx % 2 == 0 else D(-5)
        else:
            oi_t5_base *= D("0.94")  # -6% OI flush at t5
        oi_rows.append(OpenInterest("BTCUSDT", ts, ts, oi_t5_base))
    oi_rows = tuple(sorted(oi_rows, key=lambda r: r.available_ms))

    tape = _build_5m_and_4h_tape(
        "BTCUSDT", start_ms=start_ms, end_ms=end_ms, warmup_4h=25, price_fn=price_fn, oi_series=oi_rows
    )

    def mk_intent(sig_id, dec_ms, direction, family, regime, hold_hours=12):
        sign = 1 if direction == "LONG" else -1
        return TradeIntent(
            EntrySignal(sig_id, "BTCUSDT", dec_ms, direction, family, regime, D("95"), D("105"), dec_ms + HOUR),
            ExitPlan(
                hard_stop=D("100") - sign * D("2"),
                targets=(
                    Target("TP1", D("100") + sign * D("2"), D("0.5")),
                    Target("TP2", D("100") + sign * D("4"), D("0.5")),
                ),
                risk_per_base=D("2.2"),
                max_hold_ms=hold_hours * HOUR,
            ),
        )

    sim_cfg = SimulationConfig(start_ms=start_ms, end_ms=end_ms, quantity=D("1.0"), execution_mode=CLOSED_5M_REFERENCE)
    sim = Simulator(sim_cfg)

    # Frozen B2: trades at t1 (LONG, wins) and t2 (LONG, loses).
    b2_res = sim.run(
        [tape],
        lambda: _ScheduledIntentStrategy(
            "FROZEN_B2",
            {
                ("BTCUSDT", t1): mk_intent("b2-1", t1, "LONG", "TREND_PULLBACK", "BULL"),
                ("BTCUSDT", t2): mk_intent("b2-2", t2, "LONG", "TREND_PULLBACK", "BULL"),
            },
            {"5m": 1},
        ),
    )

    # Simple Donchian+ATR Baseline: overlaps B2 at t1 (same dir), opposes at t2 (SHORT, wins), exclusive at t3 (LONG, wins).
    donchian_res = sim.run(
        [tape],
        lambda: _ScheduledIntentStrategy(
            SIMPLE_DONCHIAN_ATR_BASELINE_ID,
            {
                ("BTCUSDT", t1): mk_intent("don-1", t1, "LONG", "TREND_DONCHIAN_BREAKOUT", "BREAKOUT_UP", 96),
                ("BTCUSDT", t2): mk_intent("don-2", t2, "SHORT", "TREND_DONCHIAN_BREAKOUT", "BREAKOUT_DOWN", 96),
                ("BTCUSDT", t3): mk_intent("don-3", t3, "LONG", "TREND_DONCHIAN_BREAKOUT", "BREAKOUT_UP", 96),
            },
            {"5m": 1},
        ),
    )

    # Sweep Candidate: 3 sweep strata (PURE_RANGE, TREND_BG_LOCAL_RANGE, OPPOSING_RECLAIM).
    sweep_res = sim.run(
        [tape],
        lambda: _ScheduledIntentStrategy(
            "SWEEP_CANDIDATE",
            {
                ("BTCUSDT", t1): mk_intent("sw-1", t1, "LONG", "SWEEP_SFP", "PURE_RANGE", 12),
                ("BTCUSDT", t2): mk_intent("sw-2", t2, "SHORT", "SWEEP_SFP", "TREND_BG_LOCAL_RANGE", 12),
                ("BTCUSDT", t3): mk_intent("sw-3", t3, "LONG", "SWEEP_SFP", "OPPOSING_RECLAIM", 12),
            },
            {"5m": 1},
        ),
    )

    # Squeeze Candidate: t4 (COMPRESSION -> EXPANSION_UP with OI surge), t5 (COMPRESSION -> COMPRESSION with OI flush).
    squeeze_res = sim.run(
        [tape],
        lambda: _ScheduledIntentStrategy(
            "SQUEEZE_CANDIDATE",
            {
                ("BTCUSDT", t4): mk_intent("sq-1", t4, "LONG", "SQUEEZE_BREAKOUT", "EXPANSION_UP", 48),
                ("BTCUSDT", t5): mk_intent("sq-2", t5, "LONG", "SQUEEZE_BREAKOUT", "COMPRESSION", 48),
            },
            {"5m": 1},
        ),
    )

    contexts = {
        ("SWEEP_CANDIDATE", "sw-1"): TradeDiagnosticContext(mechanism="SWEEP", sweep_stratum="PURE_RANGE"),
        ("SWEEP_CANDIDATE", "sw-2"): TradeDiagnosticContext(mechanism="SWEEP", sweep_stratum="TREND_BG_LOCAL_RANGE"),
        ("SWEEP_CANDIDATE", "sw-3"): TradeDiagnosticContext(mechanism="SWEEP", sweep_stratum="OPPOSING_RECLAIM"),
        ("SQUEEZE_CANDIDATE", "sq-1"): TradeDiagnosticContext(
            mechanism="SQUEEZE", pre_trigger_regime="COMPRESSION", trigger_regime="EXPANSION_UP"
        ),
        ("SQUEEZE_CANDIDATE", "sq-2"): TradeDiagnosticContext(
            mechanism="SQUEEZE", pre_trigger_regime="COMPRESSION", trigger_regime="COMPRESSION"
        ),
    }

    report = build_b2_attribution_report(
        b2_result=b2_res,
        simple_baseline_result=donchian_res,
        candidates={"SWEEP_CANDIDATE": sweep_res, "SQUEEZE_CANDIDATE": squeeze_res},
        trade_contexts=contexts,
        oi_by_symbol={"BTCUSDT": oi_rows},
        min_trades_for_conclusion=20,
    )

    assert report["schema_version"] == ATTRIBUTION_REPORT_SCHEMA
    assert report["governance"]["promotion_decision"] == "NONE_DIAGNOSTIC_ONLY"
    assert report["governance"]["strategy_promoted"] is False
    assert report["governance"]["fabricated_fills"] is False

    # Verify full metrics on B2 and Donchian baseline.
    b2_sum = report["strategies"]["FROZEN_B2"]
    assert b2_sum["trade_count"] == 2
    assert D(b2_sum["win_rate"]) == D("0.5")
    assert b2_sum["realized_payoff_ratio_status"] == "DEFINED"
    assert D(b2_sum["realized_payoff_ratio"]) > 0
    assert D(b2_sum["gross_expectancy_r"]) > D(b2_sum["net_expectancy_r"])
    assert D(b2_sum["total_turnover_usdt"]) > 0
    assert D(b2_sum["position_active_time_fraction"]) > 0
    assert D(b2_sum["notional_time_exposure"]) > 0
    assert D(b2_sum["max_drawdown_r"]) > 0
    assert D(b2_sum["worst_trade_r"]) < 0
    assert b2_sum["diagnostic_status"] == "INCONCLUSIVE"
    assert "INSUFFICIENT_SAMPLE" in b2_sum["inconclusive_reasons"]

    # Overlap vs exclusive & full-calendar portfolio contribution (Donchian vs B2).
    don_vs_b2 = report["comparisons_vs_b2"][SIMPLE_DONCHIAN_ATR_BASELINE_ID]
    tb = don_vs_b2["trade_overlap_breakdown"]
    assert tb["candidate_overlap_same_dir"]["trade_count"] == 1
    assert tb["candidate_overlap_opposing_dir"]["trade_count"] == 1
    assert tb["candidate_exclusive_opportunities"]["trade_count"] == 1
    fc = don_vs_b2["full_calendar_portfolio_contribution"]
    assert fc["calendar_days"] == 10
    assert fc["contribution_reconciliation_exact"] is True
    with localcontext(CONTEXT):
        assert D(fc["candidate_overlap_contribution_r"]) + D(
            fc["candidate_exclusive_contribution_r"]
        ) == D(fc["candidate_cumulative_net_r"])
    assert don_vs_b2["censoring_and_status"]["comparison_status"] == "INCONCLUSIVE"

    # Mechanism strata breakdowns: Trend, Sweep (3 strata), Squeeze (lineage + trailing OI).
    strata = report["mechanism_strata"]
    assert strata["trend_overlap_with_b2"]["OVERLAP_WITH_B2_SAME_DIR"]["trade_count"] == 1
    assert strata["trend_overlap_with_b2"]["OVERLAP_WITH_B2_OPPOSING_DIR"]["trade_count"] == 1
    assert strata["trend_overlap_with_b2"]["EXCLUSIVE_OF_B2"]["trade_count"] == 1

    assert strata["sweep_strata"]["PURE_RANGE"]["trade_count"] == 1
    assert strata["sweep_strata"]["TREND_BG_LOCAL_RANGE"]["trade_count"] == 1
    assert strata["sweep_strata"]["OPPOSING_RECLAIM"]["trade_count"] == 1

    sq = strata["squeeze_diagnostics"]
    assert sq["regime_lineage_transitions"]["COMPRESSION->EXPANSION_UP"]["trade_count"] == 1
    assert sq["regime_lineage_transitions"]["COMPRESSION->COMPRESSION"]["trade_count"] == 1
    assert sq["regime_lineage_classes"]["REGIME_TRANSITION"]["trade_count"] == 1
    assert sq["regime_lineage_classes"]["REGIME_PERSISTENT"]["trade_count"] == 1
    assert sq["trailing_oi_change_buckets"]["OI_SURGE"]["trade_count"] == 1
    assert sq["trailing_oi_change_buckets"]["OI_FLUSH"]["trade_count"] == 1

    # Markdown rendering & hash verification.
    md = render_attribution_markdown(report)
    assert "NONE_DIAGNOSTIC_ONLY" in md
    assert SIMPLE_DONCHIAN_ATR_BASELINE_ID in md
    assert "PURE_RANGE" in md


def test_trailing_oi_change_strictly_causal_and_inconclusive_censored_pair_handling():
    step = FRAMES["5m"]
    decision_ms = BASE_MS + 30 * step

    def build_oi(future_shock: Decimal) -> tuple[OpenInterest, ...]:
        rows = []
        val = D("10000")
        for idx in range(35):
            ts = BASE_MS + idx * step
            if idx < 30:
                val += D(20) if idx % 3 == 0 else D(-10)
            elif idx == 30:
                val *= D("1.04")  # current observation at decision_ms
            else:
                val *= future_shock
            rows.append(OpenInterest("BTCUSDT", ts, ts, val))
        return tuple(rows)

    diag_a = compute_trailing_oi_change_zscore(build_oi(D("1.00")), decision_ms)
    diag_b = compute_trailing_oi_change_zscore(build_oi(D("2.50")), decision_ms)
    assert diag_a.status == "OK" and diag_a.bucket == "OI_SURGE"
    # Future OI mutation invariance (bit-identical trailing-only diagnostic).
    assert diag_a == diag_b

    # Strict causal mode raises LookaheadError on future rows.
    with pytest.raises(LookaheadError):
        compute_trailing_oi_change_zscore(build_oi(D("2.50")), decision_ms, strict_causal=True)

    # Fail-closed INCONCLUSIVE on insufficient history, OI gap, and zero variance.
    short_oi = build_oi(D("1.00"))[:4]
    assert compute_trailing_oi_change_zscore(short_oi, decision_ms).reason == "INSUFFICIENT_OI_HISTORY"

    flat_oi = tuple(
        OpenInterest("BTCUSDT", BASE_MS + idx * step, BASE_MS + idx * step, D("10000"))
        for idx in range(31)
    )
    assert compute_trailing_oi_change_zscore(flat_oi, decision_ms).reason == "ZERO_OI_VARIANCE"

    gapped_oi = tuple(row for idx, row in enumerate(build_oi(D("1.00"))[:31]) if idx != 20)
    assert compute_trailing_oi_change_zscore(gapped_oi, decision_ms).reason == "OI_DATA_GAP"

    # Censored-pair handling: position opened right before window end closes as WINDOW_END.
    start_ms = BASE_MS
    end_ms = BASE_MS + 2 * DAY
    late_dec = end_ms - 2 * HOUR  # max_hold_ms=12h extends past end_ms -> WINDOW_END censored!
    tape = _build_5m_and_4h_tape("BTCUSDT", start_ms=start_ms, end_ms=end_ms, warmup_4h=20)
    late_intent = TradeIntent(
        EntrySignal("late-1", "BTCUSDT", late_dec, "LONG", "TREND", "UP", D("98"), D("102"), late_dec + HOUR),
        ExitPlan(D("95"), (Target("TP1", D("110"), D("1.0")),), D("5"), 12 * HOUR),
    )
    cfg = SimulationConfig(start_ms=start_ms, end_ms=end_ms, quantity=D("1.0"), execution_mode=NEXT_BAR_OPEN)
    b2_censored = Simulator(cfg).run(
        [tape],
        lambda: _ScheduledIntentStrategy("B2_LATE", {("BTCUSDT", late_dec): late_intent}, {"5m": 1}),
    )
    cand_censored = Simulator(cfg).run(
        [tape],
        lambda: _ScheduledIntentStrategy("CAND_LATE", {("BTCUSDT", late_dec): late_intent}, {"5m": 1}),
    )
    # Even with min_trades_for_conclusion=1, 100% censored pair MUST remain INCONCLUSIVE!
    report = build_b2_attribution_report(
        b2_result=b2_censored,
        simple_baseline_result=cand_censored,
        min_trades_for_conclusion=1,
        max_censored_fraction=D("0.25"),
    )
    comp = report["comparisons_vs_b2"][SIMPLE_DONCHIAN_ATR_BASELINE_ID]
    assert comp["censoring_and_status"]["censored_pair_count"] == 1
    assert comp["censoring_and_status"]["comparison_status"] == "INCONCLUSIVE"
    assert "CENSORED_PAIR_EXCEEDS_THRESHOLD" in comp["censoring_and_status"]["inconclusive_reasons"]
    assert report["strategies"]["FROZEN_B2"]["ex_window_end_net_expectancy_r"] is None

    # Entry censoring mode drops late entries without fabricating fills.
    entry_censored = Simulator(cfg, censor_window_entries=True).run(
        [tape],
        lambda: _ScheduledIntentStrategy("CENSOR_ENTRY", {("BTCUSDT", late_dec): late_intent}, {"5m": 1}),
    )
    assert len(entry_censored.trades) == 0
    assert entry_censored.censored_entry_count == 1


def test_end_to_end_simple_donchian_atr_baseline_and_zero_r_through_multi_horizon_engine():
    start_ms = BASE_MS
    end_ms = BASE_MS + 6 * DAY
    breakout_4h_close = BASE_MS + 4 * HOUR

    def price_fn(close_ms: int):
        # Prior 20+ 4h bars stay in [99.0, 101.0]; at first 4h bar in window, close breaks out to 103.00.
        if close_ms <= breakout_4h_close - FRAMES["5m"]:
            return (D("100.0"), D("100.8"), D("99.2"), D("100.0"))
        if close_ms == breakout_4h_close:
            return (D("100.5"), D("103.5"), D("100.4"), D("103.0"))
        if close_ms < breakout_4h_close + 24 * HOUR:
            return (D("103.0"), D("103.2"), D("102.8"), D("103.0"))
        # Move up past TP1 (~109.7) and TP2 (~114.8), then pull back to trigger trailing stop.
        if close_ms == breakout_4h_close + 24 * HOUR:
            return (D("103.0"), D("112.0"), D("102.9"), D("111.5"))
        if close_ms < breakout_4h_close + 48 * HOUR:
            return (D("111.5"), D("111.8"), D("111.2"), D("111.5"))
        return (D("111.5"), D("111.6"), D("102.0"), D("102.5"))

    tape = _build_5m_and_4h_tape(
        "BTCUSDT",
        start_ms=start_ms,
        end_ms=end_ms,
        warmup_4h=28,
        price_fn=price_fn,
        funding_rates={
            BASE_MS + 8 * HOUR: D("0.0003"),
            BASE_MS + 16 * HOUR: D("-0.0001"),
            BASE_MS + 24 * HOUR: D("0.0002"),
        },
    )
    engine = MultiHorizonReplayEngine(
        SimulationConfig(start_ms=start_ms, end_ms=end_ms, quantity=D("1.0"))
    )
    donchian_replay = engine.replay(
        [tape],
        SimpleDonchianAtrBaseline,
        horizon_bucket=SWING_MEDIUM,
        allow_synthetic_unpartitioned=True,
    )
    zero_r_replay = engine.replay(
        [tape],
        ZeroRReferenceStrategy,
        horizon_bucket=SWING_MEDIUM,
        enforce_horizon_bounds=False,
        allow_synthetic_unpartitioned=True,
    )

    assert donchian_replay.strategy_id == SIMPLE_DONCHIAN_ATR_BASELINE_ID
    assert donchian_replay.horizon_bucket == SWING_MEDIUM
    assert len(donchian_replay.baseline_result.trades) >= 1
    assert donchian_replay.funding_reconciliation.crossing_count >= 3
    assert donchian_replay.funding_reconciliation.reconciliation_exact is True
    assert donchian_replay.friction_stress["1x"].fixed_episode_parity is True
    assert donchian_replay.friction_stress["1.5x"].fixed_episode_parity is True
    assert donchian_replay.friction_stress["2x"].fixed_episode_parity is True
    assert (
        donchian_replay.friction_stress["1x"].signed_cumulative_net_r
        > donchian_replay.friction_stress["1.5x"].signed_cumulative_net_r
        > donchian_replay.friction_stress["2x"].signed_cumulative_net_r
    )

    assert len(zero_r_replay.baseline_result.trades) == 0
    assert zero_r_replay.baseline_metrics["cumulative_net_r"] == ZERO
    summary_dict = engine.replay_summary_dict(donchian_replay)
    assert summary_dict["report_hash"] == donchian_replay.report_hash


def test_t3_f01_validation_plan_strict_partition_binding_and_synthetic_isolation():
    """T3-F01: Pre-simulation ValidationPlan binding rejects 2024 plan on 2025 replay & isolates synthetic runs."""
    # Jan 2025 replay window (BASE_MS = 2025-01-01T00:00:00Z).
    start_ms = BASE_MS + 10 * DAY
    end_ms = BASE_MS + 13 * DAY
    tape = _build_5m_and_4h_tape("BTCUSDT", start_ms=start_ms, end_ms=end_ms, warmup_4h=25)
    manifest_hash = "a" * 64
    other_manifest_hash = "b" * 64
    zero_spec_hash = ZeroRReferenceStrategy().spec.spec_hash
    wrong_spec_hash = "c" * 64

    engine = MultiHorizonReplayEngine(
        SimulationConfig(start_ms=start_ms, end_ms=end_ms, quantity=D("1.0"))
    )

    # 1. Unpartitioned replay WITHOUT explicit synthetic flag fails closed BEFORE simulation.
    with pytest.raises(ResearchError, match="allow_synthetic_unpartitioned=True"):
        engine.replay([tape], ZeroRReferenceStrategy, horizon_bucket=SWING_MEDIUM)

    # 2. Mismatched-year 2024 plan attached to Jan 2025 replay MUST fail closed BEFORE simulation.
    plan_2024 = build_horizon_validation_plan(
        horizon_bucket=SWING_MEDIUM,
        utc_boundaries=(
            "2024-01-01T00:00:00Z",
            "2024-04-01T00:00:00Z",
            "2024-07-01T00:00:00Z",
            "2024-10-01T00:00:00Z",
            "2024-12-31T00:00:00Z",
        ),
        dataset_manifest_hash=manifest_hash,
    )

    class _FailIfEvaluatedStrategy(ZeroRReferenceStrategy):
        def accepts_decision_time(self, decision_ms: int) -> bool:
            raise AssertionError("Simulator ran before ValidationPlan binding check")

    with pytest.raises(ResearchError, match="lies outside permitted ValidationPlan partition"):
        engine.replay(
            [tape],
            _FailIfEvaluatedStrategy,
            horizon_bucket=SWING_MEDIUM,
            validation_plan=plan_2024,
            partition="WF1",
            dataset_manifest_hash=manifest_hash,
        )

    # 3. Matching 2025 plan: test holdout rejection, manifest mismatch, spec mismatch, execution delay breach.
    plan_2025 = build_horizon_validation_plan(
        horizon_bucket=SWING_MEDIUM,
        utc_boundaries=(
            "2024-09-01T00:00:00Z",
            "2024-12-01T00:00:00Z",
            "2025-02-01T00:00:00Z",
            "2025-05-01T00:00:00Z",
        ),
        dataset_manifest_hash=manifest_hash,
        strategy_spec_hash=zero_spec_hash,
    )

    # Sealed final holdout partition rejected.
    with pytest.raises(ResearchError, match="holdout is sealed"):
        engine.replay(
            [tape],
            ZeroRReferenceStrategy,
            horizon_bucket=SWING_MEDIUM,
            validation_plan=plan_2025,
            partition="final_holdout",
            dataset_manifest_hash=manifest_hash,
        )

    # Mismatched dataset manifest hash rejected.
    with pytest.raises(ResearchError, match="Dataset manifest hash mismatch"):
        engine.replay(
            [tape],
            ZeroRReferenceStrategy,
            horizon_bucket=SWING_MEDIUM,
            validation_plan=plan_2025,
            partition="WF1",
            dataset_manifest_hash=other_manifest_hash,
        )

    # Mismatched strategy spec hash rejected.
    with pytest.raises(ResearchError, match="Strategy spec hash mismatch"):
        engine.replay(
            [tape],
            ZeroRReferenceStrategy,
            horizon_bucket=SWING_MEDIUM,
            validation_plan=plan_2025,
            partition="WF1",
            dataset_manifest_hash=manifest_hash,
            expected_spec_hash=wrong_spec_hash,
        )

    # Execution delay (entry_delay_bars=1 -> +5m) exceeds exact 120h purge when plan only has 120h purge.
    delayed_engine = MultiHorizonReplayEngine(
        SimulationConfig(start_ms=start_ms, end_ms=end_ms, quantity=D("1.0"), entry_delay_bars=1)
    )
    with pytest.raises(ResearchError, match="execution delay"):
        delayed_engine.replay(
            [tape],
            ZeroRReferenceStrategy,
            horizon_bucket=SWING_MEDIUM,
            validation_plan=plan_2025,
            partition="WF1",
            dataset_manifest_hash=manifest_hash,
        )

    # Valid bound DEV/WF replay succeeds with PARTITIONED_DEV_WF_BOUND & SEALED holdout metadata.
    bound = engine.replay(
        [tape],
        ZeroRReferenceStrategy,
        horizon_bucket=SWING_MEDIUM,
        validation_plan=plan_2025,
        partition="WF1",
        dataset_manifest_hash=manifest_hash,
        expected_spec_hash=zero_spec_hash,
        enforce_horizon_bounds=False,
    )
    assert bound.qualification_status == REPLAY_QUALIFICATION_PARTITIONED
    assert bound.partition_binding is not None
    assert bound.partition_binding.partition == "WF1"
    assert bound.partition_binding.final_holdout_status == "SEALED"
    assert bound.partition_binding.dataset_manifest_hash == manifest_hash
    assert bound.partition_binding.strategy_spec_hash == zero_spec_hash

    # Explicit synthetic bypass is isolated as SYNTHETIC_NON_QUALIFYING.
    synth = engine.replay(
        [tape],
        ZeroRReferenceStrategy,
        horizon_bucket=SWING_MEDIUM,
        allow_synthetic_unpartitioned=True,
        enforce_horizon_bounds=False,
    )
    assert synth.qualification_status == REPLAY_QUALIFICATION_SYNTHETIC
    assert synth.partition_binding is None


def test_t3_f02_bar_modeled_replay_scope_labeling():
    """T3-F02: Replay outputs and attribution reports explicitly stamp BAR_MODELED_REPLAY."""
    start_ms = BASE_MS + 10 * DAY
    end_ms = BASE_MS + 12 * DAY
    tape = _build_5m_and_4h_tape("BTCUSDT", start_ms=start_ms, end_ms=end_ms, warmup_4h=25)
    engine = MultiHorizonReplayEngine(
        SimulationConfig(start_ms=start_ms, end_ms=end_ms, quantity=D("1.0"))
    )
    replay = engine.replay(
        [tape],
        SimpleDonchianAtrBaseline,
        horizon_bucket=SWING_MEDIUM,
        allow_synthetic_unpartitioned=True,
    )
    assert replay.replay_fidelity == REPLAY_FIDELITY_BAR_MODELED == "BAR_MODELED_REPLAY"
    assert replay.observed_cost_scientific_qualification is False
    assert "5m OHLC bar-modeled fills" in replay.replay_fidelity_disclosure

    summary = engine.replay_summary_dict(replay)
    assert summary["replay_fidelity"] == "BAR_MODELED_REPLAY"
    assert summary["observed_cost_scientific_qualification"] is False

    perf = summarize_strategy_performance("DONCHIAN", replay)
    assert perf["replay_fidelity"] == "BAR_MODELED_REPLAY"
    assert perf["observed_cost_scientific_qualification"] is False

    report = build_b2_attribution_report(
        b2_result=replay,
        simple_baseline_result=replay,
        min_trades_for_conclusion=1,
    )
    assert report["replay_fidelity"] == "BAR_MODELED_REPLAY"
    assert report["observed_cost_scientific_qualification"] is False
    assert report["governance"]["replay_fidelity"] == "BAR_MODELED_REPLAY"
    assert report["governance"]["observed_cost_scientific_qualification"] is False
    md = render_attribution_markdown(report)
    assert "BAR_MODELED_REPLAY" in md
    assert "Observed-Cost Scientific Qualification: `False`" in md


def test_t3_f03_attribution_compatibility_evidence_states_and_equal_weight_label():
    """T3-F03: Enforce comparison compatibility, distinguish verified no-entry vs censored, label equal-weight blend."""
    start_ms = BASE_MS + 10 * DAY
    end_ms = BASE_MS + 12 * DAY
    btc_tape = _build_5m_and_4h_tape("BTCUSDT", start_ms=start_ms, end_ms=end_ms, warmup_4h=25)
    eth_tape = _build_5m_and_4h_tape("ETHUSDT", start_ms=start_ms, end_ms=end_ms, warmup_4h=25)

    base_cfg = SimulationConfig(start_ms=start_ms, end_ms=end_ms, quantity=D("1.0"))
    high_fee_cfg = SimulationConfig(
        start_ms=start_ms,
        end_ms=end_ms,
        quantity=D("1.0"),
        costs=CostModel(taker_fee=D("0.0010")),
    )
    risk_sized_cfg = SimulationConfig(
        start_ms=start_ms,
        end_ms=end_ms,
        sizing_mode=FIXED_INITIAL_RISK,
        target_risk_usdt=D("100"),
    )
    next_open_cfg = SimulationConfig(
        start_ms=start_ms,
        end_ms=end_ms,
        quantity=D("1.0"),
        execution_mode=NEXT_BAR_OPEN,
    )

    btc_res = Simulator(base_cfg).run([btc_tape], ZeroRReferenceStrategy)
    eth_res = Simulator(base_cfg).run([eth_tape], ZeroRReferenceStrategy)
    fee_res = Simulator(high_fee_cfg).run([btc_tape], ZeroRReferenceStrategy)
    risk_res = Simulator(risk_sized_cfg).run([btc_tape], ZeroRReferenceStrategy)
    open_res = Simulator(next_open_cfg).run([btc_tape], ZeroRReferenceStrategy)

    # 1. BTCUSDT anchor vs ETHUSDT candidate -> INCOMPATIBLE_COMPARISON (and raises in strict mode).
    comp_sym = compare_against_anchor(
        anchor_id="B2_BTC", anchor_item=btc_res, candidate_id="CAND_ETH", candidate_item=eth_res
    )
    assert comp_sym["compatibility"]["compatible"] is False
    assert "SYMBOL_UNIVERSE_MISMATCH" in comp_sym["compatibility"]["mismatch_reasons"]
    assert "INPUT_COVERAGE_MISMATCH" in comp_sym["compatibility"]["mismatch_reasons"]
    assert comp_sym["censoring_and_status"]["comparison_status"] == INCOMPATIBLE_COMPARISON
    assert comp_sym["full_calendar_portfolio_contribution"]["valid_for_comparison"] is False
    with pytest.raises(ResearchError, match=INCOMPATIBLE_COMPARISON):
        compare_against_anchor(
            anchor_id="B2_BTC",
            anchor_item=btc_res,
            candidate_id="CAND_ETH",
            candidate_item=eth_res,
            strict_compatibility=True,
        )

    # 2. Differing fee schedule, risk normalization, execution scenario, and manifest identity.
    comp_fee = check_comparison_compatibility(btc_res, fee_res)
    assert not comp_fee["compatible"] and "COST_POLICY_MISMATCH" in comp_fee["mismatch_reasons"]
    comp_risk = check_comparison_compatibility(btc_res, risk_res)
    assert not comp_risk["compatible"] and "RISK_NORMALIZATION_MISMATCH" in comp_risk["mismatch_reasons"]
    comp_exec = check_comparison_compatibility(btc_res, open_res)
    assert not comp_exec["compatible"] and "EXECUTION_SCENARIO_MISMATCH" in comp_exec["mismatch_reasons"]
    comp_manifest = check_comparison_compatibility(
        btc_res, btc_res, anchor_manifest_hash="a" * 64, candidate_manifest_hash="b" * 64
    )
    assert not comp_manifest["compatible"] and "DATASET_MANIFEST_MISMATCH" in comp_manifest["mismatch_reasons"]

    # 3. Equal-weight daily-return combination explicitly labeled as non-joint replay.
    comp_ok = compare_against_anchor(
        anchor_id="B2", anchor_item=btc_res, candidate_id="ZERO_R", candidate_item=btc_res
    )
    assert comp_ok["compatibility"]["compatible"] is True
    assert (
        comp_ok["full_calendar_portfolio_contribution"]["combination_methodology"]
        == COMBINATION_METHODOLOGY_LABEL
        == "DIAGNOSTIC_EQUAL_WEIGHT_NOT_JOINT_PORTFOLIO_REPLAY"
    )

    # 4. Distinguish VERIFIED_NO_ENTRY vs UNAVAILABLE_OR_CENSORED_EVIDENCE.
    verified_flat = summarize_strategy_performance("VERIFIED_FLAT", btc_res)
    assert verified_flat["trade_count"] == 0
    assert verified_flat["evidence_state"] == EVIDENCE_VERIFIED_NO_ENTRY

    late_dec = end_ms - 2 * HOUR
    late_intent = TradeIntent(
        EntrySignal("cen-1", "BTCUSDT", late_dec, "LONG", "TREND", "UP", D("95"), D("105"), late_dec + HOUR),
        ExitPlan(D("90"), (Target("TP1", D("110"), D("1.0")),), D("10"), 12 * HOUR),
    )
    censored_res = Simulator(base_cfg, censor_window_entries=True).run(
        [btc_tape],
        lambda: _ScheduledIntentStrategy("CENSORED", {("BTCUSDT", late_dec): late_intent}, {"5m": 1}),
    )
    censored_summary = summarize_strategy_performance("CENSORED", censored_res)
    assert censored_summary["trade_count"] == 0
    assert censored_summary["evidence_state"] == EVIDENCE_UNAVAILABLE_OR_CENSORED


def test_t3_f04_baseline_identity_preserved_and_common_horizon_attribution():
    """T3-F04: Preserve fixed 96h SIMPLE_DONCHIAN_ATR_BASELINE_V1 & isolate entry via common-horizon comparator."""
    start_ms = BASE_MS + 10 * DAY
    end_ms = BASE_MS + 14 * DAY
    breakout_4h_close = start_ms + 4 * HOUR

    def price_fn(close_ms: int):
        if close_ms <= breakout_4h_close - FRAMES["5m"]:
            return (D("100.0"), D("100.8"), D("99.2"), D("100.0"))
        if close_ms == breakout_4h_close:
            return (D("100.5"), D("103.5"), D("100.4"), D("103.0"))
        if close_ms < breakout_4h_close + 8 * HOUR:
            return (D("103.0"), D("103.2"), D("102.8"), D("103.0"))
        return (D("103.0"), D("109.0"), D("102.9"), D("108.5"))

    tape = _build_5m_and_4h_tape("BTCUSDT", start_ms=start_ms, end_ms=end_ms, warmup_4h=28, price_fn=price_fn)
    cfg = SimulationConfig(start_ms=start_ms, end_ms=end_ms, quantity=D("1.0"))
    engine = MultiHorizonReplayEngine(cfg)

    # Fixed 96h baseline identity remains intact.
    fixed_baseline = SimpleDonchianAtrBaseline()
    assert fixed_baseline.spec.strategy_id == SIMPLE_DONCHIAN_ATR_BASELINE_ID
    assert fixed_baseline.spec.parameters["locked_parameters"]["max_hold_hours"] == 96

    # Common-horizon comparator uses distinct identity and matched INTRADAY 12h exit policy.
    common_comp_factory = build_common_horizon_donchian_comparator(INTRADAY_STAGED_EXIT_V1)
    common_comp = common_comp_factory()
    assert isinstance(common_comp, CommonHorizonDonchianComparator)
    assert common_comp.spec.strategy_id.startswith(DONCHIAN_ATR_COMMON_HORIZON_PREFIX)
    assert common_comp.spec.strategy_id != SIMPLE_DONCHIAN_ATR_BASELINE_ID
    assert common_comp.spec.parameters["parent_baseline_id"] == SIMPLE_DONCHIAN_ATR_BASELINE_ID
    assert common_comp.spec.parameters["matched_max_hold_hours"] == 12

    fixed_96h_replay = engine.replay(
        [tape],
        SimpleDonchianAtrBaseline,
        horizon_bucket=SWING_MEDIUM,
        allow_synthetic_unpartitioned=True,
    )
    common_12h_replay = engine.replay(
        [tape],
        common_comp_factory,
        horizon_bucket=INTRADAY,
        allow_synthetic_unpartitioned=True,
    )

    # Intraday 12h candidate using the exact same INTRADAY_STAGED_EXIT_V1 policy.
    cand_plan = INTRADAY_STAGED_EXIT_V1.build_exit_plan(
        ref_entry=D("103.00"), hard_stop=D("99.50"), risk_per_base=D("3.80"), sign=1
    )
    cand_intent = TradeIntent(
        EntrySignal(
            "intra-cand-1",
            "BTCUSDT",
            breakout_4h_close,
            "LONG",
            "TREND_INTRADAY",
            "UP",
            D("100.0"),
            D("106.0"),
            breakout_4h_close + 4 * HOUR,
        ),
        cand_plan,
    )
    intra_cand_replay = engine.replay(
        [tape],
        lambda: _ScheduledIntentStrategy(
            "INTRADAY_CAND", {("BTCUSDT", breakout_4h_close): cand_intent}, {"15m": 20, "5m": 1}
        ),
        horizon_bucket=INTRADAY,
        allow_synthetic_unpartitioned=True,
    )

    report = build_b2_attribution_report(
        b2_result=intra_cand_replay,
        simple_baseline_result=fixed_96h_replay,
        candidates={"INTRADAY_CAND": intra_cand_replay},
        common_horizon_comparators={"INTRADAY_CAND": common_12h_replay},
        min_trades_for_conclusion=1,
    )

    # Comparing 12h candidate against fixed 96h Donchian baseline explicitly discloses horizon confounding.
    vs_fixed = report["comparisons_vs_simple_baseline"]["INTRADAY_CAND"]
    assert vs_fixed["horizon_attribution"]["horizon_matched"] is False
    assert (
        vs_fixed["horizon_attribution"]["horizon_confounding_status"]
        == "HORIZON_CONFOUNDED_ENTRY_AND_EXIT_MIXED"
    )

    # The unsigned 12h comparison has a common horizon with unverified exit equivalence.
    entry_iso = report["common_horizon_entry_attribution"]["INTRADAY_CAND"]
    assert entry_iso["comparator_id"].startswith(DONCHIAN_ATR_COMMON_HORIZON_PREFIX)
    iso_ha = entry_iso["comparison"]["horizon_attribution"]
    assert iso_ha["horizon_matched"] is True
    assert iso_ha["exit_structure_matched"] is None
    assert iso_ha["horizon_confounding_status"] == "COMMON_HORIZON_EXIT_EQUIVALENCE_UNVERIFIED"

    md = render_attribution_markdown(report)
    assert "Common-Horizon Entry-Mechanism Attribution" in md
    assert "COMMON_HORIZON_EXIT_EQUIVALENCE_UNVERIFIED" in md


