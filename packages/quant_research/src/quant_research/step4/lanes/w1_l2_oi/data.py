"""Causal Discovery-only data loader and feature builder for W1-L2-OI (FAM-02).

Hard Physics & Causality Contract:
- Loads EXCLUSIVELY via quant_research.step4.dev_loader with tier='discovery' (2021-12..2024-12).
- Wraps loads in compute_gate.tier1_light_slot + pinned_thread_env(1).
- Enforces feature.available_ms + extra_oi_latency_ms <= decision_ms on ALL as-of joins.
- Never forward-fills stale OI rows beyond max_oi_stale_ms (default 3_600_000 ms).
- Funding mark_price is 100% null -> ALWAYS joins mark_klines.
"""
from __future__ import annotations

from typing import Literal

import numpy as np
import pandas as pd
from quant_research.step4.compute_gate import pinned_thread_env, tier1_light_slot
from quant_research.step4.dev_loader import (
    load_dev_dataset,
    load_funding,
    load_open_interest,
)

SYMBOLS: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
MS_PER_HOUR: int = 3_600_000
MS_PER_BAR: dict[str, int] = {"1h": MS_PER_HOUR, "4h": 4 * MS_PER_HOUR}

OI_VALUE_COLS: tuple[str, ...] = (
    "sum_open_interest",
    "sum_open_interest_value",
    "count_toptrader_long_short_ratio",
    "sum_toptrader_long_short_ratio",
    "count_long_short_ratio",
    "sum_taker_long_short_vol_ratio",
)


def resample_klines_5m(kl5: pd.DataFrame, freq: Literal["1h", "4h"] = "1h") -> pd.DataFrame:
    """Resample 5m klines to exact UTC-aligned 1h or 4h bars with causal decision_ms."""
    bar_ms = MS_PER_BAR[freq]
    df = kl5.sort_values("open_ms").copy()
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
        taker_sell_volume=("taker_sell_volume", "sum"),
        taker_buy_quote_volume=("taker_buy_quote_volume", "sum"),
        taker_sell_quote_volume=("taker_sell_quote_volume", "sum"),
        n_5m=("open_ms", "count"),
        max_5m_avail_ms=("available_ms", "max"),
    ).reset_index()

    agg["decision_ms"] = agg["bar_open_ms"] + bar_ms
    agg["available_ms"] = agg["decision_ms"]
    assert (agg["max_5m_avail_ms"] <= agg["decision_ms"]).all(), "Resample causality violation"
    agg["bar_ts"] = pd.to_datetime(agg["bar_open_ms"], unit="ms", utc=True)
    agg["decision_ts"] = pd.to_datetime(agg["decision_ms"], unit="ms", utc=True)
    agg["year"] = agg["decision_ts"].dt.year
    # Causal next-bar execution open (k+1 open >= decision_ms)
    agg["next_open_ms"] = agg["bar_open_ms"].shift(-1)
    agg["next_open"] = agg["open"].shift(-1)
    valid_next = agg["next_open_ms"].notna()
    assert (agg.loc[valid_next, "next_open_ms"] >= agg.loc[valid_next, "decision_ms"]).all(), (
        "k+1 open_ms < decision_ms causality violation"
    )
    return agg


