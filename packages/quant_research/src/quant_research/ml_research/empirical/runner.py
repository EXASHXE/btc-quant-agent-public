"""End-to-end frozen ML-PILOT-01 empirical runner with R5 heavy lock and fail-closed ledger gate."""

from __future__ import annotations

import fcntl
import json
import os
import stat
import time
import weakref
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self

import numpy as np
import pandas as pd

from ..._common import ResearchError
from ...ml_data.contracts import PartitionKey
from ...ml_data.feature_store.reader import FeatureStoreReader
from ...ml_data.feature_store.runtime import (
    R5ResourcePolicy,
    ResourceSnapshot,
    check_r5_resource_admission,
    sample_resource_snapshot,
    stream_file_sha256,
)
from ...ml_data.readers import DataCatalog
from ..feasibility.contracts import (
    CANONICAL_FOLDS,
    EXPECTED_REGISTRY_HASH,
    EXPECTED_SOURCE_MANIFEST_SHA256,
    EXPECTED_STORE_CONTENT_HASH,
    EXPECTED_STORE_MANIFEST_SHA256,
    HOLDOUT_CUTOFF_MS,
    PRIMARY_SYMBOLS,
    WARMUP_START_MS,
    FeatureAblationSpec,
    FoldSpec,
    global_block_id,
    verify_store_and_consumed_partitions,
)
from ..feasibility.scanner import assign_fold_eligibility, generate_symbol_candidates
from .contracts import (
    CANONICAL_ML_PILOT01_SLOT_IDENTITY,
    CROSS_BLOCK_72H_DISCLOSURE,
    DEFAULT_CANDIDATE_MANIFEST_PATH,
    DEFAULT_DATA03_INVENTORY_PATH,
    DEFAULT_FEATURE_STORE_ROOT,
    DEFAULT_HEAVY_LOCK_PATH,
    DEFAULT_PREREG_FROZEN_PATH,
    DEFAULT_PRIOR_LEDGER_PATH,
    EXPECTED_CANDIDATE_LOGICAL_HASH,
    EXPECTED_CANDIDATE_MANIFEST_CSV_SHA256,
    EXPECTED_FEATURE_REGISTRY_MANIFEST_SHA256,
    EXPECTED_PREREG_FROZEN_SHA256,
    EXPECTED_PRIOR_LEDGER_SHA256,
    EXPECTED_PRIOR_M_GLOBAL,
    FROZEN_SCENARIOS,
    K_DIAGNOSTIC_VARIANTS,
    ML02B_EVIDENCE_LABEL,
    ML02B_MECHANISM_ID,
    ML02B_MODEL_TIER,
    ML02B_OWNER_AUTH_REF,
    ML02B_PILOT_ID,
    ML02B_PRIMARY_ARM_ID,
    ML02B_PRIMARY_EXIT_ID,
    ML02B_REPLAY_CLASS,
    ML02B_SECONDARY_DIAG_EXIT_ID,
    ML02B_TASK_ID,
    ExpectedSlotPolicyIdentity,
    PilotIdentityDigests,
    build_pilot_identity_digests,
    canonical_payload_sha256,
    frozen_rung_features,
)
from .evaluation import (
    compute_calibration_and_ranking_diagnostics,
    compute_outlier_and_slice_diagnostics,
    evaluate_canonical_pilot_decision,
    paired_calendar_block_bootstrap,
    summarize_trades_and_panel,
)
from .ledger import (
    LedgerAccessCapability,
    LedgerAccessCapabilityError,
    LedgerSlotPolicyBlockerError,
    OwnerGrantVerificationError,
    SyntheticLedgerAccessCapability,
    SyntheticOwnerGrantTrustAnchor,
    finalize_trial_completed,
    prepare_working_ledger_copy,
    reserve_and_mint_access_capability,
    validate_authoritative_ledger,
    verify_access_capability,
    verify_synthetic_test_capability,
)
from .models import (
    evaluate_fold1_switch_rule,
    fit_enet_fold_model,
    fit_ridge_fold_model,
    run_c2_stratified_shuffle_test,
    score_c1_simple_rank,
)
from .replay import (
    IndexedMarketSeries,
    ReplayedTradeOutcome,
    SyntheticMarketSeries,
    _assert_synthetic_event_id,
    _assert_synthetic_series,
    _build_daily_mtm_panel_impl,
    _replay_single_candidate_impl,
    apply_single_position_per_symbol_occupancy,
    build_synthetic_daily_mtm_panel,
    replay_synthetic_candidate,
)

# ---------------------------------------------------------------------------
# Strict R5 Host Heavy Lock Verification (Never Recreate / Replace / Chmod)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class VerifiedHostLockInfo:
    """Verified live host lock identity (root-owned, regular, 0600, nlink=1, open/path inode match)."""

    lock_path: str
    inode: int
    device: int
    uid: int
    mode_octal: str
    nlink: int
    wait_seconds: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "lock_path": self.lock_path,
            "inode": self.inode,
            "device": self.device,
            "uid": self.uid,
            "mode_octal": self.mode_octal,
            "nlink": self.nlink,
            "wait_seconds": round(self.wait_seconds, 4),
        }


@contextmanager
def acquire_verified_r5_heavy_lock(
    lock_path: Path | str = DEFAULT_HEAVY_LOCK_PATH,
    *,
    timeout_seconds: float = 180.0,
    require_root_owned: bool = True,
) -> Iterator[VerifiedHostLockInfo]:
    """Acquire existing host heavy lock strictly without recreating or replacing it.

    Verifies regular file, mode 0600, nlink=1, root ownership (when required), and open-fd/path
    inode/device identity match both before and after flock acquisition.
    """
    target = Path(lock_path)
    if not target.exists():
        raise ResearchError(f"R5 heavy lock does not exist (refusing to recreate): {target}")

    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(target), flags)
    locked = False
    t0 = time.monotonic()
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except BlockingIOError:
                if (time.monotonic() - t0) >= timeout_seconds:
                    raise ResearchError(
                        f"Timed out waiting {timeout_seconds:.0f}s for R5 heavy lock {target}"
                    ) from None
                time.sleep(0.5)

        st_fd = os.fstat(fd)
        st_path = os.lstat(target)
        if not stat.S_ISREG(st_fd.st_mode) or not stat.S_ISREG(st_path.st_mode):
            raise ResearchError(f"R5 heavy lock is not a regular file: {target}")
        if st_fd.st_ino != st_path.st_ino or st_fd.st_dev != st_path.st_dev:
            raise ResearchError(f"R5 heavy lock open/path inode mismatch: {target}")
        if st_fd.st_nlink != 1:
            raise ResearchError(f"R5 heavy lock nlink={st_fd.st_nlink} != 1: {target}")
        mode = stat.S_IMODE(st_fd.st_mode)
        if mode != 0o600:
            raise ResearchError(f"R5 heavy lock mode={oct(mode)} != 0o600: {target}")
        if require_root_owned and st_fd.st_uid != 0:
            raise ResearchError(f"R5 heavy lock uid={st_fd.st_uid} != 0 (root): {target}")

        yield VerifiedHostLockInfo(
            lock_path=str(target),
            inode=int(st_fd.st_ino),
            device=int(st_fd.st_dev),
            uid=int(st_fd.st_uid),
            mode_octal=oct(mode),
            nlink=int(st_fd.st_nlink),
            wait_seconds=time.monotonic() - t0,
        )
    finally:
        if locked:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def wait_for_r5_admission(
    policy: R5ResourcePolicy | None = None,
    *,
    max_wait_seconds: float = 180.0,
    poll_interval_seconds: float = 5.0,
) -> ResourceSnapshot:
    """Enforce R5 Ordinary MemAvailable/SwapFree/PSI admission with bounded wait then HOLD."""
    pol = policy or R5ResourcePolicy()
    deadline = time.monotonic() + max_wait_seconds
    while True:
        try:
            return check_r5_resource_admission(pol)
        except Exception as exc:
            if time.monotonic() >= deadline:
                raise ResearchError(f"R5 Ordinary admission HOLD after {max_wait_seconds:.0f}s: {exc}") from exc
            time.sleep(min(poll_interval_seconds, max(0.1, deadline - time.monotonic())))


