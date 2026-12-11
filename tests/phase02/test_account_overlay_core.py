"""Pure offline unit tests for account_model, account_store, and account_overlay."""

from __future__ import annotations

import json
import sqlite3
import stat

import pytest
from test_s6_hermes import authorized_s5_plugin, s5_plugin

from quant_agent_bridge._primitives import BridgeError
from quant_agent_bridge.account_model import (
    ACCOUNT_POLICY_SCHEMA,
    ACCOUNT_SNAPSHOT_SCHEMA,
    LAYER2_LIVE_AUTHORIZED,
    RADAR_SYMBOLS,
    REFERENCE_DISCLAIMER,
    VENUE,
    seal_snapshot,
    validate_account_snapshot,
)
from quant_agent_bridge.account_overlay import (
    compute_account_overlay,
    validate_overlay_semantics,
)
from quant_agent_bridge.account_store import (
    QACS_APP_ID,
    AccountSnapshotStore,
    load_account_risk_policy,
)
from quant_core.model import CARD, DEFAULT_POLICY, SYNTHETIC, digest

__all__ = ["authorized_s5_plugin", "s5_plugin"]

BASE_QUERY_MS = 1_760_000_000_000


def _card(symbol="BTCUSDT", *, market_status="EXECUTABLE", direction="LONG"):
    entry_low, entry_high = ("89000.00", "90000.00") if symbol == "BTCUSDT" else ("3000.00", "3100.00")
    stop = "88000.00" if symbol == "BTCUSDT" else "2900.00"
    card = {
        "schema": CARD,
        "venue": VENUE,
        "symbol": symbol,
        "evaluated_ms": BASE_QUERY_MS - 30_000,
        "evidence": SYNTHETIC,
        "strategy": "B2",
        "strategy_evaluated": True,
        "market_status": market_status,
        "episode_id": digest(["acct-ep", symbol, direction]),
        "episode_state": "EXECUTABLE" if market_status == "EXECUTABLE" else "CANDIDATE",
        "reasons": [],
        "policy": DEFAULT_POLICY.data(),
        "plan": {
            "direction": direction,
            "entry_low": entry_low,
            "entry_high": entry_high,
            "hard_stop": stop,
        },
        "evaluation_receipt": {
            "source_origin": "SYNTHETIC_FIXTURE",
            "source_lane": SYNTHETIC,
            "source_scan_id": 1,
            "source_published_venue_ms": BASE_QUERY_MS - 35_000,
            "bar_cutoff_venue_ms": BASE_QUERY_MS - 40_000,
            "source_publication_sha256": digest(["acct-pub", symbol]),
            "source_lineage": digest(["acct-lin", symbol]),
        },
    }
    card["card_id"] = digest(["acct-card", symbol, market_status, direction])
    return card


def _asset(asset="USDT", wallet="10000.00", available="10000.00", *, is_credit=False):
    return {
        "asset": asset,
        "wallet_balance": wallet,
        "unrealized_profit": "0",
        "margin_balance": wallet,
        "available_balance": available,
        "max_withdraw_amount": available,
        "margin_available": True,
        "is_credit_asset": is_credit,
    }


def _pos_leg(
    *,
    symbol="BTCUSDT",
    position_side="BOTH",
    margin_type="CROSS",
    position_amt="0.1",
    entry_price="90000.00",
    mark_price="91000.00",
    notional_usdt="9100.00",
):
    return {
        "symbol": symbol,
        "in_quant_radar_universe": symbol in RADAR_SYMBOLS,
        "position_side": position_side,
        "margin_type": margin_type,
        "position_amt": position_amt,
        "entry_price": entry_price,
        "break_even_price": entry_price,
        "mark_price": mark_price,
        "liquidation_price": "70000.00",
        "unrealized_pnl": "100.00",
        "notional_usdt": notional_usdt,
        "leverage": "5",
        "isolated_margin": "0",
        "isolated_wallet": "0",
        "update_time_ms": BASE_QUERY_MS - 10_000,
    }


