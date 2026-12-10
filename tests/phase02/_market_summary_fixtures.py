"""Deterministic market-summary inputs for V6.11 tests."""

from decimal import Decimal

from quant_agent_bridge.market_summary_view import SUMMARY_CADENCE_MS
from quant_core.collection_primitives import GENUINE, ORIGIN_GENUINE
from quant_core.model import CARD, digest
from quant_core.rolling_cache import WriteBar

DAY_4H = 1_735_689_600_000  # Exact 4H boundary (00:00 UTC / 08:00 UTC+8)
PUB_SHA = "a" * 64
PUB_SHA_2 = "b" * 64
CFG_SHA = "c" * 64


def _card(
    symbol: str,
    tick_ms: int,
    *,
    status: str = "NO_SETUP",
    evaluated: bool = True,
    pub_sha: str = PUB_SHA,
    scan_id: int = 42,
    price: str = "100.50",
    reasons: list[str] | None = None,
    regime_state: str = "UP",
    evidence: str = GENUINE,
    origin: str = ORIGIN_GENUINE,
    as_of_offset: int = 15_000,
    cutoff_offset: int = 10_000,
    episode_id: str | None = None,
) -> dict:
    cid = digest(["summary-card", symbol, tick_ms, status, pub_sha, price])
    ep = episode_id if episode_id is not None else (digest(["ep", symbol, tick_ms]) if status in ("WATCH", "EXECUTABLE", "INVALID") else None)
    return {
        "schema": CARD,
        "card_id": cid,
        "symbol": symbol,
        "strategy": "B2_TREND_SETUP_V1",
        "episode_id": ep,
        "evaluated_ms": tick_ms + as_of_offset,
        "market_status": status,
        "strategy_evaluated": evaluated,
        "evidence": evidence,
        "reasons": reasons if reasons is not None else (["NO_SETUP_CLEAN"] if status == "NO_SETUP" else ["WAITING_TRIGGER"]),
        "current_regime_4h": {"state": regime_state, "direction": 1 if regime_state == "UP" else (-1 if regime_state == "DOWN" else 0)},
        "card_context": {
            "mark": {"values": {"markPrice": price, "lastFundingRate": "0.0001"}, "age_ms": 100},
            "quote": {"values": {"bidPrice": price, "askPrice": price}, "age_ms": 100},
        },
        "evaluation_receipt": {
            "source_lane": evidence,
            "source_origin": origin,
            "source_published_venue_ms": tick_ms + as_of_offset,
            "bar_cutoff_venue_ms": tick_ms + cutoff_offset,
            "source_scan_id": scan_id,
            "source_publication_sha256": pub_sha,
            "source_lineage": "d" * 64,
        },
    }


def _bar_4h(symbol: str, close_ms: int, open_p: str, close_p: str, *, avail_ms: int | None = None) -> WriteBar:
    return WriteBar(
        symbol=symbol,
        frame="4h",
        open_ms=close_ms - SUMMARY_CADENCE_MS,
        close_ms=close_ms,
        available_ms=close_ms if avail_ms is None else avail_ms,
        open=Decimal(open_p),
        high=max(Decimal(open_p), Decimal(close_p)),
        low=min(Decimal(open_p), Decimal(close_p)),
        close=Decimal(close_p),
        volume=Decimal("10"),
        quote_volume=Decimal("1000"),
        trade_count=10,
        taker_buy_volume=Decimal("5"),
        taker_buy_quote_volume=Decimal("500"),
        basis="DURABLE_PUBLICATION",
        receipt_ms=close_ms,
        source_sha="1" * 64,
        row_sha="2" * 64,
    )
