import json
import sqlite3
import stat
from copy import deepcopy
from decimal import Decimal

import pytest

from quant_agent_bridge.account_model import (
    CONTRACT_ID,
    LAYER2_LIVE_AUTHORIZED,
    REFERENCE_DISCLAIMER,
    SYNTHETIC_ACCOUNT_BANNER,
    seal_snapshot,
    validate_account_snapshot,
    validate_open_order,
)
from quant_agent_bridge.account_overlay import (
    classify_position_stop,
    compute_account_overlay,
    compute_portfolio_summary,
    validate_overlay_semantics,
)
from quant_agent_bridge.account_store import (
    QACS_APP_ID,
    AccountSnapshotStore,
    load_account_risk_policy,
)
from quant_agent_bridge.facade import AgentFacade, BridgeError
from quant_agent_bridge.stage8_facade import Stage8Facade
from quant_agent_bridge.synthetic_fixtures import (
    BASE_QUERY_MS,
    build_fx_01,
    build_fx_02,
    build_fx_03,
    build_fx_04,
    build_fx_05,
    build_fx_06a,
    build_fx_06b,
    build_fx_06c,
    build_fx_06d,
    build_fx_06e,
    build_fx_06f,
    build_fx_07,
    build_fx_08,
    build_fx_10,
    build_layer2_blocked_snapshot,
    build_s8d_r01_order,
    build_s8d_r01_snapshot,
    build_synthetic_card,
    build_synthetic_test_policy,
    build_unconfigured_policy,
    make_asset,
    make_open_order,
    make_position_leg,
    make_snapshot,
    publish_cards_to_journal,
)


def test_fx01_unconfigured_defaults_honest_unknown():
    card = build_synthetic_card("BTCUSDT", market_status="EXECUTABLE")
    overlay = compute_account_overlay(card, build_fx_01(), build_unconfigured_policy(), BASE_QUERY_MS)
    assert overlay["suitability_status"] == "LIMITS_UNCONFIGURED_UNKNOWN"
    assert overlay["limits_coverage"] == "UNCONFIGURED"
    assert len(overlay["unconfigured_limits"]) == 6
    assert overlay["account_snapshot_anchor"]["snapshot_freshness_status"] == "UNKNOWN_NO_THRESHOLD_CONFIGURED"
    assert overlay["passive_plan_reference"]["risk_budget_usdt"] == "UNKNOWN"
    assert overlay["passive_plan_reference"]["reference_max_base_qty"] == "UNKNOWN"
    validate_overlay_semantics(overlay, build_fx_01(), card=card, policy=build_unconfigured_policy())


def test_fx02_suitable_with_configured_limits_and_passive_plan():
    card = build_synthetic_card("BTCUSDT", market_status="EXECUTABLE", direction="LONG")
    snap = build_fx_02()
    policy = build_synthetic_test_policy()
    overlay = compute_account_overlay(card, snap, policy, BASE_QUERY_MS)
    assert overlay["suitability_status"] == "SUITABLE_WITH_CONFIGURED_LIMITS"
    assert overlay["limits_coverage"] == "COMPLETE"
    assert overlay["unprotected_positions"] == []
    assert overlay["blocking_reasons"] == []
    assert overlay["warnings"] == []
    assert overlay["safety_invariants"] == {
        "layer3_trade_enabled": False,
        "can_upgrade_market_status": False,
        "manual_verification_required": True,
    }
    ref = overlay["passive_plan_reference"]
    assert ref["worst_case_entry_price"] == "90000.00"
    assert ref["stop_distance_abs"] == "2000.00"
    assert ref["reference_max_base_qty"] == "0.100000"
    assert ref["reference_disclaimer"] == REFERENCE_DISCLAIMER
    validate_overlay_semantics(overlay, snap, card=card, policy=policy)


def test_fx03_multisymbol_portfolio_and_gross_notional_limit():
    card = build_synthetic_card("BTCUSDT", market_status="EXECUTABLE", direction="LONG")
    snap = build_fx_03()
    policy_ok = build_synthetic_test_policy()
    overlay_a = compute_account_overlay(card, snap, policy_ok, BASE_QUERY_MS)
    metrics = overlay_a["portfolio_metrics"]
    assert metrics["total_gross_notional_usdt"] == "23500.00"
    assert metrics["total_net_notional_usdt"] == "16300.00"
    assert metrics["effective_account_leverage"] == "0.9400"
    assert overlay_a["unprotected_positions"] == []
    assert len(overlay_a["position_stop_assessments"]) == 3
    assert all(
        a["stop_protection_status"] == "VERIFIED_FULL_STOP_MARKET"
        for a in overlay_a["position_stop_assessments"]
    )
    assert overlay_a["suitability_status"] == "CAUTION_EXISTING_EXPOSURE"
    assert "SAME_SYMBOL_EXISTING_EXPOSURE" in overlay_a["warnings"]

    policy_cap = build_synthetic_test_policy(max_account_gross_notional_usdt="20000.00")
    overlay_b = compute_account_overlay(card, snap, policy_cap, BASE_QUERY_MS)
    assert overlay_b["suitability_status"] == "BLOCKED_BY_ACCOUNT_POLICY"
    assert any("GROSS_NOTIONAL_EXCEEDS_LIMIT" in r for r in overlay_b["blocking_reasons"])


