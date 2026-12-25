"""PKG-STUDIO-SWARM-R2B — Incremental 4 Astra Cross-Family Hedge Proposals.

Implements ONLY the 4 Astra R2-B proposals and their 4 pre-declared ablation controls:
- SWARM-R2B-A1-01 (B1): Ordinal rank persistence (Kendall tau) + ablation_sign_only.
- SWARM-R2B-A1-02 (B2): Synchronized ETH/SOL short shock + origin-reclaim exit + ablation_unsync.
- SWARM-R2B-A1-03 (B3): Failed 5h sweep + adverse perp taker flow + ablation_no_flow.
- SWARM-R2B-A1-04 (B5): S2 QQQ - SPY log-return leadership (distinct daily closes before
  align_asof, validate_daily_series, 120h internal gap guard) + ablation_qqq_only.

Hard invariants:
- Strictly causal 1h panel + S2 exogenous evaluation (available_ms <= decision_ms, zero .bfill()).
- Zero future-fill reads: physically strips next_5m_* / v2_fill_* via build_causal_panel.
- Decoupled exit_tradable = venue_tradable & ~hard_ceiling_vetoed (never gated on bar_valid,
  spot, S2, or auxiliary data); pending exits retry hourly on retry_clock_ms = HOUR_MS.
- Flatten-first on opposite flip; no same-bar re-entry; wall-clock expiry at entry + hold_hours.
- Fixed 0.40x NAV per active leg (no redistribution); 4h terminal FLAT_CLEAN via AbcWeightPolicy.
- Fail-closed strict parameter allowlist (normalize_swarm_r2b_params raises ValueError on unknown).
- Execution-universe guard: non-zero targets outside admitted symbols raise ValueError.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ..data import MAJORS_3
from ..data.exogenous import (
    ACTIVE_DEV_END_MS,
    DAY_MS,
    HOUR_MS,
    NY_TZ,
    align_asof,
)
from .batch1_abc import (
    FORBIDDEN_EXEC_COLS,
    AbcWeightPolicy,
    CausalMatrixPanel,
    _rolling_std,
    build_causal_panel,
)
from .swarm_common import _load_s2_raw_table

SWARM_R2B_CATALOG: tuple[str, ...] = (
    "SWARM-R2B-A1-01",
    "SWARM-R2B-A1-02",
    "SWARM-R2B-A1-03",
    "SWARM-R2B-A1-04",
)

SWARM_R2B_NEEDS_24_CONTEXT: frozenset[str] = frozenset()

_ETH_SOL: tuple[str, ...] = ("ETHUSDT", "SOLUSDT")

_DEFAULTS: dict[str, dict[str, Any]] = {
    "SWARM-R2B-A1-01": {
        "daily_points": 10,
        "tau_pct": 60.0,
        "hold_hours": 120,
        "max_leg_lev": 0.40,
        "ablation_sign_only": False,
    },
    "SWARM-R2B-A1-02": {
        "shock_hours": 10,
        "loss_bps": 600.0,
        "hold_hours": 60,
        "max_leg_lev": 0.40,
        "ablation_unsync": False,
    },
    "SWARM-R2B-A1-03": {
        "sweep_hours": 5,
        "excursion_bps": 250.0,
        "hold_hours": 30,
        "max_leg_lev": 0.40,
        "ablation_no_flow": False,
    },
    "SWARM-R2B-A1-04": {
        "sessions": 5,
        "lead_bps": 125.0,
        "hold_hours": 90,
        "max_leg_lev": 0.40,
        "ablation_qqq_only": False,
    },
}

_POSITIVE_FLOATS: frozenset[str] = frozenset(
    {"tau_pct", "loss_bps", "excursion_bps", "lead_bps", "max_leg_lev"}
)


def _finite_number(key: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{key} must be a finite number")
    return float(value)


def normalize_swarm_r2b_params(
    strategy_name: str,
    params: dict[str, Any] | None = None,
    *,
    for_ledger: bool = False,
) -> dict[str, Any]:
    """Validate and expand SWARM-R2B strategy defaults strictly without mutating caller input."""
    if not isinstance(strategy_name, str) or strategy_name not in SWARM_R2B_CATALOG:
        raise ValueError(f"Unknown SWARM-R2B strategy: {strategy_name!r}")
    if params is None:
        params = {}
    if not isinstance(params, dict) or any(not isinstance(k, str) for k in params):
        raise ValueError(f"{strategy_name} params must be a dict with string keys")

    defaults = _DEFAULTS[strategy_name]
    allowed_extra = {"exogenous_root", "exogenous_data"} if strategy_name == "SWARM-R2B-A1-04" else set()
    unknown = params.keys() - defaults.keys() - allowed_extra
    if unknown:
        raise ValueError(f"Unknown {strategy_name} params: {sorted(unknown)}")

    opts = defaults | params
    for key, default in defaults.items():
        value = opts[key]
        if type(default) is bool:
            if type(value) is not bool:
                raise ValueError(f"Invalid {strategy_name} boolean parameter {key}: {value!r}")
        elif type(default) is float:
            fval = _finite_number(key, value)
            if key in _POSITIVE_FLOATS and fval <= 0.0:
                raise ValueError(f"{key} must be positive (got {fval})")
            opts[key] = fval
        elif type(default) is int and (type(value) is not int or value <= 0):
            raise ValueError(f"Invalid {strategy_name} integer parameter {key}: {value!r}")

    if strategy_name == "SWARM-R2B-A1-01":
        if opts["daily_points"] < 2:
            raise ValueError("SWARM-R2B-A1-01 requires daily_points >= 2")
        if opts["tau_pct"] > 100.0:
            raise ValueError("SWARM-R2B-A1-01 requires tau_pct <= 100.0")

    if strategy_name == "SWARM-R2B-A1-04":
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


def _extract_exit_tradable(panel_1h: pd.DataFrame, c: CausalMatrixPanel) -> np.ndarray:
    """Build decoupled exit_tradable = venue_tradable & ~hard_ceiling_vetoed (no bar_valid gate)."""
    safe_cols = [col for col in ("decision_ms", "symbol", "venue_tradable", "hard_ceiling_vetoed") if col not in FORBIDDEN_EXEC_COLS]
    df = panel_1h.loc[:, safe_cols]
    t_len, n_sym = c.close.shape
    ms_to_idx = {int(t): i for i, t in enumerate(c.decision_ms)}
    t_idx = df["decision_ms"].map(ms_to_idx).to_numpy(dtype="int64")
    s_idx = df["symbol"].map(c.sym_to_idx).to_numpy(dtype="int64")

    vt = np.zeros((t_len, n_sym), dtype=bool)
    hc = np.zeros((t_len, n_sym), dtype=bool)
    vt[t_idx, s_idx] = df["venue_tradable"].fillna(False).to_numpy(dtype=bool)
    hc[t_idx, s_idx] = df["hard_ceiling_vetoed"].fillna(False).to_numpy(dtype=bool)
    return vt & (~hc)


def _compute_daily_vol_7d(c: CausalMatrixPanel) -> np.ndarray:
    log_c = np.log(np.where(c.close > 0.0, c.close, np.nan))
    r1 = np.diff(log_c, axis=0, prepend=np.nan)
    vol_7d = np.clip(_rolling_std(r1, 168, 48) * math.sqrt(24.0), 0.005, None)
    return np.where(np.isfinite(vol_7d), vol_7d, 0.03)


def _simulate_fixed_leg_state_machine(
    c: CausalMatrixPanel,
    exit_tradable: np.ndarray,
    signals: np.ndarray,
    symbols: tuple[str, ...],
    *,
    hold_hours: int,
    max_leg_lev: float,
    short_only: bool = False,
    start_ms: int | None = None,
) -> np.ndarray:
    """Shared strictly causal state machine for fixed-weight legs with decoupled exits.

    Invariants:
    - Warm up from earlier bars, start flat at start_ms (no pre-window carry-over).
    - Wall-clock expiry at entry_ms + hold_hours * HOUR_MS, checked hourly.
    - Flatten-first on opposite signal; require confirmed flat and a later qualifying decision.
    - Never gate exits on bar_valid, spot, S2, or aux data; carry exposure while exit_tradable
      is False and retry hourly once exit_tradable is True.
    - Lock entry intent per leg; no resizing or timer refresh.
    """
    t_len, n_sym = c.close.shape
    weights = np.zeros((t_len, n_sym), dtype="float64")
    hold_ms = int(hold_hours) * HOUR_MS
    leg_w = float(max_leg_lev)
    min_t_ms = int(start_ms) if start_ms is not None else -1

    for sym in symbols:
        if sym not in c.sym_to_idx:
            raise ValueError(f"{sym} required in panel")
        s = c.sym_to_idx[sym]
        pos_dir = 0
        exit_ms = -1
        pending_exit = False

        for t in range(t_len):
            t_ms = int(c.decision_ms[t])
            if t_ms < min_t_ms:
                continue
            sig = int(signals[t, s])
            if short_only and sig > 0:
                sig = 0
            ex_ok = bool(exit_tradable[t, s])
            en_ok = bool(c.tradable[t, s])

            if pos_dir != 0:
                if t_ms >= exit_ms or sig == -pos_dir:
                    pending_exit = True
                if pending_exit:
                    if ex_ok:
                        pos_dir = 0
                        exit_ms = -1
                        pending_exit = False
                        weights[t, s] = 0.0
                    else:
                        weights[t, s] = pos_dir * leg_w
                    continue
                weights[t, s] = pos_dir * leg_w
                continue

            # Flat: enter only on qualifying signal with full entry readiness
            if sig != 0 and en_ok:
                pos_dir = sig
                exit_ms = t_ms + hold_ms
                pending_exit = False
                weights[t, s] = pos_dir * leg_w

    return weights


# =============================================================================
# SWARM-R2B-A1-01 (B1): Ordinal Rank Persistence (Kendall Tau)
# =============================================================================


def compute_r2b_a1_01_weights(
    c: CausalMatrixPanel,
    exit_tradable: np.ndarray,
    *,
    daily_points: int = 10,
    tau_pct: float = 60.0,
    hold_hours: int = 120,
    max_leg_lev: float = 0.40,
    ablation_sign_only: bool = False,
    start_ms: int | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """SWARM-R2B-A1-01: 00:00 UTC Kendall time-concordance directional persistence."""
    for req in MAJORS_3:
        if req not in c.sym_to_idx:
            raise ValueError(f"{req} required for SWARM-R2B-A1-01")

    t_len, n_sym = c.close.shape
    signals = np.zeros((t_len, n_sym), dtype="int8")
    ms_to_idx = {int(t): i for i, t in enumerate(c.decision_ms)}
    n_pts = int(daily_points)
    denom = float(n_pts * (n_pts - 1) // 2)
    thr = float(tau_pct)

    # Precompute indices of 00:00 UTC bars
    midnight_idxs = [t for t in range(t_len) if int(c.decision_ms[t]) % DAY_MS == 0]
    for t in midnight_idxs:
        t_ms = int(c.decision_ms[t])
        day_idxs = [ms_to_idx.get(t_ms - k * DAY_MS) for k in range(n_pts - 1, -1, -1)]
        if any(idx is None for idx in day_idxs):
            continue
        idx_arr = [int(i) for i in day_idxs if i is not None]
        for sym in MAJORS_3:
            s = c.sym_to_idx[sym]
            if not np.all(c.tradable[idx_arr, s]):
                continue
            xs = c.close[idx_arr, s]
            if not (np.all(np.isfinite(xs)) and np.all(xs > 0.0)):
                continue
            if ablation_sign_only:
                diff = float(xs[-1] - xs[0])
                if diff > 0.0:
                    signals[t, s] = 1
                elif diff < 0.0:
                    signals[t, s] = -1
            else:
                # Pairwise Kendall time concordance: sum_{i < j} sign(x[j] - x[i]) / (n*(n-1)/2)
                mat = xs[None, :] - xs[:, None]
                iu = np.triu_indices(n_pts, k=1)
                tau = float(np.sum(np.sign(mat[iu]))) / denom
                if 100.0 * abs(tau) >= thr:
                    signals[t, s] = 1 if tau > 0.0 else -1

    weights = _simulate_fixed_leg_state_machine(
        c,
        exit_tradable,
        signals,
        MAJORS_3,
        hold_hours=hold_hours,
        max_leg_lev=max_leg_lev,
        short_only=False,
        start_ms=start_ms,
    )
    return weights, _compute_daily_vol_7d(c)


# =============================================================================
# SWARM-R2B-A1-02 (B2): Synchronized ETH/SOL Short Shock + Origin-Reclaim Exit
# =============================================================================


def compute_r2b_a1_02_weights(
    c: CausalMatrixPanel,
    exit_tradable: np.ndarray,
    *,
    shock_hours: int = 10,
    loss_bps: float = 600.0,
    hold_hours: int = 60,
    max_leg_lev: float = 0.40,
    ablation_unsync: bool = False,
    start_ms: int | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """SWARM-R2B-A1-02: Synchronized ETH/SOL short shock with early origin-reclaim exit."""
    for req in _ETH_SOL:
        if req not in c.sym_to_idx:
            raise ValueError(f"{req} required for SWARM-R2B-A1-02")

    t_len, n_sym = c.close.shape
    sh = int(shock_hours)
    lbps = float(loss_bps)
    hold_ms = int(hold_hours) * HOUR_MS
    leg_w = float(max_leg_lev)

    eth_i = c.sym_to_idx["ETHUSDT"]
    sol_i = c.sym_to_idx["SOLUSDT"]

    # Contiguous complete hourly window validity for each symbol s at bar t:
    # requires decision_ms[t - sh .. t] to be strictly contiguous HOUR_MS steps and all c.tradable.
    ts_diff_ok = np.zeros(t_len, dtype=bool)
    if t_len > 1:
        ts_diff_ok[1:] = np.diff(c.decision_ms) == HOUR_MS

    def _window_loss(s_idx: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        win_ok = np.zeros(t_len, dtype=bool)
        loss = np.full(t_len, np.nan, dtype="float64")
        origin = np.full(t_len, np.nan, dtype="float64")
        tr = c.tradable[:, s_idx]
        cl = c.close[:, s_idx]
        for t in range(sh, t_len):
            # Contiguous hourly timestamps across [t - sh .. t] and all tradable
            if not np.all(ts_diff_ok[t - sh + 1 : t + 1]):
                continue
            if not np.all(tr[t - sh : t + 1]):
                continue
            c_orig = float(cl[t - sh])
            c_now = float(cl[t])
            if not (math.isfinite(c_orig) and c_orig > 0.0 and math.isfinite(c_now) and c_now > 0.0):
                continue
            win_ok[t] = True
            origin[t] = c_orig
            loss[t] = 10000.0 * (1.0 - c_now / c_orig)
        return win_ok, loss, origin

    eth_ok, eth_loss, eth_orig = _window_loss(eth_i)
    sol_ok, sol_loss, sol_orig = _window_loss(sol_i)

    fire_eth = np.zeros(t_len, dtype=bool)
    fire_sol = np.zeros(t_len, dtype=bool)
    for t in range(sh + 1, t_len):
        if not ts_diff_ok[t]:
            continue
        if ablation_unsync:
            if eth_ok[t] and eth_ok[t - 1] and eth_loss[t - 1] < lbps <= eth_loss[t]:
                fire_eth[t] = True
            if sol_ok[t] and sol_ok[t - 1] and sol_loss[t - 1] < lbps <= sol_loss[t]:
                fire_sol[t] = True
        else:
            if eth_ok[t] and sol_ok[t] and eth_ok[t - 1] and sol_ok[t - 1]:
                j_prev = min(float(eth_loss[t - 1]), float(sol_loss[t - 1]))
                j_curr = min(float(eth_loss[t]), float(sol_loss[t]))
                if j_prev < lbps <= j_curr:
                    fire_eth[t] = True
                    fire_sol[t] = True

    weights = np.zeros((t_len, n_sym), dtype="float64")
    min_t_ms = int(start_ms) if start_ms is not None else -1
    for s_idx, fire_arr, orig_arr in (
        (eth_i, fire_eth, eth_orig),
        (sol_i, fire_sol, sol_orig),
    ):
        in_pos = False
        exit_ms = -1
        entry_origin = 0.0
        pending_exit = False
        for t in range(t_len):
            t_ms = int(c.decision_ms[t])
            if t_ms < min_t_ms:
                continue
            ex_ok = bool(exit_tradable[t, s_idx])
            en_ok = bool(c.tradable[t, s_idx])

            if in_pos:
                # Wall-clock expiry (never gated on bar_valid) OR early origin reclaim on valid own close
                if t_ms >= exit_ms or (en_ok and float(c.close[t, s_idx]) >= entry_origin):
                    pending_exit = True

                if pending_exit:
                    if ex_ok:
                        in_pos = False
                        exit_ms = -1
                        entry_origin = 0.0
                        pending_exit = False
                        weights[t, s_idx] = 0.0
                    else:
                        weights[t, s_idx] = -leg_w
                    continue
                weights[t, s_idx] = -leg_w
                continue

            if fire_arr[t] and en_ok and math.isfinite(float(orig_arr[t])) and float(orig_arr[t]) > 0.0:
                in_pos = True
                exit_ms = t_ms + hold_ms
                entry_origin = float(orig_arr[t])
                pending_exit = False
                weights[t, s_idx] = -leg_w

    return weights, _compute_daily_vol_7d(c)


# =============================================================================
# SWARM-R2B-A1-03 (B3): Failed 5h Sweep + Adverse Perp Taker Flow
# =============================================================================


def compute_r2b_a1_03_weights(
    c: CausalMatrixPanel,
    exit_tradable: np.ndarray,
    *,
    sweep_hours: int = 5,
    excursion_bps: float = 250.0,
    hold_hours: int = 30,
    max_leg_lev: float = 0.40,
    ablation_no_flow: bool = False,
    start_ms: int | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """SWARM-R2B-A1-03: Failed intrawindow sweep against adverse net perp taker volume."""
    for req in MAJORS_3:
        if req not in c.sym_to_idx:
            raise ValueError(f"{req} required for SWARM-R2B-A1-03")

    t_len, n_sym = c.close.shape
    signals = np.zeros((t_len, n_sym), dtype="int8")
    sw = int(sweep_hours)
    exc_bp = float(excursion_bps)

    ts_diff_ok = np.zeros(t_len, dtype=bool)
    if t_len > 1:
        ts_diff_ok[1:] = np.diff(c.decision_ms) == HOUR_MS

    # Bar-level OHLC + taker volume consistency check (kept identical in ablation_no_flow)
    op = c.open
    hi = c.high
    lo = c.low
    cl = c.close
    tb = c.taker_buy_vol
    ts = c.taker_sell_vol

    ohlc_ok = (
        c.tradable
        & np.isfinite(op)
        & np.isfinite(hi)
        & np.isfinite(lo)
        & np.isfinite(cl)
        & (op > 0.0)
        & (hi > 0.0)
        & (lo > 0.0)
        & (cl > 0.0)
        & (lo <= np.minimum(op, cl))
        & (hi >= np.maximum(op, cl))
        & np.isfinite(tb)
        & np.isfinite(ts)
        & (tb >= 0.0)
        & (ts >= 0.0)
    )

    for sym in MAJORS_3:
        s = c.sym_to_idx[sym]
        ok_col = ohlc_ok[:, s]
        op_col = op[:, s]
        hi_col = hi[:, s]
        lo_col = lo[:, s]
        cl_col = cl[:, s]
        flow_col = tb[:, s] - ts[:, s]

        for t in range(sw - 1, t_len):
            start = t - sw + 1
            if sw > 1 and not np.all(ts_diff_ok[start + 1 : t + 1]):
                continue
            if not np.all(ok_col[start : t + 1]):
                continue

            o_val = float(op_col[start])
            h_val = float(np.max(hi_col[start : t + 1]))
            l_val = float(np.min(lo_col[start : t + 1]))
            c_val = float(cl_col[t])
            f_val = float(np.sum(flow_col[start : t + 1]))

            if 10000.0 * (1.0 - l_val / o_val) >= exc_bp and c_val > o_val:
                if ablation_no_flow or f_val < 0.0:
                    signals[t, s] = 1
            elif (
                10000.0 * (h_val / o_val - 1.0) >= exc_bp
                and c_val < o_val
                and (ablation_no_flow or f_val > 0.0)
            ):
                signals[t, s] = -1

    weights = _simulate_fixed_leg_state_machine(
        c,
        exit_tradable,
        signals,
        MAJORS_3,
        hold_hours=hold_hours,
        max_leg_lev=max_leg_lev,
        short_only=False,
        start_ms=start_ms,
    )
    return weights, _compute_daily_vol_7d(c)


# =============================================================================
# SWARM-R2B-A1-04 (B5): S2 QQQ - SPY Log-Return Leadership
# =============================================================================


def _session_dates_et(event_ms: np.ndarray) -> list[int]:
    """Convert event_ms to integer ordinal US Eastern session dates (strictly increasing)."""
    ts = pd.to_datetime(event_ms, unit="ms", utc=True).tz_convert(NY_TZ)
    return [d.date().toordinal() for d in ts]


def _compute_paired_qqq_spy_signal(
    decision_ms: np.ndarray,
    *,
    sessions: int,
    lead_bps: float,
    ablation_qqq_only: bool,
    exogenous_root: Path | str | None,
    exogenous_data: dict[str, pd.DataFrame] | None,
) -> np.ndarray:
    """Compute once-per-release directional signal {-1, 0, +1} on hourly decision_ms."""
    q_df = _load_s2_raw_table(
        "qqq", exogenous_root=exogenous_root, exogenous_data=exogenous_data
    )
    p_df = _load_s2_raw_table(
        "spy", exogenous_root=exogenous_root, exogenous_data=exogenous_data
    )

    q_ev = q_df["event_ms"].to_numpy(dtype=np.int64)
    q_av = q_df["available_ms"].to_numpy(dtype=np.int64)
    q_val = q_df["value"].to_numpy(dtype=np.float64)
    q_days = _session_dates_et(q_ev)

    p_ev = p_df["event_ms"].to_numpy(dtype=np.int64)
    p_av = p_df["available_ms"].to_numpy(dtype=np.int64)
    p_val = p_df["value"].to_numpy(dtype=np.float64)
    p_days = _session_dates_et(p_ev)

    if len(q_days) > 1 and any(q_days[i] <= q_days[i - 1] for i in range(1, len(q_days))):
        raise ValueError("qqq session dates must be strictly increasing")
    if len(p_days) > 1 and any(p_days[i] <= p_days[i - 1] for i in range(1, len(p_days))):
        raise ValueError("spy session dates must be strictly increasing")
    if len(q_ev) > 1 and np.any(np.diff(q_ev) <= 0):
        raise ValueError("qqq event_ms must be strictly increasing")
    if len(p_ev) > 1 and np.any(np.diff(p_ev) <= 0):
        raise ValueError("spy event_ms must be strictly increasing")

    q_map = {d: (int(q_ev[i]), int(q_av[i]), float(q_val[i])) for i, d in enumerate(q_days)}
    p_map = {d: (int(p_ev[i]), int(p_av[i]), float(p_val[i])) for i, d in enumerate(p_days)}

    union_days = sorted(set(q_days) | set(p_days))
    m_len = len(union_days)
    max_gap_ms = 120 * HOUR_MS

    paired = np.zeros(m_len, dtype=bool)
    u_q_ev = np.full(m_len, -1, dtype=np.int64)
    u_p_ev = np.full(m_len, -1, dtype=np.int64)
    u_q_av = np.full(m_len, -1, dtype=np.int64)
    u_p_av = np.full(m_len, -1, dtype=np.int64)
    u_a = np.full(m_len, -1, dtype=np.int64)
    u_q_val = np.full(m_len, np.nan, dtype=np.float64)
    u_p_val = np.full(m_len, np.nan, dtype=np.float64)

    for k, d_ord in enumerate(union_days):
        q_row = q_map.get(d_ord)
        p_row = p_map.get(d_ord)
        if q_row is None or p_row is None:
            continue
        q_e, q_a, q_v = q_row
        p_e, p_a, p_v = p_row
        if (
            q_e <= q_a < ACTIVE_DEV_END_MS
            and p_e <= p_a < ACTIVE_DEV_END_MS
            and math.isfinite(q_v)
            and q_v > 0.0
            and math.isfinite(p_v)
            and p_v > 0.0
        ):
            paired[k] = True
            u_q_ev[k] = q_e
            u_p_ev[k] = p_e
            u_q_av[k] = q_a
            u_p_av[k] = p_a
            u_a[k] = max(q_a, p_a)
            u_q_val[k] = q_v
            u_p_val[k] = p_v

    step_ok = np.zeros(m_len, dtype=bool)
    for k in range(1, m_len):
        if not (paired[k - 1] and paired[k]):
            continue
        dq_e = u_q_ev[k] - u_q_ev[k - 1]
        dp_e = u_p_ev[k] - u_p_ev[k - 1]
        dq_a = u_q_av[k] - u_q_av[k - 1]
        dp_a = u_p_av[k] - u_p_av[k - 1]
        da = u_a[k] - u_a[k - 1]
        if (
            0 < dq_e <= max_gap_ms
            and 0 < dp_e <= max_gap_ms
            and 0 < dq_a <= max_gap_ms
            and 0 < dp_a <= max_gap_ms
            and 0 < da <= max_gap_ms
        ):
            step_ok[k] = True

    lag = int(sessions)
    z_by_day: dict[int, tuple[int, float]] = {}
    for k in range(lag, m_len):
        if not paired[k - lag]:
            continue
        if not np.all(step_ok[k - lag + 1 : k + 1]):
            continue
        q_ret = math.log(float(u_q_val[k]) / float(u_q_val[k - lag]))
        if ablation_qqq_only:
            z_val = 10000.0 * q_ret
        else:
            p_ret = math.log(float(u_p_val[k]) / float(u_p_val[k - lag]))
            z_val = 10000.0 * (q_ret - p_ret)
        z_by_day[union_days[k]] = (int(u_a[k]), float(z_val))

    # Backward align_asof per feed to verify each latest source age <= 120h and matching session
    q_day_aligned, _, q_mask = align_asof(
        decision_ms, q_av, np.asarray(q_days, dtype=np.float64), max_staleness_hours=120.0
    )
    p_day_aligned, _, p_mask = align_asof(
        decision_ms, p_av, np.asarray(p_days, dtype=np.float64), max_staleness_hours=120.0
    )

    sig_1d = np.zeros(len(decision_ms), dtype="int8")
    thr = float(lead_bps)
    for t in range(len(decision_ms)):
        if not (bool(q_mask[t]) and bool(p_mask[t])):
            continue
        qd = round(float(q_day_aligned[t]))
        pd_ord = round(float(p_day_aligned[t]))
        if qd != pd_ord:
            continue
        entry = z_by_day.get(qd)
        if entry is None:
            continue
        a_ms, z_val = entry
        t_ms = int(decision_ms[t])
        # Consume once only if t - 1h < A_i <= t
        if not (t_ms - HOUR_MS < a_ms <= t_ms):
            continue
        if math.isfinite(z_val) and abs(z_val) >= thr:
            sig_1d[t] = 1 if z_val > 0.0 else -1

    return sig_1d


def compute_r2b_a1_04_weights(
    c: CausalMatrixPanel,
    exit_tradable: np.ndarray,
    *,
    sessions: int = 5,
    lead_bps: float = 125.0,
    hold_hours: int = 90,
    max_leg_lev: float = 0.40,
    ablation_qqq_only: bool = False,
    exogenous_root: Path | str | None = None,
    exogenous_data: dict[str, pd.DataFrame] | None = None,
    start_ms: int | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """SWARM-R2B-A1-04: S2 QQQ - SPY log-return leadership applied to majors."""
    for req in MAJORS_3:
        if req not in c.sym_to_idx:
            raise ValueError(f"{req} required for SWARM-R2B-A1-04")

    sig_1d = _compute_paired_qqq_spy_signal(
        c.decision_ms,
        sessions=sessions,
        lead_bps=lead_bps,
        ablation_qqq_only=ablation_qqq_only,
        exogenous_root=exogenous_root,
        exogenous_data=exogenous_data,
    )

    t_len, n_sym = c.close.shape
    signals = np.zeros((t_len, n_sym), dtype="int8")
    for sym in MAJORS_3:
        signals[:, c.sym_to_idx[sym]] = sig_1d

    weights = _simulate_fixed_leg_state_machine(
        c,
        exit_tradable,
        signals,
        MAJORS_3,
        hold_hours=hold_hours,
        max_leg_lev=max_leg_lev,
        short_only=False,
        start_ms=start_ms,
    )
    return weights, _compute_daily_vol_7d(c)


# =============================================================================
# Unified Dispatch & V2 Policy Builder
# =============================================================================


def compute_swarm_r2b_weights(
    strategy_name: str,
    panel_1h: pd.DataFrame,
    params: dict[str, Any] | None = None,
    *,
    start_ms: int | None = None,
) -> tuple[CausalMatrixPanel, np.ndarray, np.ndarray, dict[str, Any]]:
    """Build strictly causal panel, target weights, daily vol, and metadata for SWARM-R2B."""
    opts = normalize_swarm_r2b_params(strategy_name, params)
    c = build_causal_panel(panel_1h)
    exit_tradable = _extract_exit_tradable(panel_1h, c)
    meta: dict[str, Any] = {"strategy": strategy_name}

    if strategy_name == "SWARM-R2B-A1-01":
        w, v = compute_r2b_a1_01_weights(
            c,
            exit_tradable,
            daily_points=opts["daily_points"],
            tau_pct=opts["tau_pct"],
            hold_hours=opts["hold_hours"],
            max_leg_lev=opts["max_leg_lev"],
            ablation_sign_only=opts["ablation_sign_only"],
            start_ms=start_ms,
        )
    elif strategy_name == "SWARM-R2B-A1-02":
        w, v = compute_r2b_a1_02_weights(
            c,
            exit_tradable,
            shock_hours=opts["shock_hours"],
            loss_bps=opts["loss_bps"],
            hold_hours=opts["hold_hours"],
            max_leg_lev=opts["max_leg_lev"],
            ablation_unsync=opts["ablation_unsync"],
            start_ms=start_ms,
        )
    elif strategy_name == "SWARM-R2B-A1-03":
        w, v = compute_r2b_a1_03_weights(
            c,
            exit_tradable,
            sweep_hours=opts["sweep_hours"],
            excursion_bps=opts["excursion_bps"],
            hold_hours=opts["hold_hours"],
            max_leg_lev=opts["max_leg_lev"],
            ablation_no_flow=opts["ablation_no_flow"],
            start_ms=start_ms,
        )
    else:  # SWARM-R2B-A1-04
        w, v = compute_r2b_a1_04_weights(
            c,
            exit_tradable,
            sessions=opts["sessions"],
            lead_bps=opts["lead_bps"],
            hold_hours=opts["hold_hours"],
            max_leg_lev=opts["max_leg_lev"],
            ablation_qqq_only=opts["ablation_qqq_only"],
            exogenous_root=opts.get("exogenous_root"),
            exogenous_data=opts.get("exogenous_data"),
            start_ms=start_ms,
        )

    w = np.nan_to_num(w.astype("float64"), nan=0.0, posinf=0.0, neginf=0.0)
    return c, w, v, meta


def build_swarm_r2b_policy(
    strategy_name: str,
    panel_1h: pd.DataFrame,
    params: dict[str, Any] | None = None,
    *,
    start_ms: int | None = None,
    symbols: tuple[str, ...] | list[str] | None = None,
) -> AbcWeightPolicy:
    """Construct the runnable V2 AbcWeightPolicy for any SWARM-R2B strategy."""
    c, weights, vol_7d, _ = compute_swarm_r2b_weights(
        strategy_name, panel_1h, params, start_ms=start_ms
    )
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
        is_portfolio=False,
        start_ms=start_ms,
    )


__all__ = [
    "SWARM_R2B_CATALOG",
    "SWARM_R2B_NEEDS_24_CONTEXT",
    "build_swarm_r2b_policy",
    "compute_r2b_a1_01_weights",
    "compute_r2b_a1_02_weights",
    "compute_r2b_a1_03_weights",
    "compute_r2b_a1_04_weights",
    "compute_swarm_r2b_weights",
    "normalize_swarm_r2b_params",
]
