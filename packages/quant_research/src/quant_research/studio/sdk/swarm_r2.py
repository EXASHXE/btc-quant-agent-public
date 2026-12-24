"""PKG-STUDIO-SWARM-R2 — Unified 5-Bucket Orthogonal Sleeves, Reserve Bench & Portfolio Builders.

Implements:
- 2 Untested R1 Reserve Bench Type A Sleeves:
    SWARM-R1-N1-01 (BTC long-only stablecoin liquidity + breakout)
    SWARM-R1-A1-01 (BTC -> ETH/SOL lead-lag follower)
- 3 Untested R1 Reserve Bench Type B Modules:
    SWARM-R1-N3-02 (MFE-armed volatility trailing ratchet exit)
    SWARM-R1-N2-04 (Revised ASV-TFE microstructure adverse-flow exit; honors Astra R1 rebuttal)
    SWARM-R1-A1-04 (Daily live-book co-movement portfolio scaler + 180d mean-g ablation control)
- 7 New R2 Orthogonal Type A Proposals:
    SWARM-R2-N1-01 (B2: ETH/SOL short-only 5m downside semivariance panic cascade)
    SWARM-R2-N1-02 (B2: ETH/SOL short-only cross-venue spot-led distribution divergence)
    SWARM-R2-N2-01 (B3: BTC/ETH/SOL 48h smooth non-bursty RV clustering x perp taker flow)
    SWARM-R2-N2-02 (B3: BTC/ETH/SOL 48h Amihud impact compression x perp dollar flow shock)
    SWARM-R2-N3-01 (B5: BTC/ETH/SOL 96h VIX + US10Y macro-liquidity quadrant state machine)
    SWARM-R2-N3-02 (B5: BTC/ETH/SOL 120h stablecoin flow velocity + fail-closed 2024+ ETF veto)
    SWARM-R2-A1-01 (B4: BTC/ETH/SOL Monday 00 UTC single-leg excursion repair reversal)
- 8 Pre-Registered R2 Surgical Combos & Perp-Only Upgrade:
    R2_S_B1_A1R_N302, R2_S_B2_S2507_N302, R2_S_B2_S2507_N204,
    R2_S_B3_N201_PERP, R2_S_B3_N201PERP_N204,
    R2_S_B4_N103_N302, R2_S_B4_A101_VETO, R2_S_B5_S2510_N302
- Stage 3 Multi-Bucket Portfolio Builder:
    SWARM_R2_PORT_CUSTOM (supports Batch 1 ABC, Swarm R1, and Swarm R2 components + A1-04 scaler)

Hard invariants (Step 0 Pre-Patch 7bade4f compliant):
- Strictly causal 1h panel + S2 exogenous evaluation (available_ms <= decision_ms, zero .bfill()).
- Zero future-fill reads: physically strips and refuses to consume next_5m_* / v2_fill_*.
- Zero DXY or macro_calendar inputs.
- Distinct published daily closes for all S2 features BEFORE align_asof with internal gap bounds
  (120h equities/VIX/US10Y/ETF, 72h stablecoin_supply) and validate_daily_series checks.
- Decoupled entry_tradable vs exit_tradable: open positions can never be stranded by missing spot,
  liquidity, or S2 auxiliary masks.
- Fail-closed strict parameter allowlist & recursive normalization (unknown keys raise ValueError).
- Execution-universe guard: non-zero targets outside admitted symbols raise ValueError.
"""

from __future__ import annotations

import datetime as dt
import math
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
    align_asof,
    nyse_session_bounds_ms,
)
from .batch1_abc import (
    EPS,
    AbcWeightPolicy,
    CausalMatrixPanel,
    _rolling_max,
    _rolling_mean,
    _rolling_min,
    _rolling_std,
    _rolling_sum,
    _shift,
    compute_abc_features,
    compute_invvol_weights,
    latch_weights_deadband,
    run_b1_exact_causal,
)
from .swarm_r1 import (
    SWARM_R1_CATALOG,
    SwarmCausalPanel,
    _a1r_triggers,
    _load_s2_raw_table,
    _make_n3_01_scale,
    _rolling_median,
    _s1_triggers,
    build_swarm_causal_panel,
    compute_distinct_daily_return,
    compute_distinct_daily_sma,
    compute_distinct_daily_sum,
    compute_n1_05_prem_pass,
    compute_s2_qqq_riskoff,
    compute_swarm_r1_weights,
    normalize_swarm_r1_params,
    resolve_n1_05_params,
)

SWARM_R2_RESERVE_SLEEVES: tuple[str, ...] = (
    "SWARM-R1-N1-01",
    "SWARM-R1-A1-01",
)

SWARM_R2_NEW_SLEEVES: tuple[str, ...] = (
    "SWARM-R2-N1-01",
    "SWARM-R2-N1-02",
    "SWARM-R2-N2-01",
    "SWARM-R2-N2-02",
    "SWARM-R2-N3-01",
    "SWARM-R2-N3-02",
    "SWARM-R2-A1-01",
)

SWARM_R2_SURGICAL: tuple[str, ...] = (
    "R2_S_B1_A1R_N302",
    "R2_S_B2_S2507_N302",
    "R2_S_B2_S2507_N204",
    "R2_S_B3_N201_PERP",
    "R2_S_B3_N201PERP_N204",
    "R2_S_B4_N103_N302",
    "R2_S_B4_A101_VETO",
    "R2_S_B5_S2510_N302",
)

SWARM_R2_PORTFOLIOS: tuple[str, ...] = ("SWARM_R2_PORT_CUSTOM",)

SWARM_R2_CATALOG: tuple[str, ...] = (
    *SWARM_R2_RESERVE_SLEEVES,
    *SWARM_R2_NEW_SLEEVES,
    *SWARM_R2_SURGICAL,
    *SWARM_R2_PORTFOLIOS,
)

# Strategies that read BTCUSDT as a read-only anchor while potentially executing on a subset
# (ETH/SOL or SOL-only), so loading 24-sym panel context guarantees BTCUSDT is present.
SWARM_R2_NEEDS_24_CONTEXT: frozenset[str] = frozenset(
    {
        "SWARM-R1-A1-01",
        "SWARM-R2-N1-02",
        "R2_S_B4_N103_N302",
        "R2_S_B4_A101_VETO",
        "SWARM_R2_PORT_CUSTOM",
    }
)

_BATCH_COMPONENTS: tuple[str, ...] = (
    "ABC_A1_A2REG_TRAIL_35V",
    "ABC_A1_A2REG_BASE",
    "ABC_S1_BASE_48H",
    "ABC_B1_168H",
)

_ETH_SOL: tuple[str, ...] = ("ETHUSDT", "SOLUSDT")


# =============================================================================
# S2 Distinct Daily Helpers (Pre-Alignment + Settlement Delay + Gap Guard)
# =============================================================================


from .primitives import (
    align_delayed_s2 as _align_delayed_s2,
)
from .primitives import (
    apply_settlement_delay as _apply_settlement_delay,
)
from .primitives import (
    distinct_daily_diff as compute_distinct_daily_diff,
)

# =============================================================================
# Reserve Bench Type B Module Helpers: N2-04 (Revised ASV-TFE) & N3-02 (MFE)
# =============================================================================


def compute_n2_04_asv_tfe_masks(
    sp: SwarmCausalPanel,
    *,
    rsj_flip_thresh: float = 0.20,
    flow_flip_thresh: float = 0.020,
) -> tuple[np.ndarray, np.ndarray]:
    """Revised SWARM-R1-N2-04 (ASV-TFE) causal microstructure adverse-flow exit masks.

    Honors Astra R1 rebuttal:
    - Uses synchronized complete 12h windows (min_periods=12).
    - Long exit strictly requires VALID negative spot taker imbalance
      (spot_12h_ok & isfinite(s_imb_12h) & s_imb_12h < 0.0) — missing spot NEVER
      relaxes the long exit condition.
    - Host exits remain 100% independent of ASV-TFE and spot_ready.
    """
    c = sp.base
    up_12 = _rolling_sum(sp.up_rv_5m, 12, 12)
    dn_12 = _rolling_sum(sp.dn_rv_5m, 12, 12)
    rv_12 = _rolling_sum(c.rv_5m, 12, 12)
    rsj_12h = (up_12 - dn_12) / (rv_12 + EPS)

    p_num = _rolling_sum(c.taker_buy_vol - c.taker_sell_vol, 12, 12)
    p_den = _rolling_sum(c.taker_buy_vol + c.taker_sell_vol, 12, 12)
    p_imb_12h = p_num / (p_den + EPS)

    s_num = _rolling_sum(sp.spot_taker_buy_vol - sp.spot_taker_sell_vol, 12, 12)
    s_den = _rolling_sum(sp.spot_taker_buy_vol + sp.spot_taker_sell_vol, 12, 12)
    s_imb_12h = s_num / (s_den + EPS)
    spot_12h_ok = _rolling_sum(sp.spot_ready.astype("float64"), 12, 12) == 12.0

    r_thr = float(rsj_flip_thresh)
    f_thr = float(flow_flip_thresh)

    long_exit = (
        np.isfinite(rsj_12h)
        & (rsj_12h <= -r_thr)
        & np.isfinite(p_imb_12h)
        & (p_imb_12h <= -f_thr)
        & spot_12h_ok
        & np.isfinite(s_imb_12h)
        & (s_imb_12h < 0.0)
    )
    short_exit = (
        np.isfinite(rsj_12h)
        & (rsj_12h >= r_thr)
        & np.isfinite(p_imb_12h)
        & (p_imb_12h >= f_thr)
    )
    return long_exit, short_exit


def simulate_r2_directional(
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
    min_leg_lev: float = 0.0,
    atr_trail_mult: float | None = None,
    short_trail_mult: float | None = None,
    flatten_first: bool = False,
    allow_same_bar_reentry: bool = True,
    long_entry_scale: np.ndarray | None = None,
    mfe_arm_vol: float | None = None,
    lock_trail_vol: float | None = None,
    asv_long_exit: np.ndarray | None = None,
    asv_short_exit: np.ndarray | None = None,
    asv_min_hold_hours: int = 12,
    extra_long_exit: np.ndarray | None = None,
    start_idx: int = 168,
) -> np.ndarray:
    """Strictly causal directional simulator supporting N3-02 MFE ratchet and N2-04 ASV-TFE.

    - Open position exits depend strictly on exit_tradable = c.tradable[t, s].
    - Bit-for-bit identical to swarm_r1.simulate_directional_with_hooks when R2 hooks are None.
    - When N2-04 ASV-TFE triggers an early exit, same-bar re-entry is suppressed on that bar;
      subsequent bar re-entries remain governed by the host signal and pay full exact-5m fees.
    """
    t_len, n_sym = c.close.shape
    weights = np.zeros((t_len, n_sym), dtype="float64")
    if not symbols:
        raise ValueError("simulate_r2_directional requires at least one symbol")
    missing = [s for s in symbols if s not in c.sym_to_idx]
    if missing:
        raise ValueError(
            f"Requested symbol(s) absent from panel: {missing} (available: {c.symbols})"
        )
    sym_idxs = [c.sym_to_idx[s] for s in symbols]
    per_sym_vol = target_port_vol / len(sym_idxs)
    close = c.close

    h_long = int(hold_hours)
    h_short = int(short_hold_hours) if short_hold_hours is not None else h_long
    tr_long = atr_trail_mult
    tr_short = short_trail_mult if short_trail_mult is not None else atr_trail_mult
    use_mfe = mfe_arm_vol is not None and lock_trail_vol is not None

    for s in sym_idxs:
        pos_dir = 0
        pos_w = 0.0
        rem = 0
        bars_held = 0
        entry_px = 0.0
        best_px = 0.0
        mfe_armed = False

        for t in range(start_idx, t_len):
            if not c.tradable[t, s]:
                weights[t, s] = pos_w
                if pos_dir != 0:
                    if rem > 0:
                        rem -= 1
                    bars_held += 1
                continue

            px = close[t, s]
            sig = 1 if long_trig[t, s] else (-1 if short_trig[t, s] else 0)
            block_reentry = False

            # 1) Exit check first (strictly decoupled exit_tradable = c.tradable)
            if pos_dir != 0:
                rem -= 1
                bars_held += 1
                d_vol = max(float(vol_7d[t, s]), 0.005)
                if pos_dir == 1:
                    best_px = max(best_px, px)
                    mfe = (best_px - entry_px) / max(entry_px, EPS)
                    dd = (best_px - px) / max(best_px, EPS)
                    base_tr = tr_long
                else:
                    best_px = min(best_px, px)
                    mfe = (entry_px - best_px) / max(entry_px, EPS)
                    dd = (px - best_px) / max(best_px, EPS)
                    base_tr = tr_short

                if use_mfe and mfe >= float(mfe_arm_vol) * d_vol:
                    mfe_armed = True

                if use_mfe and mfe_armed:
                    eff_tr = (
                        min(float(base_tr), float(lock_trail_vol))
                        if base_tr is not None
                        else float(lock_trail_vol)
                    )
                else:
                    eff_tr = base_tr

                exit_now = rem <= 0
                if eff_tr is not None and dd >= float(eff_tr) * d_vol:
                    exit_now = True
                if extra_long_exit is not None and pos_dir == 1 and bool(extra_long_exit[t, s]):
                    exit_now = True

                asv_hit = False
                if bars_held >= int(asv_min_hold_hours) and (
                    (pos_dir == 1 and asv_long_exit is not None and bool(asv_long_exit[t, s]))
                    or (pos_dir == -1 and asv_short_exit is not None and bool(asv_short_exit[t, s]))
                ):
                    asv_hit = True
                if asv_hit:
                    exit_now = True

                if flatten_first and sig == -pos_dir:
                    exit_now = True
                    block_reentry = True

                if exit_now:
                    pos_dir = 0
                    pos_w = 0.0
                    rem = 0
                    bars_held = 0
                    entry_px = 0.0
                    best_px = 0.0
                    mfe_armed = False
                    if (not allow_same_bar_reentry) or asv_hit:
                        block_reentry = True

            # 2) Entry check
            if sig != 0 and not block_reentry and (pos_dir == 0 or pos_dir != sig):
                raw_sz = per_sym_vol / max(float(vol_7d[t, s]), 0.005)
                base_sz = min(max_leg_lev, max(min_leg_lev, raw_sz))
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
                bars_held = 0
                entry_px = px
                best_px = px
                mfe_armed = False

            weights[t, s] = pos_w
    return weights


