"""Deterministic offline unit, invariant, boundary, fault & paired replay tests for PKG-V21-EXEC-LAB."""

from __future__ import annotations

import ast
import hashlib
import json
import sys
from decimal import Decimal, localcontext
from pathlib import Path

import pytest
from quant_research.r22.exec_lab import (
    BTCUSDT_MIN_NOTIONAL_100_FIXTURE,
    DEV_CUTOFF_MS,
    PINNED_PROXY_TERMINAL_FILTERS,
    AccountState,
    AdmissionStatus,
    DataDomain,
    DomainAccessError,
    DualSinkExecutionLab,
    ExecutionDisabledError,
    ExecutionEventLedger,
    ExecutionSafetyEngine,
    ExecutionSinkKind,
    FilterResolutionError,
    FundingEvent,
    IntentKind,
    LiquidityRole,
    LiveExecutionSinkContract,
    LotFilterGrid,
    MakerOrderOutcome,
    MarkoutEvent,
    ObservedFillRecord,
    OrderState,
    OrderType,
    PairedPnLDecomposition,
    RejectCode,
    SafetyEngineConfig,
    SignalIntent,
    SizingConstraints,
    StateMachineViolationError,
    TimeInForce,
    TimeoutFallbackLeg,
    build_markout_event,
    build_offline_exchange_info_fixtures,
    build_synthetic_paired_demo_episodes,
    compute_adverse_selection_bps,
    compute_execution_lift,
    compute_maker_fill_metrics,
    compute_protective_gap_bps,
    compute_realized_slippage_bps,
    compute_timeout_cost_bps,
    compute_vwap,
    create_execution_sink,
    emit_paired_intent_bundle,
    evaluate_order_sizing,
    export_execution_event_schema,
    export_state_machine_contract,
    floor_qty_to_grid,
    intersect_lot_grids,
    make_client_order_id,
    parse_exchange_info_fixture,
    resolve_effective_filter,
    run_exec_lab_suite,
    run_small_account_feasibility_matrix,
    run_synthetic_fault_matrix,
    validate_data_domain,
)
from quant_research.r22.exec_lab.adapters import SyntheticLiveSink
from quant_research.r22.exec_lab.contracts import EXEC_DECIMAL_CONTEXT
from quant_research.r22.exec_lab.filters import SOL_TICK_T3_MS

EXEC_LAB_DIR = Path(__file__).resolve().parents[1] / "src" / "quant_research" / "r22" / "exec_lab"
T0_MS = 1_735_689_600_000  # 2025-01-01T00:00:00Z
T0_NS = T0_MS * 1_000_000


def _sample_signal(
    signal_id: str = "sig_001",
    *,
    symbol: str = "BTCUSDT",
    side: int = 1,
    ref_px: Decimal = Decimal("95000"),
    stop_px: Decimal = Decimal("92406.5"),
    risk_usdt: Decimal = Decimal("175"),
    intent_kind: IntentKind = IntentKind.ENTRY,
    reduce_only: bool = False,
    target_qty: Decimal | None = None,
    domain: DataDomain = DataDomain.SYNTHETIC_EXECUTION,
    origin_ms: int = T0_MS,
) -> SignalIntent:
    qty = (
        target_qty
        if target_qty is not None
        else (risk_usdt / abs(ref_px - stop_px) if stop_px > 0 else Decimal("0.01"))
    )
    return SignalIntent(
        strategy_hash="strat_v21_test",
        signal_id=signal_id,
        symbol=symbol,
        side=side,
        origin_ms=origin_ms,
        feature_asof_ms=origin_ms,
        decision_reference_px=ref_px,
        decision_mid=ref_px,
        decision_mark=ref_px,
        requested_risk_usdt=risk_usdt if intent_kind == IntentKind.ENTRY else Decimal("0"),
        target_qty=qty,
        stop_px=stop_px,
        exit_policy_id="X3_PROT@72H",
        sizing_policy_hash="sizing_v21_test",
        intent_kind=intent_kind,
        order_type=(
            OrderType.STOP_MARKET
            if intent_kind == IntentKind.PROTECTIVE_STOP
            else OrderType.LIMIT_POST_ONLY
        ),
        tif=TimeInForce.GTC if intent_kind == IntentKind.PROTECTIVE_STOP else TimeInForce.GTX,
        reduce_only=reduce_only,
        data_domain=domain,
    )


def _boot_ready_engine(
    *,
    initial_cash: Decimal = Decimal("10000"),
    jsonl_path: Path | None = None,
) -> tuple[ExecutionSafetyEngine, SyntheticLiveSink]:
    sink = SyntheticLiveSink(initial_cash=initial_cash)
    ledger = ExecutionEventLedger(jsonl_path=jsonl_path)
    eng = ExecutionSafetyEngine(
        SafetyEngineConfig(
            run_id="unit_test_run",
            sink=ExecutionSinkKind.SYNTHETIC_LIVE,
            initial_cash=initial_cash,
            strategy_hash="strat_v21_test",
            config_hash="cfg_v21_test",
        ),
        ledger=ledger,
    )
    res = eng.bootstrap_and_reconcile(
        checkpoint_ns=T0_NS,
        observed_snapshot=sink.query_account_snapshot(checkpoint_ns=T0_NS),
    )
    assert res.zero_diff and res.final_account_state == AccountState.READY
    return eng, sink


# ---------------------------------------------------------------------------
# 1. Pure-Stdlib Core Purity & Zero Network/Exchange Code Guard
# ---------------------------------------------------------------------------


