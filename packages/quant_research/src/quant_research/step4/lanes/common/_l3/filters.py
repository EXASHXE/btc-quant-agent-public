"""Decimal quantization, market filter validation, and UTC 5m slot scheduling helpers."""

from __future__ import annotations

from decimal import ROUND_DOWN, ROUND_FLOOR, Decimal
from typing import Any

from ....dev_loader import DEV_CUTOFF_MS
from ..eval_harness import FIVE_MIN_MS


def _floor_to_step(qty: float, step_size: float) -> float:
    """Floor quantity to an exact multiple of step_size without float rounding artifacts."""
    if qty <= 0.0 or step_size <= 0.0:
        return 0.0
    d_qty = Decimal(f"{qty:.12f}")
    d_step = Decimal(f"{step_size:.12f}")
    units = (d_qty / d_step).to_integral_value(rounding=ROUND_FLOOR)
    return float(units * d_step)


def _to_dec(value: float | str | Decimal) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _dec_floor_abs_toward_zero(signed_qty: Decimal, step_size: Decimal) -> Decimal:
    """Round signed target quantity toward zero on an exact Decimal step grid."""
    if signed_qty == 0 or step_size <= 0:
        return Decimal("0")
    sign = Decimal("1") if signed_qty > 0 else Decimal("-1")
    steps = (abs(signed_qty) / step_size).to_integral_value(rounding=ROUND_DOWN)
    return sign * steps * step_size


def _dec_round_tick(price: Decimal, tick_size: Decimal) -> Decimal:
    if tick_size <= 0:
        return price
    steps = (price / tick_size).to_integral_value(rounding=ROUND_DOWN)
    return steps * tick_size


def first_slot_strictly_after(release_ms: int) -> int:
    """Return the first scheduled UTC 5m grid open strictly greater than release_ms."""
    return ((int(release_ms) // FIVE_MIN_MS) + 1) * FIVE_MIN_MS


def can_complete_before_end(
    decision_ms: int,
    *,
    latency_ms: int = 0,
    hold_ms: int = 0,
    authorized_end_ms: int = DEV_CUTOFF_MS,
) -> bool:
    """Ex-ante calendar check that entry, hold, terminal exit slot, and bar availability < end."""
    cap = min(int(authorized_end_ms), DEV_CUTOFF_MS)
    entry_rel = int(decision_ms) + max(0, int(latency_ms))
    entry_slot = first_slot_strictly_after(entry_rel)
    if entry_slot + FIVE_MIN_MS >= cap:
        return False
    exit_dec = entry_slot + max(0, int(hold_ms))
    exit_rel = exit_dec + max(0, int(latency_ms))
    exit_slot = first_slot_strictly_after(exit_rel)
    return (exit_slot + FIVE_MIN_MS) < cap


def quantize_target(d_cur: Decimal, d_raw_tgt: Decimal, ref_px: float, rule: Any) -> tuple[Decimal, Decimal, bool]:
    """Quantize remaining signed inventory before testing reduction dust."""
    d_rnd_tgt = _dec_floor_abs_toward_zero(d_raw_tgt, rule.step_size)

    # Dust residual treatment on trims/reductions.
    is_same_sign_reduce = (
        d_cur != 0
        and d_rnd_tgt != 0
        and ((d_cur > 0 and d_rnd_tgt > 0) or (d_cur < 0 and d_rnd_tgt < 0))
        and abs(d_rnd_tgt) < abs(d_cur)
    )
    d_ref = _to_dec(f"{(ref_px):.12f}")
    if rule.price_ref_convention == "tick_rounded_known_close" and d_ref > 0:
        d_ref = _dec_round_tick(d_ref, rule.tick_size)

    if (
        is_same_sign_reduce
        and (
            abs(d_rnd_tgt) < rule.min_qty
            or (
                d_ref > 0
                and abs(d_rnd_tgt) * rule.contract_multiplier * d_ref
                < rule.min_notional
            )
        )
    ) or (
        d_cur != 0
        and d_raw_tgt != 0
        and d_rnd_tgt == 0
        and ((d_cur > 0 and d_raw_tgt > 0) or (d_cur < 0 and d_raw_tgt < 0))
    ):
        return d_rnd_tgt, d_ref, True
    return d_rnd_tgt, d_ref, False


def target_filter(d_cur: Decimal, d_rnd_tgt: Decimal, d_ref: Decimal, rule: Any) -> str | None:
    """Validate an already quantized signed target against execution filters."""
    abs_d_delta = abs(d_rnd_tgt - d_cur)
    is_reduce_only = (
        d_cur != 0
        and (
            d_rnd_tgt == 0
            or (
                ((d_cur > 0 and d_rnd_tgt > 0) or (d_cur < 0 and d_rnd_tgt < 0))
                and abs(d_rnd_tgt) < abs(d_cur)
            )
        )
    )
    skip_reason: str | None = None
    if abs_d_delta == 0:
        skip_reason = "rounded_to_zero_delta"
    elif abs_d_delta < rule.min_qty and not (is_reduce_only and d_rnd_tgt == 0):
        skip_reason = "below_min_qty"
    elif abs_d_delta > rule.max_qty:
        skip_reason = "above_max_qty"
    elif (
        d_ref > 0
        and (abs_d_delta * rule.contract_multiplier * d_ref) < rule.min_notional
        and not (is_reduce_only and rule.reduce_only_bypasses_min_notional)
    ):
        skip_reason = "below_min_notional"

    return skip_reason


__all__ = [
    "_dec_floor_abs_toward_zero",
    "_dec_round_tick",
    "_floor_to_step",
    "_to_dec",
    "can_complete_before_end",
    "first_slot_strictly_after",
    "quantize_target",
    "target_filter",
]