def test_fx04_hedge_dual_side_and_sign_validation():
    card = build_synthetic_card("BTCUSDT", market_status="EXECUTABLE", direction="LONG")
    snap = build_fx_04()
    policy_block = build_synthetic_test_policy(allow_opposite_direction_hedge=False)
    overlay_a = compute_account_overlay(card, snap, policy_block, BASE_QUERY_MS)
    assert overlay_a["portfolio_metrics"]["open_leg_count"] == 2
    assert overlay_a["portfolio_metrics"]["open_symbol_count"] == 1
    assert overlay_a["unprotected_positions"] == []
    assert overlay_a["suitability_status"] == "BLOCKED_BY_ACCOUNT_POLICY"
    assert "OPPOSITE_DIRECTION_CONFLICT" in overlay_a["blocking_reasons"]

    policy_allow = build_synthetic_test_policy(allow_opposite_direction_hedge=True)
    overlay_b = compute_account_overlay(card, snap, policy_allow, BASE_QUERY_MS)
    assert overlay_b["suitability_status"] == "CAUTION_EXISTING_EXPOSURE"
    assert "HEDGE_BOTH_SIDES_OPEN" in overlay_b["warnings"]

    bad_long = make_snapshot(
        fixture_id="FX-04",
        position_mode="HEDGE",
        positions=[make_position_leg(symbol="BTCUSDT", position_side="LONG", margin_type="CROSS", position_amt="-0.1")],
        validate=False,
    )
    with pytest.raises(BridgeError, match="^ACCOUNT_SNAPSHOT_INVALID$"):
        validate_account_snapshot(bad_long)

    bad_short = make_snapshot(
        fixture_id="FX-04",
        position_mode="HEDGE",
        positions=[make_position_leg(symbol="BTCUSDT", position_side="SHORT", margin_type="CROSS", position_amt="0.1")],
        validate=False,
    )
    with pytest.raises(BridgeError, match="^ACCOUNT_SNAPSHOT_INVALID$"):
        validate_account_snapshot(bad_short)


def test_fx05_multi_assets_bnfcr_credit_and_isolated_conflict():
    card = build_synthetic_card("SOLUSDT", market_status="EXECUTABLE", direction="LONG")
    snap = build_fx_05(with_isolated_conflict=False)
    policy = build_synthetic_test_policy()
    overlay = compute_account_overlay(card, snap, policy, BASE_QUERY_MS)
    assert overlay["suitability_status"] == "CAUTION_EXISTING_EXPOSURE"
    assert overlay["portfolio_metrics"]["credit_wallet_balance_usdt"] == "1200.00"
    assert overlay["portfolio_metrics"]["available_balance_usdt"] == "8400.00"
    for flag in (
        "MULTI_ASSETS_MARGIN_ACTIVE",
        "BNFCR_CREDIT_PRESENT",
        "NON_USDT_COLLATERAL_HAIRCUT_UNKNOWN",
    ):
        assert flag in overlay["warnings"]

    snap_conflict = build_fx_05(with_isolated_conflict=True)
    overlay_conflict = compute_account_overlay(card, snap_conflict, policy, BASE_QUERY_MS)
    assert "MULTI_ASSET_ISOLATED_CONFLICT" in overlay_conflict["warnings"]


@pytest.mark.parametrize(
    ("builder", "expected_status", "expected_reason"),
    [
        (build_fx_06a, "NO_PROTECTIVE_STOP", "NO_CANDIDATE_STOP_ORDER"),
        (build_fx_06b, "PARTIAL_STOP_COVERAGE", "PARTIAL_STOP_MARKET_COVERAGE"),
        (lambda: build_fx_06c("null_orig_qty"), "CANDIDATE_QTY_UNKNOWN", "STOP_ORDER_QTY_UNKNOWN"),
        (lambda: build_fx_06c("partial_null_executed"), "CANDIDATE_QTY_UNKNOWN", "STOP_ORDER_QTY_UNKNOWN"),
        (lambda: build_fx_06d("long_nonprotective"), "INVALID_NONPROTECTIVE_TRIGGER", "NONPROTECTIVE_TRIGGER_SIDE_LONG"),
        (lambda: build_fx_06d("short_nonprotective"), "INVALID_NONPROTECTIVE_TRIGGER", "NONPROTECTIVE_TRIGGER_SIDE_SHORT"),
        (lambda: build_fx_06d("null_stop_price"), "INVALID_NONPROTECTIVE_TRIGGER", "STOP_PRICE_UNKNOWN"),
        (lambda: build_fx_06d("null_mark_price"), "INVALID_NONPROTECTIVE_TRIGGER", "REFERENCE_MARK_PRICE_UNKNOWN"),
        (lambda: build_fx_06d("contract_working_type"), "INVALID_NONPROTECTIVE_TRIGGER", "UNVERIFIED_WORKING_TYPE"),
        (lambda: build_fx_06d("unknown_working_type"), "INVALID_NONPROTECTIVE_TRIGGER", "UNVERIFIED_WORKING_TYPE"),
        (lambda: build_fx_06e("stop_limit"), "UNCERTAIN_STOP_LIMIT_EXECUTION", "STOP_LIMIT_FILL_NOT_GUARANTEED"),
        (lambda: build_fx_06e("trailing_stop"), "UNCERTAIN_STOP_LIMIT_EXECUTION", "TRAILING_STOP_SEMANTICS_UNKNOWN"),
    ],
)
def test_fx06_non_verified_stop_states_fail_closed(builder, expected_status, expected_reason):
    card = build_synthetic_card("BTCUSDT", market_status="EXECUTABLE", direction="LONG")
    snap = builder()

    enforced = build_synthetic_test_policy(require_existing_positions_stop_protected=True)
    overlay_blocked = compute_account_overlay(card, snap, enforced, BASE_QUERY_MS)
    assert overlay_blocked["suitability_status"] == "BLOCKED_BY_ACCOUNT_POLICY"
    assert overlay_blocked["stop_protection_policy_enforced"] is True
    assert overlay_blocked["unprotected_positions"][0]["coverage_status"] == expected_status
    assert overlay_blocked["unprotected_positions"][0]["reason_code"] == expected_reason
    assert any(expected_status in reason for reason in overlay_blocked["blocking_reasons"])
    validate_overlay_semantics(overlay_blocked, snap, card=card, policy=enforced)

    unenforced = build_synthetic_test_policy(require_existing_positions_stop_protected=None)
    overlay_caution = compute_account_overlay(card, snap, unenforced, BASE_QUERY_MS)
    assert overlay_caution["suitability_status"] == "CAUTION_EXISTING_EXPOSURE"
    assert "UNPROTECTED_POSITION_DETECTED" in overlay_caution["warnings"]
    assert expected_status in overlay_caution["warnings"]


