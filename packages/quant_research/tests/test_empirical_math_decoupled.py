"""Synthetic regression coverage for the Research 2.0 empirical math APIs."""

import numpy as np
import pandas as pd
import pytest
from quant_research._common import DAY, ResearchError
from quant_research.exit_contract import STAGED_EXIT_CONTRACTS
from quant_research.ml_research.empirical import (
    IndexedMarketSeries,
    build_daily_mtm_panel,
    build_synthetic_market_series,
    compute_inverse_concurrency_weights,
    compute_psr_and_dsr,
    fit_fold_transformer,
    paired_calendar_block_bootstrap,
    replay_candidate_event,
)
from quant_research.ml_research.empirical.contracts import (
    EXEC_FRAME_MS,
    HOLDOUT_CUTOFF_MS,
    MAX_HOLD_MS,
)
from quant_research.records import LookaheadError


def test_exit_contract_hashes_match_archive():
    # Captured by evaluating the contracts at archive/research-1.0-v1.5-final.
    assert {name: contract.contract_hash for name, contract in STAGED_EXIT_CONTRACTS.items()} == {
        "INTRADAY_STAGED_EXIT_V1": "0688f9a8e23af1c9be5d05b7733f50375728fc0a2c724a07e46356cf1101b526",
        "SWING_SHORT_STAGED_EXIT_V1": "e82f67e6c24262132f1cfa14b9c6ecdc11cb4e6d86580aac65a62cdb0035f74b",
        "SWING_MEDIUM_STAGED_EXIT_V1": "eedcd71d810e5a7e2eef4469ca4ccfaa930dcca987212fd3ed3d4a2f5be00103",
        "DONCHIAN_ATR_STAGED_TRAIL_V1": "89d86709a72783c2ac3f400d47ef4a73da74299cbd00e91d7a6b4fa51daf6e88",
        "STUDY2_PURE_RANGE_STAGED_24H_V1": "2cfffe17681a4be26cc89275b76eeedba88be2fa73070e5327543931ff981243",
    }


@pytest.fixture
def event_and_bars():
    midnight = HOLDOUT_CUTOFF_MS - 3 * DAY
    entry = midnight - 2 * EXEC_FRAME_MS
    opens = entry + np.arange(4) * EXEC_FRAME_MS
    bars = pd.DataFrame(
        {
            "open_ms": opens,
            "close_ms": opens + EXEC_FRAME_MS,
            "open": [10.037, 10.04, 10.04, 10.04],
            "high": [10.08, 10.08, 10.08, 10.35],
            "low": [10.01, 10.01, 10.01, 10.01],
            "close": [10.04, 10.05, 10.04, 10.30],
        }
    )
    event = {
        "event_id": "SYNTH:cross-midnight",
        "symbol": "LINKUSDT",
        "direction": 1,
        "decision_ms": entry - EXEC_FRAME_MS,
        "actionable_ms": entry,
        "next_eligible_5m_open_ms": entry,
        "atr_pct_14": 0.005,
    }
    return event, bars, midnight


@pytest.mark.parametrize("synthetic_series", [False, True])
def test_replay_funding_link_grid_and_daily_mtm(event_and_bars, synthetic_series):
    event, bars, midnight = event_and_bars
    funding_ms = [midnight - EXEC_FRAME_MS, midnight + EXEC_FRAME_MS]
    funding_rates = [0.001, -0.002]
    if synthetic_series:
        series = build_synthetic_market_series(
            "LINKUSDT",
            open_ms=bars["open_ms"].to_numpy(),
            close_ms=bars["close_ms"].to_numpy(),
            open_px=bars["open"].to_numpy(),
            high_px=bars["high"].to_numpy(),
            low_px=bars["low"].to_numpy(),
            close_px=bars["close"].to_numpy(),
            funding_time_ms=funding_ms,
            funding_rate=funding_rates,
        )
    else:
        funding = pd.DataFrame({"funding_time_ms": funding_ms, "funding_rate": funding_rates})
        series = IndexedMarketSeries.from_dataframes("LINKUSDT", bars, funding_df=funding)

    adverse = replay_candidate_event(event, series, scenario="S5_ADVERSE_FUNDING_1X")
    signed = replay_candidate_event(event, series, scenario="S1_BASE")
    assert adverse.hard_stop_price == 9.917
    assert adverse.take_profit_price == 10.278
    assert adverse.exit_reason == "TAKE_PROFIT_2R"
    debit, credit = adverse.funding_events
    assert debit.applied_cashflow_r == debit.raw_cashflow_r < 0
    assert credit.raw_cashflow_r > 0
    assert credit.applied_cashflow_r == 0
    assert adverse.net_r == pytest.approx(signed.net_r - credit.raw_cashflow_r)

    panel = build_daily_mtm_panel(
        [adverse],
        {"LINKUSDT": series},
        start_ms=midnight - DAY,
        end_ms=midnight + DAY,
    )
    assert panel.open_at_close_days == 1
    assert panel.nonzero_mtm_days == 2
    assert panel.conservation_passed
    assert abs(panel.daily_mtm_r.sum() - adverse.net_r) < 1e-12


