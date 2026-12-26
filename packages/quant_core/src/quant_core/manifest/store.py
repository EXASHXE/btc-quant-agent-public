"""Pure-stdlib atomic manifest store with optimistic concurrency and strict invariants."""

from __future__ import annotations

import fcntl
import os
import stat
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .._strict_json import (
    loads_strict_json_object,
    reject_json_constant,
    reject_json_float,
    unique_object_pairs_hook,
)
from ..portfolio_v2 import HOLD_STRATEGY_IDS, CandidateManifestV2
from ..strategy_contracts import (
    GOVERNANCE_CEILINGS,
    canonical_encode,
    require_contract,
    require_exact_int,
    require_sha256,
    require_strategy_id,
    require_version,
)
from ..strategy_v2 import ONE, ZERO, format_canonical_decimal, parse_strict_decimal
from .models import (
    ACTIVE_MANIFESTS_SCHEMA,
    DEFAULT_SHADOW_CAPITAL_TIERS,
    ManifestLoadError,
)

QUALIFICATIONS: frozenset[str] = frozenset({"QUALIFIED", "CANDIDATE", "HOLD", "RETIRED"})
STRATEGY_MODES: frozenset[str] = frozenset(
    {"INACTIVE", "SHADOW", "ACTIVE", "PAUSE_NEW_ENTRIES", "FLATTEN_AND_PAUSE"}
)
ACTIVE_EXPOSURE_MODES: frozenset[str] = frozenset(
    {"ACTIVE", "PAUSE_NEW_ENTRIES", "FLATTEN_AND_PAUSE"}
)
_LOCK_FILENAME = ".manifest_store.lock"
_CONFIG_FILENAME = "active_manifests.json"


class ManifestStoreConflictError(ManifestLoadError):
    """Raised when optimistic concurrency version check fails on ManifestStore write."""

    def __init__(
        self,
        code: str = "MANIFEST_VERSION_CONFLICT",
        detail: str = "",
        *,
        expected_version: int,
        actual_version: int,
    ) -> None:
        super().__init__(
            code,
            detail or f"expected_version={expected_version} != actual_version={actual_version}",
        )
        self.expected_version = expected_version
        self.actual_version = actual_version


def _reject_float(token: str) -> Any:
    reject_json_float(
        token,
        error_factory=lambda tok: ManifestLoadError("BINARY_FLOAT_FORBIDDEN", tok),
    )


def _reject_constant(token: str) -> Any:
    reject_json_constant(
        token,
        error_factory=lambda tok: ManifestLoadError("NON_FINITE_JSON_CONSTANT", tok),
    )


def _reject_dup_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    return unique_object_pairs_hook(
        pairs,
        error_factory=lambda key: ManifestLoadError("DUPLICATE_JSON_KEY", key),
    )


def _loads_strict_manifest_json(raw: str) -> dict[str, Any]:
    return loads_strict_json_object(
        raw,
        parse_float=_reject_float,
        parse_constant=_reject_constant,
        object_pairs_hook=_reject_dup_keys,
        require_object=True,
        decode_error_factory=lambda exc: ManifestLoadError("INVALID_MANIFEST_CONFIG", str(exc)),
    )


def _is_hold_id(strategy_id: str) -> bool:
    return strategy_id in HOLD_STRATEGY_IDS or strategy_id.upper() in HOLD_STRATEGY_IDS


def _normalize_rel_manifest_path(raw: str | None) -> str | None:
    if raw is None:
        return None
    if type(raw) is not str or not raw.strip():
        raise ManifestLoadError("INVALID_MANIFEST_PATH", repr(raw))
    if "\x00" in raw or "\\" in raw or raw.startswith("/"):
        raise ManifestLoadError("UNSAFE_MANIFEST_PATH", repr(raw))
    parts = Path(raw).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ManifestLoadError("UNSAFE_MANIFEST_PATH", repr(raw))
    return Path(*parts).as_posix()


