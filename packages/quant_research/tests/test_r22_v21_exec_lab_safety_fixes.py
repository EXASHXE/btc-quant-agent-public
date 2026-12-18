"""Regression and interaction tests for PKG-V21-EXEC-LAB-SAFETY-FIX (R1, R2 & R3 Astra A1-QA)."""

from __future__ import annotations

import ast
import errno
import json
import sys
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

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
    FillEvent,
    IntentKind,
    LiquidityRole,
    ObservedFillRecord,
    OrderEvent,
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


# ---------------------------------------------------------------------------
# R2 Regression Tests Closing All 5 Residual Astra A1-QA Blocks
# ---------------------------------------------------------------------------


def test_r2_p0_01_torn_crash_truncation_every_boundary_and_repeated_recovery(
    tmp_path: Path,
) -> None:
    """Close Astra P0-EXEC-01 (`torn_full`, `late.torn_after`, short final lines, canceled tails)."""
    # 1. `torn_full`: abrupt crash leaving order FILLED line without fill_events line
    full_path = tmp_path / "torn_full.jsonl"
    eng, sink = _boot(jsonl_path=full_path)
    adm = eng.admit_and_reserve_order(
        signal=_sig("r2_torn_full", risk_usdt=Decimal("250")),
        filter_spec=BTC_FLT,
        now_ns=T0_NS + 1_000,
    )
    assert adm.admitted and adm.client_order_id and adm.order_request
    coid = adm.client_order_id
    eng.mark_submitted(coid, submit_ns=T0_NS + 2_000)
    ack = sink.submit_order(adm.order_request)
    eng.on_order_ack(coid, ack_ns=T0_NS + 2_500, exchange_event_ns=ack["exchange_event_ns"])
    f_full = sink.execute_fill(
        client_order_id=coid,
        fill_ns=T0_NS + 3_500,
        fill_px=Decimal("95000"),
        fill_qty=adm.order_request.qty,
        liquidity_role=LiquidityRole.MAKER,
        arrival_mid=Decimal("95000"),
    )
    eng.on_fill(f_full)
    orig_cash = eng.cash
    orig_pos = eng.positions["BTCUSDT"]
    orig_fees = eng.total_fees_usdt
    orig_cum = eng.orders[coid].cumulative_filled_qty

    raw_lines = full_path.read_bytes().splitlines(keepends=True)
    assert b"fill_events" in raw_lines[-1] and b"order_events" in raw_lines[-2]

    # Cut at EVERY single line boundary (0 .. len(raw_lines)-1) AND short/partial final lines!
    for cut_idx in range(1, len(raw_lines)):
        cut_path = tmp_path / f"cut_line_{cut_idx}.jsonl"
        cut_path.write_bytes(b"".join(raw_lines[:cut_idx]))
        reloaded = ExecutionSafetyEngine.restore_from_jsonl(eng.config, cut_path)
        assert reloaded.verify_ledger_conservation(
            now_ns=T0_NS + 6_000, halt_on_violation=False
        ).conserved
        if coid in reloaded.orders:
            rec1 = reloaded.run_restart_recovery(
                sink.query_account_snapshot(checkpoint_ns=T0_NS + 8_000)
            )
            assert rec1.final_account_state == AccountState.REDUCE_ONLY  # uncovered 0.096 BTC
            assert reloaded.cash == orig_cash
            assert reloaded.positions["BTCUSDT"] == orig_pos
            assert reloaded.total_fees_usdt == orig_fees
            assert reloaded.orders[coid].cumulative_filled_qty == orig_cum
            assert reloaded.orders[coid].state == OrderState.FILLED
            assert len(reloaded.ledger.fill_events) == 1
            assert reloaded.verify_ledger_conservation(now_ns=T0_NS + 9_000).conserved

            # Repeated restart + recovery MUST remain 100% conserved & idempotent!
            reloaded2 = ExecutionSafetyEngine.restore_from_jsonl(eng.config, cut_path)
            rec2 = reloaded2.run_restart_recovery(
                sink.query_account_snapshot(checkpoint_ns=T0_NS + 10_000)
            )
            assert rec2.late_fills_booked == 0
            assert rec2.duplicate_fills_skipped == 1
            assert reloaded2.cash == orig_cash
            assert reloaded2.positions["BTCUSDT"] == orig_pos
            assert reloaded2.total_fees_usdt == orig_fees
            assert reloaded2.orders[coid].cumulative_filled_qty == orig_cum
            assert len(reloaded2.ledger.fill_events) == 1

    # Short/partial final line (truncated mid-JSON, missing trailing newline)
    short_path = tmp_path / "short_final_line.jsonl"
    full_bytes = full_path.read_bytes()
    short_path.write_bytes(full_bytes[:-17])
    r_short = ExecutionSafetyEngine.restore_from_jsonl(eng.config, short_path)
    assert r_short.ledger.discarded_torn_records >= 1
    assert r_short.orders[coid].cumulative_filled_qty == ZERO
    rec_short = r_short.run_restart_recovery(
        sink.query_account_snapshot(checkpoint_ns=T0_NS + 12_000)
    )
    assert rec_short.late_fills_booked == 1
    assert r_short.cash == orig_cash
    assert r_short.positions["BTCUSDT"] == orig_pos
    assert r_short.total_fees_usdt == orig_fees
    assert r_short.orders[coid].cumulative_filled_qty == orig_cum
    assert r_short.verify_ledger_conservation(now_ns=T0_NS + 13_000).conserved

    # 2. `late.torn_after`: canceled order with torn late-fill tail MUST NOT double-count cumulative qty
    late_path = tmp_path / "torn_late_cancel.jsonl"
    eng_l, sink_l = _boot(jsonl_path=late_path)
    adm_l = eng_l.admit_and_reserve_order(
        signal=_sig("r2_torn_late", risk_usdt=Decimal("250")),
        filter_spec=BTC_FLT,
        now_ns=T0_NS + 1_000,
    )
    assert adm_l.admitted and adm_l.client_order_id and adm_l.order_request
    coid_l = adm_l.client_order_id
    eng_l.mark_submitted(coid_l, submit_ns=T0_NS + 2_000)
    ack_l = sink_l.submit_order(adm_l.order_request)
    eng_l.on_order_ack(coid_l, ack_ns=T0_NS + 2_500, exchange_event_ns=ack_l["exchange_event_ns"])
    f_late = sink_l.execute_fill(
        client_order_id=coid_l,
        fill_ns=T0_NS + 3_500,
        fill_px=Decimal("95000"),
        fill_qty=Decimal("0.010"),
        liquidity_role=LiquidityRole.MAKER,
        arrival_mid=Decimal("95000"),
    )
    eng_l.request_cancel(coid_l, cancel_request_ns=T0_NS + 3_000)
    c_l = sink_l.cancel_order(coid_l, cancel_ns=T0_NS + 4_000)
    eng_l.on_cancel_ack(
        coid_l, cancel_ack_ns=T0_NS + 4_500, exchange_event_ns=c_l["exchange_event_ns"]
    )
    eng_l.on_fill(f_late, receive_ns=T0_NS + 5_000)

    late_lines = late_path.read_bytes().splitlines(keepends=True)
    assert b"fill_events" in late_lines[-1] and b"order_events" in late_lines[-2]
    # Cut both before fill_events (torn late fill) AND before CANCEL_ACK (canceled order torn tail)
    for cut_delta in (1, 2, 3):
        cpath = tmp_path / f"late_cut_{cut_delta}.jsonl"
        cpath.write_bytes(b"".join(late_lines[:-cut_delta]))
        rl = ExecutionSafetyEngine.restore_from_jsonl(eng_l.config, cpath)
        assert rl.orders[coid_l].cumulative_filled_qty == ZERO
        assert len(rl.ledger.fill_events) == 0
        rl.run_restart_recovery(sink_l.query_account_snapshot(checkpoint_ns=T0_NS + 8_000))
        assert rl.cash == sink_l.cash
        assert rl.positions["BTCUSDT"] == Decimal("0.010")
        assert rl.orders[coid_l].cumulative_filled_qty == Decimal("0.010")  # NEVER 0.020!
        assert rl.orders[coid_l].state == OrderState.CANCELED
        assert len(rl.ledger.fill_events) == 1
        assert rl.verify_ledger_conservation(now_ns=T0_NS + 9_000).conserved
        # Repeated recovery stays exact
        rl2 = ExecutionSafetyEngine.restore_from_jsonl(eng_l.config, cpath)
        rl2.run_restart_recovery(sink_l.query_account_snapshot(checkpoint_ns=T0_NS + 10_000))
        assert rl2.cash == sink_l.cash
        assert rl2.orders[coid_l].cumulative_filled_qty == Decimal("0.010")
        assert len(rl2.ledger.fill_events) == 1


