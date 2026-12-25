"""End-to-end real 127.0.0.1 loopback smoke test across REST, SSE, Preview, Receipts, AI & Attribution."""

from __future__ import annotations

import json
import socket
import threading
import time
from decimal import Decimal

import httpx
import uvicorn
from quant_api.app import create_app
from quant_api.push.notifier import Notification, Severity
from quant_api.push.ntfy import NtfyPushAdapter
from tests.infra20.test_p1_api_push.test_api import (
    EP,
    preview_body,
)
from tests.infra20.test_p1_api_push.test_api import (
    env as _base_env,
)
from tests.infra20.test_p1_api_push.test_api import (
    market_fixture as _base_market_fixture,
)

from quant_core.shadow_v2 import ShadowLaneV2
from quant_core.strategy_v2 import (
    BarV2,
    CrossAssetFrameV2,
    DataRequirementsV2,
    ExecutionPolicyHint,
    ExitPolicySpec,
    StrategyDecisionV2,
    StrategySpecV2,
    StrategyStateV2,
)

market_fixture = _base_market_fixture
api_env = _base_env

TOPICS = {
    Severity.CRITICAL: "crit-smoke",
    Severity.OPPORTUNITY: "opp-smoke",
    Severity.INFO: "info-smoke",
}


class _SmokeShadowPlugin:
    def __init__(self) -> None:
        self._spec = StrategySpecV2(
            strategy_id="SMOKE_SHADOW_V2",
            version="1.0.0",
            parameters={"smoke": True},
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

    @property
    def spec_v2(self) -> StrategySpecV2:
        return self._spec

    def initial_state(self, symbol: str, cycle_ms: int) -> StrategyStateV2:
        return StrategyStateV2(
            self._spec.strategy_id,
            self._spec.version,
            self._spec.spec_sha256,
            symbol,
            1,
            cycle_ms,
            {"smoke": True},
        )

    def evaluate_v2(self, frame, symbol, *, state=None, position=None):
        del state, position
        px = frame.bars[symbol]["4h"][-1].close
        return StrategyDecisionV2(
            decision_kind="ENTRY_INTENT",
            symbol=symbol,
            episode_id="smoke:BTCUSDT:v2",
            direction="LONG",
            entry_price=px,
            stop_price=px - Decimal("5"),
            tp_targets=(),
            exit_policy=ExitPolicySpec("DYNAMIC_SMOKE", has_fixed_tp=False, summary="DYNAMIC_SMOKE_STOP_ONLY"),
            execution_hint=ExecutionPolicyHint("POST_ONLY_TTL", ttl_ms=30_000, fallback_to_taker=True),
            filter_meta={"score": "1.25"},
            batch_sync_count=1,
            expiry_ms=frame.cycle_ms + 3_600_000,
            next_state=self.initial_state(symbol, frame.cycle_ms),
        )


def _next_sse_frame(lines):
    buf = []
    for line in lines:
        if not line and buf:
            return buf
        if line and not line.startswith(":"):
            buf.append(line)
    raise AssertionError("SSE_STREAM_ENDED")


def test_e2e_loopback_rest_sse_preview_receipt_ai_attribution(api_env):
    config, clock, _orig_app, _client, _pub, _priv = api_env
    now = clock[0]
    from dataclasses import replace

    fast_config = replace(config, poll_seconds=0.1)

    def mock_ntfy(request):
        body = json.loads(request.content)
        return httpx.Response(200, json={"event": "message", "topic": body["topic"], "id": "smoke-ack-1"})

    adapter = NtfyPushAdapter(
        "https://ntfy.smoke.invalid",
        TOPICS,
        "synthetic-smoke-token",
        transport=httpx.MockTransport(mock_ntfy),
    )
    app = create_app(fast_config, now=lambda: clock[0], push_adapter=adapter)
    tok = app.state.store.issue(
        "smoke-terminal",
        ["public_read", "private_read", "ai_advisory"],
        now + 120_000,
        now_ms=now,
    )

    # Dispatch a CRITICAL notification to verify 4-state receipt over real HTTP
    crit = Notification(Severity.CRITICAL, "smoke-crit-1", 1, now + 60_000, "GUARDIAN_MISSING_STOP", symbol="BTCUSDT")
    assert app.state.notifier.notify(crit) == "PROVIDER_ACK"

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="warning",
            access_log=False,
            ws="none",
            lifespan="off",
        )
    )
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.started

        headers = {"Authorization": f"Bearer {tok}", "Origin": "http://127.0.0.1:5173"}
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=5) as client:
            # 1) Health + Market + Opportunities + Risk + Ops
            assert client.get("/v1/health").json()["trade_mode"] == "DISABLED"
            assert client.get("/v1/market", headers=headers).json()["freshness_status"] == "AVAILABLE"
            assert client.get("/v1/risk", headers=headers).json()["account_state"] == "READY"

            # 2) SSE initial snapshot -> seed Shadow V2 -> reconnect with Last-Event-ID -> opportunities_changed!
            with client.stream("GET", "/v1/events", headers=headers) as resp:
                assert resp.status_code == 200
                lines = resp.iter_lines()
                initial = _next_sse_frame(lines)
                assert "event: snapshot_required" in initial
                cursor = next(line[4:] for line in initial if line.startswith("id: "))

            # Write Shadow V2 observation while disconnected
            sc_path = fast_config.domain("prospective_scorecard")
            sc_path.chmod(0o600)
            lane = ShadowLaneV2(sc_path)
            lane.register(_SmokeShadowPlugin())
            four_h = 4 * 3_600_000
            cutoff = (now // four_h) * four_h
            lane.run_cycle(
                CrossAssetFrameV2(
                    generation_id="1" * 64,
                    cycle_ms=now - 200,
                    bar_cutoff_ms=cutoff,
                    symbols=("BTCUSDT",),
                    evidence_lane="SYNTHETIC_DEV",
                    source_origin="FIXTURE",
                    source_publication_sha256="2" * 64,
                    bars={
                        "BTCUSDT": {
                            "4h": (
                                BarV2(cutoff - 2 * four_h, cutoff - four_h, Decimal("98"), Decimal("101"), Decimal("97"), Decimal("100"), Decimal("10")),
                                BarV2(cutoff - four_h, cutoff, Decimal("100"), Decimal("106"), Decimal("99"), Decimal("105"), Decimal("10")),
                            )
                        }
                    },
                    availability_mask={"BTCUSDT": {"bars_4h": True}},
                )
            )

            with client.stream("GET", "/v1/events", headers=headers | {"Last-Event-ID": cursor}) as resp:
                lines = resp.iter_lines()
                changed = _next_sse_frame(lines)
                assert "event: opportunities_changed" in changed

            # Verify opportunities now includes Shadow V2
            opps = client.get("/v1/opportunities", headers=headers).json()["opportunities"]
            assert any(o["episode_id"] == "smoke:BTCUSDT:v2" and o["observation_mode"] == "SHADOW_OBSERVATION" for o in opps)

            # 3) Optional-TP POST_ONLY_TTL preview round-trip
            pbody = preview_body()
            pbody["order_type"] = "POST_ONLY_TTL"
            pbody["ttl_ms"] = 30_000
            pbody["tp_targets"] = []
            pbody["strategy_id"] = "SMOKE_SHADOW_V2"
            pbody["exit_policy"] = {
                "policy_kind": "DYNAMIC_SMOKE",
                "has_fixed_tp": False,
                "hard_stop_required": True,
                "summary": "DYNAMIC_SMOKE_STOP_ONLY",
            }
            prev = client.post("/v1/trade/preview", headers=headers, json=pbody).json()
            assert prev["valid"] is True and prev["estimated_net_rr"] is None
            assert prev["exit_policy_summary"] == "DYNAMIC_SMOKE_STOP_ONLY"
            assert prev["legs"][0]["time_in_force"] == "GTX"

            # 4) 4-state push receipt round-trip
            r1 = client.post(
                "/v1/notifications/receipt",
                headers=headers,
                json={"dedupe_key": "smoke-crit-1", "revision": 1, "state": "DEVICE_RECEIPT", "evidence_id": "smoke-dev-1"},
            )
            assert r1.status_code == 200
            r2 = client.post(
                "/v1/notifications/receipt",
                headers=headers,
                json={"dedupe_key": "smoke-crit-1", "revision": 1, "state": "HUMAN_ACTION", "evidence_id": "smoke-hum-1"},
            )
            assert r2.status_code == 200
            assert r2.json()["receipts"] == ["ATTEMPTED", "PROVIDER_ACK", "DEVICE_RECEIPT", "HUMAN_ACTION"]

            # 5) AI streaming fallback round-trip
            ai_frames = []
            with client.stream(
                "POST",
                "/v1/ai/runs",
                headers=headers,
                json={"prompt": "Smoke check BTC", "episode_id": EP, "symbol": "BTCUSDT", "stream": True},
            ) as ai_resp:
                assert ai_resp.status_code == 200
                for line in ai_resp.iter_lines():
                    if line.startswith("event: "):
                        ai_frames.append(line[7:])
            assert "run_started" in ai_frames and "token" in ai_frames and "run_completed" in ai_frames

            # 6) Attribution round-trip
            attr = client.get("/v1/attribution", headers=headers).json()
            assert attr["freshness_status"] == "AVAILABLE"
            assert attr["components"]["shadow_v2_variant"]["count"] == 1
            assert attr["components"]["ai_advice"]["count"] == 1
            assert attr["components"]["execution_lift"]["observed_minus_shadow_bps"] is None
    finally:
        server.should_exit = True
        thread.join(5)
        sock.close()
    assert not thread.is_alive()
