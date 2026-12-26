"""Focused parity, wire-state, and leak-safety regression tests for Slice 1B (plugins/sp2/)."""

from __future__ import annotations

import ast
import concurrent.futures
import itertools
import json
import math
import random
import sys
from collections.abc import Mapping, Sequence
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from pathlib import Path
from typing import Any

import pytest

from quant_core.plugins.sp2.allocator import (
    apply_execution_profile_step,
    compute_risk_budget_allocation_row,
)
from quant_core.plugins.sp2.engine import BarFeaturesInput, SP2PortfolioEngine
from quant_core.plugins.sp2.math_primitives import (
    DEC_EPS,
    DEC_MIN_AVAIL,
    EPS,
    QUANT_24,
    dec_buf,
    enc_buf,
    enforce_row_leverage_caps,
    format_feature_decimal_lossless,
    quantize_row_down_zero_tolerance,
    to_exact_decimal,
    win_max,
    win_mean,
    win_median,
    win_min,
    win_std,
    win_sum,
    worst_float64_gross,
)
from quant_core.plugins.sp2.presets import (
    CANONICAL_SATELLITE_CAPS,
    MAJORS_3,
    UNITS_3M_5SLEEVE,
    build_preset_parameters,
)
from quant_core.portfolio_v2 import (
    DEFAULT_MAX_GROSS_LEVERAGE,
    DEFAULT_MAX_LEG_LEVERAGE,
    WEIGHT_QUANT,
    ExecutionProfileSpecV2,
    quantize_portfolio_weights_down,
)
from quant_core.strategy_contracts import (
    StrategyContractError,
    canonical_encode,
    freeze_value,
    require_contract,
    require_symbol,
)
from quant_core.strategy_v2 import DECIMAL_STR_RE, ONE, ZERO, parse_strict_decimal

REPO_ROOT = Path(__file__).resolve().parents[2]
SP2_DIR = REPO_ROOT / "packages/quant_core/src/quant_core/plugins/sp2"


# ---------------------------------------------------------------------------
# Naive Reference Implementations (Pre-Optimization Formulas)
# ---------------------------------------------------------------------------


def _ref_to_exact_decimal(val: Decimal | float | str, field_name: str) -> Decimal:
    if isinstance(val, Decimal):
        require_contract(val.is_finite(), "NON_FINITE_DECIMAL", field_name)
        return val
    if type(val) is bool:
        raise StrategyContractError("BOOLEAN_AS_DECIMAL", field_name)
    if isinstance(val, float):
        require_contract(math.isfinite(val), "NON_FINITE_FLOAT", field_name)
        return ZERO if val == 0.0 else Decimal(repr(val))
    parsed = parse_strict_decimal(val, field_name)
    assert parsed is not None
    return parsed


def _ref_format_feature_decimal_lossless(val: float | Decimal | None) -> str | None:
    if val is None:
        return None
    if type(val) is bool:
        raise StrategyContractError("BOOLEAN_AS_DECIMAL", "feature")
    if isinstance(val, Decimal):
        if not val.is_finite():
            return None
        f = float(val)
    elif type(val) is int:
        f = float(val)
    elif isinstance(val, float):
        f = val
    else:
        raise StrategyContractError("UNSUPPORTED_FEATURE_TYPE", type(val).__name__)
    if not math.isfinite(f):
        return None
    if f == 0.0:
        return "0"
    d = Decimal(repr(f))
    exp = d.as_tuple().exponent
    if isinstance(exp, int) and exp < -24:
        with localcontext() as ctx:
            ctx.prec = 60
            d = d.quantize(QUANT_24, rounding=ROUND_HALF_EVEN)
        if d == ZERO:
            return "0"
    rendered = format(d, "f")
    out = rendered.rstrip("0").rstrip(".") if "." in rendered else rendered
    if out in ("", "-0", "+0"):
        return "0"
    require_contract(
        DECIMAL_STR_RE.fullmatch(out) is not None, "FEATURE_DECIMAL_OUT_OF_GRAMMAR", out
    )
    return out