@pytest.mark.parametrize("variant", ["close_position", "split_orders"])
def test_fx06f_verified_full_stop_market_passes(variant):
    card = build_synthetic_card("BTCUSDT", market_status="EXECUTABLE", direction="LONG")
    snap = build_fx_06f(variant)
    policy = build_synthetic_test_policy(require_existing_positions_stop_protected=True)
    overlay = compute_account_overlay(card, snap, policy, BASE_QUERY_MS)
    assert overlay["suitability_status"] == "SUITABLE_WITH_CONFIGURED_LIMITS"
    assert overlay["unprotected_positions"] == []
    assert overlay["position_stop_assessments"][0]["stop_protection_status"] == "VERIFIED_FULL_STOP_MARKET"
    validate_overlay_semantics(overlay, snap, card=card, policy=policy)


def test_fx07_non_radar_bnb_exposure_blocks_leverage():
    card = build_synthetic_card("ETHUSDT", market_status="EXECUTABLE", direction="LONG")
    snap = build_fx_07()
    policy = build_synthetic_test_policy(max_account_leverage_ratio="2.0")
    overlay = compute_account_overlay(card, snap, policy, BASE_QUERY_MS)
    metrics = overlay["portfolio_metrics"]
    assert metrics["radar_universe_gross_notional_usdt"] == "0"
    assert metrics["non_radar_gross_notional_usdt"] == "24000.00"
    assert metrics["total_gross_notional_usdt"] == "24000.00"
    assert metrics["effective_account_leverage"] == "2.4000"
    assert overlay["suitability_status"] == "BLOCKED_BY_ACCOUNT_POLICY"
    assert any("ACCOUNT_LEVERAGE_EXCEEDS_LIMIT" in r for r in overlay["blocking_reasons"])


@pytest.mark.parametrize(
    ("variant", "expected_freshness"),
    [
        ("aged", "STALE_EXCEEDS_CONFIGURED_THRESHOLD"),
        ("missing_venue_ts", "UNKNOWN_MISSING_VENUE_TIMESTAMP"),
        ("clock_skew", "UNKNOWN_CLOCK_SKEW"),
    ],
)
def test_fx08_stale_missing_and_clock_skew(variant, expected_freshness):
    card = build_synthetic_card("BTCUSDT", market_status="EXECUTABLE")
    policy = build_synthetic_test_policy(max_snapshot_age_ms=300_000)
    overlay = compute_account_overlay(card, build_fx_08(variant), policy, BASE_QUERY_MS)
    assert overlay["suitability_status"] == "ACCOUNT_STALE"
    assert overlay["account_snapshot_anchor"]["snapshot_freshness_status"] == expected_freshness


@pytest.mark.parametrize(
    ("symbol", "market_status"),
    [("BTCUSDT", "WATCH"), ("ETHUSDT", "NO_SETUP"), ("SOLUSDT", "SOURCE_BLOCKED")],
)
def test_fx09_non_executable_cards_never_upgrade(symbol, market_status):
    card = build_synthetic_card(symbol, market_status=market_status, with_plan=(market_status == "WATCH"))
    policy = build_synthetic_test_policy()
    overlay = compute_account_overlay(card, build_fx_02(), policy, BASE_QUERY_MS)
    assert overlay["suitability_status"] == "NOT_APPLICABLE_MARKET_NOT_EXECUTABLE"
    assert overlay["passive_plan_reference"] is None
    assert overlay["market_card_anchor"]["market_status"] == market_status
    assert overlay["safety_invariants"]["can_upgrade_market_status"] is False


def test_fx10_partial_fields_and_negative_margin_balance():
    card = build_synthetic_card("BTCUSDT", market_status="EXECUTABLE")
    policy = build_synthetic_test_policy(max_daily_realized_loss_usdt="500.00")

    overlay_partial = compute_account_overlay(card, build_fx_10("partial_fields"), policy, BASE_QUERY_MS)
    assert overlay_partial["portfolio_metrics"]["margin_ratio"] == "UNKNOWN"
    assert "MISSING_CRITICAL_ACCOUNT_FIELDS" in overlay_partial["warnings"]
    assert "UNKNOWN_PARTIAL_INCOME_WINDOW" in overlay_partial["warnings"]
    assert overlay_partial["suitability_status"] == "CAUTION_EXISTING_EXPOSURE"

    overlay_neg = compute_account_overlay(card, build_fx_10("negative_margin"), policy, BASE_QUERY_MS)
    assert overlay_neg["suitability_status"] == "BLOCKED_BY_ACCOUNT_POLICY"
    assert any("CRITICAL_NONPOSITIVE_MARGIN_BALANCE" in r for r in overlay_neg["blocking_reasons"])


