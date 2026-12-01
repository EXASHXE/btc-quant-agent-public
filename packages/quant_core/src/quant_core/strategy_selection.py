"""Strict versioned strategy selection, atomic approval binding, and cycle-boundary reload.

S9-B guarantees:
- Safe regular-file reads (O_NOFOLLOW directory walk, owner/mode/nlink/TOCTOU checks).
- Strict JSON decoding (no duplicate keys, no NaN/Infinity, no binary floats).
- Absent selection cleanly uses frozen B2@1 default (unless bound by an approval).
- Explicit malformed or mismatched config/approval NEVER activates and NEVER silently
  falls back to default B2; last accepted identity remains auditable.
- Mutable rule parameter overrides in selection config are forbidden (rule changes
  MUST create a new immutable catalog spec entry).
- Generation atomic publish (fsync temp + os.replace + parent fsync) takes effect
  strictly at cycle boundary snapshots.
"""

from __future__ import annotations

import errno
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .strategy_b2_adapter import B2_STRATEGY_SPEC, B2_VERSION
from .strategy_catalog import DEFAULT_STRATEGY_CATALOG, StrategyCatalog
from .strategy_contracts import (
    CONFLICT_POLICIES,
    JOURNAL_LANES,
    StrategyContractError,
    StrategyIdentity,
    canonical_encode,
    canonical_sha256,
    freeze_value,
    require_exact_int,
    require_sha256,
    require_strategy_id,
    require_symbol,
    require_version,
)

SELECTION_SCHEMA = "QUANT_STRATEGY_SELECTION_V1"
APPROVAL_SCHEMA = "QUANT_STRATEGY_APPROVAL_V1"
CYCLE_BOUNDARY_SCHEMA = "QUANT_S9_CYCLE_BOUNDARY_IDENTITY_V1"
RECOVERY_IDENTITY_SCHEMA = "QUANT_S9_RECOVERY_IDENTITY_V1"
FINAL_PUBLICATION_GUARD_SCHEMA = "QUANT_S9_FINAL_PUBLICATION_APPROVAL_V1"
MAX_SELECTION_BYTES = 65_536
MAX_BOUND_FILE_BYTES = 1_048_576

MID_CYCLE_GUARD_CLASSIFICATIONS: frozenset[str] = frozenset(
    {
        "UNCHANGED",
        "NEXT_GENERATION_PENDING",
        "APPROVAL_REVOKED",
        "APPROVAL_EXPIRED",
        "UNAUTHORIZED_STORAGE_DRIFT",
        "STORAGE_CORRUPTION",
        "TRANSIENT_FAILURE",
    }
)
TRANSIENT_OS_ERRNOS: frozenset[int] = frozenset(
    {
        errno.EIO,
        errno.EAGAIN,
        errno.EWOULDBLOCK,
        errno.EBUSY,
        errno.EMFILE,
        errno.ENFILE,
        errno.ETIMEDOUT,
        errno.EINTR,
    }
)
_APPROVAL_REVOKED_CODES: frozenset[str] = frozenset(
    {"APPROVAL_REVOKED_OR_INVALID", "APPROVAL_FILE_MISSING_MID_CYCLE"}
)
_APPROVAL_EXPIRED_CODES: frozenset[str] = frozenset({"APPROVAL_EXPIRED_OR_NOT_YET_VALID"})
_TRANSIENT_FAILURE_CODES: frozenset[str] = frozenset({"TRANSIENT_STORAGE_IO_ERROR"})
_STORAGE_CORRUPTION_CODES: frozenset[str] = frozenset(
    {
        "MALFORMED_JSON",
        "DUPLICATE_JSON_KEY",
        "INVALID_JSON_CONSTANT",
        "BINARY_FLOAT_FORBIDDEN",
        "JSON_OBJECT_REQUIRED",
        "INVALID_JSON_KEY",
        "EMPTY_FILE",
        "FILE_TOO_LARGE",
        "NON_REGULAR_FILE",
        "HARDLINK_FORBIDDEN",
        "UNSAFE_FILE_OWNER",
        "UNSAFE_FILE_PERMISSIONS",
        "OWNER_ONLY_MODE_REQUIRED",
        "UNSAFE_PARENT_OWNER",
        "UNSAFE_PARENT_PERMISSIONS",
        "CONCURRENT_FILE_MUTATION",
        "INVALID_SELECTION_SCHEMA",
        "MISSING_SELECTION_KEY",
        "UNKNOWN_SELECTION_KEY",
        "INVALID_SELECTION_ID",
        "INVALID_CONFLICT_POLICY",
        "INVALID_APPROVAL_SCHEMA",
        "MISSING_APPROVAL_KEY",
        "UNKNOWN_APPROVAL_KEY",
        "INVALID_APPROVAL_ID",
        "INVALID_UTC_TIMESTAMP",
        "INVALID_APPROVAL_WINDOW",
        "INVALID_APPROVED_DESTINATION",
        "INVALID_SLOT_TYPE",
        "INVALID_DRAIN_LIST",
        "INVALID_SHADOW_LIST",
        "DUPLICATE_STRATEGY_IN_SELECTION",
    }
)

SELECTION_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
DESTINATION_RE = re.compile(r"\A[A-Za-z0-9_.:-]{1,128}\Z")
_SECRET_PREFIXES = ("cli_", "sk-", "t-")
_SECRET_SUBSTRINGS = ("secret", "token", "bearer", "password", "apikey", "api_key")

SELECTION_REQUIRED_KEYS: frozenset[str] = frozenset(
    {
        "schema",
        "selection_id",
        "generation",
        "conflict_policy",
        "eligible",
        "drain",
        "shadow",
        "previous_selection_sha256",
    }
)
SLOT_REQUIRED_KEYS: frozenset[str] = frozenset(
    {"strategy_id", "version", "spec_sha256", "code_sha256", "observation_mode", "symbols"}
)
SLOT_OPTIONAL_KEYS: frozenset[str] = frozenset({"parameters_sha256", "dependency_sha256"})
DRAIN_SLOT_REQUIRED_KEYS: frozenset[str] = SLOT_REQUIRED_KEYS | frozenset({"lane"})
FORBIDDEN_MUTABLE_PARAM_KEYS: frozenset[str] = frozenset(
    {"parameters", "params", "param_overrides", "overrides", "policy_overrides"}
)

APPROVAL_REQUIRED_KEYS: frozenset[str] = frozenset(
    {
        "schema",
        "approval_id",
        "config_sha256",
        "strategy_selection_sha256",
        "strategy_selection_canonical_sha256",
        "release_manifest_sha256",
        "feishu_config_sha256",
        "approved_destination",
        "valid_from_utc",
        "valid_until_utc",
        "revoked",
    }
)
APPROVAL_OPTIONAL_KEYS: frozenset[str] = frozenset({"approved_by", "approved_at_utc", "note"})


class SelectionError(StrategyContractError):
    """Typed fail-closed error for selection, approval, or atomic reload failures."""


def _fail(code: str, detail: str = "") -> SelectionError:
    return SelectionError(code, detail)


def _reject_constant(token: str) -> None:
    raise SelectionError("INVALID_JSON_CONSTANT", repr(token))


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise SelectionError("DUPLICATE_JSON_KEY", repr(key))
        out[key] = value
    return out


def _reject_floats(value: object, path: str = "$") -> None:
    if isinstance(value, float):
        raise SelectionError("BINARY_FLOAT_FORBIDDEN", path)
    if isinstance(value, dict):
        for k, v in value.items():
            if type(k) is not str:
                raise SelectionError("INVALID_JSON_KEY", path)
            _reject_floats(v, f"{path}.{k}")
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            _reject_floats(item, f"{path}[{idx}]")


