"""Single-source pure-stdlib 5-sleeve + S2 + post-netting portfolio engine (ABI-V4).

100% pure Python stdlib + quant_core internal imports ONLY:
- Zero third-party imports (no numpy, pandas, pyarrow).
- Zero quant_research imports.
- Zero filesystem, network, or wall-clock I/O.
- Canonical parameter definitions shared by both Research (spack2_portfolio.py) and
  Runtime (SP2PortfolioPlugin / exported standalone artifacts) to eliminate drift.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from types import MappingProxyType
from typing import Any

from ..portfolio_v2 import (
    DEFAULT_MAX_GROSS_LEVERAGE,
    DEFAULT_MAX_LEG_LEVERAGE,
    DEFAULT_S2_MAX_STALENESS_MS,
    REQUIRED_S2_SERIES_WAVE0,
    WEIGHT_QUANT,
    CatastropheStopSpecV2,
    ExecutionProfileSpecV2,
    S2SnapshotV2,
    quantize_portfolio_weights_down,
)
from ..strategy_contracts import (
    HOUR_MS,
    StrategyContractError,
    freeze_value,
    require_contract,
    require_exact_int,
    require_symbol,
)
from ..strategy_v2 import DECIMAL_STR_RE, ONE, ZERO, format_canonical_decimal, parse_strict_decimal

EPS: float = 1e-12
_DEC_EPS: Decimal = Decimal("1e-12")
_DEC_MIN_AVAIL: Decimal = Decimal("1e-6")
_QUANT_24: Decimal = Decimal("0.000000000000000000000001")
_SQRT_24: float = math.sqrt(24.0)
_GK_HL: float = 0.5
_GK_CO: float = 2.0 * math.log(2.0) - 1.0
_FIVE_MIN_MS: int = 300_000

MAJORS_3: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
ETH_SOL: tuple[str, ...] = ("ETHUSDT", "SOLUSDT")
TA2_3M_UNIT_ID: str = "SP1_B3_R2N201_3M_H42"
TA2_ES_UNIT_ID: str = "SP1_B3_R2N201_ES_REG"

# Immutable frozen 5-unit ES pool (preserved untouched for ES comparators).
FROZEN_UNIT_SPECS_V4: Mapping[str, Mapping[str, Any]] = freeze_value(
    {
        "PK_B1_SYSA1_N301": {
            "bucket": "B1",
            "strategy": "SWARM_R1_SYS_A1_N3_01",
            "symbols": MAJORS_3,
            "uses_exogenous": True,
            "cap": None,
            "params": {
                "macro_lookback_days": 21,
                "riskoff_long_scale": Decimal("0.25"),
                "use_etf": True,
                "qqq_only": False,
                "neutral": False,
                "constant_long_scale": None,
            },
        },
        "PK_B1_S2503_VETO": {
            "bucket": "B1",
            "strategy": "S25-03",
            "symbols": MAJORS_3,
            "uses_exogenous": True,
            "cap": None,
            "params": {
                "n1_05_mode": "VETO",
                "prem_floor_bps": Decimal("-5"),
                "short_exit_ratio": Decimal("0.65"),
                "macro_lookback_days": 21,
                "riskoff_long_scale": Decimal("0.25"),
                "use_etf": True,
                "qqq_only": False,
                "constant_long_scale": None,
            },
        },
        "SP1_B2_R2N101_MFE": {
            "bucket": "B2",
            "strategy": "SPACK1-B2-R2N101-MFE",
            "symbols": ETH_SOL,
            "uses_exogenous": False,
            "cap": Decimal("0.30"),
            "params": {
                "rsj_min": Decimal("0.25"),
                "dn_rat_min": Decimal("0.75"),
                "hold_hours": 72,
                "trail_vol_mult": Decimal("2.2"),
                "mfe_arm_vol": Decimal("1.5"),
                "lock_trail_vol": Decimal("0.9"),
                "exit_mode": "mfe_ratchet",
                "flow_mode": "none",
                "use_prem_veto": True,
                "prem_floor_bps": Decimal("-5"),
                "max_leg_lev": Decimal("0.50"),
            },
        },
        "SP1_B3_R2N202_ES_LIQ": {
            "bucket": "B3a",
            "strategy": "SPACK1-B3-N202-LIQ",
            "symbols": ETH_SOL,
            "uses_exogenous": False,
            "cap": Decimal("0.25"),
            "params": {
                "amihud_rel_max": Decimal("0.70"),
                "qflow_shock_min": Decimal("0.85"),
                "hold_hours": 48,
                "use_liq_floor": True,
                "liq_168_min": Decimal("10000000"),
                "liq_24_min": Decimal("8000000"),
                "liq_1h_min": Decimal("5000000"),
                "use_prem_veto": False,
                "prem_floor_bps": Decimal("-5"),
                "max_leg_lev": Decimal("0.45"),
                "min_leg_lev": Decimal("0.25"),
                "symbols_subset": ETH_SOL,
            },
        },
        TA2_ES_UNIT_ID: {
            "bucket": "B3b",
            "strategy": "SPACK1-B3-N201-REG",
            "symbols": ETH_SOL,
            "uses_exogenous": False,
            "cap": Decimal("0.30"),
            "params": {
                "rv_rel_min": Decimal("1.40"),
                "rv_burst_max": Decimal("3.50"),
                "p_imb_min": Decimal("0.035"),
                "hold_hours": 42,
                "require_trending_regime": True,
                "use_liq_floor": True,
                "liq_168_min": Decimal("10000000"),
                "liq_24_min": Decimal("8000000"),
                "liq_1h_min": Decimal("5000000"),
                "use_prem_veto": False,
                "max_leg_lev": Decimal("0.45"),
                "min_leg_lev": Decimal("0.25"),
                "symbols_subset": ETH_SOL,
            },
        },
    }
)

# First-class declarative 3M unit (replaces Global V1 _swap_n201_to_3m monkey-patch).
TA2_3M_UNIT_SPEC_V4: Mapping[str, Any] = freeze_value(
    {
        "bucket": "B3b",
        "strategy": "SPACK1-B3-N201-REG",
        "symbols": MAJORS_3,
        "uses_exogenous": False,
        "cap": Decimal("0.30"),
        "params": {
            "rv_rel_min": Decimal("1.40"),
            "rv_burst_max": Decimal("3.50"),
            "p_imb_min": Decimal("0.035"),
            "hold_hours": 42,
            "require_trending_regime": True,
            "use_liq_floor": True,
            "liq_168_min": Decimal("10000000"),
            "liq_24_min": Decimal("8000000"),
            "liq_1h_min": Decimal("5000000"),
            "use_prem_veto": False,
            "prem_floor_bps": Decimal("-5"),
            "max_leg_lev": Decimal("0.45"),
            "min_leg_lev": Decimal("0.25"),
            "flow_rev_thresh": None,
            "mfe_arm_vol": None,
            "lock_trail_vol": None,
            "symbols_subset": MAJORS_3,
        },
    }
)

CANONICAL_UNIT_SPECS: Mapping[str, Mapping[str, Any]] = MappingProxyType(
    {**dict(FROZEN_UNIT_SPECS_V4), TA2_3M_UNIT_ID: TA2_3M_UNIT_SPEC_V4}
)

CANONICAL_SATELLITE_CAPS: Mapping[str, Decimal] = MappingProxyType(
    {
        uid: spec["cap"]
        for uid, spec in CANONICAL_UNIT_SPECS.items()
        if spec["cap"] is not None
    }
)

DEFAULT_FILTER_SPECS: Mapping[str, Mapping[str, Decimal]] = MappingProxyType(
    {
        "BTCUSDT": MappingProxyType(
            {"step_size": Decimal("0.001"), "min_notional": Decimal("100")}
        ),
        "ETHUSDT": MappingProxyType(
            {"step_size": Decimal("0.001"), "min_notional": Decimal("20")}
        ),
        "SOLUSDT": MappingProxyType(
            {"step_size": Decimal("0.01"), "min_notional": Decimal("5")}
        ),
    }
)

# Calibrated emergency Algo-SL: 0 triggers across 2022-01-01..2026-04-01 DEV replay (F1 reconciled).
DEFAULT_CATASTROPHE_STOP_V4 = CatastropheStopSpecV2(
    floor_pct=Decimal("0.35"),
    atr_24h_mult=Decimal("5"),
    max_distance_pct=Decimal("0.35"),
    liquidation_safety_fraction=Decimal("0.70"),
)

UNITS_3M_5SLEEVE: tuple[str, ...] = (
    "PK_B1_SYSA1_N301",
    "PK_B1_S2503_VETO",
    "SP1_B2_R2N101_MFE",
    "SP1_B3_R2N202_ES_LIQ",
    TA2_3M_UNIT_ID,
)

# ONLY Wave-0 approved finalists may be exported; Alpha stays strictly on HOLD.
HOLD_PORTFOLIO_IDS: frozenset[str] = frozenset({"SP2_ALPHA_SC4", "SP2_ALPHA_SC4_R1B_3M"})

EXPORTABLE_PORTFOLIO_PRESETS: Mapping[str, Mapping[str, Any]] = freeze_value(
    {
        "SP2_DEFENSIVE_RB5_R1B_3M": {
            "strategy_id": "SP2_DEFENSIVE_RB5_R1B_3M",
            "role": "Defensive 3M 5-Sleeve Risk-Budget",
            "architecture": "risk_budget",
            "base_architecture": "risk_budget",
            "units": UNITS_3M_5SLEEVE,
            "allocations": None,
            "risk_budgets": {
                "PK_B1_SYSA1_N301": Decimal("0.20"),
                "PK_B1_S2503_VETO": Decimal("0.20"),
                "SP1_B2_R2N101_MFE": Decimal("0.20"),
                "SP1_B3_R2N202_ES_LIQ": Decimal("0.20"),
                TA2_3M_UNIT_ID: Decimal("0.20"),
            },
            "gross_scale": Decimal("1.05"),
            "vol_lookback_hours": 1440,
            "vol_min_periods": 168,
            "vol_floor": Decimal("0.0005"),
            "vol_default": Decimal("0.002"),
            "derisk_vol_ratio": Decimal("1.80"),
            "derisk_scale": Decimal("0.65"),
            "derisk_short_hours": 168,
            "derisk_long_hours": 1440,
            "derisk_hysteresis": Decimal("0.15"),
            "enforce_satellite_caps": True,
            "default_profile_id": "def_3m_v4",
            "default_min_notional_buffer": Decimal("1.12"),
        },
        "SP2_BALANCED_RB5_R1B_3M": {
            "strategy_id": "SP2_BALANCED_RB5_R1B_3M",
            "role": "Balanced 3M 5-Sleeve Risk-Budget",
            "architecture": "risk_budget",
            "base_architecture": "risk_budget",
            "units": UNITS_3M_5SLEEVE,
            "allocations": None,
            "risk_budgets": {
                "PK_B1_SYSA1_N301": Decimal("0.32"),
                "PK_B1_S2503_VETO": Decimal("0.23"),
                "SP1_B2_R2N101_MFE": Decimal("0.15"),
                "SP1_B3_R2N202_ES_LIQ": Decimal("0.15"),
                TA2_3M_UNIT_ID: Decimal("0.15"),
            },
            "gross_scale": Decimal("1.35"),
            "vol_lookback_hours": 1440,
            "vol_min_periods": 168,
            "vol_floor": Decimal("0.0005"),
            "vol_default": Decimal("0.002"),
            "derisk_vol_ratio": Decimal("1.80"),
            "derisk_scale": Decimal("0.65"),
            "derisk_short_hours": 168,
            "derisk_long_hours": 1440,
            "derisk_hysteresis": Decimal("0.15"),
            "enforce_satellite_caps": True,
            "default_profile_id": "bal_3m_v4",
            "default_min_notional_buffer": Decimal("1.12"),
        },
    }
)


def _to_json_canonical(value: Any) -> Any:
    if value is None or type(value) in (bool, int, str):
        return value
    if isinstance(value, Decimal):
        return format_canonical_decimal(value)
    if isinstance(value, Mapping):
        return {str(k): _to_json_canonical(v) for k, v in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        return [_to_json_canonical(v) for v in value]
    raise StrategyContractError("UNSUPPORTED_PARAM_TYPE", type(value).__name__)


def _to_float_tree(value: Any) -> Any:
    if value is None or type(value) in (bool, int, str):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, Mapping):
        return MappingProxyType({k: _to_float_tree(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_to_float_tree(v) for v in value)
    return value


def canonical_unit_specs_as_float(include_3m: bool = True) -> Mapping[str, Mapping[str, Any]]:
    """Return deeply immutable float-converted unit specs for legacy Research numpy consumers."""
    src = CANONICAL_UNIT_SPECS if include_3m else FROZEN_UNIT_SPECS_V4
    return _to_float_tree(src)


def build_preset_parameters(
    strategy_id: str,
    *,
    reference_capital_usdt: Decimal | str | int | None = None,
) -> dict[str, Any]:
    """Build float-free canonical manifest parameters for an exportable 3M portfolio preset."""
    if strategy_id in HOLD_PORTFOLIO_IDS:
        raise StrategyContractError(
            "STRATEGY_ON_HOLD",
            f"{strategy_id} is on HOLD and must not be exported in Wave 0",
        )
    if strategy_id not in EXPORTABLE_PORTFOLIO_PRESETS:
        raise StrategyContractError(
            "UNSUPPORTED_PORTFOLIO_PRESET",
            f"{strategy_id!r} not in {sorted(EXPORTABLE_PORTFOLIO_PRESETS)}",
        )
    preset = EXPORTABLE_PORTFOLIO_PRESETS[strategy_id]
    units = tuple(preset["units"])
    params: dict[str, Any] = {
        "architecture": preset["architecture"],
        "base_architecture": preset["base_architecture"],
        "units": list(units),
        "allocations": _to_json_canonical(preset["allocations"]),
        "risk_budgets": _to_json_canonical(preset["risk_budgets"]),
        "gross_scale": format_canonical_decimal(preset["gross_scale"]),
        "vol_lookback_hours": int(preset["vol_lookback_hours"]),
        "vol_min_periods": int(preset["vol_min_periods"]),
        "vol_floor": format_canonical_decimal(preset["vol_floor"]),
        "vol_default": format_canonical_decimal(preset["vol_default"]),
        "derisk_vol_ratio": format_canonical_decimal(preset["derisk_vol_ratio"]),
        "derisk_scale": format_canonical_decimal(preset["derisk_scale"]),
        "derisk_short_hours": int(preset["derisk_short_hours"]),
        "derisk_long_hours": int(preset["derisk_long_hours"]),
        "derisk_hysteresis": format_canonical_decimal(preset["derisk_hysteresis"]),
        "enforce_satellite_caps": bool(preset["enforce_satellite_caps"]),
        "ta2_unit_id": TA2_3M_UNIT_ID,
        "unit_specs": {
            uid: _to_json_canonical(CANONICAL_UNIT_SPECS[uid]) for uid in units
        },
    }
    if reference_capital_usdt is not None:
        cap = parse_strict_decimal(reference_capital_usdt, "reference_capital_usdt", positive=True)
        assert cap is not None
        params["reference_capital_usdt"] = format_canonical_decimal(cap)
    return params


# ---------------------------------------------------------------------------
# Lossless Float <-> Canonical String Codec (Zero Binary Floats in State JSON)
# ---------------------------------------------------------------------------


def format_feature_decimal_lossless(val: float | Decimal | None) -> str | None:
    """Format a finite feature float as a fixed-point ABI-V4 decimal string (<= 24 frac digits).

    Returns ``None`` if ``val`` is ``None`` or non-finite (NaN / +/-Inf).
    Never emits scientific notation and always satisfies ABI-V4 ``DECIMAL_STR_RE``.
    Uses IEEE-754 shortest round-trip representation so ``float(Decimal(s)) == float(val)``
    bit-for-bit across all normal feature ranges; sub-``1e-8`` magnitudes requiring > 24
    fractional digits (including subnormals) are rounded via ``ROUND_HALF_EVEN`` onto ``1e-24``.
    """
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
            d = d.quantize(_QUANT_24, rounding=ROUND_HALF_EVEN)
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


def _enc_float(val: float) -> str | None:
    if not math.isfinite(val):
        return None
    if val == 0.0:
        return "0"
    return repr(val)


def _dec_float(val: object) -> float:
    if val is None:
        return math.nan
    if isinstance(val, Decimal):
        if not val.is_finite():
            raise StrategyContractError("NON_FINITE_ENCODED_NUMBER", repr(val))
        fv = float(val)
    elif type(val) is int:
        fv = float(val)
    elif type(val) is str:
        try:
            fv = float(val)
        except ValueError as exc:
            raise StrategyContractError("INVALID_ENCODED_NUMBER", repr(val)) from exc
    else:
        raise StrategyContractError("INVALID_ENCODED_NUMBER", repr(val))
    if not math.isfinite(fv):
        raise StrategyContractError("NON_FINITE_ENCODED_NUMBER", repr(val))
    return fv


def _enc_buf(buf: Sequence[float]) -> list[str | None]:
    return [_enc_float(v) for v in buf]


def _dec_buf(raw: Sequence[object]) -> list[float]:
    return [_dec_float(v) for v in raw]


def _append_capped(buf: list[float], val: float, maxlen: int) -> None:
    buf.append(val)
    if len(buf) > maxlen:
        del buf[: len(buf) - maxlen]


# ---------------------------------------------------------------------------
# Pure-Stdlib Rolling Operators (Exact Causal Semantics Matching Pandas/NumPy)
# ---------------------------------------------------------------------------


def _win_sum(buf: Sequence[float], w: int, min_p: int) -> float:
    seg = buf[-w:] if len(buf) > w else buf
    fin = [v for v in seg if math.isfinite(v)]
    if len(fin) < min_p:
        return math.nan
    return math.fsum(fin)


def _win_mean(buf: Sequence[float], w: int, min_p: int) -> float:
    seg = buf[-w:] if len(buf) > w else buf
    fin = [v for v in seg if math.isfinite(v)]
    n = len(fin)
    if n < min_p:
        return math.nan
    return math.fsum(fin) / n


def _win_min(buf: Sequence[float], w: int, min_p: int) -> float:
    seg = buf[-w:] if len(buf) > w else buf
    fin = [v for v in seg if math.isfinite(v)]
    if len(fin) < min_p:
        return math.nan
    return min(fin)


def _win_max(buf: Sequence[float], w: int, min_p: int) -> float:
    seg = buf[-w:] if len(buf) > w else buf
    fin = [v for v in seg if math.isfinite(v)]
    if len(fin) < min_p:
        return math.nan
    return max(fin)


def _win_median(buf: Sequence[float], w: int, min_p: int) -> float:
    seg = buf[-w:] if len(buf) > w else buf
    fin = [v for v in seg if math.isfinite(v)]
    n = len(fin)
    if n < min_p:
        return math.nan
    fin.sort()
    mid = n // 2
    if n % 2 == 1:
        return fin[mid]
    return 0.5 * (fin[mid - 1] + fin[mid])


def _win_std(buf: Sequence[float], w: int, min_p: int) -> float:
    """Two-pass exact sample standard deviation (ddof=1) over finite values in window."""
    seg = buf[-w:] if len(buf) > w else buf
    fin = [v for v in seg if math.isfinite(v)]
    n = len(fin)
    if n < min_p or n < 2:
        return math.nan
    mean = math.fsum(fin) / n
    ss = math.fsum((v - mean) * (v - mean) for v in fin)
    return math.sqrt(max(0.0, ss / (n - 1)))


# ---------------------------------------------------------------------------
# Zero-Tolerance Downward Quantization & Post-Netting Execution Profile
# ---------------------------------------------------------------------------


def _worst_float64_gross(abs_vals: Sequence[float], max_gross: float) -> float:
    """Return worst-case float64 sum across addition orders (O(n) fast path off boundary)."""
    s_comp = sum(abs_vals)
    # Away from the boundary, no float64 addition order can cross max_gross.
    if s_comp <= max_gross - 1e-13:
        return s_comp
    mx = max(s_comp, math.fsum(abs_vals))
    n = len(abs_vals)
    if n <= 6:
        for perm in itertools.permutations(abs_vals):
            acc = 0.0
            for x in perm:
                acc += x
            mx = max(mx, acc)
    else:
        for seq in (abs_vals, reversed(abs_vals), sorted(abs_vals), sorted(abs_vals, reverse=True)):
            acc = 0.0
            for x in seq:
                acc += x
            mx = max(mx, acc)
        # Conservative rounding bound for large vectors near the boundary.
        mx = max(mx, s_comp + n * 2.220446049250313e-16 * max(1.0, max_gross))
    return mx


def quantize_row_down_zero_tolerance(
    raw_weights: Mapping[str, Decimal | float | str | int],
    *,
    max_leg_leverage: Decimal = DEFAULT_MAX_LEG_LEVERAGE,
    max_gross_leverage: Decimal = DEFAULT_MAX_GROSS_LEVERAGE,
    weight_quant: Decimal = WEIGHT_QUANT,
) -> dict[str, Decimal]:
    """Quantize row weights down onto weight_quant with literal zero-tolerance leg/gross caps.

    Delegates exact Decimal truncation to quant_core.portfolio_v2.quantize_portfolio_weights_down
    and additionally guarantees IEEE-754 float64 sum(|float(w_i)|) <= float(max_gross_leverage)
    across all addition orders (closing both exact Decimal and binary float64 1-ULP overshoots).
    """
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

    # Guard rare 1-ULP IEEE-754 float64 sum overshoot while keeping exact Decimal grid alignment.
    for s, w in list(quantized.items()):
        while abs(float(w)) > m_leg_f and w != ZERO:
            w = ZERO if abs(w) <= wq else (w - wq if w > ZERO else w + wq)
        quantized[s] = w

    while _worst_float64_gross([abs(float(v)) for v in quantized.values()], m_gross_f) > m_gross_f:
        largest = max(quantized, key=lambda k: (abs(quantized[k]), k))
        cur = quantized[largest]
        if cur == ZERO:
            break
        quantized[largest] = ZERO if abs(cur) <= wq else (cur - wq if cur > ZERO else cur + wq)
    return quantized


def enforce_row_leverage_caps(
    cand: Sequence[float],
    prev_held: Sequence[float],
    *,
    max_leg: float,
    max_gross: float,
    step_by_j: Sequence[float] | None = None,
    minn_by_j: Sequence[float] | None = None,
    px_row: Sequence[float] | None = None,
    ref_cap: float | None = None,
    buf: float = 1.15,
    step_round_aware: bool = False,
    min_notional_aware: bool = False,
) -> list[float]:
    """Enforce zero-tolerance per-leg and gross leverage caps (ROUND_FLOOR lot/min-notional aware)."""
    n = len(cand)
    row = [
        max(-max_leg, min(max_leg, float(v))) if math.isfinite(float(v)) else 0.0
        for v in cand
    ]
    prev_clean = [
        float(v) if math.isfinite(float(v)) else 0.0
        for v in prev_held
    ]
    quantized = (
        ref_cap is not None
        and ref_cap > 0.0
        and step_by_j is not None
        and minn_by_j is not None
        and px_row is not None
        and (step_round_aware or min_notional_aware)
    )

    def _quantize_down(val: float, j: int, prev_val: float) -> float:
        if not math.isfinite(val):
            return 0.0
        if not quantized or abs(val) <= 1e-12:
            return 0.0 if abs(val) <= 1e-12 else val
        assert px_row is not None and step_by_j is not None and minn_by_j is not None
        assert ref_cap is not None
        px = float(px_row[j])
        if not math.isfinite(px) or px <= 0.0:
            return val
        lot = float(step_by_j[j]) * px
        min_n = float(minn_by_j[j])
        min_exec = max(min_n, lot) * buf
        notional = abs(val) * ref_cap
        if step_round_aware and lot > 0.0:
            steps = math.floor(notional / max(lot, EPS))
            q_notional = steps * lot
        else:
            steps = 1
            q_notional = notional
        fillable = (
            (not min_notional_aware or q_notional >= min_exec)
            and (not step_round_aware or (steps >= 1 and q_notional >= min_n * buf))
        )
        if not fillable:
            return 0.0
        q_w = math.copysign(q_notional / ref_cap, val)
        if (
            abs(prev_val) > 1e-12
            and (prev_val * q_w) > 0.0
            and abs(q_w) > abs(prev_val)
            and abs(q_w - prev_val) * ref_cap < min_exec
        ):
            return float(prev_val)
        return q_w

    # Zero-tolerance fast path across ALL float64 summation orders (closes Astra P2 G1_EPS).
    gross = _worst_float64_gross([abs(v) for v in row], max_gross)
    if gross <= max_gross:
        return row

    # Priority 1: Trim legs that increased abs exposure vs prev_held first.
    excess = gross - max_gross
    inc = [max(0.0, abs(row[j]) - abs(prev_clean[j])) for j in range(n)]
    inc_sum = sum(inc)
    if inc_sum > 1e-12:
        for j in range(n):
            if inc[j] <= 1e-12:
                continue
            cut = min(inc[j], excess * (inc[j] / inc_sum))
            new_mag = max(0.0, abs(row[j]) - cut)
            new_val = math.copysign(new_mag, row[j]) if new_mag > 1e-12 else 0.0
            row[j] = _quantize_down(new_val, j, prev_clean[j])

    gross = _worst_float64_gross([abs(v) for v in row], max_gross)
    if gross <= max_gross:
        return row

    # Priority 2: Proportionally scale all remaining non-zero legs down to max_gross.
    scale = max_gross / max(gross, EPS)
    for j in range(n):
        if abs(row[j]) <= 1e-12:
            continue
        row[j] = _quantize_down(row[j] * scale, j, 0.0)

    # Final deterministic safety loop guaranteeing worst-order sum(|row|) <= max_gross with zero tolerance.
    while True:
        worst_gross = _worst_float64_gross([abs(v) for v in row], max_gross)
        if worst_gross <= max_gross:
            break
        j_max = max(range(n), key=lambda k: (abs(row[k]), k))
        cur_mag = abs(row[j_max])
        if cur_mag <= 1e-12:
            row[j_max] = 0.0
            break
        if quantized and step_round_aware:
            assert px_row is not None and step_by_j is not None and minn_by_j is not None
            assert ref_cap is not None
            px = float(px_row[j_max])
            lot = float(step_by_j[j_max]) * px
            if math.isfinite(px) and px > 0.0 and lot > 0.0:
                cur_steps = math.floor((cur_mag * ref_cap) / max(lot, EPS))
                next_steps = cur_steps - 1
                if next_steps <= 0 or (next_steps * lot < float(minn_by_j[j_max]) * buf):
                    row[j_max] = 0.0
                else:
                    row[j_max] = math.copysign((next_steps * lot) / ref_cap, row[j_max])
                continue
        rem = worst_gross - max_gross
        new_mag = max(0.0, cur_mag - rem)
        if new_mag >= cur_mag:
            new_mag = math.nextafter(cur_mag, 0.0)
        row[j_max] = math.copysign(new_mag, row[j_max]) if new_mag > 1e-12 else 0.0
    return row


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
    w = [
        float(v) if math.isfinite(float(v)) else 0.0
        for v in raw_row
    ]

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
                math.floor(target_notional / max(lot_notional, EPS))
                if step_round_aware
                else 1
            )
            fillable_target = (
                (not min_notional_aware or target_notional >= min_exec_notional)
                and (
                    not step_round_aware
                    or (steps_target >= 1 and steps_target * lot_notional >= min_n * min_notional_buffer)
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
                min_delta = min_exec_notional if is_add else max(lot_notional * min_notional_buffer, 1e-9)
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


# ---------------------------------------------------------------------------
# Incremental Bar Input & Engine Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BarFeaturesInput:
    """Internal per-symbol 1h causal observation converted from ABI-V4 HourlyFeatureBarV2."""

    open_ms: int
    end_ms: int
    tradable: bool
    open: float
    high: float
    low: float
    close: float
    quote_volume: float
    taker_buy_vol: float
    taker_sell_vol: float
    rv_5m: float
    up_rv_5m: float
    dn_rv_5m: float
    gk_5m: float
    prem_mean: float


def compute_gk_from_ohlc(o: float, h: float, low_p: float, c: float) -> float:
    if not (o > 0.0 and h > 0.0 and low_p > 0.0 and c > 0.0):
        return math.nan
    hl = math.log(max(h, EPS) / max(low_p, EPS))
    co = math.log(max(c, EPS) / max(o, EPS))
    return max(_GK_HL * hl * hl - _GK_CO * co * co, 0.0)


def _bar5_field(bar: Any, name: str, fallback: str | None = None) -> Any:
    if isinstance(bar, Mapping):
        if name in bar:
            return bar[name]
        if fallback is not None and fallback in bar:
            return bar[fallback]
        raise StrategyContractError("MISSING_5M_BAR_FIELD", name)
    if hasattr(bar, name):
        return getattr(bar, name)
    if fallback is not None and hasattr(bar, fallback):
        return getattr(bar, fallback)
    raise StrategyContractError("MISSING_5M_BAR_FIELD", name)


def _kahan_add(acc: float, comp: float, val: float) -> tuple[float, float]:
    """Single step of Kahan compensated summation matching pandas groupby().sum()."""
    y = val - comp
    t = acc + y
    return t, (t - acc) - y


def aggregate_5m_bars_for_hour(
    bars_5m: Sequence[Any],
    hour_open_ms: int,
    hour_end_ms: int,
    prev_5m_open_ms: int | None,
    prev_5m_close: float,
) -> tuple[float, float, float, float, int | None, float]:
    """Exact pure-stdlib port of build_ref_panel_v2.py 5m->1h rv/up_rv/dn_rv/gk aggregation.

    Uses Kahan compensated summation (matching pandas ``groupby().sum()`` bit-for-bit) and
    resolves any strictly causal preceding 5m anchor bar (``open_ms == hour_open_ms - 300_000``)
    when ``prev_5m_open_ms`` is absent or stale. Strictly excludes future bars.
    """
    rv_sum = rv_comp = 0.0
    up_sum = up_comp = 0.0
    dn_sum = dn_comp = 0.0
    gk_sum = gk_comp = 0.0
    count = 0
    last_oms = prev_5m_open_ms
    last_c = prev_5m_close
    anchor_oms = hour_open_ms - _FIVE_MIN_MS

    in_hour: list[tuple[int, Any]] = []
    anchor_bar: Any = None
    for b in bars_5m:
        oms = int(_bar5_field(b, "open_ms"))
        ems = int(_bar5_field(b, "end_ms", "close_ms"))
        if oms == anchor_oms and ems <= hour_open_ms:
            anchor_bar = b
        elif oms >= hour_open_ms and ems <= hour_end_ms:
            in_hour.append((oms, b))

    if (
        anchor_bar is not None
        and (last_oms is None or last_oms != anchor_oms or not math.isfinite(last_c) or last_c <= 0.0)
    ):
        last_oms = anchor_oms
        last_c = float(_bar5_field(anchor_bar, "close"))

    in_hour.sort(key=lambda item: item[0])
    seen_oms: set[int] = set()
    for oms, b in in_hour:
        if oms in seen_oms:
            raise StrategyContractError("DUPLICATE_5M_BAR_OPEN_MS", str(oms))
        seen_oms.add(oms)
        o5 = float(_bar5_field(b, "open"))
        h5 = float(_bar5_field(b, "high"))
        l5 = float(_bar5_field(b, "low"))
        c5 = float(_bar5_field(b, "close"))
        if last_oms is not None and (oms - last_oms) == _FIVE_MIN_MS and math.isfinite(last_c) and last_c > 0.0:
            r5 = math.log(max(c5, EPS)) - math.log(max(last_c, EPS))
        else:
            r5 = 0.0
        rv5 = r5 * r5
        rv_sum, rv_comp = _kahan_add(rv_sum, rv_comp, rv5)
        up_sum, up_comp = _kahan_add(up_sum, up_comp, rv5 if r5 > 0.0 else 0.0)
        dn_sum, dn_comp = _kahan_add(dn_sum, dn_comp, rv5 if r5 < 0.0 else 0.0)
        gk_sum, gk_comp = _kahan_add(gk_sum, gk_comp, compute_gk_from_ohlc(o5, h5, l5, c5))
        last_oms = oms
        last_c = c5
        count += 1
    if count == 0:
        return math.nan, math.nan, math.nan, math.nan, last_oms, last_c
    return rv_sum, up_sum, dn_sum, gk_sum, last_oms, last_c


# ---------------------------------------------------------------------------
# Incremental 5-Sleeve + Allocator + Execution Profile Engine
# ---------------------------------------------------------------------------


def _empty_symbol_buffers() -> dict[str, Any]:
    return {
        "log_c": [],
        "r1": [],
        "high": [],
        "low": [],
        "close": [],
        "ffill_close": math.nan,
        "prev_ffill_close": math.nan,
        "rv_5m": [],
        "rv_derisk": [],
        "gk_5m": [],
        "up_rv_5m": [],
        "dn_rv_5m": [],
        "prem_mean": [],
        "qvol": [],
        "qvol_pos": [],
        "amihud": [],
        "qflow_1h": [],
        "tbuy": [],
        "tsell": [],
        "rv_term_12": [],
        "gk_term_12": [],
        "tr24": [],
        "last_5m_open_ms": None,
        "last_5m_close": math.nan,
    }


def _empty_b1_pos() -> dict[str, Any]:
    return {"pos_dir": 0, "pos_w": 0.0, "rem": 0, "best_px": 0.0}


def _empty_plugin_pos() -> dict[str, Any]:
    return {
        "pos_dir": 0,
        "pos_w": 0.0,
        "entry_px": 0.0,
        "best_px": 0.0,
        "mfe_armed": False,
        "entry_ms": 0,
        "bars_held": 0,
        "elapsed_ms": 0,
        "pending_exit": False,
    }


def _step_b1_position(
    pos: dict[str, Any],
    *,
    tradable: bool,
    px: float,
    vol_7d_safe: float,
    long_trig: bool,
    short_trig: bool,
    hold_hours: int,
    short_hold_hours: int,
    per_sym_vol: float,
    max_leg_lev: float,
    atr_trail_mult: float | None,
    short_trail_mult: float | None,
    flatten_first: bool,
    long_entry_scale: float | None,
) -> float:
    """Exact single-bar port of swarm_r1.simulate_directional_with_hooks."""
    if not tradable:
        if pos["rem"] > 0:
            pos["rem"] -= 1
        return float(pos["pos_w"])

    sig = 1 if long_trig else (-1 if short_trig else 0)
    just_flattened_opposite = False

    if pos["pos_dir"] != 0:
        pos["rem"] -= 1
        d_vol = max(vol_7d_safe, 0.005)
        if pos["pos_dir"] == 1:
            pos["best_px"] = max(pos["best_px"], px)
            dd = (pos["best_px"] - px) / max(pos["best_px"], EPS)
            tr = atr_trail_mult
        else:
            pos["best_px"] = min(pos["best_px"], px)
            dd = (px - pos["best_px"]) / max(pos["best_px"], EPS)
            tr = short_trail_mult

        exit_now = pos["rem"] <= 0
        if tr is not None and dd >= tr * d_vol:
            exit_now = True
        if flatten_first and sig == -pos["pos_dir"]:
            exit_now = True
            just_flattened_opposite = True

        if exit_now:
            pos["pos_dir"] = 0
            pos["pos_w"] = 0.0
            pos["rem"] = 0

    if sig != 0 and not just_flattened_opposite and (pos["pos_dir"] == 0 or pos["pos_dir"] != sig):
        base_sz = min(max_leg_lev, per_sym_vol / max(vol_7d_safe, 0.005))
        if sig == 1 and long_entry_scale is not None:
            if long_entry_scale <= 0.0:
                return float(pos["pos_w"])
            base_sz *= long_entry_scale
        pos["pos_dir"] = sig
        pos["pos_w"] = sig * base_sz
        pos["rem"] = hold_hours if sig == 1 else short_hold_hours
        pos["best_px"] = px

    return float(pos["pos_w"])


def _step_plugin_position(
    pos: dict[str, Any],
    *,
    t_ms: int,
    tradable: bool,
    px: float,
    vol_7d_safe: float,
    long_trig: bool,
    short_trig: bool,
    long_rev: bool,
    short_rev: bool,
    hold_hours: int,
    per_sym_vol: float,
    max_leg_lev: float,
    min_leg_lev: float,
    mfe_arm_vol: float | None,
    lock_trail_vol: float | None,
    base_trail_vol: float | None,
    flatten_first: bool,
    allow_same_bar_reentry: bool,
) -> float:
    """Exact single-bar port of spack1_microstructure.simulate_plugin_directional + exits.py."""
    if pos["pos_dir"] != 0:
        pos["bars_held"] += 1
        pos["elapsed_ms"] = max(pos["elapsed_ms"], t_ms - pos["entry_ms"])

    if not tradable:
        if pos["pos_dir"] != 0 and pos["bars_held"] >= hold_hours:
            pos["pending_exit"] = True
        return float(pos["pos_w"])

    sig = 1 if long_trig else (-1 if short_trig else 0)
    rev_sig = 1 if long_rev else (-1 if short_rev else 0)
    block_reentry = False

    if pos["pos_dir"] != 0:
        side = pos["pos_dir"]
        pos["best_px"] = max(pos["best_px"], px) if side == 1 else min(pos["best_px"], px)
        d_vol = max(vol_7d_safe, 0.005)

        exit_now = bool(pos["pending_exit"]) or (pos["bars_held"] >= hold_hours)
        if exit_now and not allow_same_bar_reentry:
            block_reentry = True

        # MfeRatchetStop or VolTrailStop
        if mfe_arm_vol is not None and lock_trail_vol is not None:
            if side == 1:
                best = max(pos["best_px"], px)
                mfe = max(0.0, (best - pos["entry_px"]) / max(pos["entry_px"], EPS))
                dd_best = max(0.0, (best - px) / max(best, EPS))
            else:
                best = min(pos["best_px"], px)
                mfe = max(0.0, (pos["entry_px"] - best) / max(pos["entry_px"], EPS))
                dd_best = max(0.0, (px - best) / max(best, EPS))
            armed = bool(pos["mfe_armed"]) or (mfe >= mfe_arm_vol * d_vol)
            pos["mfe_armed"] = armed
            eff_tr = (
                min(base_trail_vol, lock_trail_vol)
                if (armed and base_trail_vol is not None)
                else (lock_trail_vol if armed else base_trail_vol)
            )
            if eff_tr is not None and dd_best >= eff_tr * d_vol:
                exit_now = True
                if not allow_same_bar_reentry:
                    block_reentry = True
        elif base_trail_vol is not None:
            if side == 1:
                best = max(pos["best_px"], px)
                dd_best = max(0.0, (best - px) / max(best, EPS))
            else:
                best = min(pos["best_px"], px)
                dd_best = max(0.0, (px - best) / max(best, EPS))
            if dd_best >= base_trail_vol * d_vol:
                exit_now = True
                if not allow_same_bar_reentry:
                    block_reentry = True

        if flatten_first and rev_sig == -side:
            exit_now = True
            block_reentry = True

        if exit_now:
            pos["pos_dir"] = 0
            pos["pos_w"] = 0.0
            pos["entry_px"] = 0.0
            pos["best_px"] = 0.0
            pos["mfe_armed"] = False
            pos["entry_ms"] = 0
            pos["bars_held"] = 0
            pos["elapsed_ms"] = 0
            pos["pending_exit"] = False
            if not allow_same_bar_reentry:
                block_reentry = True

    if sig != 0 and not block_reentry and (pos["pos_dir"] == 0 or pos["pos_dir"] != sig):
        raw_sz = per_sym_vol / max(vol_7d_safe, 0.005)
        base_sz = min(max_leg_lev, max(min_leg_lev, raw_sz))
        pos["pos_dir"] = sig
        pos["pos_w"] = sig * base_sz
        pos["entry_px"] = px
        pos["best_px"] = px
        pos["mfe_armed"] = False
        pos["entry_ms"] = t_ms
        pos["bars_held"] = 0
        pos["elapsed_ms"] = 0
        pos["pending_exit"] = False

    return float(pos["pos_w"])


def _to_exact_decimal(val: Decimal | float | str, field_name: str) -> Decimal:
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
    """Single-source deterministic risk-budget share allocation, cap clamping, and sleeve combination.

    Shared by both Research (``spack2_portfolio.py``) and Runtime Core (``SP2PortfolioEngine``)
    to eliminate float64/NumPy/``math.fsum`` summation-order divergence near quantization boundaries.
    Computes inverse-vol shares, iterative satellite-cap redistribution, and weighted sleeve sums in
    50-digit exact ``Decimal`` arithmetic before converting the resulting row and shares to float64.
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
        gs_d = _to_exact_decimal(gross_scale, "gross_scale")
        require_contract(gs_d > ZERO, "NON_POSITIVE_GROSS_SCALE")

        raw_alloc: list[Decimal] = []
        for k, uid in enumerate(units):
            b_d = _to_exact_decimal(risk_budgets[uid], f"risk_budgets[{uid}]")
            v_f = float(sleeve_vols[k])
            v_d = _to_exact_decimal(v_f, f"sleeve_vols[{k}]") if math.isfinite(v_f) and v_f > 0.0 else _DEC_EPS
            raw_alloc.append(b_d / max(v_d, _DEC_EPS))

        alloc_sum = max(sum(raw_alloc, ZERO), _DEC_EPS)
        shares: list[Decimal] = [a / alloc_sum for a in raw_alloc]

        if enforce_caps:
            max_shares: list[Decimal] = [ONE] * n_u
            has_cap = False
            denom_gs = max(gs_d, ONE)
            for k, uid in enumerate(units):
                raw_cap = caps_map.get(uid)
                if raw_cap is not None:
                    has_cap = True
                    cap_d = _to_exact_decimal(raw_cap, f"satellite_caps[{uid}]")
                    max_shares[k] = min(cap_d, cap_d / denom_gs)
            if has_cap:
                for _ in range(n_u):
                    over = [shares[k] > max_shares[k] + _DEC_EPS for k in range(n_u)]
                    if not any(over):
                        break
                    excess = sum(
                        (shares[k] - max_shares[k] for k in range(n_u) if over[k]),
                        ZERO,
                    )
                    for k in range(n_u):
                        shares[k] = min(shares[k], max_shares[k])
                    avail = [
                        max(shares[k], _DEC_MIN_AVAIL)
                        if (max_shares[k] - shares[k]) > _DEC_EPS
                        else ZERO
                        for k in range(n_u)
                    ]
                    avail_sum = sum(avail, ZERO)
                    if avail_sum > ZERO:
                        denom = max(avail_sum, _DEC_EPS)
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


