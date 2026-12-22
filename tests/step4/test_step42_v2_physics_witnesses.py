"""Step 4.2 PACK-1 V2 physics witnesses: ceilings, FTM/MATIC, turnover/cost, funding, 5m margin, dual-account & E/G/O/X."""

from __future__ import annotations

import datetime as dt
import sys
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest

_PKG_SRC = str(Path(__file__).resolve().parents[2] / "packages" / "quant_research" / "src")
if _PKG_SRC not in sys.path:
    sys.path.insert(0, _PKG_SRC)

from quant_research.step4 import (
    DEV_CUTOFF_MS,
    HARD_LAST_ACTIVE_SLOT_OPEN_MS,
    VenueSettlementSpec,
    VenueStatusEvent,
    VenueStatusRegistry,
    build_pit_venue_and_feature_status_v2,
    evaluate_slot_execution_validity,
)
from quant_research.step4.lanes.common import (
    FIVE_MIN_MS,
    HOUR_MS,
    AsofMarketView,
    FilledAccountState,
    FundingCoverageSpec,
    MarginTierSpec,
    MarketFilterRule,
    MarketRuleSchedule,
    ModelRef,
    SymbolMarginSchedule,
    TargetOrderIntent,
    V2ReplayConfig,
    build_funding_ledger_v2,
    can_complete_before_end,
    first_slot_strictly_after,
    run_attribution_bridge_replay,
    run_dual_account_replay,
    simulate_v2_replay,
)

BASE_MS = int(dt.datetime(2024, 6, 1, 0, 0, tzinfo=dt.UTC).timestamp() * 1000)
FTM_CEIL_MS = 1736154000000    # 2025-01-06T09:00:00Z
MATIC_CEIL_MS = 1725440100000  # 2024-09-04T08:55:00Z


def _make_5m_series(
    start_ms: int,
    n_bars: int,
    *,
    price: float = 100.0,
    vol: float = 10_000.0,
    overrides: dict[int, dict[str, float]] | None = None,
    drop_indices: set[int] | None = None,
) -> pd.DataFrame:
    ov = overrides or {}
    drops = drop_indices or set()
    rows = []
    for i in range(n_bars):
        if i in drops:
            continue
        oms = start_ms + i * FIVE_MIN_MS
        cms = oms + FIVE_MIN_MS
        spec = ov.get(i, {})
        op = float(spec.get("open", price))
        cl = float(spec.get("close", op))
        hi = float(spec.get("high", max(op, cl)))
        lo = float(spec.get("low", min(op, cl)))
        v = float(spec.get("volume", vol))
        rows.append(
            {
                "open_ms": oms,
                "close_ms": cms,
                "available_ms": int(spec.get("available_ms", cms)),
                "open": op,
                "high": hi,
                "low": lo,
                "close": cl,
                "volume": v,
            }
        )
    return pd.DataFrame(rows)


def _std_margin(
    symbol: str,
    *,
    im: float = 0.10,
    mm: float = 0.02,
    provenance: str = "DOCUMENTED_DOMINATING_BOUND",
) -> SymbolMarginSchedule:
    return SymbolMarginSchedule(
        symbol=symbol,
        tiers=(
            MarginTierSpec(
                max_notional_usdt=1_000_000.0,
                init_margin_rate=im,
                maint_margin_rate=mm,
                maint_amount_usdt=0.0,
            ),
        ),
        provenance_status=provenance,  # type: ignore[arg-type]
        source_id="test_dominating_bound",
        source_hash="sha256_test_margin",
    )


def _empty_evidenced_funding(symbol: str, start_ms: int, end_ms: int, mark_df: pd.DataFrame):
    return build_funding_ledger_v2(
        pd.DataFrame(columns=["funding_time_ms", "available_ms", "funding_rate", "interval_hours", "mark_price"]),
        mark_df,
        symbol=symbol,
        coverage_spec=FundingCoverageSpec(
            symbol=symbol,
            coverage_start_ms=start_ms - HOUR_MS,
            coverage_end_ms=end_ms + HOUR_MS,
            coverage_status="EVIDENCED_EMPTY",
        ),
    )


def test_symmetric_venue_guard_both_ceilings_both_signs_halt_and_no_override() -> None:
    # Hard ceiling mapping is immutable (no caller override).
    with pytest.raises(TypeError):
        HARD_LAST_ACTIVE_SLOT_OPEN_MS["FTMUSDT"] = FTM_CEIL_MS + 999999  # type: ignore[index]

    all_actions = ("enter", "add", "trim", "exit", "reverse_close", "reverse_open", "safety", "terminal")
    for sym, ceil_ms in (("FTMUSDT", FTM_CEIL_MS), ("MATICUSDT", MATIC_CEIL_MS)):
        for offset_ms, expect_ok in ((-FIVE_MIN_MS, True), (0, True), (FIVE_MIN_MS, False)):
            slot_ms = ceil_ms + offset_ms
            rel_ms = slot_ms - FIVE_MIN_MS
            dec_ms = rel_ms
            bar = {
                "open_ms": slot_ms,
                "close_ms": slot_ms + FIVE_MIN_MS,
                "available_ms": slot_ms + FIVE_MIN_MS,
                "open": 0.77,
                "high": 0.78,
                "low": 0.76,
                "close": 0.77,
                "volume": 5000.0,
            }
            for act in all_actions:
                val = evaluate_slot_execution_validity(
                    symbol=sym,
                    action=act,  # type: ignore[arg-type]
                    decision_ms=dec_ms,
                    release_ms=rel_ms,
                    slot_open_ms=slot_ms,
                    raw_5m_bar=bar,
                    requested_abs_base_units=10.0,
                )
                assert val.valid is expect_ok, f"{sym} offset={offset_ms} act={act} -> {val.reasons}"
                assert val.hard_ceiling_vetoed is (not expect_ok)

    # Zero-volume dead bar and missing raw 5m slot rejected for ALL actions (even if coarse mask/4h vol > 0).
    dead_bar = {
        "open_ms": FTM_CEIL_MS,
        "close_ms": FTM_CEIL_MS + FIVE_MIN_MS,
        "available_ms": FTM_CEIL_MS + FIVE_MIN_MS,
        "open": 0.7702,
        "high": 0.7702,
        "low": 0.7702,
        "close": 0.7702,
        "volume": 0.0,
    }
    for act in all_actions:
        v_dead = evaluate_slot_execution_validity(
            symbol="FTMUSDT",
            action=act,  # type: ignore[arg-type]
            decision_ms=FTM_CEIL_MS - FIVE_MIN_MS,
            release_ms=FTM_CEIL_MS - FIVE_MIN_MS,
            slot_open_ms=FTM_CEIL_MS,
            raw_5m_bar=dead_bar,
            requested_abs_base_units=1.0,
            pit_slot_venue_ok=True,  # conflicting coarse mask CANNOT override dead raw 5m bar!
        )
        assert not v_dead.valid
        assert "zero_or_invalid_raw_5m_volume" in v_dead.reasons

        v_miss = evaluate_slot_execution_validity(
            symbol="BTCUSDT",
            action=act,  # type: ignore[arg-type]
            decision_ms=BASE_MS,
            release_ms=BASE_MS,
            slot_open_ms=BASE_MS + FIVE_MIN_MS,
            raw_5m_bar=None,
            requested_abs_base_units=1.0,
        )
        assert not v_miss.valid and v_miss.missing_slot

    # Equal-time fill (slot == release_ms) MUST be rejected!
    v_eq = evaluate_slot_execution_validity(
        symbol="BTCUSDT",
        action="enter",
        decision_ms=BASE_MS,
        release_ms=BASE_MS + FIVE_MIN_MS,
        slot_open_ms=BASE_MS + FIVE_MIN_MS,
        raw_5m_bar={
            "open_ms": BASE_MS + FIVE_MIN_MS,
            "available_ms": BASE_MS + 2 * FIVE_MIN_MS,
            "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 1000.0,
        },
        requested_abs_base_units=1.0,
    )
    assert not v_eq.valid and "slot_not_strictly_after_release" in v_eq.reasons


def test_ftm_exact_defect_witness_jan1_jan4_jan6_0855_0900_120vol_1600_dead_and_060781744_credit() -> None:
    # Exact FTM timeline:
    # - 2025-01-06 08:45..16:05 UTC (90 bars starting 08:45 = FTM_CEIL_MS - 3*5m)
    t_start = FTM_CEIL_MS - 4 * FIVE_MIN_MS  # 08:40
    t_end = FTM_CEIL_MS + 90 * FIVE_MIN_MS   # 16:30 (covers 16:00 = +84 bars)
    idx_0855 = 3   # 08:55 (FTM_CEIL_MS - 5m)
    idx_0900 = 4   # 09:00 (FTM_CEIL_MS, volume=120 -> 1% cap = 1.2 units!)
    idx_1600 = 88  # 16:00 (1736179200000, volume=0.0, dead 0.7702!)
    assert t_start + idx_0900 * FIVE_MIN_MS == FTM_CEIL_MS
    assert t_start + idx_1600 * FIVE_MIN_MS == 1736179200000

    ov_perp = {
        idx_0855: {"open": 0.7952, "high": 0.7960, "low": 0.7680, "close": 0.7680, "volume": 467363.0},
        idx_0900: {"open": 0.7690, "high": 0.7702, "low": 0.7690, "close": 0.7702, "volume": 120.0},
    }
    for k in range(idx_0900 + 1, 94):
        ov_perp[k] = {"open": 0.7702, "high": 0.7702, "low": 0.7702, "close": 0.7702, "volume": 0.0}
    perp_df = _make_5m_series(t_start, 94, price=0.6812, vol=500_000.0, overrides=ov_perp)

    # Mark series outlives contract, with 15:55 mark close = 0.80336967 (exact QA witness!).
    ov_mark = {
        idx_1600 - 1: {"open": 0.80336967, "high": 0.80336967, "low": 0.80336967, "close": 0.80336967},
        idx_1600: {"open": 0.80336967, "high": 0.80336967, "low": 0.80336967, "close": 0.80336967},
    }
    mark_df = _make_5m_series(t_start, 94, price=0.7700, vol=1.0, overrides=ov_mark)
    fund_df = pd.DataFrame(
        {
            "funding_time_ms": [1736150400000, 1736179200000],  # 08:00 and 16:00
            "available_ms": [1736150400000, 1736179200000],
            "funding_rate": [0.00048624, 0.0045],
            "interval_hours": [8, 8],
            "mark_price": [float("nan"), float("nan")],
        }
    )
    # Include a completed mark bar at 08:00 too for ledger completeness.
    mark_with_0800 = pd.concat(
        [
            pd.DataFrame(
                {
                    "open_ms": [1736150400000 - FIVE_MIN_MS],
                    "close_ms": [1736150400000],
                    "available_ms": [1736150400000],
                    "open": [0.77], "high": [0.77], "low": [0.77], "close": [0.77],
                }
            ),
            mark_df,
        ],
        ignore_index=True,
    )
    led_ftm = build_funding_ledger_v2(
        fund_df,
        mark_with_0800,
        symbol="FTMUSDT",
        coverage_spec=FundingCoverageSpec(
            symbol="FTMUSDT",
            coverage_start_ms=1736150400000 - HOUR_MS,
            coverage_end_ms=1736179200000 + 8 * HOUR_MS,
            coverage_status="EVIDENCED_COMPLETE",
        ),
    )

    # Confirm exact forbidden credit math matches QA §2 ($0.60781744).
    ev_1600 = led_ftm.settlements_in(1736179200000 - 1, 1736179200000)[0]
    forbidden_credit = led_ftm.cashflow_for_event(ev_1600, signed_pre_fill_units=-168.13, multiplier=1.0)
    assert forbidden_credit == pytest.approx(0.60781744, abs=1e-8)

    # Case A: Valid control unwind at 08:55 (decided at 08:50 -> fills at 08:55 with 467,363 vol -> PASS!).
    t_enter_dec = t_start + FIVE_MIN_MS          # 08:45 -> fills 08:50
    t_exit_0855_dec = FTM_CEIL_MS - 2 * FIVE_MIN_MS  # 08:50 -> fills 08:55

    def _decide_valid_control(view: AsofMarketView, state: FilledAccountState, model: ModelRef | None):
        if view.decision_ms == t_enter_dec:
            return [TargetOrderIntent("i1", "g1", "FTMUSDT", -168.13, t_enter_dec, t_enter_dec, "enter_short")]
        if view.decision_ms == t_exit_0855_dec:
            return [TargetOrderIntent("i2", "g1", "FTMUSDT", 0.0, t_exit_0855_dec, t_exit_0855_dec, "valid_control_exit")]
        return []

    res_ctrl = simulate_v2_replay(
        V2ReplayConfig("ftm_ctrl", "E", "ECONOMIC", 500.0, t_start, t_end),
        raw_5m_perp_by_symbol={"FTMUSDT": perp_df},
        raw_5m_mark_by_symbol={"FTMUSDT": mark_df},
        funding_by_symbol={"FTMUSDT": led_ftm},
        decide=_decide_valid_control,
        margin_schedules={"FTMUSDT": _std_margin("FTMUSDT")},
        decision_timestamps_ms=[t_enter_dec, t_exit_0855_dec],
    )
    assert res_ctrl.verdict == "PASS"
    assert res_ctrl.reconciliation["reconciled"]
    assert res_ctrl.summary["funding_usdt"] == pytest.approx(0.0)

    # Case B: At 09:00 boundary (volume=120), 1.2 units is the exact 1% cap (allowed); 168.13 FAILS capacity!
    t_dec_for_0900 = FTM_CEIL_MS - FIVE_MIN_MS  # 08:55 -> fills at 09:00

    def _decide_boundary_small(view: AsofMarketView, state: FilledAccountState, model: ModelRef | None):
        if view.decision_ms == t_enter_dec:
            return [TargetOrderIntent("i1", "g1", "FTMUSDT", -1.2, t_enter_dec, t_enter_dec, "small_short")]
        if view.decision_ms == t_dec_for_0900:
            return [TargetOrderIntent("i2", "g1", "FTMUSDT", 0.0, t_dec_for_0900, t_dec_for_0900, "exit_at_0900_cap")]
        return []

    res_cap_ok = simulate_v2_replay(
        V2ReplayConfig("ftm_cap_ok", "E", "ECONOMIC", 500.0, t_start, t_end),
        raw_5m_perp_by_symbol={"FTMUSDT": perp_df},
        raw_5m_mark_by_symbol={"FTMUSDT": mark_df},
        funding_by_symbol={"FTMUSDT": led_ftm},
        decide=_decide_boundary_small,
        margin_schedules={"FTMUSDT": _std_margin("FTMUSDT")},
        decision_timestamps_ms=[t_enter_dec, t_dec_for_0900],
    )
    assert res_cap_ok.verdict == "PASS"

    def _decide_boundary_oversized(view: AsofMarketView, state: FilledAccountState, model: ModelRef | None):
        if view.decision_ms == t_enter_dec:
            return [TargetOrderIntent("i1", "g1", "FTMUSDT", -168.13, t_enter_dec, t_enter_dec, "oversized_short")]
        if view.decision_ms == t_dec_for_0900:
            return [TargetOrderIntent("i2", "g1", "FTMUSDT", 0.0, t_dec_for_0900, t_dec_for_0900, "exit_168_at_0900")]
        return []

    res_oversized = simulate_v2_replay(
        V2ReplayConfig("ftm_over", "E", "ECONOMIC", 500.0, t_start, t_end),
        raw_5m_perp_by_symbol={"FTMUSDT": perp_df},
        raw_5m_mark_by_symbol={"FTMUSDT": mark_df},
        funding_by_symbol={"FTMUSDT": led_ftm},
        decide=_decide_boundary_oversized,
        margin_schedules={"FTMUSDT": _std_margin("FTMUSDT")},
        decision_timestamps_ms=[t_enter_dec, t_dec_for_0900],
    )
    assert res_oversized.verdict == "UNPRICEABLE_INVALID"
    assert not res_oversized.replay_valid
    assert any("capacity_limit_exceeded" in r for r in res_oversized.rejections["reasons"].tolist())

    # Case C: Attempting dead 16:00 exit at 0.7702 -> rejected, NO valid path with +$0.60781744 credit, UNPRICEABLE_INVALID!
    t_dec_for_1600 = 1736179200000 - FIVE_MIN_MS

    def _decide_dead_1600(view: AsofMarketView, state: FilledAccountState, model: ModelRef | None):
        if view.decision_ms == t_enter_dec:
            return [TargetOrderIntent("i1", "g1", "FTMUSDT", -168.13, t_enter_dec, t_enter_dec, "short_168")]
        if view.decision_ms == t_dec_for_1600:
            return [TargetOrderIntent("i2", "g1", "FTMUSDT", 0.0, t_dec_for_1600, t_dec_for_1600, "dead_1600_exit")]
        return []

    res_dead = simulate_v2_replay(
        V2ReplayConfig("ftm_dead", "E", "ECONOMIC", 500.0, t_start, t_end),
        raw_5m_perp_by_symbol={"FTMUSDT": perp_df},
        raw_5m_mark_by_symbol={"FTMUSDT": mark_df},
        funding_by_symbol={"FTMUSDT": led_ftm},
        decide=_decide_dead_1600,
        margin_schedules={"FTMUSDT": _std_margin("FTMUSDT")},
        decision_timestamps_ms=[t_enter_dec, t_dec_for_1600],
    )
    assert res_dead.verdict == "UNPRICEABLE_INVALID"
    assert not res_dead.replay_valid
    assert not res_dead.certification_valid
    assert len(res_dead.fills) == 1  # ONLY entry filled; dead 16:00 exit NEVER filled!
    assert abs(res_dead.summary["funding_usdt"]) < 1e-8  # Forbidden $0.60781744 credit ABSENT even in invalid ledger!
    assert len(res_dead.funding_events) == 0
    assert res_dead.reconciliation["reconciled"]
    assert any("hard_last_active_ceiling_veto" in r for r in res_dead.rejections["reasons"].tolist())

    # Case D: Documented non-fill venue settlement closes trapped inventory lawfully!
    v_reg_settled = VenueStatusRegistry(
        settlements=[
            VenueSettlementSpec(
                symbol="FTMUSDT",
                settlement_ms=FTM_CEIL_MS + FIVE_MIN_MS,
                settlement_price=0.7702,
                published_ms=FTM_CEIL_MS,
                funding_treatment="STOP_AT_SETTLEMENT",
                provenance_id="binance_ftm_migration_settlement_fixture",
                source_hash="sha256_ftm_settle",
            )
        ]
    )
    res_settled = simulate_v2_replay(
        V2ReplayConfig("ftm_settle", "E", "ECONOMIC", 500.0, t_start, t_end),
        raw_5m_perp_by_symbol={"FTMUSDT": perp_df},
        raw_5m_mark_by_symbol={"FTMUSDT": mark_df},
        funding_by_symbol={"FTMUSDT": led_ftm},
        decide=lambda v, s, m: (
            [TargetOrderIntent("i1", "g1", "FTMUSDT", -168.13, t_enter_dec, t_enter_dec, "short_168")]
            if v.decision_ms == t_enter_dec
            else []
        ),
        venue_registry=v_reg_settled,
        margin_schedules={"FTMUSDT": _std_margin("FTMUSDT")},
        decision_timestamps_ms=[t_enter_dec],
    )
    assert res_settled.verdict == "PASS"
    assert len(res_settled.settlements) == 1
    assert res_settled.reconciliation["reconciled"]


