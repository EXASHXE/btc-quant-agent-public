"""Build and validate portable, source-available pure-stdlib decision rules and ABI-V4 portfolios."""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import inspect
import json
import os
import subprocess
import sys
import textwrap
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..compute.store import atomic
from ..data.exogenous import EXOGENOUS_ROOT_ENV, admit_exogenous_manifest
from ..data.market import PANEL_V2_MANIFEST, PANEL_V2_SHA, file_hash
from ..sdk.portable import portable


def _resolve_quant_core_src(quant_core_path: str | Path | None = None) -> Path:
    if quant_core_path is not None:
        p = Path(quant_core_path).resolve()
        if not (p / "quant_core" / "portfolio_v2.py").is_file():
            raise ValueError(f"quant_core portfolio_v2.py not found under {p}")
        return p
    spec = importlib.util.find_spec("quant_core")
    if spec is not None and spec.origin is not None:
        return Path(spec.origin).resolve().parents[1]
    sibling = Path(__file__).resolve().parents[5] / "quant_core" / "src"
    if (sibling / "quant_core" / "portfolio_v2.py").is_file():
        if str(sibling) not in sys.path:
            sys.path.insert(0, str(sibling))
        return sibling
    raise ValueError("provide quant_core V2/V4 source path")


_FORBIDDEN_DYNAMIC_CALLS = frozenset({"__import__", "eval", "exec", "compile"})
_FORBIDDEN_DYNAMIC_ATTRS = frozenset({"import_module", "__import__"})
_FORBIDDEN_DYNAMIC_MODULES = frozenset({"importlib"})


def _assert_pure_stdlib_ast(source_text: str, *, allow_quant_core: bool = True, label: str = "<src>") -> None:
    tree = ast.parse(source_text, filename=label)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in _FORBIDDEN_DYNAMIC_MODULES:
                    raise ValueError(f"dynamic import module {alias.name!r} forbidden in {label}")
                if root in sys.stdlib_module_names:
                    continue
                if allow_quant_core and root == "quant_core":
                    continue
                raise ValueError(f"non-stdlib import {alias.name!r} in {label}")
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                continue
            root = (node.module or "").split(".")[0]
            if root in _FORBIDDEN_DYNAMIC_MODULES:
                raise ValueError(f"dynamic import module {node.module!r} forbidden in {label}")
            if root in sys.stdlib_module_names:
                continue
            if allow_quant_core and root == "quant_core":
                continue
            raise ValueError(f"non-stdlib import-from {node.module!r} in {label}")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _FORBIDDEN_DYNAMIC_CALLS:
                raise ValueError(f"dynamic call {node.func.id!r} forbidden in {label}")
            if isinstance(node.func, ast.Attribute) and node.func.attr in _FORBIDDEN_DYNAMIC_ATTRS:
                raise ValueError(f"dynamic import attribute {node.func.attr!r} forbidden in {label}")


def isolated(path, core, records=()):
    if core is None:
        core = _resolve_quant_core_src(None)
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            str(Path(__file__).with_name("isolated.py")),
            str(path),
            str(core),
        ],
        input=json.dumps(records, allow_nan=False),
        text=True,
        capture_output=True,
        timeout=90,
        check=False,
    )
    if proc.returncode:
        raise RuntimeError(proc.stderr[-1500:])
    return json.loads(proc.stdout)


