"""Regression tests for P0 fixes: read-only outbox, single-DB delivery_ready,
incremental Radar manifest consistency, and 3-state card interaction."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from _market_summary_fixtures import _card
from test_v15_client05_sol import _buttons, _text
from test_v15_v6_integrated_terminal import NOW, SENDER, SIGNING_KEY
from test_v15_v6_signed_gateway_route import _setup
from test_v15_v6_signed_gateway_route import interaction as signed_route_interaction

from quant_agent_bridge._primitives import BridgeError
from quant_agent_bridge.feishu_environment import bind_actions
from quant_agent_bridge.hermes_adapter import HOME_CHAT, FeishuOrigin
from quant_agent_bridge.market_capture import capture_latest
from quant_agent_bridge.outbox import (
    OUTBOX_NAME,
    READY_NAME,
    CardUpdateKey,
    CardUpdateOutbox,
    DeliveryKey,
    Outbox,
    SummaryDeliveryKey,
    SummaryDeliveryOutbox,
)
from quant_agent_bridge.publication_manifest import PublicationManifestStore, resolve_manifest_path
from quant_agent_bridge.v6_cards import render_opportunity
from quant_agent_bridge.v6_opportunity_view import build_unified_opportunity_view
from quant_transport.routes import DAILY_USE_SYMBOLS


def _sha(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def test_outbox_single_db_and_legacy_ready_migration(tmp_path):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    key = DeliveryKey(_sha("card-1"), "oc_chat", _sha("payload-1"))

    box = Outbox(state)
    assert not (state / READY_NAME).exists()
    assert box.delivery_state(key) == "NOT_SENT"
    assert box.mark_ready(key) is None
    assert not (state / READY_NAME).exists()
    assert box.delivery_state(key) == "READY"
    assert box.claim(key) is None
    assert box.delivery_state(key) == "AMBIGUOUS"
    assert box.finish(key, "PROVIDER_ACK", "om_msg_1")["status"] == "SENT"
    assert box.delivery_state(key) == "SENT"

    # Legacy bridge_outbox_ready.sqlite migration on reopen
    legacy_state = tmp_path / "legacy_state"
    legacy_state.mkdir(mode=0o700)
    legacy_key = DeliveryKey(_sha("legacy-card"), "oc_chat", _sha("legacy-payload"))
    legacy_ready = legacy_state / READY_NAME
    with sqlite3.connect(legacy_ready) as db:
        db.execute(
            "CREATE TABLE delivery_ready (card_id TEXT, receive_id TEXT, card_digest TEXT, "
            "PRIMARY KEY(card_id, receive_id, card_digest)) WITHOUT ROWID"
        )
        db.execute("INSERT INTO delivery_ready VALUES (?,?,?)", legacy_key)
    legacy_ready.chmod(0o600)

    migrated = Outbox(legacy_state)
    assert (legacy_state / OUTBOX_NAME).is_file()
    assert migrated.delivery_state(legacy_key) == "READY"
    assert migrated.claim(legacy_key) is None
    assert migrated.delivery_state(legacy_key) == "AMBIGUOUS"


def test_card_and_summary_outbox_read_only_mode(tmp_path):
    state = tmp_path / "ro_state"
    state.mkdir(mode=0o700)

    card_key = CardUpdateKey(
        original_message_id="om_anchor_1",
        receive_id=HOME_CHAT,
        episode_id=_sha("ep-1"),
        candidate_id=_sha("cand-1"),
        source_publication_sha256=_sha("pub-1"),
        revision=1,
        lifecycle_status="WATCH",
        payload_digest=_sha("body-1"),
    )
    CardUpdateOutbox(state).record_initial_delivery(card_key, state="PROVIDER_ACK")

    sum_key = SummaryDeliveryKey(
        receive_id=HOME_CHAT,
        tick_ms=NOW - (NOW % 14_400_000),
        config_sha256=_sha("cfg-1"),
        source_publication_sha256=_sha("pub-1"),
        summary_id=_sha("sum-1"),
        universe_digest=_sha("univ-1"),
        payload_digest=_sha("sum-body-1"),
    )
    summary_box = SummaryDeliveryOutbox(state)
    assert summary_box.claim(sum_key) is None
    summary_box.finish(sum_key, "PROVIDER_ACK", "om_summary_1")

    # Simulate read-only directory / file permissions (like systemd ReadOnlyPaths)
    for db_file in state.glob("*.sqlite"):
        db_file.chmod(0o400)
    state.chmod(0o500)
    try:
        ro_card = CardUpdateOutbox.existing(state)
        assert ro_card is not None and ro_card.read_only is True
        status = ro_card.callback_status("om_anchor_1")
        assert status is not None and status["state"] == "PROVIDER_ACK"
        ep_status = ro_card.episode_latest_status(receive_id=HOME_CHAT, episode_id=card_key.episode_id)
        assert ep_status is not None and ep_status["original_message_id"] == "om_anchor_1"
        assert ro_card.update_state(card_key) == "UPDATED"
        with pytest.raises(BridgeError, match="OUTBOX_READ_ONLY"):
            ro_card.record_initial_delivery(card_key)

        ro_sum = SummaryDeliveryOutbox(state, read_only=True)
        assert ro_sum.has_acknowledged_message(receive_id=HOME_CHAT, message_id="om_summary_1") is True
        assert ro_sum.has_acknowledged_message(receive_id=HOME_CHAT, message_id="om_other") is False
        with pytest.raises(BridgeError, match="OUTBOX_READ_ONLY"):
            ro_sum.claim(sum_key)
    finally:
        state.chmod(0o700)
        for db_file in state.glob("*.sqlite"):
            db_file.chmod(0o600)


def test_incremental_radar_manifest_retains_ready_and_capture_latest_recovers(tmp_path):
    import sys

    radar_dir = Path(__file__).resolve().parents[2] / "infrastructure/s6-radar"
    if str(radar_dir) not in sys.path:
        sys.path.insert(0, str(radar_dir))
    import run_radar

    state = tmp_path / "operator"
    state.mkdir(mode=0o700)

    ready_pub = _sha("full-scan-10")
    ready_cards = {}
    for sym in DAILY_USE_SYMBOLS:
        c = _card(sym, NOW, status="NO_SETUP")
        c["evaluation_receipt"]["source_publication_sha256"] = ready_pub
        c["evaluation_receipt"]["source_scan_id"] = 10
        ready_cards[sym] = c

    full_res = run_radar._publish_advisory_manifest(
        state, list(ready_cards.values()), DAILY_USE_SYMBOLS, kind="NORMAL", reported_errors={},
    )
    assert full_res["status"] == "READY"
    ready_gen = full_res["generation_id"]

    # Incremental 5m ACTIVE scan with only 1 active symbol must retain READY
    active_card = _card("SOLUSDT", NOW + 300_000, status="WATCH")
    active_card["evaluation_receipt"]["source_publication_sha256"] = _sha("active-scan-11")
    active_card["evaluation_receipt"]["source_scan_id"] = 11
    active_res = run_radar._publish_advisory_manifest(
        state, [active_card], DAILY_USE_SYMBOLS, kind="ACTIVE", reported_errors={},
    )
    assert active_res["status"] == "INCREMENTAL_RETAINED_READY"
    assert active_res["latest_ready_generation_id"] == ready_gen

    store = PublicationManifestStore(resolve_manifest_path(state))
    assert store.latest_ready()["generation_id"] == ready_gen

    # Abnormal NORMAL scan with symbol_errors still publishes INCOMPLETE
    err_card = _card("BTCUSDT", NOW + 600_000, status="NO_SETUP")
    err_card["evaluation_receipt"]["source_publication_sha256"] = _sha("err-scan-12")
    err_card["evaluation_receipt"]["source_scan_id"] = 12
    err_res = run_radar._publish_advisory_manifest(
        state, [err_card], DAILY_USE_SYMBOLS, kind="NORMAL", reported_errors={"ETHUSDT": "TIMEOUT"},
    )
    assert err_res["status"] == "INCOMPLETE"

    # capture_latest recovers full 5-symbol READY generation when latest_cards has newer partial scan
    all_by_id = {c["card_id"]: c for c in ready_cards.values()}
    all_by_id[active_card["card_id"]] = active_card
    latest_list = [active_card] + [c for sym, c in ready_cards.items() if sym != "SOLUSDT"]
    facade = SimpleNamespace(
        state=state,
        projection_only=True,
        latest_cards=lambda: latest_list,
        card_detail=lambda cid: all_by_id[cid],
    )
    interaction = SimpleNamespace(
        facade=facade,
        market_context=lambda **_kwargs: {"reason": "CONTEXT_ABSENT"},
    )
    captured = capture_latest(interaction)
    assert captured.publication_manifest["status"] == "READY"
    assert captured.publication_manifest["generation_id"] == ready_gen
    assert set(captured.cards) == set(DAILY_USE_SYMBOLS)


def test_card_three_state_hides_buttons_for_expired_and_terminal(private_state):
    interaction = signed_route_interaction.__wrapped__(private_state)
    _, _, _, client, _, clock = _setup(private_state, interaction)
    card = _card("BTCUSDT", NOW, status="WATCH")
    card["episode"] = {
        "episode_id": card["episode_id"],
        "expires_at_ms": NOW + 3_600_000,
        "direction": "LONG",
    }
    binder = bind_actions(
        "candidate", card["card_id"], chat_id=HOME_CHAT, sender_open_id=SENDER,
        signing_key=SIGNING_KEY, symbol="BTCUSDT", revision=1, expected_chat_id=HOME_CHAT,
    )

    # Active card has action buttons
    active_view = build_unified_opportunity_view(card, now_ms=NOW)
    active_card = render_opportunity(active_view, card, action=binder, history_frames={})
    assert {"track", "fast", "skip_menu"} <= set(_buttons(active_card))

    # Expired card hides action buttons and timeframe buttons
    expired_now = card["episode"]["expires_at_ms"] + 60_000
    expired_view = build_unified_opportunity_view(card, now_ms=expired_now)
    assert expired_view.is_expired is True
    expired_card = render_opportunity(expired_view, card, action=binder, history_frames={})
    assert _buttons(expired_card) == {}

    # Terminal INVALID card hides all buttons
    invalid_card_data = _card("ETHUSDT", NOW, status="INVALID")
    invalid_card_data["episode"] = {
        "episode_id": invalid_card_data["episode_id"],
        "expires_at_ms": NOW + 3_600_000,
        "direction": "LONG",
    }
    invalid_view = build_unified_opportunity_view(invalid_card_data, now_ms=NOW)
    assert invalid_view.is_terminal is True
    invalid_rendered = render_opportunity(invalid_view, invalid_card_data, action=binder, history_frames={})
    assert _buttons(invalid_rendered) == {}

    # Clicking an acknowledged but expired candidate card degrades cleanly to a buttonless expired snapshot
    client.interaction.facade.card_detail = lambda cid: card if cid == card["card_id"] else None
    client.interaction.facade.latest_cards = lambda sym=None: [card]
    anchor_key = CardUpdateKey(
        original_message_id="om_cand_exp",
        receive_id=HOME_CHAT,
        episode_id=card["episode_id"],
        candidate_id=card.get("opportunity_id") or card["card_id"],
        source_publication_sha256=card["evaluation_receipt"]["source_publication_sha256"],
        revision=1,
        lifecycle_status="WATCH",
        payload_digest=_sha("cand-exp-body"),
    )
    CardUpdateOutbox(private_state).record_initial_delivery(anchor_key, state="PROVIDER_ACK")

    origin = FeishuOrigin(SENDER, HOME_CHAT, "om_cand_exp", expired_now)
    val = binder("track")
    assert client._candidate_anchor_acknowledged(origin, val, card=card) is True
    forged_origin = FeishuOrigin(SENDER, HOME_CHAT, "om_unacked", expired_now)
    assert client._candidate_anchor_acknowledged(forged_origin, val, card=card) is False

    clock[0] = expired_now
    reply = client.handle(origin, val, signing_key=SIGNING_KEY)
    assert set(reply) == {"card"} and reply["card"]["type"] == "raw"
    reply_card = reply["card"]["data"]
    assert "行情已过期" in _text(reply_card)
    assert _buttons(reply_card) == {}
