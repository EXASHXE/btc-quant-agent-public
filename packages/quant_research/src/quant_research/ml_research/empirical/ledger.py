"""Strict fail-closed QUANT_RESEARCH_GLOBAL_TRIAL_LEDGER_V2 integration & capability authentication for ML-02B.

Governance invariants enforced unconditionally:
- Never drops, alters, or disables any of the 17 authoritative SQLite triggers (including
  ``selectable_slot_policy_no_insert``).
- Never fabricates or inserts rows into ``selectable_slot_policy``.
- Never hardcodes a trial number (allocates dynamically from live ledger state after exact slot validation).
- Enforces exact full-schema identity matching on ``selectable_slot_policy`` derived from frozen
  preregistration (``slot``, ``study_id``, ``experiment_id``, ``stage``, ``scope``, ``arm_prefix``,
  ``max_hold_ms``, ``envelope_id``, ``risk_hold_ms``) with zero prefix-only, wildcard, partial, or
  legacy fallbacks. Duplicate, ambiguous, mismatched, consumed, or missing slots fail closed.
- NEVER treats arbitrary strings, the public default ``ML02B_OWNER_AUTH_REF``, caller booleans,
  caller-selected SQLite paths, structurally valid synthetic SQLite files, caller-computed hashes,
  or environment flags as proof of Owner authorization.
- Production ``LedgerAccessCapability`` issuance and verification remain **FAIL-CLOSED / DISABLED**
  (``OWNER_GRANT_VERIFIER_NOT_PROVISIONED``) until a genuine Owner-provisioned cryptographic Owner
  Grant trust anchor/verifier is separately provisioned outside caller control.
- Isolated synthetic ledger/grant verification tests run strictly through a separate sealed
  ``SyntheticOwnerGrantTrustAnchor`` and ``SyntheticLedgerAccessCapability`` type that can NEVER
  touch authoritative evidence/data paths and is rejected by EVERY real empirical execution,
  data-loading, and replay boundary.
"""

from __future__ import annotations

import hmac
import os
import secrets
import shutil
import sqlite3
import stat
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any, Self

from ..._common import ResearchError
from ...exp0_admission import (
    canonical_json,
    domain_digest,
    public_key_bytes,
    sign_envelope,
    verify_envelope,
)
from .contracts import (
    CANONICAL_ML_PILOT01_SLOT_IDENTITY,
    DEFAULT_DATA03_INVENTORY_PATH,
    DEFAULT_FEATURE_STORE_ROOT,
    DEFAULT_PRIOR_LEDGER_PATH,
    EXPECTED_PRIOR_LEDGER_SHA256,
    EXPECTED_PRIOR_M_GLOBAL,
    MAX_HOLD_MS,
    ML02B_EVIDENCE_LABEL,
    ML02B_MECHANISM_ID,
    ML02B_OWNER_AUTH_REF,
    ML02B_PILOT_ID,
    ML02B_PRIMARY_ARM_ID,
    ML02B_PRIMARY_EXIT_ID,
    ML02B_STAGE,
    ML02B_TASK_ID,
    ExpectedSlotPolicyIdentity,
    PilotIdentityDigests,
)

# All 17 authoritative immutability and guard triggers in QUANT_RESEARCH_GLOBAL_TRIAL_LEDGER_V2.
REQUIRED_LEDGER_TRIGGERS: frozenset[str] = frozenset(
    {
        "access_audit_log_insert_guard",
        "access_audit_log_no_delete",
        "access_audit_log_no_update",
        "global_trial_runs_immutable_update",
        "global_trial_runs_insert_guard",
        "global_trial_runs_no_delete",
        "global_trial_runs_sync_trial",
        "global_trials_create_initial_run",
        "global_trials_immutable_update",
        "global_trials_insert_guard",
        "global_trials_no_delete",
        "selectable_slot_policy_no_delete",
        "selectable_slot_policy_no_insert",
        "selectable_slot_policy_no_update",
        "stage2a_receipts_no_DELETE",
        "stage2a_receipts_no_INSERT",
        "stage2a_receipts_no_UPDATE",
    }
)

OWNER_GRANT_DOMAIN: str = "QUANT/V15/ML02B/OWNER_GRANT/V1"
OWNER_GRANT_SCHEMA: str = "QUANT_ML02B_OWNER_GRANT_V1"

# Production Owner Grant trust anchor state:
# No genuine Owner-provisioned Ed25519 trust anchor or external attestation verifier exists in this
# repository/runtime. Production capability minting and real empirical execution MUST remain
# FAIL-CLOSED until a separately provisioned genuine verifier is integrated.
OWNER_GRANT_VERIFIER_PROVISIONED: bool = False
PRODUCTION_TRUST_ANCHOR_BLOCKER_CODE: str = "OWNER_GRANT_VERIFIER_NOT_PROVISIONED"
_PRODUCTION_OWNER_GRANT_VERIFIER: None = None

# Strictly separated private mint tokens & process-local HMAC secrets (production vs synthetic tests).
_PRODUCTION_CAPABILITY_MINT_TOKEN: object = object()
_SYNTHETIC_CAPABILITY_MINT_TOKEN: object = object()
_SYNTHETIC_GRANT_MINT_TOKEN: object = object()
_SYNTHETIC_ANCHOR_TOKEN: object = object()
_PRODUCTION_CAPABILITY_SECRET: bytes = secrets.token_bytes(32)
_SYNTHETIC_CAPABILITY_SECRET: bytes = secrets.token_bytes(32)

# Authoritative root prefixes that synthetic test helpers are strictly forbidden from touching.
_FORBIDDEN_SYNTHETIC_LEDGER_ROOTS: tuple[Path, ...] = (
    Path("/root/workspace/quant/evidence").resolve(),
    Path("/root/workspace/quant/data").resolve(),
    DEFAULT_PRIOR_LEDGER_PATH.parent.resolve(),
    DEFAULT_FEATURE_STORE_ROOT.resolve(),
    DEFAULT_DATA03_INVENTORY_PATH.parent.resolve(),
)


@dataclass(slots=True)
class _IssuedCapabilityRecord:
    capability_id: str
    capability_obj: Any
    is_synthetic: bool
    ledger_path: str
    prior_ledger_sha256: str
    ledger_sha256_at_grant: str
    trial_id: str
    run_id: str
    grant_id: str
    grant_sha256: str
    verifier_key_fingerprint: str
    digests: PilotIdentityDigests
    slot_identity: ExpectedSlotPolicyIdentity
    mac: str
    revoked: bool = False


_ISSUED_PRODUCTION_CAPABILITIES: dict[str, _IssuedCapabilityRecord] = {}
_ISSUED_SYNTHETIC_CAPABILITIES: dict[str, _IssuedCapabilityRecord] = {}


def _sha256_file(path: Path) -> str:
    h = sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass(frozen=True, slots=True)
class _PinnedSyntheticLedger:
    """Verified inode/device/link identity for an isolated synthetic test SQLite ledger."""

    raw_path: Path
    resolved_path: Path
    st_dev: int
    st_ino: int
    st_nlink: int


def _collect_protected_ledger_inodes(
    extra_protected_paths: tuple[Path, ...] = (),
) -> frozenset[tuple[int, int]]:
    """Collect (st_dev, st_ino) for authoritative ledger files via metadata stat only (never opens DB)."""
    inodes: set[tuple[int, int]] = set()
    for candidate in (DEFAULT_PRIOR_LEDGER_PATH, *extra_protected_paths):
        try:
            st = os.stat(candidate)
        except OSError:
            continue
        inodes.add((st.st_dev, st.st_ino))
    return frozenset(inodes)


def _assert_path_not_under_forbidden_synthetic_roots(resolved: Path) -> None:
    if resolved == DEFAULT_PRIOR_LEDGER_PATH.resolve():
        raise ResearchError(
            f"Synthetic test ledger helper refuses authoritative ledger path: {resolved}"
        )
    for root in _FORBIDDEN_SYNTHETIC_LEDGER_ROOTS:
        try:
            resolved.relative_to(root)
        except ValueError:
            continue
        raise ResearchError(
            f"Synthetic test ledger helper refuses authoritative workspace path under {root}: {resolved}"
        )


def _assert_not_authoritative_path_for_synthetic(
    path: Path | str,
    *,
    extra_protected_paths: tuple[Path, ...] = (),
) -> _PinnedSyntheticLedger:
    """Reject symlinks, hardlinks (st_nlink != 1), authoritative roots, and protected inodes; pin identity."""
    raw_path = Path(path).expanduser()
    if os.path.islink(raw_path):
        raise ResearchError(f"Synthetic test ledger helper refuses symlink path: {raw_path}")

    resolved = raw_path.resolve()
    _assert_path_not_under_forbidden_synthetic_roots(resolved)

    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(str(raw_path), open_flags)
    except OSError as exc:
        if os.path.islink(raw_path):
            raise ResearchError(
                f"Synthetic test ledger helper refuses symlink path: {raw_path}"
            ) from exc
        raise ResearchError(
            f"Synthetic test ledger helper could not open verified regular file {raw_path}: {exc}"
        ) from exc

    try:
        st_fd = os.fstat(fd)
        if not stat.S_ISREG(st_fd.st_mode):
            raise ResearchError(
                f"Synthetic test ledger helper refuses non-regular file: {raw_path}"
            )
        if st_fd.st_nlink != 1:
            raise ResearchError(
                f"Synthetic test ledger helper refuses hardlinked/unlinked file "
                f"(st_nlink={st_fd.st_nlink}): {raw_path}"
            )
        protected_inodes = _collect_protected_ledger_inodes(extra_protected_paths)
        if (st_fd.st_dev, st_fd.st_ino) in protected_inodes:
            raise ResearchError(
                f"Synthetic test ledger helper refuses file sharing device/inode "
                f"({st_fd.st_dev}, {st_fd.st_ino}) with protected authoritative ledger: {raw_path}"
            )
        st_path = os.lstat(raw_path)
        if stat.S_ISLNK(st_path.st_mode) or not stat.S_ISREG(st_path.st_mode):
            raise ResearchError(
                f"Synthetic test ledger helper detected symlink/non-regular swap at {raw_path}"
            )
        if st_path.st_nlink != 1 or (st_path.st_dev, st_path.st_ino) != (
            st_fd.st_dev,
            st_fd.st_ino,
        ):
            raise ResearchError(
                f"Synthetic test ledger helper detected path/inode mismatch or hardlink race at {raw_path}"
            )
    finally:
        os.close(fd)

    return _PinnedSyntheticLedger(
        raw_path=raw_path,
        resolved_path=resolved,
        st_dev=st_fd.st_dev,
        st_ino=st_fd.st_ino,
        st_nlink=st_fd.st_nlink,
    )


def _verify_pinned_synthetic_identity(
    pinned: _PinnedSyntheticLedger,
    *,
    anchor_fd: int | None = None,
    extra_protected_paths: tuple[Path, ...] = (),
) -> None:
    """Verify the pinned synthetic ledger path has not been replaced, symlinked, or hardlinked (TOCTOU guard)."""
    try:
        st_path = os.lstat(pinned.raw_path)
    except OSError as exc:
        raise ResearchError(
            f"Synthetic test ledger TOCTOU guard failed lstat for {pinned.raw_path}: {exc}"
        ) from exc

    if stat.S_ISLNK(st_path.st_mode) or not stat.S_ISREG(st_path.st_mode):
        raise ResearchError(
            f"Synthetic test ledger TOCTOU guard detected symlink/non-regular replacement: {pinned.raw_path}"
        )
    if st_path.st_nlink != 1:
        raise ResearchError(
            f"Synthetic test ledger TOCTOU guard detected hardlink/unlink "
            f"(st_nlink={st_path.st_nlink}): {pinned.raw_path}"
        )
    if (st_path.st_dev, st_path.st_ino) != (pinned.st_dev, pinned.st_ino):
        raise ResearchError(
            f"Synthetic test ledger TOCTOU guard detected inode replacement at {pinned.raw_path}: "
            f"expected ({pinned.st_dev}, {pinned.st_ino}), got ({st_path.st_dev}, {st_path.st_ino})"
        )
    if (st_path.st_dev, st_path.st_ino) in _collect_protected_ledger_inodes(extra_protected_paths):
        raise ResearchError(
            f"Synthetic test ledger TOCTOU guard matched protected authoritative inode at {pinned.raw_path}"
        )
    _assert_path_not_under_forbidden_synthetic_roots(pinned.raw_path.resolve())

    if anchor_fd is not None:
        st_fd = os.fstat(anchor_fd)
        if (st_fd.st_dev, st_fd.st_ino) != (pinned.st_dev, pinned.st_ino) or st_fd.st_nlink != 1:
            raise ResearchError(
                f"Synthetic test ledger TOCTOU guard detected pinned fd link/inode mutation "
                f"(st_nlink={st_fd.st_nlink}) for {pinned.raw_path}"
            )


