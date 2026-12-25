"""Regression tests for QA V4 Phase 1 findings F8 (attribution honesty) and F9 (ops coverage & naming)."""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient
from quant_api.app import create_app
from quant_api.config import Config
from quant_api.pilot1 import ACTIVE_MANIFESTS_RELPATH
from quant_api.readers import attribution as attr
from quant_api.readers import ops

from quant_core.manifest_loader import ACTIVE_MANIFESTS_SCHEMA, compute_file_sha256
from quant_core.portfolio_v2 import CandidateManifestV2
from quant_core.shadow_v2 import (
    PORTFOLIO_SHADOW_CYCLES_TABLE,
    PORTFOLIO_SHADOW_TIERS_TABLE,
    PORTFOLIO_SHADOW_V4_DDL,
    compute_tier_snapshot_payload_sha256,
)

_SCORECARD_APP_ID = 0x51573253
_SCORECARD_USER_VERSION = 0


def _open_scorecard_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(db_path)
    db.execute("PRAGMA journal_mode=DELETE")
    db.execute(f"PRAGMA application_id={_SCORECARD_APP_ID}")
    db.execute(f"PRAGMA user_version={_SCORECARD_USER_VERSION}")
    for stmt in PORTFOLIO_SHADOW_V4_DDL:
        db.execute(stmt)
    return db

BASE_MS = 1_640_995_200_000  # 2022-01-01T00:00:00Z
HOUR_MS = 3_600_000
DAY_MS = 86_400_000
D = Decimal

_MINIMAL_PLUGIN = """
from quant_core.portfolio_v2 import PortfolioTargetDecisionV2
from quant_core.strategy_v2 import StrategyStateV2

class DummyPlugin:
    def __init__(self, manifest):
        self._manifest = manifest

    @property
    def manifest_v2(self):
        return self._manifest

    def initial_state(self, cycle_ms=0):
        return StrategyStateV2(
            strategy_id=self._manifest.strategy_id,
            state_version=1,
            as_of_ms=cycle_ms,
            payload={},
        )

    def evaluate_portfolio_v2(
        self, frame, *, state=None, positions=None, equity_usdt=None, filter_specs=None
    ):
        return PortfolioTargetDecisionV2(
            strategy_id=self._manifest.strategy_id,
            strategy_version=self._manifest.strategy_version,
            spec_sha256=self._manifest.spec_sha256,
            decision_ms=frame.bar_cutoff_ms,
            target_weights={},
            catastrophe_stops={},
            next_state=state,
        )
"""


def _day(
    cap: int,
    end: int,
    cycles: dict[str, str],
    fee: int = 0,
    slip: int = 0,
    fund: int = 0,
    restart_count: int = 0,
) -> dict:
    return {
        "tier_usdt": str(cap),
        "start_equity_usdt": D(cap),
        "end_equity_usdt": D(end),
        "cycles": cycles,
        "fees_usdt": D(fee),
        "slippage_usdt": D(slip),
        "funding_usdt": D(fund),
        "restart_count": restart_count,
        "suppressed_by_symbol": {},
        "suppressed_notional_by_symbol_usdt": {},
    }


def _assert_no_floats(obj) -> None:
    if isinstance(obj, float):
        raise TypeError(f"Float leaked onto financial wire: {obj!r}")
    if isinstance(obj, dict):
        for v in obj.values():
            _assert_no_floats(v)
    elif isinstance(obj, list):
        for item in obj:
            _assert_no_floats(item)


def _write_v4_manifest(tmp_path: Path, name: str = "F9_TEST_STRAT") -> Path:
    plugin = tmp_path / f"{name.lower()}.py"
    plugin.write_text(_MINIMAL_PLUGIN, encoding="utf-8")
    manifest = CandidateManifestV2.build(
        strategy_id=name,
        strategy_version="1.0.0",
        plugin_module=name.lower(),
        plugin_class="DummyPlugin",
        symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        warmup_bars={"1h": 24},
        parameters={"k": 1},
        artifact_sha256=compute_file_sha256(plugin),
    )
    out = tmp_path / f"{name.lower()}_manifest.json"
    out.write_text(manifest.to_json(), encoding="utf-8")
    return out


# ---------------------------------------------------------------------------
# F8: Attribution overlap, coverage, unattributed residual & source fidelity
# ---------------------------------------------------------------------------


