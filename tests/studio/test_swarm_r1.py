"""Strict causality, S2 PIT hygiene, decoupled-exit, and module-invariant tests for SWARM-R1."""

from __future__ import annotations

import datetime as dt

import numpy as np
import pandas as pd
import pytest
from quant_research.step4.universe import DEV_24_SYMBOLS
from quant_research.studio.data import MAJORS_3
from quant_research.studio.data.exogenous import HOUR_MS, nyse_close_available_ms
from quant_research.studio.engine.evaluate import market_key
from quant_research.studio.sdk.swarm_r1 import (
    SWARM_R1_CATALOG,
    SWARM_R1_TYPE_A,
    apply_a1_03_overlay,
    build_swarm_causal_panel,
    build_swarm_r1_policy,
    compute_distinct_daily_return,
    compute_distinct_daily_sma,
    compute_n1_02_weights,
    compute_n1_03_weights,
    compute_n1_05_prem_pass,
    compute_n2_01_weights,
    compute_n3_04_weights,
    compute_s2_qqq_riskoff,
    compute_swarm_r1_weights,
    resolve_n1_05_params,
)

T0 = 1704067200000  # 2024-01-01T00:00:00Z


def _synthetic_swarm_panel(
    symbols: tuple[str, ...] = MAJORS_3,
    n_hours: int = 1900,
    seed: int = 101,
    include_poison_future: bool = False,
) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    grid = T0 + np.arange(n_hours, dtype="int64") * HOUR_MS
    rows: list[pd.DataFrame] = []
    for i, sym in enumerate(symbols):
        t = np.arange(n_hours, dtype="float64")
        drift = 0.0005 * np.sin(t / 40.0 + i * 0.5) + 0.0002 * np.cos(t / 150.0 + i)
        shocks = rng.normal(0.0, 0.010, size=n_hours)
        vol_env = np.where((np.arange(n_hours) % 96) < 50, 0.5, 2.0)
        rets = drift + shocks * vol_env
        base_px = 40000.0 if sym == "BTCUSDT" else (2500.0 if sym == "ETHUSDT" else 100.0 + 3.0 * i)
        close = base_px * np.exp(np.cumsum(rets))
        opn = np.roll(close, 1)
        opn[0] = base_px
        hi = np.maximum(opn, close) * (1.0 + 0.008 * vol_env)
        lo = np.minimum(opn, close) * (1.0 - 0.008 * vol_env)
        qvol = 20_000_000.0 * (1.0 + 0.5 * (vol_env > 1.0)) * (1.0 + rng.uniform(0.0, 0.4, size=n_hours))
        buy_frac = np.clip(0.5 + 0.25 * np.sign(close - opn) + rng.normal(0.0, 0.05, size=n_hours), 0.1, 0.9)
        tbuy = qvol * buy_frac
        tsell = qvol * (1.0 - buy_frac)
        stbuy = qvol * np.clip(buy_frac + rng.normal(0.0, 0.03, size=n_hours), 0.1, 0.9)
        stsell = qvol - stbuy
        rv5 = (0.003 * vol_env) ** 2
        gk5 = rv5 * np.where(vol_env > 1.0, 1.35, 0.85)
        up_rv = rv5 * np.where(close >= opn, 0.75, 0.25)
        dn_rv = rv5 - up_rv
        df = pd.DataFrame(
            {
                "decision_ms": grid,
                "symbol": sym,
                "open": opn,
                "high": hi,
                "low": lo,
                "close": close,
                "quote_volume": qvol,
                "taker_buy_volume": tbuy,
                "taker_sell_volume": tsell,
                "spot_taker_buy_volume": stbuy,
                "spot_taker_sell_volume": stsell,
                "spot_ready": True,
                "rv_5m": rv5,
                "up_rv_5m": up_rv,
                "dn_rv_5m": dn_rv,
                "gk_5m": gk5,
                "mark_ready": True,
                "prem_mean": 0.0002 * np.sin(t / 48.0 + i) - 0.0003,
                "funding_rate_hour": 0.00001 * np.cos(t / 24.0 + i),
                "venue_tradable": True,
                "bar_valid": True,
                "hard_ceiling_vetoed": False,
            }
        )
        if include_poison_future:
            df["next_5m_open"] = 9e11 * (i + 1)
            df["next_5m_vol"] = -123.0
            df["next_5m_avail_ms"] = grid + 999_999
            df["v2_fill_valid"] = False
            df["v2_fill_slot_ms"] = grid + 300_000
        rows.append(df)
    return pd.concat(rows, ignore_index=True)