def export(strategy, output, quant_core_v2_path=None, **options):
    """Legacy single-symbol StrategyPluginV2 exporter (preserved for backward compatibility)."""
    kernel = portable(strategy, **options)
    src = textwrap.dedent(inspect.getsource(kernel.rule))
    fn = ast.parse(src).body[0]
    if not isinstance(fn, ast.FunctionDef) or fn.decorator_list or kernel.rule.__closure__:
        raise ValueError("standalone rule required")
    for node in ast.walk(fn):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            modules = (
                [node.module] if isinstance(node, ast.ImportFrom) else [x.name for x in node.names]
            )
            if any((m or "").split(".")[0] not in sys.stdlib_module_names for m in modules):
                raise ValueError("pure stdlib required")
    fn.name = "rule"
    source = ast.unparse(fn)
    if kernel.weight_mode:
        source = (
            source.replace("def rule(", "def weights(", 1)
            + """
def rule(closes, now, position, state, params):
    symbol=params['symbol']
    weight=weights({symbol:{'close':closes}})[symbol][-1]*10000
    if abs(weight-round(weight))>1e-9:
        raise ValueError("weight cannot be represented in integral bp")
    return int(round(weight)),state
"""
        )
    digest = hashlib.sha256(source.encode()).hexdigest()
    root = Path(output)
    root.mkdir(parents=True, exist_ok=False)
    path = root / "candidate.py"
    header = f"NAME={kernel.name!r}\nSYMBOL={kernel.symbol!r}\nCLOCK={kernel.clock!r}\nPARAMS={kernel.params!r}\nRULE_HASH={digest!r}\n"
    path.write_text(header + source + "\n" + Path(__file__).with_name("adapter.py.in").read_text())
    manifest = isolated(path, quant_core_v2_path)
    for key in ("diffs", "decisions", "counts", "isolated"):
        manifest.pop(key)
    if file_hash(path) != manifest["artifact_sha256"]:
        raise ValueError("adapter digest")
    atomic(root / "candidate_manifest.json", manifest)
    return manifest


