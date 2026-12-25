"""Constants, exceptions, lexical path guards, tier bounds, and ConsumedDevScope."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Literal

WARMUP_START_MS: int = 1638316800000       # 2021-12-01T00:00:00Z
DISCOVERY_START_MS: int = 1640995200000    # 2022-01-01T00:00:00Z
DISCOVERY_END_MS: int = 1735689600000      # 2025-01-01T00:00:00Z
SELECTION_END_MS: int = 1767225600000      # 2026-01-01T00:00:00Z
AUDIT_Q1_END_MS: int = 1775001600000       # 2026-04-01T00:00:00Z
DEV_CUTOFF_MS: int = 1777593600000         # 2026-05-01T00:00:00Z (hard sealed wall W)

MAX_DEV_PERIOD = "2026-04"
BLOCKED_PATH_MARKERS = (
    "s3_holdout",
    "prospective",
    "forward",
    "holdout_staging",
    "2026q2",
    "expansion",
)
_DEV_24_SYMBOLS: tuple[str, ...] = (
    "AAVEUSDT", "ADAUSDT", "APTUSDT", "ARBUSDT", "ATOMUSDT", "AVAXUSDT",
    "BCHUSDT", "BNBUSDT", "BTCUSDT", "DOGEUSDT", "DOTUSDT", "ETCUSDT",
    "ETHUSDT", "FILUSDT", "FTMUSDT", "LINKUSDT", "LTCUSDT", "MATICUSDT",
    "NEARUSDT", "OPUSDT", "SOLUSDT", "SUIUSDT", "UNIUSDT", "XRPUSDT",
)
_DEV_24_SYMBOLS_SET: frozenset[str] = frozenset(_DEV_24_SYMBOLS)
EXCLUDED_SYMBOLS: frozenset[str] = frozenset({"HYPEUSDT"})

TIMESTAMP_COL_BY_DATASET = {
    "klines": "open_ms",
    "mark_klines": "open_ms",
    "index_klines": "open_ms",
    "premium_klines": "open_ms",
    "oi_metrics": "create_time_ms",
    "funding": "funding_time_ms",
    "features": "open_ms",
    "cross_asset_1h": "open_time_ms",
}
FRAME_MS = {
    "1m": 60_000,
    "5m": 300_000,
    "15m": 900_000,
    "1h": 3_600_000,
    "4h": 14_400_000,
    "1d": 86_400_000,
}
CONSUMED_DEV_TIER_BOUNDS: Mapping[str, tuple[int, int]] = MappingProxyType(
    {
        "warmup": (WARMUP_START_MS, DISCOVERY_START_MS),
        "discovery": (DISCOVERY_START_MS, DISCOVERY_END_MS),
        "selection": (DISCOVERY_END_MS, SELECTION_END_MS),
        "internal_audit": (SELECTION_END_MS, DEV_CUTOFF_MS),
    }
)
_PERIOD_RE = re.compile(r"period=(\d{4}-\d{2})")
Tier = Literal["discovery", "selection", "internal_audit"]
ScopeTier = Literal["warmup", "discovery", "selection", "internal_audit"]


class HoldoutBoundaryError(PermissionError):
    """Raised when a path or manifest entry crosses the sealed holdout wall or lacks trust."""


class TierAccessError(PermissionError):
    """Raised when a caller requests a tier or spans past its boundary without authorization."""


class ScopeAuthorizationError(HoldoutBoundaryError):
    """Raised when a symbol, time range, or partition violates an explicit ConsumedDevScope."""


class CacheAuthorizationError(HoldoutBoundaryError):
    """Raised when a cache read/write fails pre-open scope, key, path, or digest checks."""


class SchemaBindingError(ValueError):
    """Raised when a source frame or parquet schema fails its bound physical field contract."""


def _period_key(ms: int) -> str:
    return dt.datetime.fromtimestamp(ms / 1000.0, tz=dt.UTC).strftime("%Y-%m")


def _lexical_normpath(path: Path | str) -> str:
    """Normalize path purely lexically with ZERO filesystem syscalls for absolute paths."""
    raw = str(path)
    if os.path.isabs(raw):
        return os.path.normpath(raw)
    return os.path.normpath(os.path.abspath(raw))


def _check_lexical(text: str) -> None:
    if "\x00" in text:
        raise HoldoutBoundaryError(f"Null byte in path: {text!r}")
    parts = Path(text).parts
    if ".." in parts:
        raise HoldoutBoundaryError(f"Root-escaping '..' segment rejected lexically: {text}")
    lower = text.lower()
    for marker in BLOCKED_PATH_MARKERS:
        if marker in lower:
            raise HoldoutBoundaryError(f"Blocked path marker '{marker}' in {text}")
    for match in _PERIOD_RE.finditer(text):
        if match.group(1) >= "2026-05":
            raise HoldoutBoundaryError(f"Blocked post-cutoff '{match.group(0)}' in {text}")


def assert_safe_dev_path(path: Path | str) -> Path:
    """Reject blocked or escaping paths purely lexically (ZERO filesystem I/O)."""
    raw_text = str(path)
    _check_lexical(raw_text)
    norm_text = _lexical_normpath(raw_text)
    _check_lexical(norm_text)
    return Path(norm_text)


def _assert_symbol_dev_24(symbol: str) -> str:
    sym = str(symbol)
    if sym in EXCLUDED_SYMBOLS:
        raise ScopeAuthorizationError(f"Symbol '{sym}' is explicitly excluded from DEV_24_SYMBOLS")
    if sym not in _DEV_24_SYMBOLS_SET:
        raise ScopeAuthorizationError(f"Symbol '{sym}' is not in authorized DEV_24_SYMBOLS")
    return sym


DATA_ROOT = assert_safe_dev_path(
    os.environ.get("QUANT_DATA_ROOT", "/root/workspace/quant/data/active")
)
CANONICAL_NORMALIZED_ROOT = DATA_ROOT / "hybrid_ml/v1/normalized/venue=binance"
CANONICAL_REPAIRS_ROOT = DATA_ROOT / "hybrid_ml/v1/r2_repairs/venue=binance"
CANONICAL_FEATURE_V2_ROOT = (
    DATA_ROOT / "hybrid_ml_features/v2/partitions/venue=binance/market_type=perp"
)
CANONICAL_CROSS_ASSET_1H_ROOT = DATA_ROOT / "Quant-agent-data/research/cross_asset_1h"
ALLOWED_DEV_ROOTS = (
    CANONICAL_NORMALIZED_ROOT,
    CANONICAL_REPAIRS_ROOT,
    CANONICAL_FEATURE_V2_ROOT,
    CANONICAL_CROSS_ASSET_1H_ROOT,
)
DEFAULT_MANIFEST_PATH = Path(
    os.environ.get(
        "QUANT_DEV_MANIFEST",
        "/root/workspace/quant/evidence/PKG-STEP4-P0-PREP-20261221/dev_file_manifest.json",
    )
)


def _is_under_canonical_roots(norm_path: str) -> bool:
    for root in ALLOWED_DEV_ROOTS:
        root_str = str(root)
        try:
            if os.path.commonpath([norm_path, root_str]) == root_str:
                return True
        except ValueError:
            continue
    return False


def _avail_offset_ms(dataset: str | None, frame: str) -> int:
    # Conservative assumption: OI +5m (300_000 ms) is NOT verified exchange publication latency.
    if dataset == "funding":
        return 0
    if dataset == "oi_metrics":
        return 300_000
    if dataset == "cross_asset_1h":
        return FRAME_MS["1h"]
    if frame not in FRAME_MS:
        raise ValueError(f"Unknown frame '{frame}' for dataset='{dataset}'")
    return FRAME_MS[frame]


def _classify_tier(min_ts_ms: int, max_ts_ms: int, max_available_ms: int) -> str:
    if max_ts_ms >= DEV_CUTOFF_MS or max_available_ms >= DEV_CUTOFF_MS:
        return "blocked_holdout"
    if max_ts_ms < DISCOVERY_END_MS and max_available_ms <= DISCOVERY_END_MS:
        return "discovery"
    if (
        min_ts_ms >= DISCOVERY_END_MS
        and max_ts_ms < SELECTION_END_MS
        and max_available_ms <= SELECTION_END_MS
    ):
        return "selection"
    if (
        min_ts_ms >= SELECTION_END_MS
        and max_ts_ms < DEV_CUTOFF_MS
        and max_available_ms < DEV_CUTOFF_MS
    ):
        return "internal_audit"
    return "multi_tier"


def _check_decision_ms(decision_ms: int | None) -> None:
    if decision_ms is not None and int(decision_ms) >= DEV_CUTOFF_MS:
        raise HoldoutBoundaryError(
            f"decision_ms={decision_ms} >= DEV_CUTOFF_MS={DEV_CUTOFF_MS} (strict < W required)"
        )


def resolve_tier_bounds(
    tier: Tier,
    start_ms: int | None = None,
    end_ms: int | None = None,
    *,
    allow_selection: bool = False,
    allow_frozen_internal_audit: bool = False,
) -> tuple[int, int]:
    """Validate tier authorization and return effective [start_ms, end_ms) bounds."""
    if end_ms is not None and int(end_ms) > DEV_CUTOFF_MS:
        raise HoldoutBoundaryError(f"end_ms={end_ms} > DEV_CUTOFF_MS={DEV_CUTOFF_MS}")
    if start_ms is not None and int(start_ms) >= DEV_CUTOFF_MS:
        raise HoldoutBoundaryError(f"start_ms={start_ms} >= DEV_CUTOFF_MS={DEV_CUTOFF_MS}")
    if tier == "discovery":
        floor, ceil = 0, DISCOVERY_END_MS
    elif tier == "selection":
        if not allow_selection:
            raise TierAccessError("tier='selection' requires allow_selection=True")
        floor, ceil = DISCOVERY_END_MS, SELECTION_END_MS
    elif tier == "internal_audit":
        if not allow_frozen_internal_audit:
            raise TierAccessError(
                "tier='internal_audit' requires allow_frozen_internal_audit=True"
            )
        floor, ceil = SELECTION_END_MS, DEV_CUTOFF_MS
    else:
        raise ValueError(f"Unknown tier: {tier!r}")
    eff_start = floor if start_ms is None else max(int(start_ms), floor)
    if end_ms is not None and int(end_ms) > ceil:
        raise TierAccessError(f"end_ms={end_ms} > tier='{tier}' ceiling={ceil}")
    eff_end = ceil if end_ms is None else int(end_ms)
    if eff_start >= eff_end:
        raise ValueError(f"Empty range [{eff_start}, {eff_end}) for tier='{tier}'")
    return eff_start, eff_end


@dataclass(frozen=True, slots=True)
class ConsumedDevScope:
    """Explicit offline consumed-DEV authorization scope passed via code/config (no grant JSON)."""

    start_ms: int
    end_ms: int
    tiers: tuple[ScopeTier, ...]
    symbols: tuple[str, ...] = _DEV_24_SYMBOLS
    strict_partition_avail_lt_wall: bool = True
    purpose: str = "offline_engineering"

    def __post_init__(self) -> None:
        if int(self.start_ms) >= DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(
                f"Scope start_ms={self.start_ms} >= DEV_CUTOFF_MS={DEV_CUTOFF_MS}"
            )
        if int(self.end_ms) > DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(
                f"Scope end_ms={self.end_ms} > DEV_CUTOFF_MS={DEV_CUTOFF_MS}"
            )
        if int(self.start_ms) >= int(self.end_ms):
            raise ValueError(f"Empty scope [{self.start_ms}, {self.end_ms})")
        if not self.tiers:
            raise TierAccessError("Scope must specify at least one consumed-DEV tier")
        valid_tiers: list[ScopeTier] = []
        for t in self.tiers:
            if t not in CONSUMED_DEV_TIER_BOUNDS:
                raise TierAccessError(f"Unknown or unauthorized tier in scope: {t!r}")
            valid_tiers.append(t)
        if not self.symbols:
            raise ScopeAuthorizationError("Scope must specify at least one symbol")
        validated_syms = tuple(sorted({_assert_symbol_dev_24(s) for s in self.symbols}))
        object.__setattr__(self, "symbols", validated_syms)
        object.__setattr__(self, "tiers", tuple(dict.fromkeys(valid_tiers)))

        # Validate [start_ms, end_ms) lies within the union of authorized tier bounds.
        max_tier_ceil = max(CONSUMED_DEV_TIER_BOUNDS[t][1] for t in self.tiers)
        min_tier_floor = min(CONSUMED_DEV_TIER_BOUNDS[t][0] for t in self.tiers)
        if int(self.end_ms) > max_tier_ceil:
            raise TierAccessError(
                f"Scope end_ms={self.end_ms} exceeds authorized tier ceiling {max_tier_ceil}"
            )
        if int(self.start_ms) < min_tier_floor:
            raise TierAccessError(
                f"Scope start_ms={self.start_ms} precedes authorized tier floor {min_tier_floor}"
            )

    @classmethod
    def default_full_consumed_dev(
        cls,
        *,
        symbols: Sequence[str] = _DEV_24_SYMBOLS,
        strict_partition_avail_lt_wall: bool = True,
        purpose: str = "offline_engineering",
    ) -> ConsumedDevScope:
        """Full Owner-authorized consumed-DEV [2021-12-01, 2026-05-01) UTC across all 4 tiers."""
        return cls(
            start_ms=WARMUP_START_MS,
            end_ms=DEV_CUTOFF_MS,
            tiers=("warmup", "discovery", "selection", "internal_audit"),
            symbols=tuple(symbols),
            strict_partition_avail_lt_wall=strict_partition_avail_lt_wall,
            purpose=purpose,
        )

    def max_authorized_tier_ceiling(self) -> int:
        return min(int(self.end_ms), max(CONSUMED_DEV_TIER_BOUNDS[t][1] for t in self.tiers))

    def allows_timestamp_interval(self, min_ts_ms: int, max_ts_ms: int) -> bool:
        """Return True iff every timestamp in [min_ts_ms, max_ts_ms] falls inside authorized tiers."""
        if max_ts_ms >= DEV_CUTOFF_MS or min_ts_ms >= DEV_CUTOFF_MS:
            return False
        # Merge contiguous authorized tier windows and check containment.
        intervals = sorted(CONSUMED_DEV_TIER_BOUNDS[t] for t in self.tiers)
        merged: list[tuple[int, int]] = []
        for lo, hi in intervals:
            if not merged or lo > merged[-1][1]:
                merged.append((lo, hi))
            else:
                merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        return any(lo <= min_ts_ms and max_ts_ms < hi for lo, hi in merged)

    def assert_symbol_allowed(self, symbol: str) -> str:
        sym = _assert_symbol_dev_24(symbol)
        if sym not in self.symbols:
            raise ScopeAuthorizationError(
                f"Symbol '{sym}' is outside configured scope symbols"
            )
        return sym

    def assert_observation_admissible(self, event_ms: int, available_ms: int) -> None:
        if int(event_ms) >= DEV_CUTOFF_MS or int(available_ms) >= DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(
                f"Observation violates strict < W wall: event_ms={event_ms}, "
                f"available_ms={available_ms}, W={DEV_CUTOFF_MS}"
            )
        if int(event_ms) < int(self.start_ms) or int(event_ms) >= int(self.end_ms):
            raise ScopeAuthorizationError(
                f"Observation event_ms={event_ms} outside scope [{self.start_ms}, {self.end_ms})"
            )

    def scope_digest(self) -> str:
        payload = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()
