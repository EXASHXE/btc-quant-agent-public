"""Offline R2 admission, provenance and frozen R1 regression tests."""

import hashlib
import json
import os
import subprocess
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from quant_research.step4.universe import DEV_24_SYMBOLS
from quant_research.studio.compute import store
from quant_research.studio.compute.r7_ledger import append_r7_record, validate_r7_record
from quant_research.studio.data import MAJORS_3, exogenous
from quant_research.studio.data.exogenous import HOUR_MS
from quant_research.studio.data.market import PANEL_KEY, reference_panel
from quant_research.studio.engine.evaluate import evaluate
from quant_research.studio.sdk import swarm_r1 as sw

from .test_exogenous_s2 import _make_exog_fixture
from .test_swarm_r1 import T0, _synthetic_swarm_panel

PORT = "SWARM_R1_PORT_CUSTOM"
WRAPPER = "SWARM_R1_SYS_A1_N3_01"
VETO = {"n1_05_mode": "VETO"}


def _component(name, weight=1.0):
    return {
        "strategy": name,
        "params": VETO if name in ("S25-03", "S25-04") else {},
        "weight": weight,
    }


@pytest.mark.parametrize("name", sw.SWARM_R1_CATALOG)
def test_catalog_fail_closed_and_canonical(name):
    with pytest.raises(ValueError, match="veto_only"):
        sw.compute_swarm_r1_weights(name, pd.DataFrame(), {"veto_only": True})
    raw = {"components": [_component("S25-03")]} if name == PORT else {}
    opts = sw.normalize_swarm_r1_params(name, raw)
    assert opts and sw.normalize_swarm_r1_params(name, json.loads(json.dumps(opts))) == opts


@pytest.mark.parametrize(
    "comp",
    [
        {"strategy": "S25-03", "veto_only": True},
        {"strategy": "S25-03", "params": {"veto_only": True}},
        {"strategy": "ABC_B1_168H", "params": {"hold_hours": 12}},
        {"strategy": "ABC_S1_BASE_48H", "params": None},
        {"strategy": "unknown"},
        {"strategy": "S25-03", "weight": True},
        {"strategy": "S25-03", "weight": float("nan")},
    ],
)
def test_recursive_portfolio_rejection(comp):
    nested = {"strategy": PORT, "params": {"components": [comp]}}
    with pytest.raises(ValueError):
        sw.normalize_swarm_r1_params(PORT, {"components": [nested]})


@pytest.mark.parametrize(
    "params",
    [
        [],
        {"macro_lookback_days": True},
        {"macro_lookback_days": 0},
        {"use_etf": "false"},
        {"riskoff_long_scale": float("inf")},
        {"short_exit_ratio": "0.65"},
        {"n1_05_mode": "vetoo"},
    ],
)
def test_wrong_parameter_types_and_modes(params):
    with pytest.raises(ValueError):
        sw.normalize_swarm_r1_params("S25-03", params)


def test_canonical_defaults_and_matched_neutral(tmp_path):
    raw = {"exogenous_root": tmp_path, "exogenous_data": {"qqq": pd.DataFrame()}}
    params = {"components": [{"strategy": "S25-03", "params": raw}]}
    opts = sw.normalize_swarm_r1_params(PORT, params, for_ledger=True)
    assert opts["components"] == [
        {
            "strategy": "S25-03",
            "weight": 1.0,
            "params": {
                "n1_05_mode": "FULL",
                "prem_floor_bps": -5.0,
                "short_exit_ratio": 0.65,
                "macro_lookback_days": 21,
                "riskoff_long_scale": 0.25,
                "use_etf": True,
                "qqq_only": False,
                "constant_long_scale": None,
                "exogenous_root": str(tmp_path),
            },
        }
    ]
    assert "exogenous_data" in raw and json.loads(json.dumps(opts)) == opts
    assert sw.normalize_swarm_r1_params("S25-04")["n1_05_mode"] == "VETO"
    panel = _synthetic_swarm_panel()
    a = sw.compute_swarm_r1_weights(WRAPPER, panel, {"neutral": True})[1]
    b = sw.compute_swarm_r1_weights(WRAPPER, panel, {"constant_long_scale": 1.0})[1]
    assert np.any(a) and np.array_equal(a, b)
    assert sw.normalize_swarm_r1_params(WRAPPER, {"neutral": True}) == sw.normalize_swarm_r1_params(
        WRAPPER, {"constant_long_scale": 1.0}
    )
    with pytest.raises(ValueError, match="conflicts"):
        sw.normalize_swarm_r1_params(WRAPPER, {"neutral": True, "constant_long_scale": 0.5})


