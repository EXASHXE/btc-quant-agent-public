"""Unit tests for Step 4 L3 multi-sleeve hourly MTM portfolio simulator."""

from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

_SRC = Path(__file__).resolve().parents[2] / "packages" / "quant_research" / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from quant_research.step4.lanes.common import HOUR_MS, MAX_HOLD_MS, FundingLedger
from quant_research.step4.lanes.common.l3_simulator import (
    BINANCE_USDM_FILTERS,
    block_bootstrap_tail_ci,
    compute_deflated_sharpe_ratio,
    estimate_effective_trials_meff,
    run_collision_invariance_2x2,
    run_cost_and_funding_stress_suite,
    signals_to_intents,
    simulate_l3_portfolio,
)

BASE_MS = int(dt.datetime(2023, 1, 1, 0, 0, tzinfo=dt.UTC).timestamp() * 1000)


def _make_ohlc(
    opens: list[float],
    closes: list[float] | None = None,
    highs: list[float] | None = None,
    lows: list[float] | None = None,
    *,
    start_ms: int = BASE_MS,
) -> pd.DataFrame:
    n = len(opens)
    open_ms = np.array([start_ms + i * HOUR_MS for i in range(n)], dtype="int64")
    close_ms = open_ms + HOUR_MS
    cls = opens if closes is None else closes
    hi = [max(o, c) for o, c in zip(opens, cls, strict=True)] if highs is None else highs
    lo = [min(o, c) for o, c in zip(opens, cls, strict=True)] if lows is None else lows
    return pd.DataFrame(
        {
            "open_ms": open_ms,
            "close_ms": close_ms,
            "available_ms": close_ms,
            "open": np.array(opens, dtype="float64"),
            "high": np.array(hi, dtype="float64"),
            "low": np.array(lo, dtype="float64"),
            "close": np.array(cls, dtype="float64"),
        }
    )


def test_mtm_reconciliation_funding_and_k1_fill() -> None:
    # Signal at bar 0 close MUST fill at bar 1 open (100.0), never bar 0 open (80.0).
    btc = _make_ohlc(
        opens=[80.0, 100.0, 105.0, 102.0, 110.0, 110.0],
        closes=[90.0, 105.0, 102.0, 110.0, 110.0, 110.0],
    )
    t_settle = BASE_MS + 2 * HOUR_MS
    f_btc = FundingLedger.from_frames(
        pd.DataFrame({"funding_time_ms": [t_settle + 1], "funding_rate": [0.002]}),
        pd.DataFrame({"open_ms": [t_settle - 300_000], "available_ms": [t_settle], "close": [105.0]}),
    )
    intents = pd.DataFrame(
        {
            "sleeve": ["S1"],
            "symbol": ["BTCUSDT"],
            "decision_ms": [BASE_MS + HOUR_MS],
            "exit_decision_ms": [BASE_MS + 4 * HOUR_MS],
            "side": [1],
            "raw_weight": [1.0],
        }
    )
    res = simulate_l3_portfolio(
        {"BTCUSDT": btc},
        intents,
        funding_by_symbol={"BTCUSDT": f_btc},
        account_equity_usdt=500.0,
        cost_bp_per_side=10.0,
        adverse_funding_mult=1.0,
    )
    assert res.metrics["trades"] == 1
    tr = res.trades.iloc[0]
    assert tr["entry_ms"] == BASE_MS + HOUR_MS
    assert tr["entry_price"] == pytest.approx(100.0)
    assert tr["exit_price"] == pytest.approx(110.0)
    # Price +10% on 500 USDT = +50.0; funding = -(105/100)*0.002*500 = -1.05; cost = 2*0.001*500 = -1.0.
    assert tr["price_pnl_usdt"] == pytest.approx(50.0)
    assert tr["funding_usdt"] == pytest.approx(-1.05)
    assert tr["cost_usdt"] == pytest.approx(1.0)
    assert tr["net_pnl_usdt"] == pytest.approx(47.95)
    # Exact MTM reconciliation invariant.
    assert res.hourly_mtm["bar_pnl_usdt"].sum() == pytest.approx(tr["net_pnl_usdt"], abs=1e-9)
    assert res.sleeve_mtm["S1"].sum() == pytest.approx(tr["net_pnl_usdt"], abs=1e-9)

    # 2x adverse-only funding stress doubles ONLY the negative funding payment.
    res_2x = simulate_l3_portfolio(
        {"BTCUSDT": btc},
        intents,
        funding_by_symbol={"BTCUSDT": f_btc},
        account_equity_usdt=500.0,
        cost_bp_per_side=10.0,
        adverse_funding_mult=2.0,
    )
    assert res_2x.trades.iloc[0]["funding_usdt"] == pytest.approx(-2.10)
    assert res_2x.metrics["net_pnl_usdt"] == pytest.approx(46.90)