def _validate_no_symlink_in_chain(base_dir: Path, target: Path, *, require_exists: bool) -> Path:
    base_resolved = base_dir.resolve()
    if base_dir.is_symlink():
        raise ManifestLoadError("SYMLINK_FORBIDDEN", str(base_dir))
    if target.is_absolute():
        try:
            rel = target.relative_to(base_dir)
        except ValueError as exc:
            raise ManifestLoadError("PATH_TRAVERSAL_FORBIDDEN", str(target)) from exc
    else:
        rel = target
    if not rel.parts or any(part in ("", ".", "..") for part in rel.parts):
        raise ManifestLoadError("PATH_TRAVERSAL_FORBIDDEN", str(target))

    cur = base_dir
    for idx, part in enumerate(rel.parts):
        cur = cur / part
        try:
            info = cur.lstat()
        except FileNotFoundError:
            if require_exists:
                raise ManifestLoadError("MANIFEST_FILE_NOT_FOUND", str(cur)) from None
            break
        if stat.S_ISLNK(info.st_mode):
            raise ManifestLoadError("SYMLINK_FORBIDDEN", str(cur))
        is_last = idx == len(rel.parts) - 1
        if is_last and require_exists and not stat.S_ISREG(info.st_mode):
            raise ManifestLoadError("UNSAFE_MANIFEST_FILE", str(cur))
        if not is_last and not stat.S_ISDIR(info.st_mode):
            raise ManifestLoadError("UNSAFE_MANIFEST_DIR", str(cur))

    full = base_dir / rel
    resolved = full.resolve()
    if not resolved.is_relative_to(base_resolved):
        raise ManifestLoadError("PATH_TRAVERSAL_FORBIDDEN", str(target))
    return resolved


def _freeze_dev_metrics(raw: Mapping[str, Any] | None) -> Mapping[str, str] | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ManifestLoadError("INVALID_DEV_METRICS", type(raw).__name__)
    out: dict[str, str] = {}
    for k, v in sorted(raw.items()):
        if type(k) is not str or not k.strip():
            raise ManifestLoadError("INVALID_DEV_METRICS_KEY", repr(k))
        if isinstance(v, (float, bool)) or type(v) is not str:
            raise ManifestLoadError("INVALID_DEV_METRICS_VALUE", f"{k}={type(v).__name__}")
        out[k] = v
    return MappingProxyType(out)


def _parse_allocation(raw: Decimal | str | int) -> Decimal:
    if isinstance(raw, (float, bool)):
        raise ManifestLoadError("BINARY_FLOAT_FORBIDDEN", repr(raw))
    dec = parse_strict_decimal(raw, "allocation", nonnegative=True)
    assert dec is not None
    if dec > ONE:
        raise ManifestLoadError("INVALID_ALLOCATION", f"allocation={dec} > 1")
    return ZERO if dec == ZERO else dec