def test_layer2_readonly_snapshot_hard_blocked(private_state):
    assert LAYER2_LIVE_AUTHORIZED is False
    l2_snap = build_layer2_blocked_snapshot()
    card = build_synthetic_card("BTCUSDT", market_status="EXECUTABLE")
    publish_cards_to_journal(private_state / "decision.sqlite", [card])

    with pytest.raises(BridgeError, match="^ACCOUNT_LAYER2_NOT_AUTHORIZED$"):
        validate_account_snapshot(l2_snap)

    store = AccountSnapshotStore(private_state)
    with pytest.raises(BridgeError, match="^ACCOUNT_LAYER2_NOT_AUTHORIZED$"):
        store.append(l2_snap)

    with pytest.raises(BridgeError, match="^ACCOUNT_LAYER2_NOT_AUTHORIZED$"):
        compute_account_overlay(card, l2_snap, build_synthetic_test_policy(), BASE_QUERY_MS)

    # Even if a valid L2 row is injected into SQLite manually, store + facade fail closed.
    store.append(build_fx_01())
    raw_json = json.dumps(l2_snap, sort_keys=True, separators=(",", ":"))
    chain_sha = AccountSnapshotStore._chain_digest(
        seq=2,
        snapshot_id=l2_snap["snapshot_id"],
        source_lane="LAYER2_READONLY_SNAPSHOT",
        evidence_tag="PERSONAL_ACCOUNT_READONLY_GENUINE",
        captured_local_ms=l2_snap["captured_local_ms"],
        venue_update_ms=l2_snap["venue_update_ms"],
        payload_sha=l2_snap["snapshot_id"],
        prior_sha=sqlite3.connect(store.path).execute("SELECT chain_sha FROM account_snapshots WHERE seq=1").fetchone()[0],
    )
    db = sqlite3.connect(store.path)
    try:
        db.execute(
            "INSERT INTO account_snapshots VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                2,
                l2_snap["snapshot_id"],
                "LAYER2_READONLY_SNAPSHOT",
                "PERSONAL_ACCOUNT_READONLY_GENUINE",
                l2_snap["captured_local_ms"],
                l2_snap["venue_update_ms"],
                raw_json,
                l2_snap["snapshot_id"],
                sqlite3.connect(store.path).execute("SELECT chain_sha FROM account_snapshots WHERE seq=1").fetchone()[0],
                chain_sha,
            ),
        )
        db.commit()
    finally:
        db.close()

    with pytest.raises(BridgeError, match="^ACCOUNT_LAYER2_NOT_AUTHORIZED$"):
        store.latest()

    facade = Stage8Facade(private_state, clock_ms=lambda: BASE_QUERY_MS)
    with pytest.raises(BridgeError, match="^ACCOUNT_LAYER2_NOT_AUTHORIZED$"):
        facade.account_overlay({"mode": "card_overlay", "symbol": "BTCUSDT"})


def test_qacs_sqlite_append_only_triggers_and_tamper_detection(private_state):
    store = AccountSnapshotStore(private_state)
    snap1 = store.append(build_fx_01())
    assert store.append(snap1) == snap1
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600

    db = sqlite3.connect(store.path)
    try:
        assert db.execute("PRAGMA application_id").fetchone()[0] == QACS_APP_ID
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        with pytest.raises(sqlite3.DatabaseError, match="QACS_APPEND_ONLY"):
            db.execute("UPDATE account_snapshots SET payload='{}' WHERE seq=1")
        with pytest.raises(sqlite3.DatabaseError, match="QACS_APPEND_ONLY"):
            db.execute("DELETE FROM account_snapshots WHERE seq=1")

        # Tamper after bypassing trigger to verify read-side hash-chain verification.
        db.execute("DROP TRIGGER lock_account_snapshots_UPDATE")
        db.execute("UPDATE account_snapshots SET chain_sha='bad' WHERE seq=1")
        db.commit()
    finally:
        db.close()

    with pytest.raises(BridgeError, match="^ACCOUNT_SNAPSHOT_INTEGRITY_FAILURE$"):
        store.latest()


def test_policy_permissions_and_stage8_facade_boundaries(private_state, tmp_path):
    assert load_account_risk_policy(None)["policy_source"] == "UNCONFIGURED_DEFAULTS"

    policy_file = tmp_path / "risk_policy.json"
    policy_file.write_text(json.dumps(build_synthetic_test_policy()))
    policy_file.chmod(0o640)
    with pytest.raises(BridgeError, match="^ACCOUNT_POLICY_PERMISSIONS$"):
        load_account_risk_policy(policy_file)

    link_path = tmp_path / "risk_policy_link.json"
    policy_file.chmod(0o600)
    link_path.symlink_to(policy_file)
    with pytest.raises(BridgeError, match="^ACCOUNT_POLICY_PERMISSIONS$"):
        load_account_risk_policy(link_path)

    loaded = load_account_risk_policy(policy_file)
    assert loaded["policy_source"] == "SYNTHETIC_TEST_POLICY"

    bad_policy = tmp_path / "bad_policy.json"
    bad_policy.write_text(json.dumps(build_synthetic_test_policy(max_account_leverage_ratio="-1.0")))
    bad_policy.chmod(0o600)
    with pytest.raises(BridgeError, match="^ACCOUNT_POLICY_INVALID$"):
        load_account_risk_policy(bad_policy)

    card = build_synthetic_card("BTCUSDT", market_status="EXECUTABLE")
    publish_cards_to_journal(private_state / "decision.sqlite", [card])
    AccountSnapshotStore(private_state).append(build_fx_02())
    s8 = Stage8Facade(private_state, policy_path=policy_file, clock_ms=lambda: BASE_QUERY_MS)

    with pytest.raises(BridgeError, match="^INVALID_ARGUMENT$"):
        s8.account_overlay({"mode": "card_overlay", "symbol": "BTCUSDT", "policy_overrides": {"max_account_leverage_ratio": "99"}})

    env = s8.account_overlay({"mode": "card_overlay", "symbol": "BTCUSDT"})
    assert env["contract_id"] == CONTRACT_ID
    assert SYNTHETIC_ACCOUNT_BANNER in env["provenance"]["provenance_banners"]
    assert env["deterministic_facts"]["overlay"]["suitability_status"] == "SUITABLE_WITH_CONFIGURED_LIMITS"

    summary_env = s8.account_overlay({"mode": "portfolio_summary", "include_open_orders": False})
    assert summary_env["deterministic_facts"]["portfolio_summary"]["open_orders"] is None


