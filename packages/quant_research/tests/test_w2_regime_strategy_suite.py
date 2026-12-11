"""Causal regime routing and Trend Pullback research contracts."""

from dataclasses import replace
from decimal import Decimal

import pytest
from quant_research.strategy_lab.factor_registry import (
    FACTOR_REGISTRY_V1,
    TREND_PULLBACK,
    UNKNOWN_REGIME,
)
from quant_research.strategy_lab.regime_router import (
    CONFIRMATION_BARS,
    NO_ELIGIBLE_STRATEGY,
    REGIME_STRATEGY_MATRIX,
    SQUEEZE_OI_SHADOW_V1,
    SWEEP_RECLAIM_SHADOW_V1,
    TRANSITION,
    TREND_PULLBACK_SHADOW_V1,
    RegimeRouter,
)
from test_w2c_multi_strategy_shadow import (
    HOUR,
    LOCAL,
    STEP,
    TICK,
    _bar,
    _inputs,
    _strategy,
    _trend_inputs,
)

from quant_core.strategy_contracts import FRAME_WIDTH_MS, StrategyContractError


@pytest.mark.parametrize(("scenario", "daily", "local", "strategy_id"), (
    ("up", "TREND_UP", "TREND_UP", TREND_PULLBACK_SHADOW_V1),
    ("down", "TREND_DOWN", "TREND_DOWN", TREND_PULLBACK_SHADOW_V1),
    ("range", "RANGE", "RANGE", SWEEP_RECLAIM_SHADOW_V1),
    ("local_range", "TREND_UP", "RANGE", SWEEP_RECLAIM_SHADOW_V1),
    ("daily_range", "RANGE", "TREND_UP", SWEEP_RECLAIM_SHADOW_V1),
    ("compression", "RANGE", "COMPRESSION", SQUEEZE_OI_SHADOW_V1),
    ("conflict", "TREND_UP", "TREND_DOWN", NO_ELIGIBLE_STRATEGY),
    ("shock", "RANGE", UNKNOWN_REGIME, NO_ELIGIBLE_STRATEGY),
))
def test_regime_strategy_matrix(scenario, daily, local, strategy_id):
    trend = _trend_inputs()
    short = _trend_inputs(short=True)
    flat = _inputs()
    inputs = {
        "up": trend,
        "down": short,
        "range": flat,
        "local_range": replace(trend, bars={**trend.bars, "4h": flat.bars["4h"]}),
        "daily_range": replace(trend, bars={**trend.bars, "1d": flat.bars["1d"]}),
        "compression": _inputs(squeeze=True),
        "conflict": replace(trend, bars={**trend.bars, "4h": short.bars["4h"]}),
        "shock": replace(flat, bars={**flat.bars, "4h": (
            *flat.bars["4h"][:-1], _bar("4h", TICK, high="110"),
        )}),
    }[scenario]
    route = RegimeRouter().route(inputs)
    assert (route.daily, route.local, route.strategy_id) == (daily, local, strategy_id)
    assert REGIME_STRATEGY_MATRIX.get((daily, local), NO_ELIGIBLE_STRATEGY) == strategy_id
    if scenario == "conflict":
        assert route.reason == TRANSITION


def test_hysteresis_blocks_provisional_conflict_and_requires_reconfirmation_after_shock():
    assert CONFIRMATION_BARS >= 2
    daily = _trend_inputs(short=True)
    local = _inputs().bars["4h"]
    bars = {**daily.bars, "4h": (*local[:-1], _bar("4h", TICK, high="103", price="102.5"))}
    conflict = replace(daily, bars=bars)
    route = RegimeRouter().route(conflict)
    assert (route.local, route.strategy_id, route.reason) == ("RANGE", NO_ELIGIBLE_STRATEGY, TRANSITION)
    assert RegimeRouter().route(replace(conflict, cycle_ms=TICK + STEP)).strategy_id == NO_ELIGIBLE_STRATEGY

    shock = (*local[:-1], _bar("4h", TICK, high="110"))
    for count in range(3):
        end = TICK + count * LOCAL
        inputs = _inputs(tick=end)
        tail = tuple(_bar("4h", close) for close in range(TICK + LOCAL, end + 1, LOCAL))
        routed = RegimeRouter().route(replace(inputs, bars={**inputs.bars, "4h": (*shock[count:], *tail)}))
        assert routed.strategy_id == (SWEEP_RECLAIM_SHADOW_V1 if count == 2 else NO_ELIGIBLE_STRATEGY)