@dataclass(frozen=True, slots=True)
class StrategyCatalogEntry:
    """Declarative strategy catalog entry stored atomically in active_manifests.json."""

    strategy_id: str
    strategy_version: str
    manifest_path: str | None
    qualification: str
    mode: str
    allocation: Decimal = ZERO
    dev_metrics: Mapping[str, str] | None = None
    spec_sha256: str | None = None
    artifact_sha256: str | None = None
    governance_ceiling: str = "SHADOW_ONLY"

    def __post_init__(self) -> None:
        sid = require_strategy_id(self.strategy_id)
        sver = require_version(self.strategy_version)
        if self.qualification not in QUALIFICATIONS:
            raise ManifestLoadError("INVALID_QUALIFICATION", repr(self.qualification))
        if self.mode not in STRATEGY_MODES:
            raise ManifestLoadError("INVALID_STRATEGY_MODE", repr(self.mode))
        if self.governance_ceiling not in GOVERNANCE_CEILINGS:
            raise ManifestLoadError("INVALID_GOVERNANCE_CEILING", repr(self.governance_ceiling))

        alloc = _parse_allocation(self.allocation)
        rel_path = _normalize_rel_manifest_path(self.manifest_path)
        if self.qualification in ("QUALIFIED", "CANDIDATE") and rel_path is None:
            raise ManifestLoadError("MISSING_MANIFEST_PATH", sid)

        spec_sha = (
            require_sha256(self.spec_sha256, "spec_sha256")
            if self.spec_sha256 is not None
            else None
        )
        art_sha = (
            require_sha256(self.artifact_sha256, "artifact_sha256")
            if self.artifact_sha256 is not None
            else None
        )
        if self.qualification == "QUALIFIED" and (spec_sha is None or art_sha is None):
            raise ManifestLoadError("MISSING_MANIFEST_DIGEST", sid)

        if _is_hold_id(sid):
            if self.qualification not in ("HOLD", "RETIRED"):
                raise ManifestLoadError("STRATEGY_ON_HOLD", sid)
            if self.mode != "INACTIVE" or alloc > ZERO:
                raise ManifestLoadError("STRATEGY_ON_HOLD", sid)

        if self.qualification != "QUALIFIED" and (self.mode != "INACTIVE" or alloc > ZERO):
            raise ManifestLoadError("STRATEGY_NOT_QUALIFIED", f"{sid}:{self.qualification}")

        if self.mode in ("INACTIVE", "SHADOW") and alloc > ZERO:
            raise ManifestLoadError("NON_ACTIVE_ALLOCATION_FORBIDDEN", f"{sid}:{self.mode}")

        if self.mode in ACTIVE_EXPOSURE_MODES:
            if alloc <= ZERO:
                raise ManifestLoadError("ALLOCATION_REQUIRED", sid)
            if self.governance_ceiling != "ELIGIBLE_ALLOWED":
                raise ManifestLoadError("SHADOW_ONLY_BLOCKED_FROM_LAYER3", sid)

        metrics = _freeze_dev_metrics(self.dev_metrics)
        object.__setattr__(self, "strategy_id", sid)
        object.__setattr__(self, "strategy_version", sver)
        object.__setattr__(self, "manifest_path", rel_path)
        object.__setattr__(self, "allocation", alloc)
        object.__setattr__(self, "dev_metrics", metrics)
        object.__setattr__(self, "spec_sha256", spec_sha)
        object.__setattr__(self, "artifact_sha256", art_sha)

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "manifest_path": self.manifest_path,
            "qualification": self.qualification,
            "mode": self.mode,
            "allocation": format_canonical_decimal(self.allocation) or "0",
            "dev_metrics": dict(self.dev_metrics) if self.dev_metrics is not None else None,
            "spec_sha256": self.spec_sha256,
            "artifact_sha256": self.artifact_sha256,
            "governance_ceiling": self.governance_ceiling,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> StrategyCatalogEntry:
        if not isinstance(data, Mapping):
            raise ManifestLoadError("INVALID_CATALOG_ENTRY", type(data).__name__)
        raw_alloc = data.get("allocation", "0")
        if isinstance(raw_alloc, (float, bool)):
            raise ManifestLoadError("BINARY_FLOAT_FORBIDDEN", repr(raw_alloc))
        return cls(
            strategy_id=data["strategy_id"],
            strategy_version=data["strategy_version"],
            manifest_path=data.get("manifest_path"),
            qualification=data["qualification"],
            mode=data["mode"],
            allocation=raw_alloc,
            dev_metrics=data.get("dev_metrics"),
            spec_sha256=data.get("spec_sha256"),
            artifact_sha256=data.get("artifact_sha256"),
            governance_ceiling=data.get("governance_ceiling", "SHADOW_ONLY"),
        )


