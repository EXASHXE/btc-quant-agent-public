"""Pure-stdlib models, constants, and SHA-256 verification for ABI-V4 manifest loading."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any

from ..portfolio_v2 import CandidateManifestV2, PortfolioPluginV2
from ..strategy_contracts import StrategyContractError

ACTIVE_MANIFESTS_SCHEMA = "QUANT_ACTIVE_MANIFESTS_V1"
TRUSTED_PLUGIN_NAMESPACE = "quant_core.plugins"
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
