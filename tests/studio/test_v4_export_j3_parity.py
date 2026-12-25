"""Offline AST, ABI-V4 export, 0-diff parity, restart, G1_EPS, and catastrophe-SL tests."""

from __future__ import annotations

import ast
import importlib.util
import json
import math
import sys
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
QUANT_CORE_SRC = REPO_ROOT / "packages/quant_core/src"
if importlib.util.find_spec("quant_core") is None and str(QUANT_CORE_SRC) not in sys.path:
    sys.path.insert(0, str(QUANT_CORE_SRC))

from quant_research.studio.data import MAJORS_3
from quant_research.studio.data.exogenous import ACTIVE_DEV_END_MS
from quant_research.studio.data.market import PANEL_V2_MANIFEST, PANEL_V2_SHA
from quant_research.studio.export import (
    export,
    export_portfolio_v2,
    isolated_portfolio,
)
from quant_research.studio.export.verify_portfolio_v2_parity import (
    AnchoredStopEpisodeState,
    advance_anchored_episode_stop,
    build_isolated_frames_from_panel,
)
from quant_research.studio.sdk.plugins.spack2_portfolio import (
    ALL_SATELLITE_CAPS,
    FROZEN_UNIT_SPECS,
    SATELLITE_CAPS,
    UNIT_SPECS_ALL,
    _apply_execution_profile,
    compute_spack2_portfolio_weights,
    get_finalist_portfolio_params,
    normalize_spack2_portfolio_params,
)
from quant_research.studio.sdk.swarm_r1 import build_swarm_causal_panel
from quant_research.studio.sdk.template import template

from quant_core.plugins import (
    DEFAULT_CATASTROPHE_STOP_V4,
    EXPORTABLE_PORTFOLIO_PRESETS,
    HOLD_PORTFOLIO_IDS,
    TA2_3M_UNIT_ID,
    SP2PortfolioPlugin,
    quantize_row_down_zero_tolerance,
)
from quant_core.portfolio_v2 import (
    EXOGENOUS_S2_CONTEXT_KEY,
    PORTFOLIO_STATE_SYMBOL,
    REQUIRED_S2_SERIES_WAVE0,
    CandidateManifestV2,
    CatastropheStopSpecV2,
    ExecutionProfileSpecV2,
    HourlyFeatureBarV2,
    PortfolioPluginV2,
    S2SeriesPointV2,
    S2SnapshotV2,
)
from quant_core.strategy_contracts import HOUR_MS, StrategyContractError
from quant_core.strategy_v2 import BarV2, CrossAssetFrameV2

from .test_swarm_r1 import T0, _synthetic_swarm_panel
from .test_swarm_r2 import _synthetic_r2_s2_data

_FORBIDDEN_IO_MODULES = frozenset(
    {"os", "pathlib", "time", "datetime", "socket", "http", "urllib", "subprocess", "shutil", "tempfile"}
)


def _reject_json_float(token: str) -> Any:
    raise ValueError(f"Binary JSON float literal forbidden: {token!r}")


# ---------------------------------------------------------------------------
# 1. Pure-Stdlib AST & Zero-IO Contract Audit
# ---------------------------------------------------------------------------


def test_quant_core_plugins_ast_pure_stdlib_and_zero_io() -> None:
    plugins_dir = QUANT_CORE_SRC / "quant_core/plugins"
    py_files = sorted(plugins_dir.glob("*.py"))
    assert [p.name for p in py_files] == [
        "__init__.py",
        "sp2_portfolio_core.py",
        "sp2_portfolio_plugin.py",
    ]
    all_py_files = sorted(plugins_dir.rglob("*.py"))
    assert len(all_py_files) >= len(py_files)
    assert all(p.is_file() for p in all_py_files)
    for path in all_py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    assert root in sys.stdlib_module_names, f"{path}: non-stdlib import {alias.name}"
                    assert root not in _FORBIDDEN_IO_MODULES, f"{path}: forbidden IO import {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    continue
                root = (node.module or "").split(".")[0]
                assert root in sys.stdlib_module_names, f"{path}: non-stdlib import-from {node.module}"
                assert root not in _FORBIDDEN_IO_MODULES, f"{path}: forbidden IO import-from {node.module}"
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id != "open", f"{path}: open() forbidden in pure-stdlib plugin"
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert node.func.attr not in {"import_module", "__import__"}, (
                    f"{path}: dynamic import {node.func.attr} forbidden in pure-stdlib plugin"
                )


# ---------------------------------------------------------------------------
# 2. Explicit 3M Config, ES Preservation & Alpha HOLD Guard
# ---------------------------------------------------------------------------


def test_explicit_3m_unit_config_and_es_preservation(tmp_path: Path) -> None:
    # Frozen ES definitions preserved untouched
    assert set(FROZEN_UNIT_SPECS.keys()) == {
        "PK_B1_SYSA1_N301",
        "PK_B1_S2503_VETO",
        "SP1_B2_R2N101_MFE",
        "SP1_B3_R2N202_ES_LIQ",
        "SP1_B3_R2N201_ES_REG",
    }
    assert SATELLITE_CAPS == {
        "SP1_B2_R2N101_MFE": 0.30,
        "SP1_B3_R2N202_ES_LIQ": 0.25,
        "SP1_B3_R2N201_ES_REG": 0.30,
    }
    # First-class 3M unit declaratively registered without monkey-patching
    assert TA2_3M_UNIT_ID in UNIT_SPECS_ALL
    assert UNIT_SPECS_ALL[TA2_3M_UNIT_ID]["symbols"] == MAJORS_3
    assert UNIT_SPECS_ALL[TA2_3M_UNIT_ID]["params"]["hold_hours"] == 42
    assert ALL_SATELLITE_CAPS[TA2_3M_UNIT_ID] == 0.30

    # Selecting both ES and 3M variants of bucket B3b fails closed
    with pytest.raises(ValueError, match="Cannot select both"):
        normalize_spack2_portfolio_params(
            "SPACK2-PORTFOLIO",
            {
                "architecture": "static_ew",
                "units": ["PK_B1_SYSA1_N301", "SP1_B3_R2N201_ES_REG", TA2_3M_UNIT_ID],
            },
        )

    # Wave-0 allowlist strictly allows DEF-3M & BAL-3M ONLY; Alpha stays on HOLD
    assert set(EXPORTABLE_PORTFOLIO_PRESETS.keys()) == {
        "SP2_DEFENSIVE_RB5_R1B_3M",
        "SP2_BALANCED_RB5_R1B_3M",
    }
    for held in sorted(HOLD_PORTFOLIO_IDS):
        with pytest.raises(ValueError, match="HOLD"):
            export_portfolio_v2(held, tmp_path / f"blocked_{held}", quant_core_path=QUANT_CORE_SRC)
        with pytest.raises(ValueError, match="HOLD"):
            get_finalist_portfolio_params(held)

    with pytest.raises(ValueError, match="Unsupported strategy_id"):
        export_portfolio_v2(
            "SP2_UNKNOWN_SYSTEM", tmp_path / "blocked_unknown", quant_core_path=QUANT_CORE_SRC
        )


# ---------------------------------------------------------------------------
# 3. Zero-Tolerance G1_EPS Closure & Strict Binary-Float Rejection
# ---------------------------------------------------------------------------


