"""Fabricated frames and a temporary Parquet partition. No catalog discovery."""

import numpy as np
import pandas as pd
import pytest
from quant_research._common import DAY, HOUR, ResearchError
from quant_research.records import LookaheadError
from quant_research.v2 import feed_support as feed

S, E, W = feed.START, feed.END, feed.STEP
APRIL = E - 30 * DAY
PART = (
    "normalized/venue=binance/market_type=perp/symbol=BTCUSDT/"
    "dataset=mark_klines/frame=5m/period=2026-04/part-000.parquet"
)


def read(path, **overrides):
    args = {
        "symbol": feed.BTC,
        "dataset": "mark_klines",
        "frame": "5m",
        "start_ms": APRIL,
        "end_ms": E,
    }
    return feed.read_partition(path, **(args | overrides))


@pytest.mark.parametrize(
    "name,overrides",
    [
        (PART, {"end_ms": E + 1}),
        (PART, {"start_ms": S - 1}),
        (PART, {"start_ms": E}),
        (PART, {"end_ms": E - W}),
        (PART.replace("2026-04", "2026-05"), {}),
        ("holdout/" + PART, {}),
        ("period=2026-05/" + PART, {}),
        (PART, {"frame": "1m"}),
        (PART, {"dataset": "klines"}),
        (PART, {"symbol": feed.ETH}),
        (PART, {"symbol": "SOLUSDT"}),
        (PART.replace("normalized", "raw"), {}),
    ],
)
def test_reject_before_path_resolution_or_io(name, overrides, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("an invalid request reached I/O")

    monkeypatch.setattr(feed, "_check_safe_path", forbidden)
    monkeypatch.setattr(feed.pq, "read_table", forbidden)
    with pytest.raises(ResearchError):
        read(name, **overrides)


def test_physical_projection_and_strict_final_close(tmp_path, monkeypatch):
    path = tmp_path / PART
    path.parent.mkdir(parents=True)
    close = np.array([E - 3 * W, E - 2 * W, E - W, E])
    frame = pd.DataFrame(
        {
            "open_ms": close - W,
            "close_ms": close,
            "available_ms": [E - 3 * W, E - 2 * W, E, E],
            "close": 1.0,
            "unused": 99.0,
        }
    )
    frame.to_parquet(path, index=False)
    real = feed.pq.read_table

    def checked(*args, **kwargs):
        assert set(kwargs["columns"]) == {"open_ms", "close_ms", "available_ms", "close"}
        assert {
            ("available_ms", "<", E),
            ("close_ms", "<", E),
            ("open_ms", "<", E - W),
            ("open_ms", ">=", APRIL),
        } <= set(kwargs["filters"])
        return real(*args, **kwargs)

    monkeypatch.setattr(feed.pq, "read_table", checked)
    rows = read(path)
    assert rows.close_ms.tolist() == [E - 3 * W, E - 2 * W]
    assert rows.attrs["source"] == (feed.BTC, "mark_klines", "5m")


def fabricated(study, days):
    symbol = feed.ETH if study == "A-ETH" else feed.BTC
    width = HOUR if symbol == feed.ETH else 4 * HOUR
    stop = S + days * DAY
    t = np.arange(S + W, stop, W)
    bars = pd.DataFrame(
        {
            "open_ms": t - W,
            "close_ms": t,
            "available_ms": t,
            "open": 10.0,
            "close": 10.0,
            "low": 9.0,
            "high": 11.0,
            "quote_volume": 10.0,
            "taker_buy_quote_volume": 4.0,
            "trade_count": 5,
        }
    )
    marks = bars[["open_ms", "close_ms", "available_ms", "close"]].copy()
    ft = np.arange(S, stop, 8 * HOUR)
    funding = pd.DataFrame(
        {"funding_time_ms": ft, "available_ms": ft, "funding_rate": 0.0, "interval_hours": 8}
    )
    sources = {"klines": bars, "mark_klines": marks, "funding": funding}
    if study != "B-BTC":
        times = np.arange(S + width, stop, width)
        features = pd.DataFrame(
            {
                "open_ms": times - width,
                "close_ms": times,
                "available_ms": times,
                "atr_pct_14": 0.01,
                "ema_slope_20_atr": 0.1,
                "vol_compression_ratio_6_60": 1.0,
            }
        )
        if symbol == feed.ETH:
            features = features.assign(
                trend_efficiency_20=0.3, rel_trade_count_20=1.0, taker_buy_imbalance=0.0
            )
        else:
            sources["index_klines"] = marks.copy()
            features = features.assign(
                mark_index_basis_bps=0.0,
                mark_is_available=True,
                mark_age_ms=0,
                index_is_available=True,
                index_age_ms=0,
                funding_is_available=True,
                funding_age_ms=(times - S) % (8 * HOUR),
                funding_event_interval_hours=8,
                funding_event_carry_bps_day=0.0,
            )
        sources["features"] = features
    for name, rows in sources.items():
        frame = {"funding": "settlement", "features": feed.FRAMES_A[symbol]}.get(name, "5m")
        rows.attrs["source"] = (symbol, name, frame)
    return sources


def masks(study, sources, days):
    return feed.study_support(study, sources, start_ms=S, end_ms=S + days * DAY)


def test_hourly_prior_inputs_context_and_asof():
    src = fabricated("A-ETH", 4)
    original = masks("A-ETH", src, 4)
    assert original.base.idxmax() == S + 26 * HOUR
    assert original.joint.idxmax() == S + 61 * HOUR
    rows = src["features"]
    t = S + 72 * HOUR
    rows.loc[rows.close_ms == t, "available_ms"] += 1
    rows.loc[rows.close_ms == t + 3 * HOUR, "taker_buy_imbalance"] = np.nan
    rows.loc[rows.close_ms == t + 4 * HOUR, "vol_compression_ratio_6_60"] = np.inf
    rows.loc[rows.close_ms == t + 5 * HOUR, "atr_pct_14"] = 0.0
    result = masks("A-ETH", src, 4)
    pd.testing.assert_frame_equal(original.loc[: t - 1], result.loc[: t - 1])
    assert not result.loc[t : t + HOUR, "base"].any()
    assert result.at[t + 3 * HOUR, "base"] and not result.at[t + 3 * HOUR, "filter"]
    assert result.at[t + 4 * HOUR, "filter"] and not result.at[t + 4 * HOUR, "common"]
    assert not result.at[t + 5 * HOUR, "base"]


def test_basis_needs_both_windows_and_current_lineage():
    src = fabricated("A-BTC", 13)
    original = masks("A-BTC", src, 13)
    assert original.base.idxmax() == S + 44 * 4 * HOUR
    assert original.joint.idxmax() == S + 61 * 4 * HOUR
    t = S + 11 * DAY
    rows = src["features"]
    rows.loc[rows.close_ms == t, "funding_age_ms"] = 1
    rows.loc[rows.close_ms == t + 4 * HOUR, "index_age_ms"] = 1
    result = masks("A-BTC", src, 13)
    assert result.at[t, "base"] and not result.at[t, "filter"]
    assert not result.loc[t + 4 * HOUR :, "base"].any()
    src["index_klines"] = src["index_klines"].drop(5)
    assert not masks("A-BTC", src, 13).iloc[44].base


def test_daily_needs_boundary_close_and_no_atr_or_feature_store():
    src = fabricated("B-BTC", 31)
    assert "features" not in src
    t = S + 29 * DAY
    result = masks("B-BTC", src, 31)
    assert not result.at[t - DAY, "risk"] and result.at[t, "joint"]
    prices = src["klines"]
    prices.loc[prices.close_ms == t - 28 * DAY - W, "close"] = np.nan
    result = masks("B-BTC", src, 31)
    assert result.at[t, "risk"] and not result.at[t, "trend"] and not result.at[t, "common"]
    src["klines"] = prices.loc[prices.close_ms != t - 28 * DAY]
    assert not masks("B-BTC", src, 31).at[t, "risk"]


def test_missing_settlement_expires_after_declared_cadence_and_grace():
    src = fabricated("A-ETH", 4)
    t = S + 3 * DAY
    funding = src["funding"]
    src["funding"] = funding.loc[funding.funding_time_ms != t]
    result = masks("A-ETH", src, 4)
    assert result.at[t - HOUR, "joint"] and result.at[t, "common"]
    assert result.at[t, "funding"]  # Last rate is still in grace, no assumed new cashflow.
    assert not result.loc[t + HOUR : t + 7 * HOUR, "accounting"].any()
    assert result.at[t + 8 * HOUR, "joint"]
    funding.loc[funding.funding_time_ms == t, "available_ms"] += 1
    src["funding"] = funding
    assert not masks("A-ETH", src, 4).at[t + HOUR, "funding"]


def test_carry_uses_last_published_event_during_subsecond_jitter():
    src = fabricated("A-BTC", 13)
    t = S + 11 * DAY
    events, features = src["funding"], src["features"]
    due = events.funding_time_ms == t
    events.loc[due, ["funding_time_ms", "available_ms"]] += 31
    features.loc[features.close_ms == t, "funding_age_ms"] = 8 * HOUR
    features.loc[features.close_ms == t + 4 * HOUR, "funding_age_ms"] -= 31
    before = masks("A-BTC", src, 13)
    assert before.at[t, "joint"] and before.at[t + 4 * HOUR, "joint"]
    events.loc[due, "funding_rate"] = np.nan
    after = masks("A-BTC", src, 13)
    pd.testing.assert_frame_equal(before.loc[:t], after.loc[:t])
    assert not after.at[t + 4 * HOUR, "joint"]
    features.loc[features.close_ms == t, "funding_age_ms"] = 0
    assert not masks("A-BTC", src, 13).at[t, "filter"]


def test_shorter_cadence_and_explicit_missing_flags():
    src = fabricated("A-ETH", 4)
    t = S + 3 * DAY
    events, features = src["funding"], src["features"]
    events.loc[events.funding_time_ms == t, "interval_hours"] = 4
    features["isna_taker_buy_imbalance"] = features.close_ms == t
    out = masks("A-ETH", src, 4)
    assert out.at[t, "base"] and not out.at[t, "filter"]
    assert out.at[t + 4 * HOUR, "funding"] and not out.at[t + 5 * HOUR, "funding"]


def test_settlement_uses_closed_mark_at_actual_time_without_close_proxy():
    src = fabricated("B-BTC", 1)
    marks, funding = src["mark_klines"], src["funding"]
    t = S + 8 * HOUR
    funding.loc[1, ["funding_time_ms", "available_ms"]] += W - 1
    assert feed.settlement_marks(marks, funding, feed.BTC).tolist() == [False, True, True]
    delayed = marks.copy()
    delayed.loc[delayed.close_ms == t, "available_ms"] += W
    assert not feed.settlement_marks(delayed, funding, feed.BTC).iloc[1]
    assert not feed.settlement_marks(marks.loc[marks.close_ms != t], funding, feed.BTC).iloc[1]
    funding.loc[1, "funding_rate"] = np.inf
    assert not feed.settlement_marks(marks, funding, feed.BTC).iloc[1]
    with pytest.raises(ResearchError, match="source"):
        feed.settlement_marks(src["klines"], funding, feed.BTC)


@pytest.mark.parametrize(
    "bad", ["duplicate", "reversed", "early", "off_grid", "foreign", "missing", "proxy"]
)
def test_bad_clock_and_lineage_fail_closed(bad):
    src = fabricated("A-ETH", 4)
    events = src["funding"]
    if bad == "duplicate":
        src["funding"] = pd.concat([events, events.iloc[-1:]])
    elif bad == "reversed":
        src["funding"] = events.iloc[::-1]
    elif bad == "early":
        events.loc[1, "available_ms"] -= 1
    elif bad == "off_grid":
        src["klines"].loc[1, "open_ms"] += 1
    elif bad == "foreign":
        events.attrs["source"] = (feed.BTC, "funding", "settlement")
    elif bad == "missing":
        del src["mark_klines"]
    else:
        src["mark_klines"] = src["klines"]
    with pytest.raises((ResearchError, LookaheadError)):
        masks("A-ETH", src, 4)