def parse_strict_json(raw: bytes, label: str) -> dict[str, Any]:
    """Decode UTF-8 strict JSON rejecting duplicate keys, NaN/Inf, floats, and non-objects."""
    try:
        text = raw.decode("utf-8")
        data = json.loads(
            text,
            parse_constant=_reject_constant,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except SelectionError:
        raise
    except (UnicodeDecodeError, ValueError) as exc:
        raise SelectionError("MALFORMED_JSON", f"{label}: {exc}") from exc
    if type(data) is not dict:
        raise SelectionError("JSON_OBJECT_REQUIRED", label)
    _reject_floats(data)
    return data


def _open_parent_dir_nofollow(parent: Path) -> int:
    abs_parent = Path(os.path.abspath(parent))
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open("/", flags)
    try:
        for part in abs_parent.parts[1:]:
            next_fd = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return fd
    except OSError as exc:
        with suppress(OSError):
            os.close(fd)
        raise SelectionError("UNSAFE_OR_MISSING_DIRECTORY", f"{abs_parent}: {exc}") from exc
    except BaseException:
        with suppress(OSError):
            os.close(fd)
        raise


def read_safe_regular_bytes(
    path: Path,
    *,
    label: str,
    max_bytes: int = MAX_SELECTION_BYTES,
    expected_uid: int | None = None,
    require_owner_only_mode: bool = False,
) -> bytes:
    """Safely read a regular file without following symlinks, verifying perms and TOCTOU."""
    if not isinstance(path, Path):
        raise SelectionError("INVALID_PATH", label)
    uid = os.geteuid() if expected_uid is None else expected_uid
    abs_path = Path(os.path.abspath(path))
    parent_fd = _open_parent_dir_nofollow(abs_path.parent)
    try:
        parent_st = os.fstat(parent_fd)
        if parent_st.st_uid != uid:
            raise SelectionError(
                "UNSAFE_PARENT_OWNER",
                f"{label}: parent uid={parent_st.st_uid} != expected={uid}",
            )
        if (stat.S_IMODE(parent_st.st_mode) & 0o022) != 0:
            raise SelectionError(
                "UNSAFE_PARENT_PERMISSIONS",
                f"{label}: parent mode={oct(stat.S_IMODE(parent_st.st_mode))}",
            )
        try:
            fd = os.open(
                abs_path.name,
                os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=parent_fd,
            )
        except OSError as exc:
            if exc.errno in TRANSIENT_OS_ERRNOS:
                raise SelectionError("TRANSIENT_STORAGE_IO_ERROR", f"{label}: {exc}") from exc
            raise SelectionError("UNSAFE_OR_UNREADABLE_FILE", f"{label}: {exc}") from exc
    finally:
        with suppress(OSError):
            os.close(parent_fd)

    try:
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise SelectionError("NON_REGULAR_FILE", label)
            if before.st_nlink != 1:
                raise SelectionError("HARDLINK_FORBIDDEN", label)
            if before.st_uid != uid:
                raise SelectionError("UNSAFE_FILE_OWNER", f"{label}: uid={before.st_uid} != {uid}")
            mode = stat.S_IMODE(before.st_mode)
            if (mode & 0o022) != 0 or (mode & 0o111) != 0:
                raise SelectionError("UNSAFE_FILE_PERMISSIONS", f"{label}: mode={oct(mode)}")
            if require_owner_only_mode and mode != 0o600:
                raise SelectionError("OWNER_ONLY_MODE_REQUIRED", f"{label}: mode={oct(mode)}")
            data = stream.read(max_bytes + 1)
            after = os.fstat(stream.fileno())
            if len(data) == 0:
                raise SelectionError("EMPTY_FILE", label)
            if len(data) > max_bytes:
                raise SelectionError("FILE_TOO_LARGE", f"{label}: >{max_bytes}")
            if (
                len(data) != before.st_size
                or before.st_ctime_ns != after.st_ctime_ns
                or after.st_nlink != 1
            ):
                raise SelectionError("CONCURRENT_FILE_MUTATION", label)
            return data
    except SelectionError:
        raise
    except OSError as exc:
        if exc.errno in TRANSIENT_OS_ERRNOS:
            raise SelectionError("TRANSIENT_STORAGE_IO_ERROR", f"{label}: {exc}") from exc
        raise SelectionError("UNSAFE_OR_UNREADABLE_FILE", f"{label}: {exc}") from exc


def atomic_publish_json(
    path: Path,
    payload: Mapping[str, Any],
    *,
    mode: int = 0o600,
    expected_uid: int | None = None,
) -> str:
    """Atomically publish canonical JSON via fsynced temp file + os.replace + parent fsync."""
    if not isinstance(path, Path):
        raise SelectionError("INVALID_PATH", "Path required")
    if (mode & 0o022) != 0 or (mode & 0o111) != 0:
        raise SelectionError("UNSAFE_PUBLISH_MODE", oct(mode))
    raw = (canonical_encode(payload) + "\n").encode("utf-8")
    if len(raw) > MAX_SELECTION_BYTES:
        raise SelectionError("FILE_TOO_LARGE", f">{MAX_SELECTION_BYTES}")

    uid = os.geteuid() if expected_uid is None else expected_uid
    abs_path = Path(os.path.abspath(path))
    parent_fd = _open_parent_dir_nofollow(abs_path.parent)
    tmp_name = f".{abs_path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    tmp_created = False
    try:
        parent_st = os.fstat(parent_fd)
        if parent_st.st_uid != uid:
            raise SelectionError("UNSAFE_PARENT_OWNER", f"uid={parent_st.st_uid} != {uid}")
        if (stat.S_IMODE(parent_st.st_mode) & 0o022) != 0:
            raise SelectionError("UNSAFE_PARENT_PERMISSIONS", oct(stat.S_IMODE(parent_st.st_mode)))
        tmp_fd = os.open(
            tmp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            mode,
            dir_fd=parent_fd,
        )
        tmp_created = True
        try:
            view = memoryview(raw)
            written = 0
            while written < len(view):
                written += os.write(tmp_fd, view[written:])
            os.fchmod(tmp_fd, mode)
            os.fsync(tmp_fd)
        finally:
            os.close(tmp_fd)

        os.replace(tmp_name, abs_path.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        tmp_created = False
        os.fsync(parent_fd)
        return hashlib.sha256(raw).hexdigest()
    except SelectionError:
        raise
    except OSError as exc:
        raise SelectionError("ATOMIC_PUBLISH_FAILED", str(exc)) from exc
    finally:
        if tmp_created:
            with suppress(OSError):
                os.unlink(tmp_name, dir_fd=parent_fd)
        with suppress(OSError):
            os.close(parent_fd)


def _parse_utc_iso8601(value: object, field_name: str) -> datetime:
    if type(value) is not str or not value or any(ch.isspace() for ch in value):
        raise SelectionError("INVALID_UTC_TIMESTAMP", field_name)
    if not value.endswith(("Z", "+00:00")):
        raise SelectionError("INVALID_UTC_TIMESTAMP", f"{field_name} must end with Z or +00:00")
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise SelectionError("INVALID_UTC_TIMESTAMP", f"{field_name}: {exc}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise SelectionError("INVALID_UTC_TIMESTAMP", f"{field_name} offset != 0")
    return parsed.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class SelectionSlot:
    """Validated immutable pinned strategy slot for eligible or shadow lanes."""

    identity: StrategyIdentity
    symbols: tuple[str, ...]
    lane: str

    def to_canonical_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "strategy_id": self.identity.strategy_id,
            "version": self.identity.strategy_version,
            "spec_sha256": self.identity.spec_sha256,
            "code_sha256": self.identity.code_sha256,
            "observation_mode": self.identity.observation_mode,
            "symbols": list(self.symbols),
        }
        if self.identity.observation_mode == "DRAIN_ONLY":
            out["lane"] = self.lane
        return out


@dataclass(frozen=True, slots=True)
class StrategySelection:
    """Validated immutable strategy selection snapshot."""

    schema: str
    selection_id: str
    generation: int
    conflict_policy: str
    eligible: SelectionSlot
    drain: tuple[SelectionSlot, ...]
    shadow: tuple[SelectionSlot, ...]
    previous_selection_sha256: str | None
    canonical_sha256: str
    raw_sha256: str | None
    is_default_fallback: bool = False

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "selection_id": self.selection_id,
            "generation": self.generation,
            "conflict_policy": self.conflict_policy,
            "eligible": self.eligible.to_canonical_dict(),
            "drain": [slot.to_canonical_dict() for slot in self.drain],
            "shadow": [slot.to_canonical_dict() for slot in self.shadow],
            "previous_selection_sha256": self.previous_selection_sha256,
        }


@dataclass(frozen=True, slots=True)
class SelectionApprovalBinding:
    """Validated atomic approval binding config + selection + release manifest + feishu."""

    schema: str
    approval_id: str
    config_sha256: str
    strategy_selection_sha256: str
    strategy_selection_canonical_sha256: str
    release_manifest_sha256: str
    feishu_config_sha256: str
    approved_destination: str
    valid_from_utc: datetime
    valid_until_utc: datetime
    revoked: bool
    raw_sha256: str


@dataclass(frozen=True, slots=True)
class ValidatedSelectionBundle:
    """Result of one atomic validation transaction over selection + approval + bound files."""

    selection: StrategySelection
    approval: SelectionApprovalBinding | None
    bound_file_digests: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class ActiveSelectionSnapshot:
    """Cycle-boundary immutable snapshot held by SelectionManager."""

    bundle: ValidatedSelectionBundle
    accepted_at_cycle_ms: int
    source_path: str | None
    approval_path: str | None

    @property
    def selection(self) -> StrategySelection:
        return self.bundle.selection

    @property
    def approval(self) -> SelectionApprovalBinding | None:
        return self.bundle.approval

    def auditable_identity(self) -> dict[str, Any]:
        sel = self.bundle.selection
        appr = self.bundle.approval
        return {
            "selection_id": sel.selection_id,
            "generation": sel.generation,
            "canonical_sha256": sel.canonical_sha256,
            "raw_sha256": sel.raw_sha256,
            "is_default_fallback": sel.is_default_fallback,
            "accepted_at_cycle_ms": self.accepted_at_cycle_ms,
            "approval_id": appr.approval_id if appr is not None else None,
            "approval_raw_sha256": appr.raw_sha256 if appr is not None else None,
            "eligible": sel.eligible.identity.to_canonical_dict(),
            "drain": [s.identity.to_canonical_dict() for s in sel.drain],
            "shadow": [s.identity.to_canonical_dict() for s in sel.shadow],
        }


@dataclass(frozen=True, slots=True)
class SelectionAuditEvent:
    """Auditable record of every accepted, rejected, or mid-cycle selection event."""

    cycle_ms: int
    status: str
    error_code: str | None
    error_detail: str | None
    attempted_path: str | None
    active_selection_id: str | None
    active_generation: int | None
    active_canonical_sha256: str | None


@dataclass(frozen=True, slots=True)
class CycleBoundaryIdentity:
    """Immutable cycle-boundary identity binding selection, approval, and SharedMarketGeneration.

    Pinned once at cycle start; no mutable on-disk reread ever replaces this identity mid-cycle.
    """

    schema: str
    cycle_id: str
    boundary_digest: str
    cycle_ms: int
    bar_cutoff_ms: int
    generation_id: str
    source_publication_sha256: str
    evidence_lane: str
    source_origin: str
    selection_id: str
    selection_generation: int
    selection_canonical_sha256: str
    selection_raw_sha256: str | None
    approval_id: str | None
    approval_raw_sha256: str | None
    bound_file_digests: Mapping[str, str]
    is_default_fallback: bool
    conflict_policy: str
    eligible_identity: Mapping[str, Any]
    drain_identities: tuple[Mapping[str, Any], ...]
    shadow_identities: tuple[Mapping[str, Any], ...]
    planned_steps: tuple[tuple[str, str, str, str], ...]

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "cycle_id": self.cycle_id,
            "boundary_digest": self.boundary_digest,
            "cycle_ms": self.cycle_ms,
            "bar_cutoff_ms": self.bar_cutoff_ms,
            "generation_id": self.generation_id,
            "source_publication_sha256": self.source_publication_sha256,
            "evidence_lane": self.evidence_lane,
            "source_origin": self.source_origin,
            "selection_id": self.selection_id,
            "selection_generation": self.selection_generation,
            "selection_canonical_sha256": self.selection_canonical_sha256,
            "selection_raw_sha256": self.selection_raw_sha256,
            "approval_id": self.approval_id,
            "approval_raw_sha256": self.approval_raw_sha256,
            "bound_file_digests": dict(self.bound_file_digests),
            "is_default_fallback": self.is_default_fallback,
            "conflict_policy": self.conflict_policy,
            "eligible_identity": dict(self.eligible_identity),
            "drain_identities": [dict(d) for d in self.drain_identities],
            "shadow_identities": [dict(s) for s in self.shadow_identities],
            "planned_steps": [list(step) for step in self.planned_steps],
        }


