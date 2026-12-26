"""ExecutionWorker runtime core, state persistence, quarantine barrier, and CLI entrypoint."""

from __future__ import annotations

import argparse
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

from quant_core.automation_policy import (
    AutomationPolicy,
    DailyLossTier,
    evaluate_utc_daily_loss,
)
from quant_core.execution_kernel import (
    NS_PER_MS,
    PINNED_PROXY_TERMINAL_FILTERS,
    TERMINAL_ORDER_STATES,
    ZERO,
    AccountState,
    EffectiveFilterSpec,
    ExecutionDisabledError,
    ExecutionSafetyEngine,
    ExecutionSinkKind,
    ObservedAccountSnapshot,
    OrderState,
    RecoveryResult,
    RiskLockKind,
    SafetyEngineConfig,
    parse_decimal,
)
from quant_core.manifest import ManifestStore
from quant_core.manifest_loader import (
    HOLD_STRATEGY_IDS,
    LoadedPortfolioPlugin,
    ManifestLoadError,
    ManifestRegistry,
)
from quant_core.pilot1 import CHALLENGER, COMBINED_CAP, LEVERAGE, PRIMARY, SLEEVE_CAP, SYNC
from quant_core.pilot1_simulation import PilotSimulation
from quant_core.plugins.composite import CompositePortfolioPlugin
from quant_core.portfolio_rebalancer import (
    DEFAULT_REBALANCE_IMPACT_BPS,
    REBALANCER_CHECKPOINT_KIND,
    PortfolioRebalancer,
    RebalanceCycleResult,
    build_portfolio_safety_config,
)
from quant_core.portfolio_v2 import CandidateManifestV2
from quant_core.shadow_v2 import ShadowIsolationError
from quant_core.strategy_contracts import HOUR_MS, StrategyContractError
from quant_transport.binance_usdm_live import BinanceUsdmLiveAdapter
from quant_transport.trade_fixture import FixtureExchange
from quant_transport.trade_routes import TradeMode

from ..config import Config
from ..execution_store import ExecutionReader, ExecutionStore
from ..pilot1 import ACTIVE_MANIFESTS_RELPATH
from ..push.notifier import Notification, PushNotifier, Severity
from ..push.ntfy import (
    add_ntfy_cli_args,
    ntfy_config_kwargs_from_args,
    resolve_cli_push_adapter,
)
from ..schemas import amount
from ..terminal_store import TerminalStore
from .commands import (
    attach_protective_stop_locked,
    cmd_arm_kill_switch,
    cmd_cancel,
    cmd_confirm,
    cmd_disarm_kill_switch,
    cmd_flatten,
    cmd_reconcile,
    cmd_snooze,
    cmd_strategy_set_mode,
    cmd_tweak,
    execute_command,
    poll_terminal_commands,
)
from .legacy_pilot1 import build_legacy_pilot, initialize_pilot_cursor, run_pilot_cycle
from .live_supervisor import LiveExecutionSupervisor
from .models import (
    _DEFAULT_FILL_MARKS,
    DEFAULT_INITIAL_CASH,
    PersistenceQuarantineError,
    StageBWorkerConfig,
    _is_hold_strategy,
)
from .portfolio_driver import (
    build_portfolio_rebalancer,
    initialize_portfolio_cursor,
    load_initial_portfolio_manifests,
    reload_manifests,
    run_portfolio_cycle,
)
from .reconcile import (
    bootstrap_or_recover,
    build_observed_snapshot,
    clear_manual_halt,
    collect_post_flatten_verification_locked,
    flatten_all_positions_detail_locked,
    flatten_fixture_positions_locked,
)
from .warmup import (
    FEATURE_CACHE_DB,
    WarmupInsufficientError,
    hydrate_active_plugin_warmup,
    latest_cached_cutoff_ms,
    plugin_needs_warmup,
)


