"""Causal price-action, pullback exhaustion, reclaim, and conditioning features.

Every feature at row index t uses strictly information available at or before decision_ms[t].
"""

from __future__ import annotations

import numpy as np
import pandas as pd


def _wilder_ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(alpha=1.0 / max(1, int(period)), adjust=False, min_periods=period).mean()


def _compute_rsi(close: pd.Series, period: int) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = _wilder_ema(gain, period)
    avg_loss = _wilder_ema(loss, period)
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    return rsi.where(avg_loss > 0.0, 100.0).where(avg_gain.notna() & avg_loss.notna(), np.nan)


def _compute_adx(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    period: int,
) -> tuple[pd.Series, pd.Series, pd.Series]:
    prev_close = close.shift(1)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    up_move = high - high.shift(1)
    down_move = low.shift(1) - low
    plus_dm = up_move.where((up_move > down_move) & (up_move > 0.0), 0.0)
    minus_dm = down_move.where((down_move > up_move) & (down_move > 0.0), 0.0)

    atr = _wilder_ema(tr, period)
    plus_di = 100.0 * _wilder_ema(plus_dm, period) / atr.replace(0.0, np.nan)
    minus_di = 100.0 * _wilder_ema(minus_dm, period) / atr.replace(0.0, np.nan)
    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0.0, np.nan)
    adx = _wilder_ema(dx, period)
    return adx, plus_di, minus_di