@dataclass(frozen=True, slots=True)
class ManifestStoreDocument:
    """Versioned atomic state of active_manifests.json with catalog + legacy compatibility."""

    schema_version: str = ACTIVE_MANIFESTS_SCHEMA
    config_version: int = 0
    active_config_version: int = 0
    reload_required: bool = False
    catalog: tuple[StrategyCatalogEntry, ...] = ()
    shadow_tiers_usdt: tuple[Decimal, ...] = DEFAULT_SHADOW_CAPITAL_TIERS

    def __post_init__(self) -> None:
        require_contract(self.schema_version == ACTIVE_MANIFESTS_SCHEMA, "INVALID_MANIFEST_SCHEMA")
        require_exact_int(self.config_version, "config_version", minimum=0)
        require_exact_int(self.active_config_version, "active_config_version", minimum=0)
        require_contract(type(self.reload_required) is bool, "INVALID_BOOLEAN", "reload_required")

        seen: set[str] = set()
        clean_entries: list[StrategyCatalogEntry] = []
        active_sum = ZERO
        for item in self.catalog:
            if not isinstance(item, StrategyCatalogEntry):
                raise ManifestLoadError("INVALID_CATALOG_ENTRY", type(item).__name__)
            if item.strategy_id in seen:
                raise ManifestLoadError("DUPLICATE_STRATEGY_ID", item.strategy_id)
            seen.add(item.strategy_id)
            if item.mode in ACTIVE_EXPOSURE_MODES:
                active_sum += item.allocation
            clean_entries.append(item)
        if active_sum > ONE:
            raise ManifestLoadError(
                "ALLOCATION_BUDGET_EXCEEDED",
                f"sum(active_allocations)={active_sum} > 1",
            )

        if isinstance(self.shadow_tiers_usdt, (str, bytes)) or not isinstance(
            self.shadow_tiers_usdt, Sequence
        ):
            raise ManifestLoadError("INVALID_SHADOW_TIERS")
        tiers: list[Decimal] = []
        for raw_tier in self.shadow_tiers_usdt:
            if isinstance(raw_tier, (float, bool)):
                raise ManifestLoadError("BINARY_FLOAT_FORBIDDEN", repr(raw_tier))
            dec = parse_strict_decimal(raw_tier, "shadow_tiers_usdt", positive=True)
            assert dec is not None
            tiers.append(dec)
        require_contract(len(tiers) > 0, "EMPTY_SHADOW_TIERS")

        object.__setattr__(self, "catalog", tuple(clean_entries))
        object.__setattr__(self, "shadow_tiers_usdt", tuple(sorted(set(tiers))))

    def entry_by_id(self, strategy_id: str) -> StrategyCatalogEntry | None:
        for entry in self.catalog:
            if entry.strategy_id == strategy_id:
                return entry
        return None

    def active_entries(self) -> tuple[StrategyCatalogEntry, ...]:
        return tuple(e for e in self.catalog if e.mode in ACTIVE_EXPOSURE_MODES and e.allocation > ZERO)

    def shadow_entries(self) -> tuple[StrategyCatalogEntry, ...]:
        return tuple(e for e in self.catalog if e.mode == "SHADOW")

    def to_canonical_dict(self) -> dict[str, Any]:
        active = self.active_entries()
        primary_manifest = (
            active[0].manifest_path
            if (len(active) == 1 and active[0].allocation == ONE and active[0].mode == "ACTIVE")
            else None
        )
        shadow_manifests = [e.manifest_path for e in self.shadow_entries() if e.manifest_path]
        return {
            "schema_version": self.schema_version,
            "config_version": self.config_version,
            "active_config_version": self.active_config_version,
            "reload_required": self.reload_required,
            "primary_manifest": primary_manifest,
            "shadow_manifests": shadow_manifests,
            "shadow_tiers_usdt": [format_canonical_decimal(t) or "0" for t in self.shadow_tiers_usdt],
            "catalog": [e.to_canonical_dict() for e in self.catalog],
        }


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _parse_legacy_ref_entry(
    ref: Any,
    *,
    manifests_dir: Path,
    mode: str,
    allocation: Decimal,
) -> StrategyCatalogEntry:
    if isinstance(ref, Mapping):
        raw_path = ref.get("manifest_path") or ref.get("manifest")
        if not isinstance(raw_path, str):
            raise ManifestLoadError("INVALID_MANIFEST_ENTRY_REF", repr(ref))
    elif isinstance(ref, str):
        raw_path = ref
    else:
        raise ManifestLoadError("INVALID_MANIFEST_ENTRY_REF", type(ref).__name__)

    rel = _normalize_rel_manifest_path(raw_path)
    assert rel is not None
    full = _validate_no_symlink_in_chain(manifests_dir, Path(rel), require_exists=True)
    manifest = CandidateManifestV2.from_json(full.read_text(encoding="utf-8"))
    if _is_hold_id(manifest.strategy_id):
        raise ManifestLoadError("STRATEGY_ON_HOLD", manifest.strategy_id)
    eff_mode = mode
    eff_alloc = allocation
    if eff_mode in ACTIVE_EXPOSURE_MODES and manifest.governance_ceiling != "ELIGIBLE_ALLOWED":
        raise ManifestLoadError("SHADOW_ONLY_BLOCKED_FROM_LAYER3", manifest.strategy_id)
    return StrategyCatalogEntry(
        strategy_id=manifest.strategy_id,
        strategy_version=manifest.strategy_version,
        manifest_path=rel,
        qualification="QUALIFIED",
        mode=eff_mode,
        allocation=eff_alloc,
        dev_metrics=None,
        spec_sha256=manifest.spec_sha256,
        artifact_sha256=manifest.artifact_sha256,
        governance_ceiling=manifest.governance_ceiling,
    )