def build_cycle_boundary_identity(
    snapshot: ActiveSelectionSnapshot,
    *,
    cycle_ms: int,
    bar_cutoff_ms: int,
    generation_id: str,
    source_publication_sha256: str,
    evidence_lane: str,
    source_origin: str,
    planned_steps: Sequence[tuple[str, str, str, str]],
) -> CycleBoundaryIdentity:
    """Create one immutable, hash-pinned CycleBoundaryIdentity for a cycle."""
    require_exact_int(cycle_ms, "cycle_ms", minimum=1)
    require_exact_int(bar_cutoff_ms, "bar_cutoff_ms", minimum=1)
    require_sha256(generation_id, "generation_id")
    require_sha256(source_publication_sha256, "source_publication_sha256")
    sel = snapshot.selection
    appr = snapshot.approval
    norm_steps = tuple(
        (str(lane), str(sid), str(ver), require_symbol(sym))
        for lane, sid, ver, sym in planned_steps
    )
    elig_ident = {
        **sel.eligible.identity.to_canonical_dict(),
        "symbols": list(sel.eligible.symbols),
        "lane": sel.eligible.lane,
    }
    drain_idents = tuple(
        {
            **slot.identity.to_canonical_dict(),
            "symbols": list(slot.symbols),
            "lane": slot.lane,
        }
        for slot in sel.drain
    )
    shadow_idents = tuple(
        {
            **slot.identity.to_canonical_dict(),
            "symbols": list(slot.symbols),
            "lane": slot.lane,
        }
        for slot in sel.shadow
    )
    bound_dict = dict(sorted(snapshot.bundle.bound_file_digests.items()))
    body = {
        "schema": CYCLE_BOUNDARY_SCHEMA,
        "cycle_ms": cycle_ms,
        "bar_cutoff_ms": bar_cutoff_ms,
        "generation_id": generation_id,
        "source_publication_sha256": source_publication_sha256,
        "evidence_lane": evidence_lane,
        "source_origin": source_origin,
        "selection_id": sel.selection_id,
        "selection_generation": sel.generation,
        "selection_canonical_sha256": sel.canonical_sha256,
        "selection_raw_sha256": sel.raw_sha256,
        "approval_id": appr.approval_id if appr is not None else None,
        "approval_raw_sha256": appr.raw_sha256 if appr is not None else None,
        "bound_file_digests": bound_dict,
        "is_default_fallback": sel.is_default_fallback,
        "conflict_policy": sel.conflict_policy,
        "eligible_identity": elig_ident,
        "drain_identities": list(drain_idents),
        "shadow_identities": list(shadow_idents),
        "planned_steps": [list(s) for s in norm_steps],
    }
    boundary_digest = canonical_sha256(body)
    cycle_id = canonical_sha256([CYCLE_BOUNDARY_SCHEMA, boundary_digest])
    return CycleBoundaryIdentity(
        schema=CYCLE_BOUNDARY_SCHEMA,
        cycle_id=cycle_id,
        boundary_digest=boundary_digest,
        cycle_ms=cycle_ms,
        bar_cutoff_ms=bar_cutoff_ms,
        generation_id=generation_id,
        source_publication_sha256=source_publication_sha256,
        evidence_lane=evidence_lane,
        source_origin=source_origin,
        selection_id=sel.selection_id,
        selection_generation=sel.generation,
        selection_canonical_sha256=sel.canonical_sha256,
        selection_raw_sha256=sel.raw_sha256,
        approval_id=appr.approval_id if appr is not None else None,
        approval_raw_sha256=appr.raw_sha256 if appr is not None else None,
        bound_file_digests=freeze_value(bound_dict),
        is_default_fallback=sel.is_default_fallback,
        conflict_policy=sel.conflict_policy,
        eligible_identity=freeze_value(elig_ident),
        drain_identities=tuple(freeze_value(d) for d in drain_idents),
        shadow_identities=tuple(freeze_value(s) for s in shadow_idents),
        planned_steps=norm_steps,
    )


def cycle_boundary_from_dict(data: Mapping[str, Any]) -> CycleBoundaryIdentity:
    """Reconstruct and cryptographically verify a CycleBoundaryIdentity from persisted receipt JSON."""
    if not isinstance(data, Mapping) or data.get("schema") != CYCLE_BOUNDARY_SCHEMA:
        raise SelectionError("INVALID_CYCLE_BOUNDARY_SCHEMA")
    try:
        is_default_fallback = data["is_default_fallback"]
        if type(is_default_fallback) is not bool:
            raise SelectionError("INVALID_CYCLE_BOUNDARY_SCHEMA", "is_default_fallback")
        sel_gen = require_exact_int(
            data["selection_generation"],
            "selection_generation",
            minimum=0 if is_default_fallback else 1,
        )
        if is_default_fallback and sel_gen != 0:
            raise SelectionError("INVALID_DEFAULT_FALLBACK_GENERATION", str(sel_gen))
        planned = tuple(
            (str(step[0]), str(step[1]), str(step[2]), require_symbol(step[3]))
            for step in data["planned_steps"]
        )
        bound_dict = dict(sorted(dict(data["bound_file_digests"]).items()))
        body = {
            "schema": CYCLE_BOUNDARY_SCHEMA,
            "cycle_ms": require_exact_int(data["cycle_ms"], "cycle_ms", minimum=1),
            "bar_cutoff_ms": require_exact_int(data["bar_cutoff_ms"], "bar_cutoff_ms", minimum=1),
            "generation_id": require_sha256(data["generation_id"], "generation_id"),
            "source_publication_sha256": require_sha256(
                data["source_publication_sha256"], "source_publication_sha256"
            ),
            "evidence_lane": str(data["evidence_lane"]),
            "source_origin": str(data["source_origin"]),
            "selection_id": str(data["selection_id"]),
            "selection_generation": sel_gen,
            "selection_canonical_sha256": require_sha256(
                data["selection_canonical_sha256"], "selection_canonical_sha256"
            ),
            "selection_raw_sha256": (
                require_sha256(data["selection_raw_sha256"], "selection_raw_sha256")
                if data.get("selection_raw_sha256") is not None
                else None
            ),
            "approval_id": data.get("approval_id"),
            "approval_raw_sha256": (
                require_sha256(data["approval_raw_sha256"], "approval_raw_sha256")
                if data.get("approval_raw_sha256") is not None
                else None
            ),
            "bound_file_digests": bound_dict,
            "is_default_fallback": is_default_fallback,
            "conflict_policy": str(data["conflict_policy"]),
            "eligible_identity": dict(data["eligible_identity"]),
            "drain_identities": [dict(d) for d in data["drain_identities"]],
            "shadow_identities": [dict(s) for s in data.get("shadow_identities", ())],
            "planned_steps": [list(s) for s in planned],
        }
    except SelectionError:
        raise
    except (KeyError, TypeError, StrategyContractError) as exc:
        raise SelectionError("INVALID_CYCLE_BOUNDARY_SCHEMA", str(exc)) from exc
    expected_digest = canonical_sha256(body)
    expected_cycle_id = canonical_sha256([CYCLE_BOUNDARY_SCHEMA, expected_digest])
    if (
        data.get("boundary_digest") != expected_digest
        or data.get("cycle_id") != expected_cycle_id
    ):
        raise SelectionError("CYCLE_BOUNDARY_DIGEST_MISMATCH")
    return CycleBoundaryIdentity(
        schema=CYCLE_BOUNDARY_SCHEMA,
        cycle_id=expected_cycle_id,
        boundary_digest=expected_digest,
        cycle_ms=body["cycle_ms"],
        bar_cutoff_ms=body["bar_cutoff_ms"],
        generation_id=body["generation_id"],
        source_publication_sha256=body["source_publication_sha256"],
        evidence_lane=body["evidence_lane"],
        source_origin=body["source_origin"],
        selection_id=body["selection_id"],
        selection_generation=body["selection_generation"],
        selection_canonical_sha256=body["selection_canonical_sha256"],
        selection_raw_sha256=body["selection_raw_sha256"],
        approval_id=body["approval_id"],
        approval_raw_sha256=body["approval_raw_sha256"],
        bound_file_digests=freeze_value(bound_dict),
        is_default_fallback=body["is_default_fallback"],
        conflict_policy=body["conflict_policy"],
        eligible_identity=freeze_value(body["eligible_identity"]),
        drain_identities=tuple(freeze_value(d) for d in body["drain_identities"]),
        shadow_identities=tuple(freeze_value(s) for s in body["shadow_identities"]),
        planned_steps=planned,
    )


@dataclass(frozen=True, slots=True)
class MidCycleGuardVerdict:
    """Classified mid-cycle state check distinguishing safe deferral from fail-closed halts."""

    classification: str
    proceed: bool
    halt_required: bool
    error_code: str | None = None
    error_detail: str | None = None
    detected_selection_id: str | None = None
    detected_generation: int | None = None
    detected_selection_canonical_sha256: str | None = None
    detected_approval_id: str | None = None

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "classification": self.classification,
            "proceed": self.proceed,
            "halt_required": self.halt_required,
            "error_code": self.error_code,
            "error_detail": self.error_detail,
            "detected_selection_id": self.detected_selection_id,
            "detected_generation": self.detected_generation,
            "detected_selection_canonical_sha256": self.detected_selection_canonical_sha256,
            "detected_approval_id": self.detected_approval_id,
        }


@dataclass(frozen=True, slots=True)
class FinalPublicationApprovalVerdict:
    """Explicit fail-closed final publication approval check result before cycle visibility."""

    schema: str
    approved: bool
    classification: str
    error_code: str | None
    error_detail: str | None
    cycle_id: str
    selection_canonical_sha256: str
    approval_id: str | None
    approval_raw_sha256: str | None
    checked_at_utc: str | None
    deferred_next_generation: Mapping[str, Any] | None = None

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "approved": self.approved,
            "classification": self.classification,
            "error_code": self.error_code,
            "error_detail": self.error_detail,
            "cycle_id": self.cycle_id,
            "selection_canonical_sha256": self.selection_canonical_sha256,
            "approval_id": self.approval_id,
            "approval_raw_sha256": self.approval_raw_sha256,
            "checked_at_utc": self.checked_at_utc,
            "deferred_next_generation": (
                dict(self.deferred_next_generation)
                if self.deferred_next_generation is not None
                else None
            ),
        }


