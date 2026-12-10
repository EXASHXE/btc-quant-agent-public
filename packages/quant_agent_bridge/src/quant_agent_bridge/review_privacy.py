"""Disclosure controls for the human-origin review boundary."""

import re
from collections.abc import Mapping
from decimal import Decimal

from ._primitives import BridgeError

_PRIVATE_TEXT = re.compile(
    r"(?ix)(?:"
    r"\b(?:api[\s_-]*key|api[\s_-]*secret|private[\s_-]*key|x-mbx-apikey|"
    r"secret|signature|hmac|token|password|passwd|credential|authorization|auth|cookie|"
    r"(?:account[\s_-]*)?uid|user[\s_-]*id|session[\s_-]*id|email)\s*(?:[:=]\s*|\s+)\S+"
    r"|\b(?:Bearer\s+\S+|sk-[A-Za-z0-9_-]+|fixture[-_][A-Za-z0-9_-]+)"
    r"|\b(?:[A-Za-z0-9]+[-_])*(?:uid|user[-_]?id|account[-_]?id)[-_][A-Za-z0-9_-]+"
    r"|\b(?:ou|on|oc|om)_[A-Za-z0-9_-]+"
    r"|[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
    r"|(?<![A-Za-z0-9])\d{7,}(?![A-Za-z0-9])|[A-Za-z0-9_+/=-]{32,})"
)
_PRIVATE_FIELD = re.compile(r"(?i)(?:api[_-]?key|secret|signature|token|bearer|password|passwd|"
                            r"authori[sz]ation|private[_-]?key|credential|cookie|email|phone|"
                            r"uid|user[_-]?id|open_?id|union_?id|chat_?id|actor_?id|owner_?id|"
                            r"account_?id|balance|equity|orders|positions|realized_?pnl|commission|"
                            r"account_?funding|^fees$)")
_STABLE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_HASH = re.compile(r"[0-9a-f]{64}")


def redact_untrusted_text(value: str) -> str:
    """Redact free text only. Typed numerical facts and bound IDs use their own fields."""
    return _PRIVATE_TEXT.sub("[REDACTED]", value)


def private_text(value, *, limit=2000):
    if type(value) is not str or len(value) > limit or _PRIVATE_TEXT.search(value):
        raise BridgeError("REVIEW_PRIVATE_OR_INVALID_TEXT")
    return value


def stable_id(value, *, hashed=False):
    pattern = _HASH if hashed else _STABLE_ID
    if (type(value) is not str or not pattern.fullmatch(value)
            or (not _HASH.fullmatch(value) and _PRIVATE_TEXT.search(value))):
        raise BridgeError("REVIEW_ID_INVALID")
    return value


def redact_query(value):
    if type(value) is not str or not 1 <= len(value) <= 2000:
        raise BridgeError("REVIEW_QUERY_INVALID")
    return redact_untrusted_text(value)


def public_review_payload(value, *, source_ids=()):
    """Only validated source IDs may survive the boundary as opaque identifiers."""
    def clean(item, depth=0):
        if depth > 12:
            return "[TRUNCATED]"
        if isinstance(item, Mapping):
            return {key: clean(val, depth + 1) for key, val in item.items()
                    if type(key) is str and not (_PRIVATE_FIELD.search(key) or _PRIVATE_TEXT.search(key))}
        if isinstance(item, (list, tuple)):
            return [clean(val, depth + 1) for val in item]
        if type(item) is str and item not in source_ids and _PRIVATE_TEXT.search(item):
            return "[REDACTED]"
        if isinstance(item, Decimal):
            return format(item, "f")
        if item is None or type(item) in (str, int, bool):
            return item
        return "[REDACTED]"

    return clean(value)
