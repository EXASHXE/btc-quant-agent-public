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
from functools import lru_cache
from typing import Any

from ...portfolio_v2 import (
    DEFAULT_MAX_GROSS_LEVERAGE,
    DEFAULT_MAX_LEG_LEVERAGE,
    REQUIRED_S2_SERIES_WAVE0,
    WEIGHT_QUANT,
    S2SnapshotV2,
)
from ...strategy_contracts import HOUR_MS, StrategyContractError
from ...strategy_v2 import ONE, ZERO, format_canonical_decimal
from .math_primitives import (
    _CTX_50,
    DEC_EPS,
    DEC_MIN_AVAIL,
    EPS,
    _quantize_row_down_from_floats,
    append_capped,
    enforce_row_leverage_caps,
    to_exact_decimal,
    win_mean,
    win_std,
    win_sum,
)
from .presets import CANONICAL_SATELLITE_CAPS

_Decimal = Decimal
_ZERO: Decimal = ZERO
_ONE: Decimal = ONE
_DEC_EPS: Decimal = DEC_EPS
_DEC_MIN_AVAIL: Decimal = DEC_MIN_AVAIL
_isfinite = math.isfinite
_repr = repr
_float = float
_floor = math.floor
_copysign = math.copysign

# Bounded cache for repeated config floats (gross_scale, risk_budgets, satellite_caps).
# Replaced atomically on overflow to remain thread-safe under ThreadPoolExecutor.
_PARAM_FLOAT_CACHE: dict[float, Decimal] = {}
_PARAM_FLOAT_CACHE_MAX: int = 256


def _param_to_dec(val: Decimal | float | str, field_name: str) -> Decimal:
    global _PARAM_FLOAT_CACHE
    t = type(val)
    if t is float:
        if val == 0.0:
            return _ZERO
        cache = _PARAM_FLOAT_CACHE
        cached = cache.get(val)
        if cached is not None:
            return cached
        if not _isfinite(val):
            raise StrategyContractError("NON_FINITE_FLOAT", field_name)
        d = _Decimal(_repr(val))
        if len(cache) >= _PARAM_FLOAT_CACHE_MAX:
            _PARAM_FLOAT_CACHE = {val: d}
        else:
            cache[val] = d
        return d
    if t is _Decimal:
        if val.is_finite():
            return val
        raise StrategyContractError("NON_FINITE_DECIMAL", field_name)
    return to_exact_decimal(val, field_name)


@lru_cache(maxsize=64)
def _canonical_max_shares(
    units_key: tuple[str, ...], gs_d: Decimal
) -> tuple[bool, tuple[Decimal, ...], tuple[Decimal, ...]]:
    with localcontext(_CTX_50):
        denom_gs = max(_ONE, gs_d)
        has_cap = False
        max_shares: list[Decimal] = []
        max_shares_plus_eps: list[Decimal] = []
        for uid in units_key:
            cap_d = CANONICAL_SATELLITE_CAPS.get(uid)
            if cap_d is not None:
                has_cap = True
                ms = min(cap_d, cap_d / denom_gs)
            else:
                ms = _ONE
            max_shares.append(ms)
            max_shares_plus_eps.append(ms + _DEC_EPS)
        return has_cap, tuple(max_shares), tuple(max_shares_plus_eps)