def _order(
    *,
    symbol="BTCUSDT",
    position_side="BOTH",
    side="SELL",
    order_type="STOP_MARKET",
    reduce_only=True,
    close_position=False,
    price=None,
    stop_price="88000.00",
    orig_qty="0.1",
    executed_qty="0",
    working_type="MARK_PRICE",
    status="NEW",
    tag="ord-1",
):
    return {
        "client_order_id_sha256": digest(["client-ord", symbol, tag]),
        "symbol": symbol,
        "position_side": position_side,
        "side": side,
        "order_type": order_type,
        "reduce_only": reduce_only,
        "close_position": close_position,
        "price": price,
        "stop_price": stop_price,
        "orig_qty": orig_qty,
        "executed_qty": executed_qty,
        "working_type": working_type,
        "status": status,
        "update_time_ms": BASE_QUERY_MS - 8_000,
    }


def _snapshot(
    *,
    fixture_id="FX-01",
    position_mode="ONE_WAY",
    multi_assets=False,
    wallet="25000.00",
    available="20000.00",
    venue_update_ms=BASE_QUERY_MS - 5_000,
    captured_local_ms=BASE_QUERY_MS - 4_000,
    positions=(),
    open_orders=(),
    assets=None,
    validate=True,
):
    raw = {
        "schema": ACCOUNT_SNAPSHOT_SCHEMA,
        "snapshot_id": "0" * 64,
        "venue": VENUE,
        "provenance": {
            "source_lane": "SYNTHETIC_FIXTURE",
            "evidence_tag": "SYNTHETIC_ACCOUNT_ONLY",
            "fixture_id": fixture_id,
            "endpoint_receipts": None,
            "snapshot_sha256": "0" * 64,
            "redaction_status": "NO_SECRETS_PRESENT",
        },
        "captured_local_ms": captured_local_ms,
        "venue_update_ms": venue_update_ms,
        "account_modes": {
            "position_mode": position_mode,
            "multi_assets_margin": multi_assets,
            "fee_tier_label": "VIP0",
        },
        "collateral_summary": {
            "settlement_mode": "MULTI_ASSET" if multi_assets else "SINGLE_ASSET_USDT",
            "total_wallet_balance_usdt": wallet,
            "total_unrealized_pnl_usdt": "0",
            "total_margin_balance_usdt": wallet,
            "available_balance_usdt": available,
            "total_initial_margin_usdt": "1000.00",
            "total_maint_margin_usdt": "100.00",
        },
        "assets": list(assets) if assets is not None else [_asset(wallet=wallet, available=available)],
        "positions": list(positions),
        "open_orders": list(open_orders),
        "recent_income_summary": {
            "window_start_ms": BASE_QUERY_MS - 86_400_000,
            "window_end_ms": BASE_QUERY_MS - 5_000,
            "realized_pnl_usdt": "0",
            "commission_usdt": "0",
            "funding_fee_usdt": "0",
            "net_realized_usdt": "0",
            "completeness": "COMPLETE",
        },
    }
    if not validate:
        return raw
    return seal_snapshot(raw)


def _policy(**overrides):
    base = {
        "schema": ACCOUNT_POLICY_SCHEMA,
        "policy_source": "SYNTHETIC_TEST_POLICY",
        "max_snapshot_age_ms": 300_000,
        "max_account_gross_notional_usdt": "50000.00",
        "max_account_leverage_ratio": "3.0",
        "max_symbol_notional_usdt": "20000.00",
        "max_single_trade_risk_usdt": "200.00",
        "max_single_trade_risk_pct_equity": "0.02",
        "max_daily_realized_loss_usdt": "500.00",
        "max_concurrent_open_positions": 4,
        "allow_adding_to_existing_symbol": True,
        "allow_opposite_direction_hedge": False,
        "require_existing_positions_stop_protected": True,
    }
    return base | overrides


def _unconfigured_policy():
    return {
        "schema": ACCOUNT_POLICY_SCHEMA,
        "policy_source": "UNCONFIGURED_DEFAULTS",
        "max_snapshot_age_ms": None,
        "max_account_gross_notional_usdt": None,
        "max_account_leverage_ratio": None,
        "max_symbol_notional_usdt": None,
        "max_single_trade_risk_usdt": None,
        "max_single_trade_risk_pct_equity": None,
        "max_daily_realized_loss_usdt": None,
        "max_concurrent_open_positions": None,
        "allow_adding_to_existing_symbol": None,
        "allow_opposite_direction_hedge": None,
        "require_existing_positions_stop_protected": None,
    }