def test_f8_disjoint_cycles_report_no_overlap_not_100_pct() -> None:
    res = attr._decompose_four_way_day(
        _day(500, 510, {"1": "abc"}, fee=2, slip=1, fund=-1),
        _day(5000, 5050, {"2": "abc"}, fee=10, slip=5, fund=5),
        shadow_same_tier=_day(500, 510, {"1": "abc"}, fee=2, slip=1, fund=-1),
    )
    sp = res["signal_parity"]
    assert sp["matched_cycles"] == 0
    assert sp["mismatched_cycles"] == 0
    assert sp["overlap_decisions"] == 0
    assert sp["total_decisions"] == 2
    assert sp["parity_status"] == "NO_OVERLAP"
    assert sp["parity_pct"] is None
    assert sp["signal_parity_pct"] is None
    assert sp["parity_ratio"] is None
    assert res["conservation_passed"] is True
    assert res["conservation_residual_bps"] == "0"


def test_f8_disjoint_without_same_tier_shadow_puts_gross_diff_in_unattributed() -> None:
    res = attr._decompose_four_way_day(
        _day(500, 510, {"1": "abc"}, fee=2, slip=1, fund=-1),
        _day(5000, 5050, {"2": "abc"}, fee=10, slip=5, fund=5),
        shadow_same_tier=None,
    )
    sp = res["signal_parity"]
    assert sp["parity_status"] == "NO_OVERLAP"
    assert sp["signal_parity_pct"] is None
    assert sp["overlap_decisions"] == 0
    assert sp["total_decisions"] == 2
    # Live gross = (200 - (-40) - (-20) - (-20)) = 280 bps
    # Ref gross = (100 - (-20) - (-10) - 10) = 120 bps
    # Unexplained gross diff = 160 bps -> unattributed_bps, NOT lot gap or restart!
    assert D(res["min_notional_lot_gap"]["return_diff_bps"]) == D("0")
    assert D(res["restart_bps"]) == D("0")
    assert D(res["funding_bps"]) == D("-30")
    assert D(res["funding_and_restart_diff"]["return_diff_bps"]) == D("-30")
    assert D(res["unattributed_bps"]) == D("160")
    assert D(res["unattributed_usdt"]) == D("8")
    assert res["conservation_passed"] is True
    assert res["conservation_residual_bps"] == "0"


def test_f8_unexplained_residual_with_zero_restarts_goes_to_unattributed_not_restart() -> None:
    # Live $500 ended at 515 (+300 bps) while shadow_same_tier $500 ended at 510 (+200 bps).
    # Same cycles, matched=1, restart_count=0 -> +100 bps is UNEXPLAINED and MUST NOT become restart_bps!
    res = attr._decompose_four_way_day(
        _day(500, 515, {"100": "h1"}, fee=2, slip=1, fund=-1, restart_count=0),
        _day(5000, 5050, {"100": "h1"}, fee=10, slip=5, fund=5),
        shadow_same_tier=_day(500, 510, {"100": "h1"}, fee=2, slip=1, fund=-1),
    )
    sp = res["signal_parity"]
    assert sp["parity_status"] == "OK"
    assert sp["overlap_decisions"] == 1
    assert sp["total_decisions"] == 1
    assert sp["signal_parity_pct"] == "100"
    assert res["funding_and_restart_diff"]["live_restart_count"] == 0
    assert D(res["restart_bps"]) == D("0")
    assert D(res["funding_and_restart_diff"]["restart_diff_bps"]) == D("0")
    assert D(res["funding_bps"]) == D("-30")
    assert D(res["funding_and_restart_diff"]["return_diff_bps"]) == D("-30")
    assert D(res["unattributed_bps"]) == D("100")
    assert D(res["unattributed_usdt"]) == D("5")
    assert res["conservation_passed"] is True
    assert res["conservation_residual_bps"] == "0"


def test_f8_partial_overlap_reports_coverage_ratio() -> None:
    res = attr._decompose_four_way_day(
        _day(500, 510, {"1": "a", "2": "b"}, fee=0, slip=0, fund=0),
        _day(5000, 5100, {"2": "b", "3": "c"}, fee=0, slip=0, fund=0),
        shadow_same_tier=_day(500, 510, {"1": "a", "2": "b"}, fee=0, slip=0, fund=0),
    )
    sp = res["signal_parity"]
    assert sp["overlap_decisions"] == 1
    assert sp["total_decisions"] == 3
    assert sp["matched_cycles"] == 1
    assert sp["mismatched_cycles"] == 0
    assert sp["parity_status"] == "PARTIAL_OVERLAP"
    assert sp["signal_parity_pct"] == "100"
    assert res["conservation_passed"] is True


