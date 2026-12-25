"""Offline shared-margin contracts, only synthetic DEV bars."""

from dataclasses import replace
from itertools import permutations

import numpy as np
import pytest
from quant_research._common import ZERO, D, ResearchError
from quant_research.r22.s2_v15_exec_contracts import MS_4H, MS_5M, MS_DAY, OOS_START_MS
from quant_research.r22.s2_v15_exec_kernel import L3Signal
from quant_research.r22.s2_v15_exec_tape import make_synthetic_tape, make_tape_from_dict
from quant_research.r22.s2_v15_short72_contracts import (
    ASSETS,
    X3_24H_EXT,
    X3_PROT_72H_EXT,
    make_short72_paths,
)
from quant_research.r22.s2_v15_short72_exec import (
    assert_short72_episode_parity,
    run_l3_account_short72,
)
from quant_research.r22.s2_v20_port_engine import simulate, slow_days
from quant_research.r22.s2_v20_port_metrics import p1_gates, score
from quant_research.r22.s2_v20_port_risk import TIERS, Exposure, Request, allocate_batch

T = OOS_START_MS
K = 8 * 288
ETH, BTC, SOL = ASSETS
AGG, NET, MOD, GROSS = TIERS.values()


def _raw(a):
    return make_synthetic_tape(
        a,
        start_ms=T - 8 * MS_DAY,
        n_bars=K + 5 * 288,
        base_price=1000,
        volume=10000,
        funding_times=(T + MS_4H, T + MS_4H + 120000),
        funding_rates=(0.001, 0.0002),
    )


def _tape(a, raw=None):
    return make_tape_from_dict(a, raw or _raw(a))


def _sig(side=1, clock=0, atr="20", spec=X3_24H_EXT):
    return L3Signal(T + clock * MS_4H, K + 48 * clock, side, spec, D(atr))


@pytest.mark.parametrize("order", list(permutations(ASSETS)))
def test_pro_rata_order_independent(order):
    req = {a: Request(1, D(".025"), D(20)) for a in order}
    gifts = allocate_batch(NET, Exposure(), req)
    for g in gifts.values():
        assert float(g.risk) == pytest.approx(0.05 / 3)
        assert g.reasons == ("NET_DIR_CAP",)
    req[SOL] = replace(req[SOL], side=-1)
    assert all(g.risk == D(".025") for g in allocate_batch(NET, Exposure(), req).values())
    assert all(g.reasons == ("GROSS_CAP",) for g in allocate_batch(GROSS, Exposure(), req).values())


@pytest.mark.parametrize("room,expected", [(".006249", "0"), (".00625", ".00625"), (".01", ".01")])
def test_remaining_headroom_and_minimum(room, expected):
    signed = D(".05") - D(room)
    held = Exposure(signed, signed, signed, D("1"))
    grant = allocate_batch(NET, held, {ETH: Request(1, D(".025"), D(10))})[ETH]
    assert grant.risk == D(expected) and grant.reasons == ("NET_DIR_CAP",)


def test_directional_hedge_leverage_and_reserved_sleeve():
    held = Exposure(D(".05"), D(".05"), D(".05"), D("2"))
    short = Request(-1, D(".025"), D(20))
    assert allocate_batch(NET, held, {SOL: short})[SOL].risk == D(".025")
    assert allocate_batch(GROSS, held, {SOL: short})[SOL].risk == 0
    assert allocate_batch(GROSS, held, {SOL: replace(short, sleeve="B")})[SOL].risk == D(".025")
    g = allocate_batch(NET, replace(held, leverage=D("4.75")), {SOL: short})[SOL]
    assert g.risk == D(".0125") and g.reasons == ("LEVERAGE_CAP",)


@pytest.mark.parametrize("a", ASSETS)
@pytest.mark.parametrize("adverse", [False, True])
def test_single_asset_exact_account_and_native(a, adverse):
    tape = _tape(a)
    spec = X3_PROT_72H_EXT if a == BTC else X3_24H_EXT
    sigs = [_sig(1, 0, spec=spec), _sig(-1, 1, spec=spec), _sig(-1, 4, spec=spec)]
    result = simulate({a: tape}, {a: sigs}, AGG, adverse=adverse)
    ref = run_l3_account_short72(
        tape, sigs, make_short72_paths(a)[adverse], policy_name="iso", start_ms=T
    )
    assert [tr.episode for tr in result.trades] == list(ref.trades)
    assert float(result.final_nav) == ref.metrics["final_nav"]
    assert result.decisions[1]["reasons"] == ["SAME_SYMBOL"]
    for tr in result.trades:
        direct = tr.ticket.price(tape, tr.episode.planned_qty, direct=True)
        assert_short72_episode_parity(tr.episode, direct, ctx=a)
        assert direct.cash_qty_checkpoints == tr.episode.cash_qty_checkpoints


