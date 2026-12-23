"""Batch 1 ABC-RESEARCH Tier 1 strategies as strictly causal Studio V2 policies.

Migrates the 9 remaining ABC Tier 1 strategies from step42_abc_research (498111a)
onto the accepted PACK-1 V2 callback interface:
    decide(view: AsofMarketView, state: FilledAccountState, model_ref: ModelRef | None)
        -> list[TargetOrderIntent]

Hard invariants:
- Zero future-fill reads: physically strips and refuses to consume next_5m_open,
  next_5m_vol, next_5m_avail_ms, v2_fill_valid, and v2_fill_slot_ms.
- ABC_PORT_3SYS_INVVOL_15X computes rolling 60d sleeve volatility strictly from
  1-bar-lagged causal close-to-close hourly returns (close[t]/close[t-1] - 1 with
  held weight W[t-1]), never from next_5m_open.
- Unified netted portfolios net sleeve target weights per symbol BEFORE emitting
  at most one TargetOrderIntent per symbol.
- Exact terminal flat before authorized_end_ms, PIT untradable unwind safety,
  can_complete_before_end() ex-ante check, and positive initial_risk_usdt on openings.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from ...step4.lanes.common import (
    HOUR_MS,
    AsofMarketView,
    FilledAccountState,
    ModelRef,
    TargetOrderIntent,
    can_complete_before_end,
)
from ..data import MAJORS_3

EPS: float = 1e-12
TOP_8: tuple[str, ...] = (
    "BTCUSDT",
    "ETHUSDT",
    "SOLUSDT",
    "BNBUSDT",
    "XRPUSDT",
    "DOGEUSDT",
    "AVAXUSDT",
    "LINKUSDT",
)

FORBIDDEN_EXEC_COLS: frozenset[str] = frozenset(
    {
        "next_5m_open",
        "next_5m_vol",
        "next_5m_avail_ms",
        "v2_fill_valid",
        "v2_fill_slot_ms",
    }
)

BATCH1_ABC_CATALOG: tuple[str, ...] = (
    "ABC_A1_A2REG_TRAIL_35V",
    "ABC_S1_BASE_48H",
    "ABC_S1_PLUS_A2REGIME",
    "ABC_S1_SIZE_DD_THROTTLE",
    "ABC_M1_PLUS_A2REGIME",
    "ABC_B1_EXACT_120H_K3",
    "ABC_PORT_3SYS_EQ_A1R_S1_B1",
    "ABC_PORT_3SYS_15X_A1R_S1_B1",
    "ABC_PORT_3SYS_INVVOL_15X",
)

BATCH1_ABC_ROTATION: frozenset[str] = frozenset(
    {
        "ABC_B1_EXACT_120H_K3",
        "ABC_PORT_3SYS_EQ_A1R_S1_B1",
        "ABC_PORT_3SYS_15X_A1R_S1_B1",
        "ABC_PORT_3SYS_INVVOL_15X",
    }
)

REQUIRED_CAUSAL_COLS: tuple[str, ...] = (
    "decision_ms",
    "symbol",
    "open",
    "high",
    "low",
    "close",
    "quote_volume",
    "taker_buy_volume",
    "taker_sell_volume",
    "rv_5m",
    "gk_5m",
    "prem_mean",
    "funding_rate_hour",
    "venue_tradable",
    "bar_valid",
    "hard_ceiling_vetoed",
)


@dataclass(frozen=True)
class CausalMatrixPanel:
    """Strictly causal (T, S) matrices. Contains ZERO next-bar / future-fill fields."""

    decision_ms: np.ndarray  # (T,) int64
    symbols: list[str]
    sym_to_idx: dict[str, int]
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    quote_volume: np.ndarray
    taker_buy_vol: np.ndarray
    taker_sell_vol: np.ndarray
    rv_5m: np.ndarray
    gk_5m: np.ndarray
    prem_mean: np.ndarray
    funding_rate: np.ndarray
    tradable: np.ndarray


def build_causal_panel(panel_1h: pd.DataFrame) -> CausalMatrixPanel:
    """Convert an extended 1h reference DataFrame into a strictly causal (T, S) panel.

    Explicitly ignores any forbidden future-fill column even if present in caller input.
    """
    missing = [col for col in REQUIRED_CAUSAL_COLS if col not in panel_1h.columns]
    if missing:
        raise ValueError(f"reference panel missing required causal columns: {missing}")

    safe_cols = [col for col in REQUIRED_CAUSAL_COLS if col not in FORBIDDEN_EXEC_COLS]
    df = panel_1h.loc[:, safe_cols]

    symbols = sorted(df["symbol"].unique().tolist())
    sym_to_idx = {s: i for i, s in enumerate(symbols)}
    grid_ms = np.sort(df["decision_ms"].unique()).astype("int64")
    t_len, n_sym = len(grid_ms), len(symbols)
    ms_to_idx = {int(t): i for i, t in enumerate(grid_ms)}

    t_idx = df["decision_ms"].map(ms_to_idx).to_numpy(dtype="int64")
    s_idx = df["symbol"].map(sym_to_idx).to_numpy(dtype="int64")

    def _mat(col: str, fill: float = np.nan) -> np.ndarray:
        arr = np.full((t_len, n_sym), fill, dtype="float64")
        arr[t_idx, s_idx] = df[col].to_numpy(dtype="float64")
        return arr

    def _bmat(col: str) -> np.ndarray:
        arr = np.zeros((t_len, n_sym), dtype=bool)
        arr[t_idx, s_idx] = df[col].fillna(False).to_numpy(dtype=bool)
        return arr

    close = _mat("close")
    tradable = (
        _bmat("bar_valid")
        & _bmat("venue_tradable")
        & (~_bmat("hard_ceiling_vetoed"))
        & np.isfinite(close)
        & (close > 0.0)
    )

    def _cmat(col: str) -> np.ndarray:
        m = _mat(col)
        m[~tradable] = np.nan
        return m

    return CausalMatrixPanel(
        decision_ms=grid_ms,
        symbols=symbols,
        sym_to_idx=sym_to_idx,
        open=_cmat("open"),
        high=_cmat("high"),
        low=_cmat("low"),
        close=np.where(tradable, close, np.nan),
        quote_volume=_cmat("quote_volume"),
        taker_buy_vol=_cmat("taker_buy_volume"),
        taker_sell_vol=_cmat("taker_sell_volume"),
        rv_5m=_cmat("rv_5m"),
        gk_5m=_cmat("gk_5m"),
        prem_mean=_cmat("prem_mean"),
        funding_rate=np.nan_to_num(_mat("funding_rate_hour", 0.0), nan=0.0),
        tradable=tradable,
    )


def _rolling_std(x: np.ndarray, w: int, min_p: int | None = None) -> np.ndarray:
    return pd.DataFrame(x).rolling(w, min_periods=min_p or w).std().to_numpy(dtype="float64")


def _rolling_mean(x: np.ndarray, w: int, min_p: int | None = None) -> np.ndarray:
    return pd.DataFrame(x).rolling(w, min_periods=min_p or w).mean().to_numpy(dtype="float64")


def _rolling_sum(x: np.ndarray, w: int, min_p: int | None = None) -> np.ndarray:
    return pd.DataFrame(x).rolling(w, min_periods=min_p or w).sum().to_numpy(dtype="float64")


def _rolling_max(x: np.ndarray, w: int, min_p: int | None = None) -> np.ndarray:
    return pd.DataFrame(x).rolling(w, min_periods=min_p or w).max().to_numpy(dtype="float64")


def _rolling_min(x: np.ndarray, w: int, min_p: int | None = None) -> np.ndarray:
    return pd.DataFrame(x).rolling(w, min_periods=min_p or w).min().to_numpy(dtype="float64")


def _shift(x: np.ndarray, n: int) -> np.ndarray:
    out = np.full_like(x, np.nan, dtype="float64")
    if n > 0:
        out[n:] = x[:-n]
    elif n == 0:
        out[:] = x
    return out


def compute_abc_features(c: CausalMatrixPanel) -> dict[str, np.ndarray]:
    """Exact causal features matching stage_a_deepen.py and stage_b_explore.py."""
    log_c = np.log(np.where(c.close > 0.0, c.close, np.nan))
    r1 = np.diff(log_c, axis=0, prepend=np.nan)
    vol_7d = np.clip(_rolling_std(r1, 168, 48) * math.sqrt(24.0), 0.005, None)
    vol_7d = np.where(np.isfinite(vol_7d), vol_7d, 0.03)

    # A1 features (12h / 168h RV & GK term structure, CLV12, ER12)
    rv12 = _rolling_sum(c.rv_5m, 12, 12)
    rv168 = _rolling_sum(c.rv_5m, 168, 84)
    gk12 = _rolling_sum(c.gk_5m, 12, 12)
    gk168 = _rolling_sum(c.gk_5m, 168, 84)
    rv_term_12 = np.sqrt(np.maximum(rv12, 0.0) / (np.maximum(rv168, 0.0) * (12.0 / 168.0) + EPS))
    gk_term_12 = np.sqrt(np.maximum(gk12, 0.0) / (np.maximum(gk168, 0.0) * (12.0 / 168.0) + EPS))
    rv12_pmin48 = _rolling_min(_shift(rv_term_12, 12), 48, 24)
    gk12_pmin48 = _rolling_min(_shift(gk_term_12, 12), 48, 24)

    hi12 = _rolling_max(c.high, 12, 12)
    lo12 = _rolling_min(c.low, 12, 12)
    clv12 = (2.0 * c.close - hi12 - lo12) / (hi12 - lo12 + EPS)
    ret12 = log_c - _shift(log_c, 12)
    er12 = np.abs(ret12) / (_rolling_sum(np.abs(r1), 12, 12) + EPS)

    # A2 14d/30d consensus regime
    ret_14d = log_c - _shift(log_c, 336)
    ret_30d = log_c - _shift(log_c, 720)
    a2_reg = np.where(
        (ret_14d > 0.0) & (ret_30d > 0.0),
        1,
        np.where((ret_14d < 0.0) & (ret_30d < 0.0), -1, 0),
    )

    # S1 features (6h / 72h RV squeeze, CLV6, taker imbalance 6h)
    rv6 = _rolling_sum(c.rv_5m, 6, 6)
    rv72 = _rolling_sum(c.rv_5m, 72, 36)
    rv_term_6_72 = np.sqrt(np.maximum(rv6, 0.0) / (np.maximum(rv72, 0.0) * (6.0 / 72.0) + EPS))
    rv6_pmin24 = _rolling_min(_shift(rv_term_6_72, 6), 24, 12)
    ret6 = log_c - _shift(log_c, 6)
    hi6 = _rolling_max(c.high, 6, 6)
    lo6 = _rolling_min(c.low, 6, 6)
    clv6 = (2.0 * c.close - hi6 - lo6) / (hi6 - lo6 + EPS)
    tot_vol = np.maximum(c.taker_buy_vol + c.taker_sell_vol, EPS)
    taker_imb_1h = (c.taker_buy_vol - c.taker_sell_vol) / tot_vol
    taker_imb_6h = _rolling_mean(taker_imb_1h, 6, 4)

    # M1 features (168h Donchian, vol_surge_6h, er24)
    hi_prev_168 = _shift(_rolling_max(c.high, 168, 120), 1)
    lo_prev_168 = _shift(_rolling_min(c.low, 168, 120), 1)
    qvol_ma72 = _rolling_mean(c.quote_volume, 72, 24)
    vol_surge_6h = _rolling_mean(c.quote_volume, 6, 4) / np.maximum(qvol_ma72, EPS)
    ret24 = log_c - _shift(log_c, 24)
    er24 = np.abs(ret24) / (_rolling_sum(np.abs(r1), 24, 24) + EPS)

    return {
        "vol_7d": vol_7d,
        "rv_term_12": rv_term_12,
        "gk_term_12": gk_term_12,
        "rv12_pmin48": rv12_pmin48,
        "gk12_pmin48": gk12_pmin48,
        "clv12": clv12,
        "ret12": ret12,
        "er12": er12,
        "a2_reg": a2_reg,
        "rv_term_6_72": rv_term_6_72,
        "rv6_pmin24": rv6_pmin24,
        "ret6": ret6,
        "clv6": clv6,
        "taker_imb_6h": taker_imb_6h,
        "hi_prev_168": hi_prev_168,
        "lo_prev_168": lo_prev_168,
        "vol_surge_6h": vol_surge_6h,
        "er24": er24,
    }


def simulate_with_exits(
    c: CausalMatrixPanel,
    vol_7d: np.ndarray,
    long_trig: np.ndarray,
    short_trig: np.ndarray,
    symbols: tuple[str, ...],
    *,
    hold_hours: int = 48,
    target_port_vol: float = 0.030,
    max_leg_lev: float = 0.60,
    atr_trail_mult: float | None = None,
    dd_throttle: bool = False,
    start_idx: int = 168,
) -> np.ndarray:
    """Exact port of stage_c_systems.py::simulate_with_exits (100% causal)."""
    t_len, n_sym = c.close.shape
    weights = np.zeros((t_len, n_sym), dtype="float64")
    sym_idxs = [c.sym_to_idx[s] for s in symbols if s in c.sym_to_idx]
    per_sym_vol = target_port_vol / max(len(sym_idxs), 1)
    close = c.close

    for s in sym_idxs:
        pos_dir = 0
        pos_w = 0.0
        rem = 0
        best_px = 0.0
        sym_eq = 1.0
        sym_pk = 1.0
        prev_px = np.nan

        for t in range(start_idx, t_len):
            px = close[t, s]
            if pos_dir != 0 and np.isfinite(px) and np.isfinite(prev_px) and prev_px > 0.0:
                sym_eq += pos_w * (px / prev_px - 1.0)
                sym_pk = max(sym_pk, sym_eq)
            if np.isfinite(px):
                prev_px = px

            if not c.tradable[t, s]:
                weights[t, s] = pos_w
                if rem > 0:
                    rem -= 1
                continue

            if pos_dir != 0:
                rem -= 1
                d_vol = max(vol_7d[t, s], 0.005)
                if pos_dir == 1:
                    best_px = max(best_px, px)
                    dd_from_peak = (best_px - px) / max(best_px, EPS)
                else:
                    best_px = min(best_px, px)
                    dd_from_peak = (px - best_px) / max(best_px, EPS)

                exit_now = rem <= 0
                if atr_trail_mult is not None and dd_from_peak >= atr_trail_mult * d_vol:
                    exit_now = True
                if exit_now:
                    pos_dir = 0
                    pos_w = 0.0

            sig = 1 if long_trig[t, s] else (-1 if short_trig[t, s] else 0)
            if sig != 0 and (pos_dir == 0 or pos_dir != sig):
                base_sz = min(max_leg_lev, per_sym_vol / max(vol_7d[t, s], 0.005))
                if dd_throttle:
                    cur_dd = (sym_pk - sym_eq) / max(sym_pk, EPS)
                    if cur_dd > 0.12:
                        base_sz *= 0.50
                pos_dir = sig
                pos_w = sig * base_sz
                rem = hold_hours
                best_px = px
            weights[t, s] = pos_w
    return weights


def run_b1_exact_causal(
    c: CausalMatrixPanel,
    *,
    rebalance_hours: int = 168,
    top_k: int = 3,
    keep_rank_k: int = 6,
    short_budget: float = 0.50,
    hedge_mode: str = "btc_1to1",
    prem_thresh: float | None = -0.0005,
    max_hold_hours: int | None = 504,
) -> np.ndarray:
    """Exact port of stage_c_systems.py::run_b1_exact_causal (100% causal)."""
    if hedge_mode != "btc_1to1":
        raise ValueError(f"unsupported hedge_mode for Batch 1: {hedge_mode!r}")

    t_len, n_sym = c.close.shape
    weights = np.zeros((t_len, n_sym), dtype="float64")
    if "BTCUSDT" not in c.sym_to_idx:
        raise ValueError("BTCUSDT required for B1 exact causal rotation")
    btc_idx = c.sym_to_idx["BTCUSDT"]
    alt_idxs = [i for i, s in enumerate(c.symbols) if s not in MAJORS_3]

    cc = np.where(c.tradable, c.close, np.nan)
    df_c = pd.DataFrame(cc)
    log_c = np.log(df_c)
    r1 = log_c.diff()
    vol_14d = (r1.rolling(336, min_periods=96).std() * math.sqrt(24.0)).to_numpy(dtype="float64")
    vol_30d = (r1.rolling(720, min_periods=168).std() * math.sqrt(24.0)).to_numpy(dtype="float64")
    v14_safe = np.where(np.isfinite(vol_14d) & (vol_14d > 0.005), vol_14d, 0.04)
    v30_safe = np.where(np.isfinite(vol_30d) & (vol_30d > 0.005), vol_30d, 0.04)

    r1_btc = r1.iloc[:, btc_idx]
    var_btc = r1_btc.rolling(720, min_periods=168).var().replace(0.0, np.nan)
    betas = np.ones((t_len, n_sym), dtype="float64")
    for j in range(n_sym):
        if j != btc_idx:
            betas[:, j] = (
                (r1.iloc[:, j].rolling(720, min_periods=168).cov(r1_btc) / var_btc)
                .clip(0.0, 3.0)
                .fillna(1.0)
                .to_numpy()
            )

    ret_14d = log_c.diff(336).to_numpy(dtype="float64")
    resid_14d = (ret_14d - betas * ret_14d[:, [btc_idx]]) / v30_safe
    neg_log_vol14 = -np.log(np.where(np.isfinite(vol_14d) & (vol_14d > 0.005), vol_14d, np.nan))
    prem_24h = _rolling_mean(c.prem_mean, 24, 12)

    score = np.full((t_len, n_sym), np.nan, dtype="float64")
    for t in range(336, t_len):
        ok = c.tradable[t] & np.isfinite(neg_log_vol14[t]) & np.isfinite(resid_14d[t])
        cnt = int(np.sum(ok))
        if cnt < 6:
            continue
        r_lv = np.empty(cnt, dtype="float64")
        r_lv[np.argsort(neg_log_vol14[t, ok], kind="mergesort")] = np.arange(cnt, dtype="float64")
        r_lv = 2.0 * (r_lv / max(1.0, cnt - 1.0)) - 1.0
        r_rm = np.empty(cnt, dtype="float64")
        r_rm[np.argsort(resid_14d[t, ok], kind="mergesort")] = np.arange(cnt, dtype="float64")
        r_rm = 2.0 * (r_rm / max(1.0, cnt - 1.0)) - 1.0
        score[t, ok] = 0.50 * r_lv + 0.50 * r_rm

    held_shorts: dict[int, int] = {}
    cur_w = np.zeros(n_sym, dtype="float64")

    for t in range(336, t_len):
        expired = False
        if max_hold_hours is not None:
            for s_i in list(held_shorts.keys()):
                if t - held_shorts[s_i] >= max_hold_hours:
                    del held_shorts[s_i]
                    cur_w[s_i] = 0.0
                    expired = True

        if (t - 336) % rebalance_hours == 0 or expired:
            elig = [i for i in alt_idxs if c.tradable[t, i] and np.isfinite(score[t, i])]
            cand = [
                i
                for i in elig
                if (
                    prem_thresh is None
                    or not np.isfinite(prem_24h[t, i])
                    or prem_24h[t, i] >= prem_thresh
                )
            ]
            if len(cand) >= top_k:
                order = np.argsort([score[t, i] for i in cand])
                ranked = [cand[j] for j in order]
                keep_set = set(ranked[:keep_rank_k])
                selected = [s_i for s_i in held_shorts if s_i in keep_set][:top_k]
                for s_i in ranked:
                    if len(selected) >= top_k:
                        break
                    if s_i not in selected:
                        selected.append(s_i)
                held_shorts = {s_i: held_shorts.get(s_i, t) for s_i in selected}

                new_w = np.zeros(n_sym, dtype="float64")
                inv_v = np.array([1.0 / v14_safe[t, i] for i in selected])
                inv_v /= inv_v.sum()
                for k_i, s_i in enumerate(selected):
                    new_w[s_i] = -short_budget * inv_v[k_i]
                new_w[btc_idx] = short_budget
                cur_w = new_w
        weights[t] = cur_w
    return weights


def compute_invvol_weights(
    c: CausalMatrixPanel,
    sleeves: list[np.ndarray],
    *,
    lookback_hours: int = 1440,
    min_periods: int = 168,
    gross_scale: float = 1.50,
    default_vol: float = 0.002,
    floor_vol: float = 0.0005,
) -> tuple[np.ndarray, np.ndarray]:
    """Strictly causal 1-bar-lagged rolling 60d inverse-vol portfolio weighting.

    Uses causal close-to-close hourly returns (c.close[t] / c.close[t-1] - 1) with held
    weight W[t-1], then shifts rolling std by 1 bar. NEVER reads next_5m_open or any
    execution column.

    Returns (combined_weights, alloc_shares).
    """
    px_df = pd.DataFrame(c.close).ffill()
    px = px_df.to_numpy(dtype="float64")
    bret = np.zeros_like(px)
    bret[1:] = np.clip(px[1:] / np.maximum(px[:-1], EPS) - 1.0, -0.5, 1.0)
    bret = np.nan_to_num(bret, nan=0.0, posinf=0.0, neginf=0.0)

    sleeve_vols = []
    for ws in sleeves:
        wh = np.zeros_like(ws)
        wh[1:] = ws[:-1]
        hp = (wh * bret).sum(axis=1)
        rv = (
            pd.Series(hp)
            .rolling(lookback_hours, min_periods=min_periods)
            .std()
            .shift(1)
            .fillna(default_vol)
            .clip(lower=floor_vol)
            .to_numpy(dtype="float64")
        )
        sleeve_vols.append(rv)

    inv_v = np.stack([1.0 / v for v in sleeve_vols], axis=1)
    shares = inv_v / np.sum(inv_v, axis=1, keepdims=True)
    combined = np.zeros_like(sleeves[0], dtype="float64")
    for k, ws in enumerate(sleeves):
        combined += shares[:, k : k + 1] * ws
    combined *= gross_scale
    return combined, shares


def latch_weights_deadband(
    weights: np.ndarray,
    *,
    abs_tol: float = 0.005,
    rel_tol: float = 0.10,
) -> np.ndarray:
    """Purely causal piecewise-constant weight latch eliminating continuous micro-churn.

    Triggers an update on bar t, symbol j when:
    - entering/exiting flat,
    - flipping sign, or
    - abs(w[t, j] - held[j]) > max(abs_tol, rel_tol * abs(held[j])).
    """
    t_len, n_sym = weights.shape
    out = np.zeros_like(weights, dtype="float64")
    held = np.zeros(n_sym, dtype="float64")
    for t in range(t_len):
        row = weights[t]
        for j in range(n_sym):
            tw = float(row[j])
            cw = float(held[j])
            if abs(tw) <= 1e-12:
                held[j] = 0.0
            elif abs(cw) <= 1e-12 or (cw * tw) < 0.0 or abs(tw - cw) > max(abs_tol, rel_tol * abs(cw)):
                held[j] = tw
        out[t] = held
    return out


def compute_batch1_strategy_weights(
    strategy_name: str,
    panel_1h: pd.DataFrame,
    params: dict[str, Any] | None = None,
) -> tuple[CausalMatrixPanel, np.ndarray, np.ndarray, dict[str, Any]]:
    """Build causal panel, exact weight matrix, risk vol matrix, and metadata for a Batch 1 strategy."""
    if strategy_name not in BATCH1_ABC_CATALOG:
        raise ValueError(f"Unknown Batch 1 ABC strategy: {strategy_name!r}")
    opts = dict(params or {})
    c = build_causal_panel(panel_1h)
    f = compute_abc_features(c)
    a2_reg = f["a2_reg"]
    vol_7d = f["vol_7d"]
    meta: dict[str, Any] = {"strategy": strategy_name}

    def _a1_a2reg(*, trail_mult: float | None = None) -> np.ndarray:
        quiet_a1 = (f["rv12_pmin48"] <= 0.78) | (f["gk12_pmin48"] <= 0.78)
        exp_a1 = (f["rv_term_12"] >= 1.15) & (f["gk_term_12"] >= 1.10)
        l_a1 = (
            quiet_a1
            & exp_a1
            & (f["ret12"] > 0.0)
            & (f["er12"] >= 0.42)
            & (f["clv12"] >= 0.50)
            & c.tradable
        )
        s_a1 = (
            quiet_a1
            & exp_a1
            & (f["ret12"] < 0.0)
            & (f["er12"] >= 0.42)
            & (f["clv12"] <= -0.50)
            & c.tradable
        )
        return simulate_with_exits(
            c,
            vol_7d,
            l_a1 & (a2_reg >= 0),
            s_a1 & (a2_reg <= 0),
            MAJORS_3,
            hold_hours=168,
            target_port_vol=0.030,
            max_leg_lev=0.80,
            atr_trail_mult=trail_mult,
        )

    def _s1(*, use_a2: bool = False, dd_throttle: bool = False) -> np.ndarray:
        sq6 = (f["rv6_pmin24"] <= 0.78) & (f["rv_term_6_72"] >= 1.20)
        l_s1 = sq6 & (f["ret6"] > 0.0) & (f["clv6"] >= 0.45) & (f["taker_imb_6h"] > 0.04) & c.tradable
        s_s1 = sq6 & (f["ret6"] < 0.0) & (f["clv6"] <= -0.45) & (f["taker_imb_6h"] < -0.04) & c.tradable
        if use_a2:
            l_s1 = l_s1 & (a2_reg >= 0)
            s_s1 = s_s1 & (a2_reg <= 0)
        return simulate_with_exits(
            c,
            vol_7d,
            l_s1,
            s_s1,
            MAJORS_3,
            hold_hours=48,
            target_port_vol=0.030,
            max_leg_lev=0.60,
            dd_throttle=dd_throttle,
        )

    def _m1_a2reg() -> np.ndarray:
        l_m1 = (c.close > f["hi_prev_168"]) & (f["vol_surge_6h"] > 1.25) & (f["er24"] > 0.30) & c.tradable
        s_m1 = (c.close < f["lo_prev_168"]) & (f["vol_surge_6h"] > 1.25) & (f["er24"] > 0.30) & c.tradable
        return simulate_with_exits(
            c,
            vol_7d,
            l_m1 & (a2_reg >= 0),
            s_m1 & (a2_reg <= 0),
            TOP_8,
            hold_hours=120,
            target_port_vol=0.030,
            max_leg_lev=0.60,
        )

    if strategy_name == "ABC_A1_A2REG_TRAIL_35V":
        weights = _a1_a2reg(trail_mult=3.5)
    elif strategy_name == "ABC_S1_BASE_48H":
        weights = _s1(use_a2=False, dd_throttle=False)
    elif strategy_name == "ABC_S1_PLUS_A2REGIME":
        weights = _s1(use_a2=True, dd_throttle=False)
    elif strategy_name == "ABC_S1_SIZE_DD_THROTTLE":
        weights = _s1(use_a2=False, dd_throttle=True)
    elif strategy_name == "ABC_M1_PLUS_A2REGIME":
        weights = _m1_a2reg()
    elif strategy_name == "ABC_B1_EXACT_120H_K3":
        weights = run_b1_exact_causal(
            c,
            rebalance_hours=120,
            top_k=3,
            keep_rank_k=6,
            short_budget=0.50,
            hedge_mode="btc_1to1",
            prem_thresh=-0.0005,
            max_hold_hours=504,
        )
    elif strategy_name in ("ABC_PORT_3SYS_EQ_A1R_S1_B1", "ABC_PORT_3SYS_15X_A1R_S1_B1"):
        w_a1r = _a1_a2reg(trail_mult=None)
        w_s1 = _s1(use_a2=False, dd_throttle=False)
        w_b1 = run_b1_exact_causal(
            c,
            rebalance_hours=168,
            top_k=3,
            keep_rank_k=6,
            short_budget=0.50,
            hedge_mode="btc_1to1",
            prem_thresh=-0.0005,
            max_hold_hours=504,
        )
        scale = (1.0 / 3.0) if strategy_name == "ABC_PORT_3SYS_EQ_A1R_S1_B1" else 0.50
        weights = scale * (w_a1r + w_s1 + w_b1)
        meta["sleeves"] = {"A1_A2REG": scale, "S1_48H": scale, "B1_168H": scale}
    else:  # ABC_PORT_3SYS_INVVOL_15X
        w_a1r = _a1_a2reg(trail_mult=None)
        w_s1 = _s1(use_a2=False, dd_throttle=False)
        w_b1 = run_b1_exact_causal(
            c,
            rebalance_hours=168,
            top_k=3,
            keep_rank_k=6,
            short_budget=0.50,
            hedge_mode="btc_1to1",
            prem_thresh=-0.0005,
            max_hold_hours=504,
        )
        raw_w, _shares = compute_invvol_weights(
            c,
            [w_a1r, w_s1, w_b1],
            lookback_hours=1440,
            min_periods=168,
            gross_scale=1.50,
        )
        abs_tol = float(opts.get("deadband_abs", 0.005))
        rel_tol = float(opts.get("deadband_rel", 0.10))
        weights = latch_weights_deadband(raw_w, abs_tol=abs_tol, rel_tol=rel_tol)
        meta["invvol_raw_weights"] = raw_w
        meta["deadband_abs"] = abs_tol
        meta["deadband_rel"] = rel_tol

    weights = np.nan_to_num(weights.astype("float64"), nan=0.0, posinf=0.0, neginf=0.0)
    return c, weights, vol_7d, meta


class AbcWeightPolicy:
    """Runnable V2 policy wrapping a strictly causal (T, S) target-weight matrix."""

    def __init__(
        self,
        policy_id: str,
        causal_panel: CausalMatrixPanel,
        target_weights: np.ndarray,
        daily_vol: np.ndarray,
        *,
        terminal_buffer_hours: int = 4,
        weight_change_eps: float = 1e-12,
        is_portfolio: bool = False,
        start_ms: int | None = None,
    ) -> None:
        self.policy_id = policy_id
        self.symbols = causal_panel.symbols
        self.sym_to_idx = causal_panel.sym_to_idx
        self._grid_ms = causal_panel.decision_ms
        self._ms_to_idx = {int(t): i for i, t in enumerate(self._grid_ms)}
        self._trad = causal_panel.tradable
        self._weights = np.nan_to_num(
            target_weights.astype("float64"), nan=0.0, posinf=0.0, neginf=0.0
        )
        self._daily_vol = daily_vol
        self.terminal_buffer_hours = int(terminal_buffer_hours)
        self.weight_change_eps = float(weight_change_eps)
        self.is_portfolio = bool(is_portfolio)
        self.start_ms = int(start_ms) if start_ms is not None else None

        # Track symbols that ever take a nonzero weight so decision checks stay tight
        active_mask = np.any(np.abs(self._weights) > self.weight_change_eps, axis=0)
        self._active_idxs = [int(j) for j in np.flatnonzero(active_mask)]
        self._active_syms = [self.symbols[j] for j in self._active_idxs]

    def _is_sym_change(self, t_idx: int, j: int, start_idx: int) -> bool:
        tw = float(self._weights[t_idx, j])
        if t_idx <= start_idx:
            return abs(tw) > self.weight_change_eps
        pw = float(self._weights[t_idx - 1, j])
        if (abs(tw) <= self.weight_change_eps) != (abs(pw) <= self.weight_change_eps):
            return True
        if (tw * pw) < 0.0:
            return True
        return abs(tw - pw) > self.weight_change_eps

    def _window_start_idx(self, start_ms: int) -> int:
        return int(np.searchsorted(self._grid_ms, int(start_ms), side="left"))

    def dense_decision_timestamps(self, start_ms: int, end_ms: int) -> list[int]:
        """Exact declared hourly UTC decision clock over [start_ms, end_ms)."""
        term_ms = int(end_ms) - self.terminal_buffer_hours * HOUR_MS
        mask = (self._grid_ms >= int(start_ms)) & (self._grid_ms < int(end_ms))
        ts = {int(t) for t in self._grid_ms[mask]}
        ts.update(range(max(int(start_ms), term_ms), int(end_ms), HOUR_MS))
        return sorted(ts)

    def decision_timestamps(self, start_ms: int, end_ms: int) -> list[int]:
        """Base clock. Replay adds account-local hourly retries after rejected orders."""
        s_ms = int(start_ms)
        e_ms = int(end_ms)
        term_ms = e_ms - self.terminal_buffer_hours * HOUR_MS
        start_idx = self._window_start_idx(s_ms)
        end_idx = int(np.searchsorted(self._grid_ms, min(e_ms, term_ms), side="left"))

        ts_set: set[int] = set()
        if start_idx < end_idx:
            # First bar inside window if any symbol carries an initial non-zero target weight
            if any(abs(float(self._weights[start_idx, j])) > self.weight_change_eps for j in self._active_idxs):
                ts_set.add(int(self._grid_ms[start_idx]))

            if end_idx - start_idx > 1 and self._active_idxs:
                sub = self._weights[start_idx:end_idx, self._active_idxs]
                prev = sub[:-1]
                curr = sub[1:]
                eps = self.weight_change_eps
                chg = (
                    ((np.abs(curr) <= eps) != (np.abs(prev) <= eps))
                    | ((curr * prev) < 0.0)
                    | (np.abs(curr - prev) > eps)
                )
                for off in np.flatnonzero(np.any(chg, axis=1)):
                    ts_set.add(int(self._grid_ms[start_idx + int(off) + 1]))

            # Include PIT tradability drops on any active symbol for safety unwind
            for j in self._active_idxs:
                col = self._trad[:, j]
                drops = np.flatnonzero(col[:-1] & (~col[1:])) + 1
                for idx in drops:
                    if start_idx <= idx < end_idx:
                        ts_set.add(int(self._grid_ms[int(idx)]))

        ts_set.update(range(max(s_ms, term_ms), e_ms, HOUR_MS))
        return sorted(ts_set)

    def decide(
        self,
        view: AsofMarketView,
        state: FilledAccountState,
        model_ref: ModelRef | None,
        *,
        retry_symbols: set[str] | None = None,
    ) -> list[TargetOrderIntent]:
        _ = model_ref
        dec_ms = int(view.decision_ms)
        term_cutoff = int(view.authorized_end_ms) - self.terminal_buffer_hours * HOUR_MS
        intents: list[TargetOrderIntent] = []

        # Terminal flat before authorized_end_ms
        if dec_ms >= term_cutoff:
            if retry_symbols is not None:
                retry_symbols.clear()
            for sym, pos in sorted(state.positions.items()):
                if abs(pos.signed_units) <= 1e-12:
                    continue
                intents.append(
                    TargetOrderIntent(
                        intent_id=f"{self.policy_id}:{state.account_id}:TERM:{sym}:{dec_ms}",
                        group_id=f"TERM:{dec_ms}",
                        symbol=sym,
                        target_units=0.0,
                        decision_ms=dec_ms,
                        release_ms=dec_ms,
                        reason="terminal_flat",
                        role="terminal",
                        sleeve=self.policy_id,
                        cohort_id=pos.cohort_id,
                        reduction_fraction=1.0,
                        reference_price=view.reference_prices.get(sym),
                        priority=1000.0,
                    )
                )
            return intents

        t_idx = self._ms_to_idx.get(dec_ms)
        if t_idx is None:
            return []

        # Consume the account's retries only on a real panel row. A missing
        # hour or quote must not silently discard a rejected target.
        retry = set() if retry_symbols is None else retry_symbols
        missed = retry.copy()
        retry.clear()
        start_idx = self._window_start_idx(self.start_ms) if self.start_ms is not None else 0
        cap = float(state.initial_capital_usdt)
        gid = f"{self.policy_id}:{dec_ms}"
        all_syms = sorted(set(self._active_syms) | set(state.positions.keys()))

        for sym in all_syms:
            pos = state.positions.get(sym)
            cur_u = float(pos.signed_units) if pos is not None else 0.0
            has_pos = abs(cur_u) > 1e-12
            vsnap = view.venue_status.get(sym)
            venue_ok = bool(vsnap and vsnap.venue_tradable)
            ref_px = view.reference_prices.get(sym)

            # Safety unwind if currently held symbol loses PIT venue tradability
            if has_pos and not venue_ok and pos is not None:
                reason = vsnap.reason if vsnap is not None else "unknown"
                intents.append(
                    TargetOrderIntent(
                        intent_id=f"{self.policy_id}:{state.account_id}:PITFLAT:{sym}:{dec_ms}",
                        group_id=f"PITFLAT:{dec_ms}",
                        symbol=sym,
                        target_units=0.0,
                        decision_ms=dec_ms,
                        release_ms=dec_ms,
                        reason=f"pit_untradable:{reason}",
                        role="safety",
                        sleeve=self.policy_id,
                        cohort_id=pos.cohort_id,
                        reduction_fraction=1.0,
                        reference_price=ref_px,
                        priority=900.0,
                    )
                )
                continue

            j = self.sym_to_idx.get(sym)
            if j is None:
                continue
            tw = float(self._weights[t_idx, j])
            is_opening_or_resize = abs(tw) > self.weight_change_eps
            # A held flat target or wrong side is never a no-op. Reprice rejected
            # entries/resizes too, without trading normal drift or rounded lots.
            wrong_side = has_pos and (not is_opening_or_resize or cur_u * tw < 0)
            if not (wrong_side or sym in missed or self._is_sym_change(t_idx, j, start_idx)):
                continue

            if is_opening_or_resize:
                if dec_ms + 2 * HOUR_MS >= term_cutoff or not can_complete_before_end(
                    dec_ms, authorized_end_ms=view.authorized_end_ms
                ):
                    continue
                if not venue_ok or ref_px is None or ref_px <= 0.0:
                    retry.add(sym)
                    continue
                targ_u = (tw * cap) / float(ref_px)
            else:
                if not has_pos:
                    continue
                targ_u = 0.0

            if not has_pos and abs(targ_u) <= 1e-12:
                continue

            same_sign = (cur_u * targ_u) > 0.0
            dv = max(0.005, float(self._daily_vol[t_idx, j]))
            red_frac: float | None = None
            coh_id: str | None = None
            if has_pos and pos is not None:
                if abs(targ_u) <= 1e-12:
                    red_frac = 1.0
                    coh_id = pos.cohort_id
                elif same_sign and abs(targ_u) < abs(cur_u):
                    red_frac = min(1.0, max(1e-6, (abs(cur_u) - abs(targ_u)) / abs(cur_u)))
                    coh_id = pos.cohort_id

            init_r: float | None = None
            if abs(targ_u) > 1e-12 and (not has_pos or not same_sign):
                init_r = abs(tw) * cap * dv

            is_hedge = sym == "BTCUSDT" and (self.policy_id == "ABC_B1_EXACT_120H_K3")
            reason = (
                "btc_hedge_refresh"
                if is_hedge
                else (
                    "flat_exit"
                    if abs(targ_u) <= 1e-12
                    else ("netted_rebalance" if self.is_portfolio else "target_rebalance")
                )
            )
            intents.append(
                TargetOrderIntent(
                    intent_id=f"{self.policy_id}:{state.account_id}:{sym}:{dec_ms}",
                    group_id=gid,
                    symbol=sym,
                    target_units=targ_u,
                    decision_ms=dec_ms,
                    release_ms=dec_ms,
                    reason=reason,
                    role="hedge" if is_hedge else "alpha",
                    sleeve=self.policy_id,
                    cohort_id=coh_id,
                    reduction_fraction=red_frac,
                    reference_price=ref_px,
                    initial_risk_usdt=init_r,
                    priority=10.0 if is_hedge else 5.0,
                )
            )
        return intents

    decide.retry_clock_ms = HOUR_MS


def build_batch1_policy(
    strategy_name: str,
    panel_1h: pd.DataFrame,
    params: dict[str, Any] | None = None,
    *,
    start_ms: int | None = None,
) -> AbcWeightPolicy:
    """Construct the runnable V2 AbcWeightPolicy for any Batch 1 ABC Tier 1 strategy."""
    c, weights, vol_7d, _ = compute_batch1_strategy_weights(strategy_name, panel_1h, params)
    return AbcWeightPolicy(
        policy_id=strategy_name,
        causal_panel=c,
        target_weights=weights,
        daily_vol=vol_7d,
        terminal_buffer_hours=4,
        is_portfolio=strategy_name.startswith("ABC_PORT_"),
        start_ms=start_ms,
    )


__all__ = [
    "BATCH1_ABC_CATALOG",
    "BATCH1_ABC_ROTATION",
    "FORBIDDEN_EXEC_COLS",
    "TOP_8",
    "AbcWeightPolicy",
    "CausalMatrixPanel",
    "build_batch1_policy",
    "build_causal_panel",
    "compute_abc_features",
    "compute_batch1_strategy_weights",
    "compute_invvol_weights",
    "latch_weights_deadband",
    "run_b1_exact_causal",
    "simulate_with_exits",
]