def test_r2_p0_02_unified_protection_rule_rejects_wrong_stop_and_blocks_new_risk() -> None:
    """Close Astra P0-EXEC-02 (`wrong_stop`): unified rule across admission, submit, ACK, cancel, gating & recovery."""
    eng, sink = _boot()
    adm = eng.admit_and_reserve_order(
        signal=_sig("r2_wrong_stop", risk_usdt=Decimal("250")),
        filter_spec=BTC_FLT,
        now_ns=T0_NS + 1_000,
    )
    assert adm.admitted and adm.client_order_id and adm.order_request
    eng.mark_submitted(adm.client_order_id, submit_ns=T0_NS + 2_000)
    ack = sink.submit_order(adm.order_request)
    eng.on_order_ack(
        adm.client_order_id, ack_ns=T0_NS + 2_500, exchange_event_ns=ack["exchange_event_ns"]
    )
    q = adm.order_request.qty
    eng.on_fill(
        sink.execute_fill(
            client_order_id=adm.client_order_id,
            fill_ns=T0_NS + 3_000,
            fill_px=Decimal("95000"),
            fill_qty=q,
            liquidity_role=LiquidityRole.MAKER,
            arrival_mid=Decimal("95000"),
        )
    )

    # 1. Before any valid stop exists, wrong trigger stop at 80,000 is REJECTED and new risk is BLOCKED immediately
    bad_first = eng.admit_and_reserve_order(
        signal=_sig(
            "r2_wrong_stop",
            side=-1,
            intent_kind=IntentKind.PROTECTIVE_STOP,
            reduce_only=True,
            target_qty=q,
            stop_px=Decimal("80000"),
        ),
        filter_spec=BTC_FLT,
        now_ns=T0_NS + 3_500,
        child_seq=0,
    )
    assert not bad_first.admitted
    assert bad_first.reject_code == RejectCode.INVALID_STOP
    assert eng.confirmed_protection_qty("BTCUSDT") == ZERO
    eth_blocked = eng.admit_and_reserve_order(
        signal=_sig(
            "r2_eth_blk", symbol="ETHUSDT", ref_px=Decimal("2800"), stop_px=Decimal("2720")
        ),
        filter_spec=ETH_FLT,
        now_ns=T0_NS + 3_600,
    )
    assert not eth_blocked.admitted
    assert eth_blocked.reject_code == RejectCode.PROTECTION_UNCONFIRMED

    # 2. Place & ACK valid authorized protective stop at 92,406.50
    b_adm = eng.admit_and_reserve_order(
        signal=_sig(
            "r2_wrong_stop",
            side=-1,
            intent_kind=IntentKind.PROTECTIVE_STOP,
            reduce_only=True,
            target_qty=q,
            stop_px=Decimal("92406.5"),
        ),
        filter_spec=BTC_FLT,
        now_ns=T0_NS + 4_000,
        child_seq=1,
    )
    assert b_adm.admitted and b_adm.client_order_id and b_adm.order_request
    eng.mark_submitted(b_adm.client_order_id, submit_ns=T0_NS + 4_100)
    b_ack = sink.submit_order(b_adm.order_request)
    eng.on_order_ack(
        b_adm.client_order_id, ack_ns=T0_NS + 4_200, exchange_event_ns=b_ack["exchange_event_ns"]
    )
    assert eng.confirmed_protection_qty("BTCUSDT") == q

    # 3. Replacement with wrong trigger (80,000), wrong order_type (LIMIT), or partial qty MUST be rejected
    bad_repl_px = eng.admit_and_reserve_order(
        signal=_sig(
            "r2_wrong_stop",
            side=-1,
            intent_kind=IntentKind.PROTECTIVE_STOP,
            reduce_only=True,
            target_qty=q,
            stop_px=Decimal("80000"),
        ),
        filter_spec=BTC_FLT,
        now_ns=T0_NS + 5_000,
        child_seq=2,
        replaces_order_id=b_adm.client_order_id,
    )
    assert not bad_repl_px.admitted and bad_repl_px.reject_code == RejectCode.INVALID_STOP

    bad_repl_type = eng.admit_and_reserve_order(
        signal=replace(
            _sig(
                "r2_wrong_stop",
                side=-1,
                intent_kind=IntentKind.PROTECTIVE_STOP,
                reduce_only=True,
                target_qty=q,
                stop_px=Decimal("92406.5"),
            ),
            order_type=OrderType.LIMIT,
        ),
        filter_spec=BTC_FLT,
        now_ns=T0_NS + 5_100,
        child_seq=3,
        replaces_order_id=b_adm.client_order_id,
    )
    assert not bad_repl_type.admitted and bad_repl_type.reject_code == RejectCode.INVALID_STOP

    bad_repl_qty = eng.admit_and_reserve_order(
        signal=_sig(
            "r2_wrong_stop",
            side=-1,
            intent_kind=IntentKind.PROTECTIVE_STOP,
            reduce_only=True,
            target_qty=q / Decimal("2"),
            stop_px=Decimal("92406.5"),
        ),
        filter_spec=BTC_FLT,
        now_ns=T0_NS + 5_200,
        child_seq=4,
        replaces_order_id=b_adm.client_order_id,
    )
    assert (
        not bad_repl_qty.admitted and bad_repl_qty.reject_code == RejectCode.PROTECTION_UNCONFIRMED
    )

    # 4. Prior valid stop `b` CANNOT be retired because no valid replacement is active!
    with pytest.raises(StateMachineViolationError):
        eng.request_cancel(b_adm.client_order_id, cancel_request_ns=T0_NS + 6_000)

    # 5. Valid stop `b` stays intact -> recovery agrees 100% with local coverage
    assert eng.confirmed_protection_qty("BTCUSDT") == q
    rec = eng.run_restart_recovery(sink.query_account_snapshot(checkpoint_ns=T0_NS + 7_000))
    assert rec.zero_diff is True
    assert rec.final_account_state == AccountState.READY


