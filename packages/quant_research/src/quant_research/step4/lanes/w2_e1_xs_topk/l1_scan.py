"""L1 Cross-Sectional Scan (0 L2 trials) for FAM-09 / W2-E1-XS-TOPK-24SYM.

Evaluates 4 distinct cross-sectional signal families across the PIT-masked 24-symbol
DEV Discovery universe (2022-01..2024-12; 2021-12 causal warmup):
  (a) Spot Passive Limit Absorption (z_30d(ret_W) - z_30d(ncvd_spot_W) + controls)
  (b) Retail Crowding (count_long_short_ratio z-score / level / shift)
  (c) Funding/Basis Carry + Trend / Absorption Filter
  (d) Price-Action Residual / Vol-Adjusted Momentum & Short-Term Reversal

Computes strictly causal k+1 open executable forward returns (including exact settled
mark-klines funding over the holding window and honest PIT delisting exits), exact
turnover costs (10 bp/side on every leg weight change), and 2022/2023/2024 stability
for sparse Top-K baskets (L2S2 market-neutral, L1S1 market-neutral, L2_CASH, S2_CASH,
and Top2-vs-Universe alpha).
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from quant_research.step4.compute_gate import pinned_thread_env, tier1_light_slot
from quant_research.step4.lanes.common.eval_harness import HOUR_MS, FundingLedger
from quant_research.step4.lanes.w2_e1_xs_topk.panel_builder import (
    BAR_HOURS,
    EVIDENCE_DIR,
    FUNDING_PATH,
    PANEL_PATH,
)

EVAL_START_MS: int = int(pd.Timestamp("2022-01-01T00:00:00Z").value // 10**6)
COST_BP_PER_SIDE: float = 10.0
HORIZONS_HOURS: tuple[int, ...] = (4, 24, 72, 168)
EPS: float = 1e-12
L1_JSON_PATH: Path = EVIDENCE_DIR / "l1_scan_results.json"
L1_CSV_PATH: Path = EVIDENCE_DIR / "l1_scan_table.csv"


def _zscore_mat(mat: np.ndarray, win: int, min_p: int) -> np.ndarray:
    """Strictly causal rolling z-score down axis=0 (time) for a (T, N) matrix."""
    df = pd.DataFrame(mat)
    mu = df.rolling(win, min_periods=min_p).mean()
    sd = df.rolling(win, min_periods=min_p).std()
    z = (df - mu) / sd.replace(0.0, np.nan)
    return z.to_numpy(dtype="float64")


def _xs_rank_pct(mat: np.ndarray) -> np.ndarray:
    """Cross-sectional percentile rank in [-1, +1] across finite entries per row."""
    df = pd.DataFrame(mat)
    rk = df.rank(axis=1, pct=True)
    return (2.0 * rk - 1.0).to_numpy(dtype="float64")


def load_panel_matrices(
    panel_path: Path = PANEL_PATH,
    funding_path: Path = FUNDING_PATH,
) -> dict[str, Any]:
    """Load cached 4h panel into aligned (T, N) numpy matrices plus FundingLedgers."""
    panel = pd.read_parquet(panel_path)
    fund_df = pd.read_parquet(funding_path)

    symbols = sorted(panel["symbol"].unique().tolist())
    timestamps = np.sort(panel["decision_ms"].unique().astype("int64"))
    open_ms = timestamps - BAR_HOURS * HOUR_MS
    t_len, n_sym = len(timestamps), len(symbols)

    # Pivot all numeric/bool columns cleanly onto (T, N) aligned grid
    panel = panel.sort_values(["decision_ms", "symbol"], kind="mergesort")
    # Verify exact rectangular grid
    assert len(panel) == t_len * n_sym, f"Non-rectangular panel: {len(panel)} != {t_len}*{n_sym}"

    def _mat(col: str, dtype: str = "float64") -> np.ndarray:
        return panel[col].to_numpy(dtype=dtype).reshape(t_len, n_sym)

    mats: dict[str, Any] = {
        "symbols": symbols,
        "decision_ms": timestamps,
        "open_ms": open_ms,
        "years": pd.to_datetime(timestamps, unit="ms", utc=True).year.to_numpy(dtype="int64"),
        "open": _mat("open"),
        "high": _mat("high"),
        "low": _mat("low"),
        "close": _mat("close"),
        "quote_volume": _mat("quote_volume"),
        "taker_buy_q": _mat("taker_buy_quote_volume"),
        "taker_sell_q": _mat("taker_sell_quote_volume"),
        "spot_close": _mat("spot_close"),
        "spot_qv": _mat("spot_quote_volume"),
        "spot_net_q": _mat("spot_net_taker_q"),
        "prem_mean_4h": _mat("prem_mean_4h"),
        "funding_rate": _mat("funding_rate"),
        "funding_8h_equiv": _mat("funding_8h_equiv"),
        "cum_funding_24h": _mat("cum_funding_24h"),
        "cum_funding_72h": _mat("cum_funding_72h"),
        "cum_funding_168h": _mat("cum_funding_168h"),
        "oi": _mat("sum_open_interest"),
        "oiv": _mat("sum_open_interest_value"),
        "clsr": _mat("count_long_short_ratio"),
        "oi_lag60m": _mat("oi_lag60m"),
        "clsr_lag60m": _mat("clsr_lag60m"),
        "oi_glitch": _mat("oi_drop_glitch_flag", dtype="bool"),
        "tradable": _mat("tradable", dtype="bool"),
        "tradable_ps": _mat("tradable_perp_spot", dtype="bool"),
        "rvol_7d": _mat("rvol_7d"),
        "rvol_30d": _mat("rvol_30d"),
    }

    ledgers: dict[str, FundingLedger] = {}
    for sym in symbols:
        sub = fund_df.loc[fund_df["symbol"] == sym].drop(columns=["symbol"]).reset_index(drop=True)
        ledgers[sym] = FundingLedger(sub)
    mats["ledgers"] = ledgers
    return mats


def compute_pit_forward_returns(
    mats: dict[str, Any],
    horizons_hours: tuple[int, ...] = HORIZONS_HOURS,
) -> dict[int, dict[str, np.ndarray]]:
    """Compute strictly executable k+1 open -> k+1+H open price & funding returns (T, N).

    If a symbol loses perp+spot PIT tradability during (t+1, t+1+H], exits honestly at the
    last active bar's close (never drops delisted tails).
    """
    open_px = mats["open"]
    close_px = mats["close"]
    open_ms = mats["open_ms"]
    trad_ps = mats["tradable_ps"]
    symbols = mats["symbols"]
    ledgers: dict[str, FundingLedger] = mats["ledgers"]
    t_len, n_sym = open_px.shape

    # Precompute for each (t, s) the last active bar index before delisting / gap
    # Specifically, find first bar >= t+1 where trad_ps is False (if any).
    out: dict[int, dict[str, np.ndarray]] = {}
    for hh in horizons_hours:
        h_bars = hh // BAR_HOURS
        price_ret = np.full((t_len, n_sym), np.nan, dtype="float64")
        long_fund = np.full((t_len, n_sym), np.nan, dtype="float64")

        for s_idx, sym in enumerate(symbols):
            ledger = ledgers[sym]
            op = open_px[:, s_idx]
            cl = close_px[:, s_idx]
            tr = trad_ps[:, s_idx]
            for t in range(t_len - 1):
                if not tr[t]:
                    continue
                entry_idx = t + 1
                if not tr[entry_idx] or not np.isfinite(op[entry_idx]) or op[entry_idx] <= 0.0:
                    continue
                target_exit = min(entry_idx + h_bars, t_len - 1)
                # Check if tradability drops before target_exit (e.g., MATIC delisting)
                exit_idx = target_exit
                use_close = False
                if not tr[target_exit] or not np.isfinite(op[target_exit]):
                    # Find last tradable bar in [entry_idx, target_exit]
                    active_in_win = np.flatnonzero(tr[entry_idx : target_exit + 1])
                    if len(active_in_win) == 0:
                        continue
                    exit_idx = entry_idx + int(active_in_win[-1])
                    use_close = True
                elif target_exit == t_len - 1 and entry_idx + h_bars >= t_len:
                    use_close = True

                entry_p = float(op[entry_idx])
                exit_p = float(cl[exit_idx]) if use_close else float(op[exit_idx])
                if not np.isfinite(exit_p) or exit_p <= 0.0:
                    continue
                entry_t = int(open_ms[entry_idx])
                exit_t = int(open_ms[exit_idx] + BAR_HOURS * HOUR_MS) if use_close else int(open_ms[exit_idx])
                price_ret[t, s_idx] = (exit_p - entry_p) / entry_p
                # Long-side funding cashflow (+1); short-side is exact negative (-long_fund)
                f_cf, _, _ = ledger.cashflow(
                    side=1,
                    entry_ms=entry_t,
                    exit_ms=exit_t,
                    entry_price=entry_p,
                    adverse_funding_mult=1.0,
                )
                long_fund[t, s_idx] = f_cf

        out[hh] = {"price_ret": price_ret, "long_fund": long_fund}
    return out


def build_all_xs_signals(
    mats: dict[str, Any],
    *,
    use_oi_lag60m: bool = False,
) -> dict[str, dict[str, Any]]:
    """Build all 4 families of strictly causal, PIT-masked cross-sectional signals (T, N)."""
    close = np.where(mats["tradable_ps"], mats["close"], np.nan)
    qv = np.where(mats["tradable_ps"], mats["quote_volume"], np.nan)
    p_net = np.where(mats["tradable_ps"], mats["taker_buy_q"] - mats["taker_sell_q"], np.nan)
    s_qv = np.where(mats["tradable_ps"], mats["spot_qv"], np.nan)
    s_net = np.where(mats["tradable_ps"], mats["spot_net_q"], np.nan)
    rvol30 = np.maximum(mats["rvol_30d"], 0.005)
    trad_full = mats["tradable"]
    trad_ps = mats["tradable_ps"]

    df_c = pd.DataFrame(close)
    df_qv = pd.DataFrame(qv)
    df_pnet = pd.DataFrame(p_net)
    df_sqv = pd.DataFrame(s_qv)
    df_snet = pd.DataFrame(s_net)

    # Returns (log) over 24h (6b), 72h (18b), 168h (42b), 336h (84b)
    rets: dict[int, np.ndarray] = {}
    for wh in (24, 72, 168, 336):
        wb = wh // BAR_HOURS
        rets[wh] = np.log(df_c / df_c.shift(wb)).to_numpy(dtype="float64")

    # Normalized Spot & Perp CVD over 24h, 72h, 168h
    z30 = 180  # 30d on 4h bars
    mp30 = 42  # 7d min periods
    ncvd_s: dict[int, np.ndarray] = {}
    ncvd_p: dict[int, np.ndarray] = {}
    z_ncvd_s: dict[int, np.ndarray] = {}
    z_ncvd_p: dict[int, np.ndarray] = {}
    z_ret: dict[int, np.ndarray] = {}

    for wh in (24, 72, 168):
        wb = wh // BAR_HOURS
        mp = max(2, wb // 2)
        ns = (df_snet.rolling(wb, min_periods=mp).sum() / df_sqv.rolling(wb, min_periods=mp).sum().replace(0.0, np.nan)).to_numpy(dtype="float64")
        np_ = (df_pnet.rolling(wb, min_periods=mp).sum() / df_qv.rolling(wb, min_periods=mp).sum().replace(0.0, np.nan)).to_numpy(dtype="float64")
        ncvd_s[wh] = ns
        ncvd_p[wh] = np_
        z_ncvd_s[wh] = _zscore_mat(ns, z30, mp30)
        z_ncvd_p[wh] = _zscore_mat(np_, z30, mp30)
        z_ret[wh] = _zscore_mat(rets[wh], z30, mp30)

    # Perp/Spot quote volume share 72h
    pq72 = df_qv.rolling(18, min_periods=9).sum()
    sq72 = df_sqv.rolling(18, min_periods=9).sum()
    perp_share_72 = (pq72 / (pq72 + sq72).replace(0.0, np.nan)).to_numpy(dtype="float64")
    z_perp_share_72 = _zscore_mat(perp_share_72, z30, mp30)

    # Family A: Spot Passive Limit Absorption
    abs_spot_72 = z_ret[72] - z_ncvd_s[72]
    abs_spot_24 = z_ret[24] - z_ncvd_s[24]
    abs_spot_168 = z_ret[168] - z_ncvd_s[168]
    abs_perp_72 = z_ret[72] - z_ncvd_p[72]

    # Family B: Retail Crowding (count_long_short_ratio)
    clsr_raw = mats["clsr_lag60m"] if use_oi_lag60m else mats["clsr"]
    oi_raw = mats["oi_lag60m"] if use_oi_lag60m else mats["oi"]
    log_clsr = np.log(np.where(clsr_raw > 0.0, clsr_raw, np.nan))
    z_clsr_30d = _zscore_mat(log_clsr, z30, mp30)
    z_clsr_14d = _zscore_mat(log_clsr, 84, 24)
    d_clsr_72h = (pd.DataFrame(log_clsr) - pd.DataFrame(log_clsr).shift(18)).to_numpy(dtype="float64")

    # Glitch-filtered OI 72h log change (masking 2022-03-07 extreme drop glitches)
    oi_clean = np.where(mats["oi_glitch"], np.nan, oi_raw)
    log_oi = np.log(np.where(oi_clean > 0.0, oi_clean, np.nan))
    d_oi_72h = (pd.DataFrame(log_oi) - pd.DataFrame(log_oi).shift(18)).to_numpy(dtype="float64")
    # Reject single-bar glitch artifacts exceeding +/-60% log OI jump over 72h
    d_oi_72h = np.where(np.abs(d_oi_72h) > 0.60, np.nan, d_oi_72h)
    z_doi_72h = _zscore_mat(d_oi_72h, z30, mp30)

    # Family C: Funding / Basis Carry + Trend / Absorption Filter
    cf24 = np.where(trad_ps, mats["cum_funding_24h"], np.nan)
    cf72 = np.where(trad_ps, mats["cum_funding_72h"], np.nan)
    z_cf24 = _zscore_mat(cf24, z30, mp30)
    z_cf72 = _zscore_mat(cf72, z30, mp30)
    prem_72 = pd.DataFrame(np.where(trad_ps, mats["prem_mean_4h"], np.nan)).rolling(18, min_periods=9).mean().to_numpy(dtype="float64")

    # Family D: Vol-Adjusted / BTC-Residualized Momentum & Short-Term Reversal
    symbols = mats["symbols"]
    btc_idx = symbols.index("BTCUSDT")
    log_r1 = np.log(df_c / df_c.shift(1))
    btc_r1 = log_r1.iloc[:, btc_idx]
    btc_var = btc_r1.rolling(180, min_periods=42).var().replace(0.0, np.nan)
    betas = np.full_like(close, np.nan)
    for j in range(len(symbols)):
        cov_j = log_r1.iloc[:, j].rolling(180, min_periods=42).cov(btc_r1)
        betas[:, j] = (cov_j / btc_var).to_numpy(dtype="float64")

    btc_ret_24 = rets[24][:, [btc_idx]]
    btc_ret_168 = rets[168][:, [btc_idx]]
    resid_24 = (rets[24] - betas * btc_ret_24) / rvol30
    resid_168 = (rets[168] - betas * btc_ret_168) / rvol30

    # Helper to apply mandatory PIT tradability mask (always excludes pre-listing & dead tails).
    # For OI/CLSR signals use full tradable (perp+spot+OI); for non-OI signals use full tradable
    # by default too (strictly matching universe.build_pit_tradable_mask(perp, oi_df, spot_df))!
    def _mask(arr: np.ndarray, mask: np.ndarray = trad_full) -> np.ndarray:
        return np.where(mask & np.isfinite(arr), arr, np.nan)

    signals: dict[str, dict[str, Any]] = {
        # Family A: Spot Passive Limit Absorption
        "A1_spot_abs_72h": {
            "family": "A_SPOT_ABSORPTION",
            "uses_oi": False,
            "score": _mask(abs_spot_72),
            "desc": "z_30d(ret_72h) - z_30d(ncvd_spot_72h) ranked across 24 coins",
        },
        "A2_spot_abs_24h": {
            "family": "A_SPOT_ABSORPTION",
            "uses_oi": False,
            "score": _mask(abs_spot_24),
            "desc": "z_30d(ret_24h) - z_30d(ncvd_spot_24h) ranked across 24 coins",
        },
        "A3_spot_abs_168h": {
            "family": "A_SPOT_ABSORPTION",
            "uses_oi": False,
            "score": _mask(abs_spot_168),
            "desc": "z_30d(ret_168h) - z_30d(ncvd_spot_168h) ranked across 24 coins",
        },
        "A4_spot_abs_72h_spotdom": {
            "family": "A_SPOT_ABSORPTION",
            "uses_oi": False,
            "score": _mask(np.where(z_perp_share_72 < 0.0, abs_spot_72, np.nan)),
            "desc": "Spot absorption 72h restricted to spot-dominated coins (perp_share_z_72h < 0)",
        },
        "A5_perp_abs_72h": {
            "family": "A_SPOT_ABSORPTION",
            "uses_oi": False,
            "score": _mask(abs_perp_72),
            "desc": "Perp passive absorption z_30d(ret_72h) - z_30d(ncvd_perp_72h) diagnostic",
        },
        "A6_pure_ncvd_spot_neg_72h": {
            "family": "A_SPOT_ABSORPTION",
            "uses_oi": False,
            "score": _mask(-z_ncvd_s[72]),
            "desc": "Attribution control: pure -z_30d(ncvd_spot_72h) without price return",
        },
        # Family B: Retail Crowding (CLSR)
        "B1_clsr_z30d_neg": {
            "family": "B_RETAIL_CLSR",
            "uses_oi": True,
            "score": _mask(-z_clsr_30d),
            "desc": "-z_30d(log(count_long_short_ratio)) ranked across 24 coins",
        },
        "B2_clsr_z14d_neg": {
            "family": "B_RETAIL_CLSR",
            "uses_oi": True,
            "score": _mask(-z_clsr_14d),
            "desc": "-z_14d(log(count_long_short_ratio)) ranked across 24 coins",
        },
        "B3_clsr_level_neg": {
            "family": "B_RETAIL_CLSR",
            "uses_oi": True,
            "score": _mask(-log_clsr),
            "desc": "-log(count_long_short_ratio) raw cross-sectional crowding level",
        },
        "B4_clsr_d72h_neg": {
            "family": "B_RETAIL_CLSR",
            "uses_oi": True,
            "score": _mask(-d_clsr_72h),
            "desc": "-d_72h(log(count_long_short_ratio)) 72h retail crowding shift",
        },
        "B5_clsr_oi_delev": {
            "family": "B_RETAIL_CLSR",
            "uses_oi": True,
            "score": _mask(_xs_rank_pct(-z_clsr_30d) + _xs_rank_pct(-z_doi_72h)),
            "desc": "Rank(-z_clsr_30d) + Rank(-z_d_oi_72h) retail short crowding + OI unwind",
        },
        # Family C: Funding / Basis Carry + Trend / Absorption Filter
        "C1_funding_carry_72h": {
            "family": "C_FUNDING_BASIS_CARRY",
            "uses_oi": False,
            "score": _mask(-cf72),
            "desc": "-cum_funding_72h raw cross-sectional funding carry",
        },
        "C2_funding_carry_z30d": {
            "family": "C_FUNDING_BASIS_CARRY",
            "uses_oi": False,
            "score": _mask(-z_cf72),
            "desc": "-z_30d(cum_funding_72h) cross-sectional funding dislocation",
        },
        "C3_basis_prem_72h": {
            "family": "C_FUNDING_BASIS_CARRY",
            "uses_oi": False,
            "score": _mask(-prem_72),
            "desc": "-mean_72h(premium) cross-sectional perp-spot discount carry",
        },
        "C4_carry_plus_trend": {
            "family": "C_FUNDING_BASIS_CARRY",
            "uses_oi": False,
            "score": _mask(_xs_rank_pct(-cf72) + _xs_rank_pct(rets[168] / rvol30)),
            "desc": "Rank(-cum_funding_72h) + Rank(vol_adj_mom_168h) carry + trend filter",
        },
        "C5_carry_plus_spot_abs": {
            "family": "C_FUNDING_BASIS_CARRY",
            "uses_oi": False,
            "score": _mask(_xs_rank_pct(-cf72) + _xs_rank_pct(abs_spot_72)),
            "desc": "Rank(-cum_funding_72h) + Rank(spot_abs_72h) carry + passive absorption",
        },
        "C6_fund_washout_noknife": {
            "family": "C_FUNDING_BASIS_CARRY",
            "uses_oi": False,
            "score": _mask(np.where(z_ret[24] >= -1.5, -z_cf24, np.nan)),
            "desc": "-z_30d(cum_funding_24h) excluding crash knives (z_ret_24h < -1.5)",
        },
        # Family D: Price-Action Residual / Vol-Adjusted Momentum & Reversal
        "D1_vol_adj_mom_72h": {
            "family": "D_PA_MOM_REV",
            "uses_oi": False,
            "score": _mask(rets[72] / rvol30),
            "desc": "ret_72h / rvol_30d vol-adjusted 3d cross-sectional momentum",
        },
        "D2_vol_adj_mom_168h": {
            "family": "D_PA_MOM_REV",
            "uses_oi": False,
            "score": _mask(rets[168] / rvol30),
            "desc": "ret_168h / rvol_30d vol-adjusted 7d cross-sectional momentum",
        },
        "D3_vol_adj_mom_336h": {
            "family": "D_PA_MOM_REV",
            "uses_oi": False,
            "score": _mask(rets[336] / rvol30),
            "desc": "ret_336h / rvol_30d vol-adjusted 14d cross-sectional momentum",
        },
        "D4_btc_resid_mom_168h": {
            "family": "D_PA_MOM_REV",
            "uses_oi": False,
            "score": _mask(resid_168),
            "desc": "(ret_168h - beta_btc * btc_ret_168h) / rvol_30d residual 7d momentum",
        },
        "D5_xs_st_rev_24h": {
            "family": "D_PA_MOM_REV",
            "uses_oi": False,
            "score": _mask(-rets[24] / rvol30),
            "desc": "-ret_24h / rvol_30d 24h cross-sectional short-term reversal",
        },
        "D6_xs_st_rev_72h": {
            "family": "D_PA_MOM_REV",
            "uses_oi": False,
            "score": _mask(-rets[72] / rvol30),
            "desc": "-ret_72h / rvol_30d 72h reversal (attribution baseline for A1)",
        },
        "D7_btc_resid_rev_24h": {
            "family": "D_PA_MOM_REV",
            "uses_oi": False,
            "score": _mask(-resid_24),
            "desc": "-(ret_24h - beta_btc * btc_ret_24h) / rvol_30d BTC-neutral 24h reversal",
        },
    }
    return signals


def _build_weights_for_row(
    scores: np.ndarray,
    mode: str,
    *,
    min_valid: int = 8,
) -> np.ndarray:
    """Construct sparse Top-K target weights (fixed <= 1.0x gross notional, <= 4 legs)."""
    w = np.zeros_like(scores, dtype="float64")
    valid_idx = np.flatnonzero(np.isfinite(scores))
    if len(valid_idx) < min_valid:
        return w
    order = valid_idx[np.argsort(scores[valid_idx], kind="mergesort")]
    if mode == "L2S2":
        # Top-2 Long (+0.25 each), Bottom-2 Short (-0.25 each) -> 4 legs, 1.0x gross
        w[order[-2:]] = 0.25
        w[order[:2]] = -0.25
    elif mode == "L1S1":
        # Top-1 Long (+0.50), Bottom-1 Short (-0.50) -> 2 legs, 1.0x gross
        w[order[-1]] = 0.50
        w[order[0]] = -0.50
    elif mode == "L2_CASH":
        # Top-2 Long (+0.50 each) -> 2 legs, 1.0x gross
        w[order[-2:]] = 0.50
    elif mode == "S2_CASH":
        # Bottom-2 Short (-0.50 each) -> 2 legs, 1.0x gross
        w[order[:2]] = -0.50
    elif mode == "L2_VS_UNIV":
        # Diagnostic only: Top-2 Long (+0.50 each) minus Equal-Weight Universe (-1/N each)
        w[order[-2:]] += 0.50
        w[valid_idx] -= 1.0 / float(len(valid_idx))
    else:
        raise ValueError(f"Unknown mode: {mode}")
    return w


def evaluate_l1_signal(
    score_mat: np.ndarray,
    fwd_price: np.ndarray,
    fwd_fund: np.ndarray,
    decision_ms: np.ndarray,
    years: np.ndarray,
    *,
    horizon_h: int,
    mode: str,
) -> dict[str, Any]:
    """Evaluate a cross-sectional signal on non-overlapping H-hour rebalances (averaged across phases)."""
    h_bars = horizon_h // BAR_HOURS
    eval_idx = np.flatnonzero(decision_ms >= EVAL_START_MS)
    if len(eval_idx) == 0:
        return {}
    t_start = int(eval_idx[0])
    t_end = int(eval_idx[-1]) + 1
    n_sym = score_mat.shape[1]

    # Precompute target weights for every eval bar
    w_all = np.zeros((t_end - t_start, n_sym), dtype="float64")
    for k, t in enumerate(range(t_start, t_end)):
        w_all[k] = _build_weights_for_row(score_mat[t], mode)

    # Evaluate across all H non-overlapping rebalance phases to eliminate arbitrary clock-phase luck
    # (cap at 6 evenly spaced phases for 72h/168h speed while staying exact for 4h/24h).
    phases = list(range(h_bars)) if h_bars <= 6 else [round(i * (h_bars - 1) / 5.0) for i in range(6)]
    cost_rate = COST_BP_PER_SIDE / 10_000.0

    phase_stats: list[dict[str, Any]] = []
    for ph in phases:
        idxs = np.arange(ph, t_end - t_start, h_bars, dtype="int64")
        if len(idxs) < 5:
            continue
        prev_w = np.zeros(n_sym, dtype="float64")
        gross_list = []
        price_list = []
        fund_list = []
        cost_list = []
        turn_list = []
        net_list = []
        yr_list = []

        for k in idxs:
            t = t_start + int(k)
            w = w_all[k]
            pr = fwd_price[t]
            fn = fwd_fund[t]
            # Only trade legs with valid executable forward returns
            valid_leg = np.isfinite(pr) & np.isfinite(fn)
            w_eff = np.where(valid_leg, w, 0.0)
            # Re-normalize active side weights if one leg had missing entry? No: keep exact weight (unfilled = cash)
            turnover = float(np.sum(np.abs(w_eff - prev_w)))
            cost = turnover * cost_rate
            p_pnl = float(np.nansum(w_eff * pr))
            f_pnl = float(np.nansum(w_eff * fn))
            g_pnl = p_pnl + f_pnl
            n_pnl = g_pnl - cost

            price_list.append(p_pnl)
            fund_list.append(f_pnl)
            gross_list.append(g_pnl)
            cost_list.append(cost)
            turn_list.append(turnover)
            net_list.append(n_pnl)
            yr_list.append(int(years[t]))
            prev_w = w_eff

        gross_arr = np.asarray(gross_list, dtype="float64")
        price_arr = np.asarray(price_list, dtype="float64")
        fund_arr = np.asarray(fund_list, dtype="float64")
        cost_arr = np.asarray(cost_list, dtype="float64")
        turn_arr = np.asarray(turn_list, dtype="float64")
        net_arr = np.asarray(net_list, dtype="float64")
        yr_arr = np.asarray(yr_list, dtype="int64")

        n_reb = len(net_arr)
        sd_net = float(np.std(net_arr, ddof=1)) if n_reb > 1 else 0.0
        sd_gross = float(np.std(gross_arr, ddof=1)) if n_reb > 1 else 0.0
        t_net = float(np.mean(net_arr) / (sd_net / np.sqrt(n_reb))) if sd_net > 0 else 0.0
        t_gross = float(np.mean(gross_arr) / (sd_gross / np.sqrt(n_reb))) if sd_gross > 0 else 0.0
        ann_factor = np.sqrt(8760.0 / float(horizon_h))
        sharpe_net = float(np.mean(net_arr) / sd_net * ann_factor) if sd_net > 0 else 0.0

        by_yr = {}
        for y in (2022, 2023, 2024):
            m = yr_arr == y
            by_yr[str(y)] = float(np.sum(net_arr[m]) * 100.0) if m.any() else 0.0

        tot_turn = float(np.sum(turn_arr))
        be_bp = float((np.sum(gross_arr) / tot_turn) * 10_000.0) if tot_turn > 0 else 0.0

        phase_stats.append(
            {
                "n_rebalances": n_reb,
                "gross_bps": float(np.mean(gross_arr) * 1e4),
                "price_bps": float(np.mean(price_arr) * 1e4),
                "fund_bps": float(np.mean(fund_arr) * 1e4),
                "avg_turnover": float(np.mean(turn_arr)),
                "cost_bps": float(np.mean(cost_arr) * 1e4),
                "net_bps": float(np.mean(net_arr) * 1e4),
                "cum_gross_pct": float(np.sum(gross_arr) * 100.0),
                "cum_net_pct": float(np.sum(net_arr) * 100.0),
                "t_gross": t_gross,
                "t_net": t_net,
                "sharpe_net": sharpe_net,
                "be_bp": be_bp,
                "y2022_net_pct": by_yr["2022"],
                "y2023_net_pct": by_yr["2023"],
                "y2024_net_pct": by_yr["2024"],
            }
        )

    if not phase_stats:
        return {}

    # Average across phases for robust phase-invariant L1 estimate
    keys = [k for k in phase_stats[0] if k != "n_rebalances"]
    agg = {
        "n_rebalances": round(float(np.mean([p["n_rebalances"] for p in phase_stats]))),
        "n_phases": len(phase_stats),
    }
    for k in keys:
        agg[k] = round(float(np.mean([p[k] for p in phase_stats])), 3)
    agg["years_pos"] = int(
        (agg["y2022_net_pct"] > 0.0) + (agg["y2023_net_pct"] > 0.0) + (agg["y2024_net_pct"] > 0.0)
    )
    return agg


def run_l1_scan() -> dict[str, Any]:
    """Run full 4-family L1 cross-sectional scan under Tier 1 light slot."""
    t0 = time.monotonic()
    with tier1_light_slot(requested_workers=2, timeout_s=360.0), pinned_thread_env(1):
        mats = load_panel_matrices()
        fwd_map = compute_pit_forward_returns(mats, horizons_hours=HORIZONS_HOURS)
        signals = build_all_xs_signals(mats, use_oi_lag60m=False)

        rows: list[dict[str, Any]] = []
        modes = ("L2S2", "L1S1", "L2_CASH", "S2_CASH", "L2_VS_UNIV")

        for sig_name, spec in signals.items():
            score_mat = spec["score"]
            for hh in HORIZONS_HOURS:
                fwd_p = fwd_map[hh]["price_ret"]
                fwd_f = fwd_map[hh]["long_fund"]
                for mode in modes:
                    st = evaluate_l1_signal(
                        score_mat,
                        fwd_p,
                        fwd_f,
                        mats["decision_ms"],
                        mats["years"],
                        horizon_h=hh,
                        mode=mode,
                    )
                    if not st:
                        continue
                    rows.append(
                        {
                            "signal": sig_name,
                            "family": spec["family"],
                            "uses_oi": spec["uses_oi"],
                            "horizon_h": hh,
                            "mode": mode,
                            **st,
                        }
                    )

    df = pd.DataFrame(rows)
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    df.to_csv(L1_CSV_PATH, index=False)

    # Top candidates per family across tradable modes (excluding L2_VS_UNIV benchmark)
    tradable_df = df.loc[df["mode"] != "L2_VS_UNIV"].copy()
    top_by_family: dict[str, list[dict[str, Any]]] = {}
    for fam, grp in tradable_df.groupby("family"):
        top = grp.sort_values("t_net", ascending=False).head(8)
        top_by_family[str(fam)] = top.to_dict(orient="records")

    summary = {
        "lane": "FAM-09 / W2-E1-XS-TOPK-24SYM",
        "stage": "L1_CROSS_SECTIONAL_SCAN",
        "l2_trials_used": 0,
        "tier": "discovery",
        "eval_window": "2022-01-01..2024-12-31 (2021-12 warmup)",
        "cost_bp_per_side": COST_BP_PER_SIDE,
        "elapsed_s": round(time.monotonic() - t0, 2),
        "n_configs_scanned": len(df),
        "top_by_family": top_by_family,
        "top_overall_l2s2": df.loc[df["mode"] == "L2S2"].sort_values("t_net", ascending=False).head(12).to_dict(orient="records"),
        "top_overall_l2_cash": df.loc[df["mode"] == "L2_CASH"].sort_values("t_net", ascending=False).head(12).to_dict(orient="records"),
        "top_overall_l2_vs_univ": df.loc[df["mode"] == "L2_VS_UNIV"].sort_values("t_gross", ascending=False).head(12).to_dict(orient="records"),
    }
    L1_JSON_PATH.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def main() -> None:
    summary = run_l1_scan()
    print(f"L1 Scan done in {summary['elapsed_s']}s ({summary['n_configs_scanned']} configs)")
    for fam, recs in summary["top_by_family"].items():
        print(f"\n=== {fam} (Top by Net t-stat) ===")
        for r in recs[:6]:
            print(
                f"  {r['signal']:26s} H={r['horizon_h']:3d}h {r['mode']:7s} "
                f"gr={r['gross_bps']:+6.1f}bp(f={r['fund_bps']:+4.1f}) "
                f"turn={r['avg_turnover']:.2f} cost={r['cost_bps']:4.1f}bp "
                f"net={r['net_bps']:+6.1f}bp cum={r['cum_net_pct']:+6.1f}% "
                f"t={r['t_net']:+5.2f} Sh={r['sharpe_net']:+5.2f} BE={r['be_bp']:+5.1f} "
                f"22/23/24={r['y2022_net_pct']:+.0f}/{r['y2023_net_pct']:+.0f}/{r['y2024_net_pct']:+.0f}"
            )
    print("\n=== TOP L2S2 (Market-Neutral 4-Leg) OVERALL ===")
    for r in summary["top_overall_l2s2"][:10]:
        print(
            f"  {r['signal']:26s} H={r['horizon_h']:3d}h "
            f"gr={r['gross_bps']:+6.1f}bp turn={r['avg_turnover']:.2f} "
            f"net={r['net_bps']:+6.1f}bp cum={r['cum_net_pct']:+6.1f}% "
            f"t={r['t_net']:+5.2f} Sh={r['sharpe_net']:+5.2f} BE={r['be_bp']:+5.1f} "
            f"22/23/24={r['y2022_net_pct']:+.0f}/{r['y2023_net_pct']:+.0f}/{r['y2024_net_pct']:+.0f}"
        )


if __name__ == "__main__":
    main()