@dataclass(frozen=True, slots=True)
class RecoveryIdentity:
    """Exact immutable recovery identity binding cycle, generation, selection, approval, and committed set."""

    schema: str
    recovery_identity_id: str
    recovery_digest: str
    cycle_id: str
    boundary_digest: str
    generation_digest: str
    source_publication_sha256: str
    selection_digest: str
    selection_raw_sha256: str | None
    approval_digest: str | None
    bound_file_digests_sha256: str
    committed_symbol_set: tuple[str, ...]
    committed_symbol_set_digest: str
    pending_symbol_set: tuple[str, ...]
    pending_steps_digest: str

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "recovery_identity_id": self.recovery_identity_id,
            "recovery_digest": self.recovery_digest,
            "cycle_id": self.cycle_id,
            "boundary_digest": self.boundary_digest,
            "generation_digest": self.generation_digest,
            "source_publication_sha256": self.source_publication_sha256,
            "selection_digest": self.selection_digest,
            "selection_raw_sha256": self.selection_raw_sha256,
            "approval_digest": self.approval_digest,
            "bound_file_digests_sha256": self.bound_file_digests_sha256,
            "committed_symbol_set": list(self.committed_symbol_set),
            "committed_symbol_set_digest": self.committed_symbol_set_digest,
            "pending_symbol_set": list(self.pending_symbol_set),
            "pending_steps_digest": self.pending_steps_digest,
        }


def compute_committed_symbol_set_binding(
    completed_steps: Sequence[Mapping[str, Any]],
) -> tuple[tuple[str, ...], str]:
    """Compute canonical sorted committed symbol tuple and exact committed-set digest."""
    committed_records = sorted(
        (
            {
                "lane": str(step["lane"]),
                "strategy_id": str(step["strategy_id"]),
                "strategy_version": str(step["strategy_version"]),
                "spec_sha256": str(step["spec_sha256"]),
                "code_sha256": str(step["code_sha256"]),
                "symbol": require_symbol(step["symbol"]),
                "card_id": str(step["card_id"]),
            }
            for step in completed_steps
            if step.get("card_id") is not None
        ),
        key=lambda r: (r["lane"], r["strategy_id"], r["strategy_version"], r["symbol"], r["card_id"]),
    )
    symbols = tuple(sorted({rec["symbol"] for rec in committed_records}))
    digest = canonical_sha256(committed_records)
    return symbols, digest


def build_recovery_identity(
    boundary: CycleBoundaryIdentity,
    *,
    completed_steps: Sequence[Mapping[str, Any]],
    pending_steps: Sequence[Mapping[str, Any]],
) -> RecoveryIdentity:
    """Build exact immutable RecoveryIdentity bound to cycle, generation, selection, approval, and committed set."""
    committed_syms, committed_digest = compute_committed_symbol_set_binding(completed_steps)
    norm_pending = [
        {
            "lane": str(step["lane"]),
            "strategy_id": str(step["strategy_id"]),
            "strategy_version": str(step["strategy_version"]),
            "symbol": require_symbol(step["symbol"]),
        }
        for step in pending_steps
    ]
    pending_syms = tuple(dict.fromkeys(step["symbol"] for step in norm_pending))
    pending_digest = canonical_sha256(norm_pending)
    bound_digests_sha = canonical_sha256(dict(sorted(boundary.bound_file_digests.items())))
    body = {
        "schema": RECOVERY_IDENTITY_SCHEMA,
        "cycle_id": boundary.cycle_id,
        "boundary_digest": boundary.boundary_digest,
        "generation_digest": boundary.generation_id,
        "source_publication_sha256": boundary.source_publication_sha256,
        "selection_digest": boundary.selection_canonical_sha256,
        "selection_raw_sha256": boundary.selection_raw_sha256,
        "approval_digest": boundary.approval_raw_sha256,
        "bound_file_digests_sha256": bound_digests_sha,
        "committed_symbol_set": list(committed_syms),
        "committed_symbol_set_digest": committed_digest,
        "pending_symbol_set": list(pending_syms),
        "pending_steps_digest": pending_digest,
    }
    recovery_digest = canonical_sha256(body)
    recovery_identity_id = canonical_sha256([RECOVERY_IDENTITY_SCHEMA, recovery_digest])
    return RecoveryIdentity(
        schema=RECOVERY_IDENTITY_SCHEMA,
        recovery_identity_id=recovery_identity_id,
        recovery_digest=recovery_digest,
        cycle_id=boundary.cycle_id,
        boundary_digest=boundary.boundary_digest,
        generation_digest=boundary.generation_id,
        source_publication_sha256=boundary.source_publication_sha256,
        selection_digest=boundary.selection_canonical_sha256,
        selection_raw_sha256=boundary.selection_raw_sha256,
        approval_digest=boundary.approval_raw_sha256,
        bound_file_digests_sha256=bound_digests_sha,
        committed_symbol_set=committed_syms,
        committed_symbol_set_digest=committed_digest,
        pending_symbol_set=pending_syms,
        pending_steps_digest=pending_digest,
    )


def recovery_identity_from_dict(data: Mapping[str, Any]) -> RecoveryIdentity:
    """Reconstruct and cryptographically verify a RecoveryIdentity from persisted or presented JSON."""
    if not isinstance(data, Mapping) or data.get("schema") != RECOVERY_IDENTITY_SCHEMA:
        raise SelectionError("INVALID_RECOVERY_IDENTITY_SCHEMA")
    try:
        committed_syms = tuple(require_symbol(s) for s in data["committed_symbol_set"])
        pending_syms = tuple(require_symbol(s) for s in data["pending_symbol_set"])
        body = {
            "schema": RECOVERY_IDENTITY_SCHEMA,
            "cycle_id": require_sha256(data["cycle_id"], "cycle_id"),
            "boundary_digest": require_sha256(data["boundary_digest"], "boundary_digest"),
            "generation_digest": require_sha256(data["generation_digest"], "generation_digest"),
            "source_publication_sha256": require_sha256(
                data["source_publication_sha256"], "source_publication_sha256"
            ),
            "selection_digest": require_sha256(data["selection_digest"], "selection_digest"),
            "selection_raw_sha256": (
                require_sha256(data["selection_raw_sha256"], "selection_raw_sha256")
                if data.get("selection_raw_sha256") is not None
                else None
            ),
            "approval_digest": (
                require_sha256(data["approval_digest"], "approval_digest")
                if data.get("approval_digest") is not None
                else None
            ),
            "bound_file_digests_sha256": require_sha256(
                data["bound_file_digests_sha256"], "bound_file_digests_sha256"
            ),
            "committed_symbol_set": list(committed_syms),
            "committed_symbol_set_digest": require_sha256(
                data["committed_symbol_set_digest"], "committed_symbol_set_digest"
            ),
            "pending_symbol_set": list(pending_syms),
            "pending_steps_digest": require_sha256(
                data["pending_steps_digest"], "pending_steps_digest"
            ),
        }
    except (KeyError, TypeError, StrategyContractError) as exc:
        raise SelectionError("INVALID_RECOVERY_IDENTITY_SCHEMA", str(exc)) from exc

    expected_digest = canonical_sha256(body)
    expected_id = canonical_sha256([RECOVERY_IDENTITY_SCHEMA, expected_digest])
    if (
        not isinstance(data.get("recovery_digest"), str)
        or not isinstance(data.get("recovery_identity_id"), str)
        or not hmac.compare_digest(data["recovery_digest"], expected_digest)
        or not hmac.compare_digest(data["recovery_identity_id"], expected_id)
    ):
        raise SelectionError("RECOVERY_IDENTITY_DIGEST_MISMATCH")
    return RecoveryIdentity(
        schema=RECOVERY_IDENTITY_SCHEMA,
        recovery_identity_id=expected_id,
        recovery_digest=expected_digest,
        cycle_id=body["cycle_id"],
        boundary_digest=body["boundary_digest"],
        generation_digest=body["generation_digest"],
        source_publication_sha256=body["source_publication_sha256"],
        selection_digest=body["selection_digest"],
        selection_raw_sha256=body["selection_raw_sha256"],
        approval_digest=body["approval_digest"],
        bound_file_digests_sha256=body["bound_file_digests_sha256"],
        committed_symbol_set=committed_syms,
        committed_symbol_set_digest=body["committed_symbol_set_digest"],
        pending_symbol_set=pending_syms,
        pending_steps_digest=body["pending_steps_digest"],
    )


def verify_recovery_identity_match(
    expected: RecoveryIdentity, presented: RecoveryIdentity
) -> None:
    """Fail closed with a specific typed code on any mismatch between expected and presented RecoveryIdentity."""
    if not hmac.compare_digest(expected.cycle_id, presented.cycle_id) or not hmac.compare_digest(
        expected.boundary_digest, presented.boundary_digest
    ):
        raise SelectionError("RECOVERY_IDENTITY_CYCLE_MISMATCH")
    if not hmac.compare_digest(
        expected.generation_digest, presented.generation_digest
    ) or not hmac.compare_digest(
        expected.source_publication_sha256, presented.source_publication_sha256
    ):
        raise SelectionError("RECOVERY_IDENTITY_GENERATION_MISMATCH")
    if not hmac.compare_digest(expected.selection_digest, presented.selection_digest) or (
        expected.selection_raw_sha256 != presented.selection_raw_sha256
    ):
        raise SelectionError("RECOVERY_IDENTITY_SELECTION_MISMATCH")
    if expected.approval_digest != presented.approval_digest or not hmac.compare_digest(
        expected.bound_file_digests_sha256, presented.bound_file_digests_sha256
    ):
        raise SelectionError("RECOVERY_IDENTITY_APPROVAL_MISMATCH")
    if (
        expected.committed_symbol_set != presented.committed_symbol_set
        or not hmac.compare_digest(
            expected.committed_symbol_set_digest, presented.committed_symbol_set_digest
        )
    ):
        raise SelectionError("RECOVERY_IDENTITY_COMMITTED_SET_MISMATCH")
    if (
        not hmac.compare_digest(expected.pending_steps_digest, presented.pending_steps_digest)
        or not hmac.compare_digest(expected.recovery_digest, presented.recovery_digest)
        or not hmac.compare_digest(expected.recovery_identity_id, presented.recovery_identity_id)
    ):
        raise SelectionError("RECOVERY_IDENTITY_MISMATCH")


