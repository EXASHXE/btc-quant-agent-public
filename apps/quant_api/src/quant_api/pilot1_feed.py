"""Owner-launched USD-M public data feed for the isolated Pilot paper and shadow lanes."""

import argparse
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlparse

import httpx

from quant_core.pilot1 import PRIMARY, STEP, SYMBOLS, ExchangeInfoFilterResolver
from quant_core.strategy_contracts import canonical_sha256
from quant_core.strategy_v2 import BarV2, CrossAssetFrameV2, parse_strict_decimal
from quant_transport.routes import FUNDING, HOST, INSTRUMENTS, INTERVALS, KLINES, MARK, Request

from .config import Config
from .execution_worker import ExecutionWorker
from .pilot1 import PilotRuntime
from .push.notifier import Notification, PushNotifier, Severity
from .push.ntfy import add_ntfy_cli_args, ntfy_config_kwargs_from_args, resolve_cli_push_adapter
from .terminal_store import TerminalStore

WARMUP = {"5m": 12, "1h": 90, "4h": 250}
PUBLIC_ROUTES = frozenset((INSTRUMENTS, KLINES, MARK, FUNDING))


class FeedGap(ValueError):
    """A completed slot or its required history is missing or out of order."""


class StaleFilters(ValueError):
    """Current verified trading filters are unavailable."""


def now_ms():
    return time.time_ns() // 1_000_000


PROXY_SCHEMES = frozenset(("http", "https", "socks5", "socks5h"))


def validate_proxy_url(proxy: str | None) -> str | None:
    if proxy is None:
        return None
    if type(proxy) is not str or not proxy or any(ch.isspace() for ch in proxy):
        raise ValueError("INVALID_PROXY_URL")
    parsed = urlparse(proxy)
    if parsed.scheme not in PROXY_SCHEMES or not parsed.hostname:
        raise ValueError("INVALID_PROXY_URL")
    return proxy


