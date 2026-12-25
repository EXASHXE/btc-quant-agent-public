"""Pure-stdlib manifest loading support package (zero importlib usage)."""

from __future__ import annotations

from .models import (
    ACTIVE_MANIFESTS_SCHEMA,
    DEFAULT_SHADOW_CAPITAL_TIERS,
    TRUSTED_PLUGIN_NAMESPACE,
    LoadedPortfolioPlugin,
    ManifestLoadError,
    ManifestRegistry,
    compute_file_sha256,
)
from .policy import (
    assert_full_manifest_equality,
    instantiate_plugin,
    resolve_relative_path,
    verify_embedded_module_policy,
)
from .registry import load_registry_from_config, validate_registry_instance
from .resolver import (
    resolve_explicit_plugin_path,
    resolve_module_artifact_without_importlib,
)

__all__ = [
    "ACTIVE_MANIFESTS_SCHEMA",
    "DEFAULT_SHADOW_CAPITAL_TIERS",
    "TRUSTED_PLUGIN_NAMESPACE",
    "LoadedPortfolioPlugin",
    "ManifestLoadError",
    "ManifestRegistry",
    "assert_full_manifest_equality",
    "compute_file_sha256",
    "instantiate_plugin",
    "load_registry_from_config",
    "resolve_explicit_plugin_path",
    "resolve_module_artifact_without_importlib",
    "resolve_relative_path",
    "validate_registry_instance",
    "verify_embedded_module_policy",
]
