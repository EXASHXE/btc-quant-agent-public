"""Shared exact numbers, canonical serialization and local-path boundaries."""

import json
import re
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext
from functools import wraps
from hashlib import sha256
from pathlib import Path

D = Decimal
ZERO = D(0)
MINUTE = 60_000
HOUR = 60 * MINUTE
DAY = 24 * HOUR
FUNDING_WIDTH = 8 * HOUR
FUNDING_GRACE = MINUTE
FRAMES = {"1d": DAY, "4h": 4 * HOUR, "1h": HOUR, "15m": 15 * MINUTE, "5m": 5 * MINUTE}
SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
RESEARCH_SYMBOLS = (*SYMBOLS, "LINKUSDT")
CONTEXT = Context(prec=40, rounding=ROUND_HALF_EVEN)
DECIMAL_TEXT = re.compile(r"[+-]?[0-9]{1,40}(?:\.[0-9]{1,40})?\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")


class ResearchError(ValueError):
    """Invalid, unsupported or incomplete offline research input."""


def decimal(value):
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, str) and DECIMAL_TEXT.fullmatch(value):
        result = D(value)
    else:
        raise ResearchError("Expected an exact Decimal string")
    if not result.is_finite():
        raise ResearchError("Non-finite Decimal")
    return result


def timestamp(value):
    if type(value) is not int or not 0 <= value < 2**63:
        raise ResearchError("Invalid epoch milliseconds")
    return value


def funding_slot(time_ms):
    return (time_ms + FUNDING_GRACE) // FUNDING_WIDTH


def digest_text(value):
    if not isinstance(value, str) or not DIGEST.fullmatch(value):
        raise ResearchError("Expected a SHA-256 digest")
    return value


def exact(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with localcontext(CONTEXT):
            return fn(*args, **kwargs)

    return wrapped


def jsonable(value):
    if is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: jsonable(item)
            for field in fields(value)
            if (item := getattr(value, field.name)) is not None
            or not field.metadata.get("omit_none")
        }
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise ResearchError("JSON object keys must be strings")
        return {key: jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [jsonable(item) for item in value]
    if isinstance(value, Decimal):
        return format(decimal(value), "f")
    if value is None or type(value) in {str, int, bool}:
        return value
    raise ResearchError(f"Unsupported canonical value: {type(value).__name__}")


def _domain_jsonable(value):
    if isinstance(value, Decimal) and value.is_finite():
        if not value:
            return "0"
        text = format(value, "f")
        return text.rstrip("0").rstrip(".") if "." in text else text
    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: _domain_jsonable(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, Mapping):
        if any(type(key) is not str for key in value):
            raise ResearchError("Canonical JSON keys must be strings")
        return {
            key: _domain_jsonable(value[key])
            for key in sorted(value, key=lambda s: s.encode("utf-16-be"))
        }
    if isinstance(value, (tuple, list)):
        return [_domain_jsonable(item) for item in value]
    if value is None or type(value) in (str, bool):
        return value
    if type(value) is int and abs(value) < 1 << 53:
        return value
    raise ResearchError("Canonical JSON requires safe integers and exact decimal strings")


def encode(value, *, domain_canonical=False):
    return json.dumps(
        _domain_jsonable(value) if domain_canonical else jsonable(value),
        ensure_ascii=False,
        sort_keys=not domain_canonical,
        separators=(",", ":"),
        allow_nan=False,
    )


def digest(value):
    return sha256(encode(value).encode()).hexdigest()


def domain_digest(domain: str, value: object) -> str:
    """Hash the archived domain encoding, including dataclass field order."""
    prefix = domain.encode("ascii") + b"\0"
    try:
        payload = encode(value, domain_canonical=True).encode("utf-8")
    except (UnicodeError, RecursionError) as exc:
        raise ResearchError("Invalid canonical JSON encoding") from exc
    return sha256(prefix + payload).hexdigest()


def local_path(path):
    resolved = Path(path).expanduser().resolve()
    if any(part in {".quant-v080", ".quant-v080-venv", ".hermes"} for part in resolved.parts):
        raise ResearchError("Operator runtime paths are outside research scope")
    return resolved