def test_unconfigured_defaults_and_suitable_passive_plan():
    assert LAYER2_LIVE_AUTHORIZED is False
    card = _card("BTCUSDT", market_status="EXECUTABLE", direction="LONG")
    snap = _snapshot(fixture_id="FX-01")
    unconf = _unconfigured_policy()
    overlay = compute_account_overlay(card, snap, unconf, BASE_QUERY_MS)
    assert overlay["suitability_status"] == "LIMITS_UNCONFIGURED_UNKNOWN"
    assert overlay["passive_plan_reference"]["reference_max_base_qty"] == "UNKNOWN"
    validate_overlay_semantics(overlay, snap, card=card, policy=unconf)

    policy = _policy()
    overlay_ok = compute_account_overlay(card, snap, policy, BASE_QUERY_MS)
    assert overlay_ok["suitability_status"] == "SUITABLE_WITH_CONFIGURED_LIMITS"
    assert overlay_ok["passive_plan_reference"]["reference_max_base_qty"] == "0.100000"
    assert overlay_ok["passive_plan_reference"]["reference_disclaimer"] == REFERENCE_DISCLAIMER
    assert overlay_ok["safety_invariants"]["layer3_trade_enabled"] is False
    validate_overlay_semantics(overlay_ok, snap, card=card, policy=policy)


def test_hedge_conflict_sign_validation_and_stop_protection_fail_closed():
    card = _card("BTCUSDT", market_status="EXECUTABLE", direction="LONG")
    short_leg = _pos_leg(symbol="BTCUSDT", position_side="SHORT", position_amt="-0.1", notional_usdt="9100.00")
    short_stop = _order(symbol="BTCUSDT", position_side="SHORT", side="BUY", stop_price="93000.00", orig_qty="0.1")
    snap_hedge = _snapshot(fixture_id="FX-04", position_mode="HEDGE", positions=[short_leg], open_orders=[short_stop])

    blocked = compute_account_overlay(card, snap_hedge, _policy(allow_opposite_direction_hedge=False), BASE_QUERY_MS)
    assert blocked["suitability_status"] == "BLOCKED_BY_ACCOUNT_POLICY"
    assert "OPPOSITE_DIRECTION_CONFLICT" in blocked["blocking_reasons"]

    bad_sign = _snapshot(
        fixture_id="FX-04", position_mode="HEDGE",
        positions=[_pos_leg(symbol="BTCUSDT", position_side="LONG", position_amt="-0.1")], validate=False,
    )
    with pytest.raises(BridgeError, match="^ACCOUNT_SNAPSHOT_INVALID$"):
        validate_account_snapshot(bad_sign)

    unprotected = _snapshot(fixture_id="FX-06", positions=[_pos_leg(symbol="ETHUSDT", notional_usdt="3100.00")])
    overlay_no_stop = compute_account_overlay(card, unprotected, _policy(require_existing_positions_stop_protected=True), BASE_QUERY_MS)
    assert overlay_no_stop["suitability_status"] == "BLOCKED_BY_ACCOUNT_POLICY"
    assert overlay_no_stop["unprotected_positions"][0]["coverage_status"] == "NO_PROTECTIVE_STOP"