def attach_oi_asof(
    bars: pd.DataFrame,
    oi_5m: pd.DataFrame,
    *,
    extra_oi_latency_ms: int = 0,
    max_oi_stale_ms: int = 3_600_000,
) -> pd.DataFrame:
    """Causally join 5m OI metrics onto bar decision_ms enforcing eff_avail_ms <= decision_ms.

    Each OI column is joined with explicit staleness checking so missing periods (e.g. 2022
    top-trader L/S nulls) are NEVER forward-filled across months.
    """
    out = bars.sort_values("decision_ms").reset_index(drop=True).copy()
    oi = oi_5m.sort_values("available_ms").copy()
    oi["eff_oi_avail_ms"] = oi["available_ms"].astype("int64") + int(extra_oi_latency_ms)

    # Clean zero/non-positive glitch rows in OI & ratio columns BEFORE as-of join
    for col in OI_VALUE_COLS:
        if col in oi.columns:
            oi.loc[pd.to_numeric(oi[col], errors="coerce") <= 0.0, col] = np.nan

    # First join core OI timestamps & base OI cols (filter positive rows so 0.0 glitches are skipped)
    base_cols = ["eff_oi_avail_ms", "create_time_ms", "available_ms", "sum_open_interest", "sum_open_interest_value"]
    base_oi = oi.loc[oi["sum_open_interest"].notna() & oi["sum_open_interest_value"].notna(), base_cols].rename(
        columns={"available_ms": "oi_raw_avail_ms", "create_time_ms": "oi_create_time_ms"}
    )
    merged = pd.merge_asof(
        out,
        base_oi,
        left_on="decision_ms",
        right_on="eff_oi_avail_ms",
        direction="backward",
        tolerance=max_oi_stale_ms + int(extra_oi_latency_ms),
    )
    valid = merged["eff_oi_avail_ms"].notna()
    assert (merged.loc[valid, "eff_oi_avail_ms"] <= merged.loc[valid, "decision_ms"]).all(), (
        "OI causal join violated eff_oi_avail_ms <= decision_ms"
    )

    # Join each potentially-null ratio column separately on non-null rows with strict tolerance
    ratio_cols = [
        "count_toptrader_long_short_ratio",
        "sum_toptrader_long_short_ratio",
        "count_long_short_ratio",
        "sum_taker_long_short_vol_ratio",
    ]
    for col in ratio_cols:
        sub = oi.loc[oi[col].notna(), ["eff_oi_avail_ms", col]].copy()
        sub = sub.rename(columns={"eff_oi_avail_ms": f"_{col}_avail_ms"})
        m = pd.merge_asof(
            merged[["decision_ms"]],
            sub,
            left_on="decision_ms",
            right_on=f"_{col}_avail_ms",
            direction="backward",
            tolerance=max_oi_stale_ms + int(extra_oi_latency_ms),
        )
        v = m[f"_{col}_avail_ms"].notna()
        assert (m.loc[v, f"_{col}_avail_ms"] <= m.loc[v, "decision_ms"]).all(), (
            f"OI ratio {col} causality violation"
        )
        merged[col] = m[col].values

    return merged


def build_funding_events(
    fn: pd.DataFrame,
    mk_5m: pd.DataFrame,
) -> pd.DataFrame:
    """Join funding settlement events with mark_klines open/close (since funding.mark_price is 100% null)."""
    f = fn.sort_values("funding_time_ms").copy()
    mk = mk_5m[["open_ms", "open", "close", "available_ms"]].sort_values("open_ms").copy()
    # At funding_time_ms (e.g., 08:00:00), mark price is the 5m mark_kline opening at 08:00:00 (or preceding close)
    m = pd.merge_asof(
        f[["funding_time_ms", "available_ms", "funding_rate", "interval_hours"]],
        mk.rename(columns={"open_ms": "mk_open_ms", "open": "mk_open", "close": "mk_close", "available_ms": "mk_avail_ms"}),
        left_on="funding_time_ms",
        right_on="mk_open_ms",
        direction="nearest",
        tolerance=300_000,
    )
    m["mark_px"] = np.where(m["mk_open_ms"] == m["funding_time_ms"], m["mk_open"], m["mk_close"])
    return m