def test_shared_decision_before_next_open_and_settlements():
    raw = _raw(ETH)
    raw["m_close"][K + 47] = 1010.0
    raw["close"][K + 47] = 1001.0
    tapes = {ETH: _tape(ETH, raw), BTC: _tape(BTC)}
    signals = {ETH: [_sig()], BTC: [_sig(-1, 1)]}
    result = simulate(tapes, signals, AGG)
    ep = result.trades[0].episode
    assert ep.first_fill_ms == T + MS_5M
    assert ep.funding_usdt < 0
    _, cash, qty = next(c for c in ep.cash_qty_checkpoints if c[0] == T + MS_4H)
    assert result.trades[1].ticket.nav == cash + qty * 1010
    assert result.trades[1].ticket.nav != 10000 + ep.net_usdt
    stats, curve = score(result, tapes)
    assert stats["concurrency_5m"]["2"] > 0
    assert curve[-1]["nav"] == pytest.approx(float(result.final_nav))
    assert np.prod([1 + c["daily_return"] for c in curve]) == pytest.approx(
        float(result.final_nav) / 10000
    )


@pytest.mark.parametrize("negative", [(BTC, ETH), (BTC, SOL), (BTC,), (ETH, SOL), ASSETS, ()])
def test_breadth_uses_only_completed_closes(negative):
    tapes = {}
    for a in ASSETS:
        raw = _raw(a)
        raw["close"][K - 1] = 999 if a in negative else 1000
        raw["close"][K:] = 500 if a not in negative else 1500
        tapes[a] = _tape(a, raw)
    assert (T in slow_days(tapes, [T])) == (BTC in negative and len(negative) >= 2)
    with pytest.raises(ResearchError):
        slow_days(tapes, [T + MS_5M])


def test_p1_halves_longs_only_and_expires_at_midnight():
    tapes = {a: _tape(a) for a in ASSETS}
    signals = {ETH: [_sig(), _sig(1, 6)], BTC: [_sig(-1)], SOL: []}
    run = simulate(tapes, signals, MOD, slow={T})
    assert {(d["asset"], d["ms"]): d["target"] for d in run.decisions} == {
        (ETH, T): 0.00875,
        (BTC, T): 0.0175,
        (ETH, T + MS_DAY): 0.0175,
    }
    assert run.trades[0].ticket.nav == run.trades[1].ticket.nav == 10000


def test_sequential_hedge_and_same_direction_block_with_actual_overlap():
    tapes = {}
    for a in ASSETS:
        raw = _raw(a)
        raw["close"][K + 47] = 1001
        tapes[a] = _tape(a, raw)
    signals = {ETH: [_sig()], BTC: [_sig()], SOL: [_sig(-1, 1)]}
    base = simulate(tapes, signals, NET)
    adv = simulate(tapes, signals, NET, adverse=True, pinned=base)
    assert base.actions() == adv.actions()
    assert base.decisions[-1]["hedged_third"]
    assert score(base, tapes)[0]["mixed_three_slot_bars"] > 0
    gross = simulate(tapes, signals, GROSS)
    assert gross.decisions[-1]["reasons"] == ["GROSS_CAP"]
    signals[SOL] = [_sig(1, 1)]
    third = simulate(tapes, signals, NET).decisions[-1]
    assert third["status"] == "BLOCKED" and "NET_DIR_CAP" in third["reasons"]


def test_batch_mtm_and_protection_before_new_entry():
    raw = _raw(ETH)
    raw["low"][K + 47] = raw["m_low"][K + 47] = 960
    tapes = {ETH: _tape(ETH, raw), BTC: _tape(BTC)}
    signals = {ETH: [_sig(), _sig(-1, 1)], BTC: [_sig(1, 1)]}
    result = simulate(tapes, signals, AGG)
    first = result.trades[0].episode
    assert first.stopped and first.free_decision_ms == T + MS_4H
    assert all(tr.ticket.nav == 10000 + first.net_usdt for tr in result.trades[1:])
    assert len(result.trades) == 3
    assert score(result, tapes)[0]["max_dd"] > 0


