"""Comprehensive offline verification for V6 Integrated Decision Terminal (CLIENT-07B through CLIENT-10)."""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_v15_client05_sol import (
    _bind,
    _buttons,
    _export,
    _overview,
    _overview_cards,
    _qualified_candidate,
    _text,
)
from test_v15_client06c_release import _assert_budget
from test_w2_fix_b1_integration import NOW, TICK
from test_w2_p0_daily_use_hardening import SENDER, SIGNING_KEY, interaction  # noqa: F401

from quant_agent_bridge.ai_workspace import AI_STATE_VOCABULARY, workspace_ai_state_summary
from quant_agent_bridge.client05_interaction import (
    CapturedMarket,
    Client05Interaction,
    bind_actions,
    overview_binding,
)
from quant_agent_bridge.event_advisory import FixtureAdvisoryV2Backend
from quant_agent_bridge.event_llm_gate import EventAdvisoryPolicy
from quant_agent_bridge.facade import BridgeError
from quant_agent_bridge.feishu_payload import patch_card_request
from quant_agent_bridge.feishu_sender import (
    NATIVE_CARD_UPDATE_DEFAULT_ENABLED,
    NATIVE_CARD_UPDATE_VERIFICATION_STATUS,
    OFFICIAL_FEISHU_PATCH_API_CONTRACT_V1,
    FeishuConfig,
    build_feishu_patch_transport,
    resolve_client05_sender_credentials,
)
from quant_agent_bridge.guardian_incidents import (
    GuardianIncidentLedger,
    GuardianIncidentPolicy,
    incident_fingerprint,
    sanitized_account_scope_digest,
)
from quant_agent_bridge.hermes_adapter import HOME_CHAT, FeishuOrigin
from quant_agent_bridge.hermes_runs_client import FEISHU_ACTION_KEY
from quant_agent_bridge.manual_journal import ManualTradeJournal
from quant_agent_bridge.mtf_regime_view import build_mtf_regime_view, render_mtf_regime_card
from quant_agent_bridge.opportunity_center import (
    lifecycle,
    opportunity_detail_v2,
    project_center,
    project_decision_journal,
    render_center,
    render_decision_journal,
)
from quant_agent_bridge.outbox import (
    CardUpdateKey,
    CardUpdateOutbox,
    SummaryDeliveryKey,
    SummaryDeliveryOutbox,
)
from quant_agent_bridge.risk_center import (
    build_risk_center_view,
    render_incident_detail,
    render_risk_center,
)
from quant_core.account_context import (
    LOCKED_RISK,
    RISK_SCHEMA,
    SINGLE_ASSET,
    AccountRiskSnapshotV1,
    OpenOrderSnapshotV1,
    OpenOrdersSnapshotV1,
    PositionSnapshotV1,
)
from quant_core.model import digest
from quant_core.monitoring_contracts import utc_timestamp
from quant_core.opportunity_triage import TriageCandidate, triage_opportunities
from quant_core.portfolio_risk import OwnerRiskPolicy
from quant_core.position_guardian import DELIVERY_LABEL_NO_LLM, PositionGuardian


def _bind_surface(surface: str, snapshot: str, symbol: str | None = None):
    return bind_actions(
        surface, snapshot, chat_id=HOME_CHAT, sender_open_id=SENDER, signing_key=SIGNING_KEY, symbol=symbol,
    )


def _make_feishu_config(tmp_path: Path, *, enable_patch: bool = False, native_radar: bool = True):
    cfg = tmp_path / "feishu.json"
    raw = json.dumps({
        "app_id": "cli_fixture_app",
        "app_secret": "fixture_secret_value_000",
        "receive_id": HOME_CHAT,
        "receive_id_type": "chat_id",
        "native_radar_cards": native_radar,
        "enable_native_card_update": enable_patch,
    }).encode("utf-8")
    cfg.write_bytes(raw)
    cfg.chmod(0o600)
    return cfg, sha256(raw).hexdigest(), FeishuConfig.from_bytes(raw)


def _fresh_account(now_ms: int, *, open_positions: int = 1, gross: str = "5000", net: str = "5000",
                   equity: str = "10000", leverage: str = "0.5", freshness: str = "FRESH"):
    if freshness == "UNAVAILABLE_LOCKED":
        return LOCKED_RISK
    return AccountRiskSnapshotV1(
        schema=RISK_SCHEMA,
        captured_utc=utc_timestamp(now_ms),
        freshness=freshness,
        margin_mode=SINGLE_ASSET,
        total_equity_usdt=equity,
        available_margin_usdt="8000",
        initial_margin_usdt="1000" if open_positions else "0",
        gross_exposure_usdt=gross,
        net_exposure_usdt=net,
        effective_leverage=leverage,
        open_position_count=open_positions,
    )


def _pos(symbol="BTCUSDT", *, side="BOTH", qty="0.1", entry="50000", mark="50000",
         notional="5000", pnl="0", liq="42000"):
    return PositionSnapshotV1(
        symbol=symbol,
        side=side,
        position_qty=qty,
        entry_price=entry,
        mark_price=mark,
        notional_usdt=notional,
        unrealized_pnl_usdt=pnl,
        margin_mode=SINGLE_ASSET,
        liquidation_price=liq,
    )


def _stop_order(order_id="ord1", *, symbol="BTCUSDT", side="SELL", pos_side="BOTH",
                category="NORMAL", stop_price="49000", qty="0.1", close_position=False,
                now_ms=NOW):
    return OpenOrderSnapshotV1(
        order_id=order_id,
        symbol=symbol,
        side=side,
        order_type="ALGO_STOP_MARKET" if category == "ALGO" else "STOP_MARKET",
        category=category,
        reduce_only=True,
        price=None,
        stop_price=stop_price,
        orig_qty=qty,
        status="NEW",
        updated_utc=utc_timestamp(now_ms),
        position_side=pos_side,
        executed_qty="0",
        remaining_qty=qty,
        close_position=close_position,
    )


# =============================================================================
# 1. CLIENT-07B: Official Feishu PATCH Contract, Callback Wiring & Vocabulary
# =============================================================================

