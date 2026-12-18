"""Comprehensive offline tests for promoted execution_kernel (0dab1f0), B12 automation_policy, and 12+ fault matrix."""

from __future__ import annotations

import ast
import sys
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from quant_core.automation_policy import (
    AutomationPolicy,
    AutomationPolicyError,
    DailyLossTier,
    evaluate_automation_policy,
    evaluate_pre_auto_recheck,
    evaluate_utc_daily_loss,
)
from quant_core.execution_kernel import (
    DEV_CUTOFF_MS,
    NS_PER_MS,
    PINNED_PROXY_TERMINAL_FILTERS,
    AccountState,
    DataDomain,
    DomainAccessError,
    ExecutionDisabledError,
    ExecutionEventLedger,
    ExecutionSafetyEngine,
    ExecutionSinkKind,
    IntentKind,
    LiquidityRole,
    LiveExecutionSinkContract,
    LotFilterGrid,
    ObservedAccountSnapshot,
    ObservedFillRecord,
    ObservedOrderSnapshot,
    OrderState,
    OrderType,
    PairedPnLDecomposition,
    RejectCode,
    RiskLockKind,
    SafetyEngineConfig,
    SignalIntent,
    StateMachineViolationError,
    TimeInForce,
    compute_execution_lift,
    emit_paired_intent_bundle,
    evaluate_order_sizing,
    intersect_lot_grids,
    make_client_order_id,
    resolve_effective_filter,
    validate_data_domain,
)
from quant_core.strategy_v2 import DataRequirementsV2, StrategySpecV2
from quant_transport.trade_fixture import FixtureExchange
from quant_transport.trade_routes import (
    KernelOrderState,
    TradeOrderRequestV1,
    TradeOrderState,
    map_kernel_state_to_trade,
    map_trade_state_to_kernel,
)

T0_MS = 1_765_000_000_000
T0_NS = T0_MS * NS_PER_MS


def _make_engine(initial_cash: Decimal = Decimal("10000"), ledger: ExecutionEventLedger | None = None) -> ExecutionSafetyEngine:
    cfg = SafetyEngineConfig(
        run_id="test-kernel-run",
        sink=ExecutionSinkKind.SYNTHETIC_LIVE,
        initial_cash=initial_cash,
        strategy_hash="strat_b2_v1",
        config_hash="cfg_v1",
    )
    eng = ExecutionSafetyEngine(cfg, ledger=ledger)
    snap = ObservedAccountSnapshot(
        checkpoint_ns=T0_NS,
        connection_epoch=1,
        cash=initial_cash,
        total_fees_usdt=Decimal("0"),
        positions={},
        open_orders=(),
    )
    rec = eng.bootstrap_and_reconcile(checkpoint_ns=T0_NS, observed_snapshot=snap)
    assert rec.zero_diff and eng.account_state == AccountState.READY
    return eng


def _entry_signal(
    *,
    signal_id: str = "sig-1",
    symbol: str = "BTCUSDT",
    side: int = 1,
    entry_px: Decimal = Decimal("65000"),
    stop_px: Decimal = Decimal("63000"),
    qty: Decimal = Decimal("0.025"),
    risk_usdt: Decimal = Decimal("50"),
    order_type: OrderType = OrderType.LIMIT_POST_ONLY,
    tif: TimeInForce = TimeInForce.GTX,
) -> SignalIntent:
    return SignalIntent(
        strategy_hash="strat_b2_v1",
        signal_id=signal_id,
        symbol=symbol,
        side=side,
        origin_ms=T0_MS,
        decision_reference_px=entry_px,
        requested_risk_usdt=risk_usdt,
        target_qty=qty,
        stop_px=stop_px,
        exit_policy_id="DYNAMIC_X3",
        sizing_policy_hash="sz_v1",
        intent_kind=IntentKind.ENTRY,
        order_type=order_type,
        tif=tif,
        reduce_only=False,
        data_domain=DataDomain.SYNTHETIC_EXECUTION,
    )


