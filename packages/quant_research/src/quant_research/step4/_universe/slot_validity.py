"""Single symmetric raw-5m execution slot validity predicate."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from ..dev_loader import DEV_CUTOFF_MS, HoldoutBoundaryError
from .venue_registry import (
    DEV_24_SYMBOLS_SET,
    MAX_ACCOUNT_SLOT_PARTICIPATION,
    SELECTION_ONLY_SYMBOLS,
    VALID_EXECUTION_ACTIONS,
    ExecutionActionKind,
    SlotExecutionValidity,
    VenueStatusRegistry,
    is_after_hard_ceiling,
)


def evaluate_slot_execution_validity(
    *,
    symbol: str,
    action: ExecutionActionKind,
    decision_ms: int,
    release_ms: int,
    slot_open_ms: int,
    raw_5m_bar: Mapping[str, Any] | None,
    requested_abs_base_units: float,
    venue_registry: VenueStatusRegistry | None = None,
    expected_instrument_id: str | None = None,
    pit_slot_venue_ok: bool = True,
    pit_slot_reason: str = "active",
    pit_decision_venue_ok: bool = True,
    pit_decision_reason: str = "active",
    pit_release_venue_ok: bool = True,
    pit_release_reason: str = "active",
    max_participation: float = MAX_ACCOUNT_SLOT_PARTICIPATION,
) -> SlotExecutionValidity:
    """Single symmetric execution predicate for ALL actions (no caller override, no slot search).

    Applies identically to: enter, add, trim, exit, reverse_close, reverse_open, safety, terminal.
    Realized raw 5m volume is an ex-post feasibility check only; never resize in hindsight or retry.
    """
    if action not in VALID_EXECUTION_ACTIONS:
        raise ValueError(f"Unknown execution action: {action!r}")

    reasons: list[str] = []
    cap_breached = False
    missing_slot = False
    ceiling_vetoed = False

    sym = str(symbol)
    if sym in SELECTION_ONLY_SYMBOLS or sym not in DEV_24_SYMBOLS_SET:
        reasons.append("symbol_not_in_dev_24")

    dec = int(decision_ms)
    rel = int(release_ms)
    slot = int(slot_open_ms)
    req_units = float(requested_abs_base_units)

    if dec >= DEV_CUTOFF_MS or rel >= DEV_CUTOFF_MS or slot >= DEV_CUTOFF_MS:
        raise HoldoutBoundaryError(
            f"Execution timing violates strict < W: decision={dec}, release={rel}, slot={slot}"
        )
    if rel < dec:
        reasons.append("release_before_decision")
    if slot <= rel:
        reasons.append("slot_not_strictly_after_release")
    if not math.isfinite(req_units) or req_units <= 0.0:
        reasons.append("non_positive_requested_units")

    # Non-overridable hard ceiling veto applied symmetrically to BOTH sides and ALL actions.
    if is_after_hard_ceiling(sym, slot):
        ceiling_vetoed = True
        reasons.append("hard_last_active_ceiling_veto")

    # Mandatory PIT venue status checks at decision, release, and execution.
    if venue_registry is not None and sym in DEV_24_SYMBOLS_SET:
        # At decision and release: check status as of those respective timestamps (without ceiling
        # leaking into decision as a signal, except that post-ceiling execution is always vetoed).
        st_dec = venue_registry.status_at(
            sym, dec, asof_ms=dec, expected_instrument_id=expected_instrument_id, check_ceiling=False
        )
        st_rel = venue_registry.status_at(
            sym, rel, asof_ms=rel, expected_instrument_id=expected_instrument_id, check_ceiling=False
        )
        st_exec = venue_registry.status_at(
            sym, slot, asof_ms=slot, expected_instrument_id=expected_instrument_id, check_ceiling=True
        )
        if not st_dec.venue_tradable:
            reasons.append(f"venue_untradable_at_decision:{st_dec.reason}")
        if not st_rel.venue_tradable:
            reasons.append(f"venue_untradable_at_release:{st_rel.reason}")
        if not st_exec.venue_tradable:
            if st_exec.hard_ceiling_vetoed:
                ceiling_vetoed = True
            reasons.append(f"venue_untradable_at_execution:{st_exec.reason}")

    if not pit_decision_venue_ok:
        reasons.append(f"pit_venue_invalid_at_decision:{pit_decision_reason}")
    if not pit_release_venue_ok:
        reasons.append(f"pit_venue_invalid_at_release:{pit_release_reason}")
    if not pit_slot_venue_ok:
        reasons.append(f"pit_venue_invalid:{pit_slot_reason}")

    # Enforce hard finite positive participation ceiling <= 1% (never caller-relaxable).
    try:
        part_cap = float(max_participation)
    except (TypeError, ValueError):
        part_cap = float("nan")
    if not math.isfinite(part_cap) or part_cap <= 0.0:
        cap_breached = True
        reasons.append("invalid_participation_ceiling")
        eff_part_cap = 0.0
    elif part_cap > MAX_ACCOUNT_SLOT_PARTICIPATION + 1e-15:
        cap_breached = True
        reasons.append("participation_ceiling_exceeds_hard_limit")
        eff_part_cap = MAX_ACCOUNT_SLOT_PARTICIPATION
    else:
        eff_part_cap = part_cap

    exec_px: float | None = None
    raw_vol: float | None = None
    max_units: float | None = None

    if raw_5m_bar is None:
        missing_slot = True
        reasons.append("missing_raw_5m_slot")
    else:
        bar_open_ms = int(raw_5m_bar["open_ms"])
        bar_close_ms = int(raw_5m_bar.get("close_ms", bar_open_ms + 300_000))
        bar_avail_ms = int(raw_5m_bar.get("available_ms", bar_close_ms))
        if bar_open_ms != slot:
            missing_slot = True
            reasons.append("raw_5m_slot_timestamp_mismatch")
        if bar_open_ms % 300_000 != 0 or bar_close_ms != bar_open_ms + 300_000 or bar_avail_ms < bar_close_ms:
            reasons.append("invalid_raw_5m_clock")
        if bar_open_ms >= DEV_CUTOFF_MS or bar_avail_ms >= DEV_CUTOFF_MS:
            reasons.append("raw_5m_bar_availability_at_or_after_wall")

        op = float(raw_5m_bar.get("open", float("nan")))
        hi = float(raw_5m_bar.get("high", op))
        lo = float(raw_5m_bar.get("low", op))
        cl = float(raw_5m_bar.get("close", op))
        vol = float(raw_5m_bar.get("volume", float("nan")))

        ohlc_ok = (
            all(math.isfinite(x) and x > 0.0 for x in (op, hi, lo, cl))
            and hi >= max(op, cl) - 1e-12
            and lo <= min(op, cl) + 1e-12
            and hi >= lo - 1e-12
        )
        if not ohlc_ok:
            reasons.append("invalid_raw_5m_ohlc")
        else:
            exec_px = op

        if not math.isfinite(vol) or vol <= 0.0:
            reasons.append("zero_or_invalid_raw_5m_volume")
        else:
            raw_vol = vol
            max_units = eff_part_cap * vol
            if math.isfinite(req_units) and req_units > max_units + 1e-12:
                cap_breached = True
                reasons.append("capacity_limit_exceeded")

    dedup_reasons = tuple(dict.fromkeys(reasons))
    return SlotExecutionValidity(
        symbol=sym,
        slot_open_ms=slot,
        action=action,
        valid=len(dedup_reasons) == 0,
        executable_price=exec_px if len(dedup_reasons) == 0 else None,
        raw_5m_volume=raw_vol,
        max_account_base_units=max_units,
        requested_abs_base_units=req_units,
        capacity_breached=cap_breached,
        hard_ceiling_vetoed=ceiling_vetoed,
        missing_slot=missing_slot,
        reasons=dedup_reasons,
    )
