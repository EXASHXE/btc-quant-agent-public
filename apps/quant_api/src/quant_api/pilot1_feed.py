"""Owner-launched USD-M public data feed for the isolated Pilot paper and shadow lanes."""

import argparse
import json
import sqlite3
import time
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlparse

import httpx

from quant_core.execution_kernel import ExecutionDisabledError
from quant_core.pilot1 import PRIMARY, STEP, SYMBOLS, ExchangeInfoFilterResolver
from quant_core.shadow_v2 import (
    PORTFOLIO_SHADOW_CYCLES_TABLE,
    SHADOW_OBSERVATIONS_TABLE,
    ShadowIsolationError,
)
from quant_core.strategy_contracts import StrategyContractError, canonical_sha256
from quant_core.strategy_v2 import BarV2, CrossAssetFrameV2, parse_strict_decimal
from quant_transport.clock import TIMING_MODEL, Sample, SystemClock, VenueTime, check_elapsed
from quant_transport.routes import (
    FUNDING,
    HOST,
    INSTRUMENTS,
    INTERVALS,
    KLINES,
    MARK,
    PREMIUM_KLINES,
    TIME,
    Request,
    SourceBlocked,
    require,
)
from quant_transport.sqlite_util import sqlite_table_exists

from .config import Config
from .execution_worker import ExecutionWorker, PersistenceQuarantineError
from .pilot1 import ACTIVE_MANIFESTS_RELPATH, PilotRuntime, resolve_manifest_registry
from .push.escalation import StderrEscalationSink, evaluate_missed_receipts
from .push.notifier import Notification, PushNotifier, Severity
from .push.ntfy import add_ntfy_cli_args, ntfy_config_kwargs_from_args, resolve_cli_push_adapter
from .push.registry import PushInstallationRegistry
from .readers import READ_ERRORS, source
from .terminal_store import TerminalStore

WARMUP = {"5m": 12, "1h": 90, "4h": 250}
PUBLIC_ROUTES = frozenset((TIME, INSTRUMENTS, KLINES, PREMIUM_KLINES, MARK, FUNDING))
FEED_VERSIONS = ("v1", "v2")
HOLDOUT_START_MS = 1777593600000  # 2026-05-01T00:00:00Z (inclusive)
HOLDOUT_END_MS = 1797724800000  # 2026-12-20T00:00:00Z (exclusive)
CATCHUP_MODES = ("strict", "bounded_chunked")
TRANSIENT_CLOCK_CODES = frozenset(
    (
        "VENUE_CLOCK_OFFSET_UNBOUNDED",
        "CLOCK_UNCERTAIN",
        "CLOCK_BRACKETS_DISAGREE",
        "WALL_CLOCK_DISCONTINUITY",
    )
)
_REANCHOR_CLOCK_CODES = frozenset(
    ("CLOCK_BRACKETS_DISAGREE", "WALL_CLOCK_DISCONTINUITY", "CLOCK_UNCERTAIN")
)


class FeedGap(ValueError):
    """A completed slot or its required history is missing or out of order."""


class StaleFilters(ValueError):
    """Current verified trading filters are unavailable."""


class HoldoutWarmupLocked(ValueError):
    """Warmup interval overlaps the sealed S3 Holdout window while locked."""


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


