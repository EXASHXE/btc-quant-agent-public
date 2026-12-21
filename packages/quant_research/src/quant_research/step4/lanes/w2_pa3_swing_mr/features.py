"""Strictly causal feature engineering for FAM-07 / W2-PA3 Swing / Range & Post-Capitulation MR.

Every feature at row k depends EXCLUSIVELY on bars <= k (available at decision_ms[k]).
Zero centered windows, zero future highs/lows, zero peeking.
"""

from __future__ import annotations

import numpy as np
import pandas as pd


def _safe_div(num: pd.Series, den: pd.Series) -> pd.Series:
    return num / den.replace(0.0, np.nan)


def _rolling_vwap(df: pd.DataFrame, window: int) -> pd.Series:
    qvol = df["quote_volume"].rolling(window, min_periods=max(2, window // 2)).sum()
    vol = df["volume"].rolling(window, min_periods=max(2, window // 2)).sum()
    return _safe_div(qvol, vol)


def _true_range_pct(df: pd.DataFrame) -> pd.Series:
    prev_c = df["close"].shift(1)
    tr = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - prev_c).abs(),
            (df["low"] - prev_c).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return _safe_div(tr, prev_c)


def _efficiency_ratio(close: pd.Series, window: int) -> pd.Series:
    """Kaufman Efficiency Ratio in [0, 1]: 0 = pure chop/range, 1 = straight trend."""
    net_move = (close - close.shift(window)).abs()
    path = close.diff().abs().rolling(window, min_periods=max(2, window // 2)).sum()
    return _safe_div(net_move, path)


def _choppiness_index(df: pd.DataFrame, window: int) -> pd.Series:
    """Causal Choppiness Index (0..100): high (>55-60) = range/chop, low (<38) = trend."""
    prev_c = df["close"].shift(1)
    tr = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - prev_c).abs(),
            (df["low"] - prev_c).abs(),
        ],
        axis=1,
    ).max(axis=1)
    tr_sum = tr.rolling(window, min_periods=max(2, window // 2)).sum()
    hi = df["high"].rolling(window, min_periods=max(2, window // 2)).max()
    lo = df["low"].rolling(window, min_periods=max(2, window // 2)).min()
    rng = (hi - lo).replace(0.0, np.nan)
    ratio = (tr_sum / rng).clip(lower=1.0)
    return 100.0 * np.log10(ratio) / np.log10(float(window))


def compute_swing_mr_features(bars: pd.DataFrame, *, bar_hours: int = 1) -> pd.DataFrame:
    """Compute all causal Range-Regime, Post-Capitulation, Failed-Break, Exhaustion, and OI/Breadth features."""
    bh = int(bar_hours)
    if bh not in (1, 4):
        raise ValueError(f"Unsupported bar_hours={bh}; expected 1 or 4")

    def _b(hours: int) -> int:
        return max(1, hours // bh)

    close = bars["close"]
    high = bars["high"]
    low = bars["low"]
    open_ = bars["open"]
    log_c = np.log(close.clip(lower=1e-12))

    f: dict[str, pd.Series] = {}

    # --- 1. Multi-horizon returns & causal vol-normalized z-scores ---
    f["ret_1bar"] = close.pct_change(1)
    f["log_ret_1bar"] = log_c.diff(1)
    for h in (4, 8, 12, 24, 48, 72, 168, 336, 720):
        w = _b(h)
        f[f"ret_{h}h"] = close.pct_change(w)

    vol_168 = f["log_ret_1bar"].rolling(_b(168), min_periods=_b(48)).std()
    vol_336 = f["log_ret_1bar"].rolling(_b(336), min_periods=_b(72)).std()
    f["vol_168h_daily"] = vol_168 * np.sqrt(24.0 / bh)
    f["vol_336h_daily"] = vol_336 * np.sqrt(24.0 / bh)

    for h in (12, 24, 72):
        w = _b(h)
        base_vol = vol_336.shift(w).fillna(vol_336)
        denom = base_vol * np.sqrt(float(w))
        f[f"ret_{h}h_z"] = _safe_div(log_c - log_c.shift(w), denom)
        f[f"ret_{h}h_z_now"] = _safe_div(log_c - log_c.shift(w), vol_336 * np.sqrt(float(w)))

    # --- 2. Range / Trend Regime Detectors (STRICTLY CAUSAL) ---
    f["er_48h"] = _efficiency_ratio(close, _b(48))
    f["er_72h"] = _efficiency_ratio(close, _b(72))
    f["er_168h"] = _efficiency_ratio(close, _b(168))
    f["er_336h"] = _efficiency_ratio(close, _b(336))
    f["chop_72h"] = _choppiness_index(bars, _b(72))
    f["chop_168h"] = _choppiness_index(bars, _b(168))

    f["trend_z_168h"] = _safe_div(log_c - log_c.shift(_b(168)), vol_168 * np.sqrt(float(_b(168))))
    f["trend_z_336h"] = _safe_div(log_c - log_c.shift(_b(336)), vol_336 * np.sqrt(float(_b(336))))

    tr_pct = _true_range_pct(bars)
    f["tr_pct"] = tr_pct
    f["atr_4h"] = tr_pct.rolling(_b(4), min_periods=1).mean()
    f["atr_12h"] = tr_pct.rolling(_b(12), min_periods=max(1, _b(4))).mean()
    f["atr_24h"] = tr_pct.rolling(_b(24), min_periods=max(2, _b(12))).mean()
    f["atr_72h"] = tr_pct.rolling(_b(72), min_periods=max(3, _b(24))).mean()
    f["atr_168h"] = tr_pct.rolling(_b(168), min_periods=max(6, _b(48))).mean()
    f["atr_ratio_24_168"] = _safe_div(f["atr_24h"], f["atr_168h"])
    f["atr_ratio_12_168"] = _safe_div(f["atr_12h"], f["atr_168h"])
    f["atr_max_24h"] = f["atr_4h"].rolling(_b(24), min_periods=1).max()
    f["atr_contract_4_24"] = _safe_div(f["atr_4h"], f["atr_max_24h"])

    # --- 3. Rolling VWAP / Keltner / Bollinger Bands ---
    for h in (48, 72, 168, 336, 720):
        w = _b(h)
        vwap = _rolling_vwap(bars, w)
        ema = close.ewm(span=w, adjust=False, min_periods=max(2, w // 2)).mean()
        sd = close.rolling(w, min_periods=max(2, w // 2)).std()
        f[f"vwap_{h}h"] = vwap
        f[f"ema_{h}h"] = ema
        f[f"z_vwap_{h}h"] = _safe_div(close - vwap, sd)
        f[f"z_ema_{h}h"] = _safe_div(close - ema, sd)
        atr_h = tr_pct.rolling(w, min_periods=max(2, w // 2)).mean()
        f[f"kelt_{h}h"] = _safe_div((close - ema) / ema, atr_h * np.sqrt(float(w) / 12.0))

    # Band re-entry (rejection back inside after piercing outer band)
    for h in (72, 168):
        z = f[f"z_vwap_{h}h"]
        z_min_12 = z.shift(1).rolling(_b(12), min_periods=1).min()
        z_max_12 = z.shift(1).rolling(_b(12), min_periods=1).max()
        f[f"z_vwap_{h}h_reenter_low"] = ((z_min_12 < -2.0) & (z > -1.3) & (z < 0.0)).astype("float64")
        f[f"z_vwap_{h}h_reenter_high"] = ((z_max_12 > 2.0) & (z < 1.3) & (z > 0.0)).astype("float64")

    # --- 4. Post-Capitulation Stabilization & Blowoff Exhaustion Features ---
    lag_4 = _b(4)
    lag_12 = _b(12)
    win_20 = max(1, _b(20))
    win_32 = max(1, _b(32))
    win_36 = max(1, _b(36))
    f["min_ret24z_lag4_24"] = f["ret_24h_z"].shift(lag_4).rolling(win_20, min_periods=1).min()
    f["min_ret24z_lag12_48"] = f["ret_24h_z"].shift(lag_12).rolling(win_36, min_periods=1).min()
    f["min_ret72z_lag4_36"] = f["ret_72h_z"].shift(lag_4).rolling(win_32, min_periods=1).min()
    f["min_ret72z_lag12_48"] = f["ret_72h_z"].shift(lag_12).rolling(win_36, min_periods=1).min()
    f["max_ret24z_lag4_24"] = f["ret_24h_z"].shift(lag_4).rolling(win_20, min_periods=1).max()
    f["max_ret72z_lag4_36"] = f["ret_72h_z"].shift(lag_4).rolling(win_32, min_periods=1).max()
    f["min_ret24z_0_24"] = f["ret_24h_z"].rolling(_b(24), min_periods=1).min()
    f["max_ret24z_0_24"] = f["ret_24h_z"].rolling(_b(24), min_periods=1).max()

    low_4h = low.rolling(_b(4), min_periods=1).min()
    low_8h = low.rolling(_b(8), min_periods=1).min()
    low_12h = low.rolling(_b(12), min_periods=1).min()
    low_24h = low.rolling(_b(24), min_periods=1).min()
    low_36h = low.rolling(_b(36), min_periods=1).min()
    high_4h = high.rolling(_b(4), min_periods=1).max()
    high_8h = high.rolling(_b(8), min_periods=1).max()
    high_12h = high.rolling(_b(12), min_periods=1).max()
    high_24h = high.rolling(_b(24), min_periods=1).max()
    high_36h = high.rolling(_b(36), min_periods=1).max()

    prior_low_4_36 = low.shift(_b(4)).rolling(_b(32), min_periods=1).min()
    prior_high_4_36 = high.shift(_b(4)).rolling(_b(32), min_periods=1).max()
    prior_low_12_48 = low.shift(_b(12)).rolling(_b(36), min_periods=1).min()
    prior_high_12_48 = high.shift(_b(12)).rolling(_b(36), min_periods=1).max()

    f["higher_low_4h"] = (low_4h > prior_low_4_36).astype("float64")
    f["higher_low_8h"] = (low_8h > low.shift(_b(8)).rolling(_b(28), min_periods=1).min()).astype("float64")
    f["higher_low_12h"] = (low_12h > prior_low_12_48).astype("float64")
    f["lower_high_4h"] = (high_4h < prior_high_4_36).astype("float64")
    f["lower_high_8h"] = (high_8h < high.shift(_b(8)).rolling(_b(28), min_periods=1).max()).astype("float64")
    f["lower_high_12h"] = (high_12h < prior_high_12_48).astype("float64")

    f["pos_in_24h_rng"] = _safe_div(close - low_24h, high_24h - low_24h)
    f["pos_in_36h_rng"] = _safe_div(close - low_36h, high_36h - low_36h)
    f["vwap_12h"] = _rolling_vwap(bars, _b(12))
    f["ema_8h"] = close.ewm(span=max(2, _b(8)), adjust=False).mean()
    f["reclaim_vwap12"] = (close > f["vwap_12h"]).astype("float64")
    f["reject_vwap12"] = (close < f["vwap_12h"]).astype("float64")

    # Lower/upper wick rejection ratio on current bar
    bar_rng = (high - low).replace(0.0, np.nan)
    f["lower_wick_frac"] = _safe_div(np.minimum(open_, close) - low, bar_rng)
    f["upper_wick_frac"] = _safe_div(high - np.maximum(open_, close), bar_rng)

    # --- 5. Swing Failed-Breakdown / Failed-Breakout Reclaim (Liquidity Sweep / SFP) ---
    for win_h in (72, 120, 168, 336):
        w = _b(win_h)
        sweep_w = _b(12)
        ref_low = low.shift(sweep_w).rolling(w, min_periods=max(2, w // 2)).min()
        ref_high = high.shift(sweep_w).rolling(w, min_periods=max(2, w // 2)).max()
        recent_low = low.rolling(sweep_w, min_periods=1).min()
        recent_high = high.rolling(sweep_w, min_periods=1).max()
        f[f"ref_low_{win_h}h"] = ref_low
        f[f"ref_high_{win_h}h"] = ref_high
        f[f"swept_low_{win_h}h"] = (recent_low < ref_low).astype("float64")
        f[f"reclaimed_low_{win_h}h"] = (
            (recent_low < ref_low) & (close > ref_low) & (close > open_)
        ).astype("float64")
        # Single-bar SFP: current bar low < prior N-bar low, current bar close > prior N-bar low
        prev_n_low = low.shift(1).rolling(w, min_periods=max(2, w // 2)).min()
        prev_n_high = high.shift(1).rolling(w, min_periods=max(2, w // 2)).max()
        f[f"sfp_low_{win_h}h"] = ((low < prev_n_low) & (close > prev_n_low)).astype("float64")
        f[f"sfp_high_{win_h}h"] = ((high > prev_n_high) & (close < prev_n_high)).astype("float64")

        f[f"swept_high_{win_h}h"] = (recent_high > ref_high).astype("float64")
        f[f"rejected_high_{win_h}h"] = (
            (recent_high > ref_high) & (close < ref_high) & (close < open_)
        ).astype("float64")
        f[f"dist_ref_low_{win_h}h_atr"] = _safe_div((close - ref_low) / close, f["atr_24h"])
        f[f"dist_ref_high_{win_h}h_atr"] = _safe_div((ref_high - close) / close, f["atr_24h"])

    # --- 6. OI & Funding Exhaustion Conditioning Features ---
    if "sum_open_interest" in bars.columns:
        oi = pd.to_numeric(bars["sum_open_interest"], errors="coerce")
        f["oi_chg_12h"] = oi.pct_change(_b(12))
        f["oi_chg_24h"] = oi.pct_change(_b(24))
        f["oi_chg_72h"] = oi.pct_change(_b(72))
        f["oi_min_chg24_lag0_24"] = f["oi_chg_24h"].rolling(_b(24), min_periods=1).min()
        f["oi_max_chg24_lag0_24"] = f["oi_chg_24h"].rolling(_b(24), min_periods=1).max()
        oi_mu = f["oi_chg_24h"].rolling(_b(336), min_periods=_b(72)).mean()
        oi_sd = f["oi_chg_24h"].rolling(_b(336), min_periods=_b(72)).std()
        f["oi_chg_24h_z"] = _safe_div(f["oi_chg_24h"] - oi_mu, oi_sd)
        f["oi_min_z_0_24"] = f["oi_chg_24h_z"].rolling(_b(24), min_periods=1).min()

    # --- 7. 24-sym PIT Breadth Conditioning Features ---
    if "brd_pct_pos_ret_24h" in bars.columns:
        f["brd_min_pos24_lag4_24"] = (
            bars["brd_pct_pos_ret_24h"].shift(_b(4)).rolling(max(1, _b(20)), min_periods=1).min()
        )
        f["brd_max_pos24_lag4_24"] = (
            bars["brd_pct_pos_ret_24h"].shift(_b(4)).rolling(max(1, _b(20)), min_periods=1).max()
        )
        f["brd_min_med24_lag4_24"] = (
            bars["brd_median_ret_24h"].shift(_b(4)).rolling(max(1, _b(20)), min_periods=1).min()
        )
        f["brd_max_med24_lag4_24"] = (
            bars["brd_median_ret_24h"].shift(_b(4)).rolling(max(1, _b(20)), min_periods=1).max()
        )
        f["brd_min_oichg24_0_24"] = (
            bars["brd_median_oi_chg_24h"].rolling(_b(24), min_periods=1).min()
        )

    return pd.concat([bars, pd.DataFrame(f, index=bars.index)], axis=1)
