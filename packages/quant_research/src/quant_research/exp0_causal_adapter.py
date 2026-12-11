"""Adapt archived observations at an Exp0 causal publication boundary."""

from quant_core.market_context.contracts import FundingPoint

from .records import MarketSlice


def funding_points(market: MarketSlice) -> tuple[FundingPoint, ...]:
    """Use the slice's visible settlements and preserve archival event availability."""
    return tuple(
        FundingPoint(
            symbol=row.symbol,
            event_ms=row.funding_time_ms,
            available_ms=row.available_ms,
            receipt_ms=None,
            rate=row.rate,
        )
        for row in market.funding
    )
