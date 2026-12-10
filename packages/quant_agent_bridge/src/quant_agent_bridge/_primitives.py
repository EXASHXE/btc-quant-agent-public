"""Leaf bridge primitives, error type, and card evidence validation."""

from __future__ import annotations

import re

from quant_core.model import CARD, SYNTHETIC
from quant_transport.routes import DAILY_USE_SYMBOLS

CONTRACT_ID = "V080_QUANT_AGENT_CONTRACT_V1"
GENUINE = "PERSONAL_PUBLIC_MARKET_GENUINE"
MAX_HISTORY = 50
MAX_AGE_MS = 1_200_000
HEX_DIGEST = re.compile(r"[0-9a-f]{64}")


class BridgeError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def positive_timestamp(value: object) -> bool:
    return type(value) is int and value > 0


def sha256_text(value: object) -> bool:
    return isinstance(value, str) and HEX_DIGEST.fullmatch(value) is not None


def source_as_of(card: dict) -> int | None:
    stamp = (card.get("evaluation_receipt") or {}).get("source_published_venue_ms")
    return stamp if positive_timestamp(stamp) else None


def card_evidence(card: dict) -> str:
    if card.get("schema") != CARD:
        raise BridgeError("INVALID_CARD_SCHEMA")
    receipt = card.get("evaluation_receipt") or {}
    lane = card.get("evidence")
    if lane == SYNTHETIC:
        if receipt.get("source_lane") not in {None, SYNTHETIC}:
            raise BridgeError("CARD_EVIDENCE_UNVERIFIED")
        return "SYNTHETIC"
    if (
        lane == GENUINE
        and receipt.get("source_lane") == GENUINE
        and receipt.get("source_origin") == "PERSONAL_TRANSPORT_V3"
        and sha256_text(receipt.get("source_publication_sha256"))
        and sha256_text(receipt.get("source_lineage"))
        and positive_timestamp(receipt.get("source_scan_id"))
        and source_as_of(card) is not None
    ):
        return "GENUINE"
    raise BridgeError("CARD_EVIDENCE_UNVERIFIED")


def validate_symbol(symbol: object) -> None:
    if symbol is not None and symbol not in DAILY_USE_SYMBOLS:
        raise BridgeError("INVALID_ARGUMENT")


def validate_limit(limit: object) -> None:
    if type(limit) is not int or not 1 <= limit <= MAX_HISTORY:
        raise BridgeError("INVALID_ARGUMENT")
