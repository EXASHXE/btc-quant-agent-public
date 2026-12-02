"""Frozen, parameter-locked Donchian Breakout + ATR Stop research baseline and 0R reference."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType

from ._common import (
    DAY,
    FRAMES,
    FUNDING_WIDTH,
    HOUR,
    ZERO,
    D,
    ResearchError,
    digest,
    exact,
    timestamp,
)
from .baseline_b2 import DEFAULT_INSTRUMENT, InstrumentModel
from .causal import atr_series, round_grid
from .costs import BPS, CostModel
from .interfaces import (
    Decision,
    EntrySignal,
    ExitPlan,
    StrategySpec,
    Target,
    TradeIntent,
    TrailingRule,
)
from .records import MarketSlice, validate_symbol

SIMPLE_DONCHIAN_ATR_BASELINE_ID = "SIMPLE_DONCHIAN_ATR_BASELINE_V1"
DONCHIAN_ATR_COMMON_HORIZON_PREFIX = "SIMPLE_DONCHIAN_ATR_COMMON_HORIZON_V1"
ZERO_R_REFERENCE_ID = "ZERO_R_NO_POSITION_REFERENCE_V1"
SIMPLE_BASELINE_VERSION = "1"
SIMPLE_BASELINE_SCHEMA = "QUANT_RESEARCH_SIMPLE_BASELINE_V1"

# Predeclared, parameter-locked constants (zero optimization or grid search).
LOCKED_SIGNAL_FRAME = "4h"
LOCKED_DONCHIAN_LOOKBACK = 20
LOCKED_ATR_PERIOD = 14
LOCKED_STOP_ATR_MULTIPLIER = D("2.0")
LOCKED_TP1_R_MULTIPLE = D("2.0")
LOCKED_TP1_FRACTION = D("0.50")
LOCKED_TP2_R_MULTIPLE = D("3.5")
LOCKED_TP2_FRACTION = D("0.30")
LOCKED_RUNNER_FRACTION = D("0.20")
LOCKED_TRAIL_ATR_MULTIPLIER = D("2.5")
LOCKED_MAX_HOLD_HOURS = 96
LOCKED_HORIZON_BUCKET = "SWING_MEDIUM"
LOCKED_ENTRY_EXPIRY_HOURS = 4
LOCKED_ENTRY_BAND_BPS = D(50)
LOCKED_FUNDING_FLOOR_RATE = D("0.00010")
LOCKED_EXIT_POLICY_ID = "DONCHIAN_ATR_STAGED_TRAIL_V1"
LOCKED_WARMUP_BARS = MappingProxyType({"4h": 24, "5m": 1, "funding": 3})

DEFAULT_SIMPLE_BASELINE_COSTS = CostModel(
    maker_fee=D("0.0002"),
    taker_fee=D("0.0005"),
    entry_slippage_bps=D(2),
    exit_slippage_bps=D(2),
    entry_liquidity="TAKER",
    target_liquidity="MAKER",
    exit_liquidity="TAKER",
)


@dataclass(frozen=True, slots=True)
class LockedDonchianAtrParameters:
    """Immutable predeclared baseline specification; no parameter search surface."""

    strategy_id: str = SIMPLE_DONCHIAN_ATR_BASELINE_ID
    version: str = SIMPLE_BASELINE_VERSION
    signal_frame: str = LOCKED_SIGNAL_FRAME
    donchian_lookback: int = LOCKED_DONCHIAN_LOOKBACK
    atr_period: int = LOCKED_ATR_PERIOD
    stop_atr_multiplier: Decimal = LOCKED_STOP_ATR_MULTIPLIER
    tp1_r_multiple: Decimal = LOCKED_TP1_R_MULTIPLE
    tp1_fraction: Decimal = LOCKED_TP1_FRACTION
    tp2_r_multiple: Decimal = LOCKED_TP2_R_MULTIPLE
    tp2_fraction: Decimal = LOCKED_TP2_FRACTION
    runner_fraction: Decimal = LOCKED_RUNNER_FRACTION
    trail_atr_multiplier: Decimal = LOCKED_TRAIL_ATR_MULTIPLIER
    max_hold_hours: int = LOCKED_MAX_HOLD_HOURS
    horizon_bucket: str = LOCKED_HORIZON_BUCKET
    entry_expiry_hours: int = LOCKED_ENTRY_EXPIRY_HOURS
    entry_band_bps: Decimal = LOCKED_ENTRY_BAND_BPS
    funding_floor_rate: Decimal = LOCKED_FUNDING_FLOOR_RATE
    exit_policy: str = LOCKED_EXIT_POLICY_ID
    parameter_locked: bool = True
    optimization_allowed: bool = False


LOCKED_DONCHIAN_ATR_PARAMETERS = LockedDonchianAtrParameters()


def _validate_contiguous_frame(market: MarketSlice, frame: str, count: int) -> str | None:
    rows = market.bars.get(frame, ())
    if len(rows) < count:
        return f"FEATURE_WARMUP:{frame}"
    width = FRAMES[frame]
    expected_end = market.decision_ms // width * width
    window = rows[-count:]
    if window[-1].close_ms != expected_end or any(
        row.close_ms != expected_end - idx * width for idx, row in enumerate(reversed(window))
    ):
        return f"DATA_GAP:{frame}"
    return None


def _validate_funding_history(market: MarketSlice, min_rows: int = 3) -> str | None:
    rows = market.funding
    if len(rows) < min_rows:
        return "MISSING_FUNDING_HISTORY"
    recent = rows[-min_rows:]
    if market.decision_ms - recent[-1].funding_time_ms > FUNDING_WIDTH:
        return "STALE_FUNDING_HISTORY"
    return None


@exact
def _conservative_unit_risk(
    *,
    ref_entry: Decimal,
    hard_stop: Decimal,
    sign: int,
    costs: CostModel,
    funding_rates: tuple[Decimal, ...],
    max_hold_hours: int,
) -> Decimal:
    """Compute conservative per-unit risk including slippage, fees, and multi-8h funding stress."""
    entry_slip_mult = D(1) + sign * costs.entry_slippage_bps / BPS
    exit_slip_mult = D(1) - sign * costs.exit_slippage_bps / BPS
    entry_est = ref_entry * entry_slip_mult
    stop_est = hard_stop * exit_slip_mult
    fee_est = (
        entry_est * costs.fee_rate(costs.entry_liquidity)
        + stop_est * costs.fee_rate(costs.exit_liquidity)
    )
    settlements = max_hold_hours // 8
    latest_rate = funding_rates[-1]
    mean_rate = sum(funding_rates, ZERO) / D(len(funding_rates))
    adverse_rate = max(sign * latest_rate, sign * mean_rate, LOCKED_FUNDING_FLOOR_RATE)
    funding_stress = ref_entry * adverse_rate * D(settlements)
    return sign * (entry_est - stop_est) + fee_est + funding_stress


class SimpleDonchianAtrBaseline:
    """Frozen, parameter-locked Donchian(20) Breakout + 2x ATR Stop baseline on closed 4h bars."""

    def __init__(
        self,
        *,
        instrument: InstrumentModel = DEFAULT_INSTRUMENT,
        cost_model: CostModel = DEFAULT_SIMPLE_BASELINE_COSTS,
    ):
        if not isinstance(instrument, InstrumentModel):
            raise ResearchError("Expected an InstrumentModel")
        if not isinstance(cost_model, CostModel):
            raise ResearchError("Expected a CostModel")
        self.instrument = instrument
        self.cost_model = cost_model
        self.locked = LOCKED_DONCHIAN_ATR_PARAMETERS
        self.spec = StrategySpec(
            strategy_id=SIMPLE_DONCHIAN_ATR_BASELINE_ID,
            version=SIMPLE_BASELINE_VERSION,
            regime="DONCHIAN_4H_BREAKOUT_REGIME_V1",
            factors=("DONCHIAN_20_CHANNEL_V1", "WILDER_ATR_14_4H_V1"),
            entry="DONCHIAN_4H_CLOSE_BREAKOUT_ENTRY_V1",
            exit=LOCKED_EXIT_POLICY_ID,
            parameters={
                "schema_version": SIMPLE_BASELINE_SCHEMA,
                "locked_parameters": self.locked,
                "cost_model": self.cost_model,
                "instrument": self.instrument,
                "warmup_bars": dict(LOCKED_WARMUP_BARS),
            },
            warmup_bars=dict(LOCKED_WARMUP_BARS),
        )

    def reset(self, symbol: str) -> None:
        """Stateless baseline; reset is an explicit no-op."""
        validate_symbol(symbol)

    def accepts_decision_time(self, decision_ms: int) -> bool:
        return timestamp(decision_ms) % FRAMES[LOCKED_SIGNAL_FRAME] == 0

    @exact
    def evaluate(self, market: MarketSlice) -> tuple[Decision, ...]:
        now = market.decision_ms
        if not self.accepts_decision_time(now):
            return ()

        def rejected(reason: str) -> tuple[Decision, ...]:
            return (Decision(market.symbol, now, "FILTER_REJECTED", (reason,)),)

        if issue := _validate_contiguous_frame(
            market, LOCKED_SIGNAL_FRAME, LOCKED_WARMUP_BARS[LOCKED_SIGNAL_FRAME]
        ):
            return rejected(issue)
        if issue := _validate_funding_history(market, LOCKED_WARMUP_BARS["funding"]):
            return rejected(issue)

        bars = market.bars[LOCKED_SIGNAL_FRAME]
        current = bars[-1]
        prior = bars[-(LOCKED_DONCHIAN_LOOKBACK + 1) : -1]
        channel_high = max(bar.high for bar in prior)
        channel_low = min(bar.low for bar in prior)

        if current.close > channel_high:
            direction, sign, regime = "LONG", 1, "BREAKOUT_UP"
        elif current.close < channel_low:
            direction, sign, regime = "SHORT", -1, "BREAKOUT_DOWN"
        else:
            return (Decision(market.symbol, now, "NO_BREAKOUT", ("INSIDE_DONCHIAN_CHANNEL",)),)

        atr_values = atr_series(bars[-LOCKED_WARMUP_BARS[LOCKED_SIGNAL_FRAME] :], LOCKED_ATR_PERIOD)
        atr = atr_values[-1]
        if atr <= 0:
            return rejected("NON_POSITIVE_ATR")

        tick = self.instrument.tick
        ref_entry = current.close
        raw_stop = ref_entry - sign * LOCKED_STOP_ATR_MULTIPLIER * atr
        hard_stop = round_grid(raw_stop, tick, up=(sign < 0))
        if hard_stop <= 0 or sign * (ref_entry - hard_stop) <= 0:
            return rejected("INVALID_STOP_GEOMETRY")

        recent_funding = tuple(row.rate for row in market.funding[-LOCKED_WARMUP_BARS["funding"] :])
        risk_per_base = _conservative_unit_risk(
            ref_entry=ref_entry,
            hard_stop=hard_stop,
            sign=sign,
            costs=self.cost_model,
            funding_rates=recent_funding,
            max_hold_hours=LOCKED_MAX_HOLD_HOURS,
        )
        if risk_per_base <= 0:
            return rejected("NON_POSITIVE_RISK_PER_BASE")

        nominal_risk = sign * (ref_entry - hard_stop)
        tp1_price = round_grid(
            ref_entry + sign * LOCKED_TP1_R_MULTIPLE * nominal_risk, tick, up=(sign < 0)
        )
        tp2_price = round_grid(
            ref_entry + sign * LOCKED_TP2_R_MULTIPLE * nominal_risk, tick, up=(sign < 0)
        )
        if tp1_price <= 0 or tp2_price <= 0 or sign * (tp2_price - tp1_price) <= 0:
            return rejected("INVALID_TARGET_GEOMETRY")

        entry_low = round_grid(ref_entry * (D(1) - LOCKED_ENTRY_BAND_BPS / BPS), tick, up=False)
        entry_high = round_grid(ref_entry * (D(1) + LOCKED_ENTRY_BAND_BPS / BPS), tick, up=True)
        if entry_low <= 0:
            return rejected("INVALID_ENTRY_BAND")

        signal_id = digest(
            [
                SIMPLE_DONCHIAN_ATR_BASELINE_ID,
                market.symbol,
                direction,
                now,
                format(channel_high, "f"),
                format(channel_low, "f"),
            ]
        )
        entry = EntrySignal(
            signal_id=signal_id,
            symbol=market.symbol,
            decision_ms=now,
            direction=direction,
            family="TREND_DONCHIAN_BREAKOUT",
            regime=regime,
            entry_low=entry_low,
            entry_high=entry_high,
            expires_ms=now + LOCKED_ENTRY_EXPIRY_HOURS * HOUR,
        )
        trailing = TrailingRule(
            activate_after_target="TP1",
            breakeven_on_activate=True,
            trail_frame=LOCKED_SIGNAL_FRAME,
            atr_period=LOCKED_ATR_PERIOD,
            atr_multiplier=LOCKED_TRAIL_ATR_MULTIPLIER,
            include_confirmed_pivot=False,
            pivot_buffer_atr=ZERO,
            tick=tick,
        )
        exit_plan = ExitPlan(
            hard_stop=hard_stop,
            targets=(
                Target("TP1", tp1_price, LOCKED_TP1_FRACTION),
                Target("TP2", tp2_price, LOCKED_TP2_FRACTION),
            ),
            risk_per_base=risk_per_base,
            max_hold_ms=LOCKED_MAX_HOLD_HOURS * HOUR,
            trailing=trailing,
        )
        intent = TradeIntent(entry, exit_plan, entry_invalidation_price=hard_stop)
        return (
            Decision(
                symbol=market.symbol,
                decision_ms=now,
                code="EXECUTABLE",
                reasons=("DONCHIAN_4H_BREAKOUT_LOCKED_V1",),
                episode_id=signal_id,
                intent=intent,
            ),
        )


class CommonHorizonDonchianComparator:
    """Common-horizon / common-exit comparator isolating Donchian(20)+ATR(14) entry from exit horizon.

    Preserves the locked 96h ``SIMPLE_DONCHIAN_ATR_BASELINE_V1`` as its own separate identity while
    applying an explicitly supplied versioned ``StagedExitPolicy`` (e.g., INTRADAY 12h, SWING_SHORT
    48h, or SWING_MEDIUM 120h) so entry-mechanism complexity can be isolated from exit/horizon diffs.
    """

    def __init__(
        self,
        exit_policy,
        *,
        instrument: InstrumentModel = DEFAULT_INSTRUMENT,
        cost_model: CostModel = DEFAULT_SIMPLE_BASELINE_COSTS,
    ):
        required_attrs = (
            "policy_id",
            "version",
            "horizon_bucket",
            "max_hold_hours",
            "policy_hash",
            "build_exit_plan",
            "trail_frame",
            "trail_atr_period",
            "trailing_activate_after",
        )
        if not all(hasattr(exit_policy, attr) for attr in required_attrs):
            raise ResearchError("Expected a versioned StagedExitPolicy for common-horizon comparator")
        if not isinstance(instrument, InstrumentModel):
            raise ResearchError("Expected an InstrumentModel")
        if not isinstance(cost_model, CostModel):
            raise ResearchError("Expected a CostModel")

        self.exit_policy = exit_policy
        self.instrument = instrument
        self.cost_model = cost_model
        warmup = dict(LOCKED_WARMUP_BARS)
        if exit_policy.trailing_activate_after is not None:
            trail_frame = exit_policy.trail_frame
            warmup[trail_frame] = max(
                warmup.get(trail_frame, 0),
                exit_policy.trail_atr_period + 2,
            )
        strategy_id = (
            f"{DONCHIAN_ATR_COMMON_HORIZON_PREFIX}_"
            f"{exit_policy.horizon_bucket}_{exit_policy.max_hold_hours}H_"
            f"{exit_policy.policy_id}"
        )
        if strategy_id == SIMPLE_DONCHIAN_ATR_BASELINE_ID:
            raise ResearchError("Common-horizon comparator must keep a distinct strategy_id")
        self.spec = StrategySpec(
            strategy_id=strategy_id,
            version=SIMPLE_BASELINE_VERSION,
            regime="DONCHIAN_4H_BREAKOUT_REGIME_V1",
            factors=("DONCHIAN_20_CHANNEL_V1", "WILDER_ATR_14_4H_V1"),
            entry="DONCHIAN_4H_CLOSE_BREAKOUT_ENTRY_V1",
            exit=f"{exit_policy.policy_id}@v{exit_policy.version}",
            parameters={
                "schema_version": SIMPLE_BASELINE_SCHEMA,
                "comparator_role": "COMMON_HORIZON_ENTRY_ISOLATION_COMPARATOR",
                "parent_baseline_id": SIMPLE_DONCHIAN_ATR_BASELINE_ID,
                "entry_signal_frame": LOCKED_SIGNAL_FRAME,
                "donchian_lookback": LOCKED_DONCHIAN_LOOKBACK,
                "atr_period": LOCKED_ATR_PERIOD,
                "stop_atr_multiplier": LOCKED_STOP_ATR_MULTIPLIER,
                "parameter_locked_entry": True,
                "optimization_allowed": False,
                "matched_horizon_bucket": exit_policy.horizon_bucket,
                "matched_max_hold_hours": exit_policy.max_hold_hours,
                "matched_exit_policy_id": exit_policy.policy_id,
                "matched_exit_policy_hash": exit_policy.policy_hash,
                "cost_model": self.cost_model,
                "instrument": self.instrument,
                "warmup_bars": warmup,
            },
            warmup_bars=warmup,
        )

    def reset(self, symbol: str) -> None:
        validate_symbol(symbol)

    def accepts_decision_time(self, decision_ms: int) -> bool:
        return timestamp(decision_ms) % FRAMES[LOCKED_SIGNAL_FRAME] == 0

    @exact
    def evaluate(self, market: MarketSlice) -> tuple[Decision, ...]:
        now = market.decision_ms
        if not self.accepts_decision_time(now):
            return ()

        def rejected(reason: str) -> tuple[Decision, ...]:
            return (Decision(market.symbol, now, "FILTER_REJECTED", (reason,)),)

        if issue := _validate_contiguous_frame(
            market, LOCKED_SIGNAL_FRAME, LOCKED_WARMUP_BARS[LOCKED_SIGNAL_FRAME]
        ):
            return rejected(issue)
        if issue := _validate_funding_history(market, LOCKED_WARMUP_BARS["funding"]):
            return rejected(issue)

        bars = market.bars[LOCKED_SIGNAL_FRAME]
        current = bars[-1]
        prior = bars[-(LOCKED_DONCHIAN_LOOKBACK + 1) : -1]
        channel_high = max(bar.high for bar in prior)
        channel_low = min(bar.low for bar in prior)

        if current.close > channel_high:
            direction, sign, regime = "LONG", 1, "BREAKOUT_UP"
        elif current.close < channel_low:
            direction, sign, regime = "SHORT", -1, "BREAKOUT_DOWN"
        else:
            return (Decision(market.symbol, now, "NO_BREAKOUT", ("INSIDE_DONCHIAN_CHANNEL",)),)

        atr_values = atr_series(bars[-LOCKED_WARMUP_BARS[LOCKED_SIGNAL_FRAME] :], LOCKED_ATR_PERIOD)
        atr = atr_values[-1]
        if atr <= 0:
            return rejected("NON_POSITIVE_ATR")

        tick = self.instrument.tick
        ref_entry = current.close
        raw_stop = ref_entry - sign * LOCKED_STOP_ATR_MULTIPLIER * atr
        hard_stop = round_grid(raw_stop, tick, up=(sign < 0))
        if hard_stop <= 0 or sign * (ref_entry - hard_stop) <= 0:
            return rejected("INVALID_STOP_GEOMETRY")

        recent_funding = tuple(row.rate for row in market.funding[-LOCKED_WARMUP_BARS["funding"] :])
        risk_per_base = _conservative_unit_risk(
            ref_entry=ref_entry,
            hard_stop=hard_stop,
            sign=sign,
            costs=self.cost_model,
            funding_rates=recent_funding,
            max_hold_hours=self.exit_policy.max_hold_hours,
        )
        if risk_per_base <= 0:
            return rejected("NON_POSITIVE_RISK_PER_BASE")

        entry_low = round_grid(ref_entry * (D(1) - LOCKED_ENTRY_BAND_BPS / BPS), tick, up=False)
        entry_high = round_grid(ref_entry * (D(1) + LOCKED_ENTRY_BAND_BPS / BPS), tick, up=True)
        if entry_low <= 0:
            return rejected("INVALID_ENTRY_BAND")

        exit_plan = self.exit_policy.build_exit_plan(
            ref_entry=ref_entry,
            hard_stop=hard_stop,
            risk_per_base=risk_per_base,
            sign=sign,
            tick=tick,
        )
        signal_id = digest(
            [
                self.spec.strategy_id,
                market.symbol,
                direction,
                now,
                format(channel_high, "f"),
                format(channel_low, "f"),
                self.exit_policy.policy_hash,
            ]
        )
        entry = EntrySignal(
            signal_id=signal_id,
            symbol=market.symbol,
            decision_ms=now,
            direction=direction,
            family="TREND_DONCHIAN_COMMON_HORIZON",
            regime=regime,
            entry_low=entry_low,
            entry_high=entry_high,
            expires_ms=now + LOCKED_ENTRY_EXPIRY_HOURS * HOUR,
        )
        intent = TradeIntent(entry, exit_plan, entry_invalidation_price=hard_stop)
        return (
            Decision(
                symbol=market.symbol,
                decision_ms=now,
                code="EXECUTABLE",
                reasons=("DONCHIAN_4H_COMMON_HORIZON_COMPARATOR_V1",),
                episode_id=signal_id,
                intent=intent,
            ),
        )


def build_common_horizon_donchian_comparator(
    exit_policy,
    *,
    instrument: InstrumentModel = DEFAULT_INSTRUMENT,
    cost_model: CostModel = DEFAULT_SIMPLE_BASELINE_COSTS,
):
    """Return a zero-arg strategy factory for a common-horizon Donchian+ATR comparator."""
    # Validate eagerly so invalid policies fail before replay starts.
    CommonHorizonDonchianComparator(exit_policy, instrument=instrument, cost_model=cost_model)

    def _factory() -> CommonHorizonDonchianComparator:
        return CommonHorizonDonchianComparator(
            exit_policy, instrument=instrument, cost_model=cost_model
        )

    return _factory


class ZeroRReferenceStrategy:
    """Explicit 0R no-position reference strategy for baseline attribution comparisons."""

    def __init__(self):
        self.spec = StrategySpec(
            strategy_id=ZERO_R_REFERENCE_ID,
            version=SIMPLE_BASELINE_VERSION,
            regime="ALWAYS_FLAT_0R_V1",
            factors=("NO_POSITION_0R_FACTOR_V1",),
            entry="NO_ENTRY_0R_V1",
            exit="NO_EXIT_0R_V1",
            parameters={
                "schema_version": SIMPLE_BASELINE_SCHEMA,
                "reference_return_r": ZERO,
                "parameter_locked": True,
                "optimization_allowed": False,
            },
            warmup_bars={"5m": 1},
        )

    def reset(self, symbol: str) -> None:
        validate_symbol(symbol)

    def accepts_decision_time(self, decision_ms: int) -> bool:
        timestamp(decision_ms)
        return False

    def evaluate(self, market: MarketSlice) -> tuple[Decision, ...]:
        return ()


DEFAULT_REFERENCE_EQUITY_USDT = D(10000)


@exact
def zero_r_reference_summary(
    *,
    start_ms: int,
    end_ms: int,
    symbols: tuple[str, ...],
    initial_equity_usdt: Decimal = DEFAULT_REFERENCE_EQUITY_USDT,
) -> dict:
    """Return canonical full-calendar 0R no-position reference summary."""
    timestamp(start_ms)
    timestamp(end_ms)
    if end_ms <= start_ms:
        raise ResearchError("Reference window must be positive")
    ordered_symbols = tuple(sorted(set(symbols)))
    if not ordered_symbols:
        raise ResearchError("At least one symbol is required for 0R reference")
    for sym in ordered_symbols:
        validate_symbol(sym)
    calendar_days = (end_ms - 1) // DAY - start_ms // DAY + 1
    return {
        "strategy_id": ZERO_R_REFERENCE_ID,
        "spec_hash": ZeroRReferenceStrategy().spec.spec_hash,
        "symbols": ordered_symbols,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "calendar_days": calendar_days,
        "executable_signal_count": 0,
        "trade_count": 0,
        "fill_rate": None,
        "gross_expectancy_r": ZERO,
        "net_expectancy_r": ZERO,
        "adverse_funding_net_expectancy_r": ZERO,
        "unconditional_net_expectancy_r": ZERO,
        "cumulative_gross_r": ZERO,
        "cumulative_net_r": ZERO,
        "gross_pnl_usdt": ZERO,
        "net_pnl_usdt": ZERO,
        "total_cost_drag_usdt": ZERO,
        "total_turnover_usdt": ZERO,
        "turnover_multiple_of_equity": ZERO,
        "annualized_turnover_multiple": ZERO,
        "position_active_time_fraction": ZERO,
        "portfolio_any_active_time_fraction": ZERO,
        "notional_time_exposure": ZERO,
        "max_drawdown_r": ZERO,
        "max_drawdown_percent": ZERO,
        "worst_trade_r": ZERO,
        "tail_loss_p05_r": ZERO,
        "cvar_05_r": ZERO,
        "worst_day_r": ZERO,
        "win_rate": None,
        "realized_payoff_ratio": None,
        "realized_payoff_ratio_status": "NO_TRADES",
        "daily_equal_r": [ZERO] * calendar_days,
        "initial_equity_usdt": initial_equity_usdt,
        "reference_status": "ZERO_R_NO_POSITION_BENCHMARK",
    }
