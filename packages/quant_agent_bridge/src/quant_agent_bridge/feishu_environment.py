"""Environment identifiers and signed Feishu card action bindings."""

import hmac
import re

from quant_core.model import digest, encode

from ._primitives import BridgeError

ENVIRONMENT_IDS = frozenset({"sandbox", "production"})
CARD_FORMAT = "CLIENT05_SOL_V52"
TRADE_REVIEW_CARD_FORMAT = "UNIFIED_PREMIUM_V4"

HOME_CHAT = "oc_placeholder_chat_id"


OPEN_ID = re.compile(r"ou_[A-Za-z0-9_-]{1,64}")


def review_action_id_for_environment(payload, *, chat_id, sender_open_id, signing_key, expected_chat_id):
    """Sign a V6 action against an explicitly configured environment chat."""
    if (
        type(signing_key) is not bytes
        or len(signing_key) < 32
        or type(chat_id) is not str
        or not chat_id
        or type(expected_chat_id) is not str
        or not hmac.compare_digest(chat_id, expected_chat_id)
        or type(sender_open_id) is not str
        or OPEN_ID.fullmatch(sender_open_id) is None
    ):
        raise BridgeError("REVIEW_CALLBACK_AUDIENCE_INVALID")
    return hmac.digest(
        signing_key,
        encode(["QUANT_FEISHU_ACTION_V1", chat_id, sender_open_id, payload]).encode(),
        "sha256",
    ).hex()


def review_action_id(payload, *, chat_id, sender_open_id, signing_key):
    """Bind a review action to the paired home chat and sender."""
    return review_action_id_for_environment(
        payload, chat_id=chat_id, sender_open_id=sender_open_id, signing_key=signing_key,
        expected_chat_id=HOME_CHAT,
    )


def overview_binding(view):
    return digest([
        view.source_publication_sha256, view.source_scan_id, view.tick_ms, view.as_of_ms,
        [(row.symbol, row.card_id, row.disposition) for row in view.rows],
    ])


def bind_actions(surface, snapshot, *, chat_id, sender_open_id, signing_key, symbol=None, revision=1,
                 environment_id="production", expected_chat_id=HOME_CHAT):
    if environment_id not in {"sandbox", "production"} or type(expected_chat_id) is not str or not expected_chat_id:
        raise BridgeError("FEISHU_ENVIRONMENT_INVALID")
    def bind(action, **extra):
        value = {"card_format": CARD_FORMAT, "surface": surface, "snapshot": snapshot,
                 "revision": revision, "action": action, "quant_environment": environment_id, **extra}
        if symbol is not None and action != "center":
            value["symbol"] = symbol
        if surface == "overview" and symbol is not None and action in ("center", "risk"):
            value["market_symbol"] = symbol
        return value | {"action_id": review_action_id_for_environment(
            value, chat_id=chat_id, sender_open_id=sender_open_id, signing_key=signing_key,
            expected_chat_id=expected_chat_id,
        )}
    return bind
