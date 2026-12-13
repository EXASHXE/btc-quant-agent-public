"""Dedicated offline synthetic end-to-end tests for R22 S2 deterministic bar studies."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pandas as pd
import pytest
from quant_research._common import DAY, HOUR, ZERO, D, ResearchError
from quant_research.ml_data.contracts import FRAME_MS
from quant_research.r22.lifecycle import Terms
from quant_research.r22.market import DEV_CUTOFF_MS, DEV_START_MS, project_memory_stream
from quant_research.r22.replay_adapter import (
    BASE_PROXY_COST,
    build_bar_replay_bundle,
    evaluate_replay,
    preslice_memory_frame,
)
from quant_research.r22.s2_bar_studies import (
    BTC_RETEST_STUDY_SPEC,
    ETH_RECOVERY_STUDY_SPEC,
    BtcRetestConfig,
    DevGrantContract,
    EthRecoveryConfig,
    _main,
    _make_ohlc_row,
    build_synthetic_btc_retest_fixture,
    build_synthetic_eth_recovery_fixture,
    load_dev_study_bundle,
    make_btc_retest_policy,
    make_eth_recovery_policy,
    run_btc_retest_suite,
    run_dev_granted_study,
    run_eth_recovery_suite,
    run_synthetic_smoke_all,
)
from quant_research.records import LookaheadError

W5 = FRAME_MS["5m"]


def test_study_identities_are_distinct_from_closed_identities():
    for spec in (ETH_RECOVERY_STUDY_SPEC, BTC_RETEST_STUDY_SPEC):
        assert spec.generator_kind == "DETERMINISTIC"
        assert spec.no_maker_fill_claim is True
        assert spec.candidate_id != spec.control_id
        assert spec.candidate_id not in spec.excluded_closed_identities
        assert spec.control_id not in spec.excluded_closed_identities
        assert "H33" in spec.excluded_closed_identities
        assert "H34" in spec.excluded_closed_identities
        assert "TRIAL_34_QNET_4H_24H_V1" in spec.excluded_closed_identities
    assert "R21_F1_A" in ETH_RECOVERY_STUDY_SPEC.excluded_closed_identities
    assert "LEGACY_BR_DIRECTION" in BTC_RETEST_STUDY_SPEC.excluded_closed_identities


def test_eth_spot_supported_recovery_end_to_end_and_paired_uncertainty():
    bundle, cfg, terms = build_synthetic_eth_recovery_fixture()
    suite = run_eth_recovery_suite(bundle, terms=terms, candidate_config=cfg)
    assert suite.quality == "SYNTHETIC"
    assert suite.off_grid_funding_collisions_count == 2
    assert suite.spot_missing_bars_count == 3  # bars 52..54 spot halt
    assert len(suite.scenarios) == 4  # 2 cost x 2 funding order

    base_pf, base_ff, adv_pf, adv_ff = suite.scenarios
    # Exact S1 conservation on every scenario and account.
    for sc in suite.scenarios:
        assert sc.candidate.account.accounting_conservation_error == ZERO
        assert sc.control.account.accounting_conservation_error == ZERO
        assert sc.cash_account.total_net_pnl == ZERO
        assert sc.cash_account.flat_days == sc.cash_account.total_days

    # Off-grid +7ms funding/stop collision produces strictly different Control NAV under PF vs FF!
    assert base_pf.control.account.final_nav > base_ff.control.account.final_nav
    assert adv_pf.control.account.final_nav > adv_ff.control.account.final_nav

    # Adverse friction strictly reduces net P&L vs Base friction for both Candidate and Control!
    assert adv_pf.candidate.account.final_nav < base_pf.candidate.account.final_nav
    assert adv_pf.control.account.final_nav < base_pf.control.account.final_nav

    # Candidate avoids fake perp-only rebound (Episode 2) and outperforms Control in both views.
    assert base_pf.common_state.total_originating_opportunities == 3
    assert base_pf.common_state.control_only_filled == 1
    assert base_pf.candidate.account.final_nav > base_pf.control.account.final_nav
    assert base_pf.candidate.account.terminal_flattened is True


def test_eth_spot_halt_spanning_expiry_records_declined_spot_halt():
    # Build a focused synthetic ETH trace where spot is halted across the ENTIRE recovery window.
    base_ms = DEV_START_MS + 40 * DAY
    cfg = EthRecoveryConfig(
        require_spot_acceptance=True,
        macro_bars=4,
        macro_lookback=2,
        trend_min_return=D("0.01"),
        pullback_bars=2,
        atr_blocks=2,
        pullback_min_atr=D("0.40"),
        pullback_max_atr=D("2.50"),
        accept_bars=2,
        setup_expiry_bars=4,
        spot_vol_lookback=4,
        spot_vol_ratio_min=D("0.50"),
        stop_buffer_atr=D("0.30"),
        target_r=D("2.0"),
        max_hold_bars=12,
    )
    terms = Terms(D("0.01"), D("0.001"), D("0.10"), D("0.05"), 1_000, 3_000)
    perp_rows, mark_rows, spot_rows = [], [], []

    def add(i: int, o: float, h: float, lo: float, c: float, spot_ok: bool = True) -> None:
        om = base_ms + i * W5
        perp_rows.append(_make_ohlc_row(om, W5, o, h, lo, c, vol=400.0))
        mark_rows.append(_make_ohlc_row(om, W5, o, h, lo, c, vol=400.0))
        if spot_ok:
            spot_rows.append(_make_ohlc_row(om, W5, o, h, lo, c, vol=400.0))

    # 8 warmup bars rising 2000 -> 2080
    px = 2000.0
    for i in range(8):
        add(i, px, px + 12, px - 2, px + 10)
        px += 10.0
    eval_start = base_ms + 8 * W5
    # Pullback block (bars 8..9): 2080 -> 2056 (high 2082, low 2054)
    add(8, 2080, 2082, 2066, 2068)
    add(9, 2068, 2070, 2054, 2056)
    # Recovery window (bars 10..15): perp rallies above 2082 while SPOT IS HALTED throughout!
    for j in range(6):
        add(10 + j, 2056 + j * 10, 2092 + j * 10, 2055 + j * 10, 2088 + j * 10, spot_ok=False)

    end_ms = base_ms + 17 * W5
    perp_s = project_memory_stream(
        pd.DataFrame(perp_rows),
        instrument="ETHUSDT",
        dataset="klines",
        frame="5m",
        start_ms=base_ms,
        end_ms=end_ms,
    )
    mark_s = project_memory_stream(
        pd.DataFrame(mark_rows),
        instrument="ETHUSDT",
        dataset="mark_klines",
        frame="5m",
        start_ms=base_ms,
        end_ms=end_ms,
    )
    spot_s = project_memory_stream(
        pd.DataFrame(spot_rows),
        instrument="ETHUSDT",
        dataset="klines",
        frame="5m",
        market_type="spot",
        start_ms=base_ms,
        end_ms=end_ms,
    )
    bundle = build_bar_replay_bundle(
        perp_stream=perp_s,
        mark_stream=mark_s,
        spot_stream=spot_s,
        eval_start_ms=eval_start,
        eval_end_ms=end_ms,
        terms=terms,
    )
    suite = run_eth_recovery_suite(
        bundle,
        terms=terms,
        candidate_config=cfg,
        cost_specs=(BASE_PROXY_COST,),
        scenarios=("PROTECTIVE_FIRST",),
    )
    rep = suite.scenarios[0]
    assert rep.common_state.candidate_disposition_counts.get("DECLINED_SPOT_HALT") == 1
    assert rep.common_state.control_disposition_counts.get("FILLED") == 1
    assert rep.candidate.account.filled_episodes == 0


def test_btc_price_discovery_retest_missed_entry_no_maker_claim_and_funding_collision():
    bundle, cfg, terms = build_synthetic_btc_retest_fixture()
    suite = run_btc_retest_suite(bundle, terms=terms, candidate_config=cfg)
    assert suite.quality == "SYNTHETIC"
    assert suite.off_grid_funding_collisions_count == 2
    assert len(suite.scenarios) == 4

    base_pf, base_ff, adv_pf, adv_ff = suite.scenarios
    for sc in suite.scenarios:
        assert sc.candidate.account.accounting_conservation_error == ZERO
        assert sc.control.account.accounting_conservation_error == ZERO
        assert sc.passive_buy_hold_return is not None and sc.passive_buy_hold_return > ZERO

    # Explicit missed runaway breakout (Episode 2) + invalidated false breakout (Episode 3)
    # + filled retest (Episode 1) with zero maker-fill claim (full taker fee + spread + slippage paid!).
    cs = base_pf.common_state
    assert cs.total_originating_opportunities == 3
    assert cs.candidate_disposition_counts == {
        "FILLED": 1,
        "MISSED_NO_RETEST": 1,
        "INVALIDATED_BEFORE_ENTRY": 1,
    }
    assert cs.control_disposition_counts == {"FILLED": 3}
    assert cs.missed_entry_control_pnl_usdt != ZERO
    assert base_pf.candidate.account.fee_cost > ZERO
    assert base_pf.candidate.account.spread_proxy_cost > ZERO
    assert base_pf.candidate.account.slippage_cost > ZERO

    # Off-grid +9ms funding/stop collision on Episode 3 produces strictly different Control NAV under PF vs FF!
    assert base_pf.control.account.final_nav > base_ff.control.account.final_nav
    assert adv_pf.control.account.final_nav > adv_ff.control.account.final_nav

    # Adverse friction strictly reduces net P&L vs Base friction!
    assert adv_pf.candidate.account.final_nav < base_pf.candidate.account.final_nav
    assert adv_pf.control.account.final_nav < base_pf.control.account.final_nav


def test_btc_short_side_retest_and_opportunity_displacement():
    # Exercises independent SHORT-side breakdown/retest AND opportunity displacement while occupied!
    base_ms = DEV_START_MS + 70 * DAY
    cfg = BtcRetestConfig(
        entry_mode="WAIT_RETEST",
        level_lookback_bars=6,
        atr_lookback_bars=4,
        persist_bars=2,
        retest_window_bars=4,
        retest_zone_bps=D("25.0"),
        invalidation_buffer_atr=D("0.35"),
        stop_atr_mult=D("1.0"),
        target_r=D("3.0"),
        loss_accept_bars=2,
        max_hold_bars=30,
        cooldown_bars=2,
        allowed_sides=(-1,),
    )
    terms = Terms(D("0.01"), D("0.001"), D("0.10"), D("0.05"), 1_000, 3_000)
    rows = []

    def add(i: int, o: float, h: float, lo: float, c: float) -> None:
        rows.append(_make_ohlc_row(base_ms + i * W5, W5, o, h, lo, c, vol=250.0))

    # Bars 0..6: range [50000.05, 50200.05]
    for i in range(7):
        add(i, 50100.05, 50200.05, 50000.05, 50080.05)
    eval_start = base_ms + 7 * W5
    # Bars 7..8: downside persistence below 50000.05 -> Control enters short on bar 9!
    add(7, 50020.05, 50040.05, 49820.05, 49860.05)
    add(8, 49860.05, 49880.05, 49700.05, 49740.05)
    # Bar 9: upward retest touch to 49960.05 (within 25bp of 50000.05) closing 49820.05 -> Candidate enters bar 10!
    add(9, 49740.05, 49960.05, 49730.05, 49820.05)
    # Bars 10..17: steady stair-step decline creating a SECOND breakdown while ALREADY SHORT -> DISPLACED_OCCUPIED!
    for j in range(6):
        add(10 + j, 49800.05 - j * 20, 49820.05 - j * 20, 49650.05 - j * 20, 49720.05 - j * 20)
    add(16, 49550.05, 49560.05, 49350.05, 49380.05)
    add(17, 49380.05, 49400.05, 49200.05, 49240.05)
    add(18, 49240.05, 49260.05, 49100.05, 49150.05)

    end_ms = base_ms + 20 * W5
    df = preslice_memory_frame(
        pd.DataFrame(rows), time_col="open_ms", start_ms=base_ms, end_ms=end_ms
    )
    perp_s = project_memory_stream(
        df, instrument="BTCUSDT", dataset="klines", frame="5m", start_ms=base_ms, end_ms=end_ms
    )
    mark_s = project_memory_stream(
        df, instrument="BTCUSDT", dataset="mark_klines", frame="5m", start_ms=base_ms, end_ms=end_ms
    )
    spot_s = project_memory_stream(
        df,
        instrument="BTCUSDT",
        dataset="klines",
        frame="5m",
        market_type="spot",
        start_ms=base_ms,
        end_ms=end_ms,
    )
    bundle = build_bar_replay_bundle(
        perp_stream=perp_s,
        mark_stream=mark_s,
        spot_stream=spot_s,
        eval_start_ms=eval_start,
        eval_end_ms=end_ms,
        terms=terms,
    )
    suite = run_btc_retest_suite(
        bundle,
        terms=terms,
        candidate_config=cfg,
        cost_specs=(BASE_PROXY_COST,),
        scenarios=("PROTECTIVE_FIRST",),
    )
    rep = suite.scenarios[0]
    assert rep.candidate.account.filled_episodes == 1
    assert rep.control.account.filled_episodes == 1
    assert rep.candidate.account.displaced_opportunities >= 1
    assert rep.control.account.displaced_opportunities >= 1
    assert rep.candidate.account.total_net_pnl > ZERO
    assert rep.control.account.total_net_pnl > ZERO


def test_prefix_invariance_zero_lookahead_for_both_studies():
    # Mutating future bars after cutoff index k MUST NOT alter ANY step, posting, or state <= k!
    eth_bundle, eth_cfg, eth_terms = build_synthetic_eth_recovery_fixture()
    # Build a second bundle where the final 10 bars are violently perturbed in price!
    cutoff_ms = eth_bundle.eval_start_ms + 16 * W5
    perturbed_records = []
    for rec in eth_bundle.records:
        if rec.time_ms > cutoff_ms:
            v = rec.value
            bump = D("500.00")
            new_v = replace(
                v,
                mark=v.mark + bump,
                trade=None if v.trade is None else v.trade + bump,
                protective_low=None if v.protective_low is None else v.protective_low + bump,
                protective_high=None if v.protective_high is None else v.protective_high + bump,
            )
            perturbed_records.append(replace(rec, value=new_v))
        else:
            perturbed_records.append(rec)
    perturbed_ctx = {}
    for src, ctx in eth_bundle.context_by_source.items():
        if ctx.close_ms > cutoff_ms:
            bump = D("500.00")
            perturbed_ctx[src] = replace(
                ctx,
                perp_open=ctx.perp_open + bump,
                perp_high=ctx.perp_high + bump,
                perp_low=ctx.perp_low + bump,
                perp_close=ctx.perp_close + bump,
                mark_open=ctx.mark_open + bump,
                mark_high=ctx.mark_high + bump,
                mark_low=ctx.mark_low + bump,
                mark_close=ctx.mark_close + bump,
                spot_close=None if ctx.spot_close is None else ctx.spot_close + bump,
            )
        else:
            perturbed_ctx[src] = ctx
    eth_bundle_mut = replace(
        eth_bundle, records=tuple(perturbed_records), context_by_source=perturbed_ctx
    )

    ev_orig = evaluate_replay(
        eth_bundle,
        make_eth_recovery_policy(
            eth_cfg, terms=eth_terms, cost_spec=BASE_PROXY_COST, policy_id="C"
        ),
        study_id=ETH_RECOVERY_STUDY_SPEC.study_id,
        policy_id="C",
        initial_cash=D("10000"),
        terms=eth_terms,
        cost_spec=BASE_PROXY_COST,
        scenario="PROTECTIVE_FIRST",
    )
    ev_mut = evaluate_replay(
        eth_bundle_mut,
        make_eth_recovery_policy(
            eth_cfg, terms=eth_terms, cost_spec=BASE_PROXY_COST, policy_id="C"
        ),
        study_id=ETH_RECOVERY_STUDY_SPEC.study_id,
        policy_id="C",
        initial_cash=D("10000"),
        terms=eth_terms,
        cost_spec=BASE_PROXY_COST,
        scenario="PROTECTIVE_FIRST",
    )
    prefix_orig = [s for s in ev_orig.steps if s.record.time_ms <= cutoff_ms]
    prefix_mut = [s for s in ev_mut.steps if s.record.time_ms <= cutoff_ms]
    assert len(prefix_orig) > 20
    assert prefix_orig == prefix_mut

    # Same prefix invariance check for BTC retest policy!
    btc_bundle, btc_cfg, btc_terms = build_synthetic_btc_retest_fixture()
    btc_cut = btc_bundle.eval_start_ms + 12 * W5
    btc_recs_mut = []
    for rec in btc_bundle.records:
        if rec.time_ms > btc_cut:
            v = rec.value
            bump = D("2500.00")
            btc_recs_mut.append(
                replace(
                    rec,
                    value=replace(
                        v,
                        mark=v.mark + bump,
                        trade=None if v.trade is None else v.trade + bump,
                        protective_low=None
                        if v.protective_low is None
                        else v.protective_low + bump,
                        protective_high=None
                        if v.protective_high is None
                        else v.protective_high + bump,
                    ),
                )
            )
        else:
            btc_recs_mut.append(rec)
    btc_ctx_mut = {
        src: (
            replace(
                ctx,
                perp_open=ctx.perp_open + D("2500.00"),
                perp_high=ctx.perp_high + D("2500.00"),
                perp_low=ctx.perp_low + D("2500.00"),
                perp_close=ctx.perp_close + D("2500.00"),
                spot_close=None if ctx.spot_close is None else ctx.spot_close + D("2500.00"),
            )
            if ctx.close_ms > btc_cut
            else ctx
        )
        for src, ctx in btc_bundle.context_by_source.items()
    }
    btc_bundle_mut = replace(btc_bundle, records=tuple(btc_recs_mut), context_by_source=btc_ctx_mut)
    btc_orig = evaluate_replay(
        btc_bundle,
        make_btc_retest_policy(btc_cfg, terms=btc_terms, cost_spec=BASE_PROXY_COST, policy_id="C"),
        study_id=BTC_RETEST_STUDY_SPEC.study_id,
        policy_id="C",
        initial_cash=D("10000"),
        terms=btc_terms,
        cost_spec=BASE_PROXY_COST,
        scenario="PROTECTIVE_FIRST",
    )
    btc_mut = evaluate_replay(
        btc_bundle_mut,
        make_btc_retest_policy(btc_cfg, terms=btc_terms, cost_spec=BASE_PROXY_COST, policy_id="C"),
        study_id=BTC_RETEST_STUDY_SPEC.study_id,
        policy_id="C",
        initial_cash=D("10000"),
        terms=btc_terms,
        cost_spec=BASE_PROXY_COST,
        scenario="PROTECTIVE_FIRST",
    )
    assert [s for s in btc_orig.steps if s.record.time_ms <= btc_cut] == [
        s for s in btc_mut.steps if s.record.time_ms <= btc_cut
    ]


def test_dev_grant_lock_prevents_unapproved_dev_reads_and_holdout():
    grant = DevGrantContract(
        grant_id="GRANT-EXAMPLE-ONLY",
        study_id=ETH_RECOVERY_STUDY_SPEC.study_id,
        instrument="ETHUSDT",
        frame="5m",
        eval_start_ms=DEV_START_MS + 30 * DAY,
        eval_end_ms=DEV_START_MS + 60 * DAY,
        leading_bars=144,
        data03_manifest_path=Path("/nonexistent/manifest.json"),
        expected_data03_manifest_sha256="0" * 64,
    )
    # Default allow_dev_outcome_run=False MUST fail closed before touching any file!
    with pytest.raises(ResearchError, match="Outcome-bearing DEV execution is locked"):
        load_dev_study_bundle(
            grant, terms=Terms(D("0.01"), D("0.001"), D("0.10"), D("0.05"), 1_000, 3_000)
        )
    with pytest.raises(ResearchError, match="Outcome-bearing DEV execution is locked"):
        run_dev_granted_study(grant)

    # Empty grant_id fails closed even if allow_dev_outcome_run=True!
    empty_grant = replace(grant, grant_id="   ")
    with pytest.raises(ResearchError, match="Outcome-bearing DEV execution is locked"):
        load_dev_study_bundle(
            empty_grant,
            terms=Terms(D("0.01"), D("0.001"), D("0.10"), D("0.05"), 1_000, 3_000),
            allow_dev_outcome_run=True,
        )

    # Post-cutoff Holdout window fails closed BEFORE touching manifest file!
    holdout_grant = replace(grant, eval_end_ms=DEV_CUTOFF_MS + HOUR)
    with pytest.raises(LookaheadError, match="cutoff"):
        load_dev_study_bundle(
            holdout_grant,
            terms=Terms(D("0.01"), D("0.001"), D("0.10"), D("0.05"), 1_000, 3_000),
            allow_dev_outcome_run=True,
        )

    # CLI refuses --mode dev without explicit grant & confirmation flag.
    with pytest.raises(SystemExit, match="DEV mode requires"):
        _main(["--mode", "dev"])


def test_cli_synthetic_smoke_runs_cleanly(capsys):
    rc = _main(["--mode", "synthetic"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "R22-S2-M1-ETH-RECOVERY" in out
    assert "R22-S2-M2-BTC-RETEST" in out
    assert '"mode": "SYNTHETIC_ONLY"' in out
    summary = run_synthetic_smoke_all()
    assert set(summary["studies"].keys()) == {
        ETH_RECOVERY_STUDY_SPEC.study_id,
        BTC_RETEST_STUDY_SPEC.study_id,
    }
