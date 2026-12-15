"""Single forward pass over completed bars. H5-A formulas checked against its public API."""

from decimal import Decimal

import numpy as np
import pandas as pd

from .._common import FUNDING_GRACE
from . import s2_h5_features as h5
from .s2_h6_data import BAR, CLOCK, END, HOUR, PURGE, RESOLUTION, cache_path, cached, january

BASE = ("r1", "r4", "r12", "r24", "r48", "sigma", "compression", "basis", "div4", "funding")
NAMES = (*BASE, *h5.H5_FEATURE_NAMES)


def aggregate(tape, n):
    size = len(tape["time"]) // n * n

    def blocks(key):
        return tape[key][:size].reshape(-1, n)

    frame = pd.DataFrame(index=blocks("time")[:, -1] + BAR)
    frame["open"] = blocks("open")[:, 0]
    frame["close"] = blocks("close")[:, -1]
    frame["high"] = blocks("high").max(1)
    frame["low"] = blocks("low").min(1)
    frame["q"] = blocks("quote_volume").sum(1)
    frame["count"] = blocks("trade_count").sum(1)
    spot = np.isfinite(blocks("s_close")).all(1)
    frame["so"] = np.where(spot, blocks("s_open")[:, 0], np.nan)
    frame["sc"] = np.where(spot, blocks("s_close")[:, -1], np.nan)
    # Preserve the H5 Decimal seeds, including the first true range after warm-up.
    prices = frame[["high", "low", "close"]].map(lambda x: Decimal(str(x)))
    atr = h5._wilder_atr_series(list(prices.itertuples()), 14)
    frame["atr"] = np.r_[[np.nan] * 14, np.array(atr, float)]
    if n != 3:
        ema = h5._ema(prices.close.tolist(), 20)
        frame["ema"] = np.r_[[np.nan] * 19, np.array(ema, float)]
    return frame


def h5_block(tape, times):
    """H5-A default windows on a complete 5m perp grid. Spot holes only mask dependent fields."""
    if not np.isfinite(tape["close"]).all() or not (np.diff(tape["time"]) == BAR).all():
        raise ValueError("H6 requires a complete perp grid")
    m, h, f = (aggregate(tape, n) for n in (3, 12, 48))
    path = f.close.diff().abs().rolling(12).sum()
    er = f.close.diff(12).abs() / path
    tr = pd.concat(
        [f.high - f.low, (f.high - f.close.shift()).abs(), (f.low - f.close.shift()).abs()], axis=1
    ).max(axis=1)
    basis = 10000 * (m.close - m.sc) / m.sc
    ticket = m.q / m["count"].replace(0, np.nan)
    rv = np.log(h.close / h.close.shift())
    ratio = rv.rolling(6).std() / rv.rolling(60).std()
    bb = pd.Series(h5._bb_width_series(h.close.tolist(), 20), index=h.index[19:])
    rank = bb.rolling(60).rank(method="max", pct=True).reindex(h.index)
    coil = (h.close - h.ema).abs() / h.atr
    comp = ((ratio <= 0.75) | (rank <= 0.30)) & (coil <= 1) & rank.notna()
    streak = comp.groupby((~comp).cumsum()).cumsum().where(rank.notna())
    width = m.high - m.low
    series = (
        er.mask(path == 0, 0),
        f.ema.diff(3) / f.atr,
        (f.close - f.ema) / f.atr,
        h.ema.diff(2) / h.atr,
        tr / f.atr,
        width.rolling(4).mean() / m.atr,
        m.q.rolling(4).mean() / m.q.rolling(20).median(),
        basis,
        basis - basis.shift(4).rolling(12).mean(),
        ratio,
        rank,
        coil,
        streak,
        (m.high.rolling(16).max() - m.low.rolling(16).min())
        / h.atr.reindex(m.index, method="ffill"),
        width / m.atr,
        ticket / ticket.rolling(20).median(),
        10000 * ((m.close - m.open) / m.open - (m.sc - m.so) / m.so),
    )
    return np.column_stack([s.reindex(times, method="ffill") for s in series])


def features(tape, times):
    i = np.searchsorted(tape["time"], times)
    close, spot = tape["close"], tape["s_close"]
    lag = [np.log(close[i - 1] / close[i - 1 - n * 12]) for n in (1, 4, 12, 24, 48)]
    rv = pd.Series(np.log(close)).diff()
    sigma = rv.rolling(288).std().to_numpy()[i - 1] * np.sqrt(48)
    compression = rv.rolling(48).std().to_numpy()[i - 1] * np.sqrt(48) / sigma
    basis = close[i - 1] / spot[i - 1] - 1
    div = lag[1] - np.log(spot[i - 1] / spot[i - 49])
    j = tape["ft"].searchsorted(times, side="right") - 1
    age = times - tape["ft"][j]
    known = (j >= 0) & (age <= tape["f_interval_hours"][j] * HOUR + FUNDING_GRACE)
    funding = np.where(known, tape["f_funding_rate"][j], np.nan)
    x = np.column_stack([*lag, sigma, compression, basis, div, funding, h5_block(tape, times)])
    x[~np.isfinite(x)] = np.nan
    return {"time": times, "x": x, "i": i}


def load_features(asset, tape, path, shift=0):
    times = np.arange(january(2022) + shift, END - PURGE - BAR, CLOCK)
    key = cache_path(
        asset,
        "features",
        [path.name, CLOCK, shift, NAMES, h5.H5FeatureConfig().digest(), "v1", RESOLUTION],
    )
    return cached(key, lambda: features(tape, times)), key
