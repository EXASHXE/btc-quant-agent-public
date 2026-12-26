"""Execution worker constants, dataclasses, exceptions, and F3 manifest validation helpers."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from quant_core.execution_kernel import ObservedFundingRecord
from quant_core.manifest_loader import (
    HOLD_STRATEGY_IDS,
    LoadedPortfolioPlugin,
    ManifestLoadError,
    ManifestRegistry,
)
from quant_core.portfolio_v2 import CandidateManifestV2
from quant_core.shadow_v2 import ShadowIsolationError
from quant_transport.trade_routes import TradeMode

DEFAULT_INITIAL_CASH = Decimal("10000")
DEFAULT_SHADOW_SLIPPAGE_BPS = Decimal("2.0")
_DEFAULT_FILL_MARKS: dict[str, Decimal] = {
    "BTCUSDT": Decimal("65000"),
    "ETHUSDT": Decimal("3200"),
    "SOLUSDT": Decimal("150"),
    "HYPEUSDT": Decimal("25"),
    "LINKUSDT": Decimal("18"),
}

ALLOWED_LAYER3_GOVERNANCE_CEILINGS: frozenset[str] = frozenset({"ELIGIBLE_ALLOWED"})


def _is_hold_strategy(strategy_id: str | None) -> bool:
    return isinstance(strategy_id, str) and (
        strategy_id in HOLD_STRATEGY_IDS or strategy_id.upper() in HOLD_STRATEGY_IDS
    )


def validate_loaded_portfolio_plugin(
    loaded: LoadedPortfolioPlugin,
    *,
    require_layer3_eligible: bool,
) -> CandidateManifestV2:
    """F3 defense-in-depth: enforce HOLD denylist, manifest-plugin binding, and bound ceiling."""
    if not isinstance(loaded, LoadedPortfolioPlugin):
        raise ManifestLoadError("INVALID_LOADED_PORTFOLIO_PLUGIN", type(loaded).__name__)
    if _is_hold_strategy(loaded.strategy_id) or _is_hold_strategy(loaded.manifest.strategy_id):
        raise ManifestLoadError("STRATEGY_ON_HOLD", loaded.strategy_id)
    plugin = loaded.plugin
    bound_manifest = getattr(plugin, "manifest_v2", None)
    if not isinstance(bound_manifest, CandidateManifestV2):
        raise ManifestLoadError("INVALID_PLUGIN_MANIFEST_ATTR", type(bound_manifest).__name__)
    if _is_hold_strategy(bound_manifest.strategy_id):
        raise ManifestLoadError("STRATEGY_ON_HOLD", bound_manifest.strategy_id)
    if (
        loaded.manifest != bound_manifest
        or loaded.verified_spec_sha256 != bound_manifest.spec_sha256
        or loaded.verified_artifact_sha256 != bound_manifest.artifact_sha256
    ):
        raise ManifestLoadError(
            "PLUGIN_MANIFEST_MISMATCH",
            f"outer={loaded.manifest.strategy_id}@{loaded.manifest.spec_sha256[:12]} "
            f"!= bound={bound_manifest.strategy_id}@{bound_manifest.spec_sha256[:12]}",
        )
    if require_layer3_eligible:
        # Enforce governance_ceiling strictly from the verified bound plugin manifest.
        ceiling = bound_manifest.governance_ceiling
        if ceiling == "SHADOW_ONLY":
            raise ShadowIsolationError("SHADOW_ONLY_BLOCKED_FROM_LAYER3", bound_manifest.strategy_id)
        if ceiling not in ALLOWED_LAYER3_GOVERNANCE_CEILINGS:
            raise ShadowIsolationError(
                "DISALLOWED_GOVERNANCE_CEILING",
                f"{bound_manifest.strategy_id}:{ceiling}",
            )
    return bound_manifest


def validate_manifest_registry(
    registry: ManifestRegistry,
    *,
    require_primary_layer3_eligible: bool,
) -> ManifestRegistry:
    """Validate every shadow and primary plugin in a ManifestRegistry fail-closed."""
    if not isinstance(registry, ManifestRegistry):
        raise ManifestLoadError("INVALID_MANIFEST_REGISTRY", type(registry).__name__)
    for item in registry.shadow:
        validate_loaded_portfolio_plugin(item, require_layer3_eligible=False)
    if registry.primary is not None:
        validate_loaded_portfolio_plugin(
            registry.primary,
            require_layer3_eligible=require_primary_layer3_eligible,
        )
    return registry


def _registry_identity_key(
    registry: ManifestRegistry | None,
) -> tuple[
    tuple[str, str, str, str] | None,
    tuple[tuple[str, str, str, str], ...],
    tuple[Decimal, ...],
]:
    if registry is None:
        return None, (), ()
    p = registry.primary
    pkey = (
        (p.strategy_id, p.strategy_version, p.spec_sha256, p.artifact_sha256)
        if p is not None
        else None
    )
    skeys = tuple(
        (s.strategy_id, s.strategy_version, s.spec_sha256, s.artifact_sha256)
        for s in registry.shadow
    )
    return pkey, skeys, tuple(registry.shadow_tiers_usdt)


class PersistenceQuarantineError(RuntimeError):
    """Raised when a non-recovery write is attempted while the worker engine is quarantined."""


@dataclass(frozen=True, slots=True)
class StageBWorkerConfig:
    """Programmatic fault harness only. No API Config, environment or CLI activation path."""

    execution_db: Path
    build_pin: str
    trade_mode: TradeMode = TradeMode.DISABLED
    funding_record: Callable[[str], ObservedFundingRecord] | None = None


@dataclass(frozen=True, slots=True)
class Exposure:
    """Tracked unprotected exposure telemetry for Stage B live execution."""

    unprotected_qty: Decimal
    unprotected_since_ms: int | None
    unprotected_duration_ms: int
    protection: str

    def as_dict(self) -> dict[str, object]:
        return {
            "unprotected_qty": str(self.unprotected_qty),
            "unprotected_since_ms": self.unprotected_since_ms,
            "unprotected_duration_ms": self.unprotected_duration_ms,
            "protection": self.protection,
        }
