"""Pure-stdlib plugin instantiation and manifest/embedded-policy verification."""

from __future__ import annotations

import inspect
from pathlib import Path
from types import ModuleType
from typing import Any

from ..portfolio_v2 import (
    CandidateManifestV2,
    CatastropheStopSpecV2,
    ExecutionProfileSpecV2,
)
from ..strategy_contracts import freeze_value
from .models import ManifestLoadError


def resolve_relative_path(raw_path: str | Path, *, base_dir: Path | None) -> Path:
    p = Path(raw_path)
    if not p.is_absolute() and base_dir is not None:
        return (base_dir / p).resolve()
    return p.resolve()


def instantiate_plugin(plugin_cls: type[Any], manifest: CandidateManifestV2) -> Any:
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


def assert_full_manifest_equality(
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


def verify_embedded_module_policy(module: ModuleType, manifest: CandidateManifestV2) -> None:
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