def _render_portfolio_candidate_source(
    *,
    strategy_id: str,
    strategy_version: str,
    symbols: tuple[str, ...],
    warmup_bars: Mapping[str, int],
    required_s2_series: tuple[str, ...],
    s2_max_staleness_ms: int,
    parameters: Mapping[str, Any],
    execution_profile_dict: Mapping[str, Any],
    catastrophe_stop_dict: Mapping[str, Any],
    governance_ceiling: str,
    data_pins: Mapping[str, str],
) -> str:
    """Render standalone 100% pure-stdlib + quant_core ABI-V4 PortfolioPlugin artifact."""
    return (
        '"""Standalone ABI-V4 PortfolioPluginV2 artifact (pure stdlib + quant_core only)."""\n\n'
        "from __future__ import annotations\n\n"
        "from typing import Any\n\n"
        "from quant_core.plugins.sp2_portfolio_core import HOLD_PORTFOLIO_IDS\n"
        "from quant_core.plugins.sp2_portfolio_plugin import SP2PortfolioPlugin\n"
        "from quant_core.portfolio_v2 import (\n"
        "    CandidateManifestV2,\n"
        "    CatastropheStopSpecV2,\n"
        "    ExecutionProfileSpecV2,\n"
        ")\n"
        "from quant_core.strategy_contracts import require_contract\n\n"
        f"STRATEGY_ID: str = {strategy_id!r}\n"
        f"STRATEGY_VERSION: str = {strategy_version!r}\n"
        f"SYMBOLS: tuple[str, ...] = {symbols!r}\n"
        'PRIMARY_CADENCE: str = "1h"\n'
        'ACTIVE_CADENCE: str = "5m"\n'
        f"WARMUP_BARS: dict[str, int] = {dict(sorted(warmup_bars.items()))!r}\n"
        f"REQUIRED_S2_SERIES: tuple[str, ...] = {required_s2_series!r}\n"
        f"S2_MAX_STALENESS_MS: int = {int(s2_max_staleness_ms)!r}\n"
        f"GOVERNANCE_CEILING: str = {governance_ceiling!r}\n"
        f"PARAMETERS: dict[str, Any] = {dict(sorted(parameters.items()))!r}\n"
        f"EXECUTION_PROFILE: dict[str, Any] = {dict(sorted(execution_profile_dict.items()))!r}\n"
        f"CATASTROPHE_STOP: dict[str, Any] = {dict(sorted(catastrophe_stop_dict.items()))!r}\n"
        f"DATA_PINS: dict[str, str] = {dict(sorted(data_pins.items()))!r}\n\n\n"
        "class PortfolioPlugin(SP2PortfolioPlugin):\n"
        '    """Exported zero-drift ABI-V4 PortfolioPluginV2 bound to canonical policy & parameters."""\n\n'
        "    def __init__(\n"
        "        self,\n"
        "        manifest: CandidateManifestV2 | None = None,\n"
        "        *,\n"
        "        artifact_sha256: str | None = None,\n"
        "    ) -> None:\n"
        '        require_contract(STRATEGY_ID not in HOLD_PORTFOLIO_IDS, "STRATEGY_ON_HOLD")\n'
        "        if manifest is None:\n"
        "            require_contract(\n"
        '                artifact_sha256 is not None, "ARTIFACT_SHA256_OR_MANIFEST_REQUIRED"\n'
        "            )\n"
        "            assert artifact_sha256 is not None\n"
        "            manifest = CandidateManifestV2.build(\n"
        "                strategy_id=STRATEGY_ID,\n"
        "                strategy_version=STRATEGY_VERSION,\n"
        '                plugin_module="candidate.py",\n'
        '                plugin_class="PortfolioPlugin",\n'
        "                symbols=SYMBOLS,\n"
        "                primary_cadence=PRIMARY_CADENCE,\n"
        "                active_cadence=ACTIVE_CADENCE,\n"
        "                warmup_bars=WARMUP_BARS,\n"
        "                required_s2_series=REQUIRED_S2_SERIES,\n"
        "                s2_max_staleness_ms=S2_MAX_STALENESS_MS,\n"
        "                parameters=PARAMETERS,\n"
        "                execution_profile=ExecutionProfileSpecV2.from_mapping(EXECUTION_PROFILE),\n"
        "                catastrophe_stop=CatastropheStopSpecV2.from_mapping(CATASTROPHE_STOP),\n"
        "                governance_ceiling=GOVERNANCE_CEILING,\n"
        "                artifact_sha256=artifact_sha256,\n"
        "                data_pins=DATA_PINS,\n"
        "            )\n"
        "        else:\n"
        "            require_contract(\n"
        '                isinstance(manifest, CandidateManifestV2), "INVALID_CANDIDATE_MANIFEST"\n'
        "            )\n"
        "            require_contract(\n"
        '                manifest.strategy_id not in HOLD_PORTFOLIO_IDS, "STRATEGY_ON_HOLD"\n'
        "            )\n"
        "            expected_manifest = CandidateManifestV2.build(\n"
        "                strategy_id=STRATEGY_ID,\n"
        "                strategy_version=STRATEGY_VERSION,\n"
        "                plugin_module=manifest.plugin_module,\n"
        "                plugin_class=manifest.plugin_class,\n"
        "                symbols=SYMBOLS,\n"
        "                primary_cadence=PRIMARY_CADENCE,\n"
        "                active_cadence=ACTIVE_CADENCE,\n"
        "                warmup_bars=WARMUP_BARS,\n"
        "                required_s2_series=REQUIRED_S2_SERIES,\n"
        "                s2_max_staleness_ms=S2_MAX_STALENESS_MS,\n"
        "                parameters=PARAMETERS,\n"
        "                execution_profile=ExecutionProfileSpecV2.from_mapping(EXECUTION_PROFILE),\n"
        "                catastrophe_stop=CatastropheStopSpecV2.from_mapping(CATASTROPHE_STOP),\n"
        "                governance_ceiling=GOVERNANCE_CEILING,\n"
        "                artifact_sha256=manifest.artifact_sha256,\n"
        "                data_pins=DATA_PINS,\n"
        "            )\n"
        "            require_contract(\n"
        "                manifest == expected_manifest\n"
        "                and manifest.spec_sha256 == expected_manifest.spec_sha256,\n"
        '                "ARTIFACT_POLICY_BINDING_MISMATCH",\n'
        "            )\n"
        "        super().__init__(manifest)\n"
    )


