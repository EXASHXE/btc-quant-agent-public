"""Causal data loader and bar aggregator for W1-L3 Perp-vs-Spot Flow lane.

Enforces:
- tier='discovery' ONLY via quant_research.step4.dev_loader
- compute_gate.tier1_light_slot + pinned_thread_env(1)
- strict causal availability: feature.available_ms <= decision_ms
- mark_klines join for funding (funding.mark_price is 100% null; SOL 2/4/8h cadence)
"""
from __future__ import annotations

from pathlib import Path
from typing import Literal

import numpy as np
import pandas as pd
from quant_research.step4.compute_gate import pinned_thread_env, tier1_light_slot
from quant_research.step4.dev_loader import (
    DISCOVERY_END_MS,
    load_dev_dataset,
    load_funding,
)

SYMBOLS: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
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
    "trade_count",
    "taker_buy_volume",
    "taker_buy_quote_volume",
    "taker_sell_volume",
    "taker_sell_quote_volume",
)
MARK_COLS: tuple[str, ...] = ("open_ms", "close_ms", "available_ms", "open", "high", "low", "close")
FUNDING_COLS: tuple[str, ...] = ("funding_time_ms", "available_ms", "funding_rate", "interval_hours")


def _aggregate_klines(df_5m: pd.DataFrame, bar_hours: int) -> pd.DataFrame:
    """Aggregate 5m klines strictly causally onto fixed UTC bar_hours grid."""
    bar_ms = bar_hours * 3_600_000
    expected_5m = bar_hours * 12
    df = df_5m.sort_values("open_ms").drop_duplicates("open_ms", keep="last").copy()
    df["bar_open_ms"] = (df["open_ms"] // bar_ms) * bar_ms

    agg = df.groupby("bar_open_ms", sort=True).agg(
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
        quote_volume=("quote_volume", "sum"),
        trade_count=("trade_count", "sum"),
        taker_buy_volume=("taker_buy_volume", "sum"),
        taker_buy_quote_volume=("taker_buy_quote_volume", "sum"),
        taker_sell_volume=("taker_sell_volume", "sum"),
        taker_sell_quote_volume=("taker_sell_quote_volume", "sum"),
        max_avail_ms=("available_ms", "max"),
        n_5m=("open_ms", "count"),
    ).reset_index().rename(columns={"bar_open_ms": "open_ms"})

    agg["close_ms"] = agg["open_ms"] + bar_ms
    # Strictly causal: bar cannot be available earlier than bar close OR max constituent available_ms
    agg["available_ms"] = np.maximum(agg["close_ms"].to_numpy(dtype=np.int64), agg["max_avail_ms"].to_numpy(dtype=np.int64))
    agg["complete_bar"] = agg["n_5m"] == expected_5m
    agg = agg.loc[agg["available_ms"] <= DISCOVERY_END_MS].reset_index(drop=True)
    return agg.drop(columns=["max_avail_ms"])


def _aggregate_mark(df_5m: pd.DataFrame, bar_hours: int) -> pd.DataFrame:
    bar_ms = bar_hours * 3_600_000
    df = df_5m.sort_values("open_ms").drop_duplicates("open_ms", keep="last").copy()
    df["bar_open_ms"] = (df["open_ms"] // bar_ms) * bar_ms
    agg = df.groupby("bar_open_ms", sort=True).agg(
        mark_open=("open", "first"),
        mark_close=("close", "last"),
        max_avail_ms=("available_ms", "max"),
    ).reset_index().rename(columns={"bar_open_ms": "open_ms"})
    agg["close_ms"] = agg["open_ms"] + bar_ms
    agg["available_ms"] = np.maximum(agg["close_ms"].to_numpy(dtype=np.int64), agg["max_avail_ms"].to_numpy(dtype=np.int64))
    return agg.loc[agg["available_ms"] <= DISCOVERY_END_MS, ["open_ms", "mark_open", "mark_close", "available_ms"]].reset_index(drop=True)


def build_funding_ledger(funding_df: pd.DataFrame, mark_5m: pd.DataFrame) -> pd.DataFrame:
    """Attach exact causal mark_price from mark_klines to funding settlements.

    funding.mark_price is 100% null. At funding_time_ms (e.g. 08:00:00),
    we join the mark_kline bar with open_ms <= funding_time_ms (specifically the
    5m bar closing at funding_time_ms, i.e. available_ms <= funding_time_ms, using its close,
    or if exact match on open_ms == funding_time_ms its open; using available_ms <= funding_time_ms
    close is strictly causal).
    """
    fd = funding_df.sort_values("funding_time_ms").drop_duplicates("funding_time_ms", keep="last").copy()
    mk = mark_5m[["open_ms", "available_ms", "close"]].sort_values("available_ms").drop_duplicates("available_ms", keep="last").copy()
    mk = mk.rename(columns={"available_ms": "mark_avail_ms", "close": "mark_price_joined"})

    merged = pd.merge_asof(
        fd[["funding_time_ms", "available_ms", "funding_rate", "interval_hours"]].sort_values("funding_time_ms"),
        mk[["mark_avail_ms", "mark_price_joined"]],
        left_on="funding_time_ms",
        right_on="mark_avail_ms",
        direction="backward",
        tolerance=3_600_000,
    )
    assert (merged["mark_avail_ms"].dropna() <= merged.loc[merged["mark_avail_ms"].notna(), "funding_time_ms"]).all()
    return merged


def load_symbol_bundle(
    symbol: str,
    bar_hours: Literal[1, 4] = 1,
    *,
    cache_dir: Path | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """Load and causally align perp + spot + mark + funding for one symbol in discovery tier."""
    cache_panel = None
    cache_fund = None
    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_panel = cache_dir / f"{symbol}_{bar_hours}h_discovery.parquet"
        cache_fund = cache_dir / f"{symbol}_funding_discovery.parquet"

    if cache_panel is not None and cache_panel.is_file() and cache_fund is not None and cache_fund.is_file():
        panel = pd.read_parquet(cache_panel)
        fund = pd.read_parquet(cache_fund)
        audit = {
            "symbol": symbol,
            "bar_hours": bar_hours,
            "source": "cache",
            "n_bars": len(panel),
            "n_funding": len(fund),
        }
        return panel, fund, audit

    with tier1_light_slot(requested_workers=2, timeout_s=300.0), pinned_thread_env(1):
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

        perp_bar = _aggregate_klines(perp_5m, bar_hours)
        spot_bar = _aggregate_klines(spot_5m, bar_hours)
        mark_bar = _aggregate_mark(mark_5m, bar_hours)
        fund_ledger = build_funding_ledger(fund_raw, mark_5m)

    # Strict inner/left alignment on perp open_ms with causal check: spot.available_ms <= perp.available_ms
    spot_pref = spot_bar.rename(
        columns={c: f"spot_{c}" for c in spot_bar.columns if c != "open_ms"}
    )
    panel = perp_bar.merge(spot_pref, on="open_ms", how="left")
    panel = panel.merge(
        mark_bar.rename(columns={"available_ms": "mark_available_ms"}),
        on="open_ms",
        how="left",
    )

    # Causal enforcement: any spot/mark bar with available_ms > decision_ms is NOT yet available
    # at decision_ms, so mask it to NaN rather than peeking (and never double-count prior bar volume).
    panel["decision_ms"] = panel["available_ms"]
    spot_cols = [c for c in panel.columns if c.startswith("spot_")]
    delayed_spot = panel["spot_available_ms"].notna() & (panel["spot_available_ms"] > panel["decision_ms"])
    n_spot_delayed = int(delayed_spot.sum())
    if n_spot_delayed > 0:
        panel.loc[delayed_spot, spot_cols] = np.nan

    mark_cols = ["mark_open", "mark_close", "mark_available_ms"]
    delayed_mark = panel["mark_available_ms"].notna() & (panel["mark_available_ms"] > panel["decision_ms"])
    n_mark_delayed = int(delayed_mark.sum())
    if n_mark_delayed > 0:
        panel.loc[delayed_mark, mark_cols] = np.nan

    valid_spot = panel["spot_available_ms"].notna()
    assert (panel.loc[valid_spot, "spot_available_ms"] <= panel.loc[valid_spot, "decision_ms"]).all(), (
        f"Causal violation on spot join for {symbol}"
    )
    valid_mark = panel["mark_available_ms"].notna()
    assert (panel.loc[valid_mark, "mark_available_ms"] <= panel.loc[valid_mark, "decision_ms"]).all(), (
        f"Causal violation on mark join for {symbol}"
    )

    # Attach year column from open_ms (UTC)
    dt_idx = pd.to_datetime(panel["open_ms"], unit="ms", utc=True)
    panel["year"] = dt_idx.dt.year.astype(np.int32)

    # Audit stats
    vol_diff_p = float(np.nanmax(np.abs(panel["volume"] - (panel["taker_buy_volume"] + panel["taker_sell_volume"]))))
    vol_diff_s = float(np.nanmax(np.abs(
        panel.loc[valid_spot, "spot_volume"]
        - (panel.loc[valid_spot, "spot_taker_buy_volume"] + panel.loc[valid_spot, "spot_taker_sell_volume"])
    )))
    audit = {
        "symbol": symbol,
        "bar_hours": bar_hours,
        "source": "dev_loader",
        "n_bars": len(panel),
        "start_utc": str(dt_idx.iloc[0]),
        "end_utc": str(dt_idx.iloc[-1]),
        "spot_coverage_pct": round(100.0 * float(valid_spot.mean()), 3),
        "n_spot_delayed_masked": n_spot_delayed,
        "n_mark_delayed_masked": n_mark_delayed,
        "complete_perp_pct": round(100.0 * float(panel["complete_bar"].mean()), 3),
        "complete_spot_pct": round(100.0 * float(panel["spot_complete_bar"].fillna(False).mean()), 3),
        "max_perp_vol_identity_err": vol_diff_p,
        "max_spot_vol_identity_err": vol_diff_s,
        "n_funding": len(fund_ledger),
        "funding_mark_joined_pct": round(100.0 * float(fund_ledger["mark_price_joined"].notna().mean()), 3),
        "funding_intervals": {int(k): int(v) for k, v in fund_ledger["interval_hours"].value_counts().to_dict().items()},
    }

    if cache_panel is not None and cache_fund is not None:
        panel.to_parquet(cache_panel, index=False)
        fund_ledger.to_parquet(cache_fund, index=False)

    return panel, fund_ledger, audit
