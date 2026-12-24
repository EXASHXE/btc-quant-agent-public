"""Offline unit tests for M0 VENUE_RULES_V1 reader, replay integration, and SPACK2-PORTFOLIO."""

from __future__ import annotations

import hashlib
import json
import os
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from quant_research.step4.lanes.common import FIVE_MIN_MS, HOUR_MS, TargetOrderIntent
from quant_research.studio.compute.r7_ledger import append_r7_record, validate_r7_record
from quant_research.studio.data import MAJORS_3
from quant_research.studio.data.exogenous import ACTIVE_DEV_END_MS
from quant_research.studio.data.market import reference_panel
from quant_research.studio.engine import replay as replay_mod
from quant_research.studio.engine.evaluate import market_key
from quant_research.studio.sdk import reference as ref_mod
from quant_research.studio.sdk.market_rules import (
    VENUE_RULES_V1_PRECISION_STATUS,
    VENUE_RULES_V1_SCHEMA_VERSION,
    load_venue_rules_v1_schedule,
)
from quant_research.studio.sdk.plugins.spack2_portfolio import (
    FROZEN_UNIT_SPECS,
    SATELLITE_CAPS,
    SPACK2_PORTFOLIO_CATALOG,
    build_spack2_portfolio_policy,
    compute_spack2_portfolio_weights,
    normalize_spack2_portfolio_params,
)

from .test_swarm_r1 import T0, _synthetic_swarm_panel
from .test_swarm_r2 import _synthetic_r2_s2_data

SNAP_MS = 1_760_000_000_000  # 2025-10-09T08:53:20Z (strictly < DEV_CUTOFF_MS)


def _canonical_sha256(payload: dict[str, Any]) -> str:
    raw = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _build_sealed_venue_rules_v1_dict(
    symbols: tuple[str, ...] = MAJORS_3,
) -> dict[str, Any]:
    specs = {
        "BTCUSDT": ("0.1", "0.001", "0.001", "1000", "100"),
        "ETHUSDT": ("0.01", "0.001", "0.001", "10000", "20"),
        "SOLUSDT": ("0.01", "0.01", "0.01", "100000", "5"),
    }
    filters: dict[str, Any] = {}
    margin_brackets: dict[str, Any] = {}
    for sym in sorted(symbols):
        tick, step, minq, maxq, minn = specs[sym]
        filters[sym] = {
            "symbol": sym,
            "effective_from_ms": 1_638_316_800_000,
            "effective_to_ms": None,
            "tick_size": tick,
            "lot_step": step,
            "min_qty": minq,
            "max_qty": maxq,
            "min_notional": minn,
            "maker_fee_bps": "2",
            "taker_fee_bps": "5",
            "funding_interval_hours": 8,
            "term_basis": "VERIFIED_EXCHANGE_SPEC",
            "filter_version": "binance_usdm_2025_10_snapshot",
            "source_note": "offline sealed VENUE_RULES_V1 test fixture",
            "lot_size_grid": {"min_qty": minq, "max_qty": maxq, "step_size": step},
            "market_lot_size_grid": {"min_qty": minq, "max_qty": maxq, "step_size": step},
        }
        margin_brackets[sym] = {
            "symbol": sym,
            "snapshot_ms": SNAP_MS,
            "term_basis": "VERIFIED_EXCHANGE_SPEC",
            "source_note": "offline /fapi/v1/leverageBracket fixture",
            "tiers": [
                {
                    "bracket": 1,
                    "initial_leverage": "20",
                    "notional_floor": "0",
                    "notional_cap": "50000",
                    "maint_margin_ratio": "0.005",
                    "cum_maint_amount": "0",
                },
                {
                    "bracket": 2,
                    "initial_leverage": "10",
                    "notional_floor": "50000",
                    "notional_cap": "250000",
                    "maint_margin_ratio": "0.01",
                    "cum_maint_amount": "250",
                },
            ],
        }
    unsigned = {
        "schema_version": VENUE_RULES_V1_SCHEMA_VERSION,
        "snapshot_ms": SNAP_MS,
        "source_origin": "offline_fixture_binance_usdm_2025_10",
        "term_basis": "VERIFIED_EXCHANGE_SPEC",
        "filters": filters,
        "margin_brackets": margin_brackets,
    }
    return {**unsigned, "snapshot_sha256": _canonical_sha256(unsigned)}


