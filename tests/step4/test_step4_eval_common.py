"""Unit tests for Step 4 shared L2 evaluation harness."""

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

from quant_research.step4.lanes.common import (
    HOUR_MS,
    MAX_HOLD_MS,
    FundingLedger,
    assert_causal_alignment,
    build_funding_ledger,
    causal_asof_join,
    circular_block_permutation_pvalue,
    run_delay_sweep,
    run_inversion_probe,
    run_permutation_pvalue,
    simulate_l2_trades,
    simulate_pair_rv_trades,
)

BASE_MS = int(dt.datetime(2023, 1, 1, 0, 0, tzinfo=dt.UTC).timestamp() * 1000)


def _make_hourly_bars(
    opens: list[float],
    closes: list[float] | None = None,
    *,
    start_ms: int = BASE_MS,
) -> pd.DataFrame:
    n = len(opens)
    open_ms = np.array([start_ms + i * HOUR_MS for i in range(n)], dtype="int64")
    close_ms = open_ms + HOUR_MS
    cls = opens if closes is None else closes
    return pd.DataFrame(
        {
            "open_ms": open_ms,
            "close_ms": close_ms,
            "available_ms": close_ms,
            "open": np.array(opens, dtype="float64"),
            "close": np.array(cls, dtype="float64"),
        }
    )


def test_causal_alignment_raises_on_lookahead() -> None:
    assert_causal_alignment([100, 200, 300], [100, 250, 300])
    with pytest.raises(AssertionError, match="Causal alignment violation"):
        assert_causal_alignment([100, 201], [100, 200], label="test_feat")

    dec = pd.DataFrame({"decision_ms": [1000, 2000, 3000]})
    feat = pd.DataFrame({"available_ms": [900, 1500, 2500], "x": [1.0, 2.0, 3.0]})
    joined = causal_asof_join(dec, feat, feature_cols=["x"])
    assert joined["x"].tolist() == [1.0, 2.0, 3.0]
    assert (joined["feature_available_ms"] <= joined["decision_ms"]).all()


def test_funding_ledger_ignores_null_mark_and_handles_variable_cadence() -> None:
    # SOL-style cadence shift: 8h -> 4h -> 2h, with +1ms jitter and 100% null funding.mark_price.
    t0 = BASE_MS + 8 * HOUR_MS
    t1 = t0 + 4 * HOUR_MS
    t2 = t1 + 2 * HOUR_MS
    funding_df = pd.DataFrame(
        {
            "funding_time_ms": [t0 + 1, t1 + 1, t2 + 1],
            "funding_rate": [0.001, 0.002, -0.0005],
            "interval_hours": [8.0, np.nan, np.nan],
            "mark_price": [np.nan, np.nan, np.nan],
        }
    )
    mark_df = pd.DataFrame(
        {
            "open_ms": [t0 - 300_000, t1 - 300_000, t2 - 300_000],
            "available_ms": [t0, t1, t2],
            "close": [100.0, 110.0, 105.0],
        }
    )
    ledger_df = build_funding_ledger(funding_df, mark_df, strict_mark_match=True)
    assert ledger_df["mark_price"].tolist() == [100.0, 110.0, 105.0]
    assert ledger_df["interval_hours"].tolist() == [8.0, 4.0, 2.0]
    assert not ledger_df["mark_stale"].any()

    ledger = FundingLedger(ledger_df)
    # Entry at t0-1h with entry_price=100, exit at t2+1h => covers all 3 settlements.
    expected_long = -(1.0 * 0.001 + 1.1 * 0.002 + 1.05 * -0.0005)
    cf_long, n_long, _ = ledger.cashflow(
        side=1, entry_ms=t0 - HOUR_MS, exit_ms=t2 + HOUR_MS, entry_price=100.0
    )
    cf_short, n_short, _ = ledger.cashflow(
        side=-1, entry_ms=t0 - HOUR_MS, exit_ms=t2 + HOUR_MS, entry_price=100.0
    )
    assert n_long == 3 and n_short == 3
    assert cf_long == pytest.approx(expected_long)
    assert cf_short == pytest.approx(-expected_long)

    # Adverse 2x funding doubles ONLY negative payments, not positive receipts.
    cf_long_2x, _, _ = ledger.cashflow(
        side=1,
        entry_ms=t0 - HOUR_MS,
        exit_ms=t2 + HOUR_MS,
        entry_price=100.0,
        adverse_funding_mult=2.0,
    )
    expected_long_2x = -(2.0 * 1.0 * 0.001 + 2.0 * 1.1 * 0.002) + (1.05 * 0.0005)
    assert cf_long_2x == pytest.approx(expected_long_2x)


def test_l2_simulator_k1_fill_10bp_cost_and_metrics() -> None:
    # Signal at bar 0 close (available_ms = BASE_MS + 1h) MUST fill at bar 1 open (100.0),
    # never bar 0 open (90.0). Flat at bar 3 close => exit at bar 4 open (110.0).
    opens = [90.0, 100.0, 102.0, 105.0, 110.0, 110.0]
    closes = [95.0, 101.0, 104.0, 108.0, 110.0, 110.0]
    bars = _make_hourly_bars(opens, closes)
    signals = pd.DataFrame(
        {
            "decision_ms": [BASE_MS + HOUR_MS, BASE_MS + 4 * HOUR_MS],
            "signal": [1, 0],
        }
    )
    res = simulate_l2_trades(bars, signals, cost_bp_per_side=10.0, vol_floor_pct=0.02)
    assert res.metrics["trades"] == 1
    tr = res.trades.iloc[0]
    assert tr["entry_ms"] == BASE_MS + HOUR_MS
    assert tr["entry_price"] == pytest.approx(100.0)
    assert tr["exit_ms"] == BASE_MS + 4 * HOUR_MS
    assert tr["exit_price"] == pytest.approx(110.0)
    assert tr["hold_h"] == pytest.approx(3.0)
    assert tr["gross_pct"] == pytest.approx(0.10)
    assert tr["cost_pct"] == pytest.approx(0.0020)  # 10bp/side * 2
    assert tr["net_pct"] == pytest.approx(0.0980)
    assert res.metrics["breakeven_bp_per_side"] == pytest.approx(500.0)
    assert res.metrics["by_year"]["2023"]["trades"] == 1
    assert res.metrics["long_vs_short"]["long"]["trades"] == 1
    assert res.metrics["long_vs_short"]["short"]["trades"] == 0
    assert res.metrics["LBTO"]["net_pct"] == pytest.approx(0.0)
    assert res.metrics["LBWO"]["net_pct"] == pytest.approx(0.0)


