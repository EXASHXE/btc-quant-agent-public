"""QUANT v1.5 — Standardized DSR Daily Marked Sharpe Summary Validator & Legacy Backfill Audit.

Strictly offline, read-only audit and sidecar summary reconstruction (``0`` empirical trials,
``M_global = 31`` unchanged, ``outcome_prices_read = 0``, ``HOLDOUT = LOCKED``):

1. **Strict Schema Validator (``validate_daily_marked_sharpe_summary_v1``):**
   Enforces the canonical ``QUANT_RESEARCH_DAILY_MARKED_SHARPE_SUMMARY_V1`` contract established
   by Trial #30 (``FLOW_VOL_TREND_V1``) and Trial #31 (``CROWDING_EXHAUSTION_SWING_REV_V1``):
   - Exact Decimal strings (zero binary floats, finite values only).
   - ``return_basis == "MARK_TO_MARKET_5M_CLOSE_EQUAL_RISK_1R"`` and
     ``daily_return_units == "NET_R_CHANGE_FIXED_INITIAL_RISK"``.
   - 64-lowercase-hex ``daily_returns_r_sha256`` and consistent integer UTC day counts.
2. **Read-Only Legacy Trial Backfill & Compatibility Audit (Trials #1..#31):**
   - Inspects the canonical read-only Trial Ledger V2 (``M_global = 31``) and sealed result
     artifacts across Trials #20..#31 without modifying any historical evidence directory.
   - Reconstructs an exact ``QUANT_RESEARCH_DAILY_MARKED_SHARPE_SUMMARY_V1`` sidecar for
     Trial #20 (``H1 S01`` / ``SIMPLE_DONCHIAN_ATR_BASELINE_V1``) directly from its sealed
     486-day WF and 356-day DEV ``daily_series`` (``net_equity_r`` increments), computing exact
     ``NET_R_CHANGE_FIXED_INITIAL_RISK`` moments, Bartlett ``n_eff_days``, ``psr_vs_zero``, and
     ``daily_returns_r_sha256``, while recording an explicit ``legacy_basis_disclosure`` for the
     486d 121h-purged WF calendar and 14 bps adverse-only funding basis.
   - Classifies Trials #1..#19, #21, #22..#24, #25, #26..#28, and #29 as
     ``NON_COMPATIBLE_LEGACY`` with exact machine-readable incompatibility reason codes.
   - Verifies Trials #30 and #31 as ``NATIVE_COMPATIBLE_V1`` and computes exact Trial #32
     (``M_global = 32``) Deflated Sharpe Ratio (DSR) benchmark readiness for both the strictly
     homogeneous native pool (``k = 2``: Trials #30 & #31) and the auxiliary sensitivity pool
     (``k = 3``: Trials #30, #31, and reconstructed #20).
"""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path
from statistics import NormalDist
from typing import Any

from ._common import DAY, ZERO, D, ResearchError, exact
from .crowding_exhaustion_rev import (
    DAILY_MARKED_SHARPE_SCHEMA_VERSION,
    DAILY_RETURN_BASIS,
    DAILY_RETURN_UNITS,
    DEFAULT_COST_BASIS,
    DSR_STATUS_COMPUTED,
    DSR_STATUS_UNAVAILABLE,
    canonical_decimal_str,
)
from .metrics import deflated_sharpe_ratio, sharpe_profile

# ---------------------------------------------------------------------------
# Constants, Classification Labels & Canonical Read-Only Evidence Paths
# ---------------------------------------------------------------------------

DSR_AUDIT_SCHEMA_VERSION = "QUANT_RESEARCH_DSR_COMPATIBILITY_AUDIT_V1"

CLASS_NATIVE_COMPATIBLE = "NATIVE_COMPATIBLE_V1"
CLASS_RECONSTRUCTED_LEGACY = "RECONSTRUCTED_LEGACY_WITH_BASIS_DISCLOSURE"
CLASS_NON_COMPATIBLE_LEGACY = "NON_COMPATIBLE_LEGACY"

LEGACY_S01_COST_BASIS = "LEGACY_14BPS_ALL_TAKER_ADVERSE_ONLY_FUNDING"
LEGACY_S01_PARTITION = "WF1_WF6_PURGED_486D"

DEFAULT_EVIDENCE_ROOT = Path("/root/workspace/quant/evidence")
DEFAULT_CANONICAL_LEDGER_PATH = (
    DEFAULT_EVIDENCE_ROOT
    / "PKG-V15-CROWDING-EXHAUSTION-TRIAL31-EMPIRICAL-20261207"
    / "trial_ledger_v2_after_trial31.sqlite"
)
CANONICAL_LEDGER_EXPECTED_SHA256 = (
    "8988bfc76be540d2a4cd48f0da6966b3643a1a3b30898db3039348ad63f60caf"
)

PRIMARY_NATIVE_POOL_KIND = "PRIMARY_NATIVE_OOS_CONTIGUOUS_546D_ONLY"
AUXILIARY_SENSITIVITY_POOL_KIND = "AUXILIARY_SENSITIVITY_WITH_RECONSTRUCTED_LEGACY"

_HEX64_RE = re.compile(r"\A[0-9a-f]{64}\Z")

# Module-private unforgeable per-process capability key (S2-F03).
# Never exported; minted exclusively inside verify_and_load_bound_native_sharpe_pool().
_BOUND_ENTRY_CAPABILITY_KEY: bytes = secrets.token_bytes(32)


