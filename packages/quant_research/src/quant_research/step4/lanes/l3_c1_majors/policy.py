"""Tier-agnostic, deterministic, strictly causal netted multi-sleeve policy for C1 (Majors).

Combines orthogonal Majors L2 survivors into a single netted causal signal/intent generator
on BTCUSDT, ETHUSDT, SOLUSDT (<=3 netted concurrent legs, <=21d hard hold cap):
- T15 (Flow):    Ungated Spot Passive Limit Absorption (4h bars, z_30d(ret_72h)-z_30d(ncvd_spot_72h), |z|>=1.5, 72h L/S)
- T16 (Basis):   Spot-Absorbed Basis Dislocation (1h bars, min_24h(prem_z_168)<-1.8 & d_prem_4h_z>+0.8 & min_24h(ret24_z)>=-1.5, 168h LONG)
- T03 (OI):      Retail Short-Crowding Unwind (1h bars, z_clsr_30d<-1.5, 72h LONG)
- T12 (Breadth): 24-Sym PIT Breadth-Confirmed Vol Expansion (1h bars, rv_term_24_168>=1.05 & er_24h>=0.35 & breadth sync, 72h L/S)

Design properties:
- PURE & TIER-AGNOSTIC: Accepts any causal DataFrames (Discovery 2022-24, Selection 2025,
  Internal Audit 2026-01..04) with zero tier hardcoding and zero copy-paste after freeze.
- STRICT CAUSALITY: Every cross-stream join asserts feature.available_ms <= decision_ms.
- NETTING: Opposing sleeves on the same major cancel out (saving 10bp/s turnover), strictly
  capping concurrent legs at <=3 (at most 1 net leg per BTC/ETH/SOL).
- PAYOFF ENGINEERING (optional): Causal entry-vol protective stop-loss, trailing stop, and
  causal right-tail hold extension (<=504h hard cap) when sleeve trade is profitable & aligned.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

import numpy as np
import pandas as pd
from quant_research.step4.lanes.common.eval_harness import (
    HOUR_MS,
    MAX_HOLD_MS,
    assert_causal_alignment,
    causal_asof_join,
)

MAJORS: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
EPS: float = 1e-12
SleeveName = Literal["T15", "T16", "T03", "T12"]


@dataclass(frozen=True, slots=True)
class C1PolicyConfig:
    """Parameterized freeze-ready specification for C1 Majors Multi-Sleeve Policy."""

    name: str
    sleeves: tuple[SleeveName, ...] = ("T15", "T16", "T03")
    # Sleeve parameters (frozen from Wave 1/2 L2 survivors)
    t15_z_thresh: float = 1.5
    t15_hold_h: int = 72
    t16_prem_z_thresh: float = -1.8
    t16_dprem_z_thresh: float = 0.8
    t16_ret_gate_z: float = -1.5
    t16_hold_h: int = 168
    t03_clsr_z_thresh: float = -1.5
    t03_hold_h: int = 72
    t12_rv_term_min: float = 1.05
    t12_er_min: float = 0.35
    t12_breadth_24_long: float = 0.72
    t12_breadth_72_long: float = 0.62
    t12_hold_h: int = 72
    # Netting & sizing parameters
    target_daily_vol_pct: float = 0.015
    max_leg_leverage: float = 1.0
    max_gross_leverage: float = 3.0
    consensus_boost: float = 1.0  # 1.0 = equal unit-risk per active net leg (0 extra params)
    # Optional causal payoff engineering (used in T22)
    use_right_tail_ext: bool = False
    ext_profit_vol_mult: float = 1.0
    ext_step_h: int = 72
    ext_max_hold_h: int = 336  # strictly <= 504h (21d)
    stop_loss_vol_mult: float | None = None
    trailing_stop_vol_mult: float | None = None


def _zscore(s: pd.Series, win: int, min_p: int) -> pd.Series:
    mu = s.rolling(win, min_periods=min_p).mean()
    sd = s.rolling(win, min_periods=min_p).std()
    return (s - mu) / (sd + EPS)


def aggregate_perp_5m_to_1h(df_5m: pd.DataFrame) -> pd.DataFrame:
    """Strictly causal 5m->1h perp OHLCV + 5m realized-variance aggregator."""
    df = df_5m.sort_values("open_ms", kind="mergesort").drop_duplicates("open_ms", keep="last").copy()
    c = pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype="float64")
    oms = df["open_ms"].to_numpy(dtype="int64")

    log_c = np.log(np.maximum(c, EPS))
    r5 = np.zeros(len(c), dtype="float64")
    dt_ms = np.diff(oms)
    r5[1:] = np.where(dt_ms <= 600_000, np.diff(log_c), 0.0)
    df["rv_5m"] = r5 * r5
    df["bar_open_ms"] = (oms // HOUR_MS) * HOUR_MS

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
            max_avail_ms=("available_ms", "max"),
        )
        .reset_index()
        .rename(columns={"bar_open_ms": "open_ms"})
    )
    agg["close_ms"] = agg["open_ms"] + HOUR_MS
    agg["available_ms"] = np.maximum(
        agg["close_ms"].to_numpy(dtype="int64"),
        agg["max_avail_ms"].to_numpy(dtype="int64"),
    )
    agg["decision_ms"] = agg["available_ms"]
    return agg.drop(columns=["max_avail_ms"]).reset_index(drop=True)


def aggregate_klines_5m_to_4h(df_5m: pd.DataFrame) -> pd.DataFrame:
    """Strictly causal 5m->4h OHLCV + taker quote flow aggregator."""
    bar_ms = 4 * HOUR_MS
    df = df_5m.sort_values("open_ms", kind="mergesort").drop_duplicates("open_ms", keep="last").copy()
    df["bar_open_ms"] = (df["open_ms"].to_numpy(dtype="int64") // bar_ms) * bar_ms
    agg = (
        df.groupby("bar_open_ms", sort=True)
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            quote_volume=("quote_volume", "sum"),
            taker_buy_quote_volume=("taker_buy_quote_volume", "sum"),
            taker_sell_quote_volume=("taker_sell_quote_volume", "sum"),
            max_avail_ms=("available_ms", "max"),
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
    return agg.drop(columns=["max_avail_ms"]).reset_index(drop=True)


def aggregate_premium_5m_to_1h(prem_5m: pd.DataFrame) -> pd.DataFrame:
    """Strictly causal 5m->1h premium kline aggregator (mean of 5m close)."""
    df = prem_5m.sort_values("open_ms", kind="mergesort").drop_duplicates("open_ms", keep="last").copy()
    df["bar_open_ms"] = (df["open_ms"].to_numpy(dtype="int64") // HOUR_MS) * HOUR_MS
    agg = (
        df.groupby("bar_open_ms", sort=True)
        .agg(
            prem_mean=("close", "mean"),
            max_avail_ms=("available_ms", "max"),
        )
        .reset_index()
        .rename(columns={"bar_open_ms": "open_ms"})
    )
    agg["close_ms"] = agg["open_ms"] + HOUR_MS
    agg["available_ms"] = np.maximum(
        agg["close_ms"].to_numpy(dtype="int64"),
        agg["max_avail_ms"].to_numpy(dtype="int64"),
    )
    return agg.drop(columns=["max_avail_ms", "close_ms"]).reset_index(drop=True)


def compute_causal_daily_vol_1h(bars_1h: pd.DataFrame, lookback_bars: int = 168, floor: float = 0.002) -> np.ndarray:
    """Causal daily volatility available at bar k close (uses closes <= k)."""
    close = pd.to_numeric(bars_1h["close"], errors="coerce").to_numpy(dtype="float64")
    log_ret = pd.Series(np.log(np.maximum(close, EPS))).diff()
    roll_std = log_ret.rolling(lookback_bars, min_periods=max(12, lookback_bars // 4)).std()
    dv = (roll_std * math.sqrt(24.0)).to_numpy(dtype="float64")
    return np.where(np.isfinite(dv) & (dv > floor), dv, floor)


def _compute_sleeve_t15_triggers_1h(
    perp_5m: pd.DataFrame,
    spot_5m: pd.DataFrame,
    bars_1h: pd.DataFrame,
    cfg: C1PolicyConfig,
) -> np.ndarray:
    """Return hourly trigger array in {-1, 0, +1} at 4h decision boundaries for T15."""
    p4 = aggregate_klines_5m_to_4h(perp_5m)
    s4 = aggregate_klines_5m_to_4h(spot_5m).rename(
        columns={c: f"spot_{c}" for c in ("close", "quote_volume", "taker_buy_quote_volume", "taker_sell_quote_volume", "available_ms")}
    )
    m4 = p4.merge(s4[["open_ms", "spot_close", "spot_quote_volume", "spot_taker_buy_quote_volume", "spot_taker_sell_quote_volume", "spot_available_ms"]], on="open_ms", how="left")
    # Strictly causal: mask any spot bar with available_ms > decision_ms
    delayed = m4["spot_available_ms"].notna() & (m4["spot_available_ms"] > m4["decision_ms"])
    if delayed.any():
        m4.loc[delayed, ["spot_close", "spot_quote_volume", "spot_taker_buy_quote_volume", "spot_taker_sell_quote_volume", "spot_available_ms"]] = np.nan
    valid_s = m4["spot_available_ms"].notna()
    assert_causal_alignment(m4.loc[valid_s, "spot_available_ms"], m4.loc[valid_s, "decision_ms"], label="T15_spot_4h")

    s_qv = m4["spot_quote_volume"].astype(float)
    s_net = (m4["spot_taker_buy_quote_volume"] - m4["spot_taker_sell_quote_volume"]).astype(float)
    ncvd_s_72 = s_net.rolling(18, min_periods=9).sum() / (s_qv.rolling(18, min_periods=9).sum() + EPS)
    ret_72 = np.log(m4["close"] / m4["close"].shift(18))
    abs_spot = _zscore(ret_72, 180, 45) - _zscore(ncvd_s_72, 180, 45)

    ok = valid_s.to_numpy()
    val = abs_spot.to_numpy(dtype="float64")
    trig_4h = np.where(ok & (val >= cfg.t15_z_thresh), 1, np.where(ok & (val <= -cfg.t15_z_thresh), -1, 0)).astype("int8")

    # Map 4h decision_ms exactly onto 1h decision_ms grid (only fires on exact 4h close hours!)
    dec_to_sig = dict(zip(m4["decision_ms"].to_numpy(dtype="int64"), trig_4h, strict=True))
    dec_1h = bars_1h["decision_ms"].to_numpy(dtype="int64")
    return np.array([dec_to_sig.get(int(d), 0) for d in dec_1h], dtype="int8")


def _compute_sleeve_t16_triggers_1h(
    bars_1h: pd.DataFrame,
    prem_5m: pd.DataFrame,
    cfg: C1PolicyConfig,
) -> np.ndarray:
    """Return hourly trigger array in {0, +1} for T16 (Spot-Absorbed Basis Dislocation)."""
    prem_1h = aggregate_premium_5m_to_1h(prem_5m)
    joined = causal_asof_join(
        bars_1h[["decision_ms", "close"]],
        prem_1h[["available_ms", "prem_mean"]],
        decision_col="decision_ms",
        feature_avail_col="available_ms",
        feature_cols=["prem_mean"],
        tolerance_ms=2 * HOUR_MS,
        label="T16_prem_1h",
    )
    prem_4h = joined["prem_mean"].rolling(4, min_periods=2).mean()
    prem_mu = joined["prem_mean"].rolling(168, min_periods=48).mean()
    prem_sd = joined["prem_mean"].rolling(168, min_periods=48).std().replace(0.0, np.nan)
    prem_z_168 = (prem_4h - prem_mu) / prem_sd
    prem_z_min24 = prem_z_168.rolling(24, min_periods=6).min()

    d_prem_4h = prem_4h - prem_4h.shift(4)
    d_prem_sd = d_prem_4h.rolling(168, min_periods=48).std().replace(0.0, np.nan)
    d_prem_4h_z = d_prem_4h / d_prem_sd

    ret_24h = joined["close"] / joined["close"].shift(24) - 1.0
    r_mu = ret_24h.rolling(168, min_periods=48).mean()
    r_sd = ret_24h.rolling(168, min_periods=48).std().replace(0.0, np.nan)
    ret24_z_min24 = ((ret_24h - r_mu) / r_sd).rolling(24, min_periods=6).min()

    cond = (
        (prem_z_min24 < cfg.t16_prem_z_thresh)
        & (d_prem_4h_z > cfg.t16_dprem_z_thresh)
        & (ret24_z_min24 >= cfg.t16_ret_gate_z)
    )
    return cond.fillna(False).to_numpy(dtype="int8")


def _compute_sleeve_t03_triggers_1h(
    bars_1h: pd.DataFrame,
    oi_5m: pd.DataFrame | None,
    cfg: C1PolicyConfig,
    *,
    extra_oi_latency_ms: int = 0,
) -> np.ndarray:
    """Return hourly trigger array in {0, +1} for T03 (Retail Short-Crowding Unwind)."""
    if oi_5m is None or oi_5m.empty:
        return np.zeros(len(bars_1h), dtype="int8")
    oi = oi_5m.copy()
    # Filter raw exchange glitch rows (exact 0.0) strictly causally
    if "sum_open_interest" in oi.columns:
        oi = oi.loc[pd.to_numeric(oi["sum_open_interest"], errors="coerce") > 0.0].copy()
    oi["oi_avail_eff_ms"] = pd.to_numeric(oi["available_ms"], errors="raise").astype("int64") + int(extra_oi_latency_ms)
    oi["count_long_short_ratio"] = pd.to_numeric(oi["count_long_short_ratio"], errors="coerce")

    joined = causal_asof_join(
        bars_1h[["decision_ms"]],
        oi[["oi_avail_eff_ms", "count_long_short_ratio"]].dropna(subset=["count_long_short_ratio"]),
        decision_col="decision_ms",
        feature_avail_col="oi_avail_eff_ms",
        feature_cols=["count_long_short_ratio"],
        tolerance_ms=4 * HOUR_MS,
        label="T03_oi_1h",
    )
    clsr = joined["count_long_short_ratio"]
    mu = clsr.rolling(720, min_periods=168).mean()
    sd = clsr.rolling(720, min_periods=168).std().replace(0.0, np.nan)
    z_clsr = (clsr - mu) / sd
    return (z_clsr < cfg.t03_clsr_z_thresh).fillna(False).to_numpy(dtype="int8")


def _compute_sleeve_t12_triggers_1h(
    bars_1h: pd.DataFrame,
    breadth_1h: pd.DataFrame | None,
    cfg: C1PolicyConfig,
) -> np.ndarray:
    """Return hourly trigger array in {-1, 0, +1} for T12 (Breadth-Confirmed Vol Expansion)."""
    if breadth_1h is None or breadth_1h.empty:
        return np.zeros(len(bars_1h), dtype="int8")

    joined = causal_asof_join(
        bars_1h[["decision_ms", "close", "rv_5m"]],
        breadth_1h[["available_ms", "pct_pos_ret_24h", "pct_pos_ret_72h"]],
        decision_col="decision_ms",
        feature_avail_col="available_ms",
        feature_cols=["pct_pos_ret_24h", "pct_pos_ret_72h"],
        tolerance_ms=4 * HOUR_MS,
        label="T12_breadth_1h",
    )
    close = pd.to_numeric(joined["close"], errors="coerce").to_numpy(dtype="float64")
    log_c = pd.Series(np.log(np.maximum(close, EPS)), index=joined.index)
    r_bar = log_c.diff()
    ret_24 = log_c.diff(24)
    er_24 = ret_24.abs() / (r_bar.abs().rolling(24, min_periods=24).sum() + EPS)

    rv_5m = pd.Series(joined["rv_5m"].to_numpy(dtype="float64"), index=joined.index)
    rv_24 = rv_5m.rolling(24, min_periods=24).sum()
    rv_168 = rv_5m.rolling(168, min_periods=84).sum()
    rv_term_24_168 = np.sqrt(np.maximum(rv_24, 0.0) / (np.maximum(rv_168, 0.0) * (24.0 / 168.0) + EPS))

    vol_ok = (rv_term_24_168 >= cfg.t12_rv_term_min) & (er_24 >= cfg.t12_er_min)
    b24 = joined["pct_pos_ret_24h"]
    b72 = joined["pct_pos_ret_72h"]
    short_24 = 1.0 - cfg.t12_breadth_24_long
    short_72 = 1.0 - cfg.t12_breadth_72_long

    long_m = vol_ok & (b24 >= cfg.t12_breadth_24_long) & (b72 >= cfg.t12_breadth_72_long) & (ret_24 > 0.0)
    short_m = vol_ok & (b24 <= short_24) & (b72 <= short_72) & (ret_24 < 0.0)
    out = np.zeros(len(bars_1h), dtype="int8")
    out[long_m.fillna(False).to_numpy(dtype="bool")] = 1
    out[short_m.fillna(False).to_numpy(dtype="bool")] = -1
    return out


def _run_sleeve_state_machine(
    triggers: np.ndarray,
    decision_ms: np.ndarray,
    closes: np.ndarray,
    causal_vol: np.ndarray,
    *,
    hold_h: int,
    eval_start_ms: int,
    use_right_tail_ext: bool = False,
    ext_profit_vol_mult: float = 1.0,
    ext_step_h: int = 72,
    ext_max_hold_h: int = 336,
) -> np.ndarray:
    """Strictly causal hourly active-position state machine for one sleeve.

    At bar k close (decision_ms[k]), state[k] is the desired position for bar k+1 open.
    Matches eval_harness hold_bars / exit_on_flip=True / exit_on_flat=False exactly when
    use_right_tail_ext=False.
    """
    n = len(triggers)
    state = np.zeros(n, dtype="int8")
    pos = 0
    entry_k = -1
    entry_px = 0.0
    entry_vol = 0.01
    expiry_k = -1

    for k in range(n):
        if decision_ms[k] < eval_start_ms:
            continue
        trig = int(triggers[k])

        # Check expiry at bar k close
        if pos != 0 and k >= expiry_k:
            extended = False
            if use_right_tail_ext and (k - entry_k) < ext_max_hold_h and trig != -pos:
                # Strictly causal profit check using close[k] vs entry close[entry_k]
                cur_ret = float(pos) * (closes[k] - entry_px) / max(entry_px, EPS)
                if cur_ret >= ext_profit_vol_mult * entry_vol:
                    expiry_k = min(entry_k + ext_max_hold_h, k + ext_step_h)
                    extended = True
            if not extended:
                pos = 0

        if pos == 0:
            if trig != 0:
                pos = trig
                entry_k = k
                entry_px = float(closes[k])
                entry_vol = float(causal_vol[k])
                expiry_k = k + int(hold_h)
        elif trig == -pos:
            # Flip on opposite signal
            pos = trig
            entry_k = k
            entry_px = float(closes[k])
            entry_vol = float(causal_vol[k])
            expiry_k = k + int(hold_h)

        state[k] = pos
    return state


def build_netted_intents_for_symbol(
    symbol: str,
    perp_5m: pd.DataFrame,
    spot_5m: pd.DataFrame,
    prem_5m: pd.DataFrame,
    *,
    oi_5m: pd.DataFrame | None = None,
    breadth_1h: pd.DataFrame | None = None,
    cfg: C1PolicyConfig,
    eval_start_ms: int,
    extra_oi_latency_ms: int = 0,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Build 1h OHLCV bars, causal netted hourly target states, and L3 simulator intents for one symbol.

    Returns (bars_1h, state_df, intents_df).
    Opposing sleeves net out to 0 (CASH); each active netted leg respects <= 21d (504h) cap.
    """
    bars_1h = aggregate_perp_5m_to_1h(perp_5m)
    dec_ms = bars_1h["decision_ms"].to_numpy(dtype="int64")
    closes = bars_1h["close"].to_numpy(dtype="float64")
    causal_vol = compute_causal_daily_vol_1h(bars_1h)

    sleeve_states: dict[str, np.ndarray] = {}
    if "T15" in cfg.sleeves:
        tr = _compute_sleeve_t15_triggers_1h(perp_5m, spot_5m, bars_1h, cfg)
        sleeve_states["T15"] = _run_sleeve_state_machine(
            tr, dec_ms, closes, causal_vol,
            hold_h=cfg.t15_hold_h, eval_start_ms=eval_start_ms,
            use_right_tail_ext=cfg.use_right_tail_ext,
            ext_profit_vol_mult=cfg.ext_profit_vol_mult,
            ext_step_h=cfg.ext_step_h, ext_max_hold_h=cfg.ext_max_hold_h,
        )
    if "T16" in cfg.sleeves:
        tr = _compute_sleeve_t16_triggers_1h(bars_1h, prem_5m, cfg)
        sleeve_states["T16"] = _run_sleeve_state_machine(
            tr, dec_ms, closes, causal_vol,
            hold_h=cfg.t16_hold_h, eval_start_ms=eval_start_ms,
            use_right_tail_ext=cfg.use_right_tail_ext,
            ext_profit_vol_mult=cfg.ext_profit_vol_mult,
            ext_step_h=cfg.ext_step_h, ext_max_hold_h=cfg.ext_max_hold_h,
        )
    if "T03" in cfg.sleeves:
        tr = _compute_sleeve_t03_triggers_1h(bars_1h, oi_5m, cfg, extra_oi_latency_ms=extra_oi_latency_ms)
        sleeve_states["T03"] = _run_sleeve_state_machine(
            tr, dec_ms, closes, causal_vol,
            hold_h=cfg.t03_hold_h, eval_start_ms=eval_start_ms,
            use_right_tail_ext=cfg.use_right_tail_ext,
            ext_profit_vol_mult=cfg.ext_profit_vol_mult,
            ext_step_h=cfg.ext_step_h, ext_max_hold_h=cfg.ext_max_hold_h,
        )
    if "T12" in cfg.sleeves:
        tr = _compute_sleeve_t12_triggers_1h(bars_1h, breadth_1h, cfg)
        sleeve_states["T12"] = _run_sleeve_state_machine(
            tr, dec_ms, closes, causal_vol,
            hold_h=cfg.t12_hold_h, eval_start_ms=eval_start_ms,
            use_right_tail_ext=cfg.use_right_tail_ext,
            ext_profit_vol_mult=cfg.ext_profit_vol_mult,
            ext_step_h=cfg.ext_step_h, ext_max_hold_h=cfg.ext_max_hold_h,
        )

    # Netting across enabled sleeves on this symbol: opposing votes cancel out!
    n = len(bars_1h)
    net_votes = np.zeros(n, dtype="int32")
    gross_votes = np.zeros(n, dtype="int32")
    for st in sleeve_states.values():
        net_votes += st.astype("int32")
        gross_votes += np.abs(st.astype("int32"))

    net_side = np.sign(net_votes).astype("int8")
    n_cancelled_hours = int(np.sum((gross_votes > 0) & (net_votes == 0)))

    state_df = pd.DataFrame({
        "open_ms": bars_1h["open_ms"].to_numpy(dtype="int64"),
        "decision_ms": dec_ms,
        "net_votes": net_votes,
        "gross_votes": gross_votes,
        "net_side": net_side,
        "causal_daily_vol": causal_vol,
        **{f"s_{k}": v for k, v in sleeve_states.items()},
    })
    state_df.attrs["n_cancelled_hours"] = n_cancelled_hours

    # Convert netted hourly state into L3 simulator intents (respecting <=504h hard hold cap!)
    # Each intent carries causal entry-vol stop/trail hooks when configured.
    rows: list[dict] = []
    active_side = 0
    entry_dec = -1
    entry_vol = 0.01
    entry_votes = 0
    idx = 0
    max_hold_ms_int = int(MAX_HOLD_MS)

    def _emit(e_dec: int, x_dec: int, side: int, e_vol: float, votes: int) -> None:
        nonlocal idx
        w = float(cfg.consensus_boost) if abs(votes) >= 2 else 1.0
        sl = float(cfg.stop_loss_vol_mult * e_vol) if cfg.stop_loss_vol_mult is not None else np.nan
        tr_s = float(cfg.trailing_stop_vol_mult * e_vol) if cfg.trailing_stop_vol_mult is not None else np.nan
        rows.append({
            "intent_id": f"C1_NET:{symbol}:{idx}",
            "sleeve": f"NET_{symbol}",
            "symbol": symbol,
            "decision_ms": int(e_dec),
            "exit_decision_ms": int(x_dec),
            "side": int(side),
            "raw_weight": w,
            "priority": float(abs(votes)),
            "entry_vol_pct": float(e_vol),
            "stop_loss_pct": sl,
            "take_profit_pct": np.nan,
            "trailing_stop_pct": tr_s,
        })
        idx += 1

    for k in range(n):
        d = int(dec_ms[k])
        if d < eval_start_ms:
            continue
        sig = int(net_side[k])
        if active_side != 0 and d >= entry_dec + max_hold_ms_int:
            _emit(entry_dec, entry_dec + max_hold_ms_int, active_side, entry_vol, entry_votes)
            active_side = 0

        if active_side == 0:
            if sig != 0:
                active_side = sig
                entry_dec = d
                entry_vol = float(causal_vol[k])
                entry_votes = int(net_votes[k])
        elif sig == 0:
            _emit(entry_dec, d, active_side, entry_vol, entry_votes)
            active_side = 0
        elif sig == -active_side:
            _emit(entry_dec, d, active_side, entry_vol, entry_votes)
            active_side = sig
            entry_dec = d
            entry_vol = float(causal_vol[k])
            entry_votes = int(net_votes[k])

    if active_side != 0:
        last_d = int(dec_ms[-1])
        _emit(entry_dec, min(last_d, entry_dec + max_hold_ms_int), active_side, entry_vol, entry_votes)

    cols = [
        "intent_id", "sleeve", "symbol", "decision_ms", "exit_decision_ms", "side",
        "raw_weight", "priority", "entry_vol_pct", "stop_loss_pct", "take_profit_pct", "trailing_stop_pct",
    ]
    intents_df = pd.DataFrame(rows, columns=cols)
    return bars_1h, state_df, intents_df
