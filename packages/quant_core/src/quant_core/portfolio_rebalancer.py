"""Pure-stdlib PortfolioRebalancer façade bridging ABI-V4 onto frozen ExecutionSafetyEngine.

100% pure Python stdlib (zero third-party imports, zero quant_research imports).
Does NOT mutate any file inside execution_kernel/.

Decomposed into ``quant_core.rebalancer.{models,venues,stops,checkpoint,engine}``;
this module preserves complete backward-compatible re-exports for all public and
internal symbols.
"""

from __future__ import annotations

from .rebalancer import (
    _MAX_RECENT_SUPPRESSED,  # noqa: F401
    _RISK_EPSILON,  # noqa: F401
    DEFAULT_REBALANCE_IMPACT_BPS,
    REBALANCER_CHECKPOINT_KIND,
    REBALANCER_CHECKPOINT_SCHEMA,
    FlattenResult,
    FlattenSymbolStatus,
    PortfolioRebalancer,
    ProtectiveStopAction,
    RebalanceCycleResult,
    RebalanceOrderRecord,
    RebalanceVenueAdapter,
    SimulatedTakerVenue,
    UnfillableSuppressedEvent,
    VenueOrderResult,
    _DailyStats,  # noqa: F401
    _estimate_atr_24h_from_frame,  # noqa: F401
    _extract_marks_from_frame,  # noqa: F401
    _parse_symbol_extrema,  # noqa: F401
    _validate_funding_records,  # noqa: F401
    build_portfolio_safety_config,
    load_ledger_from_jsonl_text,
    serialize_ledger_to_jsonl,
    sync_engine_event_counter,
)

__all__ = [
    "DEFAULT_REBALANCE_IMPACT_BPS",
    "REBALANCER_CHECKPOINT_KIND",
    "REBALANCER_CHECKPOINT_SCHEMA",
    "FlattenResult",
    "FlattenSymbolStatus",
    "PortfolioRebalancer",
    "ProtectiveStopAction",
    "RebalanceCycleResult",
    "RebalanceOrderRecord",
    "RebalanceVenueAdapter",
    "SimulatedTakerVenue",
    "UnfillableSuppressedEvent",
    "VenueOrderResult",
    "build_portfolio_safety_config",
    "load_ledger_from_jsonl_text",
    "serialize_ledger_to_jsonl",
    "sync_engine_event_counter",
]