def test_promoted_kernel_exec01_to_exec10_filters_and_execution_lift():
    # EXEC-01: deterministic 30-char client_order_id & paired dual-sink isolation (EXEC-09)
    sig = _entry_signal()
    cid1 = make_client_order_id("s", "1", ExecutionSinkKind.SYNTHETIC_LIVE, IntentKind.ENTRY, 0)
    cid2 = make_client_order_id("s", "1", ExecutionSinkKind.SYNTHETIC_LIVE, IntentKind.ENTRY, 0)
    assert len(cid1) == 30 and cid1 == cid2
    bundle = emit_paired_intent_bundle(sig)
    assert bundle.synthetic_live_plan.pair_id == bundle.shadow_plan.pair_id
    assert bundle.synthetic_live_plan.client_order_id != bundle.shadow_plan.client_order_id

    # EXEC-10: LIVE sink non-instantiable & Holdout domain unconditionally blocked
    with pytest.raises(ExecutionDisabledError):
        LiveExecutionSinkContract()  # type: ignore[abstract]
    with pytest.raises(ExecutionDisabledError):
        SafetyEngineConfig(
            run_id="r",
            sink=ExecutionSinkKind.LIVE,
            initial_cash=Decimal("1000"),
            strategy_hash="s",
            config_hash="c",
        )
    with pytest.raises(DomainAccessError):
        validate_data_domain(DataDomain.SEALED_HOLDOUT)
    with pytest.raises(DomainAccessError):
        validate_data_domain(DataDomain.DEV_REPLAY, available_ms=DEV_CUTOFF_MS)

    # Effective-dated SOLUSDT filter schedule (prevents leaking 2025-12 0.01 tick backward)
    sol_2024 = resolve_effective_filter("SOLUSDT", 1_710_000_000_000)
    sol_2026 = resolve_effective_filter("SOLUSDT", 1_770_000_000_000)
    assert sol_2024 is not None and sol_2024.tick_size == Decimal("0.001")
    assert sol_2026 is not None and sol_2026.tick_size == Decimal("0.01")

    # Exact CRT intersection LOT_SIZE ∩ MARKET_LOT_SIZE
    inter = intersect_lot_grids(
        LotFilterGrid(Decimal("0.001"), Decimal("100"), Decimal("0.002")),
        LotFilterGrid(Decimal("0.003"), Decimal("50"), Decimal("0.003")),
    )
    assert inter.step_size == Decimal("0.006")
    assert inter.min_qty == Decimal("0.003")

    # ROUND_FLOOR sizing & ordered reject codes
    sz_bad_stop = evaluate_order_sizing(
        symbol="BTCUSDT",
        side=1,
        nav=Decimal("10000"),
        reference_px=Decimal("65000"),
        stop_px=Decimal("66000"),
        requested_risk_usdt=Decimal("50"),
        filter_spec=PINNED_PROXY_TERMINAL_FILTERS["BTCUSDT"],
    )
    assert sz_bad_stop.reject_code == RejectCode.INVALID_STOP

    # ExecutionLift = PnL_observed - PnL_shadow (single-counted, adverse selection diagnostic only)
    obs = PairedPnLDecomposition(
        pair_id=bundle.pair_id,
        sink="SYNTHETIC_LIVE",
        gross_price_pnl_usdt=Decimal("12.50"),
        fees_usdt=Decimal("0.40"),
        funding_usdt=Decimal("-0.10"),
        adverse_selection_diagnostic_bps=Decimal("4.2"),
    )
    shd = PairedPnLDecomposition(
        pair_id=bundle.pair_id,
        sink="SHADOW_SIM",
        gross_price_pnl_usdt=Decimal("10.00"),
        fees_usdt=Decimal("1.00"),
        funding_usdt=Decimal("-0.10"),
    )
    lift = compute_execution_lift(obs, shd)
    assert lift.double_count_guard_passed is True
    assert lift.observed_net_pnl_usdt == Decimal("12.00")
    assert lift.shadow_net_pnl_usdt == Decimal("8.90")
    assert lift.execution_lift_usdt == Decimal("3.10")
    assert lift.adverse_selection_diagnostic_bps == Decimal("4.2")