@pytest.mark.parametrize(
    ("second_order", "coverage", "warning"),
    [
        ({}, "PARTIAL_STOP_COVERAGE", "DUPLICATE_STOP_ORDER_ID_DEDUPLICATED"),
        ({"orig_qty": "0.06"}, "CANDIDATE_QTY_UNKNOWN", "CONFLICTING_DUPLICATE_ORDER_ID"),
        ({"stop_price": "87000"}, "CANDIDATE_QTY_UNKNOWN", "CONFLICTING_DUPLICATE_ORDER_ID"),
    ],
)
def test_duplicate_protective_orders_cannot_make_partial_coverage_full(second_order, coverage, warning):
    order = _order(orig_qty="0.05")
    snapshot = _snapshot(positions=[_pos_leg()], open_orders=[order, order | second_order])
    policy = _policy(require_existing_positions_stop_protected=True)
    card = _card()
    overlay = compute_account_overlay(card, snapshot, policy, BASE_QUERY_MS)
    assert overlay["suitability_status"] == "BLOCKED_BY_ACCOUNT_POLICY"
    assert overlay["unprotected_positions"][0]["coverage_status"] == coverage
    assert warning in overlay["warnings"]
    validate_overlay_semantics(overlay, snapshot, card=card, policy=policy)


def test_stale_missing_timestamp_and_store_round_trip(private_state):
    card = _card("BTCUSDT", market_status="EXECUTABLE")
    policy = _policy(max_snapshot_age_ms=300_000)

    aged = _snapshot(fixture_id="FX-08", venue_update_ms=BASE_QUERY_MS - 400_000, captured_local_ms=BASE_QUERY_MS - 399_000)
    assert compute_account_overlay(card, aged, policy, BASE_QUERY_MS)["suitability_status"] == "ACCOUNT_STALE"

    no_ts = _snapshot(fixture_id="FX-08", venue_update_ms=None)
    assert compute_account_overlay(card, no_ts, policy, BASE_QUERY_MS)["suitability_status"] == "ACCOUNT_STALE"

    store = AccountSnapshotStore(private_state)
    fresh = _snapshot(fixture_id="FX-02")
    store.append(fresh)
    loaded = store.latest()
    assert loaded["snapshot_id"] == fresh["snapshot_id"]
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    with sqlite3.connect(store.path) as db:
        assert db.execute("PRAGMA application_id").fetchone()[0] == QACS_APP_ID

    policy_file = private_state / "account_risk_policy.json"
    policy_file.write_text(json.dumps(policy | {"policy_source": "OPERATOR_LOCAL_CONFIG"}), encoding="utf-8")
    policy_file.chmod(0o600)
    loaded_policy = load_account_risk_policy(policy_file)
    assert loaded_policy["max_single_trade_risk_usdt"] == "200.00"


def test_multisymbol_gross_notional_limit_blocks_overlay():
    positions = [
        _pos_leg(symbol="BTCUSDT", notional_usdt="9100.00"),
        _pos_leg(symbol="ETHUSDT", position_amt="-0.1", notional_usdt="-3100.00"),
    ]
    snapshot = _snapshot(positions=positions)
    overlay = compute_account_overlay(
        _card(), snapshot, _policy(max_account_gross_notional_usdt="10000.00",
                                   require_existing_positions_stop_protected=False), BASE_QUERY_MS,
    )
    assert overlay["portfolio_metrics"]["total_gross_notional_usdt"] == "12200.00"
    assert overlay["portfolio_metrics"]["total_net_notional_usdt"] == "6000.00"
    assert overlay["suitability_status"] == "BLOCKED_BY_ACCOUNT_POLICY"
    assert "GROSS_NOTIONAL_EXCEEDS_LIMIT:observed=12200.00,limit=10000.00" in overlay["blocking_reasons"]


def test_layer2_snapshot_stays_blocked_at_hermes_boundary(private_state, monkeypatch, authorized_s5_plugin):
    snapshot = _snapshot()
    snapshot["provenance"]["source_lane"] = "LAYER2_READONLY_SNAPSHOT"
    store = AccountSnapshotStore(private_state)
    with pytest.raises(BridgeError, match="^ACCOUNT_LAYER2_NOT_AUTHORIZED$"):
        store.append(snapshot)

    plugin = authorized_s5_plugin
    monkeypatch.setattr(plugin, "STATE", private_state)
    monkeypatch.setattr(plugin, "CLOCK_MS", lambda: BASE_QUERY_MS)
    monkeypatch.setattr(AccountSnapshotStore, "latest", lambda _: snapshot)
    with pytest.raises(BridgeError, match="^ACCOUNT_LAYER2_NOT_AUTHORIZED$"):
        plugin.account_overlay({"mode": "portfolio_summary"})
