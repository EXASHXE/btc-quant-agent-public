"""Pure-stdlib generic ManifestLoader for ABI-V4 CandidateManifestV2 & PortfolioPluginV2.

100% pure Python stdlib (zero third-party imports, zero quant_research imports).
Only this module is allowlisted for ``importlib`` / ``importlib.util``; all supporting
models, policy verification, path resolution, and registry parsing live in ``quant_core.manifest``.

Fail-closed verification order:
  1. Parse & validate CandidateManifestV2 (verifying spec_sha256 & HOLD denylist).
  2. Resolve plugin artifact path without executing code.
  3. Verify raw artifact file SHA-256 == manifest.artifact_sha256 BEFORE importing/execing.
  4. Load module, instantiate plugin class, verify PortfolioPluginV2 protocol and exact
     manifest identity binding (plugin.manifest_v2 == manifest).
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

from .portfolio_v2 import (
    HOLD_STRATEGY_IDS,
    CandidateManifestV2,
    PortfolioPluginV2,
)
from .strategy_contracts import (
    StrategyContractError,
    require_sha256,
)

if (Path(__file__).resolve().parent / "manifest").is_dir():
    from .manifest import (
        ACTIVE_MANIFESTS_SCHEMA,
        DEFAULT_SHADOW_CAPITAL_TIERS,
        TRUSTED_PLUGIN_NAMESPACE,
        LoadedPortfolioPlugin,
        ManifestLoadError,
        ManifestRegistry,
        assert_full_manifest_equality,
        compute_file_sha256,
        instantiate_plugin,
        load_registry_from_config,
        resolve_explicit_plugin_path,
        resolve_module_artifact_without_importlib,
        validate_registry_instance,
        verify_embedded_module_policy,
    )
else:
    # Single-file isolated runtime probe fallback (e.g., L0 HOLD synthetic fixture).
    ACTIVE_MANIFESTS_SCHEMA = "QUANT_ACTIVE_MANIFESTS_V1"
    TRUSTED_PLUGIN_NAMESPACE = "quant_core.plugins"

    class ManifestLoadError(StrategyContractError):  # type: ignore[no-redef]
        """Fail-closed error raised on manifest, hash, artifact, or plugin binding failures."""


_QUANT_CORE_PLUGINS_ROOT = (Path(__file__).resolve().parent / "plugins").resolve()


def _assert_not_hold(strategy_id: str) -> None:
    if strategy_id in HOLD_STRATEGY_IDS or strategy_id.upper() in HOLD_STRATEGY_IDS:
        raise ManifestLoadError("STRATEGY_ON_HOLD", strategy_id)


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
            return resolve_explicit_plugin_path(
                manifest,
                plugin_path,
                manifest_path=manifest_path,
                approved_roots=approved_roots,
                plugins_root=_QUANT_CORE_PLUGINS_ROOT,
                is_trusted_module=self._is_trusted_module_name,
            )

        mod_name = manifest.plugin_module
        resolved, trusted_roots = resolve_module_artifact_without_importlib(
            mod_name,
            approved_roots=approved_roots,
            plugins_root=_QUANT_CORE_PLUGINS_ROOT,
            is_trusted_module=self._is_trusted_module_name,
        )
        if resolved is not None:
            return resolved

        try:
            spec = importlib.util.find_spec(mod_name)
        except (ImportError, ValueError, ModuleNotFoundError):
            spec = None
        if spec is not None and spec.origin and spec.origin not in ("built-in", "frozen"):
            found = Path(spec.origin).resolve()
            if not any(found.is_relative_to(r) for r in trusted_roots):
                raise ManifestLoadError(
                    "UNAPPROVED_ARTIFACT_ROOT",
                    f"Module {mod_name!r} origin {found} is outside approved roots",
                )
            if found.is_file():
                return found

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
        verify_embedded_module_policy(module, manifest)
        plugin_cls = getattr(module, manifest.plugin_class, None)
        if plugin_cls is None:
            raise ManifestLoadError(
                "PLUGIN_CLASS_NOT_FOUND",
                f"{manifest.plugin_class!r} not found in {artifact_path}",
            )

        try:
            plugin = instantiate_plugin(plugin_cls, manifest)
        except ManifestLoadError:
            raise
        except Exception as exc:
            raise ManifestLoadError("PLUGIN_INSTANTIATION_FAILED", str(exc)) from exc

        if not isinstance(plugin, PortfolioPluginV2):
            raise ManifestLoadError(
                "INVALID_PORTFOLIO_PLUGIN_V2",
                f"{manifest.plugin_class} does not satisfy PortfolioPluginV2 protocol",
            )

        assert_full_manifest_equality(manifest, plugin.manifest_v2)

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
            if config_source.primary is not None:
                _assert_not_hold(config_source.primary.strategy_id)
            return validate_registry_instance(config_source, assert_not_hold=_assert_not_hold)
        return load_registry_from_config(self, config_source, assert_not_hold=_assert_not_hold)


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
