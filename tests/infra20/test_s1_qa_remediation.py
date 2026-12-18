"""Adversarial regression suite closing Sol QA findings S1-01..S1-08 & 2 advisories."""

from __future__ import annotations

import json
from dataclasses import replace
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient
from quant_api.agent.runtime import AgentRuntime, ProviderTurn, ToolCallRequest
from quant_api.app import build_push_adapter, create_app
from quant_api.config import Config
from quant_api.preview import trade_preview
from quant_api.push.notifier import Notification, Severity
from quant_api.readers import market as market_reader
from quant_api.schemas import Preview
from quant_api.streams.sse import EventBuffer
from tests.infra20.test_p1_api_push.test_api import (
    env as _base_env,
)
from tests.infra20.test_p1_api_push.test_api import (
    market_fixture as _base_market_fixture,
)
from tests.infra20.test_p1_api_push.test_api import (
    preview_body,
)
from tests.infra20.test_strategy_v2_shadow import (
    BASE_4H_MS,
    FIVE_MIN_MS,
    FOUR_HOURS_MS,
    GEN_SHA,
    PUB_SHA,
    MockMtfRidgeX3Plugin,
    _build_mock_ridge_artifact,
    _make_bars,
)

from quant_core.shadow_v2 import ShadowIsolationError, ShadowLaneV2, assert_layer3_eligible
from quant_core.strategy_contracts import StrategyContractError
from quant_core.strategy_v2 import (
    BarV2,
    CrossAssetFrameV2,
    DataRequirementsV2,
    ExecutionPolicyHint,
    ExitPolicySpec,
    PositionLifecycleView,
    StrategyDecisionV2,
    StrategySpecV2,
    StrategyStateV2,
)

market_fixture = _base_market_fixture
api_env = _base_env


def test_s1_01_causal_timestamps_deep_immutability_and_position_clock(tmp_path):
    t = BASE_4H_MS
    kw = {
        "generation_id": GEN_SHA,
        "cycle_ms": t + 500,
        "bar_cutoff_ms": t,
        "symbols": ("BTCUSDT",),
        "evidence_lane": "SYNTHETIC_DEV",
        "source_origin": "FIXTURE",
        "source_publication_sha256": PUB_SHA,
    }
    raw_bar = {"end_ms": t, "close": "100"}
    frame = CrossAssetFrameV2(
        **kw,
        bars={"BTCUSDT": {"4h": (raw_bar,)}},
        mark={"BTCUSDT": {"available_ms": t + 400, "price": "100"}},
        quote={"BTCUSDT": {"available_ms": t + 400, "bid": "99.9", "ask": "100.1"}},
        funding={"BTCUSDT": ({"available_ms": t, "rate": "0.0001"},)},
    )
    # Deep immutability: mutating original dict cannot mutate frozen frame
    raw_bar["close"] = "999"
    assert frame.bars["BTCUSDT"]["4h"][0]["close"] == "100"

    # Reject future mark / quote snapshots
    with pytest.raises(StrategyContractError, match="FUTURE_MARK_SNAPSHOT"):
        CrossAssetFrameV2(
            **kw,
            bars={"BTCUSDT": {"4h": ({"end_ms": t, "close": "100"},)}},
            mark={"BTCUSDT": {"available_ms": t + 10_000, "price": "999"}},
        )
    with pytest.raises(StrategyContractError, match="FUTURE_QUOTE_SNAPSHOT"):
        CrossAssetFrameV2(
            **kw,
            bars={"BTCUSDT": {"4h": ({"end_ms": t, "close": "100"},)}},
            quote={"BTCUSDT": {"available_ms": t + 10_000, "bid": "999"}},
        )
    # Reject missing timestamps on mark, quote, funding, oi
    with pytest.raises(StrategyContractError, match="MISSING_FUNDING_TIMESTAMP"):
        CrossAssetFrameV2(
            **kw,
            bars={"BTCUSDT": {"4h": ({"end_ms": t, "close": "100"},)}},
            funding={"BTCUSDT": ({"rate": "0.001"},)},
        )
    with pytest.raises(StrategyContractError, match="MISSING_MARK_TIMESTAMP"):
        CrossAssetFrameV2(
            **kw,
            bars={"BTCUSDT": {"4h": ({"end_ms": t, "close": "100"},)}},
            mark={"BTCUSDT": {"price": "100"}},
        )

    # ShadowLaneV2 rejects future position as_of_ms > frame.cycle_ms and symbol mismatch
    lane = ShadowLaneV2(tmp_path / "radar/prospective_scorecard.sqlite")
    lane.register(MockMtfRidgeX3Plugin(_build_mock_ridge_artifact()))
    future_pos = PositionLifecycleView(
        symbol="BTCUSDT",
        side="LONG",
        entry_vwap=Decimal("100"),
        remaining_qty=Decimal("1"),
        initial_qty=Decimal("1"),
        opened_ms=t,
        as_of_ms=t + FOUR_HOURS_MS,
        hard_stop_price=Decimal("90"),
        initial_stop_price=Decimal("90"),
        best_favorable_close=Decimal("110"),
    )
    with pytest.raises(StrategyContractError, match="FUTURE_POSITION_LIFECYCLE"):
        lane.run_cycle(frame, positions={"BTCUSDT": future_pos})
    bad_sym_pos = PositionLifecycleView(
        symbol="ETHUSDT",
        side="LONG",
        entry_vwap=Decimal("100"),
        remaining_qty=Decimal("1"),
        initial_qty=Decimal("1"),
        opened_ms=t,
        as_of_ms=t,
        hard_stop_price=Decimal("90"),
    )
    with pytest.raises(StrategyContractError, match="POSITION_SYMBOL_MISMATCH"):
        lane.run_cycle(frame, positions={"BTCUSDT": bad_sym_pos})


