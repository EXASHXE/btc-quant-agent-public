"""Scientific Protocol V2 statistical diagnostics, Ledger V2 manifest, and anti-leakage verifiers.

Implements Sol Amendments A3 & A6 and causal bar-close / protected-data anti-leakage checks
using pure Python stdlib + exact Decimal arithmetic under ``@exact`` (zero binary floats,
zero network access, zero empirical archive reads).
"""

from __future__ import annotations

import builtins
import io
import os
import re
import sqlite3
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, fields, is_dataclass, replace
from decimal import Decimal
from enum import Enum, StrEnum
from random import Random
from types import MappingProxyType
from typing import Any, Literal
from urllib.parse import unquote, urlsplit

from ._common import (
    FRAMES,
    FUNDING_WIDTH,
    ZERO,
    D,
    ResearchError,
    decimal,
    digest_text,
    exact,
    timestamp,
)
from .exp0_admission import canonical_value, domain_digest
from .metrics import percentile
from .records import (
    ARCHIVE_FINAL_BAR,
    ARCHIVE_SETTLEMENT_EVENT,
    RECORDED_EVENT_TIME,
    Funding,
    Kline,
    LookaheadError,
    MarketSlice,
    OpenInterest,
    validate_symbol,
)

# ---------------------------------------------------------------------------
# Schema & Constants
# ---------------------------------------------------------------------------

PROTOCOL_V2_SCHEMA_VERSION = "QUANT_RESEARCH_SCI_PROTOCOL_V2_DIAGNOSTICS_V1"
LEDGER_V2_MANIFEST_SCHEMA_VERSION = "QUANT_RESEARCH_LEDGER_V2_TRIAL_MANIFEST_V1"
CONCENTRATION_FRAGILE_FLAG = "CONCENTRATION_FRAGILE"
DEFAULT_SPARSE_CLUSTER_THRESHOLD = 12
DEFAULT_CLUSTER_BOOTSTRAP_SEED = 20261206
DEFAULT_CLUSTER_BOOTSTRAP_RESAMPLES = 2000
DEFAULT_BASELINE_M_GLOBAL = 20

LEDGER_V2_MANIFEST_DOMAIN = "QUANT/SCI_PROTOCOL_V2/LEDGER_MANIFEST/V1"
TRIAL_VARIANT_SPEC_DOMAIN = "QUANT/SCI_PROTOCOL_V2/TRIAL_VARIANT_SPEC/V1"
FROZEN_B2_ANCHOR_DOMAIN = "QUANT/SCI_PROTOCOL_V2/FROZEN_B2_ANCHOR/V1"
CAUSAL_DECISION_DOMAIN = "QUANT/SCI_PROTOCOL_V2/CAUSAL_DECISION/V1"

ALLOWED_ARM_ROLES = frozenset(
    {"PRIMARY", "SECONDARY_PREREG", "ANCHOR_CONTROL", "DIAGNOSTIC_ONLY"}
)
ALLOWED_PARTITION_SCOPES = frozenset({"SYNTHETIC_ONLY", "DEV", "WF1_WF6"})
ALLOWED_CLUSTER_MODES = frozenset({"CONNECTED_GAP", "FIXED_BUCKET"})
FROZEN_B2_STRATEGY_ID = "B2_TREND_SETUP_V1"
DEFAULT_FORBIDDEN_DATA_PREFIXES = ("/root/workspace/quant/data",)

_HEX64_RE = re.compile(r"[0-9a-f]{64}\Z")


# ---------------------------------------------------------------------------
# Internal Validation & Canonicalization Helpers
# ---------------------------------------------------------------------------


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if type(value) is not str or not value.strip():
        raise ResearchError(f"{field_name} must be a non-empty string")
    return value


def _require_int(value: Any, field_name: str, *, minimum: int | None = None) -> int:
    if type(value) is not int:
        raise ResearchError(f"{field_name} must be an exact int")
    if minimum is not None and value < minimum:
        raise ResearchError(f"{field_name} must be >= {minimum}")
    return value


def _require_bool(value: Any, field_name: str) -> bool:
    if type(value) is not bool:
        raise ResearchError(f"{field_name} must be a bool")
    return value


