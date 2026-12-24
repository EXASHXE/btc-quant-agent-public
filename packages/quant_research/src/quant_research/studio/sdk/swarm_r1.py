"""PKG-STUDIO-SWARM-R1 — Approved Round 1 Strategies, Pluggable Modules & Synthesis Builders.

Implements all 8 Gate 0 Approved Proposals (5 Type A sleeves + 3 Type B pluggable modules),
the 12 pre-registered Stage 2.5 cross-track combinations (S25-01..S25-12), and Stage 3
netted multi-sleeve portfolio builders on the accepted PACK-1 V2 callback interface.

Hard invariants:
- Strictly causal 1h panel + S2 exogenous evaluation (available_ms <= decision_ms, zero .bfill()).
- Zero future-fill reads: physically strips and refuses to consume next_5m_* / v2_fill_*.
- Zero DXY or macro_calendar inputs.
- Distinct published daily closes for all S2 SMAs and multi-day returns BEFORE align_asof,
  with dual-endpoint validity and staleness masks.
- Decoupled entry_tradable vs exit_tradable: spot_ready, liquidity floors, and S2 availability
  gate new entries ONLY; open position exits depend strictly on perp execution tradability.
- Flatten-first on opposite signal + 0.40x cap on N2-01/N3-04; 0.60x cap on N1-03.
- Clean N1-05 split: universal 1-param N1-05-VETO vs >=96h-only 2-param N1-05-FULL.
- Pure N3-01: entry-only long soft-gate (zero hidden trailing stop).
- Read-only 24-symbol context for A1-03 on 3-major/single-asset hosts (never trades non-host).
- Inherits AbcWeightPolicy retry_clock_ms = HOUR_MS, 4h terminal FLAT_CLEAN, positive
  initial_risk_usdt, and can_complete_before_end().
"""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ...step4.universe import DEV_24_SYMBOLS
from ..data import MAJORS_3
from ..data.exogenous import (
    DAY_MS,
    HOUR_MS,
    NY_TZ,
    UTC_TZ,
    admit_exogenous_manifest,
    align_asof,
    nyse_session_bounds_ms,
    validate_daily_series,
)
from .batch1_abc import (
    EPS,
    FORBIDDEN_EXEC_COLS,
    AbcWeightPolicy,
    CausalMatrixPanel,
    _rolling_max,
    _rolling_mean,
    _rolling_min,
    _rolling_std,
    _rolling_sum,
    _shift,
    build_causal_panel,
    compute_abc_features,
    compute_invvol_weights,
    latch_weights_deadband,
    run_b1_exact_causal,
)

SWARM_R1_TYPE_A: tuple[str, ...] = (
    "SWARM-R1-N1-02",
    "SWARM-R1-N1-03",
    "SWARM-R1-N2-01",
    "SWARM-R1-N3-04",
    "SWARM-R1-A1-02",
)

SWARM_R1_S25: tuple[str, ...] = (
    "S25-01",
    "S25-02",
    "S25-03",
    "S25-04",
    "S25-05",
    "S25-06",
    "S25-07",
    "S25-08",
    "S25-09",
    "S25-10",
    "S25-11",
    "S25-12",
)

SWARM_R1_PORTFOLIOS: tuple[str, ...] = (
    "SWARM_R1_PORT_CUSTOM",
    "SWARM_R1_SYS_A1_N3_01",
)

SWARM_R1_CATALOG: tuple[str, ...] = (
    *SWARM_R1_TYPE_A,
    *SWARM_R1_S25,
    *SWARM_R1_PORTFOLIOS,
)

# Strategies that need the 24-symbol frozen panel as read-only context (or traded universe)
SWARM_R1_NEEDS_24_CONTEXT: frozenset[str] = frozenset(
    {
        "SWARM-R1-N1-03",  # trades SOLUSDT only, reads BTCUSDT close
        "SWARM-R1-A1-02",  # trades 24-symbol rotation
        "S25-05",          # ABC_S1_BASE_48H + A1-03 (24-sym read-only context)
        "S25-06",          # N1-03 + A1-03 (24-sym read-only context)
        "S25-11",          # A1-02 + A1-03 (24-sym)
        "S25-12",          # ABC_PORT_3SYS_EQ_A1R_S1_B1 + A1-03 (24-sym)
        "SWARM_R1_PORT_CUSTOM",
    }
)

SWARM_R1_EXTRA_COLS: tuple[str, ...] = (
    "up_rv_5m",
    "dn_rv_5m",
    "spot_taker_buy_volume",
    "spot_taker_sell_volume",
    "spot_ready",
)

# Anchor for A1-02 14-day schedule: 2021-12-01T00:00:00Z
A1_02_ANCHOR_MS: int = 1638316800000


@dataclass(frozen=True)
class SwarmCausalPanel:
    """Strictly causal (T, S) matrices extending CausalMatrixPanel with spot/semivariance."""

    base: CausalMatrixPanel
    up_rv_5m: np.ndarray
    dn_rv_5m: np.ndarray
    spot_taker_buy_vol: np.ndarray
    spot_taker_sell_vol: np.ndarray
    spot_ready: np.ndarray

    @property
    def decision_ms(self) -> np.ndarray:
        return self.base.decision_ms

    @property
    def symbols(self) -> list[str]:
        return self.base.symbols

    @property
    def sym_to_idx(self) -> dict[str, int]:
        return self.base.sym_to_idx

    @property
    def tradable(self) -> np.ndarray:
        return self.base.tradable


def build_swarm_causal_panel(panel_1h: pd.DataFrame) -> SwarmCausalPanel:
    """Build strictly causal Swarm panel; physically ignores any forbidden future-fill columns."""
    base = build_causal_panel(panel_1h)
    safe_cols = [c for c in panel_1h.columns if c not in FORBIDDEN_EXEC_COLS]
    df = panel_1h.loc[:, safe_cols]

    t_len, n_sym = base.close.shape
    ms_to_idx = {int(t): i for i, t in enumerate(base.decision_ms)}
    t_idx = df["decision_ms"].map(ms_to_idx).to_numpy(dtype="int64")
    s_idx = df["symbol"].map(base.sym_to_idx).to_numpy(dtype="int64")

    def _fmat(col: str) -> np.ndarray:
        arr = np.full((t_len, n_sym), np.nan, dtype="float64")
        if col in df.columns:
            arr[t_idx, s_idx] = df[col].to_numpy(dtype="float64")
        return arr

    def _bmat(col: str) -> np.ndarray:
        arr = np.zeros((t_len, n_sym), dtype=bool)
        if col in df.columns:
            arr[t_idx, s_idx] = df[col].fillna(False).to_numpy(dtype=bool)
        return arr

    spot_ready = _bmat("spot_ready") & base.tradable
    up_rv = _fmat("up_rv_5m")
    dn_rv = _fmat("dn_rv_5m")
    up_rv[~base.tradable] = np.nan
    dn_rv[~base.tradable] = np.nan

    stbuy = _fmat("spot_taker_buy_volume")
    stsell = _fmat("spot_taker_sell_volume")
    stbuy[~spot_ready] = np.nan
    stsell[~spot_ready] = np.nan

    return SwarmCausalPanel(
        base=base,
        up_rv_5m=up_rv,
        dn_rv_5m=dn_rv,
        spot_taker_buy_vol=stbuy,
        spot_taker_sell_vol=stsell,
        spot_ready=spot_ready,
    )


def _rolling_median(x: np.ndarray, w: int, min_p: int | None = None) -> np.ndarray:
    return pd.DataFrame(x).rolling(w, min_periods=min_p or w).median().to_numpy(dtype="float64")


# =============================================================================
# S2 Exogenous Distinct-Daily-Close Loaders (Zero Weekend Overweighting)
# =============================================================================


def _load_s2_raw_table(
    name: str,
    *,
    exogenous_root: Path | str | None = None,
    exogenous_data: dict[str, pd.DataFrame] | None = None,
) -> pd.DataFrame:
    """Load raw sorted daily S2 table (event_ms, available_ms, value) with cutoff checks."""
    if name in ("dxy", "macro_calendar"):
        raise ValueError(f"S2 series {name!r} is excluded in SWARM-R1")
    if exogenous_data is not None and name in exogenous_data:
        df = exogenous_data[name].copy()
    else:
        root, doc, _ = admit_exogenous_manifest(exogenous_root)
        series_map = doc.get("series", {})
        if name not in series_map or series_map[name].get("status") != "OK":
            raise ValueError(f"S2 series {name!r} unavailable in manifest")
        df = pd.read_parquet(root / series_map[name]["filename"])
    df = df.sort_values("available_ms", kind="mergesort").reset_index(drop=True)
    validate_daily_series(name, df)
    return df


def _mask_daily_gaps(
    out: np.ndarray, lag: int, available_ms: np.ndarray | None, max_gap_hours: float
) -> np.ndarray:
    """Both endpoints must lie in the same uninterrupted sequence of releases."""
    if available_ms is None:
        return out  # Value-only callers have no release clock.
    avail = np.asarray(available_ms, dtype=np.int64)
    if avail.shape != out.shape or np.any(np.diff(avail) <= 0):
        raise ValueError("available_ms must match values and strictly increase")
    if not math.isfinite(max_gap_hours) or max_gap_hours <= 0:
        raise ValueError("max_gap_hours must be finite and positive")
    if 0 < lag < len(out):
        segment = np.cumsum(np.diff(avail, prepend=avail[0]) > max_gap_hours * HOUR_MS)
        out[lag:][segment[lag:] != segment[:-lag]] = np.nan
    return out


