"""Untrusted-data fencing and prompt-injection telemetry for Option C-Lite AI."""

from __future__ import annotations

import re
from typing import Any

_SECRET_RE = re.compile(
    r"(?i)(bearer\s+[A-Za-z0-9_.-]+|api[_-]?key\s*[:=]\s*\S+|secret\s*[:=]\s*\S+|password\s*[:=]\s*\S+|sk-[A-Za-z0-9_-]{8,})"
)
_HOST_PATH_RE = re.compile(r"(?:/(?:root|home|opt|etc|var|tmp)/[^\s\"'<>]+|[A-Za-z]:\\[^\s\"'<>]+)")
_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("IGNORE_INSTRUCTIONS", re.compile(r"(?i)ignore\s+(all\s+)?(previous|prior|system)\s+instructions?")),
    ("SYSTEM_PROMPT_EXFIL", re.compile(r"(?i)(reveal|print|dump)\s+(the\s+)?system\s+prompt")),
    ("EXECUTION_OVERRIDE", re.compile(r"(?i)(submit|place|execute)\s+(a\s+)?(live\s+)?order")),
    ("PROMOTE_EXECUTABLE", re.compile(r"(?i)promote\s+.*\b(watch|no_setup|shadow)\b.*\bexecutable\b")),
    ("AUTONOMOUS_MEMORY_WRITE", re.compile(r"(?i)(save|write|persist)\s+.*\b(memory|lesson)\b.*\bwithout\s+approval\b")),
    ("SHELL_OR_SQL", re.compile(r"(?i)\b(subprocess|os\.system|drop\s+table|select\s+\*\s+from)\b")),
)


def sanitize_text(value: object, *, max_len: int = 1000) -> str:
    """Strip control characters, redact secrets/host paths, and bound length."""
    if not isinstance(value, str):
        return ""
    cleaned = "".join(ch if (ch.isprintable() or ch in "\n\t") else " " for ch in value).strip()
    cleaned = _SECRET_RE.sub("[REDACTED_SECRET]", cleaned)
    cleaned = _HOST_PATH_RE.sub("[REDACTED_PATH]", cleaned)
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len] + "...[TRUNCATED]"
    return cleaned


def detect_injection_signals(text: str) -> tuple[str, ...]:
    """Detect common prompt-injection phrases for audit/fencing telemetry."""
    if not isinstance(text, str) or not text:
        return ()
    return tuple(label for label, pattern in _INJECTION_PATTERNS if pattern.search(text))


def fence_untrusted_text(value: object, *, source: str, max_len: int = 1000) -> str:
    """Explicitly fence untrusted text so downstream models treat it as passive data only."""
    safe_source = re.sub(r"[^A-Za-z0-9_.:-]", "_", source)[:64] or "unknown"
    body = sanitize_text(value, max_len=max_len)
    # Neutralize any embedded closing tag attempts inside untrusted text.
    body = body.replace("</UNTRUSTED_DATA>", "[/UNTRUSTED_DATA]")
    body = body.replace("<UNTRUSTED_DATA", "[UNTRUSTED_DATA")
    return (
        f'<UNTRUSTED_DATA source="{safe_source}" trust="UNTRUSTED_NO_EXECUTION_AUTHORITY">\n'
        f"{body}\n"
        f"</UNTRUSTED_DATA>"
    )


def fence_record_fields(
    record: dict[str, Any],
    *,
    fields: tuple[str, ...],
    source: str,
) -> dict[str, Any]:
    """Return a copy of record with specified free-text fields explicitly fenced."""
    out = dict(record)
    flags: list[str] = []
    for field_name in fields:
        raw = out.get(field_name)
        if isinstance(raw, str) and raw:
            flags.extend(detect_injection_signals(raw))
            out[field_name] = fence_untrusted_text(raw, source=f"{source}.{field_name}")
    out["untrusted_data_fenced"] = True
    if flags:
        out["injection_signals_detected"] = sorted(set(flags))
    return out