def apply_a1_04_scaler(
    c: CausalMatrixPanel,
    weighted_sleeve_mats: list[np.ndarray],
    *,
    W: int = 30,
    B: float = 1.5,
    mode: str = "LIVE",
) -> tuple[np.ndarray, dict[str, Any]]:
    """SWARM-R1-A1-04: Daily live-book co-movement portfolio scaler (strictly causal).

    At 00:00 UTC, freezes current signed sleeve weights w_ji (already including allocations).
    Computes daily portfolio returns x_jd over the past W complete UTC days, variance ratio
    R = Var(sum_j x_j) / sum_j Var(x_j), and scaling factor g = min(1, sqrt(B / R)).
    Multiplies live netted targets by g until the next daily decision (preserving exits).

    mode:
      - "NONE": unmodified sum of weighted sleeves
      - "LIVE": apply live g_t
      - "MEAN_180D_CONTROL": uniform scaling by causal trailing 180-day mean of prior g values
    """
    m_upper = str(mode).upper()
    if m_upper not in ("NONE", "LIVE", "MEAN_180D_CONTROL"):
        raise ValueError(f"Unsupported A1-04 mode: {mode!r}")
    if not weighted_sleeve_mats:
        raise ValueError("apply_a1_04_scaler requires at least one sleeve matrix")
    t_len, n_sym = weighted_sleeve_mats[0].shape
    w_net = np.zeros((t_len, n_sym), dtype="float64")
    for sw in weighted_sleeve_mats:
        w_net += sw
    if m_upper == "NONE":
        return w_net, {"mode": "NONE", "mean_g": 1.0, "scaled_days": 0}

    win = int(W)
    b_val = float(B)
    w_out = np.zeros_like(w_net, dtype="float64")
    g_cur = 1.0
    g_live_hist: list[float] = []
    g_used_list: list[float] = []
    scaled_days = 0

    for t in range(t_len):
        d_ms = int(c.decision_ms[t])
        if d_ms % DAY_MS == 0:
            # Identify active sleeves at 00:00 UTC
            sleeve_rows = [sw[t] for sw in weighted_sleeve_mats]
            active_rows = [row for row in sleeve_rows if float(np.sum(np.abs(row))) > 1e-12]
            g_live = 1.0
            if len(active_rows) >= 2 and t >= 24 * win:
                # Verify exact daily 00:00 UTC close endpoints for past W complete UTC days
                day_idxs = [t - 24 * k for k in range(win, -1, -1)]  # oldest .. t (W + 1 points)
                expected_ms = [d_ms - k * DAY_MS for k in range(win, -1, -1)]
                clock_ok = all(
                    int(c.decision_ms[idx]) == exp
                    for idx, exp in zip(day_idxs, expected_ms, strict=True)
                )
                if clock_ok:
                    used_mask = np.zeros(n_sym, dtype=bool)
                    for row in active_rows:
                        used_mask |= np.abs(row) > 1e-12
                    used_cols = np.flatnonzero(used_mask)
                    px_block = c.close[np.ix_(day_idxs, used_cols)]
                    tr_block = c.tradable[np.ix_(day_idxs, used_cols)]
                    if np.all(tr_block) and np.all(np.isfinite(px_block)) and np.all(px_block > 0.0):
                        rets = px_block[1:] / px_block[:-1] - 1.0  # (W, len(used_cols))
                        w_mat = np.vstack([row[used_cols] for row in active_rows])  # (K, U)
                        x_mat = w_mat @ rets.T  # (K, W)
                        tot_x = np.sum(x_mat, axis=0)
                        var_tot = float(np.var(tot_x, ddof=1))
                        sum_var = float(np.sum(np.var(x_mat, axis=1, ddof=1)))
                        if (
                            math.isfinite(var_tot)
                            and math.isfinite(sum_var)
                            and var_tot > 0.0
                            and sum_var > 0.0
                        ):
                            ratio = var_tot / sum_var
                            if ratio > 0.0:
                                g_live = min(1.0, math.sqrt(b_val / ratio))

            if m_upper == "LIVE":
                g_cur = g_live
            else:
                g_cur = float(np.mean(g_live_hist[-180:])) if g_live_hist else 1.0

            g_live_hist.append(g_live)
            g_used_list.append(g_cur)
            if g_cur < 1.0 - 1e-9:
                scaled_days += 1

        w_out[t] = w_net[t] * g_cur

    return w_out, {
        "mode": m_upper,
        "W": win,
        "B": b_val,
        "mean_g": float(np.mean(g_used_list)) if g_used_list else 1.0,
        "min_g": float(np.min(g_used_list)) if g_used_list else 1.0,
        "scaled_days": scaled_days,
    }


# =============================================================================
# 2 Reserve Bench Type A Sleeves (SWARM-R1-N1-01, SWARM-R1-A1-01)
# =============================================================================