def add_price_action_features(panel: pd.DataFrame, bar_hours: int) -> pd.DataFrame:
    """Attach purely causal multi-timeframe structural trend, pullback, reclaim & context features."""
    df = panel.copy()
    bpd = max(1, round(24 / bar_hours))  # 24 for 1h, 6 for 4h

    open_ = df["open"].astype("float64")
    high = df["high"].astype("float64")
    low = df["low"].astype("float64")
    close = df["close"].astype("float64")
    prev_close = close.shift(1)

    # True Range & ATR (24h and 72h)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr_24h = _wilder_ema(tr, max(2, bpd))
    atr_72h = _wilder_ema(tr, max(4, 3 * bpd))
    df["atr_24h"] = atr_24h
    df["atr_72h"] = atr_72h
    df["atr_24h_pct"] = atr_24h / close.replace(0.0, np.nan)

    # 1) Multi-day structural trend & chop filters (5d, 10d, 14d)
    ema_12h = close.ewm(span=max(2, round(12 / bar_hours)), adjust=False).mean()
    ema_24h = close.ewm(span=max(3, bpd), adjust=False).mean()
    ema_3d = close.ewm(span=3 * bpd, adjust=False).mean()
    ema_5d = close.ewm(span=5 * bpd, adjust=False).mean()
    ema_10d = close.ewm(span=10 * bpd, adjust=False).mean()
    ema_14d = close.ewm(span=14 * bpd, adjust=False).mean()

    df["ema_12h"] = ema_12h
    df["ema_24h"] = ema_24h
    df["ema_3d"] = ema_3d
    df["ema_5d"] = ema_5d
    df["ema_10d"] = ema_10d
    df["ema_14d"] = ema_14d

    df["ema_spread_5_14_atr"] = (ema_5d - ema_14d) / atr_24h.replace(0.0, np.nan)
    df["ema_slope_5d_2d"] = (ema_5d - ema_5d.shift(2 * bpd)) / atr_24h.replace(0.0, np.nan)
    df["ema_slope_10d_3d"] = (ema_10d - ema_10d.shift(3 * bpd)) / atr_24h.replace(0.0, np.nan)

    # Kaufman Efficiency Ratio (7d and 10d)
    abs_diff = close.diff().abs()
    for days in (7, 10):
        w = days * bpd
        path = abs_diff.rolling(w, min_periods=w).sum().replace(0.0, np.nan)
        net = close - close.shift(w)
        df[f"er_{days}d"] = net.abs() / path
        df[f"dir_er_{days}d"] = net / path

    # Directional Movement / ADX (7d equivalent)
    adx_period = 14 if bar_hours == 4 else 42  # 56h on 4h, 42h on 1h
    adx_slow_period = 42 if bar_hours == 4 else 120  # 7d on 4h, 5d on 1h
    adx_f, dip_f, dim_f = _compute_adx(high, low, close, adx_period)
    adx_s, dip_s, dim_s = _compute_adx(high, low, close, adx_slow_period)
    df["adx_fast"] = adx_f
    df["di_plus_fast"] = dip_f
    df["di_minus_fast"] = dim_f
    df["adx_slow"] = adx_s
    df["di_plus_slow"] = dip_s
    df["di_minus_slow"] = dim_s

    # Donchian Structural Channels (10d and 14d)
    for days in (10, 14):
        w = days * bpd
        d_hi = high.rolling(w, min_periods=w).max()
        d_lo = low.rolling(w, min_periods=w).min()
        d_mid = 0.5 * (d_hi + d_lo)
        d_rng = (d_hi - d_lo).replace(0.0, np.nan)
        df[f"don_hi_{days}d"] = d_hi
        df[f"don_lo_{days}d"] = d_lo
        df[f"don_mid_{days}d"] = d_mid
        df[f"don_pos_{days}d"] = (close - d_lo) / d_rng
        df[f"don_mid_slope_{days}d"] = (d_mid - d_mid.shift(2 * bpd)) / atr_24h.replace(0.0, np.nan)

    # 2) Counter-trend pullback exhaustion (4h - 48h)
    w_12h = max(2, round(12 / bar_hours))
    w_24h = max(3, bpd)
    w_36h = max(4, round(36 / bar_hours))
    w_48h = max(6, 2 * bpd)

    hh_48h_prev = high.shift(1).rolling(w_48h, min_periods=w_24h).max()
    ll_48h_prev = low.shift(1).rolling(w_48h, min_periods=w_24h).min()
    df["pb_down_atr_48h"] = (hh_48h_prev - low) / atr_24h.replace(0.0, np.nan)
    df["pb_up_atr_48h"] = (high - ll_48h_prev) / atr_24h.replace(0.0, np.nan)
    df["pb_down_atr_recent"] = df["pb_down_atr_48h"].rolling(w_12h, min_periods=1).max()
    df["pb_up_atr_recent"] = df["pb_up_atr_48h"].rolling(w_12h, min_periods=1).max()

    # Pullback distance below/above 24h EMA in ATRs
    df["dist_ema24h_atr"] = (close - ema_24h) / atr_24h.replace(0.0, np.nan)
    df["min_dist_ema24h_12h"] = df["dist_ema24h_atr"].rolling(w_12h, min_periods=1).min()
    df["max_dist_ema24h_12h"] = df["dist_ema24h_atr"].rolling(w_12h, min_periods=1).max()

    # Pullback z-score vs 36h mean
    ma_36h = close.rolling(w_36h, min_periods=w_24h).mean()
    sd_36h = close.rolling(w_36h, min_periods=w_24h).std().replace(0.0, np.nan)
    df["z_pb_36h"] = (close - ma_36h) / sd_36h
    df["z_pb_36h_min_12h"] = df["z_pb_36h"].rolling(w_12h, min_periods=1).min()
    df["z_pb_36h_max_12h"] = df["z_pb_36h"].rolling(w_12h, min_periods=1).max()

    # Short-horizon RSI
    df["rsi_14"] = _compute_rsi(close, 14)
    df["rsi_14_min_12h"] = df["rsi_14"].rolling(w_12h, min_periods=1).min()
    df["rsi_14_max_12h"] = df["rsi_14"].rolling(w_12h, min_periods=1).max()
    df["rsi_24h"] = _compute_rsi(close, max(6, bpd))
    df["rsi_24h_min_12h"] = df["rsi_24h"].rolling(w_12h, min_periods=1).min()
    df["rsi_24h_max_12h"] = df["rsi_24h"].rolling(w_12h, min_periods=1).max()

    # 3) Bar-momentum reclaim triggers
    bar_rng = (high - low).replace(0.0, np.nan)
    df["clv"] = ((close - low) / bar_rng).fillna(0.5)
    df["bar_ret"] = close / open_.replace(0.0, np.nan) - 1.0
    body_lo = np.minimum(open_, close)
    body_hi = np.maximum(open_, close)
    df["lower_wick_ratio"] = ((body_lo - low) / bar_rng).fillna(0.0)
    df["upper_wick_ratio"] = ((high - body_hi) / bar_rng).fillna(0.0)

    df["reclaim_prev_hi"] = (close > high.shift(1)) & (close > open_)
    df["reject_prev_lo"] = (close < low.shift(1)) & (close < open_)
    df["reclaim_ema12h"] = (close > ema_12h) & (close.shift(1) <= ema_12h.shift(1))
    df["reject_ema12h"] = (close < ema_12h) & (close.shift(1) >= ema_12h.shift(1))
    df["reclaim_ema24h"] = (close > ema_24h) & (close.shift(1) <= ema_24h.shift(1))
    df["reject_ema24h"] = (close < ema_24h) & (close.shift(1) >= ema_24h.shift(1))
    df["bull_wick_reclaim"] = (df["lower_wick_ratio"] >= 0.35) & (df["clv"] >= 0.60) & (close > open_)
    df["bear_wick_reject"] = (df["upper_wick_ratio"] >= 0.35) & (df["clv"] <= 0.40) & (close < open_)

    # 4) Causal conditioning features
    # 4a) 24-sym PIT breadth
    if "pct_pos_ret_4h" in df.columns:
        df["breadth_4h_min_12h"] = df["pct_pos_ret_4h"].rolling(w_12h, min_periods=1).min()
        df["breadth_4h_max_12h"] = df["pct_pos_ret_4h"].rolling(w_12h, min_periods=1).max()
    if "pct_pos_ret_24h" in df.columns:
        df["breadth_24h_min_12h"] = df["pct_pos_ret_24h"].rolling(w_12h, min_periods=1).min()
        df["breadth_24h_max_12h"] = df["pct_pos_ret_24h"].rolling(w_12h, min_periods=1).max()

    # 4b) Retail crowd positioning (count_long_short_ratio) - strictly causal 14d z-score
    if "count_long_short_ratio" in df.columns:
        log_lsr = np.log(df["count_long_short_ratio"].where(df["count_long_short_ratio"] > 0.0))
        w_14d = 14 * bpd
        lsr_m = log_lsr.rolling(w_14d, min_periods=3 * bpd).mean()
        lsr_s = log_lsr.rolling(w_14d, min_periods=3 * bpd).std().replace(0.0, np.nan)
        df["lsr_z_14d"] = (log_lsr - lsr_m) / lsr_s
        df["lsr_chg_24h"] = log_lsr - log_lsr.shift(w_24h)

    # 4c) Spot absorption (spot buy ratio minus perp buy ratio, z-scored over 14d)
    if "spot_volume" in df.columns and "spot_taker_buy_volume" in df.columns:
        perp_buy_share = df["taker_buy_volume"] / df["volume"].replace(0.0, np.nan)
        spot_buy_share = df["spot_taker_buy_volume"] / df["spot_volume"].replace(0.0, np.nan)
        absorb_raw = (spot_buy_share - perp_buy_share).rolling(w_12h, min_periods=1).mean()
        w_14d = 14 * bpd
        ab_m = absorb_raw.rolling(w_14d, min_periods=3 * bpd).mean()
        ab_s = absorb_raw.rolling(w_14d, min_periods=3 * bpd).std().replace(0.0, np.nan)
        df["spot_absorb_12h"] = absorb_raw
        df["spot_absorb_z_14d"] = (absorb_raw - ab_m) / ab_s

    return df
