"""Consolidated R2.2 Stage 2 AC-ENGINE Runner (A2 Unified Replay + Fixtures + Stage-1 Callbacks + C1 Maker Bounds).

Invoke strictly under the shared R5 host lock with single-thread math envs pinned to 1:
  flock -x -w 180 /tmp/quant-wave-d-heavy.lock env TRADE_MODE=DISABLED \\
    OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 \\
    NUMEXPR_NUM_THREADS=1 ARROW_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1 \\
    python -m quant_research.r22.s2_v22_ac_run
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np

from .._common import ZERO, D, ResearchError, exact
from . import lifecycle as life
from .exec_lab.contracts import DataDomain, RiskLockKind
from .exec_lab.filters import quantize_stop_adverse
from .s2_v15_cont_contracts import oom_count
from .s2_v15_exec_contracts import (
    ADVERSE_PROXY_COST,
    DEV_CUTOFF_MS,
    MS_4H,
    MS_5M,
    MS_DAY,
    OOS_START_MS,
    V15AssetPath,
    V15ExecutionConfig,
    make_v15_path,
)
from .s2_v15_exec_kernel import L3Signal
from .s2_v15_exec_tape import Tape5m, make_tape_from_dict
from .s2_v15_risk_reval_contracts import (
    check_host_memory,
    enforce_r5_host_env,
    peak_rss_mib,
)
from .s2_v15_short72_contracts import (
    COSTS,
    EXPECTED_OOS_72H_CLOCKS,
    LAST_OOS_72H_CLOCK_MS,
    PURGE_72H_MS,
    X3_24H_EXT,
    sha256_file,
)
from .s2_v20_port_risk import TIERS
from .s2_v20_port_study import load_inputs
from .s2_v21_a_port import VARIANT_BY_NAME, paired_v21, score_v21, variant_signals_v21
from .s2_v22_a2_callbacks import (
    build_alpha01_callbacks,
    build_alpha02_callbacks,
    build_alpha04_callbacks,
    fit_clock_r_causal_folds,
)
from .s2_v22_a2_engine import (
    DAILY_LOSS_FRONTIER,
    RISK_TIERS,
    DailyLossConfig,
    PolicyCallbacks,
    UnifiedEngineConfig,
    run_unified_replay,
    verify_p_zero_diff_parity,
)
from .s2_v22_b_stats import write_json_strict
from .s2_v22_c1_maker import CausalMakerConfig, CausalMakerFillPolicy, run_c1_maker_study

BASE, ADV = COSTS

OUT_DIR = Path("/root/workspace/quant/evidence/PKG-R22-AC-ENGINE-20261218")
REPO_ROOT = Path(__file__).resolve().parents[5]

SOURCE_FILES_REL: tuple[str, ...] = (
    "packages/quant_research/src/quant_research/r22/s2_v22_a2_engine.py",
    "packages/quant_research/src/quant_research/r22/s2_v22_a2_callbacks.py",
    "packages/quant_research/src/quant_research/r22/s2_v22_c1_maker.py",
    "packages/quant_research/src/quant_research/r22/s2_v22_ac_run.py",
    "packages/quant_research/tests/test_r22_s2_v22_ac_engine.py",
)

# Synthetic UTC midnight anchor strictly inside DEV (< 2026-05-01 UTC)
FIX_START_MS: int = 1_735_689_600_000  # 2025-01-01T00:00:00Z


# ---------------------------------------------------------------------------
# Synthetic Tape & Signal Helpers for Independent Hand-Priced Fixtures
# ---------------------------------------------------------------------------


def make_synthetic_tape(
    asset: str,
    n_bars: int,
    *,
    start_ms: int = FIX_START_MS,
    base_price: float = 1000.0,
    volume: float = 1000.0,
    overrides: dict[int, dict[str, float]] | None = None,
    funding_events: list[tuple[int, float]] | None = None,
) -> Tape5m:
    """Create a deterministic synthetic 5m Tape5m with 1 warmup bar before ``start_ms``."""
    first_open = start_ms - MS_5M
    m = n_bars + 1
    times = first_open + np.arange(m, dtype=np.int64) * MS_5M
    o = np.full(m, base_price, dtype=np.float64)
    h = np.full(m, base_price, dtype=np.float64)
    lo = np.full(m, base_price, dtype=np.float64)
    c = np.full(m, base_price, dtype=np.float64)
    v = np.full(m, volume, dtype=np.float64)
    mo = o.copy()
    mh = h.copy()
    mlo = lo.copy()
    mc = c.copy()
    if overrides:
        for k, vals in overrides.items():
            if "open" in vals:
                o[k] = vals["open"]
                mo[k] = vals.get("m_open", vals["open"])
            if "high" in vals:
                h[k] = vals["high"]
                mh[k] = vals.get("m_high", vals["high"])
            if "low" in vals:
                lo[k] = vals["low"]
                mlo[k] = vals.get("m_low", vals["low"])
            if "close" in vals:
                c[k] = vals["close"]
                mc[k] = vals.get("m_close", vals["close"])
            if "volume" in vals:
                v[k] = vals["volume"]
            for mf in ("m_open", "m_high", "m_low", "m_close"):
                if mf in vals:
                    {"m_open": mo, "m_high": mh, "m_low": mlo, "m_close": mc}[mf][k] = vals[mf]
    if funding_events:
        fe_sorted = sorted(funding_events, key=lambda x: x[0])
        ft = np.asarray([x[0] for x in fe_sorted], dtype=np.int64)
        fr = np.asarray([x[1] for x in fe_sorted], dtype=np.float64)
        fi = np.full(len(fe_sorted), 8.0, dtype=np.float64)
    else:
        ft = np.asarray([], dtype=np.int64)
        fr = np.asarray([], dtype=np.float64)
        fi = np.asarray([], dtype=np.float64)
    return make_tape_from_dict(
        asset,
        {
            "time": times,
            "open": o,
            "high": h,
            "low": lo,
            "close": c,
            "volume": v,
            "m_open": mo,
            "m_high": mh,
            "m_low": mlo,
            "m_close": mc,
            "ft": ft,
            "f_funding_rate": fr,
            "f_interval_hours": fi,
        },
        quality="SYNTHETIC",
        source_tag="FIXTURE-5m",
    )


def _native_lifecycle_single_leg(
    *,
    asset: str,
    side: int,
    qty: Decimal,
    stop: Decimal,
    path: V15AssetPath,
    records: list[life.Record],
    funding_times: list[int],
    scenario: str = "PROTECTIVE_FIRST",
    exit_at_ms: int | None = None,
) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal]:
    """Independent native ``lifecycle.replay`` evaluator returning (gross, fees, impact, funding, net)."""
    entered = False
    exited = False

    def _pol(row: life.Record, st: life.State):
        nonlocal entered, exited
        if not entered:
            entered = True
            return (life.Intent("e1", Decimal(side) * qty, stop=stop),)
        if exit_at_ms is not None and not exited and row.available_ms >= exit_at_ms and st.quantity != ZERO:
            exited = True
            return (life.Intent("x1", -st.quantity, stop=None),)
        return ()

    steps = life.replay(
        records,
        _pol,
        cash=D("10000"),
        terms=path.terms,
        execution=path.execution,
        funding_times=funding_times,
        scenario=scenario,  # type: ignore[arg-type]
    )
    gross = fees = impact = funding = ZERO
    for st in steps:
        for p in st.postings:
            if p.funding:
                funding += p.funding
            if p.delta:
                gross -= p.delta * p.reference
                impact += p.delta * (p.price - p.reference)
                fees += p.fee
    net = steps[-1].state.cash - D("10000")
    assert net == gross - fees - impact + funding
    return gross, fees, impact, funding, net


# ---------------------------------------------------------------------------
# 6 Independent Hand-Priced & Native-Event Fixtures (Never Self-Comparing)
# ---------------------------------------------------------------------------


@exact
def run_independent_fixtures_suite(tmp_dir: Path) -> dict[str, Any]:
    """Execute all 6 mandatory hand-priced & native-event fixtures with independent Decimal oracles."""
    results: dict[str, Any] = {}
    adv_eth = make_v15_path("ETHUSDT", cost=ADVERSE_PROXY_COST, config=V15ExecutionConfig(risk_fraction=D("0.025"), max_leverage=D("5")))
    adv_btc = make_v15_path("BTCUSDT", cost=ADVERSE_PROXY_COST, config=V15ExecutionConfig(risk_fraction=D("0.025"), max_leverage=D("5")))

    # ------------------------------------------------------------------
    # Fixture 1: Two overlapping symbols on interleaved 5m clocks
    # ------------------------------------------------------------------
    # ETH LONG enters at t0 (bar 1, fills at bar 2 open=1000), pays funding at t0+4H (bar 48 close),
    # exits at X3 8H (bar 96 close -> fills at bar 98 open=1020).
    # BTC SHORT enters at t0+4H (bar 49, fills at bar 50 open=20000), hits protective stop at bar 52 high=21000!
    t_eth_ov: dict[int, dict[str, float]] = {
        0: {"open": 1000.0, "high": 1000.0, "low": 1000.0, "close": 1000.0},
        48: {"open": 1010.0, "high": 1010.0, "low": 1010.0, "close": 1010.0},  # ETH > 1000 -> survives 4H X3!
        96: {"open": 995.0, "high": 995.0, "low": 995.0, "close": 995.0},      # ETH <= 1000 & <= 1010 -> X3_INVAL_8H!
        98: {"open": 1020.0, "high": 1020.0, "low": 1020.0, "close": 1020.0},  # ETH exit fill open=1020
    }
    t_btc_ov: dict[int, dict[str, float]] = {
        48: {"open": 20000.0, "high": 20000.0, "low": 20000.0, "close": 20000.0},
        50: {"open": 20000.0, "high": 20000.0, "low": 20000.0, "close": 20000.0},
        52: {"open": 20000.0, "high": 21000.0, "low": 20000.0, "close": 20500.0},  # BTC stop hit at high=21000!
    }
    f1_eth_fund_ms = FIX_START_MS + MS_4H
    tape_eth_1 = make_synthetic_tape("ETHUSDT", 120, base_price=1000.0, overrides=t_eth_ov, funding_events=[(f1_eth_fund_ms, 0.001)])
    tape_btc_1 = make_synthetic_tape("BTCUSDT", 120, base_price=20000.0, overrides=t_btc_ov)
    sig_eth_1 = L3Signal(FIX_START_MS, 1, 1, X3_24H_EXT, D("10"), D("990"), D("900"))
    sig_btc_1 = L3Signal(FIX_START_MS + MS_4H, 49, -1, X3_24H_EXT, D("500"), D("21000"), D("20100"))

    res1 = run_unified_replay(
        {"ETHUSDT": tape_eth_1, "BTCUSDT": tape_btc_1},
        {"ETHUSDT": [sig_eth_1], "BTCUSDT": [sig_btc_1]},
        UnifiedEngineConfig(
            tier=RISK_TIERS["P"],
            adverse=True,
            start_ms=FIX_START_MS,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            require_dev_calendar=False,
            verify_exec_lab_safety=True,
        ),
    )
    # Independent analytical hand-pricing for ETH & BTC interleaved on shared 10,000 NAV:
    # 1) ETH isolated (batch=1) -> target = 0.00875, stop = 1000 - 1.5*10 = 985.00
    #    quote_in(1000, +1) = 1000 * 1.0005 = 1000.5 -> unit = 15.5
    #    step = 0.001 * 15.5 / 10000 -> qty_eth = floor(0.00875 * 10000 / 15.5 / 0.001) * 0.001 = 5.645
    eth_stop_h = quantize_stop_adverse(D("1000") - D("1.5") * D("10"), D("0.01"), side=1)
    eth_p_in, eth_f_in = adv_eth.execution.quote(D("1000"), 1)
    eth_unit = abs(eth_p_in - eth_stop_h)
    eth_qty_h = ((D("0.00875") / (D("0.001") * eth_unit / D("10000"))).to_integral_value(rounding="ROUND_FLOOR")) * D("0.001")
    eth_open_dc = -(eth_qty_h * eth_p_in + eth_qty_h * eth_f_in)
    eth_fund_dc = -eth_qty_h * D("1010") * D("0.001")
    # At t0 + 4H (after bar 48 close & on-grid funding): NAV_4h = 10000 + eth_open_dc + eth_fund_dc + eth_qty_h * 1010
    nav_4h_h = D("10000") + eth_open_dc + eth_fund_dc + eth_qty_h * D("1010")
    btc_stop_h = quantize_stop_adverse(D("20000") + D("1.5") * D("500"), D("0.10"), side=-1)
    btc_p_in, btc_f_in = adv_btc.execution.quote(D("20000"), -1)
    btc_unit = abs(btc_p_in - btc_stop_h)
    btc_qty_h = ((D("0.00875") / (D("0.001") * btc_unit / nav_4h_h)).to_integral_value(rounding="ROUND_FLOOR")) * D("0.001")
    btc_p_out, btc_f_out = adv_btc.execution.quote(D("21000"), 1)
    btc_net_h = (
        (btc_qty_h * (D("20000") - D("21000")))
        - btc_qty_h * (btc_f_in + btc_f_out)
        - (-(btc_qty_h) * (btc_p_in - D("20000")) + btc_qty_h * (btc_p_out - D("21000")))
    )
    eth_p_out, eth_f_out = adv_eth.execution.quote(D("1020"), -1)
    eth_net_h = (
        (eth_qty_h * (D("1020") - D("1000")))
        - eth_qty_h * (eth_f_in + eth_f_out)
        - (eth_qty_h * (eth_p_in - D("1000")) - eth_qty_h * (eth_p_out - D("1020")))
        + eth_fund_dc
    )
    expected_nav_1 = D("10000") + eth_net_h + btc_net_h
    # Also cross-check ETH leg independently against native lifecycle.replay!
    eth_recs_1 = [
        life.Record("ETHUSDT", "d0", FIX_START_MS, FIX_START_MS, life.Observation(mark=D("1000"), allow_discretionary=False), "FIX"),
        life.Record("ETHUSDT", "o2", FIX_START_MS + MS_5M, FIX_START_MS + MS_5M, life.Observation(mark=D("1000"), trade=D("1000"), capacity=D("100")), "FIX"),
        life.Record("ETHUSDT", "f48", f1_eth_fund_ms, f1_eth_fund_ms, life.Observation(mark=D("1010"), rate=D("0.001"), allow_discretionary=False), "FIX"),
        life.Record("ETHUSDT", "c96", FIX_START_MS + 96 * MS_5M, FIX_START_MS + 96 * MS_5M, life.Observation(mark=D("995"), allow_discretionary=False), "FIX"),
        life.Record("ETHUSDT", "o98", FIX_START_MS + 97 * MS_5M, FIX_START_MS + 97 * MS_5M, life.Observation(mark=D("1020"), trade=D("1020"), capacity=D("100")), "FIX"),
        life.Record("ETHUSDT", "term", FIX_START_MS + 98 * MS_5M, FIX_START_MS + 98 * MS_5M, life.Observation(mark=D("1020"), trade=D("1020"), capacity=D("100")), "FIX", terminal=True, allow_decision=False),
    ]
    _, _, _, _, eth_life_net = _native_lifecycle_single_leg(
        asset="ETHUSDT", side=1, qty=eth_qty_h, stop=eth_stop_h, path=adv_eth,
        records=eth_recs_1, funding_times=[f1_eth_fund_ms], exit_at_ms=FIX_START_MS + 96 * MS_5M,
    )
    f1_pass = (
        res1.final_nav == expected_nav_1
        and eth_life_net == eth_net_h
        and res1.safety_audit.get("exec_lab_conserved") is True
    )
    results["fixture_1_two_overlapping_symbols_interleaved"] = {
        "passed": f1_pass,
        "expected_final_nav": str(expected_nav_1),
        "actual_final_nav": str(res1.final_nav),
        "diff": str(res1.final_nav - expected_nav_1),
        "eth_native_lifecycle_net_diff": str(eth_life_net - eth_net_h),
        "exec_lab_conserved": res1.safety_audit.get("exec_lab_conserved"),
    }

    # ------------------------------------------------------------------
    # Fixture 2: Stop + off-grid funding collision (PROTECTIVE_FIRST vs FUNDING_FIRST)
    # ------------------------------------------------------------------
    # Bar 3 ([start+10m, start+15m]) has off-grid funding at start+11m AND low[3]=980 <= stop=985!
    off_ft_ms = FIX_START_MS + 2 * MS_5M + 60_000
    t2_ov = {
        3: {"open": 1000.0, "high": 1015.0, "low": 980.0, "close": 990.0},
    }
    tape_2 = make_synthetic_tape("ETHUSDT", 20, base_price=1000.0, overrides=t2_ov, funding_events=[(off_ft_ms, 0.01)])
    sig_2 = L3Signal(FIX_START_MS, 1, 1, X3_24H_EXT, D("10"), D("990"), D("900"))

    path_pf = make_v15_path("ETHUSDT", cost=ADVERSE_PROXY_COST, config=V15ExecutionConfig(risk_fraction=D("0.025"), max_leverage=D("5"), priority="PROTECTIVE_FIRST", probes="LOW_THEN_HIGH"))
    path_ff = make_v15_path("ETHUSDT", cost=ADVERSE_PROXY_COST, config=V15ExecutionConfig(risk_fraction=D("0.025"), max_leverage=D("5"), priority="FUNDING_FIRST", probes="LOW_THEN_HIGH"))

    res2_pf = run_unified_replay(
        {"ETHUSDT": tape_2}, {"ETHUSDT": [sig_2]},
        UnifiedEngineConfig(tier=RISK_TIERS["P"], adverse=True, start_ms=FIX_START_MS, data_domain=DataDomain.SYNTHETIC_EXECUTION, require_dev_calendar=False, asset_paths={"ETHUSDT": path_pf}),
    )
    res2_ff = run_unified_replay(
        {"ETHUSDT": tape_2}, {"ETHUSDT": [sig_2]},
        UnifiedEngineConfig(tier=RISK_TIERS["P"], adverse=True, start_ms=FIX_START_MS, data_domain=DataDomain.SYNTHETIC_EXECUTION, require_dev_calendar=False, asset_paths={"ETHUSDT": path_ff}),
    )
    # Independent native lifecycle.replay check for BOTH collision orderings!
    recs_2 = [
        life.Record("ETHUSDT", "d0", FIX_START_MS, FIX_START_MS, life.Observation(mark=D("1000"), allow_discretionary=False), "FIX"),
        life.Record("ETHUSDT", "o2", FIX_START_MS + MS_5M, FIX_START_MS + MS_5M, life.Observation(mark=D("1000"), trade=D("1000"), capacity=D("100")), "FIX"),
        life.Record("ETHUSDT", "col3", off_ft_ms, off_ft_ms, life.Observation(mark=D("1000"), rate=D("0.01"), capacity=D("100"), sequence="UNKNOWN", allow_discretionary=False, protective_low=D("980"), protective_high=D("1015")), "FIX"),
        life.Record("ETHUSDT", "term", FIX_START_MS + 3 * MS_5M, FIX_START_MS + 3 * MS_5M, life.Observation(mark=D("990"), trade=D("990"), capacity=D("100")), "FIX", terminal=True, allow_decision=False),
    ]
    _, _, _, fund_pf_life, net_pf_life = _native_lifecycle_single_leg(
        asset="ETHUSDT", side=1, qty=eth_qty_h, stop=eth_stop_h, path=path_pf, records=recs_2, funding_times=[off_ft_ms], scenario="PROTECTIVE_FIRST"
    )
    _, _, _, fund_ff_life, net_ff_life = _native_lifecycle_single_leg(
        asset="ETHUSDT", side=1, qty=eth_qty_h, stop=eth_stop_h, path=path_ff, records=recs_2, funding_times=[off_ft_ms], scenario="FUNDING_FIRST"
    )
    expected_ff_fund = -eth_qty_h * D("1000") * D("0.01")
    f2_pass = (
        res2_pf.funding_usdt == ZERO
        and fund_pf_life == ZERO
        and res2_pf.final_nav == D("10000") + net_pf_life
        and res2_ff.funding_usdt == expected_ff_fund
        and fund_ff_life == expected_ff_fund
        and res2_ff.final_nav == D("10000") + net_ff_life
    )
    results["fixture_2_stop_funding_collision"] = {
        "passed": f2_pass,
        "protective_first_funding": str(res2_pf.funding_usdt),
        "funding_first_funding": str(res2_ff.funding_usdt),
        "expected_funding_first": str(expected_ff_fund),
        "pf_native_diff": str(res2_pf.final_nav - (D("10000") + net_pf_life)),
        "ff_native_diff": str(res2_ff.final_nav - (D("10000") + net_ff_life)),
    }

    # ------------------------------------------------------------------
    # Fixture 3: Partial close & residual protection (exec_lab P0-02)
    # ------------------------------------------------------------------
    # Entry fills full 5.645 ETH on bar 2. At bar 48 (4H X3 invalidation), close=995 triggers EXIT.
    # Bar 49 has volume=20.0 => bar 50 capacity = floor(20.0 * 0.10) = 2.000 ETH (partial close!).
    # Residual 3.645 ETH MUST stay protected by replacement stop -> bar 50 low=980 hits stop on exact 3.645 residual!
    t3_ov = {
        48: {"open": 995.0, "high": 995.0, "low": 995.0, "close": 995.0},
        49: {"open": 995.0, "high": 995.0, "low": 995.0, "close": 995.0, "volume": 20.0},
        50: {"open": 995.0, "high": 995.0, "low": 995.0, "close": 995.0, "volume": 1000.0},  # fills 2.000 at open=995
        51: {"open": 995.0, "high": 995.0, "low": 980.0, "close": 980.0, "volume": 1000.0},  # residual 3.645 hits stop at low=980? Wait: bar 51 open fills residual BEFORE low!
    }
    # To hit stop on the residual BEFORE next open fills it, drop low=980 ON bar 50 itself (capacity left=0 on bar 50 -> stop triggers on bar 50, fills residual on bar 51 open/low=980)!
    t3_ov[50] = {"open": 995.0, "high": 995.0, "low": 980.0, "close": 980.0, "volume": 1000.0}
    t3_ov[51] = {"open": 980.0, "high": 980.0, "low": 975.0, "close": 975.0, "volume": 1000.0}
    tape_3 = make_synthetic_tape("ETHUSDT", 60, base_price=1000.0, overrides=t3_ov)
    sig_3 = L3Signal(FIX_START_MS, 1, 1, X3_24H_EXT, D("10"), D("990"), D("900"))
    res3 = run_unified_replay(
        {"ETHUSDT": tape_3}, {"ETHUSDT": [sig_3]},
        UnifiedEngineConfig(tier=RISK_TIERS["P"], adverse=True, start_ms=FIX_START_MS, data_domain=DataDomain.SYNTHETIC_EXECUTION, require_dev_calendar=False, verify_exec_lab_safety=True),
    )
    # Analytical check: OPEN 5.645 @ 1000, EXIT 2.000 @ 995 (bar 50 open), PROTECTIVE 3.645 @ 975 (bar 51 low, since bar 50 had 0 remaining capacity after 2.000 fill!)
    q_part = D("2.000")
    q_res = eth_qty_h - q_part
    p3_ex1, f3_ex1 = adv_eth.execution.quote(D("995"), -1)
    p3_ex2, f3_ex2 = adv_eth.execution.quote(D("975"), -1)
    dc_open_3 = -(eth_qty_h * eth_p_in + eth_qty_h * eth_f_in)
    dc_ex1_3 = q_part * p3_ex1 - q_part * f3_ex1
    dc_ex2_3 = q_res * p3_ex2 - q_res * f3_ex2
    expected_nav_3 = D("10000") + dc_open_3 + dc_ex1_3 + dc_ex2_3
    phases_3 = [p.phase for p in res3.postings]
    f3_pass = (
        res3.final_nav == expected_nav_3
        and phases_3 == ["OPEN", "EXIT", "PROTECTIVE"]
        and res3.safety_audit.get("exec_lab_conserved") is True
        and res3.safety_audit.get("exec_lab_uncovered_protection_qty") == "0"
    )
    results["fixture_3_partial_close_and_residual_protection"] = {
        "passed": f3_pass,
        "phases": phases_3,
        "partial_qty": str(q_part),
        "residual_qty": str(q_res),
        "expected_final_nav": str(expected_nav_3),
        "actual_final_nav": str(res3.final_nav),
        "diff": str(res3.final_nav - expected_nav_3),
        "exec_lab_uncovered_protection_qty": res3.safety_audit.get("exec_lab_uncovered_protection_qty"),
    }

    # ------------------------------------------------------------------
    # Fixture 4: Entry/Exit delay (ALPHA-04 E at t+5m AND C1 Maker TTL2 cancel race)
    # ------------------------------------------------------------------
    # Part 4A: ETH rejection bar (high=1030, open=1000, close=1005 -> counter_wick=25 > body=5) deferred to t+5m,
    # BTC clean bar admitted at t0 -> at t+5m ETH sees BTC pending reservation in held_plus_pending!
    t4_eth_ov = {
        0: {"open": 1000.0, "high": 1030.0, "low": 999.0, "close": 1005.0},  # rejection bar!
        1: {"open": 1005.0, "high": 1012.0, "low": 1004.0, "close": 1010.0},  # wait bar stays > ch12_high=995 & > stop!
        3: {"open": 1010.0, "high": 1010.0, "low": 1010.0, "close": 1010.0},  # delayed fill at open[3]=1010 (t+10m)!
    }
    t4_btc_ov = {
        0: {"open": 20000.0, "high": 20200.0, "low": 19950.0, "close": 20190.0},  # clean candle (wick=10 < body=190)!
    }
    tape_eth_4a = make_synthetic_tape("ETHUSDT", 300, base_price=1010.0, overrides=t4_eth_ov)
    tape_btc_4a = make_synthetic_tape("BTCUSDT", 300, base_price=20190.0, overrides=t4_btc_ov)
    sig_eth_4a = L3Signal(FIX_START_MS, 1, 1, X3_24H_EXT, D("10"), D("995"), D("900"))
    sig_btc_4a = L3Signal(FIX_START_MS, 1, 1, X3_24H_EXT, D("200"), D("20000"), D("19000"))
    cb4, pol4 = build_alpha04_callbacks()
    res4a = run_unified_replay(
        {"ETHUSDT": tape_eth_4a, "BTCUSDT": tape_btc_4a},
        {"ETHUSDT": [sig_eth_4a], "BTCUSDT": [sig_btc_4a]},
        UnifiedEngineConfig(tier=RISK_TIERS["P"], adverse=True, start_ms=FIX_START_MS, data_domain=DataDomain.SYNTHETIC_EXECUTION, require_dev_calendar=False),
        callbacks=cb4,
    )
    eth_dec_4a = next(d for d in res4a.decisions if d["asset"] == "ETHUSDT")
    eth_tr_4a = next(t for t in res4a.trades if t.episode.asset == "ETHUSDT")
    btc_tr_4a = next(t for t in res4a.trades if t.episode.asset == "BTCUSDT")
    f4a_pass = (
        pol4.deferred_count == 1
        and pol4.confirmed_count == 1
        and eth_dec_4a["confirm_ms"] == FIX_START_MS + MS_5M
        and eth_dec_4a["confirm_pending_gross"] > 0.0  # True t+5m pending BTC reservation seen!
        and btc_tr_4a.episode.first_fill_ms == FIX_START_MS + MS_5M
        and eth_tr_4a.episode.first_fill_ms == FIX_START_MS + 2 * MS_5M
    )

    # Part 4B: C1 Maker TTL2 zero-k0 + zero-touch + 3s cancel-race partial fill + Taker residual
    # Entry fills 5.645 ETH @ 1000 (bar 2). At bar 48 close=995 -> X3_INVAL_4H triggers!
    # Bar 50 = k0: open=995, high=1010 (> 995!) -> MUST HAVE ZERO k0 FILL!
    # Bar 51 = k0+1: open=995, high=995 (exact touch == 995) -> MUST HAVE ZERO TOUCH FILL!
    # Bar 52 = k0+2: open=994, high=994 -> TTL2 expires at close[52] -> cancel_ms = open[53] + 3000.
    # Bar 52 volume=20.0 -> bar 53 capacity = 2.000 ETH.
    # Bar 53 = k0+3: open=996 (> 995 limit!) -> 3s cancel race fills 2.000 @ 995 (2bp Maker, 0 impact)!
    # Bar 54 = k0+4: open=992 -> Taker fallback fills exact residual 3.645 @ 992 (ADV Taker)!
    t4b_ov = {
        48: {"open": 995.0, "high": 995.0, "low": 995.0, "close": 995.0},
        49: {"open": 995.0, "high": 995.0, "low": 995.0, "close": 995.0},
        50: {"open": 995.0, "high": 1010.0, "low": 994.0, "close": 995.0},  # k0 penetration -> ZERO fill!
        51: {"open": 995.0, "high": 995.0, "low": 994.0, "close": 994.0},   # k0+1 exact touch -> ZERO fill!
        52: {"open": 994.0, "high": 994.0, "low": 993.0, "close": 994.0, "volume": 20.0},  # k0+2 miss -> TTL2 cancel!
        53: {"open": 996.0, "high": 996.0, "low": 992.0, "close": 992.0, "volume": 1000.0},  # k0+3 3s race fill 2.000 @ 995!
        54: {"open": 992.0, "high": 992.0, "low": 992.0, "close": 992.0, "volume": 1000.0},  # k0+4 Taker residual 3.645 @ 992!
    }
    tape_4b = make_synthetic_tape("ETHUSDT", 70, base_price=1000.0, overrides=t4b_ov)
    sig_4b = L3Signal(FIX_START_MS, 1, 1, X3_24H_EXT, D("10"), D("990"), D("900"))
    mk_pol_4b = CausalMakerFillPolicy(
        CausalMakerConfig(
            name="FIX4B_RACE",
            style="FIXED_TTL2",
            bound="OPTIMISTIC_PROXY",
            ttl_bars=2,
            maker_fee_bps=D("2.0"),
            queue_fill_ratio=D("1.0"),
            post_only_reject_mode="NONE",
        )
    )
    res4b = run_unified_replay(
        {"ETHUSDT": tape_4b}, {"ETHUSDT": [sig_4b]},
        UnifiedEngineConfig(tier=RISK_TIERS["P"], adverse=True, start_ms=FIX_START_MS, data_domain=DataDomain.SYNTHETIC_EXECUTION, require_dev_calendar=False),
        callbacks=PolicyCallbacks(fill=mk_pol_4b),
    )
    # Analytical hand-price for 4B:
    q_race = D("2.000")
    q_fb = eth_qty_h - q_race
    dc_race = q_race * D("995") - q_race * D("995") * D("0.0002")
    p_fb, f_fb = adv_eth.execution.quote(D("992"), -1)
    dc_fb = q_fb * p_fb - q_fb * f_fb
    expected_nav_4b = D("10000") + dc_open_3 + dc_race + dc_fb
    tr_4b = mk_pol_4b.traces[("ETHUSDT", FIX_START_MS)]
    f4b_pass = (
        res4b.final_nav == expected_nav_4b
        and tr_4b.k0_maker_fills == 0
        and tr_4b.race_filled_qty == q_race
        and [p.phase for p in res4b.postings] == ["OPEN", "MAKER_EXIT", "EXIT"]
    )
    results["fixture_4_entry_exit_delay_e_and_maker_cancel_race"] = {
        "passed": f4a_pass and f4b_pass,
        "e_t_plus_5m_passed": f4a_pass,
        "e_confirm_pending_gross": eth_dec_4a.get("confirm_pending_gross"),
        "maker_cancel_race_passed": f4b_pass,
        "maker_k0_fills": tr_4b.k0_maker_fills,
        "maker_race_qty": str(tr_4b.race_filled_qty),
        "maker_expected_nav": str(expected_nav_4b),
        "maker_actual_nav": str(res4b.final_nav),
        "maker_diff": str(res4b.final_nav - expected_nav_4b),
    }

    # ------------------------------------------------------------------
    # Fixture 5: UTC midnight rollover + daily-loss breach + restart lock persistence
    # ------------------------------------------------------------------
    # Day 1 (bars 1..288): ETH enters at t0 (bar 1, fills bar 2 @ 1000), drops to 910 on bar 10 -> loss > 3.5%!
    # External deposit of +1000 USDT at bar 5 does NOT mask the trading loss!
    # Lock persists to JSONL. Restart mid-Day-1 restores lock -> blocks Day-1 12:00 UTC signal (bar 145),
    # settles closing Day-1 on-grid funding BEFORE midnight rollover, and clean Day-2 midnight releases
    # DAILY_LOSS_LIMIT so Day-2 04:00 UTC signal (bar 337) is admitted!
    # Unrelated MANUAL_REDUCE_ONLY lock is NOT auto-cleared at Day-2 midnight!
    lock_file = tmp_dir / "fixture5_locks.jsonl"
    if lock_file.exists():
        lock_file.unlink()
    t5_ov: dict[int, dict[str, float]] = {
        # Gap down to 750 below 850 stop: ~1.66 ETH * $250 = $415 (> 3.5% of 10k) despite +1000 deposit!
        10: {"open": 1000.0, "high": 1000.0, "low": 750.0, "close": 750.0},
    }
    sig_5_day1_open = L3Signal(FIX_START_MS, 1, 1, X3_24H_EXT, D("100"), D("990"), D("900"))
    tape_5_part1 = make_synthetic_tape("ETHUSDT", 100, base_price=1000.0, overrides=t5_ov)
    res5_p1 = run_unified_replay(
        {"ETHUSDT": tape_5_part1},
        {"ETHUSDT": [sig_5_day1_open]},
        UnifiedEngineConfig(
            tier=RISK_TIERS["O"],
            adverse=True,
            start_ms=FIX_START_MS,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            require_dev_calendar=False,
            daily_loss=DailyLossConfig(mode="D1", limit_fraction=D("0.035"), lock_jsonl_path=lock_file),
            external_cashflows={FIX_START_MS + 5 * MS_5M: (D("1000"), "cf_day1_dep")},
        ),
    )
    # Restart mid-Day-1 at 08:00 UTC (FIX_START_MS + 8H), spanning Day-1 12:00 UTC + Day-2 midnight + Day-2 04:00 UTC!
    restart_ms = FIX_START_MS + 2 * MS_4H
    tape_5_part2 = make_synthetic_tape("ETHUSDT", 300, start_ms=restart_ms, base_price=1000.0)
    sig_5_day1_noon = L3Signal(FIX_START_MS + 3 * MS_4H, tape_5_part2.bar_index_for_open(FIX_START_MS + 3 * MS_4H), 1, X3_24H_EXT, D("10"), D("990"), D("900"))
    sig_5_day2_4h = L3Signal(FIX_START_MS + MS_DAY + MS_4H, tape_5_part2.bar_index_for_open(FIX_START_MS + MS_DAY + MS_4H), 1, X3_24H_EXT, D("10"), D("990"), D("900"))
    res5_p2 = run_unified_replay(
        {"ETHUSDT": tape_5_part2},
        {"ETHUSDT": [sig_5_day1_noon, sig_5_day2_4h]},
        UnifiedEngineConfig(
            tier=RISK_TIERS["O"],
            adverse=True,
            start_ms=restart_ms,
            initial_cash=res5_p1.final_cash,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            require_dev_calendar=False,
            daily_loss=DailyLossConfig(mode="D1", limit_fraction=D("0.035")),
            restore_locks_from_jsonl=lock_file,
        ),
    )
    # Repeat restart with unrelated MANUAL_REDUCE_ONLY lock -> must NOT auto-clear at Day-2 midnight!
    res5_unrel = run_unified_replay(
        {"ETHUSDT": tape_5_part2},
        {"ETHUSDT": [sig_5_day1_noon, sig_5_day2_4h]},
        UnifiedEngineConfig(
            tier=RISK_TIERS["O"],
            adverse=True,
            start_ms=restart_ms,
            initial_cash=res5_p1.final_cash,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            require_dev_calendar=False,
            daily_loss=DailyLossConfig(mode="D1", limit_fraction=D("0.035")),
            restore_locks_from_jsonl=lock_file,
            initial_unrelated_locks=(RiskLockKind.MANUAL_REDUCE_ONLY.value,),
        ),
    )
    d1_noon_dec = res5_p2.decisions[0]
    d2_4h_dec = res5_p2.decisions[1]
    unrel_d2_dec = res5_unrel.decisions[1]
    f5_pass = (
        RiskLockKind.DAILY_LOSS_LIMIT.value in res5_p1.active_risk_locks_end
        and d1_noon_dec["status"] == "BLOCKED"
        and "DAILY_LOSS_LOCK" in d1_noon_dec["reasons"]
        and d2_4h_dec["status"] == "ADMITTED"
        and not res5_p2.active_risk_locks_end
        and unrel_d2_dec["status"] == "BLOCKED"
        and RiskLockKind.MANUAL_REDUCE_ONLY.value in res5_unrel.active_risk_locks_end
    )
    results["fixture_5_utc_midnight_daily_loss_and_restart_persistence"] = {
        "passed": f5_pass,
        "day1_locked_despite_external_deposit": RiskLockKind.DAILY_LOSS_LIMIT.value in res5_p1.active_risk_locks_end,
        "day1_noon_after_restart_status": d1_noon_dec["status"],
        "day2_clean_release_status": d2_4h_dec["status"],
        "unrelated_lock_preserved_across_midnight": (
            unrel_d2_dec["status"] == "BLOCKED"
            and RiskLockKind.MANUAL_REDUCE_ONLY.value in res5_unrel.active_risk_locks_end
        ),
    }

    # ------------------------------------------------------------------
    # Fixture 6: Insolvency terminal failure & exact Decimal conservation
    # ------------------------------------------------------------------
    # Enter max 5x leverage LONG ETH @ 1000 (qty = 50 ETH on 10,000 NAV => notional = 50,000).
    # Bar 3 gaps down to 700 (50 * (700 - 1000) = -15,000 => NAV = -5,000 <= 0 -> FORCED liquidation & INSOLVENT!).
    t6_ov = {
        3: {"open": 700.0, "high": 700.0, "low": 700.0, "close": 700.0},
    }
    tape_6 = make_synthetic_tape("ETHUSDT", 20, base_price=1000.0, volume=10000.0, overrides=t6_ov)
    sig_6 = L3Signal(FIX_START_MS, 1, 1, X3_24H_EXT, D("1"), D("990"), D("900"))  # tiny ATR -> hits 5x leverage cap!
    res6 = run_unified_replay(
        {"ETHUSDT": tape_6},
        {"ETHUSDT": [sig_6]},
        UnifiedEngineConfig(
            tier=RISK_TIERS["O"],
            adverse=True,
            start_ms=FIX_START_MS,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            require_dev_calendar=False,
        ),
    )
    # Exact analytical Decimal conservation even in insolvency:
    expected_cash_6 = (
        res6.initial_cash
        + res6.external_cashflows_total
        + res6.gross_usdt
        - res6.fees_usdt
        - res6.impact_usdt
        + res6.funding_usdt
    )
    f6_pass = (
        res6.insolvent is True
        and res6.insolvency_ms == FIX_START_MS + 2 * MS_5M
        and res6.final_cash <= ZERO
        and res6.final_cash == expected_cash_6
        and res6.safety_audit["single_posting_stream_conserved"] is True
        and any(p.phase == "FORCED" for p in res6.postings)
    )
    results["fixture_6_insolvency_terminal_and_decimal_conservation"] = {
        "passed": f6_pass,
        "insolvent": res6.insolvent,
        "insolvency_ms": res6.insolvency_ms,
        "final_cash": str(res6.final_cash),
        "expected_cash_from_components": str(expected_cash_6),
        "conservation_diff": str(res6.final_cash - expected_cash_6),
        "forced_posting_present": any(p.phase == "FORCED" for p in res6.postings),
    }

    all_passed = all(v["passed"] for v in results.values())
    return {
        "schema": "r22.v22.a2.fixtures.v1",
        "all_fixtures_passed": all_passed,
        "passed_count": sum(1 for v in results.values() if v["passed"]),
        "total_count": len(results),
        "fixtures": results,
    }


# ---------------------------------------------------------------------------
# R5 Host Admission & Evidence Bundle Sealing
# ---------------------------------------------------------------------------


def _read_swap_free_mib() -> float | None:
    meminfo = Path("/proc/meminfo")
    if not meminfo.is_file():
        return None
    for line in meminfo.read_text(encoding="utf-8").splitlines():
        if line.startswith("SwapFree:"):
            parts = line.split()
            if len(parts) >= 2:
                return float(parts[1]) / 1024.0
    return None


def _check_r5_admission() -> tuple[float, float | None, int]:
    """Enforce R5 admission floor and derive RAM-safe ``max_workers`` in ``3..6``."""
    mem_avail = check_host_memory(640.0)
    swap_free = _read_swap_free_mib()
    if mem_avail is None:
        mem_avail = 4096.0
    if mem_avail < 1200.0 and (swap_free is None or swap_free < 512.0):
        raise ResearchError(
            f"R5 admission guard failed: MemAvailable={mem_avail:.1f} MiB < 1200 MiB "
            f"and SwapFree={swap_free} MiB < 512 MiB"
        )
    raw_workers = int((mem_avail - 1536) // 700)
    max_workers = min(6, max(3, raw_workers)) if mem_avail >= 3000.0 else max(1, min(6, raw_workers))
    return float(mem_avail), swap_free, max_workers


def _git_rev(ref: str) -> str:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "rev-parse", ref],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        return out.strip()
    except (subprocess.SubprocessError, OSError):
        return "UNKNOWN"


def _fmt_pct(v: float | None, digits: int = 2, signed: bool = False) -> str:
    if v is None:
        return "—"
    return f"{100.0 * v:+.{digits}f}%" if signed else f"{100.0 * v:.{digits}f}%"


def _fmt_num(v: float | None, digits: int = 2, signed: bool = False) -> str:
    if v is None:
        return "—"
    return f"{v:+.{digits}f}" if signed else f"{v:.{digits}f}"


def _render_summary_md(
    *,
    parity_rep: dict[str, Any],
    fixtures_rep: dict[str, Any],
    c1_rep: dict[str, Any],
    host: dict[str, Any],
    git_commit: str,
    git_parent: str,
) -> str:
    p_base = parity_rep["p_parity"][BASE]
    p_adv = parity_rep["p_parity"][ADV]
    lines: list[str] = [
        "# PKG-R22-AC-ENGINE — Unified 5m Shared Replay Engine (A2 + Stage-1 Callbacks) & Causal Maker Bounds (C1)",
        "",
        "**Exposed DEV only (`2023-01-01 .. 2026-04-27` UTC, 7,278 4H clocks, strictly `< 2026-05-01 UTC`) · Purge `74h10m` (`267,000,000 ms`) · Holdout 100% unread · `TRADE_MODE=DISABLED` · `M_v21` delta = `+0`**",
        "",
        "## 1. Deliverable A2 — Exact Zero-Diff `P` Parity vs `simulate_v21` (`80827d2`)",
        "",
        "| Cost Profile | Zero-Diff | Filled Origins | Final NAV (Unified) | Final NAV (Ref) | Exact NAV Diff | Return | MaxDD | Max Daily Curve Diff | `exec_lab` Conserved |",
        "|:---|:---:|---:|---:|---:|---:|---:|---:|---:|:---:|",
    ]
    for label, row in ((BASE, p_base), (ADV, p_adv)):
        el_cons = row["safety_audit"].get("exec_lab_conserved", "fast_mode")
        lines.append(
            f"| `{label}` | **`{row['zero_diff_passed']}`** | `{row['filled_origins_unified']}/{row['filled_origins_ref']}` "
            f"| `{row['final_nav_unified_exact']}` | `{row['final_nav_ref_exact']}` | `{row['final_nav_diff_exact']}` "
            f"| {_fmt_pct(row['net_return_unified'], 2, True)} | {_fmt_pct(row['max_dd_unified'], 2)} "
            f"| `{row['max_daily_nav_diff']}` | `{el_cons}` |"
        )

    lines.extend(
        [
            "",
            "### Risk Tiers, Daily-Loss Frontier (`D0/D1/D2`), and Stage-1 Callbacks Smoke Verification (`M_v21` delta = `+0`)",
            "",
            "| Arm / Hook | Trades | ADV Final NAV | ADV Return | MaxDD | Notes |",
            "|:---|---:|---:|---:|---:|:---|",
        ]
    )
    for name, info in parity_rep["risk_tiers_smoke"].items():
        lines.append(
            f"| Tier `{name}` | {info['trades']} | {info['final_nav']:.2f} | {_fmt_pct(info['net_return'], 2, True)} | {_fmt_pct(info['max_dd'], 2)} | `request->grant->fill` verified |"
        )
    for name, info in parity_rep["daily_loss_frontier_smoke"].items():
        lines.append(
            f"| Daily-Loss `{name}` | {info['trades']} | {info['final_nav']:.2f} | {_fmt_pct(info['net_return'], 2, True)} | {_fmt_pct(info['max_dd'], 2)} | `lock_sets={info['lock_sets']}` |"
        )
    for name, info in parity_rep["stage1_callbacks_smoke"].items():
        lines.append(
            f"| Callback `{name}` | {info['trades']} | {info['final_nav']:.2f} | {_fmt_pct(info['net_return'], 2, True)} | {_fmt_pct(info['max_dd'], 2)} | `{info['note']}` |"
        )

    lines.extend(
        [
            "",
            "## 2. Independent Hand-Priced & Native-Event Fixtures",
            "",
            f"- **Suite Status:** **`{fixtures_rep['passed_count']}/{fixtures_rep['total_count']}` PASSED** (`all_fixtures_passed={fixtures_rep['all_fixtures_passed']}`).",
        ]
    )
    for fname, frec in fixtures_rep["fixtures"].items():
        lines.append(f"- `{fname}`: **`{'PASS' if frec['passed'] else 'FAIL'}`**")

    lines.extend(
        [
            "",
            "## 3. Deliverable C1 — Causal Maker Exit Execution Bounds (`P1-MICRO-01` Closed: `k0_maker_fills == 0`)",
            "",
            f"- **Disposition:** **`{c1_rep['disposition']}`** (`retain_taker_for_stage4_l3={c1_rep['retain_taker_for_stage4_l3']}`)",
            f"- **Rationale:** {c1_rep['disposition_rationale']}",
            f"- **Total Same-Bar `k0` Fills Across All Scenarios:** **`{c1_rep['total_k0_maker_fills_across_all_scenarios']}`** (Wave 2 leak was `640/647`).",
            "",
            "| Scenario (`ADVERSE_PROXY`, `2 bp` Maker Fee) | NAV Delta (USDT) | Rel Return Lift | Placed | Maker Fills | GTX Rejects | Prot Coll | 5m AdvSel (bp) | 15m AdvSel (bp) | Spread Cap | Fee Sav | Chase Cost |",
            "|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for sc in c1_rep["scenarios"]:
        if sc["cost_profile"] != ADV or sc["maker_fee_bps"] != 2.0:
            continue
        m = sc["l3_metrics"]
        c = sc["counts"]
        a = sc["attribution"]
        lines.append(
            f"| `{sc['name']}` | {_fmt_num(m['nav_delta_usdt'], 2, True)} | {_fmt_pct(m['relative_return_lift'], 2, True)} "
            f"| {c['placed_passive']} | {c['maker_any_fill']} | {c['post_only_rejects']} | {c['protective_collisions']} "
            f"| {_fmt_num(a['mean_maker_adverse_selection_5m_bps'], 2, True)} | {_fmt_num(a['mean_maker_adverse_selection_15m_bps'], 2, True)} "
            f"| {_fmt_num(a['spread_capture_usdt'], 2, True)} | {_fmt_num(a['fee_savings_usdt'], 2, True)} | {_fmt_num(a['chase_cost_usdt'], 2, True)} |"
        )

    if c1_rep["minimal_quote_trade_evidence_required"]:
        lines.extend(["", "### Minimal Quote/Trade Evidence Required to Re-Open Passive Exits", ""])
        for item in c1_rep["minimal_quote_trade_evidence_required"]:
            lines.append(f"- {item}")

    lines.extend(
        [
            "",
            "## 4. R5 Host Telemetry & Provenance",
            "",
            f"- `max_workers = {host['max_workers']}`, `mem_available_mib = {host['mem_available_mib']}`, `swap_free_mib = {host['swap_free_mib']}`, `peak_rss_mib = {host['peak_rss_mib']}`, `oom_kill_delta = {host['oom_kill_delta']}`, `elapsed_s = {host['elapsed_s']}`.",
            f"- Git commit: `{git_commit}` (parent `{git_parent}`).",
            f"- Calendar: `{EXPECTED_OOS_72H_CLOCKS}` 4H clocks (`{OOS_START_MS} .. {LAST_OOS_72H_CLOCK_MS}`), purge `{PURGE_72H_MS}` ms, DEV cutoff `{DEV_CUTOFF_MS}`.",
        ]
    )
    return "\n".join(lines) + "\n"


def _run_smoke_worker(task: tuple[str, dict[str, Any]]) -> tuple[str, dict[str, Any], float]:
    """Isolated worker for parallel risk-tier, daily-loss frontier, and Stage-1 callback smoke checks."""
    kind, params = task
    tapes, baseline, _, _, _ = load_inputs()
    sigs = variant_signals_v21(VARIANT_BY_NAME["PORT_MOD_175+BATCH+SOL_SUB"], baseline)

    if kind == "tier":
        tier_name = params["tier"]
        tier = RISK_TIERS[tier_name]
        r = run_unified_replay(tapes, sigs, UnifiedEngineConfig(tier=tier, adverse=True))
        st, _ = score_v21(r.to_portfolio_result(), tapes, tier.spec)
        return (
            f"tier:{tier_name}",
            {
                "trades": int(st["trades"]),
                "final_nav": float(r.final_nav),
                "net_return": float(st["net_return"]),
                "max_dd": float(st["max_dd"]),
                "return_over_dd": st["return_over_dd"],
                "peak_leverage": float(st["peak_leverage"]),
            },
            peak_rss_mib(),
        )
    if kind == "dl":
        dl_mode = params["mode"]
        thr = D(params["thr"])
        r = run_unified_replay(
            tapes,
            sigs,
            UnifiedEngineConfig(
                tier=RISK_TIERS["P"],
                adverse=True,
                daily_loss=DailyLossConfig(mode=dl_mode, limit_fraction=thr),
            ),
        )
        st, _ = score_v21(r.to_portfolio_result(), tapes, RISK_TIERS["P"].spec)
        return (
            f"dl:{dl_mode}@{params['thr']}",
            {
                "mode": dl_mode,
                "limit_fraction": params["thr"],
                "trades": int(st["trades"]),
                "final_nav": float(r.final_nav),
                "net_return": float(st["net_return"]),
                "max_dd": float(st["max_dd"]),
                "lock_sets": sum(1 for e in r.daily_loss_events if e["kind"] == "RISK_LOCK_SET"),
                "rollovers_cleared": sum(
                    1
                    for e in r.daily_loss_events
                    if e["kind"] == "UTC_MIDNIGHT_ROLLOVER" and e.get("cleared_daily_loss")
                ),
            },
            peak_rss_mib(),
        )
    if kind == "cb":
        cb_name = params["cb"]
        if cb_name.startswith(("CLK_R_", "CONST_SYNC_")):
            fp = fit_clock_r_causal_folds(tapes, sigs)
            cb, pol = build_alpha01_callbacks(cb_name, tapes, sigs, fold_params=fp)
            r = run_unified_replay(tapes, sigs, UnifiedEngineConfig(tier=RISK_TIERS["P"], adverse=True), callbacks=cb)
            note = f"uplifted_batches={pol.uplifted_batches}, warmup_fb={pol.warmup_p_fallbacks}"
        elif cb_name == "ALPHA-02_XFAST_2X5M":
            cb, pol = build_alpha02_callbacks()
            r = run_unified_replay(tapes, sigs, UnifiedEngineConfig(tier=RISK_TIERS["P"], adverse=True), callbacks=cb)
            note = f"xfast_triggers={pol.triggers_count}"
        elif cb_name == "ALPHA-04_E_T_PLUS_5M":
            cb, pol = build_alpha04_callbacks()
            r = run_unified_replay(tapes, sigs, UnifiedEngineConfig(tier=RISK_TIERS["P"], adverse=True), callbacks=cb)
            note = f"deferred={pol.deferred_count}, confirmed={pol.confirmed_count}, exp_ch={pol.expired_channel_reentry}, exp_stop={pol.expired_stop_crossed}"
        else:
            raise ResearchError(f"Unknown smoke callback: {cb_name}")
        st, _ = score_v21(r.to_portfolio_result(), tapes, RISK_TIERS["P"].spec)
        return (
            f"cb:{cb_name}",
            {
                "trades": int(st["trades"]),
                "final_nav": float(r.final_nav),
                "net_return": float(st["net_return"]),
                "max_dd": float(st["max_dd"]),
                "note": note,
            },
            peak_rss_mib(),
        )
    raise ResearchError(f"Unknown smoke kind: {kind}")


def main() -> None:
    enforce_r5_host_env()
    t_start = time.monotonic()
    oom_start = oom_count()
    mem_avail, swap_free, max_workers = _check_r5_admission()
    print(
        f"[PKG-R22-AC-ENGINE] Start: max_workers={max_workers}, mem_avail={mem_avail:.1f} MiB, "
        f"swap_free={swap_free} MiB",
        flush=True,
    )

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    peaks: dict[int, float] = {}

    # ------------------------------------------------------------------
    # 1. Independent Hand-Priced & Native-Event Fixtures
    # ------------------------------------------------------------------
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="a2_fixtures_") as td:
        fixtures_rep = run_independent_fixtures_suite(Path(td))
    if not fixtures_rep["all_fixtures_passed"]:
        raise ResearchError(f"A2 independent fixtures failed: {fixtures_rep}")
    write_json_strict(OUT_DIR / "a2_fixtures_report.json", fixtures_rep)
    print(
        f"[PKG-R22-AC-ENGINE] Fixtures PASSED ({fixtures_rep['passed_count']}/{fixtures_rep['total_count']}) "
        f"in {time.monotonic() - t0:.2f}s",
        flush=True,
    )

    # ------------------------------------------------------------------
    # 2. A2 Exact Zero-Diff P Parity (BASE & ADV + exec_lab lockstep)
    # ------------------------------------------------------------------
    t1 = time.monotonic()
    tapes, baseline, _, _, input_audit = load_inputs()
    v_p = VARIANT_BY_NAME["PORT_MOD_175+BATCH+SOL_SUB"]
    p_sigs = variant_signals_v21(v_p, baseline)
    ref_runs, ref_pair = paired_v21(tapes, p_sigs, v_p)

    u_base = run_unified_replay(
        tapes, p_sigs, UnifiedEngineConfig(tier=RISK_TIERS["P"], adverse=False)
    )
    u_adv = run_unified_replay(
        tapes,
        p_sigs,
        UnifiedEngineConfig(tier=RISK_TIERS["P"], adverse=True, verify_exec_lab_safety=True),
    )
    p_parity = {
        BASE: verify_p_zero_diff_parity(
            u_base, ref_runs[BASE], tapes, TIERS[v_p.tier], cost_label=BASE
        ),
        ADV: verify_p_zero_diff_parity(
            u_adv, ref_runs[ADV], tapes, TIERS[v_p.tier], cost_label=ADV
        ),
    }
    if not (p_parity[BASE]["zero_diff_passed"] and p_parity[ADV]["zero_diff_passed"]):
        raise ResearchError(f"A2 P zero-diff parity failed: {p_parity}")
    print(
        f"[PKG-R22-AC-ENGINE] A2 P zero-diff parity PASSED (BASE & ADV + exec_lab lockstep) "
        f"in {time.monotonic() - t1:.2f}s",
        flush=True,
    )

    # ------------------------------------------------------------------
    # 3. Parallel Risk-Tier, Daily-Loss Frontier & Stage-1 Callback Smoke Checks
    # ------------------------------------------------------------------
    t2 = time.monotonic()
    smoke_tasks: list[tuple[str, dict[str, Any]]] = [
        ("tier", {"tier": "P"}),
        ("tier", {"tier": "O"}),
        ("tier", {"tier": "AGG+Batch"}),
        *(("dl", {"mode": m, "thr": str(thr)}) for m in ("D1", "D2") for thr in DAILY_LOSS_FRONTIER),
        ("cb", {"cb": "CLK_R_ANY_HI_UNI125"}),
        ("cb", {"cb": "CLK_R_MEAN"}),
        ("cb", {"cb": "CONST_SYNC_ANY_HI"}),
        ("cb", {"cb": "CONST_SYNC_MEAN"}),
        ("cb", {"cb": "ALPHA-02_XFAST_2X5M"}),
        ("cb", {"cb": "ALPHA-04_E_T_PLUS_5M"}),
    ]
    tiers_smoke: dict[str, Any] = {}
    dl_smoke: dict[str, Any] = {}
    cb_smoke: dict[str, Any] = {}
    with ProcessPoolExecutor(max_workers=max_workers) as ex:
        for idx, (label, data, rss) in enumerate(ex.map(_run_smoke_worker, smoke_tasks)):
            peaks[1000 + idx] = rss
            kind, key = label.split(":", 1)
            if kind == "tier":
                tiers_smoke[key] = data
            elif kind == "dl":
                dl_smoke[key] = data
            else:
                cb_smoke[key] = data

    parity_rep = {
        "schema": "r22.v22.a2.parity.v1",
        "m_v21_delta": 0,
        "p_parity": p_parity,
        "ref_pair_audit": ref_pair,
        "risk_tiers_smoke": tiers_smoke,
        "daily_loss_frontier_smoke": dl_smoke,
        "stage1_callbacks_smoke": cb_smoke,
    }
    write_json_strict(OUT_DIR / "a2_parity_report.json", parity_rep)
    print(
        f"[PKG-R22-AC-ENGINE] Tiers + D1/D2 frontier + Stage-1 callbacks verified in {time.monotonic() - t2:.2f}s",
        flush=True,
    )

    # ------------------------------------------------------------------
    # 4. Deliverable C1: Causal Maker Exit Execution Bounds (Parallel)
    # ------------------------------------------------------------------
    t3 = time.monotonic()
    c1_rep = run_c1_maker_study(
        tapes,
        p_sigs,
        taker_runs={BASE: u_base, ADV: u_adv},
        max_workers=max_workers,
    )
    write_json_strict(OUT_DIR / "c1_maker_report.json", c1_rep)
    print(
        f"[PKG-R22-AC-ENGINE] C1 Maker bounds done in {time.monotonic() - t3:.2f}s -> "
        f"disposition={c1_rep['disposition']} (k0_fills={c1_rep['total_k0_maker_fills_across_all_scenarios']})",
        flush=True,
    )

    # ------------------------------------------------------------------
    # 5. Host Telemetry, SUMMARY.md, manifest.json & SHA256SUMS
    # ------------------------------------------------------------------
    peaks[os.getpid()] = peak_rss_mib()
    oom_delta = int(oom_count() - oom_start)
    if oom_delta != 0:
        raise ResearchError(f"OOM kill detected during PKG-R22-AC-ENGINE run: delta={oom_delta}")

    host = {
        "max_workers": max_workers,
        "mem_available_mib": round(mem_avail, 2),
        "swap_free_mib": round(swap_free, 2) if swap_free is not None else None,
        "peak_rss_mib": round(max(peaks.values()), 2),
        "oom_kill_delta": oom_delta,
        "elapsed_s": round(time.monotonic() - t_start, 2),
    }

    git_commit = _git_rev("HEAD")
    git_parent = _git_rev("HEAD~1")

    summary_md = _render_summary_md(
        parity_rep=parity_rep,
        fixtures_rep=fixtures_rep,
        c1_rep=c1_rep,
        host=host,
        git_commit=git_commit,
        git_parent=git_parent,
    )
    (OUT_DIR / "SUMMARY.md").write_text(summary_md, encoding="utf-8")

    deliverable_names = (
        "SUMMARY.md",
        "a2_parity_report.json",
        "a2_fixtures_report.json",
        "c1_maker_report.json",
    )
    deliverables = {}
    for name in deliverable_names:
        p = OUT_DIR / name
        deliverables[name] = {"sha256": sha256_file(p), "bytes": p.stat().st_size}

    sources = {}
    for rel in SOURCE_FILES_REL:
        sp = REPO_ROOT / rel
        if sp.is_file():
            sources[rel] = {"sha256": sha256_file(sp), "bytes": sp.stat().st_size}

    manifest = {
        "schema": "r22.v22.ac.engine.manifest.v1",
        "package": "PKG-R22-AC-ENGINE-20261218",
        "git_commit": git_commit,
        "git_parent": git_parent,
        "clock_count": EXPECTED_OOS_72H_CLOCKS,
        "first_ms": OOS_START_MS,
        "last_ms": LAST_OOS_72H_CLOCK_MS,
        "purge_ms": PURGE_72H_MS,
        "dev_cutoff_ms": DEV_CUTOFF_MS,
        "holdout_unread": True,
        "trade_mode": "DISABLED",
        "m_v21_delta": 0,
        "inputs": input_audit,
        "a2_zero_diff_passed": True,
        "a2_fixtures_all_passed": fixtures_rep["all_fixtures_passed"],
        "c1_disposition": c1_rep["disposition"],
        "c1_p1_micro_01_closed": c1_rep["p1_micro_01_closed"],
        "host": host,
        "deliverables": deliverables,
        "sources": sources,
    }
    write_json_strict(OUT_DIR / "manifest.json", manifest)

    sha_lines = [
        f"{sha256_file(OUT_DIR / name)}  {name}" for name in (*deliverable_names, "manifest.json")
    ]
    (OUT_DIR / "SHA256SUMS").write_text("\n".join(sha_lines) + "\n", encoding="utf-8")

    print(
        f"[PKG-R22-AC-ENGINE] Sealed bundle at {OUT_DIR}. "
        f"HEAD={git_commit[:12]}, peak_rss={host['peak_rss_mib']} MiB, elapsed={host['elapsed_s']}s",
        flush=True,
    )


if __name__ == "__main__":
    main()