def compute_distinct_daily_sma(
    values: np.ndarray,
    window: int,
    *,
    available_ms: np.ndarray | None = None,
    max_gap_hours: float = 120.0,
) -> np.ndarray:
    """Compute strict-min_periods SMA on distinct published daily closes BEFORE align_asof."""
    v = np.asarray(values, dtype="float64")
    w = int(window)
    if w <= 0:
        raise ValueError("SMA window must be positive")
    out = np.full(len(v), np.nan, dtype="float64")
    for i in range(w - 1, len(v)):
        seg = v[i - w + 1 : i + 1]
        if np.all(np.isfinite(seg)):
            out[i] = float(np.mean(seg))
    return _mask_daily_gaps(out, w - 1, available_ms, max_gap_hours)


def compute_distinct_daily_return(
    values: np.ndarray,
    lookback: int,
    *,
    available_ms: np.ndarray | None = None,
    max_gap_hours: float = 120.0,
) -> np.ndarray:
    """Compute L-distinct-session return with dual-endpoint finite & positive checks."""
    v = np.asarray(values, dtype="float64")
    lag = int(lookback)
    if lag <= 0:
        raise ValueError("Return lookback must be positive")
    out = np.full(len(v), np.nan, dtype="float64")
    for i in range(lag, len(v)):
        a = v[i - lag]
        b = v[i]
        if np.isfinite(a) and np.isfinite(b) and a > 0.0:
            out[i] = float(b / a - 1.0)
    return _mask_daily_gaps(out, lag, available_ms, max_gap_hours)


def compute_distinct_daily_sum(
    values: np.ndarray,
    window: int,
    *,
    available_ms: np.ndarray | None = None,
    max_gap_hours: float = 120.0,
) -> np.ndarray:
    """Compute strict-min_periods rolling sum on distinct published daily rows."""
    v = np.asarray(values, dtype="float64")
    w = int(window)
    if w <= 0:
        raise ValueError("Sum window must be positive")
    out = np.full(len(v), np.nan, dtype="float64")
    for i in range(w - 1, len(v)):
        seg = v[i - w + 1 : i + 1]
        if np.all(np.isfinite(seg)):
            out[i] = float(np.sum(seg))
    return _mask_daily_gaps(out, w - 1, available_ms, max_gap_hours)


def compute_s2_qqq_riskoff(
    decision_ms: np.ndarray,
    *,
    qqq_sma_days: int = 20,
    max_staleness_hours: float = 120.0,
    exogenous_root: Path | str | None = None,
    exogenous_data: dict[str, pd.DataFrame] | None = None,
) -> np.ndarray:
    """Causal QQQ < M-distinct-NYSE-close SMA risk-off mask (fail-closed False if stale)."""
    df = _load_s2_raw_table("qqq", exogenous_root=exogenous_root, exogenous_data=exogenous_data)
    avail = df["available_ms"].to_numpy(dtype=np.int64)
    vals = df["value"].to_numpy(dtype=np.float64)
    sma = compute_distinct_daily_sma(vals, qqq_sma_days, available_ms=avail, max_gap_hours=120.0)

    v_al, _, m_val = align_asof(decision_ms, avail, vals, max_staleness_hours=max_staleness_hours)
    s_al, _, m_sma = align_asof(decision_ms, avail, sma, max_staleness_hours=max_staleness_hours)
    return m_val & m_sma & (v_al < s_al)


def compute_n3_01_macro_riskoff(
    decision_ms: np.ndarray,
    *,
    macro_lookback_days: int = 21,
    qqq_only: bool = False,
    use_etf: bool = True,
    exogenous_root: Path | str | None = None,
    exogenous_data: dict[str, pd.DataFrame] | None = None,
) -> np.ndarray:
    """Pure S2 dual QQQ + (Stablecoin | ETF) macro-liquidity risk-off boolean mask."""
    qqq_off = compute_s2_qqq_riskoff(
        decision_ms,
        qqq_sma_days=macro_lookback_days,
        max_staleness_hours=120.0,
        exogenous_root=exogenous_root,
        exogenous_data=exogenous_data,
    )
    if qqq_only:
        return qqq_off

    sc_df = _load_s2_raw_table(
        "stablecoin_supply", exogenous_root=exogenous_root, exogenous_data=exogenous_data
    )
    sc_avail = sc_df["available_ms"].to_numpy(dtype=np.int64)
    sc_vals = sc_df["value"].to_numpy(dtype=np.float64)
    sc_ret = compute_distinct_daily_return(
        sc_vals, macro_lookback_days, available_ms=sc_avail, max_gap_hours=72.0
    )
    sc_al, _, sc_mask = align_asof(decision_ms, sc_avail, sc_ret, max_staleness_hours=72.0)
    sc_off = sc_mask & (sc_al < 0.0)

    if not use_etf:
        return qqq_off & sc_off

    etf_df = _load_s2_raw_table(
        "btc_etf_net_flow_musd", exogenous_root=exogenous_root, exogenous_data=exogenous_data
    )
    etf_avail = etf_df["available_ms"].to_numpy(dtype=np.int64)
    etf_vals = etf_df["value"].to_numpy(dtype=np.float64)
    etf_sum5 = compute_distinct_daily_sum(etf_vals, 5, available_ms=etf_avail, max_gap_hours=120.0)
    etf_al, _, etf_mask = align_asof(decision_ms, etf_avail, etf_sum5, max_staleness_hours=120.0)
    # Fail-closed False prior to 5th ETF observation (2024-01-19 06:00 UTC)
    etf_outflow = etf_mask & (etf_al < 0.0)

    return qqq_off & (sc_off | etf_outflow)


# =============================================================================
# Generalized Causal Simulator Supporting Asymmetric Short Exits & Entry Scaling
# =============================================================================


def simulate_directional_with_hooks(
    c: CausalMatrixPanel,
    vol_7d: np.ndarray,
    long_trig: np.ndarray,
    short_trig: np.ndarray,
    symbols: tuple[str, ...],
    *,
    hold_hours: int = 168,
    short_hold_hours: int | None = None,
    target_port_vol: float = 0.030,
    max_leg_lev: float = 0.80,
    atr_trail_mult: float | None = None,
    short_trail_mult: float | None = None,
    flatten_first: bool = False,
    long_entry_scale: np.ndarray | None = None,
    start_idx: int = 168,
) -> np.ndarray:
    """Strictly causal stateful simulator supporting N3-01 entry scaling, N1-05 asymmetric
    short exit compression, and flatten-first flips.

    - Open position exits depend ONLY on c.tradable[t, s] (exit_tradable).
    - long_entry_scale (shape (T,) or (T, S)) scales NEW long entries ONLY (never exits/shorts).
    - If long_entry_scale == 0.0 on bar t, the new long entry is skipped.
    """
    t_len, n_sym = c.close.shape
    weights = np.zeros((t_len, n_sym), dtype="float64")
    sym_idxs = [c.sym_to_idx[s] for s in symbols if s in c.sym_to_idx]
    per_sym_vol = target_port_vol / max(len(sym_idxs), 1)
    close = c.close

    h_long = int(hold_hours)
    h_short = int(short_hold_hours) if short_hold_hours is not None else h_long
    tr_long = atr_trail_mult
    tr_short = short_trail_mult if short_trail_mult is not None else atr_trail_mult

    for s in sym_idxs:
        pos_dir = 0
        pos_w = 0.0
        rem = 0
        best_px = 0.0

        for t in range(start_idx, t_len):
            if not c.tradable[t, s]:
                weights[t, s] = pos_w
                if rem > 0:
                    rem -= 1
                continue

            px = close[t, s]
            sig = 1 if long_trig[t, s] else (-1 if short_trig[t, s] else 0)
            just_flattened_opposite = False

            # 1) Exit check first (depends strictly on exit_tradable = c.tradable)
            if pos_dir != 0:
                rem -= 1
                d_vol = max(float(vol_7d[t, s]), 0.005)
                if pos_dir == 1:
                    best_px = max(best_px, px)
                    dd = (best_px - px) / max(best_px, EPS)
                    tr = tr_long
                else:
                    best_px = min(best_px, px)
                    dd = (px - best_px) / max(best_px, EPS)
                    tr = tr_short

                exit_now = rem <= 0
                if tr is not None and dd >= tr * d_vol:
                    exit_now = True
                if flatten_first and sig == -pos_dir:
                    exit_now = True
                    just_flattened_opposite = True

                if exit_now:
                    pos_dir = 0
                    pos_w = 0.0
                    rem = 0

            # 2) Entry check (respecting flatten_first: never open opposite on same bar)
            if sig != 0 and not just_flattened_opposite and (pos_dir == 0 or pos_dir != sig):
                base_sz = min(max_leg_lev, per_sym_vol / max(float(vol_7d[t, s]), 0.005))
                if sig == 1 and long_entry_scale is not None:
                    sc = (
                        float(long_entry_scale[t, s])
                        if long_entry_scale.ndim == 2
                        else float(long_entry_scale[t])
                    )
                    if sc <= 0.0:
                        weights[t, s] = pos_w
                        continue
                    base_sz *= sc
                pos_dir = sig
                pos_w = sig * base_sz
                rem = h_long if sig == 1 else h_short
                best_px = px

            weights[t, s] = pos_w
    return weights


# =============================================================================
# Type B Module Helpers: N1-05 (VETO & FULL) and A1-03 (Downside-Tail Trim)
# =============================================================================


def compute_n1_05_prem_pass(c: CausalMatrixPanel, prem_floor_bps: float = -5.0) -> np.ndarray:
    """Vectorized fail-open backwardation predicate: NaN or prem_24h > prem_floor_bps * 1e-4."""
    prem_24h = _rolling_mean(c.prem_mean, 24, 12)
    return (~np.isfinite(prem_24h)) | (prem_24h > float(prem_floor_bps) * 1e-4)