def _sha256_file_pinned_synthetic(pinned: _PinnedSyntheticLedger) -> str:
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(str(pinned.raw_path), open_flags)
    except OSError as exc:
        raise ResearchError(
            f"Synthetic test ledger TOCTOU guard could not reopen {pinned.raw_path}: {exc}"
        ) from exc
    try:
        _verify_pinned_synthetic_identity(pinned, anchor_fd=fd)
    except Exception:
        os.close(fd)
        raise
    h = sha256()
    with os.fdopen(fd, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _read_all_from_fd(fd: int) -> bytes:
    os.lseek(fd, 0, os.SEEK_SET)
    chunks: list[bytes] = []
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def _write_all_to_fd(fd: int, payload: bytes) -> None:
    os.lseek(fd, 0, os.SEEK_SET)
    os.ftruncate(fd, 0)
    view = memoryview(payload)
    written = 0
    while written < len(view):
        n = os.write(fd, view[written:])
        if n <= 0:
            raise ResearchError("Short write committing isolated synthetic ledger to anchor fd")
        written += n
    os.fsync(fd)


@contextmanager
def _open_pinned_synthetic_sqlite(
    pinned: _PinnedSyntheticLedger,
    *,
    read_only: bool,
    isolation_level: str | None = "",
    extra_protected_paths: tuple[Path, ...] = (),
    pre_connect_hook: Callable[[Path], None] | None = None,
) -> Iterator[tuple[sqlite3.Connection, int]]:
    """Open SQLite with true FD-bound connection isolation (SQLite NEVER opens pinned.raw_path by name).

    - Read-only: binds directly to ``/proc/self/fd/{anchor_fd}?mode=ro`` (or a private 0700 FD-copied
      stage if ``/proc/self/fd`` is unavailable).
    - Read-write: opens ``anchor_fd`` with ``O_RDWR | O_NOFOLLOW | O_CLOEXEC``, verifies ``st_dev``,
      ``st_ino``, and ``st_nlink == 1``, copies bytes from ``anchor_fd`` into a private ``0700``
      staging directory, runs the entire SQLite connection strictly on the private staged file, and
      commits bytes back exclusively through ``anchor_fd`` only after re-verifying identity.
      An ABA symlink or hardlink swap on ``pinned.raw_path`` during ``sqlite3.connect()`` can never
      redirect SQLite reads or writes to any other file.
    """
    base_mode = os.O_RDONLY if read_only else os.O_RDWR
    open_flags = base_mode | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        anchor_fd = os.open(str(pinned.raw_path), open_flags)
    except OSError as exc:
        raise ResearchError(
            f"Synthetic test ledger TOCTOU guard refused open for {pinned.raw_path}: {exc}"
        ) from exc

    conn: sqlite3.Connection | None = None
    tmp_dir_ctx: tempfile.TemporaryDirectory[str] | None = None
    try:
        _verify_pinned_synthetic_identity(
            pinned, anchor_fd=anchor_fd, extra_protected_paths=extra_protected_paths
        )
        if pre_connect_hook is not None:
            pre_connect_hook(pinned.raw_path)
            _verify_pinned_synthetic_identity(
                pinned, anchor_fd=anchor_fd, extra_protected_paths=extra_protected_paths
            )

        if read_only:
            proc_fd_path = Path(f"/proc/self/fd/{anchor_fd}")
            if proc_fd_path.exists():
                conn = sqlite3.connect(f"file:{proc_fd_path}?mode=ro", uri=True)
            else:
                tmp_dir_ctx = tempfile.TemporaryDirectory(prefix="ml02b_syn_ro_")
                os.chmod(tmp_dir_ctx.name, 0o700)
                stage_path = Path(tmp_dir_ctx.name) / "stage.sqlite"
                stage_path.write_bytes(_read_all_from_fd(anchor_fd))
                os.chmod(stage_path, 0o600)
                conn = sqlite3.connect(f"{stage_path.as_uri()}?mode=ro", uri=True)
            _verify_pinned_synthetic_identity(
                pinned, anchor_fd=anchor_fd, extra_protected_paths=extra_protected_paths
            )
            yield conn, anchor_fd
            return

        # Read-write: isolate SQLite completely inside a private 0700 staging directory fed from anchor_fd.
        tmp_dir_ctx = tempfile.TemporaryDirectory(prefix="ml02b_syn_rw_")
        os.chmod(tmp_dir_ctx.name, 0o700)
        stage_path = Path(tmp_dir_ctx.name) / "stage.sqlite"
        stage_fd = os.open(
            str(stage_path),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0),
            0o600,
        )
        try:
            _write_all_to_fd(stage_fd, _read_all_from_fd(anchor_fd))
        finally:
            os.close(stage_fd)

        conn = sqlite3.connect(str(stage_path), isolation_level=isolation_level)
        _verify_pinned_synthetic_identity(
            pinned, anchor_fd=anchor_fd, extra_protected_paths=extra_protected_paths
        )
        yield conn, anchor_fd

        # Close SQLite connection cleanly to flush rollback journal/WAL into stage_path before FD write-back.
        conn.close()
        conn = None

        # Final identity re-verification before writing committed staged bytes exclusively through anchor_fd.
        _verify_pinned_synthetic_identity(
            pinned, anchor_fd=anchor_fd, extra_protected_paths=extra_protected_paths
        )
        _write_all_to_fd(anchor_fd, stage_path.read_bytes())
    finally:
        if conn is not None:
            conn.close()
        if tmp_dir_ctx is not None:
            tmp_dir_ctx.cleanup()
        os.close(anchor_fd)


@contextmanager
def _connect_ledger_ro(
    resolved: Path,
    pinned_synthetic: _PinnedSyntheticLedger | None = None,
) -> Iterator[sqlite3.Connection]:
    if pinned_synthetic is not None:
        with _open_pinned_synthetic_sqlite(pinned_synthetic, read_only=True) as (conn, _):
            yield conn
        return
    conn = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def _connect_ledger_rw(
    resolved: Path,
    pinned_synthetic: _PinnedSyntheticLedger | None = None,
    *,
    isolation_level: str | None = None,
) -> Iterator[tuple[sqlite3.Connection, int | None]]:
    if pinned_synthetic is not None:
        with _open_pinned_synthetic_sqlite(
            pinned_synthetic, read_only=False, isolation_level=isolation_level
        ) as (conn, anchor_fd):
            yield conn, anchor_fd
        return
    conn = sqlite3.connect(str(resolved), isolation_level=isolation_level)
    try:
        yield conn, None
    finally:
        conn.close()


@dataclass(frozen=True, slots=True)
class SlotPolicyRow:
    """One immutable row from ``selectable_slot_policy``."""

    slot: str
    study_id: str
    experiment_id: str
    stage: str
    scope: str
    arm_prefix: str
    max_hold_ms: int
    envelope_id: str | None
    risk_hold_ms: int | None
    already_consumed: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "slot": self.slot,
            "study_id": self.study_id,
            "experiment_id": self.experiment_id,
            "stage": self.stage,
            "scope": self.scope,
            "arm_prefix": self.arm_prefix,
            "max_hold_ms": self.max_hold_ms,
            "envelope_id": self.envelope_id,
            "risk_hold_ms": self.risk_hold_ms,
            "already_consumed": self.already_consumed,
        }


@dataclass(frozen=True, slots=True)
class LedgerStateSnapshot:
    """Verified read-only snapshot of a Trial Ledger V2 SQLite database."""

    path: str
    sha256: str
    m_global: int
    reserved_upper_bound: int
    completed_counted: int
    aborted_no_access_count: int
    trial_rows: int
    run_rows: int
    integrity_check: str
    foreign_key_violations: int
    triggers_present: tuple[str, ...]
    slot_policies: tuple[SlotPolicyRow, ...]
    existing_trial_ids: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "sha256": self.sha256,
            "m_global": self.m_global,
            "reserved_upper_bound": self.reserved_upper_bound,
            "completed_counted": self.completed_counted,
            "aborted_no_access_count": self.aborted_no_access_count,
            "trial_rows": self.trial_rows,
            "run_rows": self.run_rows,
            "integrity_check": self.integrity_check,
            "foreign_key_violations": self.foreign_key_violations,
            "trigger_count": len(self.triggers_present),
            "triggers_present": list(self.triggers_present),
            "slot_policy_count": len(self.slot_policies),
            "slot_policies": [p.as_dict() for p in self.slot_policies],
        }


@dataclass(frozen=True, slots=True)
class TrialAllocationReceipt:
    """Verified allocation receipt emitted strictly from live ledger state."""

    trial_id: str
    run_id: str
    allocated_sequence: int
    slot: str
    study_id: str
    experiment_id: str
    stage: str
    scope: str
    arm_id: str
    envelope_id: str
    max_hold_ms: int
    risk_hold_ms: int
    owner_auth_ref: str
    state: str
    m_global_before: int
    m_global_after: int
    reserved_upper_bound_after: int
    access_granted_at_ms: int | None
    access_principal: str | None
    result_sha256: str | None
    ledger_sha256_before: str
    ledger_sha256_after: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "trial_id": self.trial_id,
            "run_id": self.run_id,
            "allocated_sequence": self.allocated_sequence,
            "slot": self.slot,
            "study_id": self.study_id,
            "experiment_id": self.experiment_id,
            "stage": self.stage,
            "scope": self.scope,
            "arm_id": self.arm_id,
            "envelope_id": self.envelope_id,
            "max_hold_ms": self.max_hold_ms,
            "risk_hold_ms": self.risk_hold_ms,
            "owner_auth_ref": self.owner_auth_ref,
            "state": self.state,
            "m_global_before": self.m_global_before,
            "m_global_after": self.m_global_after,
            "reserved_upper_bound_after": self.reserved_upper_bound_after,
            "access_granted_at_ms": self.access_granted_at_ms,
            "access_principal": self.access_principal,
            "result_sha256": self.result_sha256,
            "ledger_sha256_before": self.ledger_sha256_before,
            "ledger_sha256_after": self.ledger_sha256_after,
        }


class LedgerSlotPolicyBlockerError(ResearchError):
    """Fail-closed blocker raised BEFORE outcomes when ledger lacks an exact canonical pilot slot."""

    def __init__(self, message: str, *, blocker_report: dict[str, Any]) -> None:
        super().__init__(message)
        self.blocker_report = blocker_report


class LedgerAccessCapabilityError(ResearchError):
    """Fail-closed error raised when empirical access lacks a live-verified ACCESS_GRANTED capability."""


