"""Pool-scoped causal feature lookup and separate market execution inputs."""

from dataclasses import dataclass

import numpy as np
import pandas as pd

from .._common import FRAMES, HOUR, SYMBOLS, D, ResearchError
from ..ml_data.contracts import PartitionKey
from ..ml_data.feature_store.reader import FeatureStoreReader
from ..ml_data.readers import DataCatalog
from ..ml_research.empirical.contracts import EXEC_FRAME_MS as WIDTH
from ..ml_research.empirical.contracts import HOLDOUT_CUTOFF_MS as CUTOFF
from ..ml_research.empirical.replay import IndexedMarketSeries
from ..records import Kline, LookaheadError
from .contracts import CoverageReport, Pool, ProtocolConfig


@dataclass(frozen=True, slots=True)
class FeedRequirements:
    config: ProtocolConfig
    catalog: DataCatalog
    features: FeatureStoreReader
    required: tuple[str, ...] = ("atr_pct_14",)
    btc_context: tuple[str, ...] = ()
    hourly_trail: bool = False


@dataclass(frozen=True, slots=True)
class ResearchFeed:
    pool: Pool
    config: ProtocolConfig
    series: dict[str, IndexedMarketSeries]
    features: dict[str, pd.DataFrame]
    coverage: tuple[CoverageReport, ...]
    hourly: dict[str, tuple[Kline, ...]]
    required: tuple[str, ...] = ("atr_pct_14",)
    btc_context: tuple[str, ...] = ()

    def observation(self, symbol, decision_ms):
        cfg = self.config
        if symbol not in cfg.symbols or not cfg.start_ms <= decision_ms < cfg.end_ms:
            raise LookaheadError("Outside pool or decision calendar")
        values = {}
        for key, names, prefix in (
            (symbol, self.required, ""),
            ("BTCUSDT", self.btc_context, "btc_"),
        ):
            if not names:
                continue
            rows = self.features[key]
            if rows.empty:
                return None
            idx = rows.available_ms.searchsorted(decision_ms, side="right") - 1
            if idx < 0:
                return None
            row = rows.iloc[idx]
            if not row.close_ms <= row.available_ms <= decision_ms:
                raise LookaheadError("Observation unavailable at decision")
            if decision_ms - row.close_ms >= FRAMES[cfg.frequency]:
                return None
            for name in names:
                value = row.get(name)
                missing = row.get("isna_" + name, False)
                if pd.isna(value) or not np.isfinite(value) or pd.isna(missing) or missing:
                    return None
                values[prefix + name] = value
        return values


def _validate(rows, symbol, width=None):
    if rows is None or rows.empty:
        return
    if "symbol" in rows and not rows.symbol.eq(symbol).all():
        raise ResearchError("Wrong pool symbol in partition")
    times = (
        ["available_ms", "open_ms", "close_ms"] if width else ["available_ms", "funding_time_ms"]
    )
    if any(not pd.api.types.is_integer_dtype(rows[t]) or rows[t].isna().any() for t in times):
        raise ResearchError("Invalid observation timestamp")
    event = rows.close_ms if width else rows.funding_time_ms
    if (event >= CUTOFF).any() or (rows.available_ms >= CUTOFF).any():
        raise ResearchError("Observation reaches holdout")
    if (
        (event > rows.available_ms).any()
        or not event.is_monotonic_increasing
        or event.duplicated().any()
    ):
        raise LookaheadError("Invalid observation chronology")
    if width and ((rows.open_ms % width != 0).any() or (event - rows.open_ms != width).any()):
        raise LookaheadError("Invalid finalized interval")


def load_feed(pool, requirements: FeedRequirements) -> ResearchFeed:
    pool = Pool(pool)
    req, cfg = requirements, requirements.config
    allowed = SYMBOLS if pool == Pool.L1 else ("LINKUSDT",)
    if (
        pool == Pool.L3
        or not set(cfg.symbols) <= set(allowed)
        or (req.btc_context and pool != Pool.L1)
    ):
        raise ResearchError("Forbidden research pool or symbol")
    if not req.catalog.enforce_research_boundary or not req.features.enforce_research_boundary:
        raise ResearchError("Research boundary required")

    def market(symbol, dataset, frame, *, optional=False, warmup=0):
        result = req.catalog.read(
            PartitionKey("binance", "perp", symbol, dataset, frame),
            start_ms=max(0, cfg.start_ms - warmup),
            end_ms=min(CUTOFF, cfg.end_ms + 1),
            optional=optional,
            allow_empty=optional,
        )
        if result is None or result.data.empty:
            return None
        rows = result.data
        _validate(rows, symbol, FRAMES.get(frame))
        event = rows.close_ms if frame in FRAMES else rows.funding_time_ms
        if not rows.available_ms.eq(event).all():
            raise LookaheadError("Delayed market row cannot be used at settlement or close")
        return rows

    series, features, hourly, reports = {}, {}, {}, []
    for symbol in cfg.symbols:
        bars = market(symbol, "klines", "5m")
        if bars is None:
            raise ResearchError("Missing execution series")
        bars = bars[bars.open_ms >= cfg.start_ms]
        if (
            not np.isfinite(bars[["open", "high", "low", "close"]]).all().all()
            or not (
                (bars.low > 0)
                & (bars.low <= bars[["open", "close"]].min(axis=1))
                & (bars.high >= bars[["open", "close"]].max(axis=1))
            ).all()
        ):
            raise ResearchError("Invalid execution geometry")
        marks = market(symbol, "mark_klines", "5m", optional=True)
        funding = market(symbol, "funding", "settlement", optional=True)
        series[symbol] = IndexedMarketSeries.from_dataframes(
            symbol, bars, mark_klines_5m=marks, funding_df=funding
        )
        expected = np.arange(
            cfg.start_ms, cfg.end_ms - (WIDTH if cfg.end_ms == CUTOFF else 0), WIDTH
        )
        missing = np.setdiff1d(expected, series[symbol].open_ms, assume_unique=True)
        reports.append(CoverageReport(symbol, len(expected), tuple(map(int, missing))))
        if req.hourly_trail:
            hours = market(symbol, "klines", "1h", warmup=32 * HOUR)
            if hours is None:
                raise ResearchError("Missing hourly history")
            hourly[symbol] = tuple(
                Kline(
                    symbol,
                    "1h",
                    r.open_ms,
                    r.close_ms,
                    r.available_ms,
                    *(D(str(v)) for v in (r.open, r.high, r.low, r.close)),
                    D(0),
                )
                for r in hours.itertuples()
            )
    for symbol in sorted(set(cfg.symbols) | ({"BTCUSDT"} if req.btc_context else set())):
        rows = req.features.read(
            symbol=symbol, frame=cfg.frequency, start_ms=cfg.start_ms, end_ms=cfg.end_ms
        )
        _validate(rows, symbol, FRAMES[cfg.frequency])
        if not rows.empty and not rows.available_ms.is_monotonic_increasing:
            raise LookaheadError("Unordered feature availability")
        features[symbol] = rows
    return ResearchFeed(
        pool,
        cfg,
        series,
        features,
        tuple(reports),
        hourly,
        tuple(dict.fromkeys(("atr_pct_14", *req.required))),
        req.btc_context,
    )