class BinancePilotFeed:
    def __init__(
        self,
        *,
        transport=None,
        proxy=None,
        refresh_ms=900_000,
        clock=now_ms,
        sleep=time.sleep,
    ):
        self.clock = clock
        self.sleep = sleep
        self.refresh_ms = refresh_ms
        self.refresh_at = 0
        self.proxy = validate_proxy_url(proxy)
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
                if attempt == 2 or (
                    isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500
                ):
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

    def build_slot(self, slot, *, latest):
        if type(slot) is not int or slot % STEP or slot > self.clock():
            raise ValueError("INVALID_PILOT_SLOT")
        bars = {
            symbol: {interval: self.completed_bars(symbol, interval, slot) for interval in WARMUP}
            for symbol in SYMBOLS
        }
        funding = tuple(
            sorted(row for symbol in SYMBOLS for row in self._settlements(symbol, slot))
        )
        marks = {symbol: bars[symbol]["5m"][-1].close for symbol in SYMBOLS}
        if latest and self.clock() < slot + STEP:
            for symbol in SYMBOLS:
                row = self._get(MARK, symbol=symbol)
                stamp = row["time"]
                if (
                    row["symbol"] != symbol
                    or type(stamp) is not int
                    or not slot - STEP < stamp < slot + STEP
                    or stamp > self.clock()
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


class BurnInRunner:
    def __init__(self, feed, runtime, notifier, *, max_catchup_slots=12, poll_buffer_sec=20):
        self.feed, self.runtime, self.notifier = feed, runtime, notifier
        self.max_catchup_slots = max_catchup_slots
        self.buffer_ms = poll_buffer_sec * 1000

    def _alert(self, severity, code, slot, **kwargs):
        return self.notifier.notify(
            Notification(
                severity,
                f"{code}:{slot}",
                1,
                self.feed.clock() + STEP,
                code,
                **kwargs,
            )
        )

    def poll(self):
        worker = self.runtime.worker
        latest = (self.feed.clock() - self.buffer_ms) // STEP * STEP
        last = worker.pilot.last_ms
        start = latest if last is None else last + STEP
        try:
            worker.poll_terminal_commands(self.notifier.store)
            if last is not None and latest < last:
                raise FeedGap("PILOT_CLOCK_REGRESSED")
            if (latest - start) // STEP + 1 > self.max_catchup_slots:
                raise FeedGap("PILOT_CATCHUP_LIMIT")
            for slot in range(start, latest + 1, STEP):
                self.feed.ensure_filters()
                frame, marks, funding = self.feed.build_slot(slot, latest=slot == latest)
                self.feed.ensure_filters()
                if worker.pilot.last_ms is None:
                    worker.initialize_pilot_cursor(slot - STEP)
                observations = self.runtime.run_cycle(frame, marks=marks, funding=funding)
                for observation in observations[PRIMARY]:
                    if slot == latest and observation.decision_kind == "ENTRY_INTENT":
                        self.notifier.notify(
                            Notification(
                                Severity.OPPORTUNITY,
                                observation.observation_id,
                                observation.revision,
                                self.feed.clock() + STEP,
                                "OPPORTUNITY",
                                observation.episode_id,
                                observation.symbol,
                                observation.direction,
                            )
                        )
                worker.poll_terminal_commands(self.notifier.store)
        except Exception as exc:
            code = (
                "PILOT_FEED_GAP"
                if isinstance(exc, FeedGap)
                else "PILOT_FILTER_STALE"
                if isinstance(exc, StaleFilters)
                else "PILOT_FEED_FAILED"
            )
            self._alert(Severity.CRITICAL, code, latest)
            raise


def main(argv=None, *, transport=None, ntfy_transport=None, clock=now_ms, sleep=time.sleep):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-root", type=Path, required=True)
    parser.add_argument("--trade-mode", choices=("DISABLED", "SIMULATION"), default="DISABLED")
    run = parser.add_mutually_exclusive_group(required=True)
    run.add_argument("--once", action="store_true")
    run.add_argument("--loop", action="store_true")
    parser.add_argument("--max-catchup-slots", type=int, default=12)
    parser.add_argument("--poll-buffer-sec", type=int, default=20)
    parser.add_argument("--exchange-info-refresh-sec", type=int, default=900)
    parser.add_argument("--proxy", default=None, help="Optional explicit HTTP/HTTPS/SOCKS5 proxy URL")
    add_ntfy_cli_args(parser)
    args = parser.parse_args(argv)
    if args.trade_mode != "SIMULATION":
        parser.error("Pilot burn-in requires explicit --trade-mode SIMULATION")
    if not 0 <= args.poll_buffer_sec < STEP // 1000:
        parser.error("--poll-buffer-sec must be in [0, 300)")
    if min(args.max_catchup_slots, args.exchange_info_refresh_sec) < 1:
        parser.error("Catch-up and refresh settings must be positive")
    try:
        proxy = validate_proxy_url(args.proxy)
        config = Config(
            args.state_root, trade_mode=args.trade_mode, **ntfy_config_kwargs_from_args(args)
        )
        adapter = resolve_cli_push_adapter(
            config, token_env=args.ntfy_token_env, transport=ntfy_transport
        )
    except ValueError as exc:
        parser.error(str(exc))
    # A process-scoped SQLite writer lease releases on normal exit or process death.
    config.state_root.mkdir(parents=True, exist_ok=True)
    with closing(
        sqlite3.connect(config.state_root / "pilot1_burnin.lock.sqlite", timeout=0)
    ) as lease:
        try:
            lease.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            parser.error("Could not acquire the Pilot burn-in writer lease")
        notifier = PushNotifier(TerminalStore(config.terminal_db), adapter, clock)
        feed = BinancePilotFeed(
            transport=transport,
            proxy=proxy,
            refresh_ms=args.exchange_info_refresh_sec * 1000,
            clock=clock,
            sleep=sleep,
        )
        with feed.client:
            worker = ExecutionWorker(
                config,
                now=clock,
                notifier=notifier,
                pilot_strategy_id=PRIMARY,
                filter_resolver=feed.resolve_filter,
            )
            runtime = PilotRuntime(config, worker, filter_resolver=feed.resolve_filter)
            runner = BurnInRunner(
                feed,
                runtime,
                notifier,
                max_catchup_slots=args.max_catchup_slots,
                poll_buffer_sec=args.poll_buffer_sec,
            )
            runner._alert(Severity.INFO, "PILOT_BURNIN_STARTED", clock())
            try:
                while True:
                    runner.poll()
                    if args.once:
                        return
                    sleep(1)
            except KeyboardInterrupt:
                return


if __name__ == "__main__":
    main()
