"""Shared strictly causal Swarm panel, S2 macro/exogenous, trigger, and param helpers.

Decouples live helpers shared across ``plugins/spack1_*``, ``plugins/spack2_portfolio``,
``swarm_r1``, ``swarm_r2``, and ``swarm_r2b`` so live plugins never need to import the
monolithic legacy ``swarm_r1.py`` or ``swarm_r2.py`` modules.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ..data.exogenous import (
    admit_exogenous_manifest,
    align_asof,
    validate_daily_series,
)
from .batch1_abc import (
    FORBIDDEN_EXEC_COLS,
    CausalMatrixPanel,
    build_causal_panel,
)
from .primitives import (
    distinct_daily_return,
    distinct_daily_sma,
    distinct_daily_sum,
    rolling_mean,
)

SWARM_R1_EXTRA_COLS: tuple[str, ...] = (
    "up_rv_5m",
    "dn_rv_5m",
    "spot_taker_buy_volume",
    "spot_taker_sell_volume",
    "spot_ready",
)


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
    sma = distinct_daily_sma(vals, qqq_sma_days, available_ms=avail, max_gap_hours=120.0)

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
    sc_ret = distinct_daily_return(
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
    etf_sum5 = distinct_daily_sum(etf_vals, 5, available_ms=etf_avail, max_gap_hours=120.0)
    etf_al, _, etf_mask = align_asof(decision_ms, etf_avail, etf_sum5, max_staleness_hours=120.0)
    # Fail-closed False prior to 5th ETF observation (2024-01-19 06:00 UTC)
    etf_outflow = etf_mask & (etf_al < 0.0)

    return qqq_off & (sc_off | etf_outflow)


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


# =============================================================================
# Type B Module Helpers: N1-05 (VETO & FULL)
# =============================================================================


def compute_n1_05_prem_pass(c: CausalMatrixPanel, prem_floor_bps: float = -5.0) -> np.ndarray:
    """Vectorized fail-open backwardation predicate: NaN or prem_24h > prem_floor_bps * 1e-4."""
    prem_24h = rolling_mean(c.prem_mean, 24, 12)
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


# =============================================================================
# Host Trigger Builders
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


# =============================================================================
# Shared Param Validation Helpers
# =============================================================================


def _finite_number(key: str, value: Any) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"{key} must be a finite number")
    return float(value)


def _validate_param_keys(name: str, params: Any) -> None:
    if not isinstance(params, dict) or any(not isinstance(k, str) for k in params):
        raise ValueError(f"{name} params must be a dict with string keys")


__all__ = [
    "SWARM_R1_EXTRA_COLS",
    "SwarmCausalPanel",
    "_a1r_triggers",
    "_finite_number",
    "_load_s2_raw_table",
    "_make_n3_01_scale",
    "_s1_triggers",
    "_sys_a1_triggers",
    "_validate_param_keys",
    "build_swarm_causal_panel",
    "compute_n1_05_prem_pass",
    "compute_n3_01_macro_riskoff",
    "compute_s2_qqq_riskoff",
    "resolve_n1_05_params",
]
