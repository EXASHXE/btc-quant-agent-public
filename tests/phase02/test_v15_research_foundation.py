from dataclasses import replace
from decimal import Decimal

import pytest
from test_v13_exp0_admission_and_funnel import M5, START, SYMBOL, bar, market, pin

from quant_core.market_context.contracts import FundingPoint, OiPoint
from quant_core.strategy_contracts import StrategyEvaluationInput
from quant_research import funnel_auditor
from quant_research._common import DAY, HOUR, D, ResearchError
from quant_research.costs import CostModel, FundingCashflow, fill
from quant_research.data_store import MarketTape
from quant_research.exit_attribution import (
    ExitRejection,
    ForwardBar,
    ModeledExit,
    attribute_funnel_attrition,
    forward_horizon_scorecard,
    observe_forward_horizons,
)
from quant_research.exp0_causal_adapter import funding_points
from quant_research.funnel_auditor import (
    TREND_PULLBACK_SHADOW_V1,
    CausalPublication,
    DecisionCut,
    LaneSpec,
    PublicationStatus,
    audit_funnel,
)
from quant_research.interfaces import EntrySignal, ExitPlan, Target, TradeIntent
from quant_research.metrics import (
    calculate_metrics,
    deflated_sharpe_ratio,
    r_metrics,
    sharpe_profile,
)
from quant_research.multi_horizon_replay import (
    TIER_3_ALL_TAKER_LABEL,
    run_fixed_episode_friction_stress,
)
from quant_research.records import Funding, MarketSlice
from quant_research.simulator import SimulationConfig, SimulationResult, Trade


@pytest.fixture
def overnight_replay():
    costs = CostModel(D(0), D(0), D(0), D(0))
    config = SimulationConfig(START, START + 2 * DAY, costs, initial_equity_usdt=D(1000))
    opened_ms = START + HOUR
    partial_ms = START + 4 * HOUR
    close_ms = START + DAY + HOUR
    entry = EntrySignal(
        "episode-a", SYMBOL, START, "LONG", "TREND", "UP", D(99), D(101), START + 2 * HOUR
    )
    plan = ExitPlan(D(95), (Target("TP1", D(110), D("0.5")),), D(5), 48 * HOUR)
    opened = fill(
        costs,
        time_ms=opened_ms,
        sign=1,
        quantity=D(2),
        reference_price=D(100),
        reason="ENTRY",
        entry=True,
    )
    exits = (
        fill(
            costs,
            time_ms=partial_ms,
            sign=1,
            quantity=D(1),
            reference_price=D(110),
            reason="TP1",
            target=True,
        ),
        fill(
            costs,
            time_ms=close_ms,
            sign=1,
            quantity=D(1),
            reference_price=D(120),
            reason="TIME_EXIT",
        ),
    )
    funding = (
        FundingCashflow(START + 8 * HOUR, D(1), D("0.03"), D(100), "ARCHIVED_MARK", D(-3)),
        FundingCashflow(START + DAY, D(1), D("-0.02"), D(100), "ARCHIVED_MARK", D(2)),
    )
    trade = Trade(
        TradeIntent(entry, plan),
        opened,
        exits,
        funding,
        D(10),
        D(30),
        D(0),
        D(0),
        D(-1),
        D(29),
        D("2.9"),
    )
    return SimulationResult(config, pin("spec"), (SYMBOL,), (), (trade,), 0, 0, 0, 0, ())


def test_fixed_episodes_scale_adverse_debit_and_price_tier_3(overnight_replay):
    scenarios = run_fixed_episode_friction_stress(overnight_replay)
    for label, expected in (("1x", "3"), ("1.5x", "4.5"), ("2x", "6")):
        scenario = scenarios[label]
        debit = D(expected)
        assert scenario.episode_ids == ("episode-a",)
        assert scenario.funding_reconciliation.signed_funding_pnl_usdt == -1
        assert scenario.stressed_adverse_funding_debit_usdt == debit
        assert scenario.adverse_funding_net_pnl_usdt == 30 - debit
        assert scenario.adverse_funding_cumulative_net_r == (30 - debit) / 10
    tier = scenarios[TIER_3_ALL_TAKER_LABEL]
    assert tier.fixed_episode_parity and tier.stressed_adverse_funding_debit_usdt == 3
    assert tier.costs.taker_fee == D("0.0005")
    assert tier.costs.entry_slippage_bps == tier.costs.exit_slippage_bps == 4
    (trade,) = tier.result.trades
    assert all(row.liquidity == "TAKER" for row in (trade.opened, *trade.exits))