def classify_poll_error(exc: BaseException) -> tuple[bool, str, str]:
    """Classify a burn-in poll error into (is_transient, alert_code, degraded_reason)."""
    if isinstance(exc, HoldoutWarmupLocked):
        return False, "PILOT_FEED_FAILED", str(exc) or "PILOT_HOLDOUT_WARMUP_LOCKED"
    if isinstance(exc, FeedGap):
        return True, "PILOT_FEED_GAP", str(exc) or "PILOT_FEED_GAP"
    if isinstance(exc, StaleFilters):
        return True, "PILOT_FILTER_STALE", str(exc) or "PILOT_FILTER_STALE"
    if isinstance(exc, httpx.TransportError):
        return True, "PILOT_FEED_FAILED", type(exc).__name__
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        is_transient = status >= 500 or status == 429
        return is_transient, "PILOT_FEED_FAILED", f"HTTP_{status}"
    if isinstance(exc, SourceBlocked):
        is_transient = exc.code in TRANSIENT_CLOCK_CODES
        return is_transient, "PILOT_FEED_FAILED", exc.code
    if isinstance(exc, ExecutionDisabledError):
        detail = str(exc) or "EXECUTION_DISABLED"
        if "PILOT_ACCOUNT_BLOCKED" in detail:
            return True, "PILOT_FEED_FAILED", "PILOT_ACCOUNT_BLOCKED"
        return False, "PILOT_FEED_FAILED", detail
    if isinstance(
        exc,
        (
            PersistenceQuarantineError,
            ShadowIsolationError,
            StrategyContractError,
            sqlite3.Error,
            TypeError,
            KeyError,
        ),
    ):
        return False, "PILOT_FEED_FAILED", str(exc) or type(exc).__name__
    if isinstance(exc, ValueError):
        detail = str(exc) or "VALUE_ERROR"
        if detail == "INVALID_PILOT_MARK_TIME" or type(exc).__name__ == "S2UnavailableError":
            return True, "PILOT_FEED_FAILED", detail
        return False, "PILOT_FEED_FAILED", detail
    return False, "PILOT_FEED_FAILED", str(exc) or type(exc).__name__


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