def test_official_feishu_patch_contract_and_mock_transport(private_state):
    assert NATIVE_CARD_UPDATE_VERIFICATION_STATUS == "NOT_VERIFIED"
    assert NATIVE_CARD_UPDATE_DEFAULT_ENABLED is False
    assert OFFICIAL_FEISHU_PATCH_API_CONTRACT_V1["docs_verification_status"] == "DOCS_VERIFIED_LIVE_UNVERIFIED"
    assert OFFICIAL_FEISHU_PATCH_API_CONTRACT_V1["method"] == "PATCH"
    assert OFFICIAL_FEISHU_PATCH_API_CONTRACT_V1["path_template"] == "/open-apis/im/v1/messages/{message_id}"

    # Old FeishuConfig without enable_native_card_update stays valid and defaults False.
    old_raw = json.dumps({
        "app_id": "cli_old", "app_secret": "old_secret_123",
        "receive_id": HOME_CHAT, "receive_id_type": "chat_id",
    }).encode()
    old_cfg = FeishuConfig.from_bytes(old_raw)
    assert old_cfg.enable_native_card_update is False

    # Non-boolean flag fails closed.
    bad_raw = json.dumps({
        "app_id": "cli_old", "app_secret": "old_secret_123",
        "receive_id": HOME_CHAT, "receive_id_type": "chat_id",
        "enable_native_card_update": "true",
    }).encode()
    with pytest.raises(BridgeError, match="FEISHU_CONFIG_INVALID"):
        FeishuConfig.from_bytes(bad_raw)

    # Precondition checks on patch_card_request: requires schema 2.0 and update_multi=True.
    with pytest.raises(ValueError, match="FEISHU_PATCH_CARD_PRECONDITION_FAILED"):
        patch_card_request({"schema": "2.0", "config": {}, "body": {"elements": []}})

    valid_card = {
        "schema": "2.0",
        "config": {"update_multi": True},
        "body": {"elements": [{"tag": "markdown", "content": "verified update"}]},
    }
    body = patch_card_request(valid_card)
    assert set(body.keys()) == {"content"}
    assert json.loads(body["content"]) == valid_card

    # Mocked HTTP transport checks exact method, path, headers, body, ACK, rejection, and unknown.
    calls = []

    def fake_http(method, path, headers, body_bytes, timeout_s):
        calls.append((method, path, dict(headers), json.loads(body_bytes.decode("utf-8")), timeout_s))
        return 200, {"code": 0, "msg": "success", "data": {}}

    _, _, cfg_disabled = _make_feishu_config(private_state / "d1", enable_patch=False) if False else (
        _make_feishu_config(private_state, enable_patch=False)
    )
    key = CardUpdateKey("om_patch_valid_01", HOME_CHAT, "ep-1", "cand-1", "a" * 64, 2, "EXECUTABLE", "b" * 64)
    transport = build_feishu_patch_transport(
        http_request=fake_http,
        token_provider=lambda c: "t-mock-tenant-token-123456",
        clock_ms=lambda: NOW,
        original_created_ms_lookup=lambda mid: NOW - 3600_000,
    )
    with pytest.raises(BridgeError, match="CARD_UPDATE_DEFAULT_OFF_NOT_VERIFIED"):
        transport("om_patch_valid_01", valid_card, key, cfg_disabled)

    _, _, cfg_enabled = _make_feishu_config(private_state, enable_patch=True)
    status, outcome = transport("om_patch_valid_01", valid_card, key, cfg_enabled)
    assert status == 200 and outcome["code"] == 0
    assert len(calls) == 1
    method, path, headers, payload, _ = calls[0]
    assert method == "PATCH"
    assert path == "/open-apis/im/v1/messages/om_patch_valid_01"
    assert headers["Authorization"] == "Bearer t-mock-tenant-token-123456"
    assert headers["Content-Type"] == "application/json; charset=utf-8"
    assert set(payload.keys()) == {"content"}

    # Bulk message IDs (bm_...) are strictly rejected.
    bm_key = CardUpdateKey("bm_bulk_forbidden", HOME_CHAT, "ep-1", "cand-1", "a" * 64, 2, "EXECUTABLE", "b" * 64)
    with pytest.raises(BridgeError, match="CARD_UPDATE_IDENTITY_INVALID"):
        transport("bm_bulk_forbidden", valid_card, bm_key, cfg_enabled)

    # Message older than 14 days is rejected.
    old_transport = build_feishu_patch_transport(
        http_request=fake_http,
        token_provider=lambda c: "t-mock-tenant-token-123456",
        clock_ms=lambda: NOW,
        original_created_ms_lookup=lambda mid: NOW - (15 * 86_400_000),
    )
    with pytest.raises(BridgeError, match="CARD_UPDATE_MESSAGE_EXPIRED_14D"):
        old_transport("om_patch_valid_01", valid_card, key, cfg_enabled)

    # 500 / 429 / timeout map to ambiguous (None, {}) so outbox records UNKNOWN_UPDATE without resend.
    for bad_resp in ((500, {}), (429, {}), (200, {"msg": "no_code"})):
        t_amb = build_feishu_patch_transport(
            http_request=lambda *a, r=bad_resp: r,
            token_provider=lambda c: "t-mock-tenant-token-123456",
        )
        assert t_amb("om_patch_valid_01", valid_card, key, cfg_enabled) == (None, {})

    # 400 / 200 non-zero code map to explicit rejection.
    t_rej = build_feishu_patch_transport(
        http_request=lambda *a: (200, {"code": 230001, "msg": "invalid card"}),
        token_provider=lambda c: "t-mock-tenant-token-123456",
    )
    assert t_rej("om_patch_valid_01", valid_card, key, cfg_enabled) == (200, {"code": 230001, "msg": "invalid card"})


def test_radar_callback_credential_wiring_and_renderer_isolation(private_state):
    # Renderer opt-in alone never activates interactive credentials.
    assert resolve_client05_sender_credentials(None, approved_destination=HOME_CHAT, credentials_directory=None) == (None, None)
    assert resolve_client05_sender_credentials(
        {"enabled": False}, approved_destination=HOME_CHAT, credentials_directory=None,
    ) == (None, None)

    # Protected pairing policy + credentials directory.
    policy_path = private_state / "pairing.json"
    policy_path.write_text(json.dumps({SENDER: {"paired": True}}))
    policy_path.chmod(0o600)

    creds = private_state / "creds"
    creds.mkdir(mode=0o700)
    key_file = creds / FEISHU_ACTION_KEY
    key_file.write_bytes(SIGNING_KEY)
    key_file.chmod(0o400)

    aud, sk = resolve_client05_sender_credentials(
        {"enabled": True, "pairing_policy": str(policy_path), "audience_open_id": SENDER},
        approved_destination=HOME_CHAT,
        credentials_directory=creds,
    )
    assert aud == SENDER and sk == SIGNING_KEY

    # Wrong destination chat rejected fail-closed.
    with pytest.raises(BridgeError):
        resolve_client05_sender_credentials(
            {"enabled": True, "pairing_policy": str(policy_path), "audience_open_id": SENDER},
            approved_destination="oc_wrong_chat_id_999",
            credentials_directory=creds,
        )

    # Unpaired audience rejected fail-closed.
    with pytest.raises(BridgeError):
        resolve_client05_sender_credentials(
            {"enabled": True, "pairing_policy": str(policy_path), "audience_open_id": "ou_unpaired_user_001"},
            approved_destination=HOME_CHAT,
            credentials_directory=creds,
        )

    # Non-boolean enabled rejected fail-closed.
    with pytest.raises(BridgeError, match="CLIENT05_CALLBACK_CONFIG_INVALID"):
        resolve_client05_sender_credentials(
            {"enabled": 1, "pairing_policy": str(policy_path), "audience_open_id": SENDER},
            approved_destination=HOME_CHAT,
            credentials_directory=creds,
        )


def test_ai_state_vocabulary_and_verified_only_metrics():
    expected_codes = {
        "INELIGIBLE", "QUEUED", "RUNNING", "VERIFIED", "FAILED", "POLICY_SKIP",
        "STALE", "EXPIRED", "INVOCATION_UNKNOWN", "DELIVERY_PENDING", "DELIVERED",
        "DELIVERY_UNKNOWN", "CLICK_FALLBACK",
    }
    assert set(AI_STATE_VOCABULARY.keys()) == expected_codes

    # Unverified / failed / unknown outcomes never expose receipt metrics.
    lost = workspace_ai_state_summary({
        "state": "FAILED", "invocation": "UNKNOWN", "delivery": "NOT_ATTEMPTED",
        "metrics": {"model_executed": "should-not-leak", "total_tokens": 999},
    })
    assert lost["code"] == "INVOCATION_UNKNOWN"
    assert lost["verified_receipt"] is None

    # Verified outcomes expose metrics and map delivery states distinctly.
    base_verified = {
        "state": "VERIFIED", "invocation": "RETURNED", "verified_ms": NOW,
        "metrics": {"route": "FAST", "model_requested": "m1", "model_executed": "m1",
                    "output_tokens_scope": "HERMES_SESSION", "total_tokens": 1200, "latency_ms": 420},
    }
    assert workspace_ai_state_summary(base_verified | {"delivery": "READY"})["code"] == "DELIVERY_PENDING"
    assert workspace_ai_state_summary(base_verified | {"delivery": "UPDATED"})["code"] == "DELIVERED"
    assert workspace_ai_state_summary(base_verified | {"delivery": "AMBIGUOUS"})["code"] == "DELIVERY_UNKNOWN"
    fb = workspace_ai_state_summary(base_verified | {"delivery": "FALLBACK"})
    assert fb["code"] == "CLICK_FALLBACK"
    assert fb["verified_receipt"]["total_tokens"] == 1200
    assert fb["verified_receipt"]["latency_ms"] == 420