def test_mtm_daily_marks_remaining_quantity_and_respects_midnight(overnight_replay):
    tape = MarketTape(
        SYMBOL,
        {
            "5m": (
                bar(START + DAY - M5, price=D(90)),
                bar(START + DAY, price=D(200)),
            )
        },
        (),
        (),
    )
    marks = calculate_metrics(overnight_replay, tapes=(tape,))
    assert marks["drawdown_basis"] == "REALIZED_CASHFLOW"
    mtm = marks["mark_to_market"]
    assert mtm["basis"] == "MARK_TO_MARKET_5M_CLOSE"
    assert mtm["raw_calendar_days"] == 2
    first, second = mtm["daily_series"]
    assert first["equity_usdt"] == 997 and first["unrealized_pnl_usdt"] == -10
    assert first["return"] == D("-0.003") and mtm["max_drawdown_percent"] == D("0.3")
    assert second["equity_usdt"] == 1029 and second["unrealized_pnl_usdt"] == 0
    assert round(second["return"], 12) == round(D(32) / 997, 12)
    assert mtm["daily_sharpe_profile"]["raw_calendar_days"] == 2
    with pytest.raises(ResearchError, match="Missing 5m mark"):
        calculate_metrics(overnight_replay, tapes=(replace(tape, bars={"5m": ()}),))


def test_dsr_effective_days_reduce_confidence_and_calendar_days_stay_explicit(overnight_replay):
    returns = [D("1.1")] * 24 + [D(-1)] * 24
    profile = sharpe_profile(returns)
    assert profile["observations"] == profile["raw_calendar_days"] == 48
    assert 3 <= profile["n_eff_days"] < 48
    adjusted = deflated_sharpe_ratio(profile, [], 1)
    unadjusted = deflated_sharpe_ratio({**profile, "n_eff_days": D(48)}, [], 1)
    assert D("0.5") < adjusted["value"] < unadjusted["value"]
    assert deflated_sharpe_ratio({**profile, "n_eff_days": D("2.5")}, [], 1)["value"] is None
    gapped = sharpe_profile(returns, day_indices=range(0, 48 * 10, 10))
    assert gapped["n_eff_days"] == 48

    start = overnight_replay.config.start_ms
    first = replace(overnight_replay, config=SimulationConfig(start, start + HOUR), trades=())
    second = replace(
        overnight_replay, config=SimulationConfig(start + HOUR, start + DAY), trades=()
    )
    assert r_metrics([first, second])["daily_sharpe_profile"]["raw_calendar_days"] == 1


def test_exit_attrition_counts_first_rejections_with_both_denominators():
    rows = (None, *ExitRejection, ExitRejection.ENTRY_ZONE)
    result = attribute_funnel_attrition(rows)
    assert (result["assessed_count"], result["passed_count"], result["rejected_count"]) == (8, 1, 7)
    assert tuple(result["by_reason"]) == tuple(ExitRejection)
    zone = result["by_reason"]["ENTRY_ZONE"]
    assert zone["count"] == 2 and zone["share_of_assessed"] == D("0.25")
    assert round(zone["share_of_rejected"], 12) == round(D(2) / 7, 12)
    assert attribute_funnel_attrition([None])["by_reason"]["FRICTION"]["share_of_rejected"] is None
    with pytest.raises(ValueError):
        attribute_funnel_attrition(["UNRECOGNIZED"])


