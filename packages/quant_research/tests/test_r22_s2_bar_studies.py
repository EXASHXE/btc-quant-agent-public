"""Dedicated offline synthetic end-to-end tests for R22 S2 deterministic bar studies."""

from __future__ import annotations

import json
from dataclasses import replace

import pandas as pd
import pytest
from quant_research._common import DAY, HOUR, ZERO, D, ResearchError
from quant_research.ml_data.contracts import FRAME_MS
from quant_research.r22 import s2_bar_studies
from quant_research.r22.lifecycle import Terms
from quant_research.r22.market import DEV_CUTOFF_MS, DEV_START_MS, project_memory_stream
from quant_research.r22.replay_adapter import (
    ADVERSE_PROXY_COST,
    BASE_PROXY_COST,
    build_bar_replay_bundle,
    evaluate_replay,
    preslice_memory_frame,
)
from quant_research.r22.s2_bar_studies import (
    ALLOWED_ACTIVATION_LATENCIES_MS,
    BTC_RETEST_STUDY_SPEC,
    ETH_RECOVERY_STUDY_SPEC,
    STUDY_VARIANT_CATALOG,
    BtcRetestConfig,
    EthRecoveryConfig,
    _main,
    _make_ohlc_row,
    build_synthetic_btc_retest_fixture,
    build_synthetic_eth_recovery_fixture,
    compute_grant_contract_sha256,
    current_implementation_sha256,
    load_dev_study_bundle,
    make_btc_retest_policy,
    make_eth_recovery_policy,
    parse_dev_grant_json,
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
        assert sc.passive_buy_hold_account is not None
        assert sc.passive_buy_hold_account.accounting_conservation_error == ZERO
        assert sc.passive_buy_hold_account.fee_cost > ZERO
        assert (
            sc.passive_price_only_reference_return is not None
            and sc.passive_price_only_reference_return > ZERO
        )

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


def _valid_grant_dict(candidate_id: str = "R22_ETH_SPOT_ACCEPT_RECOVERY_V1") -> dict:
    variant = STUDY_VARIANT_CATALOG[candidate_id]
    payload: dict = {
        "grant_id": f"GRANT-TEST-{candidate_id}",
        "run_id": f"RUN-TEST-{candidate_id}-001",
        "study_id": variant.study_id,
        "candidate_id": variant.candidate_id,
        "control_id": variant.control_id,
        "instrument": variant.instrument,
        "frame": "5m",
        "eval_start_ms": DEV_START_MS + 30 * DAY,
        "eval_end_ms": DEV_START_MS + 60 * DAY,
        "leading_bars": 288,
        "data03_manifest_path": "/nonexistent/manifest.json",
        "expected_data03_manifest_sha256": "9" * 64,
        "activation_latency_ms_list": [1_000, 300_000],
        "cost_scenario_names": ["BASE_PROXY", "ADVERSE_PROXY"],
        "funding_scenarios": ["PROTECTIVE_FIRST", "FUNDING_FIRST"],
        "bar_execution_mode": "NEXT_OPEN_OR_CLOSE",
        "capacity_budget_mode": "SHARED_CONSERVATIVE_BAR_BUDGET",
        "intrabar_probe_order": "LOW_THEN_HIGH",
        "eth_exit_variant": variant.eth_exit_variant,
        "dev_trial_count_increment": 1,
        "initial_cash": "10000",
        "term_basis": "PROXY_ASSUMPTION",
        "cutoff_ms": DEV_CUTOFF_MS,
        "expected_implementation_sha256": current_implementation_sha256(),
    }
    payload["expected_contract_sha256"] = compute_grant_contract_sha256(payload)
    return payload


def test_dev_grant_lock_prevents_unapproved_dev_reads_and_holdout(monkeypatch):
    grant = parse_dev_grant_json(_valid_grant_dict())
    # Default allow_dev_outcome_run=False MUST fail closed before touching any file!
    with pytest.raises(ResearchError, match="Outcome-bearing DEV execution is locked"):
        load_dev_study_bundle(
            grant, terms=Terms(D("0.01"), D("0.001"), D("0.10"), D("0.05"), 1_000, 3_000)
        )
    with pytest.raises(ResearchError, match="Outcome-bearing DEV execution is locked"):
        run_dev_granted_study(grant)

    # Runtime implementation drift on an already-constructed grant MUST fail BEFORE any data read!
    drifted = dict(current_implementation_sha256())
    drifted["replay_adapter.py"] = "0" * 64
    monkeypatch.setattr(s2_bar_studies, "current_implementation_sha256", lambda: drifted)
    with pytest.raises(ResearchError, match="Implementation SHA-256 drift for replay_adapter.py"):
        load_dev_study_bundle(
            grant,
            terms=Terms(D("0.01"), D("0.001"), D("0.10"), D("0.05"), 1_000, 3_000),
            allow_dev_outcome_run=True,
        )
    monkeypatch.undo()

    # Empty grant_id or run_id fails closed at contract construction!
    bad_empty = _valid_grant_dict()
    bad_empty["grant_id"] = "   "
    with pytest.raises(ResearchError, match="grant_id"):
        parse_dev_grant_json(bad_empty)

    bad_run = _valid_grant_dict()
    bad_run["run_id"] = ""
    with pytest.raises(ResearchError, match="run_id"):
        parse_dev_grant_json(bad_run)

    # Post-cutoff Holdout window fails closed at contract construction BEFORE any read!
    bad_holdout = _valid_grant_dict()
    bad_holdout["eval_end_ms"] = DEV_CUTOFF_MS + HOUR
    with pytest.raises(LookaheadError, match="cutoff"):
        parse_dev_grant_json(bad_holdout)

    # CLI refuses --mode dev without explicit grant & confirmation flag.
    with pytest.raises(SystemExit, match="DEV mode requires"):
        _main(["--mode", "dev"])


def test_p1_02_grant_contract_strict_binding_and_cli_validation(tmp_path, capsys):
    # All 3 registered variants validate cleanly via CLI --mode validate-grant with zero data reads!
    digests = set()
    for cid in (
        "R22_ETH_SPOT_ACCEPT_RECOVERY_V1",
        "R22_ETH_SPOT_ACCEPT_LOSS_EXIT_V1",
        "R22_BTC_SPOT_RETEST_WAIT_V1",
    ):
        payload = _valid_grant_dict(cid)
        fp = tmp_path / f"{cid}.json"
        fp.write_text(json.dumps(payload), encoding="utf-8")
        rc = _main(["--mode", "validate-grant", "--grant-json", str(fp)])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["status"] == "GRANT_CONTRACT_VALID"
        binding = out["binding"]
        assert binding["candidate_id"] == cid
        assert binding["total_paired_scenarios"] == 8  # 2 latencies x 2 costs x 2 funding
        assert binding["dev_trial_count_increment"] == 1
        assert binding["expected_contract_sha256"] == binding["contract_sha256"]
        assert set(binding["expected_implementation_sha256"].keys()) == {
            "_common.py",
            "lifecycle.py",
            "market.py",
            "replay_adapter.py",
            "s2_bar_studies.py",
        }
        digests.add(binding["config_digest"])
    # All 3 variants have distinct config digests (zero ambiguity between variants).
    assert len(digests) == 3

    # Reject partial latency ([1000] or [300000]), CLOSE_ONLY, drifted module hash, mismatched
    # contract seal, and mismatched study/instrument/frame/exit-variant/control/cost/funding/keys!
    cases = [
        ({"instrument": "BTCUSDT"}, "instrument"),
        ({"study_id": BTC_RETEST_STUDY_SPEC.study_id}, "study_id"),
        ({"frame": "1m"}, "Unsupported frame"),
        ({"eth_exit_variant": "SPOT_ACCEPTANCE_LOSS_EXIT"}, "contradicts candidate"),
        ({"control_id": "WRONG_CTRL"}, "control_id"),
        ({"activation_latency_ms_list": [1_000]}, "compulsory activation latencies"),
        ({"activation_latency_ms_list": [300_000]}, "compulsory activation latencies"),
        ({"activation_latency_ms_list": [5_000]}, "compulsory activation latencies"),
        ({"bar_execution_mode": "CLOSE_ONLY"}, "NEXT_OPEN_OR_CLOSE"),
        ({"cost_scenario_names": ["BASE_PROXY"]}, "compulsory cost scenarios"),
        ({"funding_scenarios": ["PROTECTIVE_FIRST"]}, "compulsory funding paths"),
        ({"dev_trial_count_increment": 2}, "dev_trial_count_increment"),
        ({"leading_bars": 12}, "leading_bars"),
        ({"unknown_extra_field": True}, "unknown fields"),
        ({"expected_contract_sha256": "a" * 64}, "expected_contract_sha256 mismatch"),
    ]
    for patch, pattern in cases:
        mut = _valid_grant_dict("R22_ETH_SPOT_ACCEPT_RECOVERY_V1")
        mut.update(patch)
        with pytest.raises(ResearchError, match=pattern):
            parse_dev_grant_json(mut)

    # Drifted implementation module hash rejected BEFORE any data access (even with updated contract seal!).
    drifted_grant = _valid_grant_dict("R22_ETH_SPOT_ACCEPT_RECOVERY_V1")
    drifted_impl = dict(drifted_grant["expected_implementation_sha256"])
    drifted_impl["s2_bar_studies.py"] = "f" * 64
    drifted_grant["expected_implementation_sha256"] = drifted_impl
    drifted_grant["expected_contract_sha256"] = compute_grant_contract_sha256(drifted_grant)
    with pytest.raises(ResearchError, match="Implementation SHA-256 drift for s2_bar_studies.py"):
        parse_dev_grant_json(drifted_grant)

    # Missing required field fails closed (zero silent fallback).
    for req_key in (
        "activation_latency_ms_list",
        "expected_implementation_sha256",
        "expected_contract_sha256",
    ):
        missing = _valid_grant_dict("R22_BTC_SPOT_RETEST_WAIT_V1")
        del missing[req_key]
        with pytest.raises(ResearchError, match="missing required fields"):
            parse_dev_grant_json(missing)

    # Non-None eth_exit_variant on BTC fails closed.
    bad_btc = _valid_grant_dict("R22_BTC_SPOT_RETEST_WAIT_V1")
    bad_btc["eth_exit_variant"] = "FIXED_TARGET_EXPIRY"
    with pytest.raises(ResearchError, match="contradicts candidate"):
        parse_dev_grant_json(bad_btc)


def test_p1_02_eth_exit_variant_and_300s_activation_latency_actually_execute():
    # Prove R22_ETH_SPOT_ACCEPT_LOSS_EXIT_V1 exits early when spot drops back below anchor,
    # and prove activation_latencies_ms=(1_000, 300_000) executes all 8 paired scenarios!
    base_ms = DEV_START_MS + 45 * DAY
    terms = Terms(D("0.01"), D("0.001"), D("0.10"), D("0.05"), 1_000, 3_000)
    perp_rows, mark_rows, spot_rows = [], [], []

    def add(i: int, po: float, ph: float, pl: float, pc: float, sc: float | None = None) -> None:
        om = base_ms + i * W5
        perp_rows.append(_make_ohlc_row(om, W5, po, ph, pl, pc, vol=500.0))
        mark_rows.append(
            _make_ohlc_row(
                om,
                W5,
                po + 0.0005,
                ph + 0.0005,
                pl + 0.0005,
                pc + 0.0005,
                vol=500.0,
                preserve_exact=True,
            )
        )
        spot_c = pc if sc is None else sc
        spot_rows.append(
            _make_ohlc_row(om, W5, po, max(ph, spot_c), min(pl, spot_c), spot_c, vol=500.0)
        )

    px = 2000.0
    for i in range(8):
        add(i, px, px + 12, px - 2, px + 10)
        px += 10.0  # ends at 2080
    eval_start = base_ms + 8 * W5
    add(8, 2080, 2082, 2066, 2068)
    add(9, 2068, 2070, 2054, 2056)  # pullback block: spot_anchor = 2082, stop ~2048
    add(10, 2056, 2090, 2056, 2086)
    add(11, 2086, 2094, 2084, 2090)  # both enter at bar 12 open (1s) or bar 12 close (300s)!
    # Bars 12..13: perp holds 2085 (above stop), while SPOT loses 2082 anchor for 2 bars!
    add(12, 2090, 2092, 2082, 2085, sc=2074)
    add(13, 2085, 2087, 2080, 2084, sc=2072)  # LOSS_EXIT submits exit here!
    # Bars 14..16: perp drops to 2060 (still above stop ~2048) -> FIXED holds to terminal 2060 while LOSS_EXIT exited at 2084!
    add(14, 2084, 2085, 2068, 2070, sc=2066)
    add(15, 2070, 2072, 2058, 2060, sc=2058)
    add(16, 2060, 2062, 2058, 2060, sc=2058)

    end_ms = base_ms + 18 * W5
    ps = project_memory_stream(
        pd.DataFrame(perp_rows),
        instrument="ETHUSDT",
        dataset="klines",
        frame="5m",
        start_ms=base_ms,
        end_ms=end_ms,
    )
    ms = project_memory_stream(
        pd.DataFrame(mark_rows),
        instrument="ETHUSDT",
        dataset="mark_klines",
        frame="5m",
        start_ms=base_ms,
        end_ms=end_ms,
    )
    ss = project_memory_stream(
        pd.DataFrame(spot_rows),
        instrument="ETHUSDT",
        dataset="klines",
        frame="5m",
        market_type="spot",
        start_ms=base_ms,
        end_ms=end_ms,
    )
    bundle = build_bar_replay_bundle(
        perp_stream=ps,
        mark_stream=ms,
        spot_stream=ss,
        eval_start_ms=eval_start,
        eval_end_ms=end_ms,
        terms=terms,
    )
    cfg_fixed = EthRecoveryConfig(
        require_spot_acceptance=True,
        macro_bars=4,
        macro_lookback=2,
        trend_min_return=D("0.01"),
        pullback_bars=2,
        atr_blocks=2,
        accept_bars=2,
        setup_expiry_bars=4,
        spot_vol_lookback=4,
        spot_vol_ratio_min=D("0.5"),
        stop_buffer_atr=D("0.3"),
        target_r=D("2.0"),
        max_hold_bars=20,
        exit_on_spot_acceptance_loss=False,
    )
    cfg_loss = replace(cfg_fixed, exit_on_spot_acceptance_loss=True, spot_loss_bars=2)

    s_fixed = run_eth_recovery_suite(
        bundle,
        terms=terms,
        candidate_id="R22_ETH_SPOT_ACCEPT_RECOVERY_V1",
        candidate_config=cfg_fixed,
        cost_specs=(BASE_PROXY_COST, ADVERSE_PROXY_COST),
        scenarios=("PROTECTIVE_FIRST", "FUNDING_FIRST"),
        activation_latencies_ms=ALLOWED_ACTIVATION_LATENCIES_MS,
    )
    s_loss = run_eth_recovery_suite(
        bundle,
        terms=terms,
        candidate_id="R22_ETH_SPOT_ACCEPT_LOSS_EXIT_V1",
        candidate_config=cfg_loss,
        cost_specs=(BASE_PROXY_COST, ADVERSE_PROXY_COST),
        scenarios=("PROTECTIVE_FIRST", "FUNDING_FIRST"),
        activation_latencies_ms=ALLOWED_ACTIVATION_LATENCIES_MS,
    )
    assert len(s_fixed.scenarios) == 8 and len(s_loss.scenarios) == 8
    # Early spot-loss exit avoids the drop from 2084 to 2060 -> strictly higher NAV than fixed variant!
    assert (
        s_loss.scenarios[0].candidate.account.final_nav
        > s_fixed.scenarios[0].candidate.account.final_nav
    )
    assert s_loss.scenarios[0].candidate.account.terminal_flattened is False
    assert s_fixed.scenarios[0].candidate.account.terminal_flattened is True
    # 300s activation latency is recorded distinctly and shifts entry from bar 12 open (2090) to bar 12 close (2085)!
    lat_1s = [sc for sc in s_fixed.scenarios if sc.candidate.account.latency_activation_ms == 1_000]
    lat_300s = [
        sc for sc in s_fixed.scenarios if sc.candidate.account.latency_activation_ms == 300_000
    ]
    assert len(lat_1s) == 4 and len(lat_300s) == 4
    assert lat_1s[0].candidate.account.final_nav != lat_300s[0].candidate.account.final_nav


def test_adv_01_bounded_synthetic_stress_2000_bars_lean_memory():
    # Bounded 2,000-bar (~7-day 5m) stress test verifying lean execution, retain_steps=False,
    # exact Decimal conservation, and exact per-bar capacity conservation.
    base_ms = DEV_START_MS + 90 * DAY
    n_bars = 2_000
    end_ms = base_ms + (n_bars + 1) * W5
    open_ms = [base_ms + i * W5 for i in range(n_bars)]
    close_ms = [t + W5 for t in open_ms]
    # Gentle oscillating trend with non-grid mark decimals
    opens = [round(2000.0 + (i % 120) * 0.5, 2) for i in range(n_bars)]
    closes = [round(o + (0.40 if i % 3 else -0.30), 2) for i, o in enumerate(opens)]
    highs = [round(max(o, c) + 1.10, 2) for o, c in zip(opens, closes, strict=True)]
    lows = [round(min(o, c) - 1.10, 2) for o, c in zip(opens, closes, strict=True)]
    vols = [250.0] * n_bars
    qvols = [round(v * c, 2) for v, c in zip(vols, closes, strict=True)]

    p_df = pd.DataFrame(
        {
            "open_ms": open_ms,
            "close_ms": close_ms,
            "available_ms": close_ms,
            "open": opens,
            "high": highs,
            "low": lows,
            "close": closes,
            "volume": vols,
            "quote_volume": qvols,
        }
    )
    m_df = p_df.copy()
    m_df["close"] = [c + 0.0007319 for c in closes]
    ps = project_memory_stream(
        p_df, instrument="ETHUSDT", dataset="klines", frame="5m", start_ms=base_ms, end_ms=end_ms
    )
    ms = project_memory_stream(
        m_df,
        instrument="ETHUSDT",
        dataset="mark_klines",
        frame="5m",
        start_ms=base_ms,
        end_ms=end_ms,
    )
    ss = project_memory_stream(
        p_df,
        instrument="ETHUSDT",
        dataset="klines",
        frame="5m",
        market_type="spot",
        start_ms=base_ms,
        end_ms=end_ms,
    )
    terms = Terms(D("0.01"), D("0.001"), D("0.10"), D("0.05"), 1_000, 3_000)
    bundle = build_bar_replay_bundle(
        perp_stream=ps,
        mark_stream=ms,
        spot_stream=ss,
        eval_start_ms=base_ms + 200 * W5,
        eval_end_ms=end_ms,
        terms=terms,
    )
    suite = run_eth_recovery_suite(
        bundle,
        terms=terms,
        cost_specs=(BASE_PROXY_COST,),
        scenarios=("PROTECTIVE_FIRST",),
        retain_steps=False,
    )
    rep = suite.scenarios[0]
    assert rep.candidate.steps == () and rep.control.steps == ()
    assert rep.candidate.account.accounting_conservation_error == ZERO
    assert rep.candidate.account.capacity_audit.capacity_overdraw_violations == 0
    assert rep.control.account.accounting_conservation_error == ZERO
    assert rep.control.account.capacity_audit.capacity_overdraw_violations == 0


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
    # Both synthetic suites execute all 8 paired scenarios (2 latencies x 2 costs x 2 funding).
    for rep in summary["studies"].values():
        assert len(rep["scenarios"]) == 8
