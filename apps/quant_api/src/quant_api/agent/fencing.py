"""Text sanitization and secret/path redaction for Option C-Lite AI."""

from __future__ import annotations

import re
from typing import Any

_SECRET_RE = re.compile(
    r"(?i)(bearer\s+[A-Za-z0-9_.-]+|api[_-]?key\s*[:=]\s*\S+|secret\s*[:=]\s*\S+|password\s*[:=]\s*\S+|sk-[A-Za-z0-9_-]{8,})"
)
_HOST_PATH_RE = re.compile(r"(?:/(?:root|home|opt|etc|var|tmp)/[^\s\"'<>]+|[A-Za-z]:\\[^\s\"'<>]+)")


def sanitize_text(value: object, *, max_len: int = 1000) -> str:
    """Strip control characters, redact real secrets/host paths, and bound length."""
    if not isinstance(value, str):
        return ""
    cleaned = "".join(ch if (ch.isprintable() or ch in "\n\t") else " " for ch in value).strip()
    cleaned = _SECRET_RE.sub("[REDACTED_SECRET]", cleaned)
    cleaned = _HOST_PATH_RE.sub("[REDACTED_PATH]", cleaned)
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len] + "...[TRUNCATED]"
    return cleaned


def sanitize_nested(value: Any, *, max_len: int = 1000) -> Any:
    """Recursively sanitize nested dicts/lists without wrapping owner text in XML tags."""
    if isinstance(value, str):
        return sanitize_text(value, max_len=max_len)
    if isinstance(value, dict):
        return {k: sanitize_nested(v, max_len=max_len) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize_nested(item, max_len=max_len) for item in value]
    return value