class OwnerGrantVerificationError(LedgerAccessCapabilityError):
    """Fail-closed error raised when a genuine Owner Grant trust anchor or grant proof fails."""

    def __init__(
        self,
        message: str,
        *,
        blocker_code: str = PRODUCTION_TRUST_ANCHOR_BLOCKER_CODE,
        blocker_report: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.blocker_code = blocker_code
        self.blocker_report = blocker_report or {
            "blocker_code": blocker_code,
            "disposition": "HOLD_BEFORE_OUTCOME",
            "outcomes_read": 0,
            "holdout_reads": 0,
            "trials_consumed": 0,
            "reason": message,
        }


# ---------------------------------------------------------------------------
# Sealed Production LedgerAccessCapability (Unforgeable, Non-Copyable, Non-Picklable)
# ---------------------------------------------------------------------------


def _compute_capability_mac(
    secret: bytes,
    *,
    is_synthetic: bool,
    capability_id: str,
    ledger_path: str,
    prior_ledger_sha256: str,
    ledger_sha256_at_grant: str,
    receipt: TrialAllocationReceipt,
    digests: PilotIdentityDigests,
    slot_identity: ExpectedSlotPolicyIdentity,
    grant_id: str,
    grant_sha256: str,
    verifier_key_fingerprint: str,
    minted_at_ms: int,
) -> str:
    payload = canonical_json(
        {
            "capability_class": "SYNTHETIC_TEST_ONLY" if is_synthetic else "PRODUCTION_EMPIRICAL",
            "capability_id": capability_id,
            "ledger_path": ledger_path,
            "prior_ledger_sha256": prior_ledger_sha256,
            "ledger_sha256_at_grant": ledger_sha256_at_grant,
            "trial_id": receipt.trial_id,
            "run_id": receipt.run_id,
            "state": receipt.state,
            "m_global_after": receipt.m_global_after,
            "owner_auth_ref": receipt.owner_auth_ref,
            "access_granted_at_ms": receipt.access_granted_at_ms,
            "access_principal": receipt.access_principal,
            "grant_id": grant_id,
            "grant_sha256": grant_sha256,
            "verifier_key_fingerprint": verifier_key_fingerprint,
            "digests": digests.as_dict(),
            "slot_identity": slot_identity.as_dict(),
            "minted_at_ms": minted_at_ms,
        }
    )
    return hmac.new(secret, payload, sha256).hexdigest()


class LedgerAccessCapability:
    """Sealed production empirical access capability minted ONLY after verified Owner Grant + ACCESS_GRANTED.

    Cannot be directly instantiated, subclassed, mutated, copied, deep-copied, pickled, or forged
    via ``object.__new__``.
    """

    __slots__ = (
        "_mac",
        "_mint_seal",
        "capability_id",
        "digests",
        "grant_id",
        "grant_sha256",
        "ledger_path",
        "ledger_sha256_at_grant",
        "minted_at_ms",
        "prior_ledger_sha256",
        "receipt",
        "slot_identity",
        "verifier_key_fingerprint",
    )

    def __init_subclass__(cls, **kwargs: Any) -> None:
        raise TypeError("LedgerAccessCapability cannot be subclassed")

    def __new__(cls, *args: Any, **kwargs: Any) -> Self:
        if kwargs.get("_mint_token") is not _PRODUCTION_CAPABILITY_MINT_TOKEN:
            raise LedgerAccessCapabilityError(
                "LedgerAccessCapability cannot be directly instantiated; "
                "must be minted exclusively via trusted production reserve_and_mint_access_capability()"
            )
        return super().__new__(cls)

    def __init__(
        self,
        *,
        capability_id: str,
        ledger_path: str,
        prior_ledger_sha256: str,
        ledger_sha256_at_grant: str,
        receipt: TrialAllocationReceipt,
        digests: PilotIdentityDigests,
        slot_identity: ExpectedSlotPolicyIdentity,
        grant_id: str,
        grant_sha256: str,
        verifier_key_fingerprint: str,
        minted_at_ms: int,
        mac: str,
        _mint_token: object = None,
    ) -> None:
        if _mint_token is not _PRODUCTION_CAPABILITY_MINT_TOKEN:
            raise LedgerAccessCapabilityError(
                "LedgerAccessCapability cannot be directly instantiated; "
                "must be minted exclusively via trusted production reserve_and_mint_access_capability()"
            )
        object.__setattr__(self, "capability_id", capability_id)
        object.__setattr__(self, "ledger_path", ledger_path)
        object.__setattr__(self, "prior_ledger_sha256", prior_ledger_sha256)
        object.__setattr__(self, "ledger_sha256_at_grant", ledger_sha256_at_grant)
        object.__setattr__(self, "receipt", receipt)
        object.__setattr__(self, "digests", digests)
        object.__setattr__(self, "slot_identity", slot_identity)
        object.__setattr__(self, "grant_id", grant_id)
        object.__setattr__(self, "grant_sha256", grant_sha256)
        object.__setattr__(self, "verifier_key_fingerprint", verifier_key_fingerprint)
        object.__setattr__(self, "minted_at_ms", minted_at_ms)
        object.__setattr__(self, "_mac", mac)
        object.__setattr__(self, "_mint_seal", _PRODUCTION_CAPABILITY_MINT_TOKEN)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("LedgerAccessCapability is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("LedgerAccessCapability is immutable")

    def __copy__(self) -> LedgerAccessCapability:
        raise LedgerAccessCapabilityError("LedgerAccessCapability cannot be copied")

    def __deepcopy__(self, memo: Any) -> LedgerAccessCapability:
        raise LedgerAccessCapabilityError("LedgerAccessCapability cannot be deep-copied")

    def __reduce__(self) -> Any:
        raise LedgerAccessCapabilityError("LedgerAccessCapability cannot be serialized or pickled")

    def __reduce_ex__(self, protocol: Any) -> Any:
        raise LedgerAccessCapabilityError("LedgerAccessCapability cannot be serialized or pickled")

    def __getstate__(self) -> Any:
        raise LedgerAccessCapabilityError("LedgerAccessCapability cannot be serialized or pickled")

    def __setstate__(self, state: Any) -> None:
        raise LedgerAccessCapabilityError("LedgerAccessCapability cannot be unpickled")

    def as_audit_dict(self) -> dict[str, Any]:
        """Return non-secret audit metadata (excludes internal MAC and mint seal)."""
        return {
            "capability_id": self.capability_id,
            "ledger_path": self.ledger_path,
            "prior_ledger_sha256": self.prior_ledger_sha256,
            "ledger_sha256_at_grant": self.ledger_sha256_at_grant,
            "trial_id": self.receipt.trial_id,
            "run_id": self.receipt.run_id,
            "state": self.receipt.state,
            "grant_id": self.grant_id,
            "grant_sha256": self.grant_sha256,
            "verifier_key_fingerprint": self.verifier_key_fingerprint,
            "minted_at_ms": self.minted_at_ms,
            "slot_identity": self.slot_identity.as_dict(),
            "digests": self.digests.as_dict(),
        }


# ---------------------------------------------------------------------------
# Isolated Synthetic Test-Only Owner Grant Trust Anchor & Capability
# (NEVER accepted by production empirical execution, data-load, or replay paths)
# ---------------------------------------------------------------------------


class SyntheticLedgerAccessCapability:
    """Isolated synthetic test-only capability; REJECTED by all real empirical boundaries.

    Cannot be cast, promoted, subclassed, copied, deep-copied, pickled, mutated, or forged
    via ``object.__new__`` into a production ``LedgerAccessCapability``.
    """

    __slots__ = (
        "_mac",
        "_mint_seal",
        "capability_id",
        "digests",
        "grant_id",
        "grant_sha256",
        "ledger_path",
        "ledger_sha256_at_grant",
        "minted_at_ms",
        "prior_ledger_sha256",
        "receipt",
        "slot_identity",
        "verifier_key_fingerprint",
    )

    def __init_subclass__(cls, **kwargs: Any) -> None:
        raise TypeError("SyntheticLedgerAccessCapability cannot be subclassed")

    def __new__(cls, *args: Any, **kwargs: Any) -> Self:
        if kwargs.get("_mint_token") is not _SYNTHETIC_CAPABILITY_MINT_TOKEN:
            raise LedgerAccessCapabilityError(
                "SyntheticLedgerAccessCapability must be minted via "
                "reserve_and_mint_synthetic_test_capability()"
            )
        return super().__new__(cls)

    def __init__(
        self,
        *,
        capability_id: str,
        ledger_path: str,
        prior_ledger_sha256: str,
        ledger_sha256_at_grant: str,
        receipt: TrialAllocationReceipt,
        digests: PilotIdentityDigests,
        slot_identity: ExpectedSlotPolicyIdentity,
        grant_id: str,
        grant_sha256: str,
        verifier_key_fingerprint: str,
        minted_at_ms: int,
        mac: str,
        _mint_token: object = None,
    ) -> None:
        if _mint_token is not _SYNTHETIC_CAPABILITY_MINT_TOKEN:
            raise LedgerAccessCapabilityError(
                "SyntheticLedgerAccessCapability must be minted via "
                "reserve_and_mint_synthetic_test_capability()"
            )
        object.__setattr__(self, "capability_id", capability_id)
        object.__setattr__(self, "ledger_path", ledger_path)
        object.__setattr__(self, "prior_ledger_sha256", prior_ledger_sha256)
        object.__setattr__(self, "ledger_sha256_at_grant", ledger_sha256_at_grant)
        object.__setattr__(self, "receipt", receipt)
        object.__setattr__(self, "digests", digests)
        object.__setattr__(self, "slot_identity", slot_identity)
        object.__setattr__(self, "grant_id", grant_id)
        object.__setattr__(self, "grant_sha256", grant_sha256)
        object.__setattr__(self, "verifier_key_fingerprint", verifier_key_fingerprint)
        object.__setattr__(self, "minted_at_ms", minted_at_ms)
        object.__setattr__(self, "_mac", mac)
        object.__setattr__(self, "_mint_seal", _SYNTHETIC_CAPABILITY_MINT_TOKEN)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("SyntheticLedgerAccessCapability is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("SyntheticLedgerAccessCapability is immutable")

    def __copy__(self) -> SyntheticLedgerAccessCapability:
        raise LedgerAccessCapabilityError("SyntheticLedgerAccessCapability cannot be copied")

    def __deepcopy__(self, memo: Any) -> SyntheticLedgerAccessCapability:
        raise LedgerAccessCapabilityError("SyntheticLedgerAccessCapability cannot be deep-copied")

    def __reduce__(self) -> Any:
        raise LedgerAccessCapabilityError("SyntheticLedgerAccessCapability cannot be pickled")

    def __reduce_ex__(self, protocol: Any) -> Any:
        raise LedgerAccessCapabilityError("SyntheticLedgerAccessCapability cannot be pickled")

    def __getstate__(self) -> Any:
        raise LedgerAccessCapabilityError("SyntheticLedgerAccessCapability cannot be pickled")

    def __setstate__(self, state: Any) -> None:
        raise LedgerAccessCapabilityError("SyntheticLedgerAccessCapability cannot be unpickled")


@dataclass(frozen=True, slots=True)
class VerifiedOwnerGrant:
    """Verified cryptographic Owner Grant payload bound to exact ledger/slot/protocol pins."""

    grant_id: str
    owner_auth_ref: str
    task_id: str
    slot_identity: ExpectedSlotPolicyIdentity
    expected_prior_ledger_sha256: str
    expected_m_global_before: int
    digests: PilotIdentityDigests
    valid_from_ms: int
    valid_until_ms: int
    single_use: bool
    grant_sha256: str
    verifier_key_fingerprint: str


class SyntheticOwnerGrantTrustAnchor:
    """Ephemeral in-memory Ed25519 trust anchor strictly for isolated synthetic tests.

    Cannot mint production ``LedgerAccessCapability`` or authorize any real empirical execution.
    Exercises the exact Ed25519 signature, expiration, revocation, single-use consumption,
    prior-ledger provenance, slot-identity, and 8-digest verification checks on synthetic fixtures.
    """

    __slots__ = (
        "_anchor_seal",
        "_consumed_grant_ids",
        "_private_key",
        "_public_key",
        "_revoked_grant_ids",
        "key_fingerprint",
    )

    def __init_subclass__(cls, **kwargs: Any) -> None:
        raise TypeError("SyntheticOwnerGrantTrustAnchor cannot be subclassed")

    def __init__(self, *, private_key: bytes, _token: object = None) -> None:
        if _token is not _SYNTHETIC_ANCHOR_TOKEN:
            raise OwnerGrantVerificationError(
                "Use SyntheticOwnerGrantTrustAnchor.create_ephemeral_for_tests()",
                blocker_code="INVALID_SYNTHETIC_ANCHOR_CONSTRUCTION",
            )
        pub = public_key_bytes(private_key)
        object.__setattr__(self, "_private_key", private_key)
        object.__setattr__(self, "_public_key", pub)
        object.__setattr__(self, "key_fingerprint", sha256(pub).hexdigest())
        object.__setattr__(self, "_revoked_grant_ids", set())
        object.__setattr__(self, "_consumed_grant_ids", set())
        object.__setattr__(self, "_anchor_seal", _SYNTHETIC_ANCHOR_TOKEN)

    @classmethod
    def create_ephemeral_for_tests(cls) -> SyntheticOwnerGrantTrustAnchor:
        """Mint an isolated ephemeral Ed25519 test keypair for synthetic verification tests only."""
        return cls(private_key=secrets.token_bytes(32), _token=_SYNTHETIC_ANCHOR_TOKEN)

    def sign_synthetic_owner_grant(
        self,
        *,
        grant_id: str,
        owner_auth_ref: str,
        expected_prior_ledger_sha256: str,
        expected_m_global_before: int,
        digests: PilotIdentityDigests,
        valid_from_ms: int,
        valid_until_ms: int,
        slot_identity: ExpectedSlotPolicyIdentity = CANONICAL_ML_PILOT01_SLOT_IDENTITY,
        task_id: str = ML02B_TASK_ID,
        single_use: bool = True,
    ) -> bytes:
        """Sign a canonical ML-02B Owner Grant Ed25519 envelope using this ephemeral test anchor."""
        body = {
            "schema": OWNER_GRANT_SCHEMA,
            "grant_id": grant_id,
            "owner_auth_ref": owner_auth_ref,
            "task_id": task_id,
            "slot_identity": slot_identity.as_dict(),
            "expected_prior_ledger_sha256": expected_prior_ledger_sha256,
            "expected_m_global_before": expected_m_global_before,
            "digests": digests.as_dict(),
            "valid_from_ms": int(valid_from_ms),
            "valid_until_ms": int(valid_until_ms),
            "single_use": bool(single_use),
        }
        return sign_envelope(OWNER_GRANT_DOMAIN, body, self._private_key)

    def revoke_grant(self, grant_id: str) -> None:
        self._revoked_grant_ids.add(grant_id)

    def is_revoked(self, grant_id: str) -> bool:
        return grant_id in self._revoked_grant_ids

    def is_consumed(self, grant_id: str) -> bool:
        return grant_id in self._consumed_grant_ids

    def mark_consumed(self, grant_id: str) -> None:
        self._consumed_grant_ids.add(grant_id)


def _verify_signed_owner_grant(
    envelope: bytes,
    *,
    public_key: bytes,
    key_fingerprint: str,
    revoked_grant_ids: set[str] | frozenset[str],
    consumed_grant_ids: set[str] | frozenset[str],
    expected_prior_ledger_sha256: str,
    expected_m_global_before: int,
    expected_digests: PilotIdentityDigests,
    expected_slot_identity: ExpectedSlotPolicyIdentity,
    now_ms: int,
    allow_already_consumed: bool = False,
) -> VerifiedOwnerGrant:
    """Cryptographically verify a signed ML-02B Owner Grant envelope against all pins and lifecycle state."""
    if type(envelope) is not bytes or not envelope:
        raise OwnerGrantVerificationError(
            "Owner Grant envelope must be non-empty signed canonical JSON bytes",
            blocker_code="OWNER_GRANT_MISSING_OR_INVALID_TYPE",
        )
    try:
        body = verify_envelope(OWNER_GRANT_DOMAIN, envelope, public_key)
    except ResearchError as exc:
        raise OwnerGrantVerificationError(
            f"Owner Grant Ed25519 signature verification failed: {exc}",
            blocker_code="OWNER_GRANT_INVALID_SIGNATURE",
        ) from exc

    required_keys = {
        "schema",
        "grant_id",
        "owner_auth_ref",
        "task_id",
        "slot_identity",
        "expected_prior_ledger_sha256",
        "expected_m_global_before",
        "digests",
        "valid_from_ms",
        "valid_until_ms",
        "single_use",
    }
    if type(body) is not dict or set(body.keys()) != required_keys:
        raise OwnerGrantVerificationError(
            "Owner Grant body missing required fields or contains unknown fields",
            blocker_code="OWNER_GRANT_SCHEMA_MISMATCH",
        )
    if body["schema"] != OWNER_GRANT_SCHEMA:
        raise OwnerGrantVerificationError(
            f"Unexpected Owner Grant schema: {body['schema']!r}",
            blocker_code="OWNER_GRANT_SCHEMA_MISMATCH",
        )
    grant_id = body["grant_id"]
    owner_auth_ref = body["owner_auth_ref"]
    task_id = body["task_id"]
    for fname, val in (("grant_id", grant_id), ("owner_auth_ref", owner_auth_ref), ("task_id", task_id)):
        if type(val) is not str or not val.strip() or val != val.strip():
            raise OwnerGrantVerificationError(
                f"Invalid Owner Grant field {fname!r}",
                blocker_code="OWNER_GRANT_INVALID_FIELD",
            )
    if grant_id in revoked_grant_ids:
        raise OwnerGrantVerificationError(
            f"Owner Grant {grant_id!r} has been revoked",
            blocker_code="OWNER_GRANT_REVOKED",
        )
    if not allow_already_consumed and grant_id in consumed_grant_ids:
        raise OwnerGrantVerificationError(
            f"Single-use Owner Grant {grant_id!r} has already been consumed",
            blocker_code="OWNER_GRANT_ALREADY_CONSUMED",
        )
    if body["single_use"] is not True:
        raise OwnerGrantVerificationError(
            "Owner Grant must declare single_use=True",
            blocker_code="OWNER_GRANT_NOT_SINGLE_USE",
        )
    valid_from = body["valid_from_ms"]
    valid_until = body["valid_until_ms"]
    if type(valid_from) is not int or type(valid_until) is not int or valid_from >= valid_until:
        raise OwnerGrantVerificationError(
            "Owner Grant has invalid validity window",
            blocker_code="OWNER_GRANT_INVALID_WINDOW",
        )
    if not (valid_from <= int(now_ms) < valid_until):
        raise OwnerGrantVerificationError(
            f"Owner Grant {grant_id!r} is expired or not yet valid at {now_ms}",
            blocker_code="OWNER_GRANT_EXPIRED_OR_NOT_YET_VALID",
        )

    if body["slot_identity"] != expected_slot_identity.as_dict():
        raise OwnerGrantVerificationError(
            "Owner Grant slot_identity does not match canonical ML-PILOT-01 binding",
            blocker_code="OWNER_GRANT_SLOT_MISMATCH",
        )
    if body["digests"] != expected_digests.as_dict():
        raise OwnerGrantVerificationError(
            "Owner Grant protocol/code/data digests do not match expected pins",
            blocker_code="OWNER_GRANT_DIGEST_MISMATCH",
        )
    if body["expected_prior_ledger_sha256"] != expected_prior_ledger_sha256:
        raise OwnerGrantVerificationError(
            "Owner Grant prior ledger SHA-256 does not match live ledger provenance",
            blocker_code="OWNER_GRANT_PRIOR_LEDGER_MISMATCH",
        )
    if body["expected_m_global_before"] != expected_m_global_before:
        raise OwnerGrantVerificationError(
            "Owner Grant expected_m_global_before does not match live ledger M_global",
            blocker_code="OWNER_GRANT_M_GLOBAL_MISMATCH",
        )

    return VerifiedOwnerGrant(
        grant_id=grant_id,
        owner_auth_ref=owner_auth_ref,
        task_id=task_id,
        slot_identity=expected_slot_identity,
        expected_prior_ledger_sha256=expected_prior_ledger_sha256,
        expected_m_global_before=expected_m_global_before,
        digests=expected_digests,
        valid_from_ms=valid_from,
        valid_until_ms=valid_until,
        single_use=True,
        grant_sha256=domain_digest(OWNER_GRANT_DOMAIN, body),
        verifier_key_fingerprint=key_fingerprint,
    )


def read_ledger_state(
    ledger_path: Path | str,
    *,
    _pinned_synthetic: _PinnedSyntheticLedger | None = None,
) -> LedgerStateSnapshot:
    """Inspect a QUANT_RESEARCH_GLOBAL_TRIAL_LEDGER_V2 database strictly read-only."""
    if _pinned_synthetic is not None:
        resolved = _pinned_synthetic.resolved_path
        digest_hex = _sha256_file_pinned_synthetic(_pinned_synthetic)
    else:
        resolved = Path(ledger_path).expanduser().resolve()
        if not resolved.exists() or not resolved.is_file():
            raise ResearchError(f"Trial Ledger V2 SQLite file not found: {resolved}")
        digest_hex = _sha256_file(resolved)

    with _connect_ledger_ro(resolved, _pinned_synthetic) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA trusted_schema=OFF")
        integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
        fk_violations = len(conn.execute("PRAGMA foreign_key_check").fetchall())
        m_global = int(
            conn.execute(
                "SELECT COUNT(*) FROM global_trials "
                "WHERE counts_toward_dsr = 1 AND state IN ('ACCESS_GRANTED', 'COMPLETED')"
            ).fetchone()[0]
        )
        reserved_ub = int(
            conn.execute(
                "SELECT COUNT(*) FROM global_trials "
                "WHERE counts_toward_dsr = 1 AND state IN ('RESERVED', 'ACCESS_GRANTED', 'COMPLETED')"
            ).fetchone()[0]
        )
        completed_counted = int(
            conn.execute(
                "SELECT COUNT(*) FROM global_trials "
                "WHERE counts_toward_dsr = 1 AND state = 'COMPLETED'"
            ).fetchone()[0]
        )
        aborted_cnt = int(
            conn.execute(
                "SELECT COUNT(*) FROM global_trials WHERE state = 'ABORTED_NO_ACCESS'"
            ).fetchone()[0]
        )
        trial_rows = int(conn.execute("SELECT COUNT(*) FROM global_trials").fetchone()[0])
        run_rows = int(conn.execute("SELECT COUNT(*) FROM global_trial_runs").fetchone()[0])
        triggers = tuple(
            sorted(
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger'"
                ).fetchall()
            )
        )
        active_rows = conn.execute(
            "SELECT study_id, slot FROM global_trials "
            "WHERE state IN ('RESERVED', 'ACCESS_GRANTED', 'COMPLETED')"
        ).fetchall()
        active_slots = {(str(r[0]), str(r[1])) for r in active_rows}
        active_slot_names = {str(r[1]) for r in active_rows}
        policies: list[SlotPolicyRow] = []
        for r in conn.execute(
            "SELECT slot, study_id, experiment_id, stage, scope, arm_prefix, "
            "max_hold_ms, envelope_id, risk_hold_ms "
            "FROM selectable_slot_policy ORDER BY study_id, slot, stage, arm_prefix"
        ).fetchall():
            slot, study_id = str(r[0]), str(r[1])
            policies.append(
                SlotPolicyRow(
                    slot=slot,
                    study_id=study_id,
                    experiment_id=str(r[2]),
                    stage=str(r[3]),
                    scope=str(r[4]),
                    arm_prefix=str(r[5]),
                    max_hold_ms=int(r[6]),
                    envelope_id=None if r[7] is None else str(r[7]),
                    risk_hold_ms=None if r[8] is None else int(r[8]),
                    already_consumed=(study_id, slot) in active_slots or slot in active_slot_names,
                )
            )
        trial_ids = tuple(
            str(r[0])
            for r in conn.execute("SELECT trial_id FROM global_trials ORDER BY trial_id").fetchall()
        )

    return LedgerStateSnapshot(
        path=str(resolved),
        sha256=digest_hex,
        m_global=m_global,
        reserved_upper_bound=reserved_ub,
        completed_counted=completed_counted,
        aborted_no_access_count=aborted_cnt,
        trial_rows=trial_rows,
        run_rows=run_rows,
        integrity_check=integrity,
        foreign_key_violations=fk_violations,
        triggers_present=triggers,
        slot_policies=tuple(policies),
        existing_trial_ids=trial_ids,
    )


def validate_authoritative_ledger(
    ledger_path: Path | str,
    *,
    expected_sha256: str | None = EXPECTED_PRIOR_LEDGER_SHA256,
    expected_m_global: int | None = EXPECTED_PRIOR_M_GLOBAL,
    _pinned_synthetic: _PinnedSyntheticLedger | None = None,
) -> LedgerStateSnapshot:
    """Validate integrity, foreign keys, all 17 immutability triggers, and optional hash/count pins."""
    snap = read_ledger_state(ledger_path, _pinned_synthetic=_pinned_synthetic)
    if expected_sha256 is not None and snap.sha256 != expected_sha256:
        raise ResearchError(
            f"Prior ledger SHA-256 mismatch: expected {expected_sha256}, got {snap.sha256}"
        )
    if snap.integrity_check != "ok" or snap.foreign_key_violations != 0:
        raise ResearchError(
            f"Ledger integrity/FK failure: integrity={snap.integrity_check!r}, "
            f"fk_violations={snap.foreign_key_violations}"
        )
    missing_triggers = sorted(REQUIRED_LEDGER_TRIGGERS.difference(snap.triggers_present))
    if missing_triggers:
        raise ResearchError(f"Ledger missing required immutability triggers: {missing_triggers}")
    if expected_m_global is not None and (
        snap.m_global != expected_m_global or snap.reserved_upper_bound != expected_m_global
    ):
        raise ResearchError(
            f"Unexpected ledger M_global/reserved_upper_bound: expected {expected_m_global}/{expected_m_global}, "
            f"got {snap.m_global}/{snap.reserved_upper_bound}"
        )
    return snap


def _validate_expected_slot_identity(identity: ExpectedSlotPolicyIdentity) -> None:
    """Ensure the requested slot identity matches frozen canonical preregistration with no wildcards."""
    if not isinstance(identity, ExpectedSlotPolicyIdentity):
        raise ResearchError(
            f"expected_identity must be ExpectedSlotPolicyIdentity, got {type(identity).__name__}"
        )
    str_fields = {
        "slot": identity.slot,
        "study_id": identity.study_id,
        "experiment_id": identity.experiment_id,
        "stage": identity.stage,
        "scope": identity.scope,
        "arm_prefix": identity.arm_prefix,
        "envelope_id": identity.envelope_id,
    }
    for fname, val in str_fields.items():
        if not isinstance(val, str) or not val.strip() or val != val.strip():
            raise ResearchError(f"Invalid empty/untrimmed slot identity field {fname!r}: {val!r}")
        if any(tok in val for tok in ("*", "%", "?", ";")):
            raise ResearchError(f"Wildcard/forbidden token in slot identity field {fname!r}: {val!r}")
    if identity != CANONICAL_ML_PILOT01_SLOT_IDENTITY:
        raise ResearchError(
            "Non-canonical ML-PILOT-01 slot identity rejected: "
            f"got {identity.as_dict()}, required {CANONICAL_ML_PILOT01_SLOT_IDENTITY.as_dict()}"
        )
    if identity.max_hold_ms != MAX_HOLD_MS or identity.risk_hold_ms != MAX_HOLD_MS:
        raise ResearchError(
            f"Canonical ML-PILOT-01 requires max_hold_ms=risk_hold_ms={MAX_HOLD_MS}"
        )
    if identity.stage != ML02B_STAGE:
        raise ResearchError(f"Canonical ML-PILOT-01 requires stage={ML02B_STAGE!r}")


def _row_matches_exact_identity(
    row: SlotPolicyRow,
    expected: ExpectedSlotPolicyIdentity,
) -> bool:
    """Return True iff EVERY schema column of selectable_slot_policy matches exact equality."""
    return (
        row.slot == expected.slot
        and row.study_id == expected.study_id
        and row.experiment_id == expected.experiment_id
        and row.stage == expected.stage
        and row.scope == expected.scope
        and row.arm_prefix == expected.arm_prefix
        and row.max_hold_ms == expected.max_hold_ms
        and row.envelope_id is not None
        and row.envelope_id == expected.envelope_id
        and row.risk_hold_ms is not None
        and row.risk_hold_ms == expected.risk_hold_ms
    )


def _describe_row_mismatches(
    row: SlotPolicyRow,
    expected: ExpectedSlotPolicyIdentity,
) -> dict[str, dict[str, Any]]:
    diffs: dict[str, dict[str, Any]] = {}
    for field in (
        "slot",
        "study_id",
        "experiment_id",
        "stage",
        "scope",
        "arm_prefix",
        "max_hold_ms",
        "envelope_id",
        "risk_hold_ms",
    ):
        actual = getattr(row, field)
        want = getattr(expected, field)
        if actual != want:
            diffs[field] = {"expected": want, "actual": actual}
    return diffs


def find_eligible_ml_pilot01_slot(
    snap: LedgerStateSnapshot,
    *,
    expected_identity: ExpectedSlotPolicyIdentity = CANONICAL_ML_PILOT01_SLOT_IDENTITY,
) -> SlotPolicyRow:
    """Find the single exact unused canonical ML-PILOT-01 slot in ``selectable_slot_policy`` or fail closed."""
    _validate_expected_slot_identity(expected_identity)

    same_slot_rows = [row for row in snap.slot_policies if row.slot == expected_identity.slot]
    exact_matches = [
        row for row in snap.slot_policies if _row_matches_exact_identity(row, expected_identity)
    ]

    if len(exact_matches) == 1 and len(same_slot_rows) == 1 and not exact_matches[0].already_consumed:
        return exact_matches[0]

    if len(exact_matches) > 1 or len(same_slot_rows) > 1:
        reason = "AMBIGUOUS_OR_DUPLICATE_ML_PILOT_01_SLOT"
    elif len(exact_matches) == 1 and exact_matches[0].already_consumed:
        reason = "SLOT_POLICY_ALREADY_CONSUMED_ML_PILOT_01"
    elif len(same_slot_rows) == 1:
        reason = "SLOT_POLICY_IDENTITY_MISMATCH_ML_PILOT_01"
    else:
        reason = "SLOT_POLICY_MISSING_ELIGIBLE_ML_PILOT_01_SLOT"

    field_mismatches = [
        {"row": r.as_dict(), "mismatched_fields": _describe_row_mismatches(r, expected_identity)}
        for r in same_slot_rows
        if not _row_matches_exact_identity(r, expected_identity)
    ]
    blocker_report = {
        "blocker_code": reason,
        "disposition": "HOLD_BEFORE_OUTCOME",
        "outcomes_read": 0,
        "holdout_reads": 0,
        "trials_consumed": 0,
        "m_global_unchanged": snap.m_global,
        "ledger_path": snap.path,
        "ledger_sha256": snap.sha256,
        "integrity_check": snap.integrity_check,
        "foreign_key_violations": snap.foreign_key_violations,
        "immutable_insert_trigger_present": "selectable_slot_policy_no_insert"
        in snap.triggers_present,
        "triggers_present": list(snap.triggers_present),
        "required_pilot_binding": expected_identity.as_dict(),
        "same_slot_rows": [r.as_dict() for r in same_slot_rows],
        "exact_matching_rows": [m.as_dict() for m in exact_matches],
        "field_mismatches": field_mismatches,
        "existing_selectable_slot_policies": [p.as_dict() for p in snap.slot_policies],
        "governance_rule_enforced": (
            "selectable_slot_policy requires an exact full-schema canonical ML-PILOT-01 row "
            "(slot='ML-PILOT-01', study_id='ML-PILOT-01', experiment_id='VOL_COMPRESSION_RELEASE_POOL_V1', "
            "stage='STAGE_2A_DEV_WF', scope='EXPOSED_DEV_PURGED_CV', "
            "arm_prefix='A4_PRIMARY_WITH_PARTIAL_A3B', max_hold_ms=86400000, "
            "envelope_id='EXIT_A_FIXED_TB_24H', risk_hold_ms=86400000) with zero duplicates and "
            "all 17 immutability triggers intact. No prefix/wildcard/partial/legacy fallback allowed."
        ),
        "required_unblock_action": (
            "Accountable Controller (Sol WEB) / Owner must provision an authoritative ledger "
            "snapshot (or explicit policy-migration authorization) containing the single exact unused "
            "canonical ML-PILOT-01 row in selectable_slot_policy before empirical outcome access."
        ),
    }
    raise LedgerSlotPolicyBlockerError(
        f"{reason}: authoritative ledger {snap.path} (M_global={snap.m_global}) failed exact "
        f"canonical ML-PILOT-01 slot validation (same_slot_rows={len(same_slot_rows)}, "
        f"exact_matches={len(exact_matches)}); all triggers preserved intact and execution halted "
        "BEFORE any outcome read.",
        blocker_report=blocker_report,
    )


def prepare_working_ledger_copy(
    source_ledger_path: Path | str,
    working_copy_path: Path | str,
    *,
    expected_source_sha256: str | None = EXPECTED_PRIOR_LEDGER_SHA256,
    expected_m_global: int | None = EXPECTED_PRIOR_M_GLOBAL,
) -> LedgerStateSnapshot:
    """Create a byte-verified working copy of the authoritative ledger without mutating source."""
    src = Path(source_ledger_path).expanduser().resolve()
    dst = Path(working_copy_path).expanduser().resolve()
    if src == dst:
        raise ResearchError("Working ledger copy path must differ from prior sealed ledger source")
    src_snap = validate_authoritative_ledger(
        src,
        expected_sha256=expected_source_sha256,
        expected_m_global=expected_m_global,
    )
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    os.chmod(dst, 0o600)
    dst_snap = read_ledger_state(dst)
    if dst_snap.sha256 != src_snap.sha256:
        raise ResearchError("Working ledger copy SHA-256 diverged from prior authoritative source")
    return dst_snap


def _derive_arm_id(policy: SlotPolicyRow, expected: ExpectedSlotPolicyIdentity) -> str:
    if policy.arm_prefix != expected.arm_prefix:
        raise ResearchError(
            f"Policy arm_prefix mismatch: got {policy.arm_prefix!r}, expected {expected.arm_prefix!r}"
        )
    return f"{policy.arm_prefix}@1"


def _derive_envelope_binding(
    policy: SlotPolicyRow,
    expected: ExpectedSlotPolicyIdentity,
) -> tuple[str, int]:
    if policy.envelope_id is None or policy.envelope_id != expected.envelope_id:
        raise ResearchError(
            f"Policy envelope_id mismatch/missing: got {policy.envelope_id!r}, "
            f"expected {expected.envelope_id!r}"
        )
    if policy.risk_hold_ms is None or policy.risk_hold_ms != expected.risk_hold_ms:
        raise ResearchError(
            f"Policy risk_hold_ms mismatch/missing: got {policy.risk_hold_ms!r}, "
            f"expected {expected.risk_hold_ms!r}"
        )
    return policy.envelope_id, int(policy.risk_hold_ms)


def _verify_live_access_granted_rows(
    ledger_path: Path,
    *,
    receipt: TrialAllocationReceipt,
    digests: PilotIdentityDigests,
    expected_slot_identity: ExpectedSlotPolicyIdentity,
    _pinned_synthetic: _PinnedSyntheticLedger | None = None,
) -> None:
    """Strictly verify live read-only SQLite tables reflect exact ACCESS_GRANTED trial & run state."""
    with _connect_ledger_ro(ledger_path, _pinned_synthetic) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA trusted_schema=OFF")

        trial_rows = conn.execute(
            """
            SELECT trial_id, initial_run_id, study_id, experiment_id, arm_id, slot,
                   stage, scope, envelope_id, max_hold_ms, risk_hold_ms,
                   admission_sha256, dataset_manifest_sha256, partition_plan_sha256,
                   spec_sha256, wrapper_sha256, exit_sha256, scenario_sha256, code_sha256,
                   owner_auth_ref, counts_toward_dsr, is_historical_baseline,
                   state, access_granted_at_ms, access_principal
            FROM global_trials
            WHERE trial_id = ?
            """,
            (receipt.trial_id,),
        ).fetchall()
        if len(trial_rows) != 1:
            raise LedgerAccessCapabilityError(
                f"Expected exactly 1 global_trials row for {receipt.trial_id!r}, found {len(trial_rows)}"
            )
        t = trial_rows[0]

        run_rows = conn.execute(
            """
            SELECT run_id, trial_id, study_id, experiment_id, arm_id, slot,
                   stage, scope, envelope_id, max_hold_ms, risk_hold_ms,
                   admission_sha256, dataset_manifest_sha256, partition_plan_sha256,
                   spec_sha256, wrapper_sha256, exit_sha256, scenario_sha256, code_sha256,
                   owner_auth_ref, state, access_granted_at_ms, access_principal
            FROM global_trial_runs
            WHERE run_id = ? AND trial_id = ?
            """,
            (receipt.run_id, receipt.trial_id),
        ).fetchall()
        if len(run_rows) != 1:
            raise LedgerAccessCapabilityError(
                f"Expected exactly 1 global_trial_runs row for ({receipt.run_id!r}, {receipt.trial_id!r}), "
                f"found {len(run_rows)}"
            )
        r = run_rows[0]

        policy_rows = conn.execute(
            """
            SELECT slot, study_id, experiment_id, stage, scope, arm_prefix,
                   max_hold_ms, envelope_id, risk_hold_ms
            FROM selectable_slot_policy
            WHERE slot = ?
            """,
            (expected_slot_identity.slot,),
        ).fetchall()

    if len(policy_rows) != 1:
        raise LedgerAccessCapabilityError(
            f"Expected exactly 1 canonical selectable_slot_policy row for {expected_slot_identity.slot!r}, "
            f"found {len(policy_rows)}"
        )
    p = policy_rows[0]
    live_policy = SlotPolicyRow(
        slot=str(p[0]),
        study_id=str(p[1]),
        experiment_id=str(p[2]),
        stage=str(p[3]),
        scope=str(p[4]),
        arm_prefix=str(p[5]),
        max_hold_ms=int(p[6]),
        envelope_id=None if p[7] is None else str(p[7]),
        risk_hold_ms=None if p[8] is None else int(p[8]),
        already_consumed=True,
    )
    if not _row_matches_exact_identity(live_policy, expected_slot_identity):
        raise LedgerAccessCapabilityError(
            "Live selectable_slot_policy row does not match canonical ML-PILOT-01 identity"
        )

    expected_arm_id = f"{expected_slot_identity.arm_prefix}@1"
    expected_trial_tuple = (
        receipt.trial_id,
        receipt.run_id,
        expected_slot_identity.study_id,
        expected_slot_identity.experiment_id,
        expected_arm_id,
        expected_slot_identity.slot,
        expected_slot_identity.stage,
        expected_slot_identity.scope,
        expected_slot_identity.envelope_id,
        expected_slot_identity.max_hold_ms,
        expected_slot_identity.risk_hold_ms,
        digests.admission_sha256,
        digests.dataset_manifest_sha256,
        digests.partition_plan_sha256,
        digests.spec_sha256,
        digests.wrapper_sha256,
        digests.exit_sha256,
        digests.scenario_sha256,
        digests.code_sha256,
        receipt.owner_auth_ref,
        1,
        0,
        "ACCESS_GRANTED",
        receipt.access_granted_at_ms,
        receipt.access_principal,
    )
    if tuple(t) != expected_trial_tuple:
        raise LedgerAccessCapabilityError(
            f"Live global_trials row failed ACCESS_GRANTED/pin/slot verification (live state={t[22]!r})"
        )

    expected_run_tuple = (
        receipt.run_id,
        receipt.trial_id,
        expected_slot_identity.study_id,
        expected_slot_identity.experiment_id,
        expected_arm_id,
        expected_slot_identity.slot,
        expected_slot_identity.stage,
        expected_slot_identity.scope,
        expected_slot_identity.envelope_id,
        expected_slot_identity.max_hold_ms,
        expected_slot_identity.risk_hold_ms,
        digests.admission_sha256,
        digests.dataset_manifest_sha256,
        digests.partition_plan_sha256,
        digests.spec_sha256,
        digests.wrapper_sha256,
        digests.exit_sha256,
        digests.scenario_sha256,
        digests.code_sha256,
        receipt.owner_auth_ref,
        "ACCESS_GRANTED",
        receipt.access_granted_at_ms,
        receipt.access_principal,
    )
    if tuple(r) != expected_run_tuple:
        raise LedgerAccessCapabilityError(
            f"Live global_trial_runs row failed ACCESS_GRANTED/pin/slot verification (live state={r[20]!r})"
        )


def _execute_atomic_ledger_reservation(
    resolved: Path,
    *,
    digests: PilotIdentityDigests,
    expected_slot_identity: ExpectedSlotPolicyIdentity,
    owner_auth_ref: str,
    access_principal: str,
    task_id: str,
    now_ms: int | None,
    grant_access: bool,
    _pinned_synthetic: _PinnedSyntheticLedger | None = None,
) -> TrialAllocationReceipt:
    """Private atomic SQLite reservation helper (caller MUST already have verified genuine grant)."""
    _validate_expected_slot_identity(expected_slot_identity)
    if not owner_auth_ref or not owner_auth_ref.strip():
        raise ResearchError("owner_auth_ref must be a non-empty authorization reference")
    if grant_access and (not access_principal or not access_principal.strip()):
        raise ResearchError("access_principal must be a non-empty principal identifier")

    before = validate_authoritative_ledger(
        resolved, expected_sha256=None, expected_m_global=None, _pinned_synthetic=_pinned_synthetic
    )
    policy = find_eligible_ml_pilot01_slot(before, expected_identity=expected_slot_identity)

    next_seq = before.reserved_upper_bound + 1
    trial_id = f"TRIAL-{next_seq}"
    if trial_id in before.existing_trial_ids:
        trial_id = f"TRIAL-{next_seq}-{policy.slot}"
    arm_id = _derive_arm_id(policy, expected_slot_identity)
    envelope_id, risk_hold_ms = _derive_envelope_binding(policy, expected_slot_identity)
    run_id = f"{task_id}/{arm_id}"
    ts_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)

    initial_summary = canonical_json(
        {
            "allocated_sequence": next_seq,
            "mechanism_id": ML02B_MECHANISM_ID,
            "pilot_id": ML02B_PILOT_ID,
            "primary_arm_id": ML02B_PRIMARY_ARM_ID,
            "status": "ENROLLED_PRE_OUTCOME",
            "task_id": task_id,
        }
    ).decode("utf-8")

    with _connect_ledger_rw(resolved, _pinned_synthetic, isolation_level=None) as (conn, anchor_fd):
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        try:
            if _pinned_synthetic is not None:
                _verify_pinned_synthetic_identity(_pinned_synthetic, anchor_fd=anchor_fd)
            conn.execute(
                """
                INSERT INTO global_trials (
                    trial_id, initial_run_id, study_id, experiment_id, arm_id, slot,
                    stage, scope, envelope_id, max_hold_ms, risk_hold_ms,
                    admission_sha256, dataset_manifest_sha256, partition_plan_sha256,
                    spec_sha256, wrapper_sha256, exit_sha256, scenario_sha256, code_sha256,
                    owner_auth_ref, counts_toward_dsr, is_historical_baseline,
                    state, result_sha256, metrics_summary, created_at_ms,
                    access_granted_at_ms, access_principal, completed_at_ms,
                    aborted_at_ms, abort_reason
                ) VALUES (
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, 1, 0,
                    'RESERVED', NULL, ?, ?,
                    NULL, NULL, NULL,
                    NULL, NULL
                )
                """,
                (
                    trial_id,
                    run_id,
                    policy.study_id,
                    policy.experiment_id,
                    arm_id,
                    policy.slot,
                    policy.stage,
                    policy.scope,
                    envelope_id,
                    policy.max_hold_ms,
                    risk_hold_ms,
                    digests.admission_sha256,
                    digests.dataset_manifest_sha256,
                    digests.partition_plan_sha256,
                    digests.spec_sha256,
                    digests.wrapper_sha256,
                    digests.exit_sha256,
                    digests.scenario_sha256,
                    digests.code_sha256,
                    owner_auth_ref,
                    initial_summary,
                    ts_ms,
                ),
            )
            if grant_access:
                cur = conn.execute(
                    """
                    UPDATE global_trial_runs
                    SET state = 'ACCESS_GRANTED',
                        access_granted_at_ms = ?,
                        access_principal = ?
                    WHERE run_id = ? AND trial_id = ? AND state = 'RESERVED'
                    """,
                    (ts_ms, access_principal, run_id, trial_id),
                )
                if cur.rowcount != 1:
                    raise ResearchError(
                        f"Failed atomic RESERVED -> ACCESS_GRANTED transition for {trial_id}"
                    )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    after = validate_authoritative_ledger(
        resolved, expected_sha256=None, expected_m_global=None, _pinned_synthetic=_pinned_synthetic
    )
    expected_m_after = before.m_global + (1 if grant_access else 0)
    if after.m_global != expected_m_after or after.reserved_upper_bound != before.reserved_upper_bound + 1:
        raise ResearchError(
            f"Ledger transition invariant failed: M_global {before.m_global} -> {after.m_global} "
            f"(expected {expected_m_after}), reserved_ub {before.reserved_upper_bound} -> {after.reserved_upper_bound}"
        )

    return TrialAllocationReceipt(
        trial_id=trial_id,
        run_id=run_id,
        allocated_sequence=next_seq,
        slot=policy.slot,
        study_id=policy.study_id,
        experiment_id=policy.experiment_id,
        stage=policy.stage,
        scope=policy.scope,
        arm_id=arm_id,
        envelope_id=envelope_id,
        max_hold_ms=policy.max_hold_ms,
        risk_hold_ms=risk_hold_ms,
        owner_auth_ref=owner_auth_ref,
        state="ACCESS_GRANTED" if grant_access else "RESERVED",
        m_global_before=before.m_global,
        m_global_after=after.m_global,
        reserved_upper_bound_after=after.reserved_upper_bound,
        access_granted_at_ms=ts_ms if grant_access else None,
        access_principal=access_principal if grant_access else None,
        result_sha256=None,
        ledger_sha256_before=before.sha256,
        ledger_sha256_after=after.sha256,
    )


def _fail_closed_production_trust_anchor(*, action: str) -> OwnerGrantVerificationError:
    msg = (
        f"{PRODUCTION_TRUST_ANCHOR_BLOCKER_CODE}: production {action} is disabled fail-closed. "
        "No genuine Owner-provisioned cryptographic Owner Grant trust anchor/verifier exists in "
        "this architecture. Caller-supplied owner_auth_ref strings, the public default "
        "ML02B_OWNER_AUTH_REF constant, caller booleans, caller-selected SQLite paths, and "
        "synthetic ledgers are NEVER accepted as proof of Owner authorization."
    )
    return OwnerGrantVerificationError(
        msg,
        blocker_code=PRODUCTION_TRUST_ANCHOR_BLOCKER_CODE,
        blocker_report={
            "blocker_code": PRODUCTION_TRUST_ANCHOR_BLOCKER_CODE,
            "disposition": "HOLD_BEFORE_OUTCOME",
            "outcomes_read": 0,
            "holdout_reads": 0,
            "trials_consumed": 0,
            "owner_grant_verifier_provisioned": False,
            "action_blocked": action,
            "required_integration_blocker": (
                "Provision an authentic, non-caller-controlled Owner Grant trust anchor "
                "(immutable Owner-provisioned Ed25519 verification key + signed single-use "
                "ML02B Owner Grant envelope + revocation/consumption registry bound to the "
                "authoritative Trial Ledger V2 snapshot) before enabling production empirical execution."
            ),
        },
    )


# ---------------------------------------------------------------------------
# Production Capability Issuance & Verification (STRICTLY FAIL-CLOSED)
# ---------------------------------------------------------------------------


def reserve_and_grant_access(
    working_ledger_path: Path | str,
    *,
    digests: PilotIdentityDigests,
    expected_slot_identity: ExpectedSlotPolicyIdentity = CANONICAL_ML_PILOT01_SLOT_IDENTITY,
    owner_auth_ref: str = ML02B_OWNER_AUTH_REF,
    access_principal: str = "ML02B-EMPIRICAL-PILOT-RUNNER-AGY-B",
    task_id: str = ML02B_TASK_ID,
    now_ms: int | None = None,
    grant_access: bool = True,
    owner_grant_envelope: bytes | None = None,
) -> TrialAllocationReceipt:
    """Production reservation/grant entry point — FAIL-CLOSED absent genuine Owner Grant verifier.

    Refuses caller-supplied strings, default ML02B_OWNER_AUTH_REF, and caller-selected SQLite files.
    Never touches or mutates SQLite before an authentic Owner Grant trust anchor is provisioned.
    """
    _ = (
        working_ledger_path,
        digests,
        expected_slot_identity,
        owner_auth_ref,
        access_principal,
        task_id,
        now_ms,
        grant_access,
        owner_grant_envelope,
    )
    if not OWNER_GRANT_VERIFIER_PROVISIONED or _PRODUCTION_OWNER_GRANT_VERIFIER is None:
        raise _fail_closed_production_trust_anchor(action="reserve_and_grant_access")
    raise _fail_closed_production_trust_anchor(action="reserve_and_grant_access")


def reserve_and_mint_access_capability(
    working_ledger_path: Path | str,
    *,
    digests: PilotIdentityDigests,
    expected_slot_identity: ExpectedSlotPolicyIdentity = CANONICAL_ML_PILOT01_SLOT_IDENTITY,
    owner_auth_ref: str = ML02B_OWNER_AUTH_REF,
    access_principal: str = "ML02B-EMPIRICAL-PILOT-RUNNER-AGY-B",
    task_id: str = ML02B_TASK_ID,
    now_ms: int | None = None,
    owner_grant_envelope: bytes | None = None,
) -> LedgerAccessCapability:
    """Production LedgerAccessCapability minting — FAIL-CLOSED absent genuine Owner Grant verifier.

    NEVER mints a production capability from a synthetic ledger, caller-selected SQLite path,
    arbitrary owner_auth_ref string, or the public default ML02B_OWNER_AUTH_REF constant.
    """
    _ = (
        working_ledger_path,
        digests,
        expected_slot_identity,
        owner_auth_ref,
        access_principal,
        task_id,
        now_ms,
        owner_grant_envelope,
    )
    if not OWNER_GRANT_VERIFIER_PROVISIONED or _PRODUCTION_OWNER_GRANT_VERIFIER is None:
        raise _fail_closed_production_trust_anchor(action="reserve_and_mint_access_capability")
    raise _fail_closed_production_trust_anchor(action="reserve_and_mint_access_capability")


def _verify_capability_core(
    capability: Any,
    *,
    expected_type: type[Any],
    expected_mint_token: object,
    secret: bytes,
    registry: dict[str, _IssuedCapabilityRecord],
    is_synthetic: bool,
    expected_digests: PilotIdentityDigests | None,
    expected_slot_identity: ExpectedSlotPolicyIdentity,
    verify_live_ledger: bool,
    synthetic_anchor: SyntheticOwnerGrantTrustAnchor | None = None,
    signed_grant_envelope: bytes | None = None,
    now_ms: int | None = None,
) -> Any:
    """Shared strict capability verification enforcing object identity, MAC, grant, and live SQLite."""
    _validate_expected_slot_identity(expected_slot_identity)
    if type(capability) is not expected_type:
        raise LedgerAccessCapabilityError(
            f"Expected exact capability type {expected_type.__name__!r}; "
            f"rejected {type(capability).__name__!r}"
        )

    # Guard against blank/partially-initialized object.__new__ instances
    try:
        mint_seal = object.__getattribute__(capability, "_mint_seal")
        cap_mac = object.__getattribute__(capability, "_mac")
        cap_id = object.__getattribute__(capability, "capability_id")
        ledger_path = object.__getattribute__(capability, "ledger_path")
        prior_ledger_sha256 = object.__getattribute__(capability, "prior_ledger_sha256")
        ledger_sha256_at_grant = object.__getattribute__(capability, "ledger_sha256_at_grant")
        receipt = object.__getattribute__(capability, "receipt")
        digests = object.__getattribute__(capability, "digests")
        slot_identity = object.__getattribute__(capability, "slot_identity")
        grant_id = object.__getattribute__(capability, "grant_id")
        grant_sha256 = object.__getattribute__(capability, "grant_sha256")
        verifier_key_fp = object.__getattribute__(capability, "verifier_key_fingerprint")
        minted_at_ms = object.__getattribute__(capability, "minted_at_ms")
    except AttributeError as exc:
        raise LedgerAccessCapabilityError(
            "Malformed or uninitialized capability object (possible object.__new__ forgery)"
        ) from exc

    if mint_seal is not expected_mint_token:
        raise LedgerAccessCapabilityError("Capability mint seal verification failed")

    if not isinstance(receipt, TrialAllocationReceipt) or not isinstance(digests, PilotIdentityDigests):
        raise LedgerAccessCapabilityError("Capability receipt or digests type invalid")

    expected_mac = _compute_capability_mac(
        secret,
        is_synthetic=is_synthetic,
        capability_id=cap_id,
        ledger_path=ledger_path,
        prior_ledger_sha256=prior_ledger_sha256,
        ledger_sha256_at_grant=ledger_sha256_at_grant,
        receipt=receipt,
        digests=digests,
        slot_identity=slot_identity,
        grant_id=grant_id,
        grant_sha256=grant_sha256,
        verifier_key_fingerprint=verifier_key_fp,
        minted_at_ms=minted_at_ms,
    )
    if type(cap_mac) is not str or not hmac.compare_digest(cap_mac, expected_mac):
        raise LedgerAccessCapabilityError("Capability MAC verification failed")

    record = registry.get(cap_id)
    if record is None:
        raise LedgerAccessCapabilityError(
            "Capability is not registered in this process's trusted grant table"
        )
    # Exact object identity check defeats object.__new__ + attribute-copying, copy, deepcopy, and pickle!
    if record.capability_obj is not capability:
        raise LedgerAccessCapabilityError(
            "Capability object identity does not match minted instance (forged/copied/unpickled)"
        )
    if record.is_synthetic != is_synthetic:
        raise LedgerAccessCapabilityError("Capability provenance class mismatch")
    if record.revoked:
        raise LedgerAccessCapabilityError(
            f"Capability {cap_id[:12]}... has been revoked/finalized"
        )
    if not hmac.compare_digest(record.mac, cap_mac):
        raise LedgerAccessCapabilityError("Capability registry MAC mismatch")
    if (
        record.ledger_path != ledger_path
        or record.prior_ledger_sha256 != prior_ledger_sha256
        or record.ledger_sha256_at_grant != ledger_sha256_at_grant
        or record.trial_id != receipt.trial_id
        or record.run_id != receipt.run_id
        or record.grant_id != grant_id
        or record.grant_sha256 != grant_sha256
        or record.verifier_key_fingerprint != verifier_key_fp
    ):
        raise LedgerAccessCapabilityError("Capability metadata drifted from issued record")

    if receipt.state != "ACCESS_GRANTED":
        raise LedgerAccessCapabilityError(
            f"Capability state must be ACCESS_GRANTED, got {receipt.state!r}"
        )
    if receipt.access_granted_at_ms is None or not receipt.access_principal:
        raise LedgerAccessCapabilityError("Capability missing access_granted timestamp/principal")
    if slot_identity != expected_slot_identity:
        raise LedgerAccessCapabilityError(
            f"Capability slot identity mismatch: {slot_identity.as_dict()}"
        )
    if expected_digests is not None and digests != expected_digests:
        raise LedgerAccessCapabilityError(
            "Capability protocol/data/code digests do not match expected pins"
        )

    if synthetic_anchor is not None:
        if (
            type(synthetic_anchor) is not SyntheticOwnerGrantTrustAnchor
            or getattr(synthetic_anchor, "_anchor_seal", None) is not _SYNTHETIC_ANCHOR_TOKEN
        ):
            raise OwnerGrantVerificationError(
                "Invalid synthetic trust anchor",
                blocker_code="INVALID_SYNTHETIC_ANCHOR",
            )
        if synthetic_anchor.key_fingerprint != verifier_key_fp:
            raise OwnerGrantVerificationError(
                "Capability trust anchor key fingerprint mismatch",
                blocker_code="OWNER_GRANT_ANCHOR_MISMATCH",
            )
        if synthetic_anchor.is_revoked(grant_id):
            raise OwnerGrantVerificationError(
                f"Owner Grant {grant_id!r} was revoked after capability minting",
                blocker_code="OWNER_GRANT_REVOKED",
            )
        if signed_grant_envelope is not None:
            check_ts = int(time.time() * 1000) if now_ms is None else int(now_ms)
            verified_grant = _verify_signed_owner_grant(
                signed_grant_envelope,
                public_key=synthetic_anchor._public_key,
                key_fingerprint=synthetic_anchor.key_fingerprint,
                revoked_grant_ids=synthetic_anchor._revoked_grant_ids,
                consumed_grant_ids=synthetic_anchor._consumed_grant_ids,
                expected_prior_ledger_sha256=prior_ledger_sha256,
                expected_m_global_before=receipt.m_global_before,
                expected_digests=expected_digests or digests,
                expected_slot_identity=expected_slot_identity,
                now_ms=check_ts,
                allow_already_consumed=True,
            )
            if verified_grant.grant_id != grant_id or verified_grant.grant_sha256 != grant_sha256:
                raise OwnerGrantVerificationError(
                    "Capability grant binding does not match supplied signed Owner Grant",
                    blocker_code="OWNER_GRANT_BINDING_MISMATCH",
                )

    if verify_live_ledger:
        pinned_syn: _PinnedSyntheticLedger | None = None
        if is_synthetic:
            pinned_syn = _assert_not_authoritative_path_for_synthetic(Path(ledger_path))
            resolved = pinned_syn.resolved_path
        else:
            resolved = Path(ledger_path).expanduser().resolve()
        try:
            validate_authoritative_ledger(
                resolved,
                expected_sha256=ledger_sha256_at_grant,
                expected_m_global=None,
                _pinned_synthetic=pinned_syn,
            )
        except ResearchError as exc:
            raise LedgerAccessCapabilityError(
                f"Live ledger snapshot verification failed (stale/tampered/missing triggers): {exc}"
            ) from exc
        _verify_live_access_granted_rows(
            resolved,
            receipt=receipt,
            digests=expected_digests or digests,
            expected_slot_identity=expected_slot_identity,
            _pinned_synthetic=pinned_syn,
        )

    return capability


def verify_access_capability(
    capability: Any,
    *,
    expected_digests: PilotIdentityDigests | None = None,
    expected_slot_identity: ExpectedSlotPolicyIdentity = CANONICAL_ML_PILOT01_SLOT_IDENTITY,
    verify_live_ledger: bool = True,
) -> LedgerAccessCapability:
    """Strictly verify a production ``LedgerAccessCapability`` (FAIL-CLOSED absent genuine verifier)."""
    if type(capability) is not LedgerAccessCapability:
        raise LedgerAccessCapabilityError(
            "Real empirical execution requires a production LedgerAccessCapability; "
            f"rejected {type(capability).__name__!r}"
        )
    if not OWNER_GRANT_VERIFIER_PROVISIONED or _PRODUCTION_OWNER_GRANT_VERIFIER is None:
        raise _fail_closed_production_trust_anchor(action="verify_access_capability")
    return _verify_capability_core(
        capability,
        expected_type=LedgerAccessCapability,
        expected_mint_token=_PRODUCTION_CAPABILITY_MINT_TOKEN,
        secret=_PRODUCTION_CAPABILITY_SECRET,
        registry=_ISSUED_PRODUCTION_CAPABILITIES,
        is_synthetic=False,
        expected_digests=expected_digests,
        expected_slot_identity=expected_slot_identity,
        verify_live_ledger=verify_live_ledger,
    )


# ---------------------------------------------------------------------------
# Isolated Synthetic Test-Only Ledger & Capability Helpers
# (Refuse all authoritative paths; NEVER mint production LedgerAccessCapability)
# ---------------------------------------------------------------------------


def reserve_synthetic_ledger_transition_for_tests(
    synthetic_ledger_path: Path | str,
    *,
    trust_anchor: SyntheticOwnerGrantTrustAnchor,
    signed_grant_envelope: bytes,
    digests: PilotIdentityDigests,
    expected_slot_identity: ExpectedSlotPolicyIdentity = CANONICAL_ML_PILOT01_SLOT_IDENTITY,
    access_principal: str = "ML02B-SYNTHETIC-TEST-RUNNER",
    now_ms: int | None = None,
    grant_access: bool = False,
) -> tuple[TrialAllocationReceipt, VerifiedOwnerGrant]:
    """Isolated synthetic-only ledger reservation helper; rejects authoritative paths and unverified grants."""
    if (
        type(trust_anchor) is not SyntheticOwnerGrantTrustAnchor
        or getattr(trust_anchor, "_anchor_seal", None) is not _SYNTHETIC_ANCHOR_TOKEN
    ):
        raise OwnerGrantVerificationError(
            "Synthetic ledger reservation requires a SyntheticOwnerGrantTrustAnchor",
            blocker_code="INVALID_SYNTHETIC_ANCHOR",
        )
    pinned = _assert_not_authoritative_path_for_synthetic(synthetic_ledger_path)
    resolved = pinned.resolved_path
    before = validate_authoritative_ledger(
        resolved, expected_sha256=None, expected_m_global=None, _pinned_synthetic=pinned
    )
    ts_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)

    verified_grant = _verify_signed_owner_grant(
        signed_grant_envelope,
        public_key=trust_anchor._public_key,
        key_fingerprint=trust_anchor.key_fingerprint,
        revoked_grant_ids=trust_anchor._revoked_grant_ids,
        consumed_grant_ids=trust_anchor._consumed_grant_ids,
        expected_prior_ledger_sha256=before.sha256,
        expected_m_global_before=before.m_global,
        expected_digests=digests,
        expected_slot_identity=expected_slot_identity,
        now_ms=ts_ms,
        allow_already_consumed=False,
    )
    receipt = _execute_atomic_ledger_reservation(
        resolved,
        digests=digests,
        expected_slot_identity=expected_slot_identity,
        owner_auth_ref=verified_grant.owner_auth_ref,
        access_principal=access_principal,
        task_id=verified_grant.task_id,
        now_ms=ts_ms,
        grant_access=grant_access,
        _pinned_synthetic=pinned,
    )
    if grant_access:
        trust_anchor.mark_consumed(verified_grant.grant_id)
    return receipt, verified_grant