def _synthetic_s2_data(start_date: dt.date = dt.date(2023, 11, 1), n_days: int = 160) -> dict[str, pd.DataFrame]:
    """Synthetic NYSE-session S2 series (qqq, coin, mstr, stablecoin_supply, btc_etf_net_flow_musd)."""
    nyse_rows = []
    sc_rows = []
    etf_rows = []
    for d_off in range(n_days):
        d = start_date + dt.timedelta(days=d_off)
        day_ms = int(dt.datetime(d.year, d.month, d.day, tzinfo=dt.UTC).timestamp() * 1000)
        sc_rows.append(
            {
                "event_ms": day_ms,
                "available_ms": day_ms + 25 * HOUR_MS,
                "value": 150e9 * (1.0 + 0.04 * np.sin(d_off / 18.0)),
            }
        )
        try:
            av = nyse_close_available_ms(d, buffer_minutes=30)
        except ValueError:
            continue
        nyse_rows.append(
            {
                "event_ms": av - 30 * 60_000,
                "available_ms": av,
                "qqq": 400.0 + 25.0 * np.sin(d_off / 15.0),
                "coin": 150.0 + 30.0 * np.cos(d_off / 12.0),
                "mstr": 600.0 + 90.0 * np.cos(d_off / 12.0),
            }
        )
        if d >= dt.date(2024, 1, 12):
            etf_rows.append(
                {
                    "event_ms": av - 30 * 60_000,
                    "available_ms": day_ms + 30 * HOUR_MS,
                    "value": 100.0 * np.sin(d_off / 7.0),
                }
            )
    ndf = pd.DataFrame(nyse_rows)
    return {
        "qqq": ndf[["event_ms", "available_ms"]].assign(value=ndf["qqq"]),
        "coin": ndf[["event_ms", "available_ms"]].assign(value=ndf["coin"]),
        "mstr": ndf[["event_ms", "available_ms"]].assign(value=ndf["mstr"]),
        "stablecoin_supply": pd.DataFrame(sc_rows),
        "btc_etf_net_flow_musd": pd.DataFrame(etf_rows),
    }


@pytest.mark.parametrize(
    "strategy_name",
    [
        *SWARM_R1_TYPE_A,
        "S25-01",
        "S25-02",
        "S25-04",
        "S25-05",
        "S25-12",
    ],
)
def test_prefix_truncation_causality_and_poison_rejection(strategy_name: str):
    """All 8 approved proposals/modules must satisfy 0-diff prefix causality and ignore future cols."""
    needs_24 = strategy_name in ("SWARM-R1-A1-02", "S25-05", "S25-12")
    syms = tuple(sorted(DEV_24_SYMBOLS)) if needs_24 else MAJORS_3
    n_h = 1850 if needs_24 else 900
    clean_df = _synthetic_swarm_panel(syms, n_hours=n_h, seed=21, include_poison_future=False)
    poison_df = _synthetic_swarm_panel(syms, n_hours=n_h, seed=21, include_poison_future=True)
    s2 = _synthetic_s2_data()
    params = {"exogenous_data": s2}

    c_clean, w_clean, _, _ = compute_swarm_r1_weights(strategy_name, clean_df, params)
    _, w_poison, _, _ = compute_swarm_r1_weights(strategy_name, poison_df, params)
    np.testing.assert_array_equal(w_clean, w_poison)

    # Prefix truncation + future mutation test
    cut_idx = n_h - 120
    cutoff_ms = int(c_clean.decision_ms[cut_idx])
    mut_df = clean_df.copy()
    mask = mut_df["decision_ms"] >= cutoff_ms
    for col in (
        "open",
        "high",
        "low",
        "close",
        "quote_volume",
        "taker_buy_volume",
        "taker_sell_volume",
        "spot_taker_buy_volume",
        "spot_taker_sell_volume",
        "rv_5m",
        "up_rv_5m",
        "dn_rv_5m",
        "gk_5m",
    ):
        mut_df.loc[mask, col] = mut_df.loc[mask, col] * 1.63
    mut_df.loc[mask, "prem_mean"] = -0.09

    # Also mutate S2 values strictly with available_ms >= cutoff_ms
    s2_mut = {}
    for k, sdf in s2.items():
        m = sdf.copy()
        m.loc[m["available_ms"] >= cutoff_ms, "value"] = m.loc[m["available_ms"] >= cutoff_ms, "value"] * 2.1
        s2_mut[k] = m

    _, w_mut, _, _ = compute_swarm_r1_weights(strategy_name, mut_df, {"exogenous_data": s2_mut})
    max_abs_diff = float(np.max(np.abs(w_clean[:cut_idx] - w_mut[:cut_idx])))
    assert max_abs_diff == 0.0

    # Strict truncation test (dropping future bars completely)
    trunc_df = clean_df.loc[clean_df["decision_ms"] < cutoff_ms].copy()
    _, w_trunc, _, _ = compute_swarm_r1_weights(strategy_name, trunc_df, params)
    np.testing.assert_array_equal(w_clean[:cut_idx], w_trunc)


