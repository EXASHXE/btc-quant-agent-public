"""Unit tests for ABI-V4 pure-stdlib portfolio contracts (quant_core.portfolio_v2)."""

from __future__ import annotations

import ast
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from quant_core.portfolio_v2 import (
    DEFAULT_MAX_GROSS_LEVERAGE,
    EXOGENOUS_S2_CONTEXT_KEY,
    PORTFOLIO_STATE_SYMBOL,
    REQUIRED_S2_SERIES_WAVE0,
    CandidateManifestV2,
    CatastropheStopSpecV2,
    ExecutionProfileSpecV2,
    HourlyFeatureBarV2,
    PortfolioPluginV2,
    PortfolioTargetDecisionV2,
    S2SeriesPointV2,
    S2SnapshotV2,
    quantize_portfolio_weights_down,
)
from quant_core.strategy_contracts import HOUR_MS, StrategyContractError
from quant_core.strategy_v2 import CrossAssetFrameV2, StrategyStateV2

GEN_SHA = "a" * 64
PUB_SHA = "b" * 64
ART_SHA = "c" * 64
BASE_MS = 1_704_067_200_000  # 2024-01-01T00:00:00Z


def test_portfolio_v2_is_pure_stdlib_zero_external_imports() -> None:
    path = Path(__file__).resolve().parents[2] / "packages/quant_core/src/quant_core/portfolio_v2.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root in sys.stdlib_module_names, f"non-stdlib import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                continue
            root = (node.module or "").split(".")[0]
            assert root in sys.stdlib_module_names, f"non-stdlib import-from: {node.module}"


def test_hourly_feature_bar_plugs_directly_into_cross_asset_frame_v2() -> None:
    bar = HourlyFeatureBarV2(
        open_ms=BASE_MS - HOUR_MS,
        end_ms=BASE_MS,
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
        prem_mean=Decimal("0.00025"),
    )
    assert bar.taker_sell_volume == Decimal("40")

    s2 = S2SnapshotV2(
        as_of_ms=BASE_MS,
        series={
            "qqq": (
                S2SeriesPointV2(
                    available_ms=BASE_MS - 12 * HOUR_MS,
                    fetched_ms=BASE_MS - 11 * HOUR_MS,
                    updated_ms=BASE_MS - 11 * HOUR_MS,
                    value=Decimal("409.52"),
                    source="yahoo:QQQ",
                ),
            )
        },
    )
    frame = CrossAssetFrameV2(
        generation_id=GEN_SHA,
        cycle_ms=BASE_MS,
        bar_cutoff_ms=BASE_MS,
        symbols=("BTCUSDT",),
        evidence_lane="DEV",
        source_origin="test_feed",
        source_publication_sha256=PUB_SHA,
        bars={"BTCUSDT": {"1h": (bar,)}},
        availability_mask={"BTCUSDT": {"1h": True}},
        context={EXOGENOUS_S2_CONTEXT_KEY: s2.to_context_payload()},
    )
    restored = S2SnapshotV2.from_context_payload(frame.context)
    assert restored is not None
    latest = restored.latest_fresh("qqq", BASE_MS)
    assert latest is not None and latest.value == Decimal("409.52")
    assert restored.latest_fresh("qqq", BASE_MS + 130 * HOUR_MS) is None


def test_s2_provenance_rejects_future_and_unverified_fetch_order() -> None:
    with pytest.raises(StrategyContractError, match="S2_PROVENANCE_ORDER_VIOLATION"):
        S2SeriesPointV2(
            available_ms=BASE_MS + HOUR_MS,
            fetched_ms=BASE_MS,
            updated_ms=BASE_MS + HOUR_MS,
            value=Decimal("505"),
        )
    with pytest.raises(StrategyContractError, match="FUTURE_S2_POINT"):
        S2SnapshotV2(
            as_of_ms=BASE_MS,
            series={
                "qqq": (
                    S2SeriesPointV2(
                        available_ms=BASE_MS + 1,
                        fetched_ms=BASE_MS + 1,
                        updated_ms=BASE_MS + 1,
                        value=Decimal("410"),
                    ),
                )
            },
        )


def test_quantize_portfolio_weights_down_closes_g1_eps_zero_tolerance() -> None:
    # Astra P2 G1_EPS counterexample: (.86, .80, .1900000000005) -> 1.8500000000005
    q = quantize_portfolio_weights_down(
        {
            "BTCUSDT": Decimal("0.86"),
            "ETHUSDT": Decimal("0.80"),
            "SOLUSDT": Decimal("0.1900000000005"),
        }
    )
    gross = sum((abs(v) for v in q.values()), Decimal("0"))
    assert gross <= DEFAULT_MAX_GROSS_LEVERAGE
    assert all(abs(v) <= Decimal("0.95") for v in q.values())

    # Direct breach without quantization is rejected with zero tolerance.
    with pytest.raises(StrategyContractError, match="GROSS_LEVERAGE_CAP_BREACH"):
        PortfolioTargetDecisionV2(
            strategy_id="SP2_DEFENSIVE_RB5_R1B_3M",
            strategy_version="1.0.0",
            spec_sha256=ART_SHA,
            decision_ms=BASE_MS,
            target_weights={
                "BTCUSDT": Decimal("0.86"),
                "ETHUSDT": Decimal("0.80"),
                "SOLUSDT": Decimal("0.1900000000005"),
            },
        )