def _clamp_shares_row(
    shares: list[float],
    units: Sequence[str],
    *,
    gross_scale: float,
    enforce_caps: bool,
) -> list[float]:
    if not enforce_caps:
        return list(shares)
    n_u = len(units)
    max_shares = [1.0] * n_u
    has_cap = False
    for k, uid in enumerate(units):
        cap_d = CANONICAL_SATELLITE_CAPS.get(uid)
        if cap_d is not None:
            has_cap = True
            cap_f = float(cap_d)
            max_shares[k] = min(cap_f, cap_f / max(gross_scale, 1.0))
    if not has_cap:
        return list(shares)

    out = list(shares)
    for _ in range(n_u):
        over = [out[k] > max_shares[k] + 1e-12 for k in range(n_u)]
        if not any(over):
            break
        excess = sum(out[k] - max_shares[k] for k in range(n_u) if over[k])
        for k in range(n_u):
            out[k] = min(out[k], max_shares[k])
        avail = [
            max(out[k], 1e-6) if (max_shares[k] - out[k]) > 1e-12 else 0.0
            for k in range(n_u)
        ]
        avail_sum = sum(avail)
        if avail_sum > 0.0:
            denom = max(avail_sum, EPS)
            for k in range(n_u):
                out[k] += excess * (avail[k] / denom)
    return [min(out[k], max_shares[k]) for k in range(n_u)]


