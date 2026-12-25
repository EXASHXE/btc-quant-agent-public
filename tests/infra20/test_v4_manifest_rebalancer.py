"""Comprehensive offline tests for ABI-V4 ManifestLoader, PortfolioRebalancer, Multi-Tier Shadow & 4-Way Attribution."""

from __future__ import annotations

import ast
import json
import sqlite3
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from quant_api.app import create_app
from quant_api.config import Config
from quant_api.execution_worker import ExecutionWorker
from quant_api.pilot1 import ACTIVE_MANIFESTS_RELPATH, PilotRuntime

from quant_core.execution_kernel import (
    BTCUSDT_MIN_NOTIONAL_100_FIXTURE,
    NS_PER_MS,
    PINNED_PROXY_TERMINAL_FILTERS,
    ZERO,
    AccountState,
    EffectiveFilterSpec,
    IntentKind,
    OrderState,
    SinkOrderRequest,
)
from quant_core.manifest_loader import (
    ACTIVE_MANIFESTS_SCHEMA,
    ManifestLoader,
    ManifestLoadError,
    compute_file_sha256,
)
from quant_core.portfolio_rebalancer import (
    PortfolioRebalancer,
    SimulatedTakerVenue,
    VenueOrderResult,
)
from quant_core.portfolio_v2 import (
    PORTFOLIO_STATE_SYMBOL,
    CandidateManifestV2,
    CatastropheStopSpecV2,
    ExecutionProfileSpecV2,
    HourlyFeatureBarV2,
    PortfolioTargetDecisionV2,
)
from quant_core.shadow_v2 import (
    PortfolioShadowLaneV2,
    ShadowIsolationError,
    assert_layer3_eligible,
)
from quant_core.strategy_contracts import DAY_MS, HOUR_MS, StrategyContractError
from quant_core.strategy_v2 import CrossAssetFrameV2

BASE_MS = 1_767_225_600_000  # 2026-01-01T00:00:00Z (strictly inside DEV domain)
GEN_SHA = "1" * 64
PUB_SHA = "2" * 64

_MOCK_PLUGIN_SOURCE = '''"""Deterministic mock ABI-V4 PortfolioPluginV2 for offline tests."""
from __future__ import annotations
from decimal import Decimal
from quant_core.portfolio_v2 import (
    PORTFOLIO_STATE_SYMBOL,
    CandidateManifestV2,
    PortfolioTargetDecisionV2,
    quantize_portfolio_weights_down,
)
from quant_core.strategy_v2 import StrategyStateV2


class PortfolioPlugin:
    def __init__(self, manifest: CandidateManifestV2) -> None:
        self._manifest = manifest

    @property
    def manifest_v2(self) -> CandidateManifestV2:
        return self._manifest

    def initial_state(self, cycle_ms: int) -> StrategyStateV2:
        return StrategyStateV2(
            strategy_id=self._manifest.strategy_id,
            strategy_version=self._manifest.strategy_version,
            spec_sha256=self._manifest.spec_sha256,
            symbol=PORTFOLIO_STATE_SYMBOL,
            state_version=1,
            updated_ms=cycle_ms,
            payload={"bars_seen": 0, "tag": self._manifest.parameters.get("tag", "default")},
        )

    def evaluate_portfolio_v2(
        self,
        frame,
        *,
        state=None,
        positions=None,
        equity_usdt=None,
        filter_specs=None,
    ) -> PortfolioTargetDecisionV2:
        del positions, equity_usdt, filter_specs
        st = state or self.initial_state(frame.cycle_ms)
        bars_seen = int(st.payload.get("bars_seen", 0)) + 1
        schedule = self._manifest.parameters.get("schedule")
        if schedule and bars_seen <= len(schedule):
            raw_weights = dict(schedule[bars_seen - 1])
        else:
            raw_weights = dict(self._manifest.parameters.get("weights", {}))
        clean_weights = quantize_portfolio_weights_down(
            raw_weights,
            max_leg_leverage=self._manifest.execution_profile.max_leg_leverage,
            max_gross_leverage=self._manifest.execution_profile.max_gross_leverage,
        )
        next_st = st.with_payload(
            {"bars_seen": bars_seen, "tag": self._manifest.parameters.get("tag", "default")},
            updated_ms=frame.cycle_ms,
        )
        return PortfolioTargetDecisionV2(
            strategy_id=self._manifest.strategy_id,
            strategy_version=self._manifest.strategy_version,
            spec_sha256=self._manifest.spec_sha256,
            decision_ms=frame.bar_cutoff_ms,
            target_weights=clean_weights,
            max_gross_leverage=self._manifest.execution_profile.max_gross_leverage,
            max_leg_leverage=self._manifest.execution_profile.max_leg_leverage,
            next_state=next_st,
            diagnostics={"bars_seen": bars_seen, "tag": self._manifest.parameters.get("tag", "")},
        )
'''


def _write_mock_strategy(
    directory: Path,
    *,
    strategy_id: str,
    plugin_filename: str,
    weights: dict[str, str] | None = None,
    schedule: list[dict[str, str]] | None = None,
    tag: str = "mock",
    symbols: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT"),
    execution_profile: ExecutionProfileSpecV2 | None = None,
    catastrophe_stop: CatastropheStopSpecV2 | None = None,
    governance_ceiling: str = "ELIGIBLE_ALLOWED",
    plugin_source: str = _MOCK_PLUGIN_SOURCE,
) -> tuple[Path, Path, CandidateManifestV2]:
    directory.mkdir(parents=True, exist_ok=True)
    plugin_path = directory / plugin_filename
    plugin_path.write_text(plugin_source, encoding="utf-8")
    art_sha = compute_file_sha256(plugin_path)
    params: dict[str, object] = {"tag": tag}
    if weights is not None:
        params["weights"] = weights
    if schedule is not None:
        params["schedule"] = schedule
    manifest = CandidateManifestV2.build(
        strategy_id=strategy_id,
        strategy_version="1.0.0",
        plugin_module=plugin_filename,
        plugin_class="PortfolioPlugin",
        symbols=symbols,
        warmup_bars={"1h": 24},
        parameters=params,
        execution_profile=execution_profile or ExecutionProfileSpecV2(),
        catastrophe_stop=catastrophe_stop or CatastropheStopSpecV2(),
        governance_ceiling=governance_ceiling,
        artifact_sha256=art_sha,
    )
    manifest_path = directory / f"{strategy_id.lower()}_manifest.json"
    manifest_path.write_text(manifest.to_json(), encoding="utf-8")
    return manifest_path, plugin_path, manifest


def _make_frame(
    t_ms: int,
    marks: dict[str, Decimal],
    *,
    pub_suffix: str = "2",
) -> CrossAssetFrameV2:
    bars = {}
    avail = {}
    for sym, px in sorted(marks.items()):
        bar = HourlyFeatureBarV2(
            open_ms=t_ms - HOUR_MS,
            end_ms=t_ms,
            open=px,
            high=px * Decimal("1.01"),
            low=px * Decimal("0.99"),
            close=px,
            volume=Decimal("1000"),
        )
        bars[sym] = {"1h": (bar,)}
        avail[sym] = {"1h": True}
    return CrossAssetFrameV2(
        generation_id=GEN_SHA,
        cycle_ms=t_ms,
        bar_cutoff_ms=t_ms,
        symbols=tuple(sorted(marks.keys())),
        evidence_lane="SYNTHETIC",
        source_origin="V4_TEST_FEED",
        source_publication_sha256=(pub_suffix * 64)[:64],
        bars=bars,
        availability_mask=avail,
    )


def _btc100_filter_resolver(symbol: str, ts_ms: int) -> EffectiveFilterSpec | None:
    del ts_ms
    if symbol == "BTCUSDT":
        return BTCUSDT_MIN_NOTIONAL_100_FIXTURE
    return PINNED_PROXY_TERMINAL_FILTERS.get(symbol)


def _assert_no_floats(value: object, path: str = "root") -> None:
    assert not isinstance(value, float), f"Binary float found on wire at {path}: {value!r}"
    if isinstance(value, dict):
        for k, v in value.items():
            _assert_no_floats(v, f"{path}.{k}")
    elif isinstance(value, (list, tuple)):
        for i, v in enumerate(value):
            _assert_no_floats(v, f"{path}[{i}]")


# ---------------------------------------------------------------------------
# 1. Pure-Stdlib Core Invariant Check
# ---------------------------------------------------------------------------


def test_new_core_modules_are_pure_stdlib_zero_external_imports() -> None:
    root = Path(__file__).resolve().parents[2]
    targets = (
        root / "packages/quant_core/src/quant_core/manifest_loader.py",
        root / "packages/quant_core/src/quant_core/portfolio_rebalancer.py",
        root / "packages/quant_core/src/quant_core/shadow_v2.py",
    )
    allowed_internal = {"quant_core", "quant_transport", "quant_runtime"}
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    pkg = alias.name.split(".")[0]
                    assert pkg in sys.stdlib_module_names or pkg in allowed_internal, (
                        f"Forbidden import {alias.name!r} in {path.name}"
                    )
                    assert pkg != "quant_research"
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    continue
                pkg = (node.module or "").split(".")[0]
                assert pkg in sys.stdlib_module_names or pkg in allowed_internal, (
                    f"Forbidden import-from {node.module!r} in {path.name}"
                )
                assert pkg != "quant_research"


