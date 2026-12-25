"""Shared synthetic panel and S2 exogenous fixtures for offline Studio tests."""

from __future__ import annotations

import datetime as dt

import numpy as np
import pandas as pd
from quant_research.studio.data import MAJORS_3
from quant_research.studio.data.exogenous import HOUR_MS, nyse_close_available_ms

T0 = 1_704_067_200_000  # 2024-01-01T00:00:00Z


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
        base_px = (
            40000.0 if sym == "BTCUSDT" else (2500.0 if sym == "ETHUSDT" else 100.0 + 3.0 * i)
        )
        close = base_px * np.exp(np.cumsum(rets))
        opn = np.roll(close, 1)
        opn[0] = base_px
        hi = np.maximum(opn, close) * (1.0 + 0.008 * vol_env)
        lo = np.minimum(opn, close) * (1.0 - 0.008 * vol_env)
        qvol = (
            20_000_000.0
            * (1.0 + 0.5 * (vol_env > 1.0))
            * (1.0 + rng.uniform(0.0, 0.4, size=n_hours))
        )
        buy_frac = np.clip(
            0.5 + 0.25 * np.sign(close - opn) + rng.normal(0.0, 0.05, size=n_hours),
            0.1,
            0.9,
        )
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


def _synthetic_s2_data(
    start_date: dt.date = dt.date(2023, 11, 1), n_days: int = 160
) -> dict[str, pd.DataFrame]:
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


def _synthetic_r2_s2_data(
    start_date: dt.date = dt.date(2023, 11, 1), n_days: int = 160
) -> dict[str, pd.DataFrame]:
    """Extend synthetic S2 data with strictly causal daily vix and us10y series."""
    data = _synthetic_s2_data(start_date=start_date, n_days=n_days)
    vix_rows = []
    tnx_rows = []
    for d_off in range(n_days):
        d = start_date + dt.timedelta(days=d_off)
        try:
            av = nyse_close_available_ms(d, buffer_minutes=30)
        except ValueError:
            continue
        ev = av - 30 * 60_000
        phase = np.sin(d_off / 7.0)
        vix_rows.append({"event_ms": ev, "available_ms": av, "value": 18.0 + 4.0 * phase})
        tnx_rows.append({"event_ms": ev, "available_ms": av, "value": 4.2 + 0.35 * phase})
    data["vix"] = pd.DataFrame(vix_rows)
    data["us10y"] = pd.DataFrame(tnx_rows)
    return data