def test_f8_shadow_proxy_preserves_comparison_source_and_tiers(tmp_path: Path) -> None:
    cfg = Config(tmp_path / "state")
    db_path = cfg.domain("prospective_scorecard")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with _open_scorecard_db(db_path) as db:
        day = BASE_MS // DAY_MS
        for tier, eq_before, eq_after in (("500", "500", "505"), ("5000", "5000", "5050")):
            row = {
                "strategy_id": "SP2_DEFENSIVE_RB5_R1B_3M",
                "strategy_version": "1.0.0",
                "spec_sha256": "a" * 64,
                "artifact_sha256": "b" * 64,
                "tier_usdt": tier,
                "cycle_ms": BASE_MS,
                "bar_cutoff_ms": BASE_MS,
                "utc_day": day,
                "observation_id": f"obs-{tier}",
                "initial_equity_usdt": tier,
                "equity_before_usdt": eq_before,
                "equity_after_usdt": eq_after,
                "cash_usdt": eq_after,
                "fees_usdt": "0",
                "cumulative_fees_usdt": "0",
                "slippage_usdt": "0",
                "cumulative_slippage_usdt": "0",
                "funding_usdt": "0",
                "cumulative_funding_usdt": "0",
                "turnover_usdt": "0",
                "orders_executed_count": 0,
                "suppressed_count": 0,
                "suppressed_by_symbol_json": "{}",
                "suppressed_notional_usdt": "0",
                "positions_json": "{}",
                "target_weights_json": "{}",
                "realized_weights_json": "{}",
                "gross_leverage": "0",
                "decision_sha256": "d" * 64,
                "state_sha256": "s" * 64,
            }
            row["payload_sha256"] = compute_tier_snapshot_payload_sha256(row)
            cols = list(row.keys())
            db.execute(
                f"INSERT INTO {PORTFOLIO_SHADOW_TIERS_TABLE} ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                [row[c] for c in cols],
            )
        db.commit()

    fw = attr._compute_daily_four_way_attribution(cfg, now_ms=BASE_MS + HOUR_MS)
    assert fw["status"] == "AVAILABLE"
    assert fw["live_source"] == "SHADOW_500_PROXY"
    assert fw["comparison_source"] == "SHADOW_500_PROXY"
    assert fw["live_tier_usdt"] == "500"
    assert fw["primary_reference_tier_usdt"] == "5000"
    assert fw["totals"]["unattributed_bps"] == "0"
    assert fw["totals"]["overlap_decisions"] == 1
    assert fw["totals"]["total_decisions"] == 1

    lvs = attr._build_live_vs_shadow_compat(fw)
    assert lvs is not None
    assert lvs["comparison_source"] == "SHADOW_500_PROXY"
    assert lvs["live_source"] == "SHADOW_500_PROXY"
    assert lvs["live_tier_usdt"] == "500"
    assert lvs["reference_tier_usdt"] == "5000"
    assert lvs["parity_status"] == "OK"
    assert lvs["overlap_decisions"] == 1
    assert lvs["total_decisions"] == 1
    assert lvs["signal_parity_pct"] == "100"
    assert lvs["unattributed_bps"] == "0"
    _assert_no_floats(fw)
    _assert_no_floats(lvs)


def test_f8_tier_summary_without_days_does_not_claim_parity_or_conservation() -> None:
    lvs = attr._build_live_vs_shadow_compat(
        {
            "status": "AVAILABLE",
            "live_source": None,
            "comparison_source": None,
            "live_tier_usdt": "500",
            "primary_reference_tier_usdt": "5000",
            "shadow_tiers_summary": {
                "500": {"strategy_id": "S", "latest_equity_usdt": "500"},
                "5000": {"strategy_id": "S", "latest_equity_usdt": "5000"},
            },
            "days": [],
            "totals": None,
        }
    )
    assert lvs is not None
    assert lvs["signal_parity"] is None
    assert lvs["signal_parity_pct"] is None
    assert lvs["parity_status"] == "NO_OVERLAP"
    assert lvs["overlap_decisions"] == 0
    assert lvs["total_decisions"] == 0
    assert lvs["conservation_passed"] is None