def test_b12_automation_policy_drift_guard_shadow_block_and_daily_loss():
    # Policy validation enforces B11/B12 hard bounds
    with pytest.raises(AutomationPolicyError):
        AutomationPolicy(max_isolated_leverage=Decimal("6"))
    with pytest.raises(AutomationPolicyError):
        AutomationPolicy(allow_auto_venue_margin_mutation=True)
    with pytest.raises(AutomationPolicyError):
        AutomationPolicy(require_isolated_margin=False)

    # Empty strategy_allowlist default fails closed
    default_policy = AutomationPolicy()
    assert default_policy.per_trade_risk_fraction == Decimal("0.005")
    assert default_policy.max_isolated_leverage == Decimal("3")
    res_unlisted = evaluate_automation_policy(
        policy=default_policy,
        strategy_id="B2_TREND_SETUP_V1",
        requested_risk_fraction="0.005",
        current_combined_risk_fraction="0",
        active_position_count=0,
        margin_mode="ISOLATED",
        venue_leverage="3",
    )
    assert not res_unlisted.allowed
    assert "STRATEGY_NOT_ALLOWLISTED" in res_unlisted.rejection_reasons

    # Allowlisted policy + PRE_AUTO_RECHECK drift guard <= 0.25R
    policy = AutomationPolicy(strategy_allowlist=("B2_TREND_SETUP_V1",))
    ok = evaluate_automation_policy(
        policy=policy,
        strategy_id="B2_TREND_SETUP_V1",
        requested_risk_fraction="0.005",
        current_combined_risk_fraction="0.01",
        active_position_count=1,
        margin_mode="ISOLATED",
        venue_leverage="3",
        side=1,
        planned_entry_px="65000",
        stop_px="63000",
        current_px="65400",  # 400 / 2000 = 0.20R <= 0.25R
    )
    assert ok.allowed and ok.drift_check is not None and ok.drift_check.drift_r == Decimal("0.2")

    # Drift > 0.25R rejected
    drift_fail = evaluate_pre_auto_recheck(
        side=1,
        planned_entry_px="65000",
        stop_px="63000",
        current_px="65600",  # 0.30R > 0.25R
    )
    assert not drift_fail.passed and drift_fail.reason == "PRE_AUTO_DRIFT_EXCEEDED"

    # Cross margin & excess leverage rejected (B11: never auto-mutate)
    bad_margin = evaluate_automation_policy(
        policy=policy,
        strategy_id="B2_TREND_SETUP_V1",
        requested_risk_fraction="0.005",
        current_combined_risk_fraction="0",
        active_position_count=0,
        margin_mode="CROSS",
        venue_leverage="5",
    )
    assert not bad_margin.allowed
    assert "ISOLATED_MARGIN_REQUIRED" in bad_margin.rejection_reasons
    assert "LEVERAGE_EXCEEDS_POLICY" in bad_margin.rejection_reasons

    # Hard SHADOW_ONLY block from Layer 3
    shadow_spec = StrategySpecV2(
        strategy_id="B2_TREND_SETUP_V1",
        version="2.0.0",
        parameters={},
        data_requirements=DataRequirementsV2(
            symbols=("BTCUSDT",),
            raw_frames=("4h",),
            warmup_bars={"4h": 2},
            primary_entry_cadence="4h",
            active_position_cadence="5m",
        ),
        governance_ceiling="SHADOW_ONLY",
        code_sha256="a" * 64,
        dependency_digests={"quant-core": "b" * 64},
    )
    blocked = evaluate_automation_policy(
        policy=policy,
        strategy_id="B2_TREND_SETUP_V1",
        requested_risk_fraction="0.005",
        current_combined_risk_fraction="0",
        active_position_count=0,
        margin_mode="ISOLATED",
        venue_leverage="2",
        strategy_subject=shadow_spec,
        observation_mode="ELIGIBLE",
    )
    assert not blocked.allowed and "SHADOW_ONLY_BLOCKED_FROM_LAYER3" in blocked.rejection_reasons

    # UTC Daily-Loss tiers D0 / D1 / D2 net of external cashflows
    d0 = evaluate_utc_daily_loss(
        day_start_nav="10000", current_nav="9900", external_cashflows_today="0", policy=policy
    )
    assert d0.tier == DailyLossTier.D0
    # External withdrawal of -400 does NOT falsely trigger daily loss when trading PnL is 0!
    d0_ext = evaluate_utc_daily_loss(
        day_start_nav="10000", current_nav="9600", external_cashflows_today="-400", policy=policy
    )
    assert d0_ext.tier == DailyLossTier.D0 and d0_ext.net_daily_pnl_usdt == Decimal("0")
    d1 = evaluate_utc_daily_loss(
        day_start_nav="10000", current_nav="9620", external_cashflows_today="0", policy=policy
    )
    assert d1.tier == DailyLossTier.D1 and "ENTER_REDUCE_ONLY" in d1.actions
    d2 = evaluate_utc_daily_loss(
        day_start_nav="10000", current_nav="9450", external_cashflows_today="0", policy=policy
    )
    assert d2.tier == DailyLossTier.D2 and "FLATTEN_REDUCE_ONLY" in d2.actions