def test_stage8_facade_market_context_delegation_hook(private_state):
    card = build_synthetic_card("BTCUSDT", market_status="WATCH")
    publish_cards_to_journal(private_state / "decision.sqlite", [card])

    calls: list[tuple[str, str | None, str | None]] = []

    def fake_s6_query(kind: str, *, symbol: str | None = None, card_id: str | None = None):
        calls.append((kind, symbol, card_id))
        if symbol in {"ETHUSDT", "SOLUSDT"}:
            raise BridgeError("NOT_FOUND")
        return {
            "schema": "S6_CONTEXT_QUERY_V1",
            "card_id": card["card_id"],
            "symbol": "BTCUSDT",
            "as_of_ms": card["evaluation_receipt"]["source_published_venue_ms"],
            "account": "UNAVAILABLE",
            "market_status": "WATCH",
            "context": None,
            "reason": "CONTEXT_ABSENT",
        }

    s8 = Stage8Facade(private_state, market_context_query=fake_s6_query, clock_ms=lambda: BASE_QUERY_MS)
    with pytest.raises(BridgeError, match="^INVALID_ARGUMENT$"):
        s8.market_context({"symbol": "BTCUSDT", "card_id": card["card_id"]})

    res = s8.market_context({})
    assert res["status"] == "DEGRADED"
    assert res["deterministic_facts"]["canonical_reader"] == "quant_agent_bridge.context_reader"
    assert len(res["deterministic_facts"]["items"]) == 1
    assert res["deterministic_facts"]["items"][0]["reason"] == "CONTEXT_ABSENT"
    assert calls == [
        ("market_context", "BTCUSDT", None),
        ("market_context", "ETHUSDT", None),
        ("market_context", "SOLUSDT", None),
    ]

    def failing_s6_query(kind: str, *, symbol: str | None = None, card_id: str | None = None):
        raise BridgeError("UNVERIFIED_BINDING")

    s8_fail = Stage8Facade(private_state, market_context_query=failing_s6_query, clock_ms=lambda: BASE_QUERY_MS)
    with pytest.raises(BridgeError, match="^UNVERIFIED_BINDING$"):
        s8_fail.market_context({})


# --- Explicit S8D-R01 Semantic Enforcement Test Suite ---


def test_s8d_r01_negative_and_zero_stop_price_rejected():
    leg = make_position_leg()
    for variant in ("negative_stop_price", "zero_stop_price"):
        bad_order = build_s8d_r01_order(variant)
        with pytest.raises(BridgeError, match="^ACCOUNT_SNAPSHOT_INVALID$"):
            validate_open_order(bad_order)
        with pytest.raises(BridgeError, match="^ACCOUNT_SNAPSHOT_INVALID$"):
            validate_account_snapshot(build_s8d_r01_snapshot(variant))
        assess, _ = classify_position_stop(leg, [bad_order])
        assert assess["stop_protection_status"] == "INVALID_NONPROTECTIVE_TRIGGER"
        assert assess["reason_code"] == "INVALID_NONPOSITIVE_STOP_PRICE"
        assert assess["verified_stop_market_remaining_qty"] == "0"


def test_s8d_r01_negative_orig_and_executed_qty_rejected():
    leg = make_position_leg()
    for variant in ("negative_orig_qty", "negative_executed_qty"):
        bad_order = build_s8d_r01_order(variant)
        with pytest.raises(BridgeError, match="^ACCOUNT_SNAPSHOT_INVALID$"):
            validate_open_order(bad_order)
        with pytest.raises(BridgeError, match="^ACCOUNT_SNAPSHOT_INVALID$"):
            validate_account_snapshot(build_s8d_r01_snapshot(variant))
        assess, _ = classify_position_stop(leg, [bad_order])
        assert assess["stop_protection_status"] == "INVALID_NONPROTECTIVE_TRIGGER"
        assert assess["reason_code"] == "NEGATIVE_ORDER_QUANTITY"
        assert assess["verified_stop_market_remaining_qty"] == "0"


def test_s8d_r01_contradictory_executed_gt_orig_and_nonpositive_orig_rejected():
    leg = make_position_leg()
    for variant, expected_reason in (
        ("executed_gt_orig", "EXECUTED_QTY_EXCEEDS_ORIG_QTY"),
        ("nonpositive_orig_qty", "NONPOSITIVE_ORIG_QTY"),
    ):
        bad_order = build_s8d_r01_order(variant)
        with pytest.raises(BridgeError, match="^ACCOUNT_SNAPSHOT_INVALID$"):
            validate_open_order(bad_order)
        with pytest.raises(BridgeError, match="^ACCOUNT_SNAPSHOT_INVALID$"):
            validate_account_snapshot(build_s8d_r01_snapshot(variant))
        assess, _ = classify_position_stop(leg, [bad_order])
        assert assess["stop_protection_status"] == "INVALID_NONPROTECTIVE_TRIGGER"
        assert assess["reason_code"] == expected_reason
        assert assess["verified_stop_market_remaining_qty"] == "0"


def test_s8d_r01_exhausted_active_order_rejected_and_contributes_zero_protection():
    leg = make_position_leg()
    exhausted = build_s8d_r01_order("exhausted_active_order")
    with pytest.raises(BridgeError, match="^ACCOUNT_SNAPSHOT_INVALID$"):
        validate_open_order(exhausted)
    with pytest.raises(BridgeError, match="^ACCOUNT_SNAPSHOT_INVALID$"):
        validate_account_snapshot(build_s8d_r01_snapshot("exhausted_active_order"))
    assess, _ = classify_position_stop(leg, [exhausted])
    assert assess["stop_protection_status"] == "INVALID_NONPROTECTIVE_TRIGGER"
    assert assess["reason_code"] == "EXHAUSTED_ACTIVE_ORDER_ANOMALY"
    assert assess["verified_stop_market_remaining_qty"] == "0"


