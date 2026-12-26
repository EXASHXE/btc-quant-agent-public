"""Generic ABI-V4 strategy exporter removing hardcoded SP2 whitelists."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..data.market import file_hash


@dataclass(frozen=True, slots=True)
class ExportSpecV2:
    """Self-contained pure-stdlib export payload returned by a Studio plugin's export_v2 hook."""

    strategy_id: str
    strategy_version: str
    plugin_module: str
    plugin_class: str
    source_code: str
    symbols: tuple[str, ...]
    primary_cadence: str
    active_cadence: str
    warmup_bars: Mapping[str, int]
    required_s2_series: tuple[str, ...]
    s2_max_staleness_ms: int
    parameters: Mapping[str, Any]
    execution_profile: Any
    catastrophe_stop: Any
    governance_ceiling: str
    data_pins: Mapping[str, str]
    dev_metrics: Mapping[str, str] | None = None
    parity_evaluator: Callable[..., dict[int, dict[str, Decimal]]] | None = None


def resolve_export_spec_v2(
    strategy_id: str,
    *,
    params: Mapping[str, Any] | None = None,
    strategy_version: str = "1.0.0",
    governance_ceiling: str = "SHADOW_ONLY",
    exogenous_root: str | Path | None = None,
) -> ExportSpecV2:
    """Look up a non-SP2 Studio strategy's declarative export_v2 hook (rejecting HOLD IDs)."""
    from quant_core.portfolio_v2 import HOLD_STRATEGY_IDS

    from ..sdk.reference import REGISTRY

    if strategy_id in HOLD_STRATEGY_IDS or strategy_id.upper() in HOLD_STRATEGY_IDS:
        raise ValueError(f"STRATEGY_ON_HOLD: {strategy_id}")
    if not REGISTRY.contains(strategy_id):
        raise ValueError(f"UNKNOWN_STRATEGY: {strategy_id}")
    reg = REGISTRY.get(strategy_id)
    if not callable(reg.export_v2):
        raise TypeError(f"STRATEGY_EXPORT_UNSUPPORTED: {strategy_id}")
    spec = reg.export_v2(
        strategy_id=strategy_id,
        params=params,
        strategy_version=strategy_version,
        governance_ceiling=governance_ceiling,
        exogenous_root=exogenous_root,
    )
    if not isinstance(spec, ExportSpecV2):
        raise TypeError(f"export_v2 hook for {strategy_id!r} must return ExportSpecV2")
    return spec


def export_strategy_v2(
    strategy_id: str,
    output: str | Path,
    *,
    params: Mapping[str, Any] | None = None,
    quant_core_path: str | Path | None = None,
    strategy_version: str = "1.0.0",
    governance_ceiling: str = "SHADOW_ONLY",
    exogenous_root: str | Path | None = None,
    verify_isolated: bool = True,
) -> Any:
    """Export any registered ABI-V4 strategy (SP2 presets or plugin export_v2 hook)."""
    from . import (
        _assert_pure_stdlib_ast,
        _resolve_quant_core_src,
        export_portfolio_v2,
        isolated_portfolio,
    )

    core_src = _resolve_quant_core_src(quant_core_path)
    from quant_core.plugins.sp2_portfolio_core import (
        EXPORTABLE_PORTFOLIO_PRESETS,
        HOLD_PORTFOLIO_IDS,
    )
    from quant_core.portfolio_v2 import (
        CandidateManifestV2,
        CatastropheStopSpecV2,
        ExecutionProfileSpecV2,
    )

    if strategy_id in HOLD_PORTFOLIO_IDS or strategy_id.upper() in HOLD_PORTFOLIO_IDS:
        raise ValueError(f"STRATEGY_ON_HOLD: {strategy_id}")

    if strategy_id in EXPORTABLE_PORTFOLIO_PRESETS:
        return export_portfolio_v2(
            strategy_id,
            output,
            quant_core_path=core_src,
            strategy_version=strategy_version,
            governance_ceiling=governance_ceiling,
            exogenous_root=exogenous_root,
            verify_isolated=verify_isolated,
        )

    spec = resolve_export_spec_v2(
        strategy_id,
        params=params,
        strategy_version=strategy_version,
        governance_ceiling=governance_ceiling,
        exogenous_root=exogenous_root,
    )
    if Path(spec.plugin_module).name != spec.plugin_module or ".." in spec.plugin_module:
        raise ValueError(f"UNSAFE_PLUGIN_MODULE: {spec.plugin_module!r}")
    _assert_pure_stdlib_ast(spec.source_code, allow_quant_core=True, label=spec.plugin_module)

    exec_prof = (
        spec.execution_profile
        if isinstance(spec.execution_profile, ExecutionProfileSpecV2)
        else ExecutionProfileSpecV2.from_mapping(spec.execution_profile)
    )
    cat_stop = (
        spec.catastrophe_stop
        if isinstance(spec.catastrophe_stop, CatastropheStopSpecV2)
        else CatastropheStopSpecV2.from_mapping(spec.catastrophe_stop)
    )

    root = Path(output)
    root.mkdir(parents=True, exist_ok=False)
    artifact_path = root / spec.plugin_module
    artifact_path.write_text(spec.source_code, encoding="utf-8")
    art_sha = file_hash(artifact_path)

    manifest = CandidateManifestV2.build(
        strategy_id=spec.strategy_id,
        strategy_version=spec.strategy_version,
        plugin_module=spec.plugin_module,
        plugin_class=spec.plugin_class,
        symbols=spec.symbols,
        primary_cadence=spec.primary_cadence,
        active_cadence=spec.active_cadence,
        warmup_bars=spec.warmup_bars,
        required_s2_series=spec.required_s2_series,
        s2_max_staleness_ms=spec.s2_max_staleness_ms,
        parameters=spec.parameters,
        execution_profile=exec_prof,
        catastrophe_stop=cat_stop,
        governance_ceiling=spec.governance_ceiling,
        artifact_sha256=art_sha,
        data_pins=spec.data_pins,
    )
    manifest_path = root / "candidate_manifest.json"
    manifest_path.write_text(manifest.to_json() + "\n", encoding="utf-8")

    if verify_isolated:
        report = isolated_portfolio(root, core_src)
        if (
            not report.get("isolated")
            or report.get("spec_sha256") != manifest.spec_sha256
            or report.get("artifact_sha256") != manifest.artifact_sha256
            or report.get("strategy_id") != manifest.strategy_id
        ):
            raise RuntimeError(f"ISOLATED_VERIFICATION_MISMATCH: {report}")
    return manifest


__all__ = ["ExportSpecV2", "export_strategy_v2", "resolve_export_spec_v2"]