def test_matic_stale_marks_halt_retention_and_notice_publication_causality() -> None:
    # MATIC perp ends active at MATIC_CEIL_MS (08:55), dead bars follow, mark_klines outlives contract!
    t_start = MATIC_CEIL_MS - 4 * FIVE_MIN_MS
    ov_perp = {
        4: {"open": 0.3833, "high": 0.3850, "low": 0.3830, "close": 0.3846, "volume": 347685.0},
    }
    for k in range(5, 10):
        ov_perp[k] = {"open": 0.3846, "high": 0.3846, "low": 0.3846, "close": 0.3846, "volume": 0.0}
    perp_df = _make_5m_series(t_start, 10, price=0.3840, vol=200_000.0, overrides=ov_perp)
    mark_df = _make_5m_series(t_start, 10, price=0.3900, vol=1.0)  # active mark_klines past delisting!

    # PIT v2 separates venue tradability (vetoed after ceiling) from mark_ready (still True!).
    pit_v2 = build_pit_venue_and_feature_status_v2("MATICUSDT", perp_df, mark_df=mark_df)
    post = pit_v2.loc[pit_v2["available_ms"] > MATIC_CEIL_MS + FIVE_MIN_MS]
    assert not post["venue_tradable"].any()
    assert post["hard_ceiling_vetoed"].all()
    assert post["mark_ready"].all()

    # Notice publication causality: notice published at t_pub is invisible before t_pub!
    t_pub = BASE_MS + 3 * FIVE_MIN_MS
    v_reg = VenueStatusRegistry(
        events=[
            VenueStatusEvent("BTCUSDT", effective_ms=BASE_MS, published_ms=BASE_MS, status="ACTIVE"),
            VenueStatusEvent(
                "BTCUSDT",
                effective_ms=BASE_MS + 4 * FIVE_MIN_MS,
                published_ms=t_pub,
                status="HALTED",
                reason="exchange_halt",
            ),
            VenueStatusEvent(
                "BTCUSDT",
                effective_ms=BASE_MS + 7 * FIVE_MIN_MS,
                published_ms=BASE_MS + 7 * FIVE_MIN_MS,
                status="ACTIVE",
                reason="resumed",
            ),
        ]
    )
    assert not v_reg.has_known_notice("BTCUSDT", BASE_MS + 2 * FIVE_MIN_MS)
    # Halt never makes inventory disappear: position entered before halt stays marked/funded until resumption exit!
    btc_p = _make_5m_series(BASE_MS, 12, price=100.0, vol=5000.0)
    btc_m = _make_5m_series(BASE_MS, 12, price=100.0, vol=1.0)
    led = _empty_evidenced_funding("BTCUSDT", BASE_MS, BASE_MS + 12 * FIVE_MIN_MS, btc_m)
    d_enter = BASE_MS + FIVE_MIN_MS      # fills at +2*5m (ACTIVE)
    d_halt_try = BASE_MS + 4 * FIVE_MIN_MS  # fills at +5*5m (HALTED -> rejected, inventory retained!)
    d_resume_exit = BASE_MS + 7 * FIVE_MIN_MS  # fills at +8*5m (RESUMED -> lawful exit!)

    def _decide_halt(view: AsofMarketView, state: FilledAccountState, model: ModelRef | None):
        if view.decision_ms == d_enter:
            return [TargetOrderIntent("h1", "gh", "BTCUSDT", 1.0, d_enter, d_enter, "enter")]
        if view.decision_ms == d_halt_try:
            return [TargetOrderIntent("h2", "gh", "BTCUSDT", 0.0, d_halt_try, d_halt_try, "try_exit_in_halt")]
        if view.decision_ms == d_resume_exit:
            return [TargetOrderIntent("h3", "gh", "BTCUSDT", 0.0, d_resume_exit, d_resume_exit, "exit_after_resume")]
        return []

    res_halt = simulate_v2_replay(
        V2ReplayConfig("halt_test", "E", "ECONOMIC", 1000.0, BASE_MS, BASE_MS + 12 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"BTCUSDT": btc_p},
        raw_5m_mark_by_symbol={"BTCUSDT": btc_m},
        funding_by_symbol={"BTCUSDT": led},
        decide=_decide_halt,
        venue_registry=v_reg,
        margin_schedules={"BTCUSDT": _std_margin("BTCUSDT")},
        decision_timestamps_ms=[d_enter, d_halt_try, d_resume_exit],
    )
    assert len(res_halt.rejections) == 1
    assert "venue_untradable" in res_halt.rejections.iloc[0]["reasons"]
    assert len(res_halt.fills) == 2
    assert res_halt.terminal_status == "FLAT_CLEAN"
    assert res_halt.reconciliation["reconciled"]