# Single-slot atomic cache for consecutive identical risk-budget share inputs (warmup/floor).
# Stored as a single immutable tuple reference for lock-free thread safety.
_LAST_SHARES_ENTRY: (
    tuple[
        tuple[str, ...],
        list[float],
        list[Decimal],
        Decimal,
        bool,
        tuple[Decimal, ...],
        tuple[Decimal, ...],
        tuple[float, ...],
    ]
    | None
) = None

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
    global _LAST_SHARES_ENTRY

    n_u = len(units)
    if len(sleeve_weights_by_unit) != n_u:
        raise StrategyContractError("SLEEVE_WEIGHTS_LEN_MISMATCH")
    if len(sleeve_vols) != n_u:
        raise StrategyContractError("SLEEVE_VOLS_LEN_MISMATCH")
    if n_u == 0:
        return [], []
    n_sym = len(sleeve_weights_by_unit[0])
    for row_k in sleeve_weights_by_unit:
        if len(row_k) != n_sym:
            raise StrategyContractError("SLEEVE_ROW_LEN_MISMATCH")

    zero = _ZERO
    dec_eps = _DEC_EPS
    dec_min_avail = _DEC_MIN_AVAIL
    isfin = _isfinite
    rep = _repr
    dec = _Decimal
    flt = _float
    pfc_get = _PARAM_FLOAT_CACHE.get

    gs_d = pfc_get(gross_scale) if type(gross_scale) is float else None
    if gs_d is None:
        gs_d = _param_to_dec(gross_scale, "gross_scale")
    if gs_d <= zero:
        raise StrategyContractError("NON_POSITIVE_GROSS_SCALE")

    rb_decs: list[Decimal] = []
    rb_append = rb_decs.append
    for k in range(n_u):
        uid = units[k]
        rv = risk_budgets[uid]
        bd = pfc_get(rv) if type(rv) is float else None
        if bd is None:
            bd = _param_to_dec(rv, f"risk_budgets[{uid}]")
        rb_append(bd)

    units_key = units if type(units) is tuple else tuple(units)
    can_use_last = satellite_caps is None and type(sleeve_vols) is list
    last = _LAST_SHARES_ENTRY if can_use_last else None
    if (
        last is not None
        and sleeve_vols == last[1]
        and units_key == last[0]
        and gs_d == last[3]
        and enforce_caps == last[4]
        and rb_decs == last[2]
    ):
        shares_t, eff_w_t, shares_f_t = last[5], last[6], last[7]
        raw_net_d: list[Decimal | None] = [None] * n_sym
        with localcontext(_CTX_50):
            for k in range(n_u):
                if shares_t[k] == zero:
                    continue
                ew = eff_w_t[k]
                row_k = sleeve_weights_by_unit[k]
                for j in range(n_sym):
                    wj = row_k[j]
                    if wj != 0.0:
                        if type(wj) is not float:
                            wj = flt(wj)
                            if wj == 0.0:
                                continue
                        if isfin(wj):
                            term = ew * dec(rep(wj))
                            cur = raw_net_d[j]
                            raw_net_d[j] = term if cur is None else cur + term
        return [0.0 if x is None else flt(x) for x in raw_net_d], list(shares_f_t)

    all_vols_fin_float = can_use_last
    with localcontext(_CTX_50):
        raw_alloc: list[Decimal] = []
        alloc_append = raw_alloc.append
        alloc_sum = zero
        for k in range(n_u):
            v_raw = sleeve_vols[k]
            if type(v_raw) is float:
                v_f = v_raw
            else:
                v_f = flt(v_raw)
                all_vols_fin_float = False
            if isfin(v_f) and v_f > 0.0:
                v_d = max(dec(rep(v_f)), dec_eps)
            else:
                v_d = dec_eps
                all_vols_fin_float = False
            a = rb_decs[k] / v_d
            alloc_append(a)
            alloc_sum += a

        alloc_sum = max(alloc_sum, dec_eps)
        shares: list[Decimal] = [a / alloc_sum for a in raw_alloc]

        if enforce_caps:
            if satellite_caps is None:
                has_cap, max_shares, max_shares_plus_eps = _canonical_max_shares(units_key, gs_d)
            else:
                denom_gs = max(_ONE, gs_d)
                has_cap = False
                ms_list: list[Decimal] = []
                ms_eps_list: list[Decimal] = []
                for k in range(n_u):
                    uid = units[k]
                    raw_cap = satellite_caps.get(uid)
                    if raw_cap is not None:
                        has_cap = True
                        cap_d = _param_to_dec(raw_cap, f"satellite_caps[{uid}]")
                        ms = min(cap_d, cap_d / denom_gs)
                    else:
                        ms = _ONE
                    ms_list.append(ms)
                    ms_eps_list.append(ms + dec_eps)
                max_shares = tuple(ms_list)
                max_shares_plus_eps = tuple(ms_eps_list)

            if has_cap:
                for _ in range(n_u):
                    any_over = False
                    excess = zero
                    for k in range(n_u):
                        sk = shares[k]
                        if sk > max_shares_plus_eps[k]:
                            any_over = True
                            excess += sk - max_shares[k]
                    if not any_over:
                        break
                    avail: list[Decimal] = []
                    avail_sum = zero
                    for k in range(n_u):
                        sk = shares[k]
                        mk = max_shares[k]
                        if sk > mk:
                            sk = mk
                            shares[k] = sk
                        if (mk - sk) > dec_eps:
                            av = max(sk, dec_min_avail)
                            avail.append(av)
                            avail_sum += av
                        else:
                            avail.append(zero)
                    if avail_sum > zero:
                        denom = max(avail_sum, dec_eps)
                        for k in range(n_u):
                            av = avail[k]
                            if av != zero:
                                shares[k] += excess * (av / denom)
                for k in range(n_u):
                    shares[k] = min(shares[k], max_shares[k])

        eff_w: list[Decimal | None] = [None] * n_u
        raw_net_d = [None] * n_sym
        for k in range(n_u):
            sk = shares[k]
            if sk == zero:
                continue
            row_k = sleeve_weights_by_unit[k]
            ew: Decimal | None = None
            for j in range(n_sym):
                wj = row_k[j]
                if wj != 0.0:
                    if type(wj) is not float:
                        wj = flt(wj)
                        if wj == 0.0:
                            continue
                    if isfin(wj):
                        if ew is None:
                            ew = gs_d * sk
                            eff_w[k] = ew
                        term = ew * dec(rep(wj))
                        cur = raw_net_d[j]
                        raw_net_d[j] = term if cur is None else cur + term

        shares_f = [flt(s) for s in shares]
        if all_vols_fin_float:
            eff_w_full: tuple[Decimal, ...] = tuple(
                gs_d * shares[k] if eff_w[k] is None else eff_w[k]  # type: ignore[misc]
                for k in range(n_u)
            )
            _LAST_SHARES_ENTRY = (
                units_key,
                list(sleeve_vols),
                rb_decs,
                gs_d,
                enforce_caps,
                tuple(shares),
                eff_w_full,
                tuple(shares_f),
            )

    return [0.0 if x is None else flt(x) for x in raw_net_d], shares_f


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
    if not any(raw_row) and not any(held_db) and not any(held_exec):
        zeros = [0.0] * n_sym
        quantized = _quantize_row_down_from_floats(
            symbols,
            zeros,
            max_leg_leverage=max_leg_leverage,
            max_gross_leverage=max_gross_leverage,
            weight_quant=weight_quant,
        )
        return quantized, zeros, list(zeros)

    isfin = _isfinite
    flt = _float
    max_leg = flt(max_leg_leverage)
    max_gross = flt(max_gross_leverage)
    neg_max_leg = -max_leg
    exclude_btc = btc_policy == "exclude"

    # 1 & 2. Sanitize, optional BTC exclusion, pre-deadband per-leg & gross caps in one pass.
    w: list[float] = [0.0] * n_sym
    gross = 0.0
    for j in range(n_sym):
        if exclude_btc and symbols[j] == "BTCUSDT":
            continue
        rv = raw_row[j]
        v = rv if type(rv) is float else flt(rv)
        if not isfin(v) or v == 0.0:
            continue
        if v > max_leg:
            v = max_leg
        elif v < neg_max_leg:
            v = neg_max_leg
        w[j] = v
        gross += -v if v < 0.0 else v

    if gross > max_gross - 1e-13:
        gross = sum(abs(v) for v in w)
        if gross > max_gross:
            scale = max_gross / max(EPS, gross)
            for j in range(n_sym):
                w[j] *= scale

    # 3. Post-netting rebalance deadband latch with zero-tolerance cap enforcement.
    use_deadband = deadband_abs > 0.0 or deadband_rel > 0.0
    next_held_db = [v if type(v) is float else flt(v) for v in held_db]
    if use_deadband:
        cand_db = list(next_held_db)
        cand_gross = 0.0
        all_valid_leg = True
        for j in range(n_sym):
            tw = w[j]
            cw = next_held_db[j]
            abs_tw = -tw if tw < 0.0 else tw
            if abs_tw <= 1e-12:
                cand_db[j] = 0.0
                continue
            abs_cw = -cw if cw < 0.0 else cw
            if abs_cw <= 1e-12 or (cw * tw) < 0.0:
                cand_db[j] = tw
                cand_gross += abs_tw
            else:
                diff = tw - cw
                if diff < 0.0:
                    diff = -diff
                if diff > max(deadband_abs, deadband_rel * abs_cw):
                    cand_db[j] = tw
                    cand_gross += abs_tw
                else:
                    if not isfin(cw) or abs_cw > max_leg:
                        all_valid_leg = False
                    else:
                        cand_gross += abs_cw
        if all_valid_leg and cand_gross <= max_gross - 1e-13:
            next_held_db = cand_db
        else:
            next_held_db = enforce_row_leverage_caps(
                cand_db,
                next_held_db,
                max_leg=max_leg,
                max_gross=max_gross,
            )
        w = next_held_db

    # 4. Causal min_notional & step-size ROUND_FLOOR quantization / delta latching.
    use_exec_profile = (
        ref_cap is not None
        and ref_cap > 0.0
        and (min_notional_aware or step_round_aware)
        and step_by_j is not None
        and minn_by_j is not None
    )
    next_held_exec = [v if type(v) is float else flt(v) for v in held_exec]
    if use_exec_profile:
        assert ref_cap is not None and step_by_j is not None and minn_by_j is not None
        prev_held = next_held_exec
        cand = list(prev_held)
        cand_gross = 0.0
        all_valid_leg = True
        flr = _floor
        csign = _copysign
        for j in range(n_sym):
            tw = w[j]
            cw = prev_held[j]
            abs_tw = -tw if tw < 0.0 else tw
            if abs_tw <= 1e-12:
                cand[j] = 0.0
                continue
            px_raw = close_row[j]
            px = px_raw if type(px_raw) is float else flt(px_raw)
            if not isfin(px) or px <= 0.0:
                if not isfin(cw) or abs(cw) > max_leg:
                    all_valid_leg = False
                else:
                    cand_gross += -cw if cw < 0.0 else cw
                continue

            step_raw = step_by_j[j]
            minn_raw = minn_by_j[j]
            step = step_raw if type(step_raw) is float else flt(step_raw)
            min_n = minn_raw if type(minn_raw) is float else flt(minn_raw)
            lot_notional = step * px
            min_exec_notional = max(lot_notional, min_n) * min_notional_buffer
            target_notional = abs_tw * ref_cap
            steps_target = (
                flr(target_notional / max(EPS, lot_notional))
                if step_round_aware
                else 1
            )
            fillable_target = (
                not min_notional_aware or target_notional >= min_exec_notional
            ) and (
                not step_round_aware
                or (
                    steps_target >= 1
                    and steps_target * lot_notional >= min_n * min_notional_buffer
                )
            )
            abs_cw = -cw if cw < 0.0 else cw
            if not fillable_target:
                if abs_cw <= 1e-12 or (cw * tw) < 0.0:
                    cand[j] = 0.0
                else:
                    if not isfin(cw) or abs_cw > max_leg:
                        all_valid_leg = False
                    else:
                        cand_gross += abs_cw
                continue

            if step_round_aware and lot_notional > 0.0:
                tw_eff = csign((steps_target * lot_notional) / ref_cap, tw)
            else:
                tw_eff = tw

            if abs_cw <= 1e-12 or (cw * tw_eff) < 0.0:
                cand[j] = tw_eff
                abs_eff = -tw_eff if tw_eff < 0.0 else tw_eff
                if not isfin(tw_eff) or abs_eff > max_leg:
                    all_valid_leg = False
                else:
                    cand_gross += abs_eff
            else:
                diff = tw_eff - cw
                delta_notional = (-diff if diff < 0.0 else diff) * ref_cap
                abs_eff = -tw_eff if tw_eff < 0.0 else tw_eff
                is_add = abs_eff > abs_cw
                if is_add:
                    min_delta = min_exec_notional
                else:
                    min_delta = max(1e-9, lot_notional * min_notional_buffer)
                if delta_notional >= min_delta:
                    cand[j] = tw_eff
                    if not isfin(tw_eff) or abs_eff > max_leg:
                        all_valid_leg = False
                    else:
                        cand_gross += abs_eff
                else:
                    if not isfin(cw) or abs_cw > max_leg:
                        all_valid_leg = False
                    else:
                        cand_gross += abs_cw

        if all_valid_leg and cand_gross <= max_gross - 1e-13:
            next_held_exec = cand
        else:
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
        emitted_vals = next_held_exec
    else:
        emitted_vals = w

    # 5. Zero-tolerance downward quantization at emission (closes Astra P2 G1_EPS).
    quantized = _quantize_row_down_from_floats(
        symbols,
        emitted_vals,
        max_leg_leverage=max_leg_leverage,
        max_gross_leverage=max_gross_leverage,
        weight_quant=weight_quant,
    )
    if use_exec_profile:
        next_held_exec = [flt(quantized[sym]) for sym in symbols]
    elif use_deadband:
        next_held_db = [flt(quantized[sym]) for sym in symbols]
    return quantized, next_held_db, next_held_exec


__all__ = [
    "apply_execution_profile_step",
    "apply_regime_derisk_step",
    "combine_sleeves_row",
    "compute_risk_budget_allocation_row",
    "evaluate_s2_gate",
]