def _parse_slot(
    raw_slot: object,
    *,
    catalog: StrategyCatalog,
    expected_mode: str,
    label: str,
    is_drain: bool = False,
) -> SelectionSlot:
    if type(raw_slot) is not dict:
        raise SelectionError("INVALID_SLOT_TYPE", label)
    forbidden = FORBIDDEN_MUTABLE_PARAM_KEYS & set(raw_slot.keys())
    if forbidden:
        raise SelectionError(
            "MUTABLE_PARAMETERS_FORBIDDEN",
            f"{label}: {sorted(forbidden)}; rule changes must create a new immutable catalog spec",
        )
    required = DRAIN_SLOT_REQUIRED_KEYS if is_drain else SLOT_REQUIRED_KEYS
    allowed = required | SLOT_OPTIONAL_KEYS
    unknown = set(raw_slot.keys()) - allowed
    missing = required - set(raw_slot.keys())
    if unknown:
        raise SelectionError("UNKNOWN_SELECTION_KEY", f"{label}: {sorted(unknown)}")
    if missing:
        raise SelectionError("MISSING_SELECTION_KEY", f"{label}: {sorted(missing)}")

    try:
        strategy_id = require_strategy_id(raw_slot["strategy_id"])
        version = require_version(raw_slot["version"])
        spec_sha = require_sha256(raw_slot["spec_sha256"], f"{label}.spec_sha256")
        code_sha = require_sha256(raw_slot["code_sha256"], f"{label}.code_sha256")
        param_sha = (
            require_sha256(raw_slot["parameters_sha256"], f"{label}.parameters_sha256")
            if "parameters_sha256" in raw_slot
            else None
        )
        dep_sha = (
            require_sha256(raw_slot["dependency_sha256"], f"{label}.dependency_sha256")
            if "dependency_sha256" in raw_slot
            else None
        )
    except StrategyContractError as exc:
        raise SelectionError(exc.code, exc.detail) from exc

    mode = raw_slot["observation_mode"]
    if type(mode) is not str or mode != expected_mode:
        raise SelectionError(
            "INVALID_SLOT_OBSERVATION_MODE",
            f"{label}: expected={expected_mode} got={mode!r}",
        )

    if is_drain:
        lane = raw_slot["lane"]
        if type(lane) is not str or lane not in JOURNAL_LANES:
            raise SelectionError("INVALID_DRAIN_LANE", f"{label}: {lane!r}")
    else:
        lane = "ELIGIBLE" if expected_mode == "ELIGIBLE" else "SHADOW"

    raw_syms = raw_slot["symbols"]
    if type(raw_syms) is not list or len(raw_syms) == 0:
        raise SelectionError("INVALID_SLOT_SYMBOLS", label)
    symbols_list: list[str] = []
    for sym in raw_syms:
        try:
            clean = require_symbol(sym)
        except StrategyContractError as exc:
            raise SelectionError(exc.code, f"{label}: {exc.detail}") from exc
        if clean in symbols_list:
            raise SelectionError("DUPLICATE_SLOT_SYMBOL", f"{label}: {clean}")
        symbols_list.append(clean)
    symbols = tuple(symbols_list)

    try:
        entry, identity = catalog.resolve_pinned(
            strategy_id=strategy_id,
            version=version,
            spec_sha256=spec_sha,
            code_sha256=code_sha,
            observation_mode=mode,
            parameters_sha256=param_sha,
            dependency_sha256=dep_sha,
            allow_retired=is_drain,
        )
    except StrategyContractError as exc:
        raise SelectionError(exc.code, exc.detail) from exc

    if is_drain and lane == "ELIGIBLE" and entry.spec.governance_ceiling != "ELIGIBLE_ALLOWED":
        raise SelectionError(
            "STRATEGY_CEILING_VIOLATION",
            f"{label}: SHADOW_ONLY strategy cannot drain in ELIGIBLE lane",
        )

    allowed_syms = set(entry.spec.data_requirements.symbols)
    unsupported = [s for s in symbols if s not in allowed_syms]
    if unsupported:
        raise SelectionError("UNSUPPORTED_STRATEGY_SYMBOL", f"{label}: {unsupported}")

    return SelectionSlot(identity=identity, symbols=symbols, lane=lane)


def parse_selection_dict(
    data: Mapping[str, Any],
    *,
    catalog: StrategyCatalog = DEFAULT_STRATEGY_CATALOG,
    raw_sha256: str | None = None,
) -> StrategySelection:
    """Validate a strict selection JSON mapping against the static StrategyCatalog."""
    if type(data) is not dict:
        raise SelectionError("JSON_OBJECT_REQUIRED", "strategy_selection")
    forbidden = FORBIDDEN_MUTABLE_PARAM_KEYS & set(data.keys())
    if forbidden:
        raise SelectionError("MUTABLE_PARAMETERS_FORBIDDEN", f"root: {sorted(forbidden)}")
    unknown = set(data.keys()) - SELECTION_REQUIRED_KEYS
    missing = SELECTION_REQUIRED_KEYS - set(data.keys())
    if unknown:
        raise SelectionError("UNKNOWN_SELECTION_KEY", str(sorted(unknown)))
    if missing:
        raise SelectionError("MISSING_SELECTION_KEY", str(sorted(missing)))

    if data["schema"] != SELECTION_SCHEMA:
        raise SelectionError("INVALID_SELECTION_SCHEMA", repr(data["schema"]))

    sel_id = data["selection_id"]
    if type(sel_id) is not str or SELECTION_ID_RE.fullmatch(sel_id) is None:
        raise SelectionError("INVALID_SELECTION_ID", repr(sel_id))

    try:
        generation = require_exact_int(data["generation"], "generation", minimum=1)
    except StrategyContractError as exc:
        raise SelectionError(exc.code, exc.detail) from exc

    conflict_policy = data["conflict_policy"]
    if type(conflict_policy) is not str or conflict_policy not in CONFLICT_POLICIES:
        raise SelectionError("INVALID_CONFLICT_POLICY", repr(conflict_policy))

    prev_sha = data["previous_selection_sha256"]
    if prev_sha is not None:
        try:
            prev_sha = require_sha256(prev_sha, "previous_selection_sha256")
        except StrategyContractError as exc:
            raise SelectionError(exc.code, exc.detail) from exc

    eligible = _parse_slot(
        data["eligible"],
        catalog=catalog,
        expected_mode="ELIGIBLE",
        label="eligible",
        is_drain=False,
    )

    raw_drain = data["drain"]
    if type(raw_drain) is not list:
        raise SelectionError("INVALID_DRAIN_LIST")
    drain = tuple(
        _parse_slot(
            item,
            catalog=catalog,
            expected_mode="DRAIN_ONLY",
            label=f"drain[{idx}]",
            is_drain=True,
        )
        for idx, item in enumerate(raw_drain)
    )

    raw_shadow = data["shadow"]
    if type(raw_shadow) is not list:
        raise SelectionError("INVALID_SHADOW_LIST")
    shadow = tuple(
        _parse_slot(
            item,
            catalog=catalog,
            expected_mode="SHADOW_OBSERVATION",
            label=f"shadow[{idx}]",
            is_drain=False,
        )
        for idx, item in enumerate(raw_shadow)
    )

    seen_keys: set[tuple[str, str]] = set()
    for slot in (eligible, *drain, *shadow):
        key = (slot.identity.strategy_id, slot.identity.strategy_version)
        if key in seen_keys:
            raise SelectionError("DUPLICATE_STRATEGY_IN_SELECTION", f"{key[0]}@{key[1]}")
        seen_keys.add(key)

    canonical_body = {
        "schema": SELECTION_SCHEMA,
        "selection_id": sel_id,
        "generation": generation,
        "conflict_policy": conflict_policy,
        "eligible": eligible.to_canonical_dict(),
        "drain": [s.to_canonical_dict() for s in drain],
        "shadow": [s.to_canonical_dict() for s in shadow],
        "previous_selection_sha256": prev_sha,
    }
    return StrategySelection(
        schema=SELECTION_SCHEMA,
        selection_id=sel_id,
        generation=generation,
        conflict_policy=conflict_policy,
        eligible=eligible,
        drain=drain,
        shadow=shadow,
        previous_selection_sha256=prev_sha,
        canonical_sha256=canonical_sha256(canonical_body),
        raw_sha256=raw_sha256,
        is_default_fallback=False,
    )


def default_b2_selection(catalog: StrategyCatalog = DEFAULT_STRATEGY_CATALOG) -> StrategySelection:
    """Return the frozen B2_TREND_SETUP_V1@1 default selection used ONLY when selection file is absent."""
    entry = catalog.get(B2_STRATEGY_SPEC.strategy_id, B2_VERSION)
    identity = entry.spec.identity("ELIGIBLE")
    eligible = SelectionSlot(
        identity=identity,
        symbols=entry.spec.data_requirements.symbols,
        lane="ELIGIBLE",
    )
    canonical_body = {
        "schema": SELECTION_SCHEMA,
        "selection_id": "FROZEN_B2_DEFAULT_V1",
        "generation": 0,
        "conflict_policy": "EXCLUSIVE_PER_SYMBOL",
        "eligible": eligible.to_canonical_dict(),
        "drain": [],
        "shadow": [],
        "previous_selection_sha256": None,
    }
    return StrategySelection(
        schema=SELECTION_SCHEMA,
        selection_id="FROZEN_B2_DEFAULT_V1",
        generation=0,
        conflict_policy="EXCLUSIVE_PER_SYMBOL",
        eligible=eligible,
        drain=(),
        shadow=(),
        previous_selection_sha256=None,
        canonical_sha256=canonical_sha256(canonical_body),
        raw_sha256=None,
        is_default_fallback=True,
    )