def _ref_quantize_row_down_zero_tolerance(
    raw_weights: Mapping[str, Decimal | float | str | int],
    *,
    max_leg_leverage: Decimal = DEFAULT_MAX_LEG_LEVERAGE,
    max_gross_leverage: Decimal = DEFAULT_MAX_GROSS_LEVERAGE,
    weight_quant: Decimal = WEIGHT_QUANT,
) -> dict[str, Decimal]:
    dec_inputs: dict[str, Decimal] = {}
    for sym, raw_val in sorted(raw_weights.items()):
        s = require_symbol(sym)
        if isinstance(raw_val, float):
            if not math.isfinite(raw_val) or raw_val == 0.0:
                dec_inputs[s] = ZERO
            else:
                dec_inputs[s] = Decimal(repr(raw_val))
        else:
            parsed = parse_strict_decimal(raw_val, f"weights[{s}]")
            assert parsed is not None
            dec_inputs[s] = parsed

    quantized = quantize_portfolio_weights_down(
        dec_inputs,
        max_leg_leverage=max_leg_leverage,
        max_gross_leverage=max_gross_leverage,
        weight_quant=weight_quant,
    )
    m_gross_f = float(max_gross_leverage)
    m_leg_f = float(max_leg_leverage)
    wq = parse_strict_decimal(weight_quant, "weight_quant", positive=True)
    assert wq is not None
    for s, w in list(quantized.items()):
        while abs(float(w)) > m_leg_f and w != ZERO:
            w = ZERO if abs(w) <= wq else (w - wq if w > ZERO else w + wq)
        quantized[s] = w
    while worst_float64_gross([abs(float(v)) for v in quantized.values()], m_gross_f) > m_gross_f:
        largest = max(quantized, key=lambda k: (abs(quantized[k]), k))
        cur = quantized[largest]
        if cur == ZERO:
            break
        quantized[largest] = ZERO if abs(cur) <= wq else (cur - wq if cur > ZERO else cur + wq)
    return quantized


def _ref_compute_risk_budget_allocation_row(
    units: Sequence[str],
    sleeve_weights_by_unit: Sequence[Sequence[float]],
    sleeve_vols: Sequence[float],
    risk_budgets: Mapping[str, Decimal | float],
    *,
    gross_scale: Decimal | float,
    enforce_caps: bool = True,
    satellite_caps: Mapping[str, Decimal | float] | None = None,
) -> tuple[list[float], list[float]]:
    n_u = len(units)
    if n_u == 0:
        return [], []
    n_sym = len(sleeve_weights_by_unit[0])
    caps_map = CANONICAL_SATELLITE_CAPS if satellite_caps is None else satellite_caps
    with localcontext() as ctx:
        ctx.prec = 50
        gs_d = _ref_to_exact_decimal(gross_scale, "gross_scale")
        raw_alloc: list[Decimal] = []
        for k, uid in enumerate(units):
            b_d = _ref_to_exact_decimal(risk_budgets[uid], f"risk_budgets[{uid}]")
            v_f = float(sleeve_vols[k])
            v_d = (
                _ref_to_exact_decimal(v_f, f"sleeve_vols[{k}]")
                if math.isfinite(v_f) and v_f > 0.0
                else DEC_EPS
            )
            raw_alloc.append(b_d / max(v_d, DEC_EPS))
        alloc_sum = max(sum(raw_alloc, ZERO), DEC_EPS)
        shares = [a / alloc_sum for a in raw_alloc]
        if enforce_caps:
            max_shares = [ONE] * n_u
            has_cap = False
            denom_gs = max(gs_d, ONE)
            for k, uid in enumerate(units):
                raw_cap = caps_map.get(uid)
                if raw_cap is not None:
                    has_cap = True
                    cap_d = _ref_to_exact_decimal(raw_cap, f"satellite_caps[{uid}]")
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


