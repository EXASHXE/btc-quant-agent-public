"""L1 integrity projections and causal input masks. No signals, sizing or forward outcomes."""

from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from .._common import DAY, FRAMES, FUNDING_GRACE, HOUR, ResearchError, timestamp
from ..ml_data.joins import asof_join_frame
from ..ml_data.readers import _check_safe_path, _period_bounds_ms
from ..ml_research.empirical.contracts import EXEC_FRAME_MS as STEP
from ..ml_research.empirical.contracts import HOLDOUT_CUTOFF_MS as END
from .feed import _validate

START = 1_638_316_800_000  # 2021-12-01 UTC
ETH, BTC = "ETHUSDT", "BTCUSDT"
FRAMES_A = {ETH: "1h", BTC: "4h"}
FEATURES = ("atr_pct_14", "ema_slope_20_atr", "vol_compression_ratio_6_60")
ETH_FEATURES = ("trend_efficiency_20", "rel_trade_count_20", "taker_buy_imbalance")
BTC_FEATURES = (
    "mark_index_basis_bps",
    "mark_is_available",
    "mark_age_ms",
    "index_is_available",
    "index_age_ms",
    "funding_event_carry_bps_day",
    "funding_event_interval_hours",
    "funding_is_available",
    "funding_age_ms",
)


def _window(start_ms, end_ms):
    if not START <= timestamp(start_ms) < timestamp(end_ms) <= END:
        raise ResearchError("Outside L1 window")


def read_partition(path, *, symbol, dataset, frame, start_ms, end_ms):
    """Project one pinned R2 month. Raw bar months key on open, feature months on availability."""
    _window(start_ms, end_ms)
    path = Path(path)
    period = path.parent.name.removeprefix("period=")
    if (
        symbol not in FRAMES_A
        or len(period) != 7
        or _period_bounds_ms(period) != (start_ms, end_ms)
    ):
        raise ResearchError("Unexpected symbol or partition bounds")
    base = Path("venue=binance/market_type=perp") / f"symbol={symbol}"
    columns = ["open_ms", "close_ms", "available_ms"]
    filters = [("available_ms", ">=", START), ("available_ms", "<", END)]
    if dataset == "features" and frame == FRAMES_A[symbol]:
        suffix = Path("partitions") / base / f"frame={frame}/period={period}/features.parquet"
        columns += ["symbol", "frame", "bar_source", *FEATURES]
        columns.extend(ETH_FEATURES if symbol == ETH else BTC_FEATURES)
        key = "available_ms"
    else:
        if dataset == "funding" and frame == "settlement":
            columns = ["funding_time_ms", "available_ms", "interval_hours", "funding_rate"]
            key = "funding_time_ms"
        elif frame == "5m" and dataset in ("klines", "mark_klines", "index_klines"):
            if dataset == "index_klines" and symbol != BTC:
                raise ResearchError("Unexpected index source")
            key = "open_ms"
            columns.append("close")
            if dataset == "klines":
                columns += ["open", "high", "low"]
                if symbol == ETH:
                    columns += ["trade_count", "quote_volume", "taker_buy_quote_volume"]
            filters.append(("open_ms", "<", END - STEP))
        else:
            raise ResearchError("Unexpected support source")
        suffix = base / f"dataset={dataset}/frame={frame}/period={period}/part-000.parquet"
        if path.parts[-len(suffix.parts) - 1 : -len(suffix.parts)] not in (
            ("normalized",),
            ("r2_repairs",),
        ):
            raise ResearchError("Expected normalized or repaired source")
    prefix = path.parts[: -len(suffix.parts)]
    if path.parts[-len(suffix.parts) :] != suffix.parts or any(
        part == ".." or "holdout" in part.casefold() or part.startswith("period=")
        for part in prefix
    ):
        raise ResearchError("Partition identity mismatch")
    if key != "funding_time_ms":
        filters += [("open_ms", ">=", START), ("close_ms", "<", END)]
    filters += [(key, ">=", start_ms), (key, "<", end_ms)]
    if _check_safe_path(path) != path.absolute():
        raise ResearchError("Indirect partition path")
    with path.open("rb") as stream:
        rows = pq.read_table(
            stream,
            columns=columns,
            filters=filters,
            partitioning=None,
            use_threads=False,
            pre_buffer=False,
        ).to_pandas(use_threads=False)
    _validate(rows, symbol, FRAMES.get(frame))
    if not rows[key].between(start_ms, end_ms, inclusive="left").all():
        raise ResearchError("Unexpected partition keys")
    if (
        dataset == "features"
        and not (rows.frame.eq(frame) & rows.bar_source.eq("derived_from_5m")).all()
    ):
        raise ResearchError("Unexpected feature lineage")
    rows.attrs["source"] = (symbol, dataset, frame)
    return rows


def _complete(mask, length):
    """Count only exact, contiguous, trailing grid slots, including the current slot."""
    return mask.rolling(length, min_periods=length).sum().eq(length)


def _valid(rows, name):
    good = np.isfinite(rows[name])
    flag = "isna_" + name
    if flag in rows:
        good &= rows[flag].eq(False)
    return good.fillna(False)


def _closed(rows, symbol, width, grid):
    _validate(rows, symbol, width)
    exact = rows.loc[rows.available_ms.eq(rows.close_ms)]
    return exact.set_index("close_ms").reindex(grid)