@pytest.mark.parametrize("fill_order", ["old_then_new", "new_then_old"])
@pytest.mark.parametrize("overlap_mode", ["full", "partial"])
def test_r2_p0_02_overlapping_double_stop_reduce_only_race_never_flips(
    fill_order: str,
    overlap_mode: str,
) -> None:
    """Close Astra P0-EXEC-02 (`stop_race`): partial & full overlapping stops in both fill orders."""
    eng, sink = _boot()
    adm = eng.admit_and_reserve_order(
        signal=_sig(f"r2_race_{fill_order}_{overlap_mode}", risk_usdt=Decimal("250")),
        filter_spec=BTC_FLT,
        now_ns=T0_NS + 1_000,
    )
    assert adm.admitted and adm.client_order_id and adm.order_request
    eng.mark_submitted(adm.client_order_id, submit_ns=T0_NS + 2_000)
    ack = sink.submit_order(adm.order_request)
    eng.on_order_ack(
        adm.client_order_id, ack_ns=T0_NS + 2_500, exchange_event_ns=ack["exchange_event_ns"]
    )
    q = adm.order_request.qty  # 0.096 BTC
    eng.on_fill(
        sink.execute_fill(
            client_order_id=adm.client_order_id,
            fill_ns=T0_NS + 3_000,
            fill_px=Decimal("95000"),
            fill_qty=q,
            liquidity_role=LiquidityRole.MAKER,
            arrival_mid=Decimal("95000"),
        )
    )

    # Place original stop `b` and overlapping replacement stop `c` (no-naked-gap overlap window)
    b = eng.admit_and_reserve_order(
        signal=_sig(
            f"r2_race_{fill_order}_{overlap_mode}",
            side=-1,
            intent_kind=IntentKind.PROTECTIVE_STOP,
            reduce_only=True,
            target_qty=q,
        ),
        filter_spec=BTC_FLT,
        now_ns=T0_NS + 4_000,
        child_seq=0,
    )
    assert b.admitted and b.client_order_id and b.order_request
    eng.mark_submitted(b.client_order_id, submit_ns=T0_NS + 4_100)
    b_ack = sink.submit_order(b.order_request)
    eng.on_order_ack(
        b.client_order_id, ack_ns=T0_NS + 4_200, exchange_event_ns=b_ack["exchange_event_ns"]
    )

    c = eng.admit_and_reserve_order(
        signal=_sig(
            f"r2_race_{fill_order}_{overlap_mode}",
            side=-1,
            intent_kind=IntentKind.PROTECTIVE_STOP,
            reduce_only=True,
            target_qty=q,
        ),
        filter_spec=BTC_FLT,
        now_ns=T0_NS + 5_000,
        child_seq=1,
        replaces_order_id=b.client_order_id,
    )
    assert c.admitted and c.client_order_id and c.order_request
    eng.mark_submitted(c.client_order_id, submit_ns=T0_NS + 5_100)
    c_ack = sink.submit_order(c.order_request)
    eng.on_order_ack(
        c.client_order_id, ack_ns=T0_NS + 5_200, exchange_event_ns=c_ack["exchange_event_ns"]
    )
    eng.request_cancel(b.client_order_id, cancel_request_ns=T0_NS + 6_000)

    first_id, second_id = (
        (b.client_order_id, c.client_order_id)
        if fill_order == "old_then_new"
        else (c.client_order_id, b.client_order_id)
    )

    if overlap_mode == "full":
        f1 = sink.execute_fill(
            client_order_id=first_id,
            fill_ns=T0_NS + 6_100,
            fill_px=Decimal("92400"),
            fill_qty=q,
            liquidity_role=LiquidityRole.MAKER,
            arrival_mid=Decimal("92400"),
        )
        assert eng.on_fill(f1).booked
        assert sink.positions["BTCUSDT"] == ZERO
        assert eng.positions["BTCUSDT"] == ZERO
        # Second overlapping reduce-only stop MUST be refused/expired at match time — NEVER flip!
        with pytest.raises(StateMachineViolationError):
            sink.execute_fill(
                client_order_id=second_id,
                fill_ns=T0_NS + 6_200,
                fill_px=Decimal("92400"),
                fill_qty=q,
                liquidity_role=LiquidityRole.MAKER,
                arrival_mid=Decimal("92400"),
            )
        assert sink.positions["BTCUSDT"] == ZERO
        assert eng.positions["BTCUSDT"] == ZERO
        assert sink.cash == eng.cash
        assert eng.account_state != AccountState.HALTED
    else:
        # Partial overlap: first fills 0.040 (leaving +0.056), second tries full 0.096 -> clamped to 0.056!
        part1 = Decimal("0.040")
        rem_pos = q - part1
        f1 = sink.execute_fill(
            client_order_id=first_id,
            fill_ns=T0_NS + 6_100,
            fill_px=Decimal("92400"),
            fill_qty=part1,
            liquidity_role=LiquidityRole.MAKER,
            arrival_mid=Decimal("92400"),
        )
        assert eng.on_fill(f1).booked
        assert sink.positions["BTCUSDT"] == rem_pos
        f2 = sink.execute_fill(
            client_order_id=second_id,
            fill_ns=T0_NS + 6_200,
            fill_px=Decimal("92400"),
            fill_qty=q,  # exceeds remaining position -> strictly clamped to rem_pos!
            liquidity_role=LiquidityRole.MAKER,
            arrival_mid=Decimal("92400"),
        )
        assert f2.fill_qty == rem_pos
        assert eng.on_fill(f2).booked
        assert sink.positions["BTCUSDT"] == ZERO
        assert eng.positions["BTCUSDT"] == ZERO
        assert sink.cash == eng.cash
        # Any further fill on the partially filled first stop is also refused/expired at match time!
        with pytest.raises(StateMachineViolationError):
            sink.execute_fill(
                client_order_id=first_id,
                fill_ns=T0_NS + 6_300,
                fill_px=Decimal("92400"),
                fill_qty=rem_pos,
                liquidity_role=LiquidityRole.MAKER,
                arrival_mid=Decimal("92400"),
            )
        assert sink.positions["BTCUSDT"] == ZERO
        assert sink.cash == eng.cash

    # Reconciliation cleanly reconciles expired remainder and reaches zero-diff READY
    rec = eng.run_restart_recovery(sink.query_account_snapshot(checkpoint_ns=T0_NS + 7_000))
    assert rec.zero_diff is True
    assert rec.final_account_state == AccountState.READY
    assert eng.verify_ledger_conservation(now_ns=T0_NS + 7_500).conserved