def test_s1_02_and_s1_03_cycle_idempotency_watermark_and_identity_override(tmp_path):
    t = BASE_4H_MS
    plugin = MockMtfRidgeX3Plugin(_build_mock_ridge_artifact())
    lane = ShadowLaneV2(tmp_path / "radar/prospective_scorecard.sqlite")
    lane.register(plugin)
    frame = CrossAssetFrameV2(
        generation_id=GEN_SHA,
        cycle_ms=t + 500,
        bar_cutoff_ms=t,
        symbols=("BTCUSDT", "ETHUSDT"),
        evidence_lane="SYNTHETIC_DEV",
        source_origin="FIXTURE",
        source_publication_sha256=PUB_SHA,
        bars={
            s: {
                "4h": _make_bars(v, end_ms=t, width_ms=FOUR_HOURS_MS),
                "5m": _make_bars(v, end_ms=t, width_ms=FIVE_MIN_MS),
            }
            for s, v in [("BTCUSDT", ["98", "100", "105"]), ("ETHUSDT", ["196", "200", "210"])]
        },
        availability_mask={s: {"bars_4h": True, "bars_5m": True} for s in ("BTCUSDT", "ETHUSDT")},
    )
    obs1 = lane.run_cycle(frame, persist_no_action=True)
    state1 = lane.load_state(plugin.spec_v2, "BTCUSDT")
    # S1-02: exact replay returns original observations without advancing state or revision
    obs2 = lane.run_cycle(frame, persist_no_action=True)
    state2 = lane.load_state(plugin.spec_v2, "BTCUSDT")
    assert [(x.symbol, x.decision_kind, x.revision) for x in obs1] == [
        (x.symbol, x.decision_kind, x.revision) for x in obs2
    ]
    assert state1 is not None and state2 is not None
    assert state1.state_version == state2.state_version == 2
    assert state1.state_sha256 == state2.state_sha256

    # S1-02: conflicting same-bar replay (different publication) is rejected (no same-bar confirmation)
    same_bar_conflict = replace(frame, source_publication_sha256="9" * 64)
    with pytest.raises(StrategyContractError, match="STALE_OR_OUT_OF_ORDER_FRAME"):
        lane.run_cycle(same_bar_conflict)

    # S1-03: immutable StrategyIdentity cannot be overridden to ELIGIBLE
    elig_spec = replace(plugin.spec_v2, governance_ceiling="ELIGIBLE_ALLOWED")
    shadow_id = elig_spec.identity("SHADOW_OBSERVATION")
    with pytest.raises(ShadowIsolationError, match="CONFLICTING_OBSERVATION_MODE_OVERRIDE"):
        assert_layer3_eligible(shadow_id, observation_mode="ELIGIBLE")
    assert_layer3_eligible(elig_spec.identity("ELIGIBLE"))


