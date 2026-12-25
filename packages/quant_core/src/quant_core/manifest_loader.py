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

from .portfolio_v2 import CandidateManifestV2, PortfolioPluginV2
from .strategy_contracts import (
    StrategyContractError,
    require_contract,
    require_sha256,
)
from .strategy_v2 import parse_strict_decimal

ACTIVE_MANIFESTS_SCHEMA = "QUANT_ACTIVE_MANIFESTS_V1"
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


class ManifestLoader:
    """Fail-closed pure-stdlib loader for CandidateManifestV2 JSON + PortfolioPluginV2 code."""

    def __init__(self, *, search_dirs: Sequence[Path | str] = ()) -> None:
        self.search_dirs: tuple[Path, ...] = tuple(Path(d).resolve() for d in search_dirs)

    def load_manifest(
        self,
        source: CandidateManifestV2 | Path | str | Mapping[str, Any],
    ) -> tuple[CandidateManifestV2, Path | None]:
        """Parse and validate CandidateManifestV2 (including spec_sha256)."""
        if isinstance(source, CandidateManifestV2):
            return source, None
        if isinstance(source, Mapping):
            try:
                return CandidateManifestV2.from_json(source), None
            except StrategyContractError:
                raise
            except (KeyError, TypeError, ValueError) as exc:
                raise ManifestLoadError("INVALID_MANIFEST_MAPPING", str(exc)) from exc
        if isinstance(source, Path):
            return self._read_manifest_file(source)
        if isinstance(source, str):
            stripped = source.strip()
            if stripped.startswith("{"):
                try:
                    return CandidateManifestV2.from_json(stripped), None
                except StrategyContractError:
                    raise
                except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                    raise ManifestLoadError("INVALID_MANIFEST_JSON", str(exc)) from exc
            return self._read_manifest_file(Path(source))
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
        """Locate the plugin .py file on disk WITHOUT executing any plugin code."""
        if plugin_path is not None:
            resolved = _resolve_relative_path(
                plugin_path, base_dir=manifest_path.parent if manifest_path is not None else None
            )
            if not resolved.is_file():
                raise ManifestLoadError("ARTIFACT_NOT_FOUND", str(resolved))
            return resolved

        mod_name = manifest.plugin_module
        if ".." in mod_name or "/" in mod_name or "\\" in mod_name:
            raise ManifestLoadError("INVALID_PLUGIN_MODULE_PATH", mod_name)

        candidate_dirs: list[Path] = []
        if manifest_path is not None:
            candidate_dirs.append(manifest_path.parent.resolve())
        candidate_dirs.extend(self.search_dirs)

        if mod_name.endswith(".py"):
            for base in candidate_dirs:
                cand = (base / mod_name).resolve()
                if cand.is_relative_to(base) and cand.is_file():
                    return cand
            raise ManifestLoadError(
                "ARTIFACT_NOT_FOUND",
                f"Cannot locate plugin file {mod_name!r} under {[str(d) for d in candidate_dirs]}",
            )

        # Dotted module path: first check explicit directories + sys.path without executing
        # the target module itself.
        rel_parts = Path(*mod_name.split("."))
        search_roots = [*candidate_dirs, *(Path(p).resolve() for p in sys.path if p)]
        for root in search_roots:
            for suffix_path in (
                root / rel_parts.with_suffix(".py"),
                root / rel_parts / "__init__.py",
            ):
                try:
                    resolved = suffix_path.resolve()
                except OSError:
                    continue
                if resolved.is_relative_to(root) and resolved.is_file():
                    return resolved

        # Fallback: inspect already-loaded module or module spec origin without executing target.
        existing = sys.modules.get(mod_name)
        if existing is not None and getattr(existing, "__file__", None):
            resolved = Path(str(existing.__file__)).resolve()
            if resolved.is_file():
                return resolved

        try:
            spec = importlib.util.find_spec(mod_name)
        except (ImportError, ValueError, ModuleNotFoundError):
            spec = None
        if spec is not None and spec.origin and spec.origin not in ("built-in", "frozen"):
            resolved = Path(spec.origin).resolve()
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
        """Verify manifest spec_sha256 & artifact_sha256 fail-closed, then instantiate plugin."""
        manifest, manifest_path = self.load_manifest(manifest_source)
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

        reported = plugin.manifest_v2
        if not isinstance(reported, CandidateManifestV2):
            raise ManifestLoadError("INVALID_PLUGIN_MANIFEST_ATTR", type(reported).__name__)
        if (
            reported != manifest
            or reported.spec_sha256 != manifest.spec_sha256
            or reported.artifact_sha256 != manifest.artifact_sha256
        ):
            raise ManifestLoadError(
                "PLUGIN_MANIFEST_MISMATCH",
                f"loaded={manifest.strategy_id}@{manifest.spec_sha256[:12]} "
                f"!= plugin={reported.strategy_id}@{reported.spec_sha256[:12]}",
            )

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
        if schema is not None:
            require_contract(schema == ACTIVE_MANIFESTS_SCHEMA, "INVALID_MANIFEST_CONFIG_SCHEMA")

        def _load_entry(entry: Any, *, mode: str) -> LoadedPortfolioPlugin:
            if isinstance(entry, LoadedPortfolioPlugin):
                return entry
            if isinstance(entry, CandidateManifestV2):
                return self.load(entry, observation_mode=mode)
            if isinstance(entry, (str, Path)):
                m_path = _resolve_relative_path(entry, base_dir=base_dir)
                return self.load(m_path, observation_mode=mode)
            if isinstance(entry, Mapping):
                if "schema_version" in entry and "spec_sha256" in entry:
                    p_path = entry.get("plugin_path")
                    return self.load(
                        entry,
                        plugin_path=(
                            _resolve_relative_path(p_path, base_dir=base_dir)
                            if p_path is not None
                            else None
                        ),
                        observation_mode=mode,
                    )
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
                return self.load(resolved_m, plugin_path=resolved_p, observation_mode=entry_mode)
            raise ManifestLoadError("INVALID_MANIFEST_REGISTRY_ENTRY", type(entry).__name__)

        primary: LoadedPortfolioPlugin | None = None
        if raw.get("primary_manifest") is not None:
            primary = _load_entry(raw["primary_manifest"], mode="SIMULATION")

        raw_shadows = raw.get("shadow_manifests")
        shadows: list[LoadedPortfolioPlugin] = []
        if raw_shadows is not None:
            require_contract(
                isinstance(raw_shadows, Sequence) and not isinstance(raw_shadows, (str, bytes)),
                "INVALID_SHADOW_MANIFESTS",
            )
            for item in raw_shadows:
                shadows.append(_load_entry(item, mode="SHADOW_OBSERVATION"))
        elif primary is not None:
            # Default: mirror primary in shadow lane automatically so Live vs Shadow parity works out of the box.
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
            if k not in ("schema_version", "primary_manifest", "shadow_manifests", "shadow_tiers_usdt")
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
    "LoadedPortfolioPlugin",
    "ManifestLoadError",
    "ManifestLoader",
    "ManifestRegistry",
    "compute_file_sha256",
]