def test_s8d_r01_duplicate_protective_order_ids_deduplicated():
    card = build_synthetic_card("BTCUSDT", market_status="EXECUTABLE", direction="LONG")
    policy = build_synthetic_test_policy(require_existing_positions_stop_protected=True)
    snap_dup = build_s8d_r01_snapshot("duplicate_order_ids")
    overlay = compute_account_overlay(card, snap_dup, policy, BASE_QUERY_MS)

    assess = overlay["position_stop_assessments"][0]
    assert assess["stop_protection_status"] == "PARTIAL_STOP_COVERAGE"
    assert Decimal(assess["verified_stop_market_remaining_qty"]) == Decimal("20.0")
    assert "DUPLICATE_STOP_ORDER_ID_DEDUPLICATED" in overlay["warnings"]
    assert overlay["suitability_status"] == "BLOCKED_BY_ACCOUNT_POLICY"

    snap_conflict = build_s8d_r01_snapshot("conflicting_duplicate_ids")
    overlay_conflict = compute_account_overlay(card, snap_conflict, policy, BASE_QUERY_MS)
    assert overlay_conflict["position_stop_assessments"][0]["stop_protection_status"] == "CANDIDATE_QTY_UNKNOWN"
    assert overlay_conflict["suitability_status"] == "BLOCKED_BY_ACCOUNT_POLICY"


def test_s8d_r01_unknown_id_orders_cannot_stack_to_verified_full():
    card = build_synthetic_card("BTCUSDT", market_status="EXECUTABLE", direction="LONG")
    policy = build_synthetic_test_policy(require_existing_positions_stop_protected=True)

    for variant in ("unknown_id_stacking", "unknown_id_single_non_close"):
        snap = build_s8d_r01_snapshot(variant)
        overlay = compute_account_overlay(card, snap, policy, BASE_QUERY_MS)
        assess = overlay["position_stop_assessments"][0]
        assert assess["stop_protection_status"] == "CANDIDATE_QTY_UNKNOWN"
        assert assess["reason_code"] == "STOP_ORDER_IDENTITY_UNKNOWN"
        assert assess["verified_stop_market_remaining_qty"] == "UNKNOWN"
        assert overlay["suitability_status"] == "BLOCKED_BY_ACCOUNT_POLICY"


def test_s8d_r01_tampered_predeclared_verified_label_rejected_and_recomputed():
    card = build_synthetic_card("BTCUSDT", market_status="EXECUTABLE", direction="LONG")
    policy = build_synthetic_test_policy(require_existing_positions_stop_protected=True)
    snap = build_s8d_r01_snapshot("partial_qty_one_on_thirty")

    overlay = compute_account_overlay(card, snap, policy, BASE_QUERY_MS)
    assert overlay["position_stop_assessments"][0]["stop_protection_status"] == "PARTIAL_STOP_COVERAGE"
    assert overlay["position_stop_assessments"][0]["verified_stop_market_remaining_qty"] == "1.0"
    assert overlay["suitability_status"] == "BLOCKED_BY_ACCOUNT_POLICY"

    # Tamper a pre-declared overlay claiming VERIFIED_FULL_STOP_MARKET on qty 1 for pos 30.
    tampered = deepcopy(overlay)
    tampered["position_stop_assessments"][0]["stop_protection_status"] = "VERIFIED_FULL_STOP_MARKET"
    tampered["unprotected_positions"] = []
    tampered["blocking_reasons"] = []
    tampered["suitability_status"] = "SUITABLE_WITH_CONFIGURED_LIMITS"

    with pytest.raises(BridgeError, match="^ACCOUNT_OVERLAY_SEMANTIC_MISMATCH$"):
        validate_overlay_semantics(tampered, snap, card=card, policy=policy)
    with pytest.raises(BridgeError, match="^ACCOUNT_OVERLAY_SEMANTIC_MISMATCH$"):
        validate_overlay_semantics(tampered)

    # Even if attacker re-signs overlay_sha256 with forged VERIFIED_FULL_STOP_MARKET on qty 1:
    resigned = deepcopy(tampered)
    from quant_core.model import digest as core_digest

    resigned["overlay_sha256"] = core_digest({k: v for k, v in resigned.items() if k != "overlay_sha256"})
    with pytest.raises(BridgeError, match="^ACCOUNT_OVERLAY_SEMANTIC_MISMATCH$"):
        validate_overlay_semantics(resigned)
    with pytest.raises(BridgeError, match="^ACCOUNT_OVERLAY_SEMANTIC_MISMATCH$"):
        validate_overlay_semantics(resigned, snap, card=card, policy=policy)

    # Even if attacker forges remaining qty = "30.0" in the overlay JSON while raw snapshot has 1:
    forged_qty = deepcopy(tampered)
    forged_qty["position_stop_assessments"][0]["verified_stop_market_remaining_qty"] = "30.0"
    forged_qty["overlay_sha256"] = core_digest({k: v for k, v in forged_qty.items() if k != "overlay_sha256"})
    with pytest.raises(BridgeError, match="^ACCOUNT_OVERLAY_SEMANTIC_MISMATCH$"):
        validate_overlay_semantics(forged_qty, snap, card=card, policy=policy)


def test_agent_facade_untouched_and_seal_snapshot_validates():
    snap = seal_snapshot(build_fx_01())
    assert validate_account_snapshot(snap) == snap
    assert hasattr(AgentFacade, "query")


# --- S8S-F01 Cross-Branch Identity Reconciliation Regression Suite ---


def _make_sol30_snapshot(open_orders: list[dict]) -> dict:
    leg = make_position_leg(
        symbol="SOLUSDT",
        position_side="BOTH",
        margin_type="ISOLATED",
        position_amt="30.0",
        mark_price="180.0",
        liquidation_price="140.00",
        notional_usdt="5400.00",
    )
    return make_snapshot(
        fixture_id="FX-06",
        total_wallet_balance_usdt="9850.00",
        total_unrealized_pnl_usdt="150.00",
        total_margin_balance_usdt="10000.00",
        available_balance_usdt="8000.00",
        total_initial_margin_usdt="1080.00",
        total_maint_margin_usdt="50.00",
        assets=[
            make_asset(
                wallet_balance="9850.00",
                unrealized_profit="150.00",
                margin_balance="10000.00",
                available_balance="8000.00",
                max_withdraw_amount="8000.00",
            )
        ],
        positions=[leg],
        open_orders=open_orders,
    )