def _ref_apply_execution_profile_step(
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
    n_sym = len(symbols)
    w = [float(v) if math.isfinite(float(v)) else 0.0 for v in raw_row]
    if btc_policy == "exclude":
        for j, sym in enumerate(symbols):
            if sym == "BTCUSDT":
                w[j] = 0.0
    max_leg = float(max_leg_leverage)
    max_gross = float(max_gross_leverage)
    w = [max(-max_leg, min(max_leg, v)) for v in w]
    gross = sum(abs(v) for v in w)
    if gross > max_gross:
        scale = max_gross / max(gross, EPS)
        w = [v * scale for v in w]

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
            cand_db, next_held_db, max_leg=max_leg, max_gross=max_gross
        )
        w = list(next_held_db)

    next_held_exec = [float(v) for v in held_exec]
    use_exec = (
        ref_cap is not None
        and ref_cap > 0.0
        and (min_notional_aware or step_round_aware)
        and step_by_j is not None
        and minn_by_j is not None
    )
    if use_exec:
        assert ref_cap is not None and step_by_j is not None and minn_by_j is not None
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
                or (
                    steps_target >= 1
                    and steps_target * lot_notional >= min_n * min_notional_buffer
                )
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

    quantized = _ref_quantize_row_down_zero_tolerance(
        emitted_raw,
        max_leg_leverage=max_leg_leverage,
        max_gross_leverage=max_gross_leverage,
        weight_quant=weight_quant,
    )
    if use_exec:
        next_held_exec = [float(quantized[sym]) for sym in symbols]
    elif deadband_abs > 0.0 or deadband_rel > 0.0:
        next_held_db = [float(quantized[sym]) for sym in symbols]
    return quantized, next_held_db, next_held_exec


# ---------------------------------------------------------------------------
# 1. Pure-Stdlib Core Invariant
# ---------------------------------------------------------------------------


