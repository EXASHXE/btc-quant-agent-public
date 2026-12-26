"""Tests for P1-A generic exporter, static `example_v1` strategy, and `quant strategy release`."""

from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _rel in ("packages/quant_core/src", "packages/quant_runtime/src", "packages/quant_research/src"):
    _p = str(_REPO_ROOT / _rel)
    if _p not in sys.path:
        sys.path.insert(0, _p)

from quant_research.studio.export import export_strategy_v2, isolated_portfolio
from quant_research.studio.export.release_gate import run_release_gate
from quant_research.studio.sdk import reference as ref_mod
from quant_research.studio.sdk.plugins.example_v1 import EXAMPLE_V1_ID

from quant_core.manifest import ManifestStore
from quant_core.manifest_loader import ManifestLoader
from quant_core.portfolio_v2 import CatastropheStopSpecV2
from quant_runtime import cli


def test_example_v1_auto_registered_in_studio_catalog() -> None:
    assert EXAMPLE_V1_ID in ref_mod.CATALOG
    reg = ref_mod.REGISTRY.get(EXAMPLE_V1_ID)
    assert callable(reg.export_v2)


def test_generic_export_example_v1_isolated_and_loader_roundtrip(tmp_path: Path) -> None:
    out_dir = tmp_path / "exported_example"
    manifest = export_strategy_v2(
        EXAMPLE_V1_ID,
        out_dir,
        params={"lookback_hours": 6, "entry_threshold_bps": "5", "leg_weight": "0.40"},
        governance_ceiling="SHADOW_ONLY",
        verify_isolated=True,
    )
    assert manifest.strategy_id == EXAMPLE_V1_ID
    assert manifest.governance_ceiling == "SHADOW_ONLY"
    assert (out_dir / "example_v1.py").is_file()
    assert (out_dir / "candidate_manifest.json").is_file()

    # Pure-stdlib isolated execution (-I -S -B).
    iso = isolated_portfolio(out_dir)
    assert iso["isolated"] is True
    assert iso["spec_sha256"] == manifest.spec_sha256

    # ManifestLoader round-trip verification.
    loaded = ManifestLoader().load(out_dir / "candidate_manifest.json", observation_mode="SHADOW_OBSERVATION")
    assert loaded.strategy_id == EXAMPLE_V1_ID
    assert loaded.verified_artifact_sha256 == manifest.artifact_sha256

    # Standalone artifact must have zero quant_research or sp2 references.
    code = (out_dir / "example_v1.py").read_text(encoding="utf-8")
    assert "quant_research" not in code
    assert "sp2_portfolio" not in code


def test_hold_strategy_rejected_by_generic_export_and_release(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="STRATEGY_ON_HOLD"):
        export_strategy_v2("SP2_ALPHA_SC4_R1B_3M", tmp_path / "bad_hold")
    with pytest.raises(ValueError, match="STRATEGY_ON_HOLD"):
        run_release_gate("SP2_ALPHA_SC4_R1B_3M", state_root=tmp_path)


def test_release_gate_and_cli_register_example_v1_as_qualified_inactive(
    tmp_path: Path, capsys
) -> None:
    state_root = tmp_path / "state"
    rc = cli.main(
        [
            "strategy",
            "release",
            EXAMPLE_V1_ID,
            "--state-root",
            str(state_root),
            "--governance-ceiling",
            "ELIGIBLE_ALLOWED",
            "--json",
        ]
    )
    out = json.loads(capsys.readouterr().out)
    assert rc == 0, out
    assert out["ok"] is True
    assert out["strategy_id"] == EXAMPLE_V1_ID
    assert out["qualification"] == "QUALIFIED"
    assert out["mode"] == "INACTIVE"
    assert out["allocation"] == "0"
    assert out["gates"] == {
        "G1": "PASS",
        "G2": "PASS",
        "G3": "PASS",
        "J3": "PASS",
        "isolated_sandbox": True,
        "restart_diff_count": 0,
        "weight_diff_count": 0,
    }

    doc = ManifestStore(state_root).load()
    entry = doc.entry_by_id(EXAMPLE_V1_ID)
    assert entry is not None
    assert entry.qualification == "QUALIFIED"
    assert entry.mode == "INACTIVE"
    assert entry.allocation == Decimal("0")
    assert entry.governance_ceiling == "ELIGIBLE_ALLOWED"

    # Verify quant strategy list returns sanitized catalog info, and `new` stays dropped.
    rc_list = cli.main(["strategy", "list", "--state-root", str(state_root), "--json"])
    listed = json.loads(capsys.readouterr().out)
    assert rc_list == 0
    assert listed["catalog"][0]["strategy_id"] == EXAMPLE_V1_ID
    assert listed["catalog"][0]["qualification"] == "QUALIFIED"
    assert listed["catalog"][0]["mode"] == "INACTIVE"

    rc_new = cli.main(["strategy", "new", "--state-root", str(state_root), "--json"])
    assert rc_new == 2
    assert json.loads(capsys.readouterr().out)["error"] == "INVALID_ARGUMENTS"
    assert isinstance(CatastropheStopSpecV2(), CatastropheStopSpecV2)


