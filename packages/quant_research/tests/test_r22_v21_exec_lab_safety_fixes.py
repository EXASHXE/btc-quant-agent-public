"""Regression and interaction tests for PKG-V21-EXEC-LAB-SAFETY-FIX (P0-01..P0-04, P1-01..P1-02)."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest
from quant_research.r22.exec_lab import (
    PINNED_PROXY_TERMINAL_FILTERS,
    AccountState,
    AdmissionStatus,
    DataDomain,
    DualSinkExecutionLab,
    ExecutionEventLedger,
    ExecutionSafetyEngine,
    ExecutionSinkKind,
    IntentKind,
    LiquidityRole,
    ObservedFillRecord,
    OrderState,
    OrderType,
    PairedDemoEpisode,
    RejectCode,
    RiskLockKind,
    SafetyEngineConfig,
    SignalIntent,
    StateMachineViolationError,
    TimeInForce,
    build_synthetic_paired_demo_episodes,
    evaluate_order_sizing,
)
from quant_research.r22.exec_lab.adapters import SyntheticLiveSink
from quant_research.r22.exec_lab.contracts import NS_PER_MS, ZERO
from quant_research.r22.exec_lab.filters import EffectiveFilterSpec, TermBasis

T0_MS = 1_735_689_600_000  # 2025-01-01T00:00:00Z
T0_NS = T0_MS * NS_PER_MS
DAY_NS = 86_400_000_000_000
BTC_FLT = PINNED_PROXY_TERMINAL_FILTERS["BTCUSDT"]
ETH_FLT = PINNED_PROXY_TERMINAL_FILTERS["ETHUSDT"]
SOL_FLT = PINNED_PROXY_TERMINAL_FILTERS["SOLUSDT"]


def _sig(
    signal_id: str,
    *,
    symbol: str = "BTCUSDT",
    side: int = 1,
    ref_px: Decimal = Decimal("95000"),
    stop_px: Decimal = Decimal("92406.5"),
    risk_usdt: Decimal = Decimal("175"),
    target_qty: Decimal | None = None,
    intent_kind: IntentKind = IntentKind.ENTRY,
    reduce_only: bool = False,
    origin_ms: int = T0_MS,
    ttl_ms: int | None = 30_000,
) -> SignalIntent:
    qty = (
        target_qty
        if target_qty is not None
        else (risk_usdt / abs(ref_px - stop_px) if stop_px > ZERO else Decimal("0.01"))
    )
    return SignalIntent(
        strategy_hash="safety_fix_strat_v21",
        signal_id=signal_id,
        symbol=symbol,
        side=side,
        origin_ms=origin_ms,
        feature_asof_ms=origin_ms,
        decision_reference_px=ref_px,
        decision_mid=ref_px,
        decision_mark=ref_px,
        requested_risk_usdt=risk_usdt if intent_kind == IntentKind.ENTRY else ZERO,
        target_qty=qty,
        stop_px=stop_px,
        exit_policy_id="X3_PROT@72H",
        sizing_policy_hash="safety_sizing_v21",
        intent_kind=intent_kind,
        order_type=(
            OrderType.STOP_MARKET
            if intent_kind == IntentKind.PROTECTIVE_STOP
            else OrderType.LIMIT_POST_ONLY
        ),
        tif=TimeInForce.GTC if intent_kind == IntentKind.PROTECTIVE_STOP else TimeInForce.GTX,
        reduce_only=reduce_only,
        data_domain=DataDomain.SYNTHETIC_EXECUTION,
        ttl_ms=ttl_ms,
    )


def _boot(
    *,
    initial_cash: Decimal = Decimal("10000"),
    jsonl_path: Path | None = None,
    run_id: str = "safety_test",
) -> tuple[ExecutionSafetyEngine, SyntheticLiveSink]:
    sink = SyntheticLiveSink(initial_cash=initial_cash)
    ledger = ExecutionEventLedger(jsonl_path=jsonl_path)
    eng = ExecutionSafetyEngine(
        SafetyEngineConfig(
            run_id=run_id,
            sink=ExecutionSinkKind.SYNTHETIC_LIVE,
            initial_cash=initial_cash,
            strategy_hash="safety_fix_strat_v21",
            config_hash="safety_cfg_v21",
        ),
        ledger=ledger,
    )
    rec = eng.bootstrap_and_reconcile(
        checkpoint_ns=T0_NS,
        observed_snapshot=sink.query_account_snapshot(checkpoint_ns=T0_NS),
    )
    assert rec.zero_diff and rec.final_account_state == AccountState.READY
    return eng, sink


# ---------------------------------------------------------------------------
# P0-01: Fill Atomicity, Idempotency & Independent Ledger Conservation
# ---------------------------------------------------------------------------


def test_p0_01_fill_before_ack_is_atomic_idempotent_and_handles_delayed_ack(tmp_path: Path) -> None:
    jsonl_path = tmp_path / "p0_01_before_ack.jsonl"
    eng, sink = _boot(jsonl_path=jsonl_path)
    adm = eng.admit_and_reserve_order(
        signal=_sig("sig_fba"), filter_spec=BTC_FLT, now_ns=T0_NS + 1_000
    )
    assert adm.admitted and adm.client_order_id and adm.order_request
    coid = adm.client_order_id
    eng.mark_submitted(coid, submit_ns=T0_NS + 2_000)
    ack = sink.submit_order(adm.order_request)

    # Fill arrives BEFORE ACK!
    fill = sink.execute_fill(
        client_order_id=coid,
        fill_ns=T0_NS + 3_000,
        fill_px=Decimal("95000"),
        fill_qty=Decimal("0.020"),
        liquidity_role=LiquidityRole.MAKER,
        arrival_mid=Decimal("95000"),
    )
    res1 = eng.on_fill(fill, receive_ns=T0_NS + 3_500)
    assert res1.booked and not res1.duplicate
    assert eng.orders[coid].state == OrderState.PARTIAL
    assert eng.positions["BTCUSDT"] == Decimal("0.020")
    assert len(eng.ledger.fill_events) == 1
    assert any(oe.event_type == "OUT_OF_ORDER_IMPLICIT_ACK" for oe in eng.ledger.order_events)

    cash_after_1 = eng.cash
    pos_after_1 = eng.positions["BTCUSDT"]
    rem_after_1 = eng.orders[coid].remaining_qty

    # Duplicate delivery of exact same fill is strictly idempotent
    res2 = eng.on_fill(fill, receive_ns=T0_NS + 4_000)
    assert not res2.booked and res2.duplicate
    assert eng.cash == cash_after_1
    assert eng.positions["BTCUSDT"] == pos_after_1
    assert eng.orders[coid].remaining_qty == rem_after_1
    assert len(eng.ledger.fill_events) == 1

    # Delayed ACK arriving after fill is cleanly ignored as DUPLICATE_ACK
    ack_ev = eng.on_order_ack(
        coid, ack_ns=T0_NS + 4_500, exchange_event_ns=ack["exchange_event_ns"]
    )
    assert ack_ev.event_type == "DUPLICATE_ACK"
    assert eng.orders[coid].state == OrderState.PARTIAL

    # Independent ledger reconstruction confirms exact cash & position conservation
    cons = eng.verify_ledger_conservation(now_ns=T0_NS + 5_000)
    assert cons.conserved
    assert cons.cash_diff == ZERO
    assert cons.position_diff_qty == ZERO
    assert cons.reconstructed.reconstructed_cash == eng.cash
    assert cons.reconstructed.positions == {"BTCUSDT": Decimal("0.020")}

    # Reload from JSONL matches exact state
    reloaded = ExecutionSafetyEngine.restore_from_jsonl(eng.config, jsonl_path)
    assert reloaded.cash == eng.cash
    assert reloaded.positions == eng.positions
    assert reloaded.orders[coid].state == OrderState.PARTIAL
    assert reloaded.orders[coid].cumulative_filled_qty == Decimal("0.020")


def test_p0_01_late_fill_after_cancel_ack_is_atomic_idempotent_and_reconcilable(
    tmp_path: Path,
) -> None:
    jsonl_path = tmp_path / "p0_01_late_cancel.jsonl"
    eng, sink = _boot(jsonl_path=jsonl_path)
    adm = eng.admit_and_reserve_order(
        signal=_sig("sig_lfc"), filter_spec=BTC_FLT, now_ns=T0_NS + 1_000
    )
    assert adm.admitted and adm.client_order_id and adm.order_request
    coid = adm.client_order_id
    eng.mark_submitted(coid, submit_ns=T0_NS + 2_000)
    ack = sink.submit_order(adm.order_request)
    eng.on_order_ack(coid, ack_ns=T0_NS + 3_000, exchange_event_ns=ack["exchange_event_ns"])

    # Exchange fills 0.020 at T0+4500 then cancels remainder at T0+5000,
    # but wire delivers CANCEL_ACK first and fill arrives late at T0+7000!
    late_fill = sink.execute_fill(
        client_order_id=coid,
        fill_ns=T0_NS + 4_500,
        fill_px=Decimal("95000"),
        fill_qty=Decimal("0.020"),
        liquidity_role=LiquidityRole.MAKER,
        arrival_mid=Decimal("95000"),
    )
    eng.request_cancel(coid, cancel_request_ns=T0_NS + 4_000)
    cack = sink.cancel_order(coid, cancel_ns=T0_NS + 5_000)
    eng.on_cancel_ack(
        coid, cancel_ack_ns=T0_NS + 6_000, exchange_event_ns=cack["exchange_event_ns"]
    )
    assert eng.orders[coid].state == OrderState.CANCELED

    # Late fill arrives AFTER CANCELED confirmation
    res1 = eng.on_fill(late_fill, receive_ns=T0_NS + 7_000)
    assert res1.booked and not res1.duplicate
    assert eng.orders[coid].state == OrderState.CANCELED
    assert eng.orders[coid].cumulative_filled_qty == Decimal("0.020")
    assert eng.positions["BTCUSDT"] == Decimal("0.020")
    assert eng.account_state == AccountState.RECOVERY_REQUIRED
    assert eng.unresolved_reconciliation is True
    assert len(eng.ledger.fill_events) == 1
    assert eng.ledger.fill_events[0].exchange_event_ns == T0_NS + 4_500
    assert eng.ledger.fill_events[0].receive_ns == T0_NS + 7_000
    assert eng.ledger.fill_events[0].processing_ns == T0_NS + 7_000

    # Duplicate delivery of late fill mutates nothing
    cash1 = eng.cash
    res2 = eng.on_fill(late_fill, receive_ns=T0_NS + 8_000)
    assert not res2.booked and res2.duplicate
    assert eng.cash == cash1
    assert eng.positions["BTCUSDT"] == Decimal("0.020")
    assert len(eng.ledger.fill_events) == 1

    # Independent conservation & monotonic local processing hold
    assert eng.verify_ledger_conservation(now_ns=T0_NS + 9_000).conserved
    assert eng.ledger.verify_event_ordering()["local_processing_monotonic"]

    # Restart from JSONL + recovery reconciles cleanly (uncovered protection -> REDUCE_ONLY -> READY)
    eng2 = ExecutionSafetyEngine.restore_from_jsonl(eng.config, jsonl_path)
    rec1 = eng2.run_restart_recovery(sink.query_account_snapshot(checkpoint_ns=T0_NS + 10_000))
    assert rec1.duplicate_fills_skipped == 1
    assert rec1.late_fills_booked == 0
    assert rec1.final_account_state == AccountState.REDUCE_ONLY
    assert rec1.uncovered_protection_qty == Decimal("0.020")


def test_p0_01_invalid_fills_and_io_failure_cause_zero_state_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jsonl_path = tmp_path / "p0_01_rollback.jsonl"
    eng, sink = _boot(jsonl_path=jsonl_path)

    # 1. Unsubmitted RESERVED order (submit_ns is None) -> rejected with ZERO mutation
    adm_unsub = eng.admit_and_reserve_order(
        signal=_sig("sig_unsub"), filter_spec=BTC_FLT, now_ns=T0_NS + 1_000
    )
    assert adm_unsub.admitted and adm_unsub.client_order_id
    coid_unsub = adm_unsub.client_order_id
    cash0 = eng.cash
    bad_unsub_fill = ObservedFillRecord(
        fill_id="fill_unsub",
        client_order_id=coid_unsub,
        symbol="BTCUSDT",
        side=1,
        fill_ns=T0_NS + 2_000,
        fill_px=Decimal("95000"),
        fill_qty=Decimal("0.010"),
        aggressor_side=-1,
        liquidity_role=LiquidityRole.MAKER,
        fee_amount=Decimal("0.19"),
        fee_asset="USDT",
        fee_usdt=Decimal("0.19"),
        arrival_mid=Decimal("95000"),
    )
    with pytest.raises(StateMachineViolationError):
        eng.on_fill(bad_unsub_fill)
    assert eng.cash == cash0
    assert eng.positions.get("BTCUSDT", ZERO) == ZERO
    assert eng.orders[coid_unsub].cumulative_filled_qty == ZERO
    assert len(eng.ledger.fill_events) == 0

    # 2. Identity mismatch (wrong symbol / wrong side) -> rejected with ZERO mutation
    eng.mark_submitted(coid_unsub, submit_ns=T0_NS + 3_000)
    ack = sink.submit_order(adm_unsub.order_request)  # type: ignore[arg-type]
    eng.on_order_ack(coid_unsub, ack_ns=T0_NS + 4_000, exchange_event_ns=ack["exchange_event_ns"])

    for field_override in ({"symbol": "ETHUSDT"}, {"side": -1}):
        bad = replace(
            bad_unsub_fill, fill_id=f"fill_bad_{next(iter(field_override))}", **field_override
        )
        with pytest.raises(StateMachineViolationError):
            eng.on_fill(bad)
        assert eng.cash == cash0
        assert eng.positions.get("BTCUSDT", ZERO) == ZERO
        assert len(eng.ledger.fill_events) == 0

    # 3. REJECTED order cannot fill -> ZERO mutation
    adm_rej = eng.admit_and_reserve_order(
        signal=_sig("sig_rej"), filter_spec=BTC_FLT, now_ns=T0_NS + 5_000
    )
    assert adm_rej.admitted and adm_rej.client_order_id and adm_rej.order_request
    eng.mark_submitted(adm_rej.client_order_id, submit_ns=T0_NS + 6_000)
    rej = sink.submit_order(adm_rej.order_request, reject_reason="GTX_REJECT")
    eng.on_order_reject(
        adm_rej.client_order_id,
        event_ns=T0_NS + 7_000,
        reason="GTX_REJECT",
        exchange_event_ns=rej["exchange_event_ns"],
    )
    with pytest.raises(StateMachineViolationError):
        eng.on_fill(
            replace(bad_unsub_fill, fill_id="fill_on_rej", client_order_id=adm_rej.client_order_id)
        )
    assert eng.cash == cash0
    assert len(eng.ledger.fill_events) == 0

    # 4. Simulated disk persistence failure during commit -> ZERO in-memory mutation
    valid_fill = sink.execute_fill(
        client_order_id=coid_unsub,
        fill_ns=T0_NS + 8_000,
        fill_px=Decimal("95000"),
        fill_qty=Decimal("0.010"),
        liquidity_role=LiquidityRole.MAKER,
        arrival_mid=Decimal("95000"),
    )

    def _fail_persist(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise OSError("Simulated disk full")

    monkeypatch.setattr(eng.ledger, "_persist_batch", _fail_persist)
    with pytest.raises(OSError, match="Simulated disk full"):
        eng.on_fill(valid_fill)
    assert eng.cash == cash0
    assert eng.positions.get("BTCUSDT", ZERO) == ZERO
    assert eng.orders[coid_unsub].cumulative_filled_qty == ZERO
    assert eng.orders[coid_unsub].state == OrderState.ACKNOWLEDGED
    assert len(eng.ledger.fill_events) == 0
    assert eng.verify_ledger_conservation(now_ns=T0_NS + 9_000).conserved


# ---------------------------------------------------------------------------
# P0-02: Field-by-Field Protective Stop Reconciliation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("case_name", "mutator", "expected_state", "expect_prot_diff"),
    [
        ("wrong_symbol", lambda o: replace(o, symbol="ETHUSDT"), AccountState.REDUCE_ONLY, True),
        ("wrong_side", lambda o: replace(o, side=1), AccountState.REDUCE_ONLY, True),
        (
            "wrong_order_type_limit",
            lambda o: replace(o, order_type=OrderType.LIMIT),
            AccountState.REDUCE_ONLY,
            True,
        ),
        (
            "missing_order_type",
            lambda o: replace(o, order_type=None),
            AccountState.REDUCE_ONLY,
            True,
        ),
        (
            "reduce_only_false",
            lambda o: replace(o, reduce_only=False),
            AccountState.REDUCE_ONLY,
            True,
        ),
        (
            "insufficient_remaining_qty",
            lambda o: replace(
                o,
                cumulative_filled_qty=o.original_qty - Decimal("0.020"),
                remaining_qty=Decimal("0.020"),
                order_state=OrderState.PARTIAL,
            ),
            AccountState.REDUCE_ONLY,
            True,
        ),
        (
            "wrong_stop_trigger_px",
            lambda o: replace(o, stop_px=Decimal("80000")),
            AccountState.REDUCE_ONLY,
            True,
        ),
        (
            "missing_stop_trigger_px",
            lambda o: replace(o, stop_px=None),
            AccountState.REDUCE_ONLY,
            True,
        ),
        (
            "mismatched_orig_and_cum_qty_with_same_rem",
            lambda o: replace(
                o,
                original_qty=o.original_qty + Decimal("0.010"),
                cumulative_filled_qty=Decimal("0.010"),
            ),
            AccountState.RECOVERY_REQUIRED,
            False,
        ),
    ],
)
def test_p0_02_protective_stop_field_by_field_reconciliation(
    case_name: str,
    mutator,  # type: ignore[no-untyped-def]
    expected_state: AccountState,
    expect_prot_diff: bool,
) -> None:
    eng, sink = _boot()
    adm = eng.admit_and_reserve_order(
        signal=_sig(f"p02_{case_name}"), filter_spec=BTC_FLT, now_ns=T0_NS + 1_000
    )
    assert adm.admitted and adm.client_order_id and adm.order_request
    eng.mark_submitted(adm.client_order_id, submit_ns=T0_NS + 2_000)
    ack = sink.submit_order(adm.order_request)
    eng.on_order_ack(
        adm.client_order_id, ack_ns=T0_NS + 3_000, exchange_event_ns=ack["exchange_event_ns"]
    )
    f = sink.execute_fill(
        client_order_id=adm.client_order_id,
        fill_ns=T0_NS + 4_000,
        fill_px=Decimal("95000"),
        fill_qty=adm.order_request.qty,
        liquidity_role=LiquidityRole.MAKER,
        arrival_mid=Decimal("95000"),
    )
    eng.on_fill(f)
    p_adm = eng.admit_and_reserve_order(
        signal=_sig(
            f"p02_{case_name}",
            side=-1,
            intent_kind=IntentKind.PROTECTIVE_STOP,
            reduce_only=True,
            target_qty=adm.order_request.qty,
        ),
        filter_spec=BTC_FLT,
        now_ns=T0_NS + 5_000,
    )
    assert p_adm.admitted and p_adm.client_order_id and p_adm.order_request
    eng.mark_submitted(p_adm.client_order_id, submit_ns=T0_NS + 6_000)
    p_ack = sink.submit_order(p_adm.order_request)
    eng.on_order_ack(
        p_adm.client_order_id, ack_ns=T0_NS + 7_000, exchange_event_ns=p_ack["exchange_event_ns"]
    )

    healthy_snap = sink.query_account_snapshot(checkpoint_ns=T0_NS + 10_000)
    bad_prot = mutator(healthy_snap.open_orders[0])
    bad_snap = replace(healthy_snap, open_orders=(bad_prot,))

    rec_bad = eng.run_restart_recovery(bad_snap)
    assert not rec_bad.zero_diff
    assert rec_bad.final_account_state == expected_state
    assert rec_bad.final_account_state != AccountState.READY
    assert rec_bad.reconciliation_event.open_order_diff_count == 1
    if expect_prot_diff:
        assert rec_bad.uncovered_protection_qty > ZERO
        if case_name == "insufficient_remaining_qty":
            assert rec_bad.uncovered_protection_qty == adm.order_request.qty - Decimal("0.020")

    # Healthy snapshot recovers cleanly to READY
    rec_ok = eng.run_restart_recovery(sink.query_account_snapshot(checkpoint_ns=T0_NS + 20_000))
    assert rec_ok.zero_diff
    assert rec_ok.final_account_state == AccountState.READY
    assert rec_ok.uncovered_protection_qty == ZERO


# ---------------------------------------------------------------------------
# P0-03: Persisted Risk Locks Decoupled from Account Reconciliation
# ---------------------------------------------------------------------------


def test_p0_03_daily_loss_lock_persists_across_reconcile_and_restart_and_allows_reduce(
    tmp_path: Path,
) -> None:
    jsonl_path = tmp_path / "p0_03_risk_lock.jsonl"
    eng, sink = _boot(jsonl_path=jsonl_path)

    # Open BTC position with confirmed protective stop
    adm = eng.admit_and_reserve_order(
        signal=_sig("sig_dl_lock", risk_usdt=Decimal("250")),
        filter_spec=BTC_FLT,
        now_ns=T0_NS + 1_000,
    )
    assert adm.admitted and adm.client_order_id and adm.order_request
    eng.mark_submitted(adm.client_order_id, submit_ns=T0_NS + 2_000)
    ack = sink.submit_order(adm.order_request)
    eng.on_order_ack(
        adm.client_order_id, ack_ns=T0_NS + 3_000, exchange_event_ns=ack["exchange_event_ns"]
    )
    f_open = sink.execute_fill(
        client_order_id=adm.client_order_id,
        fill_ns=T0_NS + 4_000,
        fill_px=Decimal("95000"),
        fill_qty=adm.order_request.qty,
        liquidity_role=LiquidityRole.TAKER,
        arrival_mid=Decimal("95000"),
    )
    eng.on_fill(f_open)
    p_adm = eng.admit_and_reserve_order(
        signal=_sig(
            "sig_dl_lock",
            side=-1,
            intent_kind=IntentKind.PROTECTIVE_STOP,
            reduce_only=True,
            target_qty=adm.order_request.qty,
        ),
        filter_spec=BTC_FLT,
        now_ns=T0_NS + 5_000,
    )
    assert p_adm.admitted and p_adm.client_order_id and p_adm.order_request
    eng.mark_submitted(p_adm.client_order_id, submit_ns=T0_NS + 6_000)
    p_ack = sink.submit_order(p_adm.order_request)
    eng.on_order_ack(
        p_adm.client_order_id, ack_ns=T0_NS + 7_000, exchange_event_ns=p_ack["exchange_event_ns"]
    )

    # Trigger >= 3.5% daily loss kill switch
    ks = eng.evaluate_kill_switches(marks={"BTCUSDT": Decimal("91000")}, now_ns=T0_NS + 10_000)
    assert "DAILY_LOSS_LIMIT_3_5PCT" in ks
    assert eng.account_state == AccountState.REDUCE_ONLY
    assert eng.daily_loss_triggered is True
    assert RiskLockKind.DAILY_LOSS_LIMIT.value in eng.active_risk_locks

    # 1. Ordinary zero-diff reconciliation MUST NOT clear the daily loss lock!
    rec_same_day = eng.run_restart_recovery(
        sink.query_account_snapshot(checkpoint_ns=T0_NS + 20_000)
    )
    assert rec_same_day.zero_diff is True
    assert rec_same_day.final_account_state == AccountState.REDUCE_ONLY
    assert eng.daily_loss_triggered is True
    assert eng.connection_known is True
    assert eng.unresolved_reconciliation is False

    # New risk ENTRY is blocked
    blk = eng.admit_and_reserve_order(
        signal=_sig(
            "sig_blocked_after_rec",
            symbol="ETHUSDT",
            ref_px=Decimal("2800"),
            stop_px=Decimal("2720"),
        ),
        filter_spec=ETH_FLT,
        now_ns=T0_NS + 25_000,
    )
    assert not blk.admitted and blk.reject_code == RejectCode.STATE_BLOCKED

    # 2. Process restart from JSONL MUST restore DAILY_LOSS_LIMIT lock!
    eng2 = ExecutionSafetyEngine.restore_from_jsonl(eng.config, jsonl_path)
    assert eng2.daily_loss_triggered is True
    assert RiskLockKind.DAILY_LOSS_LIMIT.value in eng2.active_risk_locks
    rec_post_restart = eng2.run_restart_recovery(
        sink.query_account_snapshot(checkpoint_ns=T0_NS + 30_000)
    )
    assert rec_post_restart.zero_diff is True
    assert rec_post_restart.final_account_state == AccountState.REDUCE_ONLY

    # 3. Legitimate reduce-only exit IS allowed while risk-locked in REDUCE_ONLY!
    ex_adm = eng2.admit_and_reserve_order(
        signal=_sig(
            "sig_dl_flatten",
            side=-1,
            intent_kind=IntentKind.FLATTEN,
            reduce_only=True,
            target_qty=adm.order_request.qty,
            stop_px=ZERO,
        ),
        filter_spec=BTC_FLT,
        now_ns=T0_NS + 35_000,
    )
    assert ex_adm.admitted and ex_adm.client_order_id and ex_adm.order_request
    eng2.mark_submitted(ex_adm.client_order_id, submit_ns=T0_NS + 36_000)
    ex_ack = sink.submit_order(ex_adm.order_request)
    eng2.on_order_ack(
        ex_adm.client_order_id, ack_ns=T0_NS + 37_000, exchange_event_ns=ex_ack["exchange_event_ns"]
    )
    f_exit = sink.execute_fill(
        client_order_id=ex_adm.client_order_id,
        fill_ns=T0_NS + 38_000,
        fill_px=Decimal("91000"),
        fill_qty=adm.order_request.qty,
        liquidity_role=LiquidityRole.TAKER,
        arrival_mid=Decimal("91000"),
    )
    eng2.on_fill(f_exit)
    # Cancel now-redundant stop
    eng2.request_cancel(p_adm.client_order_id, cancel_request_ns=T0_NS + 39_000)
    pc = sink.cancel_order(p_adm.client_order_id, cancel_ns=T0_NS + 40_000)
    eng2.on_cancel_ack(
        p_adm.client_order_id,
        cancel_ack_ns=T0_NS + 41_000,
        exchange_event_ns=pc["exchange_event_ns"],
    )

    # 4. Same-UTC-day rollover does NOT clear daily loss lock; next-UTC-day rollover DOES
    roll_same_day = eng2.on_utc_midnight_rollover(
        new_day_ns=T0_NS + 60_000, marks={"BTCUSDT": Decimal("91000")}
    )
    assert roll_same_day["cleared_daily_loss"] is False
    assert eng2.account_state == AccountState.REDUCE_ONLY
    assert eng2.daily_loss_triggered is True

    roll_next_day = eng2.on_utc_midnight_rollover(
        new_day_ns=T0_NS + DAY_NS, marks={"BTCUSDT": Decimal("91000")}
    )
    assert roll_next_day["cleared_daily_loss"] is True
    assert eng2.account_state == AccountState.READY
    assert eng2.daily_loss_triggered is False


def test_p0_03_sticky_halt_persists_across_jsonl_restart(tmp_path: Path) -> None:
    jsonl_path = tmp_path / "p0_03_sticky_halt.jsonl"
    eng, sink = _boot(jsonl_path=jsonl_path)
    eng.on_unconfirmable_residual(
        symbol="BTCUSDT", residual_qty=Decimal("0.005"), event_ns=T0_NS + 1_000
    )
    assert eng.account_state == AccountState.HALTED

    eng2 = ExecutionSafetyEngine.restore_from_jsonl(eng.config, jsonl_path)
    assert eng2.account_state == AccountState.HALTED
    assert "UNCONFIRMABLE_RESIDUAL" in eng2.sticky_halt_reasons
    rec = eng2.run_restart_recovery(sink.query_account_snapshot(checkpoint_ns=T0_NS + 5_000))
    assert not rec.zero_diff
    assert rec.final_account_state == AccountState.HALTED


# ---------------------------------------------------------------------------
# P0-04: Submit-Phase Re-Validation
# ---------------------------------------------------------------------------


def test_p0_04_submit_revalidates_connectivity_epoch_risk_locks_protection_and_ttl() -> None:
    # 1. Disconnect after reservation blocks submit even AFTER reconnect + recovery (stale epoch)
    eng, sink = _boot()
    adm = eng.admit_and_reserve_order(
        signal=_sig("p04_disc"), filter_spec=BTC_FLT, now_ns=T0_NS + 1_000
    )
    assert adm.admitted and adm.client_order_id
    eng.on_disconnect(event_ns=T0_NS + 2_000)
    with pytest.raises(StateMachineViolationError):
        eng.mark_submitted(adm.client_order_id, submit_ns=T0_NS + 3_000)
    sink.connection_epoch += 1
    rec = eng.run_restart_recovery(sink.query_account_snapshot(checkpoint_ns=T0_NS + 4_000))
    assert rec.zero_diff and rec.final_account_state == AccountState.READY
    # Pre-disconnect reservation remains invalidated / stale epoch!
    with pytest.raises(StateMachineViolationError):
        eng.mark_submitted(adm.client_order_id, submit_ns=T0_NS + 5_000)

    # 2. Uncovered protection arising after reservation blocks submit
    eng2, sink2 = _boot()
    a1 = eng2.admit_and_reserve_order(
        signal=_sig("p04_fill1"), filter_spec=BTC_FLT, now_ns=T0_NS + 1_000
    )
    a2 = eng2.admit_and_reserve_order(
        signal=_sig("p04_wait2", symbol="ETHUSDT", ref_px=Decimal("2800"), stop_px=Decimal("2720")),
        filter_spec=ETH_FLT,
        now_ns=T0_NS + 1_500,
    )
    assert a1.admitted and a1.client_order_id and a1.order_request
    assert a2.admitted and a2.client_order_id
    eng2.mark_submitted(a1.client_order_id, submit_ns=T0_NS + 2_000)
    ack1 = sink2.submit_order(a1.order_request)
    eng2.on_order_ack(
        a1.client_order_id, ack_ns=T0_NS + 3_000, exchange_event_ns=ack1["exchange_event_ns"]
    )
    f1 = sink2.execute_fill(
        client_order_id=a1.client_order_id,
        fill_ns=T0_NS + 4_000,
        fill_px=Decimal("95000"),
        fill_qty=a1.order_request.qty,
        liquidity_role=LiquidityRole.MAKER,
        arrival_mid=Decimal("95000"),
    )
    eng2.on_fill(f1)
    # BTC position now has uncovered protection -> reserved ETH order MUST NOT submit!
    with pytest.raises(StateMachineViolationError, match="Uncovered protection"):
        eng2.mark_submitted(a2.client_order_id, submit_ns=T0_NS + 5_000)

    # 3. Reservation TTL expiration blocks submit
    eng3, _ = _boot()
    a3 = eng3.admit_and_reserve_order(
        signal=_sig("p04_ttl", ttl_ms=1_000), filter_spec=BTC_FLT, now_ns=T0_NS + 1_000
    )
    assert a3.admitted and a3.client_order_id
    with pytest.raises(StateMachineViolationError, match="TTL expired"):
        eng3.mark_submitted(a3.client_order_id, submit_ns=T0_NS + 1_000 + 2_000 * NS_PER_MS)

    # 4. Daily loss lock activated after reservation blocks submit
    eng4, _ = _boot()
    a4 = eng4.admit_and_reserve_order(
        signal=_sig("p04_dl"), filter_spec=BTC_FLT, now_ns=T0_NS + 1_000
    )
    assert a4.admitted and a4.client_order_id
    eng4.activate_risk_lock(
        RiskLockKind.DAILY_LOSS_LIMIT.value, now_ns=T0_NS + 2_000, reason="TEST"
    )
    with pytest.raises(StateMachineViolationError, match="Active risk locks"):
        eng4.mark_submitted(a4.client_order_id, submit_ns=T0_NS + 3_000)


# ---------------------------------------------------------------------------
# P1-01: Risk Grant & Execution Quantity Bounds
# ---------------------------------------------------------------------------


def test_p1_01_risk_grant_rejects_overgrant_and_respects_all_upper_bounds() -> None:
    # 1. granted_risk > requested_risk rejected fail-closed
    ev_bad = evaluate_order_sizing(
        symbol="BTCUSDT",
        side=1,
        nav=Decimal("10000"),
        reference_px=Decimal("95000"),
        stop_px=Decimal("92406.5"),
        requested_risk_usdt=Decimal("50"),
        granted_risk_usdt=Decimal("50.01"),
        filter_spec=BTC_FLT,
    )
    assert ev_bad.admission_status == AdmissionStatus.REJECTED
    assert ev_bad.reject_code == RejectCode.RISK_BREACH

    # 2. Non-positive requested_risk rejected even if granted_risk > 0
    ev_zero_req = evaluate_order_sizing(
        symbol="BTCUSDT",
        side=1,
        nav=Decimal("10000"),
        reference_px=Decimal("95000"),
        stop_px=Decimal("92406.5"),
        requested_risk_usdt=ZERO,
        granted_risk_usdt=Decimal("50"),
        filter_spec=BTC_FLT,
    )
    assert ev_zero_req.admission_status == AdmissionStatus.REJECTED
    assert ev_zero_req.reject_code == RejectCode.RISK_BREACH

    # 3. Original intent target_qty caps execution below granted risk
    eng, _ = _boot()
    adm_cap = eng.admit_and_reserve_order(
        signal=_sig("p11_cap", risk_usdt=Decimal("175"), target_qty=Decimal("0.0123")),
        filter_spec=BTC_FLT,
        now_ns=T0_NS + 1_000,
        granted_risk_usdt=Decimal("150"),
    )
    assert adm_cap.admitted and adm_cap.order_request and adm_cap.sizing
    assert adm_cap.order_request.qty == Decimal("0.012")  # floored, <= target_qty 0.0123
    assert adm_cap.sizing.actual_risk_usdt <= Decimal("150") <= Decimal("175")

    # 4. admit_and_reserve_order rejects granted_risk_usdt > signal.requested_risk_usdt
    adm_over = eng.admit_and_reserve_order(
        signal=_sig("p11_over", risk_usdt=Decimal("100")),
        filter_spec=BTC_FLT,
        now_ns=T0_NS + 2_000,
        granted_risk_usdt=Decimal("150"),
    )
    assert not adm_over.admitted
    assert adm_over.reject_code == RejectCode.RISK_BREACH

    # 5. Worse limit order_px widens unit risk so rounded_qty never breaches budget
    ev_px = evaluate_order_sizing(
        symbol="BTCUSDT",
        side=1,
        nav=Decimal("10000"),
        reference_px=Decimal("95000"),
        stop_px=Decimal("92500"),  # ref U = 2500 -> 100/2500 = 0.040
        requested_risk_usdt=Decimal("100"),
        granted_risk_usdt=Decimal("100"),
        order_px=Decimal("96500"),  # worst-case U = 4000 -> 100/4000 = 0.025
        filter_spec=BTC_FLT,
    )
    assert ev_px.admission_status == AdmissionStatus.ADMITTED
    assert ev_px.rounded_qty == Decimal("0.025")
    assert ev_px.rounded_qty * (Decimal("96500") - Decimal("92500")) <= Decimal("100")

    # 6. Offset lot grid rounding never exceeds budget
    offset_flt = EffectiveFilterSpec(
        symbol="BTCUSDT",
        effective_from_ms=T0_MS,
        effective_to_ms=None,
        tick_size=Decimal("0.10"),
        lot_step=Decimal("0.012"),
        min_qty=Decimal("0.007"),
        max_qty=Decimal("0.499"),
        min_notional=Decimal("50"),
        maker_fee_bps=Decimal("2.0"),
        taker_fee_bps=Decimal("5.0"),
        funding_interval_hours=8,
        term_basis=TermBasis.PROXY_ASSUMPTION,
        filter_version="offset_test",
        source_note="test",
    )
    ev_off = evaluate_order_sizing(
        symbol="BTCUSDT",
        side=1,
        nav=Decimal("10000"),
        reference_px=Decimal("95000"),
        stop_px=Decimal("92500"),  # U=2500, B=50 -> raw=0.020 -> grid points 0.007, 0.019, 0.031
        requested_risk_usdt=Decimal("50"),
        granted_risk_usdt=Decimal("50"),
        filter_spec=offset_flt,
    )
    assert ev_off.admission_status == AdmissionStatus.ADMITTED
    assert ev_off.rounded_qty == Decimal("0.019")
    assert ev_off.actual_risk_usdt == Decimal("47.5") <= Decimal("50")


# ---------------------------------------------------------------------------
# P1-02: Unified Chronological Event Stream & 3-Timestamp Separation
# ---------------------------------------------------------------------------


def test_p1_02_unified_chronological_stream_cross_and_same_symbol_overlaps() -> None:
    # 1. Cross-symbol overlapping episodes with mid-run checkpoint while positions are open
    eps = build_synthetic_paired_demo_episodes(n_episodes=6)
    lab = DualSinkExecutionLab(run_id="p12_cross_overlap")
    boot_ns = (eps[0].signal.origin_ms - 60_000) * NS_PER_MS
    lab.bootstrap(checkpoint_ns=boot_ns)
    # Schedule mid-run checkpoint right when episode 0 and episode 1 are BOTH open!
    overlap_cp_ns = (eps[1].signal.origin_ms + 3_600_000) * NS_PER_MS
    final_cp_ns = max(ep.resolution_ms for ep in eps) * NS_PER_MS + 60_000_000
    lab.execute_paired_episodes(
        eps,
        checkpoints=((overlap_cp_ns, "mid_overlap_open"), (final_cp_ns, "final")),
    )
    report = lab.summarize_report()
    assert report["overlapping_episode_pairs_processed"] >= 5
    assert report["event_ordering_audit"]["all_local_processing_monotonic"] is True
    assert report["execution_lift_accounting"]["exact_lift_reconciles"] is True
    assert report["execution_lift_accounting"]["independent_ledger_conservation_passed"] is True
    assert all(
        cp["live_zero_diff"] and cp["shadow_zero_diff"]
        for cp in report["reconciliation_checkpoints"]
    )

    # 2. Same-symbol overlapping episodes (two concurrent BTC longs + shared 8h funding!)
    t_base = T0_MS
    ep_a = PairedDemoEpisode(
        signal=_sig(
            "same_sym_a", symbol="BTCUSDT", side=1, origin_ms=t_base, risk_usdt=Decimal("150")
        ),
        exit_reason="TIME",
        resolution_ms=t_base + 43_200_000,  # +12h
        shadow_entry_px=Decimal("95047.5"),
        shadow_exit_px=Decimal("97000"),
        live_entry_mode="MAKER_FULL",
        live_maker_fraction=Decimal("0.45"),
        live_maker_price_improve_bps=Decimal("1.5"),
        live_fallback_slippage_bps=Decimal("4.0"),
        live_exit_mode="MAKER_FULL",
        live_exit_slippage_bps=Decimal("-1.0"),
        protective_gap_bps=ZERO,
        funding_rate=Decimal("0.0001"),
        funding_settlement_ms=t_base + 28_800_000,  # +8h (both open!)
        markout_source="TICK_QUOTE",
        markout_drifts_bps={
            60_000: Decimal("-1"),
            300_000: Decimal("-1"),
            900_000: Decimal("2"),
            3_600_000: Decimal("5"),
        },
    )
    ep_b = PairedDemoEpisode(
        signal=_sig(
            "same_sym_b",
            symbol="BTCUSDT",
            side=1,
            origin_ms=t_base + 14_400_000,
            risk_usdt=Decimal("150"),
        ),
        exit_reason="PROTECTIVE",
        resolution_ms=t_base + 57_600_000,  # +16h
        shadow_entry_px=Decimal("95047.5"),
        shadow_exit_px=Decimal("92406.5"),
        live_entry_mode="MAKER_PARTIAL_FALLBACK",
        live_maker_fraction=Decimal("0.45"),
        live_maker_price_improve_bps=Decimal("1.5"),
        live_fallback_slippage_bps=Decimal("4.0"),
        live_exit_mode="PROTECTIVE_STOP",
        live_exit_slippage_bps=Decimal("3.0"),
        protective_gap_bps=Decimal("8.5"),
        funding_rate=Decimal("0.0001"),
        funding_settlement_ms=t_base + 28_800_000,  # same +8h settlement!
        markout_source="BAR_5M",
        markout_drifts_bps={
            60_000: Decimal("1"),
            300_000: Decimal("1"),
            900_000: Decimal("-2"),
            3_600_000: Decimal("-5"),
        },
    )
    lab2 = DualSinkExecutionLab(run_id="p12_same_sym_overlap")
    lab2.bootstrap(checkpoint_ns=(t_base - 60_000) * NS_PER_MS)
    lab2.execute_paired_episodes(
        [ep_a, ep_b],
        checkpoints=(
            ((t_base + 21_600_000) * NS_PER_MS, "both_btc_open"),
            ((t_base + 50_400_000) * NS_PER_MS, "after_first_btc_exit"),
            ((t_base + 60_000_000) * NS_PER_MS, "final_flat"),
        ),
    )
    rep2 = lab2.summarize_report()
    assert rep2["paired_episodes_count"] == 2
    assert rep2["overlapping_episode_pairs_processed"] == 1
    assert rep2["event_ordering_audit"]["all_local_processing_monotonic"] is True
    assert rep2["execution_lift_accounting"]["exact_lift_reconciles"] is True
    assert rep2["execution_lift_accounting"]["independent_ledger_conservation_passed"] is True
    assert rep2["lineage_audit"]["all_lineage_100pct_reconstructed"] is True
    assert all(
        cp["live_zero_diff"] and cp["shadow_zero_diff"] for cp in rep2["reconciliation_checkpoints"]
    )


def test_p1_02_three_timestamp_separation_and_explicit_non_monotonic_rejection() -> None:
    eng, sink = _boot()
    adm = eng.admit_and_reserve_order(
        signal=_sig("p12_ts"), filter_spec=BTC_FLT, now_ns=T0_NS + 10_000
    )
    assert adm.admitted and adm.client_order_id and adm.order_request
    coid = adm.client_order_id
    eng.mark_submitted(coid, submit_ns=T0_NS + 20_000)
    ack = sink.submit_order(adm.order_request, ack_delay_ns=5_000)
    eng.on_order_ack(coid, ack_ns=T0_NS + 30_000, exchange_event_ns=ack["exchange_event_ns"])

    # Fill 2 (exchange_event_ns=T0+50_000) arrives first at receive_ns=T0+55_000
    f2 = sink.execute_fill(
        client_order_id=coid,
        fill_ns=T0_NS + 50_000,
        fill_px=Decimal("95000"),
        fill_qty=Decimal("0.010"),
        liquidity_role=LiquidityRole.MAKER,
        arrival_mid=Decimal("95000"),
        fill_id="fill_later_exch",
    )
    # Fill 1 (earlier exchange_event_ns=T0+40_000!) arrives out of order at receive_ns=T0+60_000
    f1 = sink.execute_fill(
        client_order_id=coid,
        fill_ns=T0_NS + 40_000,
        fill_px=Decimal("95000"),
        fill_qty=Decimal("0.010"),
        liquidity_role=LiquidityRole.MAKER,
        arrival_mid=Decimal("95000"),
        fill_id="fill_earlier_exch",
    )
    eng.on_fill(f2, receive_ns=T0_NS + 55_000, processing_ns=T0_NS + 56_000)
    eng.on_fill(f1, receive_ns=T0_NS + 60_000, processing_ns=T0_NS + 61_000)

    fe0, fe1 = eng.ledger.fill_events
    assert fe0.exchange_event_ns == T0_NS + 50_000
    assert fe0.receive_ns == T0_NS + 55_000
    assert fe0.processing_ns == T0_NS + 56_000
    assert fe1.exchange_event_ns == T0_NS + 40_000  # earlier exchange time preserved!
    assert fe1.receive_ns == T0_NS + 60_000
    assert fe1.processing_ns == T0_NS + 61_000  # monotonic local processing time!

    ord_audit = eng.ledger.verify_event_ordering()
    assert ord_audit["local_processing_monotonic"] is True
    assert ord_audit["out_of_order_exchange_fills_observed"] == 1

    # Explicit backwards processing_ns fails closed with ZERO mutation
    f3 = sink.execute_fill(
        client_order_id=coid,
        fill_ns=T0_NS + 62_000,
        fill_px=Decimal("95000"),
        fill_qty=Decimal("0.010"),
        liquidity_role=LiquidityRole.MAKER,
        arrival_mid=Decimal("95000"),
        fill_id="fill_bad_proc",
    )
    cash_before = eng.cash
    with pytest.raises(StateMachineViolationError, match="Non-monotonic"):
        eng.on_fill(f3, receive_ns=T0_NS + 63_000, processing_ns=T0_NS + 50_000)
    assert eng.cash == cash_before
    assert len(eng.ledger.fill_events) == 2


# ---------------------------------------------------------------------------
# Cross-Defect Interaction Test (All 6 Fixes Together)
# ---------------------------------------------------------------------------


def test_cross_defect_interaction_end_to_end(tmp_path: Path) -> None:
    jsonl_path = tmp_path / "interaction.jsonl"
    eng, sink = _boot(jsonl_path=jsonl_path)

    # 1. P1-01: Over-grant rejected before touching state
    over = eng.admit_and_reserve_order(
        signal=_sig("int_over", risk_usdt=Decimal("100")),
        filter_spec=BTC_FLT,
        now_ns=T0_NS + 1_000,
        granted_risk_usdt=Decimal("250"),
    )
    assert not over.admitted and over.reject_code == RejectCode.RISK_BREACH

    # 2. Admit BTC entry (tight target_qty) & reserve ETH entry simultaneously
    adm_btc = eng.admit_and_reserve_order(
        signal=_sig("int_btc", risk_usdt=Decimal("250"), target_qty=Decimal("0.090")),
        filter_spec=BTC_FLT,
        now_ns=T0_NS + 2_000,
    )
    adm_eth = eng.admit_and_reserve_order(
        signal=_sig("int_eth", symbol="ETHUSDT", ref_px=Decimal("2800"), stop_px=Decimal("2720")),
        filter_spec=ETH_FLT,
        now_ns=T0_NS + 2_500,
    )
    assert adm_btc.admitted and adm_btc.client_order_id and adm_btc.order_request
    assert adm_eth.admitted and adm_eth.client_order_id
    assert adm_btc.order_request.qty == Decimal("0.090")

    # 3. P0-01 + P1-02: BTC fills BEFORE ACK; duplicate delivery ignored
    eng.mark_submitted(adm_btc.client_order_id, submit_ns=T0_NS + 3_000)
    sink.submit_order(adm_btc.order_request)
    f_btc = sink.execute_fill(
        client_order_id=adm_btc.client_order_id,
        fill_ns=T0_NS + 3_500,
        fill_px=Decimal("95000"),
        fill_qty=Decimal("0.090"),
        liquidity_role=LiquidityRole.TAKER,
        arrival_mid=Decimal("95000"),
    )
    r1 = eng.on_fill(f_btc, receive_ns=T0_NS + 4_000)
    r2 = eng.on_fill(f_btc, receive_ns=T0_NS + 4_500)
    assert r1.booked and r2.duplicate

    # 4. P0-04: Reserved ETH order CANNOT submit while BTC protection is uncovered!
    with pytest.raises(StateMachineViolationError):
        eng.mark_submitted(adm_eth.client_order_id, submit_ns=T0_NS + 5_000)

    # Confirm BTC protective stop
    p_adm = eng.admit_and_reserve_order(
        signal=_sig(
            "int_btc",
            side=-1,
            intent_kind=IntentKind.PROTECTIVE_STOP,
            reduce_only=True,
            target_qty=Decimal("0.090"),
        ),
        filter_spec=BTC_FLT,
        now_ns=T0_NS + 6_000,
    )
    assert p_adm.admitted and p_adm.client_order_id and p_adm.order_request
    eng.mark_submitted(p_adm.client_order_id, submit_ns=T0_NS + 6_500)
    p_ack = sink.submit_order(p_adm.order_request)
    eng.on_order_ack(
        p_adm.client_order_id, ack_ns=T0_NS + 7_000, exchange_event_ns=p_ack["exchange_event_ns"]
    )

    # 5. P0-03: Daily loss >= 3.5% triggers persistent risk lock + invalidates reserved ETH order
    ks = eng.evaluate_kill_switches(marks={"BTCUSDT": Decimal("91000")}, now_ns=T0_NS + 10_000)
    assert "DAILY_LOSS_LIMIT_3_5PCT" in ks
    assert eng.account_state == AccountState.REDUCE_ONLY
    with pytest.raises(StateMachineViolationError):
        eng.mark_submitted(adm_eth.client_order_id, submit_ns=T0_NS + 11_000)

    # 6. P0-02: Corrupted stop snapshot on reconcile detected & refused
    snap = sink.query_account_snapshot(checkpoint_ns=T0_NS + 15_000)
    bad_snap = replace(snap, open_orders=(replace(snap.open_orders[0], stop_px=Decimal("50000")),))
    rec_bad = eng.run_restart_recovery(bad_snap)
    assert not rec_bad.zero_diff
    assert rec_bad.final_account_state == AccountState.REDUCE_ONLY

    # 7. Process restart + clean snapshot -> zero-diff recovery STILL preserves REDUCE_ONLY lock!
    eng2 = ExecutionSafetyEngine.restore_from_jsonl(eng.config, jsonl_path)
    rec_clean = eng2.run_restart_recovery(sink.query_account_snapshot(checkpoint_ns=T0_NS + 20_000))
    assert rec_clean.zero_diff is True
    assert rec_clean.final_account_state == AccountState.REDUCE_ONLY
    assert eng2.daily_loss_triggered is True
    assert eng2.verify_ledger_conservation(now_ns=T0_NS + 21_000).conserved
    assert eng2.ledger.verify_event_ordering()["local_processing_monotonic"] is True