def test_s1_04_s1_05_s1_06_s1_07_api_security_preview_memory_and_budget(tmp_path):
    t = BASE_4H_MS
    config = Config(tmp_path)
    app = create_app(config, now=lambda: t)
    store = app.state.store
    priv = store.issue("priv-dev", ["public_read", "private_read", "ai_advisory"], t + 60_000, now_ms=t)
    ai_only = store.issue("ai-only", ["ai_advisory"], t + 60_000, now_ms=t)
    pub = store.issue("pub-only", ["public_read"], t + 60_000, now_ms=t)
    client = TestClient(app)

    # S1-06: GET /v1/ai/memory and ToolBox gate personal memory behind private_read
    p = client.post(
        "/v1/ai/memory",
        headers={"Authorization": f"Bearer {priv}"},
        json={"memory_id": "m-priv", "category": "risk", "lesson": "PRIVATE_CANARY", "owner_approved": True},
    )
    assert p.status_code == 200
    assert client.get("/v1/ai/memory", headers={"Authorization": f"Bearer {ai_only}"}).status_code == 403
    ok_mem = client.get("/v1/ai/memory", headers={"Authorization": f"Bearer {priv}"})
    assert ok_mem.status_code == 200 and "PRIVATE_CANARY" in ok_mem.text
    pub_tool = app.state.toolbox.invoke("get_journal_summary", {}, scopes=frozenset(("public_read",)))
    assert "PRIVATE_CANARY" not in str(pub_tool)

    # S1-04: public_read token gets 403 on receipt submission
    store.claim_notification("qa-push", 1, t + 60_000, "CRITICAL", t, max_critical_attempts=3)
    store.record("qa-push", 1, "PROVIDER_ACK", t, "prov-1")
    r_pub = client.post(
        "/v1/notifications/receipt",
        headers={"Authorization": f"Bearer {pub}"},
        json={"dedupe_key": "qa-push", "revision": 1, "state": "DEVICE_RECEIPT", "evidence_id": "dev-1"},
    )
    assert r_pub.status_code == 403
    assert store.receipts("qa-push", 1) == ("ATTEMPTED", "PROVIDER_ACK")

    # S1-05: preview plan_sha256 binds exit_policy & execution_hint; POST_ONLY_TTL requires ttl_ms
    base = preview_body()
    base.update(
        order_type="POST_ONLY_TTL",
        tp_targets=[],
        ttl_ms=1_000,
        fallback_to_taker=False,
        exit_policy={"policy_kind": "DYNAMIC_X3", "has_fixed_tp": False, "max_hold_bars": 12},
    )
    a = trade_preview(config, t, Preview.model_validate(base), frozenset(("public_read",)))
    base.update(
        ttl_ms=90_000,
        fallback_to_taker=True,
        exit_policy={"policy_kind": "DYNAMIC_XFAST", "has_fixed_tp": False, "max_hold_bars": 900},
    )
    b = trade_preview(config, t, Preview.model_validate(base), frozenset(("public_read",)))
    assert a["valid"] is True and b["valid"] is True
    assert a["plan_sha256"] != b["plan_sha256"]
    assert a["core_plan_sha256"] == b["core_plan_sha256"]

    base.pop("ttl_ms")
    no_ttl = trade_preview(config, t, Preview.model_validate(base), frozenset(("public_read",)))
    assert no_ttl["valid"] is False
    assert "POST_ONLY_TTL_MS_REQUIRED" in no_ttl["rejection_reasons"]
    assert no_ttl["plan_sha256"] is None

    # Contradictory exit_policy vs tp_targets rejected
    conflict = preview_body()
    conflict["exit_policy"] = {"policy_kind": "DYNAMIC_X3", "has_fixed_tp": False}
    bad_pol = trade_preview(config, t, Preview.model_validate(conflict), frozenset(("public_read",)))
    assert bad_pol["valid"] is False
    assert "EXIT_POLICY_CONFLICTING_TP_TARGETS" in bad_pol["rejection_reasons"]

    # S1-07: shared tool budget <= 6 including fallback + incremental generator streaming
    class SevenCallProvider:
        def complete(self, *args, **kwargs):
            del args, kwargs
            return ProviderTurn(
                tool_calls=tuple(ToolCallRequest(str(i), "get_market_context", {}) for i in range(7))
            )

    rt = AgentRuntime(app.state.toolbox, provider=SevenCallProvider())
    actual: list[str] = []
    orig_invoke = app.state.toolbox.invoke

    def counted(*args, **kwargs):
        actual.append(args[0])
        return orig_invoke(*args, **kwargs)

    app.state.toolbox.invoke = counted
    # Verify incremental yield: first event arrives BEFORE any provider/tool call executes
    gen = rt.run_stream(prompt="synthetic", scopes=frozenset(("public_read", "ai_advisory")))
    first_ev, _ = next(gen)
    assert first_ev == "run_started" and len(actual) == 0
    rest = list(gen)
    final_res = rest[-1][1]
    assert final_res["tool_calls"] == len(actual) == 6
    assert final_res["tool_rounds"] == 1