def test_hand_oracle_turnover_570_cost_057_pnl_10_gap_sizing_and_netted_offsets() -> None:
    # Hand-computed witness:
    # Buy 2 at 100 -> Sell 1 at 110 -> Sell 2 at 90 (flip!) -> Buy 1 at 80, m=1.
    # Turnover = 200 + 110 + 180 + 80 = 570.0
    # Cost @ 10bp/side = 0.57; @ 15bp = 0.855; @ 20bp = 1.14
    # Price P&L = +10.0; Net @ 10bp = +9.43; BE = 10000 * 10 / 570 = 175.43859649 bp/side.
    # Also test GAP sizing: at decision for Buy 2, known close is 50.0 (2x gap up to open=100.0!),
    # frozen target_units=2.0 MUST stay 2.0 (never recomputed from gap open 100.0!).
    # Decisions at d0..d3 execute at FIRST 5m open STRICTLY AFTER release (bars 2, 3, 4, 5)!
    # At d0 (bar 0 close = BASE_MS + 5m), known close is 50.0; bar 2 gaps 2x to 100.0 -> frozen 2.0 units intact!
    ov = {
        0: {"open": 50.0, "high": 50.0, "low": 50.0, "close": 50.0},
        1: {"open": 50.0, "high": 50.0, "low": 50.0, "close": 50.0},
        2: {"open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0},  # gap up! Buy 2 @ 100
        3: {"open": 110.0, "high": 110.0, "low": 110.0, "close": 110.0},  # Sell 1 @ 110
        4: {"open": 90.0, "high": 90.0, "low": 90.0, "close": 90.0},      # Flip: Sell 2 @ 90
        5: {"open": 80.0, "high": 80.0, "low": 80.0, "close": 80.0},      # Close: Buy 1 @ 80
    }
    perp = _make_5m_series(BASE_MS, 8, price=80.0, vol=10_000.0, overrides=ov)
    mark = perp.copy()
    led = _empty_evidenced_funding("ETHUSDT", BASE_MS, BASE_MS + 8 * FIVE_MIN_MS, mark)
    d0 = BASE_MS + FIVE_MIN_MS
    d1 = BASE_MS + 2 * FIVE_MIN_MS
    d2 = BASE_MS + 3 * FIVE_MIN_MS
    d3 = BASE_MS + 4 * FIVE_MIN_MS

    targets_by_dec = {d0: 2.0, d1: 1.0, d2: -1.0, d3: 0.0}

    def _decide_oracle(view: AsofMarketView, state: FilledAccountState, model: ModelRef | None):
        if view.decision_ms in targets_by_dec:
            t_u = targets_by_dec[view.decision_ms]
            return [
                TargetOrderIntent(
                    f"o_{view.decision_ms}", "go", "ETHUSDT", t_u, view.decision_ms, view.decision_ms, "oracle"
                )
            ]
        return []

    for c_bp, exp_cost in ((10.0, 0.57), (15.0, 0.855), (20.0, 1.14)):
        res = simulate_v2_replay(
            V2ReplayConfig(f"ora_{c_bp}", "E", "ECONOMIC", 1000.0, BASE_MS, BASE_MS + 8 * FIVE_MIN_MS, cost_bp_per_side=c_bp),
            raw_5m_perp_by_symbol={"ETHUSDT": perp},
            raw_5m_mark_by_symbol={"ETHUSDT": mark},
            funding_by_symbol={"ETHUSDT": led},
            decide=_decide_oracle,
            margin_schedules={"ETHUSDT": _std_margin("ETHUSDT")},
            decision_timestamps_ms=[d0, d1, d2, d3],
        )
        assert res.verdict == "PASS"
        assert res.summary["turnover_usdt"] == pytest.approx(570.0, abs=1e-12)
        assert res.summary["fees_usdt"] == pytest.approx(exp_cost, abs=1e-12)
        assert res.summary["total_price_pnl_usdt"] == pytest.approx(10.0, abs=1e-12)
        assert res.summary["net_pnl_usdt"] == pytest.approx(10.0 - exp_cost, abs=1e-12)
        assert res.summary["account_be_bp_side"] == pytest.approx(10_000.0 * 10.0 / 570.0, abs=1e-9)
        assert res.reconciliation["reconciled"]
        assert res.reconciliation["max_err_usdt"] < 1e-10
        # Confirm flip recorded both reverse_close and reverse_open legs cleanly!
        assert list(res.fills["action"]) == ["enter", "trim", "reverse_close", "reverse_open", "exit"]
        assert res.fills.iloc[0]["delta_units"] == pytest.approx(2.0)  # frozen units intact across 2x gap!

    # Zero-turnover account => BE is None (N/A), flat cash exact.
    res_zero = simulate_v2_replay(
        V2ReplayConfig("zero", "E", "ECONOMIC", 1000.0, BASE_MS, BASE_MS + 8 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"ETHUSDT": perp},
        raw_5m_mark_by_symbol={"ETHUSDT": mark},
        funding_by_symbol={"ETHUSDT": led},
        decide=lambda v, s, m: [],
        margin_schedules={"ETHUSDT": _std_margin("ETHUSDT")},
    )
    assert res_zero.verdict == "PASS"
    assert res_zero.summary["account_be_bp_side"] is None
    assert res_zero.summary["final_cash_usdt"] == pytest.approx(1000.0)

    # Netted same-slot offsets across two sleeves: +2 and -1 => net +1 external fill (turnover 100, NOT 300)!
    def _decide_netted(view: AsofMarketView, state: FilledAccountState, model: ModelRef | None):
        if view.decision_ms == d0:
            return [
                TargetOrderIntent("n1", "gn", "ETHUSDT", 2.0, d0, d0, "slvA", sleeve="A"),
                TargetOrderIntent("n2", "gn", "ETHUSDT", -1.0, d0, d0, "slvB", sleeve="B"),
            ]
        if view.decision_ms == d1:
            return [TargetOrderIntent("n3", "gn", "ETHUSDT", 0.0, d1, d1, "flat", sleeve="A")]
        return []

    res_net = simulate_v2_replay(
        V2ReplayConfig("netted", "E", "ECONOMIC", 1000.0, BASE_MS, BASE_MS + 8 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"ETHUSDT": perp},
        raw_5m_mark_by_symbol={"ETHUSDT": mark},
        funding_by_symbol={"ETHUSDT": led},
        decide=_decide_netted,
        margin_schedules={"ETHUSDT": _std_margin("ETHUSDT")},
        decision_timestamps_ms=[d0, d1],
    )
    assert res_net.verdict == "PASS"
    assert res_net.fills.iloc[0]["delta_units"] == pytest.approx(1.0)
    assert res_net.fills.iloc[0]["turnover_usdt"] == pytest.approx(100.0)


def test_coincident_funding_trim_minus_020_before_fill_and_unreleased_credit_withholding() -> None:
    # At q=+2, m=1, M=100, rate=+0.001, coincident trim at settlement time owes -0.20 BEFORE the fill!
    t_enter_slot = BASE_MS + FIVE_MIN_MS
    t_trim_slot = BASE_MS + 3 * FIVE_MIN_MS
    t_exit_slot = BASE_MS + 5 * FIVE_MIN_MS
    perp = _make_5m_series(BASE_MS, 8, price=100.0, vol=10_000.0)
    mark = _make_5m_series(BASE_MS, 8, price=100.0, vol=1.0)
    # Include an entry-time settlement (MUST NOT be charged, interval is (entry, exit]),
    # a trim-time settlement (+0.001 => -0.20 on pre-trim q=+2!),
    # and a later positive credit (negative rate -0.002 on q=+1 => +0.20, withheld from usable_cash!).
    f_df = pd.DataFrame(
        {
            "funding_time_ms": [t_enter_slot, t_trim_slot, t_exit_slot],
            "available_ms": [t_enter_slot, t_trim_slot, t_exit_slot],
            "funding_rate": [0.005, 0.001, -0.002],
            "interval_hours": [8, 8, 8],
            "mark_price": [float("nan")] * 3,
        }
    )
    # Set jitter tolerance high only for this compact 10-minute synthetic interval fixture.
    led = build_funding_ledger_v2(
        f_df,
        mark,
        symbol="ETHUSDT",
        coverage_spec=FundingCoverageSpec(
            symbol="ETHUSDT",
            coverage_start_ms=BASE_MS,
            coverage_end_ms=BASE_MS + 8 * FIVE_MIN_MS,
            coverage_status="EVIDENCED_COMPLETE",
            jitter_tolerance_ms=8 * HOUR_MS,
        ),
    )

    seen_usable_cash: dict[int, float] = {}
    seen_pending_debits: dict[int, float] = {}
    seen_unreleased_credits: dict[int, float] = {}

    def _decide_fund(view: AsofMarketView, state: FilledAccountState, model: ModelRef | None):
        seen_usable_cash[view.decision_ms] = state.usable_cash_usdt
        seen_pending_debits[view.decision_ms] = state.pending_funding_debits_usdt
        seen_unreleased_credits[view.decision_ms] = state.unreleased_funding_credits_usdt
        if view.decision_ms == BASE_MS:
            return [TargetOrderIntent("f1", "gf", "ETHUSDT", 2.0, BASE_MS, BASE_MS, "enter")]
        if view.decision_ms == t_trim_slot - FIVE_MIN_MS:
            return [TargetOrderIntent("f2", "gf", "ETHUSDT", 1.0, view.decision_ms, view.decision_ms, "trim")]
        if view.decision_ms == t_exit_slot - FIVE_MIN_MS:
            return [TargetOrderIntent("f3", "gf", "ETHUSDT", 0.0, view.decision_ms, view.decision_ms, "exit")]
        return []

    res = simulate_v2_replay(
        V2ReplayConfig("fund_trim", "E", "ECONOMIC", 1000.0, BASE_MS, BASE_MS + 8 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"ETHUSDT": perp},
        raw_5m_mark_by_symbol={"ETHUSDT": mark},
        funding_by_symbol={"ETHUSDT": led},
        decide=_decide_fund,
        margin_schedules={"ETHUSDT": _std_margin("ETHUSDT")},
        decision_timestamps_ms=[
            BASE_MS,
            t_trim_slot - FIVE_MIN_MS,
            t_exit_slot - FIVE_MIN_MS,
            t_exit_slot + FIVE_MIN_MS,
        ],
    )
    assert res.verdict == "PASS"
    # Entry tie at t_enter_slot excluded; trim tie at t_trim_slot charged on q=+2 (-0.20);
    # exit tie at t_exit_slot charged on q=+1 (+0.20)!
    assert len(res.funding_events) == 2
    assert res.funding_events.iloc[0]["funding_time_ms"] == t_trim_slot
    assert res.funding_events.iloc[0]["pre_fill_units"] == pytest.approx(2.0)
    assert res.funding_events.iloc[0]["cashflow_usdt"] == pytest.approx(-0.20, abs=1e-12)
    assert res.funding_events.iloc[1]["funding_time_ms"] == t_exit_slot
    assert res.funding_events.iloc[1]["pre_fill_units"] == pytest.approx(1.0)
    assert res.funding_events.iloc[1]["cashflow_usdt"] == pytest.approx(0.20, abs=1e-12)
    assert res.summary["funding_usdt"] == pytest.approx(0.0, abs=1e-12)
    # Neither unreleased funding debit (-0.20) nor credit (+0.20) leaks into policy-visible balances!
    # At t_exit_slot - 5m (after enter fee 0.20 + trim fee 0.10 = 0.30), policy cash is exactly 999.70!
    assert seen_usable_cash[t_exit_slot - FIVE_MIN_MS] == pytest.approx(999.70, abs=1e-9)
    assert seen_usable_cash[t_exit_slot + FIVE_MIN_MS] == pytest.approx(999.60, abs=1e-9)
    assert all(v == 0.0 for v in seen_pending_debits.values())
    assert all(v == 0.0 for v in seen_unreleased_credits.values())
    assert res.reconciliation["reconciled"]


def test_unsafe_5m_excursion_despite_safe_hourly_close_brackets_hedge_order_missing_extrema_and_safety() -> None:
    # 1. Safe hourly close (101.0) with unsafe 5m adverse dip (mark_low = 91.0) MUST FAIL!
    # Capital = $100, buy 10 units @ 100 ($1000 notional, 10x leverage, IM=5%, MM=2%, close_reserve=10bp).
    # At bar 4 (00:20), mark_low drops to 91.0 => unrealized = -90.0 => equity = 100 - 1.0 - 90 = 9.0 <= MM(18.2)+res(0.91)!
    # By hourly close (bar 11, 00:55..01:00), mark_close rebounds to 101.0 => hourly equity = +108.0 (looks safe!).
    ov_mark = {
        4: {"open": 99.0, "high": 99.5, "low": 91.0, "close": 98.0},
        11: {"open": 100.5, "high": 101.5, "low": 100.0, "close": 101.0},
    }
    perp = _make_5m_series(BASE_MS, 14, price=100.0, vol=100_000.0)
    mark = _make_5m_series(BASE_MS, 14, price=100.0, vol=1.0, overrides=ov_mark)
    led = _empty_evidenced_funding("ETHUSDT", BASE_MS, BASE_MS + 14 * FIVE_MIN_MS, mark)
    sched_10x = _std_margin("ETHUSDT", im=0.05, mm=0.02)

    res_unsafe = simulate_v2_replay(
        V2ReplayConfig("unsafe_5m", "E", "ECONOMIC", 100.0, BASE_MS, BASE_MS + 14 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"ETHUSDT": perp},
        raw_5m_mark_by_symbol={"ETHUSDT": mark},
        funding_by_symbol={"ETHUSDT": led},
        decide=lambda v, s, m: (
            [TargetOrderIntent("u1", "gu", "ETHUSDT", 10.0, BASE_MS, BASE_MS, "lev10x")]
            if v.decision_ms == BASE_MS
            else (
                [TargetOrderIntent("u2", "gu", "ETHUSDT", 0.0, BASE_MS + HOUR_MS, BASE_MS + HOUR_MS, "flat")]
                if v.decision_ms == BASE_MS + HOUR_MS
                else []
            )
        ),
        margin_schedules={"ETHUSDT": sched_10x},
        decision_timestamps_ms=[BASE_MS, BASE_MS + HOUR_MS],
    )
    assert res_unsafe.summary["liquidation_or_safety_breached"] is True
    assert not res_unsafe.certification_valid
    assert res_unsafe.verdict == "INVALID"
    # Hourly close at 01:00 looks profitable (>100), proving 5m bound caught what hourly MTM misses!
    assert float(res_unsafe.hourly_mtm.iloc[0]["equity_usdt"]) > 100.0
    assert any("CONSERVATIVE_BOUND_BREACH_SAFETY_UNPROVED" in d for d in res_unsafe.violations["detail"].tolist())

    # 2. Missing held 5m mark extrema MUST FAIL (never synthesized)!
    mark_missing = _make_5m_series(BASE_MS, 14, price=100.0, vol=1.0, drop_indices={3})
    res_miss = simulate_v2_replay(
        V2ReplayConfig("miss_ext", "E", "ECONOMIC", 1000.0, BASE_MS, BASE_MS + 14 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"ETHUSDT": perp},
        raw_5m_mark_by_symbol={"ETHUSDT": mark_missing},
        funding_by_symbol={"ETHUSDT": led},
        decide=lambda v, s, m: (
            [TargetOrderIntent("m1", "gm", "ETHUSDT", 1.0, BASE_MS, BASE_MS, "enter")]
            if v.decision_ms == BASE_MS
            else (
                [TargetOrderIntent("m2", "gm", "ETHUSDT", 0.0, BASE_MS + 5 * FIVE_MIN_MS, BASE_MS + 5 * FIVE_MIN_MS, "exit")]
                if v.decision_ms == BASE_MS + 5 * FIVE_MIN_MS
                else []
            )
        ),
        margin_schedules={"ETHUSDT": _std_margin("ETHUSDT")},
        decision_timestamps_ms=[BASE_MS, BASE_MS + 5 * FIVE_MIN_MS],
    )
    assert res_miss.verdict == "INVALID"
    assert "MISSING_HELD_EXTREMA" in set(res_miss.violations["code"])

    # 3. Bracket transition: crossing notional threshold triggers higher Tier 1 maintenance margin!
    tiered = SymbolMarginSchedule(
        symbol="ETHUSDT",
        tiers=(
            MarginTierSpec(max_notional_usdt=500.0, init_margin_rate=0.05, maint_margin_rate=0.01, maint_amount_usdt=0.0),
            MarginTierSpec(max_notional_usdt=5000.0, init_margin_rate=0.20, maint_margin_rate=0.15, maint_amount_usdt=0.0),
        ),
        provenance_status="EVIDENCED_HISTORICAL",
        source_id="bracket_test",
        source_hash="sha_bracket",
    )
    # Short 4.9 units @ 100 ($490 -> Tier 0), intrabar mark_high jumps to 105 ($514.5 -> Tier 1, MM=15%=77.175!)
    # Starting equity = $100 -> adverse eq = 100 - 0.49 - 24.5 = 75.01 <= MM(77.175) -> BREACH!
    mark_br = _make_5m_series(BASE_MS, 8, price=100.0, vol=1.0, overrides={2: {"open": 100.0, "high": 105.0, "low": 99.5, "close": 100.0}})
    res_br = simulate_v2_replay(
        V2ReplayConfig("bracket", "E", "ECONOMIC", 100.0, BASE_MS, BASE_MS + 8 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"ETHUSDT": perp.iloc[:8]},
        raw_5m_mark_by_symbol={"ETHUSDT": mark_br},
        funding_by_symbol={"ETHUSDT": _empty_evidenced_funding("ETHUSDT", BASE_MS, BASE_MS + 8 * FIVE_MIN_MS, mark_br)},
        decide=lambda v, s, m: (
            [TargetOrderIntent("b1", "gb", "ETHUSDT", -4.9, BASE_MS, BASE_MS, "short_near_tier")]
            if v.decision_ms == BASE_MS
            else (
                [TargetOrderIntent("b2", "gb", "ETHUSDT", 0.0, BASE_MS + 4 * FIVE_MIN_MS, BASE_MS + 4 * FIVE_MIN_MS, "flat")]
                if v.decision_ms == BASE_MS + 4 * FIVE_MIN_MS
                else []
            )
        ),
        margin_schedules={"ETHUSDT": tiered},
        decision_timestamps_ms=[BASE_MS, BASE_MS + 4 * FIVE_MIN_MS],
    )
    assert res_br.summary["liquidation_or_safety_breached"] is True
    assert res_br.verdict == "INVALID"

    # 4. Hedge order & linked hedge failure check: 2-leg leveraged hedge (BTC +9, ETH -9 on $200 eq)
    # where solo leg adverse dip (-18%) breaches under linked_hedge_failure even if simultaneous closes match!
    p_btc = _make_5m_series(BASE_MS, 6, price=100.0, vol=100_000.0)
    m_btc = _make_5m_series(BASE_MS, 6, price=100.0, vol=1.0, overrides={1: {"open": 100.0, "high": 100.0, "low": 82.0, "close": 100.0}})
    p_eth = _make_5m_series(BASE_MS, 6, price=100.0, vol=100_000.0)
    m_eth = _make_5m_series(BASE_MS, 6, price=100.0, vol=1.0, overrides={1: {"open": 100.0, "high": 101.0, "low": 82.0, "close": 100.0}})
    res_hedge = simulate_v2_replay(
        V2ReplayConfig("hedge_ord", "E", "ECONOMIC", 200.0, BASE_MS, BASE_MS + 6 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"BTCUSDT": p_btc, "ETHUSDT": p_eth},
        raw_5m_mark_by_symbol={"BTCUSDT": m_btc, "ETHUSDT": m_eth},
        funding_by_symbol={
            "BTCUSDT": _empty_evidenced_funding("BTCUSDT", BASE_MS, BASE_MS + 6 * FIVE_MIN_MS, m_btc),
            "ETHUSDT": _empty_evidenced_funding("ETHUSDT", BASE_MS, BASE_MS + 6 * FIVE_MIN_MS, m_eth),
        },
        decide=lambda v, s, m: (
            [
                TargetOrderIntent("hg1", "HEDGE_1", "BTCUSDT", 9.0, BASE_MS, BASE_MS, "long_leg", role="alpha"),
                TargetOrderIntent("hg2", "HEDGE_1", "ETHUSDT", -9.0, BASE_MS, BASE_MS, "short_hedge", role="hedge"),
            ]
            if v.decision_ms == BASE_MS
            else (
                [
                    TargetOrderIntent("hg3", "HEDGE_1", "BTCUSDT", 0.0, BASE_MS + 3 * FIVE_MIN_MS, BASE_MS + 3 * FIVE_MIN_MS, "flat"),
                    TargetOrderIntent("hg4", "HEDGE_1", "ETHUSDT", 0.0, BASE_MS + 3 * FIVE_MIN_MS, BASE_MS + 3 * FIVE_MIN_MS, "flat"),
                ]
                if v.decision_ms == BASE_MS + 3 * FIVE_MIN_MS
                else []
            )
        ),
        margin_schedules={"BTCUSDT": _std_margin("BTCUSDT", im=0.05, mm=0.02), "ETHUSDT": _std_margin("ETHUSDT", im=0.05, mm=0.02)},
        decision_timestamps_ms=[BASE_MS, BASE_MS + 3 * FIVE_MIN_MS],
    )
    assert res_hedge.summary["liquidation_or_safety_breached"] is True
    assert not res_hedge.certification_valid

    # 5. Insufficient entry margin blocks entry!
    res_nomargin = simulate_v2_replay(
        V2ReplayConfig("no_im", "E", "ECONOMIC", 50.0, BASE_MS, BASE_MS + 6 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"ETHUSDT": perp.iloc[:6]},
        raw_5m_mark_by_symbol={"ETHUSDT": mark.iloc[:6]},
        funding_by_symbol={"ETHUSDT": _empty_evidenced_funding("ETHUSDT", BASE_MS, BASE_MS + 6 * FIVE_MIN_MS, mark.iloc[:6])},
        decide=lambda v, s, m: (
            [TargetOrderIntent("im1", "gim", "ETHUSDT", 10.0, BASE_MS, BASE_MS, "too_big")]
            if v.decision_ms == BASE_MS
            else []
        ),
        margin_schedules={"ETHUSDT": _std_margin("ETHUSDT", im=0.10, mm=0.02)},  # needs $100 IM > $50 cash!
        decision_timestamps_ms=[BASE_MS],
    )
    assert len(res_nomargin.fills) == 0
    assert "INSUFFICIENT_ENTRY_MARGIN" in set(res_nomargin.violations["code"])

    # 6. Safety priority overrides Alpha even when optional features missing and model is expired!
    expired_model = ModelRef(
        model_id="m1",
        model_version="v1",
        fit_cutoff_ms=BASE_MS - 10 * FIVE_MIN_MS,
        fit_completed_ms=BASE_MS - 9 * FIVE_MIN_MS,
        valid_from_ms=BASE_MS - 8 * FIVE_MIN_MS,
        max_label_end_ms=BASE_MS - 10 * FIVE_MIN_MS,
        max_label_available_ms=BASE_MS - 10 * FIVE_MIN_MS,
        max_training_input_available_ms=BASE_MS - 10 * FIVE_MIN_MS,
        model_digest="sha_m1",
        expires_at_ms=BASE_MS + FIVE_MIN_MS,  # expires BEFORE bar 2 decision!
    )
    res_safe = simulate_v2_replay(
        V2ReplayConfig("safe_prio", "E", "ECONOMIC", 1000.0, BASE_MS, BASE_MS + 6 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"ETHUSDT": perp.iloc[:6]},
        raw_5m_mark_by_symbol={"ETHUSDT": perp.iloc[:6]},
        funding_by_symbol={"ETHUSDT": _empty_evidenced_funding("ETHUSDT", BASE_MS, BASE_MS + 6 * FIVE_MIN_MS, perp.iloc[:6])},
        decide=lambda v, s, m: (
            [TargetOrderIntent("a1", "ga", "ETHUSDT", 2.0, BASE_MS, BASE_MS, "enter")]
            if v.decision_ms == BASE_MS
            else (
                [TargetOrderIntent("a2", "ga", "ETHUSDT", 5.0, BASE_MS + 2 * FIVE_MIN_MS, BASE_MS + 2 * FIVE_MIN_MS, "alpha_wants_add")]
                if v.decision_ms == BASE_MS + 2 * FIVE_MIN_MS
                else []
            )
        ),
        safety_decide=lambda v, s: (
            [TargetOrderIntent("s1", "gs", "ETHUSDT", 0.0, BASE_MS + 2 * FIVE_MIN_MS, BASE_MS + 2 * FIVE_MIN_MS, "safety_flat", role="safety")]
            if v.decision_ms == BASE_MS + 2 * FIVE_MIN_MS
            else []
        ),
        model_ref=expired_model,
        margin_schedules={"ETHUSDT": _std_margin("ETHUSDT")},
        decision_timestamps_ms=[BASE_MS, BASE_MS + 2 * FIVE_MIN_MS],
    )
    assert res_safe.terminal_status == "FLAT_CLEAN"
    assert res_safe.fills.iloc[-1]["action"] == "safety"

    # 7. Unclosed terminal position FAILS closed (no end-of-data mark-as-fill!).
    res_open_end = simulate_v2_replay(
        V2ReplayConfig("open_end", "E", "ECONOMIC", 1000.0, BASE_MS, BASE_MS + 6 * FIVE_MIN_MS, require_terminal_flat=True),
        raw_5m_perp_by_symbol={"ETHUSDT": perp.iloc[:6]},
        raw_5m_mark_by_symbol={"ETHUSDT": perp.iloc[:6]},
        funding_by_symbol={"ETHUSDT": _empty_evidenced_funding("ETHUSDT", BASE_MS, BASE_MS + 6 * FIVE_MIN_MS, perp.iloc[:6])},
        decide=lambda v, s, m: (
            [TargetOrderIntent("oe1", "goe", "ETHUSDT", 1.0, BASE_MS, BASE_MS, "enter_no_exit")]
            if v.decision_ms == BASE_MS
            else []
        ),
        margin_schedules={"ETHUSDT": _std_margin("ETHUSDT")},
        decision_timestamps_ms=[BASE_MS],
    )
    assert res_open_end.terminal_status == "OPEN_UNCLOSED_AT_END"
    assert len(res_open_end.fills) == 1  # NO fabricated end_of_data fill!
    assert "TERMINAL_OPEN_POSITION" in set(res_open_end.violations["code"])
    assert not can_complete_before_end(DEV_CUTOFF_MS - 2 * FIVE_MIN_MS, hold_ms=FIVE_MIN_MS, authorized_end_ms=DEV_CUTOFF_MS)
    assert first_slot_strictly_after(BASE_MS) == BASE_MS + FIVE_MIN_MS


def test_dual_accounts_btc_sub100_dust_unverified_rules_and_egox_attribution_bridge() -> None:
    # Multi-trade fixture exercising ALL three attribution terms simultaneously:
    # 1) BTC trade (losing!): target $150 at $95,000 -> floors to 0.001 BTC = $95 < $100 min -> SKIPPED in G/X!
    #    BTC drops to $85,000 -> skipping this loser yields a positive O-E (avoided loss)!
    # 2) ETH trade (winning!): target $125 at $3,000 -> raw 0.041666 ETH, rounded 0.04 ETH ($120).
    #    ETH rises to $3,300 -> rounding causes a negative G-O (smaller winning size)!
    # 3) SOL trade (stateful sizing = 20% of filled_state.usable_cash_usdt):
    #    Because X skipped the BTC loser, X has higher usable_cash_usdt than E/G -> X enters a larger SOL trade
    #    than G (which replays E's frozen tape), creating an exact nonzero X-G state feedback term!
    t_end = BASE_MS + 12 * FIVE_MIN_MS
    ov_btc = {
        0: {"open": 95_000.0, "close": 95_000.0},
        1: {"open": 95_000.0, "close": 95_000.0},  # enter BTC
        2: {"open": 90_000.0, "close": 90_000.0},
        3: {"open": 85_000.0, "close": 85_000.0},  # exit BTC (loser!)
    }
    ov_eth = {
        0: {"open": 3_000.0, "close": 3_000.0},
        1: {"open": 3_000.0, "close": 3_000.0},  # enter ETH
        3: {"open": 3_300.0, "close": 3_300.0},  # exit ETH (winner!)
    }
    ov_sol = {
        k: {"open": 100.0, "close": 100.0} for k in range(6)
    }
    ov_sol[6] = {"open": 100.0, "close": 100.0}  # enter SOL
    ov_sol[8] = {"open": 120.0, "close": 120.0}  # exit SOL (+20%!)

    p_btc = _make_5m_series(BASE_MS, 12, price=85_000.0, vol=100.0, overrides=ov_btc)
    p_eth = _make_5m_series(BASE_MS, 12, price=3_300.0, vol=10_000.0, overrides=ov_eth)
    p_sol = _make_5m_series(BASE_MS, 12, price=120.0, vol=100_000.0, overrides=ov_sol)

    d_open_1 = BASE_MS
    d_close_1 = BASE_MS + 2 * FIVE_MIN_MS
    d_open_sol = BASE_MS + 5 * FIVE_MIN_MS
    d_close_sol = BASE_MS + 7 * FIVE_MIN_MS

    def _decide_bridge(view: AsofMarketView, state: FilledAccountState, model: ModelRef | None):
        if view.decision_ms == d_open_1:
            return [
                TargetOrderIntent("btc_in", "G_BTC", "BTCUSDT", 150.0 / 95_000.0, d_open_1, d_open_1, "btc_long", reference_price=95_000.0),
                TargetOrderIntent("eth_in", "G_ETH", "ETHUSDT", 125.0 / 3_000.0, d_open_1, d_open_1, "eth_long", reference_price=3_000.0),
            ]
        if view.decision_ms == d_close_1:
            out = []
            if "BTCUSDT" in state.positions:
                out.append(TargetOrderIntent("btc_out", "G_BTC", "BTCUSDT", 0.0, d_close_1, d_close_1, "btc_flat"))
            if "ETHUSDT" in state.positions:
                out.append(TargetOrderIntent("eth_out", "G_ETH", "ETHUSDT", 0.0, d_close_1, d_close_1, "eth_flat"))
            return out
        if view.decision_ms == d_open_sol:
            # Stateful sizing: depends on THIS account's own usable_cash_usdt!
            sol_notional = 0.25 * state.usable_cash_usdt
            return [
                TargetOrderIntent("sol_in", "G_SOL", "SOLUSDT", sol_notional / 100.0, d_open_sol, d_open_sol, "sol_stateful", reference_price=100.0)
            ]
        if view.decision_ms == d_close_sol and "SOLUSDT" in state.positions:
            return [TargetOrderIntent("sol_out", "G_SOL", "SOLUSDT", 0.0, d_close_sol, d_close_sol, "sol_flat")]
        return []

    rules = MarketRuleSchedule(
        [
            MarketFilterRule(
                "BTCUSDT", Decimal("0.001"), Decimal("0.1"), Decimal("0.001"), Decimal("1000"), Decimal("100"),
                BASE_MS - HOUR_MS, t_end + HOUR_MS, BASE_MS - HOUR_MS, "binance_hist_fixture", "h_btc", "EXACT_HISTORICAL",
            ),
            MarketFilterRule(
                "ETHUSDT", Decimal("0.01"), Decimal("0.01"), Decimal("0.01"), Decimal("10000"), Decimal("20"),
                BASE_MS - HOUR_MS, t_end + HOUR_MS, BASE_MS - HOUR_MS, "binance_hist_fixture", "h_eth", "EXACT_HISTORICAL",
            ),
            MarketFilterRule(
                "SOLUSDT", Decimal("0.01"), Decimal("0.01"), Decimal("0.01"), Decimal("100000"), Decimal("5"),
                BASE_MS - HOUR_MS, t_end + HOUR_MS, BASE_MS - HOUR_MS, "binance_hist_fixture", "h_sol", "EXACT_HISTORICAL",
            ),
        ]
    )
    margins = {s: _std_margin(s) for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT")}
    perps = {"BTCUSDT": p_btc, "ETHUSDT": p_eth, "SOLUSDT": p_sol}
    funds = {s: _empty_evidenced_funding(s, BASE_MS, t_end, perps[s]) for s in perps}

    # 1) Dual account matched at $500 and $1,000.
    for cap in (500.0, 1000.0):
        dual = run_dual_account_replay(
            run_id=f"dual_{int(cap)}",
            initial_capital_usdt=cap,
            authorized_start_ms=BASE_MS,
            authorized_end_ms=t_end,
            raw_5m_perp_by_symbol=perps,
            raw_5m_mark_by_symbol=perps,
            funding_by_symbol=funds,
            decide=_decide_bridge,
            rule_schedule=rules,
            margin_schedules=margins,
            decision_timestamps_ms=[d_open_1, d_close_1, d_open_sol, d_close_sol],
        )
        assert dual.economic.verdict == "PASS"
        assert dual.execution.verdict == "PASS"
        assert dual.first_divergent_state is not None
        assert dual.first_divergent_state["symbol"] == "BTCUSDT"
        assert dual.first_divergent_state["execution_reason"] == "below_min_notional"

    # 2) E / G / O / X Attribution Bridge verification!
    bridge = run_attribution_bridge_replay(
        run_id="bridge_500",
        initial_capital_usdt=500.0,
        authorized_start_ms=BASE_MS,
        authorized_end_ms=t_end,
        raw_5m_perp_by_symbol=perps,
        raw_5m_mark_by_symbol=perps,
        funding_by_symbol=funds,
        decide=_decide_bridge,
        rule_schedule=rules,
        margin_schedules=margins,
        decision_timestamps_ms=[d_open_1, d_close_1, d_open_sol, d_close_sol],
    )
    assert bridge.attribution_status == "RESOLVED"
    assert bridge.reconcile_error_usdt < 1e-10
    # Exact additive identity: (O-E) + (G-O) + (X-G) == (X-E) in both USDT and points!
    assert (bridge.omission_usdt + bridge.rounding_usdt + bridge.state_feedback_usdt) == pytest.approx(
        bridge.total_usdt, abs=1e-10
    )
    assert (bridge.omission_pts + bridge.rounding_pts + bridge.state_feedback_pts) == pytest.approx(
        bridge.total_pts, abs=1e-10
    )
    # Skipping the losing BTC trade yields positive O-E (avoided loss > 0, missed winners == 0)!
    assert bridge.omission_usdt > 0.0
    assert bridge.avoided_losses_usdt == pytest.approx(bridge.omission_usdt, abs=1e-9)
    assert bridge.missed_winners_usdt == pytest.approx(0.0)
    # Rounding ETH down from 0.041666 to 0.04 on a winner yields negative G-O!
    assert bridge.rounding_usdt < 0.0
    # Higher usable cash in X after skipping BTC loser sizes SOL larger -> strictly positive X-G!
    assert bridge.state_feedback_usdt > 0.0
    # Zero orphan exits in G and O for skipped BTC cohort!
    assert (bridge.arm_G.fills["symbol"] == "BTCUSDT").sum() == 0
    assert (bridge.arm_O.fills["symbol"] == "BTCUSDT").sum() == 0

    # 3) Missing MarketFilterRule -> UNVERIFIED_EXECUTION (NEVER silent generic fallback!).
    res_unverif = simulate_v2_replay(
        V2ReplayConfig("no_rules", "X", "EXECUTION", 500.0, BASE_MS, t_end),
        raw_5m_perp_by_symbol={"SOLUSDT": p_sol},
        raw_5m_mark_by_symbol={"SOLUSDT": p_sol},
        funding_by_symbol={"SOLUSDT": funds["SOLUSDT"]},
        decide=lambda v, s, m: (
            [TargetOrderIntent("u1", "gu", "SOLUSDT", 1.0, d_open_sol, d_open_sol, "enter", reference_price=100.0)]
            if v.decision_ms == d_open_sol
            else []
        ),
        rule_schedule=MarketRuleSchedule([]),  # NO rules!
        margin_schedules={"SOLUSDT": margins["SOLUSDT"]},
        decision_timestamps_ms=[d_open_sol],
    )
    assert res_unverif.verdict == "UNVERIFIED_EXECUTION"
    assert res_unverif.execution_verification_status == "UNVERIFIED_EXECUTION"
    assert len(res_unverif.fills) == 0

    # 4) Dust treatment: trimming 0.05 ETH leaving 0.005 ETH (< min_qty 0.01) closes residual cleanly to 0!
    res_dust = simulate_v2_replay(
        V2ReplayConfig("dust", "X", "EXECUTION", 500.0, BASE_MS, t_end),
        raw_5m_perp_by_symbol={"ETHUSDT": p_eth},
        raw_5m_mark_by_symbol={"ETHUSDT": p_eth},
        funding_by_symbol={"ETHUSDT": funds["ETHUSDT"]},
        decide=lambda v, s, m: (
            [TargetOrderIntent("du1", "gdu", "ETHUSDT", 0.05, d_open_1, d_open_1, "open", reference_price=3_000.0)]
            if v.decision_ms == d_open_1
            else (
                [TargetOrderIntent("du2", "gdu", "ETHUSDT", 0.004, d_close_1, d_close_1, "trim_to_dust", reference_price=3_300.0)]
                if v.decision_ms == d_close_1
                else []
            )
        ),
        rule_schedule=rules,
        margin_schedules={"ETHUSDT": margins["ETHUSDT"]},
        decision_timestamps_ms=[d_open_1, d_close_1],
    )
    assert res_dust.verdict == "PASS"
    assert res_dust.terminal_status == "FLAT_CLEAN"
    assert bool(res_dust.fills.iloc[-1]["dust_adjusted"]) is True


def test_late_and_impossible_model_envelope_rejected() -> None:
    perp = _make_5m_series(BASE_MS, 6, price=100.0, vol=10_000.0)
    led = _empty_evidenced_funding("BTCUSDT", BASE_MS, BASE_MS + 6 * FIVE_MIN_MS, perp)

    # Impossible envelope: label ends AFTER fit_cutoff_ms -> fail closed immediately!
    bad_env = ModelRef(
        model_id="leak",
        model_version="v0",
        fit_cutoff_ms=BASE_MS,
        fit_completed_ms=BASE_MS + FIVE_MIN_MS,
        valid_from_ms=BASE_MS + FIVE_MIN_MS,
        max_label_end_ms=BASE_MS + 2 * FIVE_MIN_MS,  # > fit_cutoff_ms!
        max_label_available_ms=BASE_MS,
        max_training_input_available_ms=BASE_MS,
        model_digest="sha_bad",
    )
    res_bad = simulate_v2_replay(
        V2ReplayConfig("bad_mod", "E", "ECONOMIC", 1000.0, BASE_MS, BASE_MS + 6 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"BTCUSDT": perp},
        raw_5m_mark_by_symbol={"BTCUSDT": perp},
        funding_by_symbol={"BTCUSDT": led},
        decide=lambda v, s, m: [],
        model_ref=bad_env,
        margin_schedules={"BTCUSDT": _std_margin("BTCUSDT")},
    )
    assert res_bad.verdict == "INVALID"
    assert "MODEL_ENVELOPE_INVALID" in set(res_bad.violations["code"])

    # Valid envelope, but late at BASE_MS (valid_from_ms = BASE_MS + 2*5m) -> blocks Alpha entry!
    late_mod = ModelRef(
        model_id="late",
        model_version="v1",
        fit_cutoff_ms=BASE_MS + FIVE_MIN_MS,
        fit_completed_ms=BASE_MS + 2 * FIVE_MIN_MS,
        valid_from_ms=BASE_MS + 2 * FIVE_MIN_MS,
        max_label_end_ms=BASE_MS + FIVE_MIN_MS,
        max_label_available_ms=BASE_MS + FIVE_MIN_MS,
        max_training_input_available_ms=BASE_MS + FIVE_MIN_MS,
        model_digest="sha_late",
    )
    res_late = simulate_v2_replay(
        V2ReplayConfig("late_mod", "E", "ECONOMIC", 1000.0, BASE_MS, BASE_MS + 6 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"BTCUSDT": perp},
        raw_5m_mark_by_symbol={"BTCUSDT": perp},
        funding_by_symbol={"BTCUSDT": led},
        decide=lambda v, s, m: (
            [TargetOrderIntent("lm1", "glm", "BTCUSDT", 1.0, BASE_MS, BASE_MS, "early_alpha")]
            if v.decision_ms == BASE_MS
            else []
        ),
        model_ref=late_mod,
        margin_schedules={"BTCUSDT": _std_margin("BTCUSDT")},
        decision_timestamps_ms=[BASE_MS],
    )
    assert len(res_late.fills) == 0
    assert "MODEL_TIMING_VIOLATION" in set(res_late.violations["code"])


def test_additional_witnesses_jan1_jan4_jan7_short_gap_missing_slot_no_reset_and_simultaneous_adverse() -> None:
    # 1. Explicit Jan 1 -> Jan 4 FTM control & Jan 7 00:00 extension rejection (both signs!).
    jan1_ms = int(dt.datetime(2025, 1, 1, 0, 0, tzinfo=dt.UTC).timestamp() * 1000)
    jan4_ms = int(dt.datetime(2025, 1, 4, 0, 0, tzinfo=dt.UTC).timestamp() * 1000)
    jan7_ms = int(dt.datetime(2025, 1, 7, 0, 0, tzinfo=dt.UTC).timestamp() * 1000)
    for slot_t, exp_ok in ((jan1_ms, True), (jan4_ms, True), (jan7_ms, False)):
        bar = {
            "open_ms": slot_t,
            "close_ms": slot_t + FIVE_MIN_MS,
            "available_ms": slot_t + FIVE_MIN_MS,
            "open": 0.70, "high": 0.71, "low": 0.69, "close": 0.70, "volume": 500_000.0,
        }
        v_en = evaluate_slot_execution_validity(
            symbol="FTMUSDT", action="enter", decision_ms=slot_t - FIVE_MIN_MS,
            release_ms=slot_t - FIVE_MIN_MS, slot_open_ms=slot_t,
            raw_5m_bar=bar, requested_abs_base_units=168.13,
        )
        v_ex = evaluate_slot_execution_validity(
            symbol="FTMUSDT", action="exit", decision_ms=slot_t - FIVE_MIN_MS,
            release_ms=slot_t - FIVE_MIN_MS, slot_open_ms=slot_t,
            raw_5m_bar=bar, requested_abs_base_units=168.13,
        )
        assert v_en.valid is exp_ok and v_ex.valid is exp_ok

    # 2. Short-side opening gap leaves frozen units intact (-2.0 stays -2.0 on 50% gap down!).
    ov_short = {
        0: {"open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0},
        1: {"open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0},
        2: {"open": 50.0, "high": 50.0, "low": 50.0, "close": 50.0},  # 50% gap down!
        3: {"open": 40.0, "high": 40.0, "low": 40.0, "close": 40.0},  # terminal exit
    }
    p_sg = _make_5m_series(BASE_MS, 6, price=40.0, vol=10_000.0, overrides=ov_short)
    led_sg = _empty_evidenced_funding("SOLUSDT", BASE_MS, BASE_MS + 6 * FIVE_MIN_MS, p_sg)
    res_sg = simulate_v2_replay(
        V2ReplayConfig("short_gap", "E", "ECONOMIC", 1000.0, BASE_MS, BASE_MS + 6 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"SOLUSDT": p_sg},
        raw_5m_mark_by_symbol={"SOLUSDT": p_sg},
        funding_by_symbol={"SOLUSDT": led_sg},
        decide=lambda v, s, m: (
            [TargetOrderIntent("sg1", "gsg", "SOLUSDT", -2.0, BASE_MS + FIVE_MIN_MS, BASE_MS + FIVE_MIN_MS, "short_precommit")]
            if v.decision_ms == BASE_MS + FIVE_MIN_MS
            else (
                [TargetOrderIntent("sg2", "gsg", "SOLUSDT", 0.0, BASE_MS + 2 * FIVE_MIN_MS, BASE_MS + 2 * FIVE_MIN_MS, "terminal_flat", role="terminal")]
                if v.decision_ms == BASE_MS + 2 * FIVE_MIN_MS
                else []
            )
        ),
        margin_schedules={"SOLUSDT": _std_margin("SOLUSDT")},
        decision_timestamps_ms=[BASE_MS + FIVE_MIN_MS, BASE_MS + 2 * FIVE_MIN_MS],
    )
    assert res_sg.verdict == "PASS"
    assert res_sg.fills.iloc[0]["delta_units"] == pytest.approx(-2.0)
    # Short 2 @ 50, close @ 40 -> price P&L = +20.0, turnover = 100+80 = 180, fee @ 10bp = 0.18, net = +19.82.
    assert res_sg.summary["turnover_usdt"] == pytest.approx(180.0)
    assert res_sg.summary["fees_usdt"] == pytest.approx(0.18)
    assert res_sg.summary["net_pnl_usdt"] == pytest.approx(19.82)
    assert res_sg.summary["final_equity_usdt"] == pytest.approx(res_sg.summary["final_cash_usdt"])

    # 3. Missing raw 5m slot in replay -> NO forward search to next surviving row, INVALID!
    # Decide at bar 0 close (BASE_MS + 5m, reference_price=100.0 known); scheduled bar 2 is missing!
    p_drop = _make_5m_series(BASE_MS, 6, price=100.0, vol=10_000.0, drop_indices={2})
    res_miss_slot = simulate_v2_replay(
        V2ReplayConfig("miss_slot", "E", "ECONOMIC", 1000.0, BASE_MS, BASE_MS + 6 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"SOLUSDT": p_drop},
        raw_5m_mark_by_symbol={"SOLUSDT": p_sg},
        funding_by_symbol={"SOLUSDT": led_sg},
        decide=lambda v, s, m: (
            [TargetOrderIntent("ms1", "gms", "SOLUSDT", 1.0, BASE_MS + FIVE_MIN_MS, BASE_MS + FIVE_MIN_MS, "enter_on_missing")]
            if v.decision_ms == BASE_MS + FIVE_MIN_MS
            else []
        ),
        margin_schedules={"SOLUSDT": _std_margin("SOLUSDT")},
        decision_timestamps_ms=[BASE_MS + FIVE_MIN_MS],
    )
    assert res_miss_slot.verdict == "INVALID"
    assert len(res_miss_slot.fills) == 0  # NEVER searched forward to bar 3!
    assert any("missing_raw_5m_slot" in r for r in res_miss_slot.rejections["reasons"].tolist())

    # 4. Simultaneous long-low + short-high adverse bound + unverified margin -> SAFETY_UNVERIFIED!
    # Capital=$200: Long 5 BTC @ 100 (low 85 -> -75), Short 5 ETH @ 100 (high 115 -> -75).
    # Individually either leg loses -75 (eq=125 > MM), closes are both 100 (eq=200),
    # BUT simultaneously equity = 200 - 1 - 150 = 49, and with MM=5% on $1000 = $50 -> BREACH!
    m_long_adv = _make_5m_series(BASE_MS, 6, price=100.0, vol=10_000.0, overrides={2: {"open": 100.0, "high": 100.0, "low": 85.0, "close": 100.0}})
    m_short_adv = _make_5m_series(BASE_MS, 6, price=100.0, vol=10_000.0, overrides={2: {"open": 100.0, "high": 115.0, "low": 100.0, "close": 100.0}})
    res_sim = simulate_v2_replay(
        V2ReplayConfig("sim_adv", "E", "ECONOMIC", 200.0, BASE_MS, BASE_MS + 6 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"BTCUSDT": m_long_adv, "ETHUSDT": m_short_adv},
        raw_5m_mark_by_symbol={"BTCUSDT": m_long_adv, "ETHUSDT": m_short_adv},
        funding_by_symbol={
            "BTCUSDT": _empty_evidenced_funding("BTCUSDT", BASE_MS, BASE_MS + 6 * FIVE_MIN_MS, m_long_adv),
            "ETHUSDT": _empty_evidenced_funding("ETHUSDT", BASE_MS, BASE_MS + 6 * FIVE_MIN_MS, m_short_adv),
        },
        decide=lambda v, s, m: (
            [
                TargetOrderIntent("sa1", "G1", "BTCUSDT", 5.0, BASE_MS, BASE_MS, "long"),
                TargetOrderIntent("sa2", "G2", "ETHUSDT", -5.0, BASE_MS, BASE_MS, "short"),
            ]
            if v.decision_ms == BASE_MS
            else (
                [
                    TargetOrderIntent("sa3", "G1", "BTCUSDT", 0.0, BASE_MS + 3 * FIVE_MIN_MS, BASE_MS + 3 * FIVE_MIN_MS, "flat"),
                    TargetOrderIntent("sa4", "G2", "ETHUSDT", 0.0, BASE_MS + 3 * FIVE_MIN_MS, BASE_MS + 3 * FIVE_MIN_MS, "flat"),
                ]
                if v.decision_ms == BASE_MS + 3 * FIVE_MIN_MS
                else []
            )
        ),
        margin_schedules={"BTCUSDT": _std_margin("BTCUSDT", im=0.05, mm=0.05), "ETHUSDT": _std_margin("ETHUSDT", im=0.05, mm=0.05)},
        decision_timestamps_ms=[BASE_MS, BASE_MS + 3 * FIVE_MIN_MS],
    )
    assert res_sim.summary["liquidation_or_safety_breached"] is True
    assert res_sim.verdict == "INVALID"

    # Unverified margin schedule -> SAFETY_UNVERIFIED diagnostics only (never certifies!).
    res_unv_m = simulate_v2_replay(
        V2ReplayConfig("unv_m", "E", "ECONOMIC", 1000.0, BASE_MS, BASE_MS + 6 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"SOLUSDT": p_sg},
        raw_5m_mark_by_symbol={"SOLUSDT": p_sg},
        funding_by_symbol={"SOLUSDT": led_sg},
        decide=lambda v, s, m: (
            [TargetOrderIntent("um1", "gum", "SOLUSDT", 1.0, BASE_MS, BASE_MS, "enter")]
            if v.decision_ms == BASE_MS
            else (
                [TargetOrderIntent("um2", "gum", "SOLUSDT", 0.0, BASE_MS + 2 * FIVE_MIN_MS, BASE_MS + 2 * FIVE_MIN_MS, "exit")]
                if v.decision_ms == BASE_MS + 2 * FIVE_MIN_MS
                else []
            )
        ),
        margin_schedules={"SOLUSDT": _std_margin("SOLUSDT", provenance="UNVERIFIED")},
        decision_timestamps_ms=[BASE_MS, BASE_MS + 2 * FIVE_MIN_MS],
    )
    assert res_unv_m.verdict == "SAFETY_UNVERIFIED"
    assert not res_unv_m.certification_valid

    # 5. No capital resets across UTC year boundary (2024-12-31 23:50 -> 2025-01-01 00:20)!
    yr_start = int(dt.datetime(2024, 12, 31, 23, 50, tzinfo=dt.UTC).timestamp() * 1000)
    ov_yr = {
        0: {"open": 100.0, "close": 100.0},
        1: {"open": 100.0, "close": 100.0},
        4: {"open": 120.0, "close": 120.0},  # 2025-01-01 00:10 -> +20% unrealized across year boundary!
    }
    p_yr = _make_5m_series(yr_start, 6, price=120.0, vol=10_000.0, overrides=ov_yr)
    led_yr = _empty_evidenced_funding("ETHUSDT", yr_start, yr_start + 6 * FIVE_MIN_MS, p_yr)
    res_yr = simulate_v2_replay(
        V2ReplayConfig("no_reset", "E", "ECONOMIC", 1000.0, yr_start, yr_start + 6 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"ETHUSDT": p_yr},
        raw_5m_mark_by_symbol={"ETHUSDT": p_yr},
        funding_by_symbol={"ETHUSDT": led_yr},
        decide=lambda v, s, m: (
            [TargetOrderIntent("y1", "gy", "ETHUSDT", 2.0, yr_start, yr_start, "enter_2024")]
            if v.decision_ms == yr_start
            else (
                [TargetOrderIntent("y2", "gy", "ETHUSDT", 0.0, yr_start + 3 * FIVE_MIN_MS, yr_start + 3 * FIVE_MIN_MS, "exit_2025")]
                if v.decision_ms == yr_start + 3 * FIVE_MIN_MS
                else []
            )
        ),
        margin_schedules={"ETHUSDT": _std_margin("ETHUSDT")},
        decision_timestamps_ms=[yr_start, yr_start + 3 * FIVE_MIN_MS],
    )
    assert res_yr.verdict == "PASS"
    # 2 * (120 - 100) - (200 + 240)*0.001 = +40.0 - 0.44 = +39.56 carried seamlessly into 2025!
    assert res_yr.summary["final_equity_usdt"] == pytest.approx(1039.56, abs=1e-9)
    assert res_yr.reconciliation["reconciled"]

    # 6. Pre-listing rejection & +-100ms replay sensitivity with ZERO double-counting!
    v_pre = VenueStatusRegistry(
        events=[VenueStatusEvent("SUIUSDT", effective_ms=BASE_MS + 3 * FIVE_MIN_MS, published_ms=BASE_MS, status="ACTIVE")]
    )
    p_sui = _make_5m_series(BASE_MS, 8, price=10.0, vol=100_000.0)
    t_jit = BASE_MS + 4 * FIVE_MIN_MS + 18  # +18ms jitter right after bar 4 open!
    f_jit = pd.DataFrame(
        {
            "funding_time_ms": [t_jit],
            "available_ms": [t_jit],
            "funding_rate": [0.001],
            "interval_hours": [8],
            "mark_price": [float("nan")],
        }
    )
    led_sui = build_funding_ledger_v2(
        f_jit,
        p_sui,
        symbol="SUIUSDT",
        coverage_spec=FundingCoverageSpec(
            symbol="SUIUSDT", coverage_start_ms=BASE_MS, coverage_end_ms=BASE_MS + 8 * FIVE_MIN_MS,
            coverage_status="EVIDENCED_COMPLETE", jitter_tolerance_ms=8 * HOUR_MS,
        ),
    )
    for shift_ms, exp_n_fund in ((-100, 0), (0, 1), (100, 1)):
        res_j = simulate_v2_replay(
            V2ReplayConfig(
                f"jit_{shift_ms}", "E", "ECONOMIC", 1000.0, BASE_MS, BASE_MS + 8 * FIVE_MIN_MS,
                funding_boundary_shift_ms=shift_ms,
            ),
            raw_5m_perp_by_symbol={"SUIUSDT": p_sui},
            raw_5m_mark_by_symbol={"SUIUSDT": p_sui},
            funding_by_symbol={"SUIUSDT": led_sui},
            decide=lambda v, s, m: (
                [TargetOrderIntent("pre1", "gp", "SUIUSDT", 10.0, BASE_MS, BASE_MS, "pre_listing_try")]
                if v.decision_ms == BASE_MS
                else (
                    [TargetOrderIntent("live1", "gl", "SUIUSDT", 10.0, BASE_MS + 3 * FIVE_MIN_MS, BASE_MS + 3 * FIVE_MIN_MS, "enter_at_bar4")]
                    if v.decision_ms == BASE_MS + 3 * FIVE_MIN_MS
                    else (
                        [TargetOrderIntent("live2", "gl", "SUIUSDT", 0.0, BASE_MS + 5 * FIVE_MIN_MS, BASE_MS + 5 * FIVE_MIN_MS, "exit_at_bar6")]
                        if v.decision_ms == BASE_MS + 5 * FIVE_MIN_MS
                        else []
                    )
                )
            ),
            venue_registry=v_pre,
            margin_schedules={"SUIUSDT": _std_margin("SUIUSDT")},
            decision_timestamps_ms=[BASE_MS, BASE_MS + 3 * FIVE_MIN_MS, BASE_MS + 5 * FIVE_MIN_MS],
        )
        assert res_j.verdict == "PASS"
        assert len(res_j.funding_events) == exp_n_fund
        assert res_j.reconciliation["reconciled"]
        # Pre-listing attempt at bar 1 was cleanly rejected!
        assert any("pre_listing" in r for r in res_j.rejections["reasons"].tolist())


def test_r1_regressions_b_to_e_funding_completeness_symbol_binding_release_and_settlement() -> None:
    # B: Full held-interval funding completeness across 110 short 5m chunks (9h10m > 8h cadence).
    p_long = _make_5m_series(BASE_MS, 115, price=100.0, vol=10_000.0)
    led_empty_complete = build_funding_ledger_v2(
        pd.DataFrame(columns=["funding_time_ms", "available_ms", "funding_rate", "interval_hours", "mark_price"]),
        p_long,
        symbol="BTCUSDT",
        coverage_spec=FundingCoverageSpec(
            symbol="BTCUSDT",
            coverage_start_ms=BASE_MS,
            coverage_end_ms=BASE_MS + 115 * FIVE_MIN_MS,
            coverage_status="EVIDENCED_COMPLETE",
            expected_cadence_hours=8,
        ),
    )
    res_b = simulate_v2_replay(
        V2ReplayConfig("r1_b", "E", "ECONOMIC", 500.0, BASE_MS, BASE_MS + 115 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"BTCUSDT": p_long},
        raw_5m_mark_by_symbol={"BTCUSDT": p_long},
        funding_by_symbol={"BTCUSDT": led_empty_complete},
        decide=lambda v, s, m: (
            [TargetOrderIntent("b0", "gb", "BTCUSDT", 2.0, BASE_MS, BASE_MS, "enter")]
            if v.decision_ms == BASE_MS
            else (
                [TargetOrderIntent("b1", "gb", "BTCUSDT", 0.0, BASE_MS + 110 * FIVE_MIN_MS, BASE_MS + 110 * FIVE_MIN_MS, "exit")]
                if v.decision_ms == BASE_MS + 110 * FIVE_MIN_MS
                else []
            )
        ),
        margin_schedules={"BTCUSDT": _std_margin("BTCUSDT")},
        decision_timestamps_ms=[BASE_MS, BASE_MS + 110 * FIVE_MIN_MS],
    )
    assert not res_b.certification_valid
    assert not res_b.replay_valid
    assert "FUNDING_INTEGRITY_ERROR" in set(res_b.violations["code"])

    # C: Wrong-symbol funding ledger bound to BTCUSDT MUST NOT settle or certify!
    p_short = _make_5m_series(BASE_MS, 10, price=100.0, vol=10_000.0)
    f_eth = pd.DataFrame(
        {
            "funding_time_ms": [BASE_MS + 2 * FIVE_MIN_MS],
            "available_ms": [BASE_MS + 2 * FIVE_MIN_MS],
            "funding_rate": [0.001],
            "interval_hours": [8],
            "mark_price": [float("nan")],
        }
    )
    led_eth = build_funding_ledger_v2(
        f_eth,
        p_short,
        symbol="ETHUSDT",
        coverage_spec=FundingCoverageSpec("ETHUSDT", BASE_MS, BASE_MS + 10 * FIVE_MIN_MS, "EVIDENCED_COMPLETE"),
    )
    res_c = simulate_v2_replay(
        V2ReplayConfig("r1_c", "E", "ECONOMIC", 500.0, BASE_MS, BASE_MS + 10 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"BTCUSDT": p_short},
        raw_5m_mark_by_symbol={"BTCUSDT": p_short},
        funding_by_symbol={"BTCUSDT": led_eth},
        decide=lambda v, s, m: (
            [TargetOrderIntent("c0", "gc", "BTCUSDT", 2.0, BASE_MS, BASE_MS, "in")]
            if v.decision_ms == BASE_MS
            else (
                [TargetOrderIntent("c1", "gc", "BTCUSDT", 0.0, BASE_MS + 3 * FIVE_MIN_MS, BASE_MS + 3 * FIVE_MIN_MS, "out")]
                if v.decision_ms == BASE_MS + 3 * FIVE_MIN_MS
                else []
            )
        ),
        margin_schedules={"BTCUSDT": _std_margin("BTCUSDT")},
        decision_timestamps_ms=[BASE_MS, BASE_MS + 3 * FIVE_MIN_MS],
    )
    assert not res_c.certification_valid
    assert res_c.summary["funding_usdt"] == pytest.approx(0.0)
    assert "FUNDING_SYMBOL_MISMATCH" in set(res_c.violations["code"])

    # D: Unreleased funding prefix invariance (both verified-delayed debit and unverified credit)
    # AND verified-delayed release resolving accurately when due!
    def _run_d(verified: bool, rate: float) -> tuple[tuple[int, float, float, float, float], float, float]:
        e_ms = BASE_MS + 2 * FIVE_MIN_MS + 1
        rel_ms = e_ms + 3 * FIVE_MIN_MS
        f_d = pd.DataFrame(
            {
                "funding_time_ms": [e_ms],
                "available_ms": [rel_ms],
                "funding_rate": [rate],
                "interval_hours": [8],
                "mark_price": [float("nan")],
            }
        )
        led_d = build_funding_ledger_v2(
            f_d,
            p_short,
            symbol="BTCUSDT",
            coverage_spec=FundingCoverageSpec("BTCUSDT", BASE_MS, BASE_MS + 10 * FIVE_MIN_MS, "EVIDENCED_COMPLETE"),
            feature_release_verified=verified,
        )
        seen_pre: list[tuple[int, float, float, float, float]] = []
        seen_post: list[float] = []

        def _dec(view: AsofMarketView, state: FilledAccountState, model: ModelRef | None):
            if view.decision_ms == BASE_MS + 3 * FIVE_MIN_MS:
                seen_pre.append(
                    (
                        len(view.funding_features["BTCUSDT"]),
                        state.confirmed_cash_usdt,
                        state.usable_cash_usdt,
                        state.pending_funding_debits_usdt,
                        state.unreleased_funding_credits_usdt,
                    )
                )
            if view.decision_ms == BASE_MS + 6 * FIVE_MIN_MS:
                seen_post.append(state.confirmed_cash_usdt)
            if view.decision_ms == BASE_MS:
                return [TargetOrderIntent("d0", "gd", "BTCUSDT", 2.0, BASE_MS, BASE_MS, "in")]
            if view.decision_ms == BASE_MS + 3 * FIVE_MIN_MS:
                return [TargetOrderIntent("d1", "gd", "BTCUSDT", 0.0, view.decision_ms, view.decision_ms, "out")]
            return []

        r_d = simulate_v2_replay(
            V2ReplayConfig("r1_d", "E", "ECONOMIC", 500.0, BASE_MS, BASE_MS + 10 * FIVE_MIN_MS),
            raw_5m_perp_by_symbol={"BTCUSDT": p_short},
            raw_5m_mark_by_symbol={"BTCUSDT": p_short},
            funding_by_symbol={"BTCUSDT": led_d},
            decide=_dec,
            margin_schedules={"BTCUSDT": _std_margin("BTCUSDT")},
            decision_timestamps_ms=[BASE_MS + k * FIVE_MIN_MS for k in range(9)],
        )
        assert r_d.verdict == "PASS" and r_d.reconciliation["reconciled"]
        return seen_pre[0], seen_post[0], float(r_d.summary["final_cash_usdt"])

    pre_v1, post_v1, fin_v1 = _run_d(True, 0.001)
    pre_v2, post_v2, fin_v2 = _run_d(True, 0.002)
    assert pre_v1 == pre_v2 == (0, 499.8, 499.8, 0.0, 0.0)
    # After release at T+5m+1ms, k=6 resolves the real debit into visible cash!
    assert post_v1 == pytest.approx(499.4, abs=1e-9) and fin_v1 == pytest.approx(499.4, abs=1e-9)
    assert post_v2 == pytest.approx(499.2, abs=1e-9) and fin_v2 == pytest.approx(499.2, abs=1e-9)

    pre_u1, post_u1, fin_u1 = _run_d(False, -0.001)
    pre_u2, post_u2, fin_u2 = _run_d(False, -0.002)
    assert pre_u1 == pre_u2 == (0, 499.8, 499.8, 0.0, 0.0)
    assert post_u1 == post_u2 == pytest.approx(499.6, abs=1e-9)  # Unverified stays withheld from policy
    assert fin_u1 == pytest.approx(499.8, abs=1e-9) and fin_u2 == pytest.approx(500.0, abs=1e-9)

    # E1: STOP_AT_LAST_ACTIVE stops funding at FTM ceiling (excludes ceiling+1ms) while STOP_AT_SETTLEMENT includes it.
    t_ftm0 = FTM_CEIL_MS - 3 * FIVE_MIN_MS
    p_ftm = _make_5m_series(t_ftm0, 9, price=100.0, vol=10_000.0)
    f_ftm_post = pd.DataFrame(
        {
            "funding_time_ms": [FTM_CEIL_MS + 1],
            "available_ms": [FTM_CEIL_MS + 1],
            "funding_rate": [0.001],
            "interval_hours": [8],
            "mark_price": [float("nan")],
        }
    )
    led_ftm_e = build_funding_ledger_v2(
        f_ftm_post,
        p_ftm,
        symbol="FTMUSDT",
        coverage_spec=FundingCoverageSpec("FTMUSDT", t_ftm0, t_ftm0 + 9 * FIVE_MIN_MS, "EVIDENCED_COMPLETE"),
    )
    spec_last_active = VenueSettlementSpec(
        "FTMUSDT", FTM_CEIL_MS + FIVE_MIN_MS, 100.0, t_ftm0, "STOP_AT_LAST_ACTIVE",
        provenance_id="syn_sla", source_hash="sha_sla",
    )
    r_sla = simulate_v2_replay(
        V2ReplayConfig("r1_e1a", "E", "ECONOMIC", 500.0, t_ftm0, t_ftm0 + 9 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"FTMUSDT": p_ftm},
        raw_5m_mark_by_symbol={"FTMUSDT": p_ftm},
        funding_by_symbol={"FTMUSDT": led_ftm_e},
        decide=lambda v, s, m: (
            [TargetOrderIntent("e0", "ge", "FTMUSDT", -2.0, t_ftm0, t_ftm0, "short")]
            if v.decision_ms == t_ftm0
            else []
        ),
        venue_registry=VenueStatusRegistry(settlements=[spec_last_active]),
        margin_schedules={"FTMUSDT": _std_margin("FTMUSDT")},
        decision_timestamps_ms=[t_ftm0],
    )
    assert r_sla.verdict == "PASS" and len(r_sla.settlements) == 1
    assert r_sla.summary["funding_usdt"] == pytest.approx(0.0, abs=1e-12)

    spec_at_settle = VenueSettlementSpec(
        "FTMUSDT", FTM_CEIL_MS + FIVE_MIN_MS, 100.0, t_ftm0, "STOP_AT_SETTLEMENT",
        provenance_id="syn_sas", source_hash="sha_sas",
    )
    r_sas = simulate_v2_replay(
        V2ReplayConfig("r1_e1b", "E", "ECONOMIC", 500.0, t_ftm0, t_ftm0 + 9 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"FTMUSDT": p_ftm},
        raw_5m_mark_by_symbol={"FTMUSDT": p_ftm},
        funding_by_symbol={"FTMUSDT": led_ftm_e},
        decide=lambda v, s, m: (
            [TargetOrderIntent("e1", "ge", "FTMUSDT", -2.0, t_ftm0, t_ftm0, "short")]
            if v.decision_ms == t_ftm0
            else []
        ),
        venue_registry=VenueStatusRegistry(settlements=[spec_at_settle]),
        margin_schedules={"FTMUSDT": _std_margin("FTMUSDT")},
        decision_timestamps_ms=[t_ftm0],
    )
    assert r_sas.verdict == "PASS" and len(r_sas.settlements) == 1
    assert r_sas.summary["funding_usdt"] == pytest.approx(0.20, abs=1e-12)

    # E2: Unpublished settlement price does NOT leak into policy-visible cash before published_ms,
    # and resolves accurately AT/AFTER published_ms!
    def _run_e2(px: float) -> tuple[float, float, float]:
        spec_late = VenueSettlementSpec(
            "BTCUSDT", BASE_MS + 2 * FIVE_MIN_MS, px, BASE_MS + 6 * FIVE_MIN_MS,
            provenance_id="syn_late_settle", source_hash="sha_late_settle",
        )
        vis_k3: list[float] = []
        vis_k6: list[float] = []

        def _dec(view: AsofMarketView, state: FilledAccountState, model: ModelRef | None):
            if view.decision_ms == BASE_MS + 3 * FIVE_MIN_MS:
                vis_k3.append(state.confirmed_cash_usdt)
            if view.decision_ms == BASE_MS + 6 * FIVE_MIN_MS:
                vis_k6.append(state.confirmed_cash_usdt)
            if view.decision_ms == BASE_MS:
                return [TargetOrderIntent("es0", "ges", "BTCUSDT", 2.0, BASE_MS, BASE_MS, "in")]
            return []

        r_e2 = simulate_v2_replay(
            V2ReplayConfig("r1_e2", "E", "ECONOMIC", 500.0, BASE_MS, BASE_MS + 10 * FIVE_MIN_MS),
            raw_5m_perp_by_symbol={"BTCUSDT": p_short},
            raw_5m_mark_by_symbol={"BTCUSDT": p_short},
            funding_by_symbol={"BTCUSDT": _empty_evidenced_funding("BTCUSDT", BASE_MS, BASE_MS + 10 * FIVE_MIN_MS, p_short)},
            decide=_dec,
            venue_registry=VenueStatusRegistry(settlements=[spec_late]),
            margin_schedules={"BTCUSDT": _std_margin("BTCUSDT")},
            decision_timestamps_ms=[BASE_MS + k * FIVE_MIN_MS for k in range(9)],
        )
        assert r_e2.verdict == "PASS" and r_e2.reconciliation["reconciled"]
        return vis_k3[0], vis_k6[0], float(r_e2.summary["final_cash_usdt"])

    k3_100, k6_100, fin_100 = _run_e2(100.0)
    k3_110, k6_110, fin_110 = _run_e2(110.0)
    assert k3_100 == k3_110 == pytest.approx(499.8, abs=1e-9)
    assert k6_100 == pytest.approx(499.8, abs=1e-9) and fin_100 == pytest.approx(499.8, abs=1e-9)
    assert k6_110 == pytest.approx(519.8, abs=1e-9) and fin_110 == pytest.approx(519.8, abs=1e-9)


def test_r1_regressions_f_to_k_pit_cap_margin_clock_bridge_and_supersession() -> None:
    p_base = _make_5m_series(BASE_MS, 10, price=100.0, vol=10_000.0)
    led_base = _empty_evidenced_funding("BTCUSDT", BASE_MS, BASE_MS + 10 * FIVE_MIN_MS, p_base)

    # F1: PIT halt at decision OR release cannot be cured by active fill slot.
    pit_dec_halt = pd.DataFrame(
        {"available_ms": [BASE_MS, BASE_MS + FIVE_MIN_MS], "venue_tradable": [False, True], "venue_reason": ["halted", "active"]}
    )
    r_f_dec = simulate_v2_replay(
        V2ReplayConfig("r1_f1", "E", "ECONOMIC", 500.0, BASE_MS, BASE_MS + 10 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"BTCUSDT": p_base},
        raw_5m_mark_by_symbol={"BTCUSDT": p_base},
        funding_by_symbol={"BTCUSDT": led_base},
        decide=lambda v, s, m: (
            [TargetOrderIntent("f0", "gf", "BTCUSDT", 2.0, BASE_MS, BASE_MS, "in")]
            if v.decision_ms == BASE_MS
            else []
        ),
        pit_status_by_symbol={"BTCUSDT": pit_dec_halt},
        margin_schedules={"BTCUSDT": _std_margin("BTCUSDT")},
        decision_timestamps_ms=[BASE_MS],
    )
    assert r_f_dec.fills.empty

    pit_rel_halt = pd.DataFrame(
        {
            "available_ms": [BASE_MS, BASE_MS + FIVE_MIN_MS, BASE_MS + 2 * FIVE_MIN_MS],
            "venue_tradable": [True, False, True],
            "venue_reason": ["active", "halted", "active"],
        }
    )
    r_f_rel = simulate_v2_replay(
        V2ReplayConfig("r1_f2", "E", "ECONOMIC", 500.0, BASE_MS, BASE_MS + 10 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"BTCUSDT": p_base},
        raw_5m_mark_by_symbol={"BTCUSDT": p_base},
        funding_by_symbol={"BTCUSDT": led_base},
        decide=lambda v, s, m: (
            [TargetOrderIntent("f1", "gf", "BTCUSDT", 2.0, BASE_MS, BASE_MS + FIVE_MIN_MS, "delayed")]
            if v.decision_ms == BASE_MS
            else []
        ),
        pit_status_by_symbol={"BTCUSDT": pit_rel_halt},
        margin_schedules={"BTCUSDT": _std_margin("BTCUSDT")},
        decision_timestamps_ms=[BASE_MS],
    )
    assert r_f_rel.fills.empty

    # F2: Hard 1% participation ceiling cannot be bypassed by raising config max_account_slot_participation to 2%.
    p_thin = _make_5m_series(BASE_MS, 10, price=100.0, vol=10_000.0, overrides={1: {"volume": 100.0}})
    r_f_cap = simulate_v2_replay(
        V2ReplayConfig("r1_f3", "E", "ECONOMIC", 500.0, BASE_MS, BASE_MS + 10 * FIVE_MIN_MS, max_account_slot_participation=0.02),
        raw_5m_perp_by_symbol={"BTCUSDT": p_thin},
        raw_5m_mark_by_symbol={"BTCUSDT": p_thin},
        funding_by_symbol={"BTCUSDT": led_base},
        decide=lambda v, s, m: (
            [TargetOrderIntent("fc", "gfc", "BTCUSDT", 2.0, BASE_MS, BASE_MS, "2pct_try")]
            if v.decision_ms == BASE_MS
            else []
        ),
        margin_schedules={"BTCUSDT": _std_margin("BTCUSDT")},
        decision_timestamps_ms=[BASE_MS],
    )
    assert r_f_cap.fills.empty and not r_f_cap.certification_valid
    assert "INVALID_PARTICIPATION_CEILING" in set(r_f_cap.violations["code"])

    # G1: Gap fill at 200 (ref 100) requiring 600 IM on 500 capital is rejected BEFORE fill!
    p_gap = _make_5m_series(
        BASE_MS, 8, price=100.0, vol=10_000.0,
        overrides={k: {"open": 200.0, "high": 200.0, "low": 200.0, "close": 200.0} for k in (1, 2, 3, 4)},
    )
    r_g_gap = simulate_v2_replay(
        V2ReplayConfig("r1_g1", "E", "ECONOMIC", 500.0, BASE_MS, BASE_MS + 8 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"BTCUSDT": p_gap},
        raw_5m_mark_by_symbol={"BTCUSDT": p_gap},
        funding_by_symbol={"BTCUSDT": _empty_evidenced_funding("BTCUSDT", BASE_MS, BASE_MS + 8 * FIVE_MIN_MS, p_gap)},
        decide=lambda v, s, m: (
            [TargetOrderIntent("g0", "gg", "BTCUSDT", 6.0, BASE_MS, BASE_MS, "gap_entry", reference_price=100.0)]
            if v.decision_ms == BASE_MS
            else []
        ),
        margin_schedules={"BTCUSDT": _std_margin("BTCUSDT", im=0.50, mm=0.02)},
        decision_timestamps_ms=[BASE_MS],
    )
    assert r_g_gap.fills.empty and not r_g_gap.certification_valid
    assert "INSUFFICIENT_ENTRY_MARGIN" in set(r_g_gap.violations["code"])

    # G2 & G3: Expired margin schedule and wrong-symbol margin schedule cannot certify!
    sched_exp = SymbolMarginSchedule(
        "BTCUSDT", (MarginTierSpec(1_000_000.0, 0.10, 0.02),),
        "DOCUMENTED_DOMINATING_BOUND", "exp", "sha_exp",
        effective_start_ms=BASE_MS - 2 * FIVE_MIN_MS, effective_end_ms=BASE_MS,
    )
    r_g_exp = simulate_v2_replay(
        V2ReplayConfig("r1_g2", "E", "ECONOMIC", 500.0, BASE_MS, BASE_MS + 8 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"BTCUSDT": p_base.iloc[:8]},
        raw_5m_mark_by_symbol={"BTCUSDT": p_base.iloc[:8]},
        funding_by_symbol={"BTCUSDT": led_base},
        decide=lambda v, s, m: (
            [TargetOrderIntent("ge0", "gge", "BTCUSDT", 2.0, BASE_MS, BASE_MS, "in")]
            if v.decision_ms == BASE_MS
            else (
                [TargetOrderIntent("ge1", "gge", "BTCUSDT", 0.0, BASE_MS + 3 * FIVE_MIN_MS, BASE_MS + 3 * FIVE_MIN_MS, "out")]
                if v.decision_ms == BASE_MS + 3 * FIVE_MIN_MS
                else []
            )
        ),
        margin_schedules={"BTCUSDT": sched_exp},
        decision_timestamps_ms=[BASE_MS, BASE_MS + 3 * FIVE_MIN_MS],
    )
    assert not r_g_exp.certification_valid
    assert "EXPIRED_MARGIN_SCHEDULE" in set(r_g_exp.violations["code"])

    r_g_sym = simulate_v2_replay(
        V2ReplayConfig("r1_g3", "E", "ECONOMIC", 500.0, BASE_MS, BASE_MS + 8 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"BTCUSDT": p_base.iloc[:8]},
        raw_5m_mark_by_symbol={"BTCUSDT": p_base.iloc[:8]},
        funding_by_symbol={"BTCUSDT": led_base},
        decide=lambda v, s, m: (
            [TargetOrderIntent("gs0", "ggs", "BTCUSDT", 2.0, BASE_MS, BASE_MS, "in")]
            if v.decision_ms == BASE_MS
            else (
                [TargetOrderIntent("gs1", "ggs", "BTCUSDT", 0.0, BASE_MS + 3 * FIVE_MIN_MS, BASE_MS + 3 * FIVE_MIN_MS, "out")]
                if v.decision_ms == BASE_MS + 3 * FIVE_MIN_MS
                else []
            )
        ),
        margin_schedules={"BTCUSDT": _std_margin("ETHUSDT")},
        decision_timestamps_ms=[BASE_MS, BASE_MS + 3 * FIVE_MIN_MS],
    )
    assert not r_g_sym.certification_valid
    assert "MARGIN_SCHEDULE_SYMBOL_MISMATCH" in set(r_g_sym.violations["code"])

    # H1: Malformed raw bar claiming availability before close_ms is rejected AND excluded from view!
    p_pre = _make_5m_series(BASE_MS - 2 * FIVE_MIN_MS, 10, price=100.0, vol=10_000.0)
    p_bad_clk = p_pre.copy()
    p_bad_clk.loc[3, "available_ms"] = BASE_MS  # open=BASE_MS+5m, close=BASE_MS+10m, claims avail=BASE_MS!
    p_bad_clk.loc[3, ["close", "high"]] = 123.0
    seen_ref: list[float | None] = []
    r_h1 = simulate_v2_replay(
        V2ReplayConfig("r1_h1", "E", "ECONOMIC", 500.0, BASE_MS, BASE_MS + 8 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"BTCUSDT": p_bad_clk},
        raw_5m_mark_by_symbol={"BTCUSDT": p_pre},
        funding_by_symbol={"BTCUSDT": led_base},
        decide=lambda v, s, m: (seen_ref.append(v.reference_prices.get("BTCUSDT")), [])[1],
        margin_schedules={"BTCUSDT": _std_margin("BTCUSDT")},
        decision_timestamps_ms=[BASE_MS],
    )
    assert seen_ref == [100.0]
    assert not r_h1.certification_valid
    assert "RAW_BAR_CLOCK_INCONSISTENCY" in set(r_h1.violations["code"])

    # H2: Mid-bar authorized_start_ms (BASE_MS + 1) invokes ZERO pre-start callbacks!
    seen_dec_ms: list[int] = []
    r_h2 = simulate_v2_replay(
        V2ReplayConfig("r1_h2", "E", "ECONOMIC", 500.0, BASE_MS + 1, BASE_MS + 9 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"BTCUSDT": p_base},
        raw_5m_mark_by_symbol={"BTCUSDT": p_base},
        funding_by_symbol={"BTCUSDT": led_base},
        decide=lambda v, s, m: (seen_dec_ms.append(v.decision_ms), [])[1],
        margin_schedules={"BTCUSDT": _std_margin("BTCUSDT")},
        decision_timestamps_ms=[BASE_MS + k * FIVE_MIN_MS for k in range(9)],
    )
    assert r_h2.verdict == "PASS"
    assert seen_dec_ms and min(seen_dec_ms) >= BASE_MS + 1

    # I: State-independent fixed add targets 1.6 -> 2.2 -> 0 (grid step 1) MUST have ZERO state feedback!
    p_i = _make_5m_series(BASE_MS, 9, price=100.0, vol=10_000.0, overrides={7: {"open": 110.0, "high": 110.0, "low": 110.0, "close": 110.0}})
    rule_i = MarketFilterRule(
        "BTCUSDT", Decimal("1"), Decimal("0.01"), Decimal("1"), Decimal("100"), Decimal("10"),
        BASE_MS - 2 * FIVE_MIN_MS, BASE_MS + 9 * FIVE_MIN_MS, BASE_MS - 2 * FIVE_MIN_MS, "oracle", "sha_i",
    )
    acts_i = {BASE_MS: 1.6, BASE_MS + 2 * FIVE_MIN_MS: 2.2, BASE_MS + 6 * FIVE_MIN_MS: 0.0}
    b_i = run_attribution_bridge_replay(
        run_id="r1_i",
        initial_capital_usdt=500.0,
        authorized_start_ms=BASE_MS,
        authorized_end_ms=BASE_MS + 9 * FIVE_MIN_MS,
        raw_5m_perp_by_symbol={"BTCUSDT": p_i},
        raw_5m_mark_by_symbol={"BTCUSDT": p_i},
        funding_by_symbol={"BTCUSDT": _empty_evidenced_funding("BTCUSDT", BASE_MS, BASE_MS + 9 * FIVE_MIN_MS, p_i)},
        decide=lambda v, s, m: (
            [TargetOrderIntent(f"i_{v.decision_ms}", "gi", "BTCUSDT", acts_i[v.decision_ms], v.decision_ms, v.decision_ms, "fixed")]
            if v.decision_ms in acts_i
            else []
        ),
        rule_schedule=MarketRuleSchedule([rule_i]),
        margin_schedules={"BTCUSDT": _std_margin("BTCUSDT")},
        decision_timestamps_ms=list(acts_i),
    )
    assert b_i.attribution_status == "RESOLVED"
    assert b_i.arm_G.fills["delta_units"].tolist() == [1.0, 1.0, -2.0]
    assert b_i.arm_X.fills["delta_units"].tolist() == [1.0, 1.0, -2.0]
    assert abs(b_i.state_feedback_usdt) < 1e-8

    # I2: Fractional reduction (50% trim) preserves cohort identity across E/G/O/X!
    b_i2 = run_attribution_bridge_replay(
        run_id="r1_i2",
        initial_capital_usdt=500.0,
        authorized_start_ms=BASE_MS,
        authorized_end_ms=BASE_MS + 9 * FIVE_MIN_MS,
        raw_5m_perp_by_symbol={"BTCUSDT": p_i},
        raw_5m_mark_by_symbol={"BTCUSDT": p_i},
        funding_by_symbol={"BTCUSDT": _empty_evidenced_funding("BTCUSDT", BASE_MS, BASE_MS + 9 * FIVE_MIN_MS, p_i)},
        decide=lambda v, s, m: (
            [TargetOrderIntent("t0", "gt", "BTCUSDT", 2.4, BASE_MS, BASE_MS, "open")]
            if v.decision_ms == BASE_MS
            else (
                [
                    TargetOrderIntent(
                        "t1", "gt", "BTCUSDT", 1.2, v.decision_ms, v.decision_ms, "half_trim", reduction_fraction=0.5
                    )
                ]
                if v.decision_ms == BASE_MS + 2 * FIVE_MIN_MS
                else (
                    [TargetOrderIntent("t2", "gt", "BTCUSDT", 0.0, v.decision_ms, v.decision_ms, "close")]
                    if v.decision_ms == BASE_MS + 6 * FIVE_MIN_MS
                    else []
                )
            )
        ),
        rule_schedule=MarketRuleSchedule([rule_i]),
        margin_schedules={"BTCUSDT": _std_margin("BTCUSDT")},
        decision_timestamps_ms=[BASE_MS, BASE_MS + 2 * FIVE_MIN_MS, BASE_MS + 6 * FIVE_MIN_MS],
    )
    assert b_i2.attribution_status == "RESOLVED"
    assert b_i2.arm_G.fills["delta_units"].tolist() == [2.0, -1.0, -1.0]
    assert b_i2.arm_X.fills["delta_units"].tolist() == [2.0, -1.0, -1.0]
    assert abs(b_i2.state_feedback_usdt) < 1e-8
    assert b_i2.arm_G.fills["cohort_id"].nunique() == 1

    # K: Cross-slot explicit supersession cancels pending delayed order immediately (zero ghost fills!).
    def _dec_k(v: AsofMarketView, s: FilledAccountState, m: ModelRef | None):
        if v.decision_ms == BASE_MS:
            return [TargetOrderIntent("old", "gk", "BTCUSDT", 2.0, BASE_MS, BASE_MS + 3 * FIVE_MIN_MS, "delayed")]
        if v.decision_ms == BASE_MS + FIVE_MIN_MS:
            return [
                TargetOrderIntent(
                    "cancel", "gk", "BTCUSDT", 0.0, v.decision_ms, v.decision_ms, "cancel", supersedes_intent_id="old"
                )
            ]
        return []

    r_k = simulate_v2_replay(
        V2ReplayConfig("r1_k", "E", "ECONOMIC", 500.0, BASE_MS, BASE_MS + 9 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"BTCUSDT": p_base.iloc[:9]},
        raw_5m_mark_by_symbol={"BTCUSDT": p_base.iloc[:9]},
        funding_by_symbol={"BTCUSDT": led_base},
        decide=_dec_k,
        margin_schedules={"BTCUSDT": _std_margin("BTCUSDT")},
        decision_timestamps_ms=[BASE_MS, BASE_MS + FIVE_MIN_MS],
    )
    assert r_k.verdict == "PASS" and r_k.fills.empty
    sup = r_k.attempts.loc[r_k.attempts["status"] == "superseded"]
    assert len(sup) == 1
    assert sup.iloc[0]["intent_id"] == "old"
    assert sup.iloc[0]["superseded_by_intent_id"] == "cancel"


def test_r2_composition_regressions_efgh_resolved_halt_single_settlement_pit_nan_role_margin_and_delayed_marks() -> None:
    # E1: Historical halt resolved BEFORE entry MUST NOT suppress lawful pre-ceiling funding debit,
    # while a later unbroken terminal halt still cuts off post-halt funding!
    t0_ftm = FTM_CEIL_MS - 3 * FIVE_MIN_MS
    p_ftm = _make_5m_series(t0_ftm - 2 * FIVE_MIN_MS, 12, price=100.0, vol=10_000.0)
    f_ftm = pd.DataFrame(
        {
            "funding_time_ms": [FTM_CEIL_MS - FIVE_MIN_MS],
            "available_ms": [FTM_CEIL_MS - FIVE_MIN_MS],
            "funding_rate": [0.001],
            "interval_hours": [8],
            "mark_price": [float("nan")],
        }
    )
    led_ftm = build_funding_ledger_v2(
        f_ftm,
        p_ftm,
        symbol="FTMUSDT",
        coverage_spec=FundingCoverageSpec("FTMUSDT", t0_ftm, t0_ftm + 9 * FIVE_MIN_MS, "EVIDENCED_COMPLETE"),
    )
    spec_ftm = VenueSettlementSpec(
        "FTMUSDT", FTM_CEIL_MS + FIVE_MIN_MS, 100.0, FTM_CEIL_MS - 4 * FIVE_MIN_MS,
        "STOP_AT_LAST_ACTIVE", provenance_id="r2_e1", source_hash="sha_r2_e1",
    )
    ev_resolved = [
        VenueStatusEvent("FTMUSDT", FTM_CEIL_MS - 9 * FIVE_MIN_MS, FTM_CEIL_MS - 9 * FIVE_MIN_MS, "HALTED"),
        VenueStatusEvent("FTMUSDT", FTM_CEIL_MS - 8 * FIVE_MIN_MS, FTM_CEIL_MS - 8 * FIVE_MIN_MS, "ACTIVE"),
    ]
    r_e1 = simulate_v2_replay(
        V2ReplayConfig("r2_e1", "E", "ECONOMIC", 500.0, t0_ftm, t0_ftm + 9 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"FTMUSDT": p_ftm},
        raw_5m_mark_by_symbol={"FTMUSDT": p_ftm},
        funding_by_symbol={"FTMUSDT": led_ftm},
        decide=lambda v, s, m: (
            [TargetOrderIntent("e1_0", "ge1", "FTMUSDT", 1.0, t0_ftm, t0_ftm, "enter")]
            if v.decision_ms == t0_ftm
            else []
        ),
        venue_registry=VenueStatusRegistry(ev_resolved, [spec_ftm]),
        margin_schedules={"FTMUSDT": _std_margin("FTMUSDT")},
        decision_timestamps_ms=[t0_ftm],
    )
    assert r_e1.certification_valid and r_e1.verdict == "PASS"
    assert r_e1.summary["funding_usdt"] == pytest.approx(-0.10, abs=1e-9)

    # Resolved old halt + later terminal halt before settlement -> cutoff is start of terminal halt!
    reg_term = VenueStatusRegistry(
        [
            VenueStatusEvent("BTCUSDT", BASE_MS - 9 * FIVE_MIN_MS, BASE_MS - 9 * FIVE_MIN_MS, "HALTED"),
            VenueStatusEvent("BTCUSDT", BASE_MS - 8 * FIVE_MIN_MS, BASE_MS - 8 * FIVE_MIN_MS, "ACTIVE"),
            VenueStatusEvent("BTCUSDT", BASE_MS + 3 * FIVE_MIN_MS, BASE_MS + 3 * FIVE_MIN_MS, "HALTED"),
            VenueStatusEvent("BTCUSDT", BASE_MS + 4 * FIVE_MIN_MS, BASE_MS + 4 * FIVE_MIN_MS, "DELISTED"),
        ],
        [
            VenueSettlementSpec(
                "BTCUSDT", BASE_MS + 5 * FIVE_MIN_MS, 100.0, BASE_MS,
                "STOP_AT_LAST_ACTIVE", provenance_id="r2_e1b", source_hash="sha_r2_e1b",
            )
        ],
    )
    cut_ms, cut_err = reg_term.funding_cutoff_for_settlement(
        reg_term.next_settlement_for("BTCUSDT", BASE_MS)  # type: ignore[arg-type]
    )
    assert cut_err is None and cut_ms == BASE_MS + 3 * FIVE_MIN_MS

    # E2: One documented venue settlement CANNOT apply twice or allow post-settlement fills!
    p_base = _make_5m_series(BASE_MS - 2 * FIVE_MIN_MS, 12, price=100.0, vol=10_000.0)
    led_base = _empty_evidenced_funding("BTCUSDT", BASE_MS, BASE_MS + 9 * FIVE_MIN_MS, p_base)
    spec_once = VenueSettlementSpec(
        "BTCUSDT", BASE_MS + 2 * FIVE_MIN_MS, 110.0, BASE_MS + 2 * FIVE_MIN_MS,
        provenance_id="r2_e2", source_hash="sha_r2_e2",
    )
    r_e2 = simulate_v2_replay(
        V2ReplayConfig("r2_e2", "E", "ECONOMIC", 500.0, BASE_MS, BASE_MS + 9 * FIVE_MIN_MS),
        raw_5m_perp_by_symbol={"BTCUSDT": p_base},
        raw_5m_mark_by_symbol={"BTCUSDT": p_base},
        funding_by_symbol={"BTCUSDT": led_base},
        decide=lambda v, s, m: (
            [TargetOrderIntent("s0", "gs", "BTCUSDT", 1.0, BASE_MS, BASE_MS, "first")]
            if v.decision_ms == BASE_MS
            else (
                [TargetOrderIntent("s3", "gs", "BTCUSDT", 1.0, v.decision_ms, v.decision_ms, "post_settle_try")]
                if v.decision_ms == BASE_MS + 3 * FIVE_MIN_MS
                else (
                    [TargetOrderIntent("s6", "gs", "BTCUSDT", 0.0, v.decision_ms, v.decision_ms, "flat")]
                    if v.decision_ms == BASE_MS + 6 * FIVE_MIN_MS
                    else []
                )
            )
        ),
        venue_registry=VenueStatusRegistry(settlements=[spec_once]),
        margin_schedules={"BTCUSDT": _std_margin("BTCUSDT")},
        decision_timestamps_ms=[BASE_MS, BASE_MS + 3 * FIVE_MIN_MS, BASE_MS + 6 * FIVE_MIN_MS],
    )
    assert len(r_e2.settlements) == 1
    assert len(r_e2.fills) == 1
    assert r_e2.summary["settlement_pnl_usdt"] == pytest.approx(10.0, abs=1e-9)
    assert any("instrument_settled" in r for r in r_e2.rejections["reasons"].tolist())

    # F: NaN, non-boolean, missing mandatory PIT status, and stale-True-before-NaN MUST all fail closed!
    bad_pits = [
        pd.DataFrame({"available_ms": [BASE_MS, BASE_MS + 2 * FIVE_MIN_MS], "venue_tradable": [float("nan"), True]}),
        pd.DataFrame({"available_ms": [BASE_MS - FIVE_MIN_MS, BASE_MS], "venue_tradable": [True, float("nan")]}),
        pd.DataFrame({"available_ms": [BASE_MS], "venue_tradable": ["True"]}),
        pd.DataFrame({"available_ms": [BASE_MS], "venue_tradable": [1]}),
        pd.DataFrame({"available_ms": [BASE_MS], "oi_ready": [True]}),
    ]
    for idx_f, bad_pit in enumerate(bad_pits):
        r_f = simulate_v2_replay(
            V2ReplayConfig(f"r2_f_{idx_f}", "E", "ECONOMIC", 500.0, BASE_MS, BASE_MS + 9 * FIVE_MIN_MS),
            raw_5m_perp_by_symbol={"BTCUSDT": p_base},
            raw_5m_mark_by_symbol={"BTCUSDT": p_base},
            funding_by_symbol={"BTCUSDT": led_base},
            decide=lambda v, s, m: (
                [TargetOrderIntent("f0", "gf", "BTCUSDT", 2.0, BASE_MS, BASE_MS, "enter")]
                if v.decision_ms == BASE_MS
                else (
                    [TargetOrderIntent("f3", "gf", "BTCUSDT", 0.0, v.decision_ms, v.decision_ms, "exit")]
                    if v.decision_ms == BASE_MS + 3 * FIVE_MIN_MS
                    else []
                )
            ),
            pit_status_by_symbol={"BTCUSDT": bad_pit},
            margin_schedules={"BTCUSDT": _std_margin("BTCUSDT")},
            decision_timestamps_ms=[BASE_MS, BASE_MS + 3 * FIVE_MIN_MS],
        )
        assert not r_f.certification_valid and r_f.fills.empty, f"idx={idx_f} verdict={r_f.verdict}"
        assert "MALFORMED_PIT_STATUS" in set(r_f.violations["code"])

    # G: Exposure-based initial margin applies identically to role="terminal" and role="safety" on opens/adds/flips!
    p_gap = _make_5m_series(
        BASE_MS - 2 * FIVE_MIN_MS, 11, price=100.0, vol=10_000.0,
        overrides={k: {"open": 200.0, "high": 200.0, "low": 200.0, "close": 200.0} for k in (3, 4, 5, 6)},
    )
    led_gap = _empty_evidenced_funding("BTCUSDT", BASE_MS, BASE_MS + 9 * FIVE_MIN_MS, p_gap)
    for role_lbl in ("terminal", "safety"):
        for side_u in (6.0, -6.0):
            r_g = simulate_v2_replay(
                V2ReplayConfig(f"r2_g_{role_lbl}_{side_u:g}", "E", "ECONOMIC", 500.0, BASE_MS, BASE_MS + 9 * FIVE_MIN_MS),
                raw_5m_perp_by_symbol={"BTCUSDT": p_gap},
                raw_5m_mark_by_symbol={"BTCUSDT": p_gap},
                funding_by_symbol={"BTCUSDT": led_gap},
                decide=lambda v, s, m, rl=role_lbl, su=side_u: (
                    [TargetOrderIntent("g0", "gg", "BTCUSDT", su, BASE_MS, BASE_MS, "gap_open", role=rl)]  # type: ignore[arg-type]
                    if v.decision_ms == BASE_MS
                    else (
                        [TargetOrderIntent("g3", "gg", "BTCUSDT", 0.0, v.decision_ms, v.decision_ms, "flat", role=rl)]  # type: ignore[arg-type]
                        if v.decision_ms == BASE_MS + 3 * FIVE_MIN_MS
                        else []
                    )
                ),
                margin_schedules={"BTCUSDT": _std_margin("BTCUSDT", im=0.50, mm=0.02)},
                decision_timestamps_ms=[BASE_MS, BASE_MS + 3 * FIVE_MIN_MS],
            )
            assert not r_g.certification_valid and r_g.fills.empty
            assert "INSUFFICIENT_ENTRY_MARGIN" in set(r_g.violations["code"])

    # H: When BOTH perp and mark streams are delayed (unreleased), perturbing unpublished mark close
    # MUST NOT leak through last_accounting_mark into policy-visible asof_mark_price or margin_snapshot!
    def _run_h_delayed(unpub_close: float) -> tuple[list[tuple[float, float]], bool]:
        p_del = p_base.copy()
        m_del = p_base.copy()
        p_del["available_ms"] = p_del["available_ms"] + 10 * FIVE_MIN_MS
        m_del["available_ms"] = m_del["available_ms"] + 10 * FIVE_MIN_MS
        # Bar at BASE_MS + FIVE_MIN_MS is index 3 in p_base (started at BASE_MS - 2*5m).
        m_del.loc[3, ["close", "high"]] = unpub_close
        seen_h: list[tuple[float, float]] = []

        def _dec_h(v: AsofMarketView, s: FilledAccountState, m: ModelRef | None):
            if v.decision_ms == BASE_MS + 2 * FIVE_MIN_MS and "BTCUSDT" in s.positions:
                seen_h.append((s.positions["BTCUSDT"].asof_mark_price, s.margin_snapshot.equity_usdt))
            if v.decision_ms == BASE_MS:
                return [TargetOrderIntent("h0", "gh", "BTCUSDT", 2.0, BASE_MS, BASE_MS, "enter")]
            if v.decision_ms == BASE_MS + 3 * FIVE_MIN_MS:
                return [TargetOrderIntent("h3", "gh", "BTCUSDT", 0.0, v.decision_ms, v.decision_ms, "exit")]
            return []

        r_h = simulate_v2_replay(
            V2ReplayConfig("r2_h", "E", "ECONOMIC", 500.0, BASE_MS, BASE_MS + 9 * FIVE_MIN_MS),
            raw_5m_perp_by_symbol={"BTCUSDT": p_del},
            raw_5m_mark_by_symbol={"BTCUSDT": m_del},
            funding_by_symbol={"BTCUSDT": _empty_evidenced_funding("BTCUSDT", BASE_MS, BASE_MS + 9 * FIVE_MIN_MS, m_del)},
            decide=_dec_h,
            margin_schedules={"BTCUSDT": _std_margin("BTCUSDT")},
            decision_timestamps_ms=[BASE_MS + k * FIVE_MIN_MS for k in range(9)],
        )
        return seen_h, r_h.certification_valid

    h_101, ok_101 = _run_h_delayed(101.0)
    h_107, ok_107 = _run_h_delayed(107.0)
    assert ok_101 and ok_107
    assert h_101 == h_107 == [(100.0, 499.8)]
