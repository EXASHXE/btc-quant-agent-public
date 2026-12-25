"""Risk-budget allocator, S2 macro risk-off gate, regime derisk, and execution-profile latch.

100% pure Python stdlib + quant_core internal imports ONLY:
- Zero third-party imports (no numpy, pandas, pyarrow).
- Zero quant_research imports.
- Zero filesystem, network, or wall-clock I/O.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from decimal import Decimal, localcontext
from typing import Any

from ...portfolio_v2 import (
    DEFAULT_MAX_GROSS_LEVERAGE,
    DEFAULT_MAX_LEG_LEVERAGE,
    REQUIRED_S2_SERIES_WAVE0,
    WEIGHT_QUANT,
    S2SnapshotV2,
)
from ...strategy_contracts import HOUR_MS, require_contract
from ...strategy_v2 import ONE, ZERO, format_canonical_decimal
from .math_primitives import (
    DEC_EPS,
    DEC_MIN_AVAIL,
    EPS,
    append_capped,
    enforce_row_leverage_caps,
    quantize_row_down_zero_tolerance,
    to_exact_decimal,
    win_mean,
    win_std,
    win_sum,
)
from .presets import CANONICAL_SATELLITE_CAPS

# ---------------------------------------------------------------------------
# Causal S2 Exogenous Risk-Off Evaluator (100% Pure Stdlib)
# ---------------------------------------------------------------------------


def _eval_s2_distinct_daily_qqq(
    pts: Sequence[tuple[int, float]],
    decision_ms: int,
    *,
    window: int,
    max_staleness_ms: int,
) -> tuple[bool, bool]:
    """Return (qqq_riskoff, fresh_ok) using distinct daily closes with gap & staleness guards."""
    elig = [(ms, v) for ms, v in pts if ms <= decision_ms]
    if not elig:
        return False, False
    last_ms, last_val = elig[-1]
    if (decision_ms - last_ms) > max_staleness_ms or not math.isfinite(last_val):
        return False, False
    if len(elig) < window:
        return False, True
    seg = elig[-window:]
    for k in range(1, len(seg)):
        if (seg[k][0] - seg[k - 1][0]) > max_staleness_ms:
            return False, False
    vals = [v for _, v in seg]
    if not all(math.isfinite(v) for v in vals):
        return False, False
    sma = math.fsum(vals) / window
    return (last_val < sma), True


def _eval_s2_distinct_daily_return_neg(
    pts: Sequence[tuple[int, float]],
    decision_ms: int,
    *,
    lookback: int,
    max_staleness_ms: int,
) -> tuple[bool, bool]:
    """Return (is_negative_return, fresh_ok) for distinct daily series (stablecoin_supply)."""
    elig = [(ms, v) for ms, v in pts if ms <= decision_ms]
    if not elig:
        return False, False
    last_ms, last_val = elig[-1]
    if (decision_ms - last_ms) > max_staleness_ms or not math.isfinite(last_val):
        return False, False
    if len(elig) <= lookback:
        return False, True
    seg = elig[-(lookback + 1) :]
    for k in range(1, len(seg)):
        if (seg[k][0] - seg[k - 1][0]) > max_staleness_ms:
            return False, False
    a = seg[0][1]
    b = seg[-1][1]
    if not (math.isfinite(a) and math.isfinite(b) and a > 0.0):
        return False, False
    return ((b / a - 1.0) < 0.0), True


def _eval_s2_distinct_daily_sum_neg(
    pts: Sequence[tuple[int, float]],
    decision_ms: int,
    *,
    window: int,
    max_staleness_ms: int,
) -> tuple[bool, bool]:
    """Return (is_negative_sum, fresh_ok) for distinct daily flow sum (btc_etf_net_flow_musd)."""
    elig = [(ms, v) for ms, v in pts if ms <= decision_ms]
    if not elig:
        return False, False
    last_ms, last_val = elig[-1]
    if (decision_ms - last_ms) > max_staleness_ms or not math.isfinite(last_val):
        return False, False
    if len(elig) < window:
        return False, True
    seg = elig[-window:]
    for k in range(1, len(seg)):
        if (seg[k][0] - seg[k - 1][0]) > max_staleness_ms:
            return False, False
    vals = [v for _, v in seg]
    if not all(math.isfinite(v) for v in vals):
        return False, False
    return (math.fsum(vals) < 0.0), True


def evaluate_s2_gate(
    s2_history: dict[str, list[tuple[int, float]]],
    decision_ms: int,
    s2_snapshot: S2SnapshotV2 | None,
    *,
    s2_max_staleness_ms: int,
) -> tuple[bool, bool, dict[str, bool]]:
    """Evaluate S2 macro risk-off gate as-of decision_ms with deterministic degradation."""
    if s2_snapshot is None:
        return False, True, {k: False for k in REQUIRED_S2_SERIES_WAVE0}

    eff_max_ms = min(s2_max_staleness_ms, s2_snapshot.max_staleness_ms)
    qqq_stale_ms = min(120 * HOUR_MS, eff_max_ms)
    sc_stale_ms = min(72 * HOUR_MS, eff_max_ms)
    etf_stale_ms = min(120 * HOUR_MS, eff_max_ms)

    active_pts: dict[str, list[tuple[int, float]]] = {}
    for key in REQUIRED_S2_SERIES_WAVE0:
        raw_pts = s2_snapshot.series.get(key)
        if not raw_pts:
            active_pts[key] = []
            continue
        merged: dict[int, float] = {
            ms: v for ms, v in s2_history.get(key, ()) if ms <= decision_ms
        }
        for pt in raw_pts:
            if pt.available_ms <= decision_ms:
                merged[pt.available_ms] = float(pt.value)
        ordered = sorted(merged.items())
        if len(ordered) > 32:
            ordered = ordered[-32:]
        s2_history[key] = ordered
        active_pts[key] = ordered

    qqq_off, qqq_fresh = _eval_s2_distinct_daily_qqq(
        active_pts["qqq"], decision_ms, window=21, max_staleness_ms=qqq_stale_ms
    )
    sc_off, sc_fresh = _eval_s2_distinct_daily_return_neg(
        active_pts["stablecoin_supply"], decision_ms, lookback=21, max_staleness_ms=sc_stale_ms
    )
    etf_off, etf_fresh = _eval_s2_distinct_daily_sum_neg(
        active_pts["btc_etf_net_flow_musd"], decision_ms, window=5, max_staleness_ms=etf_stale_ms
    )
    riskoff = bool(qqq_off and (sc_off or etf_off))
    degraded = not (qqq_fresh and sc_fresh)
    freshness = {
        "qqq": qqq_fresh,
        "stablecoin_supply": sc_fresh,
        "btc_etf_net_flow_musd": etf_fresh,
    }
    return riskoff, degraded, freshness


# ---------------------------------------------------------------------------
# Risk-Budget Allocator, Portfolio Combination & Regime Derisk
# ---------------------------------------------------------------------------


def compute_risk_budget_allocation_row(
    units: Sequence[str],
    sleeve_weights_by_unit: Sequence[Sequence[float]],
    sleeve_vols: Sequence[float],
    risk_budgets: Mapping[str, Decimal | float],
    *,
    gross_scale: Decimal | float,
    enforce_caps: bool = True,
    satellite_caps: Mapping[str, Decimal | float] | None = None,
) -> tuple[list[float], list[float]]:
    """Single-source deterministic risk-budget share allocation, cap clamping, & sleeve combine.

    Shared by both Research (``spack2_portfolio.py``) and Runtime Core (``SP2PortfolioEngine``)
    to eliminate float64/NumPy/``math.fsum`` summation-order divergence near quantization
    boundaries. Computes inverse-vol shares, iterative satellite-cap redistribution, and weighted
    sleeve sums in 50-digit exact ``Decimal`` arithmetic before converting to float64.
    """
    n_u = len(units)
    require_contract(len(sleeve_weights_by_unit) == n_u, "SLEEVE_WEIGHTS_LEN_MISMATCH")
    require_contract(len(sleeve_vols) == n_u, "SLEEVE_VOLS_LEN_MISMATCH")
    if n_u == 0:
        return [], []
    n_sym = len(sleeve_weights_by_unit[0])
    for row_k in sleeve_weights_by_unit:
        require_contract(len(row_k) == n_sym, "SLEEVE_ROW_LEN_MISMATCH")

    caps_map = CANONICAL_SATELLITE_CAPS if satellite_caps is None else satellite_caps

    with localcontext() as ctx:
        ctx.prec = 50
        gs_d = to_exact_decimal(gross_scale, "gross_scale")
        require_contract(gs_d > ZERO, "NON_POSITIVE_GROSS_SCALE")

        raw_alloc: list[Decimal] = []
        for k, uid in enumerate(units):
            b_d = to_exact_decimal(risk_budgets[uid], f"risk_budgets[{uid}]")
            v_f = float(sleeve_vols[k])
            v_d = (
                to_exact_decimal(v_f, f"sleeve_vols[{k}]")
                if math.isfinite(v_f) and v_f > 0.0
                else DEC_EPS
            )
            raw_alloc.append(b_d / max(v_d, DEC_EPS))

        alloc_sum = max(sum(raw_alloc, ZERO), DEC_EPS)
        shares: list[Decimal] = [a / alloc_sum for a in raw_alloc]

        if enforce_caps:
            max_shares: list[Decimal] = [ONE] * n_u
            has_cap = False
            denom_gs = max(gs_d, ONE)
            for k, uid in enumerate(units):
                raw_cap = caps_map.get(uid)
                if raw_cap is not None:
                    has_cap = True
                    cap_d = to_exact_decimal(raw_cap, f"satellite_caps[{uid}]")
                    max_shares[k] = min(cap_d, cap_d / denom_gs)
            if has_cap:
                for _ in range(n_u):
                    over = [shares[k] > max_shares[k] + DEC_EPS for k in range(n_u)]
                    if not any(over):
                        break
                    excess = sum(
                        (shares[k] - max_shares[k] for k in range(n_u) if over[k]),
                        ZERO,
                    )
                    for k in range(n_u):
                        shares[k] = min(shares[k], max_shares[k])
                    avail = [
                        max(shares[k], DEC_MIN_AVAIL)
                        if (max_shares[k] - shares[k]) > DEC_EPS
                        else ZERO
                        for k in range(n_u)
                    ]
                    avail_sum = sum(avail, ZERO)
                    if avail_sum > ZERO:
                        denom = max(avail_sum, DEC_EPS)
                        for k in range(n_u):
                            shares[k] += excess * (avail[k] / denom)
                shares = [min(shares[k], max_shares[k]) for k in range(n_u)]

        eff_w = [gs_d * shares[k] for k in range(n_u)]
        raw_net_d = [ZERO] * n_sym
        for k in range(n_u):
            ew = eff_w[k]
            row_k = sleeve_weights_by_unit[k]
            for j in range(n_sym):
                wj = float(row_k[j])
                if math.isfinite(wj) and wj != 0.0:
                    raw_net_d[j] += ew * Decimal(repr(wj))

        return [float(x) for x in raw_net_d], [float(s) for s in shares]


def combine_sleeves_row(
    *,
    eff_base: str,
    units: Sequence[str],
    sleeve_rows: Mapping[str, Sequence[float]],
    n_sym: int,
    t_idx: int,
    bret_row: Sequence[float],
    gross_scale: float,
    allocations: Mapping[str, float],
    risk_budgets: Mapping[str, float],
    enforce_satellite_caps: bool,
    vol_lookback_hours: int,
    vol_min_periods: int,
    vol_floor: float,
    vol_default: float,
    hp_buf: dict[str, list[float]],
    prev_sleeve_w: dict[str, list[float]],
) -> tuple[list[float], dict[str, str]]:
    """Combine isolated sleeve weight vectors according to portfolio architecture."""
    raw_net = [0.0] * n_sym
    shares_diag: dict[str, str] = {}
    if eff_base == "static_ew":
        w_each = gross_scale / len(units)
        for uid in units:
            for j in range(n_sym):
                raw_net[j] += w_each * sleeve_rows[uid][j]
    elif eff_base == "barbell":
        for uid in units:
            eff_w = gross_scale * allocations[uid]
            for j in range(n_sym):
                raw_net[j] += eff_w * sleeve_rows[uid][j]
    else:  # risk_budget (strictly causal 1-bar-lagged trailing RV weighting)
        sleeve_vols: list[float] = []
        for uid in units:
            # 1-bar shift: compute std BEFORE appending current bar's hp[t].
            u_hp_buf = hp_buf[uid]
            rv_val = win_std(u_hp_buf, vol_lookback_hours, vol_min_periods)
            if not math.isfinite(rv_val):
                rv_val = vol_default
            rv_val = max(rv_val, vol_floor)
            sleeve_vols.append(rv_val)

            # Now append hp[t] = sum_j(prev_sleeve_w[j] * bret[j]) for bar t+1.
            prev_w = prev_sleeve_w[uid]
            hp_t = 0.0 if t_idx == 0 else math.fsum(prev_w[j] * bret_row[j] for j in range(n_sym))
            append_capped(u_hp_buf, hp_t, vol_lookback_hours)
            prev_sleeve_w[uid] = list(sleeve_rows[uid])

        raw_net, shares = compute_risk_budget_allocation_row(
            units,
            [sleeve_rows[uid] for uid in units],
            sleeve_vols,
            risk_budgets,
            gross_scale=gross_scale,
            enforce_caps=enforce_satellite_caps,
        )
        for k, uid in enumerate(units):
            shares_diag[uid] = format_canonical_decimal(Decimal(f"{shares[k]:.6f}")) or "0"
    return raw_net, shares_diag


def apply_regime_derisk_step(
    st: dict[str, Any],
    raw_net: list[float],
    *,
    anchor_symbols: Sequence[str],
    derisk_short_hours: int,
    derisk_long_hours: int,
    derisk_vol_ratio: float,
    derisk_hysteresis: float,
    derisk_scale: float,
) -> float:
    """Apply causal portfolio-level realized-vol shock derisk scaler in place and return scaler."""
    derisk_scaler = 1.0
    scale_fac = float(derisk_short_hours) / float(derisk_long_hours)
    min_s = max(24, derisk_short_hours // 2)
    min_l = max(168, derisk_long_hours // 2)
    shifted_vals: list[float] = []
    for sym in anchor_symbols:
        prev_r24 = st["derisk_prev_ratio_24"][sym]
        if math.isfinite(prev_r24):
            shifted_vals.append(prev_r24)
        rv_d = st["sym"][sym]["rv_derisk"]
        rv_s = win_sum(rv_d, derisk_short_hours, min_s)
        rv_l = win_sum(rv_d, derisk_long_hours, min_l)
        ratio = (
            math.sqrt(max(rv_s, 0.0) / (max(rv_l, 0.0) * scale_fac + EPS))
            if (math.isfinite(rv_s) and math.isfinite(rv_l))
            else math.nan
        )
        append_capped(st["derisk_ratio_buf"][sym], ratio, 24)
        st["derisk_prev_ratio_24"][sym] = win_mean(st["derisk_ratio_buf"][sym], 24, 12)

    agg_ratio = (math.fsum(shifted_vals) / len(shifted_vals)) if shifted_vals else math.nan
    if math.isfinite(agg_ratio):
        exit_thresh = derisk_vol_ratio - derisk_hysteresis
        if not st["derisked"] and agg_ratio >= derisk_vol_ratio:
            st["derisked"] = True
        elif st["derisked"] and agg_ratio <= exit_thresh:
            st["derisked"] = False
        derisk_scaler = derisk_scale if st["derisked"] else 1.0
    for j in range(len(raw_net)):
        raw_net[j] *= derisk_scaler
    return derisk_scaler


# ---------------------------------------------------------------------------
# Post-Netting Execution Profile Deadband / ROUND_FLOOR Latch
# ---------------------------------------------------------------------------


def apply_execution_profile_step(
    symbols: Sequence[str],
    raw_row: Sequence[float],
    close_row: Sequence[float],
    held_db: Sequence[float],
    held_exec: Sequence[float],
    *,
    btc_policy: str = "allow",
    deadband_abs: float = 0.01,
    deadband_rel: float = 0.12,
    max_gross_leverage: Decimal = DEFAULT_MAX_GROSS_LEVERAGE,
    max_leg_leverage: Decimal = DEFAULT_MAX_LEG_LEVERAGE,
    min_notional_aware: bool = True,
    step_round_aware: bool = True,
    min_notional_buffer: float = 1.12,
    ref_cap: float | None = None,
    step_by_j: Sequence[float] | None = None,
    minn_by_j: Sequence[float] | None = None,
    weight_quant: Decimal = WEIGHT_QUANT,
) -> tuple[dict[str, Decimal], list[float], list[float]]:
    """Single-bar causal post-netting execution profile shared by Research and Runtime.

    Returns ``(quantized_decimals, next_held_db, next_held_exec)`` where every emitted
    weight satisfies ``|w_i| <= max_leg_leverage`` and ``sum(|w_i|) <= max_gross_leverage``
    with literal zero tolerance (both Decimal and IEEE-754 float64).
    """
    n_sym = len(symbols)
    w = [float(v) if math.isfinite(float(v)) else 0.0 for v in raw_row]

    # 1. Explicit BTC micro-tier exclusion policy if declared.
    if btc_policy == "exclude":
        for j, sym in enumerate(symbols):
            if sym == "BTCUSDT":
                w[j] = 0.0

    # 2. Pre-deadband per-leg and gross leverage caps.
    max_leg = float(max_leg_leverage)
    max_gross = float(max_gross_leverage)
    w = [max(-max_leg, min(max_leg, v)) for v in w]
    gross = sum(abs(v) for v in w)
    if gross > max_gross:
        scale = max_gross / max(gross, EPS)
        w = [v * scale for v in w]

    # 3. Post-netting rebalance deadband latch with zero-tolerance cap enforcement.
    next_held_db = [float(v) for v in held_db]
    if deadband_abs > 0.0 or deadband_rel > 0.0:
        cand_db = list(next_held_db)
        for j in range(n_sym):
            tw = w[j]
            cw = next_held_db[j]
            if abs(tw) <= 1e-12:
                cand_db[j] = 0.0
            elif (
                abs(cw) <= 1e-12
                or (cw * tw) < 0.0
                or abs(tw - cw) > max(deadband_abs, deadband_rel * abs(cw))
            ):
                cand_db[j] = tw
        next_held_db = enforce_row_leverage_caps(
            cand_db,
            next_held_db,
            max_leg=max_leg,
            max_gross=max_gross,
        )
        w = list(next_held_db)

    # 4. Causal min_notional & step-size ROUND_FLOOR quantization / delta latching.
    next_held_exec = [float(v) for v in held_exec]
    if (
        ref_cap is not None
        and ref_cap > 0.0
        and (min_notional_aware or step_round_aware)
        and step_by_j is not None
        and minn_by_j is not None
    ):
        prev_held = list(next_held_exec)
        cand = list(prev_held)
        for j in range(n_sym):
            tw = w[j]
            cw = prev_held[j]
            px = float(close_row[j])
            if abs(tw) <= 1e-12:
                cand[j] = 0.0
                continue
            if not math.isfinite(px) or px <= 0.0:
                cand[j] = cw
                continue

            step = float(step_by_j[j])
            min_n = float(minn_by_j[j])
            lot_notional = step * px
            min_exec_notional = max(min_n, lot_notional) * min_notional_buffer
            target_notional = abs(tw) * ref_cap
            steps_target = (
                math.floor(target_notional / max(lot_notional, EPS)) if step_round_aware else 1
            )
            fillable_target = (
                not min_notional_aware or target_notional >= min_exec_notional
            ) and (
                not step_round_aware
                or (steps_target >= 1 and steps_target * lot_notional >= min_n * min_notional_buffer)
            )
            if not fillable_target:
                cand[j] = 0.0 if (abs(cw) <= 1e-12 or (cw * tw) < 0.0) else cw
                continue

            if step_round_aware and lot_notional > 0.0:
                tw_eff = math.copysign((steps_target * lot_notional) / ref_cap, tw)
            else:
                tw_eff = tw

            if abs(cw) <= 1e-12 or (cw * tw_eff) < 0.0:
                cand[j] = tw_eff
            else:
                delta_notional = abs(tw_eff - cw) * ref_cap
                is_add = abs(tw_eff) > abs(cw)
                min_delta = (
                    min_exec_notional if is_add else max(lot_notional * min_notional_buffer, 1e-9)
                )
                if delta_notional >= min_delta:
                    cand[j] = tw_eff

        next_held_exec = enforce_row_leverage_caps(
            cand,
            prev_held,
            max_leg=max_leg,
            max_gross=max_gross,
            step_by_j=step_by_j,
            minn_by_j=minn_by_j,
            px_row=close_row,
            ref_cap=ref_cap,
            buf=min_notional_buffer,
            step_round_aware=step_round_aware,
            min_notional_aware=min_notional_aware,
        )
        emitted_raw = {symbols[j]: next_held_exec[j] for j in range(n_sym)}
    else:
        emitted_raw = {symbols[j]: w[j] for j in range(n_sym)}

    # 5. Zero-tolerance downward quantization at emission (closes Astra P2 G1_EPS).
    quantized = quantize_row_down_zero_tolerance(
        emitted_raw,
        max_leg_leverage=max_leg_leverage,
        max_gross_leverage=max_gross_leverage,
        weight_quant=weight_quant,
    )
    if (
        ref_cap is not None
        and ref_cap > 0.0
        and (min_notional_aware or step_round_aware)
        and step_by_j is not None
        and minn_by_j is not None
    ):
        next_held_exec = [float(quantized[sym]) for sym in symbols]
    elif deadband_abs > 0.0 or deadband_rel > 0.0:
        next_held_db = [float(quantized[sym]) for sym in symbols]
    return quantized, next_held_db, next_held_exec


__all__ = [
    "apply_execution_profile_step",
    "apply_regime_derisk_step",
    "combine_sleeves_row",
    "compute_risk_budget_allocation_row",
    "evaluate_s2_gate",
]