def test_s2_available_ms_boundary_and_weekend_distinct_close_invariance():
    """Verify available_ms <= decision_ms boundary and zero weekend Friday overweighting."""
    # Construct 4 distinct NYSE trading days (Thu, Fri, Mon, Tue)
    dates = [dt.date(2024, 1, 4), dt.date(2024, 1, 5), dt.date(2024, 1, 8), dt.date(2024, 1, 9)]
    vals = np.array([100.0, 200.0, 100.0, 100.0])
    avails = np.array([nyse_close_available_ms(d, 30) for d in dates], dtype=np.int64)
    qqq_df = pd.DataFrame({"event_ms": avails - 30 * 60_000, "available_ms": avails, "value": vals})

    # Distinct 3-day SMA at index 2 (Mon) must be mean([100, 200, 100]) = 133.333, NOT Friday-overweighted!
    sma3 = compute_distinct_daily_sma(vals, 3)
    assert np.isnan(sma3[0]) and np.isnan(sma3[1])
    assert sma3[2] == pytest.approx((100.0 + 200.0 + 100.0) / 3.0)

    # Boundary check: 1ms BEFORE Mon available_ms, Mon close (100 < 133.33) MUST NOT be visible!
    dec = np.array([avails[2] - 1, avails[2], avails[2] + HOUR_MS], dtype=np.int64)
    ro = compute_s2_qqq_riskoff(dec, qqq_sma_days=3, exogenous_data={"qqq": qqq_df})
    assert bool(ro[0]) is False  # before Mon available_ms, only 2 distinct closes exist -> NaN SMA -> False
    assert bool(ro[1]) is True   # exact boundary available_ms == decision_ms -> 100 < 133.33 -> True
    assert bool(ro[2]) is True

    # Distinct return dual-endpoint NaN check
    ret2 = compute_distinct_daily_return(np.array([100.0, np.nan, 110.0, 120.0]), 2)
    assert np.isnan(ret2[0]) and np.isnan(ret2[1])
    assert ret2[2] == pytest.approx(0.10)
    assert np.isnan(ret2[3])  # endpoint i-2 is NaN!