def test_500_usdt_feasibility_rounding_min_notional_and_margin() -> None:
    # BTC at 95,000 USDT: 0.001 step = 95 USDT < 100 USDT min_notional!
    # A 150 USDT target floors to 0.001 BTC = 95 USDT -> MUST be skipped as below_min_notional.
    # A 250 USDT target floors to 0.002 BTC = 190 USDT -> filled & marked clipped=True.
    btc = _make_ohlc([95_000.0] * 6)
    eth = _make_ohlc([3_000.0] * 6)
    sol = _make_ohlc([200.0] * 6)
    assert BINANCE_USDM_FILTERS["BTCUSDT"].step_size == 0.001
    assert BINANCE_USDM_FILTERS["BTCUSDT"].min_notional == 100.0
    assert BINANCE_USDM_FILTERS["ETHUSDT"].min_notional == 20.0
    assert BINANCE_USDM_FILTERS["SOLUSDT"].min_notional == 5.0

    intents = pd.DataFrame(
        {
            "sleeve": ["S_skip", "S_clip", "S_eth", "S_sol"],
            "symbol": ["BTCUSDT", "BTCUSDT", "ETHUSDT", "SOLUSDT"],
            "decision_ms": [BASE_MS + HOUR_MS] * 4,
            "exit_decision_ms": [BASE_MS + 4 * HOUR_MS] * 4,
            "side": [1, 1, 1, 1],
            "raw_weight": [0.30, 0.50, 0.25, 0.10],  # 150, 250, 125, 50 USDT on 500 equity
        }
    )
    res = simulate_l3_portfolio(
        {"BTCUSDT": btc, "ETHUSDT": eth, "SOLUSDT": sol},
        intents,
        account_equity_usdt=500.0,
        feasible_500_mode=True,
        max_concurrent_legs=4,
    )
    assert res.feasibility["n_orders_submitted"] == 4
    assert res.feasibility["n_orders_skipped"] == 1
    assert res.feasibility["skip_reasons"] == {"below_min_notional": 1}
    assert res.feasibility["n_orders_filled"] == 3
    assert res.feasibility["n_orders_clipped"] >= 1
    btc_tr = res.trades.loc[res.trades["symbol"] == "BTCUSDT"].iloc[0]
    assert btc_tr["qty"] == pytest.approx(0.002)
    assert btc_tr["notional_usdt"] == pytest.approx(190.0)
    assert btc_tr["clipped"]
    assert res.feasibility["liquidation_breached"] is False
    assert res.feasibility["peak_gross_leverage"] <= 1.0