# =============================================================================
# 2. CLIENT-08: Opportunity Center (6 Lifecycles, Orthogonal Attention, Undo) + Journal
# =============================================================================

def test_opportunity_center_six_lifecycles_attention_undo_and_journal(private_state, interaction):  # noqa: F811
    card, _context = _qualified_candidate()
    ep_id = card["episode_id"]
    actor = "human:" + digest(["feishu-human", SENDER])

    # Verify all 6 canonical market lifecycles.
    assert lifecycle({"market_status": "NOT_EVALUATED", "episode": {}}, NOW) == "DISCOVERED"
    assert lifecycle({"market_status": "WATCH", "episode_state": "CANDIDATE", "episode": {"expires_at_ms": NOW + 60_000}}, NOW) == "OBSERVING"
    assert lifecycle({"market_status": "EXECUTABLE", "episode_state": "TRIGGERED", "episode": {"expires_at_ms": NOW + 60_000}}, NOW) == "CONFIRMED"
    assert lifecycle({"market_status": "INVALID", "episode_state": "INVALID", "episode": {}}, NOW) == "INVALID"
    assert lifecycle({"market_status": "WATCH", "episode": {"expires_at_ms": NOW - 1}}, NOW) == "EXPIRED"
    assert lifecycle({"market_status": "EXECUTABLE", "episode": {}}, NOW, delivered_status="SUPERSEDED") == "CLOSED"

    # Orthogonal attention transitions: UNTRACKED -> FOLLOWED -> SKIPPED -> UNDO -> RE-FOLLOWED (idempotent!).
    wl = interaction.watchlist
    assert wl.effective_attention(ep_id)[0] == "UNTRACKED"
    wl.transition(
        episode_id=ep_id, symbol=card["symbol"], source_card_id=card["card_id"],
        state="WATCH", actor_principal=actor, idempotency_key="k1", note="watching", now_ms=NOW,
    )
    assert wl.effective_attention(ep_id)[0] == "FOLLOWED"
    # Undo clears effective attention to UNTRACKED while preserving history.
    u1 = wl.undo_attention(episode_id=ep_id, symbol=card["symbol"], actor_principal=actor,
                           idempotency_key="k_undo_1", now_ms=NOW + 1000)
    u2 = wl.undo_attention(episode_id=ep_id, symbol=card["symbol"], actor_principal=actor,
                           idempotency_key="k_undo_1", now_ms=NOW + 1000)
    assert u1 == u2 and u1["attention_state"] == "UNTRACKED"
    assert wl.effective_attention(ep_id)[0] == "UNTRACKED"
    # Re-following after undo works and updates state cleanly!
    wl.transition(
        episode_id=ep_id, symbol=card["symbol"], source_card_id=card["card_id"],
        state="WATCH", actor_principal=actor, idempotency_key="k_refollow", note="refollow", now_ms=NOW + 2000,
    )
    assert wl.effective_attention(ep_id)[0] == "FOLLOWED"
    events = wl.attention_events(ep_id)
    assert [e["action"] for e in events] == ["WATCH", "UNDO", "WATCH"]

    # Historical/stale AI remains visible as historical, NEVER current!
    old_card = copy.deepcopy(card)
    old_card["card_id"] = "1" * 64
    old_card["evaluated_ms"] = NOW - 60_000
    old_card["evaluation_receipt"] = dict(card["evaluation_receipt"], source_publication_sha256="2" * 64)
    old_adv = SimpleNamespace(
        verification_status="VERIFIED",
        source_card_id=old_card["card_id"],
        core_market_status=old_card["market_status"],
        source_publication_sha256="2" * 64,
        generated_utc=utc_timestamp(NOW - 30_000),
        routing_tier="FAST",
        grounded_thesis="历史快照研判结论",
        symbol=card["symbol"],
        model_requested="m1",
        model_executed="m1",
        advisory_id="adv_old_01",
    )
    facade = SimpleNamespace(
        state=private_state,
        latest_cards=lambda symbol=None: [card],
        card_detail=lambda cid: old_card if cid == old_card["card_id"] else card,
        episode_history=lambda eid, *, limit: [old_card, card],
    )
    entries = project_center(facade, wl, ("BTCUSDT", "ETHUSDT", "SOLUSDT", "HYPEUSDT", "LINKUSDT"), NOW,
                             lifecycle_filter="CONFIRMED", attention_filter="FOLLOWED")
    assert len(entries) == 1 and entries[0].attention_state == "FOLLOWED"
    timeline, current_adv, hist_adv = opportunity_detail_v2(
        facade, wl, entries[0], NOW + 5000, manual_advisories=lambda cids: (old_adv,),
    )
    assert current_adv is None
    assert hist_adv is old_adv
    assert any("历史 AI" in row[1] for row in timeline)

    # Decision Journal projection separates provenance lanes strictly.
    journal = ManualTradeJournal(private_state / "manual_trade_journal.sqlite", decision_db_path=private_state / "decision.sqlite")
    journal.record_event(
        trade_id="manual_trade_001",
        event_kind="TRADE_OPEN",
        operator_id=actor,
        operator_event_id="op_ev_001",
        symbol=card["symbol"],
        direction="LONG",
        reported_venue_ms=NOW + 3000,
        linkage_type="NO_CARD_DISCRETIONARY",
        entry_price="50000",
        quantity_base="0.1",
        note="manual entry log",
    )
    j_items = project_decision_journal(
        watchlist=wl,
        manual_journal=journal,
        verified_advisories=(old_adv,),
        exchange_observations=({"symbol": card["symbol"], "timestamp_ms": NOW + 4000, "ref_id": "fill_999"},),
        scorecard_observations=({"symbol": card["symbol"], "timestamp_ms": NOW + 5000, "sample_id": "sc_1"},),
    )
    sources = {item.source for item in j_items}
    assert sources == {
        "WATCHLIST_ATTENTION", "MANUAL_JOURNAL", "VERIFIED_AI_ADVISORY",
        "EXCHANGE_OBSERVATION", "PROSPECTIVE_SCORECARD",
    }
    j_card = render_decision_journal(
        j_items,
        symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT", "HYPEUSDT", "LINKUSDT"),
        action=_bind_surface("journal", "a" * 64),
    )
    _assert_budget(j_card)
    assert "口径隔离" in _text(j_card)
    _export("v6_decision_journal.json", {"decision_journal": j_card})


# =============================================================================
# 3. CLIENT-09A: Guardian Incident Lifecycle (Dedup, Multi-leg, Escalation, Gap, Recovery, Reopen)
# =============================================================================