def load_selection_file(
    selection_path: Path | None,
    *,
    catalog: StrategyCatalog = DEFAULT_STRATEGY_CATALOG,
    allow_absent_default: bool = True,
    expected_uid: int | None = None,
    require_owner_only_mode: bool = False,
) -> StrategySelection:
    """Load and validate strategy_selection.json.

    If selection_path is None or absent (lexists is False) and allow_absent_default is True,
    returns the frozen B2 default selection. If the path exists (including broken symlinks,
    bad permissions, malformed JSON, or invalid pins), ALWAYS fails closed with NO fallback.
    """
    if selection_path is None:
        if allow_absent_default:
            return default_b2_selection(catalog)
        raise SelectionError("SELECTION_FILE_REQUIRED")
    if not os.path.lexists(selection_path):
        if allow_absent_default:
            return default_b2_selection(catalog)
        raise SelectionError("SELECTION_FILE_MISSING", str(selection_path))
    raw = read_safe_regular_bytes(
        selection_path,
        label="strategy_selection",
        max_bytes=MAX_SELECTION_BYTES,
        expected_uid=expected_uid,
        require_owner_only_mode=require_owner_only_mode,
    )
    raw_sha = hashlib.sha256(raw).hexdigest()
    parsed = parse_strict_json(raw, "strategy_selection")
    return parse_selection_dict(parsed, catalog=catalog, raw_sha256=raw_sha)


def load_approval_file(
    approval_path: Path,
    *,
    now_utc: datetime,
    expected_uid: int | None = None,
    require_owner_only_mode: bool = True,
) -> SelectionApprovalBinding:
    """Load and validate an Owner approval document binding config, selection, release, and feishu."""
    if now_utc.tzinfo is None or now_utc.utcoffset() != timedelta(0):
        raise SelectionError("UTC_CLOCK_REQUIRED")
    raw = read_safe_regular_bytes(
        approval_path,
        label="strategy_approval",
        max_bytes=MAX_SELECTION_BYTES,
        expected_uid=expected_uid,
        require_owner_only_mode=require_owner_only_mode,
    )
    raw_sha = hashlib.sha256(raw).hexdigest()
    data = parse_strict_json(raw, "strategy_approval")

    keys = set(data.keys())
    unknown = keys - (APPROVAL_REQUIRED_KEYS | APPROVAL_OPTIONAL_KEYS)
    missing = APPROVAL_REQUIRED_KEYS - keys
    if unknown:
        raise SelectionError("UNKNOWN_APPROVAL_KEY", str(sorted(unknown)))
    if missing:
        raise SelectionError("MISSING_APPROVAL_KEY", str(sorted(missing)))
    if data["schema"] != APPROVAL_SCHEMA:
        raise SelectionError("INVALID_APPROVAL_SCHEMA", repr(data["schema"]))

    approval_id = data["approval_id"]
    if type(approval_id) is not str or SELECTION_ID_RE.fullmatch(approval_id) is None:
        raise SelectionError("INVALID_APPROVAL_ID", repr(approval_id))

    try:
        config_sha = require_sha256(data["config_sha256"], "config_sha256")
        sel_sha = require_sha256(data["strategy_selection_sha256"], "strategy_selection_sha256")
        sel_canon_sha = require_sha256(
            data["strategy_selection_canonical_sha256"], "strategy_selection_canonical_sha256"
        )
        rel_sha = require_sha256(data["release_manifest_sha256"], "release_manifest_sha256")
        feishu_sha = require_sha256(data["feishu_config_sha256"], "feishu_config_sha256")
    except StrategyContractError as exc:
        raise SelectionError(exc.code, exc.detail) from exc

    dest = data["approved_destination"]
    if (
        type(dest) is not str
        or DESTINATION_RE.fullmatch(dest) is None
        or dest.lower().startswith(_SECRET_PREFIXES)
        or any(word in dest.lower() for word in _SECRET_SUBSTRINGS)
    ):
        raise SelectionError("INVALID_APPROVED_DESTINATION")

    if data["revoked"] is not False:
        raise SelectionError("APPROVAL_REVOKED_OR_INVALID")

    valid_from = _parse_utc_iso8601(data["valid_from_utc"], "valid_from_utc")
    valid_until = _parse_utc_iso8601(data["valid_until_utc"], "valid_until_utc")
    if not (valid_from < valid_until):
        raise SelectionError("INVALID_APPROVAL_WINDOW", "valid_from >= valid_until")
    if not (valid_from <= now_utc < valid_until):
        raise SelectionError("APPROVAL_EXPIRED_OR_NOT_YET_VALID")

    return SelectionApprovalBinding(
        schema=APPROVAL_SCHEMA,
        approval_id=approval_id,
        config_sha256=config_sha,
        strategy_selection_sha256=sel_sha,
        strategy_selection_canonical_sha256=sel_canon_sha,
        release_manifest_sha256=rel_sha,
        feishu_config_sha256=feishu_sha,
        approved_destination=dest,
        valid_from_utc=valid_from,
        valid_until_utc=valid_until,
        revoked=False,
        raw_sha256=raw_sha,
    )


def validate_selection_and_approval(
    *,
    selection_path: Path | None,
    approval_path: Path | None = None,
    config_path: Path | None = None,
    release_manifest_path: Path | None = None,
    feishu_config_path: Path | None = None,
    now_utc: datetime | None = None,
    catalog: StrategyCatalog = DEFAULT_STRATEGY_CATALOG,
    expected_uid: int | None = None,
    require_owner_only_mode: bool = False,
    allow_unapproved_synthetic: bool = False,
) -> ValidatedSelectionBundle:
    """Atomically validate selection + approval + all bound files before cycle start.

    When approval_path is None:
    - Absent selection_path cleanly returns the frozen B2@1 default.
    - Explicit selection_path FAILS CLOSED with APPROVAL_REQUIRED_FOR_EXPLICIT_SELECTION
      unless allow_unapproved_synthetic=True is explicitly requested for offline synthetic tests.
    """
    if type(allow_unapproved_synthetic) is not bool:
        raise SelectionError("INVALID_BOOLEAN", "allow_unapproved_synthetic")

    if approval_path is None:
        if selection_path is None or not os.path.lexists(selection_path):
            return ValidatedSelectionBundle(
                selection=default_b2_selection(catalog),
                approval=None,
                bound_file_digests={},
            )
        if not allow_unapproved_synthetic:
            raise SelectionError(
                "APPROVAL_REQUIRED_FOR_EXPLICIT_SELECTION",
                str(selection_path),
            )
        selection = load_selection_file(
            selection_path,
            catalog=catalog,
            allow_absent_default=False,
            expected_uid=expected_uid,
            require_owner_only_mode=require_owner_only_mode,
        )
        return ValidatedSelectionBundle(
            selection=selection,
            approval=None,
            bound_file_digests=(
                {"strategy_selection_sha256": selection.raw_sha256}
                if selection.raw_sha256 is not None
                else {}
            ),
        )

    if now_utc is None:
        raise SelectionError("UTC_CLOCK_REQUIRED", "now_utc required when approval_path is provided")
    if selection_path is None or not os.path.lexists(selection_path):
        raise SelectionError("SELECTION_FILE_MISSING_FOR_APPROVAL")

    approval = load_approval_file(
        approval_path,
        now_utc=now_utc,
        expected_uid=expected_uid,
        require_owner_only_mode=require_owner_only_mode,
    )
    selection = load_selection_file(
        selection_path,
        catalog=catalog,
        allow_absent_default=False,
        expected_uid=expected_uid,
        require_owner_only_mode=require_owner_only_mode,
    )
    assert selection.raw_sha256 is not None
    if not hmac.compare_digest(selection.raw_sha256, approval.strategy_selection_sha256):
        raise SelectionError("APPROVAL_SELECTION_RAW_HASH_MISMATCH")
    if not hmac.compare_digest(selection.canonical_sha256, approval.strategy_selection_canonical_sha256):
        raise SelectionError("APPROVAL_SELECTION_CANONICAL_HASH_MISMATCH")

    bound_digests: dict[str, str] = {
        "approval_raw_sha256": approval.raw_sha256,
        "strategy_selection_sha256": selection.raw_sha256,
        "strategy_selection_canonical_sha256": selection.canonical_sha256,
    }
    optional_checks = (
        ("config_sha256", config_path, approval.config_sha256, require_owner_only_mode),
        ("release_manifest_sha256", release_manifest_path, approval.release_manifest_sha256, False),
        ("feishu_config_sha256", feishu_config_path, approval.feishu_config_sha256, require_owner_only_mode),
    )
    for field_name, target_path, expected_sha, owner_only in optional_checks:
        if target_path is None:
            raise SelectionError("MISSING_BOUND_ARTIFACT_PATH", field_name)
        raw = read_safe_regular_bytes(
            target_path,
            label=field_name,
            max_bytes=MAX_BOUND_FILE_BYTES,
            expected_uid=expected_uid,
            require_owner_only_mode=owner_only,
        )
        actual_sha = hashlib.sha256(raw).hexdigest()
        if not hmac.compare_digest(actual_sha, expected_sha):
            raise SelectionError("APPROVAL_ARTIFACT_HASH_MISMATCH", field_name)
        bound_digests[field_name] = actual_sha

    return ValidatedSelectionBundle(
        selection=selection,
        approval=approval,
        bound_file_digests=bound_digests,
    )