def resolve_n1_05_params(
    host_hold_hours: int,
    host_trail_mult: float | None,
    *,
    mode: str = "VETO",
    prem_floor_bps: float = -5.0,
    short_exit_ratio: float = 0.65,
) -> tuple[bool, float, int, float | None]:
    """Validate N1-05 mode and compute (use_veto, prem_floor_bps, short_hold, short_trail).

    Fail-closed ValueError if FULL or COMPRESS_ONLY is invoked on a host with hold_hours < 96.
    """
    m = str(mode).upper()
    if m not in ("VETO", "FULL", "COMPRESS_ONLY"):
        raise ValueError(f"Unsupported N1-05 mode: {mode!r}")
    if m in ("FULL", "COMPRESS_ONLY") and int(host_hold_hours) < 96:
        raise ValueError(
            f"N1-05-{m} strictly requires host.hold_hours >= 96 (got {host_hold_hours})"
        )
    use_veto = m in ("VETO", "FULL")
    if m in ("FULL", "COMPRESS_ONLY"):
        r = float(short_exit_ratio)
        s_hold = round(int(host_hold_hours) * r)
        s_trail = (float(host_trail_mult) * r) if host_trail_mult is not None else None
    else:
        s_hold = int(host_hold_hours)
        s_trail = host_trail_mult
    return use_veto, float(prem_floor_bps), s_hold, s_trail


def apply_a1_03_overlay(
    c: CausalMatrixPanel,
    host_weights: np.ndarray,
    *,
    K: float = 2.0,
    H: int = 24,
    breadth_only: bool = False,
    constant_pos_scale: float | None = None,
) -> tuple[np.ndarray, dict[str, Any]]:
    """Sign-aware downside-tail T08 net-long trim overlay (strictly causal).

    - Reads all available DEV_24_SYMBOLS in c as read-only market context.
    - Never modifies zero weights on non-host symbols, never increases gross exposure,
      never flips net direction, and leaves all shorts (w_i <= 0) 100% intact.
    """
    w_in = np.asarray(host_weights, dtype="float64")
    t_len, _n_sym = w_in.shape
    w_out = w_in.copy()

    if constant_pos_scale is not None:
        sc = float(constant_pos_scale)
        if not (0.0 <= sc <= 1.0):
            raise ValueError("constant_pos_scale must be in [0, 1]")
        w_out = np.where(w_in > 0.0, w_in * sc, w_in)
        return w_out, {"mode": "constant_pos_scale", "scale": sc, "active_hours": t_len}

    ctx_idxs = [i for i, s in enumerate(c.symbols) if s in DEV_24_SYMBOLS]
    d_arr = np.full(t_len, np.nan, dtype="float64")
    m_arr = np.full(t_len, np.nan, dtype="float64")

    if len(ctx_idxs) >= 16:
        close_ctx = c.close[:, ctx_idxs]
        trad_ctx = c.tradable[:, ctx_idxs]
        for t in range(24, t_len):
            ok = (
                trad_ctx[t]
                & trad_ctx[t - 24]
                & np.isfinite(close_ctx[t])
                & np.isfinite(close_ctx[t - 24])
                & (close_ctx[t] > 0.0)
                & (close_ctx[t - 24] > 0.0)
            )
            if int(np.sum(ok)) < 16:
                continue
            r24 = np.log(close_ctx[t, ok] / close_ctx[t - 24, ok])
            med_r = float(np.median(r24))
            q10_r = float(np.quantile(r24, 0.10))
            m_arr[t] = med_r
            d_arr[t] = med_r - q10_r

    expiry = -1
    active_hours = 0
    trigger_count = 0
    pos_scale_sum = 0.0
    pos_hours = 0
    k_val = float(K)
    h_val = int(H)

    for t in range(t_len):
        trig = False
        if np.isfinite(m_arr[t]) and m_arr[t] < 0.0:
            if breadth_only:
                trig = True
            elif t >= 24 * 60 and np.isfinite(d_arr[t]):
                lags = d_arr[t - 24 * 60 : t : 24]  # 60 non-overlapping 24h lags: t-24*60 .. t-24
                if len(lags) == 60 and np.all(np.isfinite(lags)):
                    med_d = float(np.median(lags))
                    if med_d > 0.0 and d_arr[t] > k_val * med_d:
                        trig = True
        if trig:
            trigger_count += 1
            expiry = max(expiry, t + h_val)

        row = w_in[t]
        pos_mask = row > 0.0
        P = float(np.sum(row[pos_mask])) if np.any(pos_mask) else 0.0
        N = max(float(np.sum(row)), 0.0)
        if P > 0.0:
            pos_hours += 1
            if t < expiry and N > 0.0:
                active_hours += 1
                scale = 1.0 - N / (2.0 * P)
                scale = min(1.0, max(0.5, scale))
                w_out[t, pos_mask] = row[pos_mask] * scale
                pos_scale_sum += scale
            else:
                pos_scale_sum += 1.0

    mean_pos_scale = (pos_scale_sum / pos_hours) if pos_hours > 0 else 1.0
    return w_out, {
        "mode": "breadth_only" if breadth_only else "a1_03",
        "K": k_val,
        "H": h_val,
        "trigger_count": trigger_count,
        "active_hours": active_hours,
        "mean_pos_scale": mean_pos_scale,
    }


# =============================================================================
# 5 Approved Type A Standalone Sleeves
# =============================================================================