def test_g1_eps_zero_tolerance_adversarial_counterexamples() -> None:
    panel = _synthetic_swarm_panel(MAJORS_3, n_hours=10, seed=919)
    c = build_swarm_causal_panel(panel).base
    btc_j, eth_j, sol_j = c.sym_to_idx["BTCUSDT"], c.sym_to_idx["ETHUSDT"], c.sym_to_idx["SOLUSDT"]
    c.close[:, btc_j] = 50_000.0
    c.close[:, eth_j] = 2_000.0
    c.close[:, sol_j] = 100.0

    # Adversarial cases:
    # 1) Astra P2 G1_EPS exact: (.95, .80, 0) -> (.86, .80, .1000000000005) => deadband latches .95 => 1.8500000000005
    # 2) ABI-V4 counterexample: (.95, .80, 0) -> (.86, .80, .1900000000005)
    # 3) IEEE-754 1-ULP overshoot triple: (0.832891, 0.930807, 0.086302) -> float sum 1.8500000000000003
    adversarial_cases = [
        ([0.95, 0.80, 0.0], [0.86, 0.80, 0.1000000000005]),
        ([0.95, 0.80, 0.0], [0.86, 0.80, 0.1900000000005]),
        ([0.95, 0.90, 0.0], [0.86, 0.90, 0.09]),
        ([0.832891, 0.930807, 0.086302], [0.832891, 0.930807, 0.086302]),
    ]
    for bar0, bar1 in adversarial_cases:
        raw_w = np.zeros_like(c.close, dtype="float64")
        raw_w[0, [btc_j, eth_j, sol_j]] = bar0
        raw_w[1:, [btc_j, eth_j, sol_j]] = bar1

        for ref_cap in (5000.0, 1000.0, 500.0, None):
            prof = normalize_spack2_portfolio_params(
                "SPACK2-PORTFOLIO",
                {
                    "architecture": "barbell",
                    "units": ["PK_B1_SYSA1_N301"],
                    "allocations": {"PK_B1_SYSA1_N301": 1.0},
                    "execution_profile": {
                        "profile_id": "g1_eps_zero_tol",
                        "deadband_abs": 0.01,
                        "deadband_rel": 0.12,
                        "min_notional_buffer": 1.12,
                        "max_leg_leverage": 0.95,
                        "max_gross_leverage": 1.85,
                        "reference_capital_usdt": ref_cap,
                    },
                },
            )["execution_profile"]
            out = _apply_execution_profile(c, raw_w, prof, capital_usdt=ref_cap)
            # Literal zero tolerance in BOTH float64 and exact Decimal!
            assert float(np.max(np.sum(np.abs(out), axis=1))) <= 1.85
            assert float(np.max(np.abs(out))) <= 0.95
            for row in out:
                dec_gross = sum((abs(Decimal(repr(float(x)))) for x in row), Decimal("0"))
                assert dec_gross <= Decimal("1.85")

    # Direct Core helper check on 1-ULP IEEE-754 overshoot triple
    q = quantize_row_down_zero_tolerance(
        {
            "BTCUSDT": Decimal("0.832891"),
            "ETHUSDT": Decimal("0.930807"),
            "SOLUSDT": Decimal("0.086302"),
        }
    )
    assert sum((abs(v) for v in q.values()), Decimal("0")) <= Decimal("1.85")
    assert sum(abs(float(v)) for v in q.values()) <= 1.85


def test_abi_v4_boundary_rejects_binary_floats(tmp_path: Path) -> None:
    out_dir = tmp_path / "def_3m_float_check"
    manifest = export_portfolio_v2(
        "SP2_DEFENSIVE_RB5_R1B_3M", out_dir, quant_core_path=QUANT_CORE_SRC
    )
    plugin = SP2PortfolioPlugin(manifest)
    assert isinstance(plugin, PortfolioPluginV2)
    state = plugin.initial_state(0)
    assert state.symbol == PORTFOLIO_STATE_SYMBOL

    bar = HourlyFeatureBarV2(
        open_ms=T0 - HOUR_MS,
        end_ms=T0,
        open=Decimal("42000"),
        high=Decimal("42500"),
        low=Decimal("41900"),
        close=Decimal("42300"),
        volume=Decimal("100"),
        quote_volume=Decimal("4220000"),
        taker_buy_volume=Decimal("60"),
        rv_5m=Decimal("0.00012"),
        up_rv_5m=Decimal("0.00008"),
        dn_rv_5m=Decimal("0.00004"),
        prem_mean=Decimal("0.0002"),
    )
    frame = CrossAssetFrameV2(
        generation_id="0" * 64,
        cycle_ms=T0,
        bar_cutoff_ms=T0,
        symbols=MAJORS_3,
        evidence_lane="DEV",
        source_origin="test",
        source_publication_sha256="0" * 64,
        bars={s: {"1h": (bar,)} for s in MAJORS_3},
    )

    with pytest.raises(StrategyContractError, match="BINARY_FLOAT_FORBIDDEN"):
        plugin.evaluate_portfolio_v2(frame, state=state, equity_usdt=5000.0)  # type: ignore[arg-type]

    with pytest.raises(StrategyContractError, match="BINARY_FLOAT_FORBIDDEN"):
        plugin.evaluate_portfolio_v2(frame, state=state, positions={"BTCUSDT": 0.1})  # type: ignore[dict-item]

    with pytest.raises(StrategyContractError, match="BINARY_FLOAT_FORBIDDEN"):
        plugin.evaluate_portfolio_v2(
            frame,
            state=state,
            filter_specs={"BTCUSDT": {"step_size": 0.001, "min_notional": Decimal("100")}},  # type: ignore[dict-item]
        )


