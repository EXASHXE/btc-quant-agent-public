"""Offline tests for H4: Strategy Profile & Multi-Tier Capacity Analyzer."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest
from quant_research.studio.compute.profiler import (
    SCHEMA_VERSION,
    SUBPERIOD_ORDER,
    build_strategy_profiles,
    profile_evidence,
    render_strategy_profiles_md,
)

EXPECTED_PROFILE_FIELDS = {
    "candidate_id",
    "bucket",
    "role",
    "strategy",
    "symbols",
    "primary_metrics_10bp",
    "cost_stress",
    "subperiod_heatmap",
    "capacity_profile",
    "concentration_and_plateau",
    "b1_correlation",
}


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _synthetic_results() -> dict:
    def _row(
        cid: str,
        bucket: str,
        role: str,
        strat: str,
        cap: float,
        scen: str,
        *,
        valid: bool = True,
        net: float = 100.0,
        pnl: float = 5000.0,
        ex_top3: float = 4000.0,
        sharpe: float = 1.2,
        skip_info: dict | None = None,
        subperiods: dict | None = None,
    ) -> dict:
        return {
            "run_id": f"{cid}_{int(cap)}_{scen}",
            "candidate_id": cid,
            "bucket": bucket,
            "role": role,
            "strategy": strat,
            "symbols": ["BTCUSDT", "ETHUSDT", "SOLUSDT"],
            "capital_usdt": cap,
            "scenario": scen,
            "metrics_x": {
                "valid": valid,
                "net_pct": net,
                "net_pnl_usdt": pnl,
                "sharpe": sharpe,
                "peak_dd_pct": 12.5,
                "fixed_dd_pct": 18.0,
                "r_over_peak_dd": 8.0,
                "be_bps": 65.0,
                "peak_lev": 1.1,
                "w1d_pct": -4.0,
                "w7d_pct": -7.0,
                "max_uw_days": 90,
                "min_headroom_usdt": cap * 0.9,
                "n_fills": 200,
                "n_episodes": 100,
                "ex_top3_usdt": ex_top3,
                "skip_info": skip_info,
                "subperiods": subperiods,
            },
        }

    full_sub = {
        "2022": 20.0,
        "2023": 25.0,
        "2024": 30.0,
        "2025H1": 15.0,
        "2025H2": 5.0,
        "2026Q1": 5.0,
    }
    stage3 = [
        # PK_B1_S2503_VETO: viable down to $1,000 ($500 has 10% skip > 5%)
        _row(
            "PK_B1_S2503_VETO",
            "B1",
            "pk_sleeve",
            "S25-03",
            5000.0,
            "10bp",
            net=200.0,
            pnl=10000.0,
            ex_top3=8500.0,
            sharpe=1.5,
            skip_info={"total": 100, "skipped": 1, "btc_total": 40, "btc_skipped": 1, "nonbtc_total": 60, "nonbtc_skipped": 0},
            subperiods=full_sub,
        ),
        # Windowed sub-run must NEVER overwrite FULL row above
        {
            **_row(
                "PK_B1_S2503_VETO",
                "B1",
                "pk_win_ext3",
                "S25-03",
                5000.0,
                "10bp",
                net=42.0,
                pnl=2100.0,
                ex_top3=1000.0,
                sharpe=0.7,
            ),
            "scope": "Recent",
        },
        _row(
            "PK_B1_S2503_VETO",
            "B1",
            "pk_sleeve",
            "S25-03",
            5000.0,
            "15bp",
            net=185.0,
            sharpe=1.35,
        ),
        _row(
            "PK_B1_S2503_VETO",
            "B1",
            "pk_sleeve",
            "S25-03",
            1000.0,
            "10bp",
            net=190.0,
            sharpe=1.42,
            skip_info={"total": 100, "skipped": 4, "btc_total": 40, "btc_skipped": 4, "nonbtc_total": 60, "nonbtc_skipped": 0},
        ),
        _row(
            "PK_B1_S2503_VETO",
            "B1",
            "pk_sleeve",
            "S25-03",
            500.0,
            "10bp",
            net=160.0,
            sharpe=1.2,
            skip_info={"total": 100, "skipped": 10, "btc_total": 40, "btc_skipped": 8, "nonbtc_total": 60, "nonbtc_skipped": 2},
        ),
        # PK_B3_R2N202_ES: tests _ES -> _ETHSOL plateau matching & invalid $1,000 tier
        _row(
            "PK_B3_R2N202_ES",
            "B3",
            "pk_sleeve",
            "SWARM-R2-N2-02",
            5000.0,
            "10bp",
            net=80.0,
            pnl=4000.0,
            ex_top3=3000.0,
            sharpe=1.3,
            skip_info={"total": 50, "skipped": 0, "btc_total": 0, "btc_skipped": 0, "nonbtc_total": 50, "nonbtc_skipped": 0},
            subperiods={"2022": 10.0, "2023": float("nan"), "2024": float("inf")},
        ),
        _row(
            "PK_B3_R2N202_ES",
            "B3",
            "pk_sleeve",
            "SWARM-R2-N2-02",
            1000.0,
            "10bp",
            valid=False,
            net=70.0,
            sharpe=1.1,
            skip_info={"total": 50, "skipped": 1, "btc_total": 0, "btc_skipped": 0, "nonbtc_total": 50, "nonbtc_skipped": 1},
        ),
        # PK_B4_R1N103: tests _FULL correlation key fallback & no viable tier
        _row(
            "PK_B4_R1N103",
            "B4",
            "pk_sleeve",
            "SWARM-R1-N1-03",
            5000.0,
            "10bp",
            net=float("nan"),
            pnl=float("inf"),
            ex_top3=100.0,
            sharpe=float("-inf"),
            skip_info=None,
            subperiods=None,
        ),
    ]
    return {
        "package_id": "SYNTH-R2",
        "git_head": "deadbeef",
        "parent_sha": "cafebabe",
        "stage1_fast_1h": [],
        "stage2a_exact_5m": [],
        "stage2b_plateau_and_clean": [],
        "plateau_summary": {
            "R2N202_ETHSOL": {
                "anchor_sharpe": 1.3,
                "n_neighbors": 4,
                "mean_retention_pct": 88.5,
                "min_retention_pct": 72.1,
                "h2_min_max": [-2.0, 5.0],
                "q1_min_max": [-1.0, 3.0],
            }
        },
        "stage3_pk_exact_5m": stage3,
    }


def _synthetic_corr() -> dict:
    return {
        "b1_worst_5pct_day_threshold_pct": -2.5,
        "b1_worst_5pct_day_count": 50,
        "mean_return_on_b1_worst_5pct_days_pct": {
            "PK_B1_S2503_VETO": -4.1,
            "PK_B3_R2N202_ES": -0.2,
            "PK_B4_R1N103_FULL": -0.5,
        },
        "pairwise_daily_correlation": {
            "PK_B1_S2503_VETO": {
                "PK_B1_S2503_VETO": 1.0,
                "PK_B3_R2N202_ES": 0.25,
                "PK_B4_R1N103_FULL": 0.10,
            }
        },
        "worst_5pct_left_tail_correlation": {
            "PK_B1_S2503_VETO": {
                "PK_B1_S2503_VETO": 1.0,
                "PK_B3_R2N202_ES": 0.05,
                "PK_B4_R1N103_FULL": -0.08,
            }
        },
    }


def test_profiler_synthetic_contract_and_non_finite_sanitization(tmp_path: Path) -> None:
    res_path = tmp_path / "results.json"
    corr_path = tmp_path / "corr.json"
    ledger_path = tmp_path / "ledger.jsonl"
    res_path.write_text(json.dumps(_synthetic_results()), encoding="utf-8")
    corr_path.write_text(json.dumps(_synthetic_corr()), encoding="utf-8")
    ledger_path.write_text(
        '{"run_id": "r1", "stage": "STAGE_1_FAST_1H"}\n'
        '{"run_id": "r2", "stage": "STAGE_3_PK_EXACT_5M"}\n',
        encoding="utf-8",
    )

    out1 = tmp_path / "out1"
    out2 = tmp_path / "out2"
    profile_evidence(res_path, out1, corr=corr_path, ledger=ledger_path)
    profile_evidence(res_path, out2, corr=corr_path, ledger=ledger_path)

    j1, m1 = out1 / "strategy_profiles.json", out1 / "STRATEGY_PROFILES.md"
    j2, m2 = out2 / "strategy_profiles.json", out2 / "STRATEGY_PROFILES.md"
    assert _sha256(j1) == _sha256(j2)
    assert _sha256(m1) == _sha256(m2)

    raw_text = j1.read_text(encoding="utf-8")
    assert "NaN" not in raw_text
    assert "Infinity" not in raw_text
    doc = json.loads(raw_text, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
    assert doc["schema_version"] == SCHEMA_VERSION
    assert tuple(doc["subperiods"]) == SUBPERIOD_ORDER
    assert doc["source_metadata"]["ledger"]["row_count"] == 2
    assert len(doc["profiles"]) == 3

    by_id = {p["candidate_id"]: p for p in doc["profiles"]}
    for p in by_id.values():
        assert set(p.keys()) == EXPECTED_PROFILE_FIELDS
        assert list(p["subperiod_heatmap"].keys()) == list(SUBPERIOD_ORDER)

    b1 = by_id["PK_B1_S2503_VETO"]
    assert b1["capacity_profile"]["min_viable_capital_usdt"] == 1000.0
    assert b1["capacity_profile"]["tiers"]["500"]["skip_info"]["skip_rate_pct"] == 10.0
    assert b1["capacity_profile"]["tiers"]["500"]["skip_info"]["btc_skip_rate_pct"] == 20.0
    assert b1["capacity_profile"]["tiers"]["500"]["skip_info"]["nonbtc_skip_rate_pct"] == 3.33
    assert b1["concentration_and_plateau"]["ex_top3_usdt"] == 8500.0
    assert b1["concentration_and_plateau"]["ex_top3_ratio_pct"] == 85.0
    assert b1["cost_stress"]["15bp"]["net_pct"] == 185.0
    assert b1["cost_stress"]["2xF"] is None

    b3 = by_id["PK_B3_R2N202_ES"]
    assert b3["capacity_profile"]["min_viable_capital_usdt"] == 5000.0
    assert b3["concentration_and_plateau"]["plateau_key"] == "R2N202_ETHSOL"
    assert b3["concentration_and_plateau"]["plateau_mean_retention_pct"] == 88.5
    assert b3["subperiod_heatmap"]["2023"] is None
    assert b3["subperiod_heatmap"]["2024"] is None

    b4 = by_id["PK_B4_R1N103"]
    assert b4["primary_metrics_10bp"]["net_pct"] is None
    assert b4["primary_metrics_10bp"]["sharpe"] is None
    assert b4["capacity_profile"]["min_viable_capital_usdt"] is None
    assert b4["b1_correlation"]["corr_key"] == "PK_B4_R1N103_FULL"
    assert b4["b1_correlation"]["left_tail_corr"] == -0.08


def test_profiler_missing_fields_resilience() -> None:
    minimal = {"stage3_pk_exact_5m": [{"run_id": "only_id"}]}
    doc = build_strategy_profiles(minimal)
    assert doc["schema_version"] == SCHEMA_VERSION
    assert len(doc["profiles"]) == 1
    p = doc["profiles"][0]
    assert set(p.keys()) == EXPECTED_PROFILE_FIELDS
    assert p["candidate_id"] == "only_id"
    assert p["capacity_profile"]["min_viable_capital_usdt"] is None
    assert p["b1_correlation"]["overall_corr"] is None
    md = render_strategy_profiles_md(doc)
    assert "only_id" in md
    assert "STRATEGY_PROFILE_V1" in md


def test_profiler_read_only_r2_evidence_smoke(tmp_path: Path) -> None:
    ev_env = os.environ.get("QUANT_R2_EVIDENCE_DIR")
    if not ev_env:
        pytest.skip("QUANT_R2_EVIDENCE_DIR not set for optional read-only R2 evidence smoke")
    ev_dir = Path(ev_env)
    results = ev_dir / "swarm_r2_results.json"
    corr = ev_dir / "correlation_matrix.json"
    ledger = ev_dir / "SWARM_R2_LEDGER.jsonl"
    if not results.is_file():
        pytest.skip("R2 results file unavailable")

    out1 = tmp_path / "smoke1"
    out2 = tmp_path / "smoke2"
    profile_evidence(results, out1, corr=corr, ledger=ledger)
    profile_evidence(results, out2, corr=corr, ledger=ledger)

    assert _sha256(out1 / "strategy_profiles.json") == _sha256(out2 / "strategy_profiles.json")
    assert _sha256(out1 / "STRATEGY_PROFILES.md") == _sha256(out2 / "STRATEGY_PROFILES.md")

    raw = (out1 / "strategy_profiles.json").read_text(encoding="utf-8")
    assert "NaN" not in raw and "Infinity" not in raw
    doc = json.loads(raw)
    assert doc["schema_version"] == SCHEMA_VERSION
    assert len(doc["profiles"]) >= 15
    assert doc["source_metadata"]["ledger"]["row_count"] > 0


def test_harden_r1_h1_exact_skip_boundary_and_absent_5k_anchor() -> None:
    payload = {
        "stage3_pk_exact_5m": [
            # 105 / 2099 = 5.00238% (rounds to 5.00% display, MUST NOT pass 5% viability gate)
            {
                "run_id": "c_boundary_5000",
                "candidate_id": "C_BOUNDARY",
                "bucket": "B1",
                "role": "pk_sleeve",
                "strategy": "S25-03",
                "capital_usdt": 5000.0,
                "scenario": "10bp",
                "metrics_x": {
                    "valid": True,
                    "net_pct": 100.0,
                    "sharpe": 1.5,
                    "skip_info": {"total": 2099, "skipped": 105},
                },
            },
            # 105 / 2100 = 5.00000% exact -> MUST pass 5% viability gate
            {
                "run_id": "c_boundary_1000",
                "candidate_id": "C_BOUNDARY",
                "bucket": "B1",
                "role": "pk_sleeve",
                "strategy": "S25-03",
                "capital_usdt": 1000.0,
                "scenario": "10bp",
                "metrics_x": {
                    "valid": True,
                    "net_pct": 95.0,
                    "sharpe": 1.4,
                    "skip_info": {"total": 2100, "skipped": 105},
                },
            },
            # $500-only candidate with NO $5,000/10bp baseline -> deltas MUST be None, NOT 0.0
            {
                "run_id": "c_500_only",
                "candidate_id": "C_500_ONLY",
                "bucket": "B2",
                "role": "pk_sleeve",
                "strategy": "SPACK1-B2-R2N101-MFE",
                "capital_usdt": 500.0,
                "scenario": "10bp",
                "metrics_x": {
                    "valid": True,
                    "net_pct": 80.0,
                    "sharpe": 1.2,
                    "skip_info": {"total": 100, "skipped": 1},
                },
            },
        ]
    }
    doc = build_strategy_profiles(payload)
    by_id = {p["candidate_id"]: p for p in doc["profiles"]}

    cb = by_id["C_BOUNDARY"]
    assert cb["capacity_profile"]["tiers"]["5000"]["skip_info"]["skip_rate_pct"] == 5.0
    # 5000 tier fails exact 5% test (105/2099 > 0.05), 1000 tier passes (105/2100 == 0.05)
    assert cb["capacity_profile"]["min_viable_capital_usdt"] == 1000.0

    c500 = by_id["C_500_ONLY"]
    assert c500["capacity_profile"]["tiers"]["500"]["net_delta_vs_5000_pct"] is None
    assert c500["capacity_profile"]["tiers"]["500"]["sharpe_delta_vs_5000"] is None
    assert c500["capacity_profile"]["min_viable_capital_usdt"] == 500.0

