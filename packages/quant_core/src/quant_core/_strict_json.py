"""Pure-stdlib strict JSON parsing helpers (zero binary float, non-finite constant, or duplicate key).

Shared internal utility for ``quant_core`` and ``quant_api`` callers. Preserves
caller-specific exception classes and error codes via optional error factories.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any, NoReturn

__all__ = (
    "loads_strict_json_object",
    "reject_json_constant",
    "reject_json_float",
    "unique_object_pairs_hook",
)


def reject_json_float(
    token: str,
    *,
    error_factory: Callable[[str], Exception] | None = None,
    error_cls: type[Exception] = ValueError,
) -> NoReturn:
    """Reject a JSON floating-point literal token."""
    if error_factory is not None:
        raise error_factory(token)
    raise error_cls(f"BINARY_FLOAT_FORBIDDEN:{token}")


def reject_json_constant(
    token: str,
    *,
    error_factory: Callable[[str], Exception] | None = None,
    error_cls: type[Exception] = ValueError,
) -> NoReturn:
    """Reject a non-finite JSON constant token (NaN, Infinity, -Infinity)."""
    if error_factory is not None:
        raise error_factory(token)
    raise error_cls(f"NON_FINITE_JSON_CONSTANT:{token}")


def unique_object_pairs_hook(
    pairs: list[tuple[str, Any]],
    *,
    error_factory: Callable[[str], Exception] | None = None,
    error_cls: type[Exception] = ValueError,
) -> dict[str, Any]:
    """Build a JSON object dict while rejecting any duplicate key."""
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            if error_factory is not None:
                raise error_factory(key)
            raise error_cls(f"DUPLICATE_JSON_KEY:{key}")
        out[key] = value
    return out


def loads_strict_json_object(
    raw: str,
    *,
    parse_float: Callable[[str], Any] | None = None,
    parse_constant: Callable[[str], Any] | None = None,
    object_pairs_hook: Callable[[list[tuple[str, Any]]], Any] | None = None,
    require_object: bool = True,
    float_error_factory: Callable[[str], Exception] | None = None,
    constant_error_factory: Callable[[str], Exception] | None = None,
    duplicate_error_factory: Callable[[str], Exception] | None = None,
    decode_error_factory: Callable[[json.JSONDecodeError], Exception] | None = None,
    non_object_error_factory: Callable[[Any], Exception] | None = None,
    error_cls: type[Exception] = ValueError,
) -> Any:
    """Parse strict JSON with configurable float/constant/duplicate-key error handling.

    By default rejects binary float literals, non-finite constants (NaN/Infinity),
    duplicate object keys, and non-object JSON roots. Pass ``parse_float=str`` to
    preserve float tokens as decimal strings, and ``require_object=False`` when
    non-object JSON roots (e.g., lists) are permitted.
    """
    effective_parse_float: Callable[[str], Any] = (
        parse_float
        if parse_float is not None
        else lambda tok: reject_json_float(
            tok, error_factory=float_error_factory, error_cls=error_cls
        )
    )
    effective_parse_constant: Callable[[str], Any] = (
        parse_constant
        if parse_constant is not None
        else lambda tok: reject_json_constant(
            tok, error_factory=constant_error_factory, error_cls=error_cls
        )
    )
    effective_pairs_hook: Callable[[list[tuple[str, Any]]], Any] = (
        object_pairs_hook
        if object_pairs_hook is not None
        else lambda pairs: unique_object_pairs_hook(
            pairs, error_factory=duplicate_error_factory, error_cls=error_cls
        )
    )
    try:
        parsed = json.loads(
            raw,
            parse_float=effective_parse_float,
            parse_constant=effective_parse_constant,
            object_pairs_hook=effective_pairs_hook,
        )
    except json.JSONDecodeError as exc:
        if decode_error_factory is not None:
            raise decode_error_factory(exc) from None
        raise
    if require_object and not isinstance(parsed, dict):
        if non_object_error_factory is not None:
            raise non_object_error_factory(parsed)
        raise TypeError(f"Expected JSON object, got {type(parsed).__name__}")
    return parsed
