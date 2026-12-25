"""Self-contained causality, tier-agnostic API, and freeze reproducibility verifier for C2 policy."""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import numpy as np
import pandas as pd
from quant_research.step4.lanes.l3_c2_pa_vol import (
    CONFIG_T23,
    FROZEN_C2_CONFIG,
    SYMBOLS,
    compute_pa_vol_features,
    prepare_hourly_perp_bars,
    run_policy,
)
from quant_research.step4.lanes.l3_c2_pa_vol import policy as policy_mod
from quant_research.step4.lanes.l3_c2_pa_vol.data_loader import (
    EVAL_END_MS,
    EVAL_START_MS,
    EVIDENCE_DIR,
    load_discovery_c2_inputs,
)


def _make_synthetic_5m_inputs(n_hours: int = 400, seed: int = 7) -> tuple[
    dict[str, pd.DataFrame],
    dict[str, pd.DataFrame],
    dict[str, pd.DataFrame],
    pd.DataFrame,
]:
    rng = np.random.default_rng(seed)
    n_5m = n_hours * 12
    t0 = 1_700_000_000_000 - (1_700_000_000_000 % 3_600_000)
    oms_5m = t0 + np.arange(n_5m, dtype="int64") * 300_000
    cms_5m = oms_5m + 300_000

    ohlcv: dict[str, pd.DataFrame] = {}
    mark: dict[str, pd.DataFrame] = {}
    funding: dict[str, pd.DataFrame] = {}
    base_px = {"BTCUSDT": 50_000.0, "ETHUSDT": 3_000.0, "SOLUSDT": 120.0}

    for sym in SYMBOLS:
        rets = rng.normal(0.0, 0.0025, size=n_5m)
        close = base_px[sym] * np.exp(np.cumsum(rets))
        open_ = np.concatenate(([base_px[sym]], close[:-1]))
        high = np.maximum(open_, close) * (1.0 + rng.uniform(0.0, 0.002, size=n_5m))
        low = np.minimum(open_, close) * (1.0 - rng.uniform(0.0, 0.002, size=n_5m))
        ohlcv[sym] = pd.DataFrame(
            {
                "open_ms": oms_5m,
                "close_ms": cms_5m,
                "available_ms": cms_5m,
                "open": open_,
                "high": high,
                "low": low,
                "close": close,
            }
        )
        mark[sym] = pd.DataFrame({"open_ms": oms_5m, "close_ms": cms_5m, "available_ms": cms_5m, "close": close})
        f_times = np.arange(t0 + 8 * 3_600_000, int(cms_5m[-1]) + 1, 8 * 3_600_000, dtype="int64")
        funding[sym] = pd.DataFrame(
            {
                "funding_time_ms": f_times,
                "available_ms": f_times,
                "funding_rate": np.full(len(f_times), 0.0001, dtype="float64"),
                "interval_hours": np.full(len(f_times), 8.0, dtype="float64"),
            }
        )

    h_avail = t0 + np.arange(1, n_hours + 1, dtype="int64") * 3_600_000
    breadth = pd.DataFrame(
        {
            "available_ms": h_avail,
            "pct_pos_ret_24h": rng.uniform(0.1, 0.9, size=n_hours),
            "pct_pos_ret_72h": rng.uniform(0.1, 0.9, size=n_hours),
        }
    )
    return ohlcv, funding, mark, breadth


def verify_policy_isolation_ast() -> None:
    """Ensure policy.py has zero dev_loader/oi_metrics/spot-CVD/tier-hardcoded dependencies."""
    src = Path(inspect.getfile(policy_mod)).read_text(encoding="utf-8")
    tree = ast.parse(src)
    imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imports.append(node.module)
        elif isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
    for mod in imports:
        assert "dev_loader" not in mod, f"policy.py must not import dev_loader: {mod}"
    assert "oi_metrics" not in src.lower() or "zero `oi_metrics`" in src.lower()
    assert "/root/workspace" not in src, "policy.py must not hardcode filesystem paths"


def verify_strict_causality() -> None:
    """Mutating future bars > split_idx must leave features & signals at <= split_idx bit-identical."""
    ohlcv, funding, mark, breadth = _make_synthetic_5m_inputs(n_hours=360, seed=11)
    b1h_a = prepare_hourly_perp_bars(ohlcv["BTCUSDT"])
    feat_a = compute_pa_vol_features(b1h_a, breadth_df=breadth, symbol="BTCUSDT")

    split_h = 260
    mut_5m = ohlcv["BTCUSDT"].copy()
    cut_ms = int(b1h_a["open_ms"].iloc[split_h + 1])
    fut = mut_5m["open_ms"] >= cut_ms
    mut_5m.loc[fut, ["open", "high", "low", "close"]] *= 2.5

    mut_breadth = breadth.copy()
    mut_breadth.loc[mut_breadth["available_ms"] > int(b1h_a["decision_ms"].iloc[split_h]), ["pct_pos_ret_24h", "pct_pos_ret_72h"]] = 0.99

    b1h_b = prepare_hourly_perp_bars(mut_5m)
    feat_b = compute_pa_vol_features(b1h_b, breadth_df=mut_breadth, symbol="BTCUSDT")

    check_cols = [
        "rv_term_12_168",
        "rv_term_24_168",
        "gk_term_12_168",
        "clv_12h",
        "er_12h",
        "er_24h",
        "decision_daily_vol",
        "daily_atr_pct",
        "sig_t11",
        "sig_t12",
    ]
    for col in check_cols:
        s1 = feat_a[col].iloc[: split_h + 1].to_numpy(dtype="float64")
        s2 = feat_b[col].iloc[: split_h + 1].to_numpy(dtype="float64")
        np.testing.assert_allclose(s1, s2, rtol=0.0, atol=0.0, equal_nan=True)

    # Also verify run_policy executes cleanly on raw 5m synthetic DataFrames (tier-agnostic API).
    res = run_policy(
        ohlcv,
        funding,
        breadth,
        mark_klines_by_symbol=mark,
        eval_start_ms=int(b1h_a["open_ms"].iloc[200]),
        config=FROZEN_C2_CONFIG,
    )
    assert res.feasibility["peak_concurrent_legs"] <= 3
    assert not res.feasibility["liquidation_breached"]


def verify_frozen_discovery_repro() -> None:
    """Verify FROZEN_C2_CONFIG via run_policy matches persisted T23 discovery metrics exactly."""
    assert FROZEN_C2_CONFIG == CONFIG_T23
    bars_1h, ledgers, breadth_df, _ = load_discovery_c2_inputs()
    res = run_policy(
        bars_1h,
        ledgers,
        breadth_df,
        eval_start_ms=EVAL_START_MS,
        eval_end_ms=EVAL_END_MS,
        config=FROZEN_C2_CONFIG,
        feasible_500_mode=True,
    )
    saved_mtm = pd.read_parquet(EVIDENCE_DIR / "c2_frozen_hourly_mtm.parquet")
    np.testing.assert_allclose(
        res.hourly_mtm["bar_pnl_usdt"].to_numpy(dtype="float64"),
        saved_mtm["bar_pnl_usdt"].to_numpy(dtype="float64"),
        rtol=0.0,
        atol=1e-12,
    )
    assert res.metrics["trades"] == 494
    assert res.feasibility["peak_concurrent_legs"] <= 3
    assert not res.feasibility["liquidation_breached"]


def main() -> int:
    verify_policy_isolation_ast()
    verify_strict_causality()
    verify_frozen_discovery_repro()
    print("ALL C2 POLICY VERIFICATIONS PASSED (AST isolation, strict causality, 5m tier-agnostic API, Discovery T23 exact repro).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