def test_forward_scorecard_separates_horizon_marks_exits_expiry_and_gaps():
    def observe(entry, bars, *, episode_id="same", direction="SHORT", through=120, **events):
        return observe_forward_horizons(
            episode_id,
            entry_ms=entry,
            entry_price=D(100),
            direction=direction,
            bars=bars,
            bar_width_ms=HOUR,
            data_through_ms=entry + through * HOUR,
            **events,
        )

    def path(entry, length, *, high=110, low=85, close=90):
        return tuple(
            ForwardBar(entry + i * HOUR, entry + (i + 1) * HOUR, D(high), D(low), D(close))
            for i in range(length)
        )

    early = observe(
        0, path(0, 4), through=4, modeled_exit=ModeledExit(2 * HOUR, D("0.03")), expiry_ms=2 * HOUR
    )
    late = observe(HOUR, path(HOUR, 120), direction="LONG")
    gapped = observe(
        0,
        path(0, 1) + path(2 * HOUR, 1),
        episode_id="gap",
        modeled_exit=ModeledExit(HOUR, D("-0.02")),
    )
    assert [row.horizon_hours for row in early] == [1, 4, 6, 12, 24, 48, 72, 96, 120]
    assert early[0].forward_return == D("0.1") and early[0].modeled_exit_return is None
    assert early[1].expired and early[1].hold_duration_ms == 2 * HOUR
    assert early[2].censor_reason == "OBSERVATION_END" and early[2].forward_return is None
    assert gapped[1].censor_reason == "DATA_GAP" and gapped[1].observed_duration_ms == HOUR
    scorecard = forward_horizon_scorecard(late + gapped + early + early)
    assert scorecard == forward_horizon_scorecard(early + gapped + late)
    row = scorecard["4h"]
    assert row["episode_count"] == 2 and row["complete_count"] == row["censored_count"] == 1
    assert row["mean_mfe"] == D("0.15") and row["mean_mae"] == D("0.1")
    assert row["expired_count"] == 1 and row["modeled_exit_count"] == 2
    assert row["mean_modeled_exit_return"] == D("0.005")
    assert row["mean_hold_duration_ms"] == Decimal(3 * HOUR) / 2
    assert scorecard["24h"]["bucket"] == "SWING_SHORT"
    assert scorecard["120h"]["bucket"] == "SWING_MEDIUM"
    assert scorecard["120h"]["mean_mfe"] is None
    with pytest.raises(ValueError, match="Conflicting"):
        forward_horizon_scorecard((early[0], replace(early[0], mfe=D(0))))


@pytest.mark.parametrize(
    "rate,failure",
    [
        (D("0.0001"), None),
        (D("0.03"), "TREND_FUNDING_CROWDED"),
        (None, "TREND_FUNDING_UNAVAILABLE"),
    ],
)
def test_trend_funnel_consumes_only_causal_settlements(monkeypatch, rate, failure):
    cycle = START + M5
    cut = DecisionCut("cohort", "fold", "SYNTHETIC", SYMBOL, cycle)
    late = Funding(SYMBOL, cycle, cycle, D("0.07"))
    rows = (late,) if rate is None else (Funding(SYMBOL, START, START, rate), late)
    view = replace(market(cycle), funding=rows)
    points = funding_points(view)
    assert points[-1] == FundingPoint(SYMBOL, cycle, cycle, None, late.rate)
    monkeypatch.setattr(funnel_auditor, "_trend_geometry", lambda *_: (True, True, True, START))
    publication = CausalPublication(
        cut, pin("publication"), PublicationStatus.VALID, cycle, view, cycle
    )
    lane = LaneSpec(TREND_PULLBACK_SHADOW_V1, pin("trend"))
    (row,) = audit_funnel((cut,), (publication,), (lane,), stage_2a=True).rows
    assert row.first_failure == failure


def test_oi_funnel_accepts_core_base_unit_with_certificate():
    view = MarketSlice(SYMBOL, START, {"5m": market(START).bars["5m"][-3:]})
    digest = pin("publication")
    inputs = StrategyEvaluationInput(
        digest, START, START, SYMBOL, "TEST", "SYNTHETIC", digest, view.bars, (), (), {}
    )
    previous = OiPoint(
        SYMBOL,
        START - 2 * M5,
        START - M5,
        START - M5,
        D(100),
        unit="BASE",
        base_asset="BTC",
        unit_evidence_sha=pin("unit"),
        unit_available_ms=START - 3 * M5,
    )
    latest = replace(
        previous, event_ms=START - M5, available_ms=START, receipt_ms=START, quantity=D(109)
    )
    assert funnel_auditor._oi_masks((previous, latest), inputs, START) == (
        "OI_ELIGIBLE",
        "OI_ELIGIBLE",
        "OI_LAG",
    )
    assert (
        funnel_auditor._oi_masks((previous, replace(latest, unit_evidence_sha=None)), inputs, START)
        == ("OI_MISSING_OR_UNCERTIFIED",) * 3
    )
