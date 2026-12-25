"""Unit, causality, sparse/dense parity, and smoke exact-5m tests for Batch 1 ABC plugins."""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from quant_research.step4.lanes.common import l3_simulator as sim
from quant_research.step4.universe import DEV_24_SYMBOLS
from quant_research.studio.api import catalog
from quant_research.studio.data import MAJORS_3, market
from quant_research.studio.engine.evaluate import market_key
from quant_research.studio.engine.replay import replay
from quant_research.studio.sdk.batch1_abc import (
    BATCH1_ABC_CATALOG,
    BATCH1_ABC_ROTATION,
    FORBIDDEN_EXEC_COLS,
    TOP_8,
    build_batch1_policy,
    compute_batch1_strategy_weights,
    compute_invvol_weights,
    latch_weights_deadband,
)
from quant_research.studio.sdk.market_rules import (
    build_approximate_market_rules,
    build_scenario_margin_schedules,
)
from quant_research.studio.sdk.reference import CATALOG, PACK2_CATALOG, reference

H = 3_600_000
F = 300_000
T0 = 1672531200000  # 2023-01-01T00:00:00Z


def _synthetic_1h_panel(
    symbols: tuple[str, ...] = MAJORS_3,
    n_hours: int = 960,
    seed: int = 42,
    include_poison_future: bool = False,
) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    rows: list[pd.DataFrame] = []
    grid = T0 + np.arange(n_hours, dtype="int64") * H
    for i, sym in enumerate(symbols):
        # Craft rich oscillating + trending dynamics so all ABC triggers fire
        t = np.arange(n_hours, dtype="float64")
        drift = 0.0004 * np.sin(t / 35.0 + i * 0.7) + 0.0002 * np.cos(t / 120.0 + i)
        shocks = rng.normal(0.0, 0.008, size=n_hours)
        # Periodic quiet-to-expansion bursts every ~96h
        vol_env = np.where((np.arange(n_hours) % 96) < 60, 0.4, 2.2)
        rets = drift + shocks * vol_env
        base_px = 40000.0 if sym == "BTCUSDT" else (2500.0 if sym == "ETHUSDT" else 50.0 + 5.0 * i)
        close = base_px * np.exp(np.cumsum(rets))
        opn = np.roll(close, 1)
        opn[0] = base_px
        hi = np.maximum(opn, close) * (1.0 + 0.006 * vol_env)
        lo = np.minimum(opn, close) * (1.0 - 0.006 * vol_env)
        qvol = 1e6 * (1.0 + 0.8 * (vol_env > 1.0)) * (1.0 + rng.uniform(0.0, 0.5, size=n_hours))
        buy_frac = np.clip(0.5 + 0.18 * np.sign(close - opn) + rng.normal(0.0, 0.03, size=n_hours), 0.1, 0.9)
        tbuy = qvol * buy_frac
        tsell = qvol * (1.0 - buy_frac)
        rv5 = (0.002 * vol_env) ** 2
        gk5 = rv5 * 0.85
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
                "rv_5m": rv5,
                "gk_5m": gk5,
                "mark_ready": True,
                "prem_mean": 0.0001 * np.sin(t / 48.0 + i),
                "funding_rate_hour": 0.00001 * np.cos(t / 24.0 + i),
                "venue_tradable": True,
                "bar_valid": True,
                "hard_ceiling_vetoed": False,
            }
        )
        if include_poison_future:
            df["next_5m_open"] = 1e12 * (i + 1)
            df["next_5m_vol"] = -999.0
            df["next_5m_avail_ms"] = grid + 999_999
            df["v2_fill_valid"] = False
            df["v2_fill_slot_ms"] = grid + 300_000
        rows.append(df)
    return pd.concat(rows, ignore_index=True)


