"""S-PACK-1 Track C trend-core interaction ablation & dual-core plugin (self-registering).

Preserves frozen immutable B1 baselines (``SWARM_R1_SYS_A1_N3_01`` and ``S25-03``)
untouched while providing:
- ``SPACK1-B1-TREND-ABL``: controlled paired interaction ablation harness for
  N1-05 Veto, N3-02 MFE ratchet, R1-N1-03 SOL/BTC + spot-flow filter, and local
  S1 funding/premium crowding filter on frozen B1 hosts.
- ``SPACK1-B1-DUAL-CORE``: exact netted dual-core B1 comparator combining
  frozen ``SWARM_R1_SYS_A1_N3_01`` and ``S25-03 (VETO)``.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from ...data import MAJORS_3
from ..causal_panel import EPS, AbcWeightPolicy, CausalMatrixPanel
from ..primitives import rolling_mean, rolling_sum, shift
from ..registry import StrategyRegistry
from ..swarm_common import (
    _a1r_triggers,
    _build_swarm_causal_panel_cached,
    _compute_abc_features_cached,
    _copy_causal_panel,
    _make_n3_01_scale,
    _sys_a1_triggers,
    compute_n1_05_prem_pass,
)
from ..swarm_directional import (
    _compute_frozen_b1_host_weights_cached,
    normalize_frozen_b1_host_params,
    simulate_r2_directional,
)
from ._common import (
    finite_float as _finite_float,
)
from ._common import (
    make_plugin_policy_adapter,
    normalize_exogenous_opts,
    register_plugin_catalog,
    validate_active_symbols,
    validate_declared_symbols,
)

SPACK1_TREND_CATALOG: tuple[str, ...] = (
    "SPACK1-B1-TREND-ABL",
    "SPACK1-B1-DUAL-CORE",
)

_DEFAULTS: dict[str, dict[str, Any]] = {
    "SPACK1-B1-TREND-ABL": {
        "host": "SYSA1_N301",
        "hold_hours": 168,
        "macro_lookback_days": 21,
        "riskoff_long_scale": 0.25,
        "use_etf": True,
        "use_n105_veto": False,
        "prem_floor_bps": -5.0,
        "mfe_arm_vol": None,
        "lock_trail_vol": None,
        "r1n103_sol_filter": False,
        "crowd_mode": "none",
        "crowd_fund_bps": 3.0,
        "crowd_prem_bps": 5.0,
    },
    "SPACK1-B1-DUAL-CORE": {
        "w_sysa1": 0.50,
        "w_veto": 0.50,
    },
}


def normalize_spack1_trend_params(
    strategy_name: str,
    params: dict[str, Any] | None = None,
    *,
    for_ledger: bool = False,
) -> dict[str, Any]:
    """Fail-closed parameter validator and canonicalizer for S-PACK-1 Track C plugins."""
    if not isinstance(strategy_name, str) or strategy_name not in SPACK1_TREND_CATALOG:
        raise ValueError(f"Unknown S-PACK-1 trend strategy: {strategy_name!r}")
    if params is None:
        params = {}
    if not isinstance(params, dict) or any(not isinstance(k, str) for k in params):
        raise ValueError(f"{strategy_name} params must be a dict with string keys")
    defaults = _DEFAULTS[strategy_name]
    unknown = params.keys() - defaults.keys() - {"exogenous_root", "exogenous_data"}
    if unknown:
        raise ValueError(f"Unknown {strategy_name} params: {sorted(unknown)}")
    opts = defaults | params

    for key, default in defaults.items():
        value = opts[key]
        if type(default) is bool:
            if type(value) is not bool:
                raise ValueError(f"Invalid {strategy_name} bool {key}: {value!r}")
        elif type(default) is int:
            if type(value) is not int or value <= 0:
                raise ValueError(f"Invalid {strategy_name} positive int {key}: {value!r}")
        elif type(default) is str:
            if not isinstance(value, str):
                raise ValueError(f"Invalid {strategy_name} string {key}: {value!r}")
        elif type(default) is float or (default is None and value is not None):
            opts[key] = _finite_float(key, value)

    if strategy_name == "SPACK1-B1-TREND-ABL":
        opts["host"] = opts["host"].upper()
        if opts["host"] not in ("SYSA1_N301", "S2503_VETO"):
            raise ValueError(f"Unsupported Track C host: {opts['host']!r}")
        opts["crowd_mode"] = opts["crowd_mode"].lower()
        if opts["crowd_mode"] not in ("none", "fund_prem"):
            raise ValueError(f"Unsupported crowd_mode: {opts['crowd_mode']!r}")
        if (opts["mfe_arm_vol"] is None) != (opts["lock_trail_vol"] is None):
            raise ValueError("mfe_arm_vol and lock_trail_vol must both be set or both be None")
        if opts["mfe_arm_vol"] is not None and (
            opts["mfe_arm_vol"] <= 0.0 or opts["lock_trail_vol"] <= 0.0
        ):
            raise ValueError("mfe_arm_vol and lock_trail_vol must be positive")
        if opts["riskoff_long_scale"] < 0.0:
            raise ValueError("riskoff_long_scale must be non-negative")
    else:
        if opts["w_sysa1"] < 0.0 or opts["w_veto"] < 0.0 or (opts["w_sysa1"] + opts["w_veto"]) <= 0.0:
            raise ValueError("Dual-core weights must be non-negative with positive sum")

    normalize_exogenous_opts(opts, for_ledger=for_ledger)
    return opts


def compute_spack1_trend_weights(
    strategy_name: str,
    panel_1h: pd.DataFrame,
    params: dict[str, Any] | None = None,
) -> tuple[CausalMatrixPanel, np.ndarray, np.ndarray, dict[str, Any]]:
    """Compute strictly causal panel, weight matrix, daily vol, and metadata for Track C plugins."""
    opts = normalize_spack1_trend_params(strategy_name, params)
    exog_kw: dict[str, Any] = {}
    if "exogenous_root" in opts:
        exog_kw["exogenous_root"] = opts["exogenous_root"]
    if "exogenous_data" in opts:
        exog_kw["exogenous_data"] = opts["exogenous_data"]

    panel_fp, sp = _build_swarm_causal_panel_cached(panel_1h)
    c = sp.base
    missing = [s for s in MAJORS_3 if s not in c.sym_to_idx]
    if missing:
        raise ValueError(f"{strategy_name} requested symbol(s) absent from panel: {missing}")

    if strategy_name == "SPACK1-B1-DUAL-CORE":
        c, w_a, v = _compute_frozen_b1_host_weights_cached(
            "SWARM_R1_SYS_A1_N3_01", panel_1h, exog_kw, panel_fp=panel_fp, sp=sp
        )
        _, w_b, _ = _compute_frozen_b1_host_weights_cached(
            "S25-03", panel_1h, {"n1_05_mode": "VETO", **exog_kw}, panel_fp=panel_fp, sp=sp
        )
        w = opts["w_sysa1"] * w_a + opts["w_veto"] * w_b
        w = np.nan_to_num(w.astype("float64"), nan=0.0, posinf=0.0, neginf=0.0)
        return _copy_causal_panel(c), w, v.copy(), {"strategy": strategy_name, "params": opts}

    f = _compute_abc_features_cached(panel_fp, c)
    v = f["vol_7d"]
    if opts["host"] == "SYSA1_N301":
        l_trig, s_trig = _sys_a1_triggers(c, f)
        base_trail = None
    else:
        l_trig, s_trig = _a1r_triggers(c, f)
        base_trail = 3.5

    n3_opts = normalize_frozen_b1_host_params(
        "SWARM_R1_SYS_A1_N3_01",
        {
            "macro_lookback_days": opts["macro_lookback_days"],
            "riskoff_long_scale": opts["riskoff_long_scale"],
            "use_etf": opts["use_etf"],
            **exog_kw,
        },
    )
    l_scale = _make_n3_01_scale(c.decision_ms, n3_opts)

    if opts["use_n105_veto"] or opts["host"] == "S2503_VETO":
        s_trig = s_trig & compute_n1_05_prem_pass(c, prem_floor_bps=opts["prem_floor_bps"])

    if opts["r1n103_sol_filter"]:
        btc_i = c.sym_to_idx["BTCUSDT"]
        sol_i = c.sym_to_idx["SOLUSDT"]
        log_c = np.log(np.where(c.close > 0.0, c.close, np.nan))
        log_sb = log_c[:, sol_i] - log_c[:, btc_i]
        sb_ret7 = log_sb - shift(log_sb[:, None], 168)[:, 0]
        stb = sp.spot_taker_buy_vol[:, sol_i : sol_i + 1]
        sts = sp.spot_taker_sell_vol[:, sol_i : sol_i + 1]
        stimb_12 = rolling_mean((stb - sts) / np.maximum(stb + sts, EPS), 12, 12)[:, 0]
        spot_12_ok = (
            rolling_sum(sp.spot_ready[:, sol_i : sol_i + 1].astype("float64"), 12, 12)[:, 0] == 12.0
        )
        sol_ok = (
            np.isfinite(sb_ret7)
            & (sb_ret7 > 0.0)
            & ((~spot_12_ok) | (np.isfinite(stimb_12) & (stimb_12 > 0.0)))
        )
        l_trig = l_trig.copy()
        l_trig[:, sol_i] = l_trig[:, sol_i] & sol_ok

    if opts["crowd_mode"] == "fund_prem":
        fund_24 = rolling_sum(c.funding_rate, 24, 12)
        prem_24 = rolling_mean(c.prem_mean, 24, 12)
        f_thr = opts["crowd_fund_bps"] * 1e-4
        p_thr = opts["crowd_prem_bps"] * 1e-4
        l_trig = l_trig & (~((fund_24 >= f_thr) & np.isfinite(prem_24) & (prem_24 >= p_thr)))
        s_trig = s_trig & (~((fund_24 <= -f_thr) & np.isfinite(prem_24) & (prem_24 <= -p_thr)))

    w = simulate_r2_directional(
        c,
        v,
        l_trig,
        s_trig,
        MAJORS_3,
        hold_hours=opts["hold_hours"],
        target_port_vol=0.030,
        max_leg_lev=0.80,
        atr_trail_mult=base_trail,
        long_entry_scale=l_scale,
        mfe_arm_vol=opts["mfe_arm_vol"],
        lock_trail_vol=opts["lock_trail_vol"],
        start_idx=168,
    )
    w = np.nan_to_num(w.astype("float64"), nan=0.0, posinf=0.0, neginf=0.0)
    return _copy_causal_panel(c), w, v.copy(), {"strategy": strategy_name, "params": opts}


def build_spack1_trend_policy(
    strategy_name: str,
    panel_1h: pd.DataFrame,
    params: dict[str, Any] | None = None,
    *,
    start_ms: int | None = None,
    symbols: tuple[str, ...] | list[str] | None = None,
) -> AbcWeightPolicy:
    """Build runnable V2 AbcWeightPolicy for S-PACK-1 Track C plugins."""
    normalize_spack1_trend_params(strategy_name, params)
    validate_declared_symbols(strategy_name, MAJORS_3, symbols)
    c, weights, vol_7d, _ = compute_spack1_trend_weights(strategy_name, panel_1h, params)
    validate_active_symbols(strategy_name, c, weights, symbols)
    return AbcWeightPolicy(
        policy_id=strategy_name,
        causal_panel=c,
        target_weights=weights,
        daily_vol=vol_7d,
        terminal_buffer_hours=4,
        is_portfolio=(strategy_name == "SPACK1-B1-DUAL-CORE"),
        start_ms=start_ms,
    )


_policy_adapter = make_plugin_policy_adapter(build_spack1_trend_policy)


def register(registry: StrategyRegistry) -> None:
    """Self-register S-PACK-1 Track C plugins into StrategyRegistry."""
    register_plugin_catalog(
        registry,
        catalog=SPACK1_TREND_CATALOG,
        builder=_policy_adapter,
        family="spack1_trend",
        normalize_params=normalize_spack1_trend_params,
    )


__all__ = [
    "SPACK1_TREND_CATALOG",
    "build_spack1_trend_policy",
    "compute_spack1_trend_weights",
    "normalize_spack1_trend_params",
    "register",
]