def test_fault_matrix_12_faults_and_trade_fixture_alignment(tmp_path):
    """Verify 12+ execution faults across FixtureExchange & ExecutionSafetyEngine."""
    # State mapping fidelity (CANCEL_PENDING / RESERVED / SUBMIT_UNKNOWN)
    assert map_trade_state_to_kernel(TradeOrderState.CONFIRMED) is KernelOrderState.RESERVED
    assert map_trade_state_to_kernel(TradeOrderState.UNKNOWN) is KernelOrderState.SUBMIT_UNKNOWN
    assert (
        map_trade_state_to_kernel(TradeOrderState.ACKNOWLEDGED, cancel_pending=True)
        is KernelOrderState.CANCEL_PENDING
    )
    assert map_kernel_state_to_trade(KernelOrderState.CANCEL_PENDING, has_partial_fills=True) is TradeOrderState.PARTIALLY_FILLED

    fx = FixtureExchange(
        timeout_after_accept={"f1_timeout_after"},
        timeout_before_accept={"f2_timeout_before"},
        cancel_delay_ids={"f3_cancel_delay"},
        reject_post_only_ids={"f4_gtx_fault"},
        rate_limit_ids={"f5_rate_limit"},
        initial_cash=Decimal("10000"),
    )
    fx.set_top_of_book("BTCUSDT", bid="64990", ask="65000", mark="64995", updated_ms=T0_MS)

    # Fault 1: timeout_after_accept -> UNKNOWN then reconciles to ACKNOWLEDGED
    r1 = TradeOrderRequestV1("f1_timeout_after", "BTCUSDT", "BUY", "BOTH", "LIMIT", "0.01", price="64980", time_in_force="GTX")
    ack1 = fx.submit(r1, now_ms=T0_MS)
    assert ack1.status is TradeOrderState.UNKNOWN and ack1.ambiguous
    assert fx.query("BTCUSDT", "f1_timeout_after").status is TradeOrderState.ACKNOWLEDGED

    # Fault 2: timeout_before_accept -> UNKNOWN and order NOT on venue
    r2 = TradeOrderRequestV1("f2_timeout_before", "BTCUSDT", "BUY", "BOTH", "LIMIT", "0.01", price="64980", time_in_force="GTX")
    ack2 = fx.submit(r2, now_ms=T0_MS)
    assert ack2.status is TradeOrderState.UNKNOWN and ack2.error_code == "SIMULATED_TIMEOUT_BEFORE_ACCEPT"
    assert fx.query("BTCUSDT", "f2_timeout_before").error_code == "ORDER_NOT_FOUND"

    # Fault 3: cancel_delay -> CANCEL_PENDING retains active status until finalize_cancel
    r3 = TradeOrderRequestV1("f3_cancel_delay", "BTCUSDT", "BUY", "BOTH", "LIMIT", "0.01", price="64980", time_in_force="GTX")
    assert fx.submit(r3, now_ms=T0_MS).status is TradeOrderState.ACKNOWLEDGED
    c3 = fx.cancel("BTCUSDT", "f3_cancel_delay")
    assert c3.ambiguous and c3.error_code == "CANCEL_PENDING"
    assert fx.kernel_state("f3_cancel_delay") is KernelOrderState.CANCEL_PENDING
    assert fx.finalize_cancel("BTCUSDT", "f3_cancel_delay").status is TradeOrderState.CANCELED

    # Fault 4: GTX post-only crossing & injected reject_post_only_ids
    r4_inj = TradeOrderRequestV1("f4_gtx_fault", "BTCUSDT", "BUY", "BOTH", "LIMIT", "0.01", price="64980", time_in_force="GTX")
    assert fx.submit(r4_inj, now_ms=T0_MS).error_code == "POST_ONLY_WOULD_CROSS"
    r4_cross = TradeOrderRequestV1("f4_cross", "BTCUSDT", "BUY", "BOTH", "LIMIT", "0.01", price="65000", time_in_force="GTX")
    assert fx.submit(r4_cross, now_ms=T0_MS).error_code == "POST_ONLY_WOULD_CROSS"

    # Fault 5: rate limit rejection
    r5 = TradeOrderRequestV1("f5_rate_limit", "BTCUSDT", "BUY", "BOTH", "LIMIT", "0.01", price="64980", time_in_force="GTC")
    assert fx.submit(r5, now_ms=T0_MS).error_code == "RATE_LIMITED"

    # Fault 6: disconnect fault & reconnect epoch bump
    fx.set_disconnected(True)
    assert fx.submit(replace(r5, client_order_id="f6_disc")).error_code == "DISCONNECTED"
    assert fx.set_disconnected(False) == 2

    # Fault 7: REDUCE_ONLY_VIOLATION when flat
    r7 = TradeOrderRequestV1("f7_ro", "BTCUSDT", "SELL", "BOTH", "MARKET", "0.01", reduce_only=True)
    assert fx.submit(r7).error_code == "REDUCE_ONLY_VIOLATION"

    # Fault 8: CLIENT_ORDER_ID_CONFLICT on mutated retry
    assert fx.submit(replace(r1, quantity="0.02")).error_code == "CLIENT_ORDER_ID_CONFLICT"

    # Fault 9 & 10: TTL expiry preserving partial fill + funding settlement + untriggered algo stop + out-of-limit fill
    r9 = TradeOrderRequestV1("f9_ttl", "BTCUSDT", "BUY", "BOTH", "LIMIT", "0.02", price="64980", time_in_force="GTX")
    assert fx.submit(r9, ttl_ms=10_000, now_ms=T0_MS).status is TradeOrderState.ACKNOWLEDGED
    assert fx.fill("BTCUSDT", "f9_ttl", "0.01", "64990").error_code == "FILL_PRICE_OUTSIDE_LIMIT"
    pf = fx.fill("BTCUSDT", "f9_ttl", "0.01", "64980", fill_ms=T0_MS + 1_000)
    assert pf.status is TradeOrderState.PARTIALLY_FILLED
    expired = fx.expire_orders(T0_MS + 10_000)
    assert any(a.client_order_id == "f9_ttl" and a.status is TradeOrderState.EXPIRED and a.executed_qty == Decimal("0.01") for a in expired)
    fund = fx.apply_funding("BTCUSDT", Decimal("0.0001"), Decimal("65000"), settlement_ms=T0_MS + 20_000)
    assert fund.cashflow_usdt == -Decimal("0.01") * Decimal("65000") * Decimal("0.0001")
    # Idempotent funding replay
    assert fx.apply_funding("BTCUSDT", Decimal("0.0001"), Decimal("65000"), settlement_ms=T0_MS + 20_000) == fund

    sl_req = TradeOrderRequestV1("f10_sl", "BTCUSDT", "SELL", "BOTH", "STOP_MARKET", "0.01", stop_price="63000", reduce_only=True, is_algo=True)
    assert fx.submit(sl_req).status is TradeOrderState.ACKNOWLEDGED
    assert fx.fill("BTCUSDT", "f10_sl", "0.01", "62900", is_algo=True).error_code == "ORDER_NOT_TRIGGERED"

    # Fault 11: EXEC-03 duplicate fill_id dedupe + EXEC-04 cancel_pending risk reservation + EXEC-05 SL-before-TP protection
    eng = _make_engine()
    adm = eng.admit_and_reserve_order(
        signal=_entry_signal(signal_id="f11", qty=Decimal("0.02")),
        filter_spec=PINNED_PROXY_TERMINAL_FILTERS["BTCUSDT"],
        now_ns=T0_NS,
        order_px=Decimal("64980"),
    )
    assert adm.admitted and adm.client_order_id is not None
    cid = adm.client_order_id
    eng.mark_submitted(cid, submit_ns=T0_NS + 10)
    eng.on_order_ack(cid, ack_ns=T0_NS + 20, exchange_event_ns=T0_NS + 20)
    eng.request_cancel(cid, cancel_request_ns=T0_NS + 30)
    # EXEC-04: CANCEL_PENDING still holds full risk reservation!
    _, pend_gross, _, _ = eng.pending_entry_reservations()
    assert pend_gross > Decimal("0")
    fill_rec = ObservedFillRecord(
        fill_id="dup_fill_1",
        client_order_id=cid,
        symbol="BTCUSDT",
        side=1,
        fill_ns=T0_NS + 40,
        fill_px=Decimal("64980"),
        fill_qty=Decimal("0.01"),
        aggressor_side=1,
        liquidity_role=LiquidityRole.MAKER,
        fee_amount=Decimal("0.12996"),
        fee_asset="USDT",
        fee_usdt=Decimal("0.12996"),
        arrival_mid=Decimal("64985"),
        reference_px=Decimal("65000"),
    )
    b1 = eng.on_fill(fill_rec, receive_ns=T0_NS + 40, processing_ns=T0_NS + 40)
    b2 = eng.on_fill(fill_rec, receive_ns=T0_NS + 45, processing_ns=T0_NS + 45)
    assert b1.booked and not b1.duplicate and b2.duplicate and not b2.booked
    # EXEC-05 / B09: Uncovered protection qty > 0 after partial fill blocks new entry until SL is placed
    assert b1.uncovered_protection_qty == Decimal("0.01")
    assert eng.verify_ledger_conservation(now_ns=T0_NS + 50).conserved is True

    # Fault 12: Persistence durability EIO fails closed to HALTED in memory (P0-01)
    ledger_path = tmp_path / "eio_ledger" / "events.jsonl"
    eio_ledger = ExecutionEventLedger(jsonl_path=ledger_path)
    eng_eio = _make_engine(ledger=eio_ledger)

    def _boom_fsync(_fd: int) -> None:
        raise OSError(5, "Simulated fsync EIO")

    monkeypatch_fsync = pytest.MonkeyPatch()
    monkeypatch_fsync.setattr("os.fsync", _boom_fsync)
    try:
        with pytest.raises(OSError, match="Simulated fsync EIO"):
            eng_eio.activate_risk_lock(
                RiskLockKind.MANUAL_REDUCE_ONLY.value,
                now_ns=T0_NS + 1_000,
                reason="EIO_TEST",
            )
    finally:
        monkeypatch_fsync.undo()
    assert eng_eio.account_state == AccountState.HALTED
    assert "PERSISTENCE_DURABILITY_FAILURE" in eng_eio.sticky_halt_reasons
    assert eio_ledger.persistence_uncertain is True


