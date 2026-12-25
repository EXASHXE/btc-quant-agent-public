"""Offline tests for pure-stdlib StrategyPluginV2 ABI and isolated L4 Shadow lane."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from decimal import Decimal

import pytest

from quant_core.prospective_scorecard import ProspectiveScorecard
from quant_core.shadow_v2 import (
    SHADOW_OBSERVATION_MODE,
    ShadowIsolationError,
    ShadowLaneV2,
    assert_layer3_eligible,
)
from quant_core.strategy_contracts import (
    DataRequirements,
    StrategyContractError,
    StrategyEvaluationInput,
    StrategyEvaluationOutput,
    StrategySpec,
    canonical_sha256,
)
from quant_core.strategy_v2 import (
    BarV2,
    CrossAssetFrameV2,
    DataRequirementsV2,
    ExecutionPolicyHint,
    ExitPolicySpec,
    ModelArtifactSpec,
    PositionFillView,
    PositionLifecycleView,
    StrategyDecisionV2,
    StrategyPluginV2,
    StrategySpecV2,
    StrategyStateV2,
    TargetLegV2,
    V1ToV2StrategyAdapter,
    evaluate_model_artifact,
)

GEN_SHA = "1" * 64
PUB_SHA = "2" * 64
CODE_SHA = "3" * 64
DEP_SHA = "4" * 64
FOUR_HOURS_MS = 4 * 3_600_000
FIVE_MIN_MS = 5 * 60_000
BASE_4H_MS = 1_735_689_600_000  # 2025-01-01T00:00:00Z exact 4h boundary


def _make_bars(
    closes: list[str],
    *,
    end_ms: int,
    width_ms: int,
) -> tuple[BarV2, ...]:
    count = len(closes)
    out: list[BarV2] = []
    for idx, close_str in enumerate(closes):
        bar_end = end_ms - (count - 1 - idx) * width_ms
        bar_open = bar_end - width_ms
        c = Decimal(close_str)
        out.append(
            BarV2(
                open_ms=bar_open,
                end_ms=bar_end,
                open=c,
                high=c + Decimal("2"),
                low=c - Decimal("2"),
                close=c,
                volume=Decimal("100"),
            )
        )
    return tuple(out)


def _build_mock_ridge_artifact() -> ModelArtifactSpec:
    return ModelArtifactSpec.build(
        artifact_id="mock_ridge_golden_v1",
        model_kind="LINEAR_RIDGE",
        feature_schema_version="MOCK_FEAT_V1",
        feature_names=("mom_4h", "breadth", "vol_ratio"),
        means={"mom_4h": "0", "breadth": "0", "vol_ratio": "1"},
        scales={"mom_4h": "1", "breadth": "1", "vol_ratio": "1"},
        weights={"mom_4h": "2", "breadth": "0.5", "vol_ratio": "-0.25"},
        intercept="0.1",
        threshold="0.5",
        missing_value_policy="FALLBACK_TO_PARENT",
        blinding_invariants={
            "dev_only_fit": True,
            "holdout_cutoff_utc": "2026-05-01T00:00:00Z",
            "zero_future_features": True,
        },
    )


class MockMtfRidgeX3Plugin:
    """Synthetic golden-vector MTF (4h+5m) + JSON Ridge + stateful X3-style plugin.

    Purely synthetic test fixture for ABI verification; encodes zero research candidates.
    """

    def __init__(self, artifact: ModelArtifactSpec) -> None:
        self._artifact = artifact
        self._spec = StrategySpecV2(
            strategy_id="MOCK_MTF_RIDGE_X3",
            version="1.0.0",
            parameters={"confirm_bars": 1, "prot_trigger_r": "1.0", "xfast_inside_bars": 2},
            data_requirements=DataRequirementsV2(
                symbols=("BTCUSDT", "ETHUSDT"),
                raw_frames=("5m", "4h"),
                warmup_bars={"5m": 4, "4h": 3},
                primary_entry_cadence="4h",
                active_position_cadence="5m",
                requires_mark=True,
                requires_quote=True,
            ),
            governance_ceiling="SHADOW_ONLY",
            code_sha256=CODE_SHA,
            dependency_digests={"quant-core": DEP_SHA},
            model_artifact_sha256=artifact.artifact_sha256,
            default_exit_policy=ExitPolicySpec(
                policy_kind="DYNAMIC_X3_MOCK",
                has_fixed_tp=False,
                hard_stop_required=True,
                max_hold_bars=48,
                params={"prot_r": "1.0", "xfast_bars": 2},
                summary="MOCK_X3_PROT_XFAST_DYNAMIC",
            ),
            default_execution_hint=ExecutionPolicyHint(
                profile="POST_ONLY_TTL",
                ttl_ms=60_000,
                fallback_to_taker=True,
                max_slippage_bps=Decimal("8"),
            ),
            description="Synthetic ABI verification plugin (non-research).",
        )

    @property
    def spec_v2(self) -> StrategySpecV2:
        return self._spec

    def initial_state(self, symbol: str, cycle_ms: int) -> StrategyStateV2:
        return StrategyStateV2(
            strategy_id=self._spec.strategy_id,
            strategy_version=self._spec.version,
            spec_sha256=self._spec.spec_sha256,
            symbol=symbol,
            state_version=1,
            updated_ms=cycle_ms,
            payload={
                "pending_confirmation": False,
                "pending_direction": None,
                "pending_episode_id": None,
                "pending_stop": None,
                "pending_batch_sync": 0,
                "pending_filter_score": None,
                "x3_prot_armed": False,
                "xfast_inside_count": 0,
                "xwait_deferred": False,
            },
        )

    def evaluate_v2(
        self,
        frame: CrossAssetFrameV2,
        symbol: str,
        *,
        state: StrategyStateV2 | None = None,
        position: PositionLifecycleView | None = None,
    ) -> StrategyDecisionV2:
        cur_state = state or self.initial_state(symbol, frame.cycle_ms)
        payload = dict(cur_state.payload)
        bars_5m = frame.bars.get(symbol, {}).get("5m", ())
        bars_4h = frame.bars.get(symbol, {}).get("4h", ())

        # 1) Active position dynamic exit management (5m clock): X3_PROT / Xfast / Xwait
        if position is not None and bars_5m:
            last_close = bars_5m[-1].close
            cur_r = position.unrealized_r(last_close)
            if cur_r is not None and cur_r >= Decimal("1") and not payload["x3_prot_armed"]:
                payload["x3_prot_armed"] = True
                new_stop = position.entry_vwap  # move stop to breakeven (X3_PROT)
                next_state = cur_state.with_payload(payload, updated_ms=frame.cycle_ms)
                return StrategyDecisionV2(
                    decision_kind="MODIFY_STOP_INTENT",
                    symbol=symbol,
                    episode_id=payload.get("pending_episode_id") or f"mock-pos-{symbol}",
                    direction=position.side,
                    stop_price=new_stop,
                    exit_policy=self._spec.default_exit_policy,
                    execution_hint=ExecutionPolicyHint(profile="TAKER"),
                    filter_meta={"trigger": "X3_PROT", "unrealized_r": str(cur_r)},
                    reasons=("X3_PROT_BREAKEVEN_ARMED",),
                    next_state=next_state,
                )
            if payload["x3_prot_armed"]:
                best_fav = position.best_favorable_close or last_close
                if position.side == "LONG" and last_close < best_fav:
                    payload["xfast_inside_count"] = int(payload["xfast_inside_count"]) + 1
                else:
                    payload["xfast_inside_count"] = 0
                next_state = cur_state.with_payload(payload, updated_ms=frame.cycle_ms)
                if payload["xfast_inside_count"] >= 2:
                    return StrategyDecisionV2(
                        decision_kind="EXIT_INTENT",
                        symbol=symbol,
                        episode_id=payload.get("pending_episode_id") or f"mock-pos-{symbol}",
                        direction=position.side,
                        exit_policy=self._spec.default_exit_policy,
                        execution_hint=ExecutionPolicyHint(profile="TAKER"),
                        filter_meta={
                            "trigger": "XFAST_EXIT",
                            "inside_bars": payload["xfast_inside_count"],
                        },
                        reasons=("XFAST_2BAR_PULLBACK_EXIT",),
                        next_state=next_state,
                    )
                payload["xwait_deferred"] = True
                next_state = cur_state.with_payload(payload, updated_ms=frame.cycle_ms)
                return StrategyDecisionV2(
                    decision_kind="DEFER",
                    symbol=symbol,
                    episode_id=payload.get("pending_episode_id") or f"mock-pos-{symbol}",
                    direction=position.side,
                    filter_meta={"trigger": "XWAIT_HOLD", "inside_bars": payload["xfast_inside_count"]},
                    reasons=("XWAIT_SOFT_EXIT_DEFERRED",),
                    next_state=next_state,
                )

        # 2) Pending 1-bar entry confirmation (E) on 5m clock
        if payload.get("pending_confirmation") and bars_5m:
            entry_px = bars_5m[-1].close
            stop_px = Decimal(str(payload["pending_stop"]))
            direction = str(payload["pending_direction"])
            ep_id = str(payload["pending_episode_id"])
            batch_cnt = int(payload["pending_batch_sync"])
            payload["pending_confirmation"] = False
            next_state = cur_state.with_payload(payload, updated_ms=frame.cycle_ms)
            return StrategyDecisionV2(
                decision_kind="ENTRY_INTENT",
                symbol=symbol,
                episode_id=ep_id,
                direction=direction,
                entry_price=entry_px,
                stop_price=stop_px,
                tp_targets=(),  # Optional TP: dynamic X3 exit policy
                requested_risk_fraction=Decimal("0.01"),
                exit_policy=self._spec.default_exit_policy,
                execution_hint=self._spec.default_execution_hint,
                filter_meta={
                    "artifact_sha256": self._artifact.artifact_sha256,
                    "ridge_score": payload["pending_filter_score"],
                    "confirmation": "E_1BAR_CONFIRMED",
                },
                batch_sync_count=batch_cnt,
                expiry_ms=frame.cycle_ms + FOUR_HOURS_MS,
                reasons=("ENTRY_CONFIRMED_DYNAMIC_EXIT",),
                next_state=next_state,
            )

        # 3) Primary 4h entry detection + cross-asset batch sync + Ridge filter
        if len(bars_4h) >= 3 and self._spec.data_requirements.accepts_entry_time(frame.bar_cutoff_ms):
            directional: dict[str, str | None] = {}
            for sym in frame.symbols:
                s_bars = frame.bars.get(sym, {}).get("4h", ())
                if len(s_bars) >= 2 and s_bars[-1].close > s_bars[-2].close:
                    directional[sym] = "LONG"
                elif len(s_bars) >= 2 and s_bars[-1].close < s_bars[-2].close:
                    directional[sym] = "SHORT"
                else:
                    directional[sym] = None

            if directional.get(symbol) == "LONG":
                breadth = frame.cross_asset_breadth("4h", lookback_bars=1, availability_key="bars_4h")
                batch_cnt = frame.same_side_batch_count(directional, "LONG", availability_key="bars_4h")
                mom = (bars_4h[-1].close - bars_4h[-2].close) / bars_4h[-2].close * Decimal("100")
                inf = evaluate_model_artifact(
                    self._artifact,
                    {"mom_4h": mom, "breadth": breadth["breadth_ratio"], "vol_ratio": Decimal("1")},
                )
                if inf.passed:
                    ep_id = f"mock:{symbol}:{frame.bar_cutoff_ms}"
                    stop_px = bars_4h[-1].low - Decimal("5")
                    payload.update(
                        {
                            "pending_confirmation": True,
                            "pending_direction": "LONG",
                            "pending_episode_id": ep_id,
                            "pending_stop": str(stop_px),
                            "pending_batch_sync": batch_cnt,
                            "pending_filter_score": str(inf.score) if inf.score is not None else None,
                        }
                    )
                    next_state = cur_state.with_payload(payload, updated_ms=frame.cycle_ms)
                    return StrategyDecisionV2(
                        decision_kind="DEFER",
                        symbol=symbol,
                        episode_id=ep_id,
                        direction="LONG",
                        entry_price=bars_4h[-1].close,
                        stop_price=stop_px,
                        exit_policy=self._spec.default_exit_policy,
                        execution_hint=self._spec.default_execution_hint,
                        filter_meta={
                            "inference_status": inf.status,
                            "ridge_score": str(inf.score),
                            "artifact_sha256": inf.artifact_sha256,
                            "breadth_ratio": str(breadth["breadth_ratio"]),
                        },
                        batch_sync_count=batch_cnt,
                        expiry_ms=frame.cycle_ms + FOUR_HOURS_MS,
                        reasons=("PENDING_1BAR_CONFIRMATION",),
                        next_state=next_state,
                    )

        return StrategyDecisionV2(
            decision_kind="NO_ACTION",
            symbol=symbol,
            next_state=cur_state,
        )


def test_model_artifact_golden_vectors_and_tamper_checks():
    ridge = _build_mock_ridge_artifact()
    # z = [0.5, 1.0, 0.0] -> 0.1 + 2*0.5 + 0.5*1.0 - 0.25*0 = 1.600000000000
    res = evaluate_model_artifact(
        ridge, {"mom_4h": Decimal("0.5"), "breadth": Decimal("1"), "vol_ratio": Decimal("1")}
    )
    assert res.status == "EVALUATED" and res.passed is True
    assert res.score == Decimal("1.600000000000")
    assert res.probability is None

    # JSON round-trip preserves verified SHA-256
    reloaded = ModelArtifactSpec.from_json(ridge.to_json())
    assert reloaded.artifact_sha256 == ridge.artifact_sha256

    # Tampered JSON must fail closed
    tampered = json.loads(ridge.to_json())
    tampered["intercept"] = "99"
    with pytest.raises(StrategyContractError, match="ARTIFACT_SHA256_MISMATCH"):
        ModelArtifactSpec.from_json(tampered)

    # Missing value FALLBACK_TO_PARENT vs FAIL_CLOSED
    fb = evaluate_model_artifact(ridge, {"mom_4h": Decimal("0.5"), "breadth": None, "vol_ratio": "1"})
    assert fb.status == "FALLBACK_TO_PARENT" and fb.passed is True and fb.missing_features == ("breadth",)

    # Binary float rejected
    with pytest.raises(StrategyContractError, match="BINARY_FLOAT_FORBIDDEN"):
        evaluate_model_artifact(ridge, {"mom_4h": 0.5, "breadth": "1", "vol_ratio": "1"})  # type: ignore[dict-item]

    # L2_LOGISTIC pure-Decimal sigmoid golden check: logit=0 -> prob=0.5
    logistic = ModelArtifactSpec.build(
        artifact_id="mock_logistic_v1",
        model_kind="L2_LOGISTIC",
        feature_schema_version="MOCK_LOG_V1",
        feature_names=("x1",),
        means={"x1": "2"},
        scales={"x1": "1"},
        weights={"x1": "1.5"},
        intercept="0",
        threshold="0.5",
        missing_value_policy="FAIL_CLOSED",
        blinding_invariants={"dev_only_fit": True},
    )
    log_res = evaluate_model_artifact(logistic, {"x1": Decimal("2")})
    assert log_res.probability == Decimal("0.500000000000") and log_res.passed is True
    missing_fc = evaluate_model_artifact(logistic, {"x1": None})
    assert missing_fc.status == "MISSING_FEATURES_REJECTED" and missing_fc.passed is False

    # THRESHOLD_TABLE check
    table = ModelArtifactSpec.build(
        artifact_id="mock_table_v1",
        model_kind="THRESHOLD_TABLE",
        feature_schema_version="MOCK_TBL_V1",
        feature_names=("f1", "f2"),
        threshold="1.5",
        threshold_rules=[
            {"rule_id": "r1", "feature": "f1", "op": "gt", "value": "10", "weight": "1"},
            {"rule_id": "r2", "feature": "f2", "op": "le", "value": "5", "weight": "0.5"},
        ],
        blinding_invariants={"dev_only_fit": True},
    )
    tbl_res = evaluate_model_artifact(table, {"f1": "12", "f2": "5"})
    assert tbl_res.passed is True and tbl_res.matched_rules == ("r1", "r2")


def test_cross_asset_frame_causality_and_float_rejection():
    bars_btc = _make_bars(["100", "105", "110"], end_ms=BASE_4H_MS, width_ms=FOUR_HOURS_MS)
    bars_eth = _make_bars(["200", "210", "220"], end_ms=BASE_4H_MS, width_ms=FOUR_HOURS_MS)
    frame = CrossAssetFrameV2(
        generation_id=GEN_SHA,
        cycle_ms=BASE_4H_MS + 1000,
        bar_cutoff_ms=BASE_4H_MS,
        symbols=("BTCUSDT", "ETHUSDT"),
        evidence_lane="SYNTHETIC_DEV",
        source_origin="FIXTURE",
        source_publication_sha256=PUB_SHA,
        bars={"BTCUSDT": {"4h": bars_btc}, "ETHUSDT": {"4h": bars_eth}},
        availability_mask={"BTCUSDT": {"bars_4h": True}, "ETHUSDT": {"bars_4h": True}},
    )
    assert frame.same_side_batch_count({"BTCUSDT": "LONG", "ETHUSDT": "LONG"}, "LONG") == 2
    breadth = frame.cross_asset_breadth("4h", lookback_bars=1)
    assert breadth["evaluated_count"] == 2 and breadth["breadth_ratio"] == Decimal("1.000000000000")

    # Reject bar_cutoff_ms > cycle_ms
    with pytest.raises(StrategyContractError, match="FUTURE_BAR_CUTOFF"):
        CrossAssetFrameV2(
            generation_id=GEN_SHA,
            cycle_ms=BASE_4H_MS - 1,
            bar_cutoff_ms=BASE_4H_MS,
            symbols=("BTCUSDT",),
            evidence_lane="SYNTHETIC_DEV",
            source_origin="FIXTURE",
            source_publication_sha256=PUB_SHA,
            bars={"BTCUSDT": {"4h": bars_btc}},
        )

    # Reject future bar end_ms > bar_cutoff_ms
    future_bar = BarV2(
        open_ms=BASE_4H_MS,
        end_ms=BASE_4H_MS + FOUR_HOURS_MS,
        open=Decimal("100"),
        high=Decimal("105"),
        low=Decimal("99"),
        close=Decimal("102"),
        volume=Decimal("10"),
    )
    with pytest.raises(StrategyContractError, match="FUTURE_OR_UNCLOSED_BAR"):
        CrossAssetFrameV2(
            generation_id=GEN_SHA,
            cycle_ms=BASE_4H_MS + FOUR_HOURS_MS,
            bar_cutoff_ms=BASE_4H_MS,
            symbols=("BTCUSDT",),
            evidence_lane="SYNTHETIC_DEV",
            source_origin="FIXTURE",
            source_publication_sha256=PUB_SHA,
            bars={"BTCUSDT": {"4h": (future_bar,)}},
        )

    # Reject binary float in mark snapshot
    with pytest.raises(StrategyContractError, match="BINARY_FLOAT_FORBIDDEN"):
        CrossAssetFrameV2(
            generation_id=GEN_SHA,
            cycle_ms=BASE_4H_MS + 1000,
            bar_cutoff_ms=BASE_4H_MS,
            symbols=("BTCUSDT",),
            evidence_lane="SYNTHETIC_DEV",
            source_origin="FIXTURE",
            source_publication_sha256=PUB_SHA,
            bars={"BTCUSDT": {"4h": bars_btc}},
            mark={"BTCUSDT": {"markPrice": 110.5}},
        )


def test_position_lifecycle_view_and_state_roundtrip():
    fill = PositionFillView(
        fill_id="fill-1",
        symbol="BTCUSDT",
        side="BUY",
        quantity=Decimal("0.5"),
        price=Decimal("100"),
        fee_usdt=Decimal("0.025"),
        executed_ms=BASE_4H_MS,
    )
    pos = PositionLifecycleView(
        symbol="BTCUSDT",
        side="LONG",
        entry_vwap=Decimal("100"),
        remaining_qty=Decimal("0.5"),
        initial_qty=Decimal("0.5"),
        opened_ms=BASE_4H_MS,
        as_of_ms=BASE_4H_MS + FIVE_MIN_MS,
        hard_stop_price=Decimal("100"),  # moved to breakeven is valid!
        initial_stop_price=Decimal("95"),
        best_favorable_close=Decimal("106"),
        best_favorable_close_by_checkpoint={"since_entry": Decimal("106")},
        booked_fills=(fill,),
    )
    assert pos.hold_age_ms == FIVE_MIN_MS
    assert pos.unrealized_r(Decimal("105")) == Decimal("1.000000000000")

    # Future fill rejected
    with pytest.raises(StrategyContractError, match="FUTURE_BOOKED_FILL"):
        PositionLifecycleView(
            symbol="BTCUSDT",
            side="LONG",
            entry_vwap=Decimal("100"),
            remaining_qty=Decimal("0.5"),
            initial_qty=Decimal("0.5"),
            opened_ms=BASE_4H_MS,
            as_of_ms=BASE_4H_MS,
            hard_stop_price=Decimal("95"),
            booked_fills=(
                PositionFillView(
                    fill_id="future",
                    symbol="BTCUSDT",
                    side="BUY",
                    quantity=Decimal("0.5"),
                    price=Decimal("100"),
                    fee_usdt=Decimal("0"),
                    executed_ms=BASE_4H_MS + 1,
                ),
            ),
        )

    st = StrategyStateV2(
        strategy_id="MOCK_MTF_RIDGE_X3",
        strategy_version="1.0.0",
        spec_sha256="a" * 64,
        symbol="BTCUSDT",
        state_version=1,
        updated_ms=BASE_4H_MS,
        payload={"x3_prot_armed": True, "trail": Decimal("102.5")},
    )
    restored = StrategyStateV2.from_json(st.to_json(), expected_sha256=st.state_sha256)
    assert restored.state_sha256 == st.state_sha256
    with pytest.raises(StrategyContractError, match="STATE_SHA256_MISMATCH"):
        StrategyStateV2.from_json(st.to_json(), expected_sha256="b" * 64)


def test_shadow_lane_golden_lifecycle_restart_and_layer3_guard(tmp_path):
    scorecard_path = tmp_path / "radar/prospective_scorecard.sqlite"
    artifact = _build_mock_ridge_artifact()
    plugin = MockMtfRidgeX3Plugin(artifact)
    assert isinstance(plugin, StrategyPluginV2)

    # Hard code-level guard blocks SHADOW_ONLY and SHADOW_OBSERVATION from Layer 3
    with pytest.raises(ShadowIsolationError, match="SHADOW_ONLY_BLOCKED_FROM_LAYER3"):
        assert_layer3_eligible(plugin, observation_mode="ELIGIBLE")
    with pytest.raises(ShadowIsolationError, match="SHADOW_ONLY_BLOCKED_FROM_LAYER3"):
        assert_layer3_eligible(plugin.spec_v2.identity(SHADOW_OBSERVATION_MODE))

    lane = ShadowLaneV2(scorecard_path)
    identity = lane.register(plugin)
    assert identity.observation_mode == SHADOW_OBSERVATION_MODE
    with pytest.raises(ShadowIsolationError, match="L4_SHADOW_CANNOT_SUBMIT_TO_LAYER3"):
        lane.submit_to_layer3()

    # Cycle 1 (4h boundary): Ridge filter passes, cross-asset batch_sync=2, sets E pending_confirmation
    frame1 = CrossAssetFrameV2(
        generation_id=GEN_SHA,
        cycle_ms=BASE_4H_MS + 500,
        bar_cutoff_ms=BASE_4H_MS,
        symbols=("BTCUSDT", "ETHUSDT"),
        evidence_lane="SYNTHETIC_DEV",
        source_origin="FIXTURE",
        source_publication_sha256=PUB_SHA,
        bars={
            "BTCUSDT": {
                "4h": _make_bars(["98", "100", "105"], end_ms=BASE_4H_MS, width_ms=FOUR_HOURS_MS),
                "5m": _make_bars(["104", "104.5", "104.8", "105"], end_ms=BASE_4H_MS, width_ms=FIVE_MIN_MS),
            },
            "ETHUSDT": {
                "4h": _make_bars(["196", "200", "210"], end_ms=BASE_4H_MS, width_ms=FOUR_HOURS_MS),
                "5m": _make_bars(["208", "209", "209.5", "210"], end_ms=BASE_4H_MS, width_ms=FIVE_MIN_MS),
            },
        },
        availability_mask={
            "BTCUSDT": {"bars_4h": True, "bars_5m": True},
            "ETHUSDT": {"bars_4h": True, "bars_5m": True},
        },
    )
    obs1 = lane.run_cycle(frame1)
    assert len(obs1) == 2
    btc_obs1 = next(o for o in obs1 if o.symbol == "BTCUSDT")
    assert btc_obs1.decision_kind == "DEFER"
    assert btc_obs1.observation_mode == "SHADOW_OBSERVATION"
    assert btc_obs1.batch_sync_count == 2
    assert btc_obs1.revision == 1
    assert btc_obs1.filter_meta["ridge_score"] == "10.600000000000"

    # Simulate process restart: new ShadowLaneV2 instance reloads persisted StrategyStateV2!
    lane_restarted = ShadowLaneV2(scorecard_path)
    lane_restarted.register(plugin)
    loaded_state = lane_restarted.load_state(plugin.spec_v2, "BTCUSDT")
    assert loaded_state is not None and loaded_state.payload["pending_confirmation"] is True

    # Cycle 2 (5m confirmation bar): emits ENTRY_INTENT with empty tp_targets & POST_ONLY_TTL hint
    t2 = BASE_4H_MS + FIVE_MIN_MS
    frame2 = CrossAssetFrameV2(
        generation_id=GEN_SHA,
        cycle_ms=t2 + 500,
        bar_cutoff_ms=t2,
        symbols=("BTCUSDT", "ETHUSDT"),
        evidence_lane="SYNTHETIC_DEV",
        source_origin="FIXTURE",
        source_publication_sha256=PUB_SHA,
        bars={
            "BTCUSDT": {"5m": _make_bars(["104.5", "105", "105.5", "106"], end_ms=t2, width_ms=FIVE_MIN_MS)},
            "ETHUSDT": {"5m": _make_bars(["209", "210", "211", "212"], end_ms=t2, width_ms=FIVE_MIN_MS)},
        },
        availability_mask={
            "BTCUSDT": {"bars_5m": True},
            "ETHUSDT": {"bars_5m": True},
        },
    )
    obs2 = lane_restarted.run_cycle(frame2)
    btc_entry = next(o for o in obs2 if o.symbol == "BTCUSDT")
    assert btc_entry.decision_kind == "ENTRY_INTENT"
    assert btc_entry.revision == 2
    assert btc_entry.tp_targets == ()
    assert btc_entry.stop_price == "98"
    assert btc_entry.exit_policy is not None and btc_entry.exit_policy["has_fixed_tp"] is False
    assert btc_entry.execution_hint is not None and btc_entry.execution_hint["profile"] == "POST_ONLY_TTL"

    # Cycle 3 (5m active position): +1R reached -> X3_PROT emits MODIFY_STOP_INTENT
    t3 = t2 + FIVE_MIN_MS
    pos3 = PositionLifecycleView(
        symbol="BTCUSDT",
        side="LONG",
        entry_vwap=Decimal("106"),
        remaining_qty=Decimal("1"),
        initial_qty=Decimal("1"),
        opened_ms=t2,
        as_of_ms=t3,
        hard_stop_price=Decimal("98"),
        initial_stop_price=Decimal("98"),
        best_favorable_close=Decimal("114"),
    )
    frame3 = CrossAssetFrameV2(
        generation_id=GEN_SHA,
        cycle_ms=t3 + 500,
        bar_cutoff_ms=t3,
        symbols=("BTCUSDT", "ETHUSDT"),
        evidence_lane="SYNTHETIC_DEV",
        source_origin="FIXTURE",
        source_publication_sha256=PUB_SHA,
        bars={
            "BTCUSDT": {"5m": _make_bars(["108", "110", "112", "114"], end_ms=t3, width_ms=FIVE_MIN_MS)},
        },
        availability_mask={"BTCUSDT": {"bars_5m": True}},
    )
    obs3 = lane_restarted.run_cycle(frame3, positions={"BTCUSDT": pos3})
    assert len(obs3) == 1 and obs3[0].decision_kind == "MODIFY_STOP_INTENT"
    assert obs3[0].stop_price == "106"

    # Cycle 4 & 5: 2 consecutive closes below best_favorable_close -> XWAIT then XFAST EXIT_INTENT
    t4 = t3 + FIVE_MIN_MS
    pos4 = PositionLifecycleView(
        symbol="BTCUSDT",
        side="LONG",
        entry_vwap=Decimal("106"),
        remaining_qty=Decimal("1"),
        initial_qty=Decimal("1"),
        opened_ms=t2,
        as_of_ms=t4,
        hard_stop_price=Decimal("106"),
        initial_stop_price=Decimal("98"),
        best_favorable_close=Decimal("114"),
    )
    frame4 = CrossAssetFrameV2(
        generation_id=GEN_SHA,
        cycle_ms=t4 + 500,
        bar_cutoff_ms=t4,
        symbols=("BTCUSDT",),
        evidence_lane="SYNTHETIC_DEV",
        source_origin="FIXTURE",
        source_publication_sha256=PUB_SHA,
        bars={"BTCUSDT": {"5m": _make_bars(["110", "112", "114", "113"], end_ms=t4, width_ms=FIVE_MIN_MS)}},
        availability_mask={"BTCUSDT": {"bars_5m": True}},
    )
    obs4 = lane_restarted.run_cycle(frame4, positions={"BTCUSDT": pos4})
    assert obs4[0].decision_kind == "DEFER" and obs4[0].filter_meta["trigger"] == "XWAIT_HOLD"

    t5 = t4 + FIVE_MIN_MS
    pos5 = PositionLifecycleView(
        symbol="BTCUSDT",
        side="LONG",
        entry_vwap=Decimal("106"),
        remaining_qty=Decimal("1"),
        initial_qty=Decimal("1"),
        opened_ms=t2,
        as_of_ms=t5,
        hard_stop_price=Decimal("106"),
        initial_stop_price=Decimal("98"),
        best_favorable_close=Decimal("114"),
    )
    frame5 = CrossAssetFrameV2(
        generation_id=GEN_SHA,
        cycle_ms=t5 + 500,
        bar_cutoff_ms=t5,
        symbols=("BTCUSDT",),
        evidence_lane="SYNTHETIC_DEV",
        source_origin="FIXTURE",
        source_publication_sha256=PUB_SHA,
        bars={"BTCUSDT": {"5m": _make_bars(["112", "114", "113", "112"], end_ms=t5, width_ms=FIVE_MIN_MS)}},
        availability_mask={"BTCUSDT": {"bars_5m": True}},
    )
    obs5 = lane_restarted.run_cycle(frame5, positions={"BTCUSDT": pos5})
    assert obs5[0].decision_kind == "EXIT_INTENT" and obs5[0].filter_meta["trigger"] == "XFAST_EXIT"

    # Complete observation once and verify append-only / single-completion DB invariants
    assert lane_restarted.complete_observation(
        btc_entry.observation_id,
        outcome_status="COMPLETED",
        completed_ms=t5 + 1000,
        outcome_basis="SHADOW_DYNAMIC_EXIT_OBSERVED",
        mfe_bps="754.71698113",
        mae_bps="-10.0",
        hypothetical_net_return_bps="556.0",
    )
    with pytest.raises(StrategyContractError, match="SHADOW_OUTCOME_ALREADY_TERMINAL"):
        lane_restarted.complete_observation(
            btc_entry.observation_id,
            outcome_status="EXPIRED",
            completed_ms=t5 + 2000,
            outcome_basis="RETRY",
        )

    # Existing ProspectiveScorecard remains 100% compatible with the same SQLite DB
    ProspectiveScorecard(scorecard_path)
    with sqlite3.connect(scorecard_path) as db:
        assert db.execute("PRAGMA application_id").fetchone()[0] == 0x51573253
        assert db.execute("PRAGMA user_version").fetchone()[0] == 0
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        with pytest.raises(sqlite3.DatabaseError, match="IMMUTABLE_SHADOW_OBSERVATION"):
            db.execute("DELETE FROM shadow_v2_observations")


def test_v1_to_v2_adapter_wraps_strategy_protocol():
    class DummyV1Strategy:
        def __init__(self) -> None:
            self._spec = StrategySpec(
                strategy_id="DUMMY_V1_TEST",
                version="1.0",
                parameters={"k": 1},
                data_requirements=DataRequirements(
                    symbols=("BTCUSDT",),
                    raw_frames=("1h",),
                    warmup_bars={"1h": 2},
                    decision_cadence="1h",
                ),
                governance_ceiling="ELIGIBLE_ALLOWED",
                code_sha256=CODE_SHA,
                dependency_digests={"quant-core": DEP_SHA},
            )

        @property
        def spec(self) -> StrategySpec:
            return self._spec

        def evaluate_cycle(self, eval_input: StrategyEvaluationInput) -> StrategyEvaluationOutput:
            assert eval_input.symbol == "BTCUSDT"
            return StrategyEvaluationOutput(
                market_status="EXECUTABLE",
                episode_id="ep-v1-adapted",
                episode_state="EXECUTABLE",
                episode={"direction": "LONG", "expires_at_ms": eval_input.cycle_ms + 3_600_000},
                plan={
                    "entry_price": "100",
                    "hard_stop": "95",
                    "targets": [{"label": "TP1", "price": "110", "fraction": "1"}],
                },
                reasons=("V1_SIGNAL",),
            )

    adapter = V1ToV2StrategyAdapter(DummyV1Strategy())
    assert isinstance(adapter, StrategyPluginV2)
    # Eligible ceiling + ELIGIBLE mode passes Layer 3 check
    assert_layer3_eligible(adapter.spec_v2, observation_mode="ELIGIBLE")
    # But SHADOW_OBSERVATION mode is still blocked from Layer 3
    with pytest.raises(ShadowIsolationError, match="NON_ELIGIBLE_MODE_BLOCKED_FROM_LAYER3"):
        assert_layer3_eligible(adapter.spec_v2, observation_mode="SHADOW_OBSERVATION")

    frame = CrossAssetFrameV2(
        generation_id=GEN_SHA,
        cycle_ms=BASE_4H_MS + 1000,
        bar_cutoff_ms=BASE_4H_MS,
        symbols=("BTCUSDT",),
        evidence_lane="SYNTHETIC_DEV",
        source_origin="FIXTURE",
        source_publication_sha256=PUB_SHA,
        bars={"BTCUSDT": {"1h": _make_bars(["99", "100"], end_ms=BASE_4H_MS, width_ms=3_600_000)}},
        availability_mask={"BTCUSDT": {"bars_1h": True}},
    )
    decision = adapter.evaluate_v2(frame, "BTCUSDT")
    assert decision.decision_kind == "ENTRY_INTENT"
    assert decision.stop_price == Decimal("95")
    assert decision.tp_targets == (TargetLegV2("TP1", Decimal("110"), Decimal("1")),)
    assert decision.exit_policy is not None and decision.exit_policy.policy_kind == "FIXED_TP_SL"
    assert decision.next_state is not None
    assert isinstance(decision.next_state.payload["prior_card"], Mapping)
    assert decision.next_state.payload["prior_card"]["episode_id"] == "ep-v1-adapted"


def test_decision_v2_enforces_mandatory_stop_and_optional_tp():
    # Entry without stop_price fails closed
    with pytest.raises(StrategyContractError, match="ENTRY_STOP_PRICE_REQUIRED"):
        StrategyDecisionV2(
            decision_kind="ENTRY_INTENT",
            symbol="BTCUSDT",
            direction="LONG",
            entry_price=Decimal("100"),
            stop_price=None,
            exit_policy=ExitPolicySpec("DYNAMIC_STOP", has_fixed_tp=False),
            execution_hint=ExecutionPolicyHint("TAKER"),
        )
    # Entry with stop_price and empty tp_targets succeeds
    dec = StrategyDecisionV2(
        decision_kind="ENTRY_INTENT",
        symbol="BTCUSDT",
        direction="SHORT",
        entry_price=Decimal("100"),
        stop_price=Decimal("105"),
        tp_targets=(),
        exit_policy=ExitPolicySpec("DYNAMIC_STOP", has_fixed_tp=False),
        execution_hint=ExecutionPolicyHint("HYBRID", ttl_ms=30_000, fallback_to_taker=True),
    )
    assert dec.tp_targets == () and len(dec.decision_sha256) == 64
    assert isinstance(dec.to_canonical_dict(), dict)
    assert dec.to_canonical_dict()["stop_price"] == "105"
    # Verify canonical hash stability
    assert dec.decision_sha256 == canonical_sha256(dec.to_canonical_dict())
