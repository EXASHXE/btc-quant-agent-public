"""Pure-stdlib mathematical, rolling-window, codec, and quantization primitives for SP2 (ABI-V4).

100% pure Python stdlib + quant_core internal imports ONLY:
- Zero third-party imports (no numpy, pandas, pyarrow).
- Zero quant_research imports.
- Zero filesystem, network, or wall-clock I/O.
"""

from __future__ import annotations

import base64
import itertools
import math
import struct
from collections.abc import Mapping, Sequence
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from typing import Any

from ...portfolio_v2 import (
    DEFAULT_MAX_GROSS_LEVERAGE,
    DEFAULT_MAX_LEG_LEVERAGE,
    WEIGHT_QUANT,
    quantize_portfolio_weights_down,
)
from ...strategy_contracts import StrategyContractError, require_contract, require_symbol
from ...strategy_v2 import DECIMAL_STR_RE, ZERO, parse_strict_decimal

EPS: float = 1e-12
DEC_EPS: Decimal = Decimal("1e-12")
DEC_MIN_AVAIL: Decimal = Decimal("1e-6")
QUANT_24: Decimal = Decimal("0.000000000000000000000001")
SQRT_24: float = math.sqrt(24.0)
GK_HL: float = 0.5
GK_CO: float = 2.0 * math.log(2.0) - 1.0
FIVE_MIN_MS: int = 300_000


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


def enc_float(val: float) -> str | None:
    if not math.isfinite(val):
        return None
    if val == 0.0:
        return "0"
    return repr(val)


def dec_float(val: object) -> float:
    if val is None:
        return math.nan
    t = type(val)
    if t is str:
        try:
            fv = float(val)
        except ValueError as exc:
            raise StrategyContractError("INVALID_ENCODED_NUMBER", repr(val)) from exc
    elif t is int:
        fv = float(val)
    elif isinstance(val, Decimal):
        if not val.is_finite():
            raise StrategyContractError("NON_FINITE_ENCODED_NUMBER", repr(val))
        fv = float(val)
    else:
        raise StrategyContractError("INVALID_ENCODED_NUMBER", repr(val))
    if not math.isfinite(fv):
        raise StrategyContractError("NON_FINITE_ENCODED_NUMBER", repr(val))
    return 0.0 if fv == 0.0 else fv


_PACKED_F64_PREFIX: str = "f64le:"


def enc_buf(buf: Sequence[float]) -> list[str | None]:
    _isfinite = math.isfinite
    _repr = repr
    return ["0" if v == 0.0 else (_repr(v) if _isfinite(v) else None) for v in buf]


def dec_buf(raw: Sequence[object]) -> list[float]:
    _nan = math.nan
    _isfinite = math.isfinite
    _float = float
    out: list[float] = []
    append = out.append
    for v in raw:
        if v is None:
            append(_nan)
        elif type(v) is str:
            try:
                fv = _float(v)
            except ValueError as exc:
                raise StrategyContractError("INVALID_ENCODED_NUMBER", repr(v)) from exc
            if not _isfinite(fv):
                raise StrategyContractError("NON_FINITE_ENCODED_NUMBER", repr(v))
            append(0.0 if fv == 0.0 else fv)
        else:
            append(dec_float(v))
    return out


def enc_packed_buf(buf: Sequence[float], *, assume_canonical: bool = False) -> str:
    """Losslessly pack a float64 rolling buffer into a canonical IEEE-754 little-endian base64 str.

    Canonicalizes ``-0.0`` -> ``+0.0`` and non-finite values -> canonical ``math.nan`` so
    round-trips match ``enc_buf``/``dec_buf`` bit-for-bit while avoiding O(N) Python object graphs
    in ``StrategyStateV2.payload`` and ``freeze_value``. When ``assume_canonical=True`` (buffers
    maintained via ``append_capped``/``dec_packed_buf``), packs directly in C via ``struct.pack``.
    """
    n = len(buf)
    if n == 0:
        return _PACKED_F64_PREFIX
    if assume_canonical:
        raw = struct.pack(f"<{n}d", *buf)
    else:
        _isfinite = math.isfinite
        _nan = math.nan
        canon = [0.0 if v == 0.0 else (v if _isfinite(v) else _nan) for v in buf]
        raw = struct.pack(f"<{n}d", *canon)
    return _PACKED_F64_PREFIX + base64.b64encode(raw).decode("ascii")