class SP2PortfolioEngine:
    """Restart-safe incremental pure-stdlib engine for SPACK2 5-sleeve portfolios."""

    def __init__(
        self,
        *,
        symbols: Sequence[str],
        parameters: Mapping[str, Any],
        execution_profile: ExecutionProfileSpecV2,
        s2_max_staleness_ms: int = DEFAULT_S2_MAX_STALENESS_MS,
    ) -> None:
        self.symbols: tuple[str, ...] = tuple(require_symbol(s) for s in symbols)
        self.sym_to_idx: dict[str, int] = {s: i for i, s in enumerate(self.symbols)}
        self.execution_profile = execution_profile
        self.s2_max_staleness_ms = int(s2_max_staleness_ms)

        self.architecture: str = str(parameters.get("architecture", "risk_budget")).lower()
        self.base_architecture: str = str(
            parameters.get("base_architecture", self.architecture)
        ).lower()
        require_contract(
            self.architecture in ("static_ew", "risk_budget", "barbell", "regime_derisk"),
            "INVALID_ARCHITECTURE",
            self.architecture,
        )
        self.eff_base: str = (
            self.base_architecture if self.architecture == "regime_derisk" else self.architecture
        )
        raw_units = parameters.get("units", UNITS_3M_5SLEEVE)
        self.units: tuple[str, ...] = tuple(str(u) for u in raw_units)
        require_contract(
            len(self.units) > 0 and all(u in CANONICAL_UNIT_SPECS for u in self.units),
            "INVALID_PORTFOLIO_UNITS",
        )
        require_contract(
            not (TA2_ES_UNIT_ID in self.units and TA2_3M_UNIT_ID in self.units),
            "DUPLICATE_B3B_UNIT",
        )

        self.gross_scale: float = float(
            parse_strict_decimal(parameters.get("gross_scale", "1"), "gross_scale", positive=True)
        )
        self.enforce_satellite_caps: bool = bool(parameters.get("enforce_satellite_caps", True))
        require_contract(self.enforce_satellite_caps is True, "SATELLITE_CAPS_REQUIRED")

        self.vol_lookback_hours: int = int(parameters.get("vol_lookback_hours", 1440))
        self.vol_min_periods: int = int(parameters.get("vol_min_periods", 168))
        self.vol_floor: float = float(
            parse_strict_decimal(parameters.get("vol_floor", "0.0005"), "vol_floor", positive=True)
        )
        self.vol_default: float = float(
            parse_strict_decimal(parameters.get("vol_default", "0.002"), "vol_default", positive=True)
        )

        self.derisk_vol_ratio: float = float(
            parse_strict_decimal(parameters.get("derisk_vol_ratio", "1.8"), "derisk_vol_ratio", positive=True)
        )
        self.derisk_scale: float = float(
            parse_strict_decimal(parameters.get("derisk_scale", "0.65"), "derisk_scale", positive=True)
        )
        self.derisk_short_hours: int = int(parameters.get("derisk_short_hours", 168))
        self.derisk_long_hours: int = int(parameters.get("derisk_long_hours", 1440))
        self.derisk_hysteresis: float = float(
            parse_strict_decimal(parameters.get("derisk_hysteresis", "0.15"), "derisk_hysteresis", nonnegative=True)
        )

        raw_alloc = parameters.get("allocations")
        self.allocations: dict[str, float] = {}
        if raw_alloc is not None:
            for u in self.units:
                self.allocations[u] = float(
                    parse_strict_decimal(raw_alloc[u], f"allocations[{u}]", positive=True)
                )

        raw_rb = parameters.get("risk_budgets")
        self.risk_budgets: dict[str, float] = {}
        if self.eff_base == "risk_budget":
            if raw_rb is None:
                for u in self.units:
                    self.risk_budgets[u] = 1.0 / len(self.units)
            else:
                for u in self.units:
                    self.risk_budgets[u] = float(
                        parse_strict_decimal(raw_rb[u], f"risk_budgets[{u}]", positive=True)
                    )

        raw_cap = parameters.get("reference_capital_usdt")
        self.default_ref_cap: Decimal | None = parse_strict_decimal(
            raw_cap, "reference_capital_usdt", allow_none=True, positive=True
        )
        self.anchor_symbols: tuple[str, ...] = tuple(
            s for s in ("BTCUSDT", "ETHUSDT") if s in self.sym_to_idx
        ) or self.symbols

    def fresh_state_dict(self) -> dict[str, Any]:
        """Return a fresh mutable internal state dict prior to bar 0."""
        sym_bufs = {s: _empty_symbol_buffers() for s in self.symbols}
        unit_pos: dict[str, dict[str, dict[str, Any]]] = {}
        for uid in self.units:
            spec = CANONICAL_UNIT_SPECS[uid]
            unit_syms = [s for s in spec["symbols"] if s in self.sym_to_idx]
            is_b1 = uid in ("PK_B1_SYSA1_N301", "PK_B1_S2503_VETO")
            unit_pos[uid] = {
                s: (_empty_b1_pos() if is_b1 else _empty_plugin_pos()) for s in unit_syms
            }
        return {
            "bar_count": 0,
            "last_end_ms": None,
            "sym": sym_bufs,
            "unit_pos": unit_pos,
            "prev_sleeve_w": {uid: [0.0] * len(self.symbols) for uid in self.units},
            "hp_buf": {uid: [] for uid in self.units},
            "derisk_ratio_buf": {s: [] for s in self.anchor_symbols},
            "derisk_prev_ratio_24": {s: math.nan for s in self.anchor_symbols},
            "derisked": False,
            "held_db": [0.0] * len(self.symbols),
            "held_exec": [0.0] * len(self.symbols),
            "last_target_weights": {s: "0" for s in self.symbols},
            "last_close": {s: None for s in self.symbols},
            "last_atr_24h": {s: None for s in self.symbols},
            "s2_history": {k: [] for k in REQUIRED_S2_SERIES_WAVE0},
        }

    def serialize_state(self, st: Mapping[str, Any]) -> dict[str, Any]:
        """Serialize internal engine state into a 100% binary-float-free canonical dict."""
        sym_out: dict[str, Any] = {}
        for s in self.symbols:
            b = st["sym"][s]
            sym_out[s] = {
                "log_c": _enc_buf(b["log_c"]),
                "r1": _enc_buf(b["r1"]),
                "high": _enc_buf(b["high"]),
                "low": _enc_buf(b["low"]),
                "close": _enc_buf(b["close"]),
                "ffill_close": _enc_float(b["ffill_close"]),
                "prev_ffill_close": _enc_float(b["prev_ffill_close"]),
                "rv_5m": _enc_buf(b["rv_5m"]),
                "rv_derisk": _enc_buf(b["rv_derisk"]) if self.architecture == "regime_derisk" else [],
                "gk_5m": _enc_buf(b["gk_5m"]),
                "up_rv_5m": _enc_buf(b["up_rv_5m"]),
                "dn_rv_5m": _enc_buf(b["dn_rv_5m"]),
                "prem_mean": _enc_buf(b["prem_mean"]),
                "qvol": _enc_buf(b["qvol"]),
                "qvol_pos": _enc_buf(b["qvol_pos"]),
                "amihud": _enc_buf(b["amihud"]),
                "qflow_1h": _enc_buf(b["qflow_1h"]),
                "tbuy": _enc_buf(b["tbuy"]),
                "tsell": _enc_buf(b["tsell"]),
                "rv_term_12": _enc_buf(b["rv_term_12"]),
                "gk_term_12": _enc_buf(b["gk_term_12"]),
                "tr24": _enc_buf(b["tr24"]),
                "last_5m_open_ms": b["last_5m_open_ms"],
                "last_5m_close": _enc_float(b["last_5m_close"]),
            }

        upos_out: dict[str, Any] = {}
        for uid in self.units:
            is_b1 = uid in ("PK_B1_SYSA1_N301", "PK_B1_S2503_VETO")
            upos_out[uid] = {}
            for s, p in sorted(st["unit_pos"][uid].items()):
                if is_b1:
                    upos_out[uid][s] = {
                        "pos_dir": int(p["pos_dir"]),
                        "pos_w": _enc_float(p["pos_w"]),
                        "rem": int(p["rem"]),
                        "best_px": _enc_float(p["best_px"]),
                    }
                else:
                    upos_out[uid][s] = {
                        "pos_dir": int(p["pos_dir"]),
                        "pos_w": _enc_float(p["pos_w"]),
                        "entry_px": _enc_float(p["entry_px"]),
                        "best_px": _enc_float(p["best_px"]),
                        "mfe_armed": bool(p["mfe_armed"]),
                        "entry_ms": int(p["entry_ms"]),
                        "bars_held": int(p["bars_held"]),
                        "elapsed_ms": int(p["elapsed_ms"]),
                        "pending_exit": bool(p["pending_exit"]),
                    }

        s2_out = {
            k: [[int(ms), _enc_float(v)] for ms, v in st["s2_history"].get(k, ())]
            for k in REQUIRED_S2_SERIES_WAVE0
        }

        return {
            "schema": "SP2_ENGINE_STATE_V4",
            "bar_count": int(st["bar_count"]),
            "last_end_ms": st["last_end_ms"],
            "sym": sym_out,
            "unit_pos": upos_out,
            "prev_sleeve_w": {uid: _enc_buf(st["prev_sleeve_w"][uid]) for uid in self.units},
            "hp_buf": {uid: _enc_buf(st["hp_buf"][uid]) for uid in self.units},
            "derisk_ratio_buf": (
                {s: _enc_buf(st["derisk_ratio_buf"][s]) for s in self.anchor_symbols}
                if self.architecture == "regime_derisk"
                else {}
            ),
            "derisk_prev_ratio_24": (
                {s: _enc_float(st["derisk_prev_ratio_24"][s]) for s in self.anchor_symbols}
                if self.architecture == "regime_derisk"
                else {}
            ),
            "derisked": bool(st["derisked"]),
            "held_db": _enc_buf(st["held_db"]),
            "held_exec": _enc_buf(st["held_exec"]),
            "last_target_weights": {s: str(st["last_target_weights"][s]) for s in self.symbols},
            "last_close": {s: st["last_close"][s] for s in self.symbols},
            "last_atr_24h": {s: st["last_atr_24h"][s] for s in self.symbols},
            "s2_history": s2_out,
        }

    def deserialize_state(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Restore mutable internal engine state losslessly from StrategyStateV2.payload."""
        if not payload:
            return self.fresh_state_dict()
        require_contract(
            payload.get("schema") == "SP2_ENGINE_STATE_V4",
            "INVALID_SP2_STATE_SCHEMA",
        )
        st = self.fresh_state_dict()
        st["bar_count"] = require_exact_int(payload["bar_count"], "bar_count", minimum=0)
        raw_last_end = payload["last_end_ms"]
        st["last_end_ms"] = (
            None
            if raw_last_end is None
            else require_exact_int(raw_last_end, "last_end_ms", minimum=1)
        )

        raw_sym = payload["sym"]
        for s in self.symbols:
            rs = raw_sym[s]
            raw_l5m = rs.get("last_5m_open_ms")
            st["sym"][s] = {
                "log_c": _dec_buf(rs["log_c"]),
                "r1": _dec_buf(rs["r1"]),
                "high": _dec_buf(rs["high"]),
                "low": _dec_buf(rs["low"]),
                "close": _dec_buf(rs["close"]),
                "ffill_close": _dec_float(rs["ffill_close"]),
                "prev_ffill_close": _dec_float(rs["prev_ffill_close"]),
                "rv_5m": _dec_buf(rs["rv_5m"]),
                "rv_derisk": _dec_buf(rs.get("rv_derisk", ())),
                "gk_5m": _dec_buf(rs["gk_5m"]),
                "up_rv_5m": _dec_buf(rs["up_rv_5m"]),
                "dn_rv_5m": _dec_buf(rs["dn_rv_5m"]),
                "prem_mean": _dec_buf(rs["prem_mean"]),
                "qvol": _dec_buf(rs["qvol"]),
                "qvol_pos": _dec_buf(rs["qvol_pos"]),
                "amihud": _dec_buf(rs["amihud"]),
                "qflow_1h": _dec_buf(rs["qflow_1h"]),
                "tbuy": _dec_buf(rs["tbuy"]),
                "tsell": _dec_buf(rs["tsell"]),
                "rv_term_12": _dec_buf(rs["rv_term_12"]),
                "gk_term_12": _dec_buf(rs["gk_term_12"]),
                "tr24": _dec_buf(rs["tr24"]),
                "last_5m_open_ms": (
                    None
                    if raw_l5m is None
                    else require_exact_int(raw_l5m, f"sym[{s}].last_5m_open_ms", minimum=0)
                ),
                "last_5m_close": _dec_float(rs.get("last_5m_close")),
            }

        raw_upos = payload["unit_pos"]
        for uid in self.units:
            is_b1 = uid in ("PK_B1_SYSA1_N301", "PK_B1_S2503_VETO")
            for s in st["unit_pos"][uid]:
                rp = raw_upos[uid][s]
                pdir = require_exact_int(rp["pos_dir"], f"unit_pos[{uid}][{s}].pos_dir")
                require_contract(pdir in (-1, 0, 1), "INVALID_POS_DIR", f"{uid}:{s}")
                pw = _dec_float(rp["pos_w"])
                bpx = _dec_float(rp["best_px"])
                require_contract(math.isfinite(pw) and math.isfinite(bpx), "NON_FINITE_POS_STATE")
                if is_b1:
                    st["unit_pos"][uid][s] = {
                        "pos_dir": pdir,
                        "pos_w": pw,
                        "rem": require_exact_int(rp["rem"], f"unit_pos[{uid}][{s}].rem", minimum=0),
                        "best_px": bpx,
                    }
                else:
                    epx = _dec_float(rp["entry_px"])
                    require_contract(math.isfinite(epx), "NON_FINITE_POS_STATE")
                    require_contract(type(rp["mfe_armed"]) is bool, "INVALID_MFE_ARMED_BOOL")
                    require_contract(type(rp["pending_exit"]) is bool, "INVALID_PENDING_EXIT_BOOL")
                    st["unit_pos"][uid][s] = {
                        "pos_dir": pdir,
                        "pos_w": pw,
                        "entry_px": epx,
                        "best_px": bpx,
                        "mfe_armed": rp["mfe_armed"],
                        "entry_ms": require_exact_int(rp["entry_ms"], "entry_ms", minimum=0),
                        "bars_held": require_exact_int(rp["bars_held"], "bars_held", minimum=0),
                        "elapsed_ms": require_exact_int(rp["elapsed_ms"], "elapsed_ms", minimum=0),
                        "pending_exit": rp["pending_exit"],
                    }

        for uid in self.units:
            psw = _dec_buf(payload["prev_sleeve_w"][uid])
            require_contract(
                len(psw) == len(self.symbols) and all(math.isfinite(v) for v in psw),
                "INVALID_PREV_SLEEVE_W",
            )
            st["prev_sleeve_w"][uid] = psw
            st["hp_buf"][uid] = _dec_buf(payload["hp_buf"][uid])

        if self.architecture == "regime_derisk":
            for s in self.anchor_symbols:
                st["derisk_ratio_buf"][s] = _dec_buf(payload["derisk_ratio_buf"][s])
                st["derisk_prev_ratio_24"][s] = _dec_float(payload["derisk_prev_ratio_24"][s])
        require_contract(type(payload["derisked"]) is bool, "INVALID_DERISKED_BOOL")
        st["derisked"] = payload["derisked"]
        held_db = _dec_buf(payload["held_db"])
        held_exec = _dec_buf(payload["held_exec"])
        require_contract(
            len(held_db) == len(self.symbols) and all(math.isfinite(v) for v in held_db),
            "INVALID_HELD_DB_STATE",
        )
        require_contract(
            len(held_exec) == len(self.symbols) and all(math.isfinite(v) for v in held_exec),
            "INVALID_HELD_EXEC_STATE",
        )
        st["held_db"] = held_db
        st["held_exec"] = held_exec
        st["last_target_weights"] = {s: str(payload["last_target_weights"][s]) for s in self.symbols}
        st["last_close"] = {s: payload["last_close"][s] for s in self.symbols}
        st["last_atr_24h"] = {s: payload["last_atr_24h"][s] for s in self.symbols}
        raw_s2 = payload.get("s2_history") or {}
        s2_hist: dict[str, list[tuple[int, float]]] = {}
        for k in REQUIRED_S2_SERIES_WAVE0:
            entries: list[tuple[int, float]] = []
            for pair in raw_s2.get(k, ()):
                ms_i = require_exact_int(pair[0], f"s2_history[{k}].ms", minimum=0)
                val_f = _dec_float(pair[1])
                require_contract(math.isfinite(val_f), "NON_FINITE_S2_HISTORY", k)
                entries.append((ms_i, val_f))
            s2_hist[k] = entries
        st["s2_history"] = s2_hist
        return st

    def _evaluate_s2(
        self,
        st: dict[str, Any],
        decision_ms: int,
        s2_snapshot: S2SnapshotV2 | None,
    ) -> tuple[bool, bool, dict[str, bool]]:
        """Evaluate S2 macro risk-off gate as-of decision_ms with deterministic degradation."""
        if s2_snapshot is None:
            return False, True, {k: False for k in REQUIRED_S2_SERIES_WAVE0}

        eff_max_ms = min(self.s2_max_staleness_ms, s2_snapshot.max_staleness_ms)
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
                ms: v for ms, v in st["s2_history"].get(key, ()) if ms <= decision_ms
            }
            for pt in raw_pts:
                if pt.available_ms <= decision_ms:
                    merged[pt.available_ms] = float(pt.value)
            ordered = sorted(merged.items())
            if len(ordered) > 32:
                ordered = ordered[-32:]
            st["s2_history"][key] = ordered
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

    def step_bar(
        self,
        st: dict[str, Any],
        decision_ms: int,
        bars_by_sym: Mapping[str, BarFeaturesInput],
        *,
        s2_snapshot: S2SnapshotV2 | None = None,
        ref_cap_usdt: Decimal | None = None,
        filter_specs: Mapping[str, Mapping[str, Decimal]] | None = None,
    ) -> tuple[dict[str, Decimal], dict[str, Any]]:
        """Advance engine by one causal 1h bar and return (target_weights, diagnostics)."""
        t_idx = int(st["bar_count"])
        n_sym = len(self.symbols)

        # 1. Update per-symbol rolling feature buffers & compute causal indicators.
        close_row: list[float] = [math.nan] * n_sym
        trad_row: list[bool] = [False] * n_sym
        bret_row: list[float] = [0.0] * n_sym

        feats: dict[str, dict[str, Any]] = {}
        for j, sym in enumerate(self.symbols):
            obs = bars_by_sym.get(sym)
            b = st["sym"][sym]
            trad = bool(obs is not None and obs.tradable and math.isfinite(obs.close) and obs.close > 0.0)
            trad_row[j] = trad

            if trad:
                assert obs is not None
                h_v, l_v, c_v = obs.high, obs.low, obs.close
                qv_v = obs.quote_volume
                tb_v, ts_v = obs.taker_buy_vol, obs.taker_sell_vol
                rv_v, up_v, dn_v = obs.rv_5m, obs.up_rv_5m, obs.dn_rv_5m
                gk_v, prem_v = obs.gk_5m, obs.prem_mean
                log_v = math.log(c_v)
                close_row[j] = c_v
                st["last_close"][sym] = _enc_float(c_v)
            else:
                h_v = l_v = c_v = math.nan
                qv_v = tb_v = ts_v = math.nan
                rv_v = up_v = dn_v = gk_v = prem_v = math.nan
                log_v = math.nan

            # Forward-filled close and bar return for risk_budget sleeve vol
            prev_ff = b["ffill_close"]
            curr_ff = c_v if math.isfinite(c_v) else prev_ff
            b["prev_ffill_close"] = prev_ff
            b["ffill_close"] = curr_ff
            if t_idx >= 1 and math.isfinite(curr_ff) and math.isfinite(prev_ff):
                r_raw = curr_ff / max(prev_ff, EPS) - 1.0
                if math.isfinite(r_raw):
                    bret_row[j] = max(-0.5, min(1.0, r_raw))

            # Log return r1
            prev_log = b["log_c"][-1] if b["log_c"] else math.nan
            r1_v = (log_v - prev_log) if (math.isfinite(log_v) and math.isfinite(prev_log)) else math.nan

            _append_capped(b["log_c"], log_v, 721)
            _append_capped(b["r1"], r1_v, 168)
            _append_capped(b["high"], h_v, 24)
            _append_capped(b["low"], l_v, 73)
            _append_capped(b["close"], c_v, 25)
            _append_capped(b["rv_5m"], rv_v, 168)
            if self.architecture == "regime_derisk" and sym in self.anchor_symbols:
                _append_capped(b["rv_derisk"], rv_v if math.isfinite(rv_v) else 0.0, self.derisk_long_hours)
            _append_capped(b["gk_5m"], gk_v, 168)
            _append_capped(b["up_rv_5m"], up_v, 24)
            _append_capped(b["dn_rv_5m"], dn_v, 24)
            _append_capped(b["prem_mean"], prem_v, 24)
            _append_capped(b["qvol"], qv_v, 24)

            qvol_pos_v = qv_v if (math.isfinite(qv_v) and qv_v > 0.0) else math.nan
            _append_capped(b["qvol_pos"], qvol_pos_v, 168)

            amihud_v = (
                math.sqrt(max(rv_v, 0.0)) / (qvol_pos_v + EPS)
                if (math.isfinite(rv_v) and math.isfinite(qvol_pos_v))
                else math.nan
            )
            _append_capped(b["amihud"], amihud_v, 168)

            p_imb_1h = (
                (tb_v - ts_v) / (tb_v + ts_v + EPS)
                if (math.isfinite(tb_v) and math.isfinite(ts_v))
                else math.nan
            )
            qflow_1h_v = (
                qvol_pos_v * p_imb_1h
                if (math.isfinite(qvol_pos_v) and math.isfinite(p_imb_1h))
                else math.nan
            )
            _append_capped(b["qflow_1h"], qflow_1h_v, 12)
            _append_capped(b["tbuy"], tb_v, 12)
            _append_capped(b["tsell"], ts_v, 12)

            # Vol 7d (min_p=48 for B1/B2, min_p=72 for B3)
            std_48 = _win_std(b["r1"], 168, 48)
            vol_7d_48_raw = max(std_48 * _SQRT_24, 0.005) if math.isfinite(std_48) else math.nan
            vol_7d_48 = vol_7d_48_raw if math.isfinite(vol_7d_48_raw) else 0.03

            std_72 = _win_std(b["r1"], 168, 72)
            vol_7d_72_raw = max(std_72 * _SQRT_24, 0.005) if math.isfinite(std_72) else math.nan
            vol_7d_72 = vol_7d_72_raw if math.isfinite(vol_7d_72_raw) else 0.03

            # A1 / S25-03 term structure features
            rv12 = _win_sum(b["rv_5m"], 12, 12)
            rv168 = _win_sum(b["rv_5m"], 168, 84)
            gk12 = _win_sum(b["gk_5m"], 12, 12)
            gk168 = _win_sum(b["gk_5m"], 168, 84)
            rv_term_12 = (
                math.sqrt(max(rv12, 0.0) / (max(rv168, 0.0) * (12.0 / 168.0) + EPS))
                if (math.isfinite(rv12) and math.isfinite(rv168))
                else math.nan
            )
            gk_term_12 = (
                math.sqrt(max(gk12, 0.0) / (max(gk168, 0.0) * (12.0 / 168.0) + EPS))
                if (math.isfinite(gk12) and math.isfinite(gk168))
                else math.nan
            )
            _append_capped(b["rv_term_12"], rv_term_12, 60)
            _append_capped(b["gk_term_12"], gk_term_12, 60)

            rv12_pmin48 = (
                _win_min(b["rv_term_12"][:-12], 48, 24) if len(b["rv_term_12"]) > 12 else math.nan
            )
            gk12_pmin48 = (
                _win_min(b["gk_term_12"][:-12], 48, 24) if len(b["gk_term_12"]) > 12 else math.nan
            )

            hi12 = _win_max(b["high"], 12, 12)
            lo12 = _win_min(b["low"], 12, 12)
            clv12 = (
                (2.0 * c_v - hi12 - lo12) / (hi12 - lo12 + EPS)
                if (math.isfinite(c_v) and math.isfinite(hi12) and math.isfinite(lo12))
                else math.nan
            )
            ret12 = (
                (b["log_c"][-1] - b["log_c"][-13])
                if (len(b["log_c"]) >= 13 and math.isfinite(b["log_c"][-1]) and math.isfinite(b["log_c"][-13]))
                else math.nan
            )
            abs_r1_12 = _win_sum(
                [abs(x) if math.isfinite(x) else math.nan for x in b["r1"][-12:]], 12, 12
            )
            er12 = (
                abs(ret12) / (abs_r1_12 + EPS)
                if (math.isfinite(ret12) and math.isfinite(abs_r1_12))
                else math.nan
            )

            ret_14d = (
                (b["log_c"][-1] - b["log_c"][-337])
                if (len(b["log_c"]) >= 337 and math.isfinite(b["log_c"][-1]) and math.isfinite(b["log_c"][-337]))
                else math.nan
            )
            ret_30d = (
                (b["log_c"][-1] - b["log_c"][-721])
                if (len(b["log_c"]) >= 721 and math.isfinite(b["log_c"][-1]) and math.isfinite(b["log_c"][-721]))
                else math.nan
            )
            if math.isfinite(ret_14d) and math.isfinite(ret_30d):
                a2_reg = 1 if (ret_14d > 0.0 and ret_30d > 0.0) else (-1 if (ret_14d < 0.0 and ret_30d < 0.0) else 0)
            else:
                a2_reg = 0

            prem_24h = _win_mean(b["prem_mean"], 24, 12)
            prem_pass = (not math.isfinite(prem_24h)) or (prem_24h > -5.0 * 1e-4)

            # B2 Crisis features
            lo_prev_72 = (
                _win_min(b["low"][:-1], 72, 72) if len(b["low"]) >= 73 else math.nan
            )
            up_24 = _win_sum(b["up_rv_5m"], 24, 12)
            dn_24 = _win_sum(b["dn_rv_5m"], 24, 12)
            rsj_24h = (
                (up_24 - dn_24) / (up_24 + dn_24 + EPS)
                if (math.isfinite(up_24) and math.isfinite(dn_24))
                else math.nan
            )
            rv_base = _win_mean(b["rv_5m"], 168, 72)
            dn_mean_24 = _win_mean(b["dn_rv_5m"], 24, 12)
            dn_rat_24h = (
                dn_mean_24 / (rv_base + EPS)
                if (math.isfinite(dn_mean_24) and math.isfinite(rv_base))
                else math.nan
            )
            qvol_24h = _win_mean(b["qvol"], 24, 12)

            # B3 Microstructure features
            q168_med = _win_median(b["qvol_pos"], 168, 72)
            q24_med = _win_median(b["qvol_pos"], 24, 12)
            liq_ok_b3 = (
                math.isfinite(q168_med)
                and q168_med >= 10_000_000.0
                and math.isfinite(q24_med)
                and q24_med >= 8_000_000.0
                and math.isfinite(qvol_pos_v)
                and qvol_pos_v >= 5_000_000.0
            )

            am_12 = _win_mean(b["amihud"], 12, 12)
            am_168 = _win_mean(b["amihud"], 168, 72)
            am_rel = (
                am_12 / (am_168 + EPS)
                if (math.isfinite(am_12) and math.isfinite(am_168))
                else math.nan
            )
            qvol_base = _win_mean(b["qvol_pos"], 168, 72)
            qflow_sum = _win_sum(b["qflow_1h"], 12, 12)
            qflow = (
                qflow_sum / (qvol_base + EPS)
                if (math.isfinite(qflow_sum) and math.isfinite(qvol_base))
                else math.nan
            )

            rv_mean_12 = _win_mean(b["rv_5m"], 12, 12)
            rv_rel = (
                rv_mean_12 / (rv_base + EPS)
                if (math.isfinite(rv_mean_12) and math.isfinite(rv_base))
                else math.nan
            )
            rv_max_12 = _win_max(b["rv_5m"], 12, 12)
            rv_burst = (
                rv_max_12 / (rv_mean_12 + EPS)
                if (math.isfinite(rv_max_12) and math.isfinite(rv_mean_12))
                else math.nan
            )
            tb_diff = [
                (tb - ts) if (math.isfinite(tb) and math.isfinite(ts)) else math.nan
                for tb, ts in zip(b["tbuy"], b["tsell"], strict=True)
            ]
            tb_sum = [
                (tb + ts) if (math.isfinite(tb) and math.isfinite(ts)) else math.nan
                for tb, ts in zip(b["tbuy"], b["tsell"], strict=True)
            ]
            p_imb_n = _win_sum(tb_diff, 12, 12)
            p_imb_d = _win_sum(tb_sum, 12, 12)
            p_imb = (
                p_imb_n / (p_imb_d + EPS)
                if (math.isfinite(p_imb_n) and math.isfinite(p_imb_d))
                else math.nan
            )

            # Causal 24h ATR (168h rolling mean of 24h True Range) for CatastropheStopSpecV2
            hi24 = _win_max(b["high"], 24, 12)
            lo24 = _win_min(b["low"], 24, 12)
            c24 = b["close"][-25] if len(b["close"]) >= 25 else math.nan
            if math.isfinite(hi24) and math.isfinite(lo24):
                tr24 = hi24 - lo24
                if math.isfinite(c24):
                    tr24 = max(tr24, abs(hi24 - c24), abs(lo24 - c24))
            else:
                tr24 = math.nan
            _append_capped(b["tr24"], tr24, 168)
            atr_24h_val = _win_mean(b["tr24"], 168, 24)
            if not math.isfinite(atr_24h_val) and math.isfinite(tr24):
                atr_24h_val = tr24
            st["last_atr_24h"][sym] = _enc_float(atr_24h_val) if (math.isfinite(atr_24h_val) and atr_24h_val > 0.0) else None

            feats[sym] = {
                "trad": trad,
                "close": c_v,
                "qvol": qv_v,
                "qvol_pos": qvol_pos_v,
                "vol_7d_48": vol_7d_48,
                "vol_7d_72": vol_7d_72,
                "vol_7d_72_fin": math.isfinite(vol_7d_72_raw),
                "rv_term_12": rv_term_12,
                "gk_term_12": gk_term_12,
                "rv12_pmin48": rv12_pmin48,
                "gk12_pmin48": gk12_pmin48,
                "clv12": clv12,
                "ret12": ret12,
                "er12": er12,
                "a2_reg": a2_reg,
                "prem_pass": prem_pass,
                "lo_prev_72": lo_prev_72,
                "rsj_24h": rsj_24h,
                "dn_rat_24h": dn_rat_24h,
                "qvol_24h": qvol_24h,
                "liq_ok_b3": liq_ok_b3,
                "am_rel": am_rel,
                "qflow": qflow,
                "rv_rel": rv_rel,
                "rv_burst": rv_burst,
                "p_imb": p_imb,
            }

        # 2. Evaluate S2 macro risk-off gate causally as-of decision_ms.
        s2_riskoff, s2_degraded, s2_fresh = self._evaluate_s2(st, decision_ms, s2_snapshot)
        n3_long_scale = 0.25 if s2_riskoff else 1.0

        # 3. Advance all selected frozen units (start_idx=168 matches Research exactly).
        sleeve_rows: dict[str, list[float]] = {}
        for uid in self.units:
            row = [0.0] * n_sym
            if t_idx >= 168:
                spec = CANONICAL_UNIT_SPECS[uid]
                unit_syms = [s for s in spec["symbols"] if s in self.sym_to_idx]
                for sym in unit_syms:
                    j = self.sym_to_idx[sym]
                    f = feats[sym]
                    pos = st["unit_pos"][uid][sym]
                    if uid == "PK_B1_SYSA1_N301":
                        quiet = (f["rv12_pmin48"] < 0.78) or (f["gk12_pmin48"] < 0.78)
                        exp = (f["rv_term_12"] > 1.15) and (f["gk_term_12"] > 1.10)
                        l_tr = quiet and exp and (f["ret12"] > 0.0) and (f["er12"] >= 0.42) and (f["clv12"] >= 0.50) and f["trad"]
                        s_tr = quiet and exp and (f["ret12"] < 0.0) and (f["er12"] >= 0.42) and (f["clv12"] <= -0.50) and f["trad"]
                        row[j] = _step_b1_position(
                            pos,
                            tradable=f["trad"],
                            px=f["close"],
                            vol_7d_safe=f["vol_7d_48"],
                            long_trig=l_tr,
                            short_trig=s_tr,
                            hold_hours=168,
                            short_hold_hours=168,
                            per_sym_vol=0.030 / max(len(unit_syms), 1),
                            max_leg_lev=0.80,
                            atr_trail_mult=None,
                            short_trail_mult=None,
                            flatten_first=False,
                            long_entry_scale=n3_long_scale,
                        )
                    elif uid == "PK_B1_S2503_VETO":
                        quiet = (f["rv12_pmin48"] <= 0.78) or (f["gk12_pmin48"] <= 0.78)
                        exp = (f["rv_term_12"] >= 1.15) and (f["gk_term_12"] >= 1.10)
                        l_tr = quiet and exp and (f["ret12"] > 0.0) and (f["er12"] >= 0.42) and (f["clv12"] >= 0.50) and f["trad"] and (f["a2_reg"] >= 0)
                        s_tr = quiet and exp and (f["ret12"] < 0.0) and (f["er12"] >= 0.42) and (f["clv12"] <= -0.50) and f["trad"] and (f["a2_reg"] <= 0) and f["prem_pass"]
                        row[j] = _step_b1_position(
                            pos,
                            tradable=f["trad"],
                            px=f["close"],
                            vol_7d_safe=f["vol_7d_48"],
                            long_trig=l_tr,
                            short_trig=s_tr,
                            hold_hours=168,
                            short_hold_hours=168,
                            per_sym_vol=0.030 / max(len(unit_syms), 1),
                            max_leg_lev=0.80,
                            atr_trail_mult=3.5,
                            short_trail_mult=3.5,
                            flatten_first=False,
                            long_entry_scale=n3_long_scale,
                        )
                    elif uid == "SP1_B2_R2N101_MFE":
                        liq_ok = (
                            math.isfinite(f["qvol_24h"])
                            and f["qvol_24h"] >= 5_000_000.0
                            and math.isfinite(f["qvol"])
                            and f["qvol"] >= 2_000_000.0
                        )
                        s_tr = (
                            f["trad"]
                            and liq_ok
                            and math.isfinite(f["lo_prev_72"])
                            and f["close"] < f["lo_prev_72"]
                            and math.isfinite(f["rsj_24h"])
                            and f["rsj_24h"] <= -0.25
                            and math.isfinite(f["dn_rat_24h"])
                            and f["dn_rat_24h"] >= 0.75
                            and f["prem_pass"]
                        )
                        row[j] = _step_plugin_position(
                            pos,
                            t_ms=decision_ms,
                            tradable=f["trad"],
                            px=f["close"],
                            vol_7d_safe=f["vol_7d_48"],
                            long_trig=False,
                            short_trig=s_tr,
                            long_rev=False,
                            short_rev=s_tr,
                            hold_hours=72,
                            per_sym_vol=0.030 / len(unit_syms),
                            max_leg_lev=0.50,
                            min_leg_lev=0.0,
                            mfe_arm_vol=1.5,
                            lock_trail_vol=0.9,
                            base_trail_vol=2.2,
                            flatten_first=False,
                            allow_same_bar_reentry=False,
                        )
                    elif uid == "SP1_B3_R2N202_ES_LIQ":
                        raw_trad = (
                            f["trad"]
                            and math.isfinite(f["qvol_pos"])
                            and math.isfinite(f["am_rel"])
                            and math.isfinite(f["qflow"])
                            and math.isfinite(f["ret12"])
                            and f["vol_7d_72_fin"]
                        )
                        filt_ok = f["am_rel"] <= 0.70
                        l_raw = raw_trad and filt_ok and (f["qflow"] >= 0.85) and (f["ret12"] > 0.0)
                        s_raw = raw_trad and filt_ok and (f["qflow"] <= -0.85) and (f["ret12"] < 0.0)
                        row[j] = _step_plugin_position(
                            pos,
                            t_ms=decision_ms,
                            tradable=f["trad"],
                            px=f["close"],
                            vol_7d_safe=f["vol_7d_72"],
                            long_trig=l_raw and f["liq_ok_b3"],
                            short_trig=s_raw and f["liq_ok_b3"],
                            long_rev=l_raw,
                            short_rev=s_raw,
                            hold_hours=48,
                            per_sym_vol=0.012,
                            max_leg_lev=0.45,
                            min_leg_lev=0.25,
                            mfe_arm_vol=None,
                            lock_trail_vol=None,
                            base_trail_vol=None,
                            flatten_first=True,
                            allow_same_bar_reentry=False,
                        )
                    else:  # SP1_B3_R2N201_3M_H42 or SP1_B3_R2N201_ES_REG
                        raw_trad = (
                            f["trad"]
                            and math.isfinite(f["rv_rel"])
                            and math.isfinite(f["rv_burst"])
                            and math.isfinite(f["p_imb"])
                            and math.isfinite(f["ret12"])
                            and f["vol_7d_72_fin"]
                        )
                        rv_ok = (f["rv_rel"] >= 1.40) and (f["rv_burst"] <= 3.50)
                        l_raw = raw_trad and rv_ok and (f["p_imb"] >= 0.035) and (f["ret12"] > 0.0) and (f["a2_reg"] != 0)
                        s_raw = raw_trad and rv_ok and (f["p_imb"] <= -0.035) and (f["ret12"] < 0.0) and (f["a2_reg"] != 0)
                        row[j] = _step_plugin_position(
                            pos,
                            t_ms=decision_ms,
                            tradable=f["trad"],
                            px=f["close"],
                            vol_7d_safe=f["vol_7d_72"],
                            long_trig=l_raw and f["liq_ok_b3"],
                            short_trig=s_raw and f["liq_ok_b3"],
                            long_rev=l_raw,
                            short_rev=s_raw,
                            hold_hours=42,
                            per_sym_vol=0.012,
                            max_leg_lev=0.45,
                            min_leg_lev=0.25,
                            mfe_arm_vol=None,
                            lock_trail_vol=None,
                            base_trail_vol=None,
                            flatten_first=True,
                            allow_same_bar_reentry=False,
                        )
            sleeve_rows[uid] = row

        # 4. Combine sleeves according to portfolio architecture.
        raw_net = [0.0] * n_sym
        shares_diag: dict[str, str] = {}
        if self.eff_base == "static_ew":
            w_each = self.gross_scale / len(self.units)
            for uid in self.units:
                for j in range(n_sym):
                    raw_net[j] += w_each * sleeve_rows[uid][j]
        elif self.eff_base == "barbell":
            for uid in self.units:
                eff_w = self.gross_scale * self.allocations[uid]
                for j in range(n_sym):
                    raw_net[j] += eff_w * sleeve_rows[uid][j]
        else:  # risk_budget (strictly causal 1-bar-lagged trailing RV weighting)
            sleeve_vols: list[float] = []
            for uid in self.units:
                # 1-bar shift: compute std BEFORE appending current bar's hp[t].
                hp_buf = st["hp_buf"][uid]
                rv_val = _win_std(hp_buf, self.vol_lookback_hours, self.vol_min_periods)
                if not math.isfinite(rv_val):
                    rv_val = self.vol_default
                rv_val = max(rv_val, self.vol_floor)
                sleeve_vols.append(rv_val)

                # Now append hp[t] = sum_j(prev_sleeve_w[j] * bret[j]) for bar t+1.
                prev_w = st["prev_sleeve_w"][uid]
                hp_t = 0.0 if t_idx == 0 else math.fsum(prev_w[j] * bret_row[j] for j in range(n_sym))
                _append_capped(hp_buf, hp_t, self.vol_lookback_hours)
                st["prev_sleeve_w"][uid] = list(sleeve_rows[uid])

            raw_net, shares = compute_risk_budget_allocation_row(
                self.units,
                [sleeve_rows[uid] for uid in self.units],
                sleeve_vols,
                self.risk_budgets,
                gross_scale=self.gross_scale,
                enforce_caps=self.enforce_satellite_caps,
            )
            for k, uid in enumerate(self.units):
                shares_diag[uid] = format_canonical_decimal(Decimal(f"{shares[k]:.6f}")) or "0"

        # 5. Optional regime_derisk causal RV shock scaler.
        derisk_scaler = 1.0
        if self.architecture == "regime_derisk":
            scale_fac = float(self.derisk_short_hours) / float(self.derisk_long_hours)
            min_s = max(24, self.derisk_short_hours // 2)
            min_l = max(168, self.derisk_long_hours // 2)
            shifted_vals: list[float] = []
            for sym in self.anchor_symbols:
                prev_r24 = st["derisk_prev_ratio_24"][sym]
                if math.isfinite(prev_r24):
                    shifted_vals.append(prev_r24)
                rv_d = st["sym"][sym]["rv_derisk"]
                rv_s = _win_sum(rv_d, self.derisk_short_hours, min_s)
                rv_l = _win_sum(rv_d, self.derisk_long_hours, min_l)
                ratio = (
                    math.sqrt(max(rv_s, 0.0) / (max(rv_l, 0.0) * scale_fac + EPS))
                    if (math.isfinite(rv_s) and math.isfinite(rv_l))
                    else math.nan
                )
                _append_capped(st["derisk_ratio_buf"][sym], ratio, 24)
                st["derisk_prev_ratio_24"][sym] = _win_mean(st["derisk_ratio_buf"][sym], 24, 12)

            agg_ratio = (math.fsum(shifted_vals) / len(shifted_vals)) if shifted_vals else math.nan
            if math.isfinite(agg_ratio):
                exit_thresh = self.derisk_vol_ratio - self.derisk_hysteresis
                if not st["derisked"] and agg_ratio >= self.derisk_vol_ratio:
                    st["derisked"] = True
                elif st["derisked"] and agg_ratio <= exit_thresh:
                    st["derisked"] = False
                derisk_scaler = self.derisk_scale if st["derisked"] else 1.0
            for j in range(n_sym):
                raw_net[j] *= derisk_scaler

        # 6. Post-netting execution profile + zero-tolerance downward quantization.
        eff_cap = ref_cap_usdt if ref_cap_usdt is not None else self.default_ref_cap
        step_by_j: list[float] = []
        minn_by_j: list[float] = []
        fmap = filter_specs if filter_specs is not None else DEFAULT_FILTER_SPECS
        for sym in self.symbols:
            spec_s = fmap.get(sym) or DEFAULT_FILTER_SPECS.get(sym)
            if spec_s is None:
                step_by_j.append(0.001)
                minn_by_j.append(100.0)
            else:
                step_val = spec_s.get("step_size", spec_s.get("lot_step", Decimal("0.001")))
                minn_val = spec_s.get("min_notional", Decimal("100"))
                step_by_j.append(float(step_val))
                minn_by_j.append(float(minn_val))

        prof = self.execution_profile
        quantized, next_db, next_exec = apply_execution_profile_step(
            self.symbols,
            raw_net,
            close_row,
            st["held_db"],
            st["held_exec"],
            btc_policy=prof.btc_policy,
            deadband_abs=float(prof.deadband_abs),
            deadband_rel=float(prof.deadband_rel),
            max_gross_leverage=prof.max_gross_leverage,
            max_leg_leverage=prof.max_leg_leverage,
            min_notional_aware=prof.min_notional_aware,
            step_round_aware=prof.step_round_aware,
            min_notional_buffer=float(prof.min_notional_buffer),
            ref_cap=float(eff_cap) if eff_cap is not None else None,
            step_by_j=step_by_j,
            minn_by_j=minn_by_j,
            weight_quant=prof.weight_quant,
        )

        st["held_db"] = next_db
        st["held_exec"] = next_exec
        st["bar_count"] = t_idx + 1
        st["last_end_ms"] = int(decision_ms)
        st["last_target_weights"] = {
            s: format_canonical_decimal(quantized[s]) or "0" for s in self.symbols
        }

        gross_dec = sum((abs(w) for w in quantized.values()), ZERO)
        diag = {
            "bar_count": st["bar_count"],
            "last_end_ms": st["last_end_ms"],
            "gross_leverage": format_canonical_decimal(gross_dec) or "0",
            "s2_riskoff": s2_riskoff,
            "s2_degraded": s2_degraded,
            "s2_series_fresh": s2_fresh,
            "derisk_scaler": format_canonical_decimal(Decimal(repr(derisk_scaler))) or "1",
            "sleeve_shares": shares_diag,
        }
        return quantized, diag


__all__ = [
    "CANONICAL_SATELLITE_CAPS",
    "CANONICAL_UNIT_SPECS",
    "DEFAULT_CATASTROPHE_STOP_V4",
    "DEFAULT_FILTER_SPECS",
    "EPS",
    "ETH_SOL",
    "EXPORTABLE_PORTFOLIO_PRESETS",
    "FROZEN_UNIT_SPECS_V4",
    "HOLD_PORTFOLIO_IDS",
    "MAJORS_3",
    "TA2_3M_UNIT_ID",
    "TA2_3M_UNIT_SPEC_V4",
    "TA2_ES_UNIT_ID",
    "UNITS_3M_5SLEEVE",
    "BarFeaturesInput",
    "SP2PortfolioEngine",
    "aggregate_5m_bars_for_hour",
    "apply_execution_profile_step",
    "build_preset_parameters",
    "canonical_unit_specs_as_float",
    "compute_gk_from_ohlc",
    "compute_risk_budget_allocation_row",
    "enforce_row_leverage_caps",
    "format_feature_decimal_lossless",
    "quantize_row_down_zero_tolerance",
]