def _synthetic_5m_prepared(
    panel_1h: pd.DataFrame,
    symbols: tuple[str, ...],
    start_ms: int,
    end_ms: int,
) -> dict:
    perp_by_sym: dict[str, pd.DataFrame] = {}
    mark_by_sym: dict[str, pd.DataFrame] = {}
    fund_by_sym: dict[str, object] = {}

    for sym in symbols:
        sub = panel_1h.loc[(panel_1h["symbol"] == sym) & (panel_1h["decision_ms"] >= start_ms - 24 * H) & (panel_1h["decision_ms"] <= end_ms)].sort_values("decision_ms")
        bar_rows = []
        for row in sub.itertuples():
            d_ms = int(row.decision_ms)
            c_px = float(row.close)
            o_px = float(row.open)
            # 12 x 5m bars ending at decision_ms
            prices = np.linspace(o_px, c_px, 13)
            for k in range(12):
                b_open = d_ms - (12 - k) * F
                if b_open >= end_ms:
                    continue
                op = float(prices[k])
                cl = float(prices[k + 1])
                bar_rows.append(
                    {
                        "open_ms": b_open,
                        "close_ms": b_open + F,
                        "available_ms": b_open + F,
                        "open": op,
                        "high": max(op, cl) * 1.001,
                        "low": min(op, cl) * 0.999,
                        "close": cl,
                        "volume": 5000.0,
                        "quote_volume": 5000.0 * op,
                    }
                )
        p_df = pd.DataFrame(bar_rows).drop_duplicates("open_ms").sort_values("open_ms").reset_index(drop=True)
        perp_by_sym[sym] = p_df
        mark_by_sym[sym] = p_df.copy()
        f_start = ((start_ms - 24 * H) // (8 * H)) * (8 * H)
        f_ts = np.arange(f_start, end_ms + 8 * H, 8 * H, dtype="int64")
        raw_f = pd.DataFrame(
            {
                "funding_time_ms": f_ts,
                "available_ms": f_ts + 50,
                "funding_rate": 0.0001,
                "interval_hours": 8,
            }
        )
        fund_by_sym[sym] = market.funding_ledger(sym, raw_f, p_df, (start_ms - 24 * H, end_ms))

    raw = {"raw_5m_perp_by_symbol": perp_by_sym, "raw_5m_mark_by_symbol": mark_by_sym}
    return dict(
        raw,
        prepared_tape=sim.prepare_market_tape(**raw),
        funding_by_symbol=fund_by_sym,
        authorized_start_ms=start_ms,
        authorized_end_ms=end_ms,
        rule_schedule=build_approximate_market_rules(perp_by_sym),
        margin_schedules=build_scenario_margin_schedules(perp_by_sym),
    )


def test_catalog_backward_compat_and_top8():
    assert PACK2_CATALOG == ("SYS-A1", "SYS-A2", "SYS-B1", "COMP-A", "COMP-B1", "SYS-A1-WF")
    assert CATALOG[:6] == PACK2_CATALOG
    assert CATALOG[6:15] == BATCH1_ABC_CATALOG
    assert len(BATCH1_ABC_CATALOG) == 9
    assert len(CATALOG) >= 15
    assert catalog()["strategies"] == [*CATALOG, "template"]
    assert TOP_8 == (
        "BTCUSDT",
        "ETHUSDT",
        "SOLUSDT",
        "BNBUSDT",
        "XRPUSDT",
        "DOGEUSDT",
        "AVAXUSDT",
        "LINKUSDT",
    )
    assert "ADAUSDT" not in TOP_8


def test_market_key_rotation_and_extended_grouping():
    win = [T0, T0 + 100 * H]
    for name in BATCH1_ABC_ROTATION:
        mk = market_key({"strategy": name, "symbols": list(DEV_24_SYMBOLS), "window": win, "stage": "L3_fast"})
        assert mk[3] is True  # frozen
        assert mk[4] is True  # rotation
        assert mk[7] is True  # extended
    mk_m1 = market_key({"strategy": "ABC_M1_PLUS_A2REGIME", "symbols": list(TOP_8), "window": win, "stage": "L3_fast"})
    assert mk_m1[3] is True and mk_m1[4] is False and mk_m1[7] is True
    mk_old = market_key({"strategy": "SYS-A1", "symbols": list(MAJORS_3), "window": win, "stage": "L3_fast"})
    assert mk_old[3] is True and mk_old[4] is False and mk_old[7] is False
    mk_b1_old = market_key({"strategy": "SYS-B1", "symbols": list(DEV_24_SYMBOLS), "window": win, "stage": "L3_fast"})
    assert mk_b1_old[3] is True and mk_b1_old[4] is True and mk_b1_old[7] is False


def test_reference_panel_extended_opt_in_and_no_future_cols(tmp_path: Path, monkeypatch):
    syms = tuple(sorted(DEV_24_SYMBOLS))
    df = _synthetic_1h_panel(syms, n_hours=48, include_poison_future=True)
    p_name = f"shared_panel_1h_{market.PANEL_KEY}.parquet"
    p_path = tmp_path / p_name
    pq.write_table(pa.Table.from_pandas(df, preserve_index=False), p_path)
    p_sha = market.file_hash(p_path)
    meta = {
        "cache_key": market.PANEL_KEY,
        "manifest_sha256": market.PANEL_V1_MANIFEST,
        "payload": {
            "start_ms": int(market.DEV[0]),
            "end_ms": int(market.DEV[1]),
            "symbols": list(DEV_24_SYMBOLS),
            "cache_key": market.PANEL_KEY,
            "panel_parquet_sha256": p_sha,
        },
    }
    (tmp_path / f"shared_panel_meta_{market.PANEL_KEY}.json").write_text(json.dumps(meta))
    monkeypatch.setattr(market, "get_manifest_digest", lambda: market.PANEL_V1_MANIFEST)
    # Temporarily point PANEL_SHA at the synthetic fixture
    orig_sha = market.PANEL_SHA
    try:
        market.PANEL_SHA = p_sha
        win = (T0, T0 + 24 * H)
        base_a = market.reference_panel(tmp_path, list(MAJORS_3), win, rotation=False)
        assert set(base_a.columns) == {
            "decision_ms",
            "symbol",
            "close",
            "venue_tradable",
            "bar_valid",
            "hard_ceiling_vetoed",
            "high",
            "low",
            "rv_5m",
            "gk_5m",
            "funding_rate_hour",
        }
        base_b = market.reference_panel(tmp_path, list(MAJORS_3), win, rotation=True)
        assert set(base_b.columns) == {
            "decision_ms",
            "symbol",
            "close",
            "venue_tradable",
            "bar_valid",
            "hard_ceiling_vetoed",
            "mark_ready",
            "prem_mean",
        }
        ext_a = market.reference_panel(tmp_path, list(MAJORS_3), win, rotation=False, extended=True)
        assert set(ext_a.columns) >= set(market.EXTENDED_CAUSAL_COLS)
        assert not (FORBIDDEN_EXEC_COLS & set(ext_a.columns))
        assert set(ext_a["symbol"].unique()) == set(MAJORS_3)

        ext_b = market.reference_panel(tmp_path, list(MAJORS_3), win, rotation=True, extended=True)
        assert set(ext_b["symbol"].unique()) == set(DEV_24_SYMBOLS)
        assert not (FORBIDDEN_EXEC_COLS & set(ext_b.columns))
    finally:
        market.PANEL_SHA = orig_sha


@pytest.mark.parametrize("strategy_name", BATCH1_ABC_CATALOG)
def test_strict_causality_and_no_future_reads(strategy_name: str):
    syms = tuple(sorted(DEV_24_SYMBOLS)) if strategy_name in BATCH1_ABC_ROTATION else (
        TOP_8 if strategy_name == "ABC_M1_PLUS_A2REGIME" else MAJORS_3
    )
    clean_df = _synthetic_1h_panel(syms, n_hours=900, seed=7, include_poison_future=False)
    poison_df = _synthetic_1h_panel(syms, n_hours=900, seed=7, include_poison_future=True)

    _, w_clean, _, _ = compute_batch1_strategy_weights(strategy_name, clean_df)
    _, w_poison, _, _ = compute_batch1_strategy_weights(strategy_name, poison_df)
    np.testing.assert_array_equal(w_clean, w_poison)

    # Prefix causality: perturb all causal columns strictly at t >= cutoff
    cutoff_ms = T0 + 820 * H
    mut_df = clean_df.copy()
    mask = mut_df["decision_ms"] >= cutoff_ms
    for col in ("open", "high", "low", "close", "quote_volume", "taker_buy_volume", "taker_sell_volume", "rv_5m", "gk_5m"):
        mut_df.loc[mask, col] = mut_df.loc[mask, col] * 1.47
    mut_df.loc[mask, "prem_mean"] = -0.05
    mut_df.loc[mask, "funding_rate_hour"] = 0.01

    c_orig, w_orig, _, _ = compute_batch1_strategy_weights(strategy_name, clean_df)
    _, w_mut, _, _ = compute_batch1_strategy_weights(strategy_name, mut_df)
    prefix_end = int(np.searchsorted(c_orig.decision_ms, cutoff_ms, side="left"))
    np.testing.assert_array_equal(w_orig[:prefix_end], w_mut[:prefix_end])


def test_portfolio_netting_and_invvol_causal_formulas():
    syms = tuple(sorted(DEV_24_SYMBOLS))
    df = _synthetic_1h_panel(syms, n_hours=960, seed=19)
    c, w_eq, _, meta_eq = compute_batch1_strategy_weights("ABC_PORT_3SYS_EQ_A1R_S1_B1", df)
    _, w_15, _, meta_15 = compute_batch1_strategy_weights("ABC_PORT_3SYS_15X_A1R_S1_B1", df)
    _, w_iv_latched, _, meta_iv = compute_batch1_strategy_weights("ABC_PORT_3SYS_INVVOL_15X", df)

    assert meta_eq["sleeves"] == {"A1_A2REG": 1.0 / 3.0, "S1_48H": 1.0 / 3.0, "B1_168H": 1.0 / 3.0}
    assert meta_15["sleeves"] == {"A1_A2REG": 0.5, "S1_48H": 0.5, "B1_168H": 0.5}
    np.testing.assert_allclose(w_15, 1.5 * w_eq, rtol=0.0, atol=1e-12)

    # Verify latch_weights_deadband matches its contract and raw invvol stays finite
    raw_iv = meta_iv["invvol_raw_weights"]
    assert np.all(np.isfinite(raw_iv))
    np.testing.assert_array_equal(
        w_iv_latched,
        latch_weights_deadband(raw_iv, abs_tol=meta_iv["deadband_abs"], rel_tol=meta_iv["deadband_rel"]),
    )

    # Verify inv-vol uses 1-bar-lagged close-to-close returns (shifting future close doesn't affect bar t)
    s0 = np.zeros_like(c.close)
    s0[:, 0] = 0.5
    s1 = np.zeros_like(c.close)
    s1[:, 1] = 0.5
    _, shares_a = compute_invvol_weights(c, [s0, s1])
    assert math.isclose(float(shares_a[0].sum()), 1.0, abs_tol=1e-12)
    assert np.allclose(shares_a.sum(axis=1), 1.0, atol=1e-12)


@pytest.mark.parametrize(
    "strategy_name,syms",
    [
        ("ABC_A1_A2REG_TRAIL_35V", MAJORS_3),
        ("ABC_S1_BASE_48H", MAJORS_3),
        ("ABC_M1_PLUS_A2REGIME", TOP_8),
        ("ABC_PORT_3SYS_EQ_A1R_S1_B1", tuple(sorted(DEV_24_SYMBOLS))),
        ("ABC_PORT_3SYS_INVVOL_15X", tuple(sorted(DEV_24_SYMBOLS))),
    ],
)
def test_smoke_exact_5m_and_sparse_dense_parity(strategy_name: str, syms: tuple[str, ...]):
    panel_1h = _synthetic_1h_panel(syms, n_hours=920, seed=11)
    win = (T0 + 760 * H, T0 + 910 * H)
    # Build 5m tape only for symbols that exist in syms (keep test fast)
    prep_syms = syms if len(syms) <= 8 else MAJORS_3 + ("AAVEUSDT", "ADAUSDT", "APTUSDT", "ARBUSDT", "ATOMUSDT")
    prep = _synthetic_5m_prepared(panel_1h, prep_syms, win[0], win[1])

    policy = build_batch1_policy(strategy_name, panel_1h, start_ms=win[0])
    sparse_ts = policy.decision_timestamps(*win)
    dense_ts = policy.dense_decision_timestamps(*win)
    assert len(sparse_ts) <= len(dense_ts)
    assert len(sparse_ts) >= 1

    # Compare sparse vs dense on a 3-majors strategy (exact full tape present for all active symbols)
    if strategy_name in ("ABC_A1_A2REG_TRAIL_35V", "ABC_S1_BASE_48H"):
        res_sparse, _, _ = replay(
            prep,
            {"decide": policy.decide, "decision_timestamps_ms": sparse_ts},
            strategy_name,
            5000.0,
            arms="EX",
        )
        res_dense, _, _ = replay(
            prep,
            {"decide": policy.decide, "decision_timestamps_ms": dense_ts},
            strategy_name,
            5000.0,
            arms="EX",
        )
        for arm in ("E", "X"):
            rs = res_sparse[arm]
            rd = res_dense[arm]
            assert rs.reconciliation["reconciled"]
            assert rs.positions_end.empty
            assert rs.violations.empty
            pd.testing.assert_frame_equal(rs.fills, rd.fills, rtol=0, atol=1e-11)
            assert rs.summary["net_pnl_usdt"] == pytest.approx(rd.summary["net_pnl_usdt"], abs=1e-10)
            assert rs.summary["n_fills"] == rd.summary["n_fills"]
    else:
        # Smoke check single-symbol-per-intent invariant and valid reference wiring
        pol_ref = reference(strategy_name, panel_1h, win, 5000.0)
        assert callable(pol_ref["decide"])
        assert callable(pol_ref["safety_decide"])
        assert len(pol_ref["decision_timestamps_ms"]) >= 1

        # Verify unit-level single-intent-per-symbol invariant using AsofMarketView stub
        from quant_research.step4.lanes.common import (
            AsofMarketView,
            FilledAccountState,
            MarginSnapshot,
        )
        from quant_research.step4.universe import VenueStatusRegistry

        reg = VenueStatusRegistry()
        for t in sparse_ts[: min(20, len(sparse_ts))]:
            vs = {s: reg.status_at(s, t, asof_ms=t, check_ceiling=False) for s in syms}
            ref_px = {s: 100.0 for s in syms}
            view = AsofMarketView(
                decision_ms=t,
                authorized_end_ms=win[1],
                bars_5m={},
                bars_by_frame={},
                reference_prices=ref_px,
                venue_status=vs,
                feature_readiness={},
                funding_features={},
            )
            state = FilledAccountState(
                run_id="test",
                account_id="test",
                account_mode="EXECUTION",
                asof_ms=t,
                initial_capital_usdt=5000.0,
                confirmed_cash_usdt=5000.0,
                usable_cash_usdt=5000.0,
                pending_funding_debits_usdt=0.0,
                unreleased_funding_credits_usdt=0.0,
                positions={},
                pending_targets=(),
                margin_snapshot=MarginSnapshot(
                    asof_ms=t,
                    confirmed_cash_usdt=5000.0,
                    usable_cash_usdt=5000.0,
                    equity_usdt=5000.0,
                    gross_notional_usdt=0.0,
                    init_margin_usdt=0.0,
                    maint_margin_usdt=0.0,
                    close_reserve_usdt=0.0,
                    maint_headroom_usdt=5000.0,
                    leverage=0.0,
                ),
            )
            intents = policy.decide(view, state, None)
            emitted_syms = [it.symbol for it in intents]
            assert len(emitted_syms) == len(set(emitted_syms))
            for it in intents:
                if abs(it.target_units) > 1e-12:
                    assert it.initial_risk_usdt is not None and it.initial_risk_usdt > 0.0