class BurnInRunner:
    def __init__(
        self,
        feed,
        runtime,
        notifier,
        *,
        max_catchup_slots=12,
        poll_buffer_sec=20,
        catchup_mode: str = "bounded_chunked",
        backoff_initial_sec: float = 1.0,
        backoff_max_sec: float = 60.0,
        poll_interval_sec: float = 1.0,
        command_poll_interval_sec: float = 1.0,
        critical_receipt_sla_sec: int = 60,
        escalation_sink=None,
        max_escalations_per_item: int = 3,
    ):
        if catchup_mode not in CATCHUP_MODES:
            raise ValueError("INVALID_CATCHUP_MODE")
        if backoff_initial_sec <= 0 or backoff_max_sec < backoff_initial_sec:
            raise ValueError("INVALID_BACKOFF_POLICY")
        if poll_interval_sec <= 0 or command_poll_interval_sec <= 0:
            raise ValueError("INVALID_POLL_INTERVAL")
        if type(critical_receipt_sla_sec) is not int or critical_receipt_sla_sec < 1:
            raise ValueError("INVALID_ESCALATION_SLA")
        if type(max_escalations_per_item) is not int or not 1 <= max_escalations_per_item <= 10:
            raise ValueError("INVALID_ESCALATION_BOUND")
        worker = getattr(runtime, "worker", None)
        if (
            getattr(runtime, "uses_v4_manifests", False)
            and worker is not None
            and getattr(worker, "pilot_enabled", False)
        ):
            raise ExecutionDisabledError("CONFLICTING_LEGACY_PILOT_AND_V4_MANIFEST")
        self.feed, self.runtime, self.notifier = feed, runtime, notifier
        self.max_catchup_slots = max_catchup_slots
        self.buffer_ms = poll_buffer_sec * 1000
        self.catchup_mode = catchup_mode
        self.backoff_initial_sec = float(backoff_initial_sec)
        self.backoff_max_sec = float(backoff_max_sec)
        self.poll_interval_sec = float(poll_interval_sec)
        self.command_poll_interval_sec = float(command_poll_interval_sec)
        self.critical_receipt_sla_sec = critical_receipt_sla_sec
        self.escalation_sink = escalation_sink
        self.max_escalations_per_item = max_escalations_per_item
        self.consecutive_errors = 0
        self.degraded_reason: str | None = None
        self._active_alert: tuple[str, str] | None = None

    @property
    def _is_v4_mode(self) -> bool:
        return bool(getattr(self.runtime, "uses_v4_manifests", False))

    def _active_v4_plugins(self) -> tuple:
        reg = getattr(self.runtime, "manifest_registry", None)
        if reg is not None:
            return reg.all_plugins
        worker = getattr(self.runtime, "worker", None)
        loaded = getattr(worker, "loaded_primary", None) if worker is not None else None
        return (loaded,) if loaded is not None else ()

    def _slot_step_ms(self) -> int:
        """Derive burn-in slot cadence strictly from active V4 manifest(s) or legacy STEP."""
        if not self._is_v4_mode:
            return STEP
        reg = getattr(self.runtime, "manifest_registry", None)
        if reg is not None and reg.primary is not None:
            cadence = reg.primary.manifest.primary_cadence
            return int(INTERVALS[cadence])
        plugins = self._active_v4_plugins()
        if plugins:
            cadence = plugins[0].manifest.primary_cadence
            return int(INTERVALS[cadence])
        return int(INTERVALS["1h"])

    def _v4_notification_strategy_ids(self) -> tuple[str, ...]:
        reg = getattr(self.runtime, "manifest_registry", None)
        if reg is not None:
            if reg.primary is not None:
                return (reg.primary.strategy_id,)
            if reg.shadow:
                return tuple(item.strategy_id for item in reg.shadow)
        worker = getattr(self.runtime, "worker", None)
        loaded = getattr(worker, "loaded_primary", None) if worker is not None else None
        return (loaded.strategy_id,) if loaded is not None else ()

    def _read_v4_shadow_last_slot_ms(self) -> int | None:
        try:
            with source(self.runtime.config, "prospective_scorecard") as db:
                if not sqlite_table_exists(db, PORTFOLIO_SHADOW_CYCLES_TABLE):
                    return None
                row = db.execute(
                    f"SELECT max(bar_cutoff_ms) AS max_cutoff FROM {PORTFOLIO_SHADOW_CYCLES_TABLE}"
                ).fetchone()
                if row is not None and row["max_cutoff"] is not None:
                    return int(row["max_cutoff"])
        except READ_ERRORS:
            return None
        return None

    def _last_committed_slot_ms(self) -> int | None:
        worker = getattr(self.runtime, "worker", None)
        if self._is_v4_mode:
            if worker is not None and getattr(worker, "portfolio_enabled", False):
                return worker.portfolio_cursor_ms
            return self._read_v4_shadow_last_slot_ms()
        if worker is not None and getattr(worker, "pilot", None) is not None:
            return worker.pilot.last_ms
        return None

    def _alert_key(self, severity, code, dedupe_key, **kwargs):
        return self.notifier.notify(
            Notification(
                severity,
                dedupe_key,
                1,
                self.feed.clock() + self._slot_step_ms(),
                code,
                **kwargs,
            )
        )

    def _alert(self, severity, code, slot, **kwargs):
        return self._alert_key(severity, code, f"{code}:{slot}", **kwargs)

    def _emit_deduped_critical(self, code: str, anchor_slot: int) -> str | None:
        if self._active_alert is not None and self._active_alert[0] == code:
            dedupe_key = self._active_alert[1]
        else:
            dedupe_key = f"{code}:{anchor_slot}"
            self._active_alert = (code, dedupe_key)
        return self._alert_key(Severity.CRITICAL, code, dedupe_key)

    def _read_committed_entry_intents(self, slot_ms: int) -> list[dict]:
        """Read committed live notification intents strictly read-only from active lane."""
        if self._is_v4_mode:
            target_ids = self._v4_notification_strategy_ids()
            if not target_ids:
                return []
            placeholders = ",".join("?" for _ in target_ids)
            try:
                with source(self.runtime.config, "prospective_scorecard") as db:
                    if not sqlite_table_exists(db, PORTFOLIO_SHADOW_CYCLES_TABLE):
                        return []
                    rows = db.execute(
                        f"""SELECT observation_id, strategy_id, target_weights_json
                            FROM {PORTFOLIO_SHADOW_CYCLES_TABLE}
                            WHERE strategy_id IN ({placeholders}) AND bar_cutoff_ms=?
                            ORDER BY strategy_id ASC, observation_id ASC""",
                        (*target_ids, int(slot_ms)),
                    ).fetchall()
                intents: list[dict] = []
                for row in rows:
                    weights = json.loads(row["target_weights_json"])
                    if not isinstance(weights, dict):
                        continue
                    for sym, raw_w in sorted(weights.items()):
                        w = Decimal(str(raw_w))
                        if w == 0:
                            continue
                        intents.append(
                            {
                                "observation_id": f"{row['observation_id']}:{sym}",
                                "revision": 1,
                                "episode_id": f"{row['strategy_id']}:{sym}:{int(slot_ms)}",
                                "symbol": sym,
                                "direction": "LONG" if w > 0 else "SHORT",
                            }
                        )
                return intents
            except (READ_ERRORS, ValueError, TypeError):
                return []

        try:
            with source(self.runtime.config, "prospective_scorecard") as db:
                if not sqlite_table_exists(db, SHADOW_OBSERVATIONS_TABLE):
                    return []
                rows = db.execute(
                    f"""SELECT observation_id, revision, episode_id, symbol, direction
                        FROM {SHADOW_OBSERVATIONS_TABLE}
                        WHERE strategy_id=? AND bar_cutoff_ms=? AND decision_kind='ENTRY_INTENT'
                        ORDER BY symbol ASC, observation_id ASC""",
                    (PRIMARY, int(slot_ms)),
                ).fetchall()
            return [dict(row) for row in rows if row["direction"] in ("LONG", "SHORT")]
        except READ_ERRORS:
            return []

    def _stage_live_notifications(
        self,
        store,
        observations,
        *,
        slot: int,
        expiry_ms: int,
        stage_now: int,
    ) -> None:
        if not self._is_v4_mode:
            for observation in observations[PRIMARY]:
                if observation.decision_kind == "ENTRY_INTENT":
                    store.stage_notification_outbox(
                        dedupe_key=observation.observation_id,
                        revision=observation.revision,
                        slot_ms=slot,
                        expiry_ms=expiry_ms,
                        episode_id=observation.episode_id,
                        symbol=observation.symbol,
                        direction=observation.direction,
                        now_ms=stage_now,
                    )
            return

        if not isinstance(observations, dict):
            return
        for sid in self._v4_notification_strategy_ids():
            rec = observations.get(sid)
            if rec is None:
                continue
            weights = getattr(rec, "target_weights", None)
            if not isinstance(weights, dict) and not hasattr(weights, "items"):
                continue
            for sym, raw_w in sorted(weights.items()):
                w = Decimal(str(raw_w))
                if w == 0:
                    continue
                store.stage_notification_outbox(
                    dedupe_key=f"{rec.observation_id}:{sym}",
                    revision=1,
                    slot_ms=slot,
                    expiry_ms=expiry_ms,
                    episode_id=f"{rec.strategy_id}:{sym}:{slot}",
                    symbol=sym,
                    direction="LONG" if w > 0 else "SHORT",
                    now_ms=stage_now,
                )

    def reconcile_pending_notifications(self) -> list[dict]:
        """Recover crash-interrupted live notifications idempotently without duplicate pushes."""
        store = self.notifier.store
        now_ms = self.feed.clock()
        committed_last_ms = self._last_committed_slot_ms()
        for inflight in store.list_inflight_live_slots():
            slot_ms = inflight["slot_ms"]
            if committed_last_ms is not None and committed_last_ms >= slot_ms:
                for row in self._read_committed_entry_intents(slot_ms):
                    store.stage_notification_outbox(
                        dedupe_key=row["observation_id"],
                        revision=int(row["revision"]),
                        slot_ms=slot_ms,
                        expiry_ms=inflight["expiry_ms"],
                        episode_id=row["episode_id"],
                        symbol=row["symbol"],
                        direction=row["direction"],
                        now_ms=now_ms,
                    )
                store.mark_live_slot_reconciled(slot_ms, now_ms)

        results = []
        for entry in store.list_notification_outbox(status="PENDING"):
            notif = Notification(
                Severity.OPPORTUNITY,
                entry["dedupe_key"],
                entry["revision"],
                entry["expiry_ms"],
                "OPPORTUNITY",
                entry["episode_id"],
                entry["symbol"],
                entry["direction"],
            )
            outcome = self.notifier.notify(notif)
            status_map = {
                "PROVIDER_ACK": "DELIVERED",
                "ATTEMPTED": "ATTEMPTED",
                "EXPIRED": "EXPIRED",
                "DEDUPLICATED": "DEDUPLICATED",
                "SUPERSEDED": "DEDUPLICATED",
            }
            new_status = status_map.get(outcome, "ATTEMPTED")
            store.update_notification_outbox_status(
                entry["dedupe_key"],
                entry["revision"],
                status=new_status,
                last_result=outcome,
                now_ms=self.feed.clock(),
            )
            results.append(
                {
                    "dedupe_key": entry["dedupe_key"],
                    "revision": entry["revision"],
                    "status": new_status,
                    "result": outcome,
                }
            )
        return results

    def evaluate_missed_receipt_escalations(self) -> dict | None:
        """Detect missed DEVICE_RECEIPT notifications and record/emit bounded escalations."""
        now = self.feed.clock()
        if type(now) is not int or now <= 0:
            return None
        try:
            return evaluate_missed_receipts(
                self.notifier.store,
                now,
                critical_receipt_sla_sec=self.critical_receipt_sla_sec,
                escalation_sink=self.escalation_sink,
                max_escalations_per_item=self.max_escalations_per_item,
            )
        except (OSError, sqlite3.Error, ValueError):
            return None

    def _sleep_and_poll_commands(self, duration_sec: float, sleep_fn) -> None:
        remaining = float(duration_sec)
        worker = getattr(self.runtime, "worker", None)
        while remaining > 0:
            step = min(remaining, self.command_poll_interval_sec)
            sleep_fn(step)
            remaining -= step
            if worker is not None:
                worker.poll_terminal_commands(self.notifier.store)

    def poll(self):
        worker = getattr(self.runtime, "worker", None)
        store = self.notifier.store
        latest: int | None = None
        offset_ms: int | None = None
        width_ms: int | None = None
        step_ms = self._slot_step_ms()
        try:
            if (
                self._is_v4_mode
                and worker is not None
                and getattr(worker, "pilot_enabled", False)
            ):
                raise ExecutionDisabledError("CONFLICTING_LEGACY_PILOT_AND_V4_MANIFEST")
            if worker is not None:
                worker.poll_terminal_commands(store)
            if (
                self._is_v4_mode
                and hasattr(self.runtime, "has_manifest_config_changed")
                and self.runtime.has_manifest_config_changed()
            ):
                self.runtime.reload_manifests()
                step_ms = self._slot_step_ms()
            self.reconcile_pending_notifications()
            self.evaluate_missed_receipt_escalations()
            vt = self.feed.sync_venue_time()
            offset_ms, width_ms = self.feed.venue_clock_telemetry(vt)
            latest = (vt.lower_ms - self.buffer_ms) // step_ms * step_ms
            last = self._last_committed_slot_ms()
            if last is not None and latest < last:
                raise FeedGap("PILOT_CLOCK_REGRESSED")
            if last is not None and latest == last:
                self.consecutive_errors = 0
                self.degraded_reason = None
                self._active_alert = None
                return store.upsert_burnin_telemetry(
                    updated_ms=self.feed.clock(),
                    last_slot_ms=last,
                    latest_venue_slot_ms=latest,
                    cursor_lag_slots=0,
                    venue_clock_offset_ms=offset_ms,
                    venue_bracket_width_ms=width_ms,
                    consecutive_errors=0,
                    degraded_reason=None,
                    catchup_mode=self.catchup_mode,
                    max_catchup_slots=self.max_catchup_slots,
                )

            start = latest if last is None else last + step_ms
            pending_slots = (latest - start) // step_ms + 1
            if pending_slots > self.max_catchup_slots:
                if self.catchup_mode == "strict":
                    raise FeedGap("PILOT_CATCHUP_LIMIT")
                self._emit_deduped_critical("PILOT_FEED_GAP", latest)
                batch_end = start + (self.max_catchup_slots - 1) * step_ms
            else:
                batch_end = latest

            summary = None
            for slot in range(start, batch_end + 1, step_ms):
                is_live = slot == latest
                self.feed.check_holdout_warmup_boundary(slot)
                self.feed.ensure_filters()
                frame, marks, funding = self.feed.build_slot(slot, latest=is_live, venue_time=vt)
                self.feed.ensure_filters()
                if self._is_v4_mode:
                    if (
                        worker is not None
                        and getattr(worker, "portfolio_enabled", False)
                        and worker.portfolio_cursor_ms is None
                    ):
                        worker.initialize_portfolio_cursor(slot - step_ms)
                elif (
                    worker is not None
                    and getattr(worker, "pilot", None) is not None
                    and worker.pilot.last_ms is None
                ):
                    worker.initialize_pilot_cursor(slot - STEP)
                expiry_ms = None
                if is_live:
                    now_before = self.feed.clock()
                    expiry_ms = (
                        slot + step_ms
                        if now_before < slot + step_ms
                        else now_before + max(1_000, self.buffer_ms)
                    )
                    store.record_live_slot_inflight(slot, expiry_ms, now_before)
                observations = self.runtime.run_cycle(frame, marks=marks, funding=funding)
                if is_live:
                    stage_now = self.feed.clock()
                    assert expiry_ms is not None
                    self._stage_live_notifications(
                        store,
                        observations,
                        slot=slot,
                        expiry_ms=expiry_ms,
                        stage_now=stage_now,
                    )
                    store.mark_live_slot_reconciled(slot, stage_now)
                    self.reconcile_pending_notifications()

                venue_now_fn = getattr(self.feed, "venue_now", None)
                post_vt = venue_now_fn() if callable(venue_now_fn) else vt
                post_offset, post_width = self.feed.venue_clock_telemetry(post_vt)
                post_upper = getattr(post_vt, "upper_ms", post_vt.lower_ms)
                completed_ms = (post_vt.lower_ms + post_upper) // 2
                remaining_lag = max(0, (latest - slot) // step_ms)
                self.consecutive_errors = 0
                self.degraded_reason = "PILOT_CATCHUP_BACKFILL" if remaining_lag > 0 else None
                if remaining_lag == 0:
                    self._active_alert = None
                telemetry_kwargs = {
                    "updated_ms": self.feed.clock(),
                    "last_slot_ms": slot,
                    "latest_venue_slot_ms": latest,
                    "cursor_lag_slots": remaining_lag,
                    "venue_clock_offset_ms": post_offset,
                    "venue_bracket_width_ms": post_width,
                    "consecutive_errors": 0,
                    "degraded_reason": self.degraded_reason,
                    "last_slot_mode": "LIVE" if is_live else "BACKFILL",
                    "increment_live": is_live,
                    "increment_backfill": not is_live,
                    "catchup_mode": self.catchup_mode,
                    "max_catchup_slots": self.max_catchup_slots,
                }
                if is_live:
                    telemetry_kwargs["last_live_slot_ms"] = slot
                    telemetry_kwargs["last_live_completed_ms"] = completed_ms
                    telemetry_kwargs["last_live_latency_ms"] = max(0, completed_ms - slot)
                else:
                    telemetry_kwargs["last_backfill_slot_ms"] = slot
                summary = store.upsert_burnin_telemetry(**telemetry_kwargs)
                if worker is not None:
                    worker.poll_terminal_commands(store)
            return summary
        except Exception as exc:
            _is_transient, code, reason = classify_poll_error(exc)
            self.consecutive_errors += 1
            self.degraded_reason = reason
            alert_slot = (
                latest
                if latest is not None
                else (self.feed.clock() - self.buffer_ms) // step_ms * step_ms
            )
            try:
                self._emit_deduped_critical(code, alert_slot)
            except (RuntimeError, OSError, sqlite3.Error, ValueError):
                pass
            try:
                last_slot = self._last_committed_slot_ms()
                telemetry_kwargs = {
                    "updated_ms": self.feed.clock(),
                    "last_slot_ms": last_slot,
                    "consecutive_errors": self.consecutive_errors,
                    "degraded_reason": reason,
                    "catchup_mode": self.catchup_mode,
                    "max_catchup_slots": self.max_catchup_slots,
                }
                if latest is not None:
                    telemetry_kwargs["latest_venue_slot_ms"] = latest
                    if last_slot is not None:
                        telemetry_kwargs["cursor_lag_slots"] = max(
                            0, (latest - last_slot) // step_ms
                        )
                if offset_ms is not None:
                    telemetry_kwargs["venue_clock_offset_ms"] = offset_ms
                if width_ms is not None:
                    telemetry_kwargs["venue_bracket_width_ms"] = width_ms
                store.upsert_burnin_telemetry(**telemetry_kwargs)
            except (OSError, sqlite3.Error):
                pass
            try:
                if worker is not None:
                    worker.poll_terminal_commands(store)
            except (OSError, sqlite3.Error):
                pass
            self.evaluate_missed_receipt_escalations()
            raise

    def run_loop(self, *, sleep=None, max_iterations: int | None = None) -> int:
        """Run burn-in polling continuously with bounded backoff and responsive command polling."""
        sleep_fn = self.feed.sleep if sleep is None else sleep
        iterations = 0
        backoff_sec = 0.0
        while max_iterations is None or iterations < max_iterations:
            iterations += 1
            try:
                summary = self.poll()
                backoff_sec = 0.0
                if max_iterations is not None and iterations >= max_iterations:
                    break
                if summary is not None and (summary.get("cursor_lag_slots") or 0) > 0:
                    self._sleep_and_poll_commands(self.poll_interval_sec, sleep_fn)
                else:
                    self._sleep_and_poll_commands(self.poll_interval_sec, sleep_fn)
            except Exception as exc:
                is_transient, _code, _reason = classify_poll_error(exc)
                if not is_transient:
                    raise
                backoff_sec = (
                    self.backoff_initial_sec
                    if backoff_sec <= 0
                    else min(self.backoff_max_sec, backoff_sec * 2.0)
                )
                if max_iterations is not None and iterations >= max_iterations:
                    break
                self._sleep_and_poll_commands(backoff_sec, sleep_fn)
        return iterations


def create_pilot_feed(feed_version: str = "v1", **kwargs):
    """Instantiate either legacy BinancePilotFeed ('v1') or ABI-V4 MarketFeedV2 ('v2')."""
    if feed_version == "v1":
        return BinancePilotFeed(**kwargs)
    if feed_version == "v2":
        from .market_feed_v2 import MarketFeedV2

        return MarketFeedV2(**kwargs)
    raise ValueError(f"UNSUPPORTED_FEED_VERSION:{feed_version}")


def main(
    argv=None,
    *,
    transport=None,
    ntfy_transport=None,
    clock=now_ms,
    sampler=None,
    sleep=time.sleep,
):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-root", type=Path, required=True)
    parser.add_argument("--trade-mode", choices=("DISABLED", "SIMULATION"), default="DISABLED")
    run = parser.add_mutually_exclusive_group(required=True)
    run.add_argument("--once", action="store_true")
    run.add_argument("--loop", action="store_true")
    parser.add_argument("--max-catchup-slots", type=int, default=12)
    parser.add_argument("--catchup-mode", choices=CATCHUP_MODES, default="bounded_chunked")
    parser.add_argument("--poll-buffer-sec", type=int, default=20)
    parser.add_argument("--exchange-info-refresh-sec", type=int, default=900)
    parser.add_argument("--backoff-initial-sec", type=float, default=1.0)
    parser.add_argument("--backoff-max-sec", type=float, default=60.0)
    parser.add_argument("--poll-interval-sec", type=float, default=1.0)
    parser.add_argument(
        "--allow-holdout-warmup",
        action="store_true",
        help="Explicit post-S3-reveal opt-in allowing warmup windows overlapping sealed Holdout",
    )
    parser.add_argument("--proxy", default=None, help="Optional explicit HTTP/HTTPS/SOCKS5 proxy URL")
    parser.add_argument(
        "--feed-version",
        choices=FEED_VERSIONS,
        default="v1",
        help="Public feed implementation ('v1' legacy Pilot feed or 'v2' ABI-V4 market_feed_v2)",
    )
    parser.add_argument(
        "--manifest-config",
        type=Path,
        default=None,
        help="Optional explicit path to ABI-V4 active_manifests.json registry",
    )
    add_ntfy_cli_args(parser)
    args = parser.parse_args(argv)
    if args.trade_mode != "SIMULATION":
        parser.error("Pilot burn-in requires explicit --trade-mode SIMULATION")
    if not 0 <= args.poll_buffer_sec < STEP // 1000:
        parser.error("--poll-buffer-sec must be in [0, 300)")
    if min(args.max_catchup_slots, args.exchange_info_refresh_sec) < 1:
        parser.error("Catch-up and refresh settings must be positive")
    if (
        args.backoff_initial_sec <= 0
        or args.backoff_max_sec < args.backoff_initial_sec
        or args.poll_interval_sec <= 0
    ):
        parser.error("Backoff and poll interval settings must be positive")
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
        store = TerminalStore(config.terminal_db)
        attach = getattr(adapter, "attach_registry", None)
        if callable(attach):
            attach(PushInstallationRegistry(store))
        notifier = PushNotifier(store, adapter, clock)
        has_v4_manifests = (
            args.manifest_config is not None
            or (config.state_root / ACTIVE_MANIFESTS_RELPATH).is_file()
        )
        if args.feed_version == "v1" and has_v4_manifests:
            raise ExecutionDisabledError("CONFLICTING_LEGACY_PILOT_AND_V4_MANIFEST")
        if args.feed_version == "v2" and not has_v4_manifests:
            raise ExecutionDisabledError("V2_FEED_REQUIRES_V4_MANIFESTS")

        if args.feed_version == "v2":
            registry = resolve_manifest_registry(config, args.manifest_config)
            if registry is None or not registry.all_plugins:
                raise ExecutionDisabledError("V2_FEED_REQUIRES_V4_MANIFESTS")
            active_symbols = (
                registry.primary.symbols
                if registry.primary is not None
                else registry.all_plugins[0].symbols
            )
            feed = create_pilot_feed(
                "v2",
                state_root=config.state_root,
                symbols=active_symbols,
                include_4h=True,
                transport=transport,
                proxy=proxy,
                refresh_ms=args.exchange_info_refresh_sec * 1000,
                clock=clock,
                sampler=sampler,
                sleep=sleep,
                allow_holdout_warmup=args.allow_holdout_warmup,
            )
        else:
            feed = BinancePilotFeed(
                transport=transport,
                proxy=proxy,
                refresh_ms=args.exchange_info_refresh_sec * 1000,
                clock=clock,
                sampler=sampler,
                sleep=sleep,
                allow_holdout_warmup=args.allow_holdout_warmup,
            )
        with feed.client:
            if args.feed_version == "v2":
                worker = ExecutionWorker(
                    config,
                    now=clock,
                    notifier=notifier,
                    manifest_config=args.manifest_config,
                    filter_resolver=feed.resolve_filter,
                )
                runtime = PilotRuntime(
                    config,
                    worker,
                    filter_resolver=feed.resolve_filter,
                    manifest_config=args.manifest_config,
                )
            else:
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
                catchup_mode=args.catchup_mode,
                backoff_initial_sec=args.backoff_initial_sec,
                backoff_max_sec=args.backoff_max_sec,
                poll_interval_sec=args.poll_interval_sec,
                escalation_sink=StderrEscalationSink(),
            )
            runner._alert(Severity.INFO, "PILOT_BURNIN_STARTED", clock())
            try:
                if args.once:
                    runner.poll()
                    return
                runner.run_loop(sleep=sleep)
            except KeyboardInterrupt:
                return


if __name__ == "__main__":
    main()