def load_raw_symbol_discovery(symbol: str) -> dict[str, pd.DataFrame]:
    """Load raw 5m klines, mark_klines, oi_metrics, and funding for one symbol (tier='discovery' ONLY)."""
    with pinned_thread_env(1), tier1_light_slot(requested_workers=2, timeout_s=300.0):
        kl5 = load_dev_dataset(
            symbol,
            "klines",
            market_type="perp",
            frame="5m",
            tier="discovery",
            columns=[
                "open_ms",
                "open",
                "high",
                "low",
                "close",
                "volume",
                "quote_volume",
                "trade_count",
                "taker_buy_volume",
                "taker_sell_volume",
                "taker_buy_quote_volume",
                "taker_sell_quote_volume",
            ],
        )
        mk5 = load_dev_dataset(
            symbol,
            "mark_klines",
            market_type="perp",
            frame="5m",
            tier="discovery",
            columns=["open_ms", "open", "close"],
        )
        oi5 = load_open_interest(
            symbol,
            tier="discovery",
            columns=[
                "create_time_ms",
                "sum_open_interest",
                "sum_open_interest_value",
                "count_toptrader_long_short_ratio",
                "sum_toptrader_long_short_ratio",
                "count_long_short_ratio",
                "sum_taker_long_short_vol_ratio",
            ],
        )
        fn = load_funding(
            symbol,
            tier="discovery",
            columns=["funding_time_ms", "funding_rate", "interval_hours", "mark_price"],
        )
    return {"kl5": kl5, "mk5": mk5, "oi5": oi5, "fn": fn}