def _compute_bound_entry_hmac(entry: BoundNativeSharpeEntry) -> str:
    payload = json.dumps(
        [
            entry.trial_number,
            entry.trial_id,
            entry.strategy_id,
            entry.spec_hash,
            entry.partition,
            entry.cost_basis,
            entry.admitted_utc_days,
            str(entry.unannualized_daily_sharpe),
            entry.daily_returns_r_sha256,
            entry.evidence_dir_rel,
            entry.sha256sums_file_sha256,
            entry.summary_file_sha256,
            entry.ledger_sha256,
            entry.classification,
        ],
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hmac.new(_BOUND_ENTRY_CAPABILITY_KEY, payload, sha256).hexdigest()


def _is_verified_bound_entry(entry: BoundNativeSharpeEntry) -> bool:
    tag = entry._verification_tag
    if type(tag) is not str or len(tag) != 64:
        return False
    expected = _compute_bound_entry_hmac(entry)
    return hmac.compare_digest(tag, expected)


def _mint_verified_bound_entry(
    *,
    trial_number: int,
    trial_id: str,
    strategy_id: str,
    spec_hash: str,
    partition: str,
    cost_basis: str,
    admitted_utc_days: int,
    unannualized_daily_sharpe: Decimal,
    daily_returns_r_sha256: str,
    evidence_dir_rel: str,
    sha256sums_file_sha256: str,
    summary_file_sha256: str,
    ledger_sha256: str,
) -> BoundNativeSharpeEntry:
    draft = BoundNativeSharpeEntry(
        trial_number=trial_number,
        trial_id=trial_id,
        strategy_id=strategy_id,
        spec_hash=spec_hash,
        partition=partition,
        cost_basis=cost_basis,
        admitted_utc_days=admitted_utc_days,
        unannualized_daily_sharpe=unannualized_daily_sharpe,
        daily_returns_r_sha256=daily_returns_r_sha256,
        evidence_dir_rel=evidence_dir_rel,
        sha256sums_file_sha256=sha256sums_file_sha256,
        summary_file_sha256=summary_file_sha256,
        ledger_sha256=ledger_sha256,
    )
    tag = _compute_bound_entry_hmac(draft)
    object.__setattr__(draft, "_verification_tag", tag)
    return draft


@dataclass(frozen=True, slots=True)
class NativeSummarySealBinding:
    """Cryptographic binding of a native V1 summary to its SHA256SUMS seal, trial_id & ledger."""

    trial_number: int
    trial_id: str
    expected_strategy_id: str
    evidence_dir_rel: str
    summary_filename: str
    expected_sha256sums_file_sha256: str
    expected_summary_sha256: str
    expected_ledger_sha256: str = CANONICAL_LEDGER_EXPECTED_SHA256

    def __post_init__(self) -> None:
        if type(self.trial_number) is not int or self.trial_number < 1:
            raise ResearchError("trial_number must be a positive integer")
        for name in ("trial_id", "expected_strategy_id", "evidence_dir_rel", "summary_filename"):
            val = getattr(self, name)
            if type(val) is not str or not val.strip():
                raise ResearchError(f"{name} must be a non-empty string")
        for digest_field in (
            "expected_sha256sums_file_sha256",
            "expected_summary_sha256",
            "expected_ledger_sha256",
        ):
            dval = getattr(self, digest_field)
            if type(dval) is not str or _HEX64_RE.fullmatch(dval) is None:
                raise ResearchError(f"{digest_field} must be 64 lowercase hex characters")


CANONICAL_NATIVE_SEAL_BINDINGS: tuple[NativeSummarySealBinding, ...] = (
    NativeSummarySealBinding(
        trial_number=30,
        trial_id="TRIAL-30",
        expected_strategy_id="FLOW_VOL_TREND_V1",
        evidence_dir_rel="PKG-V15-FLOW-STAGE2A-TRIAL30-EMPIRICAL-20261207",
        summary_filename="daily_marked_sharpe_summary.json",
        expected_sha256sums_file_sha256=(
            "641ac2490012ed26463fc1597372e6622943738bb20531988f1ced4ec5e064d3"
        ),
        expected_summary_sha256=(
            "d177789a61761238b4b97415e97b0f6e49799d83a6bf850abebd38db18dce6ae"
        ),
        expected_ledger_sha256=CANONICAL_LEDGER_EXPECTED_SHA256,
    ),
    NativeSummarySealBinding(
        trial_number=31,
        trial_id="TRIAL-31",
        expected_strategy_id="CROWDING_EXHAUSTION_SWING_REV_V1",
        evidence_dir_rel="PKG-V15-CROWDING-EXHAUSTION-TRIAL31-EMPIRICAL-20261207",
        summary_filename="daily_marked_sharpe_summary.json",
        expected_sha256sums_file_sha256=(
            "9a85b05bfbc1e7ee6d23a49116863a6cbab6d422fd772a6d329515053650ff54"
        ),
        expected_summary_sha256=(
            "196316a6bd41ddf3bf29c60ef4869abf28f06db8d4386d742decd0bc07c05202"
        ),
        expected_ledger_sha256=CANONICAL_LEDGER_EXPECTED_SHA256,
    ),
)


@dataclass(frozen=True, slots=True)
class BoundNativeSharpeEntry:
    """Verified native OOS_CONTIGUOUS 546d Sharpe entry bound to seal, trial_id, and ledger."""

    trial_number: int
    trial_id: str
    strategy_id: str
    spec_hash: str
    partition: str
    cost_basis: str
    admitted_utc_days: int
    unannualized_daily_sharpe: Decimal
    daily_returns_r_sha256: str
    evidence_dir_rel: str
    sha256sums_file_sha256: str
    summary_file_sha256: str
    ledger_sha256: str
    classification: str = CLASS_NATIVE_COMPATIBLE
    _verification_tag: str = field(default="", repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.classification != CLASS_NATIVE_COMPATIBLE:
            raise ResearchError(
                f"BoundNativeSharpeEntry requires {CLASS_NATIVE_COMPATIBLE!r}, "
                f"got {self.classification!r}"
            )
        if self.partition != "OOS_CONTIGUOUS":
            raise ResearchError(
                f"BoundNativeSharpeEntry requires partition='OOS_CONTIGUOUS', got {self.partition!r}"
            )
        if self.admitted_utc_days != 546:
            raise ResearchError(
                f"BoundNativeSharpeEntry requires 546 admitted_utc_days, got {self.admitted_utc_days}"
            )
        if self.cost_basis != DEFAULT_COST_BASIS:
            raise ResearchError(
                f"BoundNativeSharpeEntry requires cost_basis={DEFAULT_COST_BASIS!r}, "
                f"got {self.cost_basis!r}"
            )
        if not isinstance(self.unannualized_daily_sharpe, Decimal) or not self.unannualized_daily_sharpe.is_finite():
            raise ResearchError("unannualized_daily_sharpe must be a finite Decimal")
        for digest_field in (
            "spec_hash",
            "daily_returns_r_sha256",
            "sha256sums_file_sha256",
            "summary_file_sha256",
            "ledger_sha256",
        ):
            dval = getattr(self, digest_field)
            if type(dval) is not str or _HEX64_RE.fullmatch(dval) is None:
                raise ResearchError(f"{digest_field} must be 64 lowercase hex characters")

    def to_provenance_dict(self) -> dict[str, Any]:
        return {
            "trial_number": self.trial_number,
            "trial_id": self.trial_id,
            "strategy_id": self.strategy_id,
            "spec_hash": self.spec_hash,
            "partition": self.partition,
            "cost_basis": self.cost_basis,
            "admitted_utc_days": self.admitted_utc_days,
            "unannualized_daily_sharpe": canonical_decimal_str(self.unannualized_daily_sharpe),
            "daily_returns_r_sha256": self.daily_returns_r_sha256,
            "evidence_dir_rel": self.evidence_dir_rel,
            "sha256sums_file_sha256": self.sha256sums_file_sha256,
            "summary_file_sha256": self.summary_file_sha256,
            "ledger_sha256": self.ledger_sha256,
            "classification": self.classification,
        }


@dataclass(frozen=True, slots=True)
class ReconstructedLegacySharpeEntry:
    """Explicitly tagged legacy backfill Sharpe entry (FORBIDDEN inside PrimaryNativeDsrPool)."""

    trial_number: int
    trial_id: str
    strategy_id: str
    partition: str
    cost_basis: str
    unannualized_daily_sharpe: Decimal
    source_sha256: str
    classification: str = CLASS_RECONSTRUCTED_LEGACY

    def __post_init__(self) -> None:
        if self.classification != CLASS_RECONSTRUCTED_LEGACY:
            raise ResearchError(
                f"ReconstructedLegacySharpeEntry requires {CLASS_RECONSTRUCTED_LEGACY!r}"
            )
        if not isinstance(self.unannualized_daily_sharpe, Decimal) or not self.unannualized_daily_sharpe.is_finite():
            raise ResearchError("unannualized_daily_sharpe must be a finite Decimal")


@dataclass(frozen=True, slots=True)
class PrimaryNativeDsrPool:
    """Strictly isolated primary DSR pool containing ONLY seal-verified native 546d summaries."""

    entries: tuple[BoundNativeSharpeEntry, ...]
    ledger_sha256: str
    pool_kind: str = PRIMARY_NATIVE_POOL_KIND

    def __post_init__(self) -> None:
        if self.pool_kind != PRIMARY_NATIVE_POOL_KIND:
            raise ResearchError(f"PrimaryNativeDsrPool pool_kind must be {PRIMARY_NATIVE_POOL_KIND!r}")
        if type(self.ledger_sha256) is not str or _HEX64_RE.fullmatch(self.ledger_sha256) is None:
            raise ResearchError("ledger_sha256 must be 64 lowercase hex characters")
        seen_ids: set[str] = set()
        for entry in self.entries:
            if not isinstance(entry, BoundNativeSharpeEntry):
                raise ResearchError(
                    "PrimaryNativeDsrPool rejects non-native or reconstructed entries "
                    f"(got {type(entry).__name__})"
                )
            if not _is_verified_bound_entry(entry):
                raise ResearchError(
                    f"FORGED_BOUND_NATIVE_SHARPE_ENTRY: entry {entry.trial_id!r} lacks a valid "
                    "verification capability minted by verify_and_load_bound_native_sharpe_pool"
                )
            if entry.ledger_sha256 != self.ledger_sha256:
                raise ResearchError(
                    f"Ledger SHA-256 mismatch for {entry.trial_id}: "
                    f"{entry.ledger_sha256} != {self.ledger_sha256}"
                )
            if entry.trial_id in seen_ids:
                raise ResearchError(f"Duplicate trial_id in PrimaryNativeDsrPool: {entry.trial_id}")
            seen_ids.add(entry.trial_id)

    @property
    def sharpes(self) -> tuple[Decimal, ...]:
        return tuple(e.unannualized_daily_sharpe for e in self.entries)

    @property
    def trial_ids(self) -> tuple[str, ...]:
        return tuple(e.trial_id for e in self.entries)


@dataclass(frozen=True, slots=True)
class AuxiliarySensitivityDsrPool:
    """Strictly separate sensitivity pool combining native entries + reconstructed legacy entries."""

    primary_native_pool: PrimaryNativeDsrPool
    reconstructed_entries: tuple[ReconstructedLegacySharpeEntry, ...]
    pool_kind: str = AUXILIARY_SENSITIVITY_POOL_KIND

    def __post_init__(self) -> None:
        if self.pool_kind != AUXILIARY_SENSITIVITY_POOL_KIND:
            raise ResearchError(
                f"AuxiliarySensitivityDsrPool pool_kind must be {AUXILIARY_SENSITIVITY_POOL_KIND!r}"
            )
        if not isinstance(self.primary_native_pool, PrimaryNativeDsrPool):
            raise ResearchError("primary_native_pool must be a PrimaryNativeDsrPool")
        native_ids = set(self.primary_native_pool.trial_ids)
        for rec in self.reconstructed_entries:
            if not isinstance(rec, ReconstructedLegacySharpeEntry):
                raise ResearchError(
                    f"Expected ReconstructedLegacySharpeEntry, got {type(rec).__name__}"
                )
            if rec.trial_id in native_ids:
                raise ResearchError(
                    f"Reconstructed entry overlaps native trial_id: {rec.trial_id}"
                )

    @property
    def sharpes(self) -> tuple[Decimal, ...]:
        return (
            *self.primary_native_pool.sharpes,
            *(r.unannualized_daily_sharpe for r in self.reconstructed_entries),
        )

_REQUIRED_V1_TOP_FIELDS: tuple[str, ...] = (
    "schema_version",
    "trial_number",
    "m_global_after",
    "study_id",
    "strategy_id",
    "spec_hash",
    "partition",
    "window_start_ms",
    "window_end_ms",
    "entry_window_start_ms",
    "entry_window_end_ms",
    "return_basis",
    "initial_equity_r",
    "unit_risk_r",
    "daily_return_units",
    "cost_basis",
    "admitted_utc_days",
    "nonzero_mtm_days",
    "bartlett_n_eff_days",
    "unannualized_daily_sharpe",
    "annualized_mtm_sharpe_sqrt365",
    "skewness",
    "non_excess_kurtosis",
    "psr_vs_zero",
    "marked_max_drawdown_r",
    "realized_max_drawdown_r",
    "compatible_prior_summaries_count",
    "dsr_status",
    "dsr_value",
    "daily_returns_r_sha256",
)


@dataclass(frozen=True, slots=True)
class TrialArtifactRef:
    """Read-only pointer to a historical sealed empirical trial artifact."""

    trial_number: int
    trial_id: str
    study_id: str
    strategy_id: str
    relative_path: str
    parser_kind: str


TRIALS_20_TO_31_REGISTRY: tuple[TrialArtifactRef, ...] = (
    TrialArtifactRef(
        trial_number=20,
        trial_id="TRIAL-V15-H1-S2-EXP1-S01",
        study_id="STUDY_2",
        strategy_id="SIMPLE_DONCHIAN_ATR_BASELINE_V1",
        relative_path="PKG-V15-H1-S01-GATE-R3-STAGE2A-20261205/S01_STAGE2A_RESULTS.json",
        parser_kind="S01_DAILY_SERIES_RECONSTRUCT",
    ),
    TrialArtifactRef(
        trial_number=21,
        trial_id="TRIAL-21",
        study_id="STUDY_2",
        strategy_id="SWEEP_RECLAIM_PURE_RANGE_12H_V1",
        relative_path="PKG-V15-H2A-STAGE2A-EMPIRICAL-20261206/h2a_stage2a_results.json",
        parser_kind="AGGREGATE_ONLY_486D",
    ),
    TrialArtifactRef(
        trial_number=22,
        trial_id="TRIAL-22",
        study_id="SCI-EXIT-02 V2.1",
        strategy_id="SCI_EXIT02_V21_ARM_B_V21",
        relative_path="PKG-V15-SCI-EXIT02-V21-STAGE2A-20261206/sci_exit02_v21_stage2a_results.json",
        parser_kind="NO_DAILY_MTM_NO_MOMENTS",
    ),
    TrialArtifactRef(
        trial_number=23,
        trial_id="TRIAL-23",
        study_id="SCI-EXIT-02 V2.1",
        strategy_id="SCI_EXIT02_V21_ARM_C",
        relative_path="PKG-V15-SCI-EXIT02-V21-STAGE2A-20261206/sci_exit02_v21_stage2a_results.json",
        parser_kind="NO_DAILY_MTM_NO_MOMENTS",
    ),
    TrialArtifactRef(
        trial_number=24,
        trial_id="TRIAL-24",
        study_id="SCI-EXIT-02 V2.1",
        strategy_id="SCI_EXIT02_V21_ARM_D_V21",
        relative_path="PKG-V15-SCI-EXIT02-V21-STAGE2A-20261206/sci_exit02_v21_stage2a_results.json",
        parser_kind="NO_DAILY_MTM_NO_MOMENTS",
    ),
    TrialArtifactRef(
        trial_number=25,
        trial_id="TRIAL-25",
        study_id="N2",
        strategy_id="MULTI_DAY_FUNDING_CARRY_EXHAUSTION_V1",
        relative_path="PKG-V15-N2-STAGE2A-EMPIRICAL-20261207/n2_stage2a_results.json",
        parser_kind="AGGREGATE_ONLY_486D",
    ),
    TrialArtifactRef(
        trial_number=26,
        trial_id="TRIAL-26",
        study_id="SCI-EXIT-04",
        strategy_id="SCI_EXIT04_ARM_E1",
        relative_path="PKG-V15-SCI-EXIT04-HORIZON-ABLATION-20261207/sci_exit04_results.json",
        parser_kind="NO_DAILY_MTM_NO_MOMENTS",
    ),
    TrialArtifactRef(
        trial_number=27,
        trial_id="TRIAL-27",
        study_id="SCI-EXIT-04",
        strategy_id="SCI_EXIT04_ARM_E2",
        relative_path="PKG-V15-SCI-EXIT04-HORIZON-ABLATION-20261207/sci_exit04_results.json",
        parser_kind="NO_DAILY_MTM_NO_MOMENTS",
    ),
    TrialArtifactRef(
        trial_number=28,
        trial_id="TRIAL-28",
        study_id="SCI-EXIT-04",
        strategy_id="SCI_EXIT04_ARM_E3",
        relative_path="PKG-V15-SCI-EXIT04-HORIZON-ABLATION-20261207/sci_exit04_results.json",
        parser_kind="NO_DAILY_MTM_NO_MOMENTS",
    ),
    TrialArtifactRef(
        trial_number=29,
        trial_id="TRIAL-29",
        study_id="N3",
        strategy_id="XS_MOM_VOL_PARITY_120H_V1",
        relative_path="PKG-V15-N3-FIX-AND-STAGE2A-EMPIRICAL-20261207/n3_stage2a_results.json",
        parser_kind="AGGREGATE_ONLY_486D",
    ),
    TrialArtifactRef(
        trial_number=30,
        trial_id="TRIAL-30",
        study_id="FLOW_VOL_TREND_V1_STAGE2A",
        strategy_id="FLOW_VOL_TREND_V1",
        relative_path="PKG-V15-FLOW-STAGE2A-TRIAL30-EMPIRICAL-20261207/daily_marked_sharpe_summary.json",
        parser_kind="NATIVE_V1",
    ),
    TrialArtifactRef(
        trial_number=31,
        trial_id="TRIAL-31",
        study_id="CROWDING_EXHAUSTION_SWING_REV_V1_STAGE2A",
        strategy_id="CROWDING_EXHAUSTION_SWING_REV_V1",
        relative_path="PKG-V15-CROWDING-EXHAUSTION-TRIAL31-EMPIRICAL-20261207/daily_marked_sharpe_summary.json",
        parser_kind="NATIVE_V1",
    ),
)


# ---------------------------------------------------------------------------
# Internal Helpers
# ---------------------------------------------------------------------------


def _sha256_file(path: Path) -> str:
    h = sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _parse_decimal_str(value: object, field_name: str, *, allow_none: bool = False) -> Decimal | None:
    if value is None:
        if allow_none:
            return None
        raise ResearchError(f"{field_name} must be a non-null Decimal string")
    if isinstance(value, float) or type(value) is bool or type(value) is not str:
        raise ResearchError(
            f"{field_name} must be serialized as a Decimal string (got {type(value).__name__})"
        )
    try:
        dec = Decimal(value)
    except InvalidOperation as exc:
        raise ResearchError(f"{field_name} is not a valid Decimal string: {value!r}") from exc
    if not dec.is_finite():
        raise ResearchError(f"{field_name} must be finite, got {value!r}")
    return dec


def _assert_no_binary_floats(obj: object, path: str = "$") -> None:
    if isinstance(obj, float):
        raise ResearchError(f"Binary float forbidden at {path}: {obj!r}")
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            _assert_no_binary_floats(v, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for i, item in enumerate(obj):
            _assert_no_binary_floats(item, f"{path}[{i}]")


def canonical_daily_pairs_sha256(pairs: Sequence[tuple[int, Decimal]]) -> str:
    """Compute FLOW-V2-identical SHA-256 over ascending ``[day_start_ms, net_r_str]`` pairs."""
    ordered = sorted(pairs, key=lambda item: item[0])
    records = [[ts, canonical_decimal_str(val)] for ts, val in ordered]
    encoded = json.dumps(
        records, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    return sha256(encoded).hexdigest()


# ---------------------------------------------------------------------------
# Schema Validator for QUANT_RESEARCH_DAILY_MARKED_SHARPE_SUMMARY_V1
# ---------------------------------------------------------------------------


def validate_daily_marked_sharpe_summary_v1(
    payload: Mapping[str, Any],
    *,
    require_oos_contiguous_546d: bool = False,
) -> dict[str, Any]:
    """Validate a ``QUANT_RESEARCH_DAILY_MARKED_SHARPE_SUMMARY_V1`` payload fail-closed.

    Returns a normalized verification report containing parsed ``Decimal`` Sharpe and
    schema diagnostics, or raises ``ResearchError`` on any schema violation.
    """
    if not isinstance(payload, Mapping):
        raise ResearchError("Summary payload must be a JSON object mapping")
    _assert_no_binary_floats(payload)

    missing = [key for key in _REQUIRED_V1_TOP_FIELDS if key not in payload]
    if missing:
        raise ResearchError(f"Missing required V1 summary fields: {missing}")

    if payload["schema_version"] != DAILY_MARKED_SHARPE_SCHEMA_VERSION:
        raise ResearchError(
            f"Unsupported schema_version: expected {DAILY_MARKED_SHARPE_SCHEMA_VERSION!r}, "
            f"got {payload['schema_version']!r}"
        )
    if payload["return_basis"] != DAILY_RETURN_BASIS:
        raise ResearchError(
            f"Incompatible return_basis: expected {DAILY_RETURN_BASIS!r}, "
            f"got {payload['return_basis']!r}"
        )
    if payload["daily_return_units"] != DAILY_RETURN_UNITS:
        raise ResearchError(
            f"Incompatible daily_return_units: expected {DAILY_RETURN_UNITS!r}, "
            f"got {payload['daily_return_units']!r}"
        )

    for int_field in (
        "window_start_ms",
        "window_end_ms",
        "entry_window_start_ms",
        "entry_window_end_ms",
        "admitted_utc_days",
        "nonzero_mtm_days",
        "compatible_prior_summaries_count",
    ):
        val = payload[int_field]
        if type(val) is not int or val < 0:
            raise ResearchError(f"{int_field} must be a non-negative integer, got {val!r}")

    if payload["admitted_utc_days"] < 2:
        raise ResearchError("admitted_utc_days must be >= 2")
    if payload["nonzero_mtm_days"] > payload["admitted_utc_days"]:
        raise ResearchError("nonzero_mtm_days cannot exceed admitted_utc_days")
    if payload["window_end_ms"] <= payload["window_start_ms"]:
        raise ResearchError("window_end_ms must exceed window_start_ms")

    spec_hash = payload["spec_hash"]
    if type(spec_hash) is not str or _HEX64_RE.fullmatch(spec_hash) is None:
        raise ResearchError(f"spec_hash must be 64 lowercase hex characters, got {spec_hash!r}")

    returns_hash = payload["daily_returns_r_sha256"]
    if type(returns_hash) is not str or _HEX64_RE.fullmatch(returns_hash) is None:
        raise ResearchError(
            f"daily_returns_r_sha256 must be 64 lowercase hex characters, got {returns_hash!r}"
        )

    initial_eq = _parse_decimal_str(payload["initial_equity_r"], "initial_equity_r")
    unit_risk = _parse_decimal_str(payload["unit_risk_r"], "unit_risk_r")
    assert initial_eq is not None and unit_risk is not None
    if initial_eq <= ZERO or unit_risk != D("1"):
        raise ResearchError("initial_equity_r must be > 0 and unit_risk_r must equal '1'")

    n_eff = _parse_decimal_str(payload["bartlett_n_eff_days"], "bartlett_n_eff_days")
    unann_sr = _parse_decimal_str(payload["unannualized_daily_sharpe"], "unannualized_daily_sharpe")
    ann_sr = _parse_decimal_str(
        payload["annualized_mtm_sharpe_sqrt365"], "annualized_mtm_sharpe_sqrt365"
    )
    skew = _parse_decimal_str(payload["skewness"], "skewness")
    kurt = _parse_decimal_str(payload["non_excess_kurtosis"], "non_excess_kurtosis")
    psr = _parse_decimal_str(payload["psr_vs_zero"], "psr_vs_zero", allow_none=True)
    marked_dd = _parse_decimal_str(payload["marked_max_drawdown_r"], "marked_max_drawdown_r")
    realized_dd = _parse_decimal_str(payload["realized_max_drawdown_r"], "realized_max_drawdown_r")
    dsr_val = _parse_decimal_str(payload["dsr_value"], "dsr_value", allow_none=True)
    assert n_eff is not None and unann_sr is not None and ann_sr is not None
    assert skew is not None and kurt is not None
    assert marked_dd is not None and realized_dd is not None

    if n_eff <= ZERO or n_eff > D(payload["admitted_utc_days"]) + D("1e-12"):
        raise ResearchError(f"Invalid bartlett_n_eff_days: {n_eff}")
    if marked_dd < ZERO or realized_dd < ZERO:
        raise ResearchError("Drawdowns must be non-negative")
    if psr is not None and not (ZERO <= psr <= D("1")):
        raise ResearchError(f"psr_vs_zero must lie in [0, 1], got {psr}")
    if dsr_val is not None and not (ZERO <= dsr_val <= D("1")):
        raise ResearchError(f"dsr_value must lie in [0, 1], got {dsr_val}")
    if payload["dsr_status"] not in {DSR_STATUS_UNAVAILABLE, DSR_STATUS_COMPUTED}:
        raise ResearchError(f"Unsupported dsr_status: {payload['dsr_status']!r}")

    if require_oos_contiguous_546d:
        if payload["partition"] != "OOS_CONTIGUOUS":
            raise ResearchError(
                f"Strict native summary requires partition='OOS_CONTIGUOUS', got {payload['partition']!r}"
            )
        if payload["admitted_utc_days"] != 546:
            raise ResearchError(
                f"Strict native summary requires 546 admitted_utc_days, got {payload['admitted_utc_days']}"
            )
        if payload["cost_basis"] != DEFAULT_COST_BASIS:
            raise ResearchError(
                f"Strict native summary requires cost_basis={DEFAULT_COST_BASIS!r}, "
                f"got {payload['cost_basis']!r}"
            )

    return {
        "valid": True,
        "schema_version": payload["schema_version"],
        "trial_number": payload["trial_number"],
        "strategy_id": payload["strategy_id"],
        "partition": payload["partition"],
        "cost_basis": payload["cost_basis"],
        "admitted_utc_days": payload["admitted_utc_days"],
        "unannualized_daily_sharpe": canonical_decimal_str(unann_sr),
        "bartlett_n_eff_days": canonical_decimal_str(n_eff),
        "daily_returns_r_sha256": returns_hash,
    }


# ---------------------------------------------------------------------------
# Trial #20 (H1 S01) Deterministic Sidecar Reconstruction from Sealed JSON
# ---------------------------------------------------------------------------


@exact
def _reconstruct_s01_partition_summary(
    *,
    part_payload: Mapping[str, Any],
    partition_label: str,
    spec_hash: str,
    strategy_id: str,
    study_id: str,
    trial_number: int | None,
    m_global_after: int | None,
    source_rel_path: str,
    source_sha256: str,
) -> dict[str, Any]:
    """Reconstruct exact ``NET_R_CHANGE_FIXED_INITIAL_RISK`` V1 summary from S01 ``daily_series``."""
    daily_series = part_payload.get("daily_series")
    if not isinstance(daily_series, list) or len(daily_series) < 2:
        raise ResearchError(f"S01 {partition_label} lacks valid daily_series")

    ordered = sorted(daily_series, key=lambda row: int(row["day_start_ms"]))
    prev_net_r = ZERO
    delta_pairs: list[tuple[int, Decimal]] = []
    day_indices: list[int] = []
    delta_r_values: list[Decimal] = []
    nonzero_mtm_days = 0
    for row in ordered:
        day_start_ms = int(row["day_start_ms"])
        if day_start_ms % DAY != 0:
            raise ResearchError(f"S01 day_start_ms not UTC-midnight aligned: {day_start_ms}")
        curr_net_r = _parse_decimal_str(row["net_equity_r"], "net_equity_r")
        assert curr_net_r is not None
        delta_r = curr_net_r - prev_net_r
        prev_net_r = curr_net_r
        if delta_r != ZERO:
            nonzero_mtm_days += 1
        delta_pairs.append((day_start_ms, delta_r))
        day_indices.append(day_start_ms // DAY)
        delta_r_values.append(delta_r)

    profile = sharpe_profile(delta_r_values, day_indices=day_indices)
    unann_sr: Decimal | None = profile["sharpe"]
    n_eff: Decimal | None = profile["n_eff_days"]
    skew: Decimal | None = profile["skewness"]
    kurt: Decimal | None = profile["kurtosis"]
    if unann_sr is None or n_eff is None or skew is None or kurt is None:
        raise ResearchError(f"S01 {partition_label} produced undefined Sharpe profile moments")

    ann_sr = unann_sr * D(365).sqrt()
    var_denom = D(1) - skew * unann_sr + ((kurt - D(1)) / D(4)) * (unann_sr**2)
    psr_vs_zero: Decimal | None = None
    if n_eff >= D(3) and var_denom > ZERO:
        z_stat = unann_sr * ((n_eff - D(1)) / var_denom).sqrt()
        psr_vs_zero = D(str(NormalDist().cdf(float(z_stat))))

    init_eq = _parse_decimal_str(part_payload["initial_equity_r"], "initial_equity_r")
    marked_dd = _parse_decimal_str(part_payload["marked_max_drawdown_r"], "marked_max_drawdown_r")
    realized_dd = _parse_decimal_str(
        part_payload["realized_cashflow_max_drawdown_r"], "realized_cashflow_max_drawdown_r"
    )
    assert init_eq is not None and marked_dd is not None and realized_dd is not None

    window_start_ms = int(ordered[0]["day_start_ms"])
    window_end_ms = int(ordered[-1]["cutoff_ms_exclusive"])
    returns_sha = canonical_daily_pairs_sha256(delta_pairs)

    return {
        "schema_version": DAILY_MARKED_SHARPE_SCHEMA_VERSION,
        "trial_number": trial_number,
        "m_global_after": m_global_after,
        "study_id": study_id,
        "strategy_id": strategy_id,
        "spec_hash": spec_hash,
        "partition": partition_label,
        "window_start_ms": window_start_ms,
        "window_end_ms": window_end_ms,
        "entry_window_start_ms": window_start_ms,
        "entry_window_end_ms": window_end_ms,
        "return_basis": DAILY_RETURN_BASIS,
        "initial_equity_r": canonical_decimal_str(init_eq),
        "unit_risk_r": "1",
        "daily_return_units": DAILY_RETURN_UNITS,
        "cost_basis": LEGACY_S01_COST_BASIS,
        "admitted_utc_days": len(ordered),
        "nonzero_mtm_days": nonzero_mtm_days,
        "bartlett_n_eff_days": canonical_decimal_str(n_eff),
        "unannualized_daily_sharpe": canonical_decimal_str(unann_sr),
        "annualized_mtm_sharpe_sqrt365": canonical_decimal_str(ann_sr),
        "skewness": canonical_decimal_str(skew),
        "non_excess_kurtosis": canonical_decimal_str(kurt),
        "psr_vs_zero": canonical_decimal_str(psr_vs_zero),
        "marked_max_drawdown_r": canonical_decimal_str(marked_dd),
        "realized_max_drawdown_r": canonical_decimal_str(realized_dd),
        "compatible_prior_summaries_count": 0,
        "dsr_status": DSR_STATUS_UNAVAILABLE,
        "dsr_value": None,
        "dsr_reason": (
            "Trial #20 preceded standardized daily MTM summaries; reconstructed read-only "
            "from sealed S01_STAGE2A_RESULTS.json net_equity_r daily_series."
        ),
        "daily_returns_r_sha256": returns_sha,
        "legacy_basis_disclosure": {
            "classification": CLASS_RECONSTRUCTED_LEGACY,
            "permanently_closed_status": "PERMANENTLY_CLOSED_L2_FAIL_NEVER_REOPEN",
            "source_artifact": source_rel_path,
            "source_sha256": source_sha256,
            "calendar_difference": (
                "486d 121h-purged 6-fold WF calendar (60 unobserved purge days vs 546d OOS_CONTIGUOUS)"
                if partition_label == LEGACY_S01_PARTITION
                else "356d purged DEV calendar (vs 366d DEV_REFERENCE)"
            ),
            "cost_and_funding_difference": (
                "14 bps RT all-taker (5 bps fee + 2 bps slip/side) with adverse-only funding, "
                "vs 13 bps RT all-taker signed funding in Trials #30/#31."
            ),
            "original_pct_return_sharpe_preserved_for_audit": part_payload.get(
                "marked_daily_sharpe_profile", {}
            ).get("sharpe"),
            "reconstructed_delta_r_formula": "delta_r[i] = net_equity_r[i] - net_equity_r[i-1]",
        },
    }


@exact
def reconstruct_trial20_s01_sidecar(
    s01_results_path: Path | str,
    *,
    source_rel_path: str = "PKG-V15-H1-S01-GATE-R3-STAGE2A-20261205/S01_STAGE2A_RESULTS.json",
) -> dict[str, Any]:
    """Build and validate the Trial #20 (``H1 S01``) V1 sidecar summary read-only."""
    path = Path(s01_results_path).expanduser().resolve()
    if not path.exists() or not path.is_file():
        raise ResearchError(f"S01 results JSON not found: {path}")
    src_sha = _sha256_file(path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    spec_hash = str(raw["run_pins"]["spec"]["spec_sha256"])

    wf_summary = _reconstruct_s01_partition_summary(
        part_payload=raw["walk_forward"]["portfolio_risk"]["primary"],
        partition_label=LEGACY_S01_PARTITION,
        spec_hash=spec_hash,
        strategy_id="SIMPLE_DONCHIAN_ATR_BASELINE_V1",
        study_id="STUDY_2",
        trial_number=20,
        m_global_after=20,
        source_rel_path=source_rel_path,
        source_sha256=src_sha,
    )
    dev_summary = _reconstruct_s01_partition_summary(
        part_payload=raw["dev"]["portfolio_risk"]["primary"],
        partition_label="DEV_PURGED_356D",
        spec_hash=spec_hash,
        strategy_id="SIMPLE_DONCHIAN_ATR_BASELINE_V1",
        study_id="STUDY_2",
        trial_number=None,
        m_global_after=None,
        source_rel_path=source_rel_path,
        source_sha256=src_sha,
    )
    wf_summary["dev_reference"] = {
        **dev_summary,
        "selectable": False,
        "trial_cost": 0,
    }
    validate_daily_marked_sharpe_summary_v1(wf_summary, require_oos_contiguous_546d=False)
    validate_daily_marked_sharpe_summary_v1(dev_summary, require_oos_contiguous_546d=False)
    return wf_summary


# ---------------------------------------------------------------------------
# Trial #32+ DSR Readiness Evaluator (Exact Decimal, Bailey-LdP Formula)
# ---------------------------------------------------------------------------


@exact
def evaluate_dsr_readiness_for_next_trial(
    *,
    prior_native_sharpes: Sequence[Decimal],
    prior_reconstructed_sharpes: Sequence[Decimal] = (),
    next_trial_m_global: int = 32,
) -> dict[str, Any]:
    """Compute DSR computability and benchmark hurdle for Trial ``next_trial_m_global``.

    Uses ``quant_research.metrics.deflated_sharpe_ratio`` directly on an illustrative
    synthetic zero-skew/normal-kurtosis reference profile solely to extract the exact
    ``benchmark_daily_sharpe`` hurdle and cross-trial standard deviation ``sigma_sr``
    without touching any candidate outcome prices.
    """
    if type(next_trial_m_global) is not int or next_trial_m_global < 2:
        raise ResearchError("next_trial_m_global must be an integer >= 2")

    def _pool_stats(values: Sequence[Decimal], pool_name: str) -> dict[str, Any]:
        vals = tuple(values)
        k = len(vals)
        if k < 2:
            return {
                "pool_name": pool_name,
                "observed_trial_sharpes": k,
                "m_global": next_trial_m_global,
                "dsr_computable": False,
                "cross_trial_mean_sr": canonical_decimal_str(vals[0]) if k == 1 else None,
                "cross_trial_sigma_sr": None,
                "benchmark_daily_sharpe_at_m_global": None,
                "benchmark_annualized_sharpe_sqrt365": None,
            }
        mean_v = sum(vals, ZERO) / D(k)
        sigma_v = (sum(((x - mean_v) ** 2 for x in vals), ZERO) / D(k - 1)).sqrt()
        dummy_profile = {
            "sharpe": D("0.05"),
            "n_eff_days": D(546),
            "skewness": ZERO,
            "kurtosis": D(3),
            "observations": 546,
            "raw_calendar_days": 546,
        }
        dsr_out = deflated_sharpe_ratio(dummy_profile, vals, next_trial_m_global)
        bench: Decimal | None = dsr_out["benchmark_daily_sharpe"]
        ann_bench = None if bench is None else bench * D(365).sqrt()
        return {
            "pool_name": pool_name,
            "observed_trial_sharpes": k,
            "m_global": next_trial_m_global,
            "dsr_computable": bench is not None,
            "cross_trial_mean_sr": canonical_decimal_str(mean_v),
            "cross_trial_sigma_sr": canonical_decimal_str(sigma_v),
            "benchmark_daily_sharpe_at_m_global": canonical_decimal_str(bench),
            "benchmark_annualized_sharpe_sqrt365": canonical_decimal_str(ann_bench),
            "small_sample_dispersion_disclosure": (
                f"Dispersion sigma_SR is estimated from k={k} compatible empirical trials "
                f"while the extreme-value multiple-testing multiplier uses full M_global={next_trial_m_global}."
            ),
        }

    native_pool = _pool_stats(prior_native_sharpes, "NATIVE_OOS_CONTIGUOUS_546D_ONLY")
    combined_pool = _pool_stats(
        (*prior_native_sharpes, *prior_reconstructed_sharpes),
        "NATIVE_PLUS_RECONSTRUCTED_LEGACY_SENSITIVITY",
    )
    return {
        "next_trial_m_global": next_trial_m_global,
        "dsr_computable_for_next_trial_native": native_pool["dsr_computable"],
        "dsr_computable_for_next_trial_with_backfill": combined_pool["dsr_computable"],
        "primary_native_pool": native_pool,
        "auxiliary_sensitivity_pool": combined_pool,
    }


# ---------------------------------------------------------------------------
# Full Read-Only Audit & Sidecar Generation Runner
# ---------------------------------------------------------------------------


def _read_ledger_m_global_readonly(ledger_path: Path) -> dict[str, Any]:
    resolved = ledger_path.expanduser().resolve()
    if not resolved.exists() or not resolved.is_file():
        raise ResearchError(f"Canonical ledger not found: {resolved}")
    digest_hex = _sha256_file(resolved)
    conn = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
    try:
        conn.execute("PRAGMA query_only=ON")
        integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
        m_global = int(
            conn.execute(
                "SELECT COUNT(*) FROM global_trials "
                "WHERE counts_toward_dsr = 1 AND state IN ('ACCESS_GRANTED', 'COMPLETED')"
            ).fetchone()[0]
        )
        total_rows = int(conn.execute("SELECT COUNT(*) FROM global_trials").fetchone()[0])
        baseline_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM global_trials "
                "WHERE counts_toward_dsr = 1 AND is_historical_baseline = 1"
            ).fetchone()[0]
        )
    finally:
        conn.close()
    if integrity != "ok":
        raise ResearchError(f"Ledger failed PRAGMA integrity_check: {integrity}")
    return {
        "path": str(resolved),
        "sha256": digest_hex,
        "m_global": m_global,
        "total_rows": total_rows,
        "historical_baseline_dsr_trials": baseline_count,
        "integrity_check": integrity,
    }


def _parse_sha256sums_file(path: Path) -> dict[str, str]:
    """Parse a standard ``sha256sum`` manifest into ``{filename: hex_digest}`` fail-closed."""
    if not path.exists() or not path.is_file():
        raise ResearchError(f"Missing SHA256SUMS seal manifest: {path}")
    entries: dict[str, str] = {}
    for line_no, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            raise ResearchError(f"Malformed SHA256SUMS line {line_no} in {path}: {raw_line!r}")
        digest_hex, fname = parts[0].strip(), parts[1].strip().lstrip("*")
        if _HEX64_RE.fullmatch(digest_hex) is None:
            raise ResearchError(
                f"Invalid SHA-256 digest on line {line_no} of {path}: {digest_hex!r}"
            )
        entries[fname] = digest_hex
    return entries


def _read_ledger_trial_row_readonly(
    ledger_path: Path, trial_id: str
) -> dict[str, Any]:
    """Read one ``global_trials`` row strictly read-only and verify DSR-counted status."""
    conn = sqlite3.connect(f"{ledger_path.as_uri()}?mode=ro", uri=True)
    try:
        conn.execute("PRAGMA query_only=ON")
        row = conn.execute(
            "SELECT trial_id, study_id, arm_id, spec_sha256, state, counts_toward_dsr "
            "FROM global_trials WHERE trial_id = ?",
            (trial_id,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise ResearchError(f"Expected trial_id={trial_id!r} not found in canonical ledger")
    return {
        "trial_id": str(row[0]),
        "study_id": str(row[1]),
        "arm_id": str(row[2]),
        "spec_sha256": str(row[3]),
        "state": str(row[4]),
        "counts_toward_dsr": int(row[5]),
    }


@exact
def verify_and_load_bound_native_sharpe_pool(
    *,
    evidence_root: Path | str = DEFAULT_EVIDENCE_ROOT,
    ledger_path: Path | str = DEFAULT_CANONICAL_LEDGER_PATH,
    bindings: Sequence[NativeSummarySealBinding] = CANONICAL_NATIVE_SEAL_BINDINGS,
    expected_ledger_sha256: str = CANONICAL_LEDGER_EXPECTED_SHA256,
) -> PrimaryNativeDsrPool:
    """Fail-closed verify SHA256SUMS seals, trial_id, and ledger SHA-256 for native summaries.

    Guarantees ``S2-F03`` cryptographic artifact binding:
    - Ledger SQLite SHA-256 MUST equal ``expected_ledger_sha256``.
    - Every bound native summary MUST match its evidence directory's ``SHA256SUMS`` seal digest,
      its manifest entry digest, its on-disk SHA-256, its expected ``trial_id`` & ``strategy_id``,
      and its ledger ``spec_sha256`` / ``counts_toward_dsr == 1`` / completed status.
    - Returns a strictly typed ``PrimaryNativeDsrPool`` that physically cannot admit legacy
      or reconstructed sensitivity summaries.
    """
    ev_root = Path(evidence_root).expanduser().resolve()
    resolved_ledger = Path(ledger_path).expanduser().resolve()
    ledger_info = _read_ledger_m_global_readonly(resolved_ledger)
    if ledger_info["sha256"] != expected_ledger_sha256:
        raise ResearchError(
            f"Canonical ledger SHA-256 mismatch: expected {expected_ledger_sha256}, "
            f"got {ledger_info['sha256']}"
        )

    verified_entries: list[BoundNativeSharpeEntry] = []
    for binding in bindings:
        if binding.expected_ledger_sha256 != expected_ledger_sha256:
            raise ResearchError(
                f"Binding for {binding.trial_id} expects ledger SHA-256 "
                f"{binding.expected_ledger_sha256} != {expected_ledger_sha256}"
            )
        # 1. Verify evidence SHA256SUMS manifest digest
        ev_dir = ev_root / binding.evidence_dir_rel
        sums_path = ev_dir / "SHA256SUMS"
        if not sums_path.exists() or not sums_path.is_file():
            raise ResearchError(f"Missing SHA256SUMS seal file for {binding.trial_id}: {sums_path}")
        actual_sums_sha = _sha256_file(sums_path)
        if actual_sums_sha != binding.expected_sha256sums_file_sha256:
            raise ResearchError(
                f"SHA256SUMS seal digest mismatch for {binding.trial_id}: "
                f"expected {binding.expected_sha256sums_file_sha256}, got {actual_sums_sha}"
            )
        manifest_entries = _parse_sha256sums_file(sums_path)
        sealed_summary_sha = manifest_entries.get(binding.summary_filename)
        if sealed_summary_sha is None:
            raise ResearchError(
                f"{binding.summary_filename!r} not listed in SHA256SUMS for {binding.trial_id}"
            )
        if sealed_summary_sha != binding.expected_summary_sha256:
            raise ResearchError(
                f"Sealed summary SHA-256 mismatch inside SHA256SUMS for {binding.trial_id}: "
                f"expected {binding.expected_summary_sha256}, got {sealed_summary_sha}"
            )

        # 2. Verify on-disk summary file SHA-256 matches sealed digest
        summary_path = ev_dir / binding.summary_filename
        if not summary_path.exists() or not summary_path.is_file():
            raise ResearchError(f"Missing native summary file for {binding.trial_id}: {summary_path}")
        actual_summary_sha = _sha256_file(summary_path)
        if actual_summary_sha != binding.expected_summary_sha256:
            raise ResearchError(
                f"On-disk summary SHA-256 mismatch for {binding.trial_id}: "
                f"expected {binding.expected_summary_sha256}, got {actual_summary_sha}"
            )

        # 3. Validate V1 strict 546d schema + expected trial_number & strategy_id
        payload = json.loads(summary_path.read_text(encoding="utf-8"))
        val = validate_daily_marked_sharpe_summary_v1(
            payload, require_oos_contiguous_546d=True
        )
        if payload["trial_number"] != binding.trial_number:
            raise ResearchError(
                f"Summary trial_number mismatch for {binding.trial_id}: "
                f"expected {binding.trial_number}, got {payload['trial_number']!r}"
            )
        if payload["strategy_id"] != binding.expected_strategy_id:
            raise ResearchError(
                f"Summary strategy_id mismatch for {binding.trial_id}: "
                f"expected {binding.expected_strategy_id!r}, got {payload['strategy_id']!r}"
            )

        # 4. Cross-verify against canonical Trial Ledger V2 row (trial_id, state, spec_sha256)
        ledger_row = _read_ledger_trial_row_readonly(resolved_ledger, binding.trial_id)
        if ledger_row["counts_toward_dsr"] != 1 or ledger_row["state"] not in {
            "ACCESS_GRANTED",
            "COMPLETED",
        }:
            raise ResearchError(
                f"Ledger row for {binding.trial_id} is not an active DSR-counted trial: {ledger_row}"
            )
        if ledger_row["spec_sha256"] != payload["spec_hash"]:
            raise ResearchError(
                f"Ledger spec_sha256 mismatch for {binding.trial_id}: "
                f"ledger={ledger_row['spec_sha256']}, summary={payload['spec_hash']}"
            )

        verified_entries.append(
            _mint_verified_bound_entry(
                trial_number=binding.trial_number,
                trial_id=binding.trial_id,
                strategy_id=binding.expected_strategy_id,
                spec_hash=str(payload["spec_hash"]),
                partition=str(payload["partition"]),
                cost_basis=str(payload["cost_basis"]),
                admitted_utc_days=int(payload["admitted_utc_days"]),
                unannualized_daily_sharpe=D(val["unannualized_daily_sharpe"]),
                daily_returns_r_sha256=str(val["daily_returns_r_sha256"]),
                evidence_dir_rel=binding.evidence_dir_rel,
                sha256sums_file_sha256=actual_sums_sha,
                summary_file_sha256=actual_summary_sha,
                ledger_sha256=ledger_info["sha256"],
            )
        )

    return PrimaryNativeDsrPool(
        entries=tuple(verified_entries),
        ledger_sha256=ledger_info["sha256"],
    )


@exact
def load_verified_trial32_dsr_pools(
    *,
    evidence_root: Path | str = DEFAULT_EVIDENCE_ROOT,
    ledger_path: Path | str = DEFAULT_CANONICAL_LEDGER_PATH,
    expected_ledger_sha256: str = CANONICAL_LEDGER_EXPECTED_SHA256,
) -> tuple[PrimaryNativeDsrPool, AuxiliarySensitivityDsrPool]:
    """Load seal-verified ``PrimaryNativeDsrPool`` (k=2) and separate ``AuxiliarySensitivityDsrPool`` (k=3)."""
    ev_root = Path(evidence_root).expanduser().resolve()
    primary = verify_and_load_bound_native_sharpe_pool(
        evidence_root=ev_root,
        ledger_path=ledger_path,
        expected_ledger_sha256=expected_ledger_sha256,
    )
    s01_ref = TRIALS_20_TO_31_REGISTRY[0]
    s01_path = ev_root / s01_ref.relative_path
    s01_sha = _sha256_file(s01_path)
    sidecar = reconstruct_trial20_s01_sidecar(s01_path, source_rel_path=s01_ref.relative_path)
    rec20 = ReconstructedLegacySharpeEntry(
        trial_number=s01_ref.trial_number,
        trial_id=s01_ref.trial_id,
        strategy_id=s01_ref.strategy_id,
        partition=str(sidecar["partition"]),
        cost_basis=str(sidecar["cost_basis"]),
        unannualized_daily_sharpe=D(sidecar["unannualized_daily_sharpe"]),
        source_sha256=s01_sha,
    )
    sensitivity = AuxiliarySensitivityDsrPool(
        primary_native_pool=primary,
        reconstructed_entries=(rec20,),
    )
    return primary, sensitivity


@exact
def run_dsr_compatibility_audit_and_backfill(
    *,
    evidence_root: Path | str = DEFAULT_EVIDENCE_ROOT,
    ledger_path: Path | str = DEFAULT_CANONICAL_LEDGER_PATH,
    output_dir: Path | str | None = None,
    enforce_seal_bindings: bool = True,
) -> dict[str, Any]:
    """Audit Trials #1..#31 read-only, verify native seal bindings, and optionally write outputs.

    Strictly read-only on ``evidence_root`` and ``ledger_path``; writes ONLY inside
    ``output_dir`` when provided (with ``0700`` dirs and ``0600`` files).
    """
    ev_root = Path(evidence_root).expanduser().resolve()
    ledger_info = _read_ledger_m_global_readonly(Path(ledger_path))

    bound_native_by_trial: dict[int, BoundNativeSharpeEntry] = {}
    primary_pool: PrimaryNativeDsrPool | None = None
    if enforce_seal_bindings:
        primary_pool = verify_and_load_bound_native_sharpe_pool(
            evidence_root=ev_root,
            ledger_path=ledger_path,
        )
        bound_native_by_trial = {e.trial_number: e for e in primary_pool.entries}

    trial_records: list[dict[str, Any]] = []
    sidecars_to_write: dict[str, dict[str, Any]] = {}
    native_sharpes: list[Decimal] = []
    reconstructed_entries: list[ReconstructedLegacySharpeEntry] = []

    # Group Trials #1..#19 (historical baseline Track A/B/C) explicitly
    historical_baseline_summary = {
        "trial_numbers": "1..19",
        "count_toward_dsr": ledger_info["historical_baseline_dsr_trials"],
        "classification": CLASS_NON_COMPATIBLE_LEGACY,
        "incompatibility_reason_code": "REALIZED_CASHFLOW_BASIS_NOT_MTM_5M_CLOSE",
        "detail": (
            "Historical baseline trials #1..#19 (Track A/B/C, T00..TC-10) recorded realized "
            "cashflow daily_equal_r profiles without 5m-close mark-to-market daily equity series."
        ),
    }

    for ref in TRIALS_20_TO_31_REGISTRY:
        src_path = ev_root / ref.relative_path
        if not src_path.exists() or not src_path.is_file():
            raise ResearchError(f"Expected sealed trial artifact missing: {src_path}")
        src_sha = _sha256_file(src_path)

        if ref.parser_kind == "NATIVE_V1":
            payload = json.loads(src_path.read_text(encoding="utf-8"))
            val = validate_daily_marked_sharpe_summary_v1(
                payload, require_oos_contiguous_546d=True
            )
            bound_entry = bound_native_by_trial.get(ref.trial_number)
            if enforce_seal_bindings and bound_entry is None:
                raise ResearchError(
                    f"Missing cryptographic seal binding for native trial #{ref.trial_number}"
                )
            sr_dec = (
                bound_entry.unannualized_daily_sharpe
                if bound_entry is not None
                else D(val["unannualized_daily_sharpe"])
            )
            native_sharpes.append(sr_dec)
            trial_records.append(
                {
                    "trial_number": ref.trial_number,
                    "trial_id": ref.trial_id,
                    "study_id": ref.study_id,
                    "strategy_id": ref.strategy_id,
                    "classification": CLASS_NATIVE_COMPATIBLE,
                    "compatible_for_native_dsr": True,
                    "compatible_for_sensitivity_dsr": True,
                    "source_artifact": ref.relative_path,
                    "source_sha256": src_sha,
                    "seal_binding_verified": bound_entry is not None,
                    "seal_binding_provenance": (
                        bound_entry.to_provenance_dict() if bound_entry is not None else None
                    ),
                    "schema_validation": val,
                    "sidecar_emitted": None,
                    "incompatibility_reason_code": None,
                }
            )
        elif ref.parser_kind == "S01_DAILY_SERIES_RECONSTRUCT":
            sidecar = reconstruct_trial20_s01_sidecar(
                src_path, source_rel_path=ref.relative_path
            )
            val = validate_daily_marked_sharpe_summary_v1(
                sidecar, require_oos_contiguous_546d=False
            )
            sr_dec = D(val["unannualized_daily_sharpe"])
            reconstructed_entries.append(
                ReconstructedLegacySharpeEntry(
                    trial_number=ref.trial_number,
                    trial_id=ref.trial_id,
                    strategy_id=ref.strategy_id,
                    partition=str(sidecar["partition"]),
                    cost_basis=str(sidecar["cost_basis"]),
                    unannualized_daily_sharpe=sr_dec,
                    source_sha256=src_sha,
                )
            )
            sidecar_name = "trial20_h1_s01_daily_marked_sharpe_summary.json"
            sidecars_to_write[sidecar_name] = sidecar
            trial_records.append(
                {
                    "trial_number": ref.trial_number,
                    "trial_id": ref.trial_id,
                    "study_id": ref.study_id,
                    "strategy_id": ref.strategy_id,
                    "classification": CLASS_RECONSTRUCTED_LEGACY,
                    "compatible_for_native_dsr": False,
                    "compatible_for_sensitivity_dsr": True,
                    "source_artifact": ref.relative_path,
                    "source_sha256": src_sha,
                    "schema_validation": val,
                    "sidecar_emitted": f"dsr_backfill_summaries/{sidecar_name}",
                    "basis_disclosure": sidecar["legacy_basis_disclosure"],
                    "incompatibility_reason_code": "CALENDAR_486D_AND_14BPS_ADVERSE_FUNDING_BASIS_DIFF",
                }
            )
        elif ref.parser_kind == "AGGREGATE_ONLY_486D":
            raw_text = src_path.read_text(encoding="utf-8")
            has_raw_daily = "daily_series" in raw_text or "daily_returns_r_sha256" in raw_text
            if has_raw_daily:
                raise ResearchError(
                    f"Unexpected raw daily series found in {ref.relative_path}; audit classification must be updated"
                )
            trial_records.append(
                {
                    "trial_number": ref.trial_number,
                    "trial_id": ref.trial_id,
                    "study_id": ref.study_id,
                    "strategy_id": ref.strategy_id,
                    "classification": CLASS_NON_COMPATIBLE_LEGACY,
                    "compatible_for_native_dsr": False,
                    "compatible_for_sensitivity_dsr": False,
                    "source_artifact": ref.relative_path,
                    "source_sha256": src_sha,
                    "schema_validation": None,
                    "sidecar_emitted": None,
                    "incompatibility_reason_code": "MISSING_RAW_DAILY_MTM_RETURN_SERIES_AND_486D_PURGED_WF_CALENDAR",
                    "detail": (
                        "Sealed JSON preserves aggregate daily_sharpe_profile moments on a 486d "
                        "purged WF calendar, but omits raw per-day MTM return arrays required to "
                        "verify NET_R_CHANGE_FIXED_INITIAL_RISK parity and daily_returns_r_sha256 "
                        "without prohibited empirical replay."
                    ),
                }
            )
        elif ref.parser_kind == "NO_DAILY_MTM_NO_MOMENTS":
            raw_text = src_path.read_text(encoding="utf-8")
            has_moments = "daily_sharpe_profile" in raw_text or "unannualized_daily_sharpe" in raw_text
            if has_moments:
                raise ResearchError(
                    f"Unexpected daily Sharpe profile found in {ref.relative_path}; audit classification must be updated"
                )
            trial_records.append(
                {
                    "trial_number": ref.trial_number,
                    "trial_id": ref.trial_id,
                    "study_id": ref.study_id,
                    "strategy_id": ref.strategy_id,
                    "classification": CLASS_NON_COMPATIBLE_LEGACY,
                    "compatible_for_native_dsr": False,
                    "compatible_for_sensitivity_dsr": False,
                    "source_artifact": ref.relative_path,
                    "source_sha256": src_sha,
                    "schema_validation": None,
                    "sidecar_emitted": None,
                    "incompatibility_reason_code": "MISSING_RAW_DAILY_MTM_SERIES_AND_DAILY_SHARPE_PROFILE_MOMENTS",
                    "detail": (
                        "Sealed JSON omits both raw per-day MTM return arrays and daily Sharpe "
                        "higher moments (skewness, kurtosis, Bartlett n_eff_days)."
                    ),
                }
            )
        else:
            raise ResearchError(f"Unknown parser_kind: {ref.parser_kind!r}")

    reconstructed_sharpes = tuple(r.unannualized_daily_sharpe for r in reconstructed_entries)
    sensitivity_pool: AuxiliarySensitivityDsrPool | None = (
        AuxiliarySensitivityDsrPool(
            primary_native_pool=primary_pool,
            reconstructed_entries=tuple(reconstructed_entries),
        )
        if primary_pool is not None
        else None
    )

    dsr_readiness = evaluate_dsr_readiness_for_next_trial(
        prior_native_sharpes=primary_pool.sharpes if primary_pool is not None else native_sharpes,
        prior_reconstructed_sharpes=reconstructed_sharpes,
        next_trial_m_global=ledger_info["m_global"] + 1,
    )

    counts = {
        "m_global_verified": ledger_info["m_global"],
        "historical_baseline_non_compatible_count": ledger_info["historical_baseline_dsr_trials"],
        "audited_trials_20_to_31_count": len(trial_records),
        "native_compatible_v1_count": sum(
            1 for r in trial_records if r["classification"] == CLASS_NATIVE_COMPATIBLE
        ),
        "reconstructed_legacy_with_disclosure_count": sum(
            1 for r in trial_records if r["classification"] == CLASS_RECONSTRUCTED_LEGACY
        ),
        "non_compatible_legacy_20_to_31_count": sum(
            1 for r in trial_records if r["classification"] == CLASS_NON_COMPATIBLE_LEGACY
        ),
        "total_non_compatible_1_to_31_count": (
            ledger_info["historical_baseline_dsr_trials"]
            + sum(1 for r in trial_records if r["classification"] == CLASS_NON_COMPATIBLE_LEGACY)
        ),
    }

    audit_payload: dict[str, Any] = {
        "schema_version": DSR_AUDIT_SCHEMA_VERSION,
        "governance": {
            "trials_spent": 0,
            "m_global_before": ledger_info["m_global"],
            "m_global_after": ledger_info["m_global"],
            "outcome_prices_read": 0,
            "holdout_reads": 0,
            "historical_evidence_mutated": False,
            "seal_bindings_enforced": enforce_seal_bindings,
            "strict_pool_separation_enforced": True,
        },
        "canonical_ledger": ledger_info,
        "bound_native_artifacts": (
            [e.to_provenance_dict() for e in primary_pool.entries]
            if primary_pool is not None
            else []
        ),
        "pool_separation": {
            "primary_pool_kind": PRIMARY_NATIVE_POOL_KIND,
            "primary_trial_ids": list(primary_pool.trial_ids) if primary_pool is not None else [],
            "sensitivity_pool_kind": AUXILIARY_SENSITIVITY_POOL_KIND,
            "sensitivity_reconstructed_trial_ids": (
                [r.trial_id for r in sensitivity_pool.reconstructed_entries]
                if sensitivity_pool is not None
                else [r.trial_id for r in reconstructed_entries]
            ),
        },
        "summary_counts": counts,
        "dsr_readiness": dsr_readiness,
        "historical_baseline_trials_1_to_19": historical_baseline_summary,
        "audited_trials_20_to_31": trial_records,
        "sidecars_emitted": {},
    }

    if output_dir is not None:
        out_root = Path(output_dir).expanduser().resolve()
        out_root.mkdir(parents=True, exist_ok=True)
        os.chmod(out_root, 0o700)
        sidecar_dir = out_root / "dsr_backfill_summaries"
        sidecar_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(sidecar_dir, 0o700)

        emitted_meta: dict[str, str] = {}
        for filename, sc_payload in sorted(sidecars_to_write.items()):
            sc_path = sidecar_dir / filename
            sc_text = (
                json.dumps(sc_payload, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False)
                + "\n"
            )
            sc_path.write_text(sc_text, encoding="utf-8")
            os.chmod(sc_path, 0o600)
            emitted_meta[f"dsr_backfill_summaries/{filename}"] = _sha256_file(sc_path)
        audit_payload["sidecars_emitted"] = emitted_meta

        audit_path = out_root / "DSR_COMPATIBILITY_AUDIT.json"
        audit_text = (
            json.dumps(audit_payload, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False)
            + "\n"
        )
        audit_path.write_text(audit_text, encoding="utf-8")
        os.chmod(audit_path, 0o600)

    return audit_payload


__all__ = [
    "AUXILIARY_SENSITIVITY_POOL_KIND",
    "CANONICAL_LEDGER_EXPECTED_SHA256",
    "CANONICAL_NATIVE_SEAL_BINDINGS",
    "CLASS_NATIVE_COMPATIBLE",
    "CLASS_NON_COMPATIBLE_LEGACY",
    "CLASS_RECONSTRUCTED_LEGACY",
    "DEFAULT_CANONICAL_LEDGER_PATH",
    "DEFAULT_EVIDENCE_ROOT",
    "DSR_AUDIT_SCHEMA_VERSION",
    "LEGACY_S01_COST_BASIS",
    "LEGACY_S01_PARTITION",
    "PRIMARY_NATIVE_POOL_KIND",
    "TRIALS_20_TO_31_REGISTRY",
    "AuxiliarySensitivityDsrPool",
    "BoundNativeSharpeEntry",
    "NativeSummarySealBinding",
    "PrimaryNativeDsrPool",
    "ReconstructedLegacySharpeEntry",
    "TrialArtifactRef",
    "canonical_daily_pairs_sha256",
    "evaluate_dsr_readiness_for_next_trial",
    "load_verified_trial32_dsr_pools",
    "reconstruct_trial20_s01_sidecar",
    "run_dsr_compatibility_audit_and_backfill",
    "validate_daily_marked_sharpe_summary_v1",
    "verify_and_load_bound_native_sharpe_pool",
]