def test_s8s_f01_case_a_identical_duplicate_partial_stop():
    oid = "a" * 64
    orders = [
        make_open_order(
            client_order_id_sha256=oid,
            close_position=False,
            orig_qty="15.0",
            executed_qty="0",
            stop_price="170.0",
        ),
        make_open_order(
            client_order_id_sha256=oid,
            close_position=False,
            orig_qty="15.00",
            executed_qty="0",
            stop_price="170.0",
        ),
    ]
    snap = _make_sol30_snapshot(orders)
    assess, adv = classify_position_stop(snap["positions"][0], orders)
    assert assess["stop_protection_status"] == "PARTIAL_STOP_COVERAGE"
    assert Decimal(assess["verified_stop_market_remaining_qty"]) == Decimal("15.0")
    assert "DUPLICATE_STOP_ORDER_ID_DEDUPLICATED" in adv

    card = build_synthetic_card("BTCUSDT", market_status="EXECUTABLE", direction="LONG")
    policy = build_synthetic_test_policy(require_existing_positions_stop_protected=True)
    overlay = compute_account_overlay(card, snap, policy, BASE_QUERY_MS)
    assert overlay["suitability_status"] == "BLOCKED_BY_ACCOUNT_POLICY"
    assert overlay["unprotected_positions"][0]["coverage_status"] == "PARTIAL_STOP_COVERAGE"
    assert "DUPLICATE_STOP_ORDER_ID_DEDUPLICATED" in overlay["warnings"]
    validate_overlay_semantics(overlay, snap, card=card, policy=policy)


def test_s8s_f01_case_b_conflicting_duplicate_qty():
    oid = "a" * 64
    orders = [
        make_open_order(
            client_order_id_sha256=oid,
            close_position=False,
            orig_qty="15.0",
            executed_qty="0",
            stop_price="170.0",
        ),
        make_open_order(
            client_order_id_sha256=oid,
            close_position=False,
            orig_qty="30.0",
            executed_qty="0",
            stop_price="170.0",
        ),
    ]
    snap = _make_sol30_snapshot(orders)
    assess, adv = classify_position_stop(snap["positions"][0], orders)
    assert assess["stop_protection_status"] == "CANDIDATE_QTY_UNKNOWN"
    assert assess["reason_code"] == "CONFLICTING_DUPLICATE_ORDER_ID"
    assert assess["verified_stop_market_remaining_qty"] == "UNKNOWN"
    assert "CONFLICTING_DUPLICATE_ORDER_ID" in adv

    card = build_synthetic_card("BTCUSDT", market_status="EXECUTABLE", direction="LONG")
    policy = build_synthetic_test_policy(require_existing_positions_stop_protected=True)
    overlay = compute_account_overlay(card, snap, policy, BASE_QUERY_MS)
    assert overlay["suitability_status"] == "BLOCKED_BY_ACCOUNT_POLICY"
    assert overlay["unprotected_positions"][0]["coverage_status"] == "CANDIDATE_QTY_UNKNOWN"
    assert overlay["unprotected_positions"][0]["reason_code"] == "CONFLICTING_DUPLICATE_ORDER_ID"
    validate_overlay_semantics(overlay, snap, card=card, policy=policy)


@pytest.mark.parametrize("close_flags", [(False, True), (True, False)])
def test_s8s_f01_case_c_close_position_conflict_same_id(close_flags):
    oid = "a" * 64
    orders = [
        make_open_order(
            client_order_id_sha256=oid,
            close_position=close_flags[0],
            orig_qty="15.0",
            executed_qty="0",
            stop_price="170.0",
        ),
        make_open_order(
            client_order_id_sha256=oid,
            close_position=close_flags[1],
            orig_qty="15.0",
            executed_qty="0",
            stop_price="170.0",
        ),
    ]
    snap = _make_sol30_snapshot(orders)
    assess, adv = classify_position_stop(snap["positions"][0], orders)
    assert assess["stop_protection_status"] == "CANDIDATE_QTY_UNKNOWN"
    assert assess["reason_code"] == "CONFLICTING_DUPLICATE_ORDER_ID"
    assert assess["verified_stop_market_remaining_qty"] == "UNKNOWN"
    assert "CONFLICTING_DUPLICATE_ORDER_ID" in adv

    card = build_synthetic_card("BTCUSDT", market_status="EXECUTABLE", direction="LONG")
    policy = build_synthetic_test_policy(require_existing_positions_stop_protected=True)
    overlay = compute_account_overlay(card, snap, policy, BASE_QUERY_MS)
    assert overlay["suitability_status"] == "BLOCKED_BY_ACCOUNT_POLICY"
    assert overlay["unprotected_positions"][0]["coverage_status"] == "CANDIDATE_QTY_UNKNOWN"
    assert overlay["unprotected_positions"][0]["reason_code"] == "CONFLICTING_DUPLICATE_ORDER_ID"
    validate_overlay_semantics(overlay, snap, card=card, policy=policy)