def test_decoupled_exit_safety_never_strands_open_position():
    """Missing spot_ready or low quote_volume while holding must NEVER block exits."""
    df = _synthetic_swarm_panel(MAJORS_3, n_hours=600, seed=55)
    # Force an ETH breakdown around bar 300 so N1-02 enters short, then drop spot_ready & quote_volume
    eth_mask = df["symbol"] == "ETHUSDT"
    eth_idx = df.index[eth_mask]
    # Make bars 280..310 decline sharply with negative spot/perp flow
    for k in range(280, 315):
        row_i = eth_idx[k]
        df.loc[row_i, "close"] = 2500.0 * (0.992 ** (k - 279))
        df.loc[row_i, "low"] = df.loc[row_i, "close"] * 0.998
        df.loc[row_i, "open"] = df.loc[row_i, "close"] * 1.003
        df.loc[row_i, "taker_buy_volume"] = 1_000_000.0
        df.loc[row_i, "taker_sell_volume"] = 25_000_000.0
        df.loc[row_i, "spot_taker_buy_volume"] = 1_000_000.0
        df.loc[row_i, "spot_taker_sell_volume"] = 25_000_000.0
        df.loc[row_i, "quote_volume"] = 30_000_000.0

    # After bar 315: kill spot_ready and drop quote_volume to $100 (below $3M entry floor),
    # while keeping perp bar_valid & venue_tradable True!
    for k in range(315, 600):
        row_i = eth_idx[k]
        df.loc[row_i, "spot_ready"] = False
        df.loc[row_i, "quote_volume"] = 100.0

    sp = build_swarm_causal_panel(df)
    w, _ = compute_n1_02_weights(sp, use_qqq=False, hold_hours=48, bd_lookback_h=24)
    eth_col = sp.sym_to_idx["ETHUSDT"]
    # Must have entered short during 280..314
    assert np.any(w[280:315, eth_col] < 0.0)
    # Must exit cleanly back to 0.0 within 48h despite spot_ready=False and low quote_volume!
    assert w[370, eth_col] == 0.0


def test_n1_05_full_fail_closed_and_prem_pass_fail_open():
    """N1-05-FULL must fail-closed on hold_hours < 96; prem_pass must fail-open on NaN."""
    with pytest.raises(ValueError, match="hold_hours >= 96"):
        resolve_n1_05_params(48, None, mode="FULL")
    with pytest.raises(ValueError, match="hold_hours >= 96"):
        resolve_n1_05_params(72, 2.5, mode="COMPRESS_ONLY")

    # Universal VETO works on 48h hosts
    use_v, p_bps, s_h, s_t = resolve_n1_05_params(48, None, mode="VETO")
    assert use_v is True and p_bps == -5.0 and s_h == 48 and s_t is None

    # FULL works on 168h host
    use_v2, _, s_h2, s_t2 = resolve_n1_05_params(168, 3.5, mode="FULL", short_exit_ratio=0.65)
    assert use_v2 is True and s_h2 == round(168 * 0.65) and s_t2 == pytest.approx(3.5 * 0.65)

    # Fail-open prem_pass on NaN prem_mean
    df = _synthetic_swarm_panel(MAJORS_3, n_hours=100, seed=7)
    df.loc[df["symbol"] == "BTCUSDT", "prem_mean"] = np.nan
    df.loc[df["symbol"] == "ETHUSDT", "prem_mean"] = -0.0010  # -10 bp <= -5 bp -> blocked
    df.loc[df["symbol"] == "SOLUSDT", "prem_mean"] = 0.0001   # +1 bp > -5 bp -> pass
    sp = build_swarm_causal_panel(df)
    pp = compute_n1_05_prem_pass(sp.base, prem_floor_bps=-5.0)
    assert np.all(pp[:, sp.sym_to_idx["BTCUSDT"]])          # NaN fails OPEN
    assert not np.any(pp[24:, sp.sym_to_idx["ETHUSDT"]])    # -10bp blocked
    assert np.all(pp[24:, sp.sym_to_idx["SOLUSDT"]])        # +1bp passes


