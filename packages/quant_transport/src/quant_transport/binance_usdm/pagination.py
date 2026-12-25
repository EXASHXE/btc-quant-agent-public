"""Pure-stdlib trade-history cost attribution and bounded 7-day window pagination."""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from typing import Any

from ..layer2 import HISTORY_WINDOW_MS, USER_TRADES
from ..routes import SourceBlocked, require
from .signing import _ZERO, _rows, number, venue_id

_MAX_TRADE_HISTORY_WINDOWS = 4


def exact_symbol_cost(rows: list[dict], expected_pos: Decimal) -> Decimal | None:
    """Derive exact Decimal signed inventory cost basis from attributed USER_TRADES fills.

    Returns ``None`` if trade rows are incomplete, malformed, or do not net to ``expected_pos``
    so callers fall back to venue ``entryPrice`` (and downstream trade verification fails closed).
    """
    if not expected_pos:
        return _ZERO
    if not rows:
        return None
    try:
        ordered = sorted(
            rows,
            key=lambda r: (
                r["time"] if type(r.get("time")) is int else -1,
                int(venue_id(r.get("id"))),
            ),
        )
        net_qty = _ZERO
        signed_cost = _ZERO
        for row in ordered:
            side = row.get("side")
            if side not in ("BUY", "SELL"):
                return None
            qty = number(row.get("qty"), positive=True)
            px = number(row.get("price"), positive=True)
            delta = qty if side == "BUY" else -qty
            if "realizedPnl" in row and row["realizedPnl"] is not None:
                signed_cost += delta * px + number(row["realizedPnl"])
                net_qty += delta
            elif net_qty == _ZERO or (net_qty > 0) == (delta > 0):
                signed_cost += delta * px
                net_qty += delta
            else:
                new_qty = net_qty + delta
                if new_qty == _ZERO:
                    signed_cost = _ZERO
                elif (new_qty > 0) == (net_qty > 0):
                    signed_cost = signed_cost * new_qty / net_qty
                else:
                    signed_cost = new_qty * px
                net_qty = new_qty
    except SourceBlocked:
        return None
    return signed_cost if net_qty == expected_pos else None


def fetch_symbol_trades_windowed(
    send_fn: Callable[[str, str, dict[str, Any] | None], Any],
    symbol: str,
    *,
    end_ms: int,
    open_ms: int,
    seed_rows: list[dict],
) -> list[dict]:
    """Walk backward in bounded 7-day windows (up to 28d) for positions older than 7 days."""
    by_id: dict[int, dict] = {}
    for row in seed_rows:
        by_id[int(venue_id(row.get("id")))] = row
    floor_ms = max(open_ms, end_ms - _MAX_TRADE_HISTORY_WINDOWS * HISTORY_WINDOW_MS)
    chunk_end = end_ms - HISTORY_WINDOW_MS
    for _ in range(_MAX_TRADE_HISTORY_WINDOWS - 1):
        if chunk_end < floor_ms:
            break
        chunk_start = max(floor_ms, chunk_end - HISTORY_WINDOW_MS + 1)
        rows = _rows(
            send_fn(
                "GET",
                USER_TRADES,
                {
                    "symbol": symbol,
                    "startTime": chunk_start,
                    "endTime": chunk_end,
                    "limit": 1000,
                },
            )
        )
        require(
            len(rows) < 1000 and all(r.get("symbol") == symbol for r in rows),
            "INCOMPLETE_TRADE_HISTORY",
        )
        for row in rows:
            by_id[int(venue_id(row.get("id")))] = row
        if chunk_start <= floor_ms:
            break
        chunk_end = chunk_start - 1
    return sorted(
        by_id.values(),
        key=lambda r: (
            r["time"] if type(r.get("time")) is int else -1,
            int(venue_id(r.get("id"))),
        ),
    )