def add_oi_features(df: pd.DataFrame, freq: Literal["1h", "4h"] = "1h") -> pd.DataFrame:
    """Compute purely causal OI, positioning, leverage-to-liquidity, and flow features."""
    out = df.copy()
    bph = 1 if freq == "1h" else 0.25  # bars per hour
    def hb(hours: int) -> int:
        return max(1, round(hours * bph))

    c = out["close"].astype("float64")
    oi = out["sum_open_interest"].astype("float64")
    oiv = out["sum_open_interest_value"].astype("float64")
    qv = out["quote_volume"].astype("float64")

    # Log price returns and log OI changes (coin-denominated so price doesn't distort OI)
    for h in (1, 4, 12, 24, 72, 168):
        n = hb(h)
        out[f"ret_{h}h"] = np.log(c / c.shift(n))
        out[f"d_oi_{h}h"] = np.log(oi / oi.shift(n))
        out[f"d_oiv_{h}h"] = np.log(oiv / oiv.shift(n))

    # Realized volatility (hourly log return std over 7d = 168h, causal)
    bar_ret = np.log(c / c.shift(1))
    out["rvol_7d"] = bar_ret.rolling(hb(168), min_periods=hb(48)).std() * np.sqrt(hb(24))  # daily vol
    out["rvol_30d"] = bar_ret.rolling(hb(720), min_periods=hb(168)).std() * np.sqrt(hb(24))

    # Rolling z-scores over 30d (720h) lookback, causal
    w30 = hb(720)
    mp30 = hb(168)
    for col in ("d_oi_4h", "d_oi_12h", "d_oi_24h", "d_oi_72h", "ret_4h", "ret_12h", "ret_24h", "ret_72h"):
        mu = out[col].rolling(w30, min_periods=mp30).mean()
        sd = out[col].rolling(w30, min_periods=mp30).std()
        out[f"z_{col}"] = (out[col] - mu) / sd.replace(0.0, np.nan)

    # OI level z-score vs 30d rolling window (detrended crowding level)
    log_oi = np.log(oi.replace(0.0, np.nan))
    out["z_oi_level_30d"] = (
        (log_oi - log_oi.rolling(w30, min_periods=mp30).mean())
        / log_oi.rolling(w30, min_periods=mp30).std().replace(0.0, np.nan)
    )
    out["oi_vel_accel"] = out["d_oi_24h"] - out["d_oi_72h"] / 3.0

    # Global account count L/S ratio (retail crowding proxy)
    log_clsr = np.log(out["count_long_short_ratio"].replace(0.0, np.nan))
    out["log_clsr"] = log_clsr
    out["z_clsr_30d"] = (
        (log_clsr - log_clsr.rolling(w30, min_periods=mp30).mean())
        / log_clsr.rolling(w30, min_periods=mp30).std().replace(0.0, np.nan)
    )
    out["d_clsr_24h"] = log_clsr - log_clsr.shift(hb(24))
    out["d_clsr_72h"] = log_clsr - log_clsr.shift(hb(72))

    # Top-trader position & count L/S ratios ("smart vs retail" divergence)
    log_top_pos = np.log(out["sum_toptrader_long_short_ratio"].replace(0.0, np.nan))
    log_top_cnt = np.log(out["count_toptrader_long_short_ratio"].replace(0.0, np.nan))
    out["log_top_pos"] = log_top_pos
    out["log_top_cnt"] = log_top_cnt
    out["smart_vs_retail"] = log_top_pos - log_clsr
    out["top_pos_vs_cnt"] = log_top_pos - log_top_cnt
    for col in ("smart_vs_retail", "top_pos_vs_cnt", "log_top_pos"):
        mu = out[col].rolling(w30, min_periods=mp30).mean()
        sd = out[col].rolling(w30, min_periods=mp30).std()
        out[f"z_{col}_30d"] = (out[col] - mu) / sd.replace(0.0, np.nan)
    out["d_smart_vs_retail_24h"] = out["smart_vs_retail"] - out["smart_vs_retail"].shift(hb(24))
    out["d_smart_vs_retail_72h"] = out["smart_vs_retail"] - out["smart_vs_retail"].shift(hb(72))

    # Leverage-to-Liquidity ratio: OI USD / rolling 24h & 72h quote_volume
    qv_24h = qv.rolling(hb(24), min_periods=hb(12)).sum()
    qv_72h = qv.rolling(hb(72), min_periods=hb(24)).sum() / 3.0
    out["lev_to_liq_24h"] = oiv / qv_24h.replace(0.0, np.nan)
    out["lev_to_liq_72h"] = oiv / qv_72h.replace(0.0, np.nan)
    log_l2l = np.log(out["lev_to_liq_24h"].replace(0.0, np.nan))
    out["log_lev_to_liq"] = log_l2l
    out["z_lev_to_liq_30d"] = (
        (log_l2l - log_l2l.rolling(w30, min_periods=mp30).mean())
        / log_l2l.rolling(w30, min_periods=mp30).std().replace(0.0, np.nan)
    )

    # Taker flow imbalance from klines (100% populated) & OI taker L/S vol ratio
    net_taker_q = out["taker_buy_quote_volume"] - out["taker_sell_quote_volume"]
    out["taker_imb_24h"] = (
        net_taker_q.rolling(hb(24), min_periods=hb(12)).sum()
        / qv.rolling(hb(24), min_periods=hb(12)).sum().replace(0.0, np.nan)
    )
    out["taker_imb_4h"] = (
        net_taker_q.rolling(hb(4), min_periods=hb(2)).sum()
        / qv.rolling(hb(4), min_periods=hb(2)).sum().replace(0.0, np.nan)
    )
    out["z_taker_imb_24h"] = (
        (out["taker_imb_24h"] - out["taker_imb_24h"].rolling(w30, min_periods=mp30).mean())
        / out["taker_imb_24h"].rolling(w30, min_periods=mp30).std().replace(0.0, np.nan)
    )

    # Causal forward execution returns: enter at k+1 open, exit at k+1+H open
    # Check exact timestamp alignment so gaps never create phantom horizon jumps
    bar_ms = MS_PER_BAR[freq]
    for h in (4, 12, 24, 72, 168):
        n = hb(h)
        entry_px = out["next_open"]
        exit_px = out["next_open"].shift(-n)
        entry_ms = out["next_open_ms"]
        exit_ms = out["next_open_ms"].shift(-n)
        # Require exit timestamp to match expected horizon within 1 bar tolerance
        expected_dt = n * bar_ms
        valid_dt = (exit_ms - entry_ms).between(expected_dt - bar_ms, expected_dt + bar_ms)
        fwd = np.where(valid_dt & (entry_px > 0), (exit_px - entry_px) / entry_px, np.nan)
        out[f"fwd_ret_{h}h"] = fwd

    return out
