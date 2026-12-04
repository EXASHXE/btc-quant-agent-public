"""Offline qualification tests for TRADE-01C (Feishu V4 Trade Cards & Hermes UX).

Covers:
1. Hard safety invariants (TRADE_MODE=DISABLED default, zero live trading, frozen quant-s5).
2. Feishu V4 Opportunity/Position/Order/Confirmation cards and C-INT-01 outbound wiring.
3. HMAC-authenticated Owner confirmation callback & TradeCoordinator seam (idempotency, fail-closed).
4. Native Hermes NL drafting (`quant_trade_draft` / `quant_trade_status`) & opt-in quant-s5-daily-use.
5. Reconciled ExecutionResultV1 -> ManualTradeJournal / review_reconciliation fill linkage
   without blending realized fills with hypothetical research outcomes.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
import hmac
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from quant_agent_bridge.facade import AgentFacade, BridgeError
from quant_agent_bridge.feishu_card import with_unified_review_buttons
from quant_agent_bridge.feishu_interaction import FeishuGatewayIngress, FeishuInteraction
from quant_agent_bridge.feishu_sender import FeishuSender
from quant_agent_bridge.hermes_adapter import (
    HOME_CHAT,
    FeishuOrigin,
    build_offline_order_plan,
    derive_trade_journal_link_id,
    draft_trade_intent,
    link_execution_result_to_journal,
    parse_nl_trade_request,
    query_trade_status,
)
from quant_agent_bridge.manual_journal import ManualTradeJournal
from quant_agent_bridge.opportunity_watchlist import WATCHLIST_DB, OpportunityWatchlist
from quant_agent_bridge.review_reconciliation import reconcile_review
from quant_agent_bridge.trade_cards import (
    AUTONOMOUS_TRADING_ENABLED,
    DEFAULT_TRADE_MODE,
    LIVE_TRADING_ENABLED,
    OPPORTUNITY_TRADE_BUTTONS,
    ORDER_CARD_BUTTONS,
    POSITION_CARD_BUTTONS,
    TRADE_API_KEY_STATUS,
    ExecutionResultV1,
    TradeAction,
    TradeConfirmationV1,
    TradeIntentV1,
    TradeMode,
    TradeOrderState,
    render_opportunity_trade_card,
    render_order_card,
    render_position_card,
    render_trade_confirmation_card,
)
from quant_agent_bridge.trade_memory import TRADE_MEMORY_DB, TradeMemory
from quant_core.collector import GENUINE
from quant_core.exchange_history import EXCHANGE_HISTORY_DB, ExchangeHistoryStore
from quant_core.journal import Journal
from quant_core.engine_v1 import base_card
from quant_core.model import DEFAULT_POLICY, digest
from quant_core.radar_runtime import radar_state_path

WORKTREE_ROOT = Path(__file__).resolve().parents[2]
ASSETS = WORKTREE_ROOT / "packages" / "quant_agent_bridge" / "hermes_assets"
FROZEN_S5_PATH = ASSETS / "plugins" / "quant-s5" / "__init__.py"
DAILY_USE_PATH = ASSETS / "plugins" / "quant-s5-daily-use" / "__init__.py"
FROZEN_S5_SHA256 = "74263e758920937277be7e3b69b7119024492948d58b27c6f830dbb9321f19ef"

OWNER_OPEN_ID = "ou_trade01c_owner_001"
OTHER_OPEN_ID = "ou_trade01c_other_002"
ACTOR_ID = "u_trade01c_owner_001"
ACTION_KEY = b"trade01c-offline-action-signing-key-32b!"
GATEWAY_KEY = b"trade01c-offline-gateway-signing-key-32!"
NOW_MS = 1_764_720_000_000


def _collect_buttons(node) -> list[dict]:
    found: list[dict] = []
    if isinstance(node, dict):
        if node.get("tag") == "button":
            found.append(node)
        for v in node.values():
            found.extend(_collect_buttons(v))
    elif isinstance(node, list):
        for item in node:
            found.extend(_collect_buttons(item))
    return found


def _make_genuine_card(*, symbol: str = "BTCUSDT", evaluated_ms: int = NOW_MS - 10_000, expires_at_ms: int = NOW_MS + 3_600_000) -> dict:
    ep_id = digest(["trade01c-ep", symbol, evaluated_ms])
    pub_sha = "b" * 64
    card_id = digest(["trade01c-card", symbol, evaluated_ms, pub_sha])
    receipt = {
        "source_lane": GENUINE,
        "source_published_venue_ms": evaluated_ms,
        "source_origin": "PERSONAL_TRANSPORT_V3",
        "source_publication_sha256": pub_sha,
        "source_scan_id": 1,
        "source_lineage": "c" * 64,
    }
    episode = {
        "episode_id": ep_id,
        "symbol": symbol,
        "group_id": ep_id,
        "direction": "LONG",
        "created_at_ms": evaluated_ms,
        "expires_at_ms": expires_at_ms,
        "source_publication_sha256": pub_sha,
    }
    plan = {
        "direction": "LONG",
        "entry": "65000",
        "stop": "63500",
        "target": "68000",
        "entry_zone": {"low": "64800", "high": "65200"},
        "risk_reward": "2.0",
    }
    return base_card(
        symbol,
        evaluated_ms,
        receipt,
        card_id=card_id,
        evidence=GENUINE,
        episode=episode,
        episode_id=ep_id,
        episode_state="EXECUTABLE",
        market_status="EXECUTABLE",
        policy=DEFAULT_POLICY.data(),
        plan=plan,
        reasons=["B2_ENTRY_QUALIFIED"],
        card_context={
            "quote": {"age_ms": 1200, "values": {"bidPrice": "64990.00", "askPrice": "65010.00"}},
            "mark": {"age_ms": 1300, "values": {"markPrice": "65000.00", "lastFundingRate": "0.00010000"}},
        },
        features_view={"background_1d": {"tone": "ABOVE_EMA"}, "regime_4h": {"state": "UP"}},
    )


def _write_policy(tmp_path: Path, senders: list[str] | None = None) -> Path:
    policy = tmp_path / "feishu-approved.json"
    policy.write_text(json.dumps({s: {} for s in (senders or [OWNER_OPEN_ID])}), encoding="utf-8")
    policy.chmod(0o600)
    return policy


def _make_origin(*, sender: str = OWNER_OPEN_ID, chat_id: str = HOME_CHAT, msg_id: str = "om_trade01c_001", time_ms: int = NOW_MS) -> FeishuOrigin:
    return FeishuOrigin(sender_open_id=sender, chat_id=chat_id, message_id=msg_id, time_ms=time_ms)


def _setup_state_with_card(tmp_path: Path, card: dict) -> tuple[Path, AgentFacade, Path]:
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    journal = Journal(state / "decision.sqlite", create=True, policy=DEFAULT_POLICY)
    with journal.connect(write=True) as db:
        journal.add_episode(db, card["episode"])
        journal.publish(
            db,
            card,
            [("PUBLICATION", {"evaluated_venue_ms": card["evaluated_ms"], "status": card["market_status"]})],
        )
    facade = AgentFacade(state)
    policy = _write_policy(tmp_path)
    return state, facade, policy


def _make_interaction(state: Path, facade: AgentFacade, policy: Path, *, coordinator=None, trade_mode: str = "DISABLED") -> FeishuInteraction:
    root = radar_state_path(state)
    root.mkdir(mode=0o700, exist_ok=True)
    return FeishuInteraction(
        policy=policy,
        facade=facade,
        watchlist=OpportunityWatchlist(root / WATCHLIST_DB),
        journal=ManualTradeJournal(state, decision_db_path=facade.reader.path),
        memory=TradeMemory(root / TRADE_MEMORY_DB),
        market_context=lambda **_: {"context": {}},
        trade_coordinator=coordinator,
        trade_mode=trade_mode,
    )


def _gateway_sign(body: bytes, *, timestamp: str, nonce: str, gateway_key: bytes = GATEWAY_KEY) -> str:
    msg = b"QUANT_FEISHU_GATEWAY_V1\n" + timestamp.encode("ascii") + b"\n" + nonce.encode("ascii") + b"\n" + body
    return hmac.digest(gateway_key, msg, "sha256").hex()


@dataclass(frozen=True)
class _FakeLegAck:
    status: str
    exchange_order_id: str | None
    client_order_id: str
    executed_qty: str
    avg_price: str | None
    error_code: str | None = None
    ambiguous: bool = False


class _RecordingCoordinator:
    def __init__(self, *, state: str = TradeOrderState.ACKNOWLEDGED.value, mode: str = TradeMode.SIMULATION.value):
        self.confirmations: list[TradeConfirmationV1] = []
        self.state = state
        self.mode = mode
        self._statuses: dict[str, ExecutionResultV1] = {}

    def confirm(self, confirmation: TradeConfirmationV1) -> ExecutionResultV1:
        self.confirmations.append(confirmation)
        result = ExecutionResultV1(
            intent_id=confirmation.intent_id,
            revision=confirmation.revision,
            state=self.state,
            mode=self.mode,
            leg_results=(
                {
                    "status": self.state,
                    "exchange_order_id": "900123456",
                    "client_order_id": "q14_sim_leg_001",
                    "executed_qty": "0.05" if self.state == "FILLED" else "0",
                    "avg_price": "65000" if self.state == "FILLED" else None,
                    "error_code": None,
                    "ambiguous": False,
                },
            ),
            partial_failure=False,
            reconcile_required=False,
            journal_link_id=None,
            message=f"SIMULATION {self.state}",
        )
        self._statuses[confirmation.intent_id] = result
        return result

    def get_status(self, intent_id: str) -> ExecutionResultV1 | None:
        return self._statuses.get(intent_id)


# ---------------------------------------------------------------------------
# 1. Hard Safety Invariants & Frozen Asset Integrity
# ---------------------------------------------------------------------------


def test_hard_safety_invariants_and_frozen_s5_unchanged():
    assert DEFAULT_TRADE_MODE == TradeMode.DISABLED
    assert str(DEFAULT_TRADE_MODE) == "DISABLED"
    assert TRADE_API_KEY_STATUS == "NOT_CONFIGURED"
    assert LIVE_TRADING_ENABLED is False
    assert AUTONOMOUS_TRADING_ENABLED is False
    assert sha256(FROZEN_S5_PATH.read_bytes()).hexdigest() == FROZEN_S5_SHA256


# ---------------------------------------------------------------------------
# 2. V4 Trade Cards & C-INT-01 Outbound Wiring
# ---------------------------------------------------------------------------


def test_v4_opportunity_position_order_and_confirmation_cards():
    card = _make_genuine_card()
    opp = render_opportunity_trade_card(
        card,
        chat_id=HOME_CHAT,
        sender_open_id=OWNER_OPEN_ID,
        signing_key=ACTION_KEY,
        trade_mode="DISABLED",
        now_ms=NOW_MS,
    )
    opp_card = opp["card_unified"]
    assert opp_card["schema"] == "2.0"
    opp_buttons = _collect_buttons(opp_card)
    assert [b["value"]["action"] for b in opp_buttons] == list(OPPORTUNITY_TRADE_BUTTONS)
    assert all(b["value"]["card_type"] == "OPPORTUNITY_CARD" and b["value"]["action_id"] for b in opp_buttons)

    # Also verify feishu_card.with_unified_review_buttons delegates cleanly when include_trade_actions=True.
    base_v4 = render_opportunity_trade_card(card, now_ms=NOW_MS)["card_unified"]
    wired = with_unified_review_buttons(
        base_v4,
        card,
        chat_id=HOME_CHAT,
        sender_open_id=OWNER_OPEN_ID,
        signing_key=ACTION_KEY,
        revision=2,
        include_trade_actions=True,
        trade_mode="SIMULATION",
        now_ms=NOW_MS,
    )
    assert [b["value"]["action"] for b in _collect_buttons(wired)] == [
        "OPEN_POSITION",
        "EDIT_TRADE_PLAN",
        "WATCH",
        "SKIP",
    ]

    # Position Card V4
    pos_card = render_position_card(
        {
            "symbol": "BTCUSDT",
            "side": "LONG",
            "position_side": "BOTH",
            "quantity": "0.10",
            "entry_price": "65000",
            "mark_price": "65800",
            "liquidation_price": "58000",
            "unrealized_pnl": "80.00",
            "leverage": 5,
            "sl_price": "63500",
            "tp_price": "68000",
            "protection_status": "PROTECTED",
        },
        trade_mode="DISABLED",
        chat_id=HOME_CHAT,
        sender_open_id=OWNER_OPEN_ID,
        signing_key=ACTION_KEY,
        now_ms=NOW_MS,
    )
    pos_buttons = _collect_buttons(pos_card)
    assert [b["value"]["action"] for b in pos_buttons] == list(POSITION_CARD_BUTTONS)
    assert "TRADE_MODE=DISABLED" in json.dumps(pos_card, ensure_ascii=False)

    # Order Card V4 strictly distinguishes ACKNOWLEDGED vs FILLED
    ack_card = render_order_card(
        {
            "symbol": "BTCUSDT",
            "client_order_id": "q14_coid_001",
            "exchange_order_id": "900123",
            "intent_id": "ti_test_001",
            "side": "BUY",
            "order_type": "LIMIT",
            "state": "ACKNOWLEDGED",
            "quantity": "0.05",
            "executed_qty": "0",
            "price": "65000",
            "reduce_only": False,
            "is_algo": False,
            "time_in_force": "GTC",
        },
        trade_mode="SIMULATION",
        chat_id=HOME_CHAT,
        sender_open_id=OWNER_OPEN_ID,
        signing_key=ACTION_KEY,
        now_ms=NOW_MS,
    )
    order_buttons = _collect_buttons(ack_card)
    assert [b["value"]["action"] for b in order_buttons] == list(ORDER_CARD_BUTTONS)
    ack_json = json.dumps(ack_card, ensure_ascii=False)
    assert "ACKNOWLEDGED（非成交）" in ack_json
    assert "TRADE_MODE=SIMULATION" in ack_json

    # Confirmation / Preview Card V4
    intent = TradeIntentV1(
        intent_id="ti_confirm_001",
        revision=1,
        source="NL_DRAFT",
        episode_id=card["episode_id"],
        symbol="BTCUSDT",
        action=TradeAction.OPEN_POSITION.value,
        side="BUY",
        order_type="LIMIT",
        quantity="0.05",
        price="65000",
        tp_targets=("68000", "70000"),
        sl_price="63500",
        account_scope="SIM_PRIMARY",
        created_at_ms=NOW_MS,
    )
    plan = build_offline_order_plan(intent, risk_unit_usdt="75")
    assert plan.valid is True
    assert plan.estimated_risk_r == "1.00"
    assert plan.reward_risk_ratio == "2.00"
    confirm_card = render_trade_confirmation_card(
        intent,
        plan,
        trade_mode="SIMULATION",
        chat_id=HOME_CHAT,
        sender_open_id=OWNER_OPEN_ID,
        signing_key=ACTION_KEY,
        expires_at_ms=NOW_MS + 600_000,
    )
    confirm_json = json.dumps(confirm_card, ensure_ascii=False)
    for expected in (
        intent.intent_id,
        "rev 1",
        plan.plan_sha256,
        plan.estimated_fee,
        "1.00R",
        "2.00:1",
        "TRADE_MODE=SIMULATION",
    ):
        assert expected in confirm_json
    confirm_buttons = _collect_buttons(confirm_card)
    assert [b["value"]["action"] for b in confirm_buttons] == [
        "CONFIRM_TRADE_PLAN",
        "EDIT_TRADE_PLAN",
        "CANCEL_DRAFT",
    ]

    # Invalid plan disables CONFIRM_TRADE_PLAN button
    bad_intent = TradeIntentV1(
        intent_id="ti_confirm_bad",
        revision=1,
        source="NL_DRAFT",
        episode_id=None,
        symbol="BTCUSDT",
        action=TradeAction.OPEN_POSITION.value,
        side="BUY",
        order_type="LIMIT",
        quantity="0.05",
        price="65000",
        tp_targets=("64000",),
        sl_price="66000",
        account_scope="SIM_PRIMARY",
        created_at_ms=NOW_MS,
    )
    bad_plan = build_offline_order_plan(bad_intent)
    assert bad_plan.valid is False
    bad_card = render_trade_confirmation_card(
        bad_intent,
        bad_plan,
        trade_mode="DISABLED",
        chat_id=HOME_CHAT,
        sender_open_id=OWNER_OPEN_ID,
        signing_key=ACTION_KEY,
    )
    bad_actions = [b["value"]["action"] for b in _collect_buttons(bad_card)]
    assert "CONFIRM_TRADE_PLAN" not in bad_actions
    assert bad_actions == ["EDIT_TRADE_PLAN", "CANCEL_DRAFT"]


def test_c_int_01_feishu_sender_outbound_wiring_and_dry_run(tmp_path, monkeypatch):
    card = _make_genuine_card()
    state, facade, _ = _setup_state_with_card(tmp_path, card)
    delivered_cards: list[dict] = []

    cfg_raw = json.dumps({
        "app_id": "cli_test_app",
        "app_secret": "sec_test_secret_0001",
        "receive_id_type": "chat_id",
        "receive_id": HOME_CHAT,
    }).encode("utf-8")
    cfg_path = state / "feishu.json"
    cfg_path.write_bytes(cfg_raw)
    cfg_path.chmod(0o600)
    cfg_sha = sha256(cfg_raw).hexdigest()

    def fake_post_json(host, port, ctx, path, body, *, token=None):
        if "tenant_access_token" in path:
            return 200, {"code": 0, "tenant_access_token": "tok_synthetic_trade01c_001"}
        delivered_cards.append(json.loads(body["content"]))
        return 200, {"code": 0, "data": {"message_id": f"om_sent_{len(delivered_cards)}"}}

    monkeypatch.setattr("quant_agent_bridge.feishu_sender.post_json", fake_post_json)
    monkeypatch.setattr("quant_agent_bridge.feishu_sender.time.time_ns", lambda: NOW_MS * 1_000_000)

    sender = FeishuSender(facade, config_path=cfg_path)
    res = sender.send_unified_opportunity(
        card=card,
        expected_receive_id=HOME_CHAT,
        expected_config_sha256=cfg_sha,
        authorized=lambda: True,
        clock_ms=lambda: NOW_MS,
        deadline_ms=NOW_MS + 60_000,
        review_audience=OWNER_OPEN_ID,
        review_signing_key=ACTION_KEY,
        include_trade_actions=True,
        trade_mode="DISABLED",
    )
    assert res["review_buttons_attached"] is True
    assert res["trade_buttons_attached"] is True
    assert len(delivered_cards) == 1
    sent_actions = [b["value"]["action"] for b in _collect_buttons(delivered_cards[0])]
    assert sent_actions == ["OPEN_POSITION", "EDIT_TRADE_PLAN", "WATCH", "SKIP"]

    # Dry-run trade card delivery never triggers execution or network I/O
    pos_card = render_position_card(
        {"symbol": "ETHUSDT", "side": "SHORT", "quantity": "1.0", "entry_price": "3200"},
        trade_mode="DISABLED",
        now_ms=NOW_MS,
    )
    dry = sender.send_trade_card(
        card_id="pos_card_eth_001",
        card_type="POSITION_CARD",
        card_payload=pos_card,
        trade_mode="DISABLED",
        live_feishu=False,
    )
    assert dry["status"] == "DRY_RUN"
    assert dry["execution_triggered"] is False
    assert len(delivered_cards) == 1


# ---------------------------------------------------------------------------
# 3. Authenticated Confirmation Callback & TradeCoordinator Seam
# ---------------------------------------------------------------------------


def test_authenticated_callbacks_and_coordinator_seam(tmp_path):
    card = _make_genuine_card()
    state, facade, policy = _setup_state_with_card(tmp_path, card)
    coordinator = _RecordingCoordinator(state="ACKNOWLEDGED", mode="SIMULATION")
    interaction = _make_interaction(state, facade, policy, coordinator=coordinator, trade_mode="SIMULATION")
    origin = _make_origin()

    # Non-executing Opportunity Card actions never invoke coordinator
    opp_card = render_opportunity_trade_card(
        card,
        chat_id=HOME_CHAT,
        sender_open_id=OWNER_OPEN_ID,
        signing_key=ACTION_KEY,
        trade_mode="SIMULATION",
        now_ms=NOW_MS,
    )["card_unified"]
    buttons_by_action = {b["value"]["action"]: b["value"] for b in _collect_buttons(opp_card)}

    open_resp = interaction.handle_trade_card_action(origin, buttons_by_action["OPEN_POSITION"], signing_key=ACTION_KEY)
    assert open_resp["execution_triggered"] is False
    assert open_resp["requires_owner_confirmation"] is True
    assert open_resp["next_step"] == "RENDER_TRADE_CONFIRMATION_PREVIEW"
    assert coordinator.confirmations == []

    watch_resp = interaction.handle_trade_card_action(origin, buttons_by_action["WATCH"], signing_key=ACTION_KEY)
    assert watch_resp["execution_triggered"] is False
    assert watch_resp["data"]["state"] == "WATCH"
    assert coordinator.confirmations == []

    # Draft + Confirmation card
    draft = draft_trade_intent(
        origin,
        {"nl_text": "Buy 0.05 BTCUSDT limit 65000 sl 63500 tp 68000", "account_scope": "SIM_PRIMARY"},
        policy=policy,
        state_dir=radar_state_path(state),
        trade_mode="SIMULATION",
        signing_key=ACTION_KEY,
        expires_at_ms=NOW_MS + 300_000,
    )
    assert draft["execution_triggered"] is False
    assert coordinator.confirmations == []

    confirm_buttons = {b["value"]["action"]: b["value"] for b in _collect_buttons(draft["confirmation_card"])}
    confirm_payload = confirm_buttons["CONFIRM_TRADE_PLAN"]

    # Tampered plan_sha256 fails closed
    tampered = dict(confirm_payload, plan_sha256="f" * 64)
    with pytest.raises(BridgeError, match="TRADE_CALLBACK_SIGNATURE_INVALID"):
        interaction.handle_trade_confirmation_callback(origin, tampered, signing_key=ACTION_KEY)

    # Wrong sender fails closed
    with pytest.raises(BridgeError, match="HERMES_SENDER_UNAUTHORIZED"):
        interaction.handle_trade_confirmation_callback(
            _make_origin(sender=OTHER_OPEN_ID), confirm_payload, signing_key=ACTION_KEY
        )

    # Expired callback fails closed
    with pytest.raises(BridgeError, match="TRADE_CONFIRMATION_EXPIRED"):
        interaction.handle_trade_confirmation_callback(
            _make_origin(time_ms=NOW_MS + 400_000), confirm_payload, signing_key=ACTION_KEY
        )

    # DISABLED mode fails closed even with valid HMAC confirmation
    disabled_draft = draft_trade_intent(
        origin,
        {"nl_text": "Buy 0.05 BTCUSDT limit 65000 sl 63500 tp 68000", "account_scope": "SIM_PRIMARY"},
        policy=policy,
        trade_mode="DISABLED",
        signing_key=ACTION_KEY,
    )
    disabled_confirm = {b["value"]["action"]: b["value"] for b in _collect_buttons(disabled_draft["confirmation_card"])}[
        "CONFIRM_TRADE_PLAN"
    ]
    disabled_interaction = _make_interaction(state, facade, policy, coordinator=coordinator, trade_mode="DISABLED")
    with pytest.raises(BridgeError, match="TRADE_MODE_DISABLED"):
        disabled_interaction.handle_trade_confirmation_callback(origin, disabled_confirm, signing_key=ACTION_KEY)
    assert coordinator.confirmations == []

    # Cancel draft never triggers execution
    cancel_resp = interaction.handle_trade_confirmation_callback(
        origin, confirm_buttons["CANCEL_DRAFT"], signing_key=ACTION_KEY
    )
    assert cancel_resp["execution_triggered"] is False
    assert cancel_resp["status"] == "DRAFT_CANCELED"
    assert coordinator.confirmations == []

    # Valid authenticated Owner confirmation invokes coordinator ONCE
    first = interaction.handle_trade_confirmation_callback(
        origin,
        confirm_payload,
        signing_key=ACTION_KEY,
        expected_intent=draft["intent"],
        expected_plan=draft["order_plan"],
    )
    assert first["execution_triggered"] is True
    assert first["duplicate_callback"] is False
    assert len(coordinator.confirmations) == 1
    conf = coordinator.confirmations[0]
    assert conf.intent_id == draft["intent"]["intent_id"]
    assert conf.revision == draft["intent"]["revision"]
    assert conf.plan_sha256 == draft["order_plan"]["plan_sha256"]
    assert conf.callback_token_id == confirm_payload["callback_token_id"]
    assert conf.owner_principal.startswith("human:")

    # Duplicate callback token is idempotent and NEVER invokes coordinator twice
    second = interaction.handle_trade_confirmation_callback(
        origin,
        confirm_payload,
        signing_key=ACTION_KEY,
        expected_intent=draft["intent"],
        expected_plan=draft["order_plan"],
    )
    assert second["duplicate_callback"] is True
    assert second["confirmation"]["confirmation_id"] == first["confirmation"]["confirmation_id"]
    assert len(coordinator.confirmations) == 1


def test_feishu_gateway_ingress_trade_callbacks_default_off_and_opt_in(tmp_path):
    card = _make_genuine_card()
    state, facade, policy = _setup_state_with_card(tmp_path, card)
    coordinator = _RecordingCoordinator(state="ACKNOWLEDGED", mode="SIMULATION")
    interaction = _make_interaction(state, facade, policy, coordinator=coordinator, trade_mode="SIMULATION")

    draft = draft_trade_intent(
        _make_origin(),
        {"nl_text": "Buy 0.05 BTCUSDT limit 65000 sl 63500 tp 68000", "account_scope": "SIM_PRIMARY"},
        policy=policy,
        trade_mode="SIMULATION",
        signing_key=ACTION_KEY,
        expires_at_ms=NOW_MS + 300_000,
    )
    confirm_val = {b["value"]["action"]: b["value"] for b in _collect_buttons(draft["confirmation_card"])}[
        "CONFIRM_TRADE_PLAN"
    ]
    event_body = json.dumps({
        "schema": "2.0",
        "header": {"event_type": "card.action.trigger", "create_time": str(NOW_MS)},
        "event": {
            "operator": {"open_id": OWNER_OPEN_ID},
            "context": {"open_chat_id": HOME_CHAT, "open_message_id": "om_ingress_001"},
            "action": {"value": confirm_val},
        },
    }).encode("utf-8")

    # Default ingress rejects trade callbacks (default OFF)
    ingress_off = FeishuGatewayIngress(
        interaction,
        nonce_store=tmp_path / "nonces_off.sqlite",
        gateway_key=GATEWAY_KEY,
        action_key=ACTION_KEY,
        clock_ms=lambda: NOW_MS,
    )
    ts = str(NOW_MS)
    nonce_off = "nonce_trade01c_off_001"
    with pytest.raises(BridgeError, match="FEISHU_TRADE_CALLBACK_DEFAULT_OFF"):
        ingress_off.handle(
            event_body,
            timestamp=ts,
            nonce=nonce_off,
            signature=_gateway_sign(event_body, timestamp=ts, nonce=nonce_off),
        )

    # Opt-in ingress verifies relay HMAC + routes to handle_trade_confirmation_callback
    ingress_on = FeishuGatewayIngress(
        interaction,
        nonce_store=tmp_path / "nonces_on.sqlite",
        gateway_key=GATEWAY_KEY,
        action_key=ACTION_KEY,
        clock_ms=lambda: NOW_MS,
        allow_trade_callbacks=True,
    )
    nonce_on = "nonce_trade01c_on_001"
    sig_on = _gateway_sign(event_body, timestamp=ts, nonce=nonce_on)
    out = ingress_on.handle(
        event_body,
        timestamp=ts,
        nonce=nonce_on,
        signature=sig_on,
    )
    assert out["execution_triggered"] is True
    assert len(coordinator.confirmations) == 1

    # Replay of same gateway nonce is blocked before reaching callback
    with pytest.raises(BridgeError, match="FEISHU_GATEWAY_REPLAY"):
        ingress_on.handle(
            event_body,
            timestamp=ts,
            nonce=nonce_on,
            signature=sig_on,
        )


# ---------------------------------------------------------------------------
# 4. Native Hermes NL Drafting & Opt-in quant-s5-daily-use Registration
# ---------------------------------------------------------------------------


def test_nl_parsing_english_chinese_and_fail_closed():
    en = parse_nl_trade_request("Buy 0.05 BTCUSDT limit 65000 sl 63500 tp 68000, 70000")
    assert en["symbol"] == "BTCUSDT"
    assert en["action"] == "OPEN_POSITION"
    assert en["side"] == "BUY"
    assert en["order_type"] == "LIMIT"
    assert en["quantity"] == "0.05"
    assert en["price"] == "65000"
    assert en["sl_price"] == "63500"
    assert en["tp_targets"] == ("68000", "70000")

    zh = parse_nl_trade_request("减仓 做空 1.5 ETH 市价 止损 3300")
    assert zh["symbol"] == "ETHUSDT"
    assert zh["action"] == "REDUCE_POSITION"
    assert zh["side"] == "SELL"
    assert zh["order_type"] == "MARKET"
    assert zh["quantity"] == "1.5"
    assert zh["sl_price"] == "3300"

    # Ambiguous buy + sell rejected
    with pytest.raises(BridgeError, match="TRADE_DRAFT_AMBIGUOUS"):
        parse_nl_trade_request("Buy and sell 0.1 BTCUSDT market")

    # Secret-like string rejected
    with pytest.raises(BridgeError, match="TRADE_DRAFT_INVALID"):
        parse_nl_trade_request("Buy 0.1 BTCUSDT api_key=abc123456")


def test_quant_s5_daily_use_opt_in_trade_tools_and_status(tmp_path, monkeypatch):
    # Provide stub gateway.session_context so quant-s5 loads offline cleanly
    import sys
    import types
    from contextvars import ContextVar

    turn_var: ContextVar = ContextVar("test_trade01c_turn", default=None)
    bound_env: dict[str, str] = {}
    gw_pkg = types.ModuleType("gateway")
    gw_ctx = types.ModuleType("gateway.session_context")
    gw_ctx._SESSION_TURN_EVENT = turn_var
    gw_ctx.bound_session_env = lambda key: bound_env.get(key)
    monkeypatch.setitem(sys.modules, "gateway", gw_pkg)
    monkeypatch.setitem(sys.modules, "gateway.session_context", gw_ctx)

    spec = spec_from_file_location("test_quant_daily_use_trade01c", DAILY_USE_PATH)
    companion = module_from_spec(spec)
    spec.loader.exec_module(companion)
    base = companion.base_plugin()

    # 1) Default registration preserves exact Wave II-B2 surface (zero regression)
    default_tools, default_hooks = {}, {}

    class _Reg:
        def __init__(self, t, h):
            self.t, self.h = t, h

        def register_hook(self, name, handler):
            self.h[name] = handler

        def register_tool(self, *, name, toolset, schema, handler):
            self.t[name] = (toolset, schema, handler)

    companion.register(_Reg(default_tools, default_hooks))
    assert "quant_trade_draft" not in default_tools
    assert "quant_trade_status" not in default_tools
    assert default_hooks["pre_tool_call"] is base.guard_home_tools

    # 2) Opt-in registration registers quant_trade_draft and quant_trade_status + home guard
    opt_tools, opt_hooks = {}, {}
    companion.register(_Reg(opt_tools, opt_hooks), enable_trade_tools=True)
    assert {"quant_trade_draft", "quant_trade_status"} <= set(opt_tools)

    state = tmp_path / "hermes_state"
    radar_state_path(state).mkdir(parents=True, mode=0o700)
    policy = _write_policy(tmp_path)
    monkeypatch.setattr(base, "STATE", state)
    monkeypatch.setattr(base, "POLICY", policy)

    bound_env.update({
        "HERMES_SESSION_PLATFORM": "feishu",
        "HERMES_SESSION_CHAT_ID": HOME_CHAT,
        "HERMES_SESSION_ACTOR_ID": ACTOR_ID,
    })
    guard = opt_hooks["pre_tool_call"]
    assert guard("quant_trade_draft") is None
    assert guard("quant_trade_status") is None
    assert guard("shell_exec")["action"] == "block"

    # Admit verified home turn
    nl_text = "开多 0.05 BTCUSDT 限价 65000 止损 63500 止盈 68000"
    msg_id = "om_hermes_draft_001"
    raw_msg = SimpleNamespace(
        event=SimpleNamespace(
            sender=SimpleNamespace(
                sender_type="user",
                sender_id=SimpleNamespace(open_id=OWNER_OPEN_ID, user_id=ACTOR_ID),
            ),
            message=SimpleNamespace(
                message_id=msg_id,
                chat_id=HOME_CHAT,
                create_time=str(NOW_MS),
            ),
        )
    )
    event = SimpleNamespace(
        source=SimpleNamespace(platform=SimpleNamespace(value="feishu"), chat_id=HOME_CHAT, is_bot=False),
        internal=False,
        text=nl_text,
        message_id=msg_id,
        raw_message=raw_msg,
        sender_id=lambda: ACTOR_ID,
    )
    opt_hooks["pre_gateway_dispatch"](event)
    token = turn_var.set(event)
    try:
        draft_fn = opt_tools["quant_trade_draft"][2]
        status_fn = opt_tools["quant_trade_status"][2]

        draft_res = json.loads(draft_fn({}))
        assert draft_res["schema"] == "QUANT_TRADE_DRAFT_V1"
        assert draft_res["state"] == "PREVIEWED"
        assert draft_res["trade_mode"] == "DISABLED"
        assert draft_res["trade_api_key"] == "NOT_CONFIGURED"
        assert draft_res["live_trading"] is False
        assert draft_res["autonomous_trading"] is False
        assert draft_res["execution_triggered"] is False
        assert draft_res["intent"]["symbol"] == "BTCUSDT"
        assert draft_res["intent"]["quantity"] == "0.05"
        assert draft_res["confirmation_card"]["schema"] == "2.0"

        # Verify local status query finds persisted draft
        status_res = json.loads(status_fn({"intent_id": draft_res["intent"]["intent_id"]}))
        assert status_res["count"] == 1
        assert status_res["items"][0]["state"] == "PREVIEWED"
        assert status_res["items"][0]["is_filled"] is False
        assert status_res["execution_triggered"] is False

        # Verify coordinator status distinguishes ACKNOWLEDGED from FILLED
        coord = _RecordingCoordinator(state="ACKNOWLEDGED", mode="SIMULATION")
        coord.confirm(
            TradeConfirmationV1(
                confirmation_id="conf_001",
                intent_id=draft_res["intent"]["intent_id"],
                revision=1,
                plan_sha256=draft_res["order_plan"]["plan_sha256"],
                owner_principal=draft_res["owner_principal"],
                confirmed_at_ms=NOW_MS,
                callback_token_id="a" * 64,
            )
        )
        coord_status = query_trade_status(
            _make_origin(msg_id=msg_id),
            {"intent_id": draft_res["intent"]["intent_id"]},
            policy=policy,
            state_dir=radar_state_path(state),
            coordinator=coord,
            trade_mode="SIMULATION",
        )
        assert coord_status["items"][0]["state"] == "ACKNOWLEDGED"
        assert coord_status["items"][0]["is_acknowledged_not_filled"] is True
        assert coord_status["items"][0]["is_filled"] is False
    finally:
        turn_var.reset(token)


# ---------------------------------------------------------------------------
# 5. Reconciled Fill Linkage -> ManualTradeJournal & review_reconciliation
# ---------------------------------------------------------------------------


def test_reconciled_fill_journal_linkage_no_hypothetical_blending(tmp_path):
    card = _make_genuine_card()
    state, facade, _ = _setup_state_with_card(tmp_path, card)
    journal = ManualTradeJournal(state, decision_db_path=facade.reader.path)
    root = radar_state_path(state)
    root.mkdir(mode=0o700, exist_ok=True)
    watchlist = OpportunityWatchlist(root / WATCHLIST_DB)
    exchange = ExchangeHistoryStore(state / EXCHANGE_HISTORY_DB)

    intent = TradeIntentV1(
        intent_id="ti_reconcile_001",
        revision=1,
        source="OPPORTUNITY_CARD",
        episode_id=card["episode_id"],
        symbol="BTCUSDT",
        action=TradeAction.OPEN_POSITION.value,
        side="BUY",
        order_type="LIMIT",
        quantity="0.05",
        price="65000",
        tp_targets=("68000",),
        sl_price="63500",
        account_scope="SIM_PRIMARY",
        created_at_ms=NOW_MS,
    )

    # ACKNOWLEDGED is strictly NOT a fill -> fail closed
    ack_result = ExecutionResultV1(
        intent_id=intent.intent_id,
        revision=1,
        state=TradeOrderState.ACKNOWLEDGED.value,
        mode=TradeMode.SIMULATION.value,
        leg_results=(
            _FakeLegAck(
                status="ACKNOWLEDGED",
                exchange_order_id="88001122",
                client_order_id="q14_ack_1",
                executed_qty="0",
                avg_price=None,
            ),
        ),
        partial_failure=False,
        reconcile_required=False,
        journal_link_id=None,
        message="ACK only",
    )
    with pytest.raises(BridgeError, match="TRADE_FILL_NOT_RECONCILED"):
        link_execution_result_to_journal(
            ack_result,
            intent=intent,
            journal=journal,
            operator_id=OWNER_OPEN_ID,
            reported_venue_ms=NOW_MS,
            linked_card_id=card["card_id"],
        )

    # reconcile_required=True -> fail closed
    unreconciled = ExecutionResultV1(
        intent_id=intent.intent_id,
        revision=1,
        state=TradeOrderState.FILLED.value,
        mode=TradeMode.SIMULATION.value,
        leg_results=(
            _FakeLegAck(
                status="FILLED",
                exchange_order_id="88001122",
                client_order_id="q14_fill_1",
                executed_qty="0.05",
                avg_price="65000",
            ),
        ),
        partial_failure=False,
        reconcile_required=True,
        journal_link_id=None,
        message="Needs reconcile",
    )
    with pytest.raises(BridgeError, match="TRADE_FILL_NOT_RECONCILED"):
        link_execution_result_to_journal(
            unreconciled,
            intent=intent,
            journal=journal,
            operator_id=OWNER_OPEN_ID,
            reported_venue_ms=NOW_MS,
        )

    # Reconciled FILLED execution links cleanly, idempotently, and keeps hypothetical separate
    filled_result = ExecutionResultV1(
        intent_id=intent.intent_id,
        revision=1,
        state=TradeOrderState.FILLED.value,
        mode=TradeMode.SIMULATION.value,
        leg_results=(
            _FakeLegAck(
                status="FILLED",
                exchange_order_id="88001122",
                client_order_id="q14_fill_1",
                executed_qty="0.05",
                avg_price="65000",
            ),
        ),
        partial_failure=False,
        reconcile_required=False,
        journal_link_id=None,
        message="SIMULATION FILLED",
    )
    hypothetical = {"sample_id": "hyp_001", "outcome_status": "HYPOTHETICAL_WIN", "mfe_r": "2.4"}
    linked = link_execution_result_to_journal(
        filled_result,
        intent=intent,
        journal=journal,
        operator_id=OWNER_OPEN_ID,
        reported_venue_ms=NOW_MS,
        linked_card_id=card["card_id"],
        fees_usdt="0.6500",
        hypothetical_outcome=hypothetical,
    )
    expected_trade_id = derive_trade_journal_link_id(intent.intent_id, "88001122")
    assert linked["trade_id"] == expected_trade_id
    assert linked["journal_link_id"] == expected_trade_id
    assert linked["exchange_order_id"] == "88001122"
    assert linked["numeric_order_ids"] == (88001122,)
    assert linked["reconciliation_status"] == "MATCHED_SYNTHETIC_SNAPSHOT"
    assert linked["blended_with_hypothetical"] is False
    assert linked["hypothetical_research_outcome"] == hypothetical
    assert "HYPOTHETICAL_WIN" not in json.dumps(linked["journal_event"])
    assert "HYPOTHETICAL_WIN" not in json.dumps(linked["realized_fill"])

    # Idempotent retry produces the exact same journal event without duplicating rows
    linked_retry = link_execution_result_to_journal(
        filled_result,
        intent=intent,
        journal=journal,
        operator_id=OWNER_OPEN_ID,
        reported_venue_ms=NOW_MS,
        linked_card_id=card["card_id"],
        fees_usdt="0.6500",
        hypothetical_outcome=hypothetical,
    )
    assert linked_retry["trade_id"] == expected_trade_id
    assert len(journal.list_events()) == 1

    # Joins read-only with review_reconciliation by explicit journal_entry_id + numeric_order_ids
    summary = reconcile_review(
        episode_id=card["episode_id"],
        symbol="BTCUSDT",
        watchlist=watchlist,
        journal=journal,
        scorecard_path=state / "scorecard.sqlite",
        exchange=exchange,
        journal_entry_id=linked["trade_id"],
        order_ids=linked["numeric_order_ids"],
    )
    assert linked["trade_id"] in summary.journal_entry_ids
    assert summary.hypothetical_mfe_mae_outcome is None
    assert summary.realized_pnl is None


# ---------------------------------------------------------------------------
# 6. QA Remediation Regressions (C-BLOCK-01, C-BLOCK-02, C-BLOCK-03)
# ---------------------------------------------------------------------------


def test_c_block_01_estimated_risk_r_and_market_fee_semantics(tmp_path):
    """C-BLOCK-01: estimated_risk_r is true risk in R (never R:R), and missing market ref price -> fee UNAVAILABLE."""
    # Exact QA reproduction: entry=100, stop=90, TP=120, qty=1.0 without risk_unit_usdt
    intent = TradeIntentV1(
        intent_id="ti_cblock01_001",
        revision=1,
        source="NL_DRAFT",
        episode_id=None,
        symbol="SOLUSDT",
        action=TradeAction.OPEN_POSITION.value,
        side="BUY",
        order_type="LIMIT",
        quantity="1",
        price="100",
        tp_targets=("120",),
        sl_price="90",
        account_scope="SIM_PRIMARY",
        created_at_ms=NOW_MS,
    )
    plan_no_unit = build_offline_order_plan(intent)
    assert plan_no_unit.valid is True
    assert plan_no_unit.estimated_risk_r is None
    assert plan_no_unit.reward_risk_ratio == "2.00"
    assert plan_no_unit.estimated_fee == "0.0200"

    card_no_unit = render_trade_confirmation_card(intent, plan_no_unit, trade_mode="DISABLED")
    card_no_unit_json = json.dumps(card_no_unit, ensure_ascii=False)
    assert "预估风险 2.00R" not in card_no_unit_json
    assert "UNAVAILABLE" in card_no_unit_json
    assert "预计盈亏比 (reward_risk_ratio)" in card_no_unit_json
    assert "2.00:1" in card_no_unit_json

    # With explicit 1R risk_unit_usdt=10 -> true risk = |100-90|*1 / 10 = 1.00R; reward/risk stays 2.00:1
    plan_1r = build_offline_order_plan(intent, risk_unit_usdt="10")
    assert plan_1r.estimated_risk_r == "1.00"
    assert plan_1r.reward_risk_ratio == "2.00"

    # With risk_unit_usdt=20 -> true risk = 10 / 20 = 0.50R; reward/risk stays 2.00:1
    plan_half_r = build_offline_order_plan(intent, risk_unit_usdt="20")
    assert plan_half_r.estimated_risk_r == "0.50"
    assert plan_half_r.reward_risk_ratio == "2.00"

    # Market entry without reference price: fee MUST be UNAVAILABLE (never TP/SL fallback or 0.0000)
    mkt_intent = TradeIntentV1(
        intent_id="ti_cblock01_mkt",
        revision=1,
        source="NL_DRAFT",
        episode_id=None,
        symbol="SOLUSDT",
        action=TradeAction.OPEN_POSITION.value,
        side="BUY",
        order_type="MARKET",
        quantity="1",
        price=None,
        tp_targets=("120",),
        sl_price="90",
        account_scope="SIM_PRIMARY",
        created_at_ms=NOW_MS,
    )
    mkt_plan = build_offline_order_plan(mkt_intent)
    assert mkt_plan.valid is True
    assert mkt_plan.estimated_fee == "UNAVAILABLE"
    assert mkt_plan.estimated_risk_r is None
    assert mkt_plan.reward_risk_ratio is None

    mkt_card = render_trade_confirmation_card(mkt_intent, mkt_plan, trade_mode="DISABLED")
    mkt_card_json = json.dumps(mkt_card, ensure_ascii=False)
    assert "UNAVAILABLE USDT" not in mkt_card_json
    assert "0.0000 USDT" not in mkt_card_json
    assert "预计入场手续费 (estimated_fee)" in mkt_card_json

    # Market entry WITH explicit caller reference_price computes taker fee accurately
    mkt_plan_with_ref = build_offline_order_plan(mkt_intent, reference_price="100", risk_unit_usdt="10")
    assert mkt_plan_with_ref.estimated_fee == "0.0500"
    assert mkt_plan_with_ref.estimated_risk_r == "1.00"
    assert mkt_plan_with_ref.reward_risk_ratio == "2.00"


def test_c_block_02_offline_fallback_rejects_unsupported_actions(tmp_path):
    """C-BLOCK-02: Offline fallback rejects non-entry/incomplete-context actions and never fabricates legs."""
    policy = _write_policy(tmp_path)
    origin = _make_origin(msg_id="om_cblock02_001")

    unsupported_cases = [
        (TradeAction.CANCEL_ORDER.value, "TARGET_ORDER_ID_REQUIRED_FOR_TRADE01B_PLANNER"),
        (TradeAction.AMEND_ORDER.value, "TARGET_ORDER_ID_REQUIRED_FOR_TRADE01B_PLANNER"),
        (TradeAction.SET_TP_SL.value, "POSITION_AND_PROTECTION_CONTEXT_REQUIRED_FOR_TRADE01B_PLANNER"),
        (TradeAction.REPLACE_TP_SL.value, "POSITION_AND_PROTECTION_CONTEXT_REQUIRED_FOR_TRADE01B_PLANNER"),
        (TradeAction.REDUCE_POSITION.value, "POSITION_CONTEXT_REQUIRED_FOR_TRADE01B_PLANNER"),
        (TradeAction.CLOSE_POSITION.value, "POSITION_CONTEXT_REQUIRED_FOR_TRADE01B_PLANNER"),
    ]

    for action, expected_context_reason in unsupported_cases:
        intent = TradeIntentV1(
            intent_id=f"ti_cblock02_{action.lower()}",
            revision=1,
            source="NL_DRAFT",
            episode_id=None,
            symbol="BTCUSDT",
            action=action,
            side="BUY",
            order_type="LIMIT",
            quantity="0.05",
            price="65000",
            tp_targets=(),
            sl_price=None,
            account_scope="SIM_PRIMARY",
            created_at_ms=NOW_MS,
        )
        plan = build_offline_order_plan(intent)
        assert plan.valid is False, f"{action} must NOT be marked valid in offline fallback"
        assert plan.legs == (), f"{action} must NOT fabricate legs"
        assert plan.estimated_fee == "UNAVAILABLE"
        assert plan.estimated_risk_r is None
        assert f"OFFLINE_FALLBACK_UNSUPPORTED_ACTION:{action}" in plan.rejection_reasons
        assert expected_context_reason in plan.rejection_reasons

        draft = draft_trade_intent(
            origin,
            {
                "symbol": "BTCUSDT",
                "action": action,
                "side": "BUY",
                "order_type": "LIMIT",
                "quantity": "0.05",
                "price": "65000",
                "account_scope": "SIM_PRIMARY",
            },
            policy=policy,
            trade_mode="SIMULATION",
            signing_key=ACTION_KEY,
        )
        assert draft["state"] == "REJECTED"
        assert draft["order_plan"]["valid"] is False
        assert draft["order_plan"]["legs"] == []
        actions = [b["value"]["action"] for b in _collect_buttons(draft["confirmation_card"])]
        assert "CONFIRM_TRADE_PLAN" not in actions
        assert actions == ["EDIT_TRADE_PLAN", "CANCEL_DRAFT"]

    # Supported entry actions (OPEN_POSITION, ADD_POSITION) continue to work cleanly
    for entry_action in (TradeAction.OPEN_POSITION.value, TradeAction.ADD_POSITION.value):
        draft_ok = draft_trade_intent(
            origin,
            {
                "symbol": "BTCUSDT",
                "action": entry_action,
                "side": "BUY",
                "order_type": "LIMIT",
                "quantity": "0.05",
                "price": "65000",
                "sl_price": "63500",
                "tp_targets": ["68000"],
                "account_scope": "SIM_PRIMARY",
            },
            policy=policy,
            trade_mode="DISABLED",
            signing_key=ACTION_KEY,
        )
        assert draft_ok["state"] == "PREVIEWED"
        assert draft_ok["order_plan"]["valid"] is True
        assert draft_ok["order_plan"]["legs"][0]["leg_role"] == "ENTRY"

    # Injecting a deterministic TRADE-01B-compatible planner still supports non-entry actions
    seen_intents = []

    def _custom_planner(intent_obj):
        seen_intents.append(intent_obj)
        from quant_agent_bridge.trade_cards import OrderPlanV1

        return OrderPlanV1(
            legs=(),
            risk_direction="REDUCING",
            estimated_fee="0.0000",
            estimated_risk_r=None,
            account_mode="SIM",
            position_mode="ONE_WAY",
            plan_sha256="d" * 64,
            valid=True,
            rejection_reasons=(),
        )

    delegated = draft_trade_intent(
        origin,
        {
            "symbol": "BTCUSDT",
            "action": "CANCEL_ORDER",
            "side": "BUY",
            "order_type": "LIMIT",
            "quantity": "0.05",
            "price": "65000",
        },
        policy=policy,
        planner=_custom_planner,
        trade_mode="SIMULATION",
    )
    assert len(seen_intents) == 1 and seen_intents[0].action == "CANCEL_ORDER"
    assert delegated["state"] == "PREVIEWED"
    assert delegated["order_plan"]["valid"] is True


def test_c_block_03_journal_fill_linkage_separates_entry_and_protective_exits(tmp_path):
    """C-BLOCK-03: Never double-count ENTRY + TP/SL quantities; emit separate exit events with exact IDs."""
    card = _make_genuine_card()
    state, facade, _ = _setup_state_with_card(tmp_path, card)
    journal = ManualTradeJournal(state, decision_db_path=facade.reader.path)

    intent = TradeIntentV1(
        intent_id="ti_cblock03_001",
        revision=1,
        source="OPPORTUNITY_CARD",
        episode_id=card["episode_id"],
        symbol="BTCUSDT",
        action=TradeAction.OPEN_POSITION.value,
        side="BUY",
        order_type="LIMIT",
        quantity="1",
        price="100",
        tp_targets=("120", "130"),
        sl_price="90",
        account_scope="SIM_PRIMARY",
        created_at_ms=NOW_MS,
    )

    # Exact QA reproduction: ENTRY=1.0 + TP=0.5 MUST write TRADE_OPEN(quantity_base="1") + TRADE_PARTIAL_CLOSE("0.5")
    partial_tp_result = ExecutionResultV1(
        intent_id=intent.intent_id,
        revision=1,
        state=TradeOrderState.FILLED.value,
        mode=TradeMode.SIMULATION.value,
        leg_results=(
            {
                "leg_role": "ENTRY",
                "status": "FILLED",
                "exchange_order_id": "1001",
                "client_order_id": "q14_entry_1001",
                "executed_qty": "1.0",
                "avg_price": "100",
                "reduce_only": False,
                "is_algo": False,
            },
            {
                "leg_role": "TP_1",
                "status": "FILLED",
                "exchange_order_id": "1002",
                "client_order_id": "q14_tp1_1002",
                "executed_qty": "0.5",
                "avg_price": "120",
                "reduce_only": True,
                "is_algo": True,
                "realized_pnl_usdt": "10.00",
            },
        ),
        partial_failure=False,
        reconcile_required=False,
        journal_link_id=None,
        message="Entry + TP1 filled",
    )

    linked = link_execution_result_to_journal(
        partial_tp_result,
        intent=intent,
        journal=journal,
        operator_id=OWNER_OPEN_ID,
        reported_venue_ms=NOW_MS,
        linked_card_id=card["card_id"],
        fees_usdt="0.0200",
    )
    expected_trade_id = derive_trade_journal_link_id(intent.intent_id, "1001")
    assert linked["trade_id"] == expected_trade_id
    assert linked["exchange_order_id"] == "1001"
    assert linked["exchange_order_ids"] == ("1001", "1002")
    assert linked["numeric_order_ids"] == (1001, 1002)
    assert linked["realized_fill"]["executed_qty"] == "1"
    assert linked["journal_event"]["event_kind"] == "TRADE_OPEN"
    assert linked["journal_event"]["quantity_base"] == "1"
    assert linked["journal_event"]["entry_price"] == "100"
    assert linked["journal_event"]["exit_price"] is None
    assert "order:1001" in linked["journal_event"]["tags"]

    assert len(linked["exit_journal_events"]) == 1
    tp_ev = linked["exit_journal_events"][0]
    assert tp_ev["trade_id"] == expected_trade_id
    assert tp_ev["event_kind"] == "TRADE_PARTIAL_CLOSE"
    assert tp_ev["quantity_base"] == "0.5"
    assert tp_ev["entry_price"] is None
    assert tp_ev["exit_price"] == "120"
    assert tp_ev["realized_pnl_usdt"] == "10.00"
    assert "order:1002" in tp_ev["tags"]
    assert "role:TP_1" in tp_ev["tags"]

    events = journal.list_events()
    assert len(events) == 2
    assert [e["event_kind"] for e in events] == ["TRADE_OPEN", "TRADE_PARTIAL_CLOSE"]
    assert [e["quantity_base"] for e in events] == ["1", "0.5"]

    # Idempotent retry does NOT duplicate either event
    linked_again = link_execution_result_to_journal(
        partial_tp_result,
        intent=intent,
        journal=journal,
        operator_id=OWNER_OPEN_ID,
        reported_venue_ms=NOW_MS,
        linked_card_id=card["card_id"],
        fees_usdt="0.0200",
    )
    assert linked_again["trade_id"] == expected_trade_id
    assert len(journal.list_events()) == 2

    # Full close via order_plan client_order_id mapping (acks carry no leg_role field)
    intent2 = TradeIntentV1(
        intent_id="ti_cblock03_002",
        revision=1,
        source="NL_DRAFT",
        episode_id=None,
        symbol="ETHUSDT",
        action=TradeAction.OPEN_POSITION.value,
        side="BUY",
        order_type="LIMIT",
        quantity="1",
        price="100",
        tp_targets=("120", "130"),
        sl_price="90",
        account_scope="SIM_PRIMARY",
        created_at_ms=NOW_MS,
    )
    plan2 = build_offline_order_plan(intent2)
    coid_by_role = {leg.leg_role: leg.client_order_id for leg in plan2.legs}
    full_close_result = ExecutionResultV1(
        intent_id=intent2.intent_id,
        revision=1,
        state=TradeOrderState.FILLED.value,
        mode=TradeMode.SIMULATION.value,
        leg_results=(
            _FakeLegAck("FILLED", "2001", coid_by_role["ENTRY"], "1.0", "100"),
            _FakeLegAck("FILLED", "2002", coid_by_role["TP_1"], "0.5", "120"),
            _FakeLegAck("FILLED", "2003", coid_by_role["TP_2"], "0.5", "130"),
        ),
        partial_failure=False,
        reconcile_required=False,
        journal_link_id=None,
        message="Entry + TP1 + TP2 filled",
    )
    linked2 = link_execution_result_to_journal(
        full_close_result,
        intent=intent2,
        journal=journal,
        operator_id=OWNER_OPEN_ID,
        reported_venue_ms=NOW_MS,
        order_plan=plan2,
    )
    t2_events = [e for e in journal.list_events() if e["trade_id"] == linked2["trade_id"]]
    assert [e["event_kind"] for e in t2_events] == ["TRADE_OPEN", "TRADE_PARTIAL_CLOSE", "TRADE_CLOSE"]
    assert [e["quantity_base"] for e in t2_events] == ["1", "0.5", "0.5"]
    assert linked2["exchange_order_ids"] == ("2001", "2002", "2003")
    assert [f["exchange_order_id"] for f in linked2["protective_exit_fills"]] == ["2002", "2003"]

    # Ambiguous multi-leg fill without any role/order_plan disambiguation fails closed
    ambiguous_result = ExecutionResultV1(
        intent_id=intent2.intent_id,
        revision=2,
        state=TradeOrderState.FILLED.value,
        mode=TradeMode.SIMULATION.value,
        leg_results=(
            _FakeLegAck("FILLED", "3001", "opaque_coid_a", "1.0", "100"),
            _FakeLegAck("FILLED", "3002", "opaque_coid_b", "0.5", "120"),
        ),
        partial_failure=False,
        reconcile_required=False,
        journal_link_id=None,
        message="Ambiguous legs",
    )
    with pytest.raises(BridgeError, match="TRADE_JOURNAL_LEG_ROLE_AMBIGUOUS"):
        link_execution_result_to_journal(
            ambiguous_result,
            intent=intent2,
            journal=journal,
            operator_id=OWNER_OPEN_ID,
            reported_venue_ms=NOW_MS,
        )