# ---------------------------------------------------------------------------
# F9: Ops stop coverage states & symbol_weights vs sleeve_weights naming
# ---------------------------------------------------------------------------


def test_f9_derive_catastrophe_stop_status_covers_all_explicit_states() -> None:
    # 1. Flat with catastrophe spec -> CONFIGURED_FLAT (never ARMED / CONFIRMED_PROTECTED)
    st, cnt = ops._derive_catastrophe_stop_status(
        worker_state={"trade_mode": "SIMULATION", "positions": [], "open_orders": []},
        active_stops={},
        has_catastrophe_spec=True,
    )
    assert st == "CONFIGURED_FLAT" and cnt == 0

    # 2. Flat without spec -> UNKNOWN
    st, _ = ops._derive_catastrophe_stop_status(
        worker_state={"trade_mode": "SIMULATION", "positions": [], "open_orders": []},
        active_stops={},
        has_catastrophe_spec=False,
    )
    assert st == "UNKNOWN"

    # 3. Covered open position in SIMULATION -> SIMULATED_PROTECTED
    pos_covered = [
        {
            "symbol": "BTCUSDT",
            "position_qty": "0.01",
            "required_protection_qty": "0.01",
            "protection_covered_qty": "0.01",
        }
    ]
    st, cnt = ops._derive_catastrophe_stop_status(
        worker_state={"trade_mode": "SIMULATION", "positions": pos_covered, "open_orders": []},
        active_stops={"BTCUSDT": {"stop_px": "42000", "qty": "0.01"}},
        has_catastrophe_spec=True,
    )
    assert st == "SIMULATED_PROTECTED" and cnt == 1

    # 4. Covered open position in LIVE_PILOT -> CONFIRMED_PROTECTED
    st, cnt = ops._derive_catastrophe_stop_status(
        worker_state={"trade_mode": "LIVE_PILOT", "positions": pos_covered, "open_orders": []},
        active_stops={"BTCUSDT": {"stop_px": "42000", "qty": "0.01"}},
        has_catastrophe_spec=True,
    )
    assert st == "CONFIRMED_PROTECTED" and cnt == 1

    # 5. Uncovered position WITH pending stop order -> PENDING_PROTECTION
    pos_uncovered = [
        {
            "symbol": "BTCUSDT",
            "position_qty": "0.01",
            "required_protection_qty": "0.01",
            "protection_covered_qty": "0",
        }
    ]
    st, _ = ops._derive_catastrophe_stop_status(
        worker_state={
            "trade_mode": "LIVE_PILOT",
            "positions": pos_uncovered,
            "open_orders": [
                {"symbol": "BTCUSDT", "intent_kind": "PROTECTIVE_STOP", "state": "SUBMIT_UNKNOWN"}
            ],
        },
        active_stops={},
        has_catastrophe_spec=True,
    )
    assert st == "PENDING_PROTECTION"

    # 6. Uncovered position WITHOUT pending stop order -> UNPROTECTED_FAULT
    st, _ = ops._derive_catastrophe_stop_status(
        worker_state={"trade_mode": "LIVE_PILOT", "positions": pos_uncovered, "open_orders": []},
        active_stops={},
        has_catastrophe_spec=True,
    )
    assert st == "UNPROTECTED_FAULT"