def test_max_concurrent_legs_and_2x2_collision_invariance() -> None:
    # Two competing intents at same bar with max_concurrent_legs=1; intrabar hits BOTH SL & TP.
    a = _make_ohlc(
        opens=[100.0, 100.0, 100.0, 100.0],
        closes=[100.0, 100.0, 100.0, 100.0],
        highs=[100.0, 115.0, 100.0, 100.0],
        lows=[100.0, 90.0, 100.0, 100.0],
    )
    b = _make_ohlc(
        opens=[100.0, 100.0, 100.0, 100.0],
        closes=[100.0, 100.0, 100.0, 100.0],
        highs=[100.0, 112.0, 100.0, 100.0],
        lows=[100.0, 92.0, 100.0, 100.0],
    )
    intents = pd.DataFrame(
        {
            "sleeve": ["S1", "S2"],
            "symbol": ["BTCUSDT", "ETHUSDT"],
            "decision_ms": [BASE_MS + HOUR_MS, BASE_MS + HOUR_MS],
            "exit_decision_ms": [BASE_MS + 3 * HOUR_MS, BASE_MS + 3 * HOUR_MS],
            "side": [1, 1],
            "priority": [10.0, 1.0],
            "stop_loss_pct": [0.05, 0.05],
            "take_profit_pct": [0.10, 0.10],
        }
    )
    out = run_collision_invariance_2x2(
        {"BTCUSDT": a, "ETHUSDT": b},
        intents,
        account_equity_usdt=500.0,
        max_concurrent_legs=1,
    )
    assert len(out["cells"]) == 4
    # Adverse-first MUST hit stop loss (-5% - cost); favorable-first MUST hit TP (+10% - cost).
    assert out["cells"]["priority_desc|adverse_first"]["net_pct"] == pytest.approx(-0.052, abs=1e-6)
    assert out["cells"]["priority_desc|favorable_first"]["net_pct"] == pytest.approx(0.098, abs=1e-6)
    assert out["delta_net_pct"] == pytest.approx(0.15, abs=1e-6)
    assert out["all_cells_positive"] is False


def test_max_hold_cap_and_signals_to_intents() -> None:
    bars = _make_ohlc([100.0] * 600)
    signals = pd.DataFrame({"decision_ms": [BASE_MS + HOUR_MS], "signal": [1]})
    intents = signals_to_intents("S1", "SOLUSDT", signals, bars_df=bars)
    res = simulate_l3_portfolio({"SOLUSDT": bars}, intents, max_hold_ms=MAX_HOLD_MS)
    assert res.trades.iloc[0]["hold_h"] <= 504.0
    with pytest.raises(ValueError, match="21d cap"):
        simulate_l3_portfolio({"SOLUSDT": bars}, intents, max_hold_ms=MAX_HOLD_MS + HOUR_MS)


def test_dsr_meff_bootstrap_and_stress_suite() -> None:
    rng = np.random.default_rng(123)
    # Two identical series + one independent => eigenvalues ~ (2, 1, 0),
    # participation ratio M_eff = (2+1)^2 / (2^2+1^2) = 9/5 = 1.8.
    x = rng.normal(0.0005, 0.01, size=500)
    y = rng.normal(0.0005, 0.01, size=500)
    meff = estimate_effective_trials_meff(np.column_stack([x, x, y]))
    assert meff["m_eff"] == pytest.approx(1.8, abs=0.05)

    # Higher trial count lowers DSR strictly for the same observed Sharpe.
    dsr_1 = compute_deflated_sharpe_ratio(
        2.0, n_obs=1000, n_trials=1, annualization_factor=365.0
    )
    dsr_50 = compute_deflated_sharpe_ratio(
        2.0, n_obs=1000, n_trials=50, annualization_factor=365.0
    )
    assert 0.0 <= dsr_50["dsr"] < dsr_1["dsr"] <= 1.0

    # Block bootstrap produces ordered quantiles.
    boot = block_bootstrap_tail_ci(x, block_size=24, n_boot=200, seed=7)
    assert boot["lower_tail_5_net_pct"] <= boot["lower_tail_10_net_pct"]
    assert boot["lower_tail_10_net_pct"] <= boot["net_pct_quantiles"]["p50"]

    # Stress suite checks 10/15/20 bp x 1x/2x funding.
    bars = _make_ohlc([100.0, 100.0, 102.0, 104.0, 104.0])
    intents = pd.DataFrame(
        {
            "sleeve": ["S1"],
            "symbol": ["BTCUSDT"],
            "decision_ms": [BASE_MS + HOUR_MS],
            "exit_decision_ms": [BASE_MS + 4 * HOUR_MS],
            "side": [1],
        }
    )
    grid = run_cost_and_funding_stress_suite({"BTCUSDT": bars}, intents)
    assert grid["cost_10bp_fund_1x"]["net_pct"] > grid["cost_15bp_fund_1x"]["net_pct"]
    assert grid["cost_15bp_fund_1x"]["net_pct"] > grid["cost_20bp_fund_1x"]["net_pct"]
