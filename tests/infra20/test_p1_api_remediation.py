"""Targeted regression tests for b241a22 QA findings (P1-API-01..03, P2-API-01..02) & V2 projection."""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient
from quant_api.app import create_app
from quant_api.config import Config
from quant_api.push.notifier import Notification, PushNotifier, Severity
from quant_api.push.ntfy import NtfyPushAdapter
from quant_api.streams.sse import EventBuffer
from quant_api.terminal_store import TerminalStore
from tests.infra20.test_p1_api_push.test_api import (
    APPROVAL,
    db_create,
    preview_body,
)
from tests.infra20.test_p1_api_push.test_api import (
    env as _base_env,
)
from tests.infra20.test_p1_api_push.test_api import (
    market_fixture as _base_market_fixture,
)

from quant_core.account_context import RISK_SCHEMA, _snapshot_pin
from quant_core.model import encode
from quant_core.monitoring_contracts import utc_timestamp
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
from quant_transport.layer2_store import CAPTURE_STATUS_DDL
from quant_transport.layer2_store import DDL as ACCOUNT_SCHEMA

market_fixture = _base_market_fixture
api_env = _base_env

NOW = 1_735_689_720_000
BASE_4H = 1_735_689_600_000
FOUR_H = 4 * 3_600_000
TOPICS = {
    Severity.CRITICAL: "critical-fixture",
    Severity.OPPORTUNITY: "opp-fixture",
    Severity.INFO: "info-fixture",
}