def settlement_marks(marks, funding, symbol):
    """Test each actual settlement against its own latest closed, already available 5m mark."""
    if marks.attrs.get("source") != (symbol, "mark_klines", "5m") or funding.attrs.get(
        "source"
    ) != (symbol, "funding", "settlement"):
        raise ResearchError("Mismatched mark or settlement source")
    _validate(marks, symbol, STEP)
    _validate(funding, symbol)
    times = funding.funding_time_ms
    prior = marks.set_index("close_ms").reindex(times - times % STEP)
    prior.index = funding.index
    return (
        _valid(prior, "close")
        & prior.close.gt(0)
        & prior.available_ms.le(times)
        & funding.available_ms.eq(times)
        & _valid(funding, "funding_rate")
        & funding.interval_hours.isin((1, 2, 4, 8))
    )


def study_support(study, sources, *, start_ms, end_ms):
    """Return decision-time input availability only. Include warm-up in the supplied UTC window.

    Sources are per-symbol frames projected by read_partition. Check held spans, future
    execution coverage and scheduled settlement completeness separately from these masks.
    """
    _window(start_ms, end_ms)
    if study not in ("A-ETH", "A-BTC", "B-BTC") or start_ms % DAY or end_ms % DAY:
        raise ResearchError("Unknown study or incomplete UTC days")
    symbol = ETH if study == "A-ETH" else BTC
    required = {"klines": "5m", "mark_klines": "5m", "funding": "settlement"}
    if study != "B-BTC":
        required["features"] = FRAMES_A[symbol]
    if study == "A-BTC":
        required["index_klines"] = "5m"
    for name, frame in required.items():
        if name not in sources or sources[name].attrs.get("source") != (symbol, name, frame):
            raise ResearchError(f"Missing or mismatched {name} source")
    width = FRAMES[FRAMES_A[symbol]]
    grid = pd.Index(np.arange(start_ms, end_ms, STEP), name="close_ms")
    decisions = grid[:: (DAY if study == "B-BTC" else width) // STEP]
    bars = _closed(sources["klines"], symbol, STEP, grid)
    marks = _closed(sources["mark_klines"], symbol, STEP, grid)
    price = _valid(bars, "close") & bars.close.gt(0)
    marked = _valid(marks, "close") & marks.close.gt(0)
    funding = sources["funding"]
    settled = settlement_marks(sources["mark_klines"], funding, symbol)
    latest, _ = asof_join_frame(
        pd.DataFrame({"available_ms": decisions}),
        funding.assign(ok=settled),
        prefix="last_",
        columns=("funding_time_ms", "interval_hours", "ok"),
        event_time_col="funding_time_ms",
    )
    latest.index = decisions
    age = decisions - latest.last_funding_time_ms
    # Match DATA-04's cadence grace for the last *known* event only. A settlement
    # arriving milliseconds after the decision remains outside this as-of join.
    known = latest.last_ok.eq(True) & (age <= latest.last_interval_hours * HOUR + FUNDING_GRACE)
    masks = pd.DataFrame({"mark": marked.loc[decisions], "funding": known}, index=decisions)

    if study == "B-BTC":
        # 28 full days of close-to-close changes require one extra boundary close.
        masks["risk"] = _complete(price, 28 * DAY // STEP + 1).loc[decisions]
        four_hour = _complete(price, width // STEP)
        masks["trend"] = (four_hour & four_hour.shift(28 * DAY // STEP, fill_value=False)).loc[
            decisions
        ]
        masks["common"] = masks["risk"] & masks["trend"]
    else:
        features = _closed(sources["features"], symbol, width, decisions)
        bars_ok = price & _valid(bars, "high") & _valid(bars, "low") & bars.low.gt(0)
        bars_ok &= _valid(bars, "open") & bars.open.between(bars.low, bars.high)
        bars_ok &= bars.close.between(bars.low, bars.high)

        def complete_frame(valid):
            return _complete(valid, width // STEP).loc[decisions]

        history = complete_frame(bars_ok)
        slope = _valid(features, "ema_slope_20_atr")
        atr = _valid(features, "atr_pct_14") & features.atr_pct_14.gt(0)
        if symbol == ETH:
            count = complete_frame(_valid(bars, "trade_count") & bars.trade_count.ge(0))
            rel = _valid(features, "rel_trade_count_20")
            prior = (slope & _valid(features, "trend_efficiency_20")).shift(1, fill_value=False)
            setup = _complete(history, 26) & _complete(count, 21) & _complete(rel, 2) & prior
            quotes = _valid(bars, "quote_volume") & _valid(bars, "taker_buy_quote_volume")
            quotes &= bars.taker_buy_quote_volume.between(0, bars.quote_volume)
            extra = complete_frame(quotes) & _valid(features, "taker_buy_imbalance")
        else:
            index = _closed(sources["index_klines"], symbol, STEP, grid)
            basis = complete_frame(marked & _valid(index, "close") & index.close.gt(0))
            for name in ("mark", "index"):
                basis &= features[name + "_is_available"].eq(True) & features[name + "_age_ms"].eq(
                    0
                )
            # Current and prior bars each require their own preceding 42-bar reference.
            setup = _complete(history, 15) & _complete(
                basis & _valid(features, "mark_index_basis_bps"), 44
            )
            extra = (
                known
                & features.funding_is_available.eq(True)
                & features.funding_age_ms.eq(latest.last_age_ms)
                & features.funding_event_interval_hours.eq(latest.last_interval_hours)
                & _valid(features, "funding_event_carry_bps_day")
            )
        masks["base"] = setup & atr
        masks["filter"] = masks.base & extra
        context = slope & _valid(features, "vol_compression_ratio_6_60") & _complete(history, 61)
        masks["common"] = masks["filter"] & context
    masks["accounting"] = masks.mark & masks.funding
    masks["joint"] = masks.common & masks.accounting
    return masks.fillna(False).astype(bool)