def test_r2_p0_03_idempotent_midnight_rollover_stale_day_flows_sticky_and_thresholds(
    tmp_path: Path,
) -> None:
    """Close Astra P0-EXEC-03 (`duplicate_midnight`), stale day rejection, duplicate flows & configurable threshold."""
    jsonl_path = tmp_path / "r2_p0_03.jsonl"
    eng, sink = _boot(jsonl_path=jsonl_path)
    adm = eng.admit_and_reserve_order(
        signal=_sig("r2_dup_mid", risk_usdt=Decimal("250")),
        filter_spec=BTC_FLT,
        now_ns=T0_NS + 1_000,
    )
    assert adm.admitted and adm.client_order_id and adm.order_request
    eng.mark_submitted(adm.client_order_id, submit_ns=T0_NS + 2_000)
    ack = sink.submit_order(adm.order_request)
    eng.on_order_ack(
        adm.client_order_id, ack_ns=T0_NS + 2_500, exchange_event_ns=ack["exchange_event_ns"]
    )
    q = adm.order_request.qty
    eng.on_fill(
        sink.execute_fill(
            client_order_id=adm.client_order_id,
            fill_ns=T0_NS + 3_000,
            fill_px=Decimal("95000"),
            fill_qty=q,
            liquidity_role=LiquidityRole.MAKER,
            arrival_mid=Decimal("95000"),
        )
    )
    p_adm = eng.admit_and_reserve_order(
        signal=_sig(
            "r2_dup_mid",
            side=-1,
            intent_kind=IntentKind.PROTECTIVE_STOP,
            reduce_only=True,
            target_qty=q,
        ),
        filter_spec=BTC_FLT,
        now_ns=T0_NS + 4_000,
    )
    assert p_adm.admitted and p_adm.client_order_id and p_adm.order_request
    eng.mark_submitted(p_adm.client_order_id, submit_ns=T0_NS + 4_100)
    p_ack = sink.submit_order(p_adm.order_request)
    eng.on_order_ack(
        p_adm.client_order_id, ack_ns=T0_NS + 4_200, exchange_event_ns=p_ack["exchange_event_ns"]
    )

    # 1. First UTC midnight rollover sets day_start_nav = 10,000.0000 and persists utc_day
    r1 = eng.on_utc_midnight_rollover(
        new_day_ns=T0_NS + DAY_NS,
        marks={"BTCUSDT": Decimal("95019")},
        external_cashflow=Decimal("500"),
        cashflow_id="cf_day1_dep",
    )
    assert r1["idempotent_noop"] is False
    expected_start_nav = eng.day_start_nav
    assert expected_start_nav == Decimal("10500.0000")
    cash_after_r1 = eng.cash
    ledger_events_after_r1 = len(eng.ledger.risk_state_events)

    # 2. Duplicate same-day midnight rollover with DIFFERENT marks AND duplicate cashflow -> STRICT NO-OP!
    r2 = eng.on_utc_midnight_rollover(
        new_day_ns=T0_NS + DAY_NS + 5_000,
        marks={"BTCUSDT": Decimal("92500")},
        external_cashflow=Decimal("500"),
        cashflow_id="cf_day1_dep",
    )
    assert r2["idempotent_noop"] is True
    assert eng.day_start_nav == expected_start_nav
    assert eng.cash == cash_after_r1
    assert len(eng.ledger.risk_state_events) == ledger_events_after_r1

    # 3. Stale UTC day rollover (previous day) MUST BE REJECTED with ZERO mutation!
    with pytest.raises(StateMachineViolationError, match="Stale UTC day"):
        eng.on_utc_midnight_rollover(
            new_day_ns=T0_NS + 50_000,
            marks={"BTCUSDT": Decimal("92500")},
            external_cashflow=Decimal("250"),
        )
    assert eng.day_start_nav == expected_start_nav
    assert eng.cash == cash_after_r1

    # 4. Restart preserves utc_day, day_start_nav & cashflow dedup -> duplicate rollover & cashflow after restart are NO-OPs!
    reloaded = ExecutionSafetyEngine.restore_from_jsonl(eng.config, jsonl_path)
    assert reloaded.last_utc_day == eng.last_utc_day
    assert reloaded.day_start_nav == expected_start_nav
    assert reloaded.cash == cash_after_r1
    r_dup_after_restart = reloaded.on_utc_midnight_rollover(
        new_day_ns=T0_NS + DAY_NS + 10_000,
        marks={"BTCUSDT": Decimal("90000")},
        external_cashflow=Decimal("500"),
        cashflow_id="cf_day1_dep",
    )
    assert r_dup_after_restart["idempotent_noop"] is True
    assert reloaded.day_start_nav == expected_start_nav
    assert reloaded.cash == cash_after_r1
    assert (
        reloaded.record_external_cashflow(
            Decimal("500"), now_ns=T0_NS + DAY_NS + 15_000, cashflow_id="cf_day1_dep"
        )
        is False
    )
    assert reloaded.cash == cash_after_r1

    # 5. Drop >= 3.5% vs TRUE day_start_nav (10,500 * 0.035 = 367.5; 0.096 * -4000 = -384 > 367.5) triggers lock!
    sink.cash += Decimal("500")
    reloaded.run_restart_recovery(
        sink.query_account_snapshot(checkpoint_ns=T0_NS + DAY_NS + 20_000)
    )
    ks = reloaded.evaluate_kill_switches(
        marks={"BTCUSDT": Decimal("91000")}, now_ns=T0_NS + DAY_NS + 30_000
    )
    assert "DAILY_LOSS_LIMIT_3_5PCT" in ks
    assert reloaded.daily_loss_triggered is True
    assert reloaded.account_state == AccountState.REDUCE_ONLY

    # 6. Sticky halt survives strictly later UTC day rollover
    reloaded.on_unconfirmable_residual(
        symbol="BTCUSDT", residual_qty=q, event_ns=T0_NS + DAY_NS + 40_000
    )
    r_next_halted = reloaded.on_utc_midnight_rollover(
        new_day_ns=T0_NS + 2 * DAY_NS, marks={"BTCUSDT": Decimal("91000")}
    )
    assert r_next_halted["cleared_daily_loss"] is False
    assert reloaded.account_state == AccountState.HALTED
    assert reloaded.daily_loss_triggered is True

    # 7. Parameterized daily_loss_limit_fraction (0.035 vs 0.08) — zero hardcoded 0.035 assumption!
    for threshold, drop_px, expect_trigger, expected_code in (
        (Decimal("0.035"), Decimal("91000"), True, "DAILY_LOSS_LIMIT_3_5PCT"),
        (Decimal("0.08"), Decimal("91000"), False, None),
        (Decimal("0.08"), Decimal("86000"), True, "DAILY_LOSS_LIMIT_8PCT"),
    ):
        s_cfg = SyntheticLiveSink(initial_cash=Decimal("10000"))
        e_cfg = ExecutionSafetyEngine(
            SafetyEngineConfig(
                run_id=f"thr_{threshold}",
                sink=ExecutionSinkKind.SYNTHETIC_LIVE,
                initial_cash=Decimal("10000"),
                strategy_hash="safety_fix_strat_v21",
                config_hash="safety_cfg_v21",
                daily_loss_limit_fraction=threshold,
            )
        )
        e_cfg.bootstrap_and_reconcile(
            checkpoint_ns=T0_NS,
            observed_snapshot=s_cfg.query_account_snapshot(checkpoint_ns=T0_NS),
        )
        a_cfg = e_cfg.admit_and_reserve_order(
            signal=_sig(f"sig_thr_{threshold}_{drop_px}", risk_usdt=Decimal("250")),
            filter_spec=BTC_FLT,
            now_ns=T0_NS + 1_000,
        )
        assert a_cfg.admitted and a_cfg.client_order_id and a_cfg.order_request
        e_cfg.mark_submitted(a_cfg.client_order_id, submit_ns=T0_NS + 2_000)
        ak_cfg = s_cfg.submit_order(a_cfg.order_request)
        e_cfg.on_order_ack(
            a_cfg.client_order_id,
            ack_ns=T0_NS + 2_500,
            exchange_event_ns=ak_cfg["exchange_event_ns"],
        )
        e_cfg.on_fill(
            s_cfg.execute_fill(
                client_order_id=a_cfg.client_order_id,
                fill_ns=T0_NS + 3_000,
                fill_px=Decimal("95000"),
                fill_qty=a_cfg.order_request.qty,
                liquidity_role=LiquidityRole.MAKER,
                arrival_mid=Decimal("95000"),
            )
        )
        p_cfg = e_cfg.admit_and_reserve_order(
            signal=_sig(
                f"sig_thr_{threshold}_{drop_px}",
                side=-1,
                intent_kind=IntentKind.PROTECTIVE_STOP,
                reduce_only=True,
                target_qty=a_cfg.order_request.qty,
            ),
            filter_spec=BTC_FLT,
            now_ns=T0_NS + 4_000,
        )
        assert p_cfg.admitted and p_cfg.client_order_id and p_cfg.order_request
        e_cfg.mark_submitted(p_cfg.client_order_id, submit_ns=T0_NS + 4_100)
        pak = s_cfg.submit_order(p_cfg.order_request)
        e_cfg.on_order_ack(
            p_cfg.client_order_id, ack_ns=T0_NS + 4_200, exchange_event_ns=pak["exchange_event_ns"]
        )
        ks_cfg = e_cfg.evaluate_kill_switches(marks={"BTCUSDT": drop_px}, now_ns=T0_NS + 10_000)
        if expect_trigger:
            assert expected_code in ks_cfg
            assert e_cfg.daily_loss_triggered is True
            assert e_cfg.account_state == AccountState.REDUCE_ONLY
        else:
            assert ks_cfg == []
            assert e_cfg.daily_loss_triggered is False
            assert e_cfg.account_state == AccountState.ACTIVE