class ExecutionWorker:
    """Single writer. The terminal command path remains simulation-only."""

    def __init__(
        self,
        config: Config | StageBWorkerConfig,
        *,
        now: Callable[[], int] | None = None,
        notifier: PushNotifier | None = None,
        fixture: FixtureExchange | None = None,
        live_adapter: BinanceUsdmLiveAdapter | None = None,
        policy: AutomationPolicy | None = None,
        initial_cash: Decimal = DEFAULT_INITIAL_CASH,
        filters: Mapping[str, EffectiveFilterSpec] | None = None,
        auto_bootstrap: bool = True,
        pilot_strategy_id: str | None = None,
        filter_resolver: Callable[[str, int], EffectiveFilterSpec | None] | None = None,
        primary_manifest: (
            Path | str | Mapping[str, Any] | CandidateManifestV2 | LoadedPortfolioPlugin | None
        ) = None,
        primary_plugin_path: Path | str | None = None,
        manifest_config: Path | str | Mapping[str, Any] | ManifestRegistry | None = None,
        rebalance_impact_bps: Decimal = DEFAULT_REBALANCE_IMPACT_BPS,
    ) -> None:
        self.live: LiveExecutionSupervisor | None = None
        if isinstance(config, StageBWorkerConfig) or live_adapter is not None:
            if (
                type(config) is not StageBWorkerConfig
                or config.trade_mode is not TradeMode.LIVE_OWNER_CONFIRMED
                or type(live_adapter) is not BinanceUsdmLiveAdapter
                or fixture is not None
                or not filters
                or not auto_bootstrap
                or not 0 < initial_cash <= live_adapter.caps.principal_usdt
            ):
                raise ExecutionDisabledError("EXPLICIT_ISOLATED_STAGE_B_REQUIRED")
            self.live = LiveExecutionSupervisor(self, live_adapter)
            now = live_adapter.local_ms
        elif config.trade_mode == TradeMode.LIVE_OWNER_CONFIRMED.value:
            raise ExecutionDisabledError("LIVE_OWNER_CONFIRMED is blocked in API Config")
        if pilot_strategy_id is not None and (
            primary_manifest is not None
            or manifest_config is not None
            or (not self.live and (config.state_root / ACTIVE_MANIFESTS_RELPATH).is_file())
        ):
            raise ExecutionDisabledError("CONFLICTING_LEGACY_PILOT_AND_V4_MANIFEST")
        if pilot_strategy_id is not None:
            if _is_hold_strategy(pilot_strategy_id):
                raise ManifestLoadError("STRATEGY_ON_HOLD", pilot_strategy_id)
            if pilot_strategy_id != PRIMARY:
                raise ShadowIsolationError("SHADOW_ONLY_BLOCKED_FROM_LAYER3", pilot_strategy_id)
            if config.trade_mode != TradeMode.SIMULATION.value:
                raise ExecutionDisabledError("PILOT_REQUIRES_SIMULATION")

        self.manifest_registry: ManifestRegistry | None = None
        self.loaded_primary: LoadedPortfolioPlugin | None = None
        self._portfolio_cursor_ms: int | None = None
        self._single_strategy_mode: str = "ACTIVE"
        self._hydrated_single_spec: str | None = None
        self._rebalance_impact_bps = parse_decimal(
            rebalance_impact_bps, name="rebalance_impact_bps"
        )
        if not self.live and pilot_strategy_id is None:
            self.manifest_registry, self.loaded_primary = load_initial_portfolio_manifests(
                config,
                primary_manifest=primary_manifest,
                primary_plugin_path=primary_plugin_path,
                manifest_config=manifest_config,
            )
        self._loaded_active_config_version: int | None = (
            int(self.manifest_registry.metadata["active_config_version"])
            if (
                self.manifest_registry is not None
                and isinstance(self.manifest_registry.metadata.get("active_config_version"), int)
            )
            else None
        )

        self.config = config
        self.now = now or (lambda: time.time_ns() // 1_000_000)
        self.notifier = notifier
        self.store = ExecutionStore(config.execution_db)
        reader = ExecutionReader(config.execution_db)
        if self.live:
            saved = reader.read_worker_state()
            if saved and saved["trade_mode"] != config.trade_mode:
                raise ExecutionDisabledError("STAGE_B_REQUIRES_ISOLATED_LEDGER")
            if saved:
                self.live.restore_exposure(saved["positions"])
        checkpoint = reader.pilot_checkpoint()
        self.pilot_enabled = pilot_strategy_id == PRIMARY
        self.portfolio_enabled = self.loaded_primary is not None
        if checkpoint:
            if checkpoint.get("kind") == REBALANCER_CHECKPOINT_KIND:
                if self.pilot_enabled:
                    raise ExecutionDisabledError("CONFLICTING_LEGACY_PILOT_AND_V4_MANIFEST")
                if not self.portfolio_enabled and self.manifest_registry is None:
                    raise ExecutionDisabledError("PORTFOLIO_CHECKPOINT_REQUIRES_MANIFEST_WORKER")
            elif self.portfolio_enabled or self.manifest_registry is not None:
                raise ExecutionDisabledError("CONFLICTING_LEGACY_PILOT_AND_V4_MANIFEST")
            elif not self.pilot_enabled:
                raise ExecutionDisabledError("PILOT_CHECKPOINT_REQUIRES_ISOLATED_P_WORKER")
        self.pilot: PilotSimulation | None = None
        self.rebalancer: PortfolioRebalancer | None = None
        self.filter_resolver = filter_resolver
        if self.pilot_enabled:
            if policy is not None:
                raise ExecutionDisabledError("PILOT_REQUIRES_PINNED_POLICY")
            self.policy = AutomationPolicy(
                strategy_allowlist=(PRIMARY,),
                per_trade_risk_fraction=SYNC,
                max_isolated_leverage=LEVERAGE,
                combined_risk_cap_fraction=COMBINED_CAP,
            )
        elif self.portfolio_enabled:
            assert self.loaded_primary is not None
            self.policy = policy or AutomationPolicy(
                strategy_allowlist=(self.loaded_primary.strategy_id,),
                max_isolated_leverage=max(
                    Decimal("1"),
                    self.loaded_primary.manifest.execution_profile.max_gross_leverage,
                ),
            )
        else:
            self.policy = policy or AutomationPolicy(
                strategy_allowlist=("B2_TREND_SETUP_V1", "MOMENTUM_V2_SIM", PRIMARY),
            )
        self.initial_cash = parse_decimal(initial_cash, name="initial_cash")
        self.filters: dict[str, EffectiveFilterSpec] = dict(
            filters or PINNED_PROXY_TERMINAL_FILTERS
        )
        self.fixture = None if self.live else fixture or FixtureExchange(initial_cash=self.initial_cash)
        self._lock = threading.Lock()
        self._engine = self._build_engine()
        self._kill_switch_armed: bool = False
        self._daily_loss_tier: DailyLossTier = DailyLossTier.D0
        self._daily_loss_used_pct: Decimal = ZERO
        self._order_meta: dict[str, dict[str, Any]] = {}
        self._notif_rev: dict[str, int] = {}
        self._persistence_uncertain: bool = False
        self._quarantined_engine: ExecutionSafetyEngine | None = None
        self._staged_pending_actions: list[dict[str, Any]] = []
        self._staged_execution_lifts: list[dict[str, Any]] = []

        # Strategy metadata lives with the portfolio checkpoint, not the fixed SQLite row.
        self._last_hour_ms: int | None = None
        if self.loaded_primary is not None and checkpoint and (
            checkpoint.get("spec_sha256") == self.loaded_primary.spec_sha256
            and checkpoint.get("artifact_sha256") == self.loaded_primary.artifact_sha256
        ):
            self._last_hour_ms = checkpoint.get("last_hour_ms")
            if self._last_hour_ms is None and self.rebalancer.last_decision_ms is not None:
                self._last_hour_ms = self.rebalancer.last_decision_ms // HOUR_MS * HOUR_MS
            self._hydrated_single_spec = checkpoint.get("hydrated_single_spec")
            self._single_strategy_mode = checkpoint.get("single_strategy_mode", "ACTIVE")
        if self.loaded_primary is not None and self.manifest_registry is not None:
            for child in self.manifest_registry.metadata.get("active_children", ()):
                if child["strategy_id"] == self.loaded_primary.strategy_id:
                    self._single_strategy_mode = child["mode"]

        if self.live or (self.config.trade_mode == TradeMode.SIMULATION.value and auto_bootstrap):
            if (
                self.portfolio_enabled
                and self._loaded_active_config_version is not None
                and self.loaded_primary is not None
                and self.rebalancer is not None
                and (self.config.state_root / FEATURE_CACHE_DB).is_file()
                and plugin_needs_warmup(
                    self.loaded_primary,
                    self.rebalancer.state,
                    hydrated_single_spec=self._hydrated_single_spec,
                )
            ):
                cutoff = latest_cached_cutoff_ms(self.config.state_root, max_ms=self.now())
                if cutoff is not None:
                    hydrated_state, _ = hydrate_active_plugin_warmup(
                        state_root=self.config.state_root,
                        loaded=self.loaded_primary,
                        state=self.rebalancer.state,
                        as_of_ms=cutoff,
                    )
                    self.rebalancer.state = hydrated_state
                    self._last_hour_ms = cutoff
                    if not isinstance(self.loaded_primary.plugin, CompositePortfolioPlugin):
                        self._hydrated_single_spec = self.loaded_primary.spec_sha256
            self._bootstrap_or_recover()
        else:
            self._persist_snapshot()

        self._reload_pending = bool(
            self.manifest_registry is not None
            and self.manifest_registry.metadata.get("reload_required")
            and self._loaded_active_config_version is not None
            and self.config.trade_mode == TradeMode.SIMULATION.value
        )
        if auto_bootstrap:
            self._acknowledge_reload()

    def _acknowledge_reload(self) -> None:
        if not self._reload_pending or self._loaded_active_config_version is None:
            return
        if self.loaded_primary is not None:
            if self.rebalancer is None or plugin_needs_warmup(
                self.loaded_primary,
                self.rebalancer.state,
                hydrated_single_spec=self._hydrated_single_spec,
            ):
                return
            prev_hour = self.now() // HOUR_MS * HOUR_MS - HOUR_MS
            if self._last_hour_ms is not None and self._last_hour_ms < prev_hour:
                return
        store = ManifestStore(self.config.state_root)
        if store.exists():
            store.mark_reloaded(self._loaded_active_config_version)
        self._reload_pending = False

    def _build_engine(self) -> ExecutionSafetyEngine:
        ledger = self.store.load_ledger()
        if (
            self.config.trade_mode == TradeMode.SIMULATION.value
            and self._loaded_active_config_version is not None
            and not self.portfolio_enabled
            and any(ledger.reconstruct_accounting(self.initial_cash).positions.values())
        ):
            raise StrategyContractError(
                "HOT_SWAP_REQUIRES_FLAT_POSITIONS", "cannot retire a portfolio with open positions"
            )
        engine_cfg = SafetyEngineConfig(
            run_id=f"sim-{self.config.build_pin}",
            sink=ExecutionSinkKind.SYNTHETIC_LIVE,
            initial_cash=self.initial_cash,
            strategy_hash="infra20_sim_worker",
            config_hash=self.config.build_pin,
            daily_loss_limit_fraction=self.policy.daily_loss_d1_fraction,
            max_gross_leverage=self.policy.max_isolated_leverage,
            combined_ab_gross_cap_fraction=self.policy.combined_risk_cap_fraction,
        )
        if self.live:
            # The immutable offline kernel permits SYNTHETIC_LIVE only. Keep a separate run ID.
            if any(not e.run_id.startswith("stage-b-") for e in ledger.intent_events):
                raise ExecutionDisabledError("STAGE_B_REQUIRES_ISOLATED_LEDGER")
            engine_cfg = replace(
                engine_cfg,
                run_id=f"stage-b-{self.config.build_pin}",
                strategy_hash="stage_b",
                max_gross_leverage=Decimal(self.live.adapter.caps.max_leverage),
            )
        if self.pilot_enabled:
            engine_cfg = replace(
                engine_cfg,
                sleeve_a_gross_cap_fraction=SLEEVE_CAP,
                max_lot_distortion=Decimal(".75"),
            )
        if self.portfolio_enabled:
            assert self.loaded_primary is not None
            engine_cfg = build_portfolio_safety_config(
                self.loaded_primary.manifest,
                run_id=f"v4-{self.config.build_pin}",
                sink=ExecutionSinkKind.SYNTHETIC_LIVE,
                initial_cash=self.initial_cash,
                config_hash=self.config.build_pin,
                daily_loss_limit_fraction=self.policy.daily_loss_d1_fraction,
            )
        engine = ExecutionSafetyEngine(engine_cfg, ledger=ledger)
        if self.pilot_enabled:
            self.pilot = build_legacy_pilot(self, engine, ledger)
        elif self.portfolio_enabled:
            self.rebalancer = build_portfolio_rebalancer(self, engine, ledger)
        return engine

    def _next_notif_rev(self, dedupe_key: str) -> int:
        rev = self._notif_rev.get(dedupe_key, 0) + 1
        self._notif_rev[dedupe_key] = rev
        return rev

    def _emit_push(
        self,
        *,
        severity: Severity,
        code: str,
        dedupe_key: str,
        ttl_ms: int = 3_600_000,
        episode_id: str | None = None,
        symbol: str | None = None,
        direction: str | None = None,
    ) -> str | None:
        """S1-08: Emit runtime execution/opportunity/guardian events directly to PushNotifier."""
        if self.notifier is None:
            return None
        now_ms = self.now()
        rev = self._next_notif_rev(dedupe_key)
        notif = Notification(
            severity=severity,
            dedupe_key=dedupe_key,
            revision=rev,
            expiry_ms=now_ms + max(1_000, ttl_ms),
            code=code,
            episode_id=episode_id,
            symbol=symbol,
            direction=direction,
        )
        return self.notifier.notify(notif)

    def _now_ns(self) -> int:
        return self.now() * NS_PER_MS

    def _build_observed_snapshot(self, checkpoint_ns: int) -> ObservedAccountSnapshot:
        return build_observed_snapshot(self, checkpoint_ns)

    def _bootstrap_or_recover(
        self,
        *,
        persist: bool = True,
        allow_recovery: bool = False,
        record_portfolio_restart: bool = True,
    ) -> RecoveryResult:
        return bootstrap_or_recover(
            self,
            persist=persist,
            allow_recovery=allow_recovery,
            record_portfolio_restart=record_portfolio_restart,
        )

    def _emit_manual_review_pushes(self, moved: list[dict[str, Any]]) -> None:
        for row in moved:
            self._emit_push(
                severity=Severity.INFO,
                code="MANUAL_REVIEW",
                dedupe_key=f"manual_review_{row['action_id']}",
                episode_id=row["episode_id"],
                symbol=row["symbol"],
                direction=row["direction"],
            )

    def _handle_overdue_pending_actions(self) -> list[dict[str, Any]]:
        moved = self.store.transition_overdue_pending_actions(self.now())
        self._emit_manual_review_pushes(moved)
        return moved

    def _current_marks(self) -> dict[str, Decimal]:
        marks = {} if self.live else dict(_DEFAULT_FILL_MARKS)
        marks.update(self._engine.last_marks)
        return marks

    def _sync_kill_switch_and_daily_loss(self) -> None:
        self._kill_switch_armed = bool(
            "MANUAL_KILL_SWITCH" in self._engine.sticky_halt_reasons
            or RiskLockKind.MANUAL_REDUCE_ONLY.value in self._engine.active_risk_locks
            or self._engine.account_state == AccountState.HALTED
        )
        nav = self._engine.marked_nav(self._current_marks())
        day_start = (
            self._engine.day_start_nav if self._engine.day_start_nav > ZERO else self.initial_cash
        )
        assessment = evaluate_utc_daily_loss(
            day_start_nav=day_start,
            current_nav=nav,
            external_cashflows_today=self._engine.external_cashflows_today,
            policy=self.policy,
        )
        if self.pilot_enabled:
            self._daily_loss_tier = DailyLossTier.D0
            self._daily_loss_used_pct = ZERO
            return
        self._daily_loss_tier = assessment.tier
        if self._engine.daily_loss_triggered and self._daily_loss_tier == DailyLossTier.D0:
            self._daily_loss_tier = DailyLossTier.D1
        self._daily_loss_used_pct = assessment.utilization_pct

    def _build_worker_state_dict(self, now_ms: int) -> dict[str, Any]:
        marks = self._current_marks()
        nav = self._engine.marked_nav(marks)
        positions_list = [
            {
                "symbol": sym,
                "side": "LONG" if qty > ZERO else "SHORT",
                "position_qty": amount(abs(qty)),
                "signed_qty": amount(qty),
                "mark_price": amount(marks.get(sym, ZERO)),
                "stop_price": amount(self._engine.position_stop_px.get(sym)),
                "required_protection_qty": amount(
                    self._engine.required_protection_qty.get(sym, ZERO)
                ),
                "protection_covered_qty": amount(self._engine.confirmed_protection_qty(sym)),
            }
            for sym, qty in sorted(self._engine.positions.items())
            if qty != ZERO
        ]
        if self.live:
            for row in positions_list:
                exposure = self.live.exposure(row["symbol"], now_ms)
                row.update(exposure.as_dict())
                row["protection_covered_qty"] = amount(
                    abs(self._engine.positions[row["symbol"]]) - exposure.unprotected_qty
                )
        locks = [
            {
                "lock_type": name,
                "reason": info.get("reason", ""),
                "detail": info.get("detail", ""),
                "triggered_ns": info.get("triggered_ns"),
            }
            for name, info in sorted(self._engine.active_risk_locks.items())
        ]
        open_orders = [
            {
                "client_order_id": o.client_order_id,
                "intent_id": o.intent_id,
                "symbol": o.symbol,
                "side": "BUY" if o.side == 1 else "SELL",
                "intent_kind": o.intent_kind.value,
                "order_type": o.order_type.value,
                "tif": o.tif.value,
                "state": o.state.value,
                "original_qty": amount(o.original_qty),
                "remaining_qty": amount(o.remaining_qty),
                "filled_qty": amount(o.cumulative_filled_qty),
                "order_px": amount(o.order_px),
                "stop_px": amount(o.stop_px),
                "reduce_only": o.reduce_only,
            }
            for o in sorted(self._engine.orders.values(), key=lambda x: x.client_order_id)
            if o.state
            not in (OrderState.FILLED, OrderState.CANCELED, OrderState.REJECTED, OrderState.EXPIRED)
        ]
        return {
            "trade_mode": self.config.trade_mode,
            "account_state": self._engine.account_state.value,
            "connection_epoch": self._engine.connection_epoch,
            "cash_usdt": amount(self._engine.cash),
            "total_fees_usdt": amount(self._engine.total_fees_usdt),
            "total_funding_usdt": amount(self._engine.total_funding_usdt),
            "day_start_nav_usdt": amount(self._engine.day_start_nav),
            "current_nav_usdt": amount(nav),
            "external_cashflows_total_usdt": amount(self._engine.external_cashflows_total),
            "external_cashflows_today_usdt": amount(self._engine.external_cashflows_today),
            "daily_loss_tier": self._daily_loss_tier.value,
            "daily_loss_used_pct": amount(self._daily_loss_used_pct),
            "daily_loss_limit_pct": amount(self.policy.daily_loss_d1_fraction * Decimal("100")),
            "kill_switch_armed": self._kill_switch_armed,
            "last_utc_day": self._engine.last_utc_day,
            "positions": positions_list,
            "active_risk_locks": locks,
            "sticky_halt_reasons": sorted(self._engine.sticky_halt_reasons),
            "open_orders": open_orders,
            "loaded_active_config_version": self._loaded_active_config_version,
            "single_strategy_mode": self._single_strategy_mode,
            "hydrated_single_spec": self._hydrated_single_spec,
            "child_modes": (
                self.rebalancer.plugin.get_child_modes(self.rebalancer.state)
                if (
                    self.rebalancer is not None
                    and isinstance(self.rebalancer.plugin, CompositePortfolioPlugin)
                )
                else None
            ),
            "heartbeat_ms": now_ms,
            "updated_ms": now_ms,
        }

    def _is_quarantined(self) -> bool:
        return self._persistence_uncertain or self._engine is self._quarantined_engine

    def _assert_not_quarantined(self) -> None:
        if self._is_quarantined():
            raise PersistenceQuarantineError("PERSISTENCE_RECOVERY_REQUIRED")

    def _persist_snapshot(
        self,
        *,
        command_execution: dict[str, Any] | None = None,
        allow_recovery: bool = False,
        transition_overdue_before_ms: int | None = None,
    ) -> list[dict[str, Any]]:
        # Hard quarantine barrier: a failed/mutated engine can NEVER flush to SQLite again;
        # only a freshly rebuilt engine from committed SQLite data may persist on recovery.
        if self._engine is self._quarantined_engine:
            raise PersistenceQuarantineError("QUARANTINED_ENGINE_PERSIST_FORBIDDEN")
        if self._persistence_uncertain and not allow_recovery:
            raise PersistenceQuarantineError("PERSISTENCE_RECOVERY_REQUIRED")

        now_ms = self.now()
        self._sync_kill_switch_and_daily_loss()
        worker_state = self._build_worker_state_dict(now_ms)
        if self.pilot is not None:
            worker_state["pilot"] = self.pilot.checkpoint()
        elif self.rebalancer is not None:
            worker_state["pilot"] = self.rebalancer.checkpoint()
            worker_state["pilot"].update(
                last_hour_ms=self._last_hour_ms,
                loaded_active_config_version=self._loaded_active_config_version,
                single_strategy_mode=self._single_strategy_mode,
                child_modes=worker_state["child_modes"],
                hydrated_single_spec=self._hydrated_single_spec,
            )
        pending_actions = list(self._staged_pending_actions)
        execution_lifts = list(self._staged_execution_lifts)
        try:
            moved_overdue = self.store.commit_atomic(
                ledger=self._engine.ledger,
                worker_state=worker_state,
                command_execution=command_execution,
                pending_actions=pending_actions,
                execution_lifts=execution_lifts,
                transition_overdue_before_ms=transition_overdue_before_ms,
            )
        except Exception:
            self._staged_pending_actions.clear()
            self._staged_execution_lifts.clear()
            self._persistence_uncertain = True
            self._quarantined_engine = self._engine
            self._engine.connection_known = False
            self._engine.unresolved_reconciliation = True
            if self._engine.account_state not in (
                AccountState.HALTED,
                AccountState.RECOVERY_REQUIRED,
            ):
                self._engine._transition_account(
                    AccountState.RECOVERY_REQUIRED,
                    reason="PERSISTENCE_COMMIT_FAILED",
                )
            raise
        self._staged_pending_actions.clear()
        self._staged_execution_lifts.clear()
        if allow_recovery:
            self._persistence_uncertain = False
            self._quarantined_engine = None
        if moved_overdue:
            self._emit_manual_review_pushes(moved_overdue)
        return moved_overdue

    @property
    def persistence_uncertain(self) -> bool:
        return self._persistence_uncertain

    @property
    def engine(self) -> ExecutionSafetyEngine:
        return self._engine

    @property
    def portfolio_cursor_ms(self) -> int | None:
        if self.rebalancer is not None and self.rebalancer.last_decision_ms is not None:
            return self.rebalancer.last_decision_ms
        return self._portfolio_cursor_ms

    def initialize_portfolio_cursor(self, previous_slot_ms: int) -> None:
        initialize_portfolio_cursor(self, previous_slot_ms)

    def _open_exposure_and_orders_locked(self) -> tuple[dict[str, Decimal], list[str]]:
        open_pos = {s: q for s, q in sorted(self._engine.positions.items()) if q != ZERO}
        open_orders = sorted(
            o.client_order_id
            for o in self._engine.orders.values()
            if o.state not in TERMINAL_ORDER_STATES
        )
        return open_pos, open_orders

    def is_flat(self) -> bool:
        with self._lock:
            open_pos, open_orders = self._open_exposure_and_orders_locked()
            return not open_pos and not open_orders

    def reload_manifests(
        self,
        manifest_config: Path | str | Mapping[str, Any] | ManifestRegistry | None = None,
    ) -> ManifestRegistry | None:
        return reload_manifests(self, manifest_config)

    def initialize_pilot_cursor(self, previous_slot_ms: int) -> None:
        initialize_pilot_cursor(self, previous_slot_ms)

    def run_pilot_cycle(self, frame, marks, funding=()):
        return run_pilot_cycle(self, frame, marks, funding)

    def run_portfolio_cycle(
        self,
        frame,
        *,
        marks=None,
        atr_24h=None,
        funding=(),
    ) -> RebalanceCycleResult:
        return run_portfolio_cycle(self, frame, marks=marks, atr_24h=atr_24h, funding=funding)

    def register_pending_opportunity(
        self,
        *,
        action_id: str,
        episode_id: str,
        revision: int,
        symbol: str,
        direction: str,
        expires_ms: int,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Register a pending user action and dispatch S1-08 OPPORTUNITY push."""
        with self._lock:
            self._assert_not_quarantined()
            detail_sid = (detail or {}).get("strategy_id")
            if _is_hold_strategy(detail_sid) or any(
                episode_id.startswith(f"{hid}:") for hid in HOLD_STRATEGY_IDS
            ):
                raise ManifestLoadError("STRATEGY_ON_HOLD", str(detail_sid or episode_id))
            if detail_sid == CHALLENGER or episode_id.startswith(CHALLENGER + ":"):
                raise ShadowIsolationError("SHADOW_ONLY_BLOCKED_FROM_LAYER3", CHALLENGER)
            now_ms = self.now()
            self._staged_pending_actions.append(
                {
                    "action_id": action_id,
                    "episode_id": episode_id,
                    "revision": revision,
                    "symbol": symbol,
                    "direction": direction,
                    "status": "PENDING_USER_ACTION",
                    "expires_ms": expires_ms,
                    "now_ms": now_ms,
                    "detail": detail,
                }
            )
            self._persist_snapshot()
            push_status = self._emit_push(
                severity=Severity.OPPORTUNITY,
                code="OPPORTUNITY",
                dedupe_key=f"opp_{action_id}",
                ttl_ms=max(1_000, expires_ms - now_ms),
                episode_id=episode_id,
                symbol=symbol,
                direction=direction,
            )
            return {
                "action_id": action_id,
                "status": "PENDING_USER_ACTION",
                "push_status": push_status,
            }

    def evaluate_mark_and_daily_loss(
        self,
        marks: Mapping[str, Decimal | str | int],
        *,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        """Update marks, evaluate UTC daily-loss D0/D1/D2, persist RiskStateEvent, and push alert."""
        with self._lock:
            self._assert_not_quarantined()
            t_ms = self.now() if now_ms is None else now_ms
            t_ns = t_ms * NS_PER_MS
            parsed_marks = {k: parse_decimal(v, name=f"mark[{k}]") for k, v in marks.items()}
            self._engine.last_marks.update(parsed_marks)
            self._engine.on_utc_midnight_rollover(new_day_ns=t_ns, marks=parsed_marks)
            nav = self._engine.marked_nav(parsed_marks)
            if self.pilot_enabled:
                self._persist_snapshot()
                return {
                    "tier": "D0",
                    "triggered": False,
                    "flattened_positions": 0,
                    "account_state": self._engine.account_state.value,
                    "daily_loss_used_pct": "0",
                }
            assessment = evaluate_utc_daily_loss(
                day_start_nav=self._engine.day_start_nav,
                current_nav=nav,
                external_cashflows_today=self._engine.external_cashflows_today,
                policy=self.policy,
            )
            ks_codes = self._engine.evaluate_kill_switches(marks=parsed_marks, now_ns=t_ns)
            triggered = bool(ks_codes) or self._engine.daily_loss_triggered
            flattened = 0
            flatten_detail: dict[str, Any] | None = None
            if assessment.tier == DailyLossTier.D2:
                flatten_detail = self._flatten_all_positions_detail_locked(
                    now_ms=t_ms, reason="DAILY_LOSS_D2"
                )
                flattened = (
                    int(flatten_detail["flattened_positions"])
                    if flatten_detail is not None
                    else 0
                )
            self._persist_snapshot()
            if triggered or assessment.tier != DailyLossTier.D0:
                self._emit_push(
                    severity=Severity.CRITICAL,
                    code="DAILY_LOSS_LIMIT",
                    dedupe_key=f"daily_loss_{assessment.tier.value}_{self._engine.last_utc_day or 0}",
                )
            out: dict[str, Any] = {
                "tier": assessment.tier.value,
                "triggered": triggered,
                "flattened_positions": flattened,
                "account_state": self._engine.account_state.value,
                "daily_loss_used_pct": amount(assessment.utilization_pct),
            }
            if flatten_detail is not None:
                out["all_flattened"] = flatten_detail["all_flattened"]
                out["outstanding_positions"] = flatten_detail["outstanding_positions"]
            return out

    def recover_on_restart(self) -> RecoveryResult:
        """Reload persisted ledger from SQLite and execute full 7-step EXEC-08 recovery."""
        with self._lock:
            prev_marks = dict(self._engine.last_marks)
            self._engine = self._build_engine()
            self._engine.last_marks.update(prev_marks)
            return self._bootstrap_or_recover(persist=True, allow_recovery=True)

    def execute_command(
        self,
        *,
        command_id: str,
        idempotency_key: str,
        command_type: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        return execute_command(
            self,
            command_id=command_id,
            idempotency_key=idempotency_key,
            command_type=command_type,
            payload=payload,
        )

    def poll_terminal_commands(
        self,
        terminal_store: TerminalStore,
        *,
        max_commands: int = 50,
        page_size: int = 50,
    ) -> list[dict[str, Any]]:
        return poll_terminal_commands(
            self, terminal_store, max_commands=max_commands, page_size=page_size
        )

    def _cmd_confirm(
        self, *, command_id: str, payload: dict[str, Any], now_ms: int
    ) -> dict[str, Any]:
        return cmd_confirm(self, command_id=command_id, payload=payload, now_ms=now_ms)

    def _attach_protective_stop_locked(
        self,
        *,
        symbol: str,
        entry_side: int,
        qty: Decimal,
        stop_px: Decimal,
        entry_px: Decimal,
        parent_intent_id: str,
        signal_id: str,
        strategy_id: str,
        filter_spec: EffectiveFilterSpec,
        now_ms: int,
    ) -> str | None:
        return attach_protective_stop_locked(
            self,
            symbol=symbol,
            entry_side=entry_side,
            qty=qty,
            stop_px=stop_px,
            entry_px=entry_px,
            parent_intent_id=parent_intent_id,
            signal_id=signal_id,
            strategy_id=strategy_id,
            filter_spec=filter_spec,
            now_ms=now_ms,
        )

    def _cmd_tweak(
        self, *, command_id: str, payload: dict[str, Any], now_ms: int
    ) -> dict[str, Any]:
        return cmd_tweak(self, command_id=command_id, payload=payload, now_ms=now_ms)

    def _cmd_cancel(
        self, *, command_id: str, payload: dict[str, Any], now_ms: int
    ) -> dict[str, Any]:
        return cmd_cancel(self, command_id=command_id, payload=payload, now_ms=now_ms)

    def _cmd_snooze(
        self, *, command_id: str, payload: dict[str, Any], now_ms: int
    ) -> dict[str, Any]:
        return cmd_snooze(self, command_id=command_id, payload=payload, now_ms=now_ms)

    def _collect_post_flatten_verification_locked(
        self,
        *,
        candidate_flattened: Sequence[str],
        partial_exits: Mapping[str, Any] | None = None,
        blocked_symbols: Mapping[str, str] | None = None,
        fault_codes: Sequence[str] = (),
        faults: Sequence[Mapping[str, Any]] = (),
        symbol_statuses: Mapping[str, Any] | None = None,
        pending_cancel_stop_ids: Mapping[str, Sequence[str]] | None = None,
        raw_all_flattened: bool | None = None,
    ) -> dict[str, Any]:
        return collect_post_flatten_verification_locked(
            self,
            candidate_flattened=candidate_flattened,
            partial_exits=partial_exits,
            blocked_symbols=blocked_symbols,
            fault_codes=fault_codes,
            faults=faults,
            symbol_statuses=symbol_statuses,
            pending_cancel_stop_ids=pending_cancel_stop_ids,
            raw_all_flattened=raw_all_flattened,
        )

    def _flatten_all_positions_detail_locked(
        self, *, now_ms: int, reason: str
    ) -> dict[str, Any] | None:
        return flatten_all_positions_detail_locked(self, now_ms=now_ms, reason=reason)

    def _flatten_all_positions_locked(self, *, now_ms: int, reason: str) -> int | None:
        detail = self._flatten_all_positions_detail_locked(now_ms=now_ms, reason=reason)
        if detail is None:
            return None
        return int(detail["flattened_positions"])

    def _flatten_fixture_positions_locked(self, now_ms: int) -> tuple[list[str], dict[str, str]]:
        return flatten_fixture_positions_locked(self, now_ms)

    def _cmd_flatten(
        self, *, command_id: str, payload: dict[str, Any], now_ms: int
    ) -> dict[str, Any]:
        return cmd_flatten(self, command_id=command_id, payload=payload, now_ms=now_ms)

    def _cmd_arm_kill_switch(
        self, *, command_id: str, payload: dict[str, Any], now_ms: int
    ) -> dict[str, Any]:
        return cmd_arm_kill_switch(self, command_id=command_id, payload=payload, now_ms=now_ms)

    def _cmd_disarm_kill_switch(
        self, *, command_id: str, payload: dict[str, Any], now_ms: int
    ) -> dict[str, Any]:
        return cmd_disarm_kill_switch(self, command_id=command_id, payload=payload, now_ms=now_ms)

    def _clear_manual_halt(self, now_ns: int, reason: str, command_id: str) -> None:
        clear_manual_halt(self, now_ns, reason, command_id)

    def hydrate_active_warmup(self, *, as_of_ms: int | None = None) -> dict[str, Any]:
        with self._lock:
            self._assert_not_quarantined()
            if not self.portfolio_enabled or self.loaded_primary is None or self.rebalancer is None:
                raise ExecutionDisabledError("PORTFOLIO_REQUIRES_SIMULATION")
            cutoff = (
                int(as_of_ms)
                if as_of_ms is not None
                else latest_cached_cutoff_ms(self.config.state_root, max_ms=self.now())
            )
            if cutoff is None:
                raise WarmupInsufficientError(
                    "WARMUP_INSUFFICIENT", "local feature cache has no completed bars"
                )
            hydrated, report = hydrate_active_plugin_warmup(
                state_root=self.config.state_root,
                loaded=self.loaded_primary,
                state=self.rebalancer.state,
                as_of_ms=cutoff,
            )
            self.rebalancer.state = hydrated
            if any(row["hydrated"] for row in report.values()):
                self._last_hour_ms = cutoff // HOUR_MS * HOUR_MS
                if not isinstance(self.loaded_primary.plugin, CompositePortfolioPlugin):
                    self._hydrated_single_spec = self.loaded_primary.spec_sha256
            self._persist_snapshot()
            self._acknowledge_reload()
            return report

    def _cmd_strategy_set_mode(
        self, *, command_id: str, payload: dict[str, Any], now_ms: int
    ) -> dict[str, Any]:
        return cmd_strategy_set_mode(self, command_id=command_id, payload=payload, now_ms=now_ms)

    def _cmd_reconcile(
        self, *, command_id: str, payload: dict[str, Any], now_ms: int
    ) -> dict[str, Any]:
        return cmd_reconcile(self, command_id=command_id, payload=payload, now_ms=now_ms)


def build_worker_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="QUANT INFRA-2.0 Simulation Execution Worker")
    parser.add_argument("--state-root", type=Path, required=True)
    parser.add_argument("--trade-mode", default="DISABLED", choices=["DISABLED", "SIMULATION"])
    parser.add_argument("--poll-seconds", type=float, default=1.0)
    parser.add_argument("--manifest-config", type=Path, default=None)
    parser.add_argument("--primary-manifest", type=Path, default=None)
    parser.add_argument("--once", action="store_true")
    add_ntfy_cli_args(parser)
    return parser


def main() -> None:
    args = build_worker_cli_parser().parse_args()
    ntfy_opts = ntfy_config_kwargs_from_args(args)
    config = Config(
        args.state_root,
        trade_mode=args.trade_mode,
        poll_seconds=args.poll_seconds,
        **ntfy_opts,
    )
    term_store = TerminalStore(config.terminal_db)
    push_adapter = resolve_cli_push_adapter(config, token_env=args.ntfy_token_env)
    notifier = PushNotifier(term_store, push_adapter, lambda: time.time_ns() // 1_000_000)
    worker = ExecutionWorker(
        config,
        notifier=notifier,
        manifest_config=args.manifest_config,
        primary_manifest=args.primary_manifest,
    )
    if args.once:
        worker.poll_terminal_commands(term_store)
        return
    while True:
        worker.poll_terminal_commands(term_store)
        time.sleep(config.poll_seconds)