class SelectionManager:
    """Atomic cycle-boundary selection reloader with auditable last accepted identity."""

    def __init__(
        self,
        *,
        catalog: StrategyCatalog = DEFAULT_STRATEGY_CATALOG,
        selection_path: Path | None = None,
        approval_path: Path | None = None,
        config_path: Path | None = None,
        release_manifest_path: Path | None = None,
        feishu_config_path: Path | None = None,
        expected_uid: int | None = None,
        require_owner_only_mode: bool = False,
        allow_unapproved_synthetic: bool = False,
    ) -> None:
        if type(allow_unapproved_synthetic) is not bool:
            raise SelectionError("INVALID_BOOLEAN", "allow_unapproved_synthetic")
        self._catalog = catalog
        self._selection_path = selection_path
        self._approval_path = approval_path
        self._config_path = config_path
        self._release_manifest_path = release_manifest_path
        self._feishu_config_path = feishu_config_path
        self._expected_uid = expected_uid
        self._require_owner_only_mode = require_owner_only_mode
        self._allow_unapproved_synthetic = allow_unapproved_synthetic
        self._active: ActiveSelectionSnapshot | None = None
        self._audit_log: list[SelectionAuditEvent] = []

    @property
    def allow_unapproved_synthetic(self) -> bool:
        return self._allow_unapproved_synthetic

    @property
    def catalog(self) -> StrategyCatalog:
        return self._catalog

    @property
    def active_snapshot(self) -> ActiveSelectionSnapshot | None:
        return self._active

    @property
    def last_accepted_identity(self) -> dict[str, Any] | None:
        return self._active.auditable_identity() if self._active is not None else None

    @property
    def audit_log(self) -> tuple[SelectionAuditEvent, ...]:
        return tuple(self._audit_log)

    def reload_at_cycle_boundary(
        self,
        *,
        cycle_ms: int,
        now_utc: datetime | None = None,
    ) -> ActiveSelectionSnapshot:
        """Validate entire selection+approval before activating; never activate bad config."""
        require_exact_int(cycle_ms, "cycle_ms", minimum=1)
        try:
            bundle = validate_selection_and_approval(
                selection_path=self._selection_path,
                approval_path=self._approval_path,
                config_path=self._config_path,
                release_manifest_path=self._release_manifest_path,
                feishu_config_path=self._feishu_config_path,
                now_utc=now_utc,
                catalog=self._catalog,
                expected_uid=self._expected_uid,
                require_owner_only_mode=self._require_owner_only_mode,
                allow_unapproved_synthetic=self._allow_unapproved_synthetic,
            )
        except SelectionError as exc:
            prev = self._active.selection if self._active is not None else None
            self._audit_log.append(
                SelectionAuditEvent(
                    cycle_ms=cycle_ms,
                    status="REJECTED",
                    error_code=exc.code,
                    error_detail=exc.detail,
                    attempted_path=str(self._selection_path) if self._selection_path else None,
                    active_selection_id=prev.selection_id if prev else None,
                    active_generation=prev.generation if prev else None,
                    active_canonical_sha256=prev.canonical_sha256 if prev else None,
                )
            )
            raise

        snapshot = ActiveSelectionSnapshot(
            bundle=bundle,
            accepted_at_cycle_ms=cycle_ms,
            source_path=str(self._selection_path) if self._selection_path else None,
            approval_path=str(self._approval_path) if self._approval_path else None,
        )
        self._active = snapshot
        self._audit_log.append(
            SelectionAuditEvent(
                cycle_ms=cycle_ms,
                status="ACCEPTED",
                error_code=None,
                error_detail=None,
                attempted_path=snapshot.source_path,
                active_selection_id=bundle.selection.selection_id,
                active_generation=bundle.selection.generation,
                active_canonical_sha256=bundle.selection.canonical_sha256,
            )
        )
        return snapshot

    def verify_snapshot_unchanged(
        self,
        snapshot: ActiveSelectionSnapshot,
        *,
        now_utc: datetime | None = None,
    ) -> None:
        """Re-verify on-disk selection + approval match the cycle-start snapshot (detects mid-cycle drift)."""
        current = validate_selection_and_approval(
            selection_path=self._selection_path,
            approval_path=self._approval_path,
            config_path=self._config_path,
            release_manifest_path=self._release_manifest_path,
            feishu_config_path=self._feishu_config_path,
            now_utc=now_utc,
            catalog=self._catalog,
            expected_uid=self._expected_uid,
            require_owner_only_mode=self._require_owner_only_mode,
            allow_unapproved_synthetic=self._allow_unapproved_synthetic,
        )
        if (
            current.selection.canonical_sha256 != snapshot.selection.canonical_sha256
            or current.selection.raw_sha256 != snapshot.selection.raw_sha256
            or (current.approval.raw_sha256 if current.approval else None)
            != (snapshot.approval.raw_sha256 if snapshot.approval else None)
            or dict(current.bound_file_digests) != dict(snapshot.bundle.bound_file_digests)
        ):
            raise SelectionError("SELECTION_OR_APPROVAL_DRIFT_MID_CYCLE")

    def inspect_mid_cycle_state(
        self,
        snapshot: ActiveSelectionSnapshot,
        *,
        now_utc: datetime | None = None,
        cycle_ms: int | None = None,
    ) -> MidCycleGuardVerdict:
        """Classify on-disk state relative to an active cycle-boundary snapshot without mutating it."""
        return self._classify_mid_cycle_state(
            selection_id=snapshot.selection.selection_id,
            selection_generation=snapshot.selection.generation,
            selection_canonical_sha256=snapshot.selection.canonical_sha256,
            selection_raw_sha256=snapshot.selection.raw_sha256,
            approval_raw_sha256=snapshot.approval.raw_sha256 if snapshot.approval else None,
            bound_file_digests=snapshot.bundle.bound_file_digests,
            is_default_fallback=snapshot.selection.is_default_fallback,
            now_utc=now_utc,
            cycle_ms=cycle_ms if cycle_ms is not None else snapshot.accepted_at_cycle_ms,
        )

    def inspect_mid_cycle_state_for_boundary(
        self,
        boundary: CycleBoundaryIdentity,
        *,
        now_utc: datetime | None = None,
    ) -> MidCycleGuardVerdict:
        """Classify on-disk state against a persisted CycleBoundaryIdentity (supports cold restart)."""
        return self._classify_mid_cycle_state(
            selection_id=boundary.selection_id,
            selection_generation=boundary.selection_generation,
            selection_canonical_sha256=boundary.selection_canonical_sha256,
            selection_raw_sha256=boundary.selection_raw_sha256,
            approval_raw_sha256=boundary.approval_raw_sha256,
            bound_file_digests=boundary.bound_file_digests,
            is_default_fallback=boundary.is_default_fallback,
            now_utc=now_utc,
            cycle_ms=boundary.cycle_ms,
        )

    def verify_final_publication_approval(
        self,
        boundary: CycleBoundaryIdentity,
        *,
        now_utc: datetime | None = None,
    ) -> FinalPublicationApprovalVerdict:
        """Explicit fail-closed final publication approval gate before any eligible cycle visibility."""
        checked_at = (
            now_utc.astimezone(UTC).isoformat().replace("+00:00", "Z")
            if now_utc is not None
            else None
        )
        # 1. Explicit approval binding invariants (unapproved non-default strictly forbidden operationally).
        if self._approval_path is not None and boundary.approval_raw_sha256 is None:
            return FinalPublicationApprovalVerdict(
                schema=FINAL_PUBLICATION_GUARD_SCHEMA,
                approved=False,
                classification="UNAUTHORIZED_STORAGE_DRIFT",
                error_code="FINAL_PUBLICATION_APPROVAL_MISSING",
                error_detail="approval_path configured but boundary has no approval digest",
                cycle_id=boundary.cycle_id,
                selection_canonical_sha256=boundary.selection_canonical_sha256,
                approval_id=boundary.approval_id,
                approval_raw_sha256=boundary.approval_raw_sha256,
                checked_at_utc=checked_at,
            )
        if boundary.approval_raw_sha256 is None and not boundary.is_default_fallback:
            if not self._allow_unapproved_synthetic:
                return FinalPublicationApprovalVerdict(
                    schema=FINAL_PUBLICATION_GUARD_SCHEMA,
                    approved=False,
                    classification="UNAUTHORIZED_STORAGE_DRIFT",
                    error_code="APPROVAL_REQUIRED_FOR_EXPLICIT_SELECTION",
                    error_detail="final publication denied without approval",
                    cycle_id=boundary.cycle_id,
                    selection_canonical_sha256=boundary.selection_canonical_sha256,
                    approval_id=boundary.approval_id,
                    approval_raw_sha256=boundary.approval_raw_sha256,
                    checked_at_utc=checked_at,
                )
            if boundary.evidence_lane != "SYNTHETIC_QA_ONLY":
                return FinalPublicationApprovalVerdict(
                    schema=FINAL_PUBLICATION_GUARD_SCHEMA,
                    approved=False,
                    classification="UNAUTHORIZED_STORAGE_DRIFT",
                    error_code="UNAPPROVED_SELECTION_GENUINE_FORBIDDEN",
                    error_detail=boundary.evidence_lane,
                    cycle_id=boundary.cycle_id,
                    selection_canonical_sha256=boundary.selection_canonical_sha256,
                    approval_id=boundary.approval_id,
                    approval_raw_sha256=boundary.approval_raw_sha256,
                    checked_at_utc=checked_at,
                )

        # 2. Live on-disk re-verification of approval, validity window, revocation, and bound digests.
        verdict = self.inspect_mid_cycle_state_for_boundary(boundary, now_utc=now_utc)
        deferred_next = (
            {
                "selection_id": verdict.detected_selection_id,
                "generation": verdict.detected_generation,
                "selection_canonical_sha256": verdict.detected_selection_canonical_sha256,
                "approval_id": verdict.detected_approval_id,
            }
            if verdict.classification == "NEXT_GENERATION_PENDING"
            else None
        )
        if verdict.halt_required or not verdict.proceed:
            return FinalPublicationApprovalVerdict(
                schema=FINAL_PUBLICATION_GUARD_SCHEMA,
                approved=False,
                classification=verdict.classification,
                error_code=verdict.error_code or "FINAL_PUBLICATION_APPROVAL_DENIED",
                error_detail=verdict.error_detail,
                cycle_id=boundary.cycle_id,
                selection_canonical_sha256=boundary.selection_canonical_sha256,
                approval_id=boundary.approval_id,
                approval_raw_sha256=boundary.approval_raw_sha256,
                checked_at_utc=checked_at,
                deferred_next_generation=freeze_value(deferred_next) if deferred_next else None,
            )

        self._audit_log.append(
            SelectionAuditEvent(
                cycle_ms=boundary.cycle_ms,
                status="FINAL_PUBLICATION_APPROVED",
                error_code=None,
                error_detail=verdict.classification,
                attempted_path=str(self._selection_path) if self._selection_path else None,
                active_selection_id=boundary.selection_id,
                active_generation=boundary.selection_generation,
                active_canonical_sha256=boundary.selection_canonical_sha256,
            )
        )
        return FinalPublicationApprovalVerdict(
            schema=FINAL_PUBLICATION_GUARD_SCHEMA,
            approved=True,
            classification=verdict.classification,
            error_code=None,
            error_detail=None,
            cycle_id=boundary.cycle_id,
            selection_canonical_sha256=boundary.selection_canonical_sha256,
            approval_id=boundary.approval_id,
            approval_raw_sha256=boundary.approval_raw_sha256,
            checked_at_utc=checked_at,
            deferred_next_generation=freeze_value(deferred_next) if deferred_next else None,
        )

    def _classify_error(
        self, exc: SelectionError, *, had_approval: bool
    ) -> tuple[str, str, str]:
        code = exc.code
        detail = exc.detail
        if code in _APPROVAL_REVOKED_CODES:
            return "APPROVAL_REVOKED", code, detail
        if code in _APPROVAL_EXPIRED_CODES:
            return "APPROVAL_EXPIRED", code, detail
        if code in _TRANSIENT_FAILURE_CODES:
            return "TRANSIENT_FAILURE", code, detail
        if code in _STORAGE_CORRUPTION_CODES:
            return "STORAGE_CORRUPTION", code, detail
        if code == "UNSAFE_OR_UNREADABLE_FILE":
            if had_approval and self._approval_path is not None and not os.path.lexists(self._approval_path):
                return "APPROVAL_REVOKED", "APPROVAL_FILE_MISSING_MID_CYCLE", detail
            for p in (
                self._selection_path,
                self._approval_path,
                self._config_path,
                self._release_manifest_path,
                self._feishu_config_path,
            ):
                if p is not None and os.path.islink(p):
                    return "STORAGE_CORRUPTION", code, detail
            return "UNAUTHORIZED_STORAGE_DRIFT", code, detail
        if code == "UNSAFE_OR_MISSING_DIRECTORY":
            return "STORAGE_CORRUPTION", code, detail
        return "UNAUTHORIZED_STORAGE_DRIFT", code, detail

    def _classify_mid_cycle_state(
        self,
        *,
        selection_id: str,
        selection_generation: int,
        selection_canonical_sha256: str,
        selection_raw_sha256: str | None,
        approval_raw_sha256: str | None,
        bound_file_digests: Mapping[str, str],
        is_default_fallback: bool,
        now_utc: datetime | None,
        cycle_ms: int,
    ) -> MidCycleGuardVerdict:
        """Inspect on-disk state without ever modifying self._active."""
        had_approval = approval_raw_sha256 is not None
        try:
            current = validate_selection_and_approval(
                selection_path=self._selection_path,
                approval_path=self._approval_path,
                config_path=self._config_path,
                release_manifest_path=self._release_manifest_path,
                feishu_config_path=self._feishu_config_path,
                now_utc=now_utc,
                catalog=self._catalog,
                expected_uid=self._expected_uid,
                require_owner_only_mode=self._require_owner_only_mode,
                allow_unapproved_synthetic=self._allow_unapproved_synthetic,
            )
        except SelectionError as exc:
            classification, err_code, err_detail = self._classify_error(
                exc, had_approval=had_approval
            )
            self._audit_log.append(
                SelectionAuditEvent(
                    cycle_ms=cycle_ms,
                    status=f"MID_CYCLE_{classification}",
                    error_code=err_code,
                    error_detail=err_detail,
                    attempted_path=str(self._selection_path) if self._selection_path else None,
                    active_selection_id=selection_id,
                    active_generation=selection_generation,
                    active_canonical_sha256=selection_canonical_sha256,
                )
            )
            return MidCycleGuardVerdict(
                classification=classification,
                proceed=False,
                halt_required=True,
                error_code=err_code,
                error_detail=err_detail,
            )
        except OSError as exc:
            err_detail = str(exc)
            self._audit_log.append(
                SelectionAuditEvent(
                    cycle_ms=cycle_ms,
                    status="MID_CYCLE_TRANSIENT_FAILURE",
                    error_code="TRANSIENT_STORAGE_IO_ERROR",
                    error_detail=err_detail,
                    attempted_path=str(self._selection_path) if self._selection_path else None,
                    active_selection_id=selection_id,
                    active_generation=selection_generation,
                    active_canonical_sha256=selection_canonical_sha256,
                )
            )
            return MidCycleGuardVerdict(
                classification="TRANSIENT_FAILURE",
                proceed=False,
                halt_required=True,
                error_code="TRANSIENT_STORAGE_IO_ERROR",
                error_detail=err_detail,
            )

        cur_appr_sha = current.approval.raw_sha256 if current.approval is not None else None
        if (
            current.selection.canonical_sha256 == selection_canonical_sha256
            and current.selection.raw_sha256 == selection_raw_sha256
            and cur_appr_sha == approval_raw_sha256
            and dict(current.bound_file_digests) == dict(bound_file_digests)
        ):
            return MidCycleGuardVerdict(
                classification="UNCHANGED",
                proceed=True,
                halt_required=False,
            )

        # Legitimate chained next-generation publication: strictly advancing generation with
        # cryptographic previous_selection_sha256 chain link and valid approval (when required).
        # Current cycle MUST NOT adopt it; it applies strictly at the next cycle boundary.
        is_valid_chained_next_gen = (
            not is_default_fallback
            and current.selection.generation > selection_generation
            and current.selection.previous_selection_sha256 == selection_canonical_sha256
            and (not had_approval or current.approval is not None)
        )
        if is_valid_chained_next_gen:
            detail = (
                f"deferred selection_id={current.selection.selection_id} "
                f"generation={current.selection.generation} to next cycle"
            )
            self._audit_log.append(
                SelectionAuditEvent(
                    cycle_ms=cycle_ms,
                    status="NEXT_GENERATION_DEFERRED_TO_NEXT_CYCLE",
                    error_code=None,
                    error_detail=detail,
                    attempted_path=str(self._selection_path) if self._selection_path else None,
                    active_selection_id=selection_id,
                    active_generation=selection_generation,
                    active_canonical_sha256=selection_canonical_sha256,
                )
            )
            return MidCycleGuardVerdict(
                classification="NEXT_GENERATION_PENDING",
                proceed=True,
                halt_required=False,
                error_code=None,
                error_detail=detail,
                detected_selection_id=current.selection.selection_id,
                detected_generation=current.selection.generation,
                detected_selection_canonical_sha256=current.selection.canonical_sha256,
                detected_approval_id=(
                    current.approval.approval_id if current.approval is not None else None
                ),
            )

        detail = (
            f"non-chained mid-cycle mutation: active_gen={selection_generation} "
            f"detected_gen={current.selection.generation} "
            f"prev_link_match={current.selection.previous_selection_sha256 == selection_canonical_sha256}"
        )
        self._audit_log.append(
            SelectionAuditEvent(
                cycle_ms=cycle_ms,
                status="MID_CYCLE_UNAUTHORIZED_STORAGE_DRIFT",
                error_code="SELECTION_OR_APPROVAL_DRIFT_MID_CYCLE",
                error_detail=detail,
                attempted_path=str(self._selection_path) if self._selection_path else None,
                active_selection_id=selection_id,
                active_generation=selection_generation,
                active_canonical_sha256=selection_canonical_sha256,
            )
        )
        return MidCycleGuardVerdict(
            classification="UNAUTHORIZED_STORAGE_DRIFT",
            proceed=False,
            halt_required=True,
            error_code="SELECTION_OR_APPROVAL_DRIFT_MID_CYCLE",
            error_detail=detail,
            detected_selection_id=current.selection.selection_id,
            detected_generation=current.selection.generation,
            detected_selection_canonical_sha256=current.selection.canonical_sha256,
            detected_approval_id=(
                current.approval.approval_id if current.approval is not None else None
            ),
        )