class _MockShadowPlugin:
    def __init__(self) -> None:
        self._spec = StrategySpecV2(
            strategy_id="MOCK_SHADOW_DYNAMIC_V2",
            version="2.0.0",
            parameters={"kind": "mock"},
            data_requirements=DataRequirementsV2(
                symbols=("BTCUSDT", "ETHUSDT"),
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
            strategy_id=self._spec.strategy_id,
            strategy_version=self._spec.version,
            spec_sha256=self._spec.spec_sha256,
            symbol=symbol,
            state_version=1,
            updated_ms=cycle_ms,
            payload={"ok": True},
        )

    def evaluate_v2(self, frame, symbol, *, state=None, position=None):
        del state, position
        bars = frame.bars[symbol]["4h"]
        px = bars[-1].close
        return StrategyDecisionV2(
            decision_kind="ENTRY_INTENT",
            symbol=symbol,
            episode_id=f"shadow-v2:{symbol}:rev",
            direction="LONG",
            entry_price=px,
            stop_price=px - Decimal("5"),
            tp_targets=(),
            requested_risk_fraction=Decimal("0.01"),
            exit_policy=ExitPolicySpec(
                policy_kind="DYNAMIC_X3",
                has_fixed_tp=False,
                hard_stop_required=True,
                summary="DYNAMIC_X3_NO_FIXED_TP",
            ),
            execution_hint=ExecutionPolicyHint(
                profile="POST_ONLY_TTL", ttl_ms=45_000, fallback_to_taker=True
            ),
            filter_meta={"score": "1.42", "model": "mock"},
            batch_sync_count=2,
            expiry_ms=frame.cycle_ms + FOUR_H,
            next_state=self.initial_state(symbol, frame.cycle_ms),
        )


def test_p1_api_01_push_receipt_endpoints_and_order(tmp_path):
    calls = []

    def send(request):
        body = json.loads(request.content)
        calls.append(body)
        return httpx.Response(200, json={"event": "message", "topic": body["topic"], "id": "ack-1"})

    adapter = NtfyPushAdapter(
        "https://ntfy.fixture.invalid",
        TOPICS,
        "synthetic-fixture-only",
        transport=httpx.MockTransport(send),
    )
    config = Config(tmp_path)
    app = create_app(config, now=lambda: NOW, push_adapter=adapter)
    pub = app.state.store.issue("pub", ["public_read"], NOW + 60_000, now_ms=NOW)
    priv = app.state.store.issue(
        "priv-device", ["public_read", "private_read"], NOW + 60_000, now_ms=NOW
    )
    pub_headers = {"Authorization": f"Bearer {pub}"}
    headers = {"Authorization": f"Bearer {priv}"}
    client = TestClient(app)

    # Mounted PushNotifier dispatches CRITICAL notification -> PROVIDER_ACK
    notif = Notification(
        Severity.CRITICAL,
        "guardian-stop-1",
        1,
        NOW + 30_000,
        "GUARDIAN_MISSING_STOP",
        symbol="BTCUSDT",
    )
    assert app.state.notifier.notify(notif) == "PROVIDER_ACK"

    # Unacknowledged critical notification listed via GET /v1/notifications
    listed = client.get("/v1/notifications?unacknowledged_critical=true", headers=pub_headers)
    assert listed.status_code == 200
    body = listed.json()
    assert body["unacknowledged_critical_count"] == 1
    assert body["notifications"][0]["states"] == ["ATTEMPTED", "PROVIDER_ACK"]

    # S1-04: public_read-only token cannot submit external receipts (403)
    denied_pub = client.post(
        "/v1/notifications/receipt",
        headers=pub_headers,
        json={
            "dedupe_key": "guardian-stop-1",
            "revision": 1,
            "state": "DEVICE_RECEIPT",
            "evidence_id": "dev-1",
        },
    )
    assert denied_pub.status_code == 403

    # S1-04: UI-fabricated DEVICE_RECEIPT prefix rejected (422)
    fake_ui_dev = client.post(
        "/v1/notifications/receipt",
        headers=headers,
        json={
            "dedupe_key": "guardian-stop-1",
            "revision": 1,
            "state": "DEVICE_RECEIPT",
            "evidence_id": "ui-device_receipt-1",
        },
    )
    assert fake_ui_dev.status_code == 422
    assert fake_ui_dev.json()["reason"] == "DEVICE_RECEIPT_ORIGIN_FORBIDDEN"

    # Out-of-order HUMAN_ACTION before DEVICE_RECEIPT rejected with 409 RECEIPT_ORDER
    bad = client.post(
        "/v1/notifications/receipt",
        headers=headers,
        json={
            "dedupe_key": "guardian-stop-1",
            "revision": 1,
            "state": "HUMAN_ACTION",
            "evidence_id": "human-1",
        },
    )
    assert bad.status_code == 409 and bad.json()["reason"] == "RECEIPT_ORDER"

    # Strict progression: DEVICE_RECEIPT -> HUMAN_ACTION (bound to authenticated device_id)
    dev = client.post(
        "/v1/notifications/receipt",
        headers=headers,
        json={
            "dedupe_key": "guardian-stop-1",
            "revision": 1,
            "state": "DEVICE_RECEIPT",
            "evidence_id": "dev-1",
        },
    )
    assert dev.status_code == 200
    assert dev.json()["device_id"] == "priv-device"
    assert dev.json()["receipts"] == ["ATTEMPTED", "PROVIDER_ACK", "DEVICE_RECEIPT"]

    hum = client.post(
        "/v1/notifications/receipt",
        headers=headers,
        json={
            "dedupe_key": "guardian-stop-1",
            "revision": 1,
            "state": "HUMAN_ACTION",
            "evidence_id": "human-1",
        },
    )
    assert hum.status_code == 200
    assert hum.json()["receipts"] == ["ATTEMPTED", "PROVIDER_ACK", "DEVICE_RECEIPT", "HUMAN_ACTION"]

    # Now unacknowledged_critical list is empty
    after = client.get("/v1/notifications?unacknowledged_critical=true", headers=headers).json()
    assert after["unacknowledged_critical_count"] == 0 and after["notifications"] == []

    # Privacy guard blocks secret-like evidence IDs
    unsafe = client.post(
        "/v1/notifications/receipt",
        headers=headers,
        json={
            "dedupe_key": "guardian-stop-1",
            "revision": 1,
            "state": "HUMAN_ACTION",
            "evidence_id": "secret_key_leak",
        },
    )
    assert unsafe.status_code == 422 and unsafe.json()["reason"] == "UNSAFE_PUSH_REFERENCE"


def test_p1_api_02_critical_bounded_retry_and_episode_id_alignment(tmp_path):
    store = TerminalStore(Config(tmp_path).terminal_db)
    clock = [NOW]
    attempts = [0]

    def flaky_send(request):
        attempts[0] += 1
        body = json.loads(request.content)
        if attempts[0] < 3:
            return httpx.Response(503)
        return httpx.Response(200, json={"event": "message", "topic": body["topic"], "id": "ack-ok"})

    adapter = NtfyPushAdapter(
        "https://ntfy.fixture.invalid",
        TOPICS,
        "synthetic-fixture-only",
        transport=httpx.MockTransport(flaky_send),
    )
    notifier = PushNotifier(store, adapter, lambda: clock[0], max_critical_attempts=3)
    crit = Notification(Severity.CRITICAL, "crit-retry", 1, NOW + 30_000, "KILL_SWITCH")

    # Attempt 1 & 2 fail -> remain ATTEMPTED (not swallowed as DEDUPLICATED!)
    assert notifier.notify(crit) == "ATTEMPTED"
    assert notifier.notify(crit) == "ATTEMPTED"
    # Attempt 3 succeeds -> PROVIDER_ACK
    assert notifier.notify(crit) == "PROVIDER_ACK"
    # Once PROVIDER_ACK is recorded, subsequent calls are DEDUPLICATED
    assert notifier.notify(crit) == "DEDUPLICATED"
    assert attempts[0] == 3

    # Retry bound enforced when all attempts fail
    always_fail = NtfyPushAdapter(
        "https://ntfy.fixture.invalid",
        TOPICS,
        "synthetic-fixture-only",
        transport=httpx.MockTransport(lambda req: httpx.Response(503)),
    )
    bounded = PushNotifier(store, always_fail, lambda: clock[0], max_critical_attempts=2)
    crit2 = Notification(Severity.CRITICAL, "crit-bound", 1, NOW + 30_000, "LIQUIDATION_BUFFER")
    assert bounded.notify(crit2) == "ATTEMPTED"
    assert bounded.notify(crit2) == "ATTEMPTED"
    assert bounded.notify(crit2) == "RETRY_EXHAUSTED"

    # Expired CRITICAL notification does not retry after expiry
    crit3 = Notification(Severity.CRITICAL, "crit-exp", 1, NOW + 500, "GUARDIAN_MISSING_STOP")
    assert bounded.notify(crit3) == "ATTEMPTED"
    clock[0] = NOW + 600
    assert bounded.notify(crit3) == "EXPIRED"

    # Aligned episode_id validation accepts opaque safe IDs (colons, dots, dashes) and rejects forbidden words
    opp = Notification(
        Severity.OPPORTUNITY,
        "opp-aligned",
        1,
        NOW + 10_000,
        "OPPORTUNITY",
        episode_id="v2:BTCUSDT:4h.1735689600000-r1",
        symbol="BTCUSDT",
        direction="LONG",
    )
    assert "episode=v2:BTCUSDT:4h.1735689600000-r1" in opp.body()
    with pytest.raises(ValueError, match="UNSAFE_PUSH_EPISODE"):
        Notification(
            Severity.OPPORTUNITY,
            "opp-bad",
            1,
            NOW + 10_000,
            "OPPORTUNITY",
            episode_id="ep..traversal",
            symbol="BTCUSDT",
            direction="LONG",
        )


def test_p1_api_03_shadow_opportunities_optional_tp_preview_and_sse(api_env):
    config, clock, _app, client, pub, _private = api_env
    # Seed L4 Shadow V2 observation into prospective_scorecard.sqlite
    config.domain("prospective_scorecard").chmod(0o600)
    lane = ShadowLaneV2(config.domain("prospective_scorecard"))
    lane.register(_MockShadowPlugin())
    now = clock[0]
    cutoff = (now // FOUR_H) * FOUR_H
    frame = CrossAssetFrameV2(
        generation_id="1" * 64,
        cycle_ms=now - 500,
        bar_cutoff_ms=cutoff,
        symbols=("BTCUSDT", "ETHUSDT"),
        evidence_lane="SYNTHETIC_DEV",
        source_origin="FIXTURE",
        source_publication_sha256="2" * 64,
        bars={
            "BTCUSDT": {
                "4h": (
                    BarV2(cutoff - 2 * FOUR_H, cutoff - FOUR_H, Decimal("100"), Decimal("102"), Decimal("99"), Decimal("101"), Decimal("10")),
                    BarV2(cutoff - FOUR_H, cutoff, Decimal("101"), Decimal("106"), Decimal("100"), Decimal("105"), Decimal("12")),
                )
            },
            "ETHUSDT": {
                "4h": (
                    BarV2(cutoff - 2 * FOUR_H, cutoff - FOUR_H, Decimal("200"), Decimal("205"), Decimal("198"), Decimal("202"), Decimal("10")),
                    BarV2(cutoff - FOUR_H, cutoff, Decimal("202"), Decimal("212"), Decimal("201"), Decimal("210"), Decimal("12")),
                )
            },
        },
        availability_mask={"BTCUSDT": {"bars_4h": True}, "ETHUSDT": {"bars_4h": True}},
    )

    # Check SSE opportunities_changed picks up shadow V2 lane writes
    buf = EventBuffer()
    cursor, _ = buf.poll(config, now, False, None)
    emitted = lane.run_cycle(frame)
    assert len(emitted) == 2
    _cursor2, frames = buf.poll(config, now, False, cursor)
    assert any("opportunities_changed" in f for f in frames)

    # GET /v1/opportunities projects BOTH eligible B2 and V2 Shadow opportunities
    opps_resp = client.get("/v1/opportunities", headers=pub).json()
    opps = opps_resp["opportunities"]
    modes = {o["observation_mode"] for o in opps}
    assert modes == {"ELIGIBLE", "SHADOW_OBSERVATION"}
    shadow_btc = next(o for o in opps if o["episode_id"] == "shadow-v2:BTCUSDT:rev")
    assert shadow_btc["strategy_id"] == "MOCK_SHADOW_DYNAMIC_V2"
    assert shadow_btc["strategy_version"] == "2.0.0"
    assert len(shadow_btc["spec_sha256"]) == 64
    assert shadow_btc["exit_policy"]["has_fixed_tp"] is False
    assert shadow_btc["execution_hint"]["profile"] == "POST_ONLY_TTL"
    assert shadow_btc["filter_meta"]["score"] == "1.42"
    assert shadow_btc["batch_sync_count"] == 2
    assert shadow_btc["market_status"] == "WATCH"  # never EXECUTABLE

    # Detail view works for V2 Shadow episode_id
    detail = client.get("/v1/opportunities/shadow-v2:BTCUSDT:rev", headers=pub).json()
    assert detail["opportunity"]["strategy_id"] == "MOCK_SHADOW_DYNAMIC_V2"
    assert detail["opportunity"]["scorecard_link"]["observation_mode"] == "SHADOW_OBSERVATION"

    # Optional-TP POST_ONLY_TTL preview with empty tp_targets & dynamic exit_policy
    body = preview_body()
    body["order_type"] = "POST_ONLY_TTL"
    body["tp_targets"] = []
    body["ttl_ms"] = 45_000
    body["fallback_to_taker"] = True
    body["strategy_id"] = "MOCK_SHADOW_DYNAMIC_V2"
    body["exit_policy"] = {
        "policy_kind": "DYNAMIC_X3",
        "has_fixed_tp": False,
        "hard_stop_required": True,
        "summary": "DYNAMIC_X3_STOP_ONLY",
    }
    resp = client.post("/v1/trade/preview", headers=pub, json=body)
    assert resp.status_code == 200
    preview = resp.json()
    assert preview["valid"] is True
    assert preview["estimated_net_rr"] is None
    assert preview["exit_policy_summary"] == "DYNAMIC_X3_STOP_ONLY"
    assert preview["trade_mode"] == "DISABLED"
    assert preview["requested_order_type"] == "POST_ONLY_TTL"
    assert preview["legs"][0]["time_in_force"] == "GTX"
    assert [leg["role"] for leg in preview["legs"]] == ["ENTRY", "SL"]


def test_p2_api_01_per_symbol_isolation_in_panorama(api_env, monkeypatch):
    from quant_api.readers import market as market_reader

    _config, _clock, _app, client, pub, _private = api_env
    original_markets = market_reader.markets

    def corrupted_btc_markets(cfg, now_ms, symbols):
        res = original_markets(cfg, now_ms, symbols)
        # Corrupt BTCUSDT bid/ask to 0 so mid <= 0 while ETHUSDT and SOLUSDT stay healthy
        if "BTCUSDT" in res:
            btc = res["BTCUSDT"]
            bad_ctx = dict(btc.context)
            bad_quote = dict(bad_ctx["quote"])
            bad_quote["values"] = {"bidPrice": "0", "askPrice": "0", "spread": "0"}
            bad_ctx["quote"] = bad_quote
            from dataclasses import replace

            res["BTCUSDT"] = replace(btc, context=bad_ctx)
        return res

    monkeypatch.setattr(market_reader, "markets", corrupted_btc_markets)
    resp = client.get("/v1/market", headers=pub)
    assert resp.status_code == 200
    body = resp.json()
    by_sym = {row["symbol"]: row for row in body["symbols"]}
    assert by_sym["BTCUSDT"]["freshness_status"] == "UNAVAILABLE"
    assert by_sym["ETHUSDT"]["freshness_status"] == "AVAILABLE"
    assert by_sym["SOLUSDT"]["freshness_status"] == "AVAILABLE"
    assert body["freshness_status"] == "STALE"


def test_p2_api_02_same_ms_risk_snapshot_pin_triggers_sse(tmp_path):
    now = NOW
    captured = now - 1000
    stamp = utc_timestamp(captured)
    config = Config(
        tmp_path,
        private_approval_sha256=APPROVAL,
        private_approval_expires_ms=now + 120_000,
    )

    def make_payload(equity: str, avail: str) -> str:
        account = {
            "risk": {
                "schema": RISK_SCHEMA,
                "captured_utc": stamp,
                "freshness": "FRESH",
                "margin_mode": "SINGLE_ASSET",
                "total_equity_usdt": equity,
                "available_margin_usdt": avail,
                "initial_margin_usdt": "0",
                "gross_exposure_usdt": "0",
                "net_exposure_usdt": "0",
                "effective_leverage": "0",
                "open_position_count": 0,
            },
            "position_snapshots": [],
            "context": {
                "schema": "QUANT_ACCOUNT_CONTEXT_V1",
                "status": "FRESH",
                "as_of_utc": stamp,
                "gross_exposure_usdt": "0",
                "net_exposure_usdt": "0",
                "effective_leverage": "0",
                "initial_margin_usdt": "0",
                "available_margin_usdt": avail,
            },
            "positions": [],
        }
        return encode(account)

    p1 = make_payload("1000.00", "1000.00")
    with db_create(config, "account_context", [*ACCOUNT_SCHEMA, CAPTURE_STATUS_DDL]) as db:
        db.execute(
            "INSERT INTO account_snapshot VALUES(1,?,?,?,?,?,?)",
            (APPROVAL, captured, 1000, "boot-1", p1, _snapshot_pin(APPROVAL, captured, 1000, "boot-1", p1)),
        )
        db.execute("INSERT INTO capture_status VALUES(1,1,'AVAILABLE',NULL,NULL,NULL)")
    db.close()

    buf = EventBuffer()
    cursor, _ = buf.poll(config, now, True, None)

    # Update payload at the EXACT SAME captured_ms timestamp (different sha256)
    p2 = make_payload("1050.00", "1050.00")
    with sqlite3.connect(config.domain("account_context")) as db:
        db.execute(
            "UPDATE account_snapshot SET payload=?, sha256=? WHERE id=1",
            (p2, _snapshot_pin(APPROVAL, captured, 1000, "boot-1", p2)),
        )
    db.close()

    _cursor2, frames = buf.poll(config, now, True, cursor)
    assert any("risk_changed" in f for f in frames)
