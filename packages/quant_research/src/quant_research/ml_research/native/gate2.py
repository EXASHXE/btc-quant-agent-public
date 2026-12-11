"""Authoritative Gate 2 validator and Forecast Validity scoring with F01/F02 closure.

Closes independent Sol QA findings F01 and F02 on R1.2.1:
- F01: ExpectedEventManifest is deeply structurally immutable (MappingProxyType, tuples,
  frozensets), self-validates its complete expected event universe against fold intervals
  and protocol invariants on construction and before computation, and rejects mutated,
  partial, forged, or mismatched manifests. The authoritative canonical entry point binds
  independently constructed manifests to frozen source pins and rejects custom manifests.
- F02: tail_fraction is strictly fixed at 0.20 per R1.2/R1.2.1; any attempt to pass a
  non-0.20 tail_fraction (e.g. 0.30, 0.19) fails closed with Gate2IntegrityError
  (disposition = "INCONCLUSIVE"). Synthetic fixture helpers are explicitly separated
  from the authoritative runner and marked non-authoritative.

Preserves all R1.2 statistical definitions verbatim: fold-local ranking by OOF mu_hat_i,
outcome-blind 24h cross-fold uniqueness weights u_i, proportional tie-group boundary
allocation, unwinsorized continuous target y_i, uniqueness-mass-weighted 5-fold S_Gate2,
strict S_Gate2 > 0.0 condition, and Pinball Skill Score (Brier strictly prohibited).
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .protocol import (
    BAR_4H_MS,
    CANONICAL_EXPECTED_FOLD_COUNTS,
    CANONICAL_EXPECTED_TOTAL,
    CANONICAL_FOLD_SPECS_BY_NAME,
    CANONICAL_HOLDOUT_CUTOFF_MS,
    CANONICAL_TAIL_FRACTION,
    CORE_SYMBOLS,
    EXPECTED_FOLDS,
    FROZEN_SOURCE_PINS,
    HORIZON_MS,
    QUANTILE_LEVELS,
    R1_1_JSON_PATH,
    sha256_file,
)


class Gate2IntegrityError(ValueError):
    """Typed fail-closed integrity violation mapping strictly to INCONCLUSIVE."""

    disposition: str = "INCONCLUSIVE"

    def __init__(
        self,
        message: str,
        *,
        missing_ids: Sequence[str] = (),
        unexpected_ids: Sequence[str] = (),
        error_code: str = "GATE2_INTEGRITY_ERROR",
    ) -> None:
        super().__init__(message)
        self.missing_ids = tuple(missing_ids)
        self.unexpected_ids = tuple(unexpected_ids)
        self.error_code = error_code


def _is_strict_int(val: object) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_strict_finite_number(val: object) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def _validate_tail_fraction(tail_fraction: object) -> float:
    """F02: Enforce exact fixed 0.20 quintile tail fraction; fail closed on any override."""
    if not _is_strict_finite_number(tail_fraction) or float(tail_fraction) != CANONICAL_TAIL_FRACTION:
        raise Gate2IntegrityError(
            f"Gate 2 tail_fraction is fixed at {CANONICAL_TAIL_FRACTION:.2f} per R1.2/R1.2.1; "
            f"received {tail_fraction!r}",
            error_code="INVALID_TAIL_FRACTION",
        )
    return CANONICAL_TAIL_FRACTION


@dataclass(frozen=True, slots=True)
class FoldSpec:
    """Immutable fold validation interval specification."""

    fold: str
    val_start_ms: int
    val_end_exclusive_ms: int
    val_evaluable_end_exclusive_ms: int
    expected_bars_per_symbol: int

    def __post_init__(self) -> None:
        if not isinstance(self.fold, str) or self.fold not in EXPECTED_FOLDS:
            raise Gate2IntegrityError(
                f"FoldSpec fold must be one of {EXPECTED_FOLDS}, got {self.fold!r}",
                error_code="INVALID_FOLD_SPEC",
            )
        for attr in (
            "val_start_ms",
            "val_end_exclusive_ms",
            "val_evaluable_end_exclusive_ms",
            "expected_bars_per_symbol",
        ):
            val = getattr(self, attr)
            if not _is_strict_int(val):
                raise Gate2IntegrityError(
                    f"FoldSpec {self.fold}.{attr} must be non-bool int, got {val!r}",
                    error_code="INVALID_FOLD_SPEC",
                )
        if self.val_start_ms < 0 or self.val_start_ms % BAR_4H_MS != 0:
            raise Gate2IntegrityError(
                f"FoldSpec {self.fold}.val_start_ms off-grid: {self.val_start_ms}",
                error_code="OFF_GRID_MANIFEST",
            )
        if self.val_end_exclusive_ms % BAR_4H_MS != 0:
            raise Gate2IntegrityError(
                f"FoldSpec {self.fold}.val_end_exclusive_ms off-grid: {self.val_end_exclusive_ms}",
                error_code="OFF_GRID_MANIFEST",
            )
        if self.val_evaluable_end_exclusive_ms % BAR_4H_MS != 0:
            raise Gate2IntegrityError(
                f"FoldSpec {self.fold}.val_evaluable_end_exclusive_ms off-grid: "
                f"{self.val_evaluable_end_exclusive_ms}",
                error_code="OFF_GRID_MANIFEST",
            )
        if not (self.val_start_ms < self.val_evaluable_end_exclusive_ms <= self.val_end_exclusive_ms):
            raise Gate2IntegrityError(
                f"FoldSpec {self.fold} invalid half-open interval ordering",
                error_code="INVALID_FOLD_INTERVAL",
            )
        derived_bars = (self.val_evaluable_end_exclusive_ms - self.val_start_ms) // BAR_4H_MS
        if derived_bars != self.expected_bars_per_symbol:
            raise Gate2IntegrityError(
                f"FoldSpec {self.fold} bar count mismatch: interval yields {derived_bars}, "
                f"declared expected_bars_per_symbol={self.expected_bars_per_symbol}",
                error_code="MANIFEST_BAR_COUNT_MISMATCH",
            )


def _derive_universe_and_digest(
    fold_specs_seq: Sequence[FoldSpec],
    *,
    core_symbols: tuple[str, ...],
    bar_width_ms: int,
    horizon_ms: int,
    holdout_cutoff_ms: int | None,
) -> tuple[
    Mapping[str, FoldSpec],
    Mapping[str, frozenset[str]],
    Mapping[str, str],
    frozenset[str],
    str,
]:
    """Independently derive complete expected event universe and cryptographic digest."""
    if core_symbols != CORE_SYMBOLS:
        raise Gate2IntegrityError(
            f"Manifest core_symbols must equal {CORE_SYMBOLS}, got {core_symbols!r}",
            error_code="INVALID_CORE_SYMBOLS",
        )
    if not _is_strict_int(bar_width_ms) or bar_width_ms != BAR_4H_MS:
        raise Gate2IntegrityError(
            f"Manifest bar_width_ms must be exact 4h ({BAR_4H_MS}), got {bar_width_ms!r}",
            error_code="INVALID_BAR_WIDTH",
        )
    if not _is_strict_int(horizon_ms) or horizon_ms != HORIZON_MS:
        raise Gate2IntegrityError(
            f"Manifest horizon_ms must be exact 24h ({HORIZON_MS}), got {horizon_ms!r}",
            error_code="INVALID_HORIZON",
        )
    if holdout_cutoff_ms is not None and (
        not _is_strict_int(holdout_cutoff_ms) or holdout_cutoff_ms % bar_width_ms != 0
    ):
        raise Gate2IntegrityError(
            f"Invalid holdout_cutoff_ms: {holdout_cutoff_ms!r}",
            error_code="INVALID_HOLDOUT_CUTOFF",
        )

    fold_names = tuple(spec.fold for spec in fold_specs_seq)
    if fold_names != EXPECTED_FOLDS:
        raise Gate2IntegrityError(
            f"Manifest folds must equal {EXPECTED_FOLDS}, got {fold_names!r}",
            error_code="INVALID_FOLD_SEQUENCE",
        )

    fold_specs_dict: dict[str, FoldSpec] = {}
    ids_by_fold_dict: dict[str, frozenset[str]] = {}
    fold_by_id_dict: dict[str, str] = {}

    prev_spec: FoldSpec | None = None
    digest_hasher = hashlib.sha256()
    digest_hasher.update(
        f"syms={','.join(core_symbols)}|bar={bar_width_ms}|h={horizon_ms}|cut={holdout_cutoff_ms}\n".encode()
    )

    for spec in fold_specs_seq:
        if not isinstance(spec, FoldSpec):
            raise Gate2IntegrityError(
                f"Manifest fold spec must be FoldSpec, got {type(spec).__name__}",
                error_code="INVALID_FOLD_SPEC_TYPE",
            )
        if prev_spec is not None:
            if prev_spec.val_end_exclusive_ms != spec.val_start_ms:
                raise Gate2IntegrityError(
                    f"Manifest fold seam not contiguous between {prev_spec.fold} and {spec.fold}: "
                    f"{prev_spec.val_end_exclusive_ms} != {spec.val_start_ms}",
                    error_code="NON_CONTIGUOUS_FOLD_SEAM",
                )
            if prev_spec.val_evaluable_end_exclusive_ms > spec.val_start_ms:
                raise Gate2IntegrityError(
                    f"Manifest evaluable intervals overlap before {spec.fold}",
                    error_code="OVERLAPPING_FOLD_INTERVAL",
                )
        if (
            holdout_cutoff_ms is not None
            and spec.val_evaluable_end_exclusive_ms > holdout_cutoff_ms - horizon_ms
        ):
            raise Gate2IntegrityError(
                f"Manifest {spec.fold} val_evaluable_end_exclusive_ms "
                f"({spec.val_evaluable_end_exclusive_ms}) violates pre-holdout horizon cutoff "
                f"({holdout_cutoff_ms - horizon_ms})",
                error_code="HOLDOUT_CUTOFF_VIOLATION",
            )
        if spec.expected_bars_per_symbol * len(core_symbols) < 5:
            raise Gate2IntegrityError(
                f"Manifest {spec.fold} has < 5 expected events",
                error_code="INSUFFICIENT_FOLD_EVENTS",
            )

        digest_hasher.update(
            f"{spec.fold}:{spec.val_start_ms}:{spec.val_end_exclusive_ms}:"
            f"{spec.val_evaluable_end_exclusive_ms}:{spec.expected_bars_per_symbol}\n".encode()
        )
        fold_ids: set[str] = set()
        for t_ms in range(spec.val_start_ms, spec.val_evaluable_end_exclusive_ms, bar_width_ms):
            for sym in core_symbols:
                eid = f"{sym}|{t_ms}"
                if eid in fold_by_id_dict:
                    raise Gate2IntegrityError(
                        f"Manifest cross-fold duplicate event_id: {eid}",
                        error_code="MANIFEST_DUPLICATE_EVENT",
                    )
                fold_ids.add(eid)
                fold_by_id_dict[eid] = spec.fold

        fold_specs_dict[spec.fold] = spec
        ids_by_fold_dict[spec.fold] = frozenset(fold_ids)
        prev_spec = spec

    all_ids = frozenset(fold_by_id_dict.keys())
    digest_hasher.update(f"total={len(all_ids)}\n".encode())
    return (
        MappingProxyType(fold_specs_dict),
        MappingProxyType(ids_by_fold_dict),
        MappingProxyType(fold_by_id_dict),
        all_ids,
        digest_hasher.hexdigest(),
    )


def _canonical_protocol_fold_specs() -> tuple[FoldSpec, ...]:
    return tuple(
        FoldSpec(
            fold=s.fold,
            val_start_ms=s.val_start_ms,
            val_end_exclusive_ms=s.val_end_exclusive_ms,
            val_evaluable_end_exclusive_ms=s.val_evaluable_end_exclusive_ms,
            expected_bars_per_symbol=s.expected_bars_per_symbol,
        )
        for s in (CANONICAL_FOLD_SPECS_BY_NAME[f] for f in EXPECTED_FOLDS)
    )


_CANONICAL_PROTOCOL_UNIVERSE = _derive_universe_and_digest(
    _canonical_protocol_fold_specs(),
    core_symbols=CORE_SYMBOLS,
    bar_width_ms=BAR_4H_MS,
    horizon_ms=HORIZON_MS,
    holdout_cutoff_ms=CANONICAL_HOLDOUT_CUTOFF_MS,
)
CANONICAL_MANIFEST_DIGEST: str = _CANONICAL_PROTOCOL_UNIVERSE[4]


@dataclass(frozen=True, slots=True)
class ExpectedEventManifest:
    """Deeply immutable, self-verifying expected OOF event universe (closes F01).

    All mapping attributes are freshly copied and wrapped in MappingProxyType inside
    __post_init__, and all event sets are verified against the complete expected universe
    derived from fold_specs so forged, partial, or mutated manifests fail closed.
    """

    source: str
    core_symbols: tuple[str, ...]
    bar_width_ms: int
    horizon_ms: int
    holdout_cutoff_ms: int | None
    fold_specs: Mapping[str, FoldSpec]
    expected_event_ids_by_fold: Mapping[str, frozenset[str]]
    expected_fold_by_event_id: Mapping[str, str]
    expected_all_event_ids: frozenset[str]
    manifest_digest: str = ""
    is_canonical: bool = False
    source_sha256: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.source, str) or not self.source:
            raise Gate2IntegrityError("Manifest source must be a non-empty string")
        if not isinstance(self.core_symbols, tuple):
            raise Gate2IntegrityError("Manifest core_symbols must be an immutable tuple")
        if not isinstance(self.fold_specs, Mapping):
            raise Gate2IntegrityError("Manifest fold_specs must be a mapping")
        if not isinstance(self.expected_event_ids_by_fold, Mapping):
            raise Gate2IntegrityError("Manifest expected_event_ids_by_fold must be a mapping")
        if not isinstance(self.expected_fold_by_event_id, Mapping):
            raise Gate2IntegrityError("Manifest expected_fold_by_event_id must be a mapping")
        if not isinstance(self.expected_all_event_ids, frozenset):
            raise Gate2IntegrityError("Manifest expected_all_event_ids must be a frozenset")

        # Re-derive complete expected universe strictly from fold_specs
        try:
            ordered_specs = tuple(self.fold_specs[f] for f in EXPECTED_FOLDS)
        except KeyError as exc:
            raise Gate2IntegrityError(
                f"Manifest fold_specs missing required fold: {exc}",
                error_code="FORGED_OR_PARTIAL_MANIFEST",
            ) from exc
        if tuple(self.fold_specs.keys()) != EXPECTED_FOLDS:
            raise Gate2IntegrityError(
                f"Manifest fold_specs keys must equal {EXPECTED_FOLDS}",
                error_code="FORGED_OR_PARTIAL_MANIFEST",
            )

        (
            derived_specs,
            derived_ids_by_fold,
            derived_fold_by_id,
            derived_all_ids,
            derived_digest,
        ) = _derive_universe_and_digest(
            ordered_specs,
            core_symbols=self.core_symbols,
            bar_width_ms=self.bar_width_ms,
            horizon_ms=self.horizon_ms,
            holdout_cutoff_ms=self.holdout_cutoff_ms,
        )

        # Reject forged, partial, or inconsistent event sets
        if tuple(self.expected_event_ids_by_fold.keys()) != EXPECTED_FOLDS:
            raise Gate2IntegrityError(
                "Manifest expected_event_ids_by_fold keys mismatch expected folds",
                error_code="FORGED_OR_PARTIAL_MANIFEST",
            )
        for f in EXPECTED_FOLDS:
            supplied_set = self.expected_event_ids_by_fold[f]
            if not isinstance(supplied_set, frozenset) or supplied_set != derived_ids_by_fold[f]:
                raise Gate2IntegrityError(
                    f"Manifest expected_event_ids_by_fold[{f!r}] does not match complete "
                    f"protocol-derived expected event universe",
                    error_code="FORGED_OR_PARTIAL_MANIFEST",
                )
        if dict(self.expected_fold_by_event_id) != dict(derived_fold_by_id):
            raise Gate2IntegrityError(
                "Manifest expected_fold_by_event_id does not match derived universe",
                error_code="FORGED_OR_PARTIAL_MANIFEST",
            )
        if self.expected_all_event_ids != derived_all_ids:
            raise Gate2IntegrityError(
                "Manifest expected_all_event_ids does not match derived universe",
                error_code="FORGED_OR_PARTIAL_MANIFEST",
            )
        if self.manifest_digest and self.manifest_digest != derived_digest:
            raise Gate2IntegrityError(
                "Manifest digest mismatch against derived expected universe",
                error_code="MANIFEST_DIGEST_MISMATCH",
            )
        if self.is_canonical and (
            derived_digest != CANONICAL_MANIFEST_DIGEST
            or len(derived_all_ids) != CANONICAL_EXPECTED_TOTAL
            or self.holdout_cutoff_ms != CANONICAL_HOLDOUT_CUTOFF_MS
            or self.source_sha256 != FROZEN_SOURCE_PINS["r1_1_prereg_json_sha256"]
        ):
            raise Gate2IntegrityError(
                "Manifest marked is_canonical=True does not match frozen protocol canonical "
                "15,300-event universe and R1.1 SHA-256 pin",
                error_code="FORGED_CANONICAL_MANIFEST",
            )

        # Deep-freeze fresh copies inside MappingProxyType so caller references cannot mutate
        object.__setattr__(self, "fold_specs", derived_specs)
        object.__setattr__(self, "expected_event_ids_by_fold", derived_ids_by_fold)
        object.__setattr__(self, "expected_fold_by_event_id", derived_fold_by_id)
        object.__setattr__(self, "expected_all_event_ids", derived_all_ids)
        object.__setattr__(self, "manifest_digest", derived_digest)

    def verify_integrity(self, *, require_canonical: bool = False) -> None:
        """Re-verify deep immutability and universe completeness (defeats object.__setattr__)."""
        if not isinstance(self.fold_specs, MappingProxyType):
            raise Gate2IntegrityError("Manifest fold_specs is not immutable MappingProxyType")
        if not isinstance(self.expected_event_ids_by_fold, MappingProxyType):
            raise Gate2IntegrityError(
                "Manifest expected_event_ids_by_fold is not immutable MappingProxyType"
            )
        if not isinstance(self.expected_fold_by_event_id, MappingProxyType):
            raise Gate2IntegrityError(
                "Manifest expected_fold_by_event_id is not immutable MappingProxyType"
            )
        if not isinstance(self.expected_all_event_ids, frozenset):
            raise Gate2IntegrityError("Manifest expected_all_event_ids is not immutable frozenset")

        ordered_specs = tuple(self.fold_specs[f] for f in EXPECTED_FOLDS)
        (
            _specs,
            derived_ids_by_fold,
            derived_fold_by_id,
            derived_all_ids,
            derived_digest,
        ) = _derive_universe_and_digest(
            ordered_specs,
            core_symbols=self.core_symbols,
            bar_width_ms=self.bar_width_ms,
            horizon_ms=self.horizon_ms,
            holdout_cutoff_ms=self.holdout_cutoff_ms,
        )
        if (
            self.manifest_digest != derived_digest
            or self.expected_all_event_ids != derived_all_ids
            or any(
                self.expected_event_ids_by_fold[f] != derived_ids_by_fold[f] for f in EXPECTED_FOLDS
            )
            or dict(self.expected_fold_by_event_id) != dict(derived_fold_by_id)
        ):
            raise Gate2IntegrityError(
                "Manifest tampering detected during pre-computation integrity check",
                error_code="MANIFEST_TAMPERING_DETECTED",
            )
        if require_canonical and (
            not self.is_canonical
            or self.manifest_digest != CANONICAL_MANIFEST_DIGEST
            or self.expected_total_events != CANONICAL_EXPECTED_TOTAL
            or self.expected_counts_by_fold != dict(CANONICAL_EXPECTED_FOLD_COUNTS)
            or self.source_sha256 != FROZEN_SOURCE_PINS["r1_1_prereg_json_sha256"]
        ):
            raise Gate2IntegrityError(
                "Authoritative Gate 2 evaluation requires the exact protocol-derived "
                "canonical 15,300-event manifest bound to frozen R1.1 source pin",
                error_code="NON_CANONICAL_MANIFEST_REJECTED",
            )

    @property
    def expected_counts_by_fold(self) -> Mapping[str, int]:
        return MappingProxyType({f: len(self.expected_event_ids_by_fold[f]) for f in EXPECTED_FOLDS})

    @property
    def expected_total_events(self) -> int:
        return len(self.expected_all_event_ids)


@dataclass(frozen=True, slots=True)
class OofEvent:
    """Single outer-fold out-of-fold event record for Gate 2 evaluation."""

    fold: str
    symbol: str
    decision_ms: int
    mu_hat: float
    y: float

    @property
    def event_id(self) -> str:
        return f"{self.symbol}|{self.decision_ms}"


def build_validated_manifest(
    folds: Sequence[FoldSpec],
    *,
    core_symbols: Sequence[str] = CORE_SYMBOLS,
    bar_width_ms: int = BAR_4H_MS,
    horizon_ms: int = HORIZON_MS,
    holdout_cutoff_ms: int | None = None,
    source: str = "SYNTHETIC_MANIFEST",
    is_canonical: bool = False,
    source_sha256: str | None = None,
) -> ExpectedEventManifest:
    """Construct and strictly validate a deeply immutable ExpectedEventManifest."""
    syms = tuple(core_symbols)
    (
        fold_specs,
        ids_by_fold,
        fold_by_id,
        all_ids,
        digest,
    ) = _derive_universe_and_digest(
        folds,
        core_symbols=syms,
        bar_width_ms=bar_width_ms,
        horizon_ms=horizon_ms,
        holdout_cutoff_ms=holdout_cutoff_ms,
    )
    return ExpectedEventManifest(
        source=source,
        core_symbols=syms,
        bar_width_ms=bar_width_ms,
        horizon_ms=horizon_ms,
        holdout_cutoff_ms=holdout_cutoff_ms,
        fold_specs=fold_specs,
        expected_event_ids_by_fold=ids_by_fold,
        expected_fold_by_event_id=fold_by_id,
        expected_all_event_ids=all_ids,
        manifest_digest=digest,
        is_canonical=is_canonical,
        source_sha256=source_sha256,
    )


def build_canonical_manifest_from_r1_1(
    r1_1_json_path: Path | str = R1_1_JSON_PATH,
    *,
    expected_sha256: str = FROZEN_SOURCE_PINS["r1_1_prereg_json_sha256"],
) -> ExpectedEventManifest:
    """Derive the canonical 15,300-row OOF manifest strictly from pinned R1.1 JSON.

    Verifies SHA-256 of R1.1 JSON against frozen source pin, cross-checks every fold
    interval against frozen protocol specs and F5 6-bar right-censoring, and returns
    a deeply immutable canonical ExpectedEventManifest.
    """
    path = Path(r1_1_json_path)
    if not path.is_file():
        raise Gate2IntegrityError(
            f"Canonical R1.1 preregistration JSON not found: {path}",
            error_code="MISSING_R1_1_SOURCE",
        )
    actual_sha = sha256_file(path)
    if actual_sha != expected_sha256:
        raise Gate2IntegrityError(
            f"R1.1 preregistration JSON SHA-256 pin mismatch for {path}: "
            f"got {actual_sha}, expected {expected_sha256}",
            error_code="SOURCE_PIN_MISMATCH",
        )

    raw = json.loads(path.read_text(encoding="utf-8"))
    u = raw["universe_and_timestamp_semantics"]
    cv = raw["chronological_cv"]
    gov = raw["governance_invariants"]

    core_symbols = tuple(u["core_symbols"])
    bar_width_ms = u["decision_clock_bar_width_ms"]
    horizon_ms = u["forward_horizon_ms"]
    holdout_cutoff_ms = gov["holdout_cutoff_ms"]
    if holdout_cutoff_ms != CANONICAL_HOLDOUT_CUTOFF_MS:
        raise Gate2IntegrityError(
            f"Unexpected R1.1 holdout_cutoff_ms: {holdout_cutoff_ms}",
            error_code="INVALID_HOLDOUT_CUTOFF",
        )

    fold_specs = tuple(
        FoldSpec(
            fold=f["fold"],
            val_start_ms=f["val_start_ms"],
            val_end_exclusive_ms=f["val_end_exclusive_ms"],
            val_evaluable_end_exclusive_ms=f["val_evaluable_end_exclusive_ms"],
            expected_bars_per_symbol=f["val_evaluable_4h_bars_per_symbol"],
        )
        for f in cv["folds"]
    )

    # Cross-check against frozen protocol fold specifications
    for spec in fold_specs:
        proto = CANONICAL_FOLD_SPECS_BY_NAME[spec.fold]
        if (
            spec.val_start_ms != proto.val_start_ms
            or spec.val_end_exclusive_ms != proto.val_end_exclusive_ms
            or spec.val_evaluable_end_exclusive_ms != proto.val_evaluable_end_exclusive_ms
            or spec.expected_bars_per_symbol != proto.expected_bars_per_symbol
        ):
            raise Gate2IntegrityError(
                f"R1.1 fold {spec.fold} diverges from frozen protocol spec",
                error_code="PROTOCOL_FOLD_DIVERGENCE",
            )

    manifest = build_validated_manifest(
        fold_specs,
        core_symbols=core_symbols,
        bar_width_ms=bar_width_ms,
        horizon_ms=horizon_ms,
        holdout_cutoff_ms=holdout_cutoff_ms,
        source=str(path),
        is_canonical=True,
        source_sha256=actual_sha,
    )

    f5 = manifest.fold_specs["F5"]
    if f5.val_end_exclusive_ms - f5.val_evaluable_end_exclusive_ms != 6 * BAR_4H_MS:
        raise Gate2IntegrityError(
            f"F5 must preserve exactly 6 right-censored 4h bars, got "
            f"{(f5.val_end_exclusive_ms - f5.val_evaluable_end_exclusive_ms) / BAR_4H_MS}",
            error_code="F5_RIGHT_CENSOR_MISMATCH",
        )
    if dict(manifest.expected_counts_by_fold) != dict(CANONICAL_EXPECTED_FOLD_COUNTS):
        raise Gate2IntegrityError(
            f"Canonical fold count mismatch: derived {dict(manifest.expected_counts_by_fold)} != "
            f"canonical {dict(CANONICAL_EXPECTED_FOLD_COUNTS)}",
            error_code="CANONICAL_COUNT_MISMATCH",
        )
    if manifest.expected_total_events != CANONICAL_EXPECTED_TOTAL:
        raise Gate2IntegrityError(
            f"Canonical total event mismatch: derived {manifest.expected_total_events} != "
            f"{CANONICAL_EXPECTED_TOTAL}",
            error_code="CANONICAL_COUNT_MISMATCH",
        )
    manifest.verify_integrity(require_canonical=True)
    return manifest


def build_canonical_manifest_from_protocol() -> ExpectedEventManifest:
    """Build the canonical 15,300-row manifest from frozen protocol constants (offline-safe).

    Used when validating protocol consistency without filesystem dependency; carries
    is_canonical=True bound to the frozen R1.1 pin digest only when verified against
    the canonical protocol fold specs and CANONICAL_MANIFEST_DIGEST.
    """
    return build_validated_manifest(
        _canonical_protocol_fold_specs(),
        core_symbols=CORE_SYMBOLS,
        bar_width_ms=BAR_4H_MS,
        horizon_ms=HORIZON_MS,
        holdout_cutoff_ms=CANONICAL_HOLDOUT_CUTOFF_MS,
        source="FROZEN_PROTOCOL_QNET_4H_24H_V1",
        is_canonical=True,
        source_sha256=FROZEN_SOURCE_PINS["r1_1_prereg_json_sha256"],
    )


def _format_id_sample(ids: Sequence[str], limit: int = 5) -> str:
    if len(ids) <= limit:
        return repr(list(ids))
    return f"{list(ids[:limit])!r} (+{len(ids) - limit} more)"


def validate_oof_events_against_manifest(
    events: Sequence[OofEvent],
    manifest: ExpectedEventManifest,
    *,
    require_canonical: bool = False,
) -> dict[str, list[OofEvent]]:
    """Fail-closed pre-computation validation (checks a-h + F01 manifest integrity)."""
    if not isinstance(manifest, ExpectedEventManifest):
        raise Gate2IntegrityError(
            "Explicit validated ExpectedEventManifest is mandatory (no bypass permitted)",
            error_code="MISSING_MANIFEST",
        )
    manifest.verify_integrity(require_canonical=require_canonical)

    allowed_symbols = set(manifest.core_symbols)
    seen_ids: set[str] = set()
    by_fold: dict[str, list[OofEvent]] = {f: [] for f in EXPECTED_FOLDS}
    observed_ids_by_fold: dict[str, set[str]] = {f: set() for f in EXPECTED_FOLDS}

    for ev in events:
        if not isinstance(ev, OofEvent):
            raise Gate2IntegrityError(
                f"Expected OofEvent instance, got {type(ev).__name__}",
                error_code="INVALID_EVENT_TYPE",
            )
        if not isinstance(ev.fold, str) or ev.fold not in manifest.fold_specs:
            raise Gate2IntegrityError(
                f"Unexpected fold {ev.fold!r} for event {ev.symbol!r}|{ev.decision_ms!r}",
                error_code="UNEXPECTED_FOLD",
            )
        if not isinstance(ev.symbol, str) or ev.symbol not in allowed_symbols:
            raise Gate2IntegrityError(
                f"Non-core or invalid symbol {ev.symbol!r} in fold {ev.fold}",
                unexpected_ids=(f"{ev.symbol}|{ev.decision_ms}",),
                error_code="NON_CORE_SYMBOL",
            )
        if not _is_strict_int(ev.decision_ms) or ev.decision_ms < 0:
            raise Gate2IntegrityError(
                f"Invalid non-integer or negative decision_ms {ev.decision_ms!r} for {ev.symbol}",
                error_code="INVALID_TIMESTAMP",
            )
        if ev.decision_ms % manifest.bar_width_ms != 0:
            raise Gate2IntegrityError(
                f"Off-grid decision_ms {ev.decision_ms} (mod {manifest.bar_width_ms} != 0) "
                f"for {ev.event_id}",
                unexpected_ids=(ev.event_id,),
                error_code="OFF_GRID_TIMESTAMP",
            )
        fspec = manifest.fold_specs[ev.fold]
        if not (fspec.val_start_ms <= ev.decision_ms < fspec.val_evaluable_end_exclusive_ms):
            raise Gate2IntegrityError(
                f"Event {ev.event_id} decision_ms={ev.decision_ms} outside {ev.fold} half-open "
                f"evaluable interval [{fspec.val_start_ms}, {fspec.val_evaluable_end_exclusive_ms})",
                unexpected_ids=(ev.event_id,),
                error_code="OUTSIDE_FOLD_INTERVAL",
            )
        if (ev.decision_ms - fspec.val_start_ms) % manifest.bar_width_ms != 0:
            raise Gate2IntegrityError(
                f"Event {ev.event_id} is not on valid 4h step from {ev.fold} start {fspec.val_start_ms}",
                unexpected_ids=(ev.event_id,),
                error_code="OFF_GRID_STEP",
            )
        eid = ev.event_id
        if (
            eid not in manifest.expected_event_ids_by_fold[ev.fold]
            or manifest.expected_fold_by_event_id.get(eid) != ev.fold
        ):
            raise Gate2IntegrityError(
                f"Event {eid} is not a member of expected manifest for fold {ev.fold}",
                unexpected_ids=(eid,),
                error_code="WRONG_FOLD_MEMBERSHIP",
            )
        if eid in seen_ids:
            raise Gate2IntegrityError(
                f"Duplicate event_id across concatenated OOF stream: {eid}",
                unexpected_ids=(eid,),
                error_code="DUPLICATE_EVENT_ID",
            )
        seen_ids.add(eid)

        if not _is_strict_finite_number(ev.mu_hat) or not _is_strict_finite_number(ev.y):
            raise Gate2IntegrityError(
                f"Non-finite or invalid mu_hat/y at {eid}: mu_hat={ev.mu_hat!r}, y={ev.y!r}",
                error_code="NON_FINITE_VALUE",
            )

        by_fold[ev.fold].append(ev)
        observed_ids_by_fold[ev.fold].add(eid)

    for f in EXPECTED_FOLDS:
        exp_set = manifest.expected_event_ids_by_fold[f]
        obs_set = observed_ids_by_fold[f]
        missing = sorted(exp_set - obs_set)
        unexpected = sorted(obs_set - exp_set)
        if missing or unexpected:
            raise Gate2IntegrityError(
                f"Fold {f} event-ID set mismatch: missing={len(missing)} {_format_id_sample(missing)}, "
                f"unexpected={len(unexpected)} {_format_id_sample(unexpected)}",
                missing_ids=missing,
                unexpected_ids=unexpected,
                error_code="FOLD_EVENT_SET_MISMATCH",
            )

    missing_total = sorted(manifest.expected_all_event_ids - seen_ids)
    unexpected_total = sorted(seen_ids - manifest.expected_all_event_ids)
    if missing_total or unexpected_total:
        raise Gate2IntegrityError(
            f"Total OOF event-ID set mismatch: missing={len(missing_total)} "
            f"{_format_id_sample(missing_total)}, unexpected={len(unexpected_total)} "
            f"{_format_id_sample(unexpected_total)}",
            missing_ids=missing_total,
            unexpected_ids=unexpected_total,
            error_code="TOTAL_EVENT_SET_MISMATCH",
        )

    return by_fold


def compute_uniqueness_weights(
    events: Sequence[OofEvent],
    horizon_ms: int = HORIZON_MS,
) -> dict[str, float]:
    """Exact outcome-blind u_i = (1/H) * integral_{[entry_i, entry_i+H)} (1 / c(t)) dt
    across the full concatenated OOF validation stream (including cross-fold concurrency).
    """
    if not events:
        raise Gate2IntegrityError("Empty OOF event stream", error_code="EMPTY_STREAM")
    if not _is_strict_int(horizon_ms) or horizon_ms != HORIZON_MS:
        raise Gate2IntegrityError(
            f"Uniqueness horizon_ms must equal {HORIZON_MS}, got {horizon_ms!r}",
            error_code="INVALID_HORIZON",
        )

    seen: set[str] = set()
    delta: dict[int, int] = {}
    for ev in events:
        eid = ev.event_id
        if eid in seen:
            raise Gate2IntegrityError(
                f"Duplicate event_id: {eid}",
                unexpected_ids=(eid,),
                error_code="DUPLICATE_EVENT_ID",
            )
        seen.add(eid)
        s = ev.decision_ms
        e = ev.decision_ms + horizon_ms
        delta[s] = delta.get(s, 0) + 1
        delta[e] = delta.get(e, 0) - 1

    endpoints = sorted(delta.keys())
    prefix_integral: dict[int, float] = {endpoints[0]: 0.0}
    c = 0
    acc = 0.0
    for idx in range(len(endpoints) - 1):
        t0 = endpoints[idx]
        t1 = endpoints[idx + 1]
        c += delta[t0]
        if c < 0:
            raise Gate2IntegrityError("Negative concurrency detected", error_code="NEGATIVE_CONCURRENCY")
        if c > 0:
            acc += (t1 - t0) / c
        prefix_integral[t1] = acc

    weights: dict[str, float] = {}
    for ev in events:
        s = ev.decision_ms
        e = ev.decision_ms + horizon_ms
        u_i = (prefix_integral[e] - prefix_integral[s]) / horizon_ms
        if not math.isfinite(u_i) or u_i <= 0.0:
            raise Gate2IntegrityError(
                f"Invalid uniqueness weight for {ev.event_id}: {u_i}",
                error_code="INVALID_UNIQUENESS_WEIGHT",
            )
        weights[ev.event_id] = u_i
    return weights


def _compute_spread_core(
    events: Sequence[OofEvent],
    *,
    manifest: ExpectedEventManifest,
    require_canonical: bool,
    authoritative: bool,
    evaluation_mode: str,
    tail_fraction: float = CANONICAL_TAIL_FRACTION,
) -> dict[str, Any]:
    """Internal R1.2/R1.2.1 quintile spread engine with F01/F02 enforcement."""
    fixed_tail = _validate_tail_fraction(tail_fraction)
    by_fold = validate_oof_events_against_manifest(
        events,
        manifest,
        require_canonical=require_canonical,
    )
    weights = compute_uniqueness_weights(events, horizon_ms=manifest.horizon_ms)

    fold_reports: dict[str, dict[str, Any]] = {}
    numerator = 0.0
    denominator = 0.0
    pooled_top_wy = 0.0
    pooled_bot_wy = 0.0

    for f in EXPECTED_FOLDS:
        fevs = by_fold[f]
        ordered = sorted(fevs, key=lambda e: (e.mu_hat, e.event_id))

        groups: list[tuple[float, list[OofEvent], float]] = []
        for ev in ordered:
            u = weights[ev.event_id]
            if groups and groups[-1][0] == ev.mu_hat:
                score, members, g_mass = groups[-1]
                members.append(ev)
                groups[-1] = (score, members, g_mass + u)
            else:
                groups.append((ev.mu_hat, [ev], u))

        u_f = sum(g[2] for g in groups)
        if not math.isfinite(u_f) or u_f <= 0.0:
            raise Gate2IntegrityError(
                f"Fold {f} non-positive uniqueness mass: {u_f}",
                error_code="NON_POSITIVE_FOLD_MASS",
            )

        bot_cut = fixed_tail * u_f
        top_cut = u_f - bot_cut

        c_prev = 0.0
        bot_mass_check = 0.0
        top_mass_check = 0.0
        bot_wy = 0.0
        top_wy = 0.0
        total_tied_mass = 0.0
        bot_boundary_tie_mass = 0.0
        top_boundary_tie_mass = 0.0
        bot_boundary_events: list[tuple[str, float]] = []
        top_boundary_events: list[tuple[str, float]] = []

        for _score, members, m_g in groups:
            c_curr = c_prev + m_g
            if len(members) >= 2:
                total_tied_mass += m_g

            delta_bot = max(0.0, min(c_curr, bot_cut) - c_prev)
            if delta_bot > 0.0:
                frac = delta_bot / m_g
                if c_prev < bot_cut < c_curr:
                    bot_boundary_tie_mass = m_g if len(members) >= 2 else 0.0
                    bot_boundary_events = [(m.event_id, frac) for m in members]
                for m in members:
                    w_b = weights[m.event_id] * frac
                    bot_mass_check += w_b
                    bot_wy += w_b * m.y

            delta_top = max(0.0, c_curr - max(c_prev, top_cut))
            if delta_top > 0.0:
                frac = delta_top / m_g
                if c_prev < top_cut < c_curr:
                    top_boundary_tie_mass = m_g if len(members) >= 2 else 0.0
                    top_boundary_events = [(m.event_id, frac) for m in members]
                for m in members:
                    w_t = weights[m.event_id] * frac
                    top_mass_check += w_t
                    top_wy += w_t * m.y

            c_prev = c_curr

        if abs(bot_mass_check - bot_cut) >= 1e-11 or abs(top_mass_check - bot_cut) >= 1e-11:
            raise Gate2IntegrityError(
                f"Fold {f} tail mass conservation violated: bot={bot_mass_check}, "
                f"top={top_mass_check}, expected={bot_cut}",
                error_code="TAIL_MASS_CONSERVATION_ERROR",
            )

        y_bot = bot_wy / bot_mass_check
        y_top = top_wy / top_mass_check
        s_f = 0.0 if len(groups) == 1 else (y_top - y_bot)

        numerator += u_f * s_f
        denominator += u_f
        pooled_top_wy += top_wy
        pooled_bot_wy += bot_wy

        fold_reports[f] = {
            "U_f": u_f,
            "y_bot_f": y_bot,
            "y_top_f": y_top,
            "S_f": s_f,
            "unique_score_count": len(groups),
            "total_tied_mass_fraction": total_tied_mass / u_f,
            "bottom_boundary_tie_mass_fraction": bot_boundary_tie_mass / u_f,
            "top_boundary_tie_mass_fraction": top_boundary_tie_mass / u_f,
            "bottom_boundary_events": bot_boundary_events,
            "top_boundary_events": top_boundary_events,
        }

    s_gate2 = numerator / denominator
    pooled_equiv = (pooled_top_wy - pooled_bot_wy) / (fixed_tail * denominator)
    if abs(s_gate2 - pooled_equiv) >= 1e-12:
        raise Gate2IntegrityError(
            f"S_Gate2 pooled equivalence check failed: {s_gate2} vs {pooled_equiv}",
            error_code="POOLED_EQUIVALENCE_ERROR",
        )

    return {
        "S_Gate2": s_gate2,
        "pass_strict_gt_zero": s_gate2 > 0.0,
        "tail_fraction": fixed_tail,
        "numerator": numerator,
        "denominator": denominator,
        "authoritative": authoritative,
        "evaluation_mode": evaluation_mode,
        "manifest_source": manifest.source,
        "manifest_digest": manifest.manifest_digest,
        "manifest_is_canonical": manifest.is_canonical,
        "manifest_total_events": manifest.expected_total_events,
        "fold_reports": fold_reports,
    }


def compute_canonical_gate2_quintile_spread(
    events: Sequence[OofEvent],
    *,
    r1_1_json_path: Path | str = R1_1_JSON_PATH,
    expected_r1_1_sha256: str = FROZEN_SOURCE_PINS["r1_1_prereg_json_sha256"],
    tail_fraction: float = CANONICAL_TAIL_FRACTION,
    manifest: Any = None,
) -> dict[str, Any]:
    """Authoritative production-equivalent Gate 2 entry point (closes F01 & F02).

    - Always derives the complete 15,300-event canonical manifest independently from the
      SHA-256-verified R1.1 preregistration JSON.
    - Explicitly rejects any attempt to supply a custom `manifest` object (F01).
    - Strictly enforces fixed `tail_fraction == 0.20` with typed Gate2IntegrityError (F02).
    """
    if manifest is not None:
        raise Gate2IntegrityError(
            "Authoritative canonical Gate 2 entry rejects custom manifest overrides; "
            "canonical manifest is always derived independently from pinned R1.1 JSON",
            error_code="CUSTOM_MANIFEST_PROHIBITED",
        )
    _validate_tail_fraction(tail_fraction)
    canonical_manifest = build_canonical_manifest_from_r1_1(
        r1_1_json_path=r1_1_json_path,
        expected_sha256=expected_r1_1_sha256,
    )
    return _compute_spread_core(
        events,
        manifest=canonical_manifest,
        require_canonical=True,
        authoritative=True,
        evaluation_mode="AUTHORITATIVE_CANONICAL_15300",
        tail_fraction=CANONICAL_TAIL_FRACTION,
    )


def compute_synthetic_fixture_gate2_quintile_spread(
    events: Sequence[OofEvent],
    *,
    manifest: ExpectedEventManifest,
    tail_fraction: float = CANONICAL_TAIL_FRACTION,
) -> dict[str, Any]:
    """Explicitly non-authoritative helper for small synthetic-grid unit test fixtures ONLY.

    Cannot produce an authoritative Gate 2 result (always sets authoritative=False and
    evaluation_mode='SYNTHETIC_FIXTURE_ONLY'). Still enforces deep-immutable manifest
    integrity (F01) and fixed tail_fraction == 0.20 (F02).
    """
    _validate_tail_fraction(tail_fraction)
    return _compute_spread_core(
        events,
        manifest=manifest,
        require_canonical=False,
        authoritative=False,
        evaluation_mode="SYNTHETIC_FIXTURE_ONLY",
        tail_fraction=CANONICAL_TAIL_FRACTION,
    )


def pinball_loss(y_true: Sequence[float], y_pred: Sequence[float], quantile: float) -> float:
    """Mean pinball (check) loss for continuous quantile forecast."""
    if len(y_true) != len(y_pred) or not y_true:
        raise Gate2IntegrityError("Pinball loss requires equal non-empty sequences")
    if not (0.0 < quantile < 1.0):
        raise Gate2IntegrityError(f"Invalid quantile level: {quantile!r}")
    total = 0.0
    for y, q_hat in zip(y_true, y_pred, strict=True):
        if not _is_strict_finite_number(y) or not _is_strict_finite_number(q_hat):
            raise Gate2IntegrityError("Non-finite value in pinball_loss")
        err = float(y) - float(q_hat)
        total += max(quantile * err, (quantile - 1.0) * err)
    return total / len(y_true)


def compute_oof_pinball_skill_score(
    y_true: Sequence[float],
    model_quantiles: Mapping[float, Sequence[float]],
    b1_quantiles: Mapping[float, Sequence[float]],
    *,
    metric_name: str = "pinball_skill_score",
) -> dict[str, Any]:
    """Average OOF Pinball Skill Score across q={0.20, 0.50, 0.80} vs B1_NAIVE_DIST.

    Explicitly enforces R1.1 M04: Brier score is prohibited on continuous outputs.
    """
    if "brier" in metric_name.casefold():
        raise Gate2IntegrityError(
            "Brier score is explicitly prohibited on continuous return/quantile outputs (M04)",
            error_code="BRIER_PROHIBITED",
        )
    if tuple(sorted(model_quantiles.keys())) != QUANTILE_LEVELS:
        raise Gate2IntegrityError(
            f"Model quantiles must match exact {QUANTILE_LEVELS}, got {tuple(model_quantiles.keys())}"
        )
    if tuple(sorted(b1_quantiles.keys())) != QUANTILE_LEVELS:
        raise Gate2IntegrityError(
            f"B1 quantiles must match exact {QUANTILE_LEVELS}, got {tuple(b1_quantiles.keys())}"
        )

    model_losses: dict[float, float] = {}
    b1_losses: dict[float, float] = {}
    coverage_errors: dict[float, float] = {}
    n = len(y_true)

    for q in QUANTILE_LEVELS:
        m_q = model_quantiles[q]
        b_q = b1_quantiles[q]
        model_losses[q] = pinball_loss(y_true, m_q, q)
        b1_losses[q] = pinball_loss(y_true, b_q, q)
        emp_cov = sum(1 for y, qh in zip(y_true, m_q, strict=True) if float(y) <= float(qh)) / n
        coverage_errors[q] = abs(emp_cov - q)

    denom = sum(b1_losses.values())
    if not math.isfinite(denom) or denom <= 0.0:
        raise Gate2IntegrityError(
            f"Non-positive B1 pinball denominator: {denom}",
            error_code="INVALID_B1_PINBALL_DENOMINATOR",
        )
    pss = 1.0 - (sum(model_losses.values()) / denom)
    return {
        "oof_avg_pinball_skill_score_vs_b1": pss,
        "pass_strict_gt_zero": pss > 0.0,
        "model_pinball_losses": model_losses,
        "b1_pinball_losses": b1_losses,
        "quantile_coverage_errors": coverage_errors,
        "max_quantile_coverage_error": max(coverage_errors.values()),
    }


def compute_campbell_thompson_r2_oos(
    y_true: Sequence[float],
    mu_hat: Sequence[float],
    b1_mean: Sequence[float],
) -> float:
    """Out-of-fold Campbell-Thompson R^2_OOS vs B1_NAIVE_DIST mean."""
    if len(y_true) != len(mu_hat) or len(y_true) != len(b1_mean) or not y_true:
        raise Gate2IntegrityError("R2_OOS requires equal non-empty sequences")
    sse_model = sum((float(y) - float(m)) ** 2 for y, m in zip(y_true, mu_hat, strict=True))
    sse_b1 = sum((float(y) - float(b)) ** 2 for y, b in zip(y_true, b1_mean, strict=True))
    if sse_b1 <= 0.0:
        raise Gate2IntegrityError("Zero variance in B1 benchmark for R2_OOS")
    return 1.0 - (sse_model / sse_b1)
