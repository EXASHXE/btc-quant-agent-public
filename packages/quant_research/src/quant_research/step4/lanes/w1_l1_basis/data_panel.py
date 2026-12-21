"""Causal Discovery-only data loader & panel builder for W1-L1 Majors Funding/Basis.

Hard physics enforced:
- Exclusively loads tier='discovery' via quant_research.step4.dev_loader.
- All joins enforce feature.available_ms <= decision_ms (AssertionError on violation).
- Funding mark_price is joined causally from mark_klines (funding.mark_price is 100% null).
- Handles SOL 2h/4h/8h funding cadence shifts via actual interval_hours and timestamps.
- Forward returns in L1 are measured strictly from next-bar open (open[k+1]) to open[k+1+H]
  plus exact settled funding over [open_ms[k+1], open_ms[k+1+H]).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import numpy as np
import pandas as pd
from quant_research.step4.compute_gate import tier1_light_slot
from quant_research.step4.dev_loader import load_dev_dataset, load_funding

MAJORS: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
HOUR_MS: int = 3_600_000
FIVE_MIN_MS: int = 300_000


@dataclass(frozen=True)
class SymbolPanel:
    symbol: str
    bars_1h: pd.DataFrame
    funding: pd.DataFrame  # funding events with exact mark_price joined from mark_klines


def assert_causal_asof(
    decision_ms: pd.Series | np.ndarray,
    feature_available_ms: pd.Series | np.ndarray,
    label: str = "feature",
) -> None:
    """Assert that every non-null feature_available_ms <= decision_ms."""
    dec = np.asarray(decision_ms, dtype="int64")
    avail = np.asarray(feature_available_ms)
    valid = ~pd.isna(avail)
    if np.any(valid):
        avail_i = avail[valid].astype("int64")
        dec_i = dec[valid]
        violations = int(np.sum(avail_i > dec_i))
        if violations > 0:
            max_leak = int(np.max(avail_i - dec_i))
            raise AssertionError(
                f"CAUSAL VIOLATION in {label}: {violations} rows have "
                f"available_ms > decision_ms (max leak {max_leak} ms)"
            )


def _resample_ohlcv_to_1h(df_5m: pd.DataFrame, *, include_volume: bool = True) -> pd.DataFrame:
    """Causally resample 5m klines to 1h bars [H, H+3600_000).

    available_ms = max(close_ms, max constituent available_ms) to never understate publication latency.
    """
    df = df_5m.sort_values("open_ms").copy()
    bar_open = (df["open_ms"].to_numpy(dtype="int64") // HOUR_MS) * HOUR_MS
    df["bar_open_ms"] = bar_open

    agg: dict[str, tuple[str, str]] = {
        "open": ("open", "first"),
        "high": ("high", "max"),
        "low": ("low", "min"),
        "close": ("close", "last"),
        "n_5m": ("open_ms", "count"),
        "max_constituent_avail_ms": ("available_ms", "max"),
    }
    if include_volume and "volume" in df.columns:
        agg["volume"] = ("volume", "sum")
        agg["quote_volume"] = ("quote_volume", "sum")
    out = df.groupby("bar_open_ms", sort=True).agg(**agg).reset_index()
    out = out.rename(columns={"bar_open_ms": "open_ms"})
    out["close_ms"] = out["open_ms"] + HOUR_MS
    out["available_ms"] = np.maximum(
        out["close_ms"].to_numpy(dtype="int64"),
        out["max_constituent_avail_ms"].to_numpy(dtype="int64"),
    )
    assert_causal_asof(out["available_ms"], out["max_constituent_avail_ms"], "resample_1h")
    return out.drop(columns=["max_constituent_avail_ms"])


def _resample_premium_to_1h(df_5m: pd.DataFrame) -> pd.DataFrame:
    """Causally resample 5m premium_klines to 1h bars, preserving mean/TWAP and close."""
    df = df_5m.sort_values("open_ms").copy()
    bar_open = (df["open_ms"].to_numpy(dtype="int64") // HOUR_MS) * HOUR_MS
    df["bar_open_ms"] = bar_open

    out = (
        df.groupby("bar_open_ms", sort=True)
        .agg(
            prem_open=("open", "first"),
            prem_high=("high", "max"),
            prem_low=("low", "min"),
            prem_close=("close", "last"),
            prem_mean=("close", "mean"),
            prem_std=("close", "std"),
            prem_n5m=("open_ms", "count"),
            max_avail=("available_ms", "max"),
        )
        .reset_index()
        .rename(columns={"bar_open_ms": "open_ms"})
    )
    out["close_ms"] = out["open_ms"] + HOUR_MS
    out["available_ms"] = np.maximum(
        out["close_ms"].to_numpy(dtype="int64"),
        out["max_avail"].to_numpy(dtype="int64"),
    )
    assert_causal_asof(out["available_ms"], out["max_avail"], "resample_premium_1h")
    return out.drop(columns=["max_avail", "close_ms"])


def build_funding_ledger(
    funding_raw: pd.DataFrame,
    mark_5m: pd.DataFrame,
) -> pd.DataFrame:
    """Join funding settlements with mark_klines price (funding.mark_price is 100% null).

    For a settlement at funding_time_ms (e.g., 08:00:00.012), the contemporaneous mark price
    is the mark_klines bar open at/just before funding_time_ms (or last available mark close
    <= funding_time_ms). Using 5m mark_klines open_ms aligned backward to funding_time_ms
    (tolerance 10 minutes) gives exact settlement mark price with zero lookahead.
    """
    f = funding_raw.sort_values("funding_time_ms").copy()
    f["funding_time_ms"] = f["funding_time_ms"].astype("int64")
    f["available_ms"] = f["available_ms"].astype("int64")
    # Actual causal interval from previous settlement (and recorded interval_hours)
    diff_h = f["funding_time_ms"].diff() / float(HOUR_MS)
    if "interval_hours" in f.columns:
        ih = pd.to_numeric(f["interval_hours"], errors="coerce")
        f["interval_hours_eff"] = ih.fillna(diff_h.round()).fillna(8.0).astype("float64")
    else:
        f["interval_hours_eff"] = diff_h.round().fillna(8.0).astype("float64")
    f["funding_rate"] = pd.to_numeric(f["funding_rate"], errors="coerce").astype("float64")
    f["funding_rate_hourly"] = f["funding_rate"] / f["interval_hours_eff"].clip(lower=1.0)

    # Join mark price causally: use 5m mark_klines bar whose available_ms <= funding_time_ms
    # (for funding at 08:00:00.000, the 07:55-08:00 5m bar has available_ms = 08:00:00.000!)
    m = mark_5m[["open_ms", "close", "available_ms"]].sort_values("available_ms").copy()
    m = m.rename(columns={"close": "mark_price_joined", "available_ms": "mark_avail_ms"})
    merged = pd.merge_asof(
        f,
        m[["mark_avail_ms", "mark_price_joined"]],
        left_on="funding_time_ms",
        right_on="mark_avail_ms",
        direction="backward",
        tolerance=10 * 60_000,
    )
    assert_causal_asof(merged["funding_time_ms"], merged["mark_avail_ms"], "funding_mark_join")
    # Fallback if any rare gap >10m: wider backward tolerance 1h
    missing = merged["mark_price_joined"].isna()
    if missing.any():
        merged2 = pd.merge_asof(
            f.loc[missing],
            m[["mark_avail_ms", "mark_price_joined"]],
            left_on="funding_time_ms",
            right_on="mark_avail_ms",
            direction="backward",
            tolerance=HOUR_MS,
        )
        merged.loc[missing, "mark_price_joined"] = merged2["mark_price_joined"].to_numpy()
        merged.loc[missing, "mark_avail_ms"] = merged2["mark_avail_ms"].to_numpy()
        assert_causal_asof(merged["funding_time_ms"], merged["mark_avail_ms"], "funding_mark_join_fb")

    merged["mark_price"] = merged["mark_price_joined"]
    return merged.reset_index(drop=True)


def compute_exact_funding_return(
    entry_open_ms: np.ndarray,
    exit_open_ms: np.ndarray,
    entry_price: np.ndarray,
    side: np.ndarray,
    funding_df: pd.DataFrame,
    *,
    adverse_funding_mult: float = 1.0,
) -> np.ndarray:
    """Compute exact settled funding cashflow return (fraction of entry notional) for trades.

    A position held during [entry_open_ms, exit_open_ms) pays/receives every funding settlement
    with entry_open_ms <= funding_time_ms < exit_open_ms.
    Cashflow for 1 unit of entry notional (qty = 1 / entry_price):
        cf_i = -side * qty * mark_price_i * funding_rate_i
             = -side * (mark_price_i / entry_price) * funding_rate_i
    Sign: long (side=+1) PAYS positive funding_rate (negative cashflow);
          short (side=-1) RECEIVES positive funding_rate (positive cashflow).
    If adverse_funding_mult > 1.0, negative cashflows (funding paid) are multiplied by adverse_funding_mult.
    """
    ft = funding_df["funding_time_ms"].to_numpy(dtype="int64")
    fr = funding_df["funding_rate"].to_numpy(dtype="float64")
    mp = funding_df["mark_price"].to_numpy(dtype="float64")
    # Replace any missing mark price with NaN-safe handling
    mp_fr = np.where(np.isfinite(mp) & np.isfinite(fr), mp * fr, 0.0)

    n = len(entry_open_ms)
    out = np.zeros(n, dtype="float64")
    starts = np.searchsorted(ft, entry_open_ms, side="left")
    ends = np.searchsorted(ft, exit_open_ms, side="left")
    for idx in range(n):
        s_i, e_i = int(starts[idx]), int(ends[idx])
        if s_i >= e_i or side[idx] == 0 or not np.isfinite(entry_price[idx]) or entry_price[idx] <= 0:
            continue
        cfs = -side[idx] * (mp_fr[s_i:e_i] / entry_price[idx])
        if adverse_funding_mult != 1.0:
            cfs = np.where(cfs < 0.0, cfs * adverse_funding_mult, cfs)
        out[idx] = float(np.sum(cfs))
    return out


def load_symbol_panel(
    symbol: str,
    *,
    tier: Literal["discovery"] = "discovery",
    horizons_h: tuple[int, ...] = (4, 12, 24, 72, 168),
) -> SymbolPanel:
    """Load and build a fully causal 1h Discovery panel for one major symbol."""
    if tier != "discovery":
        raise PermissionError(f"W1-L1 lane strictly restricted to tier='discovery', got {tier!r}")

    with tier1_light_slot(requested_workers=2, timeout_s=300.0):
        perp_5m = load_dev_dataset(
            symbol, "klines", market_type="perp", frame="5m", tier="discovery",
            columns=["open_ms", "open", "high", "low", "close", "volume", "quote_volume"],
        )
        spot_5m = load_dev_dataset(
            symbol, "klines", market_type="spot", frame="5m", tier="discovery",
            columns=["open_ms", "open", "high", "low", "close", "volume", "quote_volume"],
        )
        mark_5m = load_dev_dataset(
            symbol, "mark_klines", market_type="perp", frame="5m", tier="discovery",
            columns=["open_ms", "open", "high", "low", "close"],
        )
        index_5m = load_dev_dataset(
            symbol, "index_klines", market_type="perp", frame="5m", tier="discovery",
            columns=["open_ms", "open", "high", "low", "close"],
        )
        prem_5m = load_dev_dataset(
            symbol, "premium_klines", market_type="perp", frame="5m", tier="discovery",
            columns=["open_ms", "open", "high", "low", "close"],
        )
        funding_raw = load_funding(symbol, tier="discovery")

    funding = build_funding_ledger(funding_raw, mark_5m)

    perp_1h = _resample_ohlcv_to_1h(perp_5m, include_volume=True)
    spot_1h = _resample_ohlcv_to_1h(spot_5m, include_volume=True).rename(
        columns={
            "open": "spot_open", "high": "spot_high", "low": "spot_low", "close": "spot_close",
            "volume": "spot_volume", "quote_volume": "spot_quote_volume",
            "available_ms": "spot_avail_ms", "n_5m": "spot_n5m",
        }
    )
    mark_1h = _resample_ohlcv_to_1h(mark_5m, include_volume=False).rename(
        columns={
            "open": "mark_open", "high": "mark_high", "low": "mark_low", "close": "mark_close",
            "available_ms": "mark_avail_ms", "n_5m": "mark_n5m",
        }
    )
    index_1h = _resample_ohlcv_to_1h(index_5m, include_volume=False).rename(
        columns={
            "open": "index_open", "high": "index_high", "low": "index_low", "close": "index_close",
            "available_ms": "index_avail_ms", "n_5m": "index_n5m",
        }
    )
    prem_1h = _resample_premium_to_1h(prem_5m).rename(columns={"available_ms": "prem_avail_ms"})

    # Causal as-of joins enforcing feature.available_ms <= decision_ms (= perp_1h.available_ms)
    df = perp_1h.sort_values("available_ms").copy()
    df["decision_ms"] = df["available_ms"].astype("int64")

    df = pd.merge_asof(
        df,
        spot_1h[["spot_avail_ms", "spot_open", "spot_close", "spot_quote_volume"]].sort_values("spot_avail_ms"),
        left_on="decision_ms", right_on="spot_avail_ms", direction="backward", tolerance=2 * HOUR_MS,
    )
    df = pd.merge_asof(
        df,
        mark_1h[["mark_avail_ms", "mark_open", "mark_close"]].sort_values("mark_avail_ms"),
        left_on="decision_ms", right_on="mark_avail_ms", direction="backward", tolerance=2 * HOUR_MS,
    )
    df = pd.merge_asof(
        df,
        index_1h[["index_avail_ms", "index_open", "index_close"]].sort_values("index_avail_ms"),
        left_on="decision_ms", right_on="index_avail_ms", direction="backward", tolerance=2 * HOUR_MS,
    )
    df = pd.merge_asof(
        df,
        prem_1h[["prem_avail_ms", "prem_open", "prem_high", "prem_low", "prem_close", "prem_mean", "prem_std"]].sort_values("prem_avail_ms"),
        left_on="decision_ms", right_on="prem_avail_ms", direction="backward", tolerance=2 * HOUR_MS,
    )

    assert_causal_asof(df["decision_ms"], df["spot_avail_ms"], f"{symbol}:spot_1h")
    assert_causal_asof(df["decision_ms"], df["mark_avail_ms"], f"{symbol}:mark_1h")
    assert_causal_asof(df["decision_ms"], df["index_avail_ms"], f"{symbol}:index_1h")
    assert_causal_asof(df["decision_ms"], df["prem_avail_ms"], f"{symbol}:prem_1h")

    # Join last settled funding causally (funding.available_ms <= decision_ms)
    f_join = funding[
        ["available_ms", "funding_time_ms", "funding_rate", "interval_hours_eff", "funding_rate_hourly", "mark_price"]
    ].rename(
        columns={
            "available_ms": "last_fund_avail_ms",
            "funding_time_ms": "last_fund_time_ms",
            "funding_rate": "last_funding_rate",
            "interval_hours_eff": "last_interval_hours",
            "funding_rate_hourly": "last_funding_rate_hourly",
            "mark_price": "last_fund_mark_price",
        }
    ).sort_values("last_fund_avail_ms")

    df = pd.merge_asof(
        df.sort_values("decision_ms"),
        f_join,
        left_on="decision_ms",
        right_on="last_fund_avail_ms",
        direction="backward",
    )
    assert_causal_asof(df["decision_ms"], df["last_fund_avail_ms"], f"{symbol}:funding_asof")

    # Rolling cumulative settled funding over trailing 24h / 72h / 168h (strictly causal)
    ft_arr = funding["available_ms"].to_numpy(dtype="int64")
    fr_arr = funding["funding_rate"].to_numpy(dtype="float64")
    fr_csum = np.concatenate([[0.0], np.cumsum(np.nan_to_num(fr_arr, nan=0.0))])
    dec_arr = df["decision_ms"].to_numpy(dtype="int64")
    idx_hi = np.searchsorted(ft_arr, dec_arr, side="right")  # strictly available_ms <= decision_ms

    for win_h in (24, 72, 168):
        idx_lo = np.searchsorted(ft_arr, dec_arr - win_h * HOUR_MS, side="right")
        df[f"cum_fr_{win_h}h"] = fr_csum[idx_hi] - fr_csum[idx_lo]
        df[f"n_settle_{win_h}h"] = idx_hi - idx_lo

    # Funding streak: consecutive settlements with funding_rate > 1.05bp or < 0bp
    fr_pos_streak = np.zeros(len(fr_arr), dtype="int32")
    fr_neg_streak = np.zeros(len(fr_arr), dtype="int32")
    for i, r in enumerate(fr_arr):
        if r > 0.000105:
            fr_pos_streak[i] = (fr_pos_streak[i - 1] + 1) if i > 0 else 1
        if r < -0.000005:
            fr_neg_streak[i] = (fr_neg_streak[i - 1] + 1) if i > 0 else 1
    df["fr_pos_streak"] = np.where(idx_hi > 0, fr_pos_streak[np.clip(idx_hi - 1, 0, len(fr_arr) - 1)], 0)
    df["fr_neg_streak"] = np.where(idx_hi > 0, fr_neg_streak[np.clip(idx_hi - 1, 0, len(fr_arr) - 1)], 0)

    # Basis features (all strictly at bar close / available_ms == decision_ms)
    df["basis_spot"] = df["close"] / df["spot_close"] - 1.0
    df["basis_index"] = df["close"] / df["index_close"] - 1.0
    df["basis_mark_index"] = df["mark_close"] / df["index_close"] - 1.0
    df["spot_index_diff"] = df["spot_close"] / df["index_close"] - 1.0

    # Real-time causal Binance implied funding rate:
    # Binance funding = clamp(interest_rate - avg_premium, -0.0005, +0.0005) + avg_premium
    # where interest_rate = 0.0001 (1bp per 8h, scaled for interval_hours)
    # Using trailing 8h average of prem_mean (causal rolling 8h)
    prem_8h_twap = df["prem_mean"].rolling(8, min_periods=2).mean()
    ir = 0.0001 * (df["last_interval_hours"].fillna(8.0) / 8.0)
    df["prem_twap_8h"] = prem_8h_twap
    df["implied_fr_8h"] = prem_8h_twap + np.clip(ir - prem_8h_twap, -0.0005, 0.0005)

    # Exact time since last funding settlement & hours to next expected settlement (causal)
    # Note: Binance 8h settlements occur at 00:00, 08:00, 16:00 UTC.
    # Use UTC hour of bar close (= decision_ms) and last_interval_hours.
    dt_open = pd.to_datetime(df["open_ms"], unit="ms", utc=True)
    dt_dec = pd.to_datetime(df["decision_ms"], unit="ms", utc=True)
    df["year"] = dt_open.dt.year.astype("int32")
    df["utc_hour"] = dt_dec.dt.hour.astype("int32")
    iv = df["last_interval_hours"].fillna(8.0).clip(lower=1.0).astype("int32")
    df["hours_to_settle"] = (iv - (df["utc_hour"] % iv)) % iv
    # When utc_hour % iv == 0, decision_ms is right AT the settlement boundary (0h after / iv hours to next)
    df["hours_since_settle"] = df["utc_hour"] % iv

    # Realized hourly vol (causal 72h & 168h std of 1h log returns)
    log_ret_1h = np.log(df["close"] / df["close"].shift(1))
    df["ret_1h"] = df["close"] / df["close"].shift(1) - 1.0
    df["vol_72h"] = log_ret_1h.rolling(72, min_periods=24).std()
    df["vol_168h"] = log_ret_1h.rolling(168, min_periods=48).std()

    # Execution price at k+1 open (strictly open_ms[k+1] >= decision_ms[k])
    next_open = df["open"].shift(-1)
    next_open_ms = df["open_ms"].shift(-1)
    # Verify continuity: only valid if next bar opens within 2h of decision_ms (no giant gap)
    valid_next = next_open_ms.notna() & (next_open_ms >= df["decision_ms"]) & ((next_open_ms - df["decision_ms"]) <= HOUR_MS)
    df["exec_open_price"] = np.where(valid_next, next_open, np.nan)
    df["exec_open_ms"] = np.where(valid_next, next_open_ms, np.nan)

    # Precompute causal forward returns for L1 scan: entry at k+1 open, exit at k+1+H open
    exec_p = df["exec_open_price"].to_numpy(dtype="float64")
    exec_t = np.nan_to_num(df["exec_open_ms"].to_numpy(dtype="float64"), nan=-1.0).astype("int64")
    ones = np.ones(len(df), dtype="float64")

    for h in horizons_h:
        exit_p = df["open"].shift(-(1 + h)).to_numpy(dtype="float64")
        exit_t_raw = df["open_ms"].shift(-(1 + h)).to_numpy(dtype="float64")
        valid_h = (
            np.isfinite(exec_p) & np.isfinite(exit_p) & np.isfinite(exit_t_raw)
            & (exec_t > 0)
            & ((exit_t_raw - exec_t) == h * HOUR_MS)
        )
        price_ret = np.where(valid_h, exit_p / exec_p - 1.0, np.nan)
        exit_t = np.where(valid_h, exit_t_raw, exec_t).astype("int64")
        # Funding cashflow for a +1 (LONG) position over [exec_t, exit_t)
        fund_long = compute_exact_funding_return(
            exec_t, exit_t, np.where(valid_h, exec_p, 1.0), np.where(valid_h, ones, 0.0), funding
        )
        fund_long = np.where(valid_h, fund_long, np.nan)
        df[f"fwd_price_ret_{h}h"] = price_ret
        df[f"fwd_fund_long_{h}h"] = fund_long
        df[f"fwd_tot_long_{h}h"] = price_ret + fund_long
        # For a SHORT (-1) position: total return = -price_ret - fund_long
        df[f"fwd_tot_short_{h}h"] = -(price_ret + fund_long)

    return SymbolPanel(symbol=symbol, bars_1h=df.reset_index(drop=True), funding=funding)