@pytest.mark.parametrize("offset", [0, EXEC_FRAME_MS])
def test_holdout_cannot_be_reached_or_extended(event_and_bars, offset):
    event, bars, _ = event_and_bars
    boundary = HOLDOUT_CUTOFF_MS + offset
    edge_bars = bars.iloc[:1].assign(open_ms=boundary - EXEC_FRAME_MS, close_ms=boundary)
    with pytest.raises(ResearchError, match="holdout"):
        IndexedMarketSeries.from_dataframes("LINKUSDT", edge_bars, holdout_cutoff_ms=boundary + DAY)

    series = IndexedMarketSeries.from_dataframes("LINKUSDT", bars)
    entry = boundary - MAX_HOLD_MS
    late_event = dict(event, decision_ms=entry, actionable_ms=entry, next_eligible_5m_open_ms=entry)
    with pytest.raises(ResearchError, match="holdout"):
        replay_candidate_event(late_event, series, holdout_cutoff_ms=boundary + DAY)
    with pytest.raises(ResearchError, match="holdout"):
        build_daily_mtm_panel(
            [],
            {},
            start_ms=boundary - DAY,
            end_ms=boundary,
            holdout_cutoff_ms=boundary + DAY,
        )


def test_replay_rejects_entry_before_actionability(event_and_bars):
    event, bars, _ = event_and_bars
    series = IndexedMarketSeries.from_dataframes("LINKUSDT", bars)
    event["actionable_ms"] += 1
    with pytest.raises(LookaheadError, match="next_eligible_5m_open_ms < actionable_ms"):
        replay_candidate_event(event, series)


def test_training_uniqueness_weights_and_fold_transformer():
    entries = np.array([0, 5, 20])
    weights = compute_inverse_concurrency_weights(entries, entries + 10)
    np.testing.assert_allclose(weights, [0.9, 0.9, 1.2], atol=1e-12)

    train = pd.DataFrame({"symbol": ["BTCUSDT"] * 6, "feature": [1, 2, 3, 4, 5, np.nan]})
    transformer = fit_fold_transformer(train, np.arange(6), np.ones(6), ["feature"])
    assert transformer.selected_base_features == ("feature",)
    assert transformer.medians == {"feature": 3.0}
    assert transformer.means == {"feature": 3.0}
    validation = pd.DataFrame({"symbol": ["BTCUSDT"] * 2, "feature": [np.nan, 1000]})
    feature_column = transformer.design_columns.index("feature")
    np.testing.assert_allclose(transformer.transform(validation)[:, feature_column], [0.0, 6.0])


def test_synthetic_psr_dsr_and_paired_bootstrap():
    daily_returns = np.tile([-0.1, 0.03, 0.18, 0.04, -0.07, 0.15], 8)
    stats = compute_psr_and_dsr(daily_returns, m_primary=4, cross_trial_sr_std=0.1)
    assert stats["m_conservative"] == 9
    assert stats["unannualized_daily_sharpe"] == round(
        daily_returns.mean() / daily_returns.std(ddof=1), 6
    )
    assert 0 < stats["dsr_conservative"] < stats["dsr_primary"] < stats["psr_vs_zero"] < 1

    bootstrap = paired_calendar_block_bootstrap(
        daily_returns,
        daily_returns - 0.125,
        block_days_list=(14, 21),
        n_resamples=64,
    )
    assert bootstrap["sum_diff_r"] == 6
    assert bootstrap["mean_diff_r_per_day"] == 0.125
    for result in bootstrap["blocks"].values():
        assert result["ci95"] == [0.125, 0.125]
        assert result["one_sided_p"] == round(1 / 65, 6)