def test_r2_p0_04_crash_persistent_disconnect_invalidation_and_uncertain_lock(
    tmp_path: Path,
) -> None:
    """Close Astra P0-EXEC-04 (`restart_disconnect`): reused epoch=1 never resurrects reservations."""
    # 1. Disconnect -> restart with REUSED epoch=1 -> clean reconcile -> pre-disconnect submit BLOCKED
    path1 = tmp_path / "r2_p0_04_disconnect.jsonl"
    eng, sink = _boot(jsonl_path=path1)
    assert sink.connection_epoch == 1
    adm = eng.admit_and_reserve_order(
        signal=_sig("r2_disc_res"), filter_spec=BTC_FLT, now_ns=T0_NS + 1_000
    )
    assert adm.admitted and adm.client_order_id
    coid = adm.client_order_id
    eng.on_disconnect(event_ns=T0_NS + 2_000)

    r = ExecutionSafetyEngine.restore_from_jsonl(eng.config, path1)
    assert r.connection_epoch == 2
    assert r.orders[coid].reserved_connection_epoch == 1
    assert r.orders[coid].reservation_invalidated is True
    with pytest.raises(StateMachineViolationError):
        r.mark_submitted(coid, submit_ns=T0_NS + 3_000)

    # Reconcile against snapshot with REUSED connection_epoch == 1!
    assert sink.connection_epoch == 1
    rec = r.run_restart_recovery(sink.query_account_snapshot(checkpoint_ns=T0_NS + 4_000))
    assert rec.zero_diff is True
    assert rec.final_account_state == AccountState.READY
    assert r.connection_epoch == 2
    # Pre-disconnect reservation MUST STILL BE BLOCKED!
    with pytest.raises(StateMachineViolationError):
        r.mark_submitted(coid, submit_ns=T0_NS + 5_000)

    # Fresh post-recovery reservation at epoch=2 submits cleanly!
    fresh_adm = r.admit_and_reserve_order(
        signal=_sig("r2_post_rec_fresh"), filter_spec=BTC_FLT, now_ns=T0_NS + 6_000
    )
    assert fresh_adm.admitted and fresh_adm.client_order_id
    r.mark_submitted(fresh_adm.client_order_id, submit_ns=T0_NS + 6_500)

    # 2. Abrupt process restart WITHOUT on_disconnect STILL expires unsubmitted reservations even on epoch=1
    path2 = tmp_path / "r2_p0_04_crash_no_disc.jsonl"
    eng2, sink2 = _boot(jsonl_path=path2)
    adm2 = eng2.admit_and_reserve_order(
        signal=_sig("r2_crash_unsub"), filter_spec=BTC_FLT, now_ns=T0_NS + 1_000
    )
    assert adm2.admitted and adm2.client_order_id
    r2 = ExecutionSafetyEngine.restore_from_jsonl(eng2.config, path2)
    rec2 = r2.run_restart_recovery(sink2.query_account_snapshot(checkpoint_ns=T0_NS + 4_000))
    assert rec2.zero_diff is True
    with pytest.raises(StateMachineViolationError):
        r2.mark_submitted(adm2.client_order_id, submit_ns=T0_NS + 5_000)

    # 3. Uncertain/in-flight SUBMIT_UNKNOWN submission stays reserved across disconnect + restart!
    path3 = tmp_path / "r2_p0_04_unknown_lock.jsonl"
    eng3, sink3 = _boot(jsonl_path=path3)
    adm3 = eng3.admit_and_reserve_order(
        signal=_sig("r2_uncertain_sub"), filter_spec=BTC_FLT, now_ns=T0_NS + 1_000
    )
    assert adm3.admitted and adm3.client_order_id and adm3.order_request
    coid3 = adm3.client_order_id
    eng3.mark_submitted(coid3, submit_ns=T0_NS + 1_400)
    eng3.on_submit_unknown(coid3, event_ns=T0_NS + 1_600)
    eng3.on_disconnect(event_ns=T0_NS + 2_000)

    r3 = ExecutionSafetyEngine.restore_from_jsonl(eng3.config, path3)
    assert r3.orders[coid3].state == OrderState.SUBMIT_UNKNOWN
    assert r3.orders[coid3].reservation_invalidated is False
    pend_a, pend_gross, _, _ = r3.pending_entry_reservations()
    assert pend_a > ZERO and pend_gross > ZERO
    rec3_unres = r3.run_restart_recovery(sink3.query_account_snapshot(checkpoint_ns=T0_NS + 4_000))
    assert rec3_unres.zero_diff is False
    assert coid3 in rec3_unres.unresolved_unknown_orders
    assert rec3_unres.final_account_state == AccountState.RECOVERY_REQUIRED
    with pytest.raises(StateMachineViolationError):
        r3.mark_submitted(coid3, submit_ns=T0_NS + 5_000, is_retry=True)

    # Once exchange explicitly reports the order landed, recovery resolves cleanly
    sink3.submit_order(adm3.order_request)
    rec3_ok = r3.run_restart_recovery(sink3.query_account_snapshot(checkpoint_ns=T0_NS + 6_000))
    assert rec3_ok.zero_diff is True
    assert rec3_ok.final_account_state == AccountState.READY
    assert r3.orders[coid3].state == OrderState.ACKNOWLEDGED