def dec_packed_buf(raw: object) -> list[float]:
    """Decode a packed ``f64le:`` base64 buffer or legacy string-list buffer into ``list[float]``."""
    if type(raw) is str:
        if not raw.startswith(_PACKED_F64_PREFIX):
            raise StrategyContractError("INVALID_PACKED_BUFFER_PREFIX", raw[:16])
        payload_b64 = raw[len(_PACKED_F64_PREFIX) :]
        if not payload_b64:
            return []
        try:
            raw_bytes = base64.b64decode(payload_b64, validate=True)
        except ValueError as exc:
            raise StrategyContractError("INVALID_PACKED_BUFFER_B64", str(exc)) from exc
        if len(raw_bytes) % 8 != 0:
            raise StrategyContractError("INVALID_PACKED_BUFFER_LEN", str(len(raw_bytes)))
        n = len(raw_bytes) // 8
        vals = list(struct.unpack(f"<{n}d", raw_bytes))
        if any(map(math.isinf, vals)):
            raise StrategyContractError("NON_FINITE_ENCODED_NUMBER", "packed_buffer_inf")
        return vals
    if isinstance(raw, Sequence):
        return dec_buf(raw)
    raise StrategyContractError("INVALID_ENCODED_BUFFER", type(raw).__name__)


def append_capped(buf: list[float], val: float, maxlen: int) -> None:
    buf.append(0.0 if val == 0.0 else (val if math.isfinite(val) else math.nan))
    if len(buf) > maxlen:
        del buf[: len(buf) - maxlen]


def to_exact_decimal(val: Decimal | float | str, field_name: str) -> Decimal:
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


# ---------------------------------------------------------------------------
# Pure-Stdlib Rolling Operators (Exact Causal Semantics Matching Pandas/NumPy)
# ---------------------------------------------------------------------------


def win_sum(buf: Sequence[float], w: int, min_p: int) -> float:
    seg = buf[-w:] if len(buf) > w else buf
    fin = list(filter(math.isfinite, seg))
    if len(fin) < min_p:
        return math.nan
    return math.fsum(fin)


def win_mean(buf: Sequence[float], w: int, min_p: int) -> float:
    seg = buf[-w:] if len(buf) > w else buf
    fin = list(filter(math.isfinite, seg))
    n = len(fin)
    if n < min_p:
        return math.nan
    return math.fsum(fin) / n


def win_min(buf: Sequence[float], w: int, min_p: int) -> float:
    seg = buf[-w:] if len(buf) > w else buf
    fin = list(filter(math.isfinite, seg))
    if len(fin) < min_p:
        return math.nan
    return min(fin)


def win_max(buf: Sequence[float], w: int, min_p: int) -> float:
    seg = buf[-w:] if len(buf) > w else buf
    fin = list(filter(math.isfinite, seg))
    if len(fin) < min_p:
        return math.nan
    return max(fin)


def win_median(buf: Sequence[float], w: int, min_p: int) -> float:
    seg = buf[-w:] if len(buf) > w else buf
    fin = list(filter(math.isfinite, seg))
    n = len(fin)
    if n < min_p:
        return math.nan
    fin.sort()
    mid = n // 2
    if n % 2 == 1:
        return fin[mid]
    return 0.5 * (fin[mid - 1] + fin[mid])


def win_std(buf: Sequence[float], w: int, min_p: int) -> float:
    """Two-pass exact sample standard deviation (ddof=1) over finite values in window."""
    seg = buf[-w:] if len(buf) > w else buf
    fin = list(filter(math.isfinite, seg))
    n = len(fin)
    if n < min_p or n < 2:
        return math.nan
    mean = math.fsum(fin) / n
    ss = math.fsum([(v - mean) * (v - mean) for v in fin])
    return math.sqrt(max(0.0, ss / (n - 1)))


# ---------------------------------------------------------------------------
# High-Frequency 5m -> 1h Realized Variance & Garman-Klass Aggregation
# ---------------------------------------------------------------------------


def compute_gk_from_ohlc(o: float, h: float, low_p: float, c: float) -> float:
    if not (o > 0.0 and h > 0.0 and low_p > 0.0 and c > 0.0):
        return math.nan
    hl = math.log(max(h, EPS) / max(low_p, EPS))
    co = math.log(max(c, EPS) / max(o, EPS))
    return max(GK_HL * hl * hl - GK_CO * co * co, 0.0)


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