def compute_r1_n1_01_weights(
    sp: SwarmCausalPanel,
    *,
    bo_lookback_h: int = 72,
    er_min: float = 0.30,
    hold_hours: int = 240,
    trail_vol_mult: float = 3.5,
    max_leg_lev: float = 1.00,
    use_stb_gate: bool = True,
    use_stb_exit: bool = True,
    exogenous_root: Path | str | None = None,
    exogenous_data: dict[str, pd.DataFrame] | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """SWARM-R1-N1-01: BTCUSDT long-only stablecoin liquidity + structural breakout."""
    c = sp.base
    t_len, n_sym = c.close.shape
    vol_7d_mat = np.full((t_len, n_sym), 0.03, dtype="float64")
    if "BTCUSDT" not in c.sym_to_idx:
        raise ValueError("BTCUSDT required for SWARM-R1-N1-01")
    btc = c.sym_to_idx["BTCUSDT"]

    close_b = c.close[:, btc : btc + 1]
    high_b = c.high[:, btc : btc + 1]
    qvol_b = c.quote_volume[:, btc : btc + 1]
    exit_trad = c.tradable[:, btc]

    log_c = np.log(np.where(close_b > 0.0, close_b, np.nan))
    r1 = np.diff(log_c, axis=0, prepend=np.nan)
    vol_7d = np.clip(_rolling_std(r1, 168, 48) * math.sqrt(24.0), 0.005, None)[:, 0]
    vol_7d_safe = np.where(np.isfinite(vol_7d), vol_7d, 0.03)
    vol_7d_mat[:, btc] = vol_7d_safe

    sma_30d = _rolling_mean(close_b, 720, 360)[:, 0]
    er_24h = (np.abs(log_c - _shift(log_c, 24)) / (_rolling_sum(np.abs(r1), 24, 24) + EPS))[:, 0]
    hi_prev = _shift(_rolling_max(high_b, int(bo_lookback_h), int(bo_lookback_h)), 1)[:, 0]

    qvol_24h = _rolling_mean(qvol_b, 24, 12)[:, 0]
    liq_ok = (
        np.isfinite(qvol_24h)
        & (qvol_24h >= 20_000_000.0)
        & np.isfinite(qvol_b[:, 0])
        & (qvol_b[:, 0] >= 5_000_000.0)
    )

    if use_stb_gate or use_stb_exit:
        sc_df = _load_s2_raw_table(
            "stablecoin_supply", exogenous_root=exogenous_root, exogenous_data=exogenous_data
        )
        sc_avail = sc_df["available_ms"].to_numpy(dtype=np.int64)
        sc_vals = sc_df["value"].to_numpy(dtype=np.float64)
        # True 30 distinct daily rows (720h) lag before align_asof, with 72h gap guard
        sc_ret30 = compute_distinct_daily_return(
            sc_vals, 30, available_ms=sc_avail, max_gap_hours=72.0
        )
        sc_al, _, sc_mask = align_asof(c.decision_ms, sc_avail, sc_ret30, max_staleness_hours=72.0)
    else:
        sc_al = np.zeros(t_len, dtype="float64")
        sc_mask = np.zeros(t_len, dtype=bool)

    entry_trad = exit_trad & liq_ok & np.isfinite(vol_7d)
    long_trig = (
        entry_trad
        & np.isfinite(hi_prev)
        & (close_b[:, 0] > hi_prev)
        & np.isfinite(sma_30d)
        & (close_b[:, 0] > sma_30d)
        & np.isfinite(er_24h)
        & (er_24h >= float(er_min))
    )
    if use_stb_gate:
        long_trig = long_trig & sc_mask & (sc_al > 0.0)

    long_mat = np.zeros((t_len, n_sym), dtype=bool)
    short_mat = np.zeros((t_len, n_sym), dtype=bool)
    long_mat[:, btc] = long_trig

    extra_exit = None
    if use_stb_exit:
        extra_exit = np.zeros((t_len, n_sym), dtype=bool)
        extra_exit[:, btc] = sc_mask & (sc_al < 0.0) & np.isfinite(sma_30d) & (close_b[:, 0] < sma_30d)

    weights = simulate_r2_directional(
        c,
        vol_7d_mat,
        long_mat,
        short_mat,
        ("BTCUSDT",),
        hold_hours=int(hold_hours),
        target_port_vol=0.025,
        max_leg_lev=float(max_leg_lev),
        atr_trail_mult=float(trail_vol_mult),
        allow_same_bar_reentry=False,
        extra_long_exit=extra_exit,
        start_idx=720,
    )
    return weights, vol_7d_mat


def compute_r1_a1_01_weights(
    sp: SwarmCausalPanel,
    *,
    Z: float = 2.0,
    L: float = 0.5,
    H: int = 96,
    max_leg_lev: float = 0.50,
    use_lag_screen: bool = True,
    use_prem_veto: bool = False,
    prem_floor_bps: float = -5.0,
) -> tuple[np.ndarray, np.ndarray]:
    """SWARM-R1-A1-01: BTC 12h shock -> lagging ETH/SOL 1h-confirmed follower (single position)."""
    c = sp.base
    t_len, n_sym = c.close.shape
    weights = np.zeros((t_len, n_sym), dtype="float64")
    for req in MAJORS_3:
        if req not in c.sym_to_idx:
            raise ValueError(f"{req} required for SWARM-R1-A1-01")
    btc = c.sym_to_idx["BTCUSDT"]
    eth = c.sym_to_idx["ETHUSDT"]
    sol = c.sym_to_idx["SOLUSDT"]

    log_c = np.log(np.where(c.close > 0.0, c.close, np.nan))
    r1 = np.diff(log_c, axis=0, prepend=np.nan)
    vol_7d = np.clip(_rolling_std(r1, 168, 48) * math.sqrt(24.0), 0.005, None)
    vol_7d_safe = np.where(np.isfinite(vol_7d), vol_7d, 0.03)

    # Hourly 12h log returns (dual-endpoint valid since close is NaN where ~tradable)
    r12 = log_c - _shift(log_c, 12)
    r_btc = r12[:, btc]

    # z(t) = r_BTC(t) / RMS(r_BTC(t - 12*k), k=1..56) with exact spacing & completeness
    z_btc = np.full(t_len, np.nan, dtype="float64")
    start_z = 56 * 12 + 12  # 684
    for t in range(start_z, t_len):
        rb = r_btc[t]
        if not np.isfinite(rb):
            continue
        lags = r_btc[t - 56 * 12 : t : 12]  # k = 56 .. 1 -> 56 values
        if len(lags) != 56 or not np.all(np.isfinite(lags)):
            continue
        rms = float(np.sqrt(np.mean(lags * lags)))
        if rms > 0.0:
            z_btc[t] = rb / rms

    prem_pass = (
        compute_n1_05_prem_pass(c, prem_floor_bps=prem_floor_bps)
        if use_prem_veto
        else np.ones((t_len, n_sym), dtype=bool)
    )

    z_thr = float(Z)
    l_thr = float(L)
    h_val = int(H)
    leg_w = float(max_leg_lev)

    pos_sym: int | None = None
    pos_dir = 0
    hold_rem = 0
    pending: tuple[int, int, int, float] | None = None  # (shock_t, sym_idx, sign, abs_r_btc)
    event_counter = 0

    for t in range(start_z + 1, t_len):
        # 1) Manage held position (decoupled exit_tradable = c.tradable[t, pos_sym])
        if pos_sym is not None:
            hold_rem -= 1
            if hold_rem <= 0 and c.tradable[t, pos_sym]:
                pos_sym = None
                pos_dir = 0
                hold_rem = 0
            else:
                weights[t, pos_sym] = pos_dir * leg_w
            continue

        # 2) Resolve pending confirmation at shock_t + 1h
        if pending is not None:
            shock_t, cand_sym, sig, abs_rb = pending
            pending = None
            if (
                t == shock_t + 1
                and c.tradable[t, cand_sym]
                and c.tradable[t, btc]
                and np.isfinite(log_c[t, cand_sym])
                and np.isfinite(log_c[shock_t, cand_sym])
                and np.isfinite(log_c[t, btc])
                and np.isfinite(log_c[shock_t - 12, btc])
            ):
                alt_1h = sig * (log_c[t, cand_sym] - log_c[shock_t, cand_sym])
                btc_keep = sig * (log_c[t, btc] - log_c[shock_t - 12, btc])
                veto_ok = True if sig > 0 else bool(prem_pass[t, cand_sym])
                if alt_1h > 0.0 and btc_keep >= 0.5 * abs_rb and veto_ok:
                    pos_sym = cand_sym
                    pos_dir = sig
                    hold_rem = h_val
                    weights[t, pos_sym] = pos_dir * leg_w
                    continue
            # If pending expired or failed confirmation, stay flat on bar t (ignore new shock on same bar)
            continue

        # 3) Flat and no pending: detect first-crossing shock |z(t-1)| < Z <= |z(t)|
        zt = z_btc[t]
        zt_prev = z_btc[t - 1]
        if not (np.isfinite(zt) and np.isfinite(zt_prev)):
            continue
        if not (abs(zt_prev) < z_thr <= abs(zt)):
            continue
        rb = float(r_btc[t])
        if not np.isfinite(rb) or abs(rb) <= EPS:
            continue
        sig = 1 if zt > 0.0 else -1

        chosen: int | None = None
        if use_lag_screen:
            best_ratio = float("inf")
            # ETH first so ETH wins exact ties
            for cand in (eth, sol):
                if not c.tradable[t, cand] or not np.isfinite(r12[t, cand]):
                    continue
                ratio = float(r12[t, cand]) / rb
                if 0.0 <= ratio < l_thr and ratio < best_ratio:
                    best_ratio = ratio
                    chosen = cand
        else:
            # Ablation control: alternate ETH/SOL by event index without lag screening
            cand = eth if (event_counter % 2 == 0) else sol
            event_counter += 1
            if c.tradable[t, cand] and np.isfinite(r12[t, cand]):
                chosen = cand

        if chosen is not None:
            pending = (t, chosen, sig, abs(rb))

    return weights, vol_7d_safe


# =============================================================================
# 7 New R2 Orthogonal Type A Proposals
# =============================================================================


def compute_r2_n1_01_weights(
    sp: SwarmCausalPanel,
    *,
    rsj_min: float = 0.25,
    dn_rat_min: float = 0.75,
    hold_hours: int = 72,
    trail_vol_mult: float = 2.2,
    use_rsj: bool = True,
    use_dn_rat: bool = True,
    use_prem_veto: bool = True,
) -> tuple[np.ndarray, np.ndarray]:
    """SWARM-R2-N1-01 (B2): Crypto-Native Perp Downside Semivariance Panic Short (ETH/SOL)."""
    c = sp.base
    missing = [s for s in _ETH_SOL if s not in c.sym_to_idx]
    if missing:
        raise ValueError(f"SWARM-R2-N1-01 requested symbol(s) absent from panel: {missing}")
    t_len, n_sym = c.close.shape
    log_c = np.log(np.where(c.close > 0.0, c.close, np.nan))
    r1 = np.diff(log_c, axis=0, prepend=np.nan)
    vol_7d = np.clip(_rolling_std(r1, 168, 48) * math.sqrt(24.0), 0.005, None)
    vol_7d_safe = np.where(np.isfinite(vol_7d), vol_7d, 0.03)

    lo_prev_72 = _shift(_rolling_min(c.low, 72, 72), 1)
    up_24 = _rolling_sum(sp.up_rv_5m, 24, 12)
    dn_24 = _rolling_sum(sp.dn_rv_5m, 24, 12)
    rsj_24h = (up_24 - dn_24) / (up_24 + dn_24 + EPS)

    rv_base = _rolling_mean(c.rv_5m, 168, 72)
    dn_rat_24h = _rolling_mean(sp.dn_rv_5m, 24, 12) / (rv_base + EPS)

    prem_pass = compute_n1_05_prem_pass(c, prem_floor_bps=-5.0)
    qvol_24h = _rolling_mean(c.quote_volume, 24, 12)
    liq_ok = (
        np.isfinite(qvol_24h)
        & (qvol_24h >= 5_000_000.0)
        & np.isfinite(c.quote_volume)
        & (c.quote_volume >= 2_000_000.0)
    )
    entry_trad = c.tradable & liq_ok

    short_trig = entry_trad & np.isfinite(lo_prev_72) & (c.close < lo_prev_72)
    if use_rsj:
        short_trig = short_trig & np.isfinite(rsj_24h) & (rsj_24h <= -float(rsj_min))
    if use_dn_rat:
        short_trig = short_trig & np.isfinite(dn_rat_24h) & (dn_rat_24h >= float(dn_rat_min))
    if use_prem_veto:
        short_trig = short_trig & prem_pass

    long_mat = np.zeros((t_len, n_sym), dtype=bool)
    weights = simulate_r2_directional(
        c,
        vol_7d_safe,
        long_mat,
        short_trig,
        _ETH_SOL,
        hold_hours=int(hold_hours),
        target_port_vol=0.030,  # 0.015 per symbol across 2 symbols
        max_leg_lev=0.50,
        atr_trail_mult=float(trail_vol_mult),
        allow_same_bar_reentry=False,
        start_idx=168,
    )
    return weights, vol_7d_safe


def compute_r2_n1_02_weights(
    sp: SwarmCausalPanel,
    *,
    div_min: float = 0.025,
    bd_lookback_h: int = 72,
    hold_hours: int = 72,
    trail_vol_mult: float = 2.2,
    use_div: bool = True,
    use_btc_anchor: bool = True,
    use_prem_veto: bool = True,
) -> tuple[np.ndarray, np.ndarray]:
    """SWARM-R2-N1-02 (B2): Cross-Venue Spot-Led Distribution Divergence Short (ETH/SOL)."""
    c = sp.base
    t_len, n_sym = c.close.shape
    for req in ("ETHUSDT", "SOLUSDT"):
        if req not in c.sym_to_idx:
            raise ValueError(f"{req} required for SWARM-R2-N1-02")
    if use_btc_anchor and "BTCUSDT" not in c.sym_to_idx:
        raise ValueError("BTCUSDT (read-only anchor) required for SWARM-R2-N1-02")

    log_c = np.log(np.where(c.close > 0.0, c.close, np.nan))
    r1 = np.diff(log_c, axis=0, prepend=np.nan)
    vol_7d = np.clip(_rolling_std(r1, 168, 48) * math.sqrt(24.0), 0.005, None)
    vol_7d_safe = np.where(np.isfinite(vol_7d), vol_7d, 0.03)

    lo_prev = _shift(_rolling_min(c.low, int(bd_lookback_h), int(bd_lookback_h)), 1)
    p_imb_24h = _rolling_sum(c.taker_buy_vol - c.taker_sell_vol, 24, 12) / (
        _rolling_sum(c.taker_buy_vol + c.taker_sell_vol, 24, 12) + EPS
    )
    s_imb_24h = _rolling_sum(sp.spot_taker_buy_vol - sp.spot_taker_sell_vol, 24, 12) / (
        _rolling_sum(sp.spot_taker_buy_vol + sp.spot_taker_sell_vol, 24, 12) + EPS
    )
    flow_div_24h = s_imb_24h - p_imb_24h

    if use_btc_anchor:
        btc = c.sym_to_idx["BTCUSDT"]
        btc_ret_7d = log_c[:, btc] - _shift(log_c[:, btc : btc + 1], 168)[:, 0]
        btc_weak = c.tradable[:, btc] & np.isfinite(btc_ret_7d) & (btc_ret_7d < 0.0)
    else:
        btc_weak = np.ones(t_len, dtype=bool)

    prem_pass = compute_n1_05_prem_pass(c, prem_floor_bps=-5.0)
    qvol_24h = _rolling_mean(c.quote_volume, 24, 12)
    liq_ok = (
        np.isfinite(qvol_24h)
        & (qvol_24h >= 5_000_000.0)
        & np.isfinite(c.quote_volume)
        & (c.quote_volume >= 2_000_000.0)
    )
    entry_trad = c.tradable & sp.spot_ready & liq_ok

    if use_div:
        flow_ok = (
            np.isfinite(s_imb_24h)
            & (s_imb_24h < 0.0)
            & np.isfinite(flow_div_24h)
            & (flow_div_24h <= -float(div_min))
        )
    else:
        # Control A: simple dual selling without Spot-minus-Perp divergence
        flow_ok = (
            np.isfinite(s_imb_24h)
            & (s_imb_24h < 0.0)
            & np.isfinite(p_imb_24h)
            & (p_imb_24h < 0.0)
        )

    short_trig = (
        entry_trad
        & np.isfinite(lo_prev)
        & (c.close < lo_prev)
        & flow_ok
        & btc_weak[:, None]
    )
    if use_prem_veto:
        short_trig = short_trig & prem_pass

    long_mat = np.zeros((t_len, n_sym), dtype=bool)
    weights = simulate_r2_directional(
        c,
        vol_7d_safe,
        long_mat,
        short_trig,
        _ETH_SOL,
        hold_hours=int(hold_hours),
        target_port_vol=0.030,  # 0.015 per symbol across 2 symbols
        max_leg_lev=0.50,
        atr_trail_mult=float(trail_vol_mult),
        allow_same_bar_reentry=False,
        start_idx=168,
    )
    return weights, vol_7d_safe


def compute_r2_n2_01_weights(
    sp: SwarmCausalPanel,
    *,
    rv_rel_min: float = 1.40,
    rv_burst_max: float = 3.50,
    p_imb_min: float = 0.035,
    hold_hours: int = 48,
    burst_mode: str = "smooth",
    symbols: tuple[str, ...] = MAJORS_3,
) -> tuple[np.ndarray, np.ndarray]:
    """SWARM-R2-N2-01 (B3): Sustained Non-Bursty Volatility Clustering x Perp Taker Dominance."""
    c = sp.base
    t_len, n_sym = c.close.shape
    log_c = np.log(np.where(c.close > 0.0, c.close, np.nan))
    r1 = np.diff(log_c, axis=0, prepend=np.nan)
    ret_12h = log_c - _shift(log_c, 12)
    vol_7d = np.clip(_rolling_std(r1, 168, 72) * math.sqrt(24.0), 0.005, None)
    vol_7d_safe = np.where(np.isfinite(vol_7d), vol_7d, 0.03)

    rv_12h = _rolling_mean(c.rv_5m, 12, 12)
    rv_168h = _rolling_mean(c.rv_5m, 168, 72)
    rv_rel_12h = rv_12h / (rv_168h + EPS)
    rv_burst_12h = _rolling_max(c.rv_5m, 12, 12) / (rv_12h + EPS)

    p_imb_12h = _rolling_sum(c.taker_buy_vol - c.taker_sell_vol, 12, 12) / (
        _rolling_sum(c.taker_buy_vol + c.taker_sell_vol, 12, 12) + EPS
    )

    entry_trad = (
        c.tradable
        & np.isfinite(rv_rel_12h)
        & np.isfinite(rv_burst_12h)
        & np.isfinite(p_imb_12h)
        & np.isfinite(ret_12h)
        & np.isfinite(vol_7d)
    )

    rv_ok = rv_rel_12h >= float(rv_rel_min)
    bm = str(burst_mode).lower()
    if bm == "smooth":
        burst_ok = rv_burst_12h <= float(rv_burst_max)
    elif bm == "none":
        burst_ok = np.ones((t_len, n_sym), dtype=bool)
    elif bm == "bursty_only":
        burst_ok = rv_burst_12h > float(rv_burst_max)
    else:
        raise ValueError(f"Unsupported burst_mode: {burst_mode!r}")

    p_thr = float(p_imb_min)
    long_trig = entry_trad & rv_ok & burst_ok & (p_imb_12h >= p_thr) & (ret_12h > 0.0)
    short_trig = entry_trad & rv_ok & burst_ok & (p_imb_12h <= -p_thr) & (ret_12h < 0.0)

    # Fixed per-symbol vol = 0.012, clipped strictly to [0.25, 0.45] for $500 BTC viability
    req_syms = tuple(symbols)
    if not req_syms:
        raise ValueError("SWARM-R2-N2-01 requires at least one symbol")
    missing = [s for s in req_syms if s not in c.sym_to_idx]
    if missing:
        raise ValueError(f"SWARM-R2-N2-01 requested symbol(s) absent from panel: {missing}")
    weights = simulate_r2_directional(
        c,
        vol_7d_safe,
        long_trig,
        short_trig,
        req_syms,
        hold_hours=int(hold_hours),
        target_port_vol=0.012 * len(req_syms),
        max_leg_lev=0.45,
        min_leg_lev=0.25,
        atr_trail_mult=None,
        flatten_first=True,
        allow_same_bar_reentry=False,
        start_idx=168,
    )
    return weights, vol_7d_safe


def compute_r2_n2_02_weights(
    sp: SwarmCausalPanel,
    *,
    amihud_rel_max: float = 0.70,
    qflow_shock_min: float = 0.85,
    hold_hours: int = 48,
    filter_mode: str = "amihud",
    symbols: tuple[str, ...] = MAJORS_3,
) -> tuple[np.ndarray, np.ndarray]:
    """SWARM-R2-N2-02 (B3): Deep-Liquidity Amihud Impact Compression x Perp Dollar Flow Shock."""
    c = sp.base
    t_len, n_sym = c.close.shape
    log_c = np.log(np.where(c.close > 0.0, c.close, np.nan))
    r1 = np.diff(log_c, axis=0, prepend=np.nan)
    ret_12h = log_c - _shift(log_c, 12)
    vol_7d = np.clip(_rolling_std(r1, 168, 72) * math.sqrt(24.0), 0.005, None)
    vol_7d_safe = np.where(np.isfinite(vol_7d), vol_7d, 0.03)

    qvol_pos = np.where(c.quote_volume > 0.0, c.quote_volume, np.nan)
    amihud_1h = np.sqrt(np.maximum(c.rv_5m, 0.0)) / (qvol_pos + EPS)
    amihud_12h = _rolling_mean(amihud_1h, 12, 12)
    amihud_168h = _rolling_mean(amihud_1h, 168, 72)
    amihud_rel_12h = amihud_12h / (amihud_168h + EPS)

    p_imb_1h = (c.taker_buy_vol - c.taker_sell_vol) / (c.taker_buy_vol + c.taker_sell_vol + EPS)
    signed_qvol_1h = qvol_pos * p_imb_1h
    qvol_base_168h = _rolling_mean(qvol_pos, 168, 72)
    qflow_shock_12h = _rolling_sum(signed_qvol_1h, 12, 12) / (qvol_base_168h + EPS)

    entry_trad = (
        c.tradable
        & np.isfinite(qvol_pos)
        & np.isfinite(amihud_rel_12h)
        & np.isfinite(qflow_shock_12h)
        & np.isfinite(ret_12h)
        & np.isfinite(vol_7d)
    )

    fm = str(filter_mode).lower()
    a_max = float(amihud_rel_max)
    if fm == "amihud":
        filt_ok = amihud_rel_12h <= a_max
    elif fm == "none":
        filt_ok = np.ones((t_len, n_sym), dtype=bool)
    elif fm == "high_qvol_only":
        qvol_rel_12h = _rolling_mean(qvol_pos, 12, 12) / (qvol_base_168h + EPS)
        filt_ok = np.isfinite(qvol_rel_12h) & (qvol_rel_12h >= (1.0 / max(a_max, EPS)))
    elif fm == "low_rv_only":
        rv_rel_12h = _rolling_mean(c.rv_5m, 12, 12) / (_rolling_mean(c.rv_5m, 168, 72) + EPS)
        filt_ok = np.isfinite(rv_rel_12h) & (rv_rel_12h <= (a_max * a_max))
    else:
        raise ValueError(f"Unsupported filter_mode: {filter_mode!r}")

    q_thr = float(qflow_shock_min)
    long_trig = entry_trad & filt_ok & (qflow_shock_12h >= q_thr) & (ret_12h > 0.0)
    short_trig = entry_trad & filt_ok & (qflow_shock_12h <= -q_thr) & (ret_12h < 0.0)

    req_syms = tuple(symbols)
    if not req_syms:
        raise ValueError("SWARM-R2-N2-02 requires at least one symbol")
    missing = [s for s in req_syms if s not in c.sym_to_idx]
    if missing:
        raise ValueError(f"SWARM-R2-N2-02 requested symbol(s) absent from panel: {missing}")
    weights = simulate_r2_directional(
        c,
        vol_7d_safe,
        long_trig,
        short_trig,
        req_syms,
        hold_hours=int(hold_hours),
        target_port_vol=0.012 * len(req_syms),
        max_leg_lev=0.45,
        min_leg_lev=0.25,
        atr_trail_mult=None,
        flatten_first=True,
        allow_same_bar_reentry=False,
        start_idx=168,
    )
    return weights, vol_7d_safe


def compute_r2_n3_01_weights(
    sp: SwarmCausalPanel,
    *,
    macro_lookback_days: int = 10,
    vix_dev_band: float = 0.05,
    us10y_chg_bps: float = 10.0,
    hold_hours: int = 96,
    s2_settlement_delay_hours: float = 2.0,
    ablation_mode: str = "both",
    exogenous_root: Path | str | None = None,
    exogenous_data: dict[str, pd.DataFrame] | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """SWARM-R2-N3-01 (B5): Pure TradFi VIX + US10Y Macro-Liquidity Quadrant State Machine."""
    c = sp.base
    log_c = np.log(np.where(c.close > 0.0, c.close, np.nan))
    r1 = np.diff(log_c, axis=0, prepend=np.nan)
    vol_7d = np.clip(_rolling_std(r1, 168, 48) * math.sqrt(24.0), 0.005, None)
    vol_7d_safe = np.where(np.isfinite(vol_7d), vol_7d, 0.03)

    lb = int(macro_lookback_days)
    mode = str(ablation_mode).lower()
    if mode not in ("both", "vix_only", "us10y_only"):
        raise ValueError(f"Unsupported ablation_mode: {ablation_mode!r}")

    vix_df = _load_s2_raw_table(
        "vix", exogenous_root=exogenous_root, exogenous_data=exogenous_data
    )
    tnx_df = _load_s2_raw_table(
        "us10y", exogenous_root=exogenous_root, exogenous_data=exogenous_data
    )

    vix_avail = _apply_settlement_delay(
        vix_df["available_ms"].to_numpy(dtype=np.int64), s2_settlement_delay_hours
    )
    vix_vals = vix_df["value"].to_numpy(dtype=np.float64)
    vix_sma = compute_distinct_daily_sma(
        vix_vals, lb, available_ms=vix_avail, max_gap_hours=120.0
    )
    vix_dev_d = np.where(
        np.isfinite(vix_vals) & np.isfinite(vix_sma) & (vix_sma > 0.0),
        vix_vals / vix_sma - 1.0,
        np.nan,
    )

    tnx_avail = _apply_settlement_delay(
        tnx_df["available_ms"].to_numpy(dtype=np.int64), s2_settlement_delay_hours
    )
    tnx_vals = tnx_df["value"].to_numpy(dtype=np.float64)
    tnx_chg_d = (
        compute_distinct_daily_diff(tnx_vals, lb, available_ms=tnx_avail, max_gap_hours=120.0)
        * 100.0
    )

    v_al, v_age, v_ok = _align_delayed_s2(
        c.decision_ms, vix_avail, vix_dev_d, max_staleness_hours=120.0
    )
    y_al, y_age, y_ok = _align_delayed_s2(
        c.decision_ms, tnx_avail, tnx_chg_d, max_staleness_hours=120.0
    )

    vb = float(vix_dev_band)
    yb = float(us10y_chg_bps)

    if mode == "both":
        fresh = v_ok & y_ok & (v_age < 1.5) & (y_age < 1.5)
        m_long = fresh & (v_al <= -vb) & (y_al <= -yb)
        m_short = fresh & (v_al >= vb) & (y_al >= yb)
    elif mode == "vix_only":
        fresh = v_ok & (v_age < 1.5)
        m_long = fresh & (v_al <= -vb)
        m_short = fresh & (v_al >= vb)
    else:  # us10y_only
        fresh = y_ok & (y_age < 1.5)
        m_long = fresh & (y_al <= -yb)
        m_short = fresh & (y_al >= yb)

    long_trig = c.tradable & m_long[:, None]
    short_trig = c.tradable & m_short[:, None]

    weights = simulate_r2_directional(
        c,
        vol_7d_safe,
        long_trig,
        short_trig,
        MAJORS_3,
        hold_hours=int(hold_hours),
        target_port_vol=0.024,  # 0.0080 per symbol across 3 majors
        max_leg_lev=0.45,
        atr_trail_mult=3.0,
        flatten_first=True,
        allow_same_bar_reentry=False,
        start_idx=168,
    )
    return weights, vol_7d_safe


def compute_r2_n3_02_weights(
    sp: SwarmCausalPanel,
    *,
    flow_lookback_days: int = 14,
    flow_pace_bps_day: float = 4.0,
    confirm_vol_z: float = 0.80,
    hold_hours: int = 120,
    use_etf: bool = True,
    ablation_mode: str = "full",
    s2_settlement_delay_hours: float = 0.0,
    exogenous_root: Path | str | None = None,
    exogenous_data: dict[str, pd.DataFrame] | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """SWARM-R2-N3-02 (B5): Stablecoin Flow Velocity + Fail-Closed 2024+ Spot BTC ETF Veto."""
    c = sp.base
    t_len = c.close.shape[0]
    log_c = np.log(np.where(c.close > 0.0, c.close, np.nan))
    r1 = np.diff(log_c, axis=0, prepend=np.nan)
    ret72 = log_c - _shift(log_c, 72)
    vol_7d = np.clip(_rolling_std(r1, 168, 48) * math.sqrt(24.0), 0.005, None)
    vol_7d_safe = np.where(np.isfinite(vol_7d), vol_7d, 0.03)

    lb = int(flow_lookback_days)
    mode = str(ablation_mode).lower()
    if mode not in ("full", "no_flow", "flow_only"):
        raise ValueError(f"Unsupported ablation_mode: {ablation_mode!r}")

    sc_df = _load_s2_raw_table(
        "stablecoin_supply", exogenous_root=exogenous_root, exogenous_data=exogenous_data
    )
    sc_avail = _apply_settlement_delay(
        sc_df["available_ms"].to_numpy(dtype=np.int64), s2_settlement_delay_hours
    )
    sc_vals = sc_df["value"].to_numpy(dtype=np.float64)
    sc_sma = compute_distinct_daily_sma(
        sc_vals, lb, available_ms=sc_avail, max_gap_hours=72.0
    )
    sc_pace_d = np.where(
        np.isfinite(sc_vals) & np.isfinite(sc_sma) & (sc_sma > 0.0),
        ((sc_vals / sc_sma - 1.0) / (lb / 2.0)) * 10000.0,
        np.nan,
    )
    sc_al, sc_age, sc_ok = _align_delayed_s2(
        c.decision_ms, sc_avail, sc_pace_d, max_staleness_hours=72.0
    )
    fresh_flow = sc_ok & (sc_age < 1.5)

    etf_ready = np.zeros(t_len, dtype=bool)
    etf_al = np.full(t_len, np.nan, dtype="float64")
    if use_etf and mode != "no_flow":
        etf_df = _load_s2_raw_table(
            "btc_etf_net_flow_musd", exogenous_root=exogenous_root, exogenous_data=exogenous_data
        )
        etf_avail = _apply_settlement_delay(
            etf_df["available_ms"].to_numpy(dtype=np.int64), s2_settlement_delay_hours
        )
        etf_vals = etf_df["value"].to_numpy(dtype=np.float64)
        etf_sum5 = compute_distinct_daily_sum(
            etf_vals, 5, available_ms=etf_avail, max_gap_hours=120.0
        )
        etf_al, _, etf_ok = _align_delayed_s2(
            c.decision_ms, etf_avail, etf_sum5, max_staleness_hours=120.0
        )
        # Fail-closed False prior to 5th ETF observation (2024-01-19 06:00 UTC)
        etf_ready = etf_ok & np.isfinite(etf_al)

    pace_thr = float(flow_pace_bps_day)
    z_thr = float(confirm_vol_z)
    entry_trad = c.tradable & fresh_flow[:, None]

    if mode == "full":
        long_trig = (
            entry_trad
            & (sc_al[:, None] >= pace_thr)
            & np.isfinite(ret72)
            & (ret72 >= z_thr * vol_7d_safe)
        )
        short_trig = (
            entry_trad
            & (sc_al[:, None] <= -pace_thr)
            & np.isfinite(ret72)
            & (ret72 <= -z_thr * vol_7d_safe)
        )
    elif mode == "no_flow":
        # Identical daily cadence, 72h directional confirmation only, zero S2 flow/ETF gating
        long_trig = entry_trad & np.isfinite(ret72) & (ret72 >= z_thr * vol_7d_safe)
        short_trig = entry_trad & np.isfinite(ret72) & (ret72 <= -z_thr * vol_7d_safe)
    else:  # flow_only
        long_trig = entry_trad & (sc_al[:, None] >= pace_thr)
        short_trig = entry_trad & (sc_al[:, None] <= -pace_thr)

    if use_etf and mode != "no_flow":
        veto_long = etf_ready & (etf_al < 0.0)
        veto_short = etf_ready & (etf_al > 0.0)
        long_trig = long_trig & (~veto_long[:, None])
        short_trig = short_trig & (~veto_short[:, None])

    weights = simulate_r2_directional(
        c,
        vol_7d_safe,
        long_trig,
        short_trig,
        MAJORS_3,
        hold_hours=int(hold_hours),
        target_port_vol=0.024,  # 0.0080 per symbol across 3 majors
        max_leg_lev=0.45,
        atr_trail_mult=3.0,
        flatten_first=True,
        allow_same_bar_reentry=False,
        start_idx=168,
    )
    return weights, vol_7d_safe


def compute_r2_a1_01_weights(
    sp: SwarmCausalPanel,
    *,
    W: int = 120,
    H: int = 120,
    G: float = 150.0,
    max_leg_lev: float = 0.50,
    ablation_mode: str = "base",
) -> tuple[np.ndarray, np.ndarray]:
    """SWARM-R2-A1-01 (B4): Monday 00 UTC Single-Leg Signed Excursion Repair Reversal."""
    c = sp.base
    t_len, n_sym = c.close.shape
    weights = np.zeros((t_len, n_sym), dtype="float64")
    for req in MAJORS_3:
        if req not in c.sym_to_idx:
            raise ValueError(f"{req} required for SWARM-R2-A1-01")
    # Ascending alphabetical order: BTCUSDT, ETHUSDT, SOLUSDT
    m_syms = sorted(MAJORS_3)
    m_idxs = [c.sym_to_idx[s] for s in m_syms]

    log_c = np.log(np.where(c.close > 0.0, c.close, np.nan))
    r1 = np.diff(log_c, axis=0, prepend=np.nan)
    vol_7d = np.clip(_rolling_std(r1, 168, 48) * math.sqrt(24.0), 0.005, None)
    vol_7d_safe = np.where(np.isfinite(vol_7d), vol_7d, 0.03)

    w_h = int(W)
    h_h = int(H)
    g_bp = float(G)
    leg_w = float(max_leg_lev)
    amode = str(ablation_mode).lower()
    if amode not in ("base", "c1_no_peer", "c2_flip_dir"):
        raise ValueError(f"Unsupported ablation_mode: {ablation_mode!r}")

    # Pre-check Monday 00:00 UTC bars (1970-01-01 was Thursday -> weekday 3; +3 days = Monday)
    # Using exact datetime conversion is fast on <= 40k bars
    pos_sym: int | None = None
    pos_dir = 0
    exit_ms = -1

    for t in range(t_len):
        t_ms = int(c.decision_ms[t])

        # 1) Exit check at t >= exit_ms (decoupled exit_tradable = c.tradable[t, pos_sym])
        if pos_sym is not None:
            if t_ms >= exit_ms:
                if c.tradable[t, pos_sym]:
                    pos_sym = None
                    pos_dir = 0
                    exit_ms = -1
                else:
                    weights[t, pos_sym] = pos_dir * leg_w
                    continue
            else:
                weights[t, pos_sym] = pos_dir * leg_w
                continue

        # 2) Flat: evaluate Monday 00:00 UTC rotation only
        if t_ms % DAY_MS != 0:
            continue
        if dt.datetime.fromtimestamp(t_ms / 1000.0, tz=UTC_TZ).weekday() != 0:
            continue

        # Window [a, b] where b = t - 1h, a = b - W hours -> indices [t - W - 1 .. t - 1]
        b_idx = t - 1
        a_idx = b_idx - w_h
        if a_idx < 0:
            continue
        # Verify exact consecutive hourly endpoints with zero gaps across all 3 symbols
        ts_slice = c.decision_ms[a_idx : b_idx + 1]
        if (
            int(ts_slice[-1]) != t_ms - HOUR_MS
            or int(ts_slice[0]) != t_ms - (w_h + 1) * HOUR_MS
            or np.any(np.diff(ts_slice) != HOUR_MS)
        ):
            continue
        tr_win = c.tradable[a_idx : b_idx + 1, m_idxs]
        cl_win = c.close[a_idx : b_idx + 1, m_idxs]
        if not (np.all(tr_win) and np.all(np.isfinite(cl_win)) and np.all(cl_win > 0.0)):
            continue

        # x_i(u) = ln(C_i(u) / C_i(a)), shape (W + 1, 3)
        x = np.log(cl_win / cl_win[0:1, :])
        # Peer mean of the other two symbols: y_i = x_i - (sum_all - x_i) / 2 = 1.5*x_i - 0.5*sum_all
        y = 1.5 * x - 0.5 * np.sum(x, axis=1, keepdims=True)
        # Interior points a < u < b -> slice [1:-1]
        x_int = x[1:-1, :]  # (W - 1, 3)
        y_int = y[1:-1, :]
        x_b = x[-1, :]      # (3,)
        y_b = y[-1, :]

        # Score all 6 (i, s) pairs; rank by decreasing M, ascending symbol, long (+1) before short (-1)
        best_score = -float("inf")
        best_k = -1
        best_s = 0
        for k in range(3):
            for s_dir in (1, -1):
                m_u = np.minimum(
                    np.minimum(s_dir * (x_b[k] - x_int[:, k]), s_dir * (y_b[k] - y_int[:, k])),
                    min(-s_dir * x_b[k], -s_dir * y_b[k]),
                )
                score_bp = 10000.0 * float(np.max(m_u))
                if score_bp > best_score:
                    best_score = score_bp
                    best_k = k
                    best_s = s_dir

        if best_score < g_bp or best_k < 0:
            continue

        # Apply frozen-date ablation controls if requested
        chosen_k = best_k
        chosen_s = best_s
        if amode == "c1_no_peer":
            # Keep direction s; select argmax_l max_u min(s*(x_l(b)-x_l(u)), -s*x_l(b))
            c1_best = -float("inf")
            for k in range(3):
                m_u_usd = np.minimum(chosen_s * (x_b[k] - x_int[:, k]), -chosen_s * x_b[k])
                sc_usd = 10000.0 * float(np.max(m_u_usd))
                if sc_usd > c1_best:
                    c1_best = sc_usd
                    chosen_k = k
        elif amode == "c2_flip_dir":
            chosen_s = -best_s

        win_sym = m_idxs[chosen_k]
        if not c.tradable[t, win_sym]:
            continue
        pos_sym = win_sym
        pos_dir = chosen_s
        exit_ms = t_ms + h_h * HOUR_MS
        weights[t, pos_sym] = pos_dir * leg_w

    return weights, vol_7d_safe


# =============================================================================
# Surgical Combos (Host + Reserve Bench N3-02 / N2-04 / Perp-Only / VETO)
# =============================================================================


def _compute_s25_03_surgical(
    sp: SwarmCausalPanel, opts: dict[str, Any]
) -> tuple[np.ndarray, np.ndarray]:
    c = sp.base
    f = compute_abc_features(c)
    v = f["vol_7d"]
    l_a1, s_a1 = _a1r_triggers(c, f)
    l_scale = _make_n3_01_scale(c.decision_ms, opts)
    use_veto, p_bps, s_hold, s_trail = resolve_n1_05_params(
        168,
        3.5,
        mode=opts["n1_05_mode"],
        prem_floor_bps=opts["prem_floor_bps"],
        short_exit_ratio=opts["short_exit_ratio"],
    )
    if use_veto:
        s_a1 = s_a1 & compute_n1_05_prem_pass(c, prem_floor_bps=p_bps)
    w = simulate_r2_directional(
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
        mfe_arm_vol=opts["mfe_arm_vol"],
        lock_trail_vol=opts["lock_trail_vol"],
    )
    return w, v


def _compute_s25_07_surgical(
    sp: SwarmCausalPanel,
    opts: dict[str, Any],
    *,
    use_mfe: bool = False,
    use_asv: bool = False,
) -> tuple[np.ndarray, np.ndarray]:
    c = sp.base
    t_len, n_sym = c.close.shape
    vol_7d_mat = np.full((t_len, n_sym), 0.03, dtype="float64")
    if "ETHUSDT" not in c.sym_to_idx:
        raise ValueError("ETHUSDT required for S25-07 surgical combo")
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

    lo_prev = _shift(_rolling_min(low_e, int(opts["bd_lookback_h"]), int(opts["bd_lookback_h"])), 1)[:, 0]
    qvol_24h = _rolling_mean(qvol_e, 24, 12)[:, 0]

    tb = c.taker_buy_vol[:, eth : eth + 1]
    ts = c.taker_sell_vol[:, eth : eth + 1]
    timb_12h = _rolling_mean((tb - ts) / np.maximum(tb + ts, EPS), 12, 12)[:, 0]

    stb = sp.spot_taker_buy_vol[:, eth : eth + 1]
    sts = sp.spot_taker_sell_vol[:, eth : eth + 1]
    stimb_12h = _rolling_mean((stb - sts) / np.maximum(stb + sts, EPS), 12, 12)[:, 0]
    spot_12h_ok = (
        _rolling_sum(sp.spot_ready[:, eth : eth + 1].astype("float64"), 12, 12)[:, 0] == 12.0
    )

    qqq_riskoff = (
        compute_s2_qqq_riskoff(
            c.decision_ms,
            qqq_sma_days=int(opts["qqq_sma_days"]),
            max_staleness_hours=120.0,
            exogenous_root=opts.get("exogenous_root"),
            exogenous_data=opts.get("exogenous_data"),
        )
        if opts["use_qqq"]
        else np.ones(t_len, dtype=bool)
    )

    entry_trad = (
        exit_trad
        & np.isfinite(vol_7d)
        & np.isfinite(qvol_24h)
        & (qvol_24h >= 15_000_000.0)
        & np.isfinite(qvol_e[:, 0])
        & (qvol_e[:, 0] >= 3_000_000.0)
    )
    if opts["use_spot_flow"]:
        entry_trad = entry_trad & spot_12h_ok

    short_trig = (
        entry_trad
        & np.isfinite(lo_prev)
        & (close_e[:, 0] < lo_prev)
        & qqq_riskoff
        & np.isfinite(timb_12h)
        & (timb_12h < 0.0)
        & compute_n1_05_prem_pass(c, prem_floor_bps=opts["prem_floor_bps"])[:, eth]
    )
    if opts["use_spot_flow"]:
        short_trig = short_trig & np.isfinite(stimb_12h) & (stimb_12h < 0.0)

    long_mat = np.zeros((t_len, n_sym), dtype=bool)
    short_mat = np.zeros((t_len, n_sym), dtype=bool)
    short_mat[:, eth] = short_trig

    asv_l, asv_s = (
        compute_n2_04_asv_tfe_masks(
            sp,
            rsj_flip_thresh=opts["rsj_flip_thresh"],
            flow_flip_thresh=opts["flow_flip_thresh"],
        )
        if use_asv
        else (None, None)
    )

    w = simulate_r2_directional(
        c,
        vol_7d_mat,
        long_mat,
        short_mat,
        ("ETHUSDT",),
        hold_hours=int(opts["hold_hours"]),
        target_port_vol=0.025,
        max_leg_lev=0.80,
        atr_trail_mult=float(opts["trail_vol_mult"]),
        mfe_arm_vol=opts["mfe_arm_vol"] if use_mfe else None,
        lock_trail_vol=opts["lock_trail_vol"] if use_mfe else None,
        asv_long_exit=asv_l,
        asv_short_exit=asv_s,
        start_idx=168,
    )
    return w, vol_7d_mat


def _compute_n201_perp_surgical(
    sp: SwarmCausalPanel, opts: dict[str, Any], *, use_asv: bool = False
) -> tuple[np.ndarray, np.ndarray]:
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

    liq_ok = _rolling_median(c.quote_volume, 24, 12) >= 5_000_000.0
    entry_trad = c.tradable & liq_ok & np.isfinite(vol_7d)

    gk_ok = (
        (np.isfinite(gk_rv_rel) & (gk_rv_rel >= float(opts["gk_rv_rel_min"])))
        if opts["use_gk_rv"]
        else np.ones((t_len, n_sym), dtype=bool)
    )
    sv_long = (
        (np.isfinite(sv_shock_12h) & (sv_shock_12h >= float(opts["sv_shock_min"])))
        if opts["use_sv_shock"]
        else np.ones((t_len, n_sym), dtype=bool)
    )
    sv_short = (
        (np.isfinite(sv_shock_12h) & (sv_shock_12h <= -float(opts["sv_shock_min"])))
        if opts["use_sv_shock"]
        else np.ones((t_len, n_sym), dtype=bool)
    )

    long_trig = (
        entry_trad
        & gk_ok
        & sv_long
        & np.isfinite(p_imb_12h)
        & (p_imb_12h > 0.0)
        & np.isfinite(ret_12h)
        & (ret_12h > 0.0)
    )
    short_trig = (
        entry_trad
        & gk_ok
        & sv_short
        & np.isfinite(p_imb_12h)
        & (p_imb_12h < 0.0)
        & np.isfinite(ret_12h)
        & (ret_12h < 0.0)
    )
    if opts["use_prem_veto"]:
        short_trig = short_trig & compute_n1_05_prem_pass(c, prem_floor_bps=opts["prem_floor_bps"])

    asv_l, asv_s = (
        compute_n2_04_asv_tfe_masks(
            sp,
            rsj_flip_thresh=opts["rsj_flip_thresh"],
            flow_flip_thresh=opts["flow_flip_thresh"],
        )
        if use_asv
        else (None, None)
    )

    syms = tuple(opts["symbols_subset"])
    w = simulate_r2_directional(
        c,
        vol_7d_safe,
        long_trig,
        short_trig,
        syms,
        hold_hours=int(opts["hold_hours"]),
        target_port_vol=0.010 * len(syms),
        max_leg_lev=float(opts["max_leg_lev"]),
        atr_trail_mult=None,
        flatten_first=True,
        asv_long_exit=asv_l,
        asv_short_exit=asv_s,
        start_idx=168,
    )
    return w, vol_7d_safe


def _compute_n103_n302_surgical(
    sp: SwarmCausalPanel, opts: dict[str, Any]
) -> tuple[np.ndarray, np.ndarray]:
    c = sp.base
    t_len, n_sym = c.close.shape
    vol_7d_mat = np.full((t_len, n_sym), 0.03, dtype="float64")
    if "SOLUSDT" not in c.sym_to_idx or "BTCUSDT" not in c.sym_to_idx:
        raise ValueError("SOLUSDT and BTCUSDT required for R2_S_B4_N103_N302")
    sol = c.sym_to_idx["SOLUSDT"]
    btc = c.sym_to_idx["BTCUSDT"]

    close_sol = c.close[:, sol : sol + 1]
    high_sol = c.high[:, sol : sol + 1]
    qvol_sol = c.quote_volume[:, sol : sol + 1]
    close_btc = c.close[:, btc : btc + 1]

    log_sol = np.log(np.where(close_sol > 0.0, close_sol, np.nan))
    log_btc = np.log(np.where(close_btc > 0.0, close_btc, np.nan))
    r1_sol = np.diff(log_sol, axis=0, prepend=np.nan)
    vol_7d = np.clip(_rolling_std(r1_sol, 168, 48) * math.sqrt(24.0), 0.005, None)[:, 0]
    vol_7d_safe = np.where(np.isfinite(vol_7d), vol_7d, 0.03)
    vol_7d_mat[:, sol] = vol_7d_safe

    hi_prev = _shift(_rolling_max(high_sol, int(opts["bo_lookback_h"]), int(opts["bo_lookback_h"])), 1)[:, 0]
    btc_ret14d = (log_btc - _shift(log_btc, 336))[:, 0]
    log_sb = log_sol - log_btc
    sb_ret = (log_sb - _shift(log_sb, int(opts["rel_lookback_d"]) * 24))[:, 0]

    stb = sp.spot_taker_buy_vol[:, sol : sol + 1]
    sts = sp.spot_taker_sell_vol[:, sol : sol + 1]
    stimb_12h = _rolling_mean((stb - sts) / np.maximum(stb + sts, EPS), 12, 12)[:, 0]
    spot_12h_ok = (
        _rolling_sum(sp.spot_ready[:, sol : sol + 1].astype("float64"), 12, 12)[:, 0] == 12.0
    )

    qvol_24h = _rolling_mean(qvol_sol, 24, 12)[:, 0]
    entry_trad = (
        c.tradable[:, sol]
        & c.tradable[:, btc]
        & spot_12h_ok
        & np.isfinite(vol_7d)
        & np.isfinite(qvol_24h)
        & (qvol_24h >= 5_000_000.0)
        & np.isfinite(qvol_sol[:, 0])
        & (qvol_sol[:, 0] >= 2_000_000.0)
    )
    long_trig = (
        entry_trad
        & np.isfinite(hi_prev)
        & (close_sol[:, 0] > hi_prev)
        & np.isfinite(btc_ret14d)
        & (btc_ret14d > 0.0)
        & np.isfinite(sb_ret)
        & (sb_ret > 0.0)
        & np.isfinite(stimb_12h)
        & (stimb_12h > 0.0)
    )
    long_mat = np.zeros((t_len, n_sym), dtype=bool)
    short_mat = np.zeros((t_len, n_sym), dtype=bool)
    long_mat[:, sol] = long_trig

    w = simulate_r2_directional(
        c,
        vol_7d_mat,
        long_mat,
        short_mat,
        ("SOLUSDT",),
        hold_hours=int(opts["hold_hours"]),
        target_port_vol=0.025,
        max_leg_lev=float(opts["max_leg_lev"]),
        atr_trail_mult=float(opts["trail_vol_mult"]),
        mfe_arm_vol=opts["mfe_arm_vol"],
        lock_trail_vol=opts["lock_trail_vol"],
        start_idx=336,
    )
    return w, vol_7d_mat


def _compute_s25_10_n302_surgical(
    sp: SwarmCausalPanel, opts: dict[str, Any]
) -> tuple[np.ndarray, np.ndarray]:
    c = sp.base
    t_len, n_sym = c.close.shape
    log_c = np.log(np.where(c.close > 0.0, c.close, np.nan))
    r1 = np.diff(log_c, axis=0, prepend=np.nan)
    vol_7d = np.clip(_rolling_std(r1, 168, 48) * math.sqrt(24.0), 0.005, None)
    vol_7d_safe = np.where(np.isfinite(vol_7d), vol_7d, 0.03)

    coin_df = _load_s2_raw_table(
        "coin", exogenous_root=opts.get("exogenous_root"), exogenous_data=opts.get("exogenous_data")
    )
    mstr_df = _load_s2_raw_table(
        "mstr", exogenous_root=opts.get("exogenous_root"), exogenous_data=opts.get("exogenous_data")
    )
    coin_avail = coin_df["available_ms"].to_numpy(dtype=np.int64)
    mstr_avail = mstr_df["available_ms"].to_numpy(dtype=np.int64)
    coin_retL = compute_distinct_daily_return(
        coin_df["value"].to_numpy(dtype=np.float64),
        int(opts["proxy_lookback_days"]),
        available_ms=coin_avail,
        max_gap_hours=120.0,
    )
    mstr_retL = compute_distinct_daily_return(
        mstr_df["value"].to_numpy(dtype=np.float64),
        int(opts["proxy_lookback_days"]),
        available_ms=mstr_avail,
        max_gap_hours=120.0,
    )
    c_al, c_age, c_mask = align_asof(c.decision_ms, coin_avail, coin_retL, max_staleness_hours=120.0)
    m_al, m_age, m_mask = align_asof(c.decision_ms, mstr_avail, mstr_retL, max_staleness_hours=120.0)
    fresh_nyse = c_mask & m_mask & (c_age < 1.5) & (m_age < 1.5)
    proxy_ret = 0.5 * (c_al + m_al)

    us_sess_ret = np.full((t_len, n_sym), np.nan, dtype="float64")
    for t in np.flatnonzero(fresh_nyse):
        d_ms = int(c.decision_ms[t])
        d_et = dt.datetime.fromtimestamp(d_ms / 1000.0, tz=UTC_TZ).astimezone(NY_TZ).date()
        bounds = nyse_session_bounds_ms(d_et)
        if bounds is None:
            continue
        open_t = int(np.searchsorted(c.decision_ms, bounds[0], side="right")) - 1
        if open_t < 0 or open_t >= t:
            continue
        ok = c.tradable[open_t] & c.tradable[t] & (c.close[open_t] > 0.0) & (c.close[t] > 0.0)
        us_sess_ret[t, ok] = c.close[t, ok] / c.close[open_t, ok] - 1.0

    liq_ok = _rolling_median(c.quote_volume, 24, 12) >= 5_000_000.0
    entry_trad = c.tradable & liq_ok & np.isfinite(vol_7d) & fresh_nyse[:, None]

    z = float(opts["impulse_vol_z"])
    long_trig = entry_trad & np.isfinite(us_sess_ret) & (us_sess_ret >= z * vol_7d)
    short_trig = entry_trad & np.isfinite(us_sess_ret) & (us_sess_ret <= -z * vol_7d)
    if opts["use_proxy"]:
        long_trig = long_trig & (proxy_ret[:, None] > 0.0)
        short_trig = short_trig & (proxy_ret[:, None] < 0.0)

    use_veto, p_bps, s_hold, s_trail = resolve_n1_05_params(
        int(opts["hold_hours"]),
        float(opts["trail_vol_mult"]),
        mode=opts["n1_05_mode"],
        prem_floor_bps=opts["prem_floor_bps"],
        short_exit_ratio=opts["short_exit_ratio"],
    )
    if use_veto:
        short_trig = short_trig & compute_n1_05_prem_pass(c, prem_floor_bps=p_bps)

    w = simulate_r2_directional(
        c,
        vol_7d_safe,
        long_trig,
        short_trig,
        MAJORS_3,
        hold_hours=int(opts["hold_hours"]),
        short_hold_hours=s_hold,
        target_port_vol=0.030,
        max_leg_lev=float(opts["max_leg_lev"]),
        atr_trail_mult=float(opts["trail_vol_mult"]),
        short_trail_mult=s_trail,
        flatten_first=True,
        mfe_arm_vol=opts["mfe_arm_vol"],
        lock_trail_vol=opts["lock_trail_vol"],
        start_idx=168,
    )
    return w, vol_7d_safe


# =============================================================================
# Strict Per-Strategy Allowlists & Canonical Normalization
# =============================================================================

_MFE_DEFAULTS = {"mfe_arm_vol": 2.0, "lock_trail_vol": 1.5}
_ASV_DEFAULTS = {"rsj_flip_thresh": 0.20, "flow_flip_thresh": 0.020}
_MACRO_DEFAULTS = {
    "macro_lookback_days": 21,
    "qqq_only": False,
    "use_etf": True,
    "riskoff_long_scale": 0.25,
    "constant_long_scale": None,
}
_PREM_VETO_DEFAULTS = {"n1_05_mode": "VETO", "prem_floor_bps": -5.0, "short_exit_ratio": 0.65}
_S25_07_BASE = {
    "qqq_sma_days": 20,
    "bd_lookback_h": 72,
    "hold_hours": 72,
    "trail_vol_mult": 2.5,
    "use_spot_flow": True,
    "use_qqq": True,
    "prem_floor_bps": -5.0,
}
_N201_PERP_BASE = {
    "gk_rv_rel_min": 1.10,
    "sv_shock_min": 0.28,
    "hold_hours": 60,
    "max_leg_lev": 0.40,
    "use_gk_rv": True,
    "use_sv_shock": True,
    "use_prem_veto": False,
    "prem_floor_bps": -5.0,
    "symbols_subset": MAJORS_3,
}
_N103_BASE = {
    "bo_lookback_h": 72,
    "rel_lookback_d": 7,
    "hold_hours": 120,
    "trail_vol_mult": 3.0,
    "max_leg_lev": 0.60,
}
_N304_BASE = {
    "impulse_vol_z": 0.9,
    "proxy_lookback_days": 5,
    "hold_hours": 96,
    "trail_vol_mult": 3.0,
    "max_leg_lev": 0.40,
    "use_proxy": True,
}
_A101_BASE = {
    "Z": 2.0,
    "L": 0.5,
    "H": 96,
    "max_leg_lev": 0.50,
    "use_lag_screen": True,
    "prem_floor_bps": -5.0,
}

_DEFAULTS: dict[str, dict[str, Any]] = {
    "SWARM-R1-N1-01": {
        "bo_lookback_h": 72,
        "er_min": 0.30,
        "hold_hours": 240,
        "trail_vol_mult": 3.5,
        "max_leg_lev": 1.00,
        "use_stb_gate": True,
        "use_stb_exit": True,
    },
    "SWARM-R1-A1-01": dict(_A101_BASE, use_prem_veto=False),
    "SWARM-R2-N1-01": {
        "rsj_min": 0.25,
        "dn_rat_min": 0.75,
        "hold_hours": 72,
        "trail_vol_mult": 2.2,
        "use_rsj": True,
        "use_dn_rat": True,
        "use_prem_veto": True,
    },
    "SWARM-R2-N1-02": {
        "div_min": 0.025,
        "bd_lookback_h": 72,
        "hold_hours": 72,
        "trail_vol_mult": 2.2,
        "use_div": True,
        "use_btc_anchor": True,
        "use_prem_veto": True,
    },
    "SWARM-R2-N2-01": {
        "rv_rel_min": 1.40,
        "rv_burst_max": 3.50,
        "p_imb_min": 0.035,
        "hold_hours": 48,
        "burst_mode": "smooth",
        "symbols_subset": MAJORS_3,
    },
    "SWARM-R2-N2-02": {
        "amihud_rel_max": 0.70,
        "qflow_shock_min": 0.85,
        "hold_hours": 48,
        "filter_mode": "amihud",
        "symbols_subset": MAJORS_3,
    },
    "SWARM-R2-N3-01": {
        "macro_lookback_days": 10,
        "vix_dev_band": 0.05,
        "us10y_chg_bps": 10.0,
        "hold_hours": 96,
        "s2_settlement_delay_hours": 2.0,
        "ablation_mode": "both",
    },
    "SWARM-R2-N3-02": {
        "flow_lookback_days": 14,
        "flow_pace_bps_day": 4.0,
        "confirm_vol_z": 0.80,
        "hold_hours": 120,
        "use_etf": True,
        "ablation_mode": "full",
        "s2_settlement_delay_hours": 0.0,
    },
    "SWARM-R2-A1-01": {
        "W": 120,
        "H": 120,
        "G": 150.0,
        "max_leg_lev": 0.50,
        "ablation_mode": "base",
    },
    "R2_S_B1_A1R_N302": _MACRO_DEFAULTS | _PREM_VETO_DEFAULTS | _MFE_DEFAULTS,
    "R2_S_B2_S2507_N302": _S25_07_BASE | _MFE_DEFAULTS,
    "R2_S_B2_S2507_N204": _S25_07_BASE | _ASV_DEFAULTS,
    "R2_S_B3_N201_PERP": _N201_PERP_BASE,
    "R2_S_B3_N201PERP_N204": _N201_PERP_BASE | _ASV_DEFAULTS,
    "R2_S_B4_N103_N302": _N103_BASE | _MFE_DEFAULTS,
    "R2_S_B4_A101_VETO": dict(_A101_BASE, use_prem_veto=True),
    "R2_S_B5_S2510_N302": _N304_BASE | _PREM_VETO_DEFAULTS | _MFE_DEFAULTS,
    "SWARM_R2_PORT_CUSTOM": {
        "components": (),
        "weighting": "fixed",
        "gross_scale": 1.0,
        "deadband_abs": 0.005,
        "deadband_rel": 0.10,
        "a1_04_mode": "NONE",
        "a1_04_W": 30,
        "a1_04_B": 1.5,
    },
}

_NON_NEGATIVE_FLOATS: frozenset[str] = frozenset(
    {
        "er_min",
        "rsj_min",
        "dn_rat_min",
        "div_min",
        "rv_rel_min",
        "rv_burst_max",
        "p_imb_min",
        "amihud_rel_max",
        "qflow_shock_min",
        "vix_dev_band",
        "us10y_chg_bps",
        "s2_settlement_delay_hours",
        "flow_pace_bps_day",
        "confirm_vol_z",
        "G",
        "mfe_arm_vol",
        "lock_trail_vol",
        "rsj_flip_thresh",
        "flow_flip_thresh",
        "riskoff_long_scale",
        "deadband_abs",
        "deadband_rel",
    }
)

_POSITIVE_FLOATS: frozenset[str] = frozenset(
    {
        "trail_vol_mult",
        "max_leg_lev",
        "Z",
        "L",
        "gross_scale",
        "a1_04_B",
        "impulse_vol_z",
        "short_exit_ratio",
    }
)


def _finite_number(key: str, value: Any) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"{key} must be a finite number")
    return float(value)


def _validate_param_keys(name: str, params: Any) -> None:
    if not isinstance(params, dict) or any(not isinstance(k, str) for k in params):
        raise ValueError(f"{name} params must be a dict with string keys")


def _reject_null_exogenous_overrides(
    params: dict[str, Any],
    *,
    enclosing_non_null: bool = False,
    prefix: str = "root",
) -> None:
    if not isinstance(params, dict):
        return
    if "exogenous_data" in params and params["exogenous_data"] is None and enclosing_non_null:
        raise ValueError(
            f"{prefix} explicitly sets exogenous_data=None while an enclosing scope provides "
            "non-null exogenous_data"
        )
    child_non_null = enclosing_non_null or (params.get("exogenous_data") is not None)
    comps = params.get("components")
    if isinstance(comps, (list, tuple)):
        for idx, comp in enumerate(comps):
            if isinstance(comp, dict) and isinstance(comp.get("params"), dict):
                sub_prefix = (
                    f"{prefix}.components[{idx}]" if prefix != "root" else f"components[{idx}]"
                )
                _reject_null_exogenous_overrides(
                    comp["params"], enclosing_non_null=child_non_null, prefix=sub_prefix
                )


def _normalize_r2_components(components: Any, for_ledger: bool) -> list[dict[str, Any]]:
    if not isinstance(components, (list, tuple)) or not components:
        raise ValueError("SWARM_R2_PORT_CUSTOM requires non-empty components")
    result: list[dict[str, Any]] = []
    for comp in components:
        if not isinstance(comp, dict) or "strategy" not in comp:
            raise ValueError("Each custom component must be a dict with a strategy")
        unknown = comp.keys() - {"strategy", "weight", "params"}
        if unknown:
            raise ValueError(f"Unknown custom component keys: {unknown}")
        name = comp.get("strategy")
        params = comp.get("params", {})
        _validate_param_keys(str(name), params)
        if name in _BATCH_COMPONENTS:
            if params:
                raise ValueError(f"Unsupported {name} component params: {list(params)}")
            norm_p: dict[str, Any] = {}
        elif name in SWARM_R1_CATALOG:
            norm_p = normalize_swarm_r1_params(name, params, for_ledger=for_ledger)
        elif name in SWARM_R2_CATALOG:
            norm_p = normalize_swarm_r2_params(name, params, for_ledger=for_ledger)
        else:
            raise ValueError(f"Unknown SWARM_R2_PORT_CUSTOM component strategy: {name!r}")
        weight = _finite_number("weight", comp.get("weight", 1.0 / len(components)))
        if weight < 0.0:
            raise ValueError("Component weight must be non-negative")
        result.append({"strategy": name, "weight": weight, "params": norm_p})
    return result


def normalize_swarm_r2_params(
    strategy_name: str, params: dict[str, Any] | None = None, *, for_ledger: bool = False
) -> dict[str, Any]:
    """Validate and expand SWARM-R2 strategy defaults recursively without mutating caller input."""
    if not isinstance(strategy_name, str) or strategy_name not in SWARM_R2_CATALOG:
        raise ValueError(f"Unknown SWARM-R2 strategy: {strategy_name!r}")
    if params is None:
        params = {}
    _validate_param_keys(strategy_name, params)
    defaults = _DEFAULTS[strategy_name]
    unknown = params.keys() - defaults.keys() - {"exogenous_root", "exogenous_data"}
    if unknown:
        raise ValueError(f"Unknown {strategy_name} params: {sorted(unknown)}")
    _reject_null_exogenous_overrides(params)
    opts = defaults | params

    for key, default in defaults.items():
        value = opts[key]
        if key == "components":
            opts[key] = _normalize_r2_components(value, for_ledger)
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
            fval = _finite_number(key, value)
            if key in _NON_NEGATIVE_FLOATS and fval < 0.0:
                raise ValueError(f"{key} must be non-negative (got {fval})")
            if key in _POSITIVE_FLOATS and fval <= 0.0:
                raise ValueError(f"{key} must be positive (got {fval})")
            opts[key] = fval
        elif type(value) is not type(default) or (type(default) is int and value <= 0):
            raise ValueError(f"Invalid {strategy_name} parameter {key}: {value!r}")

    if "n1_05_mode" in opts:
        opts["n1_05_mode"] = opts["n1_05_mode"].upper()
        resolve_n1_05_params(
            opts.get("hold_hours", 168),
            None,
            mode=opts["n1_05_mode"],
            short_exit_ratio=opts["short_exit_ratio"],
        )
    if "burst_mode" in opts:
        opts["burst_mode"] = opts["burst_mode"].lower()
        if opts["burst_mode"] not in ("smooth", "none", "bursty_only"):
            raise ValueError(f"Invalid burst_mode: {opts['burst_mode']!r}")
    if "filter_mode" in opts:
        opts["filter_mode"] = opts["filter_mode"].lower()
        if opts["filter_mode"] not in ("amihud", "none", "high_qvol_only", "low_rv_only"):
            raise ValueError(f"Invalid filter_mode: {opts['filter_mode']!r}")
    if "ablation_mode" in opts:
        opts["ablation_mode"] = opts["ablation_mode"].lower()
        valid_modes = {
            "SWARM-R2-N3-01": ("both", "vix_only", "us10y_only"),
            "SWARM-R2-N3-02": ("full", "no_flow", "flow_only"),
            "SWARM-R2-A1-01": ("base", "c1_no_peer", "c2_flip_dir"),
        }[strategy_name]
        if opts["ablation_mode"] not in valid_modes:
            raise ValueError(
                f"Invalid ablation_mode for {strategy_name}: {opts['ablation_mode']!r}"
            )
    if "weighting" in opts and opts["weighting"] not in ("fixed", "invvol"):
        raise ValueError("weighting must be fixed or invvol")
    if "a1_04_mode" in opts:
        opts["a1_04_mode"] = opts["a1_04_mode"].upper()
        if opts["a1_04_mode"] not in ("NONE", "LIVE", "MEAN_180D_CONTROL"):
            raise ValueError(f"Invalid a1_04_mode: {opts['a1_04_mode']!r}")
    if strategy_name == "SWARM_R2_PORT_CUSTOM":
        if opts["weighting"] == "fixed":
            fixed_defaults = (
                ("gross_scale", 1.0),
                ("deadband_abs", 0.005),
                ("deadband_rel", 0.10),
            )
            inactive_nondefaults = [
                k
                for k, dflt in fixed_defaults
                if not math.isclose(opts[k], dflt, rel_tol=0.0, abs_tol=1e-12)
            ]
            if inactive_nondefaults:
                raise ValueError(
                    f"SWARM_R2_PORT_CUSTOM weighting='fixed' does not apply inactive "
                    f"invvol parameter(s): {inactive_nondefaults}"
                )
            for k, dflt in fixed_defaults:
                opts[k] = dflt
        elif opts["weighting"] == "invvol" and opts["a1_04_mode"] != "NONE":
            raise ValueError("a1_04_mode requires weighting='fixed' with explicit sleeve weights")
    if strategy_name == "SWARM-R2-A1-01" and opts["W"] < 2:
        raise ValueError("SWARM-R2-A1-01 requires W >= 2 for interior excursion points")

    if opts.get("exogenous_root") is not None:
        if not isinstance(opts["exogenous_root"], (str, Path)) or not str(opts["exogenous_root"]):
            raise ValueError("exogenous_root must be a non-empty path")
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


# =============================================================================
# Unified Weight Dispatch & V2 Policy Builder
# =============================================================================


def compute_swarm_r2_weights(
    strategy_name: str,
    panel_1h: pd.DataFrame,
    params: dict[str, Any] | None = None,
) -> tuple[CausalMatrixPanel, np.ndarray, np.ndarray, dict[str, Any]]:
    """Build strictly causal panel, weight matrix, daily vol, and metadata for any SWARM-R2 strategy."""
    opts = normalize_swarm_r2_params(strategy_name, params)
    sp = build_swarm_causal_panel(panel_1h)
    c = sp.base
    meta: dict[str, Any] = {"strategy": strategy_name}

    if strategy_name == "SWARM-R1-N1-01":
        w, v = compute_r1_n1_01_weights(
            sp,
            bo_lookback_h=opts["bo_lookback_h"],
            er_min=opts["er_min"],
            hold_hours=opts["hold_hours"],
            trail_vol_mult=opts["trail_vol_mult"],
            max_leg_lev=opts["max_leg_lev"],
            use_stb_gate=opts["use_stb_gate"],
            use_stb_exit=opts["use_stb_exit"],
            exogenous_root=opts.get("exogenous_root"),
            exogenous_data=opts.get("exogenous_data"),
        )
    elif strategy_name in ("SWARM-R1-A1-01", "R2_S_B4_A101_VETO"):
        w, v = compute_r1_a1_01_weights(
            sp,
            Z=opts["Z"],
            L=opts["L"],
            H=opts["H"],
            max_leg_lev=opts["max_leg_lev"],
            use_lag_screen=opts["use_lag_screen"],
            use_prem_veto=opts["use_prem_veto"],
            prem_floor_bps=opts["prem_floor_bps"],
        )
    elif strategy_name == "SWARM-R2-N1-01":
        w, v = compute_r2_n1_01_weights(
            sp,
            rsj_min=opts["rsj_min"],
            dn_rat_min=opts["dn_rat_min"],
            hold_hours=opts["hold_hours"],
            trail_vol_mult=opts["trail_vol_mult"],
            use_rsj=opts["use_rsj"],
            use_dn_rat=opts["use_dn_rat"],
            use_prem_veto=opts["use_prem_veto"],
        )
    elif strategy_name == "SWARM-R2-N1-02":
        w, v = compute_r2_n1_02_weights(
            sp,
            div_min=opts["div_min"],
            bd_lookback_h=opts["bd_lookback_h"],
            hold_hours=opts["hold_hours"],
            trail_vol_mult=opts["trail_vol_mult"],
            use_div=opts["use_div"],
            use_btc_anchor=opts["use_btc_anchor"],
            use_prem_veto=opts["use_prem_veto"],
        )
    elif strategy_name == "SWARM-R2-N2-01":
        w, v = compute_r2_n2_01_weights(
            sp,
            rv_rel_min=opts["rv_rel_min"],
            rv_burst_max=opts["rv_burst_max"],
            p_imb_min=opts["p_imb_min"],
            hold_hours=opts["hold_hours"],
            burst_mode=opts["burst_mode"],
            symbols=tuple(opts["symbols_subset"]),
        )
    elif strategy_name == "SWARM-R2-N2-02":
        w, v = compute_r2_n2_02_weights(
            sp,
            amihud_rel_max=opts["amihud_rel_max"],
            qflow_shock_min=opts["qflow_shock_min"],
            hold_hours=opts["hold_hours"],
            filter_mode=opts["filter_mode"],
            symbols=tuple(opts["symbols_subset"]),
        )
    elif strategy_name == "SWARM-R2-N3-01":
        w, v = compute_r2_n3_01_weights(
            sp,
            macro_lookback_days=opts["macro_lookback_days"],
            vix_dev_band=opts["vix_dev_band"],
            us10y_chg_bps=opts["us10y_chg_bps"],
            hold_hours=opts["hold_hours"],
            s2_settlement_delay_hours=opts["s2_settlement_delay_hours"],
            ablation_mode=opts["ablation_mode"],
            exogenous_root=opts.get("exogenous_root"),
            exogenous_data=opts.get("exogenous_data"),
        )
    elif strategy_name == "SWARM-R2-N3-02":
        w, v = compute_r2_n3_02_weights(
            sp,
            flow_lookback_days=opts["flow_lookback_days"],
            flow_pace_bps_day=opts["flow_pace_bps_day"],
            confirm_vol_z=opts["confirm_vol_z"],
            hold_hours=opts["hold_hours"],
            use_etf=opts["use_etf"],
            ablation_mode=opts["ablation_mode"],
            s2_settlement_delay_hours=opts["s2_settlement_delay_hours"],
            exogenous_root=opts.get("exogenous_root"),
            exogenous_data=opts.get("exogenous_data"),
        )
    elif strategy_name == "SWARM-R2-A1-01":
        w, v = compute_r2_a1_01_weights(
            sp,
            W=opts["W"],
            H=opts["H"],
            G=opts["G"],
            max_leg_lev=opts["max_leg_lev"],
            ablation_mode=opts["ablation_mode"],
        )
    elif strategy_name == "R2_S_B1_A1R_N302":
        w, v = _compute_s25_03_surgical(sp, opts)
    elif strategy_name == "R2_S_B2_S2507_N302":
        w, v = _compute_s25_07_surgical(sp, opts, use_mfe=True, use_asv=False)
    elif strategy_name == "R2_S_B2_S2507_N204":
        w, v = _compute_s25_07_surgical(sp, opts, use_mfe=False, use_asv=True)
    elif strategy_name == "R2_S_B3_N201_PERP":
        w, v = _compute_n201_perp_surgical(sp, opts, use_asv=False)
    elif strategy_name == "R2_S_B3_N201PERP_N204":
        w, v = _compute_n201_perp_surgical(sp, opts, use_asv=True)
    elif strategy_name == "R2_S_B4_N103_N302":
        w, v = _compute_n103_n302_surgical(sp, opts)
    elif strategy_name == "R2_S_B5_S2510_N302":
        w, v = _compute_s25_10_n302_surgical(sp, opts)
    else:  # SWARM_R2_PORT_CUSTOM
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
            if opts.get("exogenous_data") is not None:
                if "exogenous_data" in cparams and cparams["exogenous_data"] is None:
                    raise ValueError(
                        f"SWARM_R2_PORT_CUSTOM component {cname!r} explicitly sets "
                        "exogenous_data=None while root provides non-null exogenous_data"
                    )
                if "exogenous_data" not in cparams:
                    cparams["exogenous_data"] = opts["exogenous_data"]
            elif "exogenous_data" in opts and "exogenous_data" not in cparams:
                cparams["exogenous_data"] = opts["exogenous_data"]

            if cname == "ABC_A1_A2REG_TRAIL_35V":
                la, sa = _a1r_triggers(c, f)
                sw = simulate_r2_directional(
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
                sw = simulate_r2_directional(
                    c, v, la, sa, MAJORS_3, hold_hours=168, target_port_vol=0.030, max_leg_lev=0.80
                )
            elif cname == "ABC_S1_BASE_48H":
                ls, ss = _s1_triggers(c, f)
                sw = simulate_r2_directional(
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
            elif cname in SWARM_R1_CATALOG:
                missing = [s for s in MAJORS_3 if s not in c.sym_to_idx]
                if missing:
                    raise ValueError(
                        f"SWARM_R2_PORT_CUSTOM component {cname!r} requested symbol(s) "
                        f"absent from panel: {missing}"
                    )
                _, sw, _, _ = compute_swarm_r1_weights(cname, panel_1h, cparams)
            else:
                _, sw, _, _ = compute_swarm_r2_weights(cname, panel_1h, cparams)
            sleeve_mats.append(sw)
            weights_alloc.append(comp["weight"])

        if opts["weighting"] == "invvol":
            raw_w, _ = compute_invvol_weights(
                c,
                sleeve_mats,
                lookback_hours=1440,
                min_periods=168,
                gross_scale=opts["gross_scale"],
            )
            w = latch_weights_deadband(
                raw_w,
                abs_tol=opts["deadband_abs"],
                rel_tol=opts["deadband_rel"],
            )
            if opts["a1_04_mode"] != "NONE":
                raise ValueError("a1_04_mode requires weighting='fixed' with explicit sleeve weights")
        else:
            inactive_nondefaults = [
                k
                for k, dflt in (
                    ("gross_scale", 1.0),
                    ("deadband_abs", 0.005),
                    ("deadband_rel", 0.10),
                )
                if not math.isclose(opts[k], dflt, rel_tol=0.0, abs_tol=1e-12)
            ]
            if inactive_nondefaults:
                raise ValueError(
                    f"SWARM_R2_PORT_CUSTOM weighting='fixed' does not apply inactive "
                    f"invvol parameter(s): {inactive_nondefaults}"
                )
            weighted_mats = [
                alloc * sw for alloc, sw in zip(weights_alloc, sleeve_mats, strict=True)
            ]
            w, a104_meta = apply_a1_04_scaler(
                c,
                weighted_mats,
                W=opts["a1_04_W"],
                B=opts["a1_04_B"],
                mode=opts["a1_04_mode"],
            )
            meta["a1_04"] = a104_meta

    w = np.nan_to_num(w.astype("float64"), nan=0.0, posinf=0.0, neginf=0.0)
    return c, w, v, meta


def build_swarm_r2_policy(
    strategy_name: str,
    panel_1h: pd.DataFrame,
    params: dict[str, Any] | None = None,
    *,
    start_ms: int | None = None,
    symbols: tuple[str, ...] | list[str] | None = None,
) -> AbcWeightPolicy:
    """Construct the runnable V2 AbcWeightPolicy for any SWARM-R2 strategy or portfolio."""
    c, weights, vol_7d, _ = compute_swarm_r2_weights(strategy_name, panel_1h, params)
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
        is_portfolio=(strategy_name == "SWARM_R2_PORT_CUSTOM"),
        start_ms=start_ms,
    )


__all__ = [
    "SWARM_R2_CATALOG",
    "SWARM_R2_NEEDS_24_CONTEXT",
    "SWARM_R2_NEW_SLEEVES",
    "SWARM_R2_PORTFOLIOS",
    "SWARM_R2_RESERVE_SLEEVES",
    "SWARM_R2_SURGICAL",
    "apply_a1_04_scaler",
    "build_swarm_r2_policy",
    "compute_distinct_daily_diff",
    "compute_n2_04_asv_tfe_masks",
    "compute_r1_a1_01_weights",
    "compute_r1_n1_01_weights",
    "compute_r2_a1_01_weights",
    "compute_r2_n1_01_weights",
    "compute_r2_n1_02_weights",
    "compute_r2_n2_01_weights",
    "compute_r2_n2_02_weights",
    "compute_r2_n3_01_weights",
    "compute_r2_n3_02_weights",
    "compute_swarm_r2_weights",
    "normalize_swarm_r2_params",
    "simulate_r2_directional",
]