@pytest.mark.parametrize("volume,expected", [(10, "BLOCKED"), (30, "CLIPPED"), (1000, "ADMITTED")])
def test_capacity_floor_cancel_and_prior_bar(volume, expected):
    raw = _raw(ETH)
    raw["volume"][K] = volume
    raw["volume"][K + 1] = 1
    tape = _tape(ETH, raw)
    result = simulate({ETH: tape}, {ETH: [_sig()]}, AGG)
    row = result.decisions[0]
    assert row["status"] == expected
    if expected != "ADMITTED":
        assert "CAPACITY" in row["reasons"]
    if expected == "CLIPPED":
        ep = result.trades[0].episode
        assert ep.filled_qty == D("3.1") and ep.late_fill_qty == D(".1")
        assert_short72_episode_parity(
            ep, result.trades[0].ticket.price(tape, ep.planned_qty, direct=True), ctx=ETH
        )


@pytest.mark.parametrize("side", [1, -1])
def test_gapped_open_stop_is_after_simultaneous_decision(side):
    raw = _raw(ETH)
    raw["open"][K + 48] = 1000 - side * 50
    tapes = {ETH: _tape(ETH, raw), BTC: _tape(BTC)}
    result = simulate(tapes, {ETH: [_sig(side), _sig(-side, 1)], BTC: [_sig(1, 1)]}, AGG)
    ep = result.trades[0].episode
    assert ep.free_decision_ms == T + MS_4H + MS_5M
    assert [d for d in result.decisions if d["reasons"] == ["SAME_SYMBOL"]]
    assert result.trades[1].ticket.nav != 10000 + ep.net_usdt
    score(result, tapes)


def test_bad_input_missing_mark_and_tail_guards():
    raw = _raw(ETH)
    raw["m_close"][K - 1] = np.nan
    tape = _tape(ETH, raw)
    result = simulate({ETH: tape}, {ETH: [_sig()]}, AGG)
    assert not result.trades and result.decisions[0]["detail"] == "MISSING_MARK"
    for sigs in ([_sig(), _sig(-1)], [replace(_sig(), bar_idx=1)], [_sig(clock=7278)]):
        with pytest.raises(ResearchError):
            simulate({ETH: tape}, {ETH: sigs}, AGG)


def test_annual_and_compounded_gates_include_equality_and_fail_independently():
    def metric(ret=0.5, ratio=2, dd=0.4):
        return {
            cost: {
                "annual": {
                    "2023": {"net_return": ret},
                    "2024": {"net_return": 0},
                    "2025": {"net_return": 0},
                    "2026_stub": {"max_dd": dd},
                },
                "return_over_dd": ratio,
            }
            for cost in ("BASE_PROXY", "ADVERSE_PROXY")
        }

    parent = metric()
    child = metric(0.45, 2.2, 0.34)
    assert p1_gates(parent, child)["verdict"] == "KEEP_P1"
    assert p1_gates(parent, metric(0.44, 2.2, 0.34))["passed"] == [False, False, True, True]
    assert p1_gates(parent, metric(0.46, 2.19, 0.34))["passed"] == [True, True, False, True]
    assert p1_gates(parent, metric(0.46, 2.2, 0.341))["passed"] == [True, True, True, False]
    assert p1_gates(metric(0, 0, 0), child)["verdict"] == "KILL_P1"


def test_effective_lots_cannot_spend_unrounded_hedge_or_bypass_combined_cap():
    req = {
        ETH: Request(1, D(".025"), D(10), step=D(".001")),
        SOL: Request(-1, D(".025"), D(10), step=D(".01")),
    }
    held = Exposure(D(".05"), D(".05"), D(".05"), D(1))
    grants = allocate_batch(replace(NET, sleeve_a_gross_cap=D(".10")), held, req)
    assert grants[ETH].risk == grants[SOL].risk == D(".02")
    held = Exposure(D(".05"), D(".12"), ZERO, D(1))
    assert allocate_batch(NET, held, {BTC: Request(-1, D(".025"), D(10), "B")})[BTC].risk == ZERO


def test_pinned_pair_reuses_base_ceiling_when_adverse_quote_changes_leverage_boundary():
    from quant_research.r22.s2_v20_port_study import paired

    # At mark 1000 the 5x threshold is 5 USDT of risk per coin.
    tapes = {ETH: _tape(ETH)}
    runs, pair = paired(tapes, {ETH: [_sig(atr="3.1")]}, AGG, frozenset())
    base, adv = runs.values()
    assert pair["unpinned_reason_changes"] and not pair["nav_only_boundary_changes"]
    assert base.decisions[0]["ceiling"] == adv.decisions[0]["ceiling"]
    assert adv.decisions[0]["reasons"] == ["LEVERAGE_CAP"]
    assert base.trades[0].episode.planned_qty != adv.trades[0].episode.planned_qty