def _sanitize_for_canonical(value: Any) -> Any:
    """Convert StrEnum/Enum/dataclass/Mapping values into canonical_value-compatible objects."""
    if isinstance(value, Enum):
        return _sanitize_for_canonical(value.value)
    if isinstance(value, Decimal):
        return decimal(value)
    if is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _sanitize_for_canonical(getattr(value, field.name))
            for field in fields(value)
        }
    if isinstance(value, Mapping):
        if any(type(key) is not str for key in value):
            raise ResearchError("Canonical mapping keys must be exact strings")
        return {key: _sanitize_for_canonical(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_sanitize_for_canonical(item) for item in value]
    if value is None or type(value) in (str, bool, int):
        return value
    raise ResearchError(f"Unsupported value for canonical serialization: {type(value).__name__}")


def _to_canonical_dict(payload: Mapping[str, Any]) -> dict[str, Any]:
    result = canonical_value(_sanitize_for_canonical(payload))
    if not isinstance(result, dict):
        raise ResearchError("Canonical dictionary conversion failed")
    return result


def _format_confidence_key(level: Decimal) -> str:
    text = format(level, "f")
    if "." not in text:
        return format(level.quantize(D("0.01")), "f")
    frac = text.split(".", 1)[1]
    if len(frac) < 2:
        return format(level.quantize(D("0.01")), "f")
    return text


# ---------------------------------------------------------------------------
# Sol Amendment A3: Leave-1-Winner-Out (L1WO) & Leave-2-Winners-Out (L2WO)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WinnerConcentrationReport:
    """Diagnostic-only L1WO/L2WO winner concentration sensitivity report (Sol Amendment A3)."""

    trade_count: int
    positive_trade_count: int
    baseline_sum_r: Decimal
    baseline_expectancy_r: Decimal | None
    gross_positive_sum_r: Decimal
    largest_winner_r: Decimal | None
    second_largest_winner_r: Decimal | None
    l1wo_trade_count: int
    l1wo_sum_r: Decimal | None
    l1wo_expectancy_r: Decimal | None
    l2wo_trade_count: int
    l2wo_sum_r: Decimal | None
    l2wo_expectancy_r: Decimal | None
    top1_share_of_net_r: Decimal | None
    top2_share_of_net_r: Decimal | None
    top1_share_of_gross_wins: Decimal | None
    top2_share_of_gross_wins: Decimal | None
    diagnostic_flags: tuple[str, ...]
    fragility_reasons: tuple[str, ...]
    is_concentration_fragile: bool
    is_diagnostic_flag_only: Literal[True] = True
    automatic_l2_failure: Literal[False] = False

    def __post_init__(self) -> None:
        _require_int(self.trade_count, "trade_count", minimum=0)
        _require_int(self.positive_trade_count, "positive_trade_count", minimum=0)
        _require_int(self.l1wo_trade_count, "l1wo_trade_count", minimum=0)
        _require_int(self.l2wo_trade_count, "l2wo_trade_count", minimum=0)
        _require_bool(self.is_concentration_fragile, "is_concentration_fragile")
        if self.is_diagnostic_flag_only is not True or self.automatic_l2_failure is not False:
            raise ResearchError(
                "Sol Amendment A3 invariant violated: winner concentration fragility is "
                "strictly a diagnostic flag and NEVER an automatic L2 failure"
            )
        object.__setattr__(self, "baseline_sum_r", decimal(self.baseline_sum_r))
        object.__setattr__(self, "gross_positive_sum_r", decimal(self.gross_positive_sum_r))
        for opt_name in (
            "baseline_expectancy_r",
            "largest_winner_r",
            "second_largest_winner_r",
            "l1wo_sum_r",
            "l1wo_expectancy_r",
            "l2wo_sum_r",
            "l2wo_expectancy_r",
            "top1_share_of_net_r",
            "top2_share_of_net_r",
            "top1_share_of_gross_wins",
            "top2_share_of_gross_wins",
        ):
            val = getattr(self, opt_name)
            if val is not None:
                object.__setattr__(self, opt_name, decimal(val))
        object.__setattr__(
            self,
            "diagnostic_flags",
            tuple(_require_non_empty_str(f, "diagnostic_flags[]") for f in self.diagnostic_flags),
        )
        object.__setattr__(
            self,
            "fragility_reasons",
            tuple(_require_non_empty_str(r, "fragility_reasons[]") for r in self.fragility_reasons),
        )

    def to_canonical_dict(self) -> dict[str, Any]:
        return _to_canonical_dict(
            {
                "schema_version": PROTOCOL_V2_SCHEMA_VERSION,
                "diagnostic_kind": "WINNER_CONCENTRATION_SENSITIVITY",
                "trade_count": self.trade_count,
                "positive_trade_count": self.positive_trade_count,
                "baseline_sum_r": self.baseline_sum_r,
                "baseline_expectancy_r": self.baseline_expectancy_r,
                "gross_positive_sum_r": self.gross_positive_sum_r,
                "largest_winner_r": self.largest_winner_r,
                "second_largest_winner_r": self.second_largest_winner_r,
                "l1wo_trade_count": self.l1wo_trade_count,
                "l1wo_sum_r": self.l1wo_sum_r,
                "l1wo_expectancy_r": self.l1wo_expectancy_r,
                "l2wo_trade_count": self.l2wo_trade_count,
                "l2wo_sum_r": self.l2wo_sum_r,
                "l2wo_expectancy_r": self.l2wo_expectancy_r,
                "top1_share_of_net_r": self.top1_share_of_net_r,
                "top2_share_of_net_r": self.top2_share_of_net_r,
                "top1_share_of_gross_wins": self.top1_share_of_gross_wins,
                "top2_share_of_gross_wins": self.top2_share_of_gross_wins,
                "diagnostic_flags": self.diagnostic_flags,
                "fragility_reasons": self.fragility_reasons,
                "is_concentration_fragile": self.is_concentration_fragile,
                "is_diagnostic_flag_only": self.is_diagnostic_flag_only,
                "automatic_l2_failure": self.automatic_l2_failure,
            }
        )


@exact
def evaluate_winner_concentration_sensitivity(
    trade_net_rs: Sequence[Decimal],
    *,
    l1wo_min_expectancy_r: Decimal = ZERO,
    l2wo_min_expectancy_r: Decimal = ZERO,
    top1_share_warn: Decimal = D("0.50"),
    top2_share_warn: Decimal = D("0.75"),
) -> WinnerConcentrationReport:
    """Evaluate L1WO and L2WO winner concentration sensitivity in exact Decimal arithmetic.

    Drops ONLY strictly positive winners (``> 0``) for L1WO (top 1) and L2WO (top 2).
    Never emits an automatic L2 failure; triggered rules only raise ``CONCENTRATION_FRAGILE``
    as a diagnostic flag (Sol Amendment A3).
    """
    if isinstance(trade_net_rs, (str, bytes)):
        raise ResearchError("trade_net_rs must be a sequence of exact Decimal values")

    min_l1 = decimal(l1wo_min_expectancy_r)
    min_l2 = decimal(l2wo_min_expectancy_r)
    warn_top1 = decimal(top1_share_warn)
    warn_top2 = decimal(top2_share_warn)
    if warn_top1 < ZERO or warn_top2 < ZERO:
        raise ResearchError("Share warning thresholds must be nonnegative exact Decimals")

    values = tuple(decimal(value) for value in trade_net_rs)
    trade_count = len(values)
    if trade_count == 0:
        return WinnerConcentrationReport(
            trade_count=0,
            positive_trade_count=0,
            baseline_sum_r=ZERO,
            baseline_expectancy_r=None,
            gross_positive_sum_r=ZERO,
            largest_winner_r=None,
            second_largest_winner_r=None,
            l1wo_trade_count=0,
            l1wo_sum_r=None,
            l1wo_expectancy_r=None,
            l2wo_trade_count=0,
            l2wo_sum_r=None,
            l2wo_expectancy_r=None,
            top1_share_of_net_r=None,
            top2_share_of_net_r=None,
            top1_share_of_gross_wins=None,
            top2_share_of_gross_wins=None,
            diagnostic_flags=(),
            fragility_reasons=(),
            is_concentration_fragile=False,
        )

    baseline_sum_r = sum(values, ZERO)
    baseline_expectancy_r = baseline_sum_r / D(trade_count)

    positives_desc = sorted((value for value in values if value > ZERO), reverse=True)
    positive_trade_count = len(positives_desc)
    gross_positive_sum_r = sum(positives_desc, ZERO)
    largest_winner_r = positives_desc[0] if positive_trade_count >= 1 else None
    second_largest_winner_r = positives_desc[1] if positive_trade_count >= 2 else None

    drop1 = min(1, positive_trade_count)
    l1wo_trade_count = trade_count - drop1
    if l1wo_trade_count == 0:
        l1wo_sum_r: Decimal | None = None
        l1wo_expectancy_r: Decimal | None = None
    else:
        removed1 = positives_desc[0] if drop1 == 1 else ZERO
        l1wo_sum_r = baseline_sum_r - removed1
        l1wo_expectancy_r = l1wo_sum_r / D(l1wo_trade_count)

    drop2 = min(2, positive_trade_count)
    l2wo_trade_count = trade_count - drop2
    if l2wo_trade_count == 0:
        l2wo_sum_r: Decimal | None = None
        l2wo_expectancy_r: Decimal | None = None
    else:
        removed2 = sum(positives_desc[:drop2], ZERO)
        l2wo_sum_r = baseline_sum_r - removed2
        l2wo_expectancy_r = l2wo_sum_r / D(l2wo_trade_count)

    top1_removed = positives_desc[0] if positive_trade_count >= 1 else ZERO
    top2_removed = sum(positives_desc[:2], ZERO)

    if baseline_sum_r > ZERO:
        top1_share_of_net_r: Decimal | None = top1_removed / baseline_sum_r
        top2_share_of_net_r: Decimal | None = top2_removed / baseline_sum_r
    else:
        top1_share_of_net_r = None
        top2_share_of_net_r = None

    if gross_positive_sum_r > ZERO:
        top1_share_of_gross_wins: Decimal | None = top1_removed / gross_positive_sum_r
        top2_share_of_gross_wins: Decimal | None = top2_removed / gross_positive_sum_r
    else:
        top1_share_of_gross_wins = None
        top2_share_of_gross_wins = None

    reasons: list[str] = []
    if baseline_expectancy_r > ZERO:
        if l1wo_expectancy_r is not None and l1wo_expectancy_r <= min_l1:
            reasons.append("L1WO_NON_POSITIVE_EXPECTANCY")
        if l2wo_expectancy_r is not None and l2wo_expectancy_r <= min_l2:
            reasons.append("L2WO_NON_POSITIVE_EXPECTANCY")
        if top1_share_of_net_r is not None and top1_share_of_net_r > warn_top1:
            reasons.append("TOP1_SHARE_EXCEEDS_THRESHOLD")
        if top2_share_of_net_r is not None and top2_share_of_net_r > warn_top2:
            reasons.append("TOP2_SHARE_EXCEEDS_THRESHOLD")

    is_fragile = bool(reasons)
    flags = (CONCENTRATION_FRAGILE_FLAG,) if is_fragile else ()

    return WinnerConcentrationReport(
        trade_count=trade_count,
        positive_trade_count=positive_trade_count,
        baseline_sum_r=baseline_sum_r,
        baseline_expectancy_r=baseline_expectancy_r,
        gross_positive_sum_r=gross_positive_sum_r,
        largest_winner_r=largest_winner_r,
        second_largest_winner_r=second_largest_winner_r,
        l1wo_trade_count=l1wo_trade_count,
        l1wo_sum_r=l1wo_sum_r,
        l1wo_expectancy_r=l1wo_expectancy_r,
        l2wo_trade_count=l2wo_trade_count,
        l2wo_sum_r=l2wo_sum_r,
        l2wo_expectancy_r=l2wo_expectancy_r,
        top1_share_of_net_r=top1_share_of_net_r,
        top2_share_of_net_r=top2_share_of_net_r,
        top1_share_of_gross_wins=top1_share_of_gross_wins,
        top2_share_of_gross_wins=top2_share_of_gross_wins,
        diagnostic_flags=flags,
        fragility_reasons=tuple(reasons),
        is_concentration_fragile=is_fragile,
        is_diagnostic_flag_only=True,
        automatic_l2_failure=False,
    )


# ---------------------------------------------------------------------------
# Sol Amendment A3/A6: Dependence-Aware Episode / Time-Cluster Resampling
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ClusterObservation:
    """Single trade/episode observation tagged with its dependence cluster."""

    observation_id: str
    cluster_id: str
    timestamp_ms: int
    net_r: Decimal
    symbol: str | None = None

    def __post_init__(self) -> None:
        _require_non_empty_str(self.observation_id, "observation_id")
        _require_non_empty_str(self.cluster_id, "cluster_id")
        timestamp(self.timestamp_ms)
        object.__setattr__(self, "net_r", decimal(self.net_r))
        if self.symbol is not None:
            _require_non_empty_str(self.symbol, "symbol")


def assign_time_clusters(
    observations: Sequence[ClusterObservation],
    *,
    cluster_window_ms: int,
    mode: str = "CONNECTED_GAP",
) -> tuple[ClusterObservation, ...]:
    """Deterministically assign calendar-time clusters to observations.

    Parameters
    ----------
    observations:
        Sequence of ``ClusterObservation`` rows (arbitrary input order).
    cluster_window_ms:
        Positive window width in milliseconds.
    mode:
        ``"CONNECTED_GAP"`` (default) groups observations whenever consecutive sorted events
        occur within ``cluster_window_ms`` of each other (guaranteeing simultaneous or
        overlapping trades across BTC/ETH/SOL share one cluster).
        ``"FIXED_BUCKET"`` assigns ``TIME_CLUSTER_{timestamp_ms // cluster_window_ms}``.
    """
    _require_int(cluster_window_ms, "cluster_window_ms", minimum=1)
    if mode not in ALLOWED_CLUSTER_MODES:
        raise ResearchError(f"Unsupported clustering mode: {mode!r}")
    if isinstance(observations, (str, bytes)):
        raise ResearchError("observations must be a sequence of ClusterObservation")
    rows = tuple(observations)
    for row in rows:
        if not isinstance(row, ClusterObservation):
            raise ResearchError("Every observation must be a ClusterObservation instance")
    if not rows:
        return ()

    ordered = sorted(rows, key=lambda item: (item.timestamp_ms, item.observation_id))

    if mode == "FIXED_BUCKET":
        return tuple(
            replace(item, cluster_id=f"TIME_CLUSTER_{item.timestamp_ms // cluster_window_ms}")
            for item in ordered
        )

    # CONNECTED_GAP clustering: chain consecutive events with gap <= cluster_window_ms
    clustered: list[ClusterObservation] = []
    cluster_index = 0
    cluster_anchor_ms = ordered[0].timestamp_ms
    prev_ms = ordered[0].timestamp_ms
    for item in ordered:
        if item.timestamp_ms - prev_ms > cluster_window_ms:
            cluster_index += 1
            cluster_anchor_ms = item.timestamp_ms
        prev_ms = item.timestamp_ms
        cid = f"TIME_CLUSTER_{cluster_index:06d}_{cluster_anchor_ms}"
        clustered.append(replace(item, cluster_id=cid))
    return tuple(clustered)


@dataclass(frozen=True, slots=True)
class ClusterBootstrapResult:
    """Dependence-aware ratio-of-sums cluster bootstrap report in exact Decimal arithmetic."""

    observation_count: int
    cluster_count: int
    effective_cluster_count: Decimal
    min_cluster_size: int
    max_cluster_size: int
    point_expectancy_r: Decimal | None
    bootstrap_mean_r: Decimal | None
    bootstrap_se_r: Decimal | None
    intervals: Mapping[str, Mapping[str, Decimal | None]]
    one_sided_p_value: Decimal | None
    resamples: int
    seed: int
    sparse_cluster_threshold: int
    sparse_cluster_warning: bool
    insufficient_clusters: bool
    uncertainty_disclosure: str

    def __post_init__(self) -> None:
        _require_int(self.observation_count, "observation_count", minimum=0)
        _require_int(self.cluster_count, "cluster_count", minimum=0)
        _require_int(self.min_cluster_size, "min_cluster_size", minimum=0)
        _require_int(self.max_cluster_size, "max_cluster_size", minimum=0)
        _require_int(self.resamples, "resamples", minimum=1)
        _require_int(self.seed, "seed")
        _require_int(self.sparse_cluster_threshold, "sparse_cluster_threshold", minimum=2)
        _require_bool(self.sparse_cluster_warning, "sparse_cluster_warning")
        _require_bool(self.insufficient_clusters, "insufficient_clusters")
        _require_non_empty_str(self.uncertainty_disclosure, "uncertainty_disclosure")
        object.__setattr__(self, "effective_cluster_count", decimal(self.effective_cluster_count))
        for opt_name in (
            "point_expectancy_r",
            "bootstrap_mean_r",
            "bootstrap_se_r",
            "one_sided_p_value",
        ):
            val = getattr(self, opt_name)
            if val is not None:
                object.__setattr__(self, opt_name, decimal(val))
        frozen_intervals: dict[str, Mapping[str, Decimal | None]] = {}
        for level_key, bounds in self.intervals.items():
            _require_non_empty_str(level_key, "intervals key")
            if not isinstance(bounds, Mapping) or set(bounds.keys()) != {"lower", "upper"}:
                raise ResearchError("Each interval entry must map 'lower' and 'upper'")
            lower = None if bounds["lower"] is None else decimal(bounds["lower"])
            upper = None if bounds["upper"] is None else decimal(bounds["upper"])
            frozen_intervals[level_key] = MappingProxyType({"lower": lower, "upper": upper})
        object.__setattr__(self, "intervals", MappingProxyType(frozen_intervals))

    def to_canonical_dict(self) -> dict[str, Any]:
        return _to_canonical_dict(
            {
                "schema_version": PROTOCOL_V2_SCHEMA_VERSION,
                "diagnostic_kind": "CLUSTER_BOOTSTRAP_EXPECTANCY",
                "observation_count": self.observation_count,
                "cluster_count": self.cluster_count,
                "effective_cluster_count": self.effective_cluster_count,
                "min_cluster_size": self.min_cluster_size,
                "max_cluster_size": self.max_cluster_size,
                "point_expectancy_r": self.point_expectancy_r,
                "bootstrap_mean_r": self.bootstrap_mean_r,
                "bootstrap_se_r": self.bootstrap_se_r,
                "intervals": self.intervals,
                "one_sided_p_value": self.one_sided_p_value,
                "resamples": self.resamples,
                "seed": self.seed,
                "sparse_cluster_threshold": self.sparse_cluster_threshold,
                "sparse_cluster_warning": self.sparse_cluster_warning,
                "insufficient_clusters": self.insufficient_clusters,
                "uncertainty_disclosure": self.uncertainty_disclosure,
            }
        )


@exact
def cluster_bootstrap_expectancy(
    observations: Sequence[ClusterObservation],
    *,
    resamples: int = DEFAULT_CLUSTER_BOOTSTRAP_RESAMPLES,
    seed: int = DEFAULT_CLUSTER_BOOTSTRAP_SEED,
    confidence_levels: tuple[Decimal, ...] = (D("0.80"), D("0.95")),
    sparse_cluster_threshold: int = DEFAULT_SPARSE_CLUSTER_THRESHOLD,
) -> ClusterBootstrapResult:
    """Dependence-aware ratio-of-sums cluster bootstrap for net expectancy (R).

    Resamples clusters with replacement over sorted ``cluster_id``s using deterministic
    ``random.Random(seed)``, preserving cluster sizes and simultaneous cross-symbol
    dependence. Computes exact ``Decimal`` linear-interpolated quantile intervals and a
    centered-null one-sided p-value with finite-sample ``+1`` Monte Carlo correction
    ``(exceedances + 1) / (resamples + 1)``.
    """
    _require_int(resamples, "resamples", minimum=1)
    _require_int(seed, "seed")
    _require_int(sparse_cluster_threshold, "sparse_cluster_threshold", minimum=2)
    if isinstance(observations, (str, bytes)):
        raise ResearchError("observations must be a sequence of ClusterObservation")
    if isinstance(confidence_levels, (str, bytes)) or not confidence_levels:
        raise ResearchError("confidence_levels must be a non-empty sequence of exact Decimals")

    parsed_levels: list[tuple[str, Decimal]] = []
    seen_keys: set[str] = set()
    for raw_level in confidence_levels:
        level = decimal(raw_level)
        if not ZERO < level < D(1):
            raise ResearchError("Confidence levels must lie strictly between 0 and 1")
        key = _format_confidence_key(level)
        if key in seen_keys:
            raise ResearchError(f"Duplicate confidence level key: {key}")
        seen_keys.add(key)
        parsed_levels.append((key, level))

    rows = tuple(observations)
    for row in rows:
        if not isinstance(row, ClusterObservation):
            raise ResearchError("Every observation must be a ClusterObservation instance")

    observation_count = len(rows)
    if observation_count == 0:
        empty_intervals = {key: {"lower": None, "upper": None} for key, _ in parsed_levels}
        return ClusterBootstrapResult(
            observation_count=0,
            cluster_count=0,
            effective_cluster_count=ZERO,
            min_cluster_size=0,
            max_cluster_size=0,
            point_expectancy_r=None,
            bootstrap_mean_r=None,
            bootstrap_se_r=None,
            intervals=empty_intervals,
            one_sided_p_value=None,
            resamples=resamples,
            seed=seed,
            sparse_cluster_threshold=sparse_cluster_threshold,
            sparse_cluster_warning=True,
            insufficient_clusters=True,
            uncertainty_disclosure=(
                f"INSUFFICIENT_CLUSTERS: observed 0 clusters (< 2 minimum, "
                f"< {sparse_cluster_threshold} sparse threshold); cluster bootstrap "
                "inference is unavailable."
            ),
        )

    groups: dict[str, list[ClusterObservation]] = defaultdict(list)
    for row in rows:
        groups[row.cluster_id].append(row)

    cluster_ids = sorted(groups.keys())
    cluster_count = len(cluster_ids)

    cluster_sizes: list[int] = []
    cluster_sums: list[Decimal] = []
    for cid in cluster_ids:
        members = sorted(
            groups[cid], key=lambda item: (item.timestamp_ms, item.observation_id, item.net_r)
        )
        cluster_sizes.append(len(members))
        cluster_sums.append(sum((member.net_r for member in members), ZERO))

    min_cluster_size = min(cluster_sizes)
    max_cluster_size = max(cluster_sizes)
    sum_sq_sizes = sum((D(size) * D(size) for size in cluster_sizes), ZERO)
    effective_cluster_count = (D(observation_count) * D(observation_count)) / sum_sq_sizes

    total_sum_r = sum(cluster_sums, ZERO)
    point_expectancy_r = total_sum_r / D(observation_count)
    sparse_cluster_warning = cluster_count < sparse_cluster_threshold
    insufficient_clusters = cluster_count < 2

    if insufficient_clusters:
        empty_intervals = {key: {"lower": None, "upper": None} for key, _ in parsed_levels}
        return ClusterBootstrapResult(
            observation_count=observation_count,
            cluster_count=cluster_count,
            effective_cluster_count=effective_cluster_count,
            min_cluster_size=min_cluster_size,
            max_cluster_size=max_cluster_size,
            point_expectancy_r=point_expectancy_r,
            bootstrap_mean_r=None,
            bootstrap_se_r=None,
            intervals=empty_intervals,
            one_sided_p_value=None,
            resamples=resamples,
            seed=seed,
            sparse_cluster_threshold=sparse_cluster_threshold,
            sparse_cluster_warning=sparse_cluster_warning,
            insufficient_clusters=True,
            uncertainty_disclosure=(
                f"INSUFFICIENT_CLUSTERS: observed {cluster_count} cluster (< 2 minimum, "
                f"< {sparse_cluster_threshold} sparse threshold; "
                f"K_eff={format(effective_cluster_count.quantize(D('0.01')), 'f')}); "
                "cluster bootstrap intervals and p-value are suppressed."
            ),
        )

    centered_sums = [
        c_sum - D(c_size) * point_expectancy_r
        for c_sum, c_size in zip(cluster_sums, cluster_sizes, strict=True)
    ]

    rng = Random(seed)
    boot_means: list[Decimal] = []
    exceed_count = 0
    k = cluster_count
    for _ in range(resamples):
        s_total = ZERO
        c_total = ZERO
        n_total = 0
        for _ in range(k):
            idx = rng.randrange(k)
            s_total += cluster_sums[idx]
            c_total += centered_sums[idx]
            n_total += cluster_sizes[idx]
        denom = D(n_total)
        boot_mean = s_total / denom
        boot_null_mean = c_total / denom
        boot_means.append(boot_mean)
        if boot_null_mean >= point_expectancy_r:
            exceed_count += 1

    bootstrap_mean_r = sum(boot_means, ZERO) / D(resamples)
    if resamples >= 2:
        variance = sum(((m - bootstrap_mean_r) ** 2 for m in boot_means), ZERO) / D(resamples - 1)
        bootstrap_se_r = variance.sqrt()
    else:
        bootstrap_se_r = ZERO

    sorted_means = sorted(boot_means)
    intervals: dict[str, dict[str, Decimal | None]] = {}
    for key, level in parsed_levels:
        tail = (D(1) - level) / D(2)
        lower = percentile(sorted_means, tail)
        upper = percentile(sorted_means, D(1) - tail)
        intervals[key] = {"lower": lower, "upper": upper}

    one_sided_p_value = D(exceed_count + 1) / D(resamples + 1)
    keff_text = format(effective_cluster_count.quantize(D("0.01")), "f")

    if sparse_cluster_warning:
        disclosure = (
            f"SPARSE_CLUSTER_WARNING: only {cluster_count} independent clusters "
            f"(K_eff={keff_text}, threshold={sparse_cluster_threshold}); "
            "finite-sample cluster-bootstrap uncertainty is wide and coverage is degraded; "
            "treat point expectancy and p-values as preliminary."
        )
    else:
        disclosure = (
            f"DEPENDENCE_AWARE_CLUSTER_BOOTSTRAP: {cluster_count} clusters "
            f"(K_eff={keff_text} >= {sparse_cluster_threshold} sparse threshold) "
            f"evaluated via ratio-of-sums cluster bootstrap (B={resamples}, seed={seed})."
        )

    return ClusterBootstrapResult(
        observation_count=observation_count,
        cluster_count=cluster_count,
        effective_cluster_count=effective_cluster_count,
        min_cluster_size=min_cluster_size,
        max_cluster_size=max_cluster_size,
        point_expectancy_r=point_expectancy_r,
        bootstrap_mean_r=bootstrap_mean_r,
        bootstrap_se_r=bootstrap_se_r,
        intervals=intervals,
        one_sided_p_value=one_sided_p_value,
        resamples=resamples,
        seed=seed,
        sparse_cluster_threshold=sparse_cluster_threshold,
        sparse_cluster_warning=sparse_cluster_warning,
        insufficient_clusters=False,
        uncertainty_disclosure=disclosure,
    )


# ---------------------------------------------------------------------------
# Sol Amendment A6: Exact Ledger V2 Trial-Identity Manifest Template
# ---------------------------------------------------------------------------


class TrialLifecycleState(StrEnum):
    PREREGISTERED_UNALLOCATED = "PREREGISTERED_UNALLOCATED"
    RESERVED = "RESERVED"
    ACCESS_GRANTED = "ACCESS_GRANTED"
    COMPLETED = "COMPLETED"
    ABANDONED_BEFORE_ACCESS = "ABANDONED_BEFORE_ACCESS"
    ZERO_TRIAL_AUDIT = "ZERO_TRIAL_AUDIT"


COUNTED_TRIAL_STATES = frozenset(
    {TrialLifecycleState.ACCESS_GRANTED, TrialLifecycleState.COMPLETED}
)


@dataclass(frozen=True, slots=True)
class TrialIdentityEntry:
    """Immutable Ledger V2 trial-identity record with strict M_global accounting invariants."""

    trial_id: str
    study_id: str
    strategy_id: str
    variant_id: str
    arm_role: str
    horizon_hours: int
    partition_scope: str
    spec_sha256: str
    state: TrialLifecycleState
    counts_toward_m_global: bool
    m_global_increment: int
    notes: str = ""

    def __post_init__(self) -> None:
        _require_non_empty_str(self.trial_id, "trial_id")
        _require_non_empty_str(self.study_id, "study_id")
        _require_non_empty_str(self.strategy_id, "strategy_id")
        _require_non_empty_str(self.variant_id, "variant_id")
        _require_non_empty_str(self.arm_role, "arm_role")
        if self.arm_role not in ALLOWED_ARM_ROLES:
            raise ResearchError(f"Unsupported arm_role: {self.arm_role!r}")
        _require_int(self.horizon_hours, "horizon_hours", minimum=1)
        _require_non_empty_str(self.partition_scope, "partition_scope")
        if "HOLDOUT" in self.partition_scope.upper():
            raise ResearchError(
                f"Protected partition scope is forbidden in Ledger V2 manifest: {self.partition_scope!r}"
            )
        if self.partition_scope not in ALLOWED_PARTITION_SCOPES:
            raise ResearchError(f"Unsupported partition_scope: {self.partition_scope!r}")
        digest_text(self.spec_sha256)
        try:
            coerced_state = TrialLifecycleState(self.state)
        except ValueError as exc:
            raise ResearchError(f"Invalid TrialLifecycleState: {self.state!r}") from exc
        object.__setattr__(self, "state", coerced_state)
        _require_bool(self.counts_toward_m_global, "counts_toward_m_global")
        _require_int(self.m_global_increment, "m_global_increment")
        if type(self.notes) is not str:
            raise ResearchError("notes must be a string")

        if coerced_state == TrialLifecycleState.ZERO_TRIAL_AUDIT and self.counts_toward_m_global:
            raise ResearchError("ZERO_TRIAL_AUDIT entry cannot count toward M_global")

        expected_increment = (
            1 if (self.counts_toward_m_global and coerced_state in COUNTED_TRIAL_STATES) else 0
        )
        if self.m_global_increment != expected_increment:
            raise ResearchError(
                f"Sol Amendment A6 M_global invariant violated for {self.trial_id!r}: "
                f"expected m_global_increment={expected_increment} for state={coerced_state.value!r} "
                f"and counts_toward_m_global={self.counts_toward_m_global}, "
                f"got {self.m_global_increment}"
            )

    def to_canonical_dict(self) -> dict[str, Any]:
        return _to_canonical_dict(
            {
                "trial_id": self.trial_id,
                "study_id": self.study_id,
                "strategy_id": self.strategy_id,
                "variant_id": self.variant_id,
                "arm_role": self.arm_role,
                "horizon_hours": self.horizon_hours,
                "partition_scope": self.partition_scope,
                "spec_sha256": self.spec_sha256,
                "state": self.state.value,
                "counts_toward_m_global": self.counts_toward_m_global,
                "m_global_increment": self.m_global_increment,
                "notes": self.notes,
            }
        )


@dataclass(frozen=True, slots=True)
class LedgerV2TrialManifest:
    """Exact Ledger V2 trial-identity manifest with zero double-counting and Holdout lock."""

    manifest_id: str
    baseline_m_global: int = DEFAULT_BASELINE_M_GLOBAL
    entries: tuple[TrialIdentityEntry, ...] = ()
    protocol_version: str = "SCI_PROTOCOL_V2"
    holdout_status: str = "LOCKED"
    trade_mode: str = "DISABLED"
    b2_status: str = "FROZEN"
    s9_status: str = "DEFAULT_OFF"
    schema_version: str = LEDGER_V2_MANIFEST_SCHEMA_VERSION

    def __post_init__(self) -> None:
        _require_non_empty_str(self.manifest_id, "manifest_id")
        _require_int(self.baseline_m_global, "baseline_m_global", minimum=0)
        for name in (
            "protocol_version",
            "holdout_status",
            "trade_mode",
            "b2_status",
            "s9_status",
            "schema_version",
        ):
            _require_non_empty_str(getattr(self, name), name)

        if isinstance(self.entries, (str, bytes)):
            raise ResearchError("entries must be a sequence of TrialIdentityEntry")
        coerced_entries = tuple(self.entries)
        seen_trial_ids: set[str] = set()
        seen_study_variants: set[tuple[str, str]] = set()
        for entry in coerced_entries:
            if not isinstance(entry, TrialIdentityEntry):
                raise ResearchError("Every manifest entry must be a TrialIdentityEntry")
            if entry.partition_scope == "FINAL_HOLDOUT" or "HOLDOUT" in entry.partition_scope.upper():
                raise ResearchError("FINAL_HOLDOUT is prohibited in LedgerV2TrialManifest")
            if entry.trial_id in seen_trial_ids:
                raise ResearchError(f"Duplicate trial_id in LedgerV2TrialManifest: {entry.trial_id!r}")
            seen_trial_ids.add(entry.trial_id)
            key = (entry.study_id, entry.variant_id)
            if key in seen_study_variants:
                raise ResearchError(
                    f"Duplicate (study_id, variant_id) pair in LedgerV2TrialManifest: {key!r}"
                )
            seen_study_variants.add(key)
        object.__setattr__(self, "entries", coerced_entries)

    @property
    def reserved_upper_bound(self) -> int:
        return sum(
            1
            for entry in self.entries
            if entry.counts_toward_m_global
            and entry.state != TrialLifecycleState.ABANDONED_BEFORE_ACCESS
        )

    @property
    def counted_access_granted_or_completed(self) -> int:
        return sum(entry.m_global_increment for entry in self.entries)

    @property
    def unburned_reserved_count(self) -> int:
        return self.reserved_upper_bound - self.counted_access_granted_or_completed

    @property
    def zero_trial_entry_count(self) -> int:
        return sum(1 for entry in self.entries if not entry.counts_toward_m_global)

    @property
    def projected_m_global_current(self) -> int:
        return self.baseline_m_global + self.counted_access_granted_or_completed

    @property
    def projected_m_global_upper_bound(self) -> int:
        return self.baseline_m_global + self.reserved_upper_bound

    def _canonical_body(self) -> dict[str, Any]:
        return _to_canonical_dict(
            {
                "schema_version": self.schema_version,
                "protocol_version": self.protocol_version,
                "manifest_id": self.manifest_id,
                "baseline_m_global": self.baseline_m_global,
                "holdout_status": self.holdout_status,
                "trade_mode": self.trade_mode,
                "b2_status": self.b2_status,
                "s9_status": self.s9_status,
                "reserved_upper_bound": self.reserved_upper_bound,
                "counted_access_granted_or_completed": self.counted_access_granted_or_completed,
                "unburned_reserved_count": self.unburned_reserved_count,
                "zero_trial_entry_count": self.zero_trial_entry_count,
                "projected_m_global_current": self.projected_m_global_current,
                "projected_m_global_upper_bound": self.projected_m_global_upper_bound,
                "entries": [entry.to_canonical_dict() for entry in self.entries],
            }
        )

    @property
    def manifest_sha256(self) -> str:
        return domain_digest(LEDGER_V2_MANIFEST_DOMAIN, self._canonical_body())

    def validate_zero_empirical_burn(self) -> None:
        """Fail closed if any empirical trial has been burned or Holdout is unlocked."""
        if self.counted_access_granted_or_completed != 0:
            raise ResearchError(
                "Zero empirical burn invariant violated: "
                f"counted_access_granted_or_completed={self.counted_access_granted_or_completed}"
            )
        if self.projected_m_global_current != self.baseline_m_global:
            raise ResearchError(
                "Zero empirical burn invariant violated: "
                f"projected_m_global_current={self.projected_m_global_current} != "
                f"baseline_m_global={self.baseline_m_global}"
            )
        if self.holdout_status != "LOCKED":
            raise ResearchError(
                f"Zero empirical burn invariant violated: holdout_status={self.holdout_status!r} != 'LOCKED'"
            )

    def to_canonical_dict(self) -> dict[str, Any]:
        body = self._canonical_body()
        return _to_canonical_dict({**body, "manifest_sha256": self.manifest_sha256})


def _maybe_sha256(value: Any) -> str | None:
    if type(value) is str and _HEX64_RE.fullmatch(value):
        return value
    return None


def _extract_prereg_str(prereg: Mapping[str, Any], keys: tuple[str, ...], default: str) -> str:
    for key in keys:
        val = prereg.get(key)
        if type(val) is str and val.strip():
            return val.strip()
    spec = prereg.get("spec")
    if isinstance(spec, Mapping):
        for key in keys:
            val = spec.get(key)
            if type(val) is str and val.strip():
                return val.strip()
    return default


def _extract_prereg_scope(prereg: Mapping[str, Any], default: str = "DEV") -> str:
    for key in ("partition_scope", "partition", "scope"):
        val = prereg.get(key)
        if type(val) is str and val.strip():
            return val.strip()
    return default


def _find_variant_entry(
    prereg: Mapping[str, Any],
    *,
    variant_id: str,
    horizon_hours: int,
    arm_role: str,
) -> Mapping[str, Any] | None:
    role_prefix = "primary" if arm_role == "PRIMARY" else "secondary"
    horizon_tag = f"{horizon_hours}h"
    for container_key in (
        "exit_cap_variants",
        "variants",
        "arms",
        "trials",
        "horizons",
        "variant_specs",
    ):
        container = prereg.get(container_key)
        if isinstance(container, Mapping):
            for lookup in (
                variant_id,
                horizon_tag,
                horizon_tag.upper(),
                str(horizon_hours),
                role_prefix,
                arm_role,
            ):
                candidate = container.get(lookup)
                if isinstance(candidate, Mapping):
                    return candidate
        elif isinstance(container, (list, tuple)):
            for item in container:
                if not isinstance(item, Mapping):
                    continue
                if (
                    item.get("variant_id") == variant_id
                    or item.get("horizon_hours") == horizon_hours
                    or item.get("max_hold_hours") == horizon_hours
                    or (item.get("arm_role") == arm_role and item.get("max_hold_hours") in (None, horizon_hours))
                ):
                    return item
    return None


def _extract_variant_id(
    prereg: Mapping[str, Any],
    *,
    default_variant_id: str,
    horizon_hours: int,
    arm_role: str,
) -> str:
    entry = _find_variant_entry(
        prereg,
        variant_id=default_variant_id,
        horizon_hours=horizon_hours,
        arm_role=arm_role,
    )
    if entry is not None:
        raw = entry.get("variant_id")
        if type(raw) is str and raw.strip():
            return raw.strip()
    return default_variant_id


def _extract_variant_spec_sha256(
    prereg: Mapping[str, Any],
    *,
    study_id: str,
    variant_id: str,
    horizon_hours: int,
    arm_role: str,
    single_arm: bool,
) -> str:
    """Resolve an explicit per-variant 64-hex SHA-256 or deterministically derive one."""
    role_prefix = "primary" if arm_role == "PRIMARY" else "secondary"
    horizon_tag = f"{horizon_hours}h"

    # 1. Inspect nested variant/arm/trial collections if present.
    entry = _find_variant_entry(
        prereg,
        variant_id=variant_id,
        horizon_hours=horizon_hours,
        arm_role=arm_role,
    )
    if entry is not None:
        for hash_key in (
            "strategy_spec_hash",
            "spec_sha256",
            "spec_hash",
            "sha256",
            "digest",
        ):
            if (found := _maybe_sha256(entry.get(hash_key))) is not None:
                return found

    spec_hashes = prereg.get("spec_hashes")
    if isinstance(spec_hashes, Mapping):
        for lookup in (
            variant_id,
            horizon_tag,
            horizon_tag.upper(),
            str(horizon_hours),
            role_prefix,
            arm_role,
        ):
            if (found := _maybe_sha256(spec_hashes.get(lookup))) is not None:
                return found

    # 2. Inspect role-specific or horizon-specific top-level keys.
    specific_keys = (
        f"{role_prefix}_spec_sha256",
        f"{role_prefix}_spec_hash",
        f"spec_sha256_{horizon_tag}",
        f"spec_hash_{horizon_tag}",
        f"h{horizon_hours}_spec_sha256",
    )
    for key in specific_keys:
        if (found := _maybe_sha256(prereg.get(key))) is not None:
            return found

    # 3. Single-arm direct spec digest if present.
    top_hash: str | None = None
    for key in (
        "strategy_spec_hash",
        "spec_sha256",
        "spec_hash",
        "prereg_sha256",
        "preregistration_sha256",
        "digest",
    ):
        if (found := _maybe_sha256(prereg.get(key))) is not None:
            top_hash = found
            break

    if single_arm and top_hash is not None:
        return top_hash

    # 4. Deterministic domain-separated derivation bound to full preregistration content.
    return domain_digest(
        TRIAL_VARIANT_SPEC_DOMAIN,
        _sanitize_for_canonical(
            {
                "study_id": study_id,
                "variant_id": variant_id,
                "arm_role": arm_role,
                "horizon_hours": horizon_hours,
                "parent_spec_sha256": top_hash,
                "variant_entry": entry,
                "prereg": prereg,
            }
        ),
    )


def _default_frozen_b2_anchor_sha256() -> str:
    return domain_digest(
        FROZEN_B2_ANCHOR_DOMAIN,
        {
            "strategy_id": FROZEN_B2_STRATEGY_ID,
            "variant_id": "B2_FROZEN_ANCHOR_CONTROL",
            "arm_role": "ANCHOR_CONTROL",
            "b2_status": "FROZEN",
            "protocol_version": "SCI_PROTOCOL_V2",
        },
    )


def build_wave_b3_trial_manifest(
    h2a_prereg: Mapping[str, Any],
    h2b_prereg: Mapping[str, Any],
    s02_v2_prereg: Mapping[str, Any],
    *,
    baseline_m_global: int = DEFAULT_BASELINE_M_GLOBAL,
    manifest_id: str = "MANIFEST-V15-WAVEB3-TRIAL-IDENTITY-V2",
    anchor_spec_sha256: str | None = None,
) -> LedgerV2TrialManifest:
    """Build the exact Wave B3 Ledger V2 trial-identity manifest template.

    All 5 empirical Wave B3 candidate arms (2 for H2-A 12h/24h, 2 for H2-B 48h/24h,
    1 for S02-V2 48h) are initialized in ``PREREGISTERED_UNALLOCATED`` state
    (``counted_access_granted_or_completed == 0``, ``reserved_upper_bound == 5``),
    paired with 1 ``ZERO_TRIAL_AUDIT`` / ``ANCHOR_CONTROL`` entry for Frozen B2
    (``B2_TREND_SETUP_V1``, ``counts_toward_m_global=False``, ``m_global_increment=0``).
    """
    for name, obj in (
        ("h2a_prereg", h2a_prereg),
        ("h2b_prereg", h2b_prereg),
        ("s02_v2_prereg", s02_v2_prereg),
    ):
        if not isinstance(obj, Mapping):
            raise ResearchError(f"{name} must be a Mapping")

    h2a_strategy = _extract_prereg_str(
        h2a_prereg, ("strategy_id", "candidate_id"), "H2A_VOL_COMPRESSION_BREAKOUT_V1"
    )
    h2b_strategy = _extract_prereg_str(
        h2b_prereg, ("strategy_id", "candidate_id"), "H2B_4H_TREND_CONTINUATION_V1"
    )
    s02_strategy = _extract_prereg_str(
        s02_v2_prereg, ("strategy_id", "candidate_id"), "S02_V2_FUNDING_CROWDING_V2"
    )

    h2a_scope = _extract_prereg_scope(h2a_prereg, "DEV")
    h2b_scope = _extract_prereg_scope(h2b_prereg, "DEV")
    s02_scope = _extract_prereg_scope(s02_v2_prereg, "DEV")

    b2_digest = (
        digest_text(anchor_spec_sha256)
        if anchor_spec_sha256 is not None
        else _default_frozen_b2_anchor_sha256()
    )

    h2a_v12 = _extract_variant_id(
        h2a_prereg,
        default_variant_id="H2A_PRIMARY_12H",
        horizon_hours=12,
        arm_role="PRIMARY",
    )
    h2a_v24 = _extract_variant_id(
        h2a_prereg,
        default_variant_id="H2A_SECONDARY_24H",
        horizon_hours=24,
        arm_role="SECONDARY_PREREG",
    )
    h2b_v48 = _extract_variant_id(
        h2b_prereg,
        default_variant_id="H2B_PRIMARY_48H",
        horizon_hours=48,
        arm_role="PRIMARY",
    )
    h2b_v24 = _extract_variant_id(
        h2b_prereg,
        default_variant_id="H2B_SECONDARY_24H",
        horizon_hours=24,
        arm_role="SECONDARY_PREREG",
    )
    s02_v48 = _extract_variant_id(
        s02_v2_prereg,
        default_variant_id="S02V2_PRIMARY_48H",
        horizon_hours=48,
        arm_role="PRIMARY",
    )

    entries = (
        TrialIdentityEntry(
            trial_id="WB3-H2A-12H",
            study_id="H2-A",
            strategy_id=h2a_strategy,
            variant_id=h2a_v12,
            arm_role="PRIMARY",
            horizon_hours=12,
            partition_scope=h2a_scope,
            spec_sha256=_extract_variant_spec_sha256(
                h2a_prereg,
                study_id="H2-A",
                variant_id=h2a_v12,
                horizon_hours=12,
                arm_role="PRIMARY",
                single_arm=False,
            ),
            state=TrialLifecycleState.PREREGISTERED_UNALLOCATED,
            counts_toward_m_global=True,
            m_global_increment=0,
            notes="Wave B3 H2-A primary 12h arm (preregistered, unallocated, zero burn).",
        ),
        TrialIdentityEntry(
            trial_id="WB3-H2A-24H",
            study_id="H2-A",
            strategy_id=h2a_strategy,
            variant_id=h2a_v24,
            arm_role="SECONDARY_PREREG",
            horizon_hours=24,
            partition_scope=h2a_scope,
            spec_sha256=_extract_variant_spec_sha256(
                h2a_prereg,
                study_id="H2-A",
                variant_id=h2a_v24,
                horizon_hours=24,
                arm_role="SECONDARY_PREREG",
                single_arm=False,
            ),
            state=TrialLifecycleState.PREREGISTERED_UNALLOCATED,
            counts_toward_m_global=True,
            m_global_increment=0,
            notes="Wave B3 H2-A secondary preregistered 24h arm (unallocated, zero burn).",
        ),
        TrialIdentityEntry(
            trial_id="WB3-H2B-48H",
            study_id="H2-B",
            strategy_id=h2b_strategy,
            variant_id=h2b_v48,
            arm_role="PRIMARY",
            horizon_hours=48,
            partition_scope=h2b_scope,
            spec_sha256=_extract_variant_spec_sha256(
                h2b_prereg,
                study_id="H2-B",
                variant_id=h2b_v48,
                horizon_hours=48,
                arm_role="PRIMARY",
                single_arm=False,
            ),
            state=TrialLifecycleState.PREREGISTERED_UNALLOCATED,
            counts_toward_m_global=True,
            m_global_increment=0,
            notes="Wave B3 H2-B primary 48h arm (preregistered, unallocated, zero burn).",
        ),
        TrialIdentityEntry(
            trial_id="WB3-H2B-24H",
            study_id="H2-B",
            strategy_id=h2b_strategy,
            variant_id=h2b_v24,
            arm_role="SECONDARY_PREREG",
            horizon_hours=24,
            partition_scope=h2b_scope,
            spec_sha256=_extract_variant_spec_sha256(
                h2b_prereg,
                study_id="H2-B",
                variant_id=h2b_v24,
                horizon_hours=24,
                arm_role="SECONDARY_PREREG",
                single_arm=False,
            ),
            state=TrialLifecycleState.PREREGISTERED_UNALLOCATED,
            counts_toward_m_global=True,
            m_global_increment=0,
            notes="Wave B3 H2-B secondary preregistered 24h arm (unallocated, zero burn).",
        ),
        TrialIdentityEntry(
            trial_id="WB3-S02V2-48H",
            study_id="S02-V2",
            strategy_id=s02_strategy,
            variant_id=s02_v48,
            arm_role="PRIMARY",
            horizon_hours=48,
            partition_scope=s02_scope,
            spec_sha256=_extract_variant_spec_sha256(
                s02_v2_prereg,
                study_id="S02-V2",
                variant_id=s02_v48,
                horizon_hours=48,
                arm_role="PRIMARY",
                single_arm=True,
            ),
            state=TrialLifecycleState.PREREGISTERED_UNALLOCATED,
            counts_toward_m_global=True,
            m_global_increment=0,
            notes="Wave B3 S02-V2 primary 48h arm (preregistered, unallocated, zero burn).",
        ),
        TrialIdentityEntry(
            trial_id="WB3-ANCHOR-B2",
            study_id="ANCHOR-B2",
            strategy_id=FROZEN_B2_STRATEGY_ID,
            variant_id="B2_FROZEN_ANCHOR_CONTROL",
            arm_role="ANCHOR_CONTROL",
            horizon_hours=48,
            partition_scope="DEV",
            spec_sha256=b2_digest,
            state=TrialLifecycleState.ZERO_TRIAL_AUDIT,
            counts_toward_m_global=False,
            m_global_increment=0,
            notes="Frozen B2 anchor control (zero-trial audit; does not increment M_global).",
        ),
    )

    manifest = LedgerV2TrialManifest(
        manifest_id=manifest_id,
        baseline_m_global=baseline_m_global,
        entries=entries,
        protocol_version="SCI_PROTOCOL_V2",
        holdout_status="LOCKED",
        trade_mode="DISABLED",
        b2_status="FROZEN",
        s9_status="DEFAULT_OFF",
        schema_version=LEDGER_V2_MANIFEST_SCHEMA_VERSION,
    )
    manifest.validate_zero_empirical_burn()
    return manifest


# ---------------------------------------------------------------------------
# Anti-Leakage & Causal Bar-Close Discipline Verifiers
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CausalInvarianceReport:
    """Bit-for-bit causal bar-close, lookahead-rejection, and OI-decoupling report."""

    strategy_id: str
    symbol: str
    decision_ms: int
    future_bar_invariance_ok: bool
    unclosed_bar_rejected_ok: bool
    oi_invariance_ok: bool | None
    baseline_decision_sha256: str
    perturbed_future_decision_sha256: str

    def __post_init__(self) -> None:
        _require_non_empty_str(self.strategy_id, "strategy_id")
        validate_symbol(self.symbol)
        timestamp(self.decision_ms)
        _require_bool(self.future_bar_invariance_ok, "future_bar_invariance_ok")
        _require_bool(self.unclosed_bar_rejected_ok, "unclosed_bar_rejected_ok")
        if self.oi_invariance_ok is not None:
            _require_bool(self.oi_invariance_ok, "oi_invariance_ok")
        digest_text(self.baseline_decision_sha256)
        digest_text(self.perturbed_future_decision_sha256)

    def to_canonical_dict(self) -> dict[str, Any]:
        return _to_canonical_dict(
            {
                "schema_version": PROTOCOL_V2_SCHEMA_VERSION,
                "diagnostic_kind": "CAUSAL_BAR_CLOSE_INVARIANCE",
                "strategy_id": self.strategy_id,
                "symbol": self.symbol,
                "decision_ms": self.decision_ms,
                "future_bar_invariance_ok": self.future_bar_invariance_ok,
                "unclosed_bar_rejected_ok": self.unclosed_bar_rejected_ok,
                "oi_invariance_ok": self.oi_invariance_ok,
                "baseline_decision_sha256": self.baseline_decision_sha256,
                "perturbed_future_decision_sha256": self.perturbed_future_decision_sha256,
            }
        )


def _build_causal_slice(
    *,
    symbol: str,
    decision_ms: int,
    bars_by_frame: Mapping[str, Sequence[Kline]],
    funding: Sequence[Funding],
    oi: Sequence[OpenInterest] = (),
) -> MarketSlice:
    filtered_bars: dict[str, tuple[Kline, ...]] = {}
    for frame, series in bars_by_frame.items():
        if frame not in FRAMES:
            raise ResearchError(f"Unsupported timeframe in causal slice: {frame!r}")
        visible = sorted(
            (bar for bar in series if bar.available_ms <= decision_ms),
            key=lambda row: row.available_ms,
        )
        filtered_bars[frame] = tuple(visible)

    visible_funding = tuple(
        sorted(
            (row for row in funding if row.available_ms <= decision_ms),
            key=lambda row: row.available_ms,
        )
    )
    visible_oi = tuple(
        sorted(
            (row for row in oi if row.available_ms <= decision_ms),
            key=lambda row: row.available_ms,
        )
    )
    return MarketSlice(
        symbol=symbol,
        decision_ms=decision_ms,
        bars=filtered_bars,
        funding=visible_funding,
        oi=visible_oi,
    )


def _synthesize_unclosed_bar(
    *,
    symbol: str,
    frame: str,
    decision_ms: int,
    reference_bars: Sequence[Kline],
) -> Kline:
    width = FRAMES[frame]
    open_ms = (decision_ms // width) * width
    close_ms = open_ms + width
    # When decision_ms is exact multiple of width, open_ms == decision_ms < close_ms.
    # When decision_ms is mid-bar, open_ms < decision_ms < close_ms.
    # In both cases available_ms == close_ms > decision_ms.
    ref_close = reference_bars[-1].close if reference_bars else D("100")
    shock_high = ref_close * D("2")
    shock_low = ref_close / D("2")
    if shock_low <= ZERO:
        shock_low = D("0.01")
    return Kline(
        symbol=symbol,
        frame=frame,
        open_ms=open_ms,
        close_ms=close_ms,
        available_ms=close_ms,
        open=ref_close,
        high=max(ref_close, shock_high),
        low=min(ref_close, shock_low),
        close=shock_high,
        volume=D("999999"),
        availability_basis=ARCHIVE_FINAL_BAR,
    )


def _synthesize_future_funding(*, symbol: str, decision_ms: int) -> Funding:
    next_slot = ((decision_ms // FUNDING_WIDTH) + 1) * FUNDING_WIDTH
    return Funding(
        symbol=symbol,
        funding_time_ms=next_slot,
        available_ms=next_slot,
        rate=D("0.01"),
        mark_price=D("50000"),
        interval_hours=8,
        availability_basis=ARCHIVE_SETTLEMENT_EVENT,
    )


def _synthesize_causal_oi(*, symbol: str, decision_ms: int) -> tuple[OpenInterest, ...]:
    step = FRAMES["5m"]
    first_ms = max(0, decision_ms - step)
    rows = [
        OpenInterest(
            symbol=symbol,
            create_time_ms=first_ms,
            available_ms=first_ms,
            sum_open_interest=D("123456.789"),
            sum_open_interest_value=D("987654321.123"),
            availability_basis=RECORDED_EVENT_TIME,
        )
    ]
    if decision_ms > first_ms:
        rows.append(
            OpenInterest(
                symbol=symbol,
                create_time_ms=decision_ms,
                available_ms=decision_ms,
                sum_open_interest=D("234567.891"),
                sum_open_interest_value=D("1122334455.66"),
                availability_basis=RECORDED_EVENT_TIME,
            )
        )
    return tuple(rows)


def _decision_digest(decisions: Any) -> str:
    return domain_digest(CAUSAL_DECISION_DOMAIN, _sanitize_for_canonical(decisions))


@exact
def verify_causal_bar_close_invariance(
    strategy_factory: Callable[[], Any],
    *,
    symbol: str,
    bars_by_frame: Mapping[str, Sequence[Kline]],
    funding: Sequence[Funding],
    decision_ms: int,
    future_bars_by_frame: Mapping[str, Sequence[Kline]] | None = None,
    future_funding: Sequence[Funding] | None = None,
    verify_oi_invariance: bool = False,
    oi_rows: Sequence[OpenInterest] = (),
) -> CausalInvarianceReport:
    """Verify strict causal bar-close invariance, lookahead rejection, and optional OI decoupling.

    1. Evaluates ``strategy_factory().evaluate(slice_a)`` on strictly causal data
       (``available_ms <= decision_ms``).
    2. Appends perturbed future bars/funding (``available_ms > decision_ms``), slices again
       to ``available_ms <= decision_ms``, evaluates ``strategy_factory().evaluate(slice_b)``,
       and verifies bit-for-bit identical canonical decision SHA-256.
    3. Verifies that constructing a ``MarketSlice`` containing an unclosed/future bar
       (``available_ms > decision_ms``) raises ``LookaheadError``.
    4. When ``verify_oi_invariance=True``, supplies causal ``OpenInterest`` rows
       (``available_ms <= decision_ms``) and verifies bit-for-bit identical output.
    """
    if not callable(strategy_factory):
        raise ResearchError("strategy_factory must be callable")
    validate_symbol(symbol)
    timestamp(decision_ms)
    if not isinstance(bars_by_frame, Mapping) or not bars_by_frame:
        raise ResearchError("bars_by_frame must be a non-empty mapping of frame -> Kline sequence")
    _require_bool(verify_oi_invariance, "verify_oi_invariance")

    # Step 1: Baseline strictly causal evaluation
    slice_a = _build_causal_slice(
        symbol=symbol,
        decision_ms=decision_ms,
        bars_by_frame=bars_by_frame,
        funding=funding,
        oi=(),
    )
    strat_a = strategy_factory()
    strategy_id = getattr(getattr(strat_a, "spec", None), "strategy_id", type(strat_a).__name__)
    decisions_a = strat_a.evaluate(slice_a)
    baseline_sha = _decision_digest(decisions_a)

    # Step 2: Future-bar & future-funding perturbation invariance
    perturbed_bars: dict[str, list[Kline]] = {
        frame: list(series) for frame, series in bars_by_frame.items()
    }
    added_future_bar: tuple[str, Kline] | None = None

    if future_bars_by_frame is not None:
        for frame, extra_series in future_bars_by_frame.items():
            if frame not in FRAMES:
                raise ResearchError(f"Unsupported timeframe in future_bars_by_frame: {frame!r}")
            bucket = perturbed_bars.setdefault(frame, [])
            existing_avail = {bar.available_ms for bar in bucket}
            for bar in extra_series:
                if bar.available_ms > decision_ms and bar.available_ms not in existing_avail:
                    bucket.append(bar)
                    existing_avail.add(bar.available_ms)
                    if added_future_bar is None:
                        added_future_bar = (frame, bar)

    if added_future_bar is None:
        # Pick finest available frame to synthesize a perturbed future/unclosed bar.
        target_frame = min(bars_by_frame.keys(), key=lambda f: FRAMES[f])
        synth_bar = _synthesize_unclosed_bar(
            symbol=symbol,
            frame=target_frame,
            decision_ms=decision_ms,
            reference_bars=slice_a.bars[target_frame],
        )
        perturbed_bars[target_frame].append(synth_bar)
        added_future_bar = (target_frame, synth_bar)

    perturbed_funding: list[Funding] = list(funding)
    existing_funding_avail = {row.available_ms for row in perturbed_funding}
    added_future_funding = False
    if future_funding is not None:
        for row in future_funding:
            if row.available_ms > decision_ms and row.available_ms not in existing_funding_avail:
                perturbed_funding.append(row)
                existing_funding_avail.add(row.available_ms)
                added_future_funding = True
    if not added_future_funding:
        synth_funding = _synthesize_future_funding(symbol=symbol, decision_ms=decision_ms)
        if synth_funding.available_ms not in existing_funding_avail:
            perturbed_funding.append(synth_funding)

    slice_b = _build_causal_slice(
        symbol=symbol,
        decision_ms=decision_ms,
        bars_by_frame=perturbed_bars,
        funding=perturbed_funding,
        oi=(),
    )
    strat_b = strategy_factory()
    decisions_b = strat_b.evaluate(slice_b)
    perturbed_sha = _decision_digest(decisions_b)
    future_bar_invariance_ok = baseline_sha == perturbed_sha

    # Step 3: Explicit MarketSlice rejection of an unclosed/future bar (available_ms > decision_ms)
    unclosed_frame, unclosed_bar = added_future_bar
    leaky_bars = dict(slice_a.bars)
    leaky_bars[unclosed_frame] = (*leaky_bars.get(unclosed_frame, ()), unclosed_bar)
    try:
        MarketSlice(
            symbol=symbol,
            decision_ms=decision_ms,
            bars=leaky_bars,
            funding=slice_a.funding,
            oi=(),
        )
    except LookaheadError:
        unclosed_bar_rejected_ok = True
    else:
        unclosed_bar_rejected_ok = False

    # Step 4: Optional OI-decoupling invariance verification
    oi_invariance_ok: bool | None = None
    if verify_oi_invariance:
        causal_oi = tuple(row for row in oi_rows if row.available_ms <= decision_ms)
        if not causal_oi:
            causal_oi = _synthesize_causal_oi(symbol=symbol, decision_ms=decision_ms)
        slice_oi = _build_causal_slice(
            symbol=symbol,
            decision_ms=decision_ms,
            bars_by_frame=bars_by_frame,
            funding=funding,
            oi=causal_oi,
        )
        strat_oi = strategy_factory()
        decisions_oi = strat_oi.evaluate(slice_oi)
        oi_sha = _decision_digest(decisions_oi)
        oi_invariance_ok = baseline_sha == oi_sha

    return CausalInvarianceReport(
        strategy_id=strategy_id,
        symbol=symbol,
        decision_ms=decision_ms,
        future_bar_invariance_ok=future_bar_invariance_ok,
        unclosed_bar_rejected_ok=unclosed_bar_rejected_ok,
        oi_invariance_ok=oi_invariance_ok,
        baseline_decision_sha256=baseline_sha,
        perturbed_future_decision_sha256=perturbed_sha,
    )


# ---------------------------------------------------------------------------
# Protected Empirical Data Read Blocker
# ---------------------------------------------------------------------------


def _normalize_prefixes(forbidden_prefixes: Sequence[str | os.PathLike[str]]) -> tuple[str, ...]:
    if isinstance(forbidden_prefixes, (str, bytes)) or not forbidden_prefixes:
        raise ResearchError("forbidden_prefixes must be a non-empty sequence of path strings")
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in forbidden_prefixes:
        text = os.fspath(raw)
        if type(text) is not str or not text.strip():
            raise ResearchError("Each forbidden prefix must be a non-empty path string")
        for candidate in (
            os.path.abspath(os.path.expanduser(text)),
            os.path.realpath(os.path.expanduser(text)),
        ):
            clean = candidate.rstrip(os.sep) or os.sep
            if clean not in seen:
                seen.add(clean)
                normalized.append(clean)
    return tuple(normalized)


def _match_forbidden_prefix(path_text: str, normalized_prefixes: tuple[str, ...]) -> str | None:
    expanded = os.path.expanduser(path_text)
    candidates = (os.path.abspath(expanded), os.path.realpath(expanded))
    for resolved in candidates:
        for prefix in normalized_prefixes:
            if prefix == os.sep:
                return prefix
            if resolved == prefix or resolved.startswith(prefix + os.sep):
                return prefix
    return None


def _resolve_sqlite_target(database: Any, *, uri: bool) -> str | None:
    if isinstance(database, bytes):
        raw = os.fsdecode(database)
    else:
        raw = os.fspath(database)
    if type(raw) is not str:
        return None
    if raw == "" or raw == ":memory:":
        return None
    if uri or raw.startswith("file:"):
        parsed = urlsplit(raw)
        if parsed.scheme == "file":
            if parsed.path in ("", ":memory:") or "mode=memory" in parsed.query:
                return None
            return unquote(parsed.path)
    return raw


@contextmanager
def forbid_protected_data_reads(
    forbidden_prefixes: tuple[str, ...] = DEFAULT_FORBIDDEN_DATA_PREFIXES,
) -> Iterator[None]:
    """Block any ``builtins.open``, ``io.open``, ``os.open``, or ``sqlite3.connect`` under protected paths.

    Raises ``ResearchError("FORBIDDEN_PROTECTED_DATA_ACCESS: ...")`` immediately if any
    resolved target path matches or lies beneath any prefix in ``forbidden_prefixes``, and
    cleanly restores all original hooks on exit.
    """
    normalized_prefixes = _normalize_prefixes(forbidden_prefixes)

    orig_builtin_open = builtins.open
    orig_io_open = io.open
    orig_os_open = os.open
    orig_sqlite_connect = sqlite3.connect

    def _guard_open_path(file: Any, api_name: str) -> None:
        if type(file) is int:
            return
        raw = os.fsdecode(file) if isinstance(file, bytes) else os.fspath(file)
        if type(raw) is str:
            matched = _match_forbidden_prefix(raw, normalized_prefixes)
            if matched is not None:
                raise ResearchError(
                    f"FORBIDDEN_PROTECTED_DATA_ACCESS: blocked {api_name}({raw!r}) "
                    f"under protected prefix {matched!r}"
                )

    def _guarded_builtin_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        _guard_open_path(file, "builtins.open")
        return orig_builtin_open(file, *args, **kwargs)

    def _guarded_io_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        _guard_open_path(file, "io.open")
        return orig_io_open(file, *args, **kwargs)

    def _guarded_os_open(
        path: Any, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> int:
        raw = os.fsdecode(path) if isinstance(path, bytes) else os.fspath(path)
        if type(raw) is str:
            effective = raw
            if dir_fd is not None and not os.path.isabs(raw):
                try:
                    base = os.readlink(f"/proc/self/fd/{dir_fd}")
                    effective = os.path.join(base, raw)
                except OSError:
                    effective = raw
            matched = _match_forbidden_prefix(effective, normalized_prefixes)
            if matched is not None:
                raise ResearchError(
                    f"FORBIDDEN_PROTECTED_DATA_ACCESS: blocked os.open({raw!r}) "
                    f"under protected prefix {matched!r}"
                )
        if dir_fd is None:
            return orig_os_open(path, flags, mode)
        return orig_os_open(path, flags, mode, dir_fd=dir_fd)

    def _guarded_sqlite_connect(database: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        uri_flag = bool(kwargs.get("uri", False))
        target = _resolve_sqlite_target(database, uri=uri_flag)
        if target is not None:
            matched = _match_forbidden_prefix(target, normalized_prefixes)
            if matched is not None:
                raise ResearchError(
                    f"FORBIDDEN_PROTECTED_DATA_ACCESS: blocked sqlite3.connect({target!r}) "
                    f"under protected prefix {matched!r}"
                )
        return orig_sqlite_connect(database, *args, **kwargs)

    builtins.open = _guarded_builtin_open  # type: ignore[assignment]
    io.open = _guarded_io_open  # type: ignore[assignment]
    os.open = _guarded_os_open  # type: ignore[assignment]
    sqlite3.connect = _guarded_sqlite_connect  # type: ignore[assignment]
    try:
        yield
    finally:
        builtins.open = orig_builtin_open
        io.open = orig_io_open
        os.open = orig_os_open
        sqlite3.connect = orig_sqlite_connect


__all__ = [
    "ALLOWED_ARM_ROLES",
    "ALLOWED_CLUSTER_MODES",
    "ALLOWED_PARTITION_SCOPES",
    "CAUSAL_DECISION_DOMAIN",
    "CONCENTRATION_FRAGILE_FLAG",
    "COUNTED_TRIAL_STATES",
    "DEFAULT_BASELINE_M_GLOBAL",
    "DEFAULT_CLUSTER_BOOTSTRAP_RESAMPLES",
    "DEFAULT_CLUSTER_BOOTSTRAP_SEED",
    "DEFAULT_FORBIDDEN_DATA_PREFIXES",
    "DEFAULT_SPARSE_CLUSTER_THRESHOLD",
    "FROZEN_B2_ANCHOR_DOMAIN",
    "FROZEN_B2_STRATEGY_ID",
    "LEDGER_V2_MANIFEST_DOMAIN",
    "LEDGER_V2_MANIFEST_SCHEMA_VERSION",
    "PROTOCOL_V2_SCHEMA_VERSION",
    "TRIAL_VARIANT_SPEC_DOMAIN",
    "CausalInvarianceReport",
    "ClusterBootstrapResult",
    "ClusterObservation",
    "LedgerV2TrialManifest",
    "TrialIdentityEntry",
    "TrialLifecycleState",
    "WinnerConcentrationReport",
    "assign_time_clusters",
    "build_wave_b3_trial_manifest",
    "cluster_bootstrap_expectancy",
    "evaluate_winner_concentration_sensitivity",
    "forbid_protected_data_reads",
    "verify_causal_bar_close_invariance",
]