def test_dirty_provenance_and_checkpoint_identity(tmp_path, monkeypatch):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    path = tmp_path / "tracked"
    path.write_text("base")
    git("add", "tracked")
    git("-c", "user.email=offline@example.org", "-c", "user.name=Offline", "commit", "-qm", "base")
    monkeypatch.setattr(store, "__file__", str(tmp_path / "a/b/store.py"))
    (tmp_path / "a/b").mkdir(parents=True)
    clean = store.provenance()
    assert clean["dirty_patch_sha256"] is None
    legacy = dict(clean)
    del legacy["dirty_patch_sha256"]
    assert store.identity({}, clean) == store.identity({}, legacy)
    path.write_text("modified")
    dirty = store.provenance()
    assert len(dirty["dirty_patch_sha256"]) == 64
    assert store.identity({}, clean)["execution_id"] != store.identity({}, dirty)["execution_id"]
    git("add", "tracked")
    assert store.provenance() == dirty
    git("restore", "--source=HEAD", "--staged", "--worktree", "tracked")
    extra = tmp_path / "extra"
    extra.write_text("x")
    untracked = store.provenance()
    extra.write_text("y")
    assert store.provenance() != untracked != clean


@pytest.mark.parametrize("version", [store.PREVIOUS_VERSION, store.VERSION])
def test_legacy_clean_receipt_verifies(version, tmp_path):
    spec = {"stage": "L1_vector"}
    legacy = {"data": ["sealed"], "code": "a" * 40, "engine": version}
    ids = store.identity(spec, legacy)
    result = {"ic": 0.0, "observations": 1, "conditional_payoff": 0.0}
    doc = {"schema": version, "ids": ids, "spec": spec, "result": result, "artifacts": {}}
    store.atomic(tmp_path / "result.json", doc)
    store.atomic(tmp_path / "receipt.json", store.sha256_json(doc))
    current_ids = store.identity(spec, dict(legacy, dirty_patch_sha256=None))
    assert store.verify(tmp_path, spec, current_ids) == doc


def test_r7_append_contract(tmp_path):
    path = tmp_path / "r7.jsonl"
    raw = {
        "strategy": "S25-03",
        "scope": "FULL",
        "git_head": "a" * 40,
        "dirty_patch_sha256": None,
        "plan_sha256": "b" * 64,
        "stage": "L3_fast",
    }
    for extra in [{}, {"params": None}, {"params": []}, {"params": {"veto_only": True}}]:
        with pytest.raises(ValueError):
            append_r7_record(path, raw | extra)
    assert not path.exists()
    row = append_r7_record(path, dict(raw, params=VETO))
    assert row["params"] == row["normalized_params"]
    assert row["params"]["n1_05_mode"] == "VETO"
    key = row["normalized_config_key"]
    assert (
        key == validate_r7_record(dict(raw, params={"n1_05_mode": "veto"}))["normalized_config_key"]
    )
    assert key != validate_r7_record(dict(raw, params={}))["normalized_config_key"]
    for field in ("git_head", "plan_sha256", "dirty_patch_sha256"):
        with pytest.raises(ValueError, match=field):
            append_r7_record(path, {k: v for k, v in row.items() if k != field})
        with pytest.raises(ValueError, match=field):
            append_r7_record(path, row | {field: "x" * 64})
    with pytest.raises(ValueError, match="normalized_config_key"):
        append_r7_record(path, dict(row, scope="Early"))
    screen = append_r7_record(path, dict(row, stage="screen", plan_sha256=None))
    assert [json.loads(line) for line in path.read_text().splitlines()] == [row, screen]


@pytest.mark.parametrize("second", [0, 1, 4, 26])
def test_invalid_event_clock_rejected_by_both_loaders(tmp_path, second):
    root = _make_exog_fixture(tmp_path)
    path = root / "vix.parquet"
    df = pd.read_parquet(path)
    # Same timestamp, same UTC day, same ET day across UTC midnight, or after publication.
    df.loc[1, "event_ms"] = df.loc[0, "event_ms"] + second * HOUR_MS
    df.to_parquet(path, index=False)
    manifest = root / "manifest.json"
    doc = json.loads(manifest.read_text())
    doc["series"]["vix"]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match="event"):
        exogenous.load_exogenous_bundle(np.array([T0]), exogenous_root=root)
    with pytest.raises(ValueError, match="event"):
        sw._load_s2_raw_table("vix", exogenous_data={"vix": df})


@pytest.mark.parametrize(
    "func,lag",
    [
        (sw.compute_distinct_daily_sma, 3),
        (sw.compute_distinct_daily_return, 2),
        (sw.compute_distinct_daily_sum, 3),
    ],
)
def test_gap_invalidates_only_crossing_windows(func, lag):
    avail = T0 + np.array([0, 24, 144, 1144, 1168, 1192]) * HOUR_MS
    vals = np.arange(1.0, 7.0)
    expected = func(vals, lag)
    expected[3:5] = np.nan
    actual = func(vals, lag, available_ms=avail, max_gap_hours=120)
    np.testing.assert_array_equal(actual, expected)
    assert np.isnan(func(vals, lag, available_ms=avail, max_gap_hours=72)[2])