def test_f9_shadow_only_flat_registry_returns_configured_flat_and_symbol_weights(
    tmp_path: Path,
) -> None:
    manifest_path = _write_v4_manifest(tmp_path)
    state_root = tmp_path / "ops_state"
    mf = state_root / ACTIVE_MANIFESTS_RELPATH
    mf.parent.mkdir(parents=True, exist_ok=True)
    mf.write_text(
        json.dumps(
            {
                "schema_version": ACTIVE_MANIFESTS_SCHEMA,
                "shadow_manifests": [str(manifest_path)],
            }
        ),
        encoding="utf-8",
    )

    cfg = Config(state_root)
    pm = ops.active_portfolio_manifest(cfg, BASE_MS + HOUR_MS)
    assert pm is not None
    assert pm["catastrophe_stop_status"] == "CONFIGURED_FLAT"
    assert pm["algo_sl_status"] == "CONFIGURED_FLAT"
    assert pm["active_stop_count"] == 0
    assert pm["symbol_weights"] == {"BTCUSDT": "0", "ETHUSDT": "0", "SOLUSDT": "0"}
    assert pm["sleeve_weights"] is None
    _assert_no_floats(pm)

    app = create_app(cfg, now=lambda: BASE_MS + HOUR_MS)
    body = TestClient(app).get("/v1/ops").json()
    _assert_no_floats(body)
    assert body["portfolio_manifest"]["catastrophe_stop_status"] == "CONFIGURED_FLAT"
    assert body["portfolio_manifest"]["symbol_weights"] == {
        "BTCUSDT": "0",
        "ETHUSDT": "0",
        "SOLUSDT": "0",
    }
    assert body["portfolio_manifest"]["sleeve_weights"] is None