def test_a1_03_invariants_no_gross_increase_no_flip_shorts_intact_host_only():
    """A1-03 never increases gross, never flips direction, leaves shorts intact, never trades non-host."""
    syms = tuple(sorted(DEV_24_SYMBOLS))
    df = _synthetic_swarm_panel(syms, n_hours=1750, seed=99)
    # Inject a sharp lower-decile altcoin crash at bar 1650 to guarantee A1-03 triggers
    crash_syms = [s for s in syms if s not in MAJORS_3][:4]
    t_crash = T0 + 1650 * HOUR_MS
    for s in crash_syms:
        m = (df["symbol"] == s) & (df["decision_ms"] >= t_crash) & (df["decision_ms"] < t_crash + 12 * HOUR_MS)
        df.loc[m, "close"] = df.loc[m, "close"] * 0.65
    # Also make median 24h return slightly negative at t_crash
    for s in syms:
        m = (df["symbol"] == s) & (df["decision_ms"] == t_crash)
        df.loc[m, "close"] = df.loc[m, "close"] * 0.96

    sp = build_swarm_causal_panel(df)
    c = sp.base
    t_len, n_sym = c.close.shape
    host_w = np.zeros((t_len, n_sym), dtype="float64")
    btc = c.sym_to_idx["BTCUSDT"]
    eth = c.sym_to_idx["ETHUSDT"]
    sol = c.sym_to_idx["SOLUSDT"]
    host_w[:, btc] = 0.50
    host_w[:, eth] = 0.30
    host_w[:, sol] = -0.20  # short must stay 100% intact!

    out_w, meta = apply_a1_03_overlay(c, host_w, K=1.5, H=24)
    assert meta["trigger_count"] > 0
    assert meta["active_hours"] > 0

    # Shorts 100% untouched
    np.testing.assert_array_equal(out_w[:, sol], host_w[:, sol])
    # Non-host symbols strictly 0.0
    non_host = [i for i in range(n_sym) if i not in (btc, eth, sol)]
    assert np.all(out_w[:, non_host] == 0.0)
    # Never increases gross exposure or flips direction
    assert np.all(np.abs(out_w) <= np.abs(host_w) + 1e-12)
    assert np.all(out_w * host_w >= -1e-12)
    # Net-long reduced during active window (P=0.8, N=0.6 -> scale = 1 - 0.6/1.6 = 0.625)
    assert np.any(out_w[:, btc] < 0.49)


def test_flatten_first_and_leverage_caps_and_market_key():
    """Verify N2-01/N3-04 0.40x cap + flatten-first, N1-03 0.60x cap, and market_key wiring."""
    df = _synthetic_swarm_panel(MAJORS_3, n_hours=600, seed=13)
    s2 = _synthetic_s2_data()
    sp = build_swarm_causal_panel(df)

    w_n2, _ = compute_n2_01_weights(sp, gk_rv_rel_min=0.5, sv_shock_min=0.05)
    assert float(np.max(np.abs(w_n2))) <= 0.40 + 1e-12
    # Flatten-first: never direct +w -> -w on consecutive bars
    assert not np.any((w_n2[:-1] * w_n2[1:]) < -1e-12)

    w_n34, _ = compute_n3_04_weights(sp, impulse_vol_z=0.1, exogenous_data=s2)
    assert float(np.max(np.abs(w_n34))) <= 0.40 + 1e-12
    assert not np.any((w_n34[:-1] * w_n34[1:]) < -1e-12)

    w_n13, _ = compute_n1_03_weights(sp)
    assert float(np.max(np.abs(w_n13))) <= 0.60 + 1e-12
    assert float(np.min(w_n13)) >= -1e-12  # strictly long-only

    # Verify market_key sets rotation=True for 24-sym context strategies and swarm=True for all
    win = [T0, T0 + 100 * HOUR_MS]
    mk_s25_05 = market_key({"strategy": "S25-05", "symbols": list(MAJORS_3), "window": win, "stage": "L3_fast"})
    assert mk_s25_05[3] is True and mk_s25_05[4] is True and mk_s25_05[8] is True
    mk_n2 = market_key({"strategy": "SWARM-R1-N2-01", "symbols": list(MAJORS_3), "window": win, "stage": "L3_fast"})
    assert mk_n2[3] is True and mk_n2[4] is False and mk_n2[8] is True

    # Smoke build_swarm_r1_policy & retry_clock_ms
    pol = build_swarm_r1_policy("SWARM-R1-N2-01", df, start_ms=T0 + 200 * HOUR_MS)
    assert pol.decide.retry_clock_ms == HOUR_MS
    assert len(SWARM_R1_CATALOG) >= 17