def test_sp2_subpackage_is_pure_stdlib_only() -> None:
    stdlib = set(sys.stdlib_module_names)
    for py_path in sorted(SP2_DIR.glob("*.py")):
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top in stdlib or top == "quant_core", (
                        f"{py_path.name} imports non-stdlib module {alias.name!r}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                top = node.module.split(".")[0]
                assert top in stdlib or top == "quant_core", (
                    f"{py_path.name} imports non-stdlib module {node.module!r}"
                )


# ---------------------------------------------------------------------------
# 2. Math Primitives Bit-Exact Parity
# ---------------------------------------------------------------------------


def test_to_exact_decimal_and_lossless_format_parity() -> None:
    valid_vals: list[Any] = [
        0,
        1,
        -42,
        0.0,
        -0.0,
        0.2,
        0.29,
        1.05,
        1.35,
        -0.123456789,
        1e-5,
        1e-12,
        1e-24,
        1e-30,
        1e15,
        1e16,
        Decimal("0"),
        Decimal("-0"),
        Decimal("0.000001"),
        Decimal("123.4567890123456789012345"),
        "0",
        "0.25",
        "-1.85",
    ]
    for v in valid_vals:
        got = to_exact_decimal(v, "f")
        ref = _ref_to_exact_decimal(v, "f")
        assert got == ref and got.as_tuple() == ref.as_tuple()

    for bad in (
        True,
        False,
        math.nan,
        math.inf,
        -math.inf,
        Decimal("NaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
        "NaN",
        "Infinity",
        "",
        None,
    ):
        with pytest.raises(StrategyContractError):
            to_exact_decimal(bad, "f")  # type: ignore[arg-type]

    fmt_vals: list[Any] = [
        None,
        0,
        100,
        -100,
        0.0,
        -0.0,
        100.0,
        -100.0,
        0.0001,
        9.999999999999999e-05,
        1.23456789e-08,
        1e-24,
        5e-25,
        1e-30,
        27000.5,
        1e15,
        1e16,
        math.nan,
        math.inf,
        -math.inf,
        Decimal("0"),
        Decimal("0.000123"),
        Decimal("NaN"),
        Decimal("Inf"),
    ]
    for v in fmt_vals:
        assert format_feature_decimal_lossless(v) == _ref_format_feature_decimal_lossless(v)
    with pytest.raises(StrategyContractError, match="BOOLEAN_AS_DECIMAL"):
        format_feature_decimal_lossless(True)  # type: ignore[arg-type]


def test_win_operators_parity_with_nans_infs_and_zeros() -> None:
    rng = random.Random(7)
    cases = [
        [0.0] * 1440,
        [1.0] * 20,
        [rng.uniform(-0.05, 0.05) for _ in range(200)],
        [math.nan, 1.0, 2.0, math.nan, 3.0, 4.0, 5.0],
        [math.inf, -math.inf, 1.0, 2.0, 3.0, 4.0],
        [math.nan] * 10,
    ]
    for buf in cases:
        for w, min_p in ((12, 12), (24, 12), (168, 48), (1440, 168)):
            seg = buf[-w:] if len(buf) > w else buf
            fin = [v for v in seg if math.isfinite(v)]
            n = len(fin)
            ref_sum = math.fsum(fin) if n >= min_p else math.nan
            ref_mean = (math.fsum(fin) / n) if n >= min_p else math.nan
            ref_min = min(fin) if n >= min_p else math.nan
            ref_max = max(fin) if n >= min_p else math.nan
            if n >= min_p:
                sf = sorted(fin)
                mid = n // 2
                ref_med = sf[mid] if (n % 2 == 1) else 0.5 * (sf[mid - 1] + sf[mid])
            else:
                ref_med = math.nan
            if n >= min_p and n >= 2:
                m = math.fsum(fin) / n
                ref_std = math.sqrt(max(0.0, math.fsum([(x - m) * (x - m) for x in fin]) / (n - 1)))
            else:
                ref_std = math.nan

            for got, ref in (
                (win_sum(buf, w, min_p), ref_sum),
                (win_mean(buf, w, min_p), ref_mean),
                (win_min(buf, w, min_p), ref_min),
                (win_max(buf, w, min_p), ref_max),
                (win_median(buf, w, min_p), ref_med),
                (win_std(buf, w, min_p), ref_std),
            ):
                if math.isnan(ref):
                    assert math.isnan(got)
                else:
                    assert got == ref


def test_quantize_row_down_zero_tolerance_bit_exact_parity() -> None:
    rng = random.Random(101)
    edge_cases: list[dict[str, Any]] = [
        {"BTCUSDT": 0.0, "ETHUSDT": -0.0, "SOLUSDT": 0.0},
        {"BTCUSDT": 0.832891, "ETHUSDT": 0.930807, "SOLUSDT": 0.086302},
        {"BTCUSDT": 0.95, "ETHUSDT": 0.90, "SOLUSDT": 0.0},
        {"BTCUSDT": 0.9500009, "ETHUSDT": -0.9500009, "SOLUSDT": 0.5},
        {"BTCUSDT": -0.99, "ETHUSDT": 0.99, "SOLUSDT": -0.50},
        {"BTCUSDT": 1e-7, "ETHUSDT": -1e-7, "SOLUSDT": 0.29},
        {"BTCUSDT": math.nan, "ETHUSDT": math.inf, "SOLUSDT": -0.50},
        {"SOLUSDT": Decimal("0.123456789012345678901234567890123456789012345"), "BTCUSDT": "0.4", "ETHUSDT": 0},
        {"LINKUSDT": 0.5, "HYPEUSDT": -0.5, "AVAXUSDT": 0.3333339},
    ]
    for _ in range(400):
        edge_cases.append(
            {
                "BTCUSDT": rng.uniform(-1.1, 1.1) if rng.random() < 0.85 else 0.0,
                "ETHUSDT": rng.uniform(-1.1, 1.1) if rng.random() < 0.85 else 0.0,
                "SOLUSDT": rng.uniform(-1.1, 1.1) if rng.random() < 0.85 else 0.0,
            }
        )

    param_combos = [
        (DEFAULT_MAX_LEG_LEVERAGE, DEFAULT_MAX_GROSS_LEVERAGE, WEIGHT_QUANT),
        (Decimal("0.95"), Decimal("1.85"), Decimal("0.000005")),
        (Decimal("0.50"), Decimal("0.9999995"), Decimal("0.000001")),
    ]
    for m_leg, m_gross, wq in param_combos:
        for raw in edge_cases:
            got = quantize_row_down_zero_tolerance(
                raw,
                max_leg_leverage=m_leg,
                max_gross_leverage=m_gross,
                weight_quant=wq,
            )
            ref = _ref_quantize_row_down_zero_tolerance(
                raw,
                max_leg_leverage=m_leg,
                max_gross_leverage=m_gross,
                weight_quant=wq,
            )
            assert list(got.keys()) == list(ref.keys())
            for k in ref:
                assert got[k] == ref[k] and got[k].as_tuple() == ref[k].as_tuple()
            # Zero-tolerance float64 check across all permutations.
            vals = [abs(float(v)) for v in got.values()]
            for perm in itertools.permutations(vals):
                acc = 0.0
                for x in perm:
                    acc += x
                assert acc <= float(m_gross)


# ---------------------------------------------------------------------------
# 3. Allocator Bit-Exact Parity & Thread Safety
# ---------------------------------------------------------------------------


def test_compute_risk_budget_allocation_row_bit_exact_parity() -> None:
    rng = random.Random(202)
    units = list(UNITS_3M_5SLEEVE)
    rb_variants: list[dict[str, Decimal | float]] = [
        {u: 0.20 for u in units},
        {
            units[0]: Decimal("0.32"),
            units[1]: Decimal("0.23"),
            units[2]: Decimal("0.15"),
            units[3]: Decimal("0.15"),
            units[4]: Decimal("0.15"),
        },
        {units[0]: 0.0, units[1]: 0.5, units[2]: 0.2, units[3]: 0.2, units[4]: 0.1},
    ]
    custom_caps = {units[2]: 0.18, units[3]: 0.15, units[4]: 0.15}

    # Include repeated vols (hits single-slot shares cache), NaN/zero vols, and varied gross scales.
    for rb in rb_variants:
        for gs in (1.05, 1.35, Decimal("0.80")):
            for enforce_caps in (True, False):
                for sat_caps in (None, custom_caps):
                    vol_seq = [
                        [0.002] * 5,
                        [0.002] * 5,  # intentional repeat
                        [0.0005, 0.008, 0.0005, 0.0005, 0.0005],  # triggers multi-round caps
                        [math.nan, 0.0, -0.001, 1e-15, 0.003],
                    ] + [[rng.uniform(0.0005, 0.01) for _ in range(5)] for _ in range(15)]
                    for vols in vol_seq:
                        sw = [
                            [rng.uniform(-0.6, 0.6) if rng.random() < 0.55 else 0.0 for _ in range(3)]
                            for _ in range(5)
                        ]
                        got_raw, got_sh = compute_risk_budget_allocation_row(
                            units,
                            sw,
                            vols,
                            rb,
                            gross_scale=gs,
                            enforce_caps=enforce_caps,
                            satellite_caps=sat_caps,
                        )
                        ref_raw, ref_sh = _ref_compute_risk_budget_allocation_row(
                            units,
                            sw,
                            vols,
                            rb,
                            gross_scale=gs,
                            enforce_caps=enforce_caps,
                            satellite_caps=sat_caps,
                        )
                        assert got_raw == ref_raw
                        assert got_sh == ref_sh


def test_compute_risk_budget_allocation_row_thread_safety() -> None:
    units = list(UNITS_3M_5SLEEVE)
    rb_a = {u: 0.20 for u in units}
    rb_b = {units[0]: 0.32, units[1]: 0.23, units[2]: 0.15, units[3]: 0.15, units[4]: 0.15}
    vols_a = [0.002, 0.003, 0.001, 0.004, 0.0025]
    vols_b = [0.005, 0.001, 0.002, 0.0008, 0.003]
    sw = [[0.2, -0.1, 0.3], [-0.1, 0.2, 0.0], [0.0, -0.3, 0.2], [0.0, 0.1, -0.2], [0.15, 0.0, 0.1]]
    exp_a = _ref_compute_risk_budget_allocation_row(units, sw, vols_a, rb_a, gross_scale=1.05)
    exp_b = _ref_compute_risk_budget_allocation_row(units, sw, vols_b, rb_b, gross_scale=1.35)

    def _worker(tag: int) -> None:
        for _ in range(300):
            if tag % 2 == 0:
                assert compute_risk_budget_allocation_row(units, sw, vols_a, rb_a, gross_scale=1.05) == exp_a
            else:
                assert compute_risk_budget_allocation_row(units, sw, vols_b, rb_b, gross_scale=1.35) == exp_b

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(_worker, i) for i in range(4)]
        for fut in futs:
            fut.result()


def test_apply_execution_profile_step_bit_exact_parity() -> None:
    rng = random.Random(303)
    step_by_j = [0.001, 0.001, 0.01]
    minn_by_j = [100.0, 20.0, 5.0]
    configs = [
        {"btc_policy": "allow", "ref_cap": 5000.0, "deadband_abs": 0.01, "deadband_rel": 0.12},
        {"btc_policy": "exclude", "ref_cap": 500.0, "deadband_abs": 0.01, "deadband_rel": 0.12},
        {"btc_policy": "allow", "ref_cap": None, "deadband_abs": 0.01, "deadband_rel": 0.12},
        {"btc_policy": "allow", "ref_cap": 1000.0, "deadband_abs": 0.0, "deadband_rel": 0.0},
    ]

    for cfg in configs:
        got_db = [0.0, 0.0, 0.0]
        got_ex = [0.0, 0.0, 0.0]
        ref_db = [0.0, 0.0, 0.0]
        ref_ex = [0.0, 0.0, 0.0]
        for t in range(300):
            if t < 15 or t % 23 == 0:
                raw_row = [0.0, 0.0, 0.0]
            elif t % 17 == 0:
                # Boundary cap stress (forces enforce_row_leverage_caps)
                raw_row = [0.95, 0.94, 0.35]
            elif t % 19 == 0:
                raw_row = [1e-13, -1e-13, math.nan]
            else:
                raw_row = [rng.uniform(-0.8, 0.8) for _ in range(3)]
            close_row = [
                30_000.0 + rng.uniform(-500.0, 500.0),
                2_000.0 + rng.uniform(-50.0, 50.0),
                math.nan if t % 29 == 0 else 100.0 + rng.uniform(-10.0, 10.0),
            ]
            got_q, got_db, got_ex = apply_execution_profile_step(
                MAJORS_3,
                raw_row,
                close_row,
                got_db,
                got_ex,
                btc_policy=cfg["btc_policy"],
                deadband_abs=cfg["deadband_abs"],
                deadband_rel=cfg["deadband_rel"],
                ref_cap=cfg["ref_cap"],
                step_by_j=step_by_j,
                minn_by_j=minn_by_j,
            )
            ref_q, ref_db, ref_ex = _ref_apply_execution_profile_step(
                MAJORS_3,
                raw_row,
                close_row,
                ref_db,
                ref_ex,
                btc_policy=cfg["btc_policy"],
                deadband_abs=cfg["deadband_abs"],
                deadband_rel=cfg["deadband_rel"],
                ref_cap=cfg["ref_cap"],
                step_by_j=step_by_j,
                minn_by_j=minn_by_j,
            )
            assert list(got_q.keys()) == list(ref_q.keys())
            for s in MAJORS_3:
                assert got_q[s] == ref_q[s] and got_q[s].as_tuple() == ref_q[s].as_tuple()
            assert got_db == ref_db
            assert got_ex == ref_ex


# ---------------------------------------------------------------------------
# 4. SP2PortfolioEngine Cached Stepping vs Cold JSON Checkpoint Parity
# ---------------------------------------------------------------------------


def _synth_bar_stream(n_bars: int, seed: int = 404) -> list[tuple[int, dict[str, BarFeaturesInput]]]:
    rng = random.Random(seed)
    base_ms = 1_700_000_000_000
    px = {"BTCUSDT": 30_000.0, "ETHUSDT": 2_000.0, "SOLUSDT": 80.0}
    out: list[tuple[int, dict[str, BarFeaturesInput]]] = []
    for k in range(n_bars):
        t_ms = base_ms + (k + 1) * 3_600_000
        bars: dict[str, BarFeaturesInput] = {}
        for s in MAJORS_3:
            # Periodic non-tradable bar to exercise NaN handling inside cached buffers.
            if k in (50, 200, 1450) and s == "SOLUSDT":
                bars[s] = BarFeaturesInput(
                    open_ms=t_ms - 3_600_000,
                    end_ms=t_ms,
                    tradable=False,
                    open=math.nan,
                    high=math.nan,
                    low=math.nan,
                    close=math.nan,
                    quote_volume=math.nan,
                    taker_buy_vol=math.nan,
                    taker_sell_vol=math.nan,
                    rv_5m=math.nan,
                    up_rv_5m=math.nan,
                    dn_rv_5m=math.nan,
                    gk_5m=math.nan,
                    prem_mean=math.nan,
                )
                continue
            drift = 0.008 if (180 <= k < 240 or 1460 <= k < 1510) else rng.gauss(0.0, 0.01)
            o_p = px[s]
            c_p = max(1.0, o_p * math.exp(drift))
            h_p = max(o_p, c_p) * (1.0 + abs(rng.gauss(0.0, 0.004)))
            l_p = min(o_p, c_p) * (1.0 - abs(rng.gauss(0.0, 0.004)))
            px[s] = c_p
            rv = 1e-5 if (k % 80 < 50) else 2.5e-4
            tb = 1.2e5 if drift >= 0.0 else 7.0e4
            ts = 7.0e4 if drift >= 0.0 else 1.2e5
            bars[s] = BarFeaturesInput(
                open_ms=t_ms - 3_600_000,
                end_ms=t_ms,
                tradable=True,
                open=o_p,
                high=h_p,
                low=l_p,
                close=c_p,
                quote_volume=25_000_000.0,
                taker_buy_vol=tb,
                taker_sell_vol=ts,
                rv_5m=rv,
                up_rv_5m=rv * (0.7 if drift >= 0.0 else 0.2),
                dn_rv_5m=rv * (0.3 if drift >= 0.0 else 0.8),
                gk_5m=rv * 1.1,
                prem_mean=0.0001,
            )
        out.append((t_ms, bars))
    return out


@pytest.mark.parametrize("architecture", ["risk_budget", "regime_derisk"])
def test_engine_cached_sequential_vs_cold_json_checkpoint_byte_identical(
    architecture: str,
) -> None:
    params = build_preset_parameters("SP2_DEFENSIVE_RB5_R1B_3M", reference_capital_usdt="5000")
    params["architecture"] = architecture
    prof = ExecutionProfileSpecV2()

    stream = _synth_bar_stream(1520, seed=505 if architecture == "risk_budget" else 606)
    cached_eng = SP2PortfolioEngine(symbols=MAJORS_3, parameters=params, execution_profile=prof)
    st_cached = cached_eng.fresh_state_dict()
    frozen_payload = freeze_value(cached_eng.serialize_state(st_cached))

    # Fast-forward through bar 1460 while verifying bounded cache size and arbitrary cold resumes.
    checkpoint_bars = {0, 25, 168, 210, 725, 1445, 1490, 1519}
    snapshots: dict[int, tuple[str, dict[str, Decimal]]] = {}

    for idx, (t_ms, bars) in enumerate(stream):
        st = cached_eng.deserialize_state(frozen_payload)
        w_cached, _ = cached_eng.step_bar(st, t_ms, bars)
        raw_ser = cached_eng.serialize_state(st)
        # Cache must remain strictly bounded (no leak over long soaks).
        assert len(cached_eng._buf_cache) <= 4
        frozen_payload = freeze_value(raw_ser)
        if idx in checkpoint_bars:
            snapshots[idx] = (canonical_encode(raw_ser), dict(w_cached))

    # Cold JSON checkpoint resumption at every sampled bar must produce byte-identical wire state
    # and bit-exact weights for the next 5 bars.
    for resume_idx in (25, 210, 725, 1445, 1490):
        wire_json, _ = snapshots[resume_idx]
        cold_eng = SP2PortfolioEngine(symbols=MAJORS_3, parameters=params, execution_profile=prof)
        cold_payload: Any = json.loads(wire_json)

        # Also replay from cached engine's matching snapshot to compare bar-by-bar.
        replay_eng = SP2PortfolioEngine(symbols=MAJORS_3, parameters=params, execution_profile=prof)
        replay_payload: Any = freeze_value(json.loads(wire_json))

        for step_k in range(resume_idx + 1, min(resume_idx + 6, len(stream))):
            t_ms, bars = stream[step_k]
            # Cold path: fresh engine each bar (0 cache hits, pure JSON round-trip).
            fresh_eng = SP2PortfolioEngine(
                symbols=MAJORS_3, parameters=params, execution_profile=prof
            )
            st_cold = fresh_eng.deserialize_state(cold_payload)
            w_cold, _ = fresh_eng.step_bar(st_cold, t_ms, bars)
            cold_raw = fresh_eng.serialize_state(st_cold)
            cold_wire = canonical_encode(cold_raw)
            cold_payload = json.loads(cold_wire)

            # Cached sequential path on replay_eng (warms on first bar, hits cache thereafter).
            st_rep = replay_eng.deserialize_state(replay_payload)
            w_rep, _ = replay_eng.step_bar(st_rep, t_ms, bars)
            rep_raw = replay_eng.serialize_state(st_rep)
            rep_wire = canonical_encode(rep_raw)
            replay_payload = freeze_value(rep_raw)

            assert w_rep == w_cold
            for s in MAJORS_3:
                assert w_rep[s].as_tuple() == w_cold[s].as_tuple()
            assert rep_wire == cold_wire

            # Also test cold_eng advancing sequentially from cold JSON.
            st_c2 = cold_eng.deserialize_state(json.loads(cold_wire) if step_k == resume_idx + 1 else cold_payload)
            assert st_c2["bar_count"] == st_cold["bar_count"]


def test_engine_cache_safety_under_external_mutation_and_invalid_payloads() -> None:
    params = build_preset_parameters("SP2_DEFENSIVE_RB5_R1B_3M", reference_capital_usdt="5000")
    eng = SP2PortfolioEngine(
        symbols=MAJORS_3, parameters=params, execution_profile=ExecutionProfileSpecV2()
    )
    stream = _synth_bar_stream(20, seed=707)
    st = eng.fresh_state_dict()
    raw_ser = eng.serialize_state(st)
    for t_ms, bars in stream:
        st = eng.deserialize_state(freeze_value(raw_ser))
        eng.step_bar(st, t_ms, bars)
        raw_ser = eng.serialize_state(st)

    # 1. External mutation of a single element in a payload with the SAME (bar_count, last_end_ms)
    # must NOT suffer a false cache hit.
    mutated = json.loads(canonical_encode(raw_ser))
    mutated["sym"]["BTCUSDT"]["log_c"][5] = "99.123456"
    st_mut = eng.deserialize_state(freeze_value(mutated))
    assert st_mut["sym"]["BTCUSDT"]["log_c"][5] == 99.123456

    # 2. Invalid encoded values with SAME (bar_count, last_end_ms) must still fail closed.
    bad_nan = json.loads(canonical_encode(raw_ser))
    bad_nan["sym"]["BTCUSDT"]["log_c"][5] = "NaN"
    with pytest.raises(StrategyContractError, match="NON_FINITE_ENCODED_NUMBER"):
        eng.deserialize_state(freeze_value(bad_nan))

    bad_bool = json.loads(canonical_encode(raw_ser))
    bad_bool["bar_count"] = True
    with pytest.raises(StrategyContractError, match="INVALID_INTEGER"):
        eng.deserialize_state(freeze_value(bad_bool))

    # 3. Direct external mutation of internal st buffer before serialize_state must emit
    # byte-identical output to uncached enc_buf (no stale encoded strings).
    st_direct = eng.deserialize_state(freeze_value(raw_ser))
    st_direct["sym"]["ETHUSDT"]["close"][3] = 12345.6789
    st_direct["sym"]["ETHUSDT"]["close"][4] = math.inf
    ser_direct = eng.serialize_state(st_direct)
    assert ser_direct["sym"]["ETHUSDT"]["close"] == enc_buf(st_direct["sym"]["ETHUSDT"]["close"])
    # Restoring the serialized state must decode None -> math.nan (never stale math.inf).
    st_restored = eng.deserialize_state(freeze_value(ser_direct))
    assert st_restored["sym"]["ETHUSDT"]["close"][3] == 12345.6789
    assert math.isnan(st_restored["sym"]["ETHUSDT"]["close"][4])
    assert dec_buf(ser_direct["sym"]["ETHUSDT"]["close"])[3] == 12345.6789