# ---------------------------------------------------------------------------
# 2. ManifestLoader Fail-Closed Tamper Rejection (spec_sha256 & artifact_sha256)
# ---------------------------------------------------------------------------


def test_manifest_loader_tamper_rejection_before_module_execution(tmp_path: Path) -> None:
    sentinel = tmp_path / "executed_sentinel.txt"
    sentinel_source = _MOCK_PLUGIN_SOURCE.replace(
        "from decimal import Decimal\n",
        (
            "from decimal import Decimal\n"
            "from pathlib import Path\n"
            f"Path({str(sentinel)!r}).write_text('EXECUTED', encoding='utf-8')\n"
        ),
        1,
    )
    m_path, p_path, manifest = _write_mock_strategy(
        tmp_path / "strat_a",
        strategy_id="DEF_3M_TEST",
        plugin_filename="def3m_plugin.py",
        weights={"BTCUSDT": "0.30", "ETHUSDT": "0.40"},
        tag="def3m",
        plugin_source=sentinel_source,
    )
    loader = ManifestLoader()

    # (a) Tampered spec_sha256 in manifest JSON -> fail closed BEFORE touching/executing artifact.
    tampered_spec_path = tmp_path / "strat_a/tampered_spec.json"
    tampered_spec_path.write_text(
        m_path.read_text(encoding="utf-8").replace("def3m", "tampered"),
        encoding="utf-8",
    )
    with pytest.raises(StrategyContractError, match="MANIFEST_SPEC_SHA256_MISMATCH"):
        loader.load(tampered_spec_path)
    assert not sentinel.exists()

    # (b) Tampered artifact .py bytes -> fail closed BEFORE exec_module runs!
    original_code = p_path.read_text(encoding="utf-8")
    p_path.write_text(original_code + "\n# tampered byte\n", encoding="utf-8")
    with pytest.raises(ManifestLoadError, match="ARTIFACT_SHA256_MISMATCH"):
        loader.load(m_path)
    assert not sentinel.exists()

    # (c) Restore exact bytes -> passes hash verification and instantiates cleanly.
    p_path.write_text(original_code, encoding="utf-8")
    loaded = loader.load(m_path)
    assert sentinel.exists()
    assert loaded.manifest == manifest
    assert loaded.verified_spec_sha256 == manifest.spec_sha256
    assert loaded.verified_artifact_sha256 == manifest.artifact_sha256


# ---------------------------------------------------------------------------
# 3. Config-Only Hot-Swap Between Two Distinct PortfolioPluginV2 Strategies
# ---------------------------------------------------------------------------


