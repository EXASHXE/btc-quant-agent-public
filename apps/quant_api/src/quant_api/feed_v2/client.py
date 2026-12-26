"""ABI-V4 live public market feed client with 1440h SQLite rolling cache, S2, and venue rules."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from quant_core.execution_kernel import (
    EffectiveFilterSpec,
    FilterResolutionError,
    SymbolMarginBracketSpec,
    VenueRulesSnapshot,
)
from quant_core.portfolio_v2 import (
    DEFAULT_S2_MAX_STALENESS_MS,
    EXOGENOUS_S2_CONTEXT_KEY,
    REQUIRED_S2_SERIES_WAVE0,
    HourlyFeatureBarV2,
    S2SnapshotV2,
)
from quant_core.strategy_contracts import canonical_sha256, require_exact_int
from quant_core.strategy_v2 import BarV2, CrossAssetFrameV2, format_canonical_decimal
from quant_transport.clock import TIMING_MODEL, Sample, SystemClock, VenueTime, check_elapsed
from quant_transport.routes import (
    FUNDING,
    HOST,
    INSTRUMENTS,
    INTERVALS,
    KLINES,
    MARK,
    PREMIUM_KLINES,
    SYMBOLS,
    TIME,
    Request,
    SourceBlocked,
    parse_symbols,
    require,
)

from ..exogenous_feed import S2ExogenousCollector, load_exogenous_cache
from ..pilot1_feed import (
    HOLDOUT_END_MS,
    HOLDOUT_START_MS,
    FeedGap,
    HoldoutWarmupLocked,
    StaleFilters,
    now_ms,
    validate_proxy_url,
)
from .features import (
    compute_hourly_gk_variance,
    compute_hourly_prem_mean,
    compute_hourly_rv_semivariance,
)
from .parsers import (
    _REANCHOR_CLOCK_CODES,
    DEFAULT_MAX_WEIGHT_PER_MINUTE,
    DEFAULT_RETENTION_BUFFER_HOURS,
    DEFAULT_WARMUP_4H,
    DEFAULT_WARMUP_5M,
    DEFAULT_WARMUP_HOURS,
    FEATURE_CACHE_DB,
    FIVE_MIN_MS,
    FOUR_HOUR_MS,
    MAX_KLINES_PAGE_LIMIT,
    ONE_HOUR_MS,
    V2_PUBLIC_ROUTES,
    S2UnavailableError,
    SyncStatsV2,
    _loads_no_float,
    _parse_binance_decimal,
    paginate_kline_windows,
    parse_binance_kline_row,
    parse_binance_premium_kline_row,
)
from .s2_binder import VenueRulesFilterBinder, build_s2_snapshot_from_cache
from .store import HourlyFeatureCacheV2


class MarketFeedV2:
    """ABI-V4 live public market feed with SQLite 1440h rolling cache, S2, and venue rules."""

    def __init__(
        self,
        *,
        state_root: Path,
        symbols: Sequence[str] = SYMBOLS,
        warmup_hours: int = DEFAULT_WARMUP_HOURS,
        warmup_5m: int = DEFAULT_WARMUP_5M,
        include_4h: bool = False,
        warmup_4h: int = DEFAULT_WARMUP_4H,
        premium_interval: str = "5m",
        required_s2_series: Sequence[str] = REQUIRED_S2_SERIES_WAVE0,
        s2_max_staleness_ms: int = DEFAULT_S2_MAX_STALENESS_MS,
        strict_s2: bool = False,
        transport: httpx.BaseTransport | None = None,
        exogenous_transport: httpx.BaseTransport | None = None,
        exogenous_collector: S2ExogenousCollector | None = None,
        exogenous_cache_path: Path | None = None,
        exogenous_refresh_ms: int = ONE_HOUR_MS,
        leverage_brackets_path: Path | None = None,
        leverage_brackets_payload: Any = None,
        leverage_brackets_provider: Callable[[], Any] | None = None,
        venue_rules_snapshot_path: Path | None = None,
        proxy: str | None = None,
        refresh_ms: int = 900_000,
        clock: Callable[[], int] = now_ms,
        sampler: Callable[[], Sample] | None = None,
        timing_model=TIMING_MODEL,
        sleep: Callable[[float], None] = time.sleep,
        allow_holdout_warmup: bool = False,
        replay_dev_mode: bool = False,
        holdout_window_ms: tuple[int, int | None] = (HOLDOUT_START_MS, HOLDOUT_END_MS),
        page_limit: int = MAX_KLINES_PAGE_LIMIT,
        max_weight_per_minute: int = DEFAULT_MAX_WEIGHT_PER_MINUTE,
        inter_page_delay_sec: float = 0.0,
        cache_retention_buffer_hours: int = DEFAULT_RETENTION_BUFFER_HOURS,
    ) -> None:
        self.state_root = Path(state_root)
        self.state_root.mkdir(parents=True, exist_ok=True)
        self.symbols = parse_symbols(list(symbols))
        self.warmup_hours = require_exact_int(warmup_hours, "warmup_hours", minimum=1, maximum=10_000)
        self.warmup_5m = require_exact_int(warmup_5m, "warmup_5m", minimum=1, maximum=1500)
        self.include_4h = bool(include_4h)
        self.warmup_4h = require_exact_int(warmup_4h, "warmup_4h", minimum=1, maximum=1500)
        if premium_interval not in ("5m", "1h"):
            raise ValueError(f"UNSUPPORTED_PREMIUM_INTERVAL:{premium_interval}")
        self.premium_interval = premium_interval
        self.required_s2_series = tuple(required_s2_series)
        self.s2_max_staleness_ms = require_exact_int(
            s2_max_staleness_ms, "s2_max_staleness_ms", minimum=1
        )
        self.strict_s2 = bool(strict_s2)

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
        self.refresh_ms = require_exact_int(refresh_ms, "refresh_ms", minimum=1)
        self.refresh_at = 0
        self.proxy = validate_proxy_url(proxy)
        self.allow_holdout_warmup = bool(allow_holdout_warmup)
        self.replay_dev_mode = bool(replay_dev_mode)
        self.holdout_window_ms = holdout_window_ms
        self.page_limit = require_exact_int(
            page_limit, "page_limit", minimum=1, maximum=MAX_KLINES_PAGE_LIMIT
        )
        self.max_weight_per_minute = require_exact_int(
            max_weight_per_minute, "max_weight_per_minute", minimum=10
        )
        self.inter_page_delay_sec = float(inter_page_delay_sec)
        self.cache_retention_buffer_hours = require_exact_int(
            cache_retention_buffer_hours, "cache_retention_buffer_hours", minimum=0
        )

        self._venue_time: VenueTime | None = None
        self._last_mono_ms: int | None = None
        self._weight_ledger: deque[tuple[int, int]] = deque()
        self._cycle_requests = 0
        self._cycle_weight = 0
        self.last_sync_stats: SyncStatsV2 | None = None

        self.cache = HourlyFeatureCacheV2(self.state_root / FEATURE_CACHE_DB)
        self.venue_rules = VenueRulesFilterBinder(
            symbols=self.symbols,
            ttl_ms=self.refresh_ms,
            snapshot_path=venue_rules_snapshot_path,
            leverage_brackets_path=leverage_brackets_path,
            leverage_brackets_payload=leverage_brackets_payload,
            leverage_brackets_provider=leverage_brackets_provider,
        )

        if exogenous_collector is not None:
            self.exogenous_collector: S2ExogenousCollector | None = exogenous_collector
        elif exogenous_transport is not None:
            self.exogenous_collector = S2ExogenousCollector(
                self.state_root, transport=exogenous_transport
            )
        else:
            self.exogenous_collector = None

        self.exogenous_cache_path = (
            Path(exogenous_cache_path)
            if exogenous_cache_path is not None
            else (
                self.exogenous_collector.cache_path
                if self.exogenous_collector is not None
                else self.state_root / "exogenous" / "s2_cache.json"
            )
        )
        self.exogenous_refresh_ms = require_exact_int(
            exogenous_refresh_ms, "exogenous_refresh_ms", minimum=1
        )
        self._exogenous_refresh_at = 0

        client_kwargs: dict[str, Any] = {
            "base_url": f"https://{HOST}",
            "trust_env": False,
            "follow_redirects": False,
            "timeout": 10.0,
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

    def check_holdout_warmup_boundary(
        self,
        slot_ms: int,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
    ) -> None:
        """Fail closed before any network call if slot/warmup touches sealed S3 Holdout."""
        h_start, h_end = self.holdout_window_ms
        cutoff_1h = (slot_ms // ONE_HOUR_MS) * ONE_HOUR_MS
        windows: list[tuple[str, int, int]] = [
            ("1h", cutoff_1h - self.warmup_hours * ONE_HOUR_MS, cutoff_1h),
            ("5m_rv", cutoff_1h - self.warmup_hours * ONE_HOUR_MS - FIVE_MIN_MS, cutoff_1h),
            ("5m", slot_ms - self.warmup_5m * FIVE_MIN_MS, slot_ms),
        ]
        if self.include_4h:
            cutoff_4h = (slot_ms // FOUR_HOUR_MS) * FOUR_HOUR_MS
            windows.append(("4h", cutoff_4h - self.warmup_4h * FOUR_HOUR_MS, cutoff_4h))
        if start_ms is not None and end_ms is not None:
            windows.append(("explicit", start_ms, end_ms))

        if self.replay_dev_mode:
            # In DEV/replay mode, NEVER touch >= 2026-05-01 UTC under any flag.
            if slot_ms >= h_start:
                raise HoldoutWarmupLocked(f"DEV_REPLAY_HOLDOUT_LOCKED:slot:{slot_ms}")
            for label, w_start, w_end in windows:
                if w_end > h_start or w_start >= h_start:
                    raise HoldoutWarmupLocked(
                        f"DEV_REPLAY_HOLDOUT_LOCKED:{label}:{w_start}:{w_end}"
                    )
            return

        if self.allow_holdout_warmup:
            return

        for label, w_start, w_end in windows:
            if h_end is None:
                if w_end > h_start or slot_ms >= h_start:
                    raise HoldoutWarmupLocked(
                        f"PILOT_HOLDOUT_WARMUP_LOCKED:{label}:{w_start}:{w_end}"
                    )
            else:
                if (w_start < h_end and w_end > h_start) or (h_start <= slot_ms < h_end):
                    raise HoldoutWarmupLocked(
                        f"PILOT_HOLDOUT_WARMUP_LOCKED:{label}:{w_start}:{w_end}"
                    )

    def _charge_weight(self, weight: int) -> None:
        if weight > self.max_weight_per_minute:
            raise SourceBlocked("REQUEST_WEIGHT_EXCEEDS_BUDGET", str(weight))
        now = self.clock()
        window_floor = now - 60_000
        while self._weight_ledger and self._weight_ledger[0][0] <= window_floor:
            self._weight_ledger.popleft()
        used = sum(w for _, w in self._weight_ledger)
        if used + weight > self.max_weight_per_minute and self._weight_ledger:
            wait_ms = max(1, (self._weight_ledger[0][0] + 60_000) - now)
            self.sleep(wait_ms / 1000.0)
            now = self.clock()
            window_floor = now - 60_000
            while self._weight_ledger and self._weight_ledger[0][0] <= window_floor:
                self._weight_ledger.popleft()
        self._weight_ledger.append((now, weight))
        self._cycle_requests += 1
        self._cycle_weight += weight

    def _get(self, route: str, **params: Any) -> Any:
        if route not in V2_PUBLIC_ROUTES:
            raise ValueError("FORBIDDEN_MARKET_FEED_ROUTE")
        weight, _wire = Request(route, params).validate(funding_debit=1, symbols=self.symbols)
        self._charge_weight(weight)
        for attempt in range(3):
            try:
                reply = self.client.get(route, params=params)
                reply.raise_for_status()
                return _loads_no_float(reply.text)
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

    def ensure_filters(self) -> VenueRulesSnapshot:
        """Refresh and bind verified exchangeInfo (+ optional leverageBracket) rules."""
        now = self.clock()
        if now >= self.refresh_at or self.venue_rules.current_snapshot is None:
            try:
                data = self._get(INSTRUMENTS)
                observed = self.clock()
                snapshot = self.venue_rules.refresh_from_exchange_info(
                    data, observed_ms=observed
                )
                self.refresh_at = observed + self.refresh_ms
                return snapshot
            except (httpx.HTTPError, FilterResolutionError, ValueError, TypeError) as exc:
                raise StaleFilters("PILOT_EXCHANGE_INFO_UNAVAILABLE") from exc
        if any(self.resolve_filter(sym, 0) is None for sym in self.symbols):
            raise StaleFilters("PILOT_EXCHANGE_INFO_UNVERIFIED")
        assert self.venue_rules.current_snapshot is not None
        return self.venue_rules.current_snapshot

    def resolve_filter(self, symbol: str, _slot_ms: int = 0) -> EffectiveFilterSpec | None:
        return self.venue_rules.resolve_filter(symbol, self.clock())

    def resolve_margin_brackets(
        self, symbol: str, _slot_ms: int = 0
    ) -> SymbolMarginBracketSpec | None:
        return self.venue_rules.resolve_margin_brackets(symbol, self.clock())

    def _fetch_paginated_klines(
        self,
        route: str,
        *,
        symbol: str,
        interval: str,
        start_open_ms: int,
        last_open_ms: int,
    ) -> list[Any]:
        width = INTERVALS[interval]
        pages = paginate_kline_windows(
            start_open_ms, last_open_ms, width_ms=width, page_limit=self.page_limit
        )
        rows: list[Any] = []
        for idx, (p_start, p_end, limit) in enumerate(pages):
            if idx > 0 and self.inter_page_delay_sec > 0:
                self.sleep(self.inter_page_delay_sec)
            batch = self._get(
                route,
                symbol=symbol,
                interval=interval,
                startTime=p_start,
                endTime=p_end,
                limit=limit,
            )
            if not isinstance(batch, list):
                raise TypeError(f"INVALID_KLINES_RESPONSE:{route}")
            rows.extend(batch)
        return rows

    def _backfill_hourly_range(
        self,
        symbol: str,
        *,
        range_start_open_ms: int,
        range_last_open_ms: int,
        cutoff_1h: int,
    ) -> list[HourlyFeatureBarV2]:
        range_end_ms = range_last_open_ms + ONE_HOUR_MS

        # 1. Fetch completed 1h perp klines (full Binance 12-col rows).
        raw_1h = self._fetch_paginated_klines(
            KLINES,
            symbol=symbol,
            interval="1h",
            start_open_ms=range_start_open_ms,
            last_open_ms=range_last_open_ms,
        )
        parsed_1h: dict[int, dict[str, Any]] = {}
        for row in raw_1h:
            parsed = parse_binance_kline_row(row, width_ms=ONE_HOUR_MS, cutoff_ms=cutoff_1h)
            if parsed is not None:
                parsed_1h[parsed["open_ms"]] = parsed

        # 2. Fetch completed 5m perp klines including the immediately preceding 5m anchor bar.
        raw_5m = self._fetch_paginated_klines(
            KLINES,
            symbol=symbol,
            interval="5m",
            start_open_ms=range_start_open_ms - FIVE_MIN_MS,
            last_open_ms=range_end_ms - FIVE_MIN_MS,
        )
        by_hour_5m: dict[int, list[dict[str, Any]]] = {}
        close_by_open_5m: dict[int, Decimal] = {}
        for row in raw_5m:
            parsed = parse_binance_kline_row(row, width_ms=FIVE_MIN_MS, cutoff_ms=cutoff_1h)
            if parsed is None:
                continue
            o_ms = parsed["open_ms"]
            close_by_open_5m[o_ms] = parsed["close"]
            if range_start_open_ms <= o_ms < range_end_ms:
                hour_bucket = (o_ms // ONE_HOUR_MS) * ONE_HOUR_MS
                by_hour_5m.setdefault(hour_bucket, []).append(parsed)

        # 3. Fetch completed premiumIndexKlines (5m mean for exact studio_ref_panel_v2 parity, or 1h).
        prem_width = INTERVALS[self.premium_interval]
        prem_last_open = (
            range_end_ms - prem_width if self.premium_interval == "5m" else range_last_open_ms
        )
        raw_prem = self._fetch_paginated_klines(
            PREMIUM_KLINES,
            symbol=symbol,
            interval=self.premium_interval,
            start_open_ms=range_start_open_ms,
            last_open_ms=prem_last_open,
        )
        by_hour_prem: dict[int, list[tuple[int, int, Decimal]]] = {}
        for row in raw_prem:
            parsed_p = parse_binance_premium_kline_row(
                row, width_ms=prem_width, cutoff_ms=cutoff_1h
            )
            if parsed_p is None:
                continue
            o_ms = parsed_p[0]
            if range_start_open_ms <= o_ms < range_end_ms:
                hour_bucket = (o_ms // ONE_HOUR_MS) * ONE_HOUR_MS
                by_hour_prem.setdefault(hour_bucket, []).append(parsed_p)

        # 4. Assemble contiguous pure-Decimal HourlyFeatureBarV2 rows.
        assembled: list[HourlyFeatureBarV2] = []
        for h_open in range(range_start_open_ms, range_end_ms, ONE_HOUR_MS):
            h_end = h_open + ONE_HOUR_MS
            base = parsed_1h.get(h_open)
            if base is None:
                raise FeedGap(f"MISSING_1H_BAR:{symbol}:{h_open}")
            hour_5m = by_hour_5m.get(h_open, ())
            prev_5m_close = close_by_open_5m.get(h_open - FIVE_MIN_MS)
            rv_5m, up_rv_5m, dn_rv_5m = compute_hourly_rv_semivariance(
                hour_5m,
                hour_open_ms=h_open,
                hour_end_ms=h_end,
                prev_5m_close=prev_5m_close,
                require_complete=True,
            )
            gk_5m = compute_hourly_gk_variance(
                hour_5m,
                hour_open_ms=h_open,
                hour_end_ms=h_end,
                require_complete=True,
            )
            gk_5m_str = format_canonical_decimal(gk_5m)
            assert gk_5m_str is not None
            prem_mean = compute_hourly_prem_mean(
                by_hour_prem.get(h_open, ()),
                hour_open_ms=h_open,
                hour_end_ms=h_end,
                interval=self.premium_interval,
                require_complete=True,
            )
            assembled.append(
                HourlyFeatureBarV2(
                    open_ms=h_open,
                    end_ms=h_end,
                    open=base["open"],
                    high=base["high"],
                    low=base["low"],
                    close=base["close"],
                    volume=base["volume"],
                    quote_volume=base["quote_volume"],
                    taker_buy_volume=base["taker_buy_volume"],
                    taker_sell_volume=base["taker_sell_volume"],
                    rv_5m=rv_5m,
                    up_rv_5m=up_rv_5m,
                    dn_rv_5m=dn_rv_5m,
                    prem_mean=prem_mean,
                    tradable=True,
                    source={
                        "finality": "COMPLETE",
                        "venue": HOST,
                        "premium_interval": self.premium_interval,
                        "gk_5m": gk_5m_str,
                    },
                )
            )
        return assembled

    def warmup_hourly_features(self, slot_ms: int) -> dict[str, tuple[HourlyFeatureBarV2, ...]]:
        """Load or paginated-backfill ``warmup_hours`` completed 1h feature bars for all symbols."""
        cutoff_1h = (slot_ms // ONE_HOUR_MS) * ONE_HOUR_MS
        start_1h = cutoff_1h - self.warmup_hours * ONE_HOUR_MS
        self.check_holdout_warmup_boundary(slot_ms, start_ms=start_1h - FIVE_MIN_MS, end_ms=cutoff_1h)

        t_start = time.monotonic()
        self._cycle_requests = 0
        self._cycle_weight = 0
        cache_hits = 0
        backfilled_hours = 0
        result: dict[str, tuple[HourlyFeatureBarV2, ...]] = {}
        missing_by_sym: dict[str, list[tuple[int, int]]] = {}

        # Single RO connection loads all symbols for this slot, then closes before HTTP I/O.
        with self.cache.read_session() as db:
            cached_by_sym = self.cache.load_range_batch(
                self.symbols, start_1h, cutoff_1h, db=db
            )

        for sym in self.symbols:
            cached = cached_by_sym.get(sym, {})
            fast = self.cache._contiguous_window_from_map(
                cached, start_1h, self.warmup_hours, require_features=True
            )
            if fast is not None:
                cache_hits += 1
                result[sym] = fast
            else:
                missing_by_sym[sym] = self.cache._missing_hour_ranges_from_map(
                    cached, start_1h, cutoff_1h, require_features=True
                )

        if missing_by_sym:
            bars_to_upsert: dict[str, list[HourlyFeatureBarV2]] = {}
            for sym, missing in missing_by_sym.items():
                sym_bars: list[HourlyFeatureBarV2] = []
                for span_start, span_last in missing:
                    bars = self._backfill_hourly_range(
                        sym,
                        range_start_open_ms=span_start,
                        range_last_open_ms=span_last,
                        cutoff_1h=cutoff_1h,
                    )
                    sym_bars.extend(bars)
                    backfilled_hours += len(bars)
                if sym_bars:
                    bars_to_upsert[sym] = sym_bars

            prune_floor = max(0, start_1h - self.cache_retention_buffer_hours * ONE_HOUR_MS)
            missing_syms = tuple(missing_by_sym.keys())
            # Single RW session batches upsert + prune + post-write verification across all symbols.
            with self.cache.write_session() as db:
                if bars_to_upsert:
                    self.cache.upsert_bars_batch(bars_to_upsert, db=db)
                if prune_floor > 0:
                    self.cache.prune_before_batch(missing_syms, prune_floor, db=db)
                reloaded_by_sym = self.cache.load_range_batch(
                    missing_syms, start_1h, cutoff_1h, db=db
                )

            for sym in missing_syms:
                reloaded = self.cache._contiguous_window_from_map(
                    reloaded_by_sym.get(sym, {}),
                    start_1h,
                    self.warmup_hours,
                    require_features=True,
                )
                if reloaded is None:
                    raise FeedGap(f"POST_BACKFILL_CACHE_INCOMPLETE:{sym}:{cutoff_1h}")
                result[sym] = reloaded

        elapsed_ms = int((time.monotonic() - t_start) * 1000)
        self.last_sync_stats = SyncStatsV2(
            requests_made=self._cycle_requests,
            weight_used=self._cycle_weight,
            cache_hits=cache_hits,
            backfilled_hours=backfilled_hours,
            elapsed_ms=elapsed_ms,
        )
        return result

    def completed_bars(self, symbol: str, interval: str, slot_ms: int) -> tuple[BarV2, ...]:
        """Fetch completed raw OHLCV BarV2 sequence for auxiliary frames (5m / 4h)."""
        width = INTERVALS[interval]
        limit = self.warmup_5m if interval == "5m" else self.warmup_4h
        cutoff = (slot_ms // width) * width
        start = cutoff - limit * width
        self.check_holdout_warmup_boundary(slot_ms, start_ms=start, end_ms=cutoff)
        raw_rows = self._fetch_paginated_klines(
            KLINES,
            symbol=symbol,
            interval=interval,
            start_open_ms=start,
            last_open_ms=cutoff - width,
        )
        bars: list[BarV2] = []
        for row in raw_rows:
            parsed = parse_binance_kline_row(row, width_ms=width, cutoff_ms=cutoff)
            if parsed is None:
                continue
            if parsed["open_ms"] != start + len(bars) * width:
                raise FeedGap(f"KLINE_GAP:{symbol}:{interval}")
            bars.append(
                BarV2(
                    parsed["open_ms"],
                    parsed["end_ms"],
                    parsed["open"],
                    parsed["high"],
                    parsed["low"],
                    parsed["close"],
                    parsed["volume"],
                    source={"finality": "COMPLETE", "venue": HOST},
                )
            )
        if len(bars) != limit:
            raise FeedGap(f"KLINE_GAP:{symbol}:{interval}")
        return tuple(bars)

    def _settlements(self, symbol: str, slot_ms: int):
        rows = self._get(
            FUNDING,
            symbol=symbol,
            startTime=slot_ms - FIVE_MIN_MS + 1,
            endTime=slot_ms,
            limit=2,
        )
        if not isinstance(rows, list) or len(rows) > 1:
            raise ValueError("INVALID_SETTLED_FUNDING")
        for row in rows:
            settled = row["fundingTime"]
            if (
                type(settled) is not int
                or not slot_ms - FIVE_MIN_MS < settled <= slot_ms
                or row["symbol"] != symbol
            ):
                raise ValueError("INVALID_SETTLED_FUNDING")
            yield (
                settled,
                symbol,
                _parse_binance_decimal(row["fundingRate"], "funding_rate"),
                _parse_binance_decimal(row["markPrice"], "funding_mark", positive=True),
            )

    def load_s2_snapshot(
        self,
        as_of_ms: int,
        *,
        refresh_if_due: bool = True,
    ) -> tuple[S2SnapshotV2, dict[str, Any]]:
        """Load (and optionally refresh) P1-R1 verified S2SnapshotV2 at ``as_of_ms``."""
        cache_doc: Mapping[str, Any] | None = None
        if refresh_if_due and self.exogenous_collector is not None:
            now = self.clock()
            if now >= self._exogenous_refresh_at:
                try:
                    # Live poll right after bar close ([as_of_ms, as_of_ms + FIVE_MIN_MS))
                    # binds collection watermark to as_of_ms so points already closed by
                    # as_of_ms satisfy available_ms <= fetched_ms <= as_of_ms without
                    # admitting (as_of_ms, now] releases. Any later replay wall clock stamps
                    # true acquisition time `now`, so late acquisitions fail closed at as_of_ms.
                    collect_ms = as_of_ms if as_of_ms <= now < as_of_ms + FIVE_MIN_MS else now
                    cache_doc = self.exogenous_collector.collect_once(now_ms=collect_ms)
                    self._exogenous_refresh_at = now + self.exogenous_refresh_ms
                except Exception:  # noqa: BLE001 - fail closed via empty/cached snapshot below
                    cache_doc = None
        if cache_doc is None and self.exogenous_cache_path.is_file():
            try:
                cache_doc = load_exogenous_cache(self.exogenous_cache_path)
            except (OSError, ValueError, TypeError):
                cache_doc = None

        snapshot, status = build_s2_snapshot_from_cache(
            cache_doc,
            as_of_ms=as_of_ms,
            required_series=self.required_s2_series,
            max_staleness_ms=self.s2_max_staleness_ms,
        )
        if self.strict_s2 and not status["all_required_fresh"]:
            missing = status["unavailable_series"] + status["stale_series"]
            raise S2UnavailableError(f"S2_REQUIRED_SERIES_UNAVAILABLE:{','.join(missing)}")
        return snapshot, status

    def build_slot(
        self,
        slot_ms: int,
        *,
        latest: bool = True,
        venue_time: VenueTime | None = None,
        evidence_lane: str = "PUBLIC_FEED",
        include_5m: bool = True,
        fetch_funding: bool = True,
        refresh_exogenous: bool = True,
    ) -> tuple[CrossAssetFrameV2, dict[str, Decimal], tuple[Any, ...]]:
        """Build a causal, pure-Decimal ABI-V4 CrossAssetFrameV2 for ``slot_ms``."""
        vt = self.venue_now() if venue_time is None else venue_time
        if type(slot_ms) is not int or slot_ms % FIVE_MIN_MS != 0 or slot_ms > vt.lower_ms:
            raise ValueError("INVALID_PILOT_SLOT")
        # Fail closed on Holdout boundary BEFORE any network request.
        self.check_holdout_warmup_boundary(slot_ms)

        hourly_by_sym = self.warmup_hourly_features(slot_ms)
        bars: dict[str, dict[str, tuple[Any, ...]]] = {}
        availability_mask: dict[str, dict[str, bool]] = {}
        marks: dict[str, Decimal] = {}

        for sym in self.symbols:
            sym_frames: dict[str, tuple[Any, ...]] = {"1h": hourly_by_sym[sym]}
            sym_mask: dict[str, bool] = {"1h": True}
            if include_5m:
                bars_5m = self.completed_bars(sym, "5m", slot_ms)
                sym_frames["5m"] = bars_5m
                sym_mask["5m"] = True
                marks[sym] = bars_5m[-1].close
            else:
                marks[sym] = hourly_by_sym[sym][-1].close
            if self.include_4h:
                sym_frames["4h"] = self.completed_bars(sym, "4h", slot_ms)
                sym_mask["4h"] = True
            bars[sym] = sym_frames
            availability_mask[sym] = sym_mask

        funding = (
            tuple(sorted(row for sym in self.symbols for row in self._settlements(sym, slot_ms)))
            if fetch_funding
            else ()
        )

        if latest and vt.upper_ms < slot_ms + FIVE_MIN_MS:
            for sym in self.symbols:
                row = self._get(MARK, symbol=sym)
                mark_vt = self.venue_now()
                stamp = row["time"]
                if (
                    row["symbol"] != sym
                    or type(stamp) is not int
                    or not slot_ms - FIVE_MIN_MS < stamp < slot_ms + FIVE_MIN_MS
                    or stamp > mark_vt.upper_ms
                ):
                    raise ValueError("INVALID_PILOT_MARK_TIME")
                marks[sym] = _parse_binance_decimal(row["markPrice"], "mark", positive=True)

        s2_snapshot, s2_status = self.load_s2_snapshot(
            slot_ms, refresh_if_due=refresh_exogenous
        )
        s2_payload = s2_snapshot.to_context_payload()

        context: dict[str, Any] = {
            EXOGENOUS_S2_CONTEXT_KEY: s2_payload,
            "exogenous_s2_status": s2_status,
        }
        rules_meta = self.venue_rules.context_metadata(self.clock())
        if rules_meta is not None:
            context["venue_rules"] = rules_meta

        publication_payload = {
            "bars": {
                sym: {
                    frame_name: [
                        (
                            {**bar.to_canonical_dict(), "gk_5m": bar.source["gk_5m"]}
                            if isinstance(bar, HourlyFeatureBarV2) and "gk_5m" in bar.source
                            else bar.to_canonical_dict()
                        )
                        for bar in seq
                    ]
                    for frame_name, seq in sorted(frame_map.items())
                }
                for sym, frame_map in sorted(bars.items())
            },
            EXOGENOUS_S2_CONTEXT_KEY: s2_payload,
        }
        publication = canonical_sha256(publication_payload)
        frame = CrossAssetFrameV2(
            generation_id=publication,
            cycle_ms=slot_ms,
            bar_cutoff_ms=slot_ms,
            symbols=self.symbols,
            evidence_lane=evidence_lane,
            source_origin=HOST,
            source_publication_sha256=publication,
            bars=bars,
            availability_mask=availability_mask,
            context=context,
        )
        return frame, marks, funding
