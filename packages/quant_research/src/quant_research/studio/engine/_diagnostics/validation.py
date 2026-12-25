"""Constants and strict scalar/date/label validation primitives for Studio diagnostics."""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

DAY_MS = 86_400_000
MIN_EPOCH_MS = 1_000_000_000_000
BASE_3W_WINDOWS = ("B1_W1", "B1_W2", "B1_W3")
REQUIRED_TURNOVER_COLS = ("symbol", "turnover_usdt", "delta_units", "multiplier", "fill_price")
_MATCHED_NETTING_REQUIRED_FIELDS = ("capital", "allocation_digest")
_MATCHED_NETTING_CONTEXT_FIELDS = (
    "capital",
    "allocation_digest",
    "window",
    "window_name",
    "cost_bps",
    "fee_bps",
    "fund_mult",
    "symbols",
    "capped",
    "lag_minutes",
    "fee_regime",
)


def _require_exact_bool(value: Any, name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{name} must be bool, got {value!r}")
    return value


def _require_exact_int(value: Any, name: str, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, np.integer)):
        raise ValueError(f"{name} must be int, got {value!r}")  # noqa: TRY004
    iv = int(value)
    if minimum is not None and iv < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {iv}")
    return iv


def _require_finite_float(value: Any, name: str, *, minimum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, np.number)):
        raise ValueError(f"{name} must be a finite number, got {value!r}")  # noqa: TRY004
    fv = float(value)
    if not math.isfinite(fv):
        raise ValueError(f"non-finite {name}={value!r}")
    if minimum is not None and fv < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {fv}")
    return fv


def _normalize_utc_date_key(raw: Any, *, strategy_id: str) -> str:
    if isinstance(raw, bool) or raw is None:
        raise ValueError(f"{strategy_id}: invalid daily return date key {raw!r}")
    try:
        ts = pd.Timestamp(raw)
    except Exception as exc:
        raise ValueError(f"{strategy_id}: unparseable daily return date key {raw!r}") from exc
    if pd.isna(ts):
        raise ValueError(f"{strategy_id}: NaT daily return date key {raw!r}")
    if ts.tzinfo is not None:
        ts = ts.tz_convert("UTC")
    return ts.strftime("%Y-%m-%d")


def format_variant_label(*, capped: bool = False, lag_minutes: int = 0) -> str:
    """Return an explicit label separating base runs from capped/lagged variants."""
    cap_b = _require_exact_bool(capped, "capped")
    lag_i = _require_exact_int(lag_minutes, "lag_minutes", minimum=0)
    parts: list[str] = []
    if cap_b:
        parts.append("capped")
    if lag_i > 0:
        parts.append(f"lag_{lag_i}m")
    return "+".join(parts) if parts else "base"