def test_advisories_sse_completion_and_cross_strategy_isolation_and_offline_seam(api_env):
    config, clock, _orig_app, client, pub, priv = api_env
    now = clock[0]
    four_h = FOUR_HOURS_MS

    # S1-08 pragmatic offline seam: market_evidence.sqlite -> CrossAssetFrameV2 -> ShadowLaneV2 -> API RO + Config NtfyPushAdapter
    pub_markets = market_reader.markets(config, now, ("BTCUSDT",))
    btc_mkt = pub_markets["BTCUSDT"]
    bars_4h = tuple(
        BarV2(b.open_ms, b.end_ms, b.open, b.high, b.low, b.close, b.volume)
        for b in btc_mkt.bars["4h"][-2:]
    )
    frame_cutoff = bars_4h[-1].end_ms

    def make_plugin(sid: str):
        spec = StrategySpecV2(
            strategy_id=sid,
            version="1.0.0",
            parameters={"sid": sid},
            data_requirements=DataRequirementsV2(
                symbols=("BTCUSDT",),
                raw_frames=("4h",),
                warmup_bars={"4h": 2},
                primary_entry_cadence="4h",
                active_position_cadence="5m",
            ),
            governance_ceiling="SHADOW_ONLY",
            code_sha256="c" * 64,
            dependency_digests={"quant-core": "d" * 64},
        )

        class _P:
            spec_v2 = spec

            def initial_state(self, sym, cms):
                return StrategyStateV2(spec.strategy_id, spec.version, spec.spec_sha256, sym, 1, cms, {})

            def evaluate_v2(self, frame, sym, *, state=None, position=None):
                del state, position
                px = frame.bars[sym]["4h"][-1].close
                return StrategyDecisionV2(
                    decision_kind="ENTRY_INTENT",
                    symbol=sym,
                    episode_id="shared-ep-collision-test",
                    direction="LONG",
                    entry_price=px,
                    stop_price=px - Decimal("10"),
                    tp_targets=(),
                    exit_policy=ExitPolicySpec("DYNAMIC_X3", has_fixed_tp=False),
                    execution_hint=ExecutionPolicyHint("POST_ONLY_TTL", ttl_ms=30_000, fallback_to_taker=True),
                    expiry_ms=frame.cycle_ms + four_h,
                    next_state=self.initial_state(sym, frame.cycle_ms),
                )

        return _P()

    sc_path = config.domain("prospective_scorecard")
    sc_path.chmod(0o600)
    lane = ShadowLaneV2(sc_path)
    lane.register(make_plugin("SHADOW_ALPHA_ONE"))
    lane.register(make_plugin("SHADOW_ALPHA_TWO"))
    frame = CrossAssetFrameV2(
        generation_id=GEN_SHA,
        cycle_ms=max(now - 500, frame_cutoff + 1000),
        bar_cutoff_ms=frame_cutoff,
        symbols=("BTCUSDT",),
        evidence_lane="SYNTHETIC_DEV",
        source_origin=btc_mkt.source["source_origin"],
        source_publication_sha256=btc_mkt.source["source_publication_sha256"],
        bars={"BTCUSDT": {"4h": bars_4h}},
        availability_mask={"BTCUSDT": {"bars_4h": True}},
    )
    obs = lane.run_cycle(frame)
    # Advisory #2: both strategies persist revision=1 independently without cross-strategy collapse
    assert len(obs) == 2 and all(o.revision == 1 for o in obs)
    opps = client.get("/v1/opportunities", headers=pub).json()["opportunities"]
    shadow_ids = {o["strategy_id"] for o in opps if o["episode_id"] == "shared-ep-collision-test"}
    assert shadow_ids == {"SHADOW_ALPHA_ONE", "SHADOW_ALPHA_TWO"}

    # Advisory #1: completing an existing Shadow observation triggers SSE opportunities_changed
    buf = EventBuffer()
    cursor, _ = buf.poll(config, now, False, None)
    lane.complete_observation(
        obs[0].observation_id,
        outcome_status="COMPLETED",
        completed_ms=obs[0].cycle_ms + 100,
        outcome_basis="SEAM_TEST",
        mfe_bps="100",
        mae_bps="-10",
        hypothetical_net_return_bps="50",
    )
    _cursor2, frames = buf.poll(config, now, False, cursor)
    assert any("opportunities_changed" in f for f in frames)

    # S1-08: explicit Config -> build_push_adapter offline wiring
    ntfy_cfg = replace(
        config,
        ntfy_base_url="https://ntfy.offline.invalid",
        ntfy_topics=(
            ("CRITICAL", "t-crit"),
            ("OPPORTUNITY", "t-opp"),
            ("INFO", "t-info"),
        ),
    )
    sent: list[dict] = []

    def mock_send(request):
        body = json.loads(request.content)
        sent.append(body)
        return httpx.Response(200, json={"event": "message", "topic": body["topic"], "id": "ntfy-ack-1"})

    adapter = build_push_adapter(
        ntfy_cfg, ntfy_token="offline-test-token", transport=httpx.MockTransport(mock_send)
    )
    app2 = create_app(ntfy_cfg, now=lambda: now, push_adapter=adapter)
    n = Notification(Severity.CRITICAL, "seam-crit", 1, now + 60_000, "KILL_SWITCH")
    assert app2.state.notifier.notify(n) == "PROVIDER_ACK"
    assert len(sent) == 1 and sent[0]["topic"] == "t-crit"
    del priv