def test_config_only_hot_swap_between_two_strategies_no_code_changes(tmp_path: Path) -> None:
    strat_dir = tmp_path / "plugins"
    m1_path, _, m1 = _write_mock_strategy(
        strat_dir / "def3m",
        strategy_id="DEF_3M_MOCK",
        plugin_filename="def3m.py",
        weights={"ETHUSDT": "0.50", "SOLUSDT": "0.30"},
        tag="DEF-3M",
    )
    m2_path, _, m2 = _write_mock_strategy(
        strat_dir / "bal3m",
        strategy_id="BAL_3M_MOCK",
        plugin_filename="bal3m.py",
        weights={"ETHUSDT": "-0.40", "SOLUSDT": "0.60"},
        tag="BAL-3M",
    )
    m_shadow_only, _, _ = _write_mock_strategy(
        strat_dir / "shonly",
        strategy_id="SHADOW_ONLY_MOCK",
        plugin_filename="shonly.py",
        weights={"ETHUSDT": "0.20"},
        governance_ceiling="SHADOW_ONLY",
    )

    state_root = tmp_path / "state"
    manifests_file = state_root / ACTIVE_MANIFESTS_RELPATH
    manifests_file.parent.mkdir(parents=True, exist_ok=True)
    cfg = Config(state_root, trade_mode="SIMULATION")

    # SHADOW_ONLY governance ceiling is hard-blocked from Layer 3 / primary worker execution.
    loaded_sh = ManifestLoader().load(m_shadow_only)
    with pytest.raises(ShadowIsolationError, match="SHADOW_ONLY_BLOCKED_FROM_LAYER3"):
        assert_layer3_eligible(loaded_sh.plugin, observation_mode="ELIGIBLE")
    with pytest.raises(ShadowIsolationError, match="SHADOW_ONLY_BLOCKED_FROM_LAYER3"):
        ExecutionWorker(cfg, primary_manifest=m_shadow_only, initial_cash=Decimal("500"))

    # Activate DEF_3M_MOCK purely via active_manifests.json.
    manifests_file.write_text(
        json.dumps(
            {
                "schema_version": ACTIVE_MANIFESTS_SCHEMA,
                "primary_manifest": str(m1_path),
                "shadow_manifests": [str(m1_path), str(m2_path)],
                "shadow_tiers_usdt": ["500", "1000", "2000", "5000"],
            }
        ),
        encoding="utf-8",
    )
    clock = [BASE_MS]
    marks = {
        "BTCUSDT": Decimal("100000"),
        "ETHUSDT": Decimal("3000"),
        "SOLUSDT": Decimal("150"),
    }
    worker1 = ExecutionWorker(
        cfg,
        now=lambda: clock[0],
        initial_cash=Decimal("500"),
        filter_resolver=_btc100_filter_resolver,
    )
    assert worker1.portfolio_enabled and worker1.loaded_primary is not None
    assert worker1.loaded_primary.strategy_id == "DEF_3M_MOCK"

    app1 = create_app(cfg, now=lambda: clock[0], execution_worker=worker1)
    obs1 = app1.state.pilot.run_cycle(_make_frame(clock[0], marks), marks=marks)
    assert set(obs1.keys()) == {"DEF_3M_MOCK", "BAL_3M_MOCK"}
    assert worker1.engine.positions["ETHUSDT"] > ZERO
    assert worker1.engine.positions["SOLUSDT"] > ZERO
    assert worker1.engine.total_uncovered_protection_qty() == ZERO

    client1 = TestClient(app1)
    ops1 = client1.get("/v1/ops").json()["strategy_manifests"]
    strat_ids_1 = {(r["strategy_id"], r["observation_mode"]) for r in ops1}
    assert ("DEF_3M_MOCK", "SIMULATION") in strat_ids_1
    assert ("DEF_3M_MOCK", "SHADOW_OBSERVATION") in strat_ids_1
    assert ("BAL_3M_MOCK", "SHADOW_OBSERVATION") in strat_ids_1
    # Zero hardcoded R2.2 PILOT_PRIMARY="P" in manifest-driven mode!
    assert all(r["strategy_id"] != "P" for r in ops1)

    opps1 = client1.get("/v1/opportunities").json()["opportunities"]
    assert all(o["market_status"] != "EXECUTABLE" for o in opps1)
    assert any(
        o["strategy_id"] == "DEF_3M_MOCK" and o["observation_mode"] == "SIMULATION"
        for o in opps1
    )

    # Attempt hot-swap while positions are still open -> fail-closed!
    manifests_file.write_text(
        json.dumps(
            {
                "schema_version": ACTIVE_MANIFESTS_SCHEMA,
                "primary_manifest": str(m2_path),
                "shadow_manifests": [str(m2_path)],
                "shadow_tiers_usdt": ["500", "5000"],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(StrategyContractError, match="HOT_SWAP_REQUIRES_FLAT_POSITIONS"):
        ExecutionWorker(
            cfg,
            now=lambda: clock[0],
            initial_cash=Decimal("500"),
            filter_resolver=_btc100_filter_resolver,
        )

    # Flatten cleanly via REDUCE_ONLY command, then hot-swap purely via config (ZERO code changes).
    clock[0] += HOUR_MS
    flat_res = worker1.execute_command(
        command_id="flat-swap",
        idempotency_key="flat-swap-1",
        command_type="FLATTEN_REDUCE_ONLY",
        payload={"confirm": True},
    )
    assert flat_res["accepted"] is True and flat_res["flattened_positions"] == 2
    assert all(q == ZERO for q in worker1.engine.positions.values())

    clock[0] += HOUR_MS
    worker2 = ExecutionWorker(
        cfg,
        now=lambda: clock[0],
        initial_cash=Decimal("500"),
        filter_resolver=_btc100_filter_resolver,
    )
    assert worker2.loaded_primary is not None
    assert worker2.loaded_primary.strategy_id == "BAL_3M_MOCK"
    assert worker2.loaded_primary.spec_sha256 == m2.spec_sha256

    app2 = create_app(cfg, now=lambda: clock[0], execution_worker=worker2)
    app2.state.pilot.run_cycle(_make_frame(clock[0], marks, pub_suffix="3"), marks=marks)
    assert worker2.engine.positions["ETHUSDT"] < ZERO  # BAL_3M_MOCK shorts ETH (-0.40)
    assert worker2.engine.positions["SOLUSDT"] > ZERO  # BAL_3M_MOCK longs SOL (+0.60)

    ops2 = TestClient(app2).get("/v1/ops").json()["strategy_manifests"]
    strat_ids_2 = {(r["strategy_id"], r["observation_mode"]) for r in ops2}
    assert ("BAL_3M_MOCK", "SIMULATION") in strat_ids_2
    assert ("DEF_3M_MOCK", "SIMULATION") not in strat_ids_2
    assert m1.spec_sha256 != m2.spec_sha256


# ---------------------------------------------------------------------------
# 4. ROUND_FLOOR Honest Suppression at $500 BTC minNotional=$100 (0 Round-Up, 0 Carry)
# ---------------------------------------------------------------------------


def test_round_floor_honest_suppression_500_btc_min100_zero_carry(tmp_path: Path) -> None:
    m_path, _, _ = _write_mock_strategy(
        tmp_path / "btc_floor",
        strategy_id="BTC_FLOOR_TEST",
        plugin_filename="btc_floor.py",
        schedule=[
            {"BTCUSDT": "0.19"},  # $95 -> raw 0.00095 -> floor 0 (BELOW_MIN_QTY)
            {"BTCUSDT": "0.20"},  # $100 -> raw 0.001 -> $100 < $102 (BELOW_MIN_NOTIONAL_BUFFER)
            {"BTCUSDT": "0.20"},  # Repeat 1: must NOT accumulate residual from bars 1-2!
            {"BTCUSDT": "0.20"},  # Repeat 2: still suppressed!
            {"BTCUSDT": "0.20"},  # Repeat 3: still suppressed!
            {"BTCUSDT": "0.35"},  # At $50,000 -> $175 -> raw 0.0035 -> strict floor 0.003 (NOT 0.004!)
        ],
        symbols=("BTCUSDT",),
        execution_profile=ExecutionProfileSpecV2(
            deadband_abs=Decimal("0"),
            deadband_rel=Decimal("0"),
            min_notional_buffer=Decimal("1.02"),
        ),
    )
    loaded = ManifestLoader().load(m_path)
    rebalancer = PortfolioRebalancer(
        loaded,
        initial_cash=Decimal("500"),
        filter_resolver=_btc100_filter_resolver,
        start_ms=BASE_MS - HOUR_MS,
        impact_bps=ZERO,
    )

    # Bars 1..5 at BTC=$100,000 -> ALL suppressed, ZERO upward rounding, ZERO residual carry.
    for idx in range(5):
        t = BASE_MS + idx * HOUR_MS
        res = rebalancer.run_cycle(_make_frame(t, {"BTCUSDT": Decimal("100000")}))
        assert res.executed_orders == ()
        assert res.positions_after == {}
        assert len(res.suppressed) == 1
        sev = res.suppressed[0]
        assert sev.code == "UNFILLABLE_SUPPRESSED"
        assert sev.symbol == "BTCUSDT"
        assert sev.residual_carried is False
        if idx == 0:
            assert sev.reason == "BELOW_MIN_QTY"
            assert sev.floored_qty == ZERO
        else:
            assert sev.reason == "BELOW_MIN_NOTIONAL_BUFFER"
            assert sev.floored_qty == Decimal("0.001")
            assert sev.min_notional_floor_usdt == Decimal("102")
    assert rebalancer.suppressed_counts == {"BTCUSDT": 5}

    # Bar 6 at BTC=$50,000: target 0.35 * $500 = $175 -> raw 0.0035 -> STRICT ROUND_FLOOR = 0.003!
    res6 = rebalancer.run_cycle(_make_frame(BASE_MS + 5 * HOUR_MS, {"BTCUSDT": Decimal("50000")}))
    assert len(res6.executed_orders) == 1
    assert res6.executed_orders[0].qty == Decimal("0.003")  # NEVER rounds up to 0.004!
    assert res6.positions_after["BTCUSDT"] == Decimal("0.003")
    assert res6.uncovered_protection_qty == ZERO


# ---------------------------------------------------------------------------
# 5. Buffer Sensitivity: 1.02 (Live Default) vs 1.15
# ---------------------------------------------------------------------------


def test_min_notional_buffer_102_vs_115_behavior(tmp_path: Path) -> None:
    # At equity=$500, BTC=$55,000, weight=0.22 -> raw_notional=$110 -> raw_qty=0.002 -> floored=$110.
    # With minNotional=$100:
    #   - buffer=1.02 -> floor=$102 -> $110 >= $102 -> FILLS 0.002 BTC
    #   - buffer=1.15 -> floor=$115 -> $110 <  $115 -> UNFILLABLE_SUPPRESSED
    m102_path, _, _ = _write_mock_strategy(
        tmp_path / "buf102",
        strategy_id="BUF_102_TEST",
        plugin_filename="buf102.py",
        weights={"BTCUSDT": "0.22"},
        symbols=("BTCUSDT",),
        execution_profile=ExecutionProfileSpecV2(min_notional_buffer=Decimal("1.02")),
    )
    m115_path, _, _ = _write_mock_strategy(
        tmp_path / "buf115",
        strategy_id="BUF_115_TEST",
        plugin_filename="buf115.py",
        weights={"BTCUSDT": "0.22"},
        symbols=("BTCUSDT",),
        execution_profile=ExecutionProfileSpecV2(min_notional_buffer=Decimal("1.15")),
    )
    loader = ManifestLoader()
    reb_102 = PortfolioRebalancer(
        loader.load(m102_path),
        initial_cash=Decimal("500"),
        filter_resolver=_btc100_filter_resolver,
        start_ms=BASE_MS - HOUR_MS,
        impact_bps=ZERO,
    )
    reb_115 = PortfolioRebalancer(
        loader.load(m115_path),
        initial_cash=Decimal("500"),
        filter_resolver=_btc100_filter_resolver,
        start_ms=BASE_MS - HOUR_MS,
        impact_bps=ZERO,
    )
    frame = _make_frame(BASE_MS, {"BTCUSDT": Decimal("55000")})
    res_102 = reb_102.run_cycle(frame)
    res_115 = reb_115.run_cycle(frame)

    assert res_102.suppressed == ()
    assert res_102.positions_after["BTCUSDT"] == Decimal("0.002")
    assert res_102.uncovered_protection_qty == ZERO

    assert res_115.positions_after == {}
    assert res_115.executed_orders == ()
    assert len(res_115.suppressed) == 1
    assert res_115.suppressed[0].reason == "BELOW_MIN_NOTIONAL_BUFFER"
    assert res_115.suppressed[0].min_notional_floor_usdt == Decimal("115")


# ---------------------------------------------------------------------------
# 6. Zero-Tolerance Leverage Caps (<= 1.85 Gross, <= 0.95 Leg)
# ---------------------------------------------------------------------------


def test_zero_tolerance_gross_and_leg_leverage_caps(tmp_path: Path) -> None:
    m_path, _, manifest = _write_mock_strategy(
        tmp_path / "lev_cap",
        strategy_id="LEV_CAP_TEST",
        plugin_filename="lev_cap.py",
        weights={"ETHUSDT": "0.95", "SOLUSDT": "0.90"},  # Gross = 1.85 exactly
        symbols=("ETHUSDT", "SOLUSDT"),
        execution_profile=ExecutionProfileSpecV2(
            max_gross_leverage=Decimal("1.85"),
            max_leg_leverage=Decimal("0.95"),
        ),
    )
    loaded = ManifestLoader().load(m_path)
    reb = PortfolioRebalancer(
        loaded,
        initial_cash=Decimal("5000"),
        filter_resolver=_btc100_filter_resolver,
        start_ms=BASE_MS - HOUR_MS,
        impact_bps=ZERO,
    )
    marks = {"ETHUSDT": Decimal("3000"), "SOLUSDT": Decimal("150")}
    res = reb.run_cycle(_make_frame(BASE_MS, marks))
    assert res.gross_leverage_after <= Decimal("1.85")
    assert res.max_leg_leverage_after <= Decimal("0.95")

    # Reject a decision breaching 1.85 gross (even if decision tried max_gross_leverage=1.95).
    bad_gross = PortfolioTargetDecisionV2(
        strategy_id=manifest.strategy_id,
        strategy_version=manifest.strategy_version,
        spec_sha256=manifest.spec_sha256,
        decision_ms=BASE_MS + HOUR_MS,
        target_weights={"ETHUSDT": Decimal("0.95"), "SOLUSDT": Decimal("0.91")},
        max_gross_leverage=Decimal("1.95"),
        max_leg_leverage=Decimal("0.95"),
    )
    with pytest.raises(StrategyContractError, match="GROSS_LEVERAGE_CAP_BREACH"):
        reb.rebalance_decision(bad_gross, marks=marks)

    # Reject a decision breaching 0.95 leg.
    bad_leg = PortfolioTargetDecisionV2(
        strategy_id=manifest.strategy_id,
        strategy_version=manifest.strategy_version,
        spec_sha256=manifest.spec_sha256,
        decision_ms=BASE_MS + HOUR_MS,
        target_weights={"ETHUSDT": Decimal("0.96"), "SOLUSDT": Decimal("0")},
        max_gross_leverage=Decimal("1.85"),
        max_leg_leverage=Decimal("1.00"),
    )
    with pytest.raises(StrategyContractError, match="LEG_LEVERAGE_CAP_BREACH"):
        reb.rebalance_decision(bad_leg, marks=marks)


# ---------------------------------------------------------------------------
# 7. Shrink & Direction Flip REDUCE_ONLY-First Ordering
# ---------------------------------------------------------------------------


def test_shrink_and_direction_flip_reduce_only_first_ordering(tmp_path: Path) -> None:
    m_path, _, _ = _write_mock_strategy(
        tmp_path / "flip_test",
        strategy_id="FLIP_ORDER_TEST",
        plugin_filename="flip.py",
        schedule=[
            {"ETHUSDT": "0.60"},   # Open LONG 0.60
            {"ETHUSDT": "0.30"},   # Shrink LONG 0.60 -> 0.30 (REDUCE_ONLY EXIT + atomic SL shrink)
            {"ETHUSDT": "-0.50"},  # Flip LONG 0.30 -> SHORT -0.50 (REDUCE_ONLY EXIT FIRST, then SHORT ENTRY)
        ],
        symbols=("ETHUSDT",),
        execution_profile=ExecutionProfileSpecV2(
            deadband_abs=Decimal("0"),
            deadband_rel=Decimal("0"),
        ),
    )
    reb = PortfolioRebalancer(
        ManifestLoader().load(m_path),
        initial_cash=Decimal("1000"),
        filter_resolver=_btc100_filter_resolver,
        start_ms=BASE_MS - HOUR_MS,
        impact_bps=ZERO,
    )
    marks = {"ETHUSDT": Decimal("3000")}

    # Cycle 1: Open LONG 0.200 ETH ($600)
    r1 = reb.run_cycle(_make_frame(BASE_MS, marks))
    assert r1.positions_after["ETHUSDT"] == Decimal("0.200")
    assert len(r1.executed_orders) == 1 and r1.executed_orders[0].intent_kind == IntentKind.ENTRY
    assert r1.uncovered_protection_qty == ZERO

    # Cycle 2: Shrink LONG 0.200 -> strict ROUND_FLOOR(0.30 * 999.70 / 3000) = 0.099 ETH (never rounds up!)
    r2 = reb.run_cycle(_make_frame(BASE_MS + HOUR_MS, marks))
    assert len(r2.executed_orders) == 1
    assert r2.executed_orders[0].phase == "REDUCE_ONLY_EXIT"
    assert r2.executed_orders[0].intent_kind == IntentKind.EXIT
    assert r2.executed_orders[0].reduce_only is True
    assert r2.executed_orders[0].side == -1
    assert r2.positions_after["ETHUSDT"] == Decimal("0.099")
    assert r2.protective_stop_actions[0].action == "REPLACED"
    assert r2.protective_stop_actions[0].qty == Decimal("0.099")
    assert r2.uncovered_protection_qty == ZERO

    # Cycle 3: Flip LONG 0.099 -> SHORT -0.166 ETH: REDUCE_ONLY EXIT MUST precede opposite ENTRY!
    r3 = reb.run_cycle(_make_frame(BASE_MS + 2 * HOUR_MS, marks))
    assert len(r3.executed_orders) == 2
    exit_ord, entry_ord = r3.executed_orders
    assert exit_ord.phase == "REDUCE_ONLY_EXIT"
    assert exit_ord.intent_kind == IntentKind.EXIT
    assert exit_ord.reduce_only is True
    assert exit_ord.side == -1
    assert exit_ord.qty == Decimal("0.099")

    assert entry_ord.phase == "ENTRY"
    assert entry_ord.intent_kind == IntentKind.ENTRY
    assert entry_ord.reduce_only is False
    assert entry_ord.side == -1
    assert entry_ord.qty == Decimal("0.166")
    assert r3.positions_after["ETHUSDT"] == Decimal("-0.166")
    assert r3.uncovered_protection_qty == ZERO

    # Verify strict ledger timestamp ordering: EXIT fill strictly precedes opposite ENTRY submit.
    exit_fill = next(f for f in reb.engine.ledger.fill_events if f.client_order_id == exit_ord.client_order_id)
    entry_fill = next(f for f in reb.engine.ledger.fill_events if f.client_order_id == entry_ord.client_order_id)
    assert exit_fill.fill_ns < entry_fill.fill_ns
    assert reb.engine.ledger.verify_event_ordering()["local_processing_monotonic"] is True


# ---------------------------------------------------------------------------
# 8. Atomic Catastrophe Algo-SL Placement/Replacement, Non-Loosening & EXEC-05
# ---------------------------------------------------------------------------


class _RecordingFaultVenue(SimulatedTakerVenue):
    """Venue wrapper recording exact submit/cancel order and optionally rejecting protective stops."""

    def __init__(self, *, initial_cash: Decimal, impact_bps: Decimal = ZERO) -> None:
        super().__init__(initial_cash=initial_cash, impact_bps=impact_bps)
        self.call_log: list[tuple[str, str, str, Decimal | None]] = []
        self.reject_next_protective_stop: bool = False

    def submit_order(
        self,
        request: SinkOrderRequest,
        *,
        ref_px: Decimal,
        filter_spec: EffectiveFilterSpec,
        now_ms: int,
    ) -> VenueOrderResult:
        if request.intent_kind == IntentKind.PROTECTIVE_STOP and self.reject_next_protective_stop:
            self.reject_next_protective_stop = False
            self.call_log.append(("REJECT_STOP", request.client_order_id, request.symbol, request.stop_price))
            return VenueOrderResult(
                accepted=False,
                order_state=OrderState.REJECTED,
                reject_reason="SIMULATED_STOP_REJECT",
            )
        res = super().submit_order(request, ref_px=ref_px, filter_spec=filter_spec, now_ms=now_ms)
        self.call_log.append(
            (f"SUBMIT_{request.intent_kind.value}", request.client_order_id, request.symbol, request.stop_price)
        )
        return res

    def cancel_order(
        self,
        client_order_id: str,
        *,
        symbol: str,
        is_algo: bool,
        now_ms: int,
    ) -> bool:
        self.call_log.append(("CANCEL_STOP" if is_algo else "CANCEL", client_order_id, symbol, None))
        return super().cancel_order(client_order_id, symbol=symbol, is_algo=is_algo, now_ms=now_ms)


def test_atomic_catastrophe_stop_non_loosening_and_exec05_rejection_safety(tmp_path: Path) -> None:
    m_path, _, _ = _write_mock_strategy(
        tmp_path / "sl_test",
        strategy_id="SL_EXEC05_TEST",
        plugin_filename="sl_exec05.py",
        schedule=[
            {"ETHUSDT": "0.50"},  # Bar 1: open LONG at $3000 -> stop = $2550 (-15%)
            {"ETHUSDT": "0.50"},  # Bar 2: price rises to $3600 (deadband hold) -> F1 retains $2550 (no ratcheting!)
            {"ETHUSDT": "0.70"},  # Bar 3: add LONG -> atomic place-before-cancel replacement preserving $2550!
            {"ETHUSDT": "0.95"},  # Bar 4: add LONG while venue rejects stop -> preserve old SL + F4 emergency reduce!
        ],
        symbols=("ETHUSDT",),
        execution_profile=ExecutionProfileSpecV2(deadband_abs=Decimal("0.08"), deadband_rel=Decimal("0.15")),
        catastrophe_stop=CatastropheStopSpecV2(floor_pct=Decimal("0.15"), atr_24h_mult=Decimal("0")),
    )
    venue = _RecordingFaultVenue(initial_cash=Decimal("2000"), impact_bps=ZERO)
    reb = PortfolioRebalancer(
        ManifestLoader().load(m_path),
        venue=venue,
        initial_cash=Decimal("2000"),
        filter_resolver=_btc100_filter_resolver,
        start_ms=BASE_MS - HOUR_MS,
        impact_bps=ZERO,
    )

    # Bar 1: Open LONG at $3,000 -> stop = 3000 * 0.85 = $2,550
    r1 = reb.run_cycle(_make_frame(BASE_MS, {"ETHUSDT": Decimal("3000")}))
    assert r1.uncovered_protection_qty == ZERO
    sl1 = r1.protective_stop_actions[0]
    assert sl1.action == "PLACED" and sl1.stop_px == Decimal("2550")
    sl1_cid = sl1.new_client_order_id
    assert sl1_cid is not None

    # Bar 2: Price rises to $3,600 (unchanged hold) -> F1 non-ratcheting retains $2,550 untouched!
    venue.call_log.clear()
    r2 = reb.run_cycle(_make_frame(BASE_MS + HOUR_MS, {"ETHUSDT": Decimal("3600")}))
    assert r2.uncovered_protection_qty == ZERO
    sl2 = r2.protective_stop_actions[0]
    assert sl2.action == "RETAINED"
    assert sl2.old_client_order_id == sl1_cid
    assert sl2.stop_px == Decimal("2550")
    assert venue.call_log == []  # Zero churn, confirmed stop retained!

    # Bar 3: Add LONG at $3,200 -> atomic place-before-cancel replacement preserving non-loosening $2,550!
    venue.call_log.clear()
    r3 = reb.run_cycle(_make_frame(BASE_MS + 2 * HOUR_MS, {"ETHUSDT": Decimal("3200")}))
    assert r3.uncovered_protection_qty == ZERO
    sl3 = r3.protective_stop_actions[0]
    assert sl3.action == "REPLACED"
    assert sl3.old_client_order_id == sl1_cid
    assert sl3.stop_px == Decimal("2550")
    submit_idx = next(
        i for i, row in enumerate(venue.call_log)
        if row[0] == "SUBMIT_PROTECTIVE_STOP" and row[1] == sl3.new_client_order_id
    )
    cancel_idx = next(
        i for i, row in enumerate(venue.call_log)
        if row[0] == "CANCEL_STOP" and row[1] == sl1_cid
    )
    assert submit_idx < cancel_idx  # Place-before-cancel atomic replacement verified!

    # Bar 4: Venue persistently rejects replacement stop during add ->
    # OLD stop preserved, F4 reports REPLACEMENT_REJECTED_OLD_INSUFFICIENT + EMERGENCY_REDUCE covers gap!
    sl3_cid = sl3.new_client_order_id
    assert sl3_cid is not None
    venue.call_log.clear()
    orig_submit = venue.submit_order

    def _always_reject_stop(request, **kw):
        if request.intent_kind == IntentKind.PROTECTIVE_STOP:
            venue.call_log.append(("REJECT_STOP", request.client_order_id, request.symbol, request.stop_price))
            return VenueOrderResult(
                accepted=False,
                order_state=OrderState.REJECTED,
                reject_reason="SIMULATED_STOP_REJECT",
            )
        return orig_submit(request, **kw)

    venue.submit_order = _always_reject_stop  # type: ignore[method-assign]
    r4 = reb.run_cycle(_make_frame(BASE_MS + 3 * HOUR_MS, {"ETHUSDT": Decimal("3300")}))
    assert r4.protective_stop_actions[0].action == "REPLACEMENT_REJECTED_OLD_INSUFFICIENT"
    assert r4.protective_stop_actions[0].old_client_order_id == sl3_cid
    assert sl3_cid in venue.open_orders  # Old active Algo-SL was NEVER canceled!
    assert all(row[0] != "CANCEL_STOP" for row in venue.call_log)
    assert r4.uncovered_protection_qty == ZERO
    assert reb.engine.account_state == AccountState.REDUCE_ONLY
    assert any(ev["kind"] == IntentKind.EMERGENCY_REDUCE.value for ev in reb.engine.emergency_intents)


# ---------------------------------------------------------------------------
# 9. Forced Crash / Restart EXEC-08 0-Diff Recovery (JSONL + SQLite Worker)
# ---------------------------------------------------------------------------


def test_forced_crash_restart_exec08_zero_diff_standalone_and_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    m_path, _, _ = _write_mock_strategy(
        tmp_path / "crash_strat",
        strategy_id="CRASH_RECOVER_TEST",
        plugin_filename="crash_strat.py",
        schedule=[
            {"ETHUSDT": "0.50", "SOLUSDT": "0.40"},
            {"ETHUSDT": "0.35", "SOLUSDT": "-0.30"},
            {"ETHUSDT": "0.35", "SOLUSDT": "-0.30"},
        ],
        symbols=("ETHUSDT", "SOLUSDT"),
        execution_profile=ExecutionProfileSpecV2(deadband_abs=Decimal("0"), deadband_rel=Decimal("0")),
    )
    loaded = ManifestLoader().load(m_path)
    marks = {"ETHUSDT": Decimal("3000"), "SOLUSDT": Decimal("150")}

    # --- Part A: Standalone PortfolioRebalancer + JSONL ledger + surviving venue ---
    ckpt_path = tmp_path / "standalone/rebalancer.json"
    jsonl_path = tmp_path / "standalone/ledger.jsonl"
    surviving_venue = SimulatedTakerVenue(initial_cash=Decimal("1000"), impact_bps=Decimal("2"))
    reb1 = PortfolioRebalancer(
        loaded,
        venue=surviving_venue,
        initial_cash=Decimal("1000"),
        filter_resolver=_btc100_filter_resolver,
        start_ms=BASE_MS - HOUR_MS,
        impact_bps=Decimal("2"),
        ledger_jsonl_path=jsonl_path,
    )
    r1 = reb1.run_cycle(_make_frame(BASE_MS, marks))
    reb1.save_checkpoint(ckpt_path, ledger_jsonl_path=jsonl_path)
    assert reb1.state is not None and reb1.state.symbol == PORTFOLIO_STATE_SYMBOL
    pre_cash = reb1.engine.cash
    pre_positions = dict(reb1.engine.positions)
    pre_state_sha = reb1.state.state_sha256

    # Simulate abrupt process crash -> fresh rebalancer restored strictly from disk files!
    reb_restarted = PortfolioRebalancer.restore_from_files(
        loaded,
        checkpoint_path=ckpt_path,
        ledger_jsonl_path=jsonl_path,
        venue=surviving_venue,
        filter_resolver=_btc100_filter_resolver,
        impact_bps=Decimal("2"),
    )
    obs_snap = surviving_venue.query_account_snapshot(checkpoint_ns=(BASE_MS + 1_000) * NS_PER_MS)
    rec = reb_restarted.engine.run_restart_recovery(obs_snap)
    assert rec.zero_diff is True
    assert rec.final_account_state == AccountState.READY
    assert rec.uncovered_protection_qty == ZERO
    assert reb_restarted.engine.cash == pre_cash
    assert reb_restarted.engine.positions == pre_positions
    assert reb_restarted.state is not None
    assert reb_restarted.state.symbol == PORTFOLIO_STATE_SYMBOL
    assert reb_restarted.state.state_sha256 == pre_state_sha
    assert reb_restarted.engine.ledger.verify_event_ordering()["local_processing_monotonic"] is True

    # Continue seamlessly after crash recovery!
    r2 = reb_restarted.run_cycle(_make_frame(BASE_MS + HOUR_MS, marks))
    assert r2.uncovered_protection_qty == ZERO
    assert r2.positions_after["SOLUSDT"] < ZERO
    assert r1.state_sha256 != r2.state_sha256

    # --- Part B: ExecutionWorker SQLite atomic commit fault + forced crash/restart ---
    clock = [BASE_MS]
    cfg = Config(tmp_path / "worker_state", trade_mode="SIMULATION")
    worker = ExecutionWorker(
        cfg,
        primary_manifest=m_path,
        now=lambda: clock[0],
        initial_cash=Decimal("500"),
        filter_resolver=_btc100_filter_resolver,
    )
    # Verify DELETE journal mode on execution DB.
    with sqlite3.connect(cfg.execution_db) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "delete"

    worker.run_portfolio_cycle(_make_frame(clock[0], marks), marks=marks)
    committed_cash = worker.engine.cash
    committed_positions = dict(worker.engine.positions)
    committed_state_sha = worker.rebalancer.state.state_sha256

    # Inject mid-commit persistence failure -> worker must quarantine and recover cleanly to committed state!
    clock[0] += HOUR_MS

    def _boom(*args, **kwargs):
        raise OSError("simulated disk full during commit")

    with monkeypatch.context() as mp:
        mp.setattr(worker.store, "save_worker_state", _boom)
        with pytest.raises(OSError, match="simulated disk full"):
            worker.run_portfolio_cycle(_make_frame(clock[0], marks), marks=marks)
    assert worker.persistence_uncertain is True

    rec_w = worker.recover_on_restart()
    assert rec_w.zero_diff is True
    assert worker.persistence_uncertain is False
    assert worker.engine.cash == committed_cash
    assert worker.engine.positions == committed_positions
    assert worker.rebalancer.state.state_sha256 == committed_state_sha

    # Cold process restart into brand-new ExecutionWorker instance -> 0-diff EXEC-08 recovery!
    fresh_worker = ExecutionWorker(
        cfg,
        primary_manifest=m_path,
        now=lambda: clock[0],
        initial_cash=Decimal("500"),
        filter_resolver=_btc100_filter_resolver,
    )
    assert fresh_worker.engine.cash == committed_cash
    assert fresh_worker.engine.positions == committed_positions
    assert fresh_worker.engine.total_uncovered_protection_qty() == ZERO
    assert fresh_worker.rebalancer is not None
    assert fresh_worker.rebalancer.state is not None
    assert fresh_worker.rebalancer.state.symbol == PORTFOLIO_STATE_SYMBOL
    assert fresh_worker.rebalancer.state.state_sha256 == committed_state_sha
    assert fresh_worker.engine.account_state == AccountState.READY


# ---------------------------------------------------------------------------
# 10. Multi-Tier Shadow ($500/$1k/$2k/$5k) + /v1/attribution 4-Way Decomposition
# ---------------------------------------------------------------------------


def test_multi_tier_shadow_and_v1_attribution_four_way_decomposition(tmp_path: Path) -> None:
    # Strategy allocates 20% BTC + 40% ETH + 20% SOL.
    # At $500 capital and BTC=$100,000 (minNotional=$100 * 1.02 = $102):
    #   - $500 Live & Shadow $500 suppress BTC (UNFILLABLE_SUPPRESSED) while filling ETH & SOL.
    #   - Shadow $1,000 / $2,000 / $5,000 fill ALL 3 legs including BTC!
    # Then BTC rallies +10% ($100,000 -> $110,000) and incurs a funding settlement,
    # while Live ($500) also experiences higher taker impact (6 bps vs Shadow 2 bps).
    m_path, _, _ = _write_mock_strategy(
        tmp_path / "attr_strat",
        strategy_id="DEF_3M_ATTR_TEST",
        plugin_filename="def3m_attr.py",
        weights={"BTCUSDT": "0.20", "ETHUSDT": "0.40", "SOLUSDT": "0.20"},
        symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        execution_profile=ExecutionProfileSpecV2(
            deadband_abs=Decimal("0.01"),
            deadband_rel=Decimal("0.12"),
            min_notional_buffer=Decimal("1.02"),
        ),
    )
    state_root = tmp_path / "attr_state"
    manifests_file = state_root / ACTIVE_MANIFESTS_RELPATH
    manifests_file.parent.mkdir(parents=True, exist_ok=True)
    manifests_file.write_text(
        json.dumps(
            {
                "schema_version": ACTIVE_MANIFESTS_SCHEMA,
                "primary_manifest": str(m_path),
                "shadow_manifests": [str(m_path)],
                "shadow_tiers_usdt": ["500", "1000", "2000", "5000"],
            }
        ),
        encoding="utf-8",
    )

    clock = [BASE_MS]
    cfg = Config(state_root, trade_mode="SIMULATION")
    worker = ExecutionWorker(
        cfg,
        now=lambda: clock[0],
        initial_cash=Decimal("500"),
        filter_resolver=_btc100_filter_resolver,
        rebalance_impact_bps=Decimal("6.0"),  # Distinct slippage vs Shadow default 2.0 bps
    )
    runtime = PilotRuntime(cfg, worker, filter_resolver=_btc100_filter_resolver)

    # Cycle 1: Entry at BTC=$100,000, ETH=$3,000, SOL=$150
    marks_1 = {
        "BTCUSDT": Decimal("100000"),
        "ETHUSDT": Decimal("3000"),
        "SOLUSDT": Decimal("150"),
    }
    obs_1 = runtime.run_cycle(_make_frame(clock[0], marks_1, pub_suffix="a"), marks=marks_1)
    rec_1 = obs_1["DEF_3M_ATTR_TEST"]
    assert set(rec_1.tier_snapshots.keys()) == {"500", "1000", "2000", "5000"}
    # Shadow $500 suppressed BTC; Shadow $1k/$2k/$5k filled BTC!
    assert rec_1.tier_snapshots["500"].suppressed_by_symbol == {"BTCUSDT": 1}
    assert "BTCUSDT" not in rec_1.tier_snapshots["500"].positions
    assert Decimal(rec_1.tier_snapshots["5000"].positions["BTCUSDT"]) == Decimal("0.01")
    assert Decimal(rec_1.tier_snapshots["2000"].positions["BTCUSDT"]) == Decimal("0.004")
    assert Decimal(rec_1.tier_snapshots["1000"].positions["BTCUSDT"]) == Decimal("0.002")
    assert "BTCUSDT" not in worker.engine.positions or worker.engine.positions["BTCUSDT"] == ZERO

    # Hard isolation: PortfolioShadowLaneV2 cannot submit to Layer 3.
    with pytest.raises(ShadowIsolationError, match="L4_SHADOW_CANNOT_SUBMIT_TO_LAYER3"):
        runtime.portfolio_lane.submit_to_layer3()

    # Verify scorecard SQLite stays in DELETE journal mode.
    with sqlite3.connect(cfg.domain("prospective_scorecard")) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "delete"

    # Simulate restart of BOTH shadow lane AND worker before Cycle 2!
    clock[0] += HOUR_MS
    worker_restarted = ExecutionWorker(
        cfg,
        now=lambda: clock[0],
        initial_cash=Decimal("500"),
        filter_resolver=_btc100_filter_resolver,
        rebalance_impact_bps=Decimal("6.0"),
    )
    runtime_restarted = PilotRuntime(
        cfg, worker_restarted, filter_resolver=_btc100_filter_resolver
    )

    # Cycle 2: BTC rallies +10% ($110,000) + funding settlement on BTC & ETH.
    marks_2 = {
        "BTCUSDT": Decimal("110000"),
        "ETHUSDT": Decimal("3000"),
        "SOLUSDT": Decimal("150"),
    }
    funding = (
        (clock[0], "BTCUSDT", Decimal("0.0005"), Decimal("110000")),
        (clock[0], "ETHUSDT", Decimal("0.0002"), Decimal("3000")),
    )
    runtime_restarted.run_cycle(
        _make_frame(clock[0], marks_2, pub_suffix="b"),
        marks=marks_2,
        funding=funding,
    )

    # Idempotent replay check on shadow lane: exact same frame returns identical observation_id without error!
    fresh_lane = PortfolioShadowLaneV2(
        cfg.domain("prospective_scorecard"),
        capital_tiers_usdt=(Decimal("500"), Decimal("1000"), Decimal("2000"), Decimal("5000")),
        filter_resolver=_btc100_filter_resolver,
    )
    fresh_lane.register(ManifestLoader().load(m_path))
    replay = fresh_lane.run_cycle(_make_frame(clock[0], marks_2, pub_suffix="b"), marks=marks_2)
    assert len(replay) == 1 and replay[0].cycle_ms == clock[0]

    # Query GET /v1/attribution and verify full 4-way decomposition & conservation!
    app = create_app(cfg, now=lambda: clock[0], execution_worker=worker_restarted)
    client = TestClient(app)
    resp = client.get("/v1/attribution")
    assert resp.status_code == 200
    body = resp.json()
    _assert_no_floats(body)

    four_way = body["daily_portfolio_attribution"]
    assert four_way == body["components"]["portfolio_four_way_attribution"]
    assert four_way["status"] == "AVAILABLE"
    assert four_way["live_source"] == "EXECUTION_WORKER"
    assert four_way["live_tier_usdt"] == "500"
    assert four_way["primary_reference_tier_usdt"] == "5000"
    assert set(four_way["shadow_tiers_summary"].keys()) == {"500", "1000", "2000", "5000"}
    assert len(four_way["days"]) == 1

    day = four_way["days"][0]
    assert day["utc_day"] == BASE_MS // DAY_MS
    assert day["strategy_id"] == "DEF_3M_ATTR_TEST"
    assert day["conservation_passed"] is True
    assert day["conservation_residual_bps"] == "0"

    # (1) Signal parity: 100% identical PortfolioTargetDecisionV2 across Live & Shadow!
    sp = day["signal_parity"]
    assert sp["matched_cycles"] == 2
    assert sp["mismatched_cycles"] == 0
    assert sp["parity_ratio"] == "1"
    assert sp["return_diff_bps"] == "0"

    # (2) Min-notional lot gap: BTC suppressed on $500, filled on $5,000 -> negative lot gap on BTC +10% rally!
    lot = day["min_notional_lot_gap"]
    assert lot["live_unfillable_suppressed_total"] >= 1
    assert lot["unfillable_suppressed_by_symbol"]["BTCUSDT"] >= 1
    assert lot["shadow_unfillable_suppressed_total"] == 0
    assert Decimal(lot["return_diff_bps"]) < ZERO  # Missed BTC +10% rally (~ -200 bps)

    # (3) Slippage & fee diff: Live had 6 bps impact vs Shadow 2 bps -> non-zero negative slippage diff!
    sf = day["slippage_and_fee_diff"]
    assert Decimal(sf["slippage_diff_bps"]) < ZERO
    assert Decimal(sf["return_diff_bps"]) == (
        Decimal(sf["fee_diff_bps"]) + Decimal(sf["slippage_diff_bps"])
    )

    # (4) Funding & restart diff: Shadow $5,000 paid BTC funding whereas Live $500 did not -> positive funding diff!
    fr = day["funding_and_restart_diff"]
    assert Decimal(fr["funding_diff_bps"]) > ZERO
    assert fr["live_restart_count"] == 1
    assert Decimal(fr["restart_diff_bps"]) == ZERO

    # Verify exact 4-way additive identity across ALL reference tiers ($5,000, $2,000, $1,000)!
    for ref_tier in ("5000", "2000", "1000"):
        comp = day["comparisons_by_tier"][ref_tier]
        assert comp["conservation_passed"] is True
        assert comp["conservation_residual_bps"] == "0"
        s = (
            Decimal(comp["signal_parity"]["return_diff_bps"])
            + Decimal(comp["min_notional_lot_gap"]["return_diff_bps"])
            + Decimal(comp["slippage_and_fee_diff"]["return_diff_bps"])
            + Decimal(comp["funding_and_restart_diff"]["return_diff_bps"])
        )
        assert s == Decimal(comp["total_return_diff_bps"])

    # Query with explicit ?reference_tier=2000 & ?symbol=BTCUSDT filter.
    resp_2k = client.get("/v1/attribution?reference_tier=2000&symbol=BTCUSDT")
    assert resp_2k.status_code == 200
    fw_2k = resp_2k.json()["daily_portfolio_attribution"]
    assert fw_2k["primary_reference_tier_usdt"] == "2000"
    assert fw_2k["days"][0]["reference_tier_usdt"] == "2000"
    assert set(fw_2k["days"][0]["min_notional_lot_gap"]["unfillable_suppressed_by_symbol"].keys()) == {"BTCUSDT"}


def test_dotted_module_loading_and_flip_to_unfillable_closes_opposite(tmp_path: Path) -> None:
    # Dotted module under search_dirs loads cleanly and still rejects tampered artifact_sha256.
    pkg_dir = tmp_path / "pkg_root/custom_plugins"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    mod_file = pkg_dir / "dotted_strat.py"
    mod_file.write_text(_MOCK_PLUGIN_SOURCE, encoding="utf-8")
    art_sha = compute_file_sha256(mod_file)
    manifest = CandidateManifestV2.build(
        strategy_id="DOTTED_MOD_TEST",
        strategy_version="1.0.0",
        plugin_module="custom_plugins.dotted_strat",
        plugin_class="PortfolioPlugin",
        symbols=("BTCUSDT",),
        warmup_bars={"1h": 24},
        parameters={
            "schedule": [
                {"BTCUSDT": "0.35"},   # At $50,000 on $500 -> fills LONG 0.003 BTC ($150 >= $102)
                {"BTCUSDT": "-0.15"},  # Flip to SHORT -0.15 ($75 < $102): MUST close LONG & suppress SHORT!
            ]
        },
        execution_profile=ExecutionProfileSpecV2(
            deadband_abs=Decimal("0"),
            deadband_rel=Decimal("0"),
            min_notional_buffer=Decimal("1.02"),
        ),
        artifact_sha256=art_sha,
    )
    loader = ManifestLoader(search_dirs=(tmp_path / "pkg_root",))
    loaded = loader.load(manifest)
    assert loaded.artifact_path == mod_file.resolve()

    reb = PortfolioRebalancer(
        loaded,
        initial_cash=Decimal("500"),
        filter_resolver=_btc100_filter_resolver,
        start_ms=BASE_MS - HOUR_MS,
        impact_bps=ZERO,
    )
    r1 = reb.run_cycle(_make_frame(BASE_MS, {"BTCUSDT": Decimal("50000")}))
    assert r1.positions_after["BTCUSDT"] == Decimal("0.003")
    assert r1.uncovered_protection_qty == ZERO

    # Cycle 2: Direction flip where opposite SHORT target ($75) is unfillable ->
    # closes existing LONG via REDUCE_ONLY EXIT, cancels old stop, suppresses opposite SHORT ENTRY!
    r2 = reb.run_cycle(_make_frame(BASE_MS + HOUR_MS, {"BTCUSDT": Decimal("50000")}))
    assert len(r2.executed_orders) == 1
    assert r2.executed_orders[0].phase == "REDUCE_ONLY_EXIT"
    assert r2.executed_orders[0].reduce_only is True
    assert r2.executed_orders[0].qty == Decimal("0.003")
    assert r2.positions_after == {}
    assert len(r2.suppressed) == 1
    assert r2.suppressed[0].action == "CLOSE_OPPOSITE_AND_SUPPRESS_ENTRY"
    assert r2.suppressed[0].residual_carried is False
    assert r2.protective_stop_actions[0].action == "CANCELED"
    assert r2.uncovered_protection_qty == ZERO

    # Tamper dotted module -> fail closed before reload.
    mod_file.write_text(_MOCK_PLUGIN_SOURCE + "\n# modified\n", encoding="utf-8")
    with pytest.raises(ManifestLoadError, match="ARTIFACT_SHA256_MISMATCH"):
        loader.load(manifest)


# ---------------------------------------------------------------------------
# 11. Phase A Adversarial Regressions & Seam Fix 2 Backend Key Alignment
# ---------------------------------------------------------------------------


class _PartialExitFaultVenue(SimulatedTakerVenue):
    """Venue that optionally fills only 50% of REDUCE_ONLY_EXIT or fails stop cancel."""

    def __init__(self, *, initial_cash: Decimal, impact_bps: Decimal = ZERO) -> None:
        super().__init__(initial_cash=initial_cash, impact_bps=impact_bps)
        self.partial_exit_fraction: Decimal | None = None
        self.fail_stop_cancel: bool = False

    def submit_order(
        self,
        request: SinkOrderRequest,
        *,
        ref_px: Decimal,
        filter_spec: EffectiveFilterSpec,
        now_ms: int,
    ) -> VenueOrderResult:
        if request.intent_kind == IntentKind.EXIT and self.partial_exit_fraction is not None:
            fill_qty = request.qty * self.partial_exit_fraction
            self._fill_seq += 1
            from quant_core.execution_kernel import LiquidityRole, ObservedFillRecord

            fee_usdt = fill_qty * ref_px * filter_spec.taker_fee_bps / Decimal("10000")
            fill_ns = request.submit_ns + 200
            rec = ObservedFillRecord(
                fill_id=f"pfill:{request.client_order_id}:{now_ms}:{self._fill_seq}",
                client_order_id=request.client_order_id,
                symbol=request.symbol,
                side=request.side,
                fill_ns=fill_ns,
                fill_px=ref_px,
                fill_qty=fill_qty,
                aggressor_side=request.side,
                liquidity_role=LiquidityRole.TAKER,
                fee_amount=fee_usdt,
                fee_asset="USDT",
                fee_usdt=fee_usdt,
                arrival_mid=ref_px,
                reference_px=ref_px,
                exchange_event_ns=fill_ns,
                receive_ns=fill_ns,
            )
            signed_delta = Decimal(request.side) * fill_qty
            self.positions[request.symbol] = self.positions.get(request.symbol, ZERO) + signed_delta
            self.cash -= signed_delta * ref_px + fee_usdt
            self.total_fees_usdt += fee_usdt
            self.fills.append(rec)
            return VenueOrderResult(
                accepted=True,
                order_state=OrderState.ACKNOWLEDGED,
                fills=(rec,),
                exchange_event_ns=request.submit_ns + 100,
            )
        return super().submit_order(request, ref_px=ref_px, filter_spec=filter_spec, now_ms=now_ms)

    def cancel_order(
        self,
        client_order_id: str,
        *,
        symbol: str,
        is_algo: bool,
        now_ms: int,
    ) -> bool:
        if is_algo and self.fail_stop_cancel:
            return False
        return super().cancel_order(client_order_id, symbol=symbol, is_algo=is_algo, now_ms=now_ms)


def test_phase_a_regressions_partial_flip_gross_drift_shadow_rollback_and_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. P1: Direction flip when Phase-1 REDUCE_ONLY_EXIT only partially fills AND mark gaps past old stop!
    m_flip, _, _ = _write_mock_strategy(
        tmp_path / "flip_partial",
        strategy_id="FLIP_PARTIAL_REG",
        plugin_filename="flip_partial.py",
        schedule=[
            {"ETHUSDT": "0.60"},   # Open LONG 1.50 ETH at $2000 (equity=$5000, stop=$1700)
            {"ETHUSDT": "-0.60"},  # Flip to SHORT while mark gaps to $1600 (< $1700) & EXIT only fills 50%!
        ],
        symbols=("ETHUSDT",),
        execution_profile=ExecutionProfileSpecV2(deadband_abs=Decimal("0"), deadband_rel=Decimal("0")),
        catastrophe_stop=CatastropheStopSpecV2(floor_pct=Decimal("0.15"), atr_24h_mult=Decimal("0")),
    )
    venue = _PartialExitFaultVenue(initial_cash=Decimal("5000"), impact_bps=ZERO)
    reb = PortfolioRebalancer(
        ManifestLoader().load(m_flip),
        venue=venue,
        initial_cash=Decimal("5000"),
        filter_resolver=_btc100_filter_resolver,
        start_ms=BASE_MS - HOUR_MS,
        impact_bps=ZERO,
    )
    r1 = reb.run_cycle(_make_frame(BASE_MS, {"ETHUSDT": Decimal("2000")}))
    assert r1.positions_after["ETHUSDT"] == Decimal("1.500")
    assert r1.uncovered_protection_qty == ZERO

    venue.partial_exit_fraction = Decimal("0.5")
    r2 = reb.run_cycle(_make_frame(BASE_MS + HOUR_MS, {"ETHUSDT": Decimal("1600")}))
    # Phase-2 opposite ENTRY MUST be suppressed (ONLY the REDUCE_ONLY_EXIT executed!).
    assert [o.phase for o in r2.executed_orders] == ["REDUCE_ONLY_EXIT"]
    assert r2.positions_after["ETHUSDT"] == Decimal("0.750")
    assert any(s.reason == "OPPOSITE_POSITION_NOT_FLAT" for s in r2.suppressed)
    assert r2.uncovered_protection_qty == ZERO

    # Also verify stale opposite stop cancel failure blocks opposite ENTRY on full flip close.
    m_cancel, _, _ = _write_mock_strategy(
        tmp_path / "flip_cancel_fail",
        strategy_id="FLIP_CANCEL_FAIL",
        plugin_filename="flip_cancel.py",
        schedule=[{"ETHUSDT": "0.50"}, {"ETHUSDT": "-0.50"}],
        symbols=("ETHUSDT",),
        execution_profile=ExecutionProfileSpecV2(deadband_abs=Decimal("0"), deadband_rel=Decimal("0")),
    )
    venue_cf = _PartialExitFaultVenue(initial_cash=Decimal("5000"), impact_bps=ZERO)
    reb_cf = PortfolioRebalancer(
        ManifestLoader().load(m_cancel),
        venue=venue_cf,
        initial_cash=Decimal("5000"),
        filter_resolver=_btc100_filter_resolver,
        start_ms=BASE_MS - HOUR_MS,
        impact_bps=ZERO,
    )
    reb_cf.run_cycle(_make_frame(BASE_MS, {"ETHUSDT": Decimal("2000")}))
    venue_cf.fail_stop_cancel = True
    r_cf = reb_cf.run_cycle(_make_frame(BASE_MS + HOUR_MS, {"ETHUSDT": Decimal("1600")}))
    assert [o.phase for o in r_cf.executed_orders] == ["REDUCE_ONLY_EXIT"]
    assert r_cf.positions_after == {}
    assert any(a.action == "CANCEL_PENDING" for a in r_cf.protective_stop_actions)
    assert any(s.reason == "STALE_OPPOSITE_STOP_PENDING_CANCEL" for s in r_cf.suppressed)

    # 2. P2: Portfolio-level >1.85x gross leverage drift bypasses deadband and trims back <= 1.85!
    m_drift, _, _ = _write_mock_strategy(
        tmp_path / "gross_drift",
        strategy_id="GROSS_DRIFT_REG",
        plugin_filename="gross_drift.py",
        schedule=[
            {"BTCUSDT": "0.92", "ETHUSDT": "0.92"},
            {"BTCUSDT": "0.925", "ETHUSDT": "0.925"},
        ],
        symbols=("BTCUSDT", "ETHUSDT"),
        execution_profile=ExecutionProfileSpecV2(
            deadband_abs=Decimal("0.05"),
            deadband_rel=Decimal("0.12"),
            max_gross_leverage=Decimal("1.85"),
            max_leg_leverage=Decimal("0.95"),
        ),
    )
    reb_d = PortfolioRebalancer(
        ManifestLoader().load(m_drift),
        initial_cash=Decimal("10000"),
        filter_resolver=_btc100_filter_resolver,
        start_ms=BASE_MS - HOUR_MS,
        impact_bps=ZERO,
    )
    d1 = reb_d.run_cycle(
        _make_frame(BASE_MS, {"BTCUSDT": Decimal("50000"), "ETHUSDT": Decimal("2500")})
    )
    assert d1.gross_leverage_after <= Decimal("1.85")
    # Drop marks by -2% -> drifted gross > 1.85! Deadband must NOT hold > 1.85!
    d2 = reb_d.run_cycle(
        _make_frame(BASE_MS + HOUR_MS, {"BTCUSDT": Decimal("49000"), "ETHUSDT": Decimal("2450")})
    )
    assert d2.deadband_held == ()
    assert d2.gross_leverage_after <= Decimal("1.85")
    assert d2.uncovered_protection_qty == ZERO

    # 3. P1: PortfolioShadowLaneV2 mid-cycle rollback evicts mutated in-memory tier cache!
    m_sh, _, _ = _write_mock_strategy(
        tmp_path / "shadow_rollback",
        strategy_id="SHADOW_ROLLBACK_REG",
        plugin_filename="shadow_rb.py",
        weights={"ETHUSDT": "0.40"},
        symbols=("ETHUSDT",),
    )
    lane = PortfolioShadowLaneV2(
        tmp_path / "rollback_scorecard.sqlite",
        capital_tiers_usdt=(Decimal("500"), Decimal("5000")),
        filter_resolver=_btc100_filter_resolver,
    )
    lane.register(ManifestLoader().load(m_sh))
    orig_reb_dec = PortfolioRebalancer.rebalance_decision
    call_count = [0]

    def _fail_second_tier(self_reb, *args, **kwargs):
        call_count[0] += 1
        if call_count[0] == 2:
            raise RuntimeError("injected tier 5000 failure")
        return orig_reb_dec(self_reb, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(PortfolioRebalancer, "rebalance_decision", _fail_second_tier)
        with pytest.raises(RuntimeError, match="injected tier 5000 failure"):
            lane.run_cycle(_make_frame(BASE_MS, {"ETHUSDT": Decimal("2500")}))
    assert lane.list_portfolio_cycles() == ()
    assert lane._tier_rebalancers == {}
    assert lane._cum_slippage == {}

    # Next cycle succeeds cleanly with zero stale in-memory cash/position/slippage leakage!
    recs = lane.run_cycle(_make_frame(BASE_MS, {"ETHUSDT": Decimal("2500")}))
    assert len(recs) == 1
    assert Decimal(recs[0].tier_snapshots["500"].equity_before_usdt) == Decimal("500")
    assert Decimal(recs[0].tier_snapshots["5000"].equity_before_usdt) == Decimal("5000")

    # 4. P3: ManifestLoader.load_registry requires schema_version (fail closed when omitted).
    with pytest.raises(StrategyContractError, match="INVALID_MANIFEST_CONFIG_SCHEMA"):
        ManifestLoader().load_registry({"primary_manifest": str(m_sh)})

    # 5. Seam Fix 2: /v1/ops exposes portfolio_manifest & registered_manifests, /v1/attribution exposes live_vs_shadow!
    sr = tmp_path / "seam2_api_state"
    mf = sr / ACTIVE_MANIFESTS_RELPATH
    mf.parent.mkdir(parents=True, exist_ok=True)
    mf.write_text(
        json.dumps(
            {
                "schema_version": ACTIVE_MANIFESTS_SCHEMA,
                "primary_manifest": str(m_sh),
                "shadow_manifests": [str(m_sh)],
                "shadow_tiers_usdt": ["500", "5000"],
            }
        ),
        encoding="utf-8",
    )
    cfg = Config(sr, trade_mode="SIMULATION")
    worker = ExecutionWorker(
        cfg, now=lambda: BASE_MS, initial_cash=Decimal("500"), filter_resolver=_btc100_filter_resolver
    )
    rt = PilotRuntime(cfg, worker, filter_resolver=_btc100_filter_resolver)
    rt.run_cycle(_make_frame(BASE_MS, {"ETHUSDT": Decimal("2500")}), marks={"ETHUSDT": Decimal("2500")})
    app = create_app(cfg, now=lambda: BASE_MS, execution_worker=worker)
    client = TestClient(app)

    ops_body = client.get("/v1/ops").json()
    _assert_no_floats(ops_body)
    assert str(sr) not in json.dumps(ops_body)
    assert ops_body["freshness_status"] == "AVAILABLE"
    pm = ops_body["portfolio_manifest"]
    assert pm is not None
    assert pm["strategy_id"] == "SHADOW_ROLLBACK_REG"
    assert pm["target_weights"]["ETHUSDT"] == "0.4"
    assert pm["symbol_weights"]["ETHUSDT"] == "0.4"
    assert pm["sleeve_weights"] is None
    assert pm["max_gross_leverage"] == "1.85"
    assert pm["catastrophe_stop_status"] == "SIMULATED_PROTECTED"
    assert len(ops_body["registered_manifests"]) >= 2

    exec_body = client.get("/v1/execution").json()
    _assert_no_floats(exec_body)
    assert exec_body["portfolio_manifest"]["strategy_id"] == "SHADOW_ROLLBACK_REG"

    attr_body = client.get("/v1/attribution").json()
    _assert_no_floats(attr_body)
    lvs = attr_body["live_vs_shadow"]
    assert lvs is not None
    assert lvs["status"] == "AVAILABLE"
    assert lvs["signal_parity"] == "100"
    assert lvs == attr_body["components"]["live_vs_shadow"]
    assert attr_body["daily_portfolio_attribution"] == attr_body["components"]["portfolio_four_way_attribution"]

