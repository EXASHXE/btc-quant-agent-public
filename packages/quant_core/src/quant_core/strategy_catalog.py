"""Static compile-time allowlisted strategy catalog for S9.

Zero dynamic imports, zero external script loading, zero eval/exec, zero reverse
dependency on quant_research, and zero real research candidate registrations.
B2_TREND_SETUP_V1@1 is the sole ELIGIBLE_ALLOWED entry in the default catalog.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .strategy_b2_adapter import (
    B2_STRATEGY_SPEC,
    B2_VERSION,
    LegacyB2Adapter,
    compute_core_file_digests,
)
from .strategy_contracts import (
    GOVERNANCE_CEILINGS,
    OBSERVATION_MODES,
    AdvisoryEligibility,
    DataRequirements,
    EconomicStatus,
    StrategyContractError,
    StrategyEvaluationInput,
    StrategyEvaluationOutput,
    StrategyIdentity,
    StrategyProtocol,
    StrategySpec,
    canonical_sha256,
    require_contract,
    require_sha256,
    require_strategy_id,
    require_version,
)

from .shadow_strategies import (
    SQUEEZE_OI_SPEC,
    SWEEP_RECLAIM_SPEC,
    TREND_PULLBACK_SPEC,
    build_squeeze_oi,
    build_sweep_reclaim,
    build_trend_pullback,
)
from .multi_horizon_strategies import (
    SWING_MEDIUM_SPEC,
    SWING_SHORT_SPEC,
    build_swing_medium_trend,
    build_swing_short_trend,
)

_SHADOW_ENTRIES = (
    (SWEEP_RECLAIM_SPEC, build_sweep_reclaim),
    (SQUEEZE_OI_SPEC, build_squeeze_oi),
    (TREND_PULLBACK_SPEC, build_trend_pullback),
    (SWING_SHORT_SPEC, build_swing_short_trend),
    (SWING_MEDIUM_SPEC, build_swing_medium_trend),
)

SYNTHETIC_NOOP_ID = "SYNTHETIC_SHADOW_NOOP_V1"
SYNTHETIC_NOOP_VERSION = "1"
SYNTHETIC_NOOP_DEPENDENCY_FILES: tuple[str, ...] = (
    "strategy_contracts.py",
    "strategy_catalog.py",
)


def _compute_synthetic_noop_deps() -> dict[str, str]:
    return compute_core_file_digests(SYNTHETIC_NOOP_DEPENDENCY_FILES)


def _compute_synthetic_noop_code_sha(deps: Mapping[str, str]) -> str:
    return canonical_sha256(
        {
            "strategy_id": SYNTHETIC_NOOP_ID,
            "version": SYNTHETIC_NOOP_VERSION,
            "files": [[name, deps[name]] for name in sorted(deps)],
        }
    )


SYNTHETIC_NOOP_DATA_REQUIREMENTS = DataRequirements(
    symbols=B2_STRATEGY_SPEC.data_requirements.symbols,
    raw_frames=("5m", "15m", "1h", "4h", "1d"),
    derived_frames=(),
    warmup_bars={"5m": 1, "15m": 1, "1h": 1, "4h": 1, "1d": 1},
    decision_cadence="15m",
    cadence_offset_ms=0,
    requires_funding=False,
    min_funding_points=0,
    requires_oi=False,
    requires_oi_unit_cert=False,
    min_oi_points=0,
    requires_fast_context=False,
)


def build_synthetic_noop_spec() -> StrategySpec:
    deps = _compute_synthetic_noop_deps()
    return StrategySpec(
        strategy_id=SYNTHETIC_NOOP_ID,
        version=SYNTHETIC_NOOP_VERSION,
        parameters={"mode": "NOOP_OBSERVATION", "emit_episodes": False},
        data_requirements=SYNTHETIC_NOOP_DATA_REQUIREMENTS,
        governance_ceiling="SHADOW_ONLY",
        code_sha256=_compute_synthetic_noop_code_sha(deps),
        dependency_digests=deps,
        description="Synthetic shadow-only no-op fixture proving shadow isolation and V2 replay.",
    )


SYNTHETIC_NOOP_SPEC: StrategySpec = build_synthetic_noop_spec()


class SyntheticShadowNoopStrategy:
    """Deterministic SHADOW_ONLY verification fixture that never emits real signals."""

    def __init__(self, spec: StrategySpec = SYNTHETIC_NOOP_SPEC) -> None:
        require_contract(
            spec.strategy_id == SYNTHETIC_NOOP_ID and spec.version == SYNTHETIC_NOOP_VERSION,
            "INVALID_SYNTHETIC_NOOP_SPEC",
        )
        self._spec = spec

    @property
    def spec(self) -> StrategySpec:
        return self._spec

    def evaluate_cycle(self, eval_input: StrategyEvaluationInput) -> StrategyEvaluationOutput:
        latest_15m = eval_input.bars["15m"][-1]
        close_ms = getattr(latest_15m, "close_ms", getattr(latest_15m, "end_ms", None))
        return StrategyEvaluationOutput(
            market_status="NO_SETUP",
            episode_id=None,
            episode_state=None,
            episode=None,
            reasons=("SYNTHETIC_SHADOW_NOOP",),
            plan=None,
            diagnostics={
                "bar_cutoff_ms": eval_input.bar_cutoff_ms,
                "latest_15m_close_ms": close_ms,
                "drain_only": eval_input.drain_only,
                "synthetic_fixture": True,
            },
            events=(
                (
                    "OBSERVATION",
                    {
                        "generation_id": eval_input.generation_id,
                        "latest_15m_close_ms": close_ms,
                        "synthetic_fixture": True,
                    },
                ),
            ),
        )


@dataclass(frozen=True, slots=True)
class CatalogEntry:
    """Immutable allowlisted strategy entry bound to static code and spec digests."""

    spec: StrategySpec
    factory: Callable[[], StrategyProtocol]
    is_legacy_b2: bool = False
    is_synthetic_fixture: bool = False
    retired_replay_only: bool = False

    def __post_init__(self) -> None:
        require_contract(isinstance(self.spec, StrategySpec), "INVALID_CATALOG_SPEC")
        require_contract(callable(self.factory), "INVALID_CATALOG_FACTORY")
        for attr in ("is_legacy_b2", "is_synthetic_fixture", "retired_replay_only"):
            require_contract(type(getattr(self, attr)) is bool, "INVALID_BOOLEAN", attr)
        if self.is_legacy_b2:
            require_contract(
                self.spec.strategy_id == B2_STRATEGY_SPEC.strategy_id
                and self.spec.version == B2_VERSION
                and self.spec.spec_sha256 == B2_STRATEGY_SPEC.spec_sha256
                and self.spec.code_sha256 == B2_STRATEGY_SPEC.code_sha256
                and self.spec.governance_ceiling == "ELIGIBLE_ALLOWED"
                and not self.is_synthetic_fixture,
                "INVALID_LEGACY_B2_CATALOG_ENTRY",
            )
        elif not self.is_synthetic_fixture:
            require_contract(
                any(self.spec == spec and self.factory is factory
                    for spec, factory in _SHADOW_ENTRIES)
                and self.spec.governance_ceiling == "SHADOW_ONLY",
                "UNAPPROVED_NON_SYNTHETIC_STRATEGY",
                self.spec.strategy_id,
            )
        else:
            require_contract(
                self.spec.strategy_id.startswith("SYNTHETIC_"),
                "UNAPPROVED_NON_SYNTHETIC_STRATEGY",
                self.spec.strategy_id,
            )

    @property
    def key(self) -> tuple[str, str]:
        return (self.spec.strategy_id, self.spec.version)

    @property
    def economic_status(self) -> EconomicStatus:
        return EconomicStatus.FROZEN_CONTROL if self.is_legacy_b2 else EconomicStatus.UNVALIDATED

    def instantiate(self) -> StrategyProtocol:
        instance = self.factory()
        require_contract(
            isinstance(instance, StrategyProtocol),
            "STRATEGY_PROTOCOL_VIOLATION",
            f"{self.spec.strategy_id}@{self.spec.version}",
        )
        require_contract(
            instance.spec == self.spec,
            "STRATEGY_FACTORY_SPEC_MISMATCH",
            f"{self.spec.strategy_id}@{self.spec.version}",
        )
        return instance


class StrategyCatalog:
    """Closed, immutable allowlist of strategy versions. Zero dynamic loading."""

    def __init__(
        self,
        entries: Sequence[CatalogEntry],
        *,
        allow_synthetic_eligible_for_offline_test: bool = False,
    ) -> None:
        require_contract(
            type(allow_synthetic_eligible_for_offline_test) is bool,
            "INVALID_BOOLEAN",
            "allow_synthetic_eligible_for_offline_test",
        )
        mapping: dict[tuple[str, str], CatalogEntry] = {}
        by_id: dict[str, list[str]] = {}
        for entry in entries:
            require_contract(isinstance(entry, CatalogEntry), "INVALID_CATALOG_ENTRY")
            if entry.key in mapping:
                raise StrategyContractError("DUPLICATE_CATALOG_ENTRY", f"{entry.key[0]}@{entry.key[1]}")
            if not entry.is_legacy_b2 and entry.spec.governance_ceiling == "ELIGIBLE_ALLOWED":
                require_contract(
                    allow_synthetic_eligible_for_offline_test and entry.is_synthetic_fixture,
                    "NON_B2_ELIGIBLE_FORBIDDEN",
                    f"{entry.spec.strategy_id}@{entry.spec.version}",
                )
            mapping[entry.key] = entry
            by_id.setdefault(entry.spec.strategy_id, []).append(entry.spec.version)

        require_contract(
            (B2_STRATEGY_SPEC.strategy_id, B2_VERSION) in mapping,
            "B2_BASELINE_MISSING_FROM_CATALOG",
        )
        self._entries: Mapping[tuple[str, str], CatalogEntry] = MappingProxyType(mapping)
        self._versions_by_id: Mapping[str, tuple[str, ...]] = MappingProxyType(
            {sid: tuple(sorted(vers)) for sid, vers in by_id.items()}
        )
        self._allow_synthetic_eligible = allow_synthetic_eligible_for_offline_test

    @property
    def allow_synthetic_eligible_for_offline_test(self) -> bool:
        return self._allow_synthetic_eligible

    def has_strategy_id(self, strategy_id: str) -> bool:
        return strategy_id in self._versions_by_id

    def get(self, strategy_id: str, version: str) -> CatalogEntry:
        require_strategy_id(strategy_id)
        require_version(version)
        if strategy_id not in self._versions_by_id:
            raise StrategyContractError("UNKNOWN_STRATEGY_ID", strategy_id)
        entry = self._entries.get((strategy_id, version))
        if entry is None:
            raise StrategyContractError("UNKNOWN_STRATEGY_VERSION", f"{strategy_id}@{version}")
        return entry

    def resolve_pinned(
        self,
        *,
        strategy_id: str,
        version: str,
        spec_sha256: str,
        code_sha256: str,
        observation_mode: str,
        parameters_sha256: str | None = None,
        dependency_sha256: str | None = None,
        allow_retired: bool = False,
    ) -> tuple[CatalogEntry, StrategyIdentity]:
        """Resolve an allowlisted strategy verifying all immutable pins and governance ceiling."""
        entry = self.get(strategy_id, version)
        require_sha256(spec_sha256, "spec_sha256")
        require_sha256(code_sha256, "code_sha256")
        if parameters_sha256 is not None:
            require_sha256(parameters_sha256, "parameters_sha256")
        if dependency_sha256 is not None:
            require_sha256(dependency_sha256, "dependency_sha256")
        require_contract(
            type(observation_mode) is str and observation_mode in OBSERVATION_MODES,
            "INVALID_OBSERVATION_MODE",
            repr(observation_mode),
        )
        if entry.retired_replay_only and not allow_retired and observation_mode != "DRAIN_ONLY":
            raise StrategyContractError(
                "STRATEGY_RETIRED_REPLAY_ONLY",
                f"{strategy_id}@{version} cannot be newly activated in {observation_mode}",
            )
        if entry.spec.spec_sha256 != spec_sha256:
            raise StrategyContractError(
                "STRATEGY_SPEC_HASH_MISMATCH",
                f"expected={entry.spec.spec_sha256} got={spec_sha256}",
            )
        if parameters_sha256 is not None and entry.spec.parameters_sha256 != parameters_sha256:
            raise StrategyContractError(
                "STRATEGY_PARAMETERS_HASH_MISMATCH",
                f"expected={entry.spec.parameters_sha256} got={parameters_sha256}",
            )
        if entry.spec.code_sha256 != code_sha256:
            raise StrategyContractError(
                "STRATEGY_CODE_HASH_MISMATCH",
                f"expected={entry.spec.code_sha256} got={code_sha256}",
            )
        if dependency_sha256 is not None and entry.spec.dependency_sha256 != dependency_sha256:
            raise StrategyContractError(
                "STRATEGY_DEPENDENCY_HASH_MISMATCH",
                f"expected={entry.spec.dependency_sha256} got={dependency_sha256}",
            )
        identity = entry.spec.identity(observation_mode)
        return entry, identity

    def resolve_for_replay(
        self,
        *,
        strategy_id: str,
        version: str,
        spec_sha256: str,
        code_sha256: str,
    ) -> CatalogEntry:
        """Resolve exact retained historical strategy code/spec for deterministic replay."""
        require_strategy_id(strategy_id)
        require_version(version)
        require_sha256(spec_sha256, "spec_sha256")
        require_sha256(code_sha256, "code_sha256")
        entry = self._entries.get((strategy_id, version))
        if (
            entry is None
            or entry.spec.spec_sha256 != spec_sha256
            or entry.spec.code_sha256 != code_sha256
        ):
            raise StrategyContractError(
                "REPLAY_VERSION_UNAVAILABLE",
                f"{strategy_id}@{version} spec={spec_sha256[:12]} code={code_sha256[:12]}",
            )
        return entry

    def list_entries(self) -> tuple[CatalogEntry, ...]:
        return tuple(self._entries[k] for k in sorted(self._entries))

    def eligible_allowed_keys(self) -> tuple[tuple[str, str], ...]:
        return tuple(
            entry.key
            for entry in self.list_entries()
            if entry.spec.governance_ceiling == "ELIGIBLE_ALLOWED"
        )

    def with_test_entries(
        self,
        extra_entries: Sequence[CatalogEntry],
        *,
        allow_synthetic_eligible_for_offline_test: bool = False,
    ) -> StrategyCatalog:
        """Create a test-local catalog extending this catalog with synthetic fixture entries."""
        for entry in extra_entries:
            require_contract(
                isinstance(entry, CatalogEntry) and entry.is_synthetic_fixture and not entry.is_legacy_b2,
                "TEST_CATALOG_REQUIRES_SYNTHETIC_FIXTURE",
            )
            if not allow_synthetic_eligible_for_offline_test:
                require_contract(
                    entry.spec.governance_ceiling == "SHADOW_ONLY",
                    "TEST_CATALOG_SHADOW_ONLY_REQUIRED",
                    f"{entry.spec.strategy_id}@{entry.spec.version}",
                )
        return StrategyCatalog(
            (*self.list_entries(), *extra_entries),
            allow_synthetic_eligible_for_offline_test=allow_synthetic_eligible_for_offline_test,
        )

    def manifest(self) -> dict[str, Any]:
        entries_data = [
            {
                "strategy_id": e.spec.strategy_id,
                "version": e.spec.version,
                "spec_sha256": e.spec.spec_sha256,
                "parameters_sha256": e.spec.parameters_sha256,
                "code_sha256": e.spec.code_sha256,
                "dependency_sha256": e.spec.dependency_sha256,
                "governance_ceiling": e.spec.governance_ceiling,
                "is_legacy_b2": e.is_legacy_b2,
                "is_synthetic_fixture": e.is_synthetic_fixture,
                "retired_replay_only": e.retired_replay_only,
                "data_requirements": e.spec.data_requirements.to_canonical_dict(),
                **({
                    "advisory_eligibility": AdvisoryEligibility.ENGINEERING_QUALIFIED.value,
                    "economic_status": e.economic_status.value,
                } if not e.is_synthetic_fixture else {}),
            }
            for e in self.list_entries()
        ]
        return {
            "schema": "QUANT_STRATEGY_CATALOG_MANIFEST_V1",
            "dynamic_loading_allowed": False,
            "allow_synthetic_eligible_for_offline_test": self._allow_synthetic_eligible,
            "eligible_allowed_keys": [list(k) for k in self.eligible_allowed_keys()],
            "entry_count": len(entries_data),
            "entries": entries_data,
            "manifest_sha256": canonical_sha256(entries_data),
        }


def build_default_catalog() -> StrategyCatalog:
    """Build the default S9 catalog with B2 as the sole eligible strategy."""
    catalog = StrategyCatalog(
        (
            CatalogEntry(
                spec=B2_STRATEGY_SPEC,
                factory=lambda: LegacyB2Adapter(B2_STRATEGY_SPEC),
                is_legacy_b2=True,
                is_synthetic_fixture=False,
            ),
            CatalogEntry(
                spec=SYNTHETIC_NOOP_SPEC,
                factory=lambda: SyntheticShadowNoopStrategy(SYNTHETIC_NOOP_SPEC),
                is_legacy_b2=False,
                is_synthetic_fixture=True,
            ),
            *(CatalogEntry(spec=spec, factory=factory) for spec, factory in _SHADOW_ENTRIES),
        ),
        allow_synthetic_eligible_for_offline_test=False,
    )
    # Hard compile-time governance assertion: B2@1 is sole ELIGIBLE_ALLOWED.
    assert catalog.eligible_allowed_keys() == ((B2_STRATEGY_SPEC.strategy_id, B2_VERSION),)
    return catalog


DEFAULT_STRATEGY_CATALOG: StrategyCatalog = build_default_catalog()


def compute_synthetic_code_sha256(label: str, source_file: Path | None = None) -> str:
    """Helper for test-local synthetic fixtures to derive deterministic code_sha256."""
    if source_file is not None:
        file_sha = hashlib.sha256(source_file.read_bytes()).hexdigest()
        return canonical_sha256({"synthetic_label": label, "source_sha256": file_sha})
    return canonical_sha256({"synthetic_label": label})


__all__ = [
    "DEFAULT_STRATEGY_CATALOG",
    "GOVERNANCE_CEILINGS",
    "SYNTHETIC_NOOP_DATA_REQUIREMENTS",
    "SYNTHETIC_NOOP_ID",
    "SYNTHETIC_NOOP_SPEC",
    "SYNTHETIC_NOOP_VERSION",
    "CatalogEntry",
    "StrategyCatalog",
    "SyntheticShadowNoopStrategy",
    "build_default_catalog",
    "build_synthetic_noop_spec",
    "compute_synthetic_code_sha256",
]