def kahan_add(acc: float, comp: float, val: float) -> tuple[float, float]:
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
    anchor_oms = hour_open_ms - FIVE_MIN_MS

    in_hour: list[tuple[int, Any]] = []
    anchor_bar: Any = None
    for b in bars_5m:
        oms = int(_bar5_field(b, "open_ms"))
        ems = int(_bar5_field(b, "end_ms", "close_ms"))
        if oms == anchor_oms and ems <= hour_open_ms:
            anchor_bar = b
        elif oms >= hour_open_ms and ems <= hour_end_ms:
            in_hour.append((oms, b))

    if anchor_bar is not None and (
        last_oms is None or last_oms != anchor_oms or not math.isfinite(last_c) or last_c <= 0.0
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
        if (
            last_oms is not None
            and (oms - last_oms) == FIVE_MIN_MS
            and math.isfinite(last_c)
            and last_c > 0.0
        ):
            r5 = math.log(max(c5, EPS)) - math.log(max(last_c, EPS))
        else:
            r5 = 0.0
        rv5 = r5 * r5
        rv_sum, rv_comp = kahan_add(rv_sum, rv_comp, rv5)
        up_sum, up_comp = kahan_add(up_sum, up_comp, rv5 if r5 > 0.0 else 0.0)
        dn_sum, dn_comp = kahan_add(dn_sum, dn_comp, rv5 if r5 < 0.0 else 0.0)
        gk_sum, gk_comp = kahan_add(gk_sum, gk_comp, compute_gk_from_ohlc(o5, h5, l5, c5))
        last_oms = oms
        last_c = c5
        count += 1
    if count == 0:
        return math.nan, math.nan, math.nan, math.nan, last_oms, last_c
    return rv_sum, up_sum, dn_sum, gk_sum, last_oms, last_c


# ---------------------------------------------------------------------------
# Zero-Tolerance Downward Quantization & Leverage Cap Enforcement
# ---------------------------------------------------------------------------


def worst_float64_gross(abs_vals: Sequence[float], max_gross: float) -> float:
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
        for seq in (
            abs_vals,
            reversed(abs_vals),
            sorted(abs_vals),
            sorted(abs_vals, reverse=True),
        ):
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

    while worst_float64_gross([abs(float(v)) for v in quantized.values()], m_gross_f) > m_gross_f:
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
    """Enforce zero-tolerance per-leg and gross leverage caps (ROUND_FLOOR lot/min-notional)."""
    n = len(cand)
    row = [
        max(-max_leg, min(max_leg, float(v))) if math.isfinite(float(v)) else 0.0 for v in cand
    ]
    prev_clean = [float(v) if math.isfinite(float(v)) else 0.0 for v in prev_held]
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
        fillable = (not min_notional_aware or q_notional >= min_exec) and (
            not step_round_aware or (steps >= 1 and q_notional >= min_n * buf)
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
    gross = worst_float64_gross([abs(v) for v in row], max_gross)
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

    gross = worst_float64_gross([abs(v) for v in row], max_gross)
    if gross <= max_gross:
        return row

    # Priority 2: Proportionally scale all remaining non-zero legs down to max_gross.
    scale = max_gross / max(gross, EPS)
    for j in range(n):
        if abs(row[j]) <= 1e-12:
            continue
        row[j] = _quantize_down(row[j] * scale, j, 0.0)

    # Final deterministic safety loop guaranteeing worst-order sum(|row|) <= max_gross.
    while True:
        worst_gross = worst_float64_gross([abs(v) for v in row], max_gross)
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


__all__ = [
    "DEC_EPS",
    "DEC_MIN_AVAIL",
    "EPS",
    "FIVE_MIN_MS",
    "GK_CO",
    "GK_HL",
    "QUANT_24",
    "SQRT_24",
    "aggregate_5m_bars_for_hour",
    "append_capped",
    "compute_gk_from_ohlc",
    "dec_buf",
    "dec_float",
    "dec_packed_buf",
    "enc_buf",
    "enc_float",
    "enc_packed_buf",
    "enforce_row_leverage_caps",
    "format_feature_decimal_lossless",
    "kahan_add",
    "quantize_row_down_zero_tolerance",
    "to_exact_decimal",
    "win_max",
    "win_mean",
    "win_median",
    "win_min",
    "win_std",
    "win_sum",
    "worst_float64_gross",
]
