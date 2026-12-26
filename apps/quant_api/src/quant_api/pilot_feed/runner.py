"""Single-writer burn-in polling loop, catchup scheduler, and notification outbox reconciliation."""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

from quant_core.execution_kernel import ExecutionDisabledError
from quant_core.pilot1 import PRIMARY, STEP
from quant_core.shadow_v2 import PORTFOLIO_SHADOW_CYCLES_TABLE, SHADOW_OBSERVATIONS_TABLE
from quant_transport.routes import INTERVALS
from quant_transport.sqlite_util import sqlite_table_exists

from ..push.escalation import evaluate_missed_receipts
from ..push.notifier import Notification, Severity
from ..readers import READ_ERRORS, source
from .errors import CATCHUP_MODES, FeedGap, classify_poll_error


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
                # P1 catalog configs NEVER auto-hot-reload ACTIVE rosters mid-flight;
                # refresh shadow lane only and leave reload_required=True until restart/upgrade.
                cfg_path = getattr(self.runtime, "_manifest_config_path", None)
                is_catalog_cfg = False
                if cfg_path is not None and cfg_path.is_file():
                    try:
                        is_catalog_cfg = "catalog" in json.loads(cfg_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        is_catalog_cfg = False
                if is_catalog_cfg and hasattr(self.runtime, "reload_shadow_only"):
                    self.runtime.reload_shadow_only()
                else:
                    self.runtime.reload_manifests()
                step_ms = self._slot_step_ms()
            self.reconcile_pending_notifications()
            self.evaluate_missed_receipt_escalations()
            if (
                not getattr(worker, "pilot_enabled", False)
                and not self._active_v4_plugins()
            ):
                self.consecutive_errors = 0
                self.degraded_reason = None
                self._active_alert = None
                return store.upsert_burnin_telemetry(
                    updated_ms=self.feed.clock(),
                    last_slot_ms=self._last_committed_slot_ms(),
                    cursor_lag_slots=0,
                    consecutive_errors=0,
                    degraded_reason=None,
                    catchup_mode=self.catchup_mode,
                    max_catchup_slots=self.max_catchup_slots,
                )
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
