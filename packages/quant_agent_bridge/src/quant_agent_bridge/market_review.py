"""Market-only advisory for overview and inspection. No candidate event is created."""

from dataclasses import dataclass

from quant_core.model import digest, encode

from . import market_summary_view
from .advisory_types import (
    UNKNOWN_MODEL,
    BackendReply,
    valid_provider_usage,
    visible_reply_within_budget,
)
from .context_reader import parse_strict_json
from .review_privacy import redact_untrusted_text

MARKET_REVIEW_REQUEST = "QUANT_MARKET_REVIEW_REQUEST_V1"
MARKET_REVIEW_RESPONSE = "QUANT_MARKET_REVIEW_RESPONSE_V1"


@dataclass(frozen=True, slots=True)
class MarketReviewRequest:
    request_id: str
    snapshot_id: str
    scope: str
    symbols: tuple[str, ...]
    prompt: bytes


def market_review_request(snapshot_id, *, scope, as_of_ms, facts):
    symbols = tuple(row["symbol"] for row in facts)
    if (scope not in ("overview", "inspection") or not symbols or len(symbols) != len(set(symbols))
            or any(symbol not in market_summary_view.SUPPORTED_SUMMARY_SYMBOLS for symbol in symbols)
            or (scope == "inspection" and len(symbols) != 1)):
        raise ValueError("MARKET_REVIEW_INPUT")
    request_id = digest([MARKET_REVIEW_REQUEST, snapshot_id, scope, as_of_ms, facts])
    body = {
        "schema": MARKET_REVIEW_REQUEST, "snapshot_id": snapshot_id, "request_id": request_id,
        "scope": scope, "as_of_ms": as_of_ms, "facts": facts,
        "response": {
            "schema": MARKET_REVIEW_RESPONSE, "request_id": request_id, "snapshot_id": snapshot_id,
            "thesis": "中文简述，最多160字", "limitation": "中文局限，最多120字",
            "evidence_symbols": "从事实中选择至少一个币种代码",
        },
        "constraint": "只解读所列事实。不得编造价格、形态、候选、入场资格或配置状态。",
    }
    return MarketReviewRequest(request_id, snapshot_id, scope, symbols, encode(body).encode("utf-8"))


def verify_market_review(reply, request, *, model, maximum):
    if type(reply) is BackendReply and not valid_provider_usage(reply):
        raise ValueError("INVALID_PROVIDER_USAGE")
    if (type(reply) is not BackendReply or type(reply.output) is not bytes
            or reply.model_executed not in (None, model, UNKNOWN_MODEL)
            or not 0 < len(reply.output) <= 16_384
            or not visible_reply_within_budget(reply, maximum)):
        raise ValueError("MARKET_REVIEW_REPLY")
    body = parse_strict_json(reply.output)
    if (type(body) is not dict or body.keys() != {
        "schema", "request_id", "snapshot_id", "thesis", "limitation", "evidence_symbols",
    } or (body["schema"], body["request_id"], body["snapshot_id"])
            != (MARKET_REVIEW_RESPONSE, request.request_id, request.snapshot_id)):
        raise ValueError("MARKET_REVIEW_BINDING")
    symbols = body["evidence_symbols"]
    if (type(symbols) is not list or not 0 < len(symbols) <= len(request.symbols)
            or any(type(symbol) is not str or symbol not in request.symbols for symbol in symbols)
            or len(set(symbols)) != len(symbols)):
        raise ValueError("MARKET_REVIEW_EVIDENCE")
    for field, limit in (("thesis", 160), ("limitation", 120)):
        value = body[field]
        if type(value) is not str or not 0 < len(value.strip()) <= limit or redact_untrusted_text(value) != value:
            raise ValueError("MARKET_REVIEW_TEXT")
    return body