def test_catastrophe_stop_stays_within_isolated_liquidation_buffer() -> None:
    spec = CatastropheStopSpecV2(
        floor_pct=Decimal("0.15"),
        atr_24h_mult=Decimal("5"),
        max_distance_pct=Decimal("0.35"),
        liquidation_safety_fraction=Decimal("0.70"),
    )
    # 5x ATR = 20% < 35% and at 2x leverage liq cap is 35% -> stop at -20%
    stop_long = spec.compute_stop_price(
        side=1,
        reference_px=Decimal("1000"),
        atr_24h=Decimal("40"),
        leverage=Decimal("2"),
    )
    assert stop_long == Decimal("800")

    # At 5x leverage, isolated liq cap = 0.20 * 0.70 = 14%, overriding 15% floor safely.
    stop_short = spec.compute_stop_price(
        side=-1,
        reference_px=Decimal("1000"),
        atr_24h=Decimal("40"),
        leverage=Decimal("5"),
    )
    assert stop_short == Decimal("1140")


def test_candidate_manifest_v2_roundtrip_and_tamper_rejection() -> None:
    manifest = CandidateManifestV2.build(
        strategy_id="SP2_DEFENSIVE_RB5_R1B_3M",
        strategy_version="1.0.0",
        plugin_module="quant_core.plugins.sp2_portfolio_plugin",
        symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        warmup_bars={"1h": 1440, "5m": 12},
        required_s2_series=REQUIRED_S2_SERIES_WAVE0,
        parameters={"architecture": "risk_budget", "ta2_mode": "3M_H42"},
        execution_profile=ExecutionProfileSpecV2(min_notional_buffer=Decimal("1.02")),
        catastrophe_stop=CatastropheStopSpecV2(),
        artifact_sha256=ART_SHA,
        data_pins={"panel_sha256": GEN_SHA, "manifest_sha256": PUB_SHA},
    )
    raw_json = manifest.to_json()
    restored = CandidateManifestV2.from_json(raw_json)
    assert restored == manifest

    tampered = raw_json.replace("3M_H42", "ES_H42")
    with pytest.raises(StrategyContractError, match="MANIFEST_SPEC_SHA256_MISMATCH"):
        CandidateManifestV2.from_json(tampered)

    with pytest.raises(StrategyContractError, match="ROUND_FLOOR_REQUIRED"):
        ExecutionProfileSpecV2(rounding_mode="ROUND_UP")


def test_candidate_manifest_v2_from_json_rejects_floats_nan_duplicates_and_unknown_keys() -> None:
    manifest = CandidateManifestV2.build(
        strategy_id="SP2_DEFENSIVE_RB5_R1B_3M",
        strategy_version="1.0.0",
        plugin_module="candidate.py",
        symbols=("BTCUSDT",),
        warmup_bars={"1h": 1440},
        parameters={"k": "1"},
        artifact_sha256=ART_SHA,
    )
    raw = manifest.to_json()

    # Unknown top-level key rejected (including NaN payload).
    with pytest.raises(StrategyContractError, match="NON_FINITE_JSON_CONSTANT"):
        CandidateManifestV2.from_json(raw[:-1] + ',"extra_nan":NaN}')
    with pytest.raises(StrategyContractError, match="UNKNOWN_MANIFEST_KEYS"):
        CandidateManifestV2.from_json(raw[:-1] + ',"extra_key":"x"}')
    # Binary float rejected at JSON parse time.
    with pytest.raises(StrategyContractError, match="BINARY_FLOAT_FORBIDDEN"):
        CandidateManifestV2.from_json(raw.replace('"k":"1"', '"k":1.5'))
    # Duplicate key rejected fail-closed.
    with pytest.raises(StrategyContractError, match="DUPLICATE_JSON_KEY"):
        CandidateManifestV2.from_json(raw[:-1] + ',"strategy_id":"SP2_DEFENSIVE_RB5_R1B_3M"}')
    # Unknown nested keys rejected.
    with pytest.raises(StrategyContractError, match="UNKNOWN_EXECUTION_PROFILE_KEYS"):
        ExecutionProfileSpecV2.from_mapping({"bogus": "1"})
    with pytest.raises(StrategyContractError, match="UNKNOWN_CATASTROPHE_STOP_KEYS"):
        CatastropheStopSpecV2.from_mapping({"bogus": "1"})


def test_portfolio_plugin_v2_protocol_check() -> None:
    manifest = CandidateManifestV2.build(
        strategy_id="SP2_DEFENSIVE_RB5_R1B_3M",
        strategy_version="1.0.0",
        plugin_module="candidate.py",
        symbols=("BTCUSDT",),
        warmup_bars={"1h": 1440},
        parameters={},
        artifact_sha256=ART_SHA,
    )

    class _DummyPlugin:
        @property
        def manifest_v2(self) -> CandidateManifestV2:
            return manifest

        def initial_state(self, cycle_ms: int) -> StrategyStateV2:
            return StrategyStateV2(
                strategy_id=manifest.strategy_id,
                strategy_version=manifest.strategy_version,
                spec_sha256=manifest.spec_sha256,
                symbol=PORTFOLIO_STATE_SYMBOL,
                state_version=1,
                updated_ms=cycle_ms,
            )

        def evaluate_portfolio_v2(
            self, frame, *, state=None, positions=None, equity_usdt=None, filter_specs=None
        ) -> PortfolioTargetDecisionV2:
            st = state or self.initial_state(frame.cycle_ms)
            return PortfolioTargetDecisionV2(
                strategy_id=manifest.strategy_id,
                strategy_version=manifest.strategy_version,
                spec_sha256=manifest.spec_sha256,
                decision_ms=frame.cycle_ms,
                target_weights={"BTCUSDT": Decimal("0")},
                next_state=st,
            )

    assert isinstance(_DummyPlugin(), PortfolioPluginV2)