def test_f9_shadow_cycle_with_proposed_stops_reports_simulated_protected_and_zero_active_stops(
    tmp_path: Path,
) -> None:
    manifest_path = _write_v4_manifest(tmp_path, name="F9_SHADOW_STOPS")
    state_root = tmp_path / "ops_shadow_state"
    mf = state_root / ACTIVE_MANIFESTS_RELPATH
    mf.parent.mkdir(parents=True, exist_ok=True)
    mf.write_text(
        json.dumps(
            {
                "schema_version": ACTIVE_MANIFESTS_SCHEMA,
                "shadow_manifests": [str(manifest_path)],
            }
        ),
        encoding="utf-8",
    )
    loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
    cfg = Config(state_root)
    db_path = cfg.domain("prospective_scorecard")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with _open_scorecard_db(db_path) as db:
        db.execute(
            f"""INSERT INTO {PORTFOLIO_SHADOW_CYCLES_TABLE}
                (observation_id, strategy_id, strategy_version, spec_sha256, artifact_sha256,
                 generation_id, cycle_ms, bar_cutoff_ms, utc_day, observation_mode,
                 target_weights_json, catastrophe_stops_json, gross_leverage,
                 decision_sha256, state_sha256, source_publication_sha256, payload_sha256)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "obs-cyc-1",
                loaded["strategy_id"],
                loaded["strategy_version"],
                loaded["spec_sha256"],
                loaded["artifact_sha256"],
                "g" * 64,
                BASE_MS,
                BASE_MS,
                BASE_MS // DAY_MS,
                "SHADOW_OBSERVATION",
                json.dumps({"BTCUSDT": "0.2", "ETHUSDT": "0.3", "SOLUSDT": "0"}),
                json.dumps({"BTCUSDT": "42000", "ETHUSDT": "1700"}),
                "0.5",
                "d" * 64,
                "s" * 64,
                "p" * 64,
                "e" * 64,
            ),
        )
        db.commit()

    pm = ops.active_portfolio_manifest(cfg, BASE_MS + HOUR_MS)
    assert pm is not None
    assert pm["catastrophe_stop_status"] == "SIMULATED_PROTECTED"
    assert pm["active_stop_count"] == 0
    assert pm["proposed_stop_count"] == 2
    assert pm["nonzero_target_count"] == 2
    assert pm["covered_target_count"] == 2
    assert pm["uncovered_target_symbols"] == []
    assert pm["symbol_weights"] == {"BTCUSDT": "0.2", "ETHUSDT": "0.3", "SOLUSDT": "0"}
    assert pm["sleeve_weights"] is None


def test_f9_shadow_incomplete_or_missing_stop_proposals_reported_honestly(tmp_path: Path) -> None:
    """Astra R2 F9 witness: nonzero shadow targets with 0 or subset stops cannot claim flat/protected."""
    manifest_path = _write_v4_manifest(tmp_path, name="F9_SHADOW_PARTIAL")
    state_root = tmp_path / "state_f9_partial"
    mf = state_root / ACTIVE_MANIFESTS_RELPATH
    mf.parent.mkdir(parents=True, exist_ok=True)
    mf.write_text(
        json.dumps(
            {
                "schema_version": ACTIVE_MANIFESTS_SCHEMA,
                "shadow_manifests": [str(manifest_path)],
            }
        ),
        encoding="utf-8",
    )
    loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
    cfg = Config(state_root)
    db_path = cfg.domain("prospective_scorecard")
    db_path.parent.mkdir(parents=True, exist_ok=True)

    def _write_cycle(obs_id: str, cycle_ms: int, targets: dict[str, str], stops: dict[str, str]) -> None:
        with _open_scorecard_db(db_path) as db:
            db.execute(
                f"""INSERT INTO {PORTFOLIO_SHADOW_CYCLES_TABLE}
                    (observation_id, strategy_id, strategy_version, spec_sha256, artifact_sha256,
                     generation_id, cycle_ms, bar_cutoff_ms, utc_day, observation_mode,
                     target_weights_json, catastrophe_stops_json, gross_leverage,
                     decision_sha256, state_sha256, source_publication_sha256, payload_sha256)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    obs_id,
                    loaded["strategy_id"],
                    loaded["strategy_version"],
                    loaded["spec_sha256"],
                    loaded["artifact_sha256"],
                    "g" * 64,
                    cycle_ms,
                    cycle_ms,
                    cycle_ms // DAY_MS,
                    "SHADOW_OBSERVATION",
                    json.dumps(targets),
                    json.dumps(stops),
                    "0.5",
                    "d" * 64,
                    "s" * 64,
                    "p" * 64,
                    "e" * 64,
                ),
            )
            db.commit()

    # Case 1: Two nonzero targets, zero proposed stops -> UNPROTECTED_FAULT (NEVER CONFIGURED_FLAT!)
    _write_cycle("obs-none", BASE_MS, {"BTCUSDT": "0.2", "ETHUSDT": "0.3", "SOLUSDT": "0"}, {})
    pm_none = ops.active_portfolio_manifest(cfg, BASE_MS + 1000)
    assert pm_none is not None
    assert pm_none["catastrophe_stop_status"] == "UNPROTECTED_FAULT"
    assert pm_none["algo_sl_status"] == "UNPROTECTED_FAULT"
    assert pm_none["covered_target_count"] == 0
    assert pm_none["uncovered_target_symbols"] == ["BTCUSDT", "ETHUSDT"]

    # Case 2: Two nonzero targets, only BTC proposed -> PARTIAL_PROTECTION (NEVER SIMULATED_PROTECTED!)
    _write_cycle(
        "obs-part",
        BASE_MS + HOUR_MS,
        {"BTCUSDT": "0.2", "ETHUSDT": "0.3", "SOLUSDT": "0"},
        {"BTCUSDT": "42000"},
    )
    pm_part = ops.active_portfolio_manifest(cfg, BASE_MS + HOUR_MS + 1000)
    assert pm_part is not None
    assert pm_part["catastrophe_stop_status"] == "PARTIAL_PROTECTION"
    assert pm_part["algo_sl_status"] == "PARTIAL_PROTECTION"
    assert pm_part["covered_target_count"] == 1
    assert pm_part["uncovered_target_symbols"] == ["ETHUSDT"]

    # Case 3: Both nonzero targets covered -> SIMULATED_PROTECTED
    _write_cycle(
        "obs-full",
        BASE_MS + 2 * HOUR_MS,
        {"BTCUSDT": "0.2", "ETHUSDT": "0.3", "SOLUSDT": "0"},
        {"BTCUSDT": "42000", "ETHUSDT": "1700"},
    )
    pm_full = ops.active_portfolio_manifest(cfg, BASE_MS + 2 * HOUR_MS + 1000)
    assert pm_full is not None
    assert pm_full["catastrophe_stop_status"] == "SIMULATED_PROTECTED"
    assert pm_full["covered_target_count"] == 2
    assert pm_full["uncovered_target_symbols"] == []

    # Case 4: Actually flat (all zero targets) -> CONFIGURED_FLAT
    _write_cycle(
        "obs-flat",
        BASE_MS + 3 * HOUR_MS,
        {"BTCUSDT": "0", "ETHUSDT": "0", "SOLUSDT": "0"},
        {},
    )
    pm_flat = ops.active_portfolio_manifest(cfg, BASE_MS + 3 * HOUR_MS + 1000)
    assert pm_flat is not None
    assert pm_flat["catastrophe_stop_status"] == "CONFIGURED_FLAT"
    assert pm_flat["nonzero_target_count"] == 0
    assert pm_flat["uncovered_target_symbols"] == []