# ---------------------------------------------------------------------------
# Pre-Outcome Pin & Seal Verification (ZERO Outcomes Read)
# ---------------------------------------------------------------------------


def verify_pre_outcome_pins(
    *,
    code_commit_sha: str,
    prereg_frozen_path: Path | str = DEFAULT_PREREG_FROZEN_PATH,
    candidate_manifest_path: Path | str = DEFAULT_CANDIDATE_MANIFEST_PATH,
    feature_store_root: Path | str = DEFAULT_FEATURE_STORE_ROOT,
    data03_inventory_path: Path | str = DEFAULT_DATA03_INVENTORY_PATH,
    prior_ledger_path: Path | str = DEFAULT_PRIOR_LEDGER_PATH,
    verify_feature_store_partitions: bool = False,
) -> dict[str, Any]:
    """Verify all frozen pre-outcome protocol, data, manifest, and ledger pins strictly before outcome reads."""
    prereg_sha, _ = stream_file_sha256(prereg_frozen_path)
    if prereg_sha != EXPECTED_PREREG_FROZEN_SHA256:
        raise ResearchError(
            f"Frozen preregistration SHA-256 mismatch: got {prereg_sha}, expected {EXPECTED_PREREG_FROZEN_SHA256}"
        )
    cand_csv_sha, _ = stream_file_sha256(candidate_manifest_path)
    if cand_csv_sha != EXPECTED_CANDIDATE_MANIFEST_CSV_SHA256:
        raise ResearchError(
            f"candidate_event_manifest.csv SHA-256 mismatch: got {cand_csv_sha}, "
            f"expected {EXPECTED_CANDIDATE_MANIFEST_CSV_SHA256}"
        )
    store_root = Path(feature_store_root)
    reg_manifest_sha, _ = stream_file_sha256(store_root / "feature_registry_manifest.json")
    if reg_manifest_sha != EXPECTED_FEATURE_REGISTRY_MANIFEST_SHA256:
        raise ResearchError(
            f"feature_registry_manifest.json SHA-256 mismatch: got {reg_manifest_sha}, "
            f"expected {EXPECTED_FEATURE_REGISTRY_MANIFEST_SHA256}"
        )
    data03_sha, _ = stream_file_sha256(data03_inventory_path)
    if data03_sha != EXPECTED_SOURCE_MANIFEST_SHA256:
        raise ResearchError(
            f"DATA03 R2 inventory SHA-256 mismatch: got {data03_sha}, expected {EXPECTED_SOURCE_MANIFEST_SHA256}"
        )

    store_seal = verify_store_and_consumed_partitions(
        store_root,
        symbols=PRIMARY_SYMBOLS,
        frames=("1h", "4h", "1d"),
        expected_manifest_sha256=EXPECTED_STORE_MANIFEST_SHA256,
        expected_content_hash=EXPECTED_STORE_CONTENT_HASH,
        expected_registry_hash=EXPECTED_REGISTRY_HASH,
        expected_source_manifest_sha256=EXPECTED_SOURCE_MANIFEST_SHA256,
        verify_consumed_partition_sha256=verify_feature_store_partitions,
    )
    ledger_snap = validate_authoritative_ledger(
        prior_ledger_path,
        expected_sha256=EXPECTED_PRIOR_LEDGER_SHA256,
        expected_m_global=EXPECTED_PRIOR_M_GLOBAL,
    )
    digests = build_pilot_identity_digests(
        code_commit_sha=code_commit_sha,
        prereg_sha256=prereg_sha,
        candidate_manifest_csv_sha256=cand_csv_sha,
        candidate_logical_hash=EXPECTED_CANDIDATE_LOGICAL_HASH,
        feature_store_manifest_sha256=store_seal.manifest_sha256,
        feature_store_content_hash=store_seal.reproducible_content_hash,
        feature_registry_manifest_sha256=reg_manifest_sha,
        feature_registry_hash=store_seal.registry_hash,
        source_data03_manifest_sha256=data03_sha,
    )
    return {
        "prereg_frozen_sha256": prereg_sha,
        "candidate_manifest_csv_sha256": cand_csv_sha,
        "candidate_logical_hash": EXPECTED_CANDIDATE_LOGICAL_HASH,
        "feature_registry_manifest_sha256": reg_manifest_sha,
        "feature_store_seal": store_seal.as_dict(),
        "data03_inventory_sha256": data03_sha,
        "prior_ledger": ledger_snap.as_dict(),
        "identity_digests": digests.as_dict(),
    }


# ---------------------------------------------------------------------------
# Sealed Synthetic Event Frame & Capability-Gated Execution Authorization
# ---------------------------------------------------------------------------

_SYNTHETIC_FRAME_TOKEN: object = object()
_EXECUTION_AUTH_TOKEN: object = object()
_ISSUED_SYNTHETIC_FRAMES: weakref.WeakSet[Any] = weakref.WeakSet()
_ISSUED_EXECUTION_AUTHS: weakref.WeakSet[Any] = weakref.WeakSet()
_FORBIDDEN_SYNTHETIC_FRAME_TYPES: frozenset[str] = frozenset(
    {
        "DataCatalog",
        "FeatureStoreReader",
        "ReadResult",
        "CandidateScanResult",
        "IndexedMarketSeries",
        "SyntheticMarketSeries",
        "PartitionKey",
    }
)