@pytest.mark.parametrize("stop_prices", [("170.0", "185.0"), ("185.0", "170.0")])
def test_s8s_f01_case_d_trigger_price_conflict_same_id(stop_prices):
    oid = "a" * 64
    orders = [
        make_open_order(
            client_order_id_sha256=oid,
            close_position=False,
            orig_qty="30.0",
            executed_qty="0",
            stop_price=stop_prices[0],
        ),
        make_open_order(
            client_order_id_sha256=oid,
            close_position=False,
            orig_qty="30.0",
            executed_qty="0",
            stop_price=stop_prices[1],
        ),
    ]
    snap = _make_sol30_snapshot(orders)
    assess, adv = classify_position_stop(snap["positions"][0], orders)
    assert assess["stop_protection_status"] == "CANDIDATE_QTY_UNKNOWN"
    assert assess["reason_code"] == "CONFLICTING_DUPLICATE_ORDER_ID"
    assert assess["verified_stop_market_remaining_qty"] == "UNKNOWN"
    assert "CONFLICTING_DUPLICATE_ORDER_ID" in adv

    card = build_synthetic_card("BTCUSDT", market_status="EXECUTABLE", direction="LONG")
    policy = build_synthetic_test_policy(require_existing_positions_stop_protected=True)
    overlay = compute_account_overlay(card, snap, policy, BASE_QUERY_MS)
    assert overlay["suitability_status"] == "BLOCKED_BY_ACCOUNT_POLICY"
    assert overlay["unprotected_positions"][0]["coverage_status"] == "CANDIDATE_QTY_UNKNOWN"
    assert overlay["unprotected_positions"][0]["reason_code"] == "CONFLICTING_DUPLICATE_ORDER_ID"
    validate_overlay_semantics(overlay, snap, card=card, policy=policy)


def test_s8s_f01_case_e_null_id_non_stacking():
    orders = [
        make_open_order(
            client_order_id_sha256=None,
            close_position=False,
            orig_qty="20.0",
            executed_qty="0",
            stop_price="170.0",
        ),
        make_open_order(
            client_order_id_sha256=None,
            close_position=False,
            orig_qty="20.0",
            executed_qty="0",
            stop_price="170.0",
        ),
    ]
    snap = _make_sol30_snapshot(orders)
    assess, _ = classify_position_stop(snap["positions"][0], orders)
    assert assess["stop_protection_status"] == "CANDIDATE_QTY_UNKNOWN"
    assert assess["reason_code"] == "STOP_ORDER_IDENTITY_UNKNOWN"
    assert assess["verified_stop_market_remaining_qty"] == "UNKNOWN"

    card = build_synthetic_card("BTCUSDT", market_status="EXECUTABLE", direction="LONG")
    policy = build_synthetic_test_policy(require_existing_positions_stop_protected=True)
    overlay = compute_account_overlay(card, snap, policy, BASE_QUERY_MS)
    assert overlay["suitability_status"] == "BLOCKED_BY_ACCOUNT_POLICY"
    assert overlay["unprotected_positions"][0]["coverage_status"] == "CANDIDATE_QTY_UNKNOWN"
    validate_overlay_semantics(overlay, snap, card=card, policy=policy)


@pytest.mark.parametrize(
    "colliding_kwargs",
    [
        {"order_type": "LIMIT", "reduce_only": False, "price": "175.0", "stop_price": None},
        {"order_type": "STOP", "reduce_only": True, "price": "169.5", "stop_price": "170.0"},
    ],
)
def test_s8s_f01_cross_order_type_identity_conflict(colliding_kwargs):
    oid = "a" * 64
    orders = [
        make_open_order(
            client_order_id_sha256=oid,
            order_type="STOP_MARKET",
            close_position=False,
            orig_qty="30.0",
            executed_qty="0",
            stop_price="170.0",
        ),
        make_open_order(
            client_order_id_sha256=oid,
            close_position=False,
            orig_qty="30.0",
            executed_qty="0",
            **colliding_kwargs,
        ),
    ]
    snap = _make_sol30_snapshot(orders)
    assess, adv = classify_position_stop(snap["positions"][0], orders)
    assert assess["stop_protection_status"] == "CANDIDATE_QTY_UNKNOWN"
    assert assess["reason_code"] == "CONFLICTING_DUPLICATE_ORDER_ID"
    assert "CONFLICTING_DUPLICATE_ORDER_ID" in adv

    card = build_synthetic_card("BTCUSDT", market_status="EXECUTABLE", direction="LONG")
    policy = build_synthetic_test_policy(require_existing_positions_stop_protected=True)
    overlay = compute_account_overlay(card, snap, policy, BASE_QUERY_MS)
    assert overlay["suitability_status"] == "BLOCKED_BY_ACCOUNT_POLICY"
    assert overlay["unprotected_positions"][0]["coverage_status"] == "CANDIDATE_QTY_UNKNOWN"
    assert overlay["unprotected_positions"][0]["reason_code"] == "CONFLICTING_DUPLICATE_ORDER_ID"
    validate_overlay_semantics(overlay, snap, card=card, policy=policy)


def test_s8s_f01_positive_independent_id_coexistence_control():
    orders = [
        make_open_order(
            client_order_id_sha256="b" * 64,
            order_type="STOP_MARKET",
            close_position=False,
            orig_qty="30.0",
            executed_qty="0",
            stop_price="170.0",
        ),
        make_open_order(
            client_order_id_sha256="c" * 64,
            order_type="STOP_MARKET",
            close_position=False,
            orig_qty="30.0",
            executed_qty="0",
            stop_price="185.0",
        ),
    ]
    snap = _make_sol30_snapshot(orders)
    assess, adv = classify_position_stop(snap["positions"][0], orders)
    assert assess["stop_protection_status"] == "VERIFIED_FULL_STOP_MARKET"
    assert assess["verified_stop_market_remaining_qty"] == "30.0"
    assert "STRAY_NONQUALIFYING_STOP_ORDER_PRESENT" in adv

    card = build_synthetic_card("BTCUSDT", market_status="EXECUTABLE", direction="LONG")
    policy = build_synthetic_test_policy(require_existing_positions_stop_protected=True)
    overlay = compute_account_overlay(card, snap, policy, BASE_QUERY_MS)
    assert overlay["suitability_status"] == "SUITABLE_WITH_CONFIGURED_LIMITS"
    assert overlay["unprotected_positions"] == []
    assert overlay["blocking_reasons"] == []
    assert overlay["warnings"] == []
    validate_overlay_semantics(overlay, snap, card=card, policy=policy)

    summary = compute_portfolio_summary(snap, BASE_QUERY_MS, policy)
    assert "STRAY_NONQUALIFYING_STOP_ORDER_PRESENT" in summary["warnings"]