def test_core_modules_are_100pct_pure_stdlib_and_zero_network() -> None:
    forbidden_network_crypto = {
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
    stdlib = set(sys.stdlib_module_names)
    for mod_name in ("contracts.py", "filters.py", "ledger.py", "state_machine.py"):
        tree = ast.parse((EXEC_LAB_DIR / mod_name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top in stdlib, f"{mod_name} imports non-stdlib module {top!r}"
                    assert top not in forbidden_network_crypto, (
                        f"{mod_name} imports forbidden {top!r}"
                    )
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    # Relative import strictly within exec_lab sibling modules
                    assert node.level == 1, f"{mod_name} must not reach outside exec_lab"
                elif node.module is not None:
                    top = node.module.split(".")[0]
                    assert top in stdlib, f"{mod_name} imports non-stdlib module {top!r}"
                    assert top not in forbidden_network_crypto, (
                        f"{mod_name} imports forbidden {top!r}"
                    )


# ---------------------------------------------------------------------------
# 2. Spec 3.1: Atomic Pairing, DataDomain Segregation & EXEC-10 LIVE Refusal
# ---------------------------------------------------------------------------


def test_atomic_intent_pairing_and_domain_guards() -> None:
    sig = _sample_signal("sig_pair_01", domain=DataDomain.DEV_REPLAY, origin_ms=DEV_CUTOFF_MS - 1)
    bundle = emit_paired_intent_bundle(sig, child_seq=0)

    assert bundle.pair_id == bundle.synthetic_live_plan.pair_id == bundle.shadow_plan.pair_id
    assert bundle.signal_id == bundle.synthetic_live_plan.signal_id == bundle.shadow_plan.signal_id
    assert bundle.synthetic_live_plan.sink == ExecutionSinkKind.SYNTHETIC_LIVE
    assert bundle.shadow_plan.sink == ExecutionSinkKind.SHADOW_SIM
    assert bundle.synthetic_live_plan.intent_id != bundle.shadow_plan.intent_id
    assert bundle.synthetic_live_plan.client_order_id != bundle.shadow_plan.client_order_id
    assert len(bundle.synthetic_live_plan.client_order_id) == 30
    assert len(bundle.shadow_plan.client_order_id) == 30

    # DEV_REPLAY rejects Holdout cutoff >= 1777593600000
    with pytest.raises(DomainAccessError):
        validate_data_domain(DataDomain.DEV_REPLAY, available_ms=DEV_CUTOFF_MS)
    with pytest.raises(DomainAccessError):
        validate_data_domain(DataDomain.DEV_REPLAY, available_ms=DEV_CUTOFF_MS + 60_000)

    # SEALED_HOLDOUT always fails closed
    with pytest.raises(DomainAccessError):
        validate_data_domain(DataDomain.SEALED_HOLDOUT)

    # FORWARD_EXECUTION rejects historical DEV/Holdout backfill
    with pytest.raises(DomainAccessError):
        validate_data_domain(
            DataDomain.FORWARD_EXECUTION,
            available_ms=T0_MS,
            is_historical_backfill=True,
        )
    with pytest.raises(DomainAccessError):
        validate_data_domain(
            DataDomain.FORWARD_EXECUTION,
            available_ms=DEV_CUTOFF_MS - 1,
            is_historical_backfill=False,
        )


def test_exec10_live_sink_non_instantiable_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TRADE_MODE", "DISABLED")
    with pytest.raises(ExecutionDisabledError) as exc_info:
        LiveExecutionSinkContract()  # type: ignore[abstract]
    assert isinstance(exc_info.value, RuntimeError)

    with pytest.raises(ExecutionDisabledError):
        create_execution_sink(ExecutionSinkKind.LIVE, initial_cash=Decimal("1000"))

    with pytest.raises(ExecutionDisabledError):
        SafetyEngineConfig(
            run_id="bad_live",
            sink=ExecutionSinkKind.LIVE,
            initial_cash=Decimal("1000"),
            strategy_hash="s",
            config_hash="c",
        )

    # Even if TRADE_MODE=ENABLED is forced in env, offline contract STILL refuses live instantiation
    monkeypatch.setenv("TRADE_MODE", "ENABLED")
    with pytest.raises(ExecutionDisabledError):
        LiveExecutionSinkContract(trade_mode="ENABLED")  # type: ignore[abstract]
    with pytest.raises(ExecutionDisabledError):
        create_execution_sink(
            ExecutionSinkKind.LIVE, initial_cash=Decimal("1000"), trade_mode="ENABLED"
        )

    # Offline instantiable sinks work cleanly under TRADE_MODE=DISABLED
    monkeypatch.setenv("TRADE_MODE", "DISABLED")
    for kind in (
        ExecutionSinkKind.OFFLINE_REPLAY,
        ExecutionSinkKind.SYNTHETIC_LIVE,
        ExecutionSinkKind.SHADOW_SIM,
    ):
        sink = create_execution_sink(kind, initial_cash=Decimal("500"))
        assert sink.sink_kind == kind


# ---------------------------------------------------------------------------
# 3. Spec 3.2: 6-Table Event Schema, JSONL Durability, Markout & Funding Causality
# ---------------------------------------------------------------------------


def test_spec32_six_event_tables_exact_fields_and_jsonl_roundtrip(tmp_path: Path) -> None:
    schema = export_execution_event_schema()
    assert set(schema["tables"]) == {
        "intent_events",
        "order_events",
        "fill_events",
        "markout_events",
        "funding_events",
        "reconciliation_events",
    }
    intent_fields = {f["name"] for f in schema["tables"]["intent_events"]["fields"]}
    assert {
        "run_id",
        "strategy_hash",
        "config_hash",
        "signal_id",
        "pair_id",
        "parent_intent_id",
        "intent_id",
        "sink",
        "symbol",
        "side",
        "intent_kind",
        "origin_ms",
        "decision_ns",
        "feature_asof_ms",
        "decision_bid",
        "decision_ask",
        "decision_mid",
        "decision_mark",
        "pre_nav",
        "requested_risk",
        "granted_risk",
        "raw_qty",
        "rounded_qty",
        "expected_notional",
        "stop_px",
        "order_type",
        "tif",
        "reduce_only",
        "filter_version",
        "term_basis",
        "admission_status",
        "reject_code",
    }.issubset(intent_fields)

    order_fields = {f["name"] for f in schema["tables"]["order_events"]["fields"]}
    assert {
        "event_id",
        "intent_id",
        "client_order_id",
        "child_seq",
        "event_seq",
        "event_type",
        "order_state",
        "local_monotonic_ns",
        "local_utc_ns",
        "exchange_event_ns",
        "submit_ns",
        "ack_ns",
        "cancel_request_ns",
        "cancel_ack_ns",
        "order_px",
        "original_qty",
        "remaining_qty",
        "cumulative_filled_qty",
        "post_only",
        "reduce_only",
        "ttl_ms",
        "fallback_reason",
        "retry_count",
        "clock_uncertainty_ms",
        "connection_epoch",
        "replaces_order_id",
    }.issubset(order_fields)

    fill_fields = {f["name"] for f in schema["tables"]["fill_events"]["fields"]}
    assert {
        "fill_id",
        "intent_id",
        "client_order_id",
        "pair_id",
        "fill_ns",
        "fill_px",
        "fill_qty",
        "aggressor_side",
        "liquidity_role",
        "fee_amount",
        "fee_asset",
        "fee_usdt",
        "arrival_mid",
        "pre_fill_mid",
        "bid_px",
        "ask_px",
        "bid_depth",
        "ask_depth",
        "reference_px",
        "shadow_fill_px",
        "slippage_bps",
        "protective_gap_bps",
        "remaining_position_qty",
        "protection_covered_qty",
    }.issubset(fill_fields)

    # JSONL roundtrip & exact SHA-256 preservation
    jsonl_path = tmp_path / "ledger.jsonl"
    eng, sink = _boot_ready_engine(jsonl_path=jsonl_path)
    sig = _sample_signal("sig_jsonl_01")
    adm = eng.admit_and_reserve_order(
        signal=sig, filter_spec=PINNED_PROXY_TERMINAL_FILTERS["BTCUSDT"], now_ns=T0_NS + 1_000
    )
    assert adm.admitted and adm.client_order_id and adm.order_request
    eng.mark_submitted(adm.client_order_id, submit_ns=T0_NS + 2_000)
    ack = sink.submit_order(adm.order_request)
    eng.on_order_ack(
        adm.client_order_id, ack_ns=T0_NS + 10_000, exchange_event_ns=ack["exchange_event_ns"]
    )
    fill = sink.execute_fill(
        client_order_id=adm.client_order_id,
        fill_ns=T0_NS + 20_000,
        fill_px=Decimal("95000"),
        fill_qty=adm.order_request.qty,
        liquidity_role=LiquidityRole.MAKER,
        arrival_mid=Decimal("95000"),
    )
    eng.on_fill(fill)

    reloaded = ExecutionEventLedger.from_jsonl(jsonl_path)
    assert reloaded.digest() == eng.ledger.digest()
    assert reloaded.verify_lineage().lineage_complete


def test_markout_staleness_non_interpolation_and_funding_causality() -> None:
    # Tick quote within <= 1s staleness -> valid=True
    mo_ok = build_markout_event(
        fill_id="f1",
        fill_ns=T0_NS,
        fill_px=Decimal("1000"),
        side=1,
        horizon_ms=60_000,
        source="TICK_QUOTE",
        observation_ns=T0_NS + 60_000 * 1_000_000 + 1_000 * 1_000_000,  # exact 1000ms
        mid_px=Decimal("999"),
        mark_px=Decimal("999"),
    )
    assert mo_ok.valid
    assert mo_ok.observation_age_ms == 1_000
    assert mo_ok.signed_markout_bps == Decimal("-10")
    assert mo_ok.adverse_selection_bps == Decimal("10")

    # Tick quote stale (> 1000ms) -> valid=False and bps=None
    mo_stale = build_markout_event(
        fill_id="f1",
        fill_ns=T0_NS,
        fill_px=Decimal("1000"),
        side=1,
        horizon_ms=60_000,
        source="TICK_QUOTE",
        observation_ns=T0_NS + 60_000 * 1_000_000 + 1_001 * 1_000_000,  # 1001ms > 1s
        mid_px=Decimal("999"),
    )
    assert not mo_stale.valid
    assert mo_stale.signed_markout_bps is None
    assert mo_stale.adverse_selection_bps is None

    # 5m bar sub-bar 60s horizon -> NEVER interpolate, keep None & valid=False
    mo_5m_sub = build_markout_event(
        fill_id="f1",
        fill_ns=T0_NS,
        fill_px=Decimal("1000"),
        side=1,
        horizon_ms=60_000,
        source="BAR_5M",
        observation_ns=T0_NS + 60_000 * 1_000_000,
        mid_px=Decimal("999"),
    )
    assert not mo_5m_sub.valid
    assert mo_5m_sub.mid_px is None
    assert mo_5m_sub.signed_markout_bps is None
    assert mo_5m_sub.adverse_selection_bps is None

    # Direct construction of valid 5m sub-bar MarkoutEvent fails closed
    with pytest.raises(ValueError):
        MarkoutEvent(
            fill_id="f1",
            horizon_ms=60_000,
            target_ns=T0_NS + 60_000 * 1_000_000,
            observation_ns=T0_NS + 60_000 * 1_000_000,
            mid_px=Decimal("1000"),
            mark_px=Decimal("1000"),
            signed_markout_bps=Decimal("0"),
            adverse_selection_bps=Decimal("0"),
            source="BAR_5M",
            observation_age_ms=0,
            valid=True,
        )

    # FundingEvent rejects lookahead mark_available_ns > settlement_ns
    with pytest.raises(ValueError):
        FundingEvent(
            settlement_id="fun_bad",
            symbol="BTCUSDT",
            settlement_ns=T0_NS,
            signed_position_qty=Decimal("0.1"),
            funding_rate=Decimal("0.0001"),
            mark_px=Decimal("95000"),
            mark_available_ns=T0_NS + 1,
            expected_funding=Decimal("-0.95"),
            observed_funding=Decimal("-0.95"),
            funding_delta=Decimal("0"),
        )


# ---------------------------------------------------------------------------
# 4. Spec 3.3: Unified Execution-Quality Math & Zero Double-Counting
# ---------------------------------------------------------------------------


def test_spec33_execution_quality_math_exact_decimal() -> None:
    vwap = compute_vwap([(Decimal("100"), Decimal("2")), (Decimal("103"), Decimal("1"))])
    assert vwap == Decimal("101")
    # Buy at 101 vs P0=100 -> +100 bps cost
    assert compute_realized_slippage_bps(1, vwap, Decimal("100")) == Decimal("100")
    # Sell at 99 vs P0=100 -> +100 bps cost
    assert compute_realized_slippage_bps(-1, Decimal("99"), Decimal("100")) == Decimal("100")

    # Maker fill metrics
    m = compute_maker_fill_metrics(
        [
            MakerOrderOutcome(Decimal("10"), Decimal("10"), Decimal("100")),
            MakerOrderOutcome(
                Decimal("10"), Decimal("4"), Decimal("100"), timed_out_to_fallback=True
            ),
            MakerOrderOutcome(
                Decimal("20"),
                Decimal("0"),
                Decimal("100"),
                rejected_post_only=True,
                timed_out_to_fallback=True,
            ),
            MakerOrderOutcome(Decimal("10"), Decimal("10"), Decimal("200")),
        ]
    )
    assert m.count_full_fill_rate == Decimal("0.5")
    assert m.qty_weighted_maker_fill_rate == Decimal("24") / Decimal("50")
    with localcontext(EXEC_DECIMAL_CONTEXT):
        assert m.notional_weighted_maker_fill_rate == Decimal("3400") / Decimal("6000")
    assert m.reject_rate == Decimal("0.25")
    assert m.partial_fill_rate == Decimal("0.25")
    assert m.timeout_fallback_rate == Decimal("0.5")

    # Post-fill adverse selection: Buy @ 100, Mid drops to 99.5 -> AS = +50 bps
    assert compute_adverse_selection_bps(1, Decimal("100"), Decimal("99.5")) == Decimal("50")
    # Sell @ 100, Mid rises to 100.5 -> AS = +50 bps
    assert compute_adverse_selection_bps(-1, Decimal("100"), Decimal("100.5")) == Decimal("50")

    # Timeout cost: 1e4 * (Q_fb * d * (P_fb - P_0) + Fee_fb) / sum(Q_req * P_0)
    tc = compute_timeout_cost_bps(
        [TimeoutFallbackLeg(Decimal("1"), 1, Decimal("101"), Decimal("100"), Decimal("0.5"))],
        total_requested_notional=Decimal("1000"),
    )
    assert tc == Decimal("15")  # 1e4 * (1 + 0.5) / 1000 = 15 bps

    # Protective gap: Long stop exit (d=-1) fills at 99 vs shadow 100 -> +100 bps cost
    assert compute_protective_gap_bps(-1, Decimal("99"), Decimal("100")) == Decimal("100")
    # Short stop exit (d=+1) fills at 101 vs shadow 100 -> +100 bps cost
    assert compute_protective_gap_bps(1, Decimal("101"), Decimal("100")) == Decimal("100")

    # ExecutionLift = PnL_obs - PnL_shadow (AS diagnostic NEVER double-counted into PnL!)
    obs_a = PairedPnLDecomposition(
        pair_id="pair_1",
        sink="SYNTHETIC_LIVE",
        gross_price_pnl_usdt=Decimal("120"),
        fees_usdt=Decimal("4"),
        funding_usdt=Decimal("-1"),
        adverse_selection_diagnostic_bps=Decimal("5"),
    )
    obs_b = PairedPnLDecomposition(
        pair_id="pair_1",
        sink="SYNTHETIC_LIVE",
        gross_price_pnl_usdt=Decimal("120"),
        fees_usdt=Decimal("4"),
        funding_usdt=Decimal("-1"),
        adverse_selection_diagnostic_bps=Decimal("500"),
    )
    shd = PairedPnLDecomposition(
        pair_id="pair_1",
        sink="SHADOW_SIM",
        gross_price_pnl_usdt=Decimal("110"),
        fees_usdt=Decimal("10"),
        funding_usdt=Decimal("-1"),
    )
    lift_a = compute_execution_lift(obs_a, shd)
    lift_b = compute_execution_lift(obs_b, shd)
    assert lift_a.observed_net_pnl_usdt == Decimal("115")
    assert lift_a.shadow_net_pnl_usdt == Decimal("99")
    assert lift_a.execution_lift_usdt == Decimal("16")
    assert lift_a.execution_lift_usdt == lift_b.execution_lift_usdt
    assert lift_a.double_count_guard_passed


# ---------------------------------------------------------------------------
# 5. Spec 3.5: Filters, LOT_SIZE ∩ MARKET_LOT_SIZE, Ordered Rejects & Matrix
# ---------------------------------------------------------------------------


def test_filter_intersection_offset_grids_and_historical_sol_no_leak() -> None:
    fixtures = build_offline_exchange_info_fixtures()

    # Standard Core-3 exchangeInfo fixture
    std = parse_exchange_info_fixture(fixtures["standard_core3_proxy"], snapshot_ms=T0_MS)
    assert std["BTCUSDT"].lot_step == Decimal("0.001")
    assert std["BTCUSDT"].max_qty == Decimal("120")  # min(1000, 120)
    assert std["BTCUSDT"].min_notional == Decimal("50")

    # Dual filter different step sizes: 0.002 ∩ 0.003 -> LCM 0.006
    diff_steps = parse_exchange_info_fixture(
        fixtures["dual_filter_different_steps"], snapshot_ms=T0_MS
    )["BTCUSDT"]
    assert diff_steps.min_qty == Decimal("0.006")
    assert diff_steps.lot_step == Decimal("0.006")
    assert diff_steps.max_qty == Decimal("49.998")

    # Offset-grid intersection: (0.003 + 0.004k) ∩ (0.001 + 0.006m) -> 0.007 + 0.012n
    g1 = LotFilterGrid(Decimal("0.003"), Decimal("1.003"), Decimal("0.004"))
    g2 = LotFilterGrid(Decimal("0.001"), Decimal("0.505"), Decimal("0.006"))
    inter = intersect_lot_grids(g1, g2)
    assert inter == LotFilterGrid(Decimal("0.007"), Decimal("0.499"), Decimal("0.012"))
    for k in range(5):
        q = inter.min_qty + k * inter.step_size
        assert g1.contains(q) and g2.contains(q)
    assert floor_qty_to_grid(Decimal("0.025"), inter) == Decimal("0.019")
    assert floor_qty_to_grid(Decimal("0.0069"), inter) == Decimal("0")

    # Incompatible offset grids fail closed
    with pytest.raises(FilterResolutionError):
        parse_exchange_info_fixture(
            fixtures["dual_filter_offset_grid_incompatible"], snapshot_ms=T0_MS
        )

    # Missing MARKET_LOT_SIZE fails closed
    bad_payload = {
        "symbols": [
            {
                "symbol": "BTCUSDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.10"},
                    {
                        "filterType": "LOT_SIZE",
                        "minQty": "0.001",
                        "maxQty": "10",
                        "stepSize": "0.001",
                    },
                    {"filterType": "MIN_NOTIONAL", "notional": "50"},
                ],
            }
        ]
    }
    with pytest.raises(FilterResolutionError):
        parse_exchange_info_fixture(bad_payload, snapshot_ms=T0_MS)

    # Historical SOL effective-dated resolution NEVER leaks 2025-12 0.01 tick backward
    sol_before = resolve_effective_filter("SOLUSDT", SOL_TICK_T3_MS - 1)
    sol_at = resolve_effective_filter("SOLUSDT", SOL_TICK_T3_MS)
    assert sol_before is not None and sol_before.tick_size == Decimal("0.001")
    assert sol_at is not None and sol_at.tick_size == Decimal("0.01")


def test_spec35_ordered_reject_codes_and_exact_boundaries() -> None:
    btc_50 = PINNED_PROXY_TERMINAL_FILTERS["BTCUSDT"]
    btc_100 = BTCUSDT_MIN_NOTIONAL_100_FIXTURE

    # 1. FILTER_UNAVAILABLE
    r1 = evaluate_order_sizing(
        symbol="BTCUSDT",
        side=1,
        nav=Decimal("500"),
        reference_px=Decimal("95000"),
        stop_px=Decimal("92500"),
        requested_risk_usdt=Decimal("8.75"),
        filter_spec=None,
    )
    assert r1.reject_code == RejectCode.FILTER_UNAVAILABLE

    # 2. INVALID_STOP (long stop above ref)
    r2 = evaluate_order_sizing(
        symbol="BTCUSDT",
        side=1,
        nav=Decimal("500"),
        reference_px=Decimal("95000"),
        stop_px=Decimal("96000"),
        requested_risk_usdt=Decimal("8.75"),
        filter_spec=btc_50,
    )
    assert r2.reject_code == RejectCode.INVALID_STOP

    # 3. BELOW_MIN_QTY (min_qty - 1 lot / below 0.001 NEVER rounds up)
    r3 = evaluate_order_sizing(
        symbol="BTCUSDT",
        side=1,
        nav=Decimal("70"),
        reference_px=Decimal("95000"),
        stop_px=Decimal("92406.5"),
        requested_risk_usdt=Decimal("1.75"),
        filter_spec=btc_50,
    )
    assert r3.reject_code == RejectCode.BELOW_MIN_QTY
    assert r3.rounded_qty == Decimal("0")

    # 4. BELOW_MIN_NOTIONAL (BTC $95k with minNotional=100, q=0.001 -> notional $95 < $100)
    r4 = evaluate_order_sizing(
        symbol="BTCUSDT",
        side=1,
        nav=Decimal("200"),
        reference_px=Decimal("95000"),
        stop_px=Decimal("92406.5"),
        requested_risk_usdt=Decimal("3.50"),
        filter_spec=btc_100,
    )
    assert r4.reject_code == RejectCode.BELOW_MIN_NOTIONAL

    # 5. RISK_BREACH (Sleeve A gross cap 7.5% exceeded)
    r5 = evaluate_order_sizing(
        symbol="BTCUSDT",
        side=1,
        nav=Decimal("1000"),
        reference_px=Decimal("95000"),
        stop_px=Decimal("92406.5"),
        requested_risk_usdt=Decimal("25"),
        filter_spec=btc_50,
        constraints=SizingConstraints(held_sleeve_a_risk_usdt=Decimal("65")),
    )
    assert r5.reject_code == RejectCode.RISK_BREACH

    # 6. LEVERAGE_BREACH (held + new notional / NAV > 5x)
    r6 = evaluate_order_sizing(
        symbol="BTCUSDT",
        side=1,
        nav=Decimal("1000"),
        reference_px=Decimal("95000"),
        stop_px=Decimal("94500"),
        requested_risk_usdt=Decimal("25"),
        filter_spec=btc_50,
        constraints=SizingConstraints(held_notional_usdt=Decimal("1000")),
    )
    assert r6.reject_code == RejectCode.LEVERAGE_BREACH

    # 7. MARGIN_REJECT (insufficient available margin despite leverage <= 5x)
    r7 = evaluate_order_sizing(
        symbol="BTCUSDT",
        side=1,
        nav=Decimal("1000"),
        reference_px=Decimal("95000"),
        stop_px=Decimal("92406.5"),
        requested_risk_usdt=Decimal("17.5"),
        filter_spec=btc_50,
        constraints=SizingConstraints(held_margin_used_usdt=Decimal("980")),
    )
    assert r7.reject_code == RejectCode.MARGIN_REJECT

    # 8. LOT_DISTORTION_REJECT: exact 25.00% PASS vs 25.01% REJECT
    pass_25 = evaluate_order_sizing(
        symbol="BTCUSDT",
        side=1,
        nav=Decimal("500"),
        reference_px=Decimal("60000"),
        stop_px=Decimal("57000"),  # U=3000, B=4 -> q=0.001, dist = 1 - 3/4 = 0.25
        requested_risk_usdt=Decimal("4"),
        filter_spec=btc_50,
    )
    assert pass_25.admission_status == AdmissionStatus.ADMITTED
    assert pass_25.lot_distortion == Decimal("0.25")

    rej_2501 = evaluate_order_sizing(
        symbol="BTCUSDT",
        side=1,
        nav=Decimal("500"),
        reference_px=Decimal("60000"),
        stop_px=Decimal("57000.4"),  # U=2999.6, B=4 -> q=0.001, dist = 0.2501 > 0.25
        requested_risk_usdt=Decimal("4"),
        filter_spec=btc_50,
    )
    assert rej_2501.admission_status == AdmissionStatus.REJECTED
    assert rej_2501.reject_code == RejectCode.LOT_DISTORTION_REJECT
    assert rej_2501.lot_distortion == Decimal("0.2501")

    # Full small-account feasibility matrix passes all boundary assertions
    matrix = run_small_account_feasibility_matrix()
    assert matrix["all_boundary_checks_passed"]
    tiers_present = {r["nav_usdt"] for r in matrix["small_account_feasibility_matrix"]}
    assert {"70", "200", "500", "800", "1000", "2000"}.issubset(tiers_present)


# ---------------------------------------------------------------------------
# 6. Spec 3.4: State Machine, EXEC-01..EXEC-10, Kill Switches & Rollover
# ---------------------------------------------------------------------------


def test_exec01_retry_reuses_id_and_exec02_requires_reserved() -> None:
    eng, sink = _boot_ready_engine()
    btc_flt = PINNED_PROXY_TERMINAL_FILTERS["BTCUSDT"]
    sig = _sample_signal("sig_retry_01")

    # EXEC-02: Submitting unpersisted order fails closed
    with pytest.raises(StateMachineViolationError):
        eng.mark_submitted("nonexistent_order_id", submit_ns=T0_NS + 500)

    adm = eng.admit_and_reserve_order(signal=sig, filter_spec=btc_flt, now_ns=T0_NS + 1_000)
    assert adm.admitted and adm.client_order_id and adm.order_request
    coid = adm.client_order_id
    expected_coid = make_client_order_id(
        sig.strategy_hash, sig.signal_id, ExecutionSinkKind.SYNTHETIC_LIVE, IntentKind.ENTRY, 0
    )
    assert coid == expected_coid

    # Retry before ACK reuses exact client_order_id & increments retry_count
    ev1 = eng.mark_submitted(coid, submit_ns=T0_NS + 2_000, is_retry=False)
    ev2 = eng.mark_submitted(coid, submit_ns=T0_NS + 3_000, is_retry=True)
    assert ev1.client_order_id == ev2.client_order_id == coid
    assert ev2.retry_count == 1

    # Reject then replace -> increments child_seq & logs replaces_order_id
    rej = sink.submit_order(adm.order_request, reject_reason="GTX_REJECT")
    eng.on_order_reject(
        coid,
        event_ns=T0_NS + 4_000,
        reason="GTX_REJECT",
        exchange_event_ns=rej["exchange_event_ns"],
    )
    adm2 = eng.admit_and_reserve_order(
        signal=sig,
        filter_spec=btc_flt,
        now_ns=T0_NS + 5_000,
        child_seq=1,
        replaces_order_id=coid,
    )
    assert adm2.admitted and adm2.client_order_id is not None
    assert adm2.client_order_id != coid
    assert eng.orders[adm2.client_order_id].replaces_order_id == coid
    assert any(
        oe.client_order_id == adm2.client_order_id and oe.replaces_order_id == coid
        for oe in eng.ledger.order_events
    )


def test_kill_switches_external_cashflow_adjustment_and_sustained_mtm() -> None:
    eng, sink = _boot_ready_engine(initial_cash=Decimal("10000"))
    btc_flt = PINNED_PROXY_TERMINAL_FILTERS["BTCUSDT"]
    sig = _sample_signal("sig_ks_01", risk_usdt=Decimal("250"))
    adm = eng.admit_and_reserve_order(signal=sig, filter_spec=btc_flt, now_ns=T0_NS + 1_000)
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
    # Confirm protective stop
    p_sig = _sample_signal(
        "sig_ks_01",
        side=-1,
        intent_kind=IntentKind.PROTECTIVE_STOP,
        reduce_only=True,
        target_qty=adm.order_request.qty,
    )
    p_adm = eng.admit_and_reserve_order(signal=p_sig, filter_spec=btc_flt, now_ns=T0_NS + 5_000)
    assert p_adm.admitted and p_adm.client_order_id and p_adm.order_request
    eng.mark_submitted(p_adm.client_order_id, submit_ns=T0_NS + 6_000)
    p_ack = sink.submit_order(p_adm.order_request)
    eng.on_order_ack(
        p_adm.client_order_id, ack_ns=T0_NS + 7_000, exchange_event_ns=p_ack["exchange_event_ns"]
    )

    # External deposit (+$500) must NOT mask a real >= 3.5% trading loss!
    eng.cash += Decimal("500")
    eng.external_cashflows_total += Decimal("500")
    eng.external_cashflows_today += Decimal("500")
    ks = eng.evaluate_kill_switches(marks={"BTCUSDT": Decimal("91000")}, now_ns=T0_NS + 10_000)
    assert "DAILY_LOSS_LIMIT_3_5PCT" in ks
    assert eng.account_state == AccountState.REDUCE_ONLY

    # Sustained MTM cap breach (2 consecutive checkpoints) triggers REDUCE_ONLY + reduce intent
    eng2, _sink2 = _boot_ready_engine(initial_cash=Decimal("1000"))
    eng2.positions["BTCUSDT"] = Decimal("0.060")  # at $95k = $5,700 -> 5.7x > 5x cap
    eng2.position_unit_risk["BTCUSDT"] = Decimal("100")
    eng2.cash = Decimal("1000") - Decimal("0.060") * Decimal("95000")
    eng2.total_signed_trade_cashflow = -Decimal("0.060") * Decimal("95000")
    eng2.account_state = AccountState.ACTIVE
    # Inject confirmed stop so uncovered protection doesn't trigger early
    ks_mtm_1 = eng2.evaluate_kill_switches(
        marks={"BTCUSDT": Decimal("95000")}, now_ns=T0_NS + 20_000
    )
    assert "SUSTAINED_MTM_CAP_BREACH" not in ks_mtm_1  # 1st checkpoint not yet sustained
    ks_mtm_2 = eng2.evaluate_kill_switches(
        marks={"BTCUSDT": Decimal("95000")}, now_ns=T0_NS + 30_000
    )
    assert "SUSTAINED_MTM_CAP_BREACH" in ks_mtm_2
    assert eng2.account_state == AccountState.REDUCE_ONLY


def test_state_machine_contract_export() -> None:
    contract = export_state_machine_contract()
    assert contract["trade_mode_default"] == "DISABLED"
    assert len(contract["invariants"]) == 10
    assert len(contract["recovery_sequence_exec08"]) == 7
    assert contract["kill_switches"]["daily_loss_limit_utc"]["threshold_fraction"] == "0.035"


def test_exec04_cancel_pending_blocks_competing_order_until_cancel_ack() -> None:
    eng, sink = _boot_ready_engine(initial_cash=Decimal("1000"))
    btc_flt = PINNED_PROXY_TERMINAL_FILTERS["BTCUSDT"]
    # Reserve 6.5% Sleeve A risk (out of 7.5% Sleeve A gross cap)
    s1 = _sample_signal("sig_cpen_1", risk_usdt=Decimal("65"))
    a1 = eng.admit_and_reserve_order(signal=s1, filter_spec=btc_flt, now_ns=T0_NS + 1_000)
    assert a1.admitted and a1.client_order_id and a1.order_request
    eng.mark_submitted(a1.client_order_id, submit_ns=T0_NS + 2_000)
    ack = sink.submit_order(a1.order_request)
    eng.on_order_ack(
        a1.client_order_id, ack_ns=T0_NS + 3_000, exchange_event_ns=ack["exchange_event_ns"]
    )
    eng.request_cancel(a1.client_order_id, cancel_request_ns=T0_NS + 4_000)
    assert eng.orders[a1.client_order_id].state == OrderState.CANCEL_PENDING

    # Competing ETH order requesting 2.5% risk -> 6.5% + 2.5% = 9.0% > 7.5% cap -> RISK_BREACH!
    s2 = _sample_signal(
        "sig_cpen_2",
        symbol="ETHUSDT",
        ref_px=Decimal("2800"),
        stop_px=Decimal("2720"),
        risk_usdt=Decimal("25"),
    )
    a2_blocked = eng.admit_and_reserve_order(
        signal=s2,
        filter_spec=PINNED_PROXY_TERMINAL_FILTERS["ETHUSDT"],
        now_ns=T0_NS + 5_000,
    )
    assert not a2_blocked.admitted
    assert a2_blocked.reject_code == RejectCode.RISK_BREACH

    # After CANCEL_ACK releases the reservation, a fresh ETH signal succeeds
    c_ack = sink.cancel_order(a1.client_order_id, cancel_ns=T0_NS + 6_000)
    eng.on_cancel_ack(
        a1.client_order_id,
        cancel_ack_ns=T0_NS + 7_000,
        exchange_event_ns=c_ack["exchange_event_ns"],
    )
    s3 = _sample_signal(
        "sig_cpen_3",
        symbol="ETHUSDT",
        ref_px=Decimal("2800"),
        stop_px=Decimal("2720"),
        risk_usdt=Decimal("25"),
    )
    a3_ok = eng.admit_and_reserve_order(
        signal=s3,
        filter_spec=PINNED_PROXY_TERMINAL_FILTERS["ETHUSDT"],
        now_ns=T0_NS + 8_000,
    )
    assert a3_ok.admitted


def test_exec06_reduce_only_cannot_flip_position_and_halts_on_corrupted_fill() -> None:
    eng, sink = _boot_ready_engine(initial_cash=Decimal("10000"))
    btc_flt = PINNED_PROXY_TERMINAL_FILTERS["BTCUSDT"]
    s1 = _sample_signal("sig_ro_open", risk_usdt=Decimal("175"))
    a1 = eng.admit_and_reserve_order(signal=s1, filter_spec=btc_flt, now_ns=T0_NS + 1_000)
    assert a1.admitted and a1.client_order_id and a1.order_request
    eng.mark_submitted(a1.client_order_id, submit_ns=T0_NS + 2_000)
    ack = sink.submit_order(a1.order_request)
    eng.on_order_ack(
        a1.client_order_id, ack_ns=T0_NS + 3_000, exchange_event_ns=ack["exchange_event_ns"]
    )
    f1 = sink.execute_fill(
        client_order_id=a1.client_order_id,
        fill_ns=T0_NS + 4_000,
        fill_px=Decimal("95000"),
        fill_qty=a1.order_request.qty,
        liquidity_role=LiquidityRole.MAKER,
        arrival_mid=Decimal("95000"),
    )
    eng.on_fill(f1)
    pos_qty = eng.positions["BTCUSDT"]

    # Wrong side (same side +1) rejected
    bad_side = eng.admit_and_reserve_order(
        signal=_sample_signal(
            "sig_ro_wrong_side",
            side=1,
            intent_kind=IntentKind.EXIT,
            reduce_only=True,
            target_qty=pos_qty,
        ),
        filter_spec=btc_flt,
        now_ns=T0_NS + 5_000,
    )
    assert bad_side.reject_code == RejectCode.REDUCE_ONLY_VIOLATION

    # Excess qty > |pos| rejected (cannot flip)
    bad_qty = eng.admit_and_reserve_order(
        signal=_sample_signal(
            "sig_ro_excess",
            side=-1,
            intent_kind=IntentKind.EXIT,
            reduce_only=True,
            target_qty=pos_qty + Decimal("0.001"),
        ),
        filter_spec=btc_flt,
        now_ns=T0_NS + 6_000,
    )
    assert bad_qty.reject_code == RejectCode.REDUCE_ONLY_VIOLATION

    # Corrupted reduce-only fill arriving after position already flat triggers sticky HALTED
    good_ex = eng.admit_and_reserve_order(
        signal=_sample_signal(
            "sig_ro_flip_guard",
            side=-1,
            intent_kind=IntentKind.EXIT,
            reduce_only=True,
            target_qty=pos_qty,
        ),
        filter_spec=btc_flt,
        now_ns=T0_NS + 7_000,
    )
    assert good_ex.admitted and good_ex.client_order_id and good_ex.order_request
    eng.mark_submitted(good_ex.client_order_id, submit_ns=T0_NS + 8_000)
    e_ack = sink.submit_order(good_ex.order_request)
    eng.on_order_ack(
        good_ex.client_order_id, ack_ns=T0_NS + 9_000, exchange_event_ns=e_ack["exchange_event_ns"]
    )
    # Manually flatten position before corrupted exit fill arrives to exercise flip guard
    eng.positions["BTCUSDT"] = Decimal("0")
    corrupt_fill = ObservedFillRecord(
        fill_id="fill_corrupt_flip",
        client_order_id=good_ex.client_order_id,
        symbol="BTCUSDT",
        side=-1,
        fill_ns=T0_NS + 10_000,
        fill_px=Decimal("95000"),
        fill_qty=pos_qty,
        aggressor_side=-1,
        liquidity_role=LiquidityRole.TAKER,
        fee_amount=Decimal("1"),
        fee_asset="USDT",
        fee_usdt=Decimal("1"),
        arrival_mid=Decimal("95000"),
    )
    with pytest.raises(StateMachineViolationError):
        eng.on_fill(corrupt_fill)
    assert eng.account_state == AccountState.HALTED


def test_midnight_rollover_resets_ordinary_daily_loss_but_never_clears_halts_or_protection() -> (
    None
):
    # 1. Ordinary daily loss without open uncovered protection resets cleanly at UTC midnight
    eng_dl, _ = _boot_ready_engine(initial_cash=Decimal("10000"))
    eng_dl.daily_loss_triggered = True
    eng_dl._transition_account(AccountState.REDUCE_ONLY, reason="TEST_DAILY_LOSS")
    roll_ok = eng_dl.on_utc_midnight_rollover(
        new_day_ns=T0_NS + 86_400_000_000_000,
        marks={"BTCUSDT": Decimal("95000")},
    )
    assert roll_ok["cleared_daily_loss"] is True
    assert eng_dl.account_state == AccountState.READY

    # 2. Unconfirmable residual HALTED is NEVER cleared by UTC midnight rollover
    eng_res, _ = _boot_ready_engine(initial_cash=Decimal("10000"))
    eng_res.on_unconfirmable_residual(
        symbol="BTCUSDT", residual_qty=Decimal("0.002"), event_ns=T0_NS + 1_000
    )
    roll_halt = eng_res.on_utc_midnight_rollover(
        new_day_ns=T0_NS + 86_400_000_000_000,
        marks={"BTCUSDT": Decimal("95000")},
    )
    assert roll_halt["cleared_daily_loss"] is False
    assert eng_res.account_state == AccountState.HALTED
    assert "UNCONFIRMABLE_RESIDUAL" in roll_halt["preserved_block_reasons"]

    # 3. Duplicate fill NAV mutation triggers sticky HALTED and never auto-clears
    eng_dup, _ = _boot_ready_engine(initial_cash=Decimal("10000"))
    ok = eng_dup.assert_duplicate_fill_no_nav_mutation(
        fill_id="dup_bad",
        pre_nav=Decimal("10000"),
        post_nav=Decimal("9950"),
        event_ns=T0_NS + 2_000,
    )
    assert not ok
    assert eng_dup.account_state == AccountState.HALTED
    roll_dup = eng_dup.on_utc_midnight_rollover(
        new_day_ns=T0_NS + 86_400_000_000_000,
        marks={"BTCUSDT": Decimal("95000")},
    )
    assert eng_dup.account_state == AccountState.HALTED
    assert "DUPLICATE_FILL_NAV_MUTATION" in roll_dup["preserved_block_reasons"]


def test_small_account_feasibility_matrix_tier_specific_transitions() -> None:
    matrix = run_small_account_feasibility_matrix()
    by_key = {
        (row["tier_id"], row["profile_id"]): row["evaluation"]
        for row in matrix["small_account_feasibility_matrix"]
    }
    # $70 ETH+SOL lab: BTC rejected (BELOW_MIN_QTY), ETH & SOL admitted!
    assert by_key[("USD70_ETH_SOL_LAB_250", "BTC_95K_MINN50")]["reject_code"] == "BELOW_MIN_QTY"
    assert by_key[("USD70_ETH_SOL_LAB_250", "ETH_2800_MINN20")]["admission_status"] == "ADMITTED"
    assert by_key[("USD70_ETH_SOL_LAB_250", "SOL_150_MINN5")]["admission_status"] == "ADMITTED"

    # $200 @ 1.75%: BTC $95k minN=100 fails BELOW_MIN_NOTIONAL ($95 < $100),
    # while BTC $105k minN=100 passes ($105 >= $100, dist=18.10% <= 25%)!
    assert by_key[("USD200_3ASSET_175", "BTC_95K_MINN100")]["reject_code"] == "BELOW_MIN_NOTIONAL"
    assert by_key[("USD200_3ASSET_175", "BTC_105K_MINN100")]["admission_status"] == "ADMITTED"

    # $200 @ 2.50%: BTC $105k minN=100 clears minNotional ($105 >= $100) then fails LOT_DISTORTION_REJECT!
    assert (
        by_key[("USD200_3ASSET_250", "BTC_105K_MINN100")]["reject_code"] == "LOT_DISTORTION_REJECT"
    )

    # $500 MOD_175: BTC $95k & $105k both pass under both minN=50 and minN=100
    assert by_key[("USD500_MOD175", "BTC_95K_MINN100")]["admission_status"] == "ADMITTED"
    assert by_key[("USD500_MOD175", "BTC_105K_MINN100")]["admission_status"] == "ADMITTED"

    # $1,000 MOD_175 x Batch isolated (0.875%) passes all symbols;
    # $1,000 MOD_175 x Batch x DD (0.4375%, B=$4.375, q=0.001) fails BELOW_MIN_NOTIONAL on $95k/100
    # and LOT_DISTORTION_REJECT on $95k/50 & $105k/100, while $2,000 passes everywhere!
    assert by_key[("USD1000_MOD175_BATCH_ISO", "BTC_95K_MINN100")]["admission_status"] == "ADMITTED"
    assert (
        by_key[("USD1000_MOD175_BATCH_DD", "BTC_95K_MINN100")]["reject_code"]
        == "BELOW_MIN_NOTIONAL"
    )
    assert (
        by_key[("USD1000_MOD175_BATCH_DD", "BTC_95K_MINN50")]["reject_code"]
        == "LOT_DISTORTION_REJECT"
    )
    assert (
        by_key[("USD1000_MOD175_BATCH_DD", "BTC_105K_MINN100")]["reject_code"]
        == "LOT_DISTORTION_REJECT"
    )
    assert by_key[("USD2000_MOD175_BATCH_DD", "BTC_95K_MINN100")]["admission_status"] == "ADMITTED"
    assert by_key[("USD2000_MOD175_BATCH_DD", "BTC_105K_MINN100")]["admission_status"] == "ADMITTED"


def test_ledger_lineage_detects_orphans() -> None:
    ledger = ExecutionEventLedger()
    # Orphan markout with no matching fill_id
    ledger.append_markout(
        build_markout_event(
            fill_id="missing_fill",
            fill_ns=T0_NS,
            fill_px=Decimal("100"),
            side=1,
            horizon_ms=300_000,
            source="TICK_QUOTE",
            observation_ns=T0_NS + 300_000 * 1_000_000,
            mid_px=Decimal("101"),
        )
    )
    audit = ledger.verify_lineage()
    assert not audit.lineage_complete
    assert audit.orphan_markout_events == 1


# ---------------------------------------------------------------------------
# 7. Spec 3.6: Full Deterministic Fault Matrix, Paired Demo & 8-Artifact Runner
# ---------------------------------------------------------------------------


def test_deterministic_synthetic_fault_matrix_all_pass(tmp_path: Path) -> None:
    m1 = run_synthetic_fault_matrix(scratch_dir=tmp_path / "run1")
    m2 = run_synthetic_fault_matrix(scratch_dir=tmp_path / "run2")
    assert m1["all_passed"]
    assert m1["passed_scenarios"] == m1["total_scenarios"] == 12
    assert all(m1["exec_invariants_verified"].values())
    assert m1["matrix_sha256"] == m2["matrix_sha256"]


def test_paired_dual_sink_demo_and_8_artifact_evidence_bundle(tmp_path: Path) -> None:
    episodes = build_synthetic_paired_demo_episodes(n_episodes=12)
    lab = DualSinkExecutionLab(run_id="test_paired_demo")
    boot_ns = (episodes[0].signal.origin_ms - 60_000) * 1_000_000
    lab.bootstrap(checkpoint_ns=boot_ns)
    for ep in episodes:
        lab.execute_paired_episode(ep)
    final_ns = max(ep.resolution_ms for ep in episodes) * 1_000_000 + 60_000_000
    rec = lab.reconcile_both(checkpoint_ns=final_ns, label="final")
    assert rec["live_zero_diff"] and rec["shadow_zero_diff"]

    report = lab.summarize_report()
    assert report["paired_episodes_count"] == 12
    assert report["state_isolation_exec09_verified"]
    assert report["lineage_audit"]["all_lineage_100pct_reconstructed"]
    assert report["execution_lift_accounting"]["exact_lift_reconciles"]
    assert report["execution_quality_summary"]["bar_5m_sub_bar_null_non_interpolated_count"] > 0

    # End-to-end 8-artifact evidence bundle generation & SHA-256 verification
    out_dir = tmp_path / "evidence_bundle"
    res = run_exec_lab_suite(
        out_dir=out_dir,
        use_synthetic_demo=True,
        per_symbol_limit=4,
        git_commit="testcommit",
        git_parent="d7630118368cbd94f435b88c506731a05f15e62e",
    )
    assert res["fault_matrix_passed"]
    assert res["boundary_checks_passed"]
    assert res["lineage_100pct"]
    assert res["reconciliation_zero_diff"]

    expected_files = {
        "execution_event_schema.json",
        "state_machine_contract.json",
        "filter_fixtures.json",
        "synthetic_fault_matrix.json",
        "paired_execution_report.json",
        "reconciliation_report.json",
        "manifest.json",
        "SUMMARY.md",
    }
    assert {p.name for p in out_dir.iterdir()} == expected_files

    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["trade_mode"] == "DISABLED"
    assert manifest["holdout_accessed"] is False
    assert manifest["network_calls"] == 0
    for fname, meta in manifest["deliverables"].items():
        actual_sha = hashlib.sha256((out_dir / fname).read_bytes()).hexdigest()
        assert actual_sha == meta["sha256"]
        assert (out_dir / fname).stat().st_size == meta["bytes"]