def isolated_portfolio(
    output_dir: str | Path,
    quant_core_path: str | Path | None = None,
    payload: Mapping[str, Any] | None = None,
    *,
    timeout: int = 180,
) -> dict[str, Any]:
    """Run exported PortfolioPluginV2 artifact in isolated `python -I -S -B` subprocess."""
    core_src = _resolve_quant_core_src(quant_core_path)
    root = Path(output_dir).resolve()
    manifest_path = root / "candidate_manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing manifest: {manifest_path}")
    stdin_payload = json.dumps(
        payload if payload is not None else {"frames": [], "restart_at_indices": []},
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            str(Path(__file__).with_name("isolated_portfolio.py")),
            str(manifest_path),
            str(core_src),
        ],
        input=stdin_payload,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"isolated_portfolio failed (rc={proc.returncode}):\n{proc.stderr[-2500:]}"
        )
    return json.loads(proc.stdout)


def export_portfolio_v2(
    strategy_id: str,
    output: str | Path,
    *,
    quant_core_path: str | Path | None = None,
    strategy_version: str = "1.0.0",
    execution_profile: Any = None,
    catastrophe_stop: Any = None,
    reference_capital_usdt: Decimal | str | int | None = None,
    governance_ceiling: str = "SHADOW_ONLY",
    data_pins: Mapping[str, str] | None = None,
    exogenous_root: str | Path | None = None,
    verify_isolated: bool = True,
) -> Any:
    """Export an allowlisted 3M portfolio finalist to ABI-V4 CandidateManifestV2 + pure-stdlib artifact.

    ONLY ``SP2_DEFENSIVE_RB5_R1B_3M`` and ``SP2_BALANCED_RB5_R1B_3M`` are permitted.
    ``SP2_ALPHA_SC4_R1B_3M`` stays strictly on HOLD and fails closed.
    """
    core_src = _resolve_quant_core_src(quant_core_path)
    from quant_core.plugins.sp2_portfolio_core import (
        DEFAULT_CATASTROPHE_STOP_V4,
        EXPORTABLE_PORTFOLIO_PRESETS,
        HOLD_PORTFOLIO_IDS,
        MAJORS_3,
        build_preset_parameters,
    )
    from quant_core.portfolio_v2 import (
        DEFAULT_S2_MAX_STALENESS_MS,
        REQUIRED_S2_SERIES_WAVE0,
        CandidateManifestV2,
        CatastropheStopSpecV2,
        ExecutionProfileSpecV2,
    )

    if strategy_id in HOLD_PORTFOLIO_IDS:
        raise ValueError(
            f"{strategy_id} is on HOLD and forbidden from studio.export v2 export"
        )
    if strategy_id not in EXPORTABLE_PORTFOLIO_PRESETS:
        raise ValueError(
            f"Unsupported strategy_id {strategy_id!r} for export_portfolio_v2; "
            f"only {sorted(EXPORTABLE_PORTFOLIO_PRESETS)} are exportable"
        )

    preset = EXPORTABLE_PORTFOLIO_PRESETS[strategy_id]
    params = build_preset_parameters(
        strategy_id, reference_capital_usdt=reference_capital_usdt
    )

    if execution_profile is None:
        exec_prof = ExecutionProfileSpecV2(
            profile_id=str(preset["default_profile_id"]),
            netting_mode="unified_net",
            rounding_mode="ROUND_FLOOR",
            deadband_abs=Decimal("0.01"),
            deadband_rel=Decimal("0.12"),
            max_gross_leverage=Decimal("1.85"),
            max_leg_leverage=Decimal("0.95"),
            min_notional_aware=True,
            step_round_aware=True,
            min_notional_buffer=preset["default_min_notional_buffer"],
            btc_policy="allow",
            weight_quant=Decimal("0.000001"),
        )
    elif isinstance(execution_profile, ExecutionProfileSpecV2):
        exec_prof = execution_profile
    else:
        exec_prof = ExecutionProfileSpecV2.from_mapping(execution_profile)

    if catastrophe_stop is None:
        cat_stop = DEFAULT_CATASTROPHE_STOP_V4
    elif isinstance(catastrophe_stop, CatastropheStopSpecV2):
        cat_stop = catastrophe_stop
    else:
        cat_stop = CatastropheStopSpecV2.from_mapping(catastrophe_stop)

    pins: dict[str, str] = {
        "panel_v2_sha256": PANEL_V2_SHA,
        "dev_manifest_sha256": PANEL_V2_MANIFEST,
    }
    exog_dir = exogenous_root if exogenous_root is not None else os.environ.get(EXOGENOUS_ROOT_ENV)
    if exog_dir is not None and Path(exog_dir).is_dir():
        _, _, exog_sha = admit_exogenous_manifest(exog_dir)
        pins["exogenous_s2_manifest_sha256"] = exog_sha
    if data_pins:
        reserved = set(pins.keys())
        for k, v in data_pins.items():
            sk, sv = str(k), str(v)
            if sk in reserved and sv != pins[sk]:
                raise ValueError(
                    f"Cannot overwrite reserved data_pin {sk!r}: expected={pins[sk]} got={sv}"
                )
            pins[sk] = sv

    # Verify all quant_core/plugins/**/*.py files are 100% pure stdlib + quant_core only.
    plugins_dir = core_src / "quant_core" / "plugins"
    for py_file in sorted(plugins_dir.rglob("*.py")):
        _assert_pure_stdlib_ast(
            py_file.read_text(encoding="utf-8"),
            allow_quant_core=True,
            label=str(py_file),
        )

    warmup_bars = {"1h": 1440, "5m": 12}
    candidate_src = _render_portfolio_candidate_source(
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        symbols=MAJORS_3,
        warmup_bars=warmup_bars,
        required_s2_series=REQUIRED_S2_SERIES_WAVE0,
        s2_max_staleness_ms=DEFAULT_S2_MAX_STALENESS_MS,
        parameters=params,
        execution_profile_dict=exec_prof.to_canonical_dict(),
        catastrophe_stop_dict=cat_stop.to_canonical_dict(),
        governance_ceiling=governance_ceiling,
        data_pins=pins,
    )
    _assert_pure_stdlib_ast(candidate_src, allow_quant_core=True, label="candidate.py")

    root = Path(output)
    root.mkdir(parents=True, exist_ok=False)
    artifact_path = root / "candidate.py"
    artifact_path.write_text(candidate_src, encoding="utf-8")
    art_sha = file_hash(artifact_path)

    manifest = CandidateManifestV2.build(
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        plugin_module="candidate.py",
        plugin_class="PortfolioPlugin",
        symbols=MAJORS_3,
        primary_cadence="1h",
        active_cadence="5m",
        warmup_bars=warmup_bars,
        required_s2_series=REQUIRED_S2_SERIES_WAVE0,
        s2_max_staleness_ms=DEFAULT_S2_MAX_STALENESS_MS,
        parameters=params,
        execution_profile=exec_prof,
        catastrophe_stop=cat_stop,
        governance_ceiling=governance_ceiling,
        artifact_sha256=art_sha,
        data_pins=pins,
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
            raise RuntimeError(f"isolated portfolio verification mismatch: {report}")
    return manifest


from .generic import ExportSpecV2, export_strategy_v2

__all__ = [
    "ExportSpecV2",
    "export",
    "export_portfolio_v2",
    "export_strategy_v2",
    "isolated",
    "isolated_portfolio",
]