@pytest.mark.parametrize("short", (False, True))
@pytest.mark.parametrize("tick", (TICK, TICK + FRAME_WIDTH_MS["15m"]))
def test_trend_pullback_structural_trigger_and_signed_funding(short, tick):
    inputs = _trend_inputs(short=short, tick=tick)
    strategy = _strategy(TREND_PULLBACK_SHADOW_V1)
    output = strategy.evaluate_cycle(inputs)
    assert output.market_status == "WATCH"
    assert output.plan is output.episode is None
    signal = output.diagnostics["shadow_signal"]
    assert signal["trigger_close_ms"] == tick
    assert signal["direction"] == ("SHORT" if short else "LONG")
    prices = tuple(signal[key] for key in ("invalidation_price", "reference_price", "target_reference_price"))
    assert tuple(sorted(prices, reverse=short)) == prices

    point, = inputs.funding
    sign = -1 if short else 1
    crowded = replace(point, rate=sign * Decimal("0.0005"))
    reject = strategy.evaluate_cycle(replace(inputs, funding=(crowded,)))
    assert (reject.market_status, reject.reasons) == ("NO_SETUP", ("TREND_FUNDING_CROWDED",))
    assert strategy.evaluate_cycle(replace(inputs, funding=(replace(crowded, rate=-crowded.rate),))) == output


def test_trend_pullback_fails_closed_for_missing_or_noncausal_funding():
    inputs = _trend_inputs()
    point, = inputs.funding
    strategy = _strategy(TREND_PULLBACK_SHADOW_V1)
    for bad in (
        (), (point, point), (replace(point, symbol="ETHUSDT"),),
        (replace(point, event_ms=TICK - 8 * HOUR - 1),),
        (replace(point, event_ms=TICK + 1, available_ms=TICK + 1, receipt_ms=TICK + 1),),
        (replace(point, available_ms=TICK + 1),), (replace(point, receipt_ms=TICK + 1),),
    ):
        reject = strategy.evaluate_cycle(replace(inputs, funding=bad))
        assert (reject.market_status, reject.reasons) == ("NO_SETUP", ("TREND_FUNDING_UNAVAILABLE",))


@pytest.mark.parametrize("issue", ("forming", "future_close", "future_availability"))
def test_trend_pullback_rejects_invalid_trigger_bar(issue):
    inputs = _trend_inputs()
    prior, trigger = inputs.bars["15m"]
    bad = {
        "forming": replace(trigger, finalized=False),
        "future_close": _bar("15m", TICK + FRAME_WIDTH_MS["15m"]),
        "future_availability": replace(trigger, available_ms=TICK + 1),
    }[issue]
    changed = replace(inputs, bars={**inputs.bars, "15m": (prior, bad)})
    with pytest.raises(StrategyContractError, match="FACTOR_BAR_NOT_FINAL_OR_VISIBLE"):
        FACTOR_REGISTRY_V1.evaluate(TREND_PULLBACK, changed)
    assert _strategy(TREND_PULLBACK_SHADOW_V1).evaluate_cycle(changed).market_status == "NO_SETUP"


def test_trend_pullback_uses_prior_hour_and_requires_reward_after_costs():
    inputs = _trend_inputs()
    strategy = _strategy(TREND_PULLBACK_SHADOW_V1)
    hourly = inputs.bars["1h"]
    simultaneous = (*hourly[:-1], replace(hourly[-1], high=Decimal(200)))
    assert strategy.evaluate_cycle(replace(inputs, bars={**inputs.bars, "1h": simultaneous})) == (
        strategy.evaluate_cycle(inputs)
    )
    published_ms = TICK + 100
    published = {
        frame: tuple(replace(bar, available_ms=published_ms) for bar in rows)
        for frame, rows in inputs.bars.items()
    }
    assert strategy.evaluate_cycle(replace(inputs, bars=published, cycle_ms=published_ms)) == (
        strategy.evaluate_cycle(inputs)
    )
    assert strategy.evaluate_cycle(replace(inputs, bars=published)).market_status == "NO_SETUP"
    # Gross reward / risk is about 1.64, but costs reduce it below the 1.50 floor.
    too_close = tuple(replace(bar, high=Decimal("102.4")) if bar.high == 104 else bar for bar in hourly)
    reject = strategy.evaluate_cycle(replace(inputs, bars={**inputs.bars, "1h": too_close}))
    assert (reject.market_status, reject.reasons) == ("NO_SETUP", ("TREND_NET_REWARD_RISK_BELOW_MINIMUM",))


def test_compression_route_abstains_without_causally_visible_oi():
    inputs = _inputs(squeeze=True)
    strategy = _strategy(SQUEEZE_OI_SHADOW_V1)
    late = (*inputs.oi[:-1], replace(inputs.oi[-1], available_ms=TICK + 1))
    for bad in ((), late):
        assert strategy.evaluate_cycle(replace(inputs, oi=bad)).market_status == "NO_SETUP"
