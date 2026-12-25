"""Pure-stdlib generic ManifestLoader for ABI-V4 CandidateManifestV2 & PortfolioPluginV2.

100% pure Python stdlib (zero third-party imports, zero quant_research imports).
Fail-closed verification order:
  1. Parse & validate CandidateManifestV2 (verifying spec_sha256).
  2. Resolve plugin artifact path without executing code.
  3. Verify raw artifact file SHA-256 == manifest.artifact_sha256 BEFORE importing/execing.
  4. Load module, instantiate plugin class, verify PortfolioPluginV2 protocol and exact
     manifest identity binding (plugin.manifest_v2 == manifest).
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import inspect
import json
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType, ModuleType
from typing import Any

from .portfolio_v2 import (
    HOLD_STRATEGY_IDS,
    CandidateManifestV2,
    CatastropheStopSpecV2,
    ExecutionProfileSpecV2,
    PortfolioPluginV2,
)
from .strategy_contracts import (
    StrategyContractError,
    freeze_value,
    require_contract,
    require_sha256,
)
from .strategy_v2 import parse_strict_decimal

ACTIVE_MANIFESTS_SCHEMA = "QUANT_ACTIVE_MANIFESTS_V1"
TRUSTED_PLUGIN_NAMESPACE = "quant_core.plugins"
_QUANT_CORE_PLUGINS_ROOT = (Path(__file__).resolve().parent / "plugins").resolve()
DEFAULT_SHADOW_CAPITAL_TIERS: tuple[Decimal, ...] = (
    Decimal("500"),
    Decimal("1000"),
    Decimal("2000"),
    Decimal("5000"),
)
_HASH_CHUNK_BYTES = 65_536


class ManifestLoadError(StrategyContractError):
    """Fail-closed error raised on manifest, hash, artifact, or plugin binding failures."""


def compute_file_sha256(path: Path | str) -> str:
    """Compute exact lowercase hex SHA-256 of a regular file on disk."""
    target = Path(path)
    if not target.is_file():
        raise ManifestLoadError("ARTIFACT_NOT_FOUND", str(target))
    h = hashlib.sha256()
    with target.open("rb") as fh:
        while chunk := fh.read(_HASH_CHUNK_BYTES):
            h.update(chunk)
    return h.hexdigest()


@dataclass(frozen=True, slots=True)
class LoadedPortfolioPlugin:
    """Verified, instantiated PortfolioPluginV2 paired with its immutable manifest."""

    manifest: CandidateManifestV2
    plugin: PortfolioPluginV2
    artifact_path: Path
    verified_spec_sha256: str
    verified_artifact_sha256: str
    manifest_path: Path | None = None
    observation_mode: str = "SHADOW_OBSERVATION"

    @property
    def strategy_id(self) -> str:
        return self.manifest.strategy_id

    @property
    def strategy_version(self) -> str:
        return self.manifest.strategy_version

    @property
    def spec_sha256(self) -> str:
        return self.manifest.spec_sha256

    @property
    def artifact_sha256(self) -> str:
        return self.manifest.artifact_sha256

    @property
    def symbols(self) -> tuple[str, ...]:
        return self.manifest.symbols

    def summary_dict(self) -> dict[str, Any]:
        return {
            "abi_version": self.manifest.abi_version,
            "strategy_id": self.manifest.strategy_id,
            "strategy_version": self.manifest.strategy_version,
            "spec_sha256": self.manifest.spec_sha256,
            "artifact_sha256": self.manifest.artifact_sha256,
            "observation_mode": self.observation_mode,
            "governance_ceiling": self.manifest.governance_ceiling,
            "symbols": list(self.manifest.symbols),
            "primary_cadence": self.manifest.primary_cadence,
            "active_cadence": self.manifest.active_cadence,
            "execution_profile": self.manifest.execution_profile.to_canonical_dict(),
            "catastrophe_stop": self.manifest.catastrophe_stop.to_canonical_dict(),
            "manifest_path": str(self.manifest_path) if self.manifest_path is not None else None,
            "artifact_path": str(self.artifact_path),
        }


@dataclass(frozen=True, slots=True)
class ManifestRegistry:
    """Declarative active strategy set loaded purely from manifest config (hot-swappable)."""

    primary: LoadedPortfolioPlugin | None = None
    shadow: tuple[LoadedPortfolioPlugin, ...] = ()
    shadow_tiers_usdt: tuple[Decimal, ...] = DEFAULT_SHADOW_CAPITAL_TIERS
    config_path: Path | None = None
    metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    @property
    def all_plugins(self) -> tuple[LoadedPortfolioPlugin, ...]:
        seen: set[tuple[str, str, str]] = set()
        out: list[LoadedPortfolioPlugin] = []
        for item in (*((self.primary,) if self.primary is not None else ()), *self.shadow):
            key = (item.strategy_id, item.spec_sha256, item.observation_mode)
            if key not in seen:
                seen.add(key)
                out.append(item)
        return tuple(out)

    def shadow_by_id(self) -> dict[str, LoadedPortfolioPlugin]:
        return {item.strategy_id: item for item in self.shadow}


def _resolve_relative_path(raw_path: str | Path, *, base_dir: Path | None) -> Path:
    p = Path(raw_path)
    if not p.is_absolute() and base_dir is not None:
        return (base_dir / p).resolve()
    return p.resolve()


def _instantiate_plugin(plugin_cls: type[Any], manifest: CandidateManifestV2) -> Any:
    """Instantiate plugin_cls passing manifest when accepted, else zero-arg."""
    if not isinstance(plugin_cls, type):
        raise ManifestLoadError("INVALID_PLUGIN_CLASS_OBJECT", repr(plugin_cls))
    sig = inspect.signature(plugin_cls)
    params = list(sig.parameters.values())
    if not params:
        return plugin_cls()
    if "manifest" in sig.parameters:
        return plugin_cls(manifest=manifest)
    first = params[0]
    if first.kind in (
        inspect.Parameter.POSITIONAL_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.VAR_POSITIONAL,
    ):
        return plugin_cls(manifest)
    return plugin_cls()


def _assert_not_hold(strategy_id: str) -> None:
    if strategy_id in HOLD_STRATEGY_IDS:
        raise ManifestLoadError("STRATEGY_ON_HOLD", strategy_id)


def _assert_full_manifest_equality(
    manifest: CandidateManifestV2,
    reported: Any,
) -> None:
    if not isinstance(reported, CandidateManifestV2):
        raise ManifestLoadError("INVALID_PLUGIN_MANIFEST_ATTR", type(reported).__name__)
    if (
        reported != manifest
        or reported.spec_sha256 != manifest.spec_sha256
        or reported.artifact_sha256 != manifest.artifact_sha256
        or reported.governance_ceiling != manifest.governance_ceiling
        or reported.data_pins != manifest.data_pins
        or reported.catastrophe_stop != manifest.catastrophe_stop
        or reported.execution_profile != manifest.execution_profile
        or reported.s2_max_staleness_ms != manifest.s2_max_staleness_ms
        or reported.to_canonical_dict() != manifest.to_canonical_dict()
    ):
        raise ManifestLoadError(
            "PLUGIN_MANIFEST_MISMATCH",
            f"loaded={manifest.strategy_id}@{manifest.spec_sha256[:12]} "
            f"!= plugin={reported.strategy_id}@{reported.spec_sha256[:12]}",
        )


def _verify_embedded_module_policy(module: ModuleType, manifest: CandidateManifestV2) -> None:
    """Cross-check embedded policy constants exported by standalone artifacts against manifest."""
    if hasattr(module, "STRATEGY_ID") and module.STRATEGY_ID != manifest.strategy_id:
        raise ManifestLoadError("PLUGIN_MANIFEST_MISMATCH", "embedded STRATEGY_ID mismatch")
    if hasattr(module, "STRATEGY_VERSION") and module.STRATEGY_VERSION != manifest.strategy_version:
        raise ManifestLoadError("PLUGIN_MANIFEST_MISMATCH", "embedded STRATEGY_VERSION mismatch")
    if hasattr(module, "SYMBOLS") and tuple(module.SYMBOLS) != manifest.symbols:
        raise ManifestLoadError("PLUGIN_MANIFEST_MISMATCH", "embedded SYMBOLS mismatch")
    if hasattr(module, "PRIMARY_CADENCE") and module.PRIMARY_CADENCE != manifest.primary_cadence:
        raise ManifestLoadError("PLUGIN_MANIFEST_MISMATCH", "embedded PRIMARY_CADENCE mismatch")
    if hasattr(module, "ACTIVE_CADENCE") and module.ACTIVE_CADENCE != manifest.active_cadence:
        raise ManifestLoadError("PLUGIN_MANIFEST_MISMATCH", "embedded ACTIVE_CADENCE mismatch")
    if hasattr(module, "WARMUP_BARS") and dict(module.WARMUP_BARS) != dict(manifest.warmup_bars):
        raise ManifestLoadError("PLUGIN_MANIFEST_MISMATCH", "embedded WARMUP_BARS mismatch")
    if (
        hasattr(module, "REQUIRED_S2_SERIES")
        and tuple(module.REQUIRED_S2_SERIES) != manifest.required_s2_series
    ):
        raise ManifestLoadError("PLUGIN_MANIFEST_MISMATCH", "embedded REQUIRED_S2_SERIES mismatch")
    if (
        hasattr(module, "S2_MAX_STALENESS_MS")
        and module.S2_MAX_STALENESS_MS != manifest.s2_max_staleness_ms
    ):
        raise ManifestLoadError("PLUGIN_MANIFEST_MISMATCH", "embedded S2_MAX_STALENESS_MS mismatch")
    if hasattr(module, "PARAMETERS") and freeze_value(module.PARAMETERS) != manifest.parameters:
        raise ManifestLoadError("PLUGIN_MANIFEST_MISMATCH", "embedded PARAMETERS mismatch")
    if (
        hasattr(module, "GOVERNANCE_CEILING")
        and module.GOVERNANCE_CEILING != manifest.governance_ceiling
    ):
        raise ManifestLoadError("PLUGIN_MANIFEST_MISMATCH", "embedded GOVERNANCE_CEILING mismatch")
    if hasattr(module, "DATA_PINS") and dict(module.DATA_PINS) != dict(manifest.data_pins):
        raise ManifestLoadError("PLUGIN_MANIFEST_MISMATCH", "embedded DATA_PINS mismatch")
    if hasattr(module, "EXECUTION_PROFILE"):
        emb_prof = (
            module.EXECUTION_PROFILE
            if isinstance(module.EXECUTION_PROFILE, ExecutionProfileSpecV2)
            else ExecutionProfileSpecV2.from_mapping(module.EXECUTION_PROFILE)
        )
        if emb_prof != manifest.execution_profile:
            raise ManifestLoadError(
                "PLUGIN_MANIFEST_MISMATCH", "embedded EXECUTION_PROFILE mismatch"
            )
    if hasattr(module, "CATASTROPHE_STOP"):
        emb_stop = (
            module.CATASTROPHE_STOP
            if isinstance(module.CATASTROPHE_STOP, CatastropheStopSpecV2)
            else CatastropheStopSpecV2.from_mapping(module.CATASTROPHE_STOP)
        )
        if emb_stop != manifest.catastrophe_stop:
            raise ManifestLoadError(
                "PLUGIN_MANIFEST_MISMATCH", "embedded CATASTROPHE_STOP mismatch"
            )


class ManifestLoader:
    """Fail-closed pure-stdlib loader for CandidateManifestV2 JSON + PortfolioPluginV2 code."""

    def __init__(
        self,
        *,
        search_dirs: Sequence[Path | str] = (),
        allowed_artifact_roots: Sequence[Path | str] | None = None,
        allowed_module_prefixes: Sequence[str] = (TRUSTED_PLUGIN_NAMESPACE,),
    ) -> None:
        self.search_dirs: tuple[Path, ...] = tuple(Path(d).resolve() for d in search_dirs)
        self.allowed_artifact_roots: tuple[Path, ...] | None = (
            tuple(Path(d).resolve() for d in allowed_artifact_roots)
            if allowed_artifact_roots is not None
            else None
        )
        self.allowed_module_prefixes: tuple[str, ...] = tuple(allowed_module_prefixes)

    def _approved_roots(self, manifest_path: Path | None) -> tuple[Path, ...]:
        if self.allowed_artifact_roots is not None:
            return self.allowed_artifact_roots
        roots: list[Path] = []
        if manifest_path is not None:
            roots.append(manifest_path.parent.resolve())
        roots.extend(self.search_dirs)
        return tuple(dict.fromkeys(roots))

    def _is_trusted_module_name(self, mod_name: str) -> bool:
        return any(
            mod_name == prefix or mod_name.startswith(prefix + ".")
            for prefix in self.allowed_module_prefixes
        )

    def load_manifest(
        self,
        source: CandidateManifestV2 | Path | str | Mapping[str, Any],
    ) -> tuple[CandidateManifestV2, Path | None]:
        """Parse and validate CandidateManifestV2 (including spec_sha256 & HOLD denylist)."""
        if isinstance(source, CandidateManifestV2):
            _assert_not_hold(source.strategy_id)
            return source, None
        if isinstance(source, Mapping):
            try:
                manifest = CandidateManifestV2.from_json(source)
            except StrategyContractError:
                raise
            except (KeyError, TypeError, ValueError) as exc:
                raise ManifestLoadError("INVALID_MANIFEST_MAPPING", str(exc)) from exc
            _assert_not_hold(manifest.strategy_id)
            return manifest, None
        if isinstance(source, Path):
            manifest, resolved = self._read_manifest_file(source)
            _assert_not_hold(manifest.strategy_id)
            return manifest, resolved
        if isinstance(source, str):
            stripped = source.strip()
            if stripped.startswith("{"):
                try:
                    manifest = CandidateManifestV2.from_json(stripped)
                except StrategyContractError:
                    raise
                except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                    raise ManifestLoadError("INVALID_MANIFEST_JSON", str(exc)) from exc
                _assert_not_hold(manifest.strategy_id)
                return manifest, None
            manifest, resolved = self._read_manifest_file(Path(source))
            _assert_not_hold(manifest.strategy_id)
            return manifest, resolved
        raise ManifestLoadError("UNSUPPORTED_MANIFEST_SOURCE", type(source).__name__)

    def _read_manifest_file(self, path: Path) -> tuple[CandidateManifestV2, Path]:
        resolved = path.resolve()
        if not resolved.is_file():
            raise ManifestLoadError("MANIFEST_FILE_NOT_FOUND", str(resolved))
        try:
            raw_text = resolved.read_text(encoding="utf-8")
            manifest = CandidateManifestV2.from_json(raw_text)
        except StrategyContractError:
            raise
        except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            raise ManifestLoadError("INVALID_MANIFEST_FILE", f"{resolved}: {exc}") from exc
        return manifest, resolved

    def resolve_artifact_path(
        self,
        manifest: CandidateManifestV2,
        *,
        manifest_path: Path | None = None,
        plugin_path: Path | str | None = None,
    ) -> Path:
        """Locate the plugin .py file within approved roots WITHOUT executing any plugin code."""
        _assert_not_hold(manifest.strategy_id)
        approved_roots = self._approved_roots(manifest_path)

        if plugin_path is not None:
            raw_p = Path(plugin_path)
            if ".." in raw_p.parts:
                raise ManifestLoadError(
                    "UNAPPROVED_ARTIFACT_ROOT",
                    f"Path traversal forbidden in plugin_path={plugin_path!r}",
                )
            resolved = _resolve_relative_path(
                plugin_path, base_dir=manifest_path.parent if manifest_path is not None else None
            )
            allowed_for_file = (
                approved_roots
                if approved_roots
                else ((_QUANT_CORE_PLUGINS_ROOT,) if self._is_trusted_module_name(manifest.plugin_module) else ())
            )
            if not any(resolved.is_relative_to(root) for root in allowed_for_file):
                raise ManifestLoadError(
                    "UNAPPROVED_ARTIFACT_ROOT",
                    f"Artifact {resolved} is outside approved roots {[str(r) for r in allowed_for_file]}",
                )
            if not resolved.is_file():
                raise ManifestLoadError("ARTIFACT_NOT_FOUND", str(resolved))
            return resolved

        mod_name = manifest.plugin_module
        if ".." in mod_name or "/" in mod_name or "\\" in mod_name:
            raise ManifestLoadError("UNAPPROVED_ARTIFACT_ROOT", mod_name)

        if mod_name.endswith(".py"):
            if not approved_roots:
                raise ManifestLoadError(
                    "UNAPPROVED_ARTIFACT_ROOT",
                    f"No approved artifact roots configured for plugin file {mod_name!r}",
                )
            for base in approved_roots:
                raw_cand = base / mod_name
                if raw_cand.exists() or raw_cand.is_symlink():
                    cand = raw_cand.resolve()
                    if not any(cand.is_relative_to(r) for r in approved_roots):
                        raise ManifestLoadError(
                            "UNAPPROVED_ARTIFACT_ROOT",
                            f"Plugin file {raw_cand} resolves to {cand} outside approved roots",
                        )
                    if cand.is_file():
                        return cand
            raise ManifestLoadError(
                "ARTIFACT_NOT_FOUND",
                f"Cannot locate plugin file {mod_name!r} under {[str(d) for d in approved_roots]}",
            )

        # Dotted module path: check explicit approved_roots first without executing module.
        rel_parts = Path(*mod_name.split("."))
        for root in approved_roots:
            for suffix_path in (
                root / rel_parts.with_suffix(".py"),
                root / rel_parts / "__init__.py",
            ):
                if suffix_path.exists() or suffix_path.is_symlink():
                    resolved = suffix_path.resolve()
                    if not any(resolved.is_relative_to(r) for r in approved_roots):
                        raise ManifestLoadError(
                            "UNAPPROVED_ARTIFACT_ROOT",
                            f"Module file {suffix_path} resolves outside approved roots",
                        )
                    if resolved.is_file():
                        return resolved

        if not self._is_trusted_module_name(mod_name):
            raise ManifestLoadError(
                "UNAPPROVED_ARTIFACT_ROOT",
                f"Dotted module {mod_name!r} is outside approved roots and trusted namespaces",
            )

        # Trusted namespace (default quant_core.plugins): must still resolve inside
        # _QUANT_CORE_PLUGINS_ROOT or approved_roots.
        trusted_roots = (*approved_roots, _QUANT_CORE_PLUGINS_ROOT)
        if mod_name.startswith(TRUSTED_PLUGIN_NAMESPACE + "."):
            sub_parts = Path(*mod_name.split(".")[2:])
            for suffix_path in (
                _QUANT_CORE_PLUGINS_ROOT / sub_parts.with_suffix(".py"),
                _QUANT_CORE_PLUGINS_ROOT / sub_parts / "__init__.py",
            ):
                if suffix_path.exists() or suffix_path.is_symlink():
                    resolved = suffix_path.resolve()
                    if resolved.is_relative_to(_QUANT_CORE_PLUGINS_ROOT) and resolved.is_file():
                        return resolved

        existing = sys.modules.get(mod_name)
        if existing is not None and getattr(existing, "__file__", None):
            resolved = Path(str(existing.__file__)).resolve()
            if not any(resolved.is_relative_to(r) for r in trusted_roots):
                raise ManifestLoadError(
                    "UNAPPROVED_ARTIFACT_ROOT",
                    f"Module {mod_name!r} origin {resolved} is outside approved roots",
                )
            if resolved.is_file():
                return resolved

        try:
            spec = importlib.util.find_spec(mod_name)
        except (ImportError, ValueError, ModuleNotFoundError):
            spec = None
        if spec is not None and spec.origin and spec.origin not in ("built-in", "frozen"):
            resolved = Path(spec.origin).resolve()
            if not any(resolved.is_relative_to(r) for r in trusted_roots):
                raise ManifestLoadError(
                    "UNAPPROVED_ARTIFACT_ROOT",
                    f"Module {mod_name!r} origin {resolved} is outside approved roots",
                )
            if resolved.is_file():
                return resolved

        raise ManifestLoadError("ARTIFACT_NOT_FOUND", f"Cannot resolve plugin_module={mod_name!r}")

    def verify_artifact_sha256(self, artifact_path: Path, expected_sha256: str) -> str:
        """Fail closed if raw artifact bytes do not match manifest.artifact_sha256."""
        expected = require_sha256(expected_sha256, "artifact_sha256")
        actual = compute_file_sha256(artifact_path)
        if actual != expected:
            raise ManifestLoadError(
                "ARTIFACT_SHA256_MISMATCH",
                f"{artifact_path}: expected={expected}, actual={actual}",
            )
        return actual

    def _load_verified_module(
        self,
        manifest: CandidateManifestV2,
        artifact_path: Path,
        *,
        prefer_file_exec: bool,
    ) -> ModuleType:
        """Load a hash-verified plugin module cleanly without stale sys.modules bleed."""
        mod_name = manifest.plugin_module
        if not prefer_file_exec and not mod_name.endswith(".py"):
            existing = sys.modules.get(mod_name)
            if (
                existing is not None
                and getattr(existing, "__file__", None)
                and Path(str(existing.__file__)).resolve() == artifact_path.resolve()
            ):
                return existing
            try:
                imported = importlib.import_module(mod_name)
                if getattr(imported, "__file__", None) and (
                    Path(str(imported.__file__)).resolve() == artifact_path.resolve()
                ):
                    return imported
            except ModuleNotFoundError:
                pass

        # Deterministic isolated module name keyed by strategy + verified spec & artifact hashes
        # so hot-swapping or version upgrades never collide in sys.modules.
        safe_id = "".join(c if c.isalnum() or c == "_" else "_" for c in manifest.strategy_id)
        unique_name = (
            f"_quant_plugin_{safe_id}_{manifest.spec_sha256[:12]}_{manifest.artifact_sha256[:12]}"
        )
        spec = importlib.util.spec_from_file_location(unique_name, str(artifact_path))
        if spec is None or spec.loader is None:
            raise ManifestLoadError("PLUGIN_SPEC_LOAD_FAILED", str(artifact_path))
        module = importlib.util.module_from_spec(spec)
        sys.modules[unique_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception as exc:
            sys.modules.pop(unique_name, None)
            raise ManifestLoadError("PLUGIN_EXEC_FAILED", f"{artifact_path}: {exc}") from exc
        return module

    def load(
        self,
        manifest_source: CandidateManifestV2 | Path | str | Mapping[str, Any],
        *,
        plugin_path: Path | str | None = None,
        observation_mode: str = "SHADOW_OBSERVATION",
    ) -> LoadedPortfolioPlugin:
        """Verify manifest spec_sha256, HOLD denylist & artifact_sha256 fail-closed, then instantiate plugin."""
        manifest, manifest_path = self.load_manifest(manifest_source)
        _assert_not_hold(manifest.strategy_id)
        artifact_path = self.resolve_artifact_path(
            manifest,
            manifest_path=manifest_path,
            plugin_path=plugin_path,
        )
        # HARD FAIL-CLOSED BARRIER: verify artifact bytes BEFORE importing/executing module!
        verified_art_sha = self.verify_artifact_sha256(artifact_path, manifest.artifact_sha256)

        prefer_file_exec = plugin_path is not None or manifest.plugin_module.endswith(".py")
        module = self._load_verified_module(
            manifest, artifact_path, prefer_file_exec=prefer_file_exec
        )
        _verify_embedded_module_policy(module, manifest)
        plugin_cls = getattr(module, manifest.plugin_class, None)
        if plugin_cls is None:
            raise ManifestLoadError(
                "PLUGIN_CLASS_NOT_FOUND",
                f"{manifest.plugin_class!r} not found in {artifact_path}",
            )

        try:
            plugin = _instantiate_plugin(plugin_cls, manifest)
        except ManifestLoadError:
            raise
        except Exception as exc:
            raise ManifestLoadError("PLUGIN_INSTANTIATION_FAILED", str(exc)) from exc

        if not isinstance(plugin, PortfolioPluginV2):
            raise ManifestLoadError(
                "INVALID_PORTFOLIO_PLUGIN_V2",
                f"{manifest.plugin_class} does not satisfy PortfolioPluginV2 protocol",
            )

        _assert_full_manifest_equality(manifest, plugin.manifest_v2)

        return LoadedPortfolioPlugin(
            manifest=manifest,
            plugin=plugin,
            artifact_path=artifact_path,
            verified_spec_sha256=manifest.spec_sha256,
            verified_artifact_sha256=verified_art_sha,
            manifest_path=manifest_path,
            observation_mode=observation_mode,
        )

    def load_registry(
        self,
        config_source: ManifestRegistry | Path | str | Mapping[str, Any],
    ) -> ManifestRegistry:
        """Load a declarative active-strategy registry for config-only hot-swap."""
        if isinstance(config_source, ManifestRegistry):
            seen_shadow_ids: set[str] = set()
            for item in config_source.shadow:
                _assert_not_hold(item.strategy_id)
                _assert_full_manifest_equality(item.manifest, item.plugin.manifest_v2)
                if item.strategy_id in seen_shadow_ids:
                    raise ManifestLoadError("DUPLICATE_REGISTRY_STRATEGY_ID", item.strategy_id)
                seen_shadow_ids.add(item.strategy_id)
            if config_source.primary is not None:
                _assert_not_hold(config_source.primary.strategy_id)
                _assert_full_manifest_equality(
                    config_source.primary.manifest, config_source.primary.plugin.manifest_v2
                )
                for item in config_source.shadow:
                    if item.strategy_id == config_source.primary.strategy_id and (
                        item.spec_sha256 != config_source.primary.spec_sha256
                        or item.artifact_sha256 != config_source.primary.artifact_sha256
                    ):
                        raise ManifestLoadError(
                            "DUPLICATE_REGISTRY_STRATEGY_ID",
                            f"Conflicting definitions for {item.strategy_id}",
                        )
            return config_source

        config_path: Path | None = None
        base_dir: Path | None = None
        if isinstance(config_source, Mapping):
            raw = dict(config_source)
        elif isinstance(config_source, (Path, str)):
            if isinstance(config_source, str) and config_source.strip().startswith("{"):
                raw = json.loads(config_source)
            else:
                config_path = Path(config_source).resolve()
                if not config_path.is_file():
                    raise ManifestLoadError("MANIFEST_CONFIG_NOT_FOUND", str(config_path))
                base_dir = config_path.parent
                raw = json.loads(config_path.read_text(encoding="utf-8"))
        else:
            raise ManifestLoadError("UNSUPPORTED_MANIFEST_CONFIG", type(config_source).__name__)

        require_contract(isinstance(raw, Mapping), "INVALID_MANIFEST_CONFIG")
        schema = raw.get("schema_version")
        require_contract(schema == ACTIVE_MANIFESTS_SCHEMA, "INVALID_MANIFEST_CONFIG_SCHEMA")

        active_strategy_id: str | None = None
        if "active_strategy_id" in raw:
            raw_active = raw["active_strategy_id"]
            if type(raw_active) is not str or not raw_active.strip():
                raise ManifestLoadError("INVALID_ACTIVE_STRATEGY_ID", repr(raw_active))
            _assert_not_hold(raw_active)
            active_strategy_id = raw_active

        def _load_entry(
            entry: Any,
            *,
            mode: str,
            expected_key: str | None = None,
        ) -> LoadedPortfolioPlugin:
            if expected_key is not None:
                _assert_not_hold(expected_key)
            if isinstance(entry, LoadedPortfolioPlugin):
                _assert_not_hold(entry.strategy_id)
                _assert_full_manifest_equality(entry.manifest, entry.plugin.manifest_v2)
                loaded = entry
            elif isinstance(entry, CandidateManifestV2):
                loaded = self.load(entry, observation_mode=mode)
            elif isinstance(entry, (str, Path)):
                m_path = _resolve_relative_path(entry, base_dir=base_dir)
                loaded = self.load(m_path, observation_mode=mode)
            elif isinstance(entry, Mapping):
                if "schema_version" in entry and "spec_sha256" in entry:
                    p_path = entry.get("plugin_path")
                    loaded = self.load(
                        entry,
                        plugin_path=(
                            _resolve_relative_path(p_path, base_dir=base_dir)
                            if p_path is not None
                            else None
                        ),
                        observation_mode=mode,
                    )
                else:
                    declared_sid = entry.get("strategy_id")
                    if declared_sid is not None:
                        if type(declared_sid) is not str or not declared_sid.strip():
                            raise ManifestLoadError("INVALID_REGISTRY_KEY", repr(declared_sid))
                        _assert_not_hold(declared_sid)
                    m_ref = entry.get("manifest_path") or entry.get("manifest")
                    require_contract(m_ref is not None, "MISSING_MANIFEST_ENTRY_REF")
                    p_ref = entry.get("plugin_path")
                    resolved_m = (
                        _resolve_relative_path(m_ref, base_dir=base_dir)
                        if isinstance(m_ref, (str, Path))
                        else m_ref
                    )
                    resolved_p = (
                        _resolve_relative_path(p_ref, base_dir=base_dir)
                        if isinstance(p_ref, (str, Path))
                        else None
                    )
                    entry_mode = str(entry.get("observation_mode") or mode)
                    loaded = self.load(resolved_m, plugin_path=resolved_p, observation_mode=entry_mode)
                    if declared_sid is not None and declared_sid != loaded.strategy_id:
                        raise ManifestLoadError(
                            "REGISTRY_KEY_MISMATCH",
                            f"entry strategy_id={declared_sid!r} != manifest.strategy_id={loaded.strategy_id!r}",
                        )
            else:
                raise ManifestLoadError("INVALID_MANIFEST_REGISTRY_ENTRY", type(entry).__name__)

            if expected_key is not None and expected_key != loaded.strategy_id:
                raise ManifestLoadError(
                    "REGISTRY_KEY_MISMATCH",
                    f"registry key={expected_key!r} != manifest.strategy_id={loaded.strategy_id!r}",
                )
            return loaded

        # Optional keyed maps (`manifests` / `strategies`) for declarative multi-strategy registries.
        named_plugins: dict[str, LoadedPortfolioPlugin] = {}
        for map_field in ("manifests", "strategies"):
            raw_map = raw.get(map_field)
            if raw_map is None:
                continue
            require_contract(isinstance(raw_map, Mapping), "INVALID_MANIFEST_REGISTRY_MAP", map_field)
            for map_key, entry in raw_map.items():
                if type(map_key) is not str or not map_key.strip():
                    raise ManifestLoadError("INVALID_REGISTRY_KEY", repr(map_key))
                loaded_item = _load_entry(entry, mode="SHADOW_OBSERVATION", expected_key=map_key)
                if loaded_item.strategy_id in named_plugins:
                    raise ManifestLoadError("DUPLICATE_REGISTRY_STRATEGY_ID", loaded_item.strategy_id)
                named_plugins[loaded_item.strategy_id] = loaded_item

        primary: LoadedPortfolioPlugin | None = None
        if raw.get("primary_manifest") is not None:
            primary = _load_entry(raw["primary_manifest"], mode="SIMULATION")
            if primary.strategy_id in named_plugins:
                existing = named_plugins[primary.strategy_id]
                if (
                    existing.spec_sha256 != primary.spec_sha256
                    or existing.artifact_sha256 != primary.artifact_sha256
                ):
                    raise ManifestLoadError(
                        "DUPLICATE_REGISTRY_STRATEGY_ID",
                        f"primary_manifest conflicts with registry entry for {primary.strategy_id}",
                    )

        raw_shadows = raw.get("shadow_manifests")
        shadows: list[LoadedPortfolioPlugin] = []
        seen_shadow_ids: set[str] = set()
        if raw_shadows is not None:
            if isinstance(raw_shadows, Mapping):
                for map_key, item in raw_shadows.items():
                    if type(map_key) is not str or not map_key.strip():
                        raise ManifestLoadError("INVALID_REGISTRY_KEY", repr(map_key))
                    loaded_sh = _load_entry(item, mode="SHADOW_OBSERVATION", expected_key=map_key)
                    if loaded_sh.strategy_id in seen_shadow_ids:
                        raise ManifestLoadError("DUPLICATE_REGISTRY_STRATEGY_ID", loaded_sh.strategy_id)
                    seen_shadow_ids.add(loaded_sh.strategy_id)
                    shadows.append(loaded_sh)
            else:
                require_contract(
                    isinstance(raw_shadows, Sequence) and not isinstance(raw_shadows, (str, bytes)),
                    "INVALID_SHADOW_MANIFESTS",
                )
                for item in raw_shadows:
                    loaded_sh = _load_entry(item, mode="SHADOW_OBSERVATION")
                    if loaded_sh.strategy_id in seen_shadow_ids:
                        raise ManifestLoadError("DUPLICATE_REGISTRY_STRATEGY_ID", loaded_sh.strategy_id)
                    seen_shadow_ids.add(loaded_sh.strategy_id)
                    shadows.append(loaded_sh)
        elif named_plugins:
            for item in named_plugins.values():
                seen_shadow_ids.add(item.strategy_id)
                shadows.append(item)
        elif primary is not None:
            # Default: mirror primary in shadow lane automatically so Live vs Shadow parity works out of the box.
            seen_shadow_ids.add(primary.strategy_id)
            shadows.append(
                LoadedPortfolioPlugin(
                    manifest=primary.manifest,
                    plugin=primary.plugin,
                    artifact_path=primary.artifact_path,
                    verified_spec_sha256=primary.verified_spec_sha256,
                    verified_artifact_sha256=primary.verified_artifact_sha256,
                    manifest_path=primary.manifest_path,
                    observation_mode="SHADOW_OBSERVATION",
                )
            )

        if primary is not None:
            for item in shadows:
                if item.strategy_id == primary.strategy_id and (
                    item.spec_sha256 != primary.spec_sha256
                    or item.artifact_sha256 != primary.artifact_sha256
                ):
                    raise ManifestLoadError(
                        "DUPLICATE_REGISTRY_STRATEGY_ID",
                        f"Conflicting primary and shadow manifests for {primary.strategy_id}",
                    )

        if active_strategy_id is not None:
            all_by_id: dict[str, LoadedPortfolioPlugin] = {s.strategy_id: s for s in shadows}
            all_by_id.update(named_plugins)
            if primary is not None:
                if primary.strategy_id != active_strategy_id:
                    raise ManifestLoadError(
                        "ACTIVE_STRATEGY_ID_MISMATCH",
                        f"active_strategy_id={active_strategy_id!r} != primary={primary.strategy_id!r}",
                    )
                all_by_id[primary.strategy_id] = primary
            elif active_strategy_id in all_by_id:
                chosen = all_by_id[active_strategy_id]
                primary = LoadedPortfolioPlugin(
                    manifest=chosen.manifest,
                    plugin=chosen.plugin,
                    artifact_path=chosen.artifact_path,
                    verified_spec_sha256=chosen.verified_spec_sha256,
                    verified_artifact_sha256=chosen.verified_artifact_sha256,
                    manifest_path=chosen.manifest_path,
                    observation_mode="SIMULATION",
                )
            else:
                raise ManifestLoadError("ACTIVE_STRATEGY_ID_NOT_FOUND", active_strategy_id)

        raw_tiers = raw.get("shadow_tiers_usdt")
        if raw_tiers is None:
            tiers = DEFAULT_SHADOW_CAPITAL_TIERS
        else:
            require_contract(
                isinstance(raw_tiers, Sequence) and not isinstance(raw_tiers, (str, bytes)),
                "INVALID_SHADOW_TIERS",
            )
            parsed_tiers: list[Decimal] = []
            for t in raw_tiers:
                d = parse_strict_decimal(t, "shadow_tiers_usdt", positive=True)
                assert d is not None
                parsed_tiers.append(d)
            require_contract(len(parsed_tiers) > 0, "EMPTY_SHADOW_TIERS")
            tiers = tuple(sorted(set(parsed_tiers)))

        extra_meta = {
            k: v
            for k, v in raw.items()
            if k
            not in (
                "schema_version",
                "primary_manifest",
                "shadow_manifests",
                "shadow_tiers_usdt",
                "manifests",
                "strategies",
            )
        }
        return ManifestRegistry(
            primary=primary,
            shadow=tuple(shadows),
            shadow_tiers_usdt=tiers,
            config_path=config_path,
            metadata=MappingProxyType(extra_meta),
        )


__all__ = [
    "ACTIVE_MANIFESTS_SCHEMA",
    "DEFAULT_SHADOW_CAPITAL_TIERS",
    "HOLD_STRATEGY_IDS",
    "TRUSTED_PLUGIN_NAMESPACE",
    "LoadedPortfolioPlugin",
    "ManifestLoadError",
    "ManifestLoader",
    "ManifestRegistry",
    "compute_file_sha256",
]
