"""G2 regressions using synthetic accounts and loopback gateways."""

from dataclasses import replace

from quant_research.strategy_lab.regime_router import RegimeRouter
from quant_research.strategy_lab.strategy_catalog import DEFAULT_STRATEGY_CATALOG
from test_w2c_multi_strategy_shadow import _trend_inputs

from quant_core.market_context.contracts import SYMBOL_BASE_ASSET
from quant_transport.routes import DAILY_USE_SYMBOLS


def test_shadow_trend_supports_the_two_additional_radar_symbols():
    for symbol in DAILY_USE_SYMBOLS[3:]:
        original = _trend_inputs()
        shadow = replace(
            original, symbol=symbol,
            bars={frame: tuple(replace(bar, symbol=symbol) for bar in rows) for frame, rows in original.bars.items()},
            oi=tuple(replace(row, symbol=symbol, base_asset=SYMBOL_BASE_ASSET[symbol]) for row in original.oi),
            funding=tuple(replace(row, symbol=symbol) for row in original.funding),
        )
        route = RegimeRouter().route(shadow)
        assert route.strategy_id == "TREND_PULLBACK_SHADOW_V1"
        strategy = DEFAULT_STRATEGY_CATALOG.get(route.strategy_id, "1").instantiate()
        assert symbol in strategy.spec.data_requirements.symbols
        assert strategy.evaluate_cycle(shadow).market_status == "WATCH"
