"""Causal point-in-time tradable universe, published venue status, hard ceilings, and slot validity.

V2 Separation of Concerns:
1. Mandatory PIT Venue Status (listing, halt, resumption, expiry, notice publication, instrument
   identity, and non-overridable hard last-active ceilings) is strictly separate from
2. Optional Feature / Signal Readiness (OI, spot, mark, funding feature freshness), which is
   strictly separate from
3. Actual Execution Slot Validity (one symmetric raw-5m predicate applied identically to entries,
   adds, trims, exits, both flip legs, safety reductions, and terminal flats).

Hard Last-Active Ceilings (vetoes only, never predictive signals, never caller-overridable):
- FTMUSDT:   1736154000000 (2025-01-06T09:00:00Z)
- MATICUSDT: 1725440100000 (2024-09-04T08:55:00Z)
"""

from __future__ import annotations

from ._universe.pit_masks import (
    _causal_staleness,
    _normalize_frame,
    build_pit_tradable_mask,
    build_pit_venue_and_feature_status_v2,
)
from ._universe.slot_validity import evaluate_slot_execution_validity
from ._universe.venue_registry import (
    CORE_4_SYMBOLS,
    DEV_24_SYMBOLS,
    DEV_24_SYMBOLS_SET,
    HARD_LAST_ACTIVE_SLOT_OPEN_MS,
    MAX_ACCOUNT_SLOT_PARTICIPATION,
    NON_TRADABLE_VENUE_STATUSES,
    PIT_BACKFILL_20_SYMBOLS,
    SELECTION_ONLY_SYMBOLS,
    TRADABLE_VENUE_STATUSES,
    VALID_EXECUTION_ACTIONS,
    ExecutionActionKind,
    FeatureReadinessSnapshot,
    SlotExecutionValidity,
    VenueSettlementSpec,
    VenueStatusCode,
    VenueStatusEvent,
    VenueStatusRegistry,
    VenueStatusSnapshot,
    assert_dev_24_symbol,
    default_instrument_id,
    hard_ceiling_for_symbol,
    is_after_hard_ceiling,
)

__all__ = [
    "CORE_4_SYMBOLS",
    "DEV_24_SYMBOLS",
    "DEV_24_SYMBOLS_SET",
    "HARD_LAST_ACTIVE_SLOT_OPEN_MS",
    "MAX_ACCOUNT_SLOT_PARTICIPATION",
    "NON_TRADABLE_VENUE_STATUSES",
    "PIT_BACKFILL_20_SYMBOLS",
    "SELECTION_ONLY_SYMBOLS",
    "TRADABLE_VENUE_STATUSES",
    "VALID_EXECUTION_ACTIONS",
    "ExecutionActionKind",
    "FeatureReadinessSnapshot",
    "SlotExecutionValidity",
    "VenueSettlementSpec",
    "VenueStatusCode",
    "VenueStatusEvent",
    "VenueStatusRegistry",
    "VenueStatusSnapshot",
    "_causal_staleness",
    "_normalize_frame",
    "assert_dev_24_symbol",
    "build_pit_tradable_mask",
    "build_pit_venue_and_feature_status_v2",
    "default_instrument_id",
    "evaluate_slot_execution_validity",
    "hard_ceiling_for_symbol",
    "is_after_hard_ceiling",
]