def test_macro_gate_does_not_use_stale_endpoint():
    avail = T0 + np.array([0, 24, 1024]) * HOUR_MS
    hiatus = pd.DataFrame({"event_ms": avail, "available_ms": avail, "value": [3.0, 2.0, 1.0]})
    fresh = hiatus.copy()
    fresh["event_ms"] = fresh["available_ms"] = avail[-1] - np.array([48, 24, 0]) * HOUR_MS
    assert not sw.compute_s2_qqq_riskoff(
        avail[-1:], qqq_sma_days=3, exogenous_data={"qqq": hiatus}
    )[0]
    assert not sw.compute_n3_01_macro_riskoff(
        avail[-1:],
        macro_lookback_days=2,
        use_etf=False,
        exogenous_data={"qqq": fresh, "stablecoin_supply": hiatus},
    )[0]


@pytest.mark.parametrize("component", ["ABC_B1_168H", "SWARM-R1-A1-02"])
def test_execution_universe_rejects_untradeable_targets(component, tmp_path):
    panel = _synthetic_swarm_panel(DEV_24_SYMBOLS)
    spec = {
        "strategy": PORT,
        "stage": "L3_fast",
        "symbols": MAJORS_3,
        "window": [T0, T0 + 1900 * HOUR_MS],
        "params": {"components": [_component(component)]},
    }
    with pytest.raises(ValueError, match="outside execution universe"):
        evaluate(spec, (panel, None), tmp_path)
    sw.build_swarm_r1_policy(PORT, panel, {"components": [_component("S25-04")]}, symbols=MAJORS_3)


@pytest.mark.skipif(not os.getenv("QUANT_EXOGENOUS_ROOT"), reason="requires sealed S2 v1")
def test_sealed_daily_and_hourly_parity():
    grid = np.arange(exogenous.WARMUP_START_MS, exogenous.ACTIVE_DEV_END_MS, HOUR_MS)
    exogenous.load_exogenous_bundle(grid)
    mask = sw.compute_n3_01_macro_riskoff(grid)
    # SHA-256 of the full hourly mask at 3193db9, including warmup.
    assert (
        hashlib.sha256(mask.tobytes()).hexdigest()
        == "9812b8a7150763bcba145608d920e1a7b7d9e29e7263dd31121e3c650be225f6"
    )
    for name, func, n, hours in [
        ("qqq", sw.compute_distinct_daily_sma, 20, 120),
        ("stablecoin_supply", sw.compute_distinct_daily_return, 21, 72),
        ("btc_etf_net_flow_musd", sw.compute_distinct_daily_sum, 5, 120),
        ("coin", sw.compute_distinct_daily_return, 5, 120),
        ("mstr", sw.compute_distinct_daily_return, 5, 120),
    ]:
        df = sw._load_s2_raw_table(name)
        vals = df.value.to_numpy()
        actual = func(vals, n, available_ms=df.available_ms.to_numpy(), max_gap_hours=hours)
        np.testing.assert_array_equal(actual, func(vals, n))


@pytest.mark.skipif(
    not (os.getenv("REF") and os.getenv("QUANT_EXOGENOUS_ROOT")),
    reason="requires frozen DEV panel and S2",
)
def test_frozen_finalist_matrix_parity():
    # Full float64 targets, including warmup, from 3193db9 on the sealed v1 24-symbol panel.
    ref_root = Path(os.environ["REF"])
    if not (ref_root / f"shared_panel_meta_{PANEL_KEY}.json").exists():
        pytest.skip("3193db9 v1 finalist SHA-256 parity requires studio_ref_panel_v1")
    panel = reference_panel(
        ref_root,
        DEV_24_SYMBOLS,
        (1640995200000, exogenous.ACTIVE_DEV_END_MS),
        True,
        extended=True,
        swarm=True,
    )
    bar = [_component("S25-03", 0.70), _component("S25-07", 0.30)]
    five = [
        _component("S25-03", 0.25),
        _component("S25-04", 0.20),
        _component("ABC_B1_168H", 0.25),
        _component("S25-07", 0.15),
        _component("SWARM-R1-N1-03", 0.15),
    ]
    for name, params, digest in [
        ("S25-03", VETO, "8ce1a850640c2862ad326776abe3d28426545a9a3b87c3a6ce8ebacf7e8257ba"),
        (
            PORT,
            {"components": bar},
            "f8deca5fd475d7773fae1c7de8f0ab1dfbc6ffc9f0ba01875b2f24cb790141b7",
        ),
        (
            PORT,
            {"components": five},
            "2b9c5f6db985f66737e8c5bb6df33440b1390c6d415c6270855e77416049afaf",
        ),
    ]:
        _, w, _, _ = sw.compute_swarm_r1_weights(name, panel, params)
        assert w.shape == (37967, 24)
        assert hashlib.sha256(w.tobytes()).hexdigest() == digest