# ---------------------------------------------------------------------------
# 4. Export v2 Manifest Contract, Tamper Rejection & Legacy Backward Compat
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("strategy_id", ["SP2_DEFENSIVE_RB5_R1B_3M", "SP2_BALANCED_RB5_R1B_3M"])
def test_export_portfolio_v2_manifest_and_tamper_rejection(
    strategy_id: str, tmp_path: Path
) -> None:
    out_dir = tmp_path / strategy_id
    manifest = export_portfolio_v2(
        strategy_id,
        out_dir,
        quant_core_path=QUANT_CORE_SRC,
        reference_capital_usdt="5000",
    )
    raw_manifest = (out_dir / "candidate_manifest.json").read_text(encoding="utf-8")
    # Zero binary floats in emitted JSON manifest
    doc = json.loads(raw_manifest, parse_float=_reject_json_float)
    restored = CandidateManifestV2.from_json(raw_manifest)
    assert restored == manifest

    assert manifest.strategy_id == strategy_id
    assert manifest.warmup_bars == {"1h": 1440, "5m": 12}
    assert manifest.required_s2_series == REQUIRED_S2_SERIES_WAVE0
    assert manifest.execution_profile.rounding_mode == "ROUND_FLOOR"
    assert manifest.execution_profile.max_gross_leverage == Decimal("1.85")
    assert manifest.execution_profile.max_leg_leverage == Decimal("0.95")
    assert manifest.catastrophe_stop == DEFAULT_CATASTROPHE_STOP_V4
    assert manifest.parameters["ta2_unit_id"] == TA2_3M_UNIT_ID
    assert TA2_3M_UNIT_ID in manifest.parameters["units"]
    assert manifest.parameters["unit_specs"][TA2_3M_UNIT_ID]["symbols"] == tuple(MAJORS_3)
    assert manifest.data_pins["panel_v2_sha256"] == PANEL_V2_SHA
    assert manifest.data_pins["dev_manifest_sha256"] == PANEL_V2_MANIFEST
    assert doc["spec_sha256"] == manifest.spec_sha256

    # Tampered artifact fails closed in isolated -I -S -B verification
    cand_path = out_dir / "candidate.py"
    orig_code = cand_path.read_text(encoding="utf-8")
    cand_path.write_text(orig_code + "\n# tampered\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="artifact_sha256 mismatch"):
        isolated_portfolio(out_dir, QUANT_CORE_SRC)
    cand_path.write_text(orig_code, encoding="utf-8")

    # Tampered manifest fails closed
    bad_manifest = raw_manifest.replace("SP1_B3_R2N201_3M_H42", "SP1_B3_R2N201_ES_REG", 1)
    (out_dir / "candidate_manifest.json").write_text(bad_manifest, encoding="utf-8")
    with pytest.raises(RuntimeError, match="MANIFEST_SPEC_SHA256_MISMATCH"):
        isolated_portfolio(out_dir, QUANT_CORE_SRC)


@pytest.mark.parametrize("strategy_id", ["SP2_DEFENSIVE_RB5_R1B_3M", "SP2_BALANCED_RB5_R1B_3M"])
def test_f3_exported_candidate_full_policy_binding_and_hold_guard(
    strategy_id: str, tmp_path: Path
) -> None:
    """F3 regression: rebuilt valid-SHA manifests mutating ANY policy field fail closed."""
    from quant_research.studio.export import _assert_pure_stdlib_ast

    out_dir = tmp_path / f"f3_bind_{strategy_id}"
    manifest = export_portfolio_v2(
        strategy_id,
        out_dir,
        quant_core_path=QUANT_CORE_SRC,
        reference_capital_usdt="5000",
    )
    cand_path = out_dir / "candidate.py"
    manifest_path = out_dir / "candidate_manifest.json"
    orig_manifest_json = manifest_path.read_text(encoding="utf-8")

    # Generated candidate.py remains 100% pure stdlib + quant_core only.
    _assert_pure_stdlib_ast(cand_path.read_text(encoding="utf-8"), allow_quant_core=True, label="candidate.py")

    # Load generated PortfolioPlugin directly for both direct and isolated subprocess checks.
    spec = importlib.util.spec_from_file_location(f"f3_cand_{strategy_id}", cand_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    plugin_cls = mod.PortfolioPlugin

    # Valid instantiations (explicit manifest and artifact_sha256-only) succeed.
    assert plugin_cls(manifest).manifest_v2 == manifest
    assert plugin_cls(artifact_sha256=manifest.artifact_sha256).manifest_v2 == manifest

    base_kwargs: dict[str, Any] = {
        "strategy_id": manifest.strategy_id,
        "strategy_version": manifest.strategy_version,
        "plugin_module": manifest.plugin_module,
        "plugin_class": manifest.plugin_class,
        "symbols": manifest.symbols,
        "primary_cadence": manifest.primary_cadence,
        "active_cadence": manifest.active_cadence,
        "warmup_bars": dict(manifest.warmup_bars),
        "required_s2_series": manifest.required_s2_series,
        "s2_max_staleness_ms": manifest.s2_max_staleness_ms,
        "parameters": dict(manifest.parameters),
        "execution_profile": manifest.execution_profile,
        "catastrophe_stop": manifest.catastrophe_stop,
        "governance_ceiling": manifest.governance_ceiling,
        "artifact_sha256": manifest.artifact_sha256,
        "data_pins": dict(manifest.data_pins),
    }

    alt_strategy_id = (
        "SP2_BALANCED_RB5_R1B_3M"
        if strategy_id == "SP2_DEFENSIVE_RB5_R1B_3M"
        else "SP2_DEFENSIVE_RB5_R1B_3M"
    )
    alt_params = dict(manifest.parameters)
    alt_params["gross_scale"] = "1.5"
    alt_pins = dict(manifest.data_pins)
    alt_pins["panel_v2_sha256"] = "0" * 64
    alt_exec_profile = ExecutionProfileSpecV2(
        profile_id=manifest.execution_profile.profile_id,
        netting_mode=manifest.execution_profile.netting_mode,
        rounding_mode=manifest.execution_profile.rounding_mode,
        deadband_abs=manifest.execution_profile.deadband_abs,
        deadband_rel=manifest.execution_profile.deadband_rel,
        max_gross_leverage=manifest.execution_profile.max_gross_leverage,
        max_leg_leverage=manifest.execution_profile.max_leg_leverage,
        min_notional_aware=manifest.execution_profile.min_notional_aware,
        step_round_aware=manifest.execution_profile.step_round_aware,
        min_notional_buffer=Decimal("1.02"),
        btc_policy=manifest.execution_profile.btc_policy,
        weight_quant=manifest.execution_profile.weight_quant,
    )
    alt_cat_stop = CatastropheStopSpecV2(
        floor_pct=Decimal("0.10"),
        atr_24h_mult=manifest.catastrophe_stop.atr_24h_mult,
        max_distance_pct=Decimal("0.40"),
        liquidation_safety_fraction=Decimal("0.80"),
    )

    mutations: list[tuple[str, dict[str, Any]]] = [
        ("governance_ceiling", {"governance_ceiling": "ELIGIBLE_ALLOWED"}),
        ("data_pins", {"data_pins": alt_pins}),
        ("s2_max_staleness_ms_121h", {"s2_max_staleness_ms": 121 * HOUR_MS}),
        ("catastrophe_stop", {"catastrophe_stop": alt_cat_stop}),
        ("execution_profile", {"execution_profile": alt_exec_profile}),
        ("warmup_bars", {"warmup_bars": {"1h": 720, "5m": 12}}),
        ("required_s2_series", {"required_s2_series": ("qqq", "stablecoin_supply")}),
        ("primary_cadence", {"primary_cadence": "4h"}),
        ("active_cadence", {"active_cadence": "15m"}),
        ("strategy_version", {"strategy_version": "2.0.0"}),
        ("symbols", {"symbols": ("BTCUSDT", "ETHUSDT")}),
        ("parameters", {"parameters": alt_params}),
        ("strategy_id_swap", {"strategy_id": alt_strategy_id}),
    ]

    for label, patch in mutations:
        rebuilt = CandidateManifestV2.build(**(base_kwargs | patch))
        # Direct instantiation fails closed.
        with pytest.raises(StrategyContractError, match="ARTIFACT_POLICY_BINDING_MISMATCH"):
            plugin_cls(rebuilt)
        # Isolated `-I -S -B` verification with unchanged candidate.py fails closed.
        manifest_path.write_text(rebuilt.to_json() + "\n", encoding="utf-8")
        with pytest.raises(RuntimeError, match="ARTIFACT_POLICY_BINDING_MISMATCH"):
            isolated_portfolio(out_dir, QUANT_CORE_SRC)

    # Rebuilt valid-SHA manifest targeting HOLD Alpha IDs fails closed with STRATEGY_ON_HOLD.
    for hold_id in sorted(HOLD_PORTFOLIO_IDS):
        rebuilt_hold = CandidateManifestV2.build(**(base_kwargs | {"strategy_id": hold_id}))
        with pytest.raises(StrategyContractError, match="STRATEGY_ON_HOLD"):
            plugin_cls(rebuilt_hold)
        manifest_path.write_text(rebuilt_hold.to_json() + "\n", encoding="utf-8")
        with pytest.raises(RuntimeError, match="STRATEGY_ON_HOLD"):
            isolated_portfolio(out_dir, QUANT_CORE_SRC)

    # Restoring original manifest passes isolated verification again.
    manifest_path.write_text(orig_manifest_json, encoding="utf-8")
    ok = isolated_portfolio(out_dir, QUANT_CORE_SRC)
    assert ok["isolated"] is True
    assert ok["spec_sha256"] == manifest.spec_sha256


def test_legacy_single_symbol_export_backward_compatible(tmp_path: Path) -> None:
    out_dir = tmp_path / "legacy_single"
    manifest = export(template(), out_dir, quant_core_v2_path=QUANT_CORE_SRC)
    assert (out_dir / "candidate.py").is_file()
    assert (out_dir / "candidate_manifest.json").is_file()
    assert manifest["strategy_id"] == template().name


# ---------------------------------------------------------------------------
# 5. Synthetic Full-Stack Parity, S2 Stale/Missing Degradation, 5m & Derisk
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def _synthetic_parity_ctx() -> dict[str, Any]:
    """Build synthetic panel, S2 data, and pure-Decimal ABI-V4 frames once across finalists."""
    panel = _synthetic_swarm_panel(MAJORS_3, n_hours=1700, seed=404)
    s2_data = _synthetic_r2_s2_data()
    decision_times, frames_s2 = build_isolated_frames_from_panel(
        panel, s2_data, warmup_bars=1440, equity_usdt=Decimal("5000")
    )
    _, frames_no_s2 = build_isolated_frames_from_panel(
        panel.loc[panel["decision_ms"] < T0 + 1500 * HOUR_MS].copy(),
        s2_tables=None,
        warmup_bars=1440,
        equity_usdt=Decimal("5000"),
    )
    stale_ms = T0 + 1000 * HOUR_MS
    stale_s2_payload = {
        "schema_version": "QUANT_S2_SNAPSHOT_V2",
        "as_of_ms": stale_ms,
        "max_staleness_ms": 120 * HOUR_MS,
        "series": {
            "qqq": [
                {
                    "available_ms": stale_ms - (25 - k) * 24 * HOUR_MS,
                    "fetched_ms": stale_ms - (25 - k) * 24 * HOUR_MS,
                    "updated_ms": stale_ms - (25 - k) * 24 * HOUR_MS,
                    "value": "400" if k < 24 else "350",
                    "source": "stale_test",
                }
                for k in range(25)
            ],
            "stablecoin_supply": [
                {
                    "available_ms": stale_ms - (25 - k) * 24 * HOUR_MS,
                    "fetched_ms": stale_ms - (25 - k) * 24 * HOUR_MS,
                    "updated_ms": stale_ms - (25 - k) * 24 * HOUR_MS,
                    "value": "150000000000" if k < 24 else "140000000000",
                    "source": "stale_test",
                }
                for k in range(25)
            ],
            "btc_etf_net_flow_musd": [],
        },
    }
    frames_stale = [dict(f, s2_snapshot=stale_s2_payload) for f in frames_no_s2[:5]]
    return {
        "panel": panel,
        "s2_data": s2_data,
        "decision_times": decision_times,
        "frames_s2": frames_s2,
        "frames_no_s2_15": frames_no_s2[:15],
        "frames_stale_5": frames_stale,
    }


@pytest.fixture(scope="module")
def _synthetic_isolated_reports(
    tmp_path_factory: pytest.TempPathFactory,
    _synthetic_parity_ctx: dict[str, Any],
) -> dict[str, Any]:
    """Export both synthetic finalists and run 6 pure-stdlib isolated calls (<=4 workers)."""
    root = tmp_path_factory.mktemp("synth_iso_exports")
    sids = ("SP2_DEFENSIVE_RB5_R1B_3M", "SP2_BALANCED_RB5_R1B_3M")
    exports: dict[str, tuple[Path, Any]] = {}
    for sid in sids:
        out_dir = root / f"export_{sid}"
        manifest = export_portfolio_v2(sid, out_dir, quant_core_path=QUANT_CORE_SRC)
        exports[sid] = (out_dir, manifest)

    tasks: list[tuple[str, str, Path, dict[str, Any]]] = []
    for sid in sids:
        out_dir, _ = exports[sid]
        tasks.append(
            (
                sid,
                "main",
                out_dir,
                {
                    "frames": _synthetic_parity_ctx["frames_s2"],
                    "restart_at_indices": [20, 120, 220],
                    "verify_restart_equivalence": True,
                },
            )
        )
        tasks.append(
            (
                sid,
                "missing",
                out_dir,
                {"frames": _synthetic_parity_ctx["frames_no_s2_15"], "restart_at_indices": [5]},
            )
        )
        tasks.append(
            (
                sid,
                "stale",
                out_dir,
                {"frames": _synthetic_parity_ctx["frames_stale_5"], "restart_at_indices": []},
            )
        )

    def _run_one(item: tuple[str, str, Path, dict[str, Any]]) -> tuple[tuple[str, str], dict[str, Any]]:
        sid, kind, out_dir, payload = item
        return (sid, kind), isolated_portfolio(out_dir, QUANT_CORE_SRC, payload, timeout=300)

    with ThreadPoolExecutor(max_workers=4) as pool:
        reports = dict(pool.map(_run_one, tasks))
    return {"exports": exports, "reports": reports}


@pytest.mark.slow
@pytest.mark.parametrize("strategy_id", ["SP2_DEFENSIVE_RB5_R1B_3M", "SP2_BALANCED_RB5_R1B_3M"])
def test_synthetic_isolated_parity_restart_and_s2_degradation(
    strategy_id: str,
    _synthetic_parity_ctx: dict[str, Any],
    _synthetic_isolated_reports: dict[str, Any],
) -> None:
    panel = _synthetic_parity_ctx["panel"]
    s2_data = _synthetic_parity_ctx["s2_data"]
    decision_times = _synthetic_parity_ctx["decision_times"]
    _out_dir, manifest = _synthetic_isolated_reports["exports"][strategy_id]

    r_params = get_finalist_portfolio_params(strategy_id, capital_usdt=5000.0)
    r_params["exogenous_data"] = dict(s2_data)
    c, w_res, _, _ = compute_spack2_portfolio_weights(
        "SPACK2-PORTFOLIO", panel, r_params, capital_usdt=5000.0
    )
    ms_to_idx = {int(t): i for i, t in enumerate(c.decision_ms)}

    report = _synthetic_isolated_reports["reports"][(strategy_id, "main")]
    assert report["isolated"] is True
    decisions = report["decisions"]
    assert len(decisions) == len(decision_times)
    assert report["restart_diff_count"] == 0
    assert len(report["restart_checkpoints"]) == 3

    weight_diffs = []
    max_weight_diff = Decimal("0")
    max_gross_observed = Decimal("0")
    max_leg_observed = Decimal("0")
    nonzero_bars = 0
    for dec in decisions:
        t_ms = int(dec["decision_ms"])
        r_idx = ms_to_idx[t_ms]
        gross = Decimal("0")
        bar_active = False
        for sym in manifest.symbols:
            j = c.sym_to_idx[sym]
            rw_f = float(w_res[r_idx, j])
            rw = Decimal(repr(rw_f)) if rw_f != 0.0 else Decimal("0")
            pw = Decimal(dec["target_weights"][sym])
            diff = abs(rw - pw)
            max_weight_diff = max(max_weight_diff, diff)
            if diff != Decimal("0"):
                weight_diffs.append({"decision_ms": t_ms, "symbol": sym, "r": str(rw), "p": str(pw)})
            max_leg_observed = max(max_leg_observed, abs(pw))
            gross += abs(pw)
            if pw != Decimal("0"):
                bar_active = True
        max_gross_observed = max(max_gross_observed, gross)
        if bar_active:
            nonzero_bars += 1

    assert len(weight_diffs) == 0, weight_diffs[:5]
    assert max_weight_diff == Decimal("0")
    assert nonzero_bars > 0
    assert max_gross_observed <= Decimal("1.85")
    assert max_leg_observed <= Decimal("0.95")

    # S2 missing & stale (>120h) deterministic degradation (zero crash, riskoff=False, s2_degraded=True)
    rep_missing = _synthetic_isolated_reports["reports"][(strategy_id, "missing")]
    assert rep_missing["isolated"] is True
    for dec in rep_missing["decisions"]:
        assert dec["diagnostics"]["s2_degraded"] is True
        assert dec["diagnostics"]["s2_riskoff"] is False
        assert Decimal(dec["gross_leverage"]) <= Decimal("1.85")

    rep_stale = _synthetic_isolated_reports["reports"][(strategy_id, "stale")]
    for dec in rep_stale["decisions"]:
        assert dec["diagnostics"]["s2_degraded"] is True
        assert dec["diagnostics"]["s2_riskoff"] is False


def test_regime_derisk_and_5m_aggregation_and_off_cadence_hold() -> None:
    panel = _synthetic_swarm_panel(MAJORS_3, n_hours=1650, seed=777)
    s2_data = _synthetic_r2_s2_data()
    # Validate regime_derisk exact parity between Research spack2_portfolio & Core SP2PortfolioPlugin
    units = [
        "PK_B1_SYSA1_N301",
        "PK_B1_S2503_VETO",
        "SP1_B2_R2N101_MFE",
        "SP1_B3_R2N202_ES_LIQ",
        TA2_3M_UNIT_ID,
    ]
    r_params = {
        "architecture": "regime_derisk",
        "base_architecture": "risk_budget",
        "units": units,
        "risk_budgets": {u: 0.20 for u in units},
        "gross_scale": 1.15,
        "derisk_vol_ratio": 1.25,
        "derisk_scale": 0.65,
        "derisk_short_hours": 168,
        "derisk_long_hours": 1440,
        "derisk_hysteresis": 0.15,
        "execution_profile": {"reference_capital_usdt": 5000.0, "min_notional_buffer": 1.12},
        "exogenous_data": s2_data,
    }
    c, w_res, _, meta = compute_spack2_portfolio_weights(
        "SPACK2-PORTFOLIO", panel, r_params, capital_usdt=5000.0
    )
    assert meta["architecture"] == "regime_derisk"

    manifest = CandidateManifestV2.build(
        strategy_id="SP2_DERISK_TEST_3M",
        strategy_version="1.0.0",
        plugin_module="candidate.py",
        symbols=MAJORS_3,
        warmup_bars={"1h": 1440, "5m": 12},
        required_s2_series=REQUIRED_S2_SERIES_WAVE0,
        parameters={
            "architecture": "regime_derisk",
            "base_architecture": "risk_budget",
            "units": units,
            "risk_budgets": {u: "0.2" for u in units},
            "gross_scale": "1.15",
            "vol_lookback_hours": 1440,
            "vol_min_periods": 168,
            "vol_floor": "0.0005",
            "vol_default": "0.002",
            "derisk_vol_ratio": "1.25",
            "derisk_scale": "0.65",
            "derisk_short_hours": 168,
            "derisk_long_hours": 1440,
            "derisk_hysteresis": "0.15",
            "enforce_satellite_caps": True,
        },
        execution_profile=ExecutionProfileSpecV2(min_notional_buffer=Decimal("1.12")),
        catastrophe_stop=DEFAULT_CATASTROPHE_STOP_V4,
        artifact_sha256="b" * 64,
    )
    plugin = SP2PortfolioPlugin(manifest)
    state = plugin.initial_state(0)

    s2_pts = {
        k: tuple(
            S2SeriesPointV2(
                available_ms=int(r.available_ms),
                fetched_ms=int(r.available_ms),
                updated_ms=int(r.available_ms),
                value=Decimal(repr(float(r.value))).quantize(Decimal("0.000001")),
                source=k,
            )
            for r in s2_data[k].sort_values("available_ms").itertuples(index=False)
        )
        for k in REQUIRED_S2_SERIES_WAVE0
    }
    by_t: dict[int, dict[str, HourlyFeatureBarV2]] = {}
    for r in panel.itertuples(index=False):
        t_ms = int(r.decision_ms)
        by_t.setdefault(t_ms, {})[str(r.symbol)] = HourlyFeatureBarV2(
            open_ms=t_ms - HOUR_MS,
            end_ms=t_ms,
            open=Decimal(repr(float(r.open))),
            high=Decimal(repr(float(r.high))),
            low=Decimal(repr(float(r.low))),
            close=Decimal(repr(float(r.close))),
            volume=Decimal(repr(float(r.taker_buy_volume + r.taker_sell_volume))),
            quote_volume=Decimal(repr(float(r.quote_volume))),
            taker_buy_volume=Decimal(repr(float(r.taker_buy_volume))),
            taker_sell_volume=Decimal(repr(float(r.taker_sell_volume))),
            rv_5m=Decimal(repr(float(r.rv_5m))),
            up_rv_5m=Decimal(repr(float(r.up_rv_5m))),
            dn_rv_5m=Decimal(repr(float(r.dn_rv_5m))),
            prem_mean=Decimal(repr(float(r.prem_mean))),
            tradable=True,
            source={"finality": "COMPLETE", "gk_5m": Decimal(repr(float(r.gk_5m)))},
        )

    grid = [int(t) for t in c.decision_ms]
    warm_end = grid[1499]
    s2_w = S2SnapshotV2(
        as_of_ms=warm_end,
        series={k: tuple(pt for pt in pts if pt.available_ms <= warm_end) for k, pts in s2_pts.items()},
    )
    frame_w = CrossAssetFrameV2(
        generation_id="0" * 64,
        cycle_ms=warm_end,
        bar_cutoff_ms=warm_end,
        symbols=MAJORS_3,
        evidence_lane="DEV",
        source_origin="test",
        source_publication_sha256="0" * 64,
        bars={s: {"1h": tuple(by_t[t][s] for t in grid[:1500])} for s in MAJORS_3},
        context={EXOGENOUS_S2_CONTEXT_KEY: s2_w.to_context_payload()},
    )
    dec = plugin.evaluate_portfolio_v2(frame_w, state=state, equity_usdt=Decimal("5000"))
    state = dec.next_state

    for idx in range(1500, len(grid)):
        t_ms = grid[idx]
        s2_now = S2SnapshotV2(
            as_of_ms=t_ms,
            series={k: tuple(pt for pt in pts if pt.available_ms <= t_ms)[-30:] for k, pts in s2_pts.items()},
        )
        frame = CrossAssetFrameV2(
            generation_id="0" * 64,
            cycle_ms=t_ms,
            bar_cutoff_ms=t_ms,
            symbols=MAJORS_3,
            evidence_lane="DEV",
            source_origin="test",
            source_publication_sha256="0" * 64,
            bars={s: {"1h": (by_t[t_ms][s],)} for s in MAJORS_3},
            context={EXOGENOUS_S2_CONTEXT_KEY: s2_now.to_context_payload()},
        )
        dec = plugin.evaluate_portfolio_v2(frame, state=state, equity_usdt=Decimal("5000"))
        state = dec.next_state
        for j, sym in enumerate(c.symbols):
            rw = Decimal(repr(float(w_res[idx, j]))) if w_res[idx, j] != 0.0 else Decimal("0")
            assert dec.target_weights[sym] == rw, f"regime_derisk drift at {idx} {sym}: {rw} vs {dec.target_weights[sym]}"

    # Off-cadence 5m call holds latched target weights without mutating bar_count
    off_ms = grid[-1] + 300_000
    frame_off = CrossAssetFrameV2(
        generation_id="0" * 64,
        cycle_ms=off_ms,
        bar_cutoff_ms=grid[-1],
        symbols=MAJORS_3,
        evidence_lane="DEV",
        source_origin="test",
        source_publication_sha256="0" * 64,
        bars={s: {"1h": (by_t[grid[-1]][s],)} for s in MAJORS_3},
    )
    dec_off = plugin.evaluate_portfolio_v2(frame_off, state=state, equity_usdt=Decimal("5000"))
    assert dec_off.diagnostics["off_cadence_hold"] is True
    assert dec_off.target_weights == dec.target_weights

    # 5m bar aggregation when rv_5m/gk_5m omitted on HourlyFeatureBarV2
    b5_list = tuple(
        BarV2(
            open_ms=T0 + i * 300_000,
            end_ms=T0 + (i + 1) * 300_000,
            open=Decimal("100") + Decimal(i),
            high=Decimal("102") + Decimal(i),
            low=Decimal("99") + Decimal(i),
            close=Decimal("101") + Decimal(i),
            volume=Decimal("10"),
        )
        for i in range(12)
    )
    b1 = HourlyFeatureBarV2(
        open_ms=T0,
        end_ms=T0 + HOUR_MS,
        open=Decimal("100"),
        high=Decimal("113"),
        low=Decimal("99"),
        close=Decimal("112"),
        volume=Decimal("120"),
        quote_volume=Decimal("12000"),
        taker_buy_volume=Decimal("70"),
    )
    frame_5m = CrossAssetFrameV2(
        generation_id="0" * 64,
        cycle_ms=T0 + HOUR_MS,
        bar_cutoff_ms=T0 + HOUR_MS,
        symbols=MAJORS_3,
        evidence_lane="DEV",
        source_origin="test_5m",
        source_publication_sha256="0" * 64,
        bars={s: {"1h": (b1,), "5m": b5_list} for s in MAJORS_3},
    )
    fresh_state = plugin.initial_state(0)
    dec_5m = plugin.evaluate_portfolio_v2(frame_5m, state=fresh_state, equity_usdt=Decimal("5000"))
    assert dec_5m.next_state is not None
    rv_stored = dec_5m.next_state.payload["sym"]["BTCUSDT"]["rv_5m"][0]
    gk_stored = dec_5m.next_state.payload["sym"]["BTCUSDT"]["gk_5m"][0]
    assert rv_stored is not None and float(rv_stored) > 0.0
    assert gk_stored is not None and float(gk_stored) > 0.0


# ---------------------------------------------------------------------------
# 6. Real DEV studio_ref_panel_v2 Multi-Week Parity, Restart & Catastrophe-SL Audit
# ---------------------------------------------------------------------------

_REAL_DEV_MW_START_MS = 1_704_067_200_000  # 2024-01-01T00:00:00Z
_REAL_DEV_MW_END_MS = 1_713_139_200_000    # 2024-04-15T00:00:00Z


@pytest.fixture(scope="module")
def _real_dev_multiweek_ctx(
    dev_panel_full: Any,
    dev_s2_tables: dict[str, Any],
    dev_v4_exports: dict[str, tuple[Path, Any]],
) -> dict[str, Any]:
    """Slice multi-week DEV panel, build ABI-V4 frames once, and run 6 pure-stdlib calls (<=4 workers)."""
    assert _REAL_DEV_MW_END_MS < ACTIVE_DEV_END_MS
    panel = dev_panel_full.loc[
        (dev_panel_full["decision_ms"] >= _REAL_DEV_MW_START_MS)
        & (dev_panel_full["decision_ms"] < _REAL_DEV_MW_END_MS)
    ].reset_index(drop=True)
    decision_times, base_frames = build_isolated_frames_from_panel(
        panel, dev_s2_tables, warmup_bars=1440, equity_usdt=None
    )
    capital_modes: tuple[float | None, ...] = (None, 5000.0, 500.0)
    restart_idxs = [i for i in (100, 500, 900) if 0 <= i < len(base_frames)]
    sids = ("SP2_DEFENSIVE_RB5_R1B_3M", "SP2_BALANCED_RB5_R1B_3M")
    tasks: list[tuple[str, str, Path, dict[str, Any]]] = []
    for sid in sids:
        out_dir, _ = dev_v4_exports[sid]
        for cap in capital_modes:
            mode_label = "common_signal" if cap is None else f"explicit_{cap:g}"
            tasks.append(
                (
                    sid,
                    mode_label,
                    out_dir,
                    {
                        "frames": base_frames,
                        "runs": [
                            {
                                "run_id": mode_label,
                                "equity_usdt": None if cap is None else repr(float(cap)),
                                "restart_at_indices": restart_idxs,
                                "verify_restart_equivalence": True,
                            }
                        ],
                    },
                )
            )

    def _run_one(item: tuple[str, str, Path, dict[str, Any]]) -> tuple[tuple[str, str], dict[str, Any]]:
        sid, mode_label, out_dir, payload = item
        return (sid, mode_label), isolated_portfolio(out_dir, QUANT_CORE_SRC, payload, timeout=300)

    with ThreadPoolExecutor(max_workers=4) as pool:
        reports = dict(pool.map(_run_one, tasks))
    return {
        "panel": panel,
        "decision_times": decision_times,
        "capital_modes": capital_modes,
        "reports": reports,
    }


@pytest.mark.l2_golden
@pytest.mark.slow
@pytest.mark.parametrize("strategy_id", ["SP2_DEFENSIVE_RB5_R1B_3M", "SP2_BALANCED_RB5_R1B_3M"])
def test_real_dev_panel_v2_isolated_parity_restart_and_catastrophe_sl(
    strategy_id: str,
    dev_env: tuple[Path, Path, Path],
    dev_v4_exports: dict[str, tuple[Path, Any]],
    _real_dev_multiweek_ctx: dict[str, Any],
) -> None:
    _ref_p, exog_p, _mf_p = dev_env
    _out_dir, manifest = dev_v4_exports[strategy_id]
    assert "exogenous_s2_manifest_sha256" in manifest.data_pins

    panel = _real_dev_multiweek_ctx["panel"]
    decision_times = _real_dev_multiweek_ctx["decision_times"]
    capital_modes = _real_dev_multiweek_ctx["capital_modes"]

    max_gross_cap = manifest.execution_profile.max_gross_leverage
    max_leg_cap = manifest.execution_profile.max_leg_leverage
    cat_stop = manifest.catastrophe_stop

    for cap in capital_modes:
        mode_label = "common_signal" if cap is None else f"explicit_{cap:g}"
        iso_report = _real_dev_multiweek_ctx["reports"][(strategy_id, mode_label)]
        assert iso_report["isolated"] is True
        run_rep = iso_report["runs"][mode_label]
        decisions = run_rep["decisions"]
        assert len(decisions) == len(decision_times), mode_label
        assert len(decisions) > 1000, mode_label
        assert run_rep["restart_diff_count"] == 0, mode_label
        assert len(run_rep["restart_checkpoints"]) == 3, mode_label

        r_params = get_finalist_portfolio_params(strategy_id, capital_usdt=cap)
        r_params["exogenous_root"] = str(exog_p)
        c, w_res, _, _ = compute_spack2_portfolio_weights(
            "SPACK2-PORTFOLIO", panel, r_params, capital_usdt=cap
        )
        ms_to_idx = {int(t): i for i, t in enumerate(c.decision_ms)}

        max_weight_diff = Decimal("0")
        weight_diffs: list[dict[str, Any]] = []
        max_gross_observed = Decimal("0")
        max_leg_observed = Decimal("0")
        nonzero_bars = 0
        stop_triggers: list[dict[str, Any]] = []
        fresh_stop_triggers: list[dict[str, Any]] = []
        anchored_episode_count = 0
        ep_states = {sym: AnchoredStopEpisodeState() for sym in manifest.symbols}

        for dec in decisions:
            t_ms = int(dec["decision_ms"])
            r_idx = ms_to_idx[t_ms]
            bar_weights = {sym: Decimal(dec["target_weights"][sym]) for sym in manifest.symbols}
            gross = sum((abs(w) for w in bar_weights.values()), Decimal("0"))
            bar_active = False

            for sym in manifest.symbols:
                j = c.sym_to_idx[sym]
                rw_f = float(w_res[r_idx, j])
                rw = Decimal(repr(rw_f)) if rw_f != 0.0 else Decimal("0")
                pw = bar_weights[sym]
                diff = abs(rw - pw)
                max_weight_diff = max(max_weight_diff, diff)
                if diff != Decimal("0"):
                    weight_diffs.append(
                        {"decision_ms": t_ms, "symbol": sym, "research": str(rw), "plugin": str(pw)}
                    )
                abs_pw = abs(pw)
                max_leg_observed = max(max_leg_observed, abs_pw)
                assert abs_pw <= max_leg_cap, (mode_label, t_ms, sym, pw)
                if pw != Decimal("0"):
                    bar_active = True

                close_f = float(c.close[r_idx, j])
                if pw == Decimal("0"):
                    advance_anchored_episode_stop(
                        ep_states[sym],
                        weight=Decimal("0"),
                        ref_px=Decimal("1"),
                        leverage=Decimal("1"),
                        catastrophe_stop=cat_stop,
                    )
                    continue

                stop_str = dec["catastrophe_stops"].get(sym)
                assert stop_str is not None, (mode_label, t_ms, sym)
                prop_stop_px = Decimal(stop_str)
                if not math.isfinite(close_f) or close_f <= 0.0:
                    continue
                ref_px = Decimal(repr(close_f))
                entry_px, anchored_stop_px, opened_new = advance_anchored_episode_stop(
                    ep_states[sym],
                    weight=pw,
                    ref_px=ref_px,
                    leverage=max(Decimal("1"), gross),
                    catastrophe_stop=cat_stop,
                    entry_stop_override=prop_stop_px,
                )
                if opened_new:
                    anchored_episode_count += 1
                assert entry_px is not None and anchored_stop_px is not None

                if (r_idx + 1) < len(c.decision_ms):
                    nxt_low = float(c.low[r_idx + 1, j])
                    nxt_high = float(c.high[r_idx + 1, j])
                    if pw > Decimal("0") and math.isfinite(nxt_low):
                        nl = Decimal(repr(nxt_low))
                        if nl <= anchored_stop_px:
                            stop_triggers.append({"decision_ms": t_ms, "symbol": sym, "side": "LONG"})
                        if nl <= prop_stop_px:
                            fresh_stop_triggers.append({"decision_ms": t_ms, "symbol": sym, "side": "LONG"})
                    if pw < Decimal("0") and math.isfinite(nxt_high):
                        nh = Decimal(repr(nxt_high))
                        if nh >= anchored_stop_px:
                            stop_triggers.append({"decision_ms": t_ms, "symbol": sym, "side": "SHORT"})
                        if nh >= prop_stop_px:
                            fresh_stop_triggers.append({"decision_ms": t_ms, "symbol": sym, "side": "SHORT"})

            max_gross_observed = max(max_gross_observed, gross)
            assert gross <= max_gross_cap, (mode_label, t_ms, gross)
            if bar_active:
                nonzero_bars += 1

        assert nonzero_bars > 500, mode_label
        assert len(weight_diffs) == 0, (mode_label, weight_diffs[:5])
        assert max_weight_diff == Decimal("0"), mode_label
        assert anchored_episode_count > 0, mode_label
        assert len(stop_triggers) == 0, (mode_label, stop_triggers[:5])
        assert len(fresh_stop_triggers) == 0, mode_label
        assert max_gross_observed <= Decimal("1.85"), mode_label
        assert max_leg_observed <= Decimal("0.95"), mode_label


@pytest.mark.l2_golden
@pytest.mark.slow
def test_real_dev_full_4y_catastrophe_sl_zero_triggers(
    dev_full_4y_weights: dict[tuple[str, int | None], tuple[Any, np.ndarray]],
) -> None:
    """Verify calibrated CatastropheStopSpecV2 has 0 anchored & fresh triggers across full DEV."""
    start_ms = 1_640_995_200_000  # 2022-01-01T00:00:00Z

    for strategy_id in ("SP2_DEFENSIVE_RB5_R1B_3M", "SP2_BALANCED_RB5_R1B_3M"):
        for cap_usdt in (5000, None):
            c, w_res = dev_full_4y_weights[(strategy_id, cap_usdt)]

            # Literal zero-tolerance G1_EPS check across entire 4.25-year DEV span
            assert float(np.max(np.sum(np.abs(w_res), axis=1))) <= 1.85
            assert float(np.max(np.abs(w_res))) <= 0.95

            t_len = c.close.shape[0]
            eval_mask = c.decision_ms >= start_ms
            ep_states = {sym: AnchoredStopEpisodeState() for sym in c.symbols}
            anchored_triggers = 0
            fresh_triggers = 0
            active_checks = 0
            for t in np.flatnonzero(eval_mask):
                if t + 1 >= t_len:
                    continue
                row = w_res[t]
                gross = float(np.sum(np.abs(row)))
                lev_d = Decimal(repr(gross)) if gross > 1.0 else Decimal("1")
                for j, sym in enumerate(c.symbols):
                    w = float(row[j])
                    if w == 0.0:
                        advance_anchored_episode_stop(
                            ep_states[sym],
                            weight=Decimal("0"),
                            ref_px=Decimal("1"),
                            leverage=Decimal("1"),
                            catastrophe_stop=DEFAULT_CATASTROPHE_STOP_V4,
                        )
                        continue
                    px = float(c.close[t, j])
                    if not math.isfinite(px) or px <= 0.0:
                        continue
                    side = 1 if w > 0.0 else -1
                    px_d = Decimal(repr(px))
                    fresh_stop = DEFAULT_CATASTROPHE_STOP_V4.compute_stop_price(
                        side=side,
                        reference_px=px_d,
                        atr_24h=None,
                        leverage=lev_d,
                    )
                    _, anchored_stop, _ = advance_anchored_episode_stop(
                        ep_states[sym],
                        weight=Decimal(repr(w)),
                        ref_px=px_d,
                        leverage=lev_d,
                        catastrophe_stop=DEFAULT_CATASTROPHE_STOP_V4,
                        entry_stop_override=fresh_stop,
                    )
                    assert anchored_stop is not None
                    active_checks += 1
                    nxt_low = float(c.low[t + 1, j])
                    nxt_high = float(c.high[t + 1, j])
                    if w > 0.0 and math.isfinite(nxt_low):
                        nl = Decimal(repr(nxt_low))
                        if nl <= anchored_stop:
                            anchored_triggers += 1
                        if nl <= fresh_stop:
                            fresh_triggers += 1
                    if w < 0.0 and math.isfinite(nxt_high):
                        nh = Decimal(repr(nxt_high))
                        if nh >= anchored_stop:
                            anchored_triggers += 1
                        if nh >= fresh_stop:
                            fresh_triggers += 1
            assert active_checks > 20_000
            assert anchored_triggers == 0, f"{strategy_id} cap={cap_usdt} anchored triggers={anchored_triggers}"
            assert fresh_triggers == 0, f"{strategy_id} cap={cap_usdt} fresh triggers={fresh_triggers}"


def test_adversarial_qa_surface3_regressions(tmp_path: Path) -> None:
    """Targeted regression lock for all 6 Surface 3 QA findings (#12-#17)."""
    import itertools
    import subprocess

    from quant_research.studio.export import _assert_pure_stdlib_ast

    from quant_core.plugins.sp2_portfolio_core import (
        aggregate_5m_bars_for_hour,
        enforce_row_leverage_caps,
    )

    # Bug #12a: enforce_row_leverage_caps sanitizes NaN / +Inf / -Inf to 0.0 (never +max_leg)
    assert enforce_row_leverage_caps(
        [float("nan"), 0.0, 0.0], [0.0, 0.0, 0.0], max_leg=0.95, max_gross=1.85
    ) == [0.0, 0.0, 0.0]
    assert enforce_row_leverage_caps(
        [float("inf"), float("-inf"), float("nan")], [0.0, 0.0, 0.0], max_leg=0.95, max_gross=1.85
    ) == [0.0, 0.0, 0.0]

    # Bug #12b: enforce_row_leverage_caps closes IEEE-754 float64 addition-order ULP overshoot
    tricky = [0.8753382356603933, 0.5285121484608293, 0.44614961587877766]
    capped = enforce_row_leverage_caps(tricky, [0.0, 0.0, 0.0], max_leg=0.95, max_gross=1.85)
    for perm in itertools.permutations(abs(x) for x in capped):
        acc = 0.0
        for v in perm:
            acc += v
        assert acc <= 1.85
    assert float(np.sum(np.abs(np.asarray(capped, dtype="float64")))) <= 1.85

    # Bug #13: deserialize_state rejects "NaN"/"Infinity" strings and bool bar_count
    exp_dir = tmp_path / "exp_s3"
    manifest = export_portfolio_v2("SP2_DEFENSIVE_RB5_R1B_3M", exp_dir, quant_core_path=QUANT_CORE_SRC)
    plugin = SP2PortfolioPlugin(manifest)
    st0 = plugin.initial_state(T0)
    bar_ok = HourlyFeatureBarV2(
        open_ms=T0 - HOUR_MS,
        end_ms=T0,
        open=Decimal("50000"),
        high=Decimal("50100"),
        low=Decimal("49900"),
        close=Decimal("50050"),
        volume=Decimal("100"),
        quote_volume=Decimal("5000000"),
        taker_buy_volume=Decimal("50"),
    )
    frame_ok = CrossAssetFrameV2(
        generation_id="0" * 64,
        cycle_ms=T0,
        bar_cutoff_ms=T0,
        symbols=MAJORS_3,
        evidence_lane="DEV",
        source_origin="qa",
        source_publication_sha256="0" * 64,
        bars={s: {"1h": (bar_ok,)} for s in MAJORS_3},
    )
    for bad_patch in (
        {"held_db": ["NaN", "0", "0"]},
        {"held_exec": ["Infinity", "0", "0"]},
        {"bar_count": True},
    ):
        bad_payload = dict(st0.payload) | bad_patch
        bad_state = st0.with_payload(bad_payload, updated_ms=T0)
        with pytest.raises(StrategyContractError):
            plugin.evaluate_portfolio_v2(frame_ok, state=bad_state)

    # Bug #14: isolated_portfolio rejects JSON NaN/Infinity tokens and bool equity_usdt
    iso_script = REPO_ROOT / "packages/quant_research/src/quant_research/studio/export/isolated_portfolio.py"
    for bad_in in (
        '{"frames":[{"cycle_ms":1704067200000,"bar_cutoff_ms":1704067200000,"bars":{},"extra_nan":NaN}],"restart_at_indices":[]}',
        '{"frames":[{"cycle_ms":1704067200000,"bar_cutoff_ms":1704067200000,"bars":{},"equity_usdt":true}],"restart_at_indices":[]}',
    ):
        proc = subprocess.run(
            [sys.executable, "-I", "-S", "-B", str(iso_script), str(exp_dir / "candidate_manifest.json"), str(QUANT_CORE_SRC)],
            input=bad_in,
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
        )
        assert proc.returncode != 0

    # Bug #15: export_portfolio_v2 forbids overwriting reserved data_pins
    with pytest.raises(ValueError, match="Cannot overwrite reserved data_pin"):
        export_portfolio_v2(
            "SP2_DEFENSIVE_RB5_R1B_3M",
            tmp_path / "spoof_pins",
            quant_core_path=QUANT_CORE_SRC,
            data_pins={"panel_v2_sha256": "0" * 64},
        )

    # Bug #16: _assert_pure_stdlib_ast rejects importlib.import_module, __import__, eval, exec
    for bad_code in (
        'import importlib\nimportlib.import_module("numpy")\n',
        'x = __import__("pandas")\n',
        'eval("1+1")\n',
        'exec("pass")\n',
    ):
        with pytest.raises(ValueError, match="forbidden"):
            _assert_pure_stdlib_ast(bad_code, label="evil.py")

    # Bug #17: aggregate_5m_bars_for_hour is order-invariant on unsorted 5m bars
    b1 = BarV2(open_ms=T0 - HOUR_MS, end_ms=T0 - HOUR_MS + 300_000, open=Decimal("100"), high=Decimal("102"), low=Decimal("99"), close=Decimal("101"), volume=Decimal("1"))
    b2 = BarV2(open_ms=T0 - HOUR_MS + 300_000, end_ms=T0 - HOUR_MS + 600_000, open=Decimal("101"), high=Decimal("105"), low=Decimal("100"), close=Decimal("104"), volume=Decimal("1"))
    assert aggregate_5m_bars_for_hour([b1, b2], T0 - HOUR_MS, T0, None, math.nan) == (
        aggregate_5m_bars_for_hour([b2, b1], T0 - HOUR_MS, T0, None, math.nan)
    )