def _write_sealed_fixture(tmp_path: Path, payload: dict[str, Any] | None = None) -> Path:
    doc = payload if payload is not None else _build_sealed_venue_rules_v1_dict()
    path = tmp_path / "venue_rules_v1.json"
    path.write_text(
        json.dumps(doc, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    return path


def _synthetic_5m_inputs(symbols: tuple[str, ...], start_ms: int, n_hours: int = 8) -> dict[str, Any]:
    n_bars = n_hours * 12
    open_ms = np.arange(start_ms, start_ms + n_bars * FIVE_MIN_MS, FIVE_MIN_MS, dtype="int64")
    close_ms = open_ms + FIVE_MIN_MS
    base_px = {"BTCUSDT": 60_000.0, "ETHUSDT": 3_000.0, "SOLUSDT": 150.0}
    perp_map: dict[str, pd.DataFrame] = {}
    mark_map: dict[str, pd.DataFrame] = {}
    funding_map: dict[str, Any] = {}

    from quant_research.step4.lanes.common import FundingCoverageSpec, build_funding_ledger_v2

    for sym in symbols:
        p0 = base_px[sym]
        px = p0 * (1.0 + 0.0005 * np.sin(np.linspace(0.0, 4.0, n_bars)))
        perp_map[sym] = pd.DataFrame(
            {
                "symbol": sym,
                "open_ms": open_ms,
                "close_ms": close_ms,
                "available_ms": close_ms,
                "open": px,
                "high": px * 1.001,
                "low": px * 0.999,
                "close": px,
                "volume": np.full(n_bars, 50_000.0),
                "quote_volume": np.full(n_bars, 50_000.0) * px,
            }
        )
        mark_map[sym] = pd.DataFrame(
            {
                "symbol": sym,
                "open_ms": open_ms,
                "close_ms": close_ms,
                "available_ms": close_ms,
                "open": px,
                "high": px * 1.001,
                "low": px * 0.999,
                "close": px,
            }
        )
        fund_df = pd.DataFrame(
            {
                "funding_time_ms": [start_ms, start_ms + n_hours * HOUR_MS],
                "funding_rate": [0.0001, 0.0001],
                "interval_hours": [8, 8],
            }
        )
        cov = FundingCoverageSpec(
            sym, start_ms, start_ms + n_hours * HOUR_MS, "EVIDENCED_COMPLETE", source_hash="a" * 64
        )
        funding_map[sym] = build_funding_ledger_v2(
            fund_df, mark_map[sym], symbol=sym, coverage_spec=cov
        )
    return {
        "raw_5m_perp_by_symbol": perp_map,
        "raw_5m_mark_by_symbol": mark_map,
        "funding_by_symbol": funding_map,
        "data_digest": "f" * 64,
    }


# ---------------------------------------------------------------------------
# M0: VENUE_RULES_V1 Reader & Replay Integration Tests
# ---------------------------------------------------------------------------


def test_venue_rules_v1_valid_load_and_provenance(tmp_path):
    snap_path = _write_sealed_fixture(tmp_path)
    rule_sched, margin_scheds = load_venue_rules_v1_schedule(snap_path, MAJORS_3)

    for sym in MAJORS_3:
        rule = rule_sched.rule_at(sym, T0, asof_ms=T0)
        assert rule is not None
        assert rule.precision_status == VENUE_RULES_V1_PRECISION_STATUS
        assert rule.precision_status != "EXACT_HISTORICAL"
        assert sym in margin_scheds
        assert margin_scheds[sym].provenance_status == "UNVERIFIED"
        assert len(margin_scheds[sym].tiers) == 2

    btc_rule = rule_sched.rule_at("BTCUSDT", T0, asof_ms=T0)
    assert btc_rule is not None
    assert btc_rule.min_notional == Decimal("100")
    assert btc_rule.step_size == Decimal("0.001")
    assert btc_rule.tick_size == Decimal("0.1")
    assert margin_scheds["BTCUSDT"].tiers[0].init_margin_rate == pytest.approx(0.05)
    assert margin_scheds["BTCUSDT"].tiers[0].maint_margin_rate == pytest.approx(0.005)


def test_venue_rules_v1_rejects_tampered_sha256(tmp_path):
    doc = _build_sealed_venue_rules_v1_dict()
    doc["filters"]["BTCUSDT"]["min_notional"] = "50"  # tampered after sealing
    bad_path = _write_sealed_fixture(tmp_path, doc)
    with pytest.raises(ValueError, match="snapshot_sha256 mismatch"):
        load_venue_rules_v1_schedule(bad_path, MAJORS_3)


def test_venue_rules_v1_rejects_binary_json_float(tmp_path):
    doc = _build_sealed_venue_rules_v1_dict()
    # Inject a raw binary JSON float literal and recompute text directly
    raw_text = json.dumps(doc, sort_keys=True, separators=(",", ":")).replace(
        '"0.005"', "0.005", 1
    )
    bad_path = tmp_path / "venue_rules_float.json"
    bad_path.write_text(raw_text, encoding="utf-8")
    with pytest.raises(ValueError, match="Binary JSON float literal forbidden"):
        load_venue_rules_v1_schedule(bad_path, MAJORS_3)


def test_venue_rules_v1_rejects_missing_symbol_and_noncontiguous_brackets(tmp_path):
    doc = _build_sealed_venue_rules_v1_dict(("BTCUSDT", "ETHUSDT"))
    path = _write_sealed_fixture(tmp_path, doc)
    with pytest.raises(ValueError, match="missing symbols"):
        load_venue_rules_v1_schedule(path, MAJORS_3)

    gap_doc = _build_sealed_venue_rules_v1_dict(MAJORS_3)
    gap_doc["margin_brackets"]["BTCUSDT"]["tiers"][1]["notional_floor"] = "60000"
    unsigned = {k: v for k, v in gap_doc.items() if k != "snapshot_sha256"}
    gap_doc["snapshot_sha256"] = _canonical_sha256(unsigned)
    gap_path = _write_sealed_fixture(tmp_path, gap_doc)
    with pytest.raises(ValueError, match="non-contiguous tiers"):
        load_venue_rules_v1_schedule(gap_path, MAJORS_3)


def test_replay_prepare_and_replay_with_venue_rules_v1(tmp_path, monkeypatch):
    snap_path = _write_sealed_fixture(tmp_path)
    start_ms = T0
    end_ms = T0 + 8 * HOUR_MS
    raw_inputs = _synthetic_5m_inputs(MAJORS_3, start_ms, n_hours=8)

    monkeypatch.setattr(replay_mod, "inputs", lambda syms, win, cache=None: dict(raw_inputs))

    # Default venue_rules_path=None keeps APPROXIMATE_SCENARIO backward compatibility
    prep_default = replay_mod.prepare(MAJORS_3, (start_ms, end_ms))
    assert prep_default["rule_schedule"].rule_at("BTCUSDT", start_ms).precision_status == (
        "APPROXIMATE_SCENARIO"
    )

    # Explicit venue_rules_path loads sealed VENUE_RULES_V1 snapshot transparently
    prep_v1 = replay_mod.prepare(MAJORS_3, (start_ms, end_ms), venue_rules_path=snap_path)
    assert prep_v1["rule_schedule"].rule_at("BTCUSDT", start_ms).precision_status == (
        VENUE_RULES_V1_PRECISION_STATUS
    )

    def _decide(view, state, model_ref):
        _ = model_ref
        t = int(view.decision_ms)
        if t == start_ms + HOUR_MS:
            return [
                TargetOrderIntent(
                    intent_id=f"open:{state.account_id}:{t}",
                    group_id=f"g:{t}",
                    symbol="ETHUSDT",
                    target_units=0.1,
                    decision_ms=t,
                    release_ms=t,
                    reason="test_open",
                    role="alpha",
                    sleeve="test",
                    reference_price=view.reference_prices["ETHUSDT"],
                    initial_risk_usdt=10.0,
                )
            ]
        if t == start_ms + 3 * HOUR_MS and "ETHUSDT" in state.positions:
            return [
                TargetOrderIntent(
                    intent_id=f"close:{state.account_id}:{t}",
                    group_id=f"g:{t}",
                    symbol="ETHUSDT",
                    target_units=0.0,
                    decision_ms=t,
                    release_ms=t,
                    reason="test_close",
                    role="alpha",
                    sleeve="test",
                    cohort_id=state.positions["ETHUSDT"].cohort_id,
                    reduction_fraction=1.0,
                    reference_price=view.reference_prices["ETHUSDT"],
                )
            ]
        return []

    policy = {
        "decide": _decide,
        "safety_decide": ref_mod.make_terminal_safety_decide(terminal_buffer_ms=HOUR_MS),
        "decision_timestamps_ms": [start_ms + HOUR_MS, start_ms + 3 * HOUR_MS, end_ms - HOUR_MS],
    }
    results, bridge, _stats = replay_mod.replay(
        prep_v1, policy, "test_vr_v1", 5000.0, arms="EGOX", cost=10.0
    )
    assert bridge is not None
    res_x = results["X"]
    assert res_x.replay_valid is True
    assert res_x.verdict == "SAFETY_UNVERIFIED"
    assert res_x.certification_valid is False
    assert res_x.execution_verification_status == VENUE_RULES_V1_PRECISION_STATUS
    assert res_x.summary["precision_status"] == VENUE_RULES_V1_PRECISION_STATUS
    assert results["E"].execution_verification_status == "ECONOMIC_CONTINUOUS"


# ---------------------------------------------------------------------------
# Stage 1/2: SPACK2-PORTFOLIO Unit, Cap, Causality, Netting & R7 Tests
# ---------------------------------------------------------------------------


def test_spack2_portfolio_auto_discovered_and_caps_enforced():
    for name in SPACK2_PORTFOLIO_CATALOG:
        assert ref_mod.REGISTRY.contains(name)
        assert name in ref_mod.CATALOG
        mk = market_key({"strategy": name, "window": [T0, T0 + 100 * HOUR_MS], "stage": "L3_fast"})
        assert mk[3] is True
        assert mk[7] is True
        assert mk[8] is True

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

    # Exceeding Astra QA satellite cap fails closed
    with pytest.raises(ValueError, match="satellite cap violated"):
        normalize_spack2_portfolio_params(
            "SPACK2-PORTFOLIO",
            {
                "architecture": "barbell",
                "units": ["PK_B1_SYSA1_N301", "SP1_B3_R2N202_ES_LIQ"],
                "allocations": {"PK_B1_SYSA1_N301": 0.70, "SP1_B3_R2N202_ES_LIQ": 0.30},
            },
        )

    # Inactive derisk param fails closed on non-derisk architecture
    with pytest.raises(ValueError, match="inactive"):
        normalize_spack2_portfolio_params(
            "SPACK2-PORTFOLIO",
            {
                "architecture": "static_ew",
                "units": list(FROZEN_UNIT_SPECS.keys()),
                "derisk_scale": 0.50,
            },
        )


@pytest.mark.parametrize("arch", ["static_ew", "risk_budget", "barbell", "regime_derisk"])
def test_spack2_portfolio_causality_poison_and_r7(arch, tmp_path):
    panel_full = _synthetic_swarm_panel(MAJORS_3, n_hours=1500, seed=711)
    panel_poison = _synthetic_swarm_panel(
        MAJORS_3, n_hours=1500, seed=711, include_poison_future=True
    )
    cut_ms = T0 + 1000 * HOUR_MS
    panel_pref = panel_full.loc[panel_full["decision_ms"] < cut_ms].copy()
    s2 = _synthetic_r2_s2_data()

    units = [
        "PK_B1_SYSA1_N301",
        "PK_B1_S2503_VETO",
        "SP1_B2_R2N101_MFE",
        "SP1_B3_R2N202_ES_LIQ",
        "SP1_B3_R2N201_ES_REG",
    ]
    if arch == "static_ew":
        params = {"architecture": "static_ew", "units": units, "gross_scale": 1.0}
    elif arch == "risk_budget":
        params = {
            "architecture": "risk_budget",
            "units": units,
            "gross_scale": 1.25,
            "risk_budgets": {
                "PK_B1_SYSA1_N301": 0.35,
                "PK_B1_S2503_VETO": 0.20,
                "SP1_B2_R2N101_MFE": 0.15,
                "SP1_B3_R2N202_ES_LIQ": 0.15,
                "SP1_B3_R2N201_ES_REG": 0.15,
            },
        }
    elif arch == "barbell":
        params = {
            "architecture": "barbell",
            "units": units,
            "allocations": {
                "PK_B1_SYSA1_N301": 0.45,
                "PK_B1_S2503_VETO": 0.25,
                "SP1_B2_R2N101_MFE": 0.20,
                "SP1_B3_R2N202_ES_LIQ": 0.15,
                "SP1_B3_R2N201_ES_REG": 0.20,
            },
        }
    else:
        params = {
            "architecture": "regime_derisk",
            "base_architecture": "barbell",
            "units": units,
            "allocations": {
                "PK_B1_SYSA1_N301": 0.45,
                "PK_B1_S2503_VETO": 0.25,
                "SP1_B2_R2N101_MFE": 0.20,
                "SP1_B3_R2N202_ES_LIQ": 0.15,
                "SP1_B3_R2N201_ES_REG": 0.20,
            },
            "derisk_vol_ratio": 1.60,
            "derisk_scale": 0.65,
        }

    p_with_s2 = {**params, "exogenous_data": s2, "execution_profile": {"reference_capital_usdt": 5000.0}}
    _, w_full, _, meta = compute_spack2_portfolio_weights("SPACK2-PORTFOLIO", panel_full, p_with_s2)
    _, w_poison, _, _ = compute_spack2_portfolio_weights("SPACK2-PORTFOLIO", panel_poison, p_with_s2)
    c_pref, w_pref, _, _ = compute_spack2_portfolio_weights("SPACK2-PORTFOLIO", panel_pref, p_with_s2)

    np.testing.assert_array_equal(w_full, w_poison)
    np.testing.assert_array_equal(w_full[: len(c_pref.decision_ms)], w_pref)

    if arch == "risk_budget":
        for uid, cap in SATELLITE_CAPS.items():
            assert meta["max_effective_weights"][uid] <= cap + 1e-4

    # R7 ledger roundtrip and exogenous_data binding
    rec = {
        "strategy": "SPACK2-PORTFOLIO",
        "scope": "FULL",
        "stage": "L3_fast",
        "params": p_with_s2,
        "git_head": "a" * 40,
        "dirty_patch_sha256": None,
        "plan_sha256": "b" * 64,
    }
    row = append_r7_record(tmp_path / f"r7_{arch}.jsonl", rec)
    assert len(row["exogenous_data_sha256"]) == 64
    assert validate_r7_record(row)["normalized_config_key"] == row["normalized_config_key"]


def test_spack2_execution_profile_micro500_and_universe_guards():
    panel = _synthetic_swarm_panel(MAJORS_3, n_hours=600, seed=712)
    s2 = _synthetic_r2_s2_data()

    # Upfront universe validation rejects missing declared symbol
    with pytest.raises(ValueError, match="outside execution universe"):
        build_spack2_portfolio_policy(
            "SPACK2-PORTFOLIO",
            panel,
            {
                "architecture": "barbell",
                "units": ["PK_B1_SYSA1_N301"],
                "allocations": {"PK_B1_SYSA1_N301": 1.0},
                "exogenous_data": s2,
            },
            symbols=("ETHUSDT", "SOLUSDT"),
        )

    # Unimplemented btc_policy values fail closed
    with pytest.raises(ValueError, match="Invalid execution_profile.btc_policy"):
        normalize_spack2_portfolio_params(
            "SPACK2-PORTFOLIO",
            {
                "architecture": "barbell",
                "units": ["PK_B1_SYSA1_N301"],
                "allocations": {"PK_B1_SYSA1_N301": 1.0},
                "execution_profile": {"btc_policy": "require_fillable"},
            },
        )

    # btc_policy="exclude" drops BTC cleanly for ETH/SOL micro-tier execution
    c, w, _, _ = compute_spack2_portfolio_weights(
        "SPACK2-PORTFOLIO",
        panel,
        {
            "architecture": "barbell",
            "units": ["PK_B1_SYSA1_N301", "SP1_B2_R2N101_MFE"],
            "allocations": {"PK_B1_SYSA1_N301": 0.75, "SP1_B2_R2N101_MFE": 0.25},
            "execution_profile": {
                "profile_id": "micro_500_eth_sol",
                "reference_capital_usdt": 500.0,
                "btc_policy": "exclude",
            },
            "exogenous_data": s2,
        },
    )
    assert np.all(w[:, c.sym_to_idx["BTCUSDT"]] == 0.0)

    # min_notional_aware suppresses unfillable BTC dust at $500 cleanly
    from quant_research.studio.sdk.plugins.spack2_portfolio import _apply_execution_profile

    tiny_w = np.zeros_like(w)
    btc_j = c.sym_to_idx["BTCUSDT"]
    eth_j = c.sym_to_idx["ETHUSDT"]
    # $500 * 0.10 = $50 < $100 BTC min_notional (dust); $500 * 0.30 = $150 >= $20 ETH min_notional
    tiny_w[10:20, btc_j] = 0.10
    tiny_w[10:20, eth_j] = 0.30
    prof = normalize_spack2_portfolio_params(
        "SPACK2-PORTFOLIO",
        {
            "architecture": "barbell",
            "units": ["PK_B1_SYSA1_N301"],
            "allocations": {"PK_B1_SYSA1_N301": 1.0},
            "execution_profile": {"reference_capital_usdt": 500.0, "min_notional_buffer": 1.12},
        },
    )["execution_profile"]
    q_w = _apply_execution_profile(c, tiny_w, prof, capital_usdt=500.0)
    assert np.all(q_w[10:20, btc_j] == 0.0)
    assert np.all(q_w[10:20, eth_j] > 0.0)


@pytest.mark.skipif(
    not (os.getenv("REF") and os.getenv("QUANT_EXOGENOUS_ROOT")),
    reason="requires frozen DEV panel and sealed S2",
)
def test_spack2_real_panel_prefix_truncation_2025_01_01():
    cut_ms = 1_735_689_600_000  # 2025-01-01T00:00:00Z
    panel_full = reference_panel(
        Path(os.environ["REF"]),
        MAJORS_3,
        (1_640_995_200_000, ACTIVE_DEV_END_MS),
        False,
        extended=True,
        swarm=True,
    )
    panel_pref = panel_full.loc[panel_full["decision_ms"] < cut_ms].copy()
    params = {
        "architecture": "risk_budget",
        "units": list(FROZEN_UNIT_SPECS.keys()),
        "gross_scale": 1.30,
        "execution_profile": {"reference_capital_usdt": 5000.0},
    }
    _, w_full, _, _ = compute_spack2_portfolio_weights("SPACK2-PORTFOLIO", panel_full, params)
    c_pref, w_pref, _, _ = compute_spack2_portfolio_weights("SPACK2-PORTFOLIO", panel_pref, params)
    np.testing.assert_array_equal(w_full[: len(c_pref.decision_ms)], w_pref)


def test_harden_r1_v1_v3_nrule01_venue_rules_strict_validation(tmp_path):
    # V1: opening cum_maint_amount != 0 rejected
    doc1 = _build_sealed_venue_rules_v1_dict()
    doc1["margin_brackets"]["BTCUSDT"]["tiers"][0]["cum_maint_amount"] = "1000"
    doc1.pop("snapshot_sha256")
    doc1["snapshot_sha256"] = _canonical_sha256(doc1)
    p1 = tmp_path / "v1_open.json"
    p1.write_text(json.dumps(doc1, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    with pytest.raises(ValueError, match="opening tier must have cum_maint_amount=0"):
        load_venue_rules_v1_schedule(p1, MAJORS_3)

    # V1: boundary maintenance margin discontinuity rejected (50k * 0.005 - 0 = 250 vs 50k * 0.01 - 1000 = -500)
    doc2 = _build_sealed_venue_rules_v1_dict()
    doc2["margin_brackets"]["BTCUSDT"]["tiers"][1]["cum_maint_amount"] = "1000"
    doc2.pop("snapshot_sha256")
    doc2["snapshot_sha256"] = _canonical_sha256(doc2)
    p2 = tmp_path / "v1_disc.json"
    p2.write_text(json.dumps(doc2, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    with pytest.raises(ValueError, match="maintenance margin discontinuity"):
        load_venue_rules_v1_schedule(p2, MAJORS_3)

    # V1: float overflow cap "1e400" rejected
    doc3 = _build_sealed_venue_rules_v1_dict()
    doc3["margin_brackets"]["BTCUSDT"]["tiers"][1]["notional_cap"] = "1e400"
    doc3.pop("snapshot_sha256")
    doc3["snapshot_sha256"] = _canonical_sha256(doc3)
    p3 = tmp_path / "v1_inf.json"
    p3.write_text(json.dumps(doc3, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    with pytest.raises(ValueError, match="overflows finite float"):
        load_venue_rules_v1_schedule(p3, MAJORS_3)

    # N-RULE-01: non-monotonic leverage/MMR across tiers rejected
    doc4 = _build_sealed_venue_rules_v1_dict()
    doc4["margin_brackets"]["BTCUSDT"]["tiers"][1]["initial_leverage"] = "50"
    doc4.pop("snapshot_sha256")
    doc4["snapshot_sha256"] = _canonical_sha256(doc4)
    p4 = tmp_path / "nrule01_lev.json"
    p4.write_text(json.dumps(doc4, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    with pytest.raises(ValueError, match="initial_leverage increased"):
        load_venue_rules_v1_schedule(p4, MAJORS_3)

    doc5 = _build_sealed_venue_rules_v1_dict()
    doc5["margin_brackets"]["BTCUSDT"]["tiers"][0]["maint_margin_ratio"] = "0.01"
    doc5["margin_brackets"]["BTCUSDT"]["tiers"][1]["maint_margin_ratio"] = "0.005"
    doc5["margin_brackets"]["BTCUSDT"]["tiers"][1]["cum_maint_amount"] = "0"
    doc5.pop("snapshot_sha256")
    doc5["snapshot_sha256"] = _canonical_sha256(doc5)
    p5 = tmp_path / "nrule01_mmr.json"
    p5.write_text(json.dumps(doc5, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    with pytest.raises(ValueError, match="maint_margin_ratio decreased"):
        load_venue_rules_v1_schedule(p5, MAJORS_3)

    # V3: duplicate JSON key rejected even when original sha256 would match collapsed object
    valid_path = _write_sealed_fixture(tmp_path)
    raw = valid_path.read_text(encoding="utf-8")
    dup_raw = raw.replace('"lot_step":"0.001"', '"lot_step":"-1","lot_step":"0.001"', 1)
    assert dup_raw != raw
    p_dup = tmp_path / "v3_dup.json"
    p_dup.write_text(dup_raw, encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate JSON key"):
        load_venue_rules_v1_schedule(p_dup, MAJORS_3)


def test_harden_r1_v2_snapshot_arm_e_never_certifies(tmp_path, monkeypatch):
    snap_path = _write_sealed_fixture(tmp_path)
    window = (T0, T0 + 8 * HOUR_MS)
    synth = _synthetic_5m_inputs(MAJORS_3, T0, n_hours=8)
    monkeypatch.setattr(replay_mod, "inputs", lambda symbols, win, cache=None: synth)
    prepared = replay_mod.prepare(MAJORS_3, window, venue_rules_path=snap_path)

    # 8-hour flat (no-fill) EGOX replay under snapshot
    policy = {
        "decide": lambda *_args, **_kwargs: [],
        "safety_decide": lambda *_args, **_kwargs: [],
        "decision_timestamps_ms": [T0 + h * HOUR_MS for h in range(8)],
    }
    results, _bridge, _stats = replay_mod.replay(prepared, policy, "v2_flat_egox", 5000.0, arms="EGOX")
    for arm in ("E", "G", "O", "X"):
        assert results[arm].certification_valid is False
        assert results[arm].summary["precision_status"] == VENUE_RULES_V1_PRECISION_STATUS
    # Arm E preserves its economic execution_verification_status label
    assert results["E"].execution_verification_status != VENUE_RULES_V1_PRECISION_STATUS


def test_harden_r1_g1_g2_post_latch_gross_cap_and_immutable_specs():
    from quant_research.studio.sdk.plugins.spack2_portfolio import _apply_execution_profile

    # G2: enforce_satellite_caps=False fails closed; FROZEN_UNIT_SPECS is deeply immutable
    with pytest.raises(ValueError, match="enforce_satellite_caps=False is forbidden"):
        normalize_spack2_portfolio_params(
            "SPACK2-PORTFOLIO",
            {
                "architecture": "static_ew",
                "units": ["SP1_B3_R2N202_ES_LIQ"],
                "enforce_satellite_caps": False,
            },
        )
    with pytest.raises(TypeError):
        FROZEN_UNIT_SPECS["PK_B1_SYSA1_N301"]["params"]["use_etf"] = False  # type: ignore[index]
    with pytest.raises(TypeError):
        SATELLITE_CAPS["SP1_B3_R2N202_ES_LIQ"] = 1.0  # type: ignore[index]

    # G1: Astra exact counterexample: prices (50000, 2000, 100), targets (.95, .90, 0) -> (.86, .90, .09)
    panel = _synthetic_swarm_panel(MAJORS_3, n_hours=20, seed=901)
    from quant_research.studio.sdk.swarm_r1 import build_swarm_causal_panel

    c = build_swarm_causal_panel(panel).base
    c.close[:, c.sym_to_idx["BTCUSDT"]] = 50_000.0
    c.close[:, c.sym_to_idx["ETHUSDT"]] = 2_000.0
    c.close[:, c.sym_to_idx["SOLUSDT"]] = 100.0

    raw_w = np.zeros_like(c.close, dtype="float64")
    btc_j, eth_j, sol_j = c.sym_to_idx["BTCUSDT"], c.sym_to_idx["ETHUSDT"], c.sym_to_idx["SOLUSDT"]
    raw_w[0, [btc_j, eth_j, sol_j]] = [0.95, 0.90, 0.0]
    raw_w[1:, [btc_j, eth_j, sol_j]] = [0.86, 0.90, 0.09]

    for ref_cap in (5000.0, None):
        prof = normalize_spack2_portfolio_params(
            "SPACK2-PORTFOLIO",
            {
                "architecture": "barbell",
                "units": ["PK_B1_SYSA1_N301"],
                "allocations": {"PK_B1_SYSA1_N301": 1.0},
                "execution_profile": {
                    "profile_id": "g1_counterexample",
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
        assert float(np.max(np.sum(np.abs(out), axis=1))) <= 1.85 + 1e-12
        assert float(np.max(np.abs(out))) <= 0.95 + 1e-12

