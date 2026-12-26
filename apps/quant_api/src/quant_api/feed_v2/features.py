"""Causal 5m->1h feature aggregators (exact 0.0 ULP Kahan float64 parity with studio_ref_panel_v2)."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from typing import Any

from quant_core.plugins.sp2_portfolio_core import EPS as _FLOAT_EPS
from quant_core.plugins.sp2_portfolio_core import compute_gk_from_ohlc
from quant_core.portfolio_v2 import HourlyFeatureBarV2
from quant_core.strategy_contracts import require_exact_int
from quant_core.strategy_v2 import (
    ZERO,
    BarV2,
    format_canonical_decimal,
    parse_strict_decimal,
)
from quant_transport.routes import INTERVALS

from ..pilot1_feed import FeedGap
from .parsers import (
    _ABI_MAX_FRAC_QUANT,
    DERIVED_QUANT,
    FIVE_MIN_MS,
    ONE_HOUR_MS,
    _parse_binance_decimal,
)


def _quant_derived(value: Decimal) -> Decimal:
    q = value.quantize(DERIVED_QUANT, rounding=ROUND_HALF_EVEN)
    return ZERO if q == ZERO else q


def _kahan_sum(values: Sequence[float]) -> float:
    """IEEE-754 float64 Kahan compensated sum matching studio_ref_panel_v2 groupby().sum() bit-for-bit."""
    total = 0.0
    comp = 0.0
    for val in values:
        y = val - comp
        t = total + y
        comp = (t - total) - y
        total = t
    return total


def _float_to_abi_decimal(value: float) -> Decimal:
    """Convert finite IEEE-754 float64 to a lossless ABI-V4 fixed-point Decimal (<= 24 decimals).

    Preserves exact ``float(Decimal(format_canonical_decimal(d))) == value`` bit-for-bit for all
    values whose shortest decimal representation has <= 24 fractional digits, and rounds sub-1e-24
    tails cleanly onto ``_ABI_MAX_FRAC_QUANT`` so ``strategy_v2.DECIMAL_STR_RE`` always holds.
    """
    if not math.isfinite(value):
        raise ValueError(f"NON_FINITE_FLOAT:{value!r}")
    if value == 0.0:
        return ZERO
    dec = Decimal(repr(value))
    exp = dec.as_tuple().exponent
    if isinstance(exp, int) and exp < -24:
        dec = dec.quantize(_ABI_MAX_FRAC_QUANT, rounding=ROUND_HALF_EVEN)
    if dec == ZERO:
        return ZERO
    rendered = format_canonical_decimal(dec)
    assert rendered is not None
    return Decimal(rendered)


def _fast_positive_decimal(value: Any, field_name: str) -> Decimal:
    if type(value) is Decimal and value.is_finite() and value > ZERO:
        return value
    parsed = parse_strict_decimal(value, field_name, positive=True)
    assert parsed is not None
    return parsed


def _extract_bar_fields(
    bar: Mapping[str, Any] | BarV2 | HourlyFeatureBarV2,
) -> tuple[int, int, Decimal]:
    if type(bar) is dict or isinstance(bar, Mapping):
        open_ms = bar["open_ms"]
        end_ms = bar["end_ms"]
        raw_close = bar["close"]
    else:
        open_ms = bar.open_ms
        end_ms = bar.end_ms
        raw_close = bar.close
    close = _fast_positive_decimal(raw_close, "bar.close")
    if type(open_ms) is int and open_ms >= 0 and type(end_ms) is int and end_ms >= 1:
        return open_ms, end_ms, close
    return (
        require_exact_int(open_ms, "open_ms", minimum=0),
        require_exact_int(end_ms, "end_ms", minimum=1),
        close,
    )


def compute_hourly_rv_semivariance(
    bars_5m: Sequence[Mapping[str, Any] | BarV2 | HourlyFeatureBarV2],
    *,
    hour_open_ms: int,
    hour_end_ms: int,
    prev_5m_close: Decimal | None = None,
    require_complete: bool = True,
) -> tuple[Decimal, Decimal, Decimal]:
    """Compute causal 5m->1h (rv_5m, up_rv_5m, dn_rv_5m) matching studio_ref_panel_v2 bit-for-bit.

    Uses IEEE-754 float64 ``math.log`` differences and Kahan compensated summation identically
    to ``build_ref_panel_v2.py`` / ``sp2_portfolio_core.aggregate_5m_bars_for_hour``, then
    serializes lossless fixed-point ABI-V4 ``Decimal`` values (zero binary floats exposed):
      ``r_i = math.log(max(close_i, 1e-12)) - math.log(max(close_{i-1}, 1e-12))``
      ``rv_5m = sum(r_i^2)``, ``up_rv_5m = sum(r_i^2 for r_i > 0)``, ``dn_rv_5m = sum(r_i^2 for r_i < 0)``
    """
    require_exact_int(hour_open_ms, "hour_open_ms", minimum=0)
    require_exact_int(hour_end_ms, "hour_end_ms", minimum=1)
    if hour_end_ms - hour_open_ms != ONE_HOUR_MS:
        raise ValueError("INVALID_HOUR_WINDOW")

    parsed_prev = parse_strict_decimal(prev_5m_close, "prev_5m_close", allow_none=True, positive=True)
    explicit_prev = parsed_prev is not None
    in_hour: dict[int, tuple[int, Decimal]] = {}
    pre_open_ms = hour_open_ms - FIVE_MIN_MS

    for bar in bars_5m:
        o_ms, e_ms, close = _extract_bar_fields(bar)
        if e_ms - o_ms != FIVE_MIN_MS:
            raise ValueError("INVALID_5M_BAR_WIDTH")
        if o_ms == pre_open_ms and e_ms == hour_open_ms:
            if not explicit_prev:
                parsed_prev = close
        elif hour_open_ms <= o_ms and e_ms <= hour_end_ms:
            in_hour[o_ms] = (e_ms, close)

    expected_opens = [hour_open_ms + k * FIVE_MIN_MS for k in range(12)]
    if require_complete:
        if len(in_hour) != 12 or any(o not in in_hour for o in expected_opens):
            raise FeedGap(f"INCOMPLETE_5M_WINDOW:{hour_open_ms}:{hour_end_ms}")
        ordered = [(o, in_hour[o][0], in_hour[o][1]) for o in expected_opens]
    else:
        ordered = [(o, in_hour[o][0], in_hour[o][1]) for o in sorted(in_hour)]
        if not ordered:
            raise FeedGap(f"EMPTY_5M_WINDOW:{hour_open_ms}:{hour_end_ms}")

    rv_terms: list[float] = []
    up_terms: list[float] = []
    dn_terms: list[float] = []
    prev_end: int | None = hour_open_ms if parsed_prev is not None else None
    prev_close_f: float | None = float(parsed_prev) if parsed_prev is not None else None
    for o_ms, e_ms, close in ordered:
        close_f = float(close)
        if prev_close_f is not None and prev_end == o_ms:
            ret = math.log(max(close_f, _FLOAT_EPS)) - math.log(max(prev_close_f, _FLOAT_EPS))
            sq = ret * ret
            rv_terms.append(sq)
            up_terms.append(sq if ret > 0.0 else 0.0)
            dn_terms.append(sq if ret < 0.0 else 0.0)
        else:
            rv_terms.append(0.0)
            up_terms.append(0.0)
            dn_terms.append(0.0)
        prev_end = e_ms
        prev_close_f = close_f

    return (
        _float_to_abi_decimal(_kahan_sum(rv_terms)),
        _float_to_abi_decimal(_kahan_sum(up_terms)),
        _float_to_abi_decimal(_kahan_sum(dn_terms)),
    )


def _extract_bar_ohlc_fields(
    bar: Mapping[str, Any] | BarV2 | HourlyFeatureBarV2,
) -> tuple[int, int, Decimal, Decimal, Decimal, Decimal]:
    if type(bar) is dict or isinstance(bar, Mapping):
        open_ms = bar["open_ms"]
        end_ms = bar["end_ms"]
        raw_o, raw_h, raw_l, raw_c = bar["open"], bar["high"], bar["low"], bar["close"]
    else:
        open_ms = bar.open_ms
        end_ms = bar.end_ms
        raw_o, raw_h, raw_l, raw_c = bar.open, bar.high, bar.low, bar.close
    o = _parse_binance_decimal(raw_o, "bar.open", positive=True)
    h = _parse_binance_decimal(raw_h, "bar.high", positive=True)
    low_p = _parse_binance_decimal(raw_l, "bar.low", positive=True)
    c = _parse_binance_decimal(raw_c, "bar.close", positive=True)
    if type(open_ms) is int and open_ms >= 0 and type(end_ms) is int and end_ms >= 1:
        return open_ms, end_ms, o, h, low_p, c
    return (
        require_exact_int(open_ms, "open_ms", minimum=0),
        require_exact_int(end_ms, "end_ms", minimum=1),
        o,
        h,
        low_p,
        c,
    )


def compute_hourly_gk_variance(
    bars_5m: Sequence[Mapping[str, Any] | BarV2 | HourlyFeatureBarV2],
    *,
    hour_open_ms: int,
    hour_end_ms: int,
    require_complete: bool = True,
) -> Decimal:
    """Compute causal 5m->1h Garman-Klass variance (gk_5m) matching studio_ref_panel_v2 bit-for-bit.

    Uses IEEE-754 float64 ``compute_gk_from_ohlc`` and Kahan compensated summation identically
    to ``build_ref_panel_v2.py``, then serializes a lossless fixed-point ABI-V4 ``Decimal``:
      ``hl_i = math.log(max(high_i, 1e-12) / max(low_i, 1e-12))``
      ``co_i = math.log(max(close_i, 1e-12) / max(open_i, 1e-12))``
      ``gk_i = max(0.5 * hl_i^2 - (2 * math.log(2) - 1) * co_i^2, 0.0)``
      ``gk_5m = sum(gk_i for i in 1..12)``

    Deduplicates 5m bars by ``open_ms`` (keeping latest, matching ``build_ref_panel_v2.py``)
    and strictly excludes any prior-hour anchor or forming/future 5m bar.
    """
    require_exact_int(hour_open_ms, "hour_open_ms", minimum=0)
    require_exact_int(hour_end_ms, "hour_end_ms", minimum=1)
    if hour_end_ms - hour_open_ms != ONE_HOUR_MS:
        raise ValueError("INVALID_HOUR_WINDOW")

    in_hour: dict[int, tuple[Decimal, Decimal, Decimal, Decimal]] = {}
    for bar in bars_5m:
        o_ms, e_ms, o, h, low_p, c = _extract_bar_ohlc_fields(bar)
        if e_ms - o_ms != FIVE_MIN_MS:
            raise ValueError("INVALID_5M_BAR_WIDTH")
        if hour_open_ms <= o_ms and e_ms <= hour_end_ms:
            in_hour[o_ms] = (o, h, low_p, c)

    expected_opens = [hour_open_ms + k * FIVE_MIN_MS for k in range(12)]
    if require_complete:
        if len(in_hour) != 12 or any(o not in in_hour for o in expected_opens):
            raise FeedGap(f"INCOMPLETE_5M_WINDOW:{hour_open_ms}:{hour_end_ms}")
        ordered = [in_hour[o] for o in expected_opens]
    else:
        ordered = [in_hour[o] for o in sorted(in_hour)]
        if not ordered:
            raise FeedGap(f"EMPTY_5M_WINDOW:{hour_open_ms}:{hour_end_ms}")

    gk_terms = [
        compute_gk_from_ohlc(float(o), float(h), float(low_p), float(c))
        for o, h, low_p, c in ordered
    ]
    return _float_to_abi_decimal(_kahan_sum(gk_terms))


def compute_hourly_prem_mean(
    prem_points: Sequence[tuple[int, int, Decimal]],
    *,
    hour_open_ms: int,
    hour_end_ms: int,
    interval: str = "5m",
    require_complete: bool = True,
) -> Decimal | None:
    """Compute causal hourly ``prem_mean`` from completed 5m or 1h premiumIndexKlines."""
    require_exact_int(hour_open_ms, "hour_open_ms", minimum=0)
    require_exact_int(hour_end_ms, "hour_end_ms", minimum=1)
    if hour_end_ms - hour_open_ms != ONE_HOUR_MS:
        raise ValueError("INVALID_HOUR_WINDOW")
    if interval not in ("5m", "1h"):
        raise ValueError(f"UNSUPPORTED_PREMIUM_INTERVAL:{interval}")

    width = INTERVALS[interval]
    expected_count = ONE_HOUR_MS // width
    in_hour: dict[int, Decimal] = {}
    for o_ms, e_ms, close in prem_points:
        if e_ms - o_ms != width:
            raise ValueError("INVALID_PREMIUM_WIDTH")
        if hour_open_ms <= o_ms and e_ms <= hour_end_ms:
            val = parse_strict_decimal(close, "premium.close")
            assert val is not None
            in_hour[o_ms] = val

    if require_complete:
        expected_opens = [hour_open_ms + k * width for k in range(expected_count)]
        if len(in_hour) != expected_count or any(o not in in_hour for o in expected_opens):
            raise FeedGap(f"INCOMPLETE_PREMIUM_WINDOW:{interval}:{hour_open_ms}:{hour_end_ms}")
    elif not in_hour:
        return None

    with localcontext() as ctx:
        ctx.prec = 40
        mean_val = sum(in_hour.values(), ZERO) / Decimal(len(in_hour))
    return _quant_derived(mean_val)