def test_r2_p1_02_local_clock_monotonicity_and_cross_stream_ordering_audit(
    tmp_path: Path,
) -> None:
    """Close Astra P1-EXEC-02 (`clock`): enforce receive_ns <= processing_ns & cross-stream audit."""
    jsonl_path = tmp_path / "r2_p1_02_clock.jsonl"
    eng, sink = _boot(jsonl_path=jsonl_path)
    adm = eng.admit_and_reserve_order(
        signal=_sig("r2_clock"), filter_spec=BTC_FLT, now_ns=T0_NS + 1_000
    )
    assert adm.admitted and adm.client_order_id and adm.order_request
    coid = adm.client_order_id
    eng.mark_submitted(coid, submit_ns=T0_NS + 2_000)
    ack = sink.submit_order(adm.order_request)
    eng.on_order_ack(coid, ack_ns=T0_NS + 2_500, exchange_event_ns=ack["exchange_event_ns"])

    # 1. Exact Astra counterexample: exchange=+3500, receive=+7000, processing=+5000 -> REJECTED!
    f = sink.execute_fill(
        client_order_id=coid,
        fill_ns=T0_NS + 3_500,
        fill_px=Decimal("95000"),
        fill_qty=Decimal("0.010"),
        liquidity_role=LiquidityRole.MAKER,
        arrival_mid=Decimal("95000"),
    )
    cash0 = eng.cash
    for _ in range(2):
        with pytest.raises(StateMachineViolationError):
            eng.on_fill(f, receive_ns=T0_NS + 7_000, processing_ns=T0_NS + 5_000)
    # Also reject when receive_ns comes via ObservedFillRecord.receive_ns!
    with pytest.raises(StateMachineViolationError):
        eng.on_fill(replace(f, receive_ns=T0_NS + 7_000), processing_ns=T0_NS + 5_000)
    assert eng.cash == cash0
    assert eng.positions.get("BTCUSDT", ZERO) == ZERO
    assert len(eng.ledger.fill_events) == 0

    # Also reject processing_ns < receive_ns on ACK / cancel ACK / reject
    with pytest.raises(StateMachineViolationError):
        eng.on_order_ack(
            coid,
            ack_ns=T0_NS + 5_000,
            exchange_event_ns=ack["exchange_event_ns"],
            receive_ns=T0_NS + 7_000,
            processing_ns=T0_NS + 5_000,
        )

    # 2. Derived processing_ns ALWAYS guarantees receive_ns <= processing_ns
    dup_ack = eng.on_order_ack(
        coid,
        ack_ns=T0_NS + 5_000,
        exchange_event_ns=ack["exchange_event_ns"],
        receive_ns=T0_NS + 7_000,
    )
    assert dup_ack.receive_ns == T0_NS + 7_000
    assert dup_ack.processing_ns is not None and dup_ack.processing_ns >= dup_ack.receive_ns

    # 3. Legitimate out-of-order EXCHANGE event_time_ns passes with valid local clocks!
    f_later_exch = sink.execute_fill(
        client_order_id=coid,
        fill_ns=T0_NS + 9_000,
        fill_px=Decimal("95000"),
        fill_qty=Decimal("0.010"),
        liquidity_role=LiquidityRole.MAKER,
        arrival_mid=Decimal("95000"),
        fill_id="r2_exch_later",
    )
    eng.on_fill(f_later_exch, receive_ns=T0_NS + 9_500, processing_ns=T0_NS + 9_600)
    # Earlier exchange_event_ns (+3500 < +9000) arrives later locally (+10000 <= +10100)
    eng.on_fill(f, receive_ns=T0_NS + 10_000, processing_ns=T0_NS + 10_100)
    audit_ok = eng.ledger.verify_event_ordering()
    assert audit_ok["local_processing_monotonic"] is True
    assert audit_ok["receive_le_processing_ok"] is True
    assert audit_ok["out_of_order_exchange_fills_observed"] == 1

    # 4. Raw ledger ordering audit flags impossible receive > processing AND cross-stream inversion!
    raw_ledger = ExecutionEventLedger()
    raw_ledger.append_order(
        OrderEvent(
            event_id="oe_raw_1",
            intent_id="int_raw",
            client_order_id="coid_raw",
            child_seq=0,
            event_seq=0,
            event_type="ACK",
            order_state="ACKNOWLEDGED",
            local_monotonic_ns=1_000_001_000,
            local_utc_ns=T0_NS + 10_000,
            exchange_event_ns=T0_NS + 3_500,
            submit_ns=T0_NS + 2_000,
            ack_ns=T0_NS + 10_000,
            cancel_request_ns=None,
            cancel_ack_ns=None,
            order_px=Decimal("95000"),
            original_qty=Decimal("0.010"),
            remaining_qty=Decimal("0.010"),
            cumulative_filled_qty=ZERO,
            post_only=True,
            reduce_only=False,
            ttl_ms=30_000,
            fallback_reason=None,
            retry_count=0,
            clock_uncertainty_ms=Decimal("1"),
            connection_epoch=1,
            receive_ns=T0_NS + 10_000,
            processing_ns=T0_NS + 10_000,
        )
    )
    raw_ledger.append_fill(
        FillEvent(
            fill_id="fe_raw_bad",
            intent_id="int_raw",
            client_order_id="coid_raw",
            pair_id="pair_raw",
            fill_ns=T0_NS + 3_500,
            fill_px=Decimal("95000"),
            fill_qty=Decimal("0.010"),
            aggressor_side=-1,
            liquidity_role="MAKER",
            fee_amount=Decimal("0.19"),
            fee_asset="USDT",
            fee_usdt=Decimal("0.19"),
            arrival_mid=Decimal("95000"),
            pre_fill_mid=None,
            bid_px=None,
            ask_px=None,
            bid_depth=None,
            ask_depth=None,
            reference_px=Decimal("95000"),
            shadow_fill_px=None,
            slippage_bps=ZERO,
            protective_gap_bps=None,
            remaining_position_qty=Decimal("0.010"),
            protection_covered_qty=ZERO,
            exchange_event_ns=T0_NS + 3_500,
            receive_ns=T0_NS + 7_000,
            processing_ns=T0_NS + 5_000,
        )
    )
    bad_audit = raw_ledger.verify_event_ordering()
    assert bad_audit["fill_processing_before_receive"] == 1
    assert bad_audit["non_monotonic_cross_stream_processing_ns"] == 1
    assert bad_audit["receive_le_processing_ok"] is False
    assert bad_audit["local_processing_monotonic"] is False

    # 5. Tampered JSONL containing impossible local clock fails EXEC-08 Step 2 & halts recovery!
    tampered_path = tmp_path / "tampered_clock.jsonl"
    tampered_lines = []
    for raw_line in jsonl_path.read_text(encoding="utf-8").splitlines():
        rec_obj = json.loads(raw_line)
        if rec_obj["event_stream"] == "fill_events":
            rec_obj["payload"]["receive_ns"] = T0_NS + 99_000
            rec_obj["payload"]["processing_ns"] = T0_NS + 10_100
            rec_obj.pop("tx_id", None)
            rec_obj.pop("tx_index", None)
            rec_obj.pop("tx_size", None)
            rec_obj.pop("tx_commit", None)
        elif "tx_id" in rec_obj and rec_obj["event_stream"] == "order_events":
            rec_obj.pop("tx_id", None)
            rec_obj.pop("tx_index", None)
            rec_obj.pop("tx_size", None)
            rec_obj.pop("tx_commit", None)
        tampered_lines.append(json.dumps(rec_obj, sort_keys=True, separators=(",", ":")))
    tampered_path.write_text("\n".join(tampered_lines) + "\n", encoding="utf-8")
    r_bad_clk = ExecutionSafetyEngine.restore_from_jsonl(eng.config, tampered_path)
    rec_bad_clk = r_bad_clk.run_restart_recovery(
        sink.query_account_snapshot(checkpoint_ns=T0_NS + 120_000)
    )
    assert rec_bad_clk.zero_diff is False
    assert (
        rec_bad_clk.steps[1].passed is False
    )  # Step 2 RESTORE_LEDGER_AND_SEQ failed ordering audit
    assert rec_bad_clk.final_account_state == AccountState.HALTED


def test_r2_core_modules_pure_stdlib_zero_heavy_deps_zero_network_urls() -> None:
    """AST & static scan confirming Gate J1 pure-stdlib boundary on all 4 core exec_lab modules."""
    exec_lab_dir = (
        Path(__file__).resolve().parents[1] / "src" / "quant_research" / "r22" / "exec_lab"
    )
    core_modules = ("contracts.py", "filters.py", "ledger.py", "state_machine.py")
    allowed_siblings = {"contracts", "filters", "ledger", "state_machine"}
    forbidden_modules = {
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
        "hmac",
        "requests",
        "httpx",
        "aiohttp",
        "websockets",
    }
    forbidden_url_fragments = ("http://", "https://", "wss://", "ws://", "fapi.binance")
    stdlib = set(sys.stdlib_module_names)

    for mod_name in core_modules:
        src = (exec_lab_dir / mod_name).read_text(encoding="utf-8")
        low = src.lower()
        for frag in forbidden_url_fragments:
            assert frag not in low, f"{mod_name} contains forbidden URL fragment {frag!r}"
        tree = ast.parse(src, filename=mod_name)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top in stdlib, f"{mod_name} imports non-stdlib module {top!r}"
                    assert top not in forbidden_modules, f"{mod_name} imports forbidden {top!r}"
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    assert node.level == 1, f"{mod_name} relative import escapes exec_lab"
                    assert node.module in allowed_siblings, (
                        f"{mod_name} imports non-core sibling {node.module!r}"
                    )
                elif node.module is not None:
                    top = node.module.split(".")[0]
                    assert top in stdlib, f"{mod_name} imports non-stdlib module {top!r}"
                    assert top not in forbidden_modules, f"{mod_name} imports forbidden {top!r}"