def test_rejected_release_preserves_running_package_and_catalog(tmp_path: Path) -> None:
    initial = run_release_gate(EXAMPLE_V1_ID, state_root=tmp_path, governance_ceiling="ELIGIBLE_ALLOWED")
    store = ManifestStore(tmp_path)
    store.set_allocations({EXAMPLE_V1_ID: "1"})
    manifest = store.manifests_dir / initial["manifest_path"]
    before = {p: p.read_bytes() for p in (manifest, manifest.parent / "example_v1.py", store.config_path)}
    with pytest.raises(ValueError, match="ACTIVE_STRATEGY_IMMUTABLE"):
        run_release_gate(EXAMPLE_V1_ID, state_root=tmp_path, strategy_version="1.0.1")
    assert all(p.read_bytes() == data for p, data in before.items())
    assert ManifestLoader().load_registry(store.config_path).primary.spec_sha256 == initial["spec_sha256"]


def test_preset_gate_runs_full_history_and_rejects_reference_drift(tmp_path: Path, monkeypatch) -> None:
    from quant_research.studio.export import release_gate

    sid = "SP2_DEFENSIVE_RB5_R1B_3M"
    report = run_release_gate(sid, state_root=tmp_path, governance_ceiling="ELIGIBLE_ALLOWED")
    coverage = report["coverage"]
    assert coverage["warmup_bars"] == 1440
    assert coverage["nonzero_bars"] > 0
    assert coverage["weight_comparisons"] == 3 * coverage["decisions"]
    assert report["gates"]["weight_diff_count"] == 0
    original = release_gate._preset_case

    def drift(*args):
        frames, expected = original(*args)
        expected[frames[-1]["bar_cutoff_ms"]]["BTCUSDT"] += Decimal("0.000001")
        return frames, expected

    monkeypatch.setattr(release_gate, "_preset_case", drift)
    with pytest.raises(ValueError, match="J3_PARITY_DIFF_COUNT_1"):
        run_release_gate(sid, state_root=tmp_path, strategy_version="1.0.1")
    assert ManifestStore(tmp_path).load().entry_by_id(sid).strategy_version == "1.0.0"


def test_bal_gs175_preset_passes_release_gate_with_102_buffer_and_185_cap(tmp_path: Path) -> None:
    sid = "SP2_BALANCED_GS175_R1B_3M"
    report = run_release_gate(sid, state_root=tmp_path, governance_ceiling="ELIGIBLE_ALLOWED")
    assert report["gates"]["G1"] == "PASS"
    assert report["gates"]["G2"] == "PASS"
    assert report["gates"]["G3"] == "PASS"
    assert report["gates"]["J3"] == "PASS"
    assert report["gates"]["weight_diff_count"] == 0
    assert report["coverage"]["warmup_bars"] == 1440
    assert report["coverage"]["nonzero_bars"] > 0
    loaded = ManifestLoader().load(ManifestStore(tmp_path).manifests_dir / report["manifest_path"])
    assert loaded.manifest.parameters["gross_scale"] == "1.75"
    assert loaded.manifest.execution_profile.min_notional_buffer == Decimal("1.02")
    assert loaded.manifest.execution_profile.max_gross_leverage == Decimal("1.85")
    assert loaded.manifest.execution_profile.max_leg_leverage == Decimal("0.95")