def reserve_and_mint_synthetic_test_capability(
    synthetic_ledger_path: Path | str,
    *,
    trust_anchor: SyntheticOwnerGrantTrustAnchor,
    signed_grant_envelope: bytes,
    digests: PilotIdentityDigests,
    expected_slot_identity: ExpectedSlotPolicyIdentity = CANONICAL_ML_PILOT01_SLOT_IDENTITY,
    access_principal: str = "ML02B-SYNTHETIC-TEST-RUNNER",
    now_ms: int | None = None,
) -> SyntheticLedgerAccessCapability:
    """Isolated synthetic test path minting ONLY SyntheticLedgerAccessCapability (NEVER production)."""
    pinned = _assert_not_authoritative_path_for_synthetic(synthetic_ledger_path)
    resolved = pinned.resolved_path
    receipt, verified_grant = reserve_synthetic_ledger_transition_for_tests(
        synthetic_ledger_path,
        trust_anchor=trust_anchor,
        signed_grant_envelope=signed_grant_envelope,
        digests=digests,
        expected_slot_identity=expected_slot_identity,
        access_principal=access_principal,
        now_ms=now_ms,
        grant_access=True,
    )
    if receipt.state != "ACCESS_GRANTED" or receipt.access_granted_at_ms is None:
        raise LedgerAccessCapabilityError("Refusing to mint synthetic capability without ACCESS_GRANTED")

    _verify_live_access_granted_rows(
        resolved,
        receipt=receipt,
        digests=digests,
        expected_slot_identity=expected_slot_identity,
        _pinned_synthetic=pinned,
    )

    cap_id = secrets.token_hex(32)
    minted_at_ms = int(receipt.access_granted_at_ms)
    mac = _compute_capability_mac(
        _SYNTHETIC_CAPABILITY_SECRET,
        is_synthetic=True,
        capability_id=cap_id,
        ledger_path=str(resolved),
        prior_ledger_sha256=receipt.ledger_sha256_before,
        ledger_sha256_at_grant=receipt.ledger_sha256_after,
        receipt=receipt,
        digests=digests,
        slot_identity=expected_slot_identity,
        grant_id=verified_grant.grant_id,
        grant_sha256=verified_grant.grant_sha256,
        verifier_key_fingerprint=verified_grant.verifier_key_fingerprint,
        minted_at_ms=minted_at_ms,
    )
    cap = SyntheticLedgerAccessCapability(
        capability_id=cap_id,
        ledger_path=str(resolved),
        prior_ledger_sha256=receipt.ledger_sha256_before,
        ledger_sha256_at_grant=receipt.ledger_sha256_after,
        receipt=receipt,
        digests=digests,
        slot_identity=expected_slot_identity,
        grant_id=verified_grant.grant_id,
        grant_sha256=verified_grant.grant_sha256,
        verifier_key_fingerprint=verified_grant.verifier_key_fingerprint,
        minted_at_ms=minted_at_ms,
        mac=mac,
        _mint_token=_SYNTHETIC_CAPABILITY_MINT_TOKEN,
    )
    _ISSUED_SYNTHETIC_CAPABILITIES[cap_id] = _IssuedCapabilityRecord(
        capability_id=cap_id,
        capability_obj=cap,
        is_synthetic=True,
        ledger_path=str(resolved),
        prior_ledger_sha256=receipt.ledger_sha256_before,
        ledger_sha256_at_grant=receipt.ledger_sha256_after,
        trial_id=receipt.trial_id,
        run_id=receipt.run_id,
        grant_id=verified_grant.grant_id,
        grant_sha256=verified_grant.grant_sha256,
        verifier_key_fingerprint=verified_grant.verifier_key_fingerprint,
        digests=digests,
        slot_identity=expected_slot_identity,
        mac=mac,
        revoked=False,
    )
    return cap