# ---------------------------------------------------------------------------
# R3 Permanent Regressions: Astra A1-R2 Two Residual P0 Counterexamples
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("with_disconnect", [False, True])
@pytest.mark.parametrize("resolution_path", ["late_fill", "late_ack", "late_reject", "late_cancel"])
def test_r3_p0_04_crash_after_submit_before_ack_blocks_until_authoritative_resolution(
    tmp_path: Path,
    with_disconnect: bool,
    resolution_path: str,
) -> None:
    """Close Astra R2 P0-EXEC-04/EXEC-07 (`sent` & `sent_disconnect`): crash after SUBMIT_SENT
    before ACK must escalate to SUBMIT_UNKNOWN, hold reservations, block new risk & retries on
    absent snapshot, and resolve cleanly across late ACK, fill, reject, and cancel/expire paths."""
    jsonl_path = tmp_path / f"r3_p04_{with_disconnect}_{resolution_path}.jsonl"
    eng, sink = _boot(jsonl_path=jsonl_path)
    adm = eng.admit_and_reserve_order(
        signal=_sig("r3_inflight", risk_usdt=Decimal("250")),
        filter_spec=BTC_FLT,
        now_ns=T0_NS + 1_000,
    )
    assert adm.admitted and adm.client_order_id and adm.order_request
    coid = adm.client_order_id
    eng.mark_submitted(coid, submit_ns=T0_NS + 1_500)
    if with_disconnect:
        eng.on_disconnect(event_ns=T0_NS + 1_900)
        assert eng.orders[coid].state == OrderState.SUBMIT_UNKNOWN

    # Crash before ACK; venue has not received request yet (empty snapshot)
    reloaded = ExecutionSafetyEngine.restore_from_jsonl(eng.config, jsonl_path)
    assert reloaded.orders[coid].state == OrderState.SUBMIT_UNKNOWN
    assert reloaded.orders[coid].submit_ns == T0_NS + 1_500
    assert reloaded.pending_entry_reservations()[1] == Decimal("248.9760")

    rec1 = reloaded.run_restart_recovery(sink.query_account_snapshot(checkpoint_ns=T0_NS + 3_000))
    assert rec1.zero_diff is False
    assert rec1.final_account_state == AccountState.RECOVERY_REQUIRED
    assert rec1.unresolved_unknown_orders == (coid,)
    assert reloaded.pending_entry_reservations()[1] == Decimal("248.9760")

    # Repeated empty-snapshot recovery must stay RECOVERY_REQUIRED without duplicate SUBMIT_UNKNOWN rows
    unknown_events_before = sum(
        1
        for oe in reloaded.ledger.order_events
        if oe.client_order_id == coid and oe.order_state == OrderState.SUBMIT_UNKNOWN.value
    )
    assert unknown_events_before == 1
    rec1b = reloaded.run_restart_recovery(sink.query_account_snapshot(checkpoint_ns=T0_NS + 3_500))
    assert rec1b.zero_diff is False
    assert rec1b.final_account_state == AccountState.RECOVERY_REQUIRED
    unknown_events_after = sum(
        1
        for oe in reloaded.ledger.order_events
        if oe.client_order_id == coid and oe.order_state == OrderState.SUBMIT_UNKNOWN.value
    )
    assert unknown_events_after == 1

    # Fresh unrelated ETH entry AND BTC retry must BOTH be blocked
    fresh_eth = reloaded.admit_and_reserve_order(
        signal=_sig(
            "r3_eth_fresh",
            symbol="ETHUSDT",
            ref_px=Decimal("2800"),
            stop_px=Decimal("2720"),
            risk_usdt=Decimal("250"),
        ),
        filter_spec=ETH_FLT,
        now_ns=T0_NS + 4_000,
    )
    assert fresh_eth.admitted is False
    assert fresh_eth.reject_code == RejectCode.STATE_BLOCKED
    ok_retry, _ = reloaded.validate_order_submission(
        coid, submit_ns=T0_NS + 5_000, is_retry=True
    )
    assert ok_retry is False
    with pytest.raises(StateMachineViolationError):
        reloaded.mark_submitted(coid, submit_ns=T0_NS + 5_000, is_retry=True)

    # Authoritative resolution paths after absent snapshot
    if resolution_path == "late_fill":
        sink.submit_order(adm.order_request)
        fill = sink.execute_fill(
            client_order_id=coid,
            fill_ns=T0_NS + 6_000,
            fill_px=Decimal("95000"),
            fill_qty=Decimal("0.010"),
            liquidity_role=LiquidityRole.MAKER,
            arrival_mid=Decimal("95000"),
        )
        res = reloaded.on_fill(fill, receive_ns=T0_NS + 6_500)
        assert res.booked is True
        assert reloaded.positions["BTCUSDT"] == Decimal("0.010")
        assert reloaded.orders[coid].state == OrderState.PARTIAL
        # Snapshot reflects partial fill + remaining open order -> uncovered protection -> REDUCE_ONLY
        rec2 = reloaded.run_restart_recovery(
            sink.query_account_snapshot(checkpoint_ns=T0_NS + 7_000)
        )
        assert rec2.unresolved_unknown_orders == ()
        assert rec2.final_account_state == AccountState.REDUCE_ONLY
        assert rec2.uncovered_protection_qty == Decimal("0.010")
        assert reloaded.verify_ledger_conservation(now_ns=T0_NS + 7_500).conserved
    elif resolution_path == "late_ack":
        ack = sink.submit_order(adm.order_request)
        reloaded.on_order_ack(
            coid,
            ack_ns=T0_NS + 6_000,
            exchange_event_ns=ack["exchange_event_ns"],
        )
        assert reloaded.orders[coid].state == OrderState.ACKNOWLEDGED
        rec2 = reloaded.run_restart_recovery(
            sink.query_account_snapshot(checkpoint_ns=T0_NS + 7_000)
        )
        assert rec2.zero_diff is True
        assert rec2.final_account_state == AccountState.READY
    elif resolution_path == "late_reject":
        rej = sink.submit_order(adm.order_request, reject_reason="POST_ONLY_REJECT")
        reloaded.on_order_reject(
            coid,
            event_ns=T0_NS + 6_000,
            reason="POST_ONLY_REJECT",
            exchange_event_ns=rej["exchange_event_ns"],
        )
        assert reloaded.orders[coid].state == OrderState.REJECTED
        rec2 = reloaded.run_restart_recovery(
            sink.query_account_snapshot(checkpoint_ns=T0_NS + 7_000)
        )
        assert rec2.zero_diff is True
        assert rec2.final_account_state == AccountState.READY
        assert reloaded.pending_entry_reservations()[1] == ZERO
    else:
        sink.submit_order(adm.order_request)
        canc = sink.cancel_order(coid, cancel_ns=T0_NS + 5_800, expired=True)
        reloaded.on_cancel_ack(
            coid,
            cancel_ack_ns=T0_NS + 6_000,
            exchange_event_ns=canc["exchange_event_ns"],
            expired=True,
        )
        assert reloaded.orders[coid].state == OrderState.EXPIRED
        rec2 = reloaded.run_restart_recovery(
            sink.query_account_snapshot(checkpoint_ns=T0_NS + 7_000)
        )
        assert rec2.zero_diff is True
        assert rec2.final_account_state == AccountState.READY
        assert reloaded.pending_entry_reservations()[1] == ZERO


