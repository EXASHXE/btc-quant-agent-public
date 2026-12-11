"""USD-M parser composition and non-atomic market coherence rules."""

import json
from decimal import Decimal, localcontext
from itertools import pairwise

from quant_transport.clock import TIMING_MODEL
from quant_transport.routes import (
    DEPTH,
    FUNDING,
    INSTRUMENTS,
    MARK,
    OI,
    OI_HISTORY,
    OI_PERIOD_MS,
    QUOTE,
    TICKER,
    require,
)

from . import usd_m as usd
from .model import digest, encode

OBSERVATIONS = {
    "instrument": INSTRUMENTS, "funding": FUNDING, "oi_history": OI_HISTORY, "ticker": TICKER,
    "oi": OI, "mark": MARK, "depth": DEPTH, "quote": QUOTE,
}
FAST = ("mark", "depth", "quote")
FRESH_MS = {
    "instrument": 3_600_000, "ticker": 1_200_000, "funding": 90_000_000, "oi_history": 660_000, "oi": 30_000,
    **dict.fromkeys(FAST, TIMING_MODEL.fast_freshness_ms),
}


def venue_limits(body):
    root = usd.obj(body)
    limits = usd.exchange_limits({
        **root, "rateLimits": [
            {**row, "rateLimitType": "RAW_REQUESTS" if row.get("rateLimitType") == "RAW_REQUEST"
             else row.get("rateLimitType")} for row in map(usd.obj, usd.rows(root.get("rateLimits")))
        ],
    })
    limits = {str(window): cap for (kind, window), cap in limits.items() if kind == "REQUEST_WEIGHT"}
    require("60000" in limits, "VENUE_WEIGHT_LIMIT_MISSING")
    return limits


def candles(request, body):
    params = request.params
    parsed = usd.candles(body, params["interval"], params["startTime"], params["endTime"])
    return tuple((candle, digest(row)) for candle, row in zip(parsed, body, strict=True))


def observation(request, body, symbol):
    route, params = request.route, request.params
    require(route == INSTRUMENTS or params["symbol"] == symbol, "CONTEXT_SYMBOL_MISMATCH", symbol)
    if route == INSTRUMENTS:
        data = usd.exchange_info(body, (symbol,))[0][symbol]
        require("MARKET_LOT_SIZE" in data["filters"], "MARKET_LOT_FILTER_MISSING")
        return None, data
    if route == DEPTH:
        if "symbol" in usd.obj(body):
            usd.check_symbol(body, symbol)
        event, data = usd.depth(body, params["limit"])
        require(data["bids"] and data["asks"], "NO_TWO_SIDED_DEPTH")
        return event, data
    if route in {FUNDING, OI_HISTORY}:
        funding = route == FUNDING
        rows = usd.rows(body)
        event, data = usd.history(rows, symbol, params["limit"], funding=funding)
        require(all(params["startTime"] <= row["source_ms"] <= params["endTime"] for row in data["rows"]),
                "HISTORY_OUTSIDE_WINDOW")
        if funding:
            require(len(rows) < params["limit"], "FUNDING_WINDOW_SATURATED")
            return event, {**data, "response_count": len(rows), "query_semantics": "BOUNDED_INCLUSIVE_WINDOW"}
        stamps = [row["source_ms"] for row in data["rows"]]
        gaps = [{"after_ms": a, "before_ms": b, "missing_periods": (b - a - 1) // OI_PERIOD_MS}
                for a, b in pairwise(stamps) if b - a > OI_PERIOD_MS]
        return event, {**data, "omitted_periods": gaps, "period_ms": OI_PERIOD_MS,
                       "documented_retention": "LATEST_ONE_MONTH"}
    parser = {TICKER: usd.ticker, QUOTE: usd.quote, OI: usd.open_interest, MARK: usd.mark}[route]
    return parser(body, symbol)


def validated_context(name, receipt, symbol, projected, decision_ms):
    event, data = observation(receipt.request, receipt.body, symbol)
    output_event = data.get("event_ms", event)
    require(output_event is None or 0 < output_event <= projected.upper_ms, "LATE_CONTEXT", name)
    age = decision_ms - (projected.lower_ms if event is None else event)
    require(projected.upper_ms <= decision_ms and 0 <= age <= FRESH_MS[name], "STALE_OR_LATE_CONTEXT", name)
    origin_field = ({"venue_ms": data["event_ms"], "field": "E", "meaning": "MESSAGE_OUTPUT_TIME"}
                    if name == "depth" else "UNKNOWN")
    return {
        "receipt_id": receipt.seq, "raw_sha256": receipt.body_sha, "source_event_ms": event,
        "source_publication": origin_field, "received_venue_lower_ms": projected.lower_ms,
        "received_venue_upper_ms": projected.upper_ms, "age_ms": age,
        "normalized_sha256": digest(data), "values": json.loads(encode(data)),
    }


def coherent(context):
    quote = context["quote"]["values"]
    book = context["depth"]["values"]
    with localcontext() as ctx:
        ctx.prec = 40
        for key, side in (("bidPrice", "bids"), ("askPrice", "asks")):
            ticker = Decimal(quote[key])
            level = Decimal(book[side][0][0])
            require(abs(level - ticker) / ticker <= Decimal("0.001"), "QUOTE_DEPTH_CONTRADICTION")
    observed = [context[key]["source_event_ms"] for key in FAST]
    require(max(observed) - min(observed) <= TIMING_MODEL.fast_freshness_ms, "FAST_OBSERVATION_SKEW")
    funding_stamp = context["funding"]["source_event_ms"]
    if funding_stamp is not None:
        require(funding_stamp < context["mark"]["values"]["nextFundingTime"], "FUNDING_MARK_TIME_CONTRADICTION")