def test_l2_simulator_enforces_21d_max_hold_cap() -> None:
    n = 600  # 25 days of hourly bars
    bars = _make_hourly_bars([100.0 + 0.05 * i for i in range(n)])
    signals = pd.DataFrame({"decision_ms": [BASE_MS + HOUR_MS], "signal": [1]})
    res = simulate_l2_trades(bars, signals, max_hold_ms=MAX_HOLD_MS)
    assert res.metrics["trades"] == 1
    tr = res.trades.iloc[0]
    assert tr["hold_h"] == pytest.approx(504.0)
    assert res.metrics["max_hold_h"] <= 504.0
    assert tr["exit_reason"] == "max_hold"
    with pytest.raises(ValueError, match="21d cap"):
        simulate_l2_trades(bars, signals, max_hold_ms=MAX_HOLD_MS + HOUR_MS)


def test_pair_rv_simulator_both_legs_cost_and_funding() -> None:
    # A rises 10% (100 -> 110), B falls 4% (200 -> 192).
    # Signal=+1 => +0.5*A, -0.5*B => price_pct = 0.5*(0.10) + 0.5*(+0.04) = 0.07.
    opens_a = [95.0, 100.0, 105.0, 110.0, 110.0]
    opens_b = [205.0, 200.0, 196.0, 192.0, 192.0]
    bars_a = _make_hourly_bars(opens_a)
    bars_b = _make_hourly_bars(opens_b)
    t_settle = BASE_MS + 2 * HOUR_MS
    fa = FundingLedger.from_frames(
        pd.DataFrame({"funding_time_ms": [t_settle + 1], "funding_rate": [0.002]}),
        pd.DataFrame({"open_ms": [t_settle - 300_000], "available_ms": [t_settle], "close": [100.0]}),
    )
    fb = FundingLedger.from_frames(
        pd.DataFrame({"funding_time_ms": [t_settle + 1], "funding_rate": [0.001]}),
        pd.DataFrame({"open_ms": [t_settle - 300_000], "available_ms": [t_settle], "close": [200.0]}),
    )
    signals = pd.DataFrame(
        {"decision_ms": [BASE_MS + HOUR_MS, BASE_MS + 3 * HOUR_MS], "signal": [1, 0]}
    )
    res = simulate_pair_rv_trades(
        bars_a,
        bars_b,
        signals,
        funding_ledger_a=fa,
        funding_ledger_b=fb,
        leg_weight=0.5,
        cost_bp_per_side=10.0,
    )
    assert res.metrics["trades"] == 1
    tr = res.trades.iloc[0]
    assert tr["leg_a_cost_pct"] == pytest.approx(0.0010)
    assert tr["leg_b_cost_pct"] == pytest.approx(0.0010)
    assert tr["cost_pct"] == pytest.approx(0.0020)  # 0.5*20bp + 0.5*20bp on 1.0x gross
    # Leg A long pays 0.002 * 0.5 = -0.0010; leg B short receives 0.001 * 0.5 = +0.0005.
    assert tr["leg_a_funding_pct"] == pytest.approx(-0.0010)
    assert tr["leg_b_funding_pct"] == pytest.approx(0.0005)
    assert tr["funding_pct"] == pytest.approx(-0.0005)
    assert tr["gross_pct"] == pytest.approx(0.0695)
    assert tr["net_pct"] == pytest.approx(0.0675)


def test_falsification_helpers() -> None:
    rng = np.random.default_rng(7)
    n = 120
    rets = rng.normal(0.0, 0.01, size=n)
    prices = 100.0 * np.exp(np.cumsum(rets))
    bars = _make_hourly_bars(prices.tolist())
    # Oracle-like synthetic signal predicting open[k+1] -> open[k+2] (rets[k+2]) from bar k close.
    fwd = np.sign(np.roll(rets, -2))
    fwd[-2:] = 0.0
    signals = pd.DataFrame({"decision_ms": bars["available_ms"].to_numpy(), "signal": fwd})

    sweep = run_delay_sweep(bars, signals, delays=(0, 1, 3, 12))
    assert set(sweep.keys()) == {0, 1, 3, 12}
    assert sweep[0]["net_pct"] > sweep[1]["net_pct"]
    assert sweep[0]["gross_pct"] > 0.0

    inv = run_inversion_probe(bars, signals)
    assert inv["gross_pct"] == pytest.approx(-sweep[0]["gross_pct"])
    assert inv["net_pct"] < sweep[0]["net_pct"]

    fast_perm = circular_block_permutation_pvalue(
        rets, np.sign(rets), n_perm=50, block_size=5, mode="circular", seed=1
    )
    assert 0.0 < fast_perm["p_value"] < 0.05

    sim_perm = run_permutation_pvalue(
        bars, signals, n_perm=20, block_size=5, mode="block", seed=1
    )
    assert sim_perm["n_perm"] == 20
    assert 0.0 < sim_perm["p_value"] <= 1.0