def test_r3_p0_01_fsync_eio_propagates_and_fails_closed_across_lifecycle(
    tmp_path: Path,
) -> None:
    """Close Astra R2 P0-EXEC-01/EXEC-02 (`admit_sync` & `fill_sync`): os.fsync EIO must NEVER
    be silently swallowed; admission, submit, fill, recovery, torn-tail recovery, and failed
    rollback must propagate OSError, fail closed, and replay actual fills strictly once."""
    # 1. EIO on admission fsync -> propagates OSError, zero order created, engine HALTED
    p_adm = tmp_path / "eio_admit.jsonl"
    e_adm, _ = _boot(jsonl_path=p_adm)
    pre_adm_size = p_adm.stat().st_size
    with (
        patch("os.fsync", side_effect=OSError(errno.EIO, "synthetic sync failure")) as sync_m,
        pytest.raises(OSError) as exc_info,
    ):
        e_adm.admit_and_reserve_order(
            signal=_sig("eio_adm", risk_usdt=Decimal("250")),
            filter_spec=BTC_FLT,
            now_ns=T0_NS + 1_000,
        )
    assert exc_info.value.errno == errno.EIO
    assert sync_m.call_count >= 1
    assert len(e_adm.orders) == 0
    assert p_adm.stat().st_size == pre_adm_size
    assert e_adm.ledger.persistence_uncertain is True
    assert e_adm.account_state == AccountState.HALTED
    assert e_adm.connection_known is False
    # Subsequent admission refuses without writing
    blocked_adm = e_adm.admit_and_reserve_order(
        signal=_sig("eio_adm_after"), filter_spec=BTC_FLT, now_ns=T0_NS + 2_000
    )
    assert blocked_adm.admitted is False
    assert blocked_adm.reject_code == RejectCode.STATE_BLOCKED

    # 2. EIO on mark_submitted fsync -> propagates OSError, submit_ns reverted, HALTED, retry blocked
    p_sub = tmp_path / "eio_submit.jsonl"
    e_sub, _ = _boot(jsonl_path=p_sub)
    adm_sub = e_sub.admit_and_reserve_order(
        signal=_sig("eio_sub", risk_usdt=Decimal("250")),
        filter_spec=BTC_FLT,
        now_ns=T0_NS + 1_000,
    )
    assert adm_sub.admitted and adm_sub.client_order_id
    coid_sub = adm_sub.client_order_id
    pre_sub_size = p_sub.stat().st_size
    with (
        patch("os.fsync", side_effect=OSError(errno.EIO, "synthetic submit sync failure")),
        pytest.raises(OSError) as exc_sub,
    ):
        e_sub.mark_submitted(coid_sub, submit_ns=T0_NS + 2_000)
    assert exc_sub.value.errno == errno.EIO
    assert e_sub.orders[coid_sub].submit_ns is None
    assert e_sub.orders[coid_sub].reservation_invalidated is True
    assert e_sub.account_state == AccountState.HALTED
    assert e_sub.ledger.persistence_uncertain is True
    assert p_sub.stat().st_size == pre_sub_size
    ok_sub, _ = e_sub.validate_order_submission(coid_sub, submit_ns=T0_NS + 3_000)
    assert ok_sub is False

    # 3. EIO on fill fsync (clean rollback truncate) -> propagates OSError, HALTED, zero in-memory
    # mutation, and after disk recovers restart reconciliation replays actual fill strictly once!
    p_fill = tmp_path / "eio_fill.jsonl"
    e_fill, s_fill = _boot(jsonl_path=p_fill)
    adm_f = e_fill.admit_and_reserve_order(
        signal=_sig("eio_fill", risk_usdt=Decimal("250")),
        filter_spec=BTC_FLT,
        now_ns=T0_NS + 1_000,
    )
    assert adm_f.admitted and adm_f.client_order_id and adm_f.order_request
    coid_f = adm_f.client_order_id
    e_fill.mark_submitted(coid_f, submit_ns=T0_NS + 1_500)
    ack_f = s_fill.submit_order(adm_f.order_request)
    e_fill.on_order_ack(
        coid_f, ack_ns=T0_NS + 2_000, exchange_event_ns=ack_f["exchange_event_ns"]
    )
    real_fill = s_fill.execute_fill(
        client_order_id=coid_f,
        fill_ns=T0_NS + 3_500,
        fill_px=Decimal("95000"),
        fill_qty=Decimal("0.010"),
        liquidity_role=LiquidityRole.MAKER,
        arrival_mid=Decimal("95000"),
    )
    pre_fill_size = p_fill.stat().st_size
    with (
        patch("os.fsync", side_effect=OSError(errno.EIO, "synthetic fill sync failure")),
        pytest.raises(OSError) as exc_fill,
    ):
        e_fill.on_fill(real_fill)
    assert exc_fill.value.errno == errno.EIO
    assert e_fill.account_state == AccountState.HALTED
    assert e_fill.ledger.persistence_uncertain is True
    assert e_fill.cash == Decimal("10000")
    assert e_fill.positions.get("BTCUSDT", ZERO) == ZERO
    assert p_fill.stat().st_size == pre_fill_size

    # Storage recovers -> restart + reconciliation books the real fill strictly once
    r_fill = ExecutionSafetyEngine.restore_from_jsonl(e_fill.config, p_fill)
    rec_f1 = r_fill.run_restart_recovery(
        s_fill.query_account_snapshot(checkpoint_ns=T0_NS + 5_000)
    )
    assert rec_f1.late_fills_booked == 1
    assert rec_f1.duplicate_fills_skipped == 0
    assert r_fill.cash == s_fill.cash == Decimal("9049.8100")
    assert r_fill.positions["BTCUSDT"] == Decimal("0.010")
    assert r_fill.verify_ledger_conservation(now_ns=T0_NS + 5_500).conserved
    # Second restart + recovery skips fill as duplicate (exact once!)
    r_fill2 = ExecutionSafetyEngine.restore_from_jsonl(e_fill.config, p_fill)
    rec_f2 = r_fill2.run_restart_recovery(
        s_fill.query_account_snapshot(checkpoint_ns=T0_NS + 6_000)
    )
    assert rec_f2.late_fills_booked == 0
    assert rec_f2.duplicate_fills_skipped == 1
    assert r_fill2.cash == s_fill.cash
    assert len(r_fill2.ledger.fill_events) == 1

    # 4. EIO on fill fsync WITH failed rollback (r+b truncate also fails, leaving bytes on disk)
    # -> live engine still propagates OSError & HALTS; restart restores committed fill strictly once!
    p_rb = tmp_path / "eio_fill_failed_rollback.jsonl"
    e_rb, s_rb = _boot(jsonl_path=p_rb)
    adm_rb = e_rb.admit_and_reserve_order(
        signal=_sig("eio_fill_rb", risk_usdt=Decimal("250")),
        filter_spec=BTC_FLT,
        now_ns=T0_NS + 1_000,
    )
    assert adm_rb.admitted and adm_rb.client_order_id and adm_rb.order_request
    coid_rb = adm_rb.client_order_id
    e_rb.mark_submitted(coid_rb, submit_ns=T0_NS + 1_500)
    ack_rb = s_rb.submit_order(adm_rb.order_request)
    e_rb.on_order_ack(
        coid_rb, ack_ns=T0_NS + 2_000, exchange_event_ns=ack_rb["exchange_event_ns"]
    )
    real_fill_rb = s_rb.execute_fill(
        client_order_id=coid_rb,
        fill_ns=T0_NS + 3_500,
        fill_px=Decimal("95000"),
        fill_qty=Decimal("0.010"),
        liquidity_role=LiquidityRole.MAKER,
        arrival_mid=Decimal("95000"),
    )
    orig_open = Path.open

    def _fail_rollback_open(self_path: Path, *args, **kwargs):  # type: ignore[no-untyped-def]
        if self_path == p_rb and args and args[0] == "r+b":
            raise OSError(errno.EIO, "rollback truncate open failed")
        return orig_open(self_path, *args, **kwargs)

    with (
        patch.object(Path, "open", _fail_rollback_open),
        patch("os.fsync", side_effect=OSError(errno.EIO, "primary fill sync failure")),
        pytest.raises(OSError) as exc_rb,
    ):
        e_rb.on_fill(real_fill_rb)
    assert exc_rb.value.errno == errno.EIO
    assert e_rb.account_state == AccountState.HALTED
    assert e_rb.ledger.persistence_uncertain is True
    assert e_rb.ledger.persistence_error is not None
    assert "rollback_failed" in e_rb.ledger.persistence_error
    # Restart after disk recovers replays the committed fill strictly once (zero double-book!)
    r_rb = ExecutionSafetyEngine.restore_from_jsonl(e_rb.config, p_rb)
    assert r_rb.cash == s_rb.cash == Decimal("9049.8100")
    assert r_rb.positions["BTCUSDT"] == Decimal("0.010")
    rec_rb = r_rb.run_restart_recovery(s_rb.query_account_snapshot(checkpoint_ns=T0_NS + 5_000))
    assert rec_rb.late_fills_booked == 0
    assert rec_rb.duplicate_fills_skipped == 1
    assert len(r_rb.ledger.fill_events) == 1
    assert r_rb.verify_ledger_conservation(now_ns=T0_NS + 5_500).conserved

    # 5. EIO on run_restart_recovery ReconciliationEvent fsync -> MUST NOT enter READY!
    p_rec = tmp_path / "eio_recovery.jsonl"
    e_rec, s_rec = _boot(jsonl_path=p_rec)
    r_rec = ExecutionSafetyEngine.restore_from_jsonl(e_rec.config, p_rec)
    with (
        patch("os.fsync", side_effect=OSError(errno.EIO, "reconcile sync failure")),
        pytest.raises(OSError) as exc_rec,
    ):
        r_rec.run_restart_recovery(s_rec.query_account_snapshot(checkpoint_ns=T0_NS + 5_000))
    assert exc_rec.value.errno == errno.EIO
    assert r_rec.account_state == AccountState.HALTED
    assert r_rec.connection_known is False
    assert r_rec.unresolved_reconciliation is True
    assert r_rec.ledger.persistence_uncertain is True

    # 6. EIO on from_jsonl torn-tail truncate fsync -> propagates OSError cleanly
    p_torn = tmp_path / "eio_torn.jsonl"
    p_torn.write_bytes(p_rec.read_bytes() + b'{"event_stream":"order_events","truncated":true')
    with (
        patch("os.fsync", side_effect=OSError(errno.EIO, "torn truncate sync failure")),
        pytest.raises(OSError) as exc_torn,
    ):
        ExecutionEventLedger.from_jsonl(p_torn)
    assert exc_torn.value.errno == errno.EIO