def test_guardian_incident_lifecycle_full_state_machine(private_state):
    ledger = GuardianIncidentLedger(
        private_state,
        policy=GuardianIncidentPolicy(reminder_interval_ms=900_000, max_reminders=2, worsening_delta_pct=Decimal("0.005")),
    )
    scope = sanitized_account_scope_digest("owner_primary_usdm")
    assert len(scope) == 64

    # PII / secrets rejected at boundary!
    for forbidden in ("my_api_key=123", "user@example.com", "sk-secret-token", "cli_abc123"):
        with pytest.raises(BridgeError, match="GUARDIAN_PRIVATE_IDENTIFIER_FORBIDDEN"):
            sanitized_account_scope_digest(forbidden)

    guardian = PositionGuardian(universe_symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT", "HYPEUSDT", "LINKUSDT"))
    empty_orders = lambda ts: OpenOrdersSnapshotV1(utc_timestamp(ts), "OK", "OK", ())

    # Tick 1: Off-universe DOGEUSDT unprotected LONG + BTCUSDT hedge LONG & SHORT (separate legs!)
    r1 = guardian.evaluate(
        now_ms=NOW,
        account=_fresh_account(NOW, open_positions=3, gross="15000", net="5000", leverage="1.5"),
        positions=(
            _pos("BTCUSDT", side="LONG", qty="0.1", mark="50000", liq="45000"),
            _pos("BTCUSDT", side="SHORT", qty="-0.1", mark="50000", notional="-5000", liq="55000"),
            _pos("DOGEUSDT", side="BOTH", qty="1000", entry="0.2", mark="0.2", notional="200", liq="0.1"),
        ),
        open_orders=empty_orders(NOW),
    )
    t1 = ledger.ingest_report(r1, account_scope_digest=scope, now_ms=NOW)
    unprot_t1 = [tr for tr in t1 if tr.incident.alert_type == "MISSING_PROTECTIVE_STOP"]
    assert len(unprot_t1) == 3  # BTC LONG, BTC SHORT, DOGE BOTH — NEVER merged!
    assert len({tr.incident.incident_id for tr in unprot_t1}) == 3
    assert any(tr.incident.symbol == "DOGEUSDT" and tr.incident.is_off_universe for tr in unprot_t1)
    assert all(tr.action == "OPENED" and tr.should_notify and tr.notify_reason == "INITIAL_CRITICAL" for tr in unprot_t1)

    # Tick 2 (+60s): Same positions, different generated_utc & alert_id -> deduped, occurrence_count == 2, NO spam!
    r2 = guardian.evaluate(
        now_ms=NOW + 60_000,
        account=_fresh_account(NOW + 60_000, open_positions=3, gross="15000", net="5000", leverage="1.5"),
        positions=(
            _pos("BTCUSDT", side="LONG", qty="0.1", mark="50010", liq="45000"),
            _pos("BTCUSDT", side="SHORT", qty="-0.1", mark="50010", notional="-5001", liq="55000"),
            _pos("DOGEUSDT", side="BOTH", qty="1000", entry="0.2", mark="0.2", notional="200", liq="0.1"),
        ),
        open_orders=empty_orders(NOW + 60_000),
    )
    # Confirm quant_core indeed emitted different alert_ids across ticks!
    assert {a.alert_id for a in r1.alerts}.isdisjoint({a.alert_id for a in r2.alerts})
    t2 = ledger.ingest_report(r2, account_scope_digest=scope, now_ms=NOW + 60_000)
    unprot_t2 = [tr for tr in t2 if tr.incident.alert_type == "MISSING_PROTECTIVE_STOP"]
    assert len(unprot_t2) == 3
    assert all(tr.action == "UPDATED_DEDUP" and not tr.should_notify and tr.incident.occurrence_count == 2 for tr in unprot_t2)

    # Tick 3 (+900s): Reminder cadence fires ONCE, then stops after max_reminders=2.
    t3 = ledger.ingest_report(
        guardian.evaluate(
            now_ms=NOW + 900_000,
            account=_fresh_account(NOW + 900_000, open_positions=3, gross="15000", net="5000", leverage="1.5"),
            positions=(
                _pos("BTCUSDT", side="LONG", qty="0.1", mark="50000", liq="45000"),
                _pos("BTCUSDT", side="SHORT", qty="-0.1", mark="50000", notional="-5000", liq="55000"),
                _pos("DOGEUSDT", side="BOTH", qty="1000", entry="0.2", mark="0.2", notional="200", liq="0.1"),
            ),
            open_orders=empty_orders(NOW + 900_000),
        ),
        account_scope_digest=scope,
        now_ms=NOW + 900_000,
    )
    rem_t3 = [tr for tr in t3 if tr.incident.alert_type == "MISSING_PROTECTIVE_STOP"]
    assert all(tr.action == "REMINDER_DUE" and tr.should_notify and tr.notify_reason == "REMINDER" and tr.incident.reminder_count == 1 for tr in rem_t3)

    # Tick 4 (+960s): Stale/missing snapshot -> OBSERVATION_GAP (NEVER RECOVERED!).
    r_gap = guardian.evaluate(now_ms=NOW + 960_000, account=None, positions=(), open_orders=None)
    t_gap = ledger.ingest_report(r_gap, account_scope_digest=scope, now_ms=NOW + 960_000)
    gaps = [tr for tr in t_gap if tr.action == "OBSERVATION_GAP"]
    assert len(gaps) == 3
    assert all(tr.incident.state == "OBSERVATION_GAP" and tr.incident.recovered_ms is None for tr in gaps)

    # Tick 5 (+1020s): Fresh authoritative observation with protective stops on all 3 -> RECOVERED + ONE recovery notice!
    protected_orders = OpenOrdersSnapshotV1(
        utc_timestamp(NOW + 1020_000), "OK", "OK", (
            _stop_order("s1", symbol="BTCUSDT", side="SELL", pos_side="LONG", category="NORMAL", stop_price="48000", qty="0.1", now_ms=NOW + 1020_000),
            _stop_order("s2", symbol="BTCUSDT", side="BUY", pos_side="SHORT", category="ALGO", stop_price="52000", qty="0.1", now_ms=NOW + 1020_000),
            _stop_order("s3", symbol="DOGEUSDT", side="SELL", pos_side="BOTH", category="ALGO", stop_price="0.18", qty="1000", now_ms=NOW + 1020_000),
        ),
    )
    r_rec = guardian.evaluate(
        now_ms=NOW + 1020_000,
        account=_fresh_account(NOW + 1020_000, open_positions=3, gross="15000", net="5000", leverage="1.5"),
        positions=(
            _pos("BTCUSDT", side="LONG", qty="0.1", mark="50000", liq="45000"),
            _pos("BTCUSDT", side="SHORT", qty="-0.1", mark="50000", notional="-5000", liq="55000"),
            _pos("DOGEUSDT", side="BOTH", qty="1000", entry="0.2", mark="0.2", notional="200", liq="0.1"),
        ),
        open_orders=protected_orders,
    )
    t_rec = ledger.ingest_report(r_rec, account_scope_digest=scope, now_ms=NOW + 1020_000)
    recovered = [tr for tr in t_rec if tr.action == "RECOVERED"]
    assert len(recovered) >= 3
    assert all(tr.incident.state == "RECOVERED" and tr.should_notify and tr.notify_reason == "RECOVERY" for tr in recovered)

    # Tick 6 (+1080s): Restart ledger + condition reappears -> linked REOPENED episode (episode_seq == 2)!
    restarted = GuardianIncidentLedger(private_state)
    r_reopen = guardian.evaluate(
        now_ms=NOW + 1080_000,
        account=_fresh_account(NOW + 1080_000, open_positions=1, gross="5000", net="5000", leverage="0.5"),
        positions=(_pos("BTCUSDT", side="LONG", qty="0.1", mark="50000", liq="45000"),),
        open_orders=empty_orders(NOW + 1080_000),
    )
    t_reopen = restarted.ingest_report(r_reopen, account_scope_digest=scope, now_ms=NOW + 1080_000)
    reopened = [tr for tr in t_reopen if tr.action == "REOPENED"]
    assert len(reopened) == 1
    assert reopened[0].incident.episode_seq == 2
    assert reopened[0].incident.reopened_from_incident_id is not None
    assert reopened[0].should_notify and reopened[0].notify_reason == "REOPENED"

    # Notification outbox: ambiguous ACK -> UNKNOWN_DELIVERY -> blocks duplicate send -> explicit reconcile!
    sent_calls = []

    def flaky_sender(transition, nkey):
        sent_calls.append(nkey)
        raise TimeoutError("simulated timeout")

    out1 = restarted.dispatch_notification(reopened[0], sender=flaky_sender, now_ms=NOW + 1080_000)
    assert out1["status"] == "UNKNOWN_DELIVERY" and out1["bypass_llm"] is True
    out2 = restarted.dispatch_notification(reopened[0], sender=flaky_sender, now_ms=NOW + 1081_000)
    assert out2["status"] == "UNKNOWN_DELIVERY" and len(sent_calls) == 1  # NO blind duplicate resend!
    rec = restarted.reconcile_notification(out1["notification_key"], message_id="om_guardian_ack_01", now_ms=NOW + 1082_000)
    assert rec["status"] == "SENT" and rec["message_id"] == "om_guardian_ack_01"
    out3 = restarted.dispatch_notification(reopened[0], sender=flaky_sender, now_ms=NOW + 1083_000)
    assert out3["status"] == "ALREADY_SENT" and len(sent_calls) == 1

    # Material worsening (liquidation distance narrowing >= 0.5%) triggers immediate MATERIAL_WORSENING notification!
    r_worse = guardian.evaluate(
        now_ms=NOW + 1140_000,
        account=_fresh_account(NOW + 1140_000, open_positions=1, gross="4700", net="4700", leverage="0.47"),
        positions=(_pos("BTCUSDT", side="LONG", qty="0.1", mark="47000", notional="4700", liq="45000"),),
        open_orders=empty_orders(NOW + 1140_000),
    )
    t_worse = restarted.ingest_report(r_worse, account_scope_digest=scope, now_ms=NOW + 1140_000)
    worsened = [tr for tr in t_worse if tr.incident.alert_type == "MISSING_PROTECTIVE_STOP"]
    assert worsened[0].action == "WORSENED" and worsened[0].should_notify and worsened[0].notify_reason == "MATERIAL_WORSENING"

    # Incident Detail card fits wire budget & has zero trade buttons!
    inc_card = render_incident_detail(
        worsened[0].incident,
        notifications=restarted.incident_notifications(worsened[0].incident.incident_id),
        action=_bind_surface("incident", "a" * 64),
    )
    _assert_budget(inc_card)
    assert DELIVERY_LABEL_NO_LLM in _text(inc_card)
    assert "下单关闭" in _text(inc_card)
    _export("v6_guardian_incident_detail.json", {"guardian_incident_detail": inc_card})


def test_guardian_multiple_same_symbol_positions_not_merged():
    scope = sanitized_account_scope_digest("hedge_scope")
    fp_a = incident_fingerprint(
        account_scope_digest=scope, symbol="ETHUSDT", position_side="BOTH", direction="LONG",
        alert_type="MISSING_PROTECTIVE_STOP", source_position_key="pos:lot-1",
    )
    fp_b = incident_fingerprint(
        account_scope_digest=scope, symbol="ETHUSDT", position_side="BOTH", direction="LONG",
        alert_type="MISSING_PROTECTIVE_STOP", source_position_key="pos:lot-2",
    )
    assert fp_a != fp_b


# =============================================================================
# 4. CLIENT-09B: Read-only Risk Center (Fresh/Flat/Stale/Partial/Unavailable/Off-universe/Fixed-R)
# =============================================================================

def test_risk_center_truthful_states_and_wire_budget(private_state):
    # 1. Unavailable / locked NEVER renders zero positions or NORMAL.
    v_unavail = build_risk_center_view(now_ms=NOW, account=None)
    assert v_unavail.account_state == "UNAVAILABLE_LOCKED"
    assert v_unavail.open_position_count is None
    assert v_unavail.risk_budget.status == "UNKNOWN"
    c_unavail = render_risk_center(v_unavail, action=_bind_surface("risk", "a" * 64))
    _assert_budget(c_unavail)
    assert "绝不按空仓或正常处理" in _text(c_unavail)

    # 2. Fresh flat account is explicitly distinct from unavailable!
    v_flat = build_risk_center_view(
        now_ms=NOW,
        account=_fresh_account(NOW, open_positions=0, gross="0", net="0", leverage="0"),
        open_orders=OpenOrdersSnapshotV1(utc_timestamp(NOW), "OK", "OK", ()),
        owner_policy=OwnerRiskPolicy(),  # 2% default / 6% default, hard ceilings 4% / 10%
    )
    assert v_flat.account_state == "FRESH_FLAT"
    assert v_flat.open_position_count == 0
    assert v_flat.risk_budget.status == "OK"
    assert v_flat.risk_budget.per_trade_risk_pct == "2%"
    assert v_flat.risk_budget.max_portfolio_risk_pct == "6%"
    assert v_flat.risk_budget.per_trade_hard_ceiling_pct == "4%"
    assert v_flat.risk_budget.portfolio_hard_ceiling_pct == "10%"
    c_flat = render_risk_center(v_flat, action=_bind_surface("risk", "b" * 64))
    _assert_budget(c_flat)
    assert "明确空仓" in _text(c_flat)

    # 3. Stale account snapshot -> STALE + SIZING_UNAVAILABLE.
    v_stale = build_risk_center_view(
        now_ms=NOW,
        account=_fresh_account(NOW - 600_000, open_positions=1),
        owner_policy=OwnerRiskPolicy(),
    )
    assert v_stale.account_state == "STALE"
    assert v_stale.risk_budget.status == "SIZING_UNAVAILABLE"

    # 4. Partial open-order visibility (NORMAL OK, ALGO UNAVAILABLE) -> PARTIAL + PROTECTION_UNKNOWN!
    guardian = PositionGuardian(universe_symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT", "HYPEUSDT", "LINKUSDT"))
    partial_orders = OpenOrdersSnapshotV1(utc_timestamp(NOW), "OK", "UNAVAILABLE", ())
    positions = (
        _pos("BTCUSDT", side="BOTH", qty="0.1", mark="50000", liq="44000"),
        _pos("PEPEUSDT", side="BOTH", qty="100000", entry="0.01", mark="0.01", notional="1000", liq="0.008"),
    )
    rep_partial = guardian.evaluate(
        now_ms=NOW,
        account=_fresh_account(NOW, open_positions=2, gross="6000", net="6000", leverage="0.6"),
        positions=positions,
        open_orders=partial_orders,
    )
    ledger = GuardianIncidentLedger(private_state)
    ledger.ingest_report(rep_partial, account_scope_digest=sanitized_account_scope_digest("rc_scope"), now_ms=NOW)
    v_partial = build_risk_center_view(
        now_ms=NOW,
        account=_fresh_account(NOW, open_positions=2, gross="6000", net="6000", leverage="0.6"),
        positions=positions,
        open_orders=partial_orders,
        guardian_report=rep_partial,
        incidents=ledger.list_incidents(),
        owner_policy=OwnerRiskPolicy(per_trade_risk_pct=Decimal("0.03"), max_portfolio_risk_pct=Decimal("0.08")),
    )
    assert v_partial.account_state == "PARTIAL"
    assert v_partial.off_universe_count == 1
    assert v_partial.protection_counts["PROTECTION_UNKNOWN"] == 2
    assert v_partial.risk_budget.per_trade_risk_pct == "3%"
    assert v_partial.risk_budget.max_portfolio_risk_pct == "8%"
    c_partial = render_risk_center(v_partial, action=_bind_surface("risk", "c" * 64))
    _assert_budget(c_partial)
    txt = _text(c_partial)
    assert "域外仓位" in txt and "PROTECTION_UNKNOWN" in txt and "TRADE DISABLED" in txt
    assert "非名义价值" in txt
    # Zero order/trade buttons!
    btns = _buttons(c_partial)
    assert not any("trade" in str(v).lower() or "order" in str(v).lower() for v in btns.values())
    _export("v6_risk_center.json", {"risk_center_partial": c_partial, "risk_center_unavailable": c_unavail})


# =============================================================================
# 5. CLIENT-10: Multi-Timeframe + Regime Visual Foundation (Frozen B2 only)
# =============================================================================

def test_mtf_regime_visual_causal_facts_combined_only_and_digest_mismatch():
    card, context = _qualified_candidate()
    # 1. Full Frozen B2 card with 1D/4H/1H/15m/5m facts.
    v_full = build_mtf_regime_view(card, market_context=context, now_ms=NOW, shadow_families=("SWEEP_RECLAIM_SHADOW",))
    assert v_full.strategy_id == "B2_TREND_SETUP_V1"
    assert v_full.s9_status == "DEFAULT_OFF"
    assert v_full.shadow_families_actionable is False
    assert v_full.source_digest_mismatch is False
    assert [layer.frame for layer in v_full.layers] == ["1D", "4H", "1H", "15m", "5m/Quote"]
    assert v_full.layers[3].bar_state == "CLOSED_CONFIRMED"
    c_full = render_mtf_regime_card(v_full, action=_bind("mtf", card["card_id"], card["symbol"]))
    _assert_budget(c_full)
    provenance_text = _text(c_full).replace(r"\_", "_")
    assert "Frozen B2" in provenance_text and "DEFAULT_OFF" in provenance_text
    assert "B2_TREND_SETUP_V1" in provenance_text and "`" not in provenance_text

    # 2. Combined regime string ONLY -> NEVER infers separate 1D or 4H components!
    stripped = copy.deepcopy(card)
    stripped["features_view"] = {}
    stripped.pop("current_regime_4h", None)
    v_comb = build_mtf_regime_view(stripped, market_context=context, now_ms=NOW)
    assert v_comb.layers[0].bar_state == "COMBINED_ONLY"
    assert v_comb.layers[1].bar_state == "COMBINED_ONLY"
    assert v_comb.alignment_state == "UNKNOWN"

    # 3. 15m pending/forming confirmation distinguished from closed confirmed.
    watch_card = copy.deepcopy(card)
    watch_card["market_status"] = "WATCH"
    watch_card["episode_state"] = "CANDIDATE"
    watch_card["reasons"] = ["WICK_ONLY_BREAKOUT"]
    v_watch = build_mtf_regime_view(watch_card, market_context=context, now_ms=NOW)
    assert v_watch.layers[3].bar_state == "PENDING_CLOSE"
    assert "形成中不触发" in v_watch.layers[3].detail

    # 4. Source digest mismatch detected fail-closed!
    bad_ctx = copy.deepcopy(context)
    bad_ctx["card_id"] = "f" * 64
    v_mis = build_mtf_regime_view(card, market_context=bad_ctx, now_ms=NOW)
    assert v_mis.source_digest_mismatch is True
    assert v_mis.alignment_state == "UNKNOWN"
    c_mis = render_mtf_regime_card(v_mis, action=_bind("mtf", card["card_id"], card["symbol"]))
    _assert_budget(c_mis)
    assert "源摘要冲突" in _text(c_mis)

    # 5. Stale snapshot marked STALE cleanly.
    v_stale = build_mtf_regime_view(card, market_context=context, now_ms=NOW + 600_000)
    assert v_stale.is_stale is True
    assert v_stale.layers[0].bar_state == "STALE"
    _export("v6_mtf_regime.json", {"mtf_regime_full": c_full, "mtf_regime_mismatch": c_mis})


# =============================================================================
# 6. End-to-End Integrated V6 Terminal Navigation (Signed Callbacks, Default-Off Gate)
# =============================================================================

def test_v6_integrated_terminal_navigation_and_default_off_gate(private_state, interaction):  # noqa: F811
    card, context = _qualified_candidate()
    tick = NOW - NOW % 14_400_000
    rows = _overview_cards(synthetic=False, time=tick)
    rows[card["symbol"]] = card
    view = _overview(rows, time=tick, synthetic=False)
    interaction.facade = SimpleNamespace(
        state=private_state,
        latest_cards=lambda symbol=None: [c for c in rows.values() if symbol in (None, c["symbol"])],
        card_detail=lambda cid: next(c for c in rows.values() if c["card_id"] == cid),
        episode_history=lambda eid, *, limit: [card],
    )
    interaction.market_context = lambda card_id: context

    summary_msg = "om_v6_summary_anchor"
    s_key = SummaryDeliveryKey(HOME_CHAT, tick, "1" * 64, view.source_publication_sha256,
                               view.summary_id, view.universe_digest, "2" * 64)
    outbox = SummaryDeliveryOutbox(private_state)
    outbox.claim(s_key)
    outbox.finish(s_key, "PROVIDER_ACK", summary_msg)
    origin = FeishuOrigin(SENDER, HOME_CHAT, summary_msg, NOW)

    # Default-off gate: enable_v6_terminal=False rejects V6 surfaces!
    client_off = Client05Interaction(
        interaction, clock_ms=lambda: NOW, policy=EventAdvisoryPolicy(enabled=True, advisory_version="v2"),
        ledger=private_state / "reviews.sqlite", authorized=lambda: True,
        capture=lambda: CapturedMarket(view, rows, {card["symbol"]: context}),
        enable_workspace=True, enable_v6_terminal=False,
    )
    with pytest.raises(BridgeError, match="CLIENT07_CENTER_UNAVAILABLE"):
        client_off.handle(origin, _bind_surface("risk", "a" * 64)("refresh"), signing_key=SIGNING_KEY)

    # Enabled V6 terminal: navigate Overview -> Center -> Detail -> Follow -> Undo -> Journal -> Risk -> Incident -> MTF!
    guardian = PositionGuardian(universe_symbols=view.configured_symbols)
    rep = guardian.evaluate(
        now_ms=NOW,
        account=_fresh_account(NOW, open_positions=1),
        positions=(_pos("BTCUSDT", side="BOTH", qty="0.1", mark="50000", liq="45000"),),
        open_orders=OpenOrdersSnapshotV1(utc_timestamp(NOW), "OK", "OK", ()),
    )
    inc_ledger = GuardianIncidentLedger(private_state)
    inc_ledger.ingest_report(rep, account_scope_digest=sanitized_account_scope_digest("v6_nav"), now_ms=NOW)

    client = Client05Interaction(
        interaction, clock_ms=lambda: NOW, policy=EventAdvisoryPolicy(enabled=True, advisory_version="v2"),
        ledger=private_state / "reviews.sqlite", authorized=lambda: True,
        capture=lambda: CapturedMarket(view, rows, {card["symbol"]: context}),
        enable_workspace=True, enable_v6_terminal=True,
        incident_ledger=inc_ledger,
        risk_provider=lambda: {
            "account": _fresh_account(NOW, open_positions=1),
            "positions": (_pos("BTCUSDT", side="BOTH", qty="0.1", mark="50000", liq="45000"),),
            "open_orders": OpenOrdersSnapshotV1(utc_timestamp(NOW), "OK", "OK", ()),
            "guardian_report": rep,
            "owner_policy": OwnerRiskPolicy(),
        },
    )

    # 1. Overview -> Opportunity Center
    c_center = client.handle(origin, _bind_surface("overview", overview_binding(view))("center"), signing_key=SIGNING_KEY)["card"]["data"]
    _assert_budget(c_center)
    btns_center = _buttons(c_center)
    assert {"journal", "risk", "detail"} <= set(btns_center.keys())

    # 2. Detail -> Follow -> Undo (idempotent, signed!)
    c_detail = client.handle(origin, btns_center["detail"], signing_key=SIGNING_KEY)["card"]["data"]
    _assert_budget(c_detail)
    btns_detail = _buttons(c_detail)
    c_followed = client.handle(origin, btns_detail["track"], signing_key=SIGNING_KEY)["card"]["data"]
    assert "已关注" in _text(c_followed)
    btns_followed = _buttons(c_followed)
    c_undone = client.handle(origin, btns_followed["undo"], signing_key=SIGNING_KEY)["card"]["data"]
    assert "已撤销关注状态" in _text(c_undone)

    # 3. Detail -> MTF Regime Ladder (using current post-undo buttons; stale pre-undo button refreshes list safely!)
    btns_undone = _buttons(c_undone)
    c_mtf = client.handle(origin, btns_undone["mtf"], signing_key=SIGNING_KEY)["card"]["data"]
    _assert_budget(c_mtf)
    assert "多周期结构梯" in _text(c_mtf)

    # 4. Center -> Decision Journal
    c_journal = client.handle(origin, btns_center["journal"], signing_key=SIGNING_KEY)["card"]["data"]
    _assert_budget(c_journal)
    assert "决策日志" in _text(c_journal)

    # 5. Center -> Risk Center -> Incident Detail
    c_risk = client.handle(origin, btns_center["risk"], signing_key=SIGNING_KEY)["card"]["data"]
    _assert_budget(c_risk)
    assert "风控中心" in _text(c_risk)
    btns_risk = _buttons(c_risk)
    c_inc = client.handle(origin, btns_risk["incident_detail"], signing_key=SIGNING_KEY)["card"]["data"]
    _assert_budget(c_inc)
    assert "守卫事件" in _text(c_inc)

    # Wrong audience tamper rejected fail-closed!
    wrong_origin = replace(origin, sender_open_id="ou_attacker_999")
    with pytest.raises(BridgeError, match="CLIENT05_ACTION_AUDIENCE"):
        client.handle(wrong_origin, btns_center["risk"], signing_key=SIGNING_KEY)

    _export("v6_terminal_flow.json", {
        "v6_center": c_center,
        "v6_detail_followed": c_followed,
        "v6_risk_active": c_risk,
        "v6_incident": c_inc,
        "v6_mtf": c_mtf,
        "v6_journal": c_journal,
    })


def test_guardian_severity_escalation_and_no_llm_bypass(private_state):
    from quant_core.position_guardian import GuardianAlertV1, GuardianReportV1

    ledger = GuardianIncidentLedger(private_state)
    scope = sanitized_account_scope_digest("esc_scope")

    def _alert(sev, prot, ts):
        return GuardianAlertV1(
            alert_id=digest(["esc", sev, ts]),
            symbol="SOLUSDT",
            is_off_universe=False,
            alert_type="STOP_LOSS_PROXIMITY",
            severity=sev,
            protection_status=prot,
            delivery_label=DELIVERY_LABEL_NO_LLM,
            bypass_llm=True,
            mark_price="100",
            liquidation_price="85",
            exchange_observed_stops=("98",),
            exchange_observed_order_categories=("NORMAL",),
            manual_plan_stop=None,
            reason_codes=("STOP_PROXIMITY",),
            message="SOLUSDT LONG stop proximity",
            advisory_only_disclaimer="ADVISORY_ONLY",
            generated_utc=utc_timestamp(ts),
        )

    r_warn = GuardianReportV1(
        checked_utc=utc_timestamp(NOW), delivery_label=DELIVERY_LABEL_NO_LLM, bypass_llm=True,
        full_scan_required=False, account_freshness="FRESH", normal_orders_status="OK",
        algo_orders_status="OK", evaluated_positions=(), alerts=(_alert("WARNING", "EXCHANGE_PROTECTED", NOW),),
    )
    t_warn = ledger.ingest_report(r_warn, account_scope_digest=scope, now_ms=NOW)
    assert len(t_warn) == 1 and t_warn[0].action == "OPENED" and not t_warn[0].should_notify

    r_crit = GuardianReportV1(
        checked_utc=utc_timestamp(NOW + 60_000), delivery_label=DELIVERY_LABEL_NO_LLM, bypass_llm=True,
        full_scan_required=False, account_freshness="FRESH", normal_orders_status="OK",
        algo_orders_status="OK", evaluated_positions=(), alerts=(_alert("CRITICAL", "EXCHANGE_PROTECTED", NOW + 60_000),),
    )
    t_crit = ledger.ingest_report(r_crit, account_scope_digest=scope, now_ms=NOW + 60_000)
    assert len(t_crit) == 1 and t_crit[0].action == "ESCALATED"
    assert t_crit[0].should_notify and t_crit[0].notify_reason == "ESCALATION"
    assert t_crit[0].incident.current_severity == "CRITICAL" and t_crit[0].incident.max_severity == "CRITICAL"


def test_mtf_explicit_aligned_and_conflict_explanatory_only():
    card, context = _qualified_candidate()
    aligned_card = copy.deepcopy(card)
    aligned_card["features_view"] = {
        "background_1d": {"tone": "ABOVE_EMA", "close": "52000", "ema10": "50000", "latest_end_ms": NOW - 3600_000},
        "regime_4h": {"state": "UP", "structure": "HIGHER_SWINGS", "latest_end_ms": NOW - 300_000},
        "screen": "TREND_PULLBACK",
        "signal_1h": {"bar_end_ms": NOW - 300_000, "matching_families": ["TREND_PULLBACK"]},
    }
    aligned_card["current_regime_4h"] = aligned_card["features_view"]["regime_4h"]
    v_aligned = build_mtf_regime_view(aligned_card, market_context=context, now_ms=NOW)
    assert v_aligned.alignment_state == "ALIGNED"
    assert v_aligned.layers[0].bar_state == "CLOSED" and v_aligned.layers[1].bar_state == "CLOSED"

    conflict_card = copy.deepcopy(aligned_card)
    conflict_card["features_view"]["background_1d"]["tone"] = "AT_OR_BELOW_EMA"
    v_conflict = build_mtf_regime_view(conflict_card, market_context=context, now_ms=NOW)
    assert v_conflict.alignment_state == "CONFLICT"
    assert "非新信号" in v_conflict.alignment_note
    c_conflict = render_mtf_regime_card(v_conflict, action=_bind_surface("mtf", conflict_card["card_id"], conflict_card["symbol"]))
    _assert_budget(c_conflict)
    _export("v6_mtf_conflict.json", {"mtf_regime_conflict": c_conflict})


def test_opportunity_center_15_symbol_stress_and_filters(private_state, interaction):  # noqa: F811
    base_card, _ = _qualified_candidate()
    symbols_15 = tuple(f"SYM{i:02d}USDT" for i in range(1, 16))
    cards = []
    for idx, sym in enumerate(symbols_15):
        c = copy.deepcopy(base_card)
        c["symbol"] = sym
        c["card_id"] = digest(["stress15", sym])
        c["episode_id"] = f"ep_stress_{idx:02d}"
        c["episode"] = dict(c["episode"], episode_id=c["episode_id"], expires_at_ms=NOW + 3_600_000)
        c["market_status"] = "EXECUTABLE" if idx % 3 == 0 else ("WATCH" if idx % 3 == 1 else "INVALID")
        c["episode_state"] = "TRIGGERED" if idx % 3 == 0 else ("CANDIDATE" if idx % 3 == 1 else "INVALID")
        c["evaluated_ms"] = NOW - idx * 1000
        cards.append(c)
    facade = SimpleNamespace(
        state=private_state,
        latest_cards=lambda symbol=None: [c for c in cards if symbol in (None, c["symbol"])],
        card_detail=lambda cid: next(c for c in cards if c["card_id"] == cid),
        episode_history=lambda eid, *, limit: [next(c for c in cards if c["episode_id"] == eid)],
    )
    all_15 = project_center(facade, interaction.watchlist, symbols_15, NOW)
    assert len(all_15) == 15
    confirmed_only = project_center(facade, interaction.watchlist, symbols_15, NOW, lifecycle_filter="CONFIRMED")
    assert len(confirmed_only) == 5
    for p in range(3):
        card_page = render_center(
            all_15, symbols=symbols_15, page=p,
            action=_bind_surface("center", "a" * 64),
            v6_nav=True, all_entries_for_counts=all_15,
        )
        _assert_budget(card_page)


def test_run_guardian_default_off_and_opt_in_lifecycle(private_state, monkeypatch):
    import importlib.util

    s6_dir = Path(__file__).resolve().parents[2] / "infrastructure/s6-radar"
    monkeypatch.syspath_prepend(str(s6_dir))
    spec = importlib.util.spec_from_file_location("run_guardian_v6", s6_dir / "run_guardian.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.run_guardian(enabled=False) == {"status": "GUARDIAN_DEFAULT_OFF"}
    assert mod.run_guardian(enabled=True, enable_incident_lifecycle="yes") == {
        "status": "GUARDIAN_BLOCKED", "reason": "GUARDIAN_CONFIG",
    }


def test_end_to_end_workspace_with_official_patch_transport_and_watch_deep_policy(private_state, interaction):  # noqa: F811
    card, context = _qualified_candidate()
    interaction.facade = SimpleNamespace(
        state=private_state,
        latest_cards=lambda symbol=None: [card] if symbol in (None, card["symbol"]) else [],
        card_detail=lambda cid: card,
        episode_history=lambda eid, *, limit: [card],
    )
    interaction.market_context = lambda card_id: context
    assessment, = triage_opportunities((TriageCandidate(card, context),), tick_ms=TICK, now_ms=NOW)
    interaction.watchlist.retain_details(card, assessment=assessment)

    orig_msg = "om_patch_e2e_001"
    anchor = CardUpdateKey(
        orig_msg, HOME_CHAT, card["episode_id"], card.get("opportunity_id") or card["card_id"],
        card["evaluation_receipt"]["source_publication_sha256"], 1, "EXECUTABLE", "a" * 64,
    )
    CardUpdateOutbox(private_state).record_initial_delivery(anchor)
    cfg_path, cfg_sha, _ = _make_feishu_config(private_state, enable_patch=True)

    http_calls = []

    def fake_http(method, path, headers, body_bytes, timeout_s):
        http_calls.append((method, path, json.loads(body_bytes.decode("utf-8"))))
        return 200, {"code": 0, "msg": "ok", "data": {}}

    patch_transport = build_feishu_patch_transport(
        http_request=fake_http,
        token_provider=lambda c: "t-fixture-bearer-token-9999",
        clock_ms=lambda: NOW,
        original_created_ms_lookup=lambda mid: NOW - 1000,
    )
    provider_calls = []

    def generate(prompt, **kwargs):
        provider_calls.append(json.loads(prompt)["routing_tier"])
        reply = FixtureAdvisoryV2Backend().generate(prompt, **kwargs)
        return replace(reply, output_tokens_scope="HERMES_SESSION",
                       output_tokens=600, visible_output_tokens=200, reasoning_tokens=400, total_tokens=900)

    client = Client05Interaction(
        interaction, clock_ms=lambda: NOW,
        policy=EventAdvisoryPolicy(enabled=True, advisory_version="v2", max_hermes_session_tokens=2000),
        ledger=private_state / "reviews.sqlite",
        candidate_backend=SimpleNamespace(generate=generate),
        authorized=lambda: True,
        enable_workspace=True,
        update_transport=patch_transport,
        update_config_path=cfg_path,
        update_config_sha256=cfg_sha,
    )
    origin = FeishuOrigin(SENDER, HOME_CHAT, orig_msg, NOW)
    deep_btn = _bind("candidate", card["card_id"], card["symbol"])("deep")
    queued = client.handle(origin, deep_btn, signing_key=SIGNING_KEY)
    assert "排队中" in _text(queued["card"]["data"])
    client.tick(signing_key=SIGNING_KEY)
    assert provider_calls == ["STRONG"]
    assert len(http_calls) == 1
    assert http_calls[0][0] == "PATCH"
    assert http_calls[0][1] == f"/open-apis/im/v1/messages/{orig_msg}"
    patched_card = json.loads(http_calls[0][2]["content"])
    assert patched_card["schema"] == "2.0" and patched_card["config"]["update_multi"] is True
    _assert_budget(patched_card)


def test_risk_center_10_position_worst_case_wire_budget(private_state):
    guardian = PositionGuardian(universe_symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT", "HYPEUSDT", "LINKUSDT"))
    syms = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "HYPEUSDT", "LINKUSDT",
            "DOGEUSDT", "PEPEUSDT", "AVAXUSDT", "SUIUSDT", "APTUSDT")
    positions = tuple(
        _pos(sym, side="BOTH", qty="1", entry="100", mark="100", notional="100", liq="80")
        for sym in syms
    )
    orders = OpenOrdersSnapshotV1(
        utc_timestamp(NOW), "OK", "OK",
        tuple(_stop_order(f"o{i}", symbol=syms[i], stop_price="95", qty="1" if i % 2 == 0 else "0.5", now_ms=NOW)
              for i in range(6)),
    )
    rep = guardian.evaluate(
        now_ms=NOW,
        account=_fresh_account(NOW, open_positions=10, gross="1000", net="1000", equity="10000", leverage="0.1"),
        positions=positions,
        open_orders=orders,
    )
    ledger = GuardianIncidentLedger(private_state)
    ledger.ingest_report(rep, account_scope_digest=sanitized_account_scope_digest("stress10"), now_ms=NOW)
    view = build_risk_center_view(
        now_ms=NOW,
        account=_fresh_account(NOW, open_positions=10, gross="1000", net="1000", equity="10000", leverage="0.1"),
        positions=positions,
        open_orders=orders,
        guardian_report=rep,
        incidents=ledger.list_incidents(),
        owner_policy=OwnerRiskPolicy(),
    )
    assert view.off_universe_count == 5
    card = render_risk_center(view, action=_bind_surface("risk", "d" * 64))
    _assert_budget(card)
    # Confirm SQLite file contains zero forbidden PII tokens or raw secrets.
    raw_db = ledger.path.read_bytes()
    assert b"fixture_secret" not in raw_db and b"api_key" not in raw_db
    _export("v6_risk_stress_10pos.json", {"risk_center_10pos": card})


def test_radar_feishu_sender_helper_old_config_and_pinned_callback(private_state, monkeypatch):
    import importlib.util
    import sys

    s6_dir = Path(__file__).resolve().parents[2] / "infrastructure/s6-radar"
    monkeypatch.syspath_prepend(str(s6_dir))
    spec = importlib.util.spec_from_file_location("run_radar_v6", s6_dir / "run_radar.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "run_radar_v6", mod)
    spec.loader.exec_module(mod)

    # Old config without client05_callback stays valid -> sender has no callback credentials.
    old_cfg = {
        "transport_profile": "DIRECT",
        "funding_weight_policy": "FIXED",
        "budget": {"max_requests": 39},
    }
    assert mod.valid_config_keys(old_cfg)
    raw_old = json.dumps(old_cfg).encode()
    cfg_file = private_state / "config.json"
    cfg_file.write_bytes(raw_old)
    cfg_file.chmod(0o600)
    sender_old = mod._radar_feishu_sender(
        private_state, expected_config_sha256=sha256(raw_old).hexdigest(), approved_destination=HOME_CHAT,
    )
    assert sender_old.client05_audience is None and sender_old.client05_signing_key is None

    # Config with explicit client05_callback.enabled=True binds verified credentials only.
    policy_path = private_state / "pair.json"
    policy_path.write_text(json.dumps({SENDER: {}}))
    policy_path.chmod(0o600)
    creds = private_state / "creds"
    creds.mkdir(mode=0o700)
    (creds / FEISHU_ACTION_KEY).write_bytes(SIGNING_KEY)
    (creds / FEISHU_ACTION_KEY).chmod(0o400)

    new_cfg = old_cfg | {
        "client05_callback": {"enabled": True, "pairing_policy": str(policy_path), "audience_open_id": SENDER},
    }
    assert mod.valid_config_keys(new_cfg)
    raw_new = json.dumps(new_cfg).encode()
    cfg_file.write_bytes(raw_new)
    sender_bound = mod._radar_feishu_sender(
        private_state, expected_config_sha256=sha256(raw_new).hexdigest(),
        approved_destination=HOME_CHAT, credentials_directory=creds,
    )
    assert sender_bound.client05_audience == SENDER and sender_bound.client05_signing_key == SIGNING_KEY