class SyntheticEventFrame:
    """Sealed in-memory synthetic event table for isolated tests; cannot hold real/VCR1 events."""

    __slots__ = ("__weakref__", "_frame", "_token")

    def __init_subclass__(cls, **kwargs: Any) -> None:
        raise TypeError("SyntheticEventFrame cannot be subclassed")

    def __new__(cls, *args: Any, **kwargs: Any) -> Self:
        if kwargs.get("_token") is not _SYNTHETIC_FRAME_TOKEN:
            raise ResearchError(
                "SyntheticEventFrame must be constructed via build_synthetic_event_frame()"
            )
        return super().__new__(cls)

    def __init__(self, frame: pd.DataFrame, *, _token: object = None) -> None:
        if _token is not _SYNTHETIC_FRAME_TOKEN:
            raise ResearchError(
                "SyntheticEventFrame must be constructed via build_synthetic_event_frame()"
            )
        object.__setattr__(self, "_frame", frame.copy(deep=True))
        object.__setattr__(self, "_token", _token)

    @property
    def frame(self) -> pd.DataFrame:
        return self._frame.copy(deep=True)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("SyntheticEventFrame is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("SyntheticEventFrame is immutable")

    def __copy__(self) -> SyntheticEventFrame:
        raise ResearchError("SyntheticEventFrame cannot be copied")

    def __deepcopy__(self, memo: Any) -> SyntheticEventFrame:
        raise ResearchError("SyntheticEventFrame cannot be deep-copied")

    def __reduce__(self) -> Any:
        raise ResearchError("SyntheticEventFrame cannot be pickled")

    def __reduce_ex__(self, protocol: Any) -> Any:
        raise ResearchError("SyntheticEventFrame cannot be pickled")

    def __getstate__(self) -> Any:
        raise ResearchError("SyntheticEventFrame cannot be pickled")

    def __setstate__(self, state: Any) -> None:
        raise ResearchError("SyntheticEventFrame cannot be unpickled")


def build_synthetic_event_frame(
    rows_or_df: Sequence[Mapping[str, Any]] | pd.DataFrame,
) -> SyntheticEventFrame:
    """Build an isolated synthetic event frame from in-memory synthetic rows/DataFrame.

    Rejects filesystem paths, reader/catalog/scan objects, real-source metadata attrs,
    and any event_id not prefixed with ``SYNTH:`` (including all real ``VCR1:`` events).
    """
    if isinstance(rows_or_df, (Path, str, bytes)):
        raise ResearchError(
            f"Synthetic event frame rejects path/string input: {type(rows_or_df).__name__}"
        )
    if type(rows_or_df).__name__ in _FORBIDDEN_SYNTHETIC_FRAME_TYPES:
        raise ResearchError(
            f"Synthetic event frame rejects real-source object type: {type(rows_or_df).__name__}"
        )
    for forbidden_attr in ("store_root", "manifest_path", "inventory_path", "partition_key", "rule_hash"):
        if hasattr(rows_or_df, forbidden_attr):
            raise ResearchError(
                f"Synthetic event frame rejects object with real-source attribute {forbidden_attr!r}"
            )

    if isinstance(rows_or_df, pd.DataFrame):
        if rows_or_df.attrs:
            raise ResearchError(
                "Synthetic event frame rejects DataFrame carrying external/loader attrs metadata"
            )
        df = rows_or_df.copy(deep=True)
    elif isinstance(rows_or_df, Sequence):
        records: list[dict[str, Any]] = []
        for idx, item in enumerate(rows_or_df):
            if not isinstance(item, Mapping):
                raise ResearchError(
                    f"Synthetic event row {idx} must be an in-memory mapping, got {type(item).__name__}"
                )
            records.append(dict(item))
        df = pd.DataFrame(records)
    else:
        raise ResearchError(
            f"Synthetic event frame requires sequence of mappings or clean DataFrame, got {type(rows_or_df).__name__}"
        )

    if df.empty or "event_id" not in df.columns:
        raise ResearchError("Synthetic event frame must be non-empty and include 'event_id'")
    for eid in df["event_id"].tolist():
        _assert_synthetic_event_id(eid)

    df.attrs = {}
    frame_obj = SyntheticEventFrame(df, _token=_SYNTHETIC_FRAME_TOKEN)
    _ISSUED_SYNTHETIC_FRAMES.add(frame_obj)
    return frame_obj


class _ExecutionAuthorization:
    """Private execution token created ONLY after live capability or isolated synthetic verification."""

    __slots__ = (
        "__weakref__",
        "_token",
        "capability",
        "expected_digests",
        "expected_slot_identity",
        "m_primary",
        "mode",
    )

    def __init_subclass__(cls, **kwargs: Any) -> None:
        raise TypeError("_ExecutionAuthorization cannot be subclassed")

    def __new__(cls, *args: Any, **kwargs: Any) -> Self:
        if kwargs.get("_token") is not _EXECUTION_AUTH_TOKEN:
            raise LedgerAccessCapabilityError("Direct instantiation of _ExecutionAuthorization is forbidden")
        return super().__new__(cls)

    def __init__(
        self,
        *,
        mode: str,
        m_primary: int,
        capability: LedgerAccessCapability | None,
        expected_digests: PilotIdentityDigests | None,
        expected_slot_identity: ExpectedSlotPolicyIdentity | None,
        _token: object = None,
    ) -> None:
        if _token is not _EXECUTION_AUTH_TOKEN:
            raise LedgerAccessCapabilityError("Direct instantiation of _ExecutionAuthorization is forbidden")
        object.__setattr__(self, "mode", mode)
        object.__setattr__(self, "m_primary", m_primary)
        object.__setattr__(self, "capability", capability)
        object.__setattr__(self, "expected_digests", expected_digests)
        object.__setattr__(self, "expected_slot_identity", expected_slot_identity)
        object.__setattr__(self, "_token", _token)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("_ExecutionAuthorization is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("_ExecutionAuthorization is immutable")

    def __copy__(self) -> _ExecutionAuthorization:
        raise LedgerAccessCapabilityError("_ExecutionAuthorization cannot be copied")

    def __deepcopy__(self, memo: Any) -> _ExecutionAuthorization:
        raise LedgerAccessCapabilityError("_ExecutionAuthorization cannot be deep-copied")

    def __reduce__(self) -> Any:
        raise LedgerAccessCapabilityError("_ExecutionAuthorization cannot be pickled")

    def __reduce_ex__(self, protocol: Any) -> Any:
        raise LedgerAccessCapabilityError("_ExecutionAuthorization cannot be pickled")

    def __getstate__(self) -> Any:
        raise LedgerAccessCapabilityError("_ExecutionAuthorization cannot be pickled")

    def __setstate__(self, state: Any) -> None:
        raise LedgerAccessCapabilityError("_ExecutionAuthorization cannot be unpickled")


def _authorize_empirical_execution(
    *,
    access_capability: LedgerAccessCapability,
    expected_digests: PilotIdentityDigests,
    series_by_symbol: Mapping[str, IndexedMarketSeries],
    expected_slot_identity: ExpectedSlotPolicyIdentity = CANONICAL_ML_PILOT01_SLOT_IDENTITY,
) -> _ExecutionAuthorization:
    if not isinstance(expected_digests, PilotIdentityDigests):
        raise LedgerAccessCapabilityError(
            "Empirical execution requires verified PilotIdentityDigests protocol pins"
        )
    verified_cap = verify_access_capability(
        access_capability,
        expected_digests=expected_digests,
        expected_slot_identity=expected_slot_identity,
        verify_live_ledger=True,
    )
    if not isinstance(series_by_symbol, Mapping) or not series_by_symbol:
        raise ResearchError("Empirical execution requires non-empty IndexedMarketSeries mapping")
    for sym, series in series_by_symbol.items():
        if type(series) is not IndexedMarketSeries:
            raise ResearchError(
                f"Empirical execution requires IndexedMarketSeries for {sym!r}, "
                f"got {type(series).__name__!r}"
            )
    auth = _ExecutionAuthorization(
        mode="EMPIRICAL",
        m_primary=int(verified_cap.receipt.m_global_after),
        capability=verified_cap,
        expected_digests=expected_digests,
        expected_slot_identity=expected_slot_identity,
        _token=_EXECUTION_AUTH_TOKEN,
    )
    _ISSUED_EXECUTION_AUTHS.add(auth)
    return auth


def _authorize_synthetic_execution(
    *,
    synthetic_events: SyntheticEventFrame,
    synthetic_series_by_symbol: Mapping[str, SyntheticMarketSeries],
    m_primary: int,
    synthetic_capability: SyntheticLedgerAccessCapability | None = None,
    synthetic_trust_anchor: SyntheticOwnerGrantTrustAnchor | None = None,
    expected_digests: PilotIdentityDigests | None = None,
) -> _ExecutionAuthorization:
    if type(synthetic_events) is not SyntheticEventFrame:
        raise ResearchError(
            "Isolated synthetic pilot requires a sealed SyntheticEventFrame from build_synthetic_event_frame()"
        )
    try:
        frame_tok = object.__getattribute__(synthetic_events, "_token")
    except AttributeError as exc:
        raise ResearchError("Malformed or uninitialized SyntheticEventFrame rejected") from exc
    if frame_tok is not _SYNTHETIC_FRAME_TOKEN or synthetic_events not in _ISSUED_SYNTHETIC_FRAMES:
        raise ResearchError("SyntheticEventFrame provenance check failed (forged/copied)")
    if not isinstance(synthetic_series_by_symbol, Mapping) or not synthetic_series_by_symbol:
        raise ResearchError("Isolated synthetic pilot requires non-empty SyntheticMarketSeries mapping")
    for series in synthetic_series_by_symbol.values():
        _assert_synthetic_series(series)
    df = synthetic_events.frame
    for eid in df["event_id"].tolist():
        _assert_synthetic_event_id(eid)

    resolved_m_primary = int(m_primary)
    if synthetic_capability is not None:
        if synthetic_trust_anchor is None:
            raise LedgerAccessCapabilityError(
                "synthetic_capability verification requires synthetic_trust_anchor"
            )
        verified_syn_cap = verify_synthetic_test_capability(
            synthetic_capability,
            trust_anchor=synthetic_trust_anchor,
            expected_digests=expected_digests,
            verify_live_ledger=True,
        )
        resolved_m_primary = int(verified_syn_cap.receipt.m_global_after)

    auth = _ExecutionAuthorization(
        mode="SYNTHETIC_TEST_ONLY",
        m_primary=resolved_m_primary,
        capability=None,
        expected_digests=None,
        expected_slot_identity=None,
        _token=_EXECUTION_AUTH_TOKEN,
    )
    _ISSUED_EXECUTION_AUTHS.add(auth)
    return auth


# ---------------------------------------------------------------------------
# Private Core Frozen Empirical Pilot Engine (Capability-Gated or Synthetic-Isolated)
# ---------------------------------------------------------------------------


def _execute_frozen_pilot_core(
    *,
    auth: _ExecutionAuthorization,
    events_df: pd.DataFrame,
    series_by_symbol: Mapping[str, IndexedMarketSeries | SyntheticMarketSeries],
    folds: Sequence[FoldSpec] = CANONICAL_FOLDS,
    b2_daily_r: np.ndarray | None = None,
    cross_trial_sr_std: float | None = None,
    run_diagnostics: bool = True,
) -> dict[str, Any]:
    """Private pilot execution core; requires verified _ExecutionAuthorization at lowest shared boundary."""
    if type(auth) is not _ExecutionAuthorization:
        raise LedgerAccessCapabilityError(
            "Direct call to _execute_frozen_pilot_core without verified authorization is forbidden"
        )
    try:
        auth_tok = object.__getattribute__(auth, "_token")
    except AttributeError as exc:
        raise LedgerAccessCapabilityError("Malformed or uninitialized _ExecutionAuthorization") from exc
    if auth_tok is not _EXECUTION_AUTH_TOKEN or auth not in _ISSUED_EXECUTION_AUTHS:
        raise LedgerAccessCapabilityError(
            "Direct call to _execute_frozen_pilot_core with forged/copied authorization is forbidden"
        )
    is_synthetic = auth.mode == "SYNTHETIC_TEST_ONLY"
    if not is_synthetic:
        if auth.mode != "EMPIRICAL" or auth.capability is None or auth.expected_digests is None:
            raise LedgerAccessCapabilityError("Invalid empirical execution authorization context")
        verify_access_capability(
            auth.capability,
            expected_digests=auth.expected_digests,
            expected_slot_identity=auth.expected_slot_identity or CANONICAL_ML_PILOT01_SLOT_IDENTITY,
            verify_live_ledger=False,
        )

    m_primary = auth.m_primary
    elig = events_df.loc[events_df["global_eligible"]].copy().reset_index(drop=True)
    if elig.empty:
        raise ResearchError("No globally eligible candidates supplied to empirical pilot")

    def _replay_one(
        row_dict: Mapping[str, Any],
        sym_series: IndexedMarketSeries | SyntheticMarketSeries,
        *,
        scenario: Any,
        exit_contract_id: str,
    ) -> ReplayedTradeOutcome:
        if is_synthetic:
            return replay_synthetic_candidate(
                row_dict,
                sym_series,  # type: ignore[arg-type]
                scenario=scenario,
                exit_contract_id=exit_contract_id,
            )
        return _replay_single_candidate_impl(
            row_dict,
            sym_series,
            scenario=scenario,
            exit_contract_id=exit_contract_id,
            access_capability=auth.capability,
            expected_digests=auth.expected_digests,
            verify_live_ledger=False,
        )

    def _build_panel(
        trades: Sequence[ReplayedTradeOutcome],
        *,
        start_ms: int,
        end_ms: int,
    ):
        if is_synthetic:
            return build_synthetic_daily_mtm_panel(
                trades,
                series_by_symbol,  # type: ignore[arg-type]
                start_ms=start_ms,
                end_ms=end_ms,
            )
        return _build_daily_mtm_panel_impl(
            trades,
            series_by_symbol,
            start_ms=start_ms,
            end_ms=end_ms,
            access_capability=auth.capability,
            expected_digests=auth.expected_digests,
            verify_live_ledger=False,
        )

    # 1. Replay S1_BASE EXIT_A_FIXED_TB_24H labels for every eligible candidate event
    s1_outcomes: dict[str, ReplayedTradeOutcome] = {}
    for row in elig.to_dict(orient="records"):
        eid = str(row["event_id"])
        sym = str(row["symbol"]).upper()
        s1_outcomes[eid] = _replay_one(
            row,
            series_by_symbol[sym],
            scenario="S1_BASE",
            exit_contract_id=ML02B_PRIMARY_EXIT_ID,
        )

    elig["y_net_r_s1"] = [s1_outcomes[eid].net_r for eid in elig["event_id"].tolist()]
    elig["y_bin_s1"] = (elig["y_net_r_s1"] > 0.0).astype("int64")

    # 2. Evaluate Fold-1 training-only switch rule on A4_PRIMARY_WITH_PARTIAL_A3B
    a4_features = frozen_rung_features(ML02B_PRIMARY_ARM_ID)
    f1_train = elig.loc[elig["train_F1"].astype(bool)].copy()
    if f1_train.empty:
        raise ResearchError("Fold F1 training split is empty")
    f1_enet = fit_enet_fold_model(
        f1_train,
        f1_train["y_net_r_s1"].to_numpy(dtype="float64"),
        a4_features,
    )
    switch_audit = evaluate_fold1_switch_rule(f1_enet)
    active_family = switch_audit["active_primary_estimator"]
    companion_family = switch_audit["companion_diagnostic_estimator"]

    def _fit_family(train_slice: pd.DataFrame, feats: Sequence[str], family: str):
        y_arr = train_slice["y_net_r_s1"].to_numpy(dtype="float64")
        if family == "M_TIER1_ENET_LOGISTIC":
            return fit_enet_fold_model(train_slice, y_arr, feats)
        return fit_ridge_fold_model(train_slice, y_arr, feats)

    # 3. Walk-forward expanding CV across F1..F5 (zero outer validation selection)
    val_rows_list: list[pd.DataFrame] = []
    fold_models_meta: list[dict[str, Any]] = []
    primary_sel_flags: dict[str, bool] = {}
    primary_ev_hats: dict[str, float] = {}
    primary_p_hats: dict[str, float | None] = {}
    c1_sel_flags: dict[str, bool] = {}
    c1_scores: dict[str, float] = {}
    companion_sel_flags: dict[str, bool] = {}
    ablation_sel_flags: dict[str, dict[str, bool]] = {r: {} for r in ("A1", "A2", "A3a")}
    train_base_rates: list[float] = []

    for f_spec in folds:
        tr_col = f"train_{f_spec.fold}"
        va_col = f"val_{f_spec.fold}"
        tr_df = elig.loc[elig[tr_col].astype(bool)].copy()
        va_df = elig.loc[elig[va_col].astype(bool)].copy()
        if tr_df.empty or va_df.empty:
            continue

        model = f1_enet if (f_spec.fold == "F1" and active_family == "M_TIER1_ENET_LOGISTIC") else _fit_family(
            tr_df, a4_features, active_family
        )
        ev_va, p_va, sel_va = model.predict(va_df)
        train_base_rates.append(model.train_pos_rate)

        c1_s, c1_sel, tau_c1 = score_c1_simple_rank(
            tr_df, va_df, target_train_selection_rate=model.train_selection_rate
        )
        eids = va_df["event_id"].tolist()
        for idx, eid in enumerate(eids):
            primary_sel_flags[eid] = bool(sel_va[idx])
            primary_ev_hats[eid] = float(ev_va[idx])
            primary_p_hats[eid] = None if p_va is None else float(p_va[idx])
            c1_sel_flags[eid] = bool(c1_sel[idx])
            c1_scores[eid] = float(c1_s[idx])

        fold_models_meta.append(
            {
                "fold": f_spec.fold,
                "n_train": len(tr_df),
                "n_val": len(va_df),
                "estimator_family": model.estimator_family,
                "hyperparams": model.hyperparams,
                "selected_base_features": list(model.transformer.selected_base_features),
                "interaction_features": list(model.transformer.interaction_features),
                "missingness_flags": list(model.transformer.missingness_flags),
                "nominal_param_count": model.transformer.nominal_param_count,
                "eff_dof": round(model.eff_dof, 4),
                "tau_train": round(model.tau_train, 6),
                "train_selection_rate": round(model.train_selection_rate, 6),
                "val_selection_rate": round(float(np.mean(sel_va)), 6),
                "c1_tau_train": round(tau_c1, 6),
            }
        )

        if run_diagnostics:
            comp_model = _fit_family(tr_df, a4_features, companion_family)
            _, _, comp_sel = comp_model.predict(va_df)
            for idx, eid in enumerate(eids):
                companion_sel_flags[eid] = bool(comp_sel[idx])
            for rung in ("A1", "A2", "A3a"):
                r_model = _fit_family(tr_df, frozen_rung_features(rung), active_family)
                _, _, r_sel = r_model.predict(va_df)
                for idx, eid in enumerate(eids):
                    ablation_sel_flags[rung][eid] = bool(r_sel[idx])

        val_rows_list.append(va_df)

    val_union = pd.concat(val_rows_list, ignore_index=True)
    val_event_ids = val_union["event_id"].tolist()
    val_fold_map = dict(zip(val_event_ids, val_union["val_fold_assigned"].astype(str).tolist(), strict=True))
    regime_map = (
        dict(zip(val_event_ids, val_union["regime_state_code"].tolist(), strict=True))
        if "regime_state_code" in val_union.columns
        else None
    )

    val_start_ms = min(f.val_start_ms for f in folds)
    val_end_ms = max(f.val_end_ms for f in folds)
    m_cons = m_primary + K_DIAGNOSTIC_VARIANTS

    # 4. Evaluate primary arm across S1..S7 + C0 + C1 under downstream SINGLE_POSITION_PER_SYMBOL occupancy
    scenario_summaries: dict[str, Any] = {}
    primary_s1_panel = None
    primary_s1_occ = None
    c0_s1_panel = None
    c1_s1_panel = None

    for sc in FROZEN_SCENARIOS:
        if sc.scenario_id == "S1_BASE":
            sc_outcomes = {eid: s1_outcomes[eid] for eid in val_event_ids}
        else:
            sc_outcomes = {}
            for row in val_union.to_dict(orient="records"):
                eid = str(row["event_id"])
                sym = str(row["symbol"]).upper()
                try:
                    sc_outcomes[eid] = _replay_one(
                        row, series_by_symbol[sym], scenario=sc, exit_contract_id=ML02B_PRIMARY_EXIT_ID
                    )
                except ResearchError:
                    # S7 +5m delay on exact boundary event crossing holdout is skipped cleanly
                    continue

        sc_eids = [eid for eid in val_event_ids if eid in sc_outcomes]
        occ = apply_single_position_per_symbol_occupancy(sc_eids, primary_sel_flags, sc_outcomes)
        panel = _build_panel(
            occ.executed_trades, start_ms=val_start_ms, end_ms=val_end_ms
        )
        summary = summarize_trades_and_panel(
            occ.executed_trades,
            panel,
            m_primary=m_primary,
            m_conservative=m_cons,
            cross_trial_sr_std=cross_trial_sr_std,
        )
        summary["occupancy_blocked_count"] = len(occ.occupancy_blocked_ids)
        scenario_summaries[sc.scenario_id] = summary
        if sc.scenario_id == "S1_BASE":
            primary_s1_panel = panel
            primary_s1_occ = occ

    assert primary_s1_panel is not None and primary_s1_occ is not None

    # C0 (all selected) and C1 (frozen simple rank) on identical S1 raw pool
    c0_flags = {eid: True for eid in val_event_ids}
    s1_val_outcomes = {eid: s1_outcomes[eid] for eid in val_event_ids}
    c0_occ = apply_single_position_per_symbol_occupancy(val_event_ids, c0_flags, s1_val_outcomes)
    c0_s1_panel = _build_panel(
        c0_occ.executed_trades, start_ms=val_start_ms, end_ms=val_end_ms
    )
    c0_summary = summarize_trades_and_panel(
        c0_occ.executed_trades, c0_s1_panel, m_primary=m_primary, m_conservative=m_cons
    )

    c1_occ = apply_single_position_per_symbol_occupancy(val_event_ids, c1_sel_flags, s1_val_outcomes)
    c1_s1_panel = _build_panel(
        c1_occ.executed_trades, start_ms=val_start_ms, end_ms=val_end_ms
    )
    c1_summary = summarize_trades_and_panel(
        c1_occ.executed_trades, c1_s1_panel, m_primary=m_primary, m_conservative=m_cons
    )

    # 5. Paired lifts, block bootstrap, slice diagnostics, calibration & C2 shuffle
    paired_c0 = paired_calendar_block_bootstrap(primary_s1_panel.daily_mtm_r, c0_s1_panel.daily_mtm_r)
    paired_c1 = paired_calendar_block_bootstrap(primary_s1_panel.daily_mtm_r, c1_s1_panel.daily_mtm_r)
    slice_diag = compute_outlier_and_slice_diagnostics(
        primary_s1_occ.executed_trades, val_fold_map, regime_map
    )

    realized_blocks_by_fold: dict[str, set[int]] = {f.fold: set() for f in folds}
    for tr in primary_s1_occ.executed_trades:
        f_id = val_fold_map[tr.event_id]
        realized_blocks_by_fold[f_id].add(global_block_id(tr.entry_open_ms))
    realized_fold_block_counts = {k: len(v) for k, v in realized_blocks_by_fold.items()}

    ev_arr = np.asarray([primary_ev_hats[eid] for eid in val_event_ids], dtype="float64")
    p_arr = (
        np.asarray([primary_p_hats[eid] for eid in val_event_ids], dtype="float64")
        if active_family == "M_TIER1_ENET_LOGISTIC"
        else None
    )
    y_val_s1 = np.asarray([s1_outcomes[eid].net_r for eid in val_event_ids], dtype="float64")
    sel_val_mask = np.asarray([primary_sel_flags[eid] for eid in val_event_ids], dtype=bool)

    calib_diag = compute_calibration_and_ranking_diagnostics(
        estimator_family=active_family,
        ev_hat=ev_arr,
        p_hat=p_arr,
        y_net_r=y_val_s1,
        train_base_rate=float(np.mean(train_base_rates)) if train_base_rates else 0.5,
    )
    c2_diag = run_c2_stratified_shuffle_test(val_union, sel_val_mask, y_val_s1)

    # 6. Rejected candidate retention with counterfactual C0 outcomes
    rejected_records: list[dict[str, Any]] = []
    for eid in val_event_ids:
        reason = primary_s1_occ.rejection_reasons.get(eid)
        if reason is not None:
            tr_c0 = s1_outcomes[eid]
            rejected_records.append(
                {
                    "event_id": eid,
                    "symbol": tr_c0.symbol,
                    "val_fold": val_fold_map[eid],
                    "rejection_reason": reason,
                    "primary_ev_hat": round(primary_ev_hats[eid], 6),
                    "primary_p_hat": None if primary_p_hats[eid] is None else round(primary_p_hats[eid], 6),
                    "counterfactual_c0_net_r_s1": round(tr_c0.net_r, 6),
                }
            )
    rej_below = [r["counterfactual_c0_net_r_s1"] for r in rejected_records if r["rejection_reason"] == "BELOW_THRESHOLD"]
    rej_occ = [r["counterfactual_c0_net_r_s1"] for r in rejected_records if r["rejection_reason"] == "OCCUPANCY_BLOCKED"]
    rejected_summary = {
        "total_rejected_count": len(rejected_records),
        "below_threshold_count": len(rej_below),
        "below_threshold_counterfactual_mean_r": round(float(np.mean(rej_below)), 6) if rej_below else None,
        "occupancy_blocked_count": len(rej_occ),
        "occupancy_blocked_counterfactual_mean_r": round(float(np.mean(rej_occ)), 6) if rej_occ else None,
    }

    # 7. Non-selectable diagnostic arms (A1, A2, A3a, companion estimator, EXIT_B)
    diagnostic_arms: dict[str, Any] = {}
    if run_diagnostics:
        for rung in ("A1", "A2", "A3a"):
            occ_r = apply_single_position_per_symbol_occupancy(
                val_event_ids, ablation_sel_flags[rung], s1_val_outcomes
            )
            pan_r = _build_panel(
                occ_r.executed_trades, start_ms=val_start_ms, end_ms=val_end_ms
            )
            diagnostic_arms[f"{rung}_ablation_non_selectable"] = summarize_trades_and_panel(
                occ_r.executed_trades, pan_r, m_primary=m_primary, m_conservative=m_cons
            )

        occ_comp = apply_single_position_per_symbol_occupancy(
            val_event_ids, companion_sel_flags, s1_val_outcomes
        )
        pan_comp = _build_panel(
            occ_comp.executed_trades, start_ms=val_start_ms, end_ms=val_end_ms
        )
        diagnostic_arms[f"companion_{companion_family}_non_selectable"] = summarize_trades_and_panel(
            occ_comp.executed_trades, pan_comp, m_primary=m_primary, m_conservative=m_cons
        )

        # EXIT_B_STAGED_TRAIL_48H diagnostic on events whose 48h horizon stays within holdout
        exit_b_outcomes: dict[str, ReplayedTradeOutcome] = {}
        for row in val_union.to_dict(orient="records"):
            eid = str(row["event_id"])
            sym = str(row["symbol"]).upper()
            try:
                exit_b_outcomes[eid] = _replay_one(
                    row,
                    series_by_symbol[sym],
                    scenario="S1_BASE",
                    exit_contract_id=ML02B_SECONDARY_DIAG_EXIT_ID,
                )
            except ResearchError:
                continue
        eb_eids = [eid for eid in val_event_ids if eid in exit_b_outcomes]
        occ_eb = apply_single_position_per_symbol_occupancy(eb_eids, primary_sel_flags, exit_b_outcomes)
        pan_eb = _build_panel(
            occ_eb.executed_trades, start_ms=val_start_ms, end_ms=val_end_ms
        )
        diagnostic_arms["EXIT_B_STAGED_TRAIL_48H_non_selectable"] = summarize_trades_and_panel(
            occ_eb.executed_trades, pan_eb, m_primary=m_primary, m_conservative=m_cons
        )

    # 8. Canonical decision table (Layer 1 validity + Layer 2 six economic gates)
    decision = evaluate_canonical_pilot_decision(
        holdout_reads=0,
        identical_raw_pool_parity=True,
        primary_s1_summary=scenario_summaries["S1_BASE"],
        primary_s2_summary=scenario_summaries["S2_FRIC_1_5X"],
        primary_s5_summary=scenario_summaries["S5_ADVERSE_FUNDING_1X"],
        paired_vs_c0=paired_c0,
        paired_vs_c1=paired_c1,
        slice_diagnostics=slice_diag,
        realized_val_fold_active_blocks=realized_fold_block_counts,
        primary_daily_r=primary_s1_panel.daily_mtm_r,
        b2_daily_r=b2_daily_r,
    )

    return {
        "pilot_id": ML02B_PILOT_ID,
        "mechanism_id": ML02B_MECHANISM_ID,
        "primary_arm_id": ML02B_PRIMARY_ARM_ID,
        "model_tier": ML02B_MODEL_TIER,
        "evidence_label": ML02B_EVIDENCE_LABEL,
        "replay_class": ML02B_REPLAY_CLASS,
        "cross_block_72h_disclosure": dict(CROSS_BLOCK_72H_DISCLOSURE),
        "val_candidate_pool_count": len(val_event_ids),
        "fold1_switch_audit": switch_audit,
        "fold_models": fold_models_meta,
        "realized_val_fold_active_blocks": realized_fold_block_counts,
        "primary_scenarios": scenario_summaries,
        "comparators": {
            "C0_UNFILTERED_POOL": c0_summary,
            "C1_SIMPLE_RANK": c1_summary,
            "C2_STRATIFIED_SHUFFLE": c2_diag,
        },
        "paired_lifts": {
            "vs_C0": paired_c0,
            "vs_C1": paired_c1,
        },
        "slice_diagnostics": slice_diag,
        "calibration_and_ranking": calib_diag,
        "rejected_candidate_summary": rejected_summary,
        "diagnostic_arms_non_selectable": diagnostic_arms,
        "decision": decision,
        "daily_mtm_panel": {
            "day_start_ms": list(primary_s1_panel.day_start_ms),
            "primary_s1_daily_mtm_r": [round(float(x), 12) for x in primary_s1_panel.daily_mtm_r.tolist()],
            "c0_s1_daily_mtm_r": [round(float(x), 12) for x in c0_s1_panel.daily_mtm_r.tolist()],
            "c1_s1_daily_mtm_r": [round(float(x), 12) for x in c1_s1_panel.daily_mtm_r.tolist()],
        },
    }


def execute_frozen_pilot_with_capability(
    *,
    events_df: pd.DataFrame,
    series_by_symbol: Mapping[str, IndexedMarketSeries],
    access_capability: LedgerAccessCapability,
    expected_digests: PilotIdentityDigests,
    expected_slot_identity: ExpectedSlotPolicyIdentity = CANONICAL_ML_PILOT01_SLOT_IDENTITY,
    folds: Sequence[FoldSpec] = CANONICAL_FOLDS,
    b2_daily_r: np.ndarray | None = None,
    cross_trial_sr_std: float | None = None,
    run_diagnostics: bool = True,
) -> dict[str, Any]:
    """Execute the frozen ML-PILOT-01 empirical protocol strictly gated by a live-verified capability."""
    auth = _authorize_empirical_execution(
        access_capability=access_capability,
        expected_digests=expected_digests,
        series_by_symbol=series_by_symbol,
        expected_slot_identity=expected_slot_identity,
    )
    return _execute_frozen_pilot_core(
        auth=auth,
        events_df=events_df,
        series_by_symbol=series_by_symbol,
        folds=folds,
        b2_daily_r=b2_daily_r,
        cross_trial_sr_std=cross_trial_sr_std,
        run_diagnostics=run_diagnostics,
    )


def execute_synthetic_pilot_for_tests(
    *,
    synthetic_events: SyntheticEventFrame,
    synthetic_series_by_symbol: Mapping[str, SyntheticMarketSeries],
    m_primary: int = 33,
    synthetic_capability: SyntheticLedgerAccessCapability | None = None,
    synthetic_trust_anchor: SyntheticOwnerGrantTrustAnchor | None = None,
    expected_digests: PilotIdentityDigests | None = None,
    folds: Sequence[FoldSpec] = CANONICAL_FOLDS,
    b2_daily_r: np.ndarray | None = None,
    cross_trial_sr_std: float | None = None,
    run_diagnostics: bool = True,
) -> dict[str, Any]:
    """Isolated synthetic-only pilot entry point for offline tests; rejects all real-source objects."""
    auth = _authorize_synthetic_execution(
        synthetic_events=synthetic_events,
        synthetic_series_by_symbol=synthetic_series_by_symbol,
        m_primary=m_primary,
        synthetic_capability=synthetic_capability,
        synthetic_trust_anchor=synthetic_trust_anchor,
        expected_digests=expected_digests,
    )
    return _execute_frozen_pilot_core(
        auth=auth,
        events_df=synthetic_events.frame,
        series_by_symbol=synthetic_series_by_symbol,
        folds=folds,
        b2_daily_r=b2_daily_r,
        cross_trial_sr_std=cross_trial_sr_std,
        run_diagnostics=run_diagnostics,
    )


def _load_real_events_and_series(
    *,
    feature_store_root: Path | str,
    data03_inventory_path: Path | str,
    access_capability: LedgerAccessCapability,
    expected_digests: PilotIdentityDigests,
) -> tuple[pd.DataFrame, dict[str, IndexedMarketSeries]]:
    """Load pre-cutoff causal features and 5m/mark/funding series strictly via approved readers.

    MUST ONLY be invoked AFTER live-verified ACCESS_GRANTED capability is minted on the trial ledger.
    """
    verify_access_capability(
        access_capability,
        expected_digests=expected_digests,
        expected_slot_identity=CANONICAL_ML_PILOT01_SLOT_IDENTITY,
        verify_live_ledger=True,
    )
    fspec = FeatureAblationSpec()
    f_reader = FeatureStoreReader(feature_store_root, enforce_research_boundary=True)
    proj_1h = list(fspec.projected_1h_columns)
    proj_4h = list(dict.fromkeys(["close_ms", "available_ms", *fspec.a4_regime_4h_asof_raw]))
    proj_1d = list(dict.fromkeys(["close_ms", "available_ms", *fspec.a4_regime_1d_asof_raw]))

    sym_events: list[pd.DataFrame] = []
    for sym in PRIMARY_SYMBOLS:
        df_1h = f_reader.read(
            symbol=sym, frame="1h", venue="binance", market_type="perp",
            start_ms=WARMUP_START_MS, end_ms=HOLDOUT_CUTOFF_MS, columns=proj_1h,
        )
        df_4h = f_reader.read(
            symbol=sym, frame="4h", venue="binance", market_type="perp",
            start_ms=WARMUP_START_MS, end_ms=HOLDOUT_CUTOFF_MS, columns=proj_4h,
        )
        df_1d = f_reader.read(
            symbol=sym, frame="1d", venue="binance", market_type="perp",
            start_ms=WARMUP_START_MS, end_ms=HOLDOUT_CUTOFF_MS, columns=proj_1d,
        )
        res = generate_symbol_candidates(
            df_1h, symbol=sym, feature_spec=fspec, ctx_4h=df_4h, ctx_1d=df_1d
        )
        if not res.events.empty:
            sym_events.append(res.events)

    all_events = assign_fold_eligibility(pd.concat(sym_events, ignore_index=True))

    inv_reader = DataCatalog.from_manifest(
        data03_inventory_path, enforce_research_boundary=True
    )
    series_map: dict[str, IndexedMarketSeries] = {}
    for sym in PRIMARY_SYMBOLS:
        k5 = inv_reader.read(
            PartitionKey("binance", "perp", sym, "klines", "5m"),
            start_ms=WARMUP_START_MS, end_ms=HOLDOUT_CUTOFF_MS,
        ).data
        m5 = inv_reader.read(
            PartitionKey("binance", "perp", sym, "mark_klines", "5m"),
            start_ms=WARMUP_START_MS, end_ms=HOLDOUT_CUTOFF_MS,
        ).data
        fund = inv_reader.read(
            PartitionKey("binance", "perp", sym, "funding", "settlement"),
            start_ms=WARMUP_START_MS, end_ms=HOLDOUT_CUTOFF_MS,
        ).data
        series_map[sym] = IndexedMarketSeries.from_dataframes(
            sym, k5, mark_klines_5m=m5, funding_df=fund, holdout_cutoff_ms=HOLDOUT_CUTOFF_MS
        )

    return all_events, series_map


def run_empirical_pilot_with_ledger_gate(
    *,
    code_commit_sha: str,
    evidence_dir: Path | str,
    prior_ledger_path: Path | str = DEFAULT_PRIOR_LEDGER_PATH,
    feature_store_root: Path | str = DEFAULT_FEATURE_STORE_ROOT,
    data03_inventory_path: Path | str = DEFAULT_DATA03_INVENTORY_PATH,
    prereg_frozen_path: Path | str = DEFAULT_PREREG_FROZEN_PATH,
    candidate_manifest_path: Path | str = DEFAULT_CANDIDATE_MANIFEST_PATH,
    heavy_lock_path: Path | str = DEFAULT_HEAVY_LOCK_PATH,
    owner_auth_ref: str = ML02B_OWNER_AUTH_REF,
    use_heavy_lock: bool = True,
    require_root_lock: bool = True,
) -> dict[str, Any]:
    """Run full pre-outcome verification, fail-closed ledger reservation, and single empirical pilot.

    GUARANTEE: Zero outcome / 5m price / forward-label reads happen BEFORE atomic
    RESERVED -> ACCESS_GRANTED succeeds on an eligible provisioned slot in ``selectable_slot_policy``.
    If no eligible slot exists, writes ``ledger_slot_policy_blocker.json`` and returns HOLD cleanly.
    """
    out_dir = Path(evidence_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Pre-outcome pin & seal verification (zero outcomes read)
    pins = verify_pre_outcome_pins(
        code_commit_sha=code_commit_sha,
        prereg_frozen_path=prereg_frozen_path,
        candidate_manifest_path=candidate_manifest_path,
        feature_store_root=feature_store_root,
        data03_inventory_path=data03_inventory_path,
        prior_ledger_path=prior_ledger_path,
    )
    digests = PilotIdentityDigests(**pins["identity_digests"])

    # 2. Prepare byte-verified working copy of authoritative ledger (never mutate prior sqlite)
    working_ledger_path = out_dir / "trial_ledger_v2_working.sqlite"
    prepare_working_ledger_copy(prior_ledger_path, working_ledger_path)

    # 3. Fail-closed Owner Grant + ledger reservation + capability mint BEFORE any outcome/5m data read
    try:
        capability: LedgerAccessCapability = reserve_and_mint_access_capability(
            working_ledger_path,
            digests=digests,
            expected_slot_identity=CANONICAL_ML_PILOT01_SLOT_IDENTITY,
            owner_auth_ref=owner_auth_ref,
            task_id=ML02B_TASK_ID,
        )
    except (LedgerSlotPolicyBlockerError, OwnerGrantVerificationError) as exc:
        blocker_payload = {
            "task_id": ML02B_TASK_ID,
            "status": "HOLD_BEFORE_OUTCOME",
            "owner_auth_ref": owner_auth_ref,
            "code_commit_sha": code_commit_sha,
            "pre_outcome_pins": pins,
            "blocker": exc.blocker_report,
            "resource_snapshot": sample_resource_snapshot().as_dict(),
        }
        blocker_path = out_dir / "ledger_slot_policy_blocker.json"
        blocker_path.write_text(
            json.dumps(blocker_payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        os.chmod(blocker_path, 0o600)
        return blocker_payload

    receipt = capability.receipt

    # 4. ONLY AFTER ACCESS_GRANTED CAPABILITY MINT: acquire R5 heavy lock, verify MemAvailable/SwapFree/PSI, run once
    resource_log: list[dict[str, Any]] = []
    lock_meta: dict[str, Any] | None = None

    def _run_empirical_body() -> dict[str, Any]:
        snap_start = wait_for_r5_admission()
        resource_log.append({"stage": "start_after_lock", **snap_start.as_dict()})
        events_df, series_map = _load_real_events_and_series(
            feature_store_root=feature_store_root,
            data03_inventory_path=data03_inventory_path,
            access_capability=capability,
            expected_digests=digests,
        )
        snap_loaded = sample_resource_snapshot()
        resource_log.append({"stage": "after_precutoff_load", **snap_loaded.as_dict()})
        res = execute_frozen_pilot_with_capability(
            events_df=events_df,
            series_by_symbol=series_map,
            access_capability=capability,
            expected_digests=digests,
            expected_slot_identity=CANONICAL_ML_PILOT01_SLOT_IDENTITY,
        )
        snap_end = sample_resource_snapshot()
        resource_log.append({"stage": "after_evaluation", **snap_end.as_dict()})
        return res

    if use_heavy_lock:
        with acquire_verified_r5_heavy_lock(
            heavy_lock_path, require_root_owned=require_root_lock
        ) as lock_info:
            lock_meta = lock_info.as_dict()
            pilot_results = _run_empirical_body()
    else:
        pilot_results = _run_empirical_body()

    result_sha256 = canonical_payload_sha256(pilot_results)
    final_receipt = finalize_trial_completed(
        working_ledger_path,
        receipt=receipt,
        result_sha256=result_sha256,
        metrics_summary={
            "disposition": pilot_results["decision"]["disposition"],
            "m_primary": receipt.m_global_after,
            "m_conservative": receipt.m_global_after + K_DIAGNOSTIC_VARIANTS,
            "s1_mean_net_r": str(pilot_results["primary_scenarios"]["S1_BASE"]["mean_net_r"]),
            "s1_sum_net_r": str(pilot_results["primary_scenarios"]["S1_BASE"]["sum_net_r"]),
        },
    )

    full_bundle = {
        "task_id": ML02B_TASK_ID,
        "status": "COMPLETE_PENDING_SOL_QA",
        "owner_auth_ref": owner_auth_ref,
        "pre_outcome_pins": pins,
        "ledger_receipt_access_granted": receipt.as_dict(),
        "ledger_receipt_completed": final_receipt.as_dict(),
        "r5_heavy_lock": lock_meta,
        "resource_log": resource_log,
        "result_sha256": result_sha256,
        "pilot_results": pilot_results,
    }
    res_path = out_dir / "ml02b_empirical_pilot_results.json"
    res_path.write_text(json.dumps(full_bundle, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(res_path, 0o600)
    return full_bundle


__all__ = [
    "SyntheticEventFrame",
    "VerifiedHostLockInfo",
    "acquire_verified_r5_heavy_lock",
    "build_synthetic_event_frame",
    "execute_frozen_pilot_with_capability",
    "execute_synthetic_pilot_for_tests",
    "run_empirical_pilot_with_ledger_gate",
    "verify_pre_outcome_pins",
    "wait_for_r5_admission",
]