def verify_synthetic_test_capability(
    capability: Any,
    *,
    trust_anchor: SyntheticOwnerGrantTrustAnchor,
    signed_grant_envelope: bytes | None = None,
    expected_digests: PilotIdentityDigests | None = None,
    expected_slot_identity: ExpectedSlotPolicyIdentity = CANONICAL_ML_PILOT01_SLOT_IDENTITY,
    verify_live_ledger: bool = True,
    now_ms: int | None = None,
) -> SyntheticLedgerAccessCapability:
    """Verify an isolated SyntheticLedgerAccessCapability against its synthetic trust anchor and live SQLite."""
    return _verify_capability_core(
        capability,
        expected_type=SyntheticLedgerAccessCapability,
        expected_mint_token=_SYNTHETIC_CAPABILITY_MINT_TOKEN,
        secret=_SYNTHETIC_CAPABILITY_SECRET,
        registry=_ISSUED_SYNTHETIC_CAPABILITIES,
        is_synthetic=True,
        expected_digests=expected_digests,
        expected_slot_identity=expected_slot_identity,
        verify_live_ledger=verify_live_ledger,
        synthetic_anchor=trust_anchor,
        signed_grant_envelope=signed_grant_envelope,
        now_ms=now_ms,
    )


def _revoke_capabilities_for_trial(ledger_path: Path, trial_id: str, run_id: str) -> None:
    resolved_str = str(ledger_path.expanduser().resolve())
    for table in (_ISSUED_PRODUCTION_CAPABILITIES, _ISSUED_SYNTHETIC_CAPABILITIES):
        for rec in table.values():
            if rec.ledger_path == resolved_str and rec.trial_id == trial_id and rec.run_id == run_id:
                rec.revoked = True