def build_selection_document(
    *,
    selection_id: str,
    generation: int,
    eligible_entry_key: tuple[str, str],
    eligible_symbols: Sequence[str],
    catalog: StrategyCatalog = DEFAULT_STRATEGY_CATALOG,
    drain_entries: Sequence[tuple[tuple[str, str], str, Sequence[str]]] = (),
    shadow_entries: Sequence[tuple[tuple[str, str], Sequence[str]]] = (),
    conflict_policy: str = "EXCLUSIVE_PER_SYMBOL",
    previous_selection_sha256: str | None = None,
) -> dict[str, Any]:
    """Build a canonical QUANT_STRATEGY_SELECTION_V1 dict pinned against catalog."""
    e_entry = catalog.get(*eligible_entry_key)
    doc: dict[str, Any] = {
        "schema": SELECTION_SCHEMA,
        "selection_id": selection_id,
        "generation": generation,
        "conflict_policy": conflict_policy,
        "eligible": {
            "strategy_id": e_entry.spec.strategy_id,
            "version": e_entry.spec.version,
            "spec_sha256": e_entry.spec.spec_sha256,
            "code_sha256": e_entry.spec.code_sha256,
            "observation_mode": "ELIGIBLE",
            "symbols": list(eligible_symbols),
        },
        "drain": [
            {
                "strategy_id": (d := catalog.get(*key)).spec.strategy_id,
                "version": d.spec.version,
                "spec_sha256": d.spec.spec_sha256,
                "code_sha256": d.spec.code_sha256,
                "observation_mode": "DRAIN_ONLY",
                "lane": lane,
                "symbols": list(syms),
            }
            for key, lane, syms in drain_entries
        ],
        "shadow": [
            {
                "strategy_id": (s := catalog.get(*key)).spec.strategy_id,
                "version": s.spec.version,
                "spec_sha256": s.spec.spec_sha256,
                "code_sha256": s.spec.code_sha256,
                "observation_mode": "SHADOW_OBSERVATION",
                "symbols": list(syms),
            }
            for key, syms in shadow_entries
        ],
        "previous_selection_sha256": previous_selection_sha256,
    }
    # Validate eagerly so invalid docs are never emitted.
    parse_selection_dict(doc, catalog=catalog)
    return doc
