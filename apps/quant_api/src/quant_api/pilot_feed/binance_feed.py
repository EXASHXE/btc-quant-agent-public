"""Legacy Binance USD-M public data feed (v1) and feed version factory."""

from __future__ import annotations

import time

import httpx

from quant_core.pilot1 import STEP, SYMBOLS, ExchangeInfoFilterResolver
from quant_core.strategy_contracts import canonical_sha256
from quant_core.strategy_v2 import BarV2, CrossAssetFrameV2, parse_strict_decimal
from quant_transport.clock import TIMING_MODEL, Sample, SystemClock, VenueTime, check_elapsed
from quant_transport.routes import (
    FUNDING,
    HOST,
    INSTRUMENTS,
    INTERVALS,
    KLINES,
    MARK,
    TIME,
    Request,
    SourceBlocked,
    require,
)

from .errors import (
    _REANCHOR_CLOCK_CODES,
    HOLDOUT_END_MS,
    HOLDOUT_START_MS,
    PUBLIC_ROUTES,
    WARMUP,
    FeedGap,
    HoldoutWarmupLocked,
    StaleFilters,
    now_ms,
    validate_proxy_url,
)


class BinancePilotFeed:
    def __init__(
        self,
        *,
        transport=None,
        proxy=None,
        refresh_ms=900_000,
        clock=now_ms,
        sampler=None,
        timing_model=TIMING_MODEL,
        sleep=time.sleep,
        allow_holdout_warmup: bool = False,
        holdout_window_ms: tuple[int, int] = (HOLDOUT_START_MS, HOLDOUT_END_MS),
    ):
        if sampler is not None:
            self._sampler = sampler
            self.clock = (lambda: sampler().wall_ms) if (clock is None or clock is now_ms) else clock
        elif clock is None or clock is now_ms:
            self._system_clock = SystemClock()
            self._sampler = self._system_clock.sample
            self.clock = now_ms
        else:
            self.clock = clock

            def _synthetic_sample() -> Sample:
                t = int(clock())
                return Sample(t, t)

            self._sampler = _synthetic_sample

        self.timing_model = timing_model
        self.sleep = sleep
        self.refresh_ms = refresh_ms
        self.refresh_at = 0
        self.proxy = validate_proxy_url(proxy)
        self.allow_holdout_warmup = bool(allow_holdout_warmup)
        self.holdout_window_ms = holdout_window_ms
        self._venue_time: VenueTime | None = None
        self._last_mono_ms: int | None = None
        self.filters = ExchangeInfoFilterResolver(ttl_ms=refresh_ms)
        client_kwargs = {
            "base_url": f"https://{HOST}",
            "trust_env": False,
            "follow_redirects": False,
            "timeout": 5.0,
        }
        if transport is not None:
            client_kwargs["transport"] = transport
        elif self.proxy is not None:
            client_kwargs["proxy"] = self.proxy
        self.client = httpx.Client(**client_kwargs)

    def _sample(self) -> Sample:
        sample = self._sampler()
        require(
            isinstance(sample, Sample)
            and type(sample.wall_ms) is int
            and type(sample.mono_ms) is int,
            "INVALID_CLOCK_SAMPLE",
        )
        if self._last_mono_ms is not None:
            require(sample.mono_ms >= self._last_mono_ms, "MONOTONIC_CLOCK_REGRESSED")
        self._last_mono_ms = sample.mono_ms
        return sample

    def sync_venue_time(self) -> VenueTime:
        sent = self._sample()
        data = self._get(TIME)
        received = self._sample()
        if not isinstance(data, dict):
            raise TypeError("INVALID_VENUE_TIME_SCHEMA")
        fresh = VenueTime.bracket(sent, received, data.get("serverTime"), self.timing_model)
        if self._venue_time is not None:
            try:
                self._venue_time = self._venue_time.reconcile(fresh, self.timing_model)
            except SourceBlocked as exc:
                if exc.code in _REANCHOR_CLOCK_CODES:
                    self._venue_time = None
                raise
        else:
            self._venue_time = fresh
        return self._venue_time

    def venue_now(self, *, force_sync: bool = False) -> VenueTime:
        if force_sync or self._venue_time is None:
            return self.sync_venue_time()
        point = self._sample()
        try:
            check_elapsed(self._venue_time.anchor, point, self.timing_model)
            projected = self._venue_time.projected(point, self.timing_model)
            projected.check_width(self.timing_model)
            return projected
        except SourceBlocked as exc:
            if exc.code in _REANCHOR_CLOCK_CODES:
                self._venue_time = None
            raise

    def venue_clock_telemetry(
        self, vt: VenueTime | None = None
    ) -> tuple[int | None, int | None]:
        target = self._venue_time if vt is None else vt
        if target is None:
            return None, None
        midpoint_ms = (target.lower_ms + target.upper_ms) // 2
        return midpoint_ms - target.anchor.wall_ms, target.upper_ms - target.lower_ms

    def check_holdout_warmup_boundary(self, slot: int, *, intervals=None) -> None:
        if self.allow_holdout_warmup:
            return
        h_start, h_end = self.holdout_window_ms
        for interval in WARMUP if intervals is None else intervals:
            width = INTERVALS[interval]
            cutoff = slot // width * width
            start = cutoff - WARMUP[interval] * width
            if start < h_end and cutoff > h_start:
                raise HoldoutWarmupLocked(
                    f"PILOT_HOLDOUT_WARMUP_LOCKED:{interval}:{start}:{cutoff}"
                )

    def resolve_filter(self, symbol, _slot_ms):
        # Catch-up uses today's venue rules, with freshness measured at observation time.
        return self.filters(symbol, self.clock())

    def _get(self, route, **params):
        if route not in PUBLIC_ROUTES:
            raise ValueError("FORBIDDEN_PILOT_ROUTE")
        Request(route, params).validate(funding_debit=1)
        for attempt in range(3):
            try:
                reply = self.client.get(route, params=params)
                reply.raise_for_status()
                return reply.json()
            except (httpx.TransportError, httpx.HTTPStatusError, ValueError) as exc:
                if isinstance(exc, SourceBlocked):
                    raise
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                    if status < 500 and status != 429:
                        raise
                if attempt == 2:
                    raise
                self.sleep(2**attempt)

    def ensure_filters(self):
        if self.clock() >= self.refresh_at:
            try:
                data = self._get(INSTRUMENTS)
                observed = self.clock()
                self.filters.refresh(data, observed)
                self.refresh_at = observed + self.refresh_ms
            except (httpx.HTTPError, ValueError) as exc:
                raise StaleFilters("PILOT_EXCHANGE_INFO_UNAVAILABLE") from exc
        if any(self.resolve_filter(symbol, 0) is None for symbol in SYMBOLS):
            raise StaleFilters("PILOT_EXCHANGE_INFO_UNVERIFIED")

    def completed_bars(self, symbol, interval, slot):
        self.check_holdout_warmup_boundary(slot, intervals=(interval,))
        width = INTERVALS[interval]
        cutoff = slot // width * width
        limit = WARMUP[interval]
        start = cutoff - limit * width
        rows = self._get(
            KLINES,
            symbol=symbol,
            interval=interval,
            limit=limit,
            startTime=start,
            endTime=cutoff - width,
        )
        if not isinstance(rows, list):
            raise TypeError("INVALID_KLINES")
        bars = []
        for row in rows:
            opened, closed = row[0], row[6]
            if type(opened) is not int or type(closed) is not int or closed != opened + width - 1:
                raise ValueError("INVALID_KLINE_WINDOW")
            if closed >= cutoff:
                continue
            if opened != start + len(bars) * width:
                raise FeedGap(f"PILOT_KLINE_GAP:{symbol}:{interval}")
            bars.append(
                BarV2(
                    opened,
                    closed + 1,
                    *row[1:6],
                    source={"finality": "COMPLETE", "venue": HOST},
                )
            )
        if len(bars) != limit:
            raise FeedGap(f"PILOT_KLINE_GAP:{symbol}:{interval}")
        return tuple(bars)

    def _settlements(self, symbol, slot):
        rows = self._get(FUNDING, symbol=symbol, startTime=slot - STEP + 1, endTime=slot, limit=2)
        if not isinstance(rows, list) or len(rows) > 1:
            raise ValueError("INVALID_SETTLED_FUNDING")
        for row in rows:
            settled = row["fundingTime"]
            if (
                type(settled) is not int
                or not slot - STEP < settled <= slot
                or row["symbol"] != symbol
            ):
                raise ValueError("INVALID_SETTLED_FUNDING")
            yield (
                settled,
                symbol,
                parse_strict_decimal(row["fundingRate"], "funding_rate"),
                parse_strict_decimal(row["markPrice"], "funding_mark", positive=True),
            )

    def build_slot(self, slot, *, latest, venue_time: VenueTime | None = None):
        vt = self.venue_now() if venue_time is None else venue_time
        if type(slot) is not int or slot % STEP or slot > vt.lower_ms:
            raise ValueError("INVALID_PILOT_SLOT")
        # Fail closed on Holdout warmup overlap BEFORE issuing any kline/funding/mark request.
        self.check_holdout_warmup_boundary(slot)
        bars = {
            symbol: {interval: self.completed_bars(symbol, interval, slot) for interval in WARMUP}
            for symbol in SYMBOLS
        }
        funding = tuple(
            sorted(row for symbol in SYMBOLS for row in self._settlements(symbol, slot))
        )
        marks = {symbol: bars[symbol]["5m"][-1].close for symbol in SYMBOLS}
        if latest and vt.upper_ms < slot + STEP:
            for symbol in SYMBOLS:
                row = self._get(MARK, symbol=symbol)
                mark_vt = self.venue_now()
                stamp = row["time"]
                if (
                    row["symbol"] != symbol
                    or type(stamp) is not int
                    or not slot - STEP < stamp < slot + STEP
                    or stamp > mark_vt.upper_ms
                ):
                    raise ValueError("INVALID_PILOT_MARK_TIME")
                marks[symbol] = parse_strict_decimal(row["markPrice"], "mark", positive=True)
        # The shadow frame is causal and replayable. Current mark samples are paper inputs.
        publication = canonical_sha256(
            {
                symbol: {
                    interval: [bar.to_canonical_dict() for bar in seq]
                    for interval, seq in intervals.items()
                }
                for symbol, intervals in bars.items()
            }
        )
        frame = CrossAssetFrameV2(
            publication,
            slot,
            slot,
            SYMBOLS,
            "PUBLIC_FEED",
            HOST,
            publication,
            bars,
        )
        return frame, marks, funding


def create_pilot_feed(feed_version: str = "v1", **kwargs):
    """Instantiate either legacy BinancePilotFeed ('v1') or ABI-V4 MarketFeedV2 ('v2')."""
    if feed_version == "v1":
        return BinancePilotFeed(**kwargs)
    if feed_version == "v2":
        from ..market_feed_v2 import MarketFeedV2

        return MarketFeedV2(**kwargs)
    raise ValueError(f"UNSUPPORTED_FEED_VERSION:{feed_version}")