def compute_n1_02_weights(
    sp: SwarmCausalPanel,
    *,
    qqq_sma_days: int = 20,
    bd_lookback_h: int = 72,
    hold_hours: int = 72,
    trail_vol_mult: float = 2.5,
    use_spot_flow: bool = True,
    use_qqq: bool = True,
    use_prem_veto: bool = False,
    prem_floor_bps: float = -5.0,
    exogenous_root: Path | str | None = None,
    exogenous_data: dict[str, pd.DataFrame] | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """SWARM-R1-N1-02: Native SHORT-ONLY ETH macro risk-off & dual-market breakdown."""
    c = sp.base
    t_len, n_sym = c.close.shape
    weights = np.zeros((t_len, n_sym), dtype="float64")
    vol_7d_mat = np.full((t_len, n_sym), 0.03, dtype="float64")
    if "ETHUSDT" not in c.sym_to_idx:
        raise ValueError("ETHUSDT required for SWARM-R1-N1-02")
    eth = c.sym_to_idx["ETHUSDT"]

    close_e = c.close[:, eth : eth + 1]
    low_e = c.low[:, eth : eth + 1]
    qvol_e = c.quote_volume[:, eth : eth + 1]
    exit_trad = c.tradable[:, eth]

    log_c = np.log(np.where(close_e > 0.0, close_e, np.nan))
    r1 = np.diff(log_c, axis=0, prepend=np.nan)
    vol_7d = np.clip(_rolling_std(r1, 168, 48) * math.sqrt(24.0), 0.005, None)[:, 0]
    vol_7d_safe = np.where(np.isfinite(vol_7d), vol_7d, 0.03)
    vol_7d_mat[:, eth] = vol_7d_safe

    lo_prev = _shift(_rolling_min(low_e, int(bd_lookback_h), int(bd_lookback_h)), 1)[:, 0]
    qvol_24h = _rolling_mean(qvol_e, 24, 12)[:, 0]

    # Unified 12h dual-market orderflow
    tb = c.taker_buy_vol[:, eth : eth + 1]
    ts = c.taker_sell_vol[:, eth : eth + 1]
    perp_imb_1h = (tb - ts) / np.maximum(tb + ts, EPS)
    timb_12h = _rolling_mean(perp_imb_1h, 12, 12)[:, 0]

    stb = sp.spot_taker_buy_vol[:, eth : eth + 1]
    sts = sp.spot_taker_sell_vol[:, eth : eth + 1]
    spot_imb_1h = (stb - sts) / np.maximum(stb + sts, EPS)
    stimb_12h = _rolling_mean(spot_imb_1h, 12, 12)[:, 0]
    spot_12h_ok = (
        _rolling_sum(sp.spot_ready[:, eth : eth + 1].astype("float64"), 12, 12)[:, 0] == 12.0
    )

    if use_qqq:
        qqq_riskoff = compute_s2_qqq_riskoff(
            c.decision_ms,
            qqq_sma_days=int(qqq_sma_days),
            max_staleness_hours=120.0,
            exogenous_root=exogenous_root,
            exogenous_data=exogenous_data,
        )
    else:
        qqq_riskoff = np.ones(t_len, dtype=bool)

    entry_trad = (
        exit_trad
        & np.isfinite(vol_7d)
        & np.isfinite(qvol_24h)
        & (qvol_24h >= 15_000_000.0)
        & np.isfinite(qvol_e[:, 0])
        & (qvol_e[:, 0] >= 3_000_000.0)
    )
    if use_spot_flow:
        entry_trad = entry_trad & spot_12h_ok

    short_trig = (
        entry_trad
        & np.isfinite(lo_prev)
        & (close_e[:, 0] < lo_prev)
        & qqq_riskoff
        & np.isfinite(timb_12h)
        & (timb_12h < 0.0)
    )
    if use_spot_flow:
        short_trig = short_trig & np.isfinite(stimb_12h) & (stimb_12h < 0.0)

    if use_prem_veto:
        prem_pass = compute_n1_05_prem_pass(c, prem_floor_bps=prem_floor_bps)[:, eth]
        short_trig = short_trig & prem_pass

    long_mat = np.zeros((t_len, n_sym), dtype=bool)
    short_mat = np.zeros((t_len, n_sym), dtype=bool)
    short_mat[:, eth] = short_trig

    weights = simulate_directional_with_hooks(
        c,
        vol_7d_mat,
        long_mat,
        short_mat,
        ("ETHUSDT",),
        hold_hours=int(hold_hours),
        target_port_vol=0.025,
        max_leg_lev=0.80,
        atr_trail_mult=float(trail_vol_mult),
        start_idx=168,
    )
    return weights, vol_7d_mat


def compute_n1_03_weights(
    sp: SwarmCausalPanel,
    *,
    bo_lookback_h: int = 72,
    rel_lookback_d: int = 7,
    hold_hours: int = 120,
    trail_vol_mult: float = 3.0,
    max_leg_lev: float = 0.60,
    use_sb_ratio: bool = True,
    use_spot_flow: bool = True,
) -> tuple[np.ndarray, np.ndarray]:
    """SWARM-R1-N1-03: Native LONG-ONLY SOL leadership + spot-confirmed momentum."""
    c = sp.base
    t_len, n_sym = c.close.shape
    vol_7d_mat = np.full((t_len, n_sym), 0.03, dtype="float64")
    if "SOLUSDT" not in c.sym_to_idx or "BTCUSDT" not in c.sym_to_idx:
        raise ValueError("SOLUSDT and BTCUSDT (read-only anchor) required for SWARM-R1-N1-03")
    sol = c.sym_to_idx["SOLUSDT"]
    btc = c.sym_to_idx["BTCUSDT"]

    close_sol = c.close[:, sol : sol + 1]
    high_sol = c.high[:, sol : sol + 1]
    qvol_sol = c.quote_volume[:, sol : sol + 1]
    close_btc = c.close[:, btc : btc + 1]

    exit_trad = c.tradable[:, sol]
    btc_ok = c.tradable[:, btc]

    log_sol = np.log(np.where(close_sol > 0.0, close_sol, np.nan))
    log_btc = np.log(np.where(close_btc > 0.0, close_btc, np.nan))
    r1_sol = np.diff(log_sol, axis=0, prepend=np.nan)
    vol_7d = np.clip(_rolling_std(r1_sol, 168, 48) * math.sqrt(24.0), 0.005, None)[:, 0]
    vol_7d_safe = np.where(np.isfinite(vol_7d), vol_7d, 0.03)
    vol_7d_mat[:, sol] = vol_7d_safe

    hi_prev = _shift(_rolling_max(high_sol, int(bo_lookback_h), int(bo_lookback_h)), 1)[:, 0]
    # Dual-endpoint validity is guaranteed because c.close is NaN wherever ~tradable
    btc_ret14d = (log_btc - _shift(log_btc, 336))[:, 0]
    log_sb = log_sol - log_btc
    sb_ret = (log_sb - _shift(log_sb, int(rel_lookback_d) * 24))[:, 0]

    stb = sp.spot_taker_buy_vol[:, sol : sol + 1]
    sts = sp.spot_taker_sell_vol[:, sol : sol + 1]
    spot_imb_1h = (stb - sts) / np.maximum(stb + sts, EPS)
    stimb_12h = _rolling_mean(spot_imb_1h, 12, 12)[:, 0]
    spot_12h_ok = (
        _rolling_sum(sp.spot_ready[:, sol : sol + 1].astype("float64"), 12, 12)[:, 0] == 12.0
    )

    qvol_24h = _rolling_mean(qvol_sol, 24, 12)[:, 0]
    entry_trad = (
        exit_trad
        & btc_ok
        & np.isfinite(vol_7d)
        & np.isfinite(qvol_24h)
        & (qvol_24h >= 5_000_000.0)
        & np.isfinite(qvol_sol[:, 0])
        & (qvol_sol[:, 0] >= 2_000_000.0)
    )
    if use_spot_flow:
        entry_trad = entry_trad & spot_12h_ok

    long_trig = (
        entry_trad
        & np.isfinite(hi_prev)
        & (close_sol[:, 0] > hi_prev)
        & np.isfinite(btc_ret14d)
        & (btc_ret14d > 0.0)
    )
    if use_sb_ratio:
        long_trig = long_trig & np.isfinite(sb_ret) & (sb_ret > 0.0)
    if use_spot_flow:
        long_trig = long_trig & np.isfinite(stimb_12h) & (stimb_12h > 0.0)

    long_mat = np.zeros((t_len, n_sym), dtype=bool)
    short_mat = np.zeros((t_len, n_sym), dtype=bool)
    long_mat[:, sol] = long_trig

    weights = simulate_directional_with_hooks(
        c,
        vol_7d_mat,
        long_mat,
        short_mat,
        ("SOLUSDT",),
        hold_hours=int(hold_hours),
        target_port_vol=0.025,
        max_leg_lev=float(max_leg_lev),
        atr_trail_mult=float(trail_vol_mult),
        start_idx=336,
    )
    return weights, vol_7d_mat


def compute_n2_01_weights(
    sp: SwarmCausalPanel,
    *,
    gk_rv_rel_min: float = 1.10,
    sv_shock_min: float = 0.25,
    hold_hours: int = 48,
    max_leg_lev: float = 0.40,
    use_gk_rv: bool = True,
    use_sv_shock: bool = True,
    use_spot_flow: bool = True,
    btc_perp_only_flow: bool = False,
    symbols: tuple[str, ...] = MAJORS_3,
    use_prem_veto: bool = False,
    prem_floor_bps: float = -5.0,
    long_entry_scale: np.ndarray | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """SWARM-R1-N2-01: 48h GK/RV expansion x signed semivariance shock x dual-venue flow."""
    c = sp.base
    t_len, n_sym = c.close.shape
    log_c = np.log(np.where(c.close > 0.0, c.close, np.nan))
    r1 = np.diff(log_c, axis=0, prepend=np.nan)
    ret_12h = log_c - _shift(log_c, 12)
    vol_7d = np.clip(_rolling_std(r1, 168, 72) * math.sqrt(24.0), 0.005, None)
    vol_7d_safe = np.where(np.isfinite(vol_7d), vol_7d, 0.03)

    gk_rv_12h = _rolling_sum(c.gk_5m, 12, 12) / (_rolling_sum(c.rv_5m, 12, 12) + EPS)
    gk_rv_168h = _rolling_sum(c.gk_5m, 168, 84) / (_rolling_sum(c.rv_5m, 168, 84) + EPS)
    gk_rv_rel = gk_rv_12h / (gk_rv_168h + EPS)

    rv_base = _rolling_mean(c.rv_5m, 168, 72)
    sv_shock_12h = (
        _rolling_mean(sp.up_rv_5m, 12, 12) - _rolling_mean(sp.dn_rv_5m, 12, 12)
    ) / (rv_base + EPS)

    p_imb_12h = _rolling_sum(c.taker_buy_vol - c.taker_sell_vol, 12, 12) / (
        _rolling_sum(c.taker_buy_vol + c.taker_sell_vol, 12, 12) + EPS
    )
    s_imb_12h = _rolling_sum(sp.spot_taker_buy_vol - sp.spot_taker_sell_vol, 12, 12) / (
        _rolling_sum(sp.spot_taker_buy_vol + sp.spot_taker_sell_vol, 12, 12) + EPS
    )

    spot_12h_ok = _rolling_sum(sp.spot_ready.astype("float64"), 12, 12) == 12.0
    liq_ok = _rolling_median(c.quote_volume, 24, 12) >= 5_000_000.0
    entry_trad = c.tradable & liq_ok & np.isfinite(vol_7d)

    gk_ok = (
        (np.isfinite(gk_rv_rel) & (gk_rv_rel >= float(gk_rv_rel_min)))
        if use_gk_rv
        else np.ones((t_len, n_sym), dtype=bool)
    )
    sv_long = (
        (np.isfinite(sv_shock_12h) & (sv_shock_12h >= float(sv_shock_min)))
        if use_sv_shock
        else np.ones((t_len, n_sym), dtype=bool)
    )
    sv_short = (
        (np.isfinite(sv_shock_12h) & (sv_shock_12h <= -float(sv_shock_min)))
        if use_sv_shock
        else np.ones((t_len, n_sym), dtype=bool)
    )

    spot_long = np.ones((t_len, n_sym), dtype=bool)
    spot_short = np.ones((t_len, n_sym), dtype=bool)
    if use_spot_flow:
        spot_long = spot_12h_ok & np.isfinite(s_imb_12h) & (s_imb_12h > 0.0)
        spot_short = spot_12h_ok & np.isfinite(s_imb_12h) & (s_imb_12h < 0.0)
        if btc_perp_only_flow and "BTCUSDT" in c.sym_to_idx:
            bi = c.sym_to_idx["BTCUSDT"]
            spot_long[:, bi] = True
            spot_short[:, bi] = True

    long_trig = (
        entry_trad
        & gk_ok
        & sv_long
        & np.isfinite(p_imb_12h)
        & (p_imb_12h > 0.0)
        & spot_long
        & np.isfinite(ret_12h)
        & (ret_12h > 0.0)
    )
    short_trig = (
        entry_trad
        & gk_ok
        & sv_short
        & np.isfinite(p_imb_12h)
        & (p_imb_12h < 0.0)
        & spot_short
        & np.isfinite(ret_12h)
        & (ret_12h < 0.0)
    )

    if use_prem_veto:
        short_trig = short_trig & compute_n1_05_prem_pass(c, prem_floor_bps=prem_floor_bps)

    # Target per-sym vol frozen at 0.010 (= 0.030 / 3) so 2-sym T06 subset keeps identical sizing
    per_sym_target = 0.010
    weights = simulate_directional_with_hooks(
        c,
        vol_7d_safe,
        long_trig,
        short_trig,
        tuple(symbols),
        hold_hours=int(hold_hours),
        target_port_vol=per_sym_target * len(symbols),
        max_leg_lev=float(max_leg_lev),
        atr_trail_mult=None,
        flatten_first=True,
        long_entry_scale=long_entry_scale,
        start_idx=168,
    )
    return weights, vol_7d_safe


def compute_n3_04_weights(
    sp: SwarmCausalPanel,
    *,
    impulse_vol_z: float = 0.9,
    proxy_lookback_days: int = 5,
    hold_hours: int = 96,
    trail_vol_mult: float = 3.0,
    max_leg_lev: float = 0.40,
    use_proxy: bool = True,
    n1_05_mode: str | None = None,
    prem_floor_bps: float = -5.0,
    short_exit_ratio: float = 0.65,
    exogenous_root: Path | str | None = None,
    exogenous_data: dict[str, pd.DataFrame] | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """SWARM-R1-N3-04: 96h NYSE-close crypto impulse confirmed by COIN/MSTR proxy."""
    c = sp.base
    t_len, n_sym = c.close.shape
    log_c = np.log(np.where(c.close > 0.0, c.close, np.nan))
    r1 = np.diff(log_c, axis=0, prepend=np.nan)
    vol_7d = np.clip(_rolling_std(r1, 168, 48) * math.sqrt(24.0), 0.005, None)
    vol_7d_safe = np.where(np.isfinite(vol_7d), vol_7d, 0.03)

    coin_df = _load_s2_raw_table(
        "coin", exogenous_root=exogenous_root, exogenous_data=exogenous_data
    )
    mstr_df = _load_s2_raw_table(
        "mstr", exogenous_root=exogenous_root, exogenous_data=exogenous_data
    )
    coin_avail = coin_df["available_ms"].to_numpy(dtype=np.int64)
    mstr_avail = mstr_df["available_ms"].to_numpy(dtype=np.int64)
    coin_retL = compute_distinct_daily_return(
        coin_df["value"].to_numpy(dtype=np.float64), int(proxy_lookback_days),
        available_ms=coin_avail, max_gap_hours=120.0,
    )
    mstr_retL = compute_distinct_daily_return(
        mstr_df["value"].to_numpy(dtype=np.float64), int(proxy_lookback_days),
        available_ms=mstr_avail, max_gap_hours=120.0,
    )

    c_al, c_age, c_mask = align_asof(c.decision_ms, coin_avail, coin_retL, max_staleness_hours=120.0)
    m_al, m_age, m_mask = align_asof(c.decision_ms, mstr_avail, mstr_retL, max_staleness_hours=120.0)
    fresh_nyse = c_mask & m_mask & (c_age < 1.5) & (m_age < 1.5)
    proxy_ret = 0.5 * (c_al + m_al)

    us_sess_ret = np.full((t_len, n_sym), np.nan, dtype="float64")
    fresh_idxs = np.flatnonzero(fresh_nyse)
    for t in fresh_idxs:
        d_ms = int(c.decision_ms[t])
        d_et = dt.datetime.fromtimestamp(d_ms / 1000.0, tz=UTC_TZ).astimezone(NY_TZ).date()
        bounds = nyse_session_bounds_ms(d_et)
        if bounds is None:
            continue
        open_ms = bounds[0]
        open_t = int(np.searchsorted(c.decision_ms, open_ms, side="right")) - 1
        if open_t < 0 or open_t >= t:
            continue
        ok = c.tradable[open_t] & c.tradable[t] & (c.close[open_t] > 0.0) & (c.close[t] > 0.0)
        us_sess_ret[t, ok] = c.close[t, ok] / c.close[open_t, ok] - 1.0

    liq_ok = _rolling_median(c.quote_volume, 24, 12) >= 5_000_000.0
    entry_trad = c.tradable & liq_ok & np.isfinite(vol_7d) & fresh_nyse[:, None]

    z = float(impulse_vol_z)
    long_trig = entry_trad & np.isfinite(us_sess_ret) & (us_sess_ret >= z * vol_7d)
    short_trig = entry_trad & np.isfinite(us_sess_ret) & (us_sess_ret <= -z * vol_7d)
    if use_proxy:
        long_trig = long_trig & (proxy_ret[:, None] > 0.0)
        short_trig = short_trig & (proxy_ret[:, None] < 0.0)

    short_hold: int | None = None
    short_trail: float | None = None
    if n1_05_mode is not None:
        use_veto, p_bps, s_hold, s_trail = resolve_n1_05_params(
            int(hold_hours),
            float(trail_vol_mult),
            mode=n1_05_mode,
            prem_floor_bps=prem_floor_bps,
            short_exit_ratio=short_exit_ratio,
        )
        if use_veto:
            short_trig = short_trig & compute_n1_05_prem_pass(c, prem_floor_bps=p_bps)
        short_hold = s_hold
        short_trail = s_trail

    weights = simulate_directional_with_hooks(
        c,
        vol_7d_safe,
        long_trig,
        short_trig,
        MAJORS_3,
        hold_hours=int(hold_hours),
        short_hold_hours=short_hold,
        target_port_vol=0.030,
        max_leg_lev=float(max_leg_lev),
        atr_trail_mult=float(trail_vol_mult),
        short_trail_mult=short_trail,
        flatten_first=True,
        start_idx=168,
    )
    return weights, vol_7d_safe


def compute_a1_02_weights(
    sp: SwarmCausalPanel,
    *,
    F: float = 144_000_000.0,
    D: int = 10,
    rank_by_vol_control: bool = False,
) -> tuple[np.ndarray, np.ndarray]:
    """SWARM-R1-A1-02: 24-symbol 14d liquidity-gated trading-share rotation (long-only)."""
    c = sp.base
    t_len, n_sym = c.close.shape
    weights = np.zeros((t_len, n_sym), dtype="float64")

    log_c = np.log(np.where(c.close > 0.0, c.close, np.nan))
    r1 = np.diff(log_c, axis=0, prepend=np.nan)
    vol_7d = np.clip(_rolling_std(r1, 168, 48) * math.sqrt(24.0), 0.005, None)
    vol_7d_safe = np.where(np.isfinite(vol_7d), vol_7d, 0.03)

    # Aggregate completed UTC days strictly causal:
    # A day ending at 00:00 UTC consists of the 24 hourly bars (t-23h .. t) with decision_ms <= t.
    # day_id = (decision_ms - 1) // DAY_MS groups (d-1) 01:00 .. d 00:00 into day_id = d-1.
    day_ids = (c.decision_ms - 1) // DAY_MS
    unique_days = np.unique(day_ids)
    day_to_pos = {int(d): i for i, d in enumerate(unique_days)}
    n_days = len(unique_days)

    day_complete = np.zeros((n_days, n_sym), dtype=bool)
    day_qvol = np.full((n_days, n_sym), np.nan, dtype="float64")
    day_net_buy = np.full((n_days, n_sym), np.nan, dtype="float64")

    # Pre-group bar indices by day_id (only read bars belonging to completed days <= current bar)
    for d_pos, d_val in enumerate(unique_days):
        idxs = np.flatnonzero(day_ids == d_val)
        if len(idxs) != 24:
            continue
        # Verify exact 24 contiguous hourly bars ending at (d_val + 1) * DAY_MS
        if int(c.decision_ms[idxs[-1]]) != int((d_val + 1) * DAY_MS):
            continue
        ok_day = np.all(c.tradable[idxs], axis=0)
        if not np.any(ok_day):
            continue
        q_sub = c.quote_volume[idxs][:, ok_day]
        tb_sub = c.taker_buy_vol[idxs][:, ok_day]
        ts_sub = c.taker_sell_vol[idxs][:, ok_day]
        fin = np.all(np.isfinite(q_sub), axis=0) & np.all(np.isfinite(tb_sub), axis=0) & np.all(
            np.isfinite(ts_sub), axis=0
        )
        ok_cols = np.flatnonzero(ok_day)[fin]
        if len(ok_cols) == 0:
            continue
        day_complete[d_pos, ok_cols] = True
        day_qvol[d_pos, ok_cols] = np.sum(c.quote_volume[idxs][:, ok_cols], axis=0)
        day_net_buy[d_pos, ok_cols] = np.sum(
            c.taker_buy_vol[idxs][:, ok_cols] - c.taker_sell_vol[idxs][:, ok_cols], axis=0
        )

    dev_idxs = [i for i, s in enumerate(c.symbols) if s in DEV_24_SYMBOLS]
    cur_w = np.zeros(n_sym, dtype="float64")
    f_floor = float(F)
    d_min = int(D)

    for t in range(t_len):
        d_ms = int(c.decision_ms[t])
        if d_ms % DAY_MS == 0:
            # At 00:00 UTC of day d, the latest completed day is day_id = (d_ms // DAY_MS) - 1
            last_day_id = (d_ms // DAY_MS) - 1
            d_pos = day_to_pos.get(last_day_id)
            is_rebal = (d_ms >= A1_02_ANCHOR_MS) and ((d_ms - A1_02_ANCHOR_MS) % (14 * DAY_MS) == 0)

            if is_rebal:
                new_w = np.zeros(n_sym, dtype="float64")
                if d_pos is not None and d_pos >= 55 and int(unique_days[d_pos - 55]) == last_day_id - 55:
                    win_comp = day_complete[d_pos - 55 : d_pos + 1]  # (56, n_sym)
                    win_q = day_qvol[d_pos - 55 : d_pos + 1]         # (56, n_sym)
                    win_nb = day_net_buy[d_pos - 55 : d_pos + 1]     # (56, n_sym)

                    elig: list[int] = []
                    for i in dev_idxs:
                        if not c.tradable[t, i]:
                            continue
                        if not np.all(win_comp[:, i]):
                            continue
                        q7 = float(np.mean(win_q[-7:, i]))
                        if np.isfinite(q7) and q7 >= f_floor:
                            elig.append(i)

                    if elig:
                        q_elig = win_q[:, elig]  # (56, len(E))
                        tot_q = np.sum(q_elig, axis=1, keepdims=True)
                        if np.all(tot_q > 0.0):
                            shares = q_elig / tot_q
                            scored: list[tuple[float, str, int]] = []
                            for k_i, sym_i in enumerate(elig):
                                pos_days = int(np.sum(win_nb[-14:, sym_i] > 0.0))
                                if pos_days < d_min:
                                    continue
                                med_recent = float(np.median(shares[-14:, k_i]))
                                med_prior = float(np.median(shares[:42, k_i]))
                                if not (med_prior > 0.0 and np.isfinite(med_recent)):
                                    continue
                                accel = med_recent / med_prior
                                if rank_by_vol_control:
                                    rank_val = float(np.mean(win_q[-7:, sym_i]))
                                    scored.append((rank_val, c.symbols[sym_i], sym_i))
                                elif accel > 1.0:
                                    scored.append((accel, c.symbols[sym_i], sym_i))

                            # Rank descending by score, tie-break symbol ascending
                            scored.sort(key=lambda x: (-x[0], x[1]))
                            for _, _, sym_i in scored[:4]:
                                new_w[sym_i] = 0.25
                cur_w = new_w
            else:
                # Daily 00:00 UTC maintenance check: exit any held symbol failing 7d floor or tradability
                for i in np.flatnonzero(cur_w > 0.0):
                    drop = not c.tradable[t, i]
                    if (
                        not drop
                        and d_pos is not None
                        and d_pos >= 6
                        and int(unique_days[d_pos - 6]) == last_day_id - 6
                    ):
                        if not np.all(day_complete[d_pos - 6 : d_pos + 1, i]):
                            drop = True
                        else:
                            q7 = float(np.mean(day_qvol[d_pos - 6 : d_pos + 1, i]))
                            if not np.isfinite(q7) or q7 < f_floor:
                                drop = True
                    if drop:
                        cur_w[i] = 0.0

        weights[t] = cur_w
    return weights, vol_7d_safe


# =============================================================================
# Host Trigger Builders for Type B Modules & Stage 2.5 Synthesis
# =============================================================================


def _a1r_triggers(c: CausalMatrixPanel, f: dict[str, np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
    quiet_a1 = (f["rv12_pmin48"] <= 0.78) | (f["gk12_pmin48"] <= 0.78)
    exp_a1 = (f["rv_term_12"] >= 1.15) & (f["gk_term_12"] >= 1.10)
    l_a1 = (
        quiet_a1
        & exp_a1
        & (f["ret12"] > 0.0)
        & (f["er12"] >= 0.42)
        & (f["clv12"] >= 0.50)
        & c.tradable
        & (f["a2_reg"] >= 0)
    )
    s_a1 = (
        quiet_a1
        & exp_a1
        & (f["ret12"] < 0.0)
        & (f["er12"] >= 0.42)
        & (f["clv12"] <= -0.50)
        & c.tradable
        & (f["a2_reg"] <= 0)
    )
    return l_a1, s_a1


def _sys_a1_triggers(c: CausalMatrixPanel, f: dict[str, np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
    quiet_a1 = (f["rv12_pmin48"] < 0.78) | (f["gk12_pmin48"] < 0.78)
    exp_a1 = (f["rv_term_12"] > 1.15) & (f["gk_term_12"] > 1.10)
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
    return l_a1, s_a1


def _s1_triggers(c: CausalMatrixPanel, f: dict[str, np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
    sq6 = (f["rv6_pmin24"] <= 0.78) & (f["rv_term_6_72"] >= 1.20)
    l_s1 = (
        sq6
        & (f["ret6"] > 0.0)
        & (f["clv6"] >= 0.45)
        & (f["taker_imb_6h"] > 0.04)
        & c.tradable
    )
    s_s1 = (
        sq6
        & (f["ret6"] < 0.0)
        & (f["clv6"] <= -0.45)
        & (f["taker_imb_6h"] < -0.04)
        & c.tradable
    )
    return l_s1, s_s1


# These defaults are also the allowlists. Data sources are shared execution context
# (callers can supply the same in-memory bundle to a whole catalog sweep).
_N1_02 = {
    "qqq_sma_days": 20,
    "bd_lookback_h": 72,
    "hold_hours": 72,
    "trail_vol_mult": 2.5,
    "use_spot_flow": True,
    "use_qqq": True,
    "prem_floor_bps": -5.0,
}
_N1_03 = {
    "bo_lookback_h": 72,
    "rel_lookback_d": 7,
    "hold_hours": 120,
    "trail_vol_mult": 3.0,
    "max_leg_lev": 0.60,
}
_N2_01 = {"gk_rv_rel_min": 1.10, "sv_shock_min": 0.25, "hold_hours": 48, "max_leg_lev": 0.40}
_N3_04 = {
    "impulse_vol_z": 0.9,
    "proxy_lookback_days": 5,
    "hold_hours": 96,
    "trail_vol_mult": 3.0,
    "max_leg_lev": 0.40,
    "use_proxy": True,
}
_A1_02 = {"F": 144_000_000.0, "D": 10}
_MACRO = {
    "macro_lookback_days": 21,
    "qqq_only": False,
    "use_etf": True,
    "riskoff_long_scale": 0.25,
    "constant_long_scale": None,
}
_PREM = {"n1_05_mode": "FULL", "prem_floor_bps": -5.0, "short_exit_ratio": 0.65}
_OVERLAY = {"K": 2.0, "H": 24, "breadth_only": False, "constant_pos_scale": None}
_DEFAULTS = {
    "SWARM-R1-N1-02": dict(_N1_02, use_prem_veto=False),
    "SWARM-R1-N1-03": dict(_N1_03, use_sb_ratio=True, use_spot_flow=True),
    "SWARM-R1-N2-01": dict(
        _N2_01,
        use_gk_rv=True,
        use_sv_shock=True,
        use_spot_flow=True,
        btc_perp_only_flow=False,
        symbols_subset=MAJORS_3,
    ),
    "SWARM-R1-N3-04": _N3_04,
    "SWARM-R1-A1-02": dict(_A1_02, rank_by_vol_control=False),
    "S25-01": _MACRO,
    "S25-02": _PREM,
    "S25-03": _MACRO | _PREM,
    "S25-04": dict(_PREM, n1_05_mode="VETO"),
    "S25-05": _OVERLAY,
    "S25-06": _N1_03 | _OVERLAY,
    "S25-07": _N1_02,
    "S25-08": dict(_N2_01, prem_floor_bps=-5.0),
    "S25-09": _N2_01 | _MACRO,
    "S25-10": _N3_04 | _PREM,
    "S25-11": _A1_02 | _OVERLAY,
    "S25-12": _OVERLAY,
    "SWARM_R1_SYS_A1_N3_01": dict(_MACRO, neutral=False),
    "SWARM_R1_PORT_CUSTOM": {
        "components": (),
        "weighting": "fixed",
        "gross_scale": 1.0,
        "deadband_abs": 0.005,
        "deadband_rel": 0.10,
        "apply_a1_03": False,
        "K": 2.0,
        "H": 24,
    },
}
_BATCH_COMPONENTS = (
    "ABC_A1_A2REG_TRAIL_35V",
    "ABC_A1_A2REG_BASE",
    "ABC_S1_BASE_48H",
    "ABC_B1_168H",
)


def _finite_number(key: str, value: Any) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"{key} must be a finite number")
    return float(value)


def _validate_param_keys(name: str, params: Any) -> None:
    if not isinstance(params, dict) or any(not isinstance(k, str) for k in params):
        raise ValueError(f"{name} params must be a dict with string keys")


def _normalize_components(components: Any, for_ledger: bool) -> list[dict]:
    if not isinstance(components, (list, tuple)) or not components:
        raise ValueError("SWARM_R1_PORT_CUSTOM requires non-empty components")
    result = []
    for comp in components:
        if not isinstance(comp, dict) or "strategy" not in comp:
            raise ValueError("Each custom component must be a dict with a strategy")
        unknown = comp.keys() - {"strategy", "weight", "params"}
        if unknown:
            raise ValueError(f"Unknown custom component keys: {unknown}")
        name = comp.get("strategy")
        params = comp.get("params", {})
        _validate_param_keys(name, params)
        if name in _BATCH_COMPONENTS:
            if params:
                raise ValueError(f"Unsupported {name} component params: {list(params)}")
        else:
            params = normalize_swarm_r1_params(name, params, for_ledger=for_ledger)
        weight = _finite_number("weight", comp.get("weight", 1.0 / len(components)))
        result.append({"strategy": name, "weight": weight, "params": params})
    return result


def normalize_swarm_r1_params(
    strategy_name: str, params: dict | None = None, *, for_ledger: bool = False
) -> dict:
    """Validate and expand strategy defaults, recursively, without changing caller input.

    For SWARM_R1_SYS_A1_N3_01, neutral=True fixes long scale at 1.0. Use this
    matched wrapper for ablations: native reference SYS-A1 has different expiry logic.
    Ledger mode drops in-memory frames while retaining explicit source paths.
    """
    if not isinstance(strategy_name, str) or strategy_name not in SWARM_R1_CATALOG:
        raise ValueError(f"Unknown SWARM-R1 strategy: {strategy_name!r}")
    if params is None:
        params = {}
    _validate_param_keys(strategy_name, params)
    defaults = _DEFAULTS[strategy_name]
    unknown = params.keys() - defaults.keys() - {"exogenous_root", "exogenous_data"}
    if unknown:
        raise ValueError(f"Unknown {strategy_name} params: {unknown}")
    opts = defaults | params
    for key, default in defaults.items():
        value = opts[key]
        if key == "components":
            opts[key] = _normalize_components(value, for_ledger)
        elif key == "symbols_subset":
            if (
                not isinstance(value, (list, tuple))
                or not value
                or any(s not in DEV_24_SYMBOLS for s in value)
                or len(set(value)) != len(value)
            ):
                raise ValueError("symbols_subset requires distinct DEV symbols")
            opts[key] = list(value)
        elif type(default) is float or (default is None and value is not None):
            opts[key] = _finite_number(key, value)
        elif type(value) is not type(default) or (type(default) is int and value <= 0):
            raise ValueError(f"Invalid {strategy_name} parameter {key}: {value!r}")
    if "n1_05_mode" in opts:
        opts["n1_05_mode"] = opts["n1_05_mode"].upper()
        resolve_n1_05_params(
            48 if strategy_name == "S25-04" else opts.get("hold_hours", 168),
            None,
            mode=opts["n1_05_mode"],
            short_exit_ratio=opts["short_exit_ratio"],
        )
    if "weighting" in opts and opts["weighting"] not in ("fixed", "invvol"):
        raise ValueError("weighting must be fixed or invvol")
    if opts.get("neutral"):
        if opts["constant_long_scale"] not in (None, 1.0):
            raise ValueError("neutral=True conflicts with constant_long_scale")
        opts["constant_long_scale"] = 1.0
    if "neutral" in opts and opts["constant_long_scale"] == 1.0:
        opts["neutral"] = True
    if opts.get("exogenous_root") is not None:
        if not isinstance(opts["exogenous_root"], (str, Path)) or not str(opts["exogenous_root"]):
            raise ValueError("exogenous_root must be a path")
        opts["exogenous_root"] = str(opts["exogenous_root"])
    data = opts.get("exogenous_data")
    if data is not None and (
        not isinstance(data, dict)
        or any(not isinstance(k, str) or not isinstance(v, pd.DataFrame) for k, v in data.items())
    ):
        raise ValueError("exogenous_data must map series names to DataFrames")
    if for_ledger:
        opts.pop("exogenous_data", None)
    return opts


def _make_n3_01_scale(
    decision_ms: np.ndarray, opts: dict[str, Any]
) -> np.ndarray | None:
    if opts.get("constant_long_scale") is not None:
        return np.full(len(decision_ms), float(opts["constant_long_scale"]), dtype="float64")
    riskoff = compute_n3_01_macro_riskoff(
        decision_ms,
        macro_lookback_days=opts["macro_lookback_days"],
        qqq_only=opts["qqq_only"],
        use_etf=opts["use_etf"],
        exogenous_root=opts.get("exogenous_root"),
        exogenous_data=opts.get("exogenous_data"),
    )
    sc = opts["riskoff_long_scale"]
    return np.where(riskoff, sc, 1.0)


def compute_swarm_r1_weights(
    strategy_name: str,
    panel_1h: pd.DataFrame,
    params: dict[str, Any] | None = None,
) -> tuple[CausalMatrixPanel, np.ndarray, np.ndarray, dict[str, Any]]:
    """Build strictly causal panel, weight matrix, daily vol, and metadata for any Swarm R1 strategy."""
    opts = normalize_swarm_r1_params(strategy_name, params)
    sp = build_swarm_causal_panel(panel_1h)
    c = sp.base
    meta: dict[str, Any] = {"strategy": strategy_name}

    if strategy_name == "SWARM-R1-N1-02":
        w, v = compute_n1_02_weights(
            sp,
            qqq_sma_days=opts["qqq_sma_days"],
            bd_lookback_h=opts["bd_lookback_h"],
            hold_hours=opts["hold_hours"],
            trail_vol_mult=opts["trail_vol_mult"],
            use_spot_flow=opts["use_spot_flow"],
            use_qqq=opts["use_qqq"],
            use_prem_veto=opts["use_prem_veto"],
            prem_floor_bps=opts["prem_floor_bps"],
            exogenous_root=opts.get("exogenous_root"),
            exogenous_data=opts.get("exogenous_data"),
        )
    elif strategy_name == "SWARM-R1-N1-03":
        w, v = compute_n1_03_weights(
            sp,
            bo_lookback_h=opts["bo_lookback_h"],
            rel_lookback_d=opts["rel_lookback_d"],
            hold_hours=opts["hold_hours"],
            trail_vol_mult=opts["trail_vol_mult"],
            max_leg_lev=opts["max_leg_lev"],
            use_sb_ratio=opts["use_sb_ratio"],
            use_spot_flow=opts["use_spot_flow"],
        )
    elif strategy_name == "SWARM-R1-N2-01":
        syms = tuple(opts["symbols_subset"])
        w, v = compute_n2_01_weights(
            sp,
            gk_rv_rel_min=opts["gk_rv_rel_min"],
            sv_shock_min=opts["sv_shock_min"],
            hold_hours=opts["hold_hours"],
            max_leg_lev=opts["max_leg_lev"],
            use_gk_rv=opts["use_gk_rv"],
            use_sv_shock=opts["use_sv_shock"],
            use_spot_flow=opts["use_spot_flow"],
            btc_perp_only_flow=opts["btc_perp_only_flow"],
            symbols=syms,
        )
    elif strategy_name == "SWARM-R1-N3-04":
        w, v = compute_n3_04_weights(
            sp,
            impulse_vol_z=opts["impulse_vol_z"],
            proxy_lookback_days=opts["proxy_lookback_days"],
            hold_hours=opts["hold_hours"],
            trail_vol_mult=opts["trail_vol_mult"],
            max_leg_lev=opts["max_leg_lev"],
            use_proxy=opts["use_proxy"],
            exogenous_root=opts.get("exogenous_root"),
            exogenous_data=opts.get("exogenous_data"),
        )
    elif strategy_name == "SWARM-R1-A1-02":
        w, v = compute_a1_02_weights(
            sp,
            F=opts["F"],
            D=opts["D"],
            rank_by_vol_control=opts["rank_by_vol_control"],
        )
    elif strategy_name == "SWARM_R1_SYS_A1_N3_01":
        f = compute_abc_features(c)
        v = f["vol_7d"]
        l_a1, s_a1 = _sys_a1_triggers(c, f)
        l_scale = _make_n3_01_scale(c.decision_ms, opts)
        w = simulate_directional_with_hooks(
            c,
            v,
            l_a1,
            s_a1,
            MAJORS_3,
            hold_hours=168,
            target_port_vol=0.030,
            max_leg_lev=0.80,
            atr_trail_mult=None,
            long_entry_scale=l_scale,
        )
    elif strategy_name == "S25-01":
        f = compute_abc_features(c)
        v = f["vol_7d"]
        l_a1, s_a1 = _a1r_triggers(c, f)
        l_scale = _make_n3_01_scale(c.decision_ms, opts)
        w = simulate_directional_with_hooks(
            c,
            v,
            l_a1,
            s_a1,
            MAJORS_3,
            hold_hours=168,
            target_port_vol=0.030,
            max_leg_lev=0.80,
            atr_trail_mult=3.5,
            long_entry_scale=l_scale,
        )
    elif strategy_name == "S25-02":
        f = compute_abc_features(c)
        v = f["vol_7d"]
        l_a1, s_a1 = _a1r_triggers(c, f)
        mode = opts["n1_05_mode"]
        use_veto, p_bps, s_hold, s_trail = resolve_n1_05_params(
            168,
            3.5,
            mode=mode,
            prem_floor_bps=opts["prem_floor_bps"],
            short_exit_ratio=opts["short_exit_ratio"],
        )
        if use_veto:
            s_a1 = s_a1 & compute_n1_05_prem_pass(c, prem_floor_bps=p_bps)
        w = simulate_directional_with_hooks(
            c,
            v,
            l_a1,
            s_a1,
            MAJORS_3,
            hold_hours=168,
            short_hold_hours=s_hold,
            target_port_vol=0.030,
            max_leg_lev=0.80,
            atr_trail_mult=3.5,
            short_trail_mult=s_trail,
        )
    elif strategy_name == "S25-03":
        f = compute_abc_features(c)
        v = f["vol_7d"]
        l_a1, s_a1 = _a1r_triggers(c, f)
        l_scale = _make_n3_01_scale(c.decision_ms, opts)
        mode = opts["n1_05_mode"]
        use_veto, p_bps, s_hold, s_trail = resolve_n1_05_params(
            168,
            3.5,
            mode=mode,
            prem_floor_bps=opts["prem_floor_bps"],
            short_exit_ratio=opts["short_exit_ratio"],
        )
        if use_veto:
            s_a1 = s_a1 & compute_n1_05_prem_pass(c, prem_floor_bps=p_bps)
        w = simulate_directional_with_hooks(
            c,
            v,
            l_a1,
            s_a1,
            MAJORS_3,
            hold_hours=168,
            short_hold_hours=s_hold,
            target_port_vol=0.030,
            max_leg_lev=0.80,
            atr_trail_mult=3.5,
            short_trail_mult=s_trail,
            long_entry_scale=l_scale,
        )
    elif strategy_name == "S25-04":
        f = compute_abc_features(c)
        v = f["vol_7d"]
        l_s1, s_s1 = _s1_triggers(c, f)
        mode = opts["n1_05_mode"]
        use_veto, p_bps, s_hold, s_trail = resolve_n1_05_params(
            48,
            None,
            mode=mode,
            prem_floor_bps=opts["prem_floor_bps"],
            short_exit_ratio=opts["short_exit_ratio"],
        )
        if use_veto:
            s_s1 = s_s1 & compute_n1_05_prem_pass(c, prem_floor_bps=p_bps)
        w = simulate_directional_with_hooks(
            c,
            v,
            l_s1,
            s_s1,
            MAJORS_3,
            hold_hours=48,
            short_hold_hours=s_hold,
            target_port_vol=0.030,
            max_leg_lev=0.60,
            atr_trail_mult=None,
            short_trail_mult=s_trail,
        )
    elif strategy_name == "S25-05":
        f = compute_abc_features(c)
        v = f["vol_7d"]
        l_s1, s_s1 = _s1_triggers(c, f)
        w_host = simulate_directional_with_hooks(
            c, v, l_s1, s_s1, MAJORS_3, hold_hours=48, target_port_vol=0.030, max_leg_lev=0.60
        )
        w, ov_meta = apply_a1_03_overlay(
            c,
            w_host,
            K=opts["K"],
            H=opts["H"],
            breadth_only=opts["breadth_only"],
            constant_pos_scale=opts["constant_pos_scale"],
        )
        meta["overlay"] = ov_meta
    elif strategy_name == "S25-06":
        w_host, v = compute_n1_03_weights(
            sp,
            bo_lookback_h=opts["bo_lookback_h"],
            rel_lookback_d=opts["rel_lookback_d"],
            hold_hours=opts["hold_hours"],
            trail_vol_mult=opts["trail_vol_mult"],
            max_leg_lev=opts["max_leg_lev"],
        )
        w, ov_meta = apply_a1_03_overlay(
            c,
            w_host,
            K=opts["K"],
            H=opts["H"],
            breadth_only=opts["breadth_only"],
            constant_pos_scale=opts["constant_pos_scale"],
        )
        meta["overlay"] = ov_meta
    elif strategy_name == "S25-07":
        w, v = compute_n1_02_weights(
            sp,
            qqq_sma_days=opts["qqq_sma_days"],
            bd_lookback_h=opts["bd_lookback_h"],
            hold_hours=opts["hold_hours"],
            trail_vol_mult=opts["trail_vol_mult"],
            use_spot_flow=opts["use_spot_flow"],
            use_qqq=opts["use_qqq"],
            use_prem_veto=True,
            prem_floor_bps=opts["prem_floor_bps"],
            exogenous_root=opts.get("exogenous_root"),
            exogenous_data=opts.get("exogenous_data"),
        )
    elif strategy_name == "S25-08":
        w, v = compute_n2_01_weights(
            sp,
            gk_rv_rel_min=opts["gk_rv_rel_min"],
            sv_shock_min=opts["sv_shock_min"],
            hold_hours=opts["hold_hours"],
            max_leg_lev=opts["max_leg_lev"],
            use_prem_veto=True,
            prem_floor_bps=opts["prem_floor_bps"],
        )
    elif strategy_name == "S25-09":
        l_scale = _make_n3_01_scale(c.decision_ms, opts)
        w, v = compute_n2_01_weights(
            sp,
            gk_rv_rel_min=opts["gk_rv_rel_min"],
            sv_shock_min=opts["sv_shock_min"],
            hold_hours=opts["hold_hours"],
            max_leg_lev=opts["max_leg_lev"],
            long_entry_scale=l_scale,
        )
    elif strategy_name == "S25-10":
        w, v = compute_n3_04_weights(
            sp,
            impulse_vol_z=opts["impulse_vol_z"],
            proxy_lookback_days=opts["proxy_lookback_days"],
            hold_hours=opts["hold_hours"],
            trail_vol_mult=opts["trail_vol_mult"],
            max_leg_lev=opts["max_leg_lev"],
            n1_05_mode=opts["n1_05_mode"],
            prem_floor_bps=opts["prem_floor_bps"],
            short_exit_ratio=opts["short_exit_ratio"],
            exogenous_root=opts.get("exogenous_root"),
            exogenous_data=opts.get("exogenous_data"),
        )
    elif strategy_name == "S25-11":
        w_host, v = compute_a1_02_weights(
            sp, F=opts["F"], D=opts["D"]
        )
        w, ov_meta = apply_a1_03_overlay(
            c,
            w_host,
            K=opts["K"],
            H=opts["H"],
            breadth_only=opts["breadth_only"],
            constant_pos_scale=opts["constant_pos_scale"],
        )
        meta["overlay"] = ov_meta
    elif strategy_name == "S25-12":
        f = compute_abc_features(c)
        v = f["vol_7d"]
        l_a1, s_a1 = _a1r_triggers(c, f)
        w_a1r = simulate_directional_with_hooks(
            c, v, l_a1, s_a1, MAJORS_3, hold_hours=168, target_port_vol=0.030, max_leg_lev=0.80
        )
        l_s1, s_s1 = _s1_triggers(c, f)
        w_s1 = simulate_directional_with_hooks(
            c, v, l_s1, s_s1, MAJORS_3, hold_hours=48, target_port_vol=0.030, max_leg_lev=0.60
        )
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
        w_host = (1.0 / 3.0) * (w_a1r + w_s1 + w_b1)
        w, ov_meta = apply_a1_03_overlay(
            c,
            w_host,
            K=opts["K"],
            H=opts["H"],
            breadth_only=opts["breadth_only"],
            constant_pos_scale=opts["constant_pos_scale"],
        )
        meta["overlay"] = ov_meta
    else:  # SWARM_R1_PORT_CUSTOM (Stage 3 flexible netted multi-sleeve portfolio builder)
        components = opts["components"]
        f = compute_abc_features(c)
        v = f["vol_7d"]
        sleeve_mats: list[np.ndarray] = []
        weights_alloc: list[float] = []
        for comp in components:
            cname = comp["strategy"]
            cparams = dict(comp["params"])
            if "exogenous_root" in opts and "exogenous_root" not in cparams:
                cparams["exogenous_root"] = opts["exogenous_root"]
            if "exogenous_data" in opts and "exogenous_data" not in cparams:
                cparams["exogenous_data"] = opts["exogenous_data"]
            if cname == "ABC_A1_A2REG_TRAIL_35V":
                la, sa = _a1r_triggers(c, f)
                sw = simulate_directional_with_hooks(
                    c,
                    v,
                    la,
                    sa,
                    MAJORS_3,
                    hold_hours=168,
                    target_port_vol=0.030,
                    max_leg_lev=0.80,
                    atr_trail_mult=3.5,
                )
            elif cname == "ABC_A1_A2REG_BASE":
                la, sa = _a1r_triggers(c, f)
                sw = simulate_directional_with_hooks(
                    c, v, la, sa, MAJORS_3, hold_hours=168, target_port_vol=0.030, max_leg_lev=0.80
                )
            elif cname == "ABC_S1_BASE_48H":
                ls, ss = _s1_triggers(c, f)
                sw = simulate_directional_with_hooks(
                    c, v, ls, ss, MAJORS_3, hold_hours=48, target_port_vol=0.030, max_leg_lev=0.60
                )
            elif cname == "ABC_B1_168H":
                sw = run_b1_exact_causal(
                    c,
                    rebalance_hours=168,
                    top_k=3,
                    keep_rank_k=6,
                    short_budget=0.50,
                    hedge_mode="btc_1to1",
                    prem_thresh=-0.0005,
                    max_hold_hours=504,
                )
            else:
                _, sw, _, _ = compute_swarm_r1_weights(cname, panel_1h, cparams)
            sleeve_mats.append(sw)
            weights_alloc.append(comp["weight"])

        mode = opts["weighting"]
        if mode == "invvol":
            gross_scale = opts["gross_scale"]
            raw_w, _ = compute_invvol_weights(
                c, sleeve_mats, lookback_hours=1440, min_periods=168, gross_scale=gross_scale
            )
            w = latch_weights_deadband(
                raw_w,
                abs_tol=opts["deadband_abs"],
                rel_tol=opts["deadband_rel"],
            )
        else:
            w = np.zeros_like(sleeve_mats[0], dtype="float64")
            for alloc, sw in zip(weights_alloc, sleeve_mats, strict=True):
                w += alloc * sw

        if opts["apply_a1_03"]:
            w, ov_meta = apply_a1_03_overlay(
                c,
                w,
                K=opts["K"],
                H=opts["H"],
            )
            meta["overlay"] = ov_meta

    w = np.nan_to_num(w.astype("float64"), nan=0.0, posinf=0.0, neginf=0.0)
    return c, w, v, meta


def build_swarm_r1_policy(
    strategy_name: str,
    panel_1h: pd.DataFrame,
    params: dict[str, Any] | None = None,
    *,
    start_ms: int | None = None,
    symbols: tuple[str, ...] | list[str] | None = None,
) -> AbcWeightPolicy:
    """Construct the runnable V2 AbcWeightPolicy for any SWARM-R1 strategy or portfolio."""
    c, weights, vol_7d, _ = compute_swarm_r1_weights(strategy_name, panel_1h, params)
    if symbols is not None:
        active = {c.symbols[j] for j in np.flatnonzero(np.any(weights != 0, axis=0))}
        outside = active.difference(symbols)
        if outside:
            raise ValueError(f"{strategy_name} targets outside execution universe: {sorted(outside)}")
    return AbcWeightPolicy(
        policy_id=strategy_name,
        causal_panel=c,
        target_weights=weights,
        daily_vol=vol_7d,
        terminal_buffer_hours=4,
        is_portfolio=(strategy_name in ("S25-12", "SWARM_R1_PORT_CUSTOM")),
        start_ms=start_ms,
    )


__all__ = [
    "A1_02_ANCHOR_MS",
    "SWARM_R1_CATALOG",
    "SWARM_R1_EXTRA_COLS",
    "SWARM_R1_NEEDS_24_CONTEXT",
    "SWARM_R1_PORTFOLIOS",
    "SWARM_R1_S25",
    "SWARM_R1_TYPE_A",
    "SwarmCausalPanel",
    "apply_a1_03_overlay",
    "build_swarm_causal_panel",
    "build_swarm_r1_policy",
    "compute_a1_02_weights",
    "compute_distinct_daily_return",
    "compute_distinct_daily_sma",
    "compute_distinct_daily_sum",
    "compute_n1_02_weights",
    "compute_n1_03_weights",
    "compute_n1_05_prem_pass",
    "compute_n2_01_weights",
    "compute_n3_01_macro_riskoff",
    "compute_n3_04_weights",
    "compute_s2_qqq_riskoff",
    "compute_swarm_r1_weights",
    "normalize_swarm_r1_params",
    "resolve_n1_05_params",
    "simulate_directional_with_hooks",
]