class ManifestStore:
    """Atomic, flock-serialized, optimistic-locked store for active_manifests.json."""

    def __init__(self, state_root: Path | str) -> None:
        self.state_root = Path(state_root).resolve()
        self.manifests_dir = self.state_root / "manifests"
        self.config_path = self.manifests_dir / _CONFIG_FILENAME

    def exists(self) -> bool:
        try:
            info = self.config_path.lstat()
        except FileNotFoundError:
            return False
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise ManifestLoadError("SYMLINK_FORBIDDEN", str(self.config_path))
        return True

    def _ensure_manifests_dir(self) -> None:
        if self.manifests_dir.is_symlink():
            raise ManifestLoadError("SYMLINK_FORBIDDEN", str(self.manifests_dir))
        self.manifests_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.manifests_dir.is_symlink():
            raise ManifestLoadError("SYMLINK_FORBIDDEN", str(self.manifests_dir))

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self._ensure_manifests_dir()
        lock_path = self.manifests_dir / _LOCK_FILENAME
        if lock_path.is_symlink():
            raise ManifestLoadError("SYMLINK_FORBIDDEN", str(lock_path))
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(lock_path), flags, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _parse_document(self, raw: Mapping[str, Any]) -> ManifestStoreDocument:
        schema = raw.get("schema_version")
        if schema != ACTIVE_MANIFESTS_SCHEMA:
            raise ManifestLoadError("INVALID_MANIFEST_CONFIG_SCHEMA", repr(schema))

        raw_tiers = raw.get("shadow_tiers_usdt")
        tiers: tuple[Decimal, ...] = DEFAULT_SHADOW_CAPITAL_TIERS
        if raw_tiers is not None:
            if isinstance(raw_tiers, (str, bytes)) or not isinstance(raw_tiers, Sequence):
                raise ManifestLoadError("INVALID_SHADOW_TIERS")
            parsed_tiers: list[Decimal] = []
            for t in raw_tiers:
                if isinstance(t, (float, bool)):
                    raise ManifestLoadError("BINARY_FLOAT_FORBIDDEN", repr(t))
                dec = parse_strict_decimal(t, "shadow_tiers_usdt", positive=True)
                assert dec is not None
                parsed_tiers.append(dec)
            tiers = tuple(sorted(set(parsed_tiers)))

        if "catalog" in raw:
            raw_cat = raw["catalog"]
            if not isinstance(raw_cat, list):
                raise ManifestLoadError("INVALID_CATALOG", type(raw_cat).__name__)
            entries: list[StrategyCatalogEntry] = []
            for item in raw_cat:
                entry = StrategyCatalogEntry.from_mapping(item)
                if entry.manifest_path is not None:
                    _validate_no_symlink_in_chain(
                        self.manifests_dir,
                        Path(entry.manifest_path),
                        require_exists=(entry.qualification == "QUALIFIED"),
                    )
                entries.append(entry)
            return ManifestStoreDocument(
                schema_version=schema,
                config_version=raw.get("config_version", 0),
                active_config_version=raw.get("active_config_version", 0),
                reload_required=raw.get("reload_required", False),
                catalog=tuple(entries),
                shadow_tiers_usdt=tiers,
            )

        # Backward-compatible legacy active_manifests.json reader.
        entries_by_id: dict[str, StrategyCatalogEntry] = {}
        primary_ref = raw.get("primary_manifest")
        if primary_ref is not None:
            p_entry = _parse_legacy_ref_entry(
                primary_ref,
                manifests_dir=self.manifests_dir,
                mode="ACTIVE",
                allocation=ONE,
            )
            entries_by_id[p_entry.strategy_id] = p_entry

        raw_shadows = raw.get("shadow_manifests")
        if raw_shadows is not None:
            shadow_iter: Sequence[Any]
            if isinstance(raw_shadows, Mapping):
                shadow_iter = list(raw_shadows.values())
            elif isinstance(raw_shadows, Sequence) and not isinstance(raw_shadows, (str, bytes)):
                shadow_iter = raw_shadows
            else:
                raise ManifestLoadError("INVALID_SHADOW_MANIFESTS")
            for sref in shadow_iter:
                s_entry = _parse_legacy_ref_entry(
                    sref,
                    manifests_dir=self.manifests_dir,
                    mode="SHADOW",
                    allocation=ZERO,
                )
                existing = entries_by_id.get(s_entry.strategy_id)
                if existing is not None:
                    if (
                        existing.spec_sha256 != s_entry.spec_sha256
                        or existing.artifact_sha256 != s_entry.artifact_sha256
                    ):
                        raise ManifestLoadError("DUPLICATE_STRATEGY_ID", s_entry.strategy_id)
                    continue
                entries_by_id[s_entry.strategy_id] = s_entry

        return ManifestStoreDocument(
            schema_version=schema,
            config_version=0,
            active_config_version=0,
            reload_required=False,
            catalog=tuple(entries_by_id.values()),
            shadow_tiers_usdt=tiers,
        )

    def _load_unlocked(self) -> ManifestStoreDocument:
        if not self.exists():
            return ManifestStoreDocument()
        raw_text = self.config_path.read_text(encoding="utf-8")
        raw = _loads_strict_manifest_json(raw_text)
        return self._parse_document(raw)

    def load(self) -> ManifestStoreDocument:
        if self.manifests_dir.is_symlink():
            raise ManifestLoadError("SYMLINK_FORBIDDEN", str(self.manifests_dir))
        if not self.exists():
            return ManifestStoreDocument()
        return self._load_unlocked()

    def _atomic_write_doc(self, doc: ManifestStoreDocument) -> None:
        self._ensure_manifests_dir()
        if self.config_path.is_symlink():
            raise ManifestLoadError("SYMLINK_FORBIDDEN", str(self.config_path))
        payload = canonical_encode(doc.to_canonical_dict()) + "\n"
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=self.manifests_dir,
                prefix=".active_manifests.",
                suffix=".tmp",
                mode="w",
                encoding="utf-8",
                delete=False,
            ) as fh:
                tmp_path = Path(fh.name)
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self.config_path)
            tmp_path = None
            _fsync_dir(self.manifests_dir)
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    def _save_unlocked(
        self,
        doc: ManifestStoreDocument,
        *,
        expected_version: int | None = None,
        bump_active_version: bool = False,
    ) -> ManifestStoreDocument:
        current = self._load_unlocked()
        if expected_version is not None:
            require_exact_int(expected_version, "expected_version", minimum=0)
            if current.config_version != expected_version:
                raise ManifestStoreConflictError(
                    "MANIFEST_VERSION_CONFLICT",
                    expected_version=expected_version,
                    actual_version=current.config_version,
                )
        for entry in doc.catalog:
            if entry.manifest_path is not None:
                _validate_no_symlink_in_chain(
                    self.manifests_dir,
                    Path(entry.manifest_path),
                    require_exists=(entry.qualification == "QUALIFIED"),
                )
        updated = ManifestStoreDocument(
            schema_version=ACTIVE_MANIFESTS_SCHEMA,
            config_version=current.config_version + 1,
            active_config_version=current.active_config_version + (1 if bump_active_version else 0),
            reload_required=doc.reload_required,
            catalog=doc.catalog,
            shadow_tiers_usdt=doc.shadow_tiers_usdt,
        )
        self._atomic_write_doc(updated)
        return updated

    def save(
        self,
        doc: ManifestStoreDocument,
        *,
        expected_version: int | None = None,
        bump_active_version: bool = False,
    ) -> ManifestStoreDocument:
        with self._locked():
            return self._save_unlocked(
                doc,
                expected_version=expected_version,
                bump_active_version=bump_active_version,
            )

    def register_strategy(
        self,
        entry: StrategyCatalogEntry,
        *,
        expected_version: int | None = None,
    ) -> ManifestStoreDocument:
        with self._locked():
            current = self._load_unlocked()
            if expected_version is not None:
                require_exact_int(expected_version, "expected_version", minimum=0)
                if current.config_version != expected_version:
                    raise ManifestStoreConflictError(
                        "MANIFEST_VERSION_CONFLICT",
                        expected_version=expected_version,
                        actual_version=current.config_version,
                    )
            entries = list(current.catalog)
            replaced = False
            for idx, existing in enumerate(entries):
                if existing.strategy_id == entry.strategy_id:
                    if existing.mode in ACTIVE_EXPOSURE_MODES:
                        raise ManifestLoadError(
                            "ACTIVE_STRATEGY_IMMUTABLE",
                            f"{entry.strategy_id} must be deactivated before re-registering",
                        )
                    entries[idx] = entry
                    replaced = True
                    break
            if not replaced:
                entries.append(entry)
            updated = ManifestStoreDocument(
                schema_version=ACTIVE_MANIFESTS_SCHEMA,
                config_version=current.config_version,
                active_config_version=current.active_config_version,
                reload_required=current.reload_required,
                catalog=tuple(entries),
                shadow_tiers_usdt=current.shadow_tiers_usdt,
            )
            return self._save_unlocked(
                updated,
                expected_version=current.config_version,
                bump_active_version=False,
            )

    def set_mode(
        self,
        strategy_id: str,
        target_mode: str,
        *,
        expected_version: int | None = None,
        mark_reload_required: bool = False,
        worker_active_version: int | None = None,
    ) -> ManifestStoreDocument:
        if _is_hold_id(strategy_id):
            raise ManifestLoadError("STRATEGY_ON_HOLD", strategy_id)
        if target_mode not in STRATEGY_MODES:
            raise ManifestLoadError("INVALID_STRATEGY_MODE", repr(target_mode))
        with self._locked():
            current = self._load_unlocked()
            if expected_version is not None:
                require_exact_int(expected_version, "expected_version", minimum=0)
                if current.config_version != expected_version:
                    raise ManifestStoreConflictError(
                        "MANIFEST_VERSION_CONFLICT",
                        expected_version=expected_version,
                        actual_version=current.config_version,
                    )
            entries = list(current.catalog)
            found_idx: int | None = None
            for idx, item in enumerate(entries):
                if item.strategy_id == strategy_id:
                    found_idx = idx
                    break
            if found_idx is None:
                raise ManifestLoadError("STRATEGY_NOT_FOUND", strategy_id)
            existing = entries[found_idx]
            if existing.qualification != "QUALIFIED":
                raise ManifestLoadError(
                    "STRATEGY_NOT_QUALIFIED", f"{strategy_id}:{existing.qualification}"
                )
            # A removed strategy may still be running. Its emergency pause belongs to
            # the worker checkpoint only. Never reactivate it in the pending catalog.
            if (
                worker_active_version is not None
                and worker_active_version != current.active_config_version
                and target_mode == "PAUSE_NEW_ENTRIES"
                and existing.mode not in ACTIVE_EXPOSURE_MODES
            ):
                return current
            # Recheck under flock. An allocation can commit after route prevalidation.
            if target_mode in ("SHADOW", "INACTIVE") and existing.mode in ACTIVE_EXPOSURE_MODES:
                raise ManifestLoadError("ACTIVE_STRATEGY_REQUIRES_ALLOCATIONS_OR_FLATTEN", strategy_id)
            new_alloc = ZERO if target_mode in ("INACTIVE", "SHADOW") else existing.allocation
            entries[found_idx] = StrategyCatalogEntry(
                strategy_id=existing.strategy_id,
                strategy_version=existing.strategy_version,
                manifest_path=existing.manifest_path,
                qualification=existing.qualification,
                mode=target_mode,
                allocation=new_alloc,
                dev_metrics=existing.dev_metrics,
                spec_sha256=existing.spec_sha256,
                artifact_sha256=existing.artifact_sha256,
                governance_ceiling=existing.governance_ceiling,
            )
            updated = ManifestStoreDocument(
                schema_version=ACTIVE_MANIFESTS_SCHEMA,
                config_version=current.config_version,
                active_config_version=current.active_config_version,
                reload_required=(current.reload_required or mark_reload_required),
                catalog=tuple(entries),
                shadow_tiers_usdt=current.shadow_tiers_usdt,
            )
            return self._save_unlocked(
                updated,
                expected_version=current.config_version,
                bump_active_version=False,
            )

    def set_allocations(
        self,
        allocations: Mapping[str, Decimal | str | int],
        *,
        expected_version: int | None = None,
        mark_reload_required: bool = True,
    ) -> ManifestStoreDocument:
        if not isinstance(allocations, Mapping):
            raise ManifestLoadError("INVALID_ALLOCATIONS", type(allocations).__name__)
        parsed_allocs: dict[str, Decimal] = {}
        for sid, raw_val in allocations.items():
            if type(sid) is not str:
                raise ManifestLoadError("INVALID_STRATEGY_ID", repr(sid))
            if _is_hold_id(sid):
                raise ManifestLoadError("STRATEGY_ON_HOLD", sid)
            parsed_allocs[sid] = _parse_allocation(raw_val)
        if sum(parsed_allocs.values(), ZERO) > ONE:
            raise ManifestLoadError("ALLOCATION_BUDGET_EXCEEDED")

        with self._locked():
            current = self._load_unlocked()
            if expected_version is not None:
                require_exact_int(expected_version, "expected_version", minimum=0)
                if current.config_version != expected_version:
                    raise ManifestStoreConflictError(
                        "MANIFEST_VERSION_CONFLICT",
                        expected_version=expected_version,
                        actual_version=current.config_version,
                    )
            by_id = {e.strategy_id: e for e in current.catalog}
            for sid, alloc in parsed_allocs.items():
                if sid not in by_id:
                    raise ManifestLoadError("STRATEGY_NOT_FOUND", sid)
                entry = by_id[sid]
                if entry.qualification != "QUALIFIED":
                    raise ManifestLoadError(
                        "STRATEGY_NOT_QUALIFIED", f"{sid}:{entry.qualification}"
                    )
                if alloc > ZERO and entry.governance_ceiling != "ELIGIBLE_ALLOWED":
                    raise ManifestLoadError("SHADOW_ONLY_BLOCKED_FROM_LAYER3", sid)

            new_entries: list[StrategyCatalogEntry] = []
            for entry in current.catalog:
                alloc = parsed_allocs.get(entry.strategy_id, ZERO)
                if entry.qualification != "QUALIFIED":
                    new_entries.append(entry)
                    continue
                if alloc > ZERO:
                    new_mode = "ACTIVE"
                    new_alloc = alloc
                else:
                    new_mode = "SHADOW" if entry.mode == "SHADOW" else "INACTIVE"
                    new_alloc = ZERO
                new_entries.append(
                    StrategyCatalogEntry(
                        strategy_id=entry.strategy_id,
                        strategy_version=entry.strategy_version,
                        manifest_path=entry.manifest_path,
                        qualification=entry.qualification,
                        mode=new_mode,
                        allocation=new_alloc,
                        dev_metrics=entry.dev_metrics,
                        spec_sha256=entry.spec_sha256,
                        artifact_sha256=entry.artifact_sha256,
                        governance_ceiling=entry.governance_ceiling,
                    )
                )

            updated = ManifestStoreDocument(
                schema_version=ACTIVE_MANIFESTS_SCHEMA,
                config_version=current.config_version,
                active_config_version=current.active_config_version,
                reload_required=(current.reload_required or mark_reload_required),
                catalog=tuple(new_entries),
                shadow_tiers_usdt=current.shadow_tiers_usdt,
            )
            return self._save_unlocked(
                updated,
                expected_version=current.config_version,
                bump_active_version=True,
            )

    def mark_reloaded(self, loaded_active_config_version: int) -> ManifestStoreDocument:
        require_exact_int(loaded_active_config_version, "loaded_active_config_version", minimum=0)
        with self._locked():
            current = self._load_unlocked()
            if not current.reload_required or current.active_config_version != loaded_active_config_version:
                return current
            updated = ManifestStoreDocument(
                schema_version=ACTIVE_MANIFESTS_SCHEMA,
                config_version=current.config_version,
                active_config_version=current.active_config_version,
                reload_required=False,
                catalog=current.catalog,
                shadow_tiers_usdt=current.shadow_tiers_usdt,
            )
            return self._save_unlocked(
                updated,
                expected_version=current.config_version,
                bump_active_version=False,
            )


__all__ = [
    "ACTIVE_EXPOSURE_MODES",
    "QUALIFICATIONS",
    "STRATEGY_MODES",
    "ManifestStore",
    "ManifestStoreConflictError",
    "ManifestStoreDocument",
    "StrategyCatalogEntry",
]