def _abort_reserved_no_access_impl(
    resolved: Path,
    *,
    receipt: TrialAllocationReceipt,
    abort_reason: str,
    now_ms: int | None = None,
    _pinned_synthetic: _PinnedSyntheticLedger | None = None,
) -> TrialAllocationReceipt:
    before = validate_authoritative_ledger(
        resolved, expected_sha256=None, expected_m_global=None, _pinned_synthetic=_pinned_synthetic
    )
    ts_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    with _connect_ledger_rw(resolved, _pinned_synthetic, isolation_level=None) as (conn, anchor_fd):
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        try:
            if _pinned_synthetic is not None:
                _verify_pinned_synthetic_identity(_pinned_synthetic, anchor_fd=anchor_fd)
            cur = conn.execute(
                """
                UPDATE global_trial_runs
                SET state = 'ABORTED_NO_ACCESS',
                    aborted_at_ms = ?,
                    abort_reason = ?
                WHERE run_id = ? AND trial_id = ? AND state = 'RESERVED'
                """,
                (ts_ms, abort_reason, receipt.run_id, receipt.trial_id),
            )
            if cur.rowcount != 1:
                raise ResearchError(
                    f"Failed RESERVED -> ABORTED_NO_ACCESS transition for {receipt.trial_id}"
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    _revoke_capabilities_for_trial(resolved, receipt.trial_id, receipt.run_id)
    after = validate_authoritative_ledger(
        resolved, expected_sha256=None, expected_m_global=None, _pinned_synthetic=_pinned_synthetic
    )
    return TrialAllocationReceipt(
        trial_id=receipt.trial_id,
        run_id=receipt.run_id,
        allocated_sequence=receipt.allocated_sequence,
        slot=receipt.slot,
        study_id=receipt.study_id,
        experiment_id=receipt.experiment_id,
        stage=receipt.stage,
        scope=receipt.scope,
        arm_id=receipt.arm_id,
        envelope_id=receipt.envelope_id,
        max_hold_ms=receipt.max_hold_ms,
        risk_hold_ms=receipt.risk_hold_ms,
        owner_auth_ref=receipt.owner_auth_ref,
        state="ABORTED_NO_ACCESS",
        m_global_before=receipt.m_global_before,
        m_global_after=after.m_global,
        reserved_upper_bound_after=after.reserved_upper_bound,
        access_granted_at_ms=None,
        access_principal=None,
        result_sha256=None,
        ledger_sha256_before=before.sha256,
        ledger_sha256_after=after.sha256,
    )


def _finalize_trial_completed_impl(
    resolved: Path,
    *,
    receipt: TrialAllocationReceipt,
    result_sha256: str,
    metrics_summary: dict[str, Any],
    now_ms: int | None = None,
    _pinned_synthetic: _PinnedSyntheticLedger | None = None,
) -> TrialAllocationReceipt:
    before = validate_authoritative_ledger(
        resolved, expected_sha256=None, expected_m_global=None, _pinned_synthetic=_pinned_synthetic
    )
    ts_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    summary_text = canonical_json(metrics_summary).decode("utf-8")

    with _connect_ledger_rw(resolved, _pinned_synthetic, isolation_level=None) as (conn, anchor_fd):
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        try:
            if _pinned_synthetic is not None:
                _verify_pinned_synthetic_identity(_pinned_synthetic, anchor_fd=anchor_fd)
            cur = conn.execute(
                """
                UPDATE global_trial_runs
                SET state = 'COMPLETED',
                    result_sha256 = ?,
                    metrics_summary = ?,
                    completed_at_ms = ?
                WHERE run_id = ? AND trial_id = ? AND state = 'ACCESS_GRANTED'
                """,
                (result_sha256, summary_text, ts_ms, receipt.run_id, receipt.trial_id),
            )
            if cur.rowcount != 1:
                raise ResearchError(
                    f"Failed ACCESS_GRANTED -> COMPLETED transition for {receipt.trial_id}"
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    _revoke_capabilities_for_trial(resolved, receipt.trial_id, receipt.run_id)
    after = validate_authoritative_ledger(
        resolved, expected_sha256=None, expected_m_global=None, _pinned_synthetic=_pinned_synthetic
    )
    return TrialAllocationReceipt(
        trial_id=receipt.trial_id,
        run_id=receipt.run_id,
        allocated_sequence=receipt.allocated_sequence,
        slot=receipt.slot,
        study_id=receipt.study_id,
        experiment_id=receipt.experiment_id,
        stage=receipt.stage,
        scope=receipt.scope,
        arm_id=receipt.arm_id,
        envelope_id=receipt.envelope_id,
        max_hold_ms=receipt.max_hold_ms,
        risk_hold_ms=receipt.risk_hold_ms,
        owner_auth_ref=receipt.owner_auth_ref,
        state="COMPLETED",
        m_global_before=receipt.m_global_before,
        m_global_after=after.m_global,
        reserved_upper_bound_after=after.reserved_upper_bound,
        access_granted_at_ms=receipt.access_granted_at_ms,
        access_principal=receipt.access_principal,
        result_sha256=result_sha256,
        ledger_sha256_before=before.sha256,
        ledger_sha256_after=after.sha256,
    )


def abort_reserved_no_access(
    working_ledger_path: Path | str,
    *,
    receipt: TrialAllocationReceipt,
    abort_reason: str,
    now_ms: int | None = None,
) -> TrialAllocationReceipt:
    """Production RESERVED -> ABORTED_NO_ACCESS transition — FAIL-CLOSED absent genuine verifier."""
    _ = (working_ledger_path, receipt, abort_reason, now_ms)
    if not OWNER_GRANT_VERIFIER_PROVISIONED or _PRODUCTION_OWNER_GRANT_VERIFIER is None:
        raise _fail_closed_production_trust_anchor(action="abort_reserved_no_access")
    raise _fail_closed_production_trust_anchor(action="abort_reserved_no_access")


def finalize_trial_completed(
    working_ledger_path: Path | str,
    *,
    receipt: TrialAllocationReceipt,
    result_sha256: str,
    metrics_summary: dict[str, Any],
    now_ms: int | None = None,
) -> TrialAllocationReceipt:
    """Production ACCESS_GRANTED -> COMPLETED transition — FAIL-CLOSED absent genuine verifier."""
    _ = (working_ledger_path, receipt, result_sha256, metrics_summary, now_ms)
    if not OWNER_GRANT_VERIFIER_PROVISIONED or _PRODUCTION_OWNER_GRANT_VERIFIER is None:
        raise _fail_closed_production_trust_anchor(action="finalize_trial_completed")
    raise _fail_closed_production_trust_anchor(action="finalize_trial_completed")


def abort_synthetic_reserved_no_access_for_tests(
    synthetic_ledger_path: Path | str,
    *,
    receipt: TrialAllocationReceipt,
    abort_reason: str,
    now_ms: int | None = None,
) -> TrialAllocationReceipt:
    """Isolated synthetic test-only RESERVED -> ABORTED_NO_ACCESS helper; refuses authoritative paths."""
    pinned = _assert_not_authoritative_path_for_synthetic(synthetic_ledger_path)
    return _abort_reserved_no_access_impl(
        pinned.resolved_path,
        receipt=receipt,
        abort_reason=abort_reason,
        now_ms=now_ms,
        _pinned_synthetic=pinned,
    )


def finalize_synthetic_trial_completed_for_tests(
    synthetic_ledger_path: Path | str,
    *,
    receipt: TrialAllocationReceipt,
    result_sha256: str,
    metrics_summary: dict[str, Any],
    now_ms: int | None = None,
) -> TrialAllocationReceipt:
    """Isolated synthetic test-only ACCESS_GRANTED -> COMPLETED helper; refuses authoritative paths."""
    pinned = _assert_not_authoritative_path_for_synthetic(synthetic_ledger_path)
    return _finalize_trial_completed_impl(
        pinned.resolved_path,
        receipt=receipt,
        result_sha256=result_sha256,
        metrics_summary=metrics_summary,
        now_ms=now_ms,
        _pinned_synthetic=pinned,
    )


__all__ = [
    "CANONICAL_ML_PILOT01_SLOT_IDENTITY",
    "ML02B_EVIDENCE_LABEL",
    "ML02B_PRIMARY_EXIT_ID",
    "ML02B_STAGE",
    "OWNER_GRANT_DOMAIN",
    "OWNER_GRANT_SCHEMA",
    "OWNER_GRANT_VERIFIER_PROVISIONED",
    "PRODUCTION_TRUST_ANCHOR_BLOCKER_CODE",
    "REQUIRED_LEDGER_TRIGGERS",
    "ExpectedSlotPolicyIdentity",
    "LedgerAccessCapability",
    "LedgerAccessCapabilityError",
    "LedgerSlotPolicyBlockerError",
    "LedgerStateSnapshot",
    "OwnerGrantVerificationError",
    "SlotPolicyRow",
    "SyntheticLedgerAccessCapability",
    "SyntheticOwnerGrantTrustAnchor",
    "TrialAllocationReceipt",
    "VerifiedOwnerGrant",
    "abort_reserved_no_access",
    "abort_synthetic_reserved_no_access_for_tests",
    "finalize_synthetic_trial_completed_for_tests",
    "finalize_trial_completed",
    "find_eligible_ml_pilot01_slot",
    "prepare_working_ledger_copy",
    "read_ledger_state",
    "reserve_and_grant_access",
    "reserve_and_mint_access_capability",
    "reserve_and_mint_synthetic_test_capability",
    "reserve_synthetic_ledger_transition_for_tests",
    "validate_authoritative_ledger",
    "verify_access_capability",
    "verify_synthetic_test_capability",
]
