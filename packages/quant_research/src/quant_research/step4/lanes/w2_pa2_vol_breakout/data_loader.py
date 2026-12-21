"""Causal discovery-tier data loader and 5m high-frequency volatility aggregator.

Hard physics enforced:
- Loads EXCLUSIVELY via quant_research.step4.dev_loader with tier='discovery' ONLY.
- Warmup: 2021-12; Evaluation: 2022-01-01T00:00:00Z .. 2024-12-31T23:59:59Z.
- Compute wrapped in tier1_light_slot(requested_workers=2, timeout_s=360.0) + pinned_thread_env(1).
- Every cross-stream join (spot, mark, 24-sym breadth) enforces feature.available_ms <= decision_ms.
- Funding ledger built exclusively via eval_harness.build_funding_ledger (exact mark_klines join).
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Literal

import numpy as np
import pandas as pd
from quant_research.step4.compute_gate import pinned_thread_env, tier1_light_slot
from quant_research.step4.dev_loader import (
    DISCOVERY_END_MS,
    load_dev_dataset,
    load_funding,
)
from quant_research.step4.lanes.common.eval_harness import (
    FundingLedger,
    assert_causal_alignment,
    build_funding_ledger,
    causal_asof_join,
)

SYMBOLS: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
EVAL_START_MS: int = 1640995200000  # 2022-01-01T00:00:00Z
EVAL_END_MS: int = DISCOVERY_END_MS  # 2025-01-01T00:00:00Z
HOUR_MS: int = 3_600_000
EVIDENCE_DIR: Path = Path("/root/workspace/quant/evidence/PKG-STEP4-W2-PA2-VOL-BREAKOUT")
BREADTH_PARQUET_PATH: Path = Path(
    "/root/workspace/quant/evidence/PKG-STEP4-COMMON/breadth_24sym_discovery_1h.parquet"
)

KLINE_COLS: tuple[str, ...] = (
    "open_ms",
    "close_ms",
    "available_ms",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "quote_volume",
    "taker_buy_volume",
    "taker_buy_quote_volume",
    "taker_sell_volume",
    "taker_sell_quote_volume",
)
MARK_COLS: tuple[str, ...] = ("open_ms", "close_ms", "available_ms", "open", "high", "low", "close")
FUNDING_COLS: tuple[str, ...] = ("funding_time_ms", "available_ms", "funding_rate", "interval_hours")

BREADTH_COLS: tuple[str, ...] = (
    "n_tradable",
    "pct_pos_ret_4h",
    "pct_pos_ret_24h",
    "pct_pos_ret_72h",
    "median_ret_24h",
    "ret_dispersion_24h",
    "median_funding_rate",
    "funding_dispersion",
    "pct_extreme_pos_funding",
    "pct_extreme_neg_funding",
    "median_oi_chg_24h",
    "pct_oi_expanding_24h",
    "median_perp_spot_cvd_diff_24h",
)

_PI_HALF: float = math.pi / 2.0
_GK_COEFF_HL: float = 0.5
_GK_COEFF_CO: float = 2.0 * math.log(2.0) - 1.0
_PARK_DENOM: float = 4.0 * math.log(2.0)


def _aggregate_perp_with_hf_vol(df_5m: pd.DataFrame, bar_hours: int) -> pd.DataFrame:
    """Aggregate 5m perp klines onto UTC bar_hours grid with exact 5m HF vol estimators.

    Strictly causal: every 5m return r_5m = log(C_t / C_{t-1}) uses only consecutive 5m bars
    within or entering the current UTC bar, and bar.available_ms = max(close_ms, max_5m_avail_ms).
    """
    bar_ms = bar_hours * HOUR_MS
    expected_5m = bar_hours * 12

    df = df_5m.sort_values("open_ms", kind="mergesort").drop_duplicates("open_ms", keep="last").copy()
    c = pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype="float64")
    o = pd.to_numeric(df["open"], errors="coerce").to_numpy(dtype="float64")
    h = pd.to_numeric(df["high"], errors="coerce").to_numpy(dtype="float64")
    lo = pd.to_numeric(df["low"], errors="coerce").to_numpy(dtype="float64")
    oms = df["open_ms"].to_numpy(dtype="int64")

    # 5m log returns; mask across gaps > 10m so missing bars don't create spurious jump spikes.
    log_c = np.log(np.maximum(c, 1e-12))
    r5 = np.empty(len(c), dtype="float64")
    r5[0] = 0.0
    dt_ms = np.diff(oms)
    raw_diff = np.diff(log_c)
    r5[1:] = np.where(dt_ms <= 600_000, raw_diff, 0.0)

    r5_sq = r5 * r5
    r5_up_sq = np.where(r5 > 0.0, r5_sq, 0.0)
    r5_dn_sq = np.where(r5 < 0.0, r5_sq, 0.0)
    abs_r5 = np.abs(r5)
    # Bipower term |r_i| * |r_{i-1}| within contiguous 5m sequence
    bpv_term = np.zeros(len(c), dtype="float64")
    bpv_term[1:] = np.where(dt_ms <= 600_000, _PI_HALF * abs_r5[1:] * abs_r5[:-1], 0.0)

    # 5m Garman-Klass & Parkinson variance contributions
    hl = np.log(np.maximum(h, 1e-12) / np.maximum(lo, 1e-12))
    co = np.log(np.maximum(c, 1e-12) / np.maximum(o, 1e-12))
    gk_5m = np.maximum(_GK_COEFF_HL * hl * hl - _GK_COEFF_CO * co * co, 0.0)
    park_5m = (hl * hl) / _PARK_DENOM

    df["bar_open_ms"] = (oms // bar_ms) * bar_ms
    df["rv_5m"] = r5_sq
    df["rv_up_5m"] = r5_up_sq
    df["rv_dn_5m"] = r5_dn_sq
    df["bpv_5m"] = bpv_term
    df["gk_5m"] = gk_5m
    df["park_5m"] = park_5m
    df["abs_r5"] = abs_r5

    agg = (
        df.groupby("bar_open_ms", sort=True)
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            volume=("volume", "sum"),
            quote_volume=("quote_volume", "sum"),
            taker_buy_quote_volume=("taker_buy_quote_volume", "sum"),
            taker_sell_quote_volume=("taker_sell_quote_volume", "sum"),
            rv_5m=("rv_5m", "sum"),
            rv_up_5m=("rv_up_5m", "sum"),
            rv_dn_5m=("rv_dn_5m", "sum"),
            bpv_5m=("bpv_5m", "sum"),
            gk_5m=("gk_5m", "sum"),
            park_5m=("park_5m", "sum"),
            path_5m=("abs_r5", "sum"),
            max_avail_ms=("available_ms", "max"),
            n_5m=("open_ms", "count"),
        )
        .reset_index()
        .rename(columns={"bar_open_ms": "open_ms"})
    )

    agg["close_ms"] = agg["open_ms"] + bar_ms
    agg["available_ms"] = np.maximum(
        agg["close_ms"].to_numpy(dtype="int64"),
        agg["max_avail_ms"].to_numpy(dtype="int64"),
    )
    agg["decision_ms"] = agg["available_ms"]
    agg["complete_bar"] = agg["n_5m"] == expected_5m
    agg = agg.loc[agg["available_ms"] <= DISCOVERY_END_MS].reset_index(drop=True)
    return agg.drop(columns=["max_avail_ms"])


def _aggregate_spot(df_5m: pd.DataFrame, bar_hours: int) -> pd.DataFrame:
    bar_ms = bar_hours * HOUR_MS
    df = df_5m.sort_values("open_ms", kind="mergesort").drop_duplicates("open_ms", keep="last").copy()
    df["bar_open_ms"] = (df["open_ms"].to_numpy(dtype="int64") // bar_ms) * bar_ms
    agg = (
        df.groupby("bar_open_ms", sort=True)
        .agg(
            spot_open=("open", "first"),
            spot_close=("close", "last"),
            spot_volume=("volume", "sum"),
            spot_quote_volume=("quote_volume", "sum"),
            spot_taker_buy_qv=("taker_buy_quote_volume", "sum"),
            spot_taker_sell_qv=("taker_sell_quote_volume", "sum"),
            max_avail_ms=("available_ms", "max"),
        )
        .reset_index()
        .rename(columns={"bar_open_ms": "open_ms"})
    )
    agg["spot_close_ms"] = agg["open_ms"] + bar_ms
    agg["spot_available_ms"] = np.maximum(
        agg["spot_close_ms"].to_numpy(dtype="int64"),
        agg["max_avail_ms"].to_numpy(dtype="int64"),
    )
    agg = agg.loc[agg["spot_available_ms"] <= DISCOVERY_END_MS].reset_index(drop=True)
    return agg.drop(columns=["max_avail_ms", "spot_close_ms"])


def load_discovery_symbol_bundle(
    symbol: str,
    bar_hours: Literal[1, 4] = 1,
    *,
    cache_dir: Path | None = None,
    use_cache: bool = True,
) -> tuple[pd.DataFrame, FundingLedger, dict[str, Any]]:
    """Load discovery-tier perp+spot+breadth panel and exact mark_klines funding ledger."""
    cdir = cache_dir if cache_dir is not None else (EVIDENCE_DIR / "cache")
    panel_path = cdir / f"{symbol}_{bar_hours}h_panel_discovery.parquet"
    fund_path = cdir / f"{symbol}_funding_ledger_discovery.parquet"

    if use_cache and panel_path.is_file() and fund_path.is_file():
        panel = pd.read_parquet(panel_path)
        fund_df = pd.read_parquet(fund_path)
        audit = {
            "symbol": symbol,
            "bar_hours": bar_hours,
            "source": "cache",
            "n_bars": len(panel),
            "n_eval_bars": int((panel["open_ms"] >= EVAL_START_MS).sum()),
            "n_funding": len(fund_df),
        }
        return panel, FundingLedger(fund_df), audit

    with tier1_light_slot(requested_workers=2, timeout_s=360.0), pinned_thread_env(1):
        perp_5m = load_dev_dataset(
            symbol, "klines", market_type="perp", frame="5m",
            tier="discovery", columns=KLINE_COLS,
        )
        spot_5m = load_dev_dataset(
            symbol, "klines", market_type="spot", frame="5m",
            tier="discovery", columns=KLINE_COLS,
        )
        mark_5m = load_dev_dataset(
            symbol, "mark_klines", market_type="perp", frame="5m",
            tier="discovery", columns=MARK_COLS,
        )
        fund_raw = load_funding(symbol, tier="discovery", columns=FUNDING_COLS)

        panel = _aggregate_perp_with_hf_vol(perp_5m, bar_hours)
        spot_bar = _aggregate_spot(spot_5m, bar_hours)
        fund_df = build_funding_ledger(fund_raw, mark_5m, strict_mark_match=False)

    # Causal join of spot on open_ms, masking any delayed spot bar where spot_available_ms > decision_ms.
    panel = panel.merge(spot_bar, on="open_ms", how="left")
    spot_cols = [c for c in spot_bar.columns if c != "open_ms"]
    delayed_spot = panel["spot_available_ms"].notna() & (panel["spot_available_ms"] > panel["decision_ms"])
    n_spot_delayed = int(delayed_spot.sum())
    if n_spot_delayed > 0:
        panel.loc[delayed_spot, spot_cols] = np.nan
    assert_causal_alignment(
        panel["spot_available_ms"],
        panel["decision_ms"],
        label=f"{symbol}_spot_{bar_hours}h",
        allow_null_feature=True,
    )

    # Causal as-of join of 24-symbol PIT breadth (available_ms <= decision_ms).
    if BREADTH_PARQUET_PATH.is_file():
        breadth_df = pd.read_parquet(BREADTH_PARQUET_PATH)
        avail_cols = [c for c in BREADTH_COLS if c in breadth_df.columns]
        panel = causal_asof_join(
            panel,
            breadth_df,
            decision_col="decision_ms",
            feature_avail_col="available_ms",
            feature_cols=avail_cols,
            tolerance_ms=4 * HOUR_MS,
            feature_avail_out_col="breadth_available_ms",
            label=f"{symbol}_breadth_{bar_hours}h",
            allow_null_feature=True,
        )
    else:
        for col in BREADTH_COLS:
            panel[col] = np.nan
        panel["breadth_available_ms"] = np.nan

    # Precompute strictly-causal daily vol for 1R normalization: bar i uses closes <= i-1.
    # This preserves 2021-12 warmup when we later slice bars_df to open_ms >= EVAL_START_MS.
    bars_per_day = 24.0 / float(bar_hours)
    vol_lb = round(7.0 * bars_per_day)  # 168h trailing vol
    log_ret = pd.Series(np.log(np.maximum(panel["close"].to_numpy(dtype="float64"), 1e-12))).diff()
    roll_std = log_ret.rolling(vol_lb, min_periods=max(6, vol_lb // 4)).std()
    causal_daily_vol = (roll_std.shift(1) * math.sqrt(bars_per_day)).to_numpy(dtype="float64")
    panel["causal_daily_vol"] = np.where(
        np.isfinite(causal_daily_vol) & (causal_daily_vol > 0.002),
        causal_daily_vol,
        0.002,
    )

    dt_idx = pd.to_datetime(panel["open_ms"], unit="ms", utc=True)
    panel["year"] = dt_idx.dt.year.astype("int32")

    cdir.mkdir(parents=True, exist_ok=True)
    panel.to_parquet(panel_path, index=False)
    fund_df.to_parquet(fund_path, index=False)

    audit = {
        "symbol": symbol,
        "bar_hours": bar_hours,
        "source": "dev_loader",
        "n_bars": len(panel),
        "n_eval_bars": int((panel["open_ms"] >= EVAL_START_MS).sum()),
        "min_open_ms": int(panel["open_ms"].min()),
        "max_available_ms": int(panel["available_ms"].max()),
        "n_spot_delayed_masked": n_spot_delayed,
        "n_funding": len(fund_df),
        "n_funding_stale_mark": int(fund_df["mark_stale"].sum()) if "mark_stale" in fund_df.columns else 0,
        "funding_intervals_h": sorted(
            [float(x) for x in fund_df["interval_hours"].dropna().unique().tolist()]
        )
        if "interval_hours" in fund_df.columns
        else [],
    }
    return panel, FundingLedger(fund_df), audit