def test_promoted_kernel_pure_stdlib_ast_and_zero_network_urls():
    """Verify pure-stdlib boundary on promoted execution_kernel + automation_policy."""
    core_dir = (
        Path(__file__).resolve().parents[2] / "packages" / "quant_core" / "src" / "quant_core"
    )
    kernel_files = (
        core_dir / "execution_kernel" / "__init__.py",
        core_dir / "execution_kernel" / "contracts.py",
        core_dir / "execution_kernel" / "filters.py",
        core_dir / "execution_kernel" / "ledger.py",
        core_dir / "execution_kernel" / "state_machine.py",
        core_dir / "automation_policy.py",
    )
    forbidden = {
        "numpy",
        "pandas",
        "pyarrow",
        "polars",
        "scipy",
        "quant_research",
        "quant_transport",
        "quant_runtime",
        "http",
        "urllib",
        "socket",
        "ssl",
        "requests",
        "httpx",
        "aiohttp",
        "websockets",
    }
    forbidden_urls = ("http://", "https://", "wss://", "ws://", "fapi.binance")
    stdlib = set(sys.stdlib_module_names)

    for path in kernel_files:
        src = path.read_text(encoding="utf-8")
        low = src.lower()
        for frag in forbidden_urls:
            assert frag not in low, f"{path.name} contains forbidden URL fragment {frag!r}"
        tree = ast.parse(src, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top in stdlib and top not in forbidden, f"{path.name} imports {top!r}"
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module is not None:
                top = node.module.split(".")[0]
                assert top in stdlib and top not in forbidden, f"{path.name} imports {top!r}"


def test_promoted_kernel_p0_01_to_p0_04_r3_safety_invariants(tmp_path):
    """Verify Gate J1 P0-01..P0-04 & R3 invariants on promoted quant_core.execution_kernel."""
    day_ns = 86_400_000_000_000
    btc = PINNED_PROXY_TERMINAL_FILTERS["BTCUSDT"]

    # 1a. P0-01: Invalid overfill (> original_qty) fails closed to HALTED with zero cash/position mutation
    eng_ovf = _make_engine()
    adm_ovf = eng_ovf.admit_and_reserve_order(
        signal=_entry_signal(signal_id="p01_ovf", qty=Decimal("0.02")),
        filter_spec=btc,
        now_ns=T0_NS + 1_000,
        order_px=Decimal("64980"),
    )
    assert adm_ovf.admitted and adm_ovf.client_order_id is not None
    eng_ovf.mark_submitted(adm_ovf.client_order_id, submit_ns=T0_NS + 2_000)
    pre_cash = eng_ovf.cash
    pre_pos = dict(eng_ovf.positions)
    with pytest.raises(StateMachineViolationError):
        eng_ovf.on_fill(
            ObservedFillRecord(
                fill_id="bad_overfill",
                client_order_id=adm_ovf.client_order_id,
                symbol="BTCUSDT",
                side=1,
                fill_ns=T0_NS + 2_500,
                fill_px=Decimal("64980"),
                fill_qty=Decimal("0.50"),
                aggressor_side=1,
                liquidity_role=LiquidityRole.MAKER,
                fee_amount=Decimal("1"),
                fee_asset="USDT",
                fee_usdt=Decimal("1"),
                arrival_mid=Decimal("64980"),
                reference_px=Decimal("65000"),
            ),
            receive_ns=T0_NS + 2_500,
            processing_ns=T0_NS + 2_500,
        )
    assert eng_ovf.cash == pre_cash and eng_ovf.positions == pre_pos
    assert eng_ovf.account_state == AccountState.HALTED
    assert "OVERFILL_OR_UNCONFIRMABLE_RESIDUAL" in eng_ovf.sticky_halt_reasons

    # 1b. P0-01: Fill-before-ACK atomic booking + delayed ACK idempotency
    eng = _make_engine()
    adm = eng.admit_and_reserve_order(
        signal=_entry_signal(signal_id="p01_fba", qty=Decimal("0.02")),
        filter_spec=btc,
        now_ns=T0_NS + 1_000,
        order_px=Decimal("64980"),
    )
    assert adm.admitted and adm.client_order_id is not None
    cid = adm.client_order_id
    eng.mark_submitted(cid, submit_ns=T0_NS + 2_000)

    # Valid fill arriving BEFORE order ACK books atomically and delayed ACK does not revert state
    b_fba = eng.on_fill(
        ObservedFillRecord(
            fill_id="fba_fill_1",
            client_order_id=cid,
            symbol="BTCUSDT",
            side=1,
            fill_ns=T0_NS + 3_000,
            fill_px=Decimal("64980"),
            fill_qty=Decimal("0.02"),
            aggressor_side=1,
            liquidity_role=LiquidityRole.MAKER,
            fee_amount=Decimal("0.25992"),
            fee_asset="USDT",
            fee_usdt=Decimal("0.25992"),
            arrival_mid=Decimal("64980"),
            reference_px=Decimal("65000"),
        ),
        receive_ns=T0_NS + 3_000,
        processing_ns=T0_NS + 3_000,
    )
    assert b_fba.booked and b_fba.order_state == OrderState.FILLED
    eng.on_order_ack(cid, ack_ns=T0_NS + 4_000, exchange_event_ns=T0_NS + 2_100)
    assert eng.orders[cid].state == OrderState.FILLED
    assert eng.verify_ledger_conservation(now_ns=T0_NS + 5_000).conserved is True

    # 2. P0-02 / B09: Uncovered protection blocks new entry; wrong-side/wrong-stop SL rejected
    blocked_entry = eng.admit_and_reserve_order(
        signal=_entry_signal(signal_id="p02_blocked", symbol="ETHUSDT", entry_px=Decimal("3200"), stop_px=Decimal("3100")),
        filter_spec=PINNED_PROXY_TERMINAL_FILTERS["ETHUSDT"],
        now_ns=T0_NS + 6_000,
        order_px=Decimal("3200"),
    )
    assert not blocked_entry.admitted and blocked_entry.reject_code == RejectCode.PROTECTION_UNCONFIRMED

    # Attach valid protective stop -> clears uncovered protection
    sl_sig = SignalIntent(
        strategy_hash="strat_b2_v1",
        signal_id="p01_fba:sl",
        symbol="BTCUSDT",
        side=-1,
        origin_ms=T0_MS,
        decision_reference_px=Decimal("64980"),
        requested_risk_usdt=Decimal("0"),
        target_qty=Decimal("0.02"),
        stop_px=Decimal("63000"),
        exit_policy_id="PROTECTIVE_SL",
        sizing_policy_hash="sz_v1",
        intent_kind=IntentKind.PROTECTIVE_STOP,
        order_type=OrderType.STOP_MARKET,
        tif=TimeInForce.GTC,
        reduce_only=True,
        data_domain=DataDomain.SYNTHETIC_EXECUTION,
    )
    sl_adm = eng.admit_and_reserve_order(signal=sl_sig, filter_spec=btc, now_ns=T0_NS + 7_000)
    assert sl_adm.admitted and sl_adm.client_order_id is not None
    eng.mark_submitted(sl_adm.client_order_id, submit_ns=T0_NS + 7_500)
    eng.on_order_ack(sl_adm.client_order_id, ack_ns=T0_NS + 8_000, exchange_event_ns=T0_NS + 8_000)
    assert eng.uncovered_protection_qty("BTCUSDT") == Decimal("0")

    # 3. P0-03: Monotonic UTC midnight rollover (same-day idempotent no-op; stale day rejected)
    same_day = eng.on_utc_midnight_rollover(
        new_day_ns=T0_NS + 10_000, marks={"BTCUSDT": Decimal("65000")}
    )
    assert same_day["idempotent_noop"] is True
    with pytest.raises(StateMachineViolationError):
        eng.on_utc_midnight_rollover(new_day_ns=T0_NS - day_ns, marks={"BTCUSDT": Decimal("65000")})
    assert eng.record_external_cashflow(Decimal("500"), now_ns=T0_NS + 12_000, cashflow_id="cf-1") is True
    assert eng.record_external_cashflow(Decimal("500"), now_ns=T0_NS + 13_000, cashflow_id="cf-1") is False

    # 4. R3 P0-04: Crash after submit BEFORE ACK escalates to SUBMIT_UNKNOWN across JSONL restart
    r3_path = tmp_path / "r3_crash.jsonl"
    r3_cfg = SafetyEngineConfig(
        run_id="r3-crash-test",
        sink=ExecutionSinkKind.SYNTHETIC_LIVE,
        initial_cash=Decimal("10000"),
        strategy_hash="strat_b2_v1",
        config_hash="cfg_v1",
    )
    r3_eng = ExecutionSafetyEngine(r3_cfg, ledger=ExecutionEventLedger(jsonl_path=r3_path))
    r3_eng.bootstrap_and_reconcile(checkpoint_ns=T0_NS)
    r3_adm = r3_eng.admit_and_reserve_order(
        signal=_entry_signal(signal_id="r3_inflight", qty=Decimal("0.01")),
        filter_spec=btc,
        now_ns=T0_NS + 1_000,
        order_px=Decimal("64980"),
    )
    assert r3_adm.admitted and r3_adm.client_order_id is not None
    r3_cid = r3_adm.client_order_id
    r3_eng.mark_submitted(r3_cid, submit_ns=T0_NS + 2_000)
    # Process crashes before ACK arrives -> restore from JSONL
    reloaded = ExecutionSafetyEngine.restore_from_jsonl(r3_cfg, r3_path)
    assert reloaded.orders[r3_cid].state == OrderState.SUBMIT_UNKNOWN
    assert reloaded.has_submit_unknown_orders() is True
    # Recovery without authoritative resolution keeps RECOVERY_REQUIRED and blocks new risk
    unresolved_rec = reloaded.run_restart_recovery(
        ObservedAccountSnapshot(
            checkpoint_ns=T0_NS + 5_000,
            connection_epoch=2,
            cash=Decimal("10000"),
            total_fees_usdt=Decimal("0"),
            positions={},
            open_orders=(),
        )
    )
    assert not unresolved_rec.zero_diff
    assert unresolved_rec.final_account_state == AccountState.RECOVERY_REQUIRED
    assert r3_cid in unresolved_rec.unresolved_unknown_orders
    # Authoritative exchange ACK resolves SUBMIT_UNKNOWN cleanly to READY
    resolved_rec = reloaded.run_restart_recovery(
        ObservedAccountSnapshot(
            checkpoint_ns=T0_NS + 10_000,
            connection_epoch=2,
            cash=Decimal("10000"),
            total_fees_usdt=Decimal("0"),
            positions={},
            open_orders=(
                ObservedOrderSnapshot(
                    client_order_id=r3_cid,
                    symbol="BTCUSDT",
                    side=1,
                    order_state=OrderState.ACKNOWLEDGED,
                    original_qty=reloaded.orders[r3_cid].original_qty,
                    cumulative_filled_qty=Decimal("0"),
                    remaining_qty=reloaded.orders[r3_cid].remaining_qty,
                    order_px=reloaded.orders[r3_cid].order_px,
                    reduce_only=False,
                    intent_kind=IntentKind.ENTRY,
                    exchange_event_ns=T0_NS + 2_500,
                    order_type=OrderType.LIMIT_POST_ONLY,
                    stop_px=reloaded.orders[r3_cid].stop_px,
                ),
            ),
        )
    )
    assert resolved_rec.zero_diff and resolved_rec.final_account_state == AccountState.READY
