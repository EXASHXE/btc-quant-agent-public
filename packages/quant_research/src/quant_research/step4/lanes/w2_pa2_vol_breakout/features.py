"""Causal feature engineering and 6 structurally novel vol-regime breakout axes.

Every feature at row k depends strictly on bars <= k (available_ms <= decision_ms).
All signals output in {-1, 0, +1} (two-sided Long+Short + dynamic CASH abstention).

Closed reference baseline (`ref_closed_q40_donchian`) is included ONLY for measuring
structural distinctness / overlap (never tuned or traded).
"""

from __future__ import annotations

import numpy as np
import pandas as pd

EPS: float = 1e-12


def _win(hours: int, bar_hours: int) -> int:
    return max(2, round(hours / bar_hours))


def compute_causal_features(panel: pd.DataFrame, bar_hours: int) -> pd.DataFrame:
    """Compute strictly causal volatility, semi-variance, bipower, VR/ER, spot & breadth features."""
    df = panel.copy()
    close = df["close"].to_numpy(dtype="float64")
    high = df["high"].to_numpy(dtype="float64")
    low = df["low"].to_numpy(dtype="float64")

    log_c = pd.Series(np.log(np.maximum(close, EPS)), index=df.index)
    r_bar = log_c.diff()
    abs_r = r_bar.abs()

    w12 = _win(12, bar_hours)
    w24 = _win(24, bar_hours)
    w48 = _win(48, bar_hours)
    w72 = _win(72, bar_hours)
    w168 = _win(168, bar_hours)
    w336 = _win(336, bar_hours)

    # Multi-horizon causal log returns
    df["ret_12h"] = log_c.diff(w12)
    df["ret_24h"] = log_c.diff(w24)
    df["ret_48h"] = log_c.diff(w48)
    df["ret_72h"] = log_c.diff(w72)

    # 1) High-frequency 5m realized variance & Garman-Klass term structure
    rv_5m = pd.Series(df["rv_5m"].to_numpy(dtype="float64"), index=df.index)
    gk_5m = pd.Series(df["gk_5m"].to_numpy(dtype="float64"), index=df.index)
    rv_12h = rv_5m.rolling(w12, min_periods=w12).sum()
    rv_24h = rv_5m.rolling(w24, min_periods=w24).sum()
    rv_168h = rv_5m.rolling(w168, min_periods=w168 // 2).sum()

    gk_12h = gk_5m.rolling(w12, min_periods=w12).sum()
    gk_168h = gk_5m.rolling(w168, min_periods=w168 // 2).sum()

    scale_12_168 = float(w12) / float(w168)
    scale_24_168 = float(w24) / float(w168)
    df["rv_term_12_168"] = np.sqrt(np.maximum(rv_12h, 0.0) / (np.maximum(rv_168h, 0.0) * scale_12_168 + EPS))
    df["rv_term_24_168"] = np.sqrt(np.maximum(rv_24h, 0.0) / (np.maximum(rv_168h, 0.0) * scale_24_168 + EPS))
    df["gk_term_12_168"] = np.sqrt(np.maximum(gk_12h, 0.0) / (np.maximum(gk_168h, 0.0) * scale_12_168 + EPS))
    df["rv_term_prior_min_48h"] = df["rv_term_12_168"].shift(w12).rolling(w48, min_periods=w24).min()
    df["gk_term_prior_min_48h"] = df["gk_term_12_168"].shift(w12).rolling(w48, min_periods=w24).min()

    # Close-Location Value (CLV) over 12h & 24h windows: [-1, +1]
    hi_12 = pd.Series(high, index=df.index).rolling(w12, min_periods=w12).max()
    lo_12 = pd.Series(low, index=df.index).rolling(w12, min_periods=w12).min()
    df["clv_12h"] = (2.0 * close - hi_12 - lo_12) / (hi_12 - lo_12 + EPS)

    hi_24 = pd.Series(high, index=df.index).rolling(w24, min_periods=w24).max()
    lo_24 = pd.Series(low, index=df.index).rolling(w24, min_periods=w24).min()
    df["clv_24h"] = (2.0 * close - hi_24 - lo_24) / (hi_24 - lo_24 + EPS)

    # Kaufman Efficiency Ratio (bar-level and 5m path-level)
    path_12 = abs_r.rolling(w12, min_periods=w12).sum()
    path_24 = abs_r.rolling(w24, min_periods=w24).sum()
    path_48 = abs_r.rolling(w48, min_periods=w48).sum()
    df["er_12h"] = df["ret_12h"].abs() / (path_12 + EPS)
    df["er_24h"] = df["ret_24h"].abs() / (path_24 + EPS)
    df["er_48h"] = df["ret_48h"].abs() / (path_48 + EPS)
    df["er_24h_prior_mean_48h"] = df["er_24h"].shift(w24).rolling(w48, min_periods=w24).mean()

    # 2) Realized Semi-Variance Asymmetry (Barndorff-Nielsen, Kinnebrock & Shephard RSJ)
    rv_up = pd.Series(df["rv_up_5m"].to_numpy(dtype="float64"), index=df.index)
    rv_dn = pd.Series(df["rv_dn_5m"].to_numpy(dtype="float64"), index=df.index)
    rv_up_24 = rv_up.rolling(w24, min_periods=w24).sum()
    rv_dn_24 = rv_dn.rolling(w24, min_periods=w24).sum()
    df["sv_asym_24h"] = np.log((rv_up_24 + EPS) / (rv_dn_24 + EPS))
    sv_mean = df["sv_asym_24h"].rolling(w336, min_periods=w168).mean()
    sv_std = df["sv_asym_24h"].rolling(w336, min_periods=w168).std()
    df["sv_asym_z"] = (df["sv_asym_24h"] - sv_mean) / (sv_std + EPS)

    # Signed relative semi-variance (bounded in [-1, +1]): (RV_up - RV_dn) / RV_total
    df["rsj_24h"] = (rv_up_24 - rv_dn_24) / (rv_up_24 + rv_dn_24 + EPS)

    # 3) Lo-MacKinlay Variance Ratio (q = 12h / bar_hours over rolling 168h window)
    q = max(3, w12)
    r_q = log_c.diff(q)
    var_1 = r_bar.rolling(w168, min_periods=w168 // 2).var()
    var_q = r_q.rolling(w168, min_periods=w168 // 2).var()
    df["vr_12h"] = var_q / (float(q) * var_1 + EPS)
    df["vr_12h_chg"] = df["vr_12h"] - df["vr_12h"].shift(w12)
    df["vr_12h_prior"] = df["vr_12h"].shift(w24)

    # 4) Bipower Variation Continuous vs Jump Decomposition
    bpv_5m = pd.Series(df["bpv_5m"].to_numpy(dtype="float64"), index=df.index)
    bpv_24 = bpv_5m.rolling(w24, min_periods=w24).sum()
    bpv_168 = bpv_5m.rolling(w168, min_periods=w168 // 2).sum()
    jv_24 = np.maximum(rv_24h - bpv_24, 0.0)
    df["bpv_term_24_168"] = np.sqrt(np.maximum(bpv_24, 0.0) / (np.maximum(bpv_168, 0.0) * scale_24_168 + EPS))
    df["bpv_term_prior_min_48h"] = df["bpv_term_24_168"].shift(w24).rolling(w48, min_periods=w24).min()
    df["jump_share_24h"] = jv_24 / (rv_24h + EPS)

    # 5) Spot volume expansion & taker absorption confirmation (strictly causal)
    spot_qv = pd.Series(df["spot_quote_volume"].to_numpy(dtype="float64"), index=df.index)
    spot_buy = pd.Series(df["spot_taker_buy_qv"].to_numpy(dtype="float64"), index=df.index)
    spot_sell = pd.Series(df["spot_taker_sell_qv"].to_numpy(dtype="float64"), index=df.index)
    perp_qv = pd.Series(df["quote_volume"].to_numpy(dtype="float64"), index=df.index)

    spot_qv_12 = spot_qv.rolling(w12, min_periods=w12).sum()
    spot_qv_168 = spot_qv.rolling(w168, min_periods=w168 // 2).sum()
    df["spot_vol_ratio_12_168"] = spot_qv_12 / (spot_qv_168 * scale_12_168 + EPS)

    spot_buy_12 = spot_buy.rolling(w12, min_periods=w12).sum()
    spot_sell_12 = spot_sell.rolling(w12, min_periods=w12).sum()
    df["spot_taker_imb_12h"] = (spot_buy_12 - spot_sell_12) / (spot_buy_12 + spot_sell_12 + EPS)

    perp_qv_12 = perp_qv.rolling(w12, min_periods=w12).sum()
    df["spot_share_12h"] = spot_qv_12 / (spot_qv_12 + perp_qv_12 + EPS)
    df["spot_share_168h"] = spot_qv_168 / (spot_qv_168 + perp_qv.rolling(w168, min_periods=w168 // 2).sum() + EPS)
    df["spot_share_ratio"] = df["spot_share_12h"] / (df["spot_share_168h"] + EPS)

    # Reference CLOSED baseline ONLY for distinctness check: classical Q40 vol compression + 24h Donchian
    rv_24_q40 = rv_24h.rolling(w336, min_periods=w168).quantile(0.40)
    prior_comp_q40 = (rv_24h.shift(1) <= rv_24_q40.shift(1))
    donch_hi = pd.Series(high, index=df.index).shift(1).rolling(w24, min_periods=w24).max()
    donch_lo = pd.Series(low, index=df.index).shift(1).rolling(w24, min_periods=w24).min()
    ref_sig = np.zeros(len(df), dtype="int8")
    ref_sig[prior_comp_q40.to_numpy(dtype="bool") & (close > donch_hi.to_numpy(dtype="float64"))] = 1
    ref_sig[prior_comp_q40.to_numpy(dtype="bool") & (close < donch_lo.to_numpy(dtype="float64"))] = -1
    df["ref_closed_q40_donchian"] = ref_sig

    return df


def build_l1_axis_signals(df: pd.DataFrame) -> dict[str, np.ndarray]:
    """Generate 6 structurally novel causal signals in {-1, 0, +1} for L1 screening."""
    n = len(df)
    signals: dict[str, np.ndarray] = {}

    # Axis 1: RV Term-Structure Compression->Expansion + Clean Directional CLV/ER
    # (Uses Garman-Klass + 5m RV term flip from quiet state into efficient directional close)
    a_sig = np.zeros(n, dtype="int8")
    quiet_prior = (df["rv_term_prior_min_48h"] < 0.78) | (df["gk_term_prior_min_48h"] < 0.78)
    expanding = (df["rv_term_12_168"] > 1.15) & (df["gk_term_12_168"] > 1.10)
    clean_er = df["er_12h"] >= 0.42
    a_long = quiet_prior & expanding & clean_er & (df["clv_12h"] >= 0.50) & (df["ret_12h"] > 0.0)
    a_short = quiet_prior & expanding & clean_er & (df["clv_12h"] <= -0.50) & (df["ret_12h"] < 0.0)
    a_sig[a_long.fillna(False).to_numpy(dtype="bool")] = 1
    a_sig[a_short.fillna(False).to_numpy(dtype="bool")] = -1
    signals["A_RV_TERM_CLV"] = a_sig

    # Axis 2: 5m Realized Semi-Variance Asymmetry Shift + Vol Expansion
    b_sig = np.zeros(n, dtype="int8")
    b_vol = df["rv_term_24_168"] >= 1.05
    b_long = b_vol & (df["sv_asym_z"] >= 1.25) & (df["rsj_24h"] > 0.15)
    b_short = b_vol & (df["sv_asym_z"] <= -1.25) & (df["rsj_24h"] < -0.15)
    b_sig[b_long.fillna(False).to_numpy(dtype="bool")] = 1
    b_sig[b_short.fillna(False).to_numpy(dtype="bool")] = -1
    signals["B_SEMIVAR_ASYM"] = b_sig

    # Axis 3: Variance-Ratio + Kaufman Efficiency Ratio Chop-to-Trend Transition
    c_sig = np.zeros(n, dtype="int8")
    c_prior_chop = (df["er_24h_prior_mean_48h"] < 0.32) | (df["vr_12h_prior"] < 1.05)
    c_trend_on = (df["er_24h"] >= 0.42) & (df["vr_12h"] >= 1.15) & (df["vr_12h_chg"] > 0.05)
    c_long = c_prior_chop & c_trend_on & (df["ret_24h"] > 0.0)
    c_short = c_prior_chop & c_trend_on & (df["ret_24h"] < 0.0)
    c_sig[c_long.fillna(False).to_numpy(dtype="bool")] = 1
    c_sig[c_short.fillna(False).to_numpy(dtype="bool")] = -1
    signals["C_VR_ER_REGIME"] = c_sig

    # Axis 4: Bipower Continuous Diffusive Vol Expansion (Low Jump-Share Fakeout Rejection)
    d_sig = np.zeros(n, dtype="int8")
    d_quiet = df["bpv_term_prior_min_48h"] < 0.85
    d_exp = (df["bpv_term_24_168"] >= 1.12) & (df["jump_share_24h"] <= 0.25)
    d_move = df["ret_24h"].abs() >= 0.75 * df["causal_daily_vol"]
    d_long = d_quiet & d_exp & d_move & (df["ret_24h"] > 0.0)
    d_short = d_quiet & d_exp & d_move & (df["ret_24h"] < 0.0)
    d_sig[d_long.fillna(False).to_numpy(dtype="bool")] = 1
    d_sig[d_short.fillna(False).to_numpy(dtype="bool")] = -1
    signals["D_BIPOWER_CONT"] = d_sig

    # Axis 5: 24-Sym PIT Breadth-Confirmed Vol-Regime Transition
    e_sig = np.zeros(n, dtype="int8")
    e_vol = (df["rv_term_24_168"] >= 1.05) & (df["er_24h"] >= 0.35)
    e_long = (
        e_vol
        & (df["pct_pos_ret_24h"] >= 0.72)
        & (df["pct_pos_ret_72h"] >= 0.62)
        & (df["ret_24h"] > 0.0)
    )
    e_short = (
        e_vol
        & (df["pct_pos_ret_24h"] <= 0.28)
        & (df["pct_pos_ret_72h"] <= 0.38)
        & (df["ret_24h"] < 0.0)
    )
    e_sig[e_long.fillna(False).to_numpy(dtype="bool")] = 1
    e_sig[e_short.fillna(False).to_numpy(dtype="bool")] = -1
    signals["E_BREADTH_VOL_EXP"] = e_sig

    # Axis 6: Spot-Volume & Spot-Taker-Absorption Confirmed Vol Expansion
    f_sig = np.zeros(n, dtype="int8")
    f_vol = (df["rv_term_12_168"] >= 1.10) & (df["spot_vol_ratio_12_168"] >= 1.35)
    f_long = f_vol & (df["spot_taker_imb_12h"] >= 0.06) & (df["clv_12h"] >= 0.35) & (df["ret_12h"] > 0.0)
    f_short = f_vol & (df["spot_taker_imb_12h"] <= -0.06) & (df["clv_12h"] <= -0.35) & (df["ret_12h"] < 0.0)
    f_sig[f_long.fillna(False).to_numpy(dtype="bool")] = 1
    f_sig[f_short.fillna(False).to_numpy(dtype="bool")] = -1
    signals["F_SPOT_ABSORB_VOL"] = f_sig

    return signals