def test_paired_fixed_reference_and_calendar_displacement():
    from quant_research.r22.s2_v20_port_study import fixed_l2, isolation

    tape = _tape(ETH)
    sigs = [_sig(), _sig(-1, 1)]
    result = fixed_l2({ETH: tape}, {ETH: sigs}, AGG, frozenset())
    assert all(x["trades"] == 2 for x in result.values())
    assert result["ADVERSE_PROXY"]["net_usdt"] < result["BASE_PROXY"]["net_usdt"]
    assert all(
        v["filled"] == 1 and v["relative_nav_error"] == 0
        for v in isolation(ETH, tape, sigs).values()
    )


def test_p1_calendar_aligned_drawdown_and_funding_at_midnight():
    raw = _raw(ETH)
    raw["ft"] = np.array([T + MS_DAY])
    raw["f_funding_rate"] = np.array([0.001])
    raw["f_interval_hours"] = np.array([8.0])
    raw["close"][K : K + 288] = 1001
    raw["m_close"][K + 287] = 1005
    tape = _tape(ETH, raw)
    result = simulate({ETH: tape}, {ETH: [_sig()]}, AGG)
    stats, rows = score(result, {ETH: tape}, AGG)
    ep = result.trades[0].episode
    _, cash, qty = next(c for c in ep.cash_qty_checkpoints if c[0] == T + MS_DAY)
    assert rows[0]["nav"] == pytest.approx(float(cash + qty * 1005))
    assert rows[0]["slots"] == 1 and rows[1]["slots"] == 0
    assert stats["max_dd"] >= stats["daily_max_dd"]
    assert stats["annual"]["2023"]["net_return"] == pytest.approx(stats["net_return"])


def test_simultaneous_three_assets_exact_debits_and_permutation_symmetry():
    tapes = {a: _tape(a) for a in ASSETS}
    signals = {a: [_sig()] for a in ASSETS}
    run = simulate(tapes, signals, NET)
    reverse = simulate(dict(reversed(tapes.items())), dict(reversed(signals.items())), NET)
    assert run.decisions == reverse.decisions and run.final_nav == reverse.final_nav
    assert sum(x["allocated_risk"] for x in run.decisions) <= 0.05
    for tr in run.trades:
        ep = tr.episode
        direct = tr.ticket.price(tapes[ep.asset], ep.planned_qty, direct=True)
        assert_short72_episode_parity(ep, direct, ctx=ep.asset)
        assert direct.cash_qty_checkpoints == ep.cash_qty_checkpoints


def test_offgrid_protective_precedes_funding_and_partial_exit_reconciles():
    raw = _raw(ETH)
    raw["low"][K + 48] = raw["m_low"][K + 48] = 960
    raw["volume"][K + 47] = 20
    raw["close"][K + 47] = 1001
    tape = _tape(ETH, raw)
    run = simulate({ETH: tape}, {ETH: [_sig()]}, AGG)
    ep = run.trades[0].episode
    assert ep.stopped
    collision = [c for c in ep.cash_qty_checkpoints if c[0] == T + MS_4H + 120000]
    assert len(collision) == 2 and collision[0][2] == ep.filled_qty - D(2)
    assert collision[0][2] == collision[1][2]
    assert_short72_episode_parity(
        ep, run.trades[0].ticket.price(tape, ep.planned_qty, direct=True), ctx=ETH
    )
    assert score(run, {ETH: tape})[1][-1]["nav"] == pytest.approx(float(run.final_nav))


def test_unused_purge_days_excluded_real_settlement_tail_retained():
    from quant_research.r22.s2_v15_short72_contracts import OOS_72H_FULL_DAY_END_EXCL_MS

    end = OOS_72H_FULL_DAY_END_EXCL_MS
    start = end - MS_DAY
    raw = make_synthetic_tape(ETH, start_ms=start - MS_5M, n_bars=3 * 288)
    tapes = {ETH: _tape(ETH, raw)}
    flat = simulate(tapes, {ETH: []}, AGG, start_ms=start)
    assert len(score(flat, tapes)[1]) == 1
    sig = replace(_sig(), decision_ms=end - MS_4H, bar_idx=241)
    run = simulate(tapes, {ETH: [sig]}, AGG, start_ms=start)
    curve = score(run, tapes)[1]
    assert curve[0]["slots"] == 1 and not curve[0]["settlement_tail"]
    assert curve[1]["slots"] == 0 and curve[1]["settlement_tail"]
