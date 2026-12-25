"""quant-execution-worker: Execution worker owning execution/trade_execution.sqlite.

Uses the canonical pure-stdlib quant_core.execution_kernel (EXEC-01..EXEC-10),
quant_core.automation_policy (B12), and quant_transport.trade_fixture (FixtureExchange).
Release default stays TRADE_MODE=DISABLED; the Stage B harness is isolated from API and CLI modes.
Wires runtime execution, risk-lock, guardian, and opportunity events directly into PushNotifier (S1-08).
"""

from __future__ import annotations

import argparse
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import Any

from quant_core.automation_policy import (
    AutomationPolicy,
    DailyLossTier,
    evaluate_automation_policy,
    evaluate_utc_daily_loss,
)
from quant_core.execution_kernel import (
    NS_PER_MS,
    PINNED_PROXY_TERMINAL_FILTERS,
    TERMINAL_ORDER_STATES,
    ZERO,
    AccountState,
    DataDomain,
    EffectiveFilterSpec,
    ExecutionDisabledError,
    ExecutionSafetyEngine,
    ExecutionSinkKind,
    IntentKind,
    LiquidityRole,
    ManagedOrder,
    ObservedAccountSnapshot,
    ObservedFillRecord,
    ObservedFundingRecord,
    ObservedOrderSnapshot,
    OrderState,
    OrderType,
    PairedPnLDecomposition,
    RecoveryResult,
    RiskLockKind,
    RiskStateEvent,
    SafetyEngineConfig,
    SignalIntent,
    TimeInForce,
    compute_execution_lift,
    exact_decimal,
    parse_decimal,
)
from quant_core.manifest_loader import (
    HOLD_STRATEGY_IDS,
    LoadedPortfolioPlugin,
    ManifestLoader,
    ManifestLoadError,
    ManifestRegistry,
)
from quant_core.pilot1 import CHALLENGER, COMBINED_CAP, LEVERAGE, PRIMARY, SLEEVE_CAP, SYNC
from quant_core.pilot1_simulation import PilotSimulation
from quant_core.portfolio_rebalancer import (
    DEFAULT_REBALANCE_IMPACT_BPS,
    REBALANCER_CHECKPOINT_KIND,
    FlattenResult,
    PortfolioRebalancer,
    RebalanceCycleResult,
    SimulatedTakerVenue,
    build_portfolio_safety_config,
)
from quant_core.portfolio_v2 import CandidateManifestV2
from quant_core.shadow_v2 import ShadowIsolationError
from quant_core.strategy_contracts import StrategyContractError
from quant_transport.binance_usdm_live import (
    BinanceUsdmLiveAdapter,
    VenueOrder,
    VenueSnapshot,
    number,
    venue_id,
)
from quant_transport.clock import TIMING_MODEL
from quant_transport.routes import SourceBlocked, require
from quant_transport.trade_fixture import FixtureExchange
from quant_transport.trade_routes import (
    TradeMode,
    TradeOrderAckV1,
    TradeOrderRequestV1,
    TradeOrderState,
    map_trade_state_to_kernel,
)

from .config import Config
from .execution_store import ExecutionReader, ExecutionStore
from .pilot1 import ACTIVE_MANIFESTS_RELPATH, observed_paper_snapshot
from .push.notifier import Notification, PushNotifier, Severity
from .push.ntfy import (
    add_ntfy_cli_args,
    ntfy_config_kwargs_from_args,
    resolve_cli_push_adapter,
)
from .schemas import HIGH_IMPACT_COMMANDS, amount
from .terminal_store import TerminalStore

DEFAULT_INITIAL_CASH = Decimal("10000")
DEFAULT_SHADOW_SLIPPAGE_BPS = Decimal("2.0")
_DEFAULT_FILL_MARKS: dict[str, Decimal] = {
    "BTCUSDT": Decimal("65000"),
    "ETHUSDT": Decimal("3200"),
    "SOLUSDT": Decimal("150"),
    "HYPEUSDT": Decimal("25"),
    "LINKUSDT": Decimal("18"),
}


ALLOWED_LAYER3_GOVERNANCE_CEILINGS: frozenset[str] = frozenset({"ELIGIBLE_ALLOWED"})


def _is_hold_strategy(strategy_id: str | None) -> bool:
    return isinstance(strategy_id, str) and strategy_id in HOLD_STRATEGY_IDS


def validate_loaded_portfolio_plugin(
    loaded: LoadedPortfolioPlugin,
    *,
    require_layer3_eligible: bool,
) -> CandidateManifestV2:
    """F3 defense-in-depth: enforce HOLD denylist, manifest-plugin binding, and bound ceiling."""
    if not isinstance(loaded, LoadedPortfolioPlugin):
        raise ManifestLoadError("INVALID_LOADED_PORTFOLIO_PLUGIN", type(loaded).__name__)
    if _is_hold_strategy(loaded.strategy_id) or _is_hold_strategy(loaded.manifest.strategy_id):
        raise ManifestLoadError("STRATEGY_ON_HOLD", loaded.strategy_id)
    plugin = loaded.plugin
    bound_manifest = getattr(plugin, "manifest_v2", None)
    if not isinstance(bound_manifest, CandidateManifestV2):
        raise ManifestLoadError("INVALID_PLUGIN_MANIFEST_ATTR", type(bound_manifest).__name__)
    if _is_hold_strategy(bound_manifest.strategy_id):
        raise ManifestLoadError("STRATEGY_ON_HOLD", bound_manifest.strategy_id)
    if (
        loaded.manifest != bound_manifest
        or loaded.verified_spec_sha256 != bound_manifest.spec_sha256
        or loaded.verified_artifact_sha256 != bound_manifest.artifact_sha256
    ):
        raise ManifestLoadError(
            "PLUGIN_MANIFEST_MISMATCH",
            f"outer={loaded.manifest.strategy_id}@{loaded.manifest.spec_sha256[:12]} "
            f"!= bound={bound_manifest.strategy_id}@{bound_manifest.spec_sha256[:12]}",
        )
    if require_layer3_eligible:
        # Enforce governance_ceiling strictly from the verified bound plugin manifest.
        ceiling = bound_manifest.governance_ceiling
        if ceiling == "SHADOW_ONLY":
            raise ShadowIsolationError("SHADOW_ONLY_BLOCKED_FROM_LAYER3", bound_manifest.strategy_id)
        if ceiling not in ALLOWED_LAYER3_GOVERNANCE_CEILINGS:
            raise ShadowIsolationError(
                "DISALLOWED_GOVERNANCE_CEILING",
                f"{bound_manifest.strategy_id}:{ceiling}",
            )
    return bound_manifest


def validate_manifest_registry(
    registry: ManifestRegistry,
    *,
    require_primary_layer3_eligible: bool,
) -> ManifestRegistry:
    """Validate every shadow and primary plugin in a ManifestRegistry fail-closed."""
    if not isinstance(registry, ManifestRegistry):
        raise ManifestLoadError("INVALID_MANIFEST_REGISTRY", type(registry).__name__)
    for item in registry.shadow:
        validate_loaded_portfolio_plugin(item, require_layer3_eligible=False)
    if registry.primary is not None:
        validate_loaded_portfolio_plugin(
            registry.primary,
            require_layer3_eligible=require_primary_layer3_eligible,
        )
    return registry


def _registry_identity_key(
    registry: ManifestRegistry | None,
) -> tuple[
    tuple[str, str, str, str] | None,
    tuple[tuple[str, str, str, str], ...],
    tuple[Decimal, ...],
]:
    if registry is None:
        return None, (), ()
    p = registry.primary
    pkey = (
        (p.strategy_id, p.strategy_version, p.spec_sha256, p.artifact_sha256)
        if p is not None
        else None
    )
    skeys = tuple(
        (s.strategy_id, s.strategy_version, s.spec_sha256, s.artifact_sha256)
        for s in registry.shadow
    )
    return pkey, skeys, tuple(registry.shadow_tiers_usdt)


class PersistenceQuarantineError(RuntimeError):
    """Raised when a non-recovery write is attempted while the worker engine is quarantined."""


@dataclass(frozen=True, slots=True)
class StageBWorkerConfig:
    """Programmatic fault harness only. No API Config, environment or CLI activation path."""

    execution_db: Path
    build_pin: str
    trade_mode: TradeMode = TradeMode.DISABLED
    funding_record: Callable[[str], ObservedFundingRecord] | None = None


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
        self._rebalance_impact_bps = parse_decimal(
            rebalance_impact_bps, name="rebalance_impact_bps"
        )
        if not self.live and pilot_strategy_id is None:
            loader = ManifestLoader()
            if primary_manifest is not None:
                if config.trade_mode != TradeMode.SIMULATION.value:
                    raise ExecutionDisabledError("PORTFOLIO_REQUIRES_SIMULATION")
                loaded = (
                    primary_manifest
                    if isinstance(primary_manifest, LoadedPortfolioPlugin)
                    else loader.load(
                        primary_manifest,
                        plugin_path=primary_plugin_path,
                        observation_mode="SIMULATION",
                    )
                )
                validate_loaded_portfolio_plugin(loaded, require_layer3_eligible=True)
                self.loaded_primary = loaded
            elif manifest_config is not None:
                reg = (
                    manifest_config
                    if isinstance(manifest_config, ManifestRegistry)
                    else loader.load_registry(manifest_config)
                )
                if reg.primary is not None and config.trade_mode != TradeMode.SIMULATION.value:
                    raise ExecutionDisabledError("PORTFOLIO_REQUIRES_SIMULATION")
                validate_manifest_registry(
                    reg,
                    require_primary_layer3_eligible=(
                        reg.primary is not None and config.trade_mode == TradeMode.SIMULATION.value
                    ),
                )
                self.manifest_registry = reg
                if reg.primary is not None:
                    self.loaded_primary = reg.primary
            else:
                active_cfg = config.state_root / ACTIVE_MANIFESTS_RELPATH
                if active_cfg.is_file():
                    reg = loader.load_registry(active_cfg)
                    validate_manifest_registry(
                        reg,
                        require_primary_layer3_eligible=(
                            reg.primary is not None
                            and config.trade_mode == TradeMode.SIMULATION.value
                        ),
                    )
                    self.manifest_registry = reg
                    if reg.primary is not None and config.trade_mode == TradeMode.SIMULATION.value:
                        self.loaded_primary = reg.primary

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
        self.pilot = None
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

        if self.live or (self.config.trade_mode == TradeMode.SIMULATION.value and auto_bootstrap):
            self._bootstrap_or_recover()
        else:
            self._persist_snapshot()

    def _build_engine(self) -> ExecutionSafetyEngine:
        ledger = self.store.load_ledger()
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
                engine_cfg, run_id=f"stage-b-{self.config.build_pin}", strategy_hash="stage_b",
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
            self.pilot = PilotSimulation(PRIMARY, self.now(), engine=engine, filter_resolver=self.filter_resolver)
            checkpoint = ExecutionReader(self.config.execution_db).pilot_checkpoint()
            if checkpoint:
                self.pilot.restore(checkpoint)
            elif ledger.intent_events:
                raise ExecutionDisabledError("PILOT_REQUIRES_ISOLATED_LEDGER")
        elif self.portfolio_enabled:
            assert self.loaded_primary is not None
            self.rebalancer = PortfolioRebalancer(
                self.loaded_primary,
                engine=engine,
                filter_resolver=self.filter_resolver,
                initial_cash=self.initial_cash,
                impact_bps=self._rebalance_impact_bps,
                sink=ExecutionSinkKind.SYNTHETIC_LIVE,
            )
            checkpoint = ExecutionReader(self.config.execution_db).pilot_checkpoint()
            if checkpoint:
                same_manifest = (
                    checkpoint.get("kind") == REBALANCER_CHECKPOINT_KIND
                    and checkpoint.get("spec_sha256") == self.loaded_primary.spec_sha256
                    and checkpoint.get("artifact_sha256") == self.loaded_primary.artifact_sha256
                )
                if same_manifest:
                    self.rebalancer.restore(checkpoint)
                    if self.rebalancer.last_decision_ms is not None:
                        self._portfolio_cursor_ms = self.rebalancer.last_decision_ms
                elif checkpoint.get("kind") == REBALANCER_CHECKPOINT_KIND:
                    # Config-only strategy hot-swap: permitted cleanly when flat.
                    recon_acct = ledger.reconstruct_accounting(self.initial_cash)
                    open_pos = {s: q for s, q in recon_acct.positions.items() if q != ZERO}
                    if open_pos:
                        raise StrategyContractError(
                            "HOT_SWAP_REQUIRES_FLAT_POSITIONS",
                            f"Open positions {sorted(open_pos)} must be flattened before manifest hot-swap",
                        )
                    self.rebalancer.child_seq = max(
                        int(checkpoint.get("child_seq", 0)),
                        max((oe.child_seq for oe in ledger.order_events), default=0),
                    )
                    prev_last_ms = checkpoint.get("last_decision_ms")
                    if type(prev_last_ms) is int:
                        self.rebalancer.last_decision_ms = prev_last_ms
                        self._portfolio_cursor_ms = prev_last_ms
                else:
                    raise ExecutionDisabledError("PORTFOLIO_CHECKPOINT_KIND_MISMATCH")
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
        """Translate FixtureExchange authoritative state into ObservedAccountSnapshot for EXEC-08."""
        if self.pilot_enabled or self.portfolio_enabled:
            row = ExecutionReader(self.config.execution_db).read_worker_state()
            if row:
                self._engine.last_marks.update({p["symbol"]: Decimal(p["mark_price"]) for p in row["positions"]})
                return observed_paper_snapshot(row, checkpoint_ns)
        positions: dict[str, Decimal] = {}
        for (sym, _pos_side), qty in self.fixture.positions().items():
            positions[sym] = positions.get(sym, ZERO) + qty

        open_orders: list[ObservedOrderSnapshot] = []
        for rec in self.fixture.open_order_records():
            cid = str(rec["client_order_id"])
            meta = self._order_meta.get(cid, {})
            local_ord = self._engine.orders.get(cid)
            default_ikind = (
                local_ord.intent_kind.value if local_ord is not None else IntentKind.ENTRY.value
            )
            k_state = OrderState(str(rec["kernel_state"]))
            if rec["is_algo"]:
                otype = (
                    OrderType.STOP_MARKET
                    if rec["order_type"] == "STOP_MARKET"
                    else OrderType.STOP_LIMIT
                )
                ikind = IntentKind.PROTECTIVE_STOP
            elif rec["order_type"] == "MARKET":
                otype = OrderType.MARKET
                ikind = IntentKind(meta.get("intent_kind", default_ikind))
            elif rec["time_in_force"] == "GTX":
                otype = OrderType.LIMIT_POST_ONLY
                ikind = IntentKind(meta.get("intent_kind", default_ikind))
            else:
                otype = OrderType.LIMIT
                ikind = IntentKind(meta.get("intent_kind", default_ikind))
            open_orders.append(
                ObservedOrderSnapshot(
                    client_order_id=cid,
                    symbol=str(rec["symbol"]),
                    side=1 if rec["side"] == "BUY" else -1,
                    order_state=k_state,
                    original_qty=rec["quantity"],  # type: ignore[arg-type]
                    cumulative_filled_qty=rec["executed_qty"],  # type: ignore[arg-type]
                    remaining_qty=rec["remaining_qty"],  # type: ignore[arg-type]
                    order_px=rec["price"],  # type: ignore[arg-type]
                    reduce_only=bool(rec["reduce_only"]),
                    intent_kind=ikind,
                    exchange_event_ns=checkpoint_ns,
                    order_type=otype,
                    stop_px=rec["stop_price"],  # type: ignore[arg-type]
                )
            )

        fills: list[ObservedFillRecord] = []
        for fl in self.fixture.fills():
            fill_ns = fl.fill_ms * NS_PER_MS if fl.fill_ms > 0 else checkpoint_ns
            fills.append(
                ObservedFillRecord(
                    fill_id=fl.fill_id,
                    client_order_id=fl.client_order_id,
                    symbol=fl.symbol,
                    side=1 if fl.side == "BUY" else -1,
                    fill_ns=fill_ns,
                    fill_px=fl.price,
                    fill_qty=fl.quantity,
                    aggressor_side=1 if fl.side == "BUY" else -1,
                    liquidity_role=(
                        LiquidityRole.MAKER
                        if fl.liquidity_role == "MAKER"
                        else LiquidityRole.TAKER
                    ),
                    fee_amount=fl.fee_usdt,
                    fee_asset="USDT",
                    fee_usdt=fl.fee_usdt,
                    arrival_mid=fl.price,
                    reference_px=fl.price,
                    exchange_event_ns=fill_ns,
                    receive_ns=fill_ns,
                )
            )

        fundings: list[ObservedFundingRecord] = []
        for fn in self.fixture.funding_settlements():
            s_ns = fn.settlement_ms * NS_PER_MS
            fundings.append(
                ObservedFundingRecord(
                    settlement_id=fn.settlement_id,
                    symbol=fn.symbol,
                    settlement_ns=s_ns,
                    signed_position_qty=fn.signed_position_qty,
                    funding_rate=fn.funding_rate,
                    mark_px=fn.mark_price,
                    mark_available_ns=s_ns,
                    observed_funding=fn.cashflow_usdt,
                )
            )

        return ObservedAccountSnapshot(
            checkpoint_ns=checkpoint_ns,
            connection_epoch=self.fixture.connection_epoch,
            cash=self.fixture.cash,
            total_fees_usdt=self.fixture.total_fees_usdt,
            positions=positions,
            open_orders=tuple(open_orders),
            fills=tuple(fills),
            funding_settlements=tuple(fundings),
        )

    def _bootstrap_or_recover(
        self,
        *,
        persist: bool = True,
        allow_recovery: bool = False,
        record_portfolio_restart: bool = True,
    ) -> RecoveryResult:
        now_ns = self._now_ns()
        has_history = bool(
            self._engine.ledger.intent_events
            or self._engine.ledger.order_events
            or self._engine.ledger.fill_events
            or self._engine.ledger.risk_state_events
            or self._engine.ledger.reconciliation_events
        )
        if has_history:
            self._engine._rebuild_state_from_ledger()
            # Restore monotonic event counter above all persisted ledger event IDs so post-restart
            # events never collide with prior SQLite primary keys (INSERT OR IGNORE).
            max_counter = max(
                self._engine._event_counter,
                len(self._engine.ledger.order_events)
                + len(self._engine.ledger.reconciliation_events)
                + len(self._engine.ledger.risk_state_events),
            )
            for eid in (
                [e.event_id for e in self._engine.ledger.order_events]
                + [e.reconcile_id for e in self._engine.ledger.reconciliation_events]
                + [e.event_id for e in self._engine.ledger.risk_state_events]
            ):
                tail = eid.rsplit("_", 1)[-1]
                if tail.isdigit():
                    max_counter = max(max_counter, int(tail))
            self._engine._event_counter = max_counter
            # Reconcile durable owner manual Kill Switch disarm events (never clears integrity/durability halts).
            manual_ks_armed = False
            for rse in self._engine.ledger.risk_state_events:
                if rse.lock_name != "MANUAL_KILL_SWITCH":
                    continue
                if rse.event_kind == "STICKY_HALT_SET":
                    manual_ks_armed = True
                elif rse.event_kind == "MANUAL_KILL_SWITCH_DISARMED":
                    manual_ks_armed = False
            if not manual_ks_armed:
                self._engine.sticky_halt_reasons.discard("MANUAL_KILL_SWITCH")
            self._engine._invalidate_unsubmitted_entry_reservations(
                reason="PROCESS_RESTART_EXPIRED", all_intents=True
            )
            self._engine._escalate_inflight_submitted_orders_in_memory(
                reason="RESTART_IN_FLIGHT_UNCONFIRMED"
            )
            self._engine.connection_known = False
            self._engine.unresolved_reconciliation = True
            if self._engine.account_state == AccountState.DISABLED:
                self._engine._transition_account(
                    AccountState.BOOTSTRAP, reason="RESTART_FROM_SQLITE"
                )
            if self._engine.sticky_halt_reasons:
                if self._engine.account_state != AccountState.HALTED:
                    self._engine._transition_account(
                        AccountState.HALTED, reason="RESTORED_STICKY_HALT"
                    )
            elif self._engine.account_state == AccountState.BOOTSTRAP:
                self._engine._transition_account(
                    AccountState.RECOVERY_REQUIRED, reason="PENDING_EXEC08_RECOVERY"
                )
        if self.live:
            return self.live._recover(allow_recovery=allow_recovery)
        if has_history:
            observed = self._build_observed_snapshot(now_ns)
            res = self._engine.run_restart_recovery(observed)
            if self.portfolio_enabled and self.rebalancer is not None:
                if record_portfolio_restart:
                    self.rebalancer.record_restart(self.now())
                self.rebalancer.child_seq = max(
                    self.rebalancer.child_seq,
                    max((o.child_seq for o in self._engine.orders.values()), default=0),
                )
                if isinstance(self.rebalancer.venue, SimulatedTakerVenue):
                    self.rebalancer.venue.sync_from_engine(self._engine)
        else:
            observed = self._build_observed_snapshot(now_ns)
            res = self._engine.bootstrap_and_reconcile(
                checkpoint_ns=now_ns,
                observed_snapshot=observed,
            )
            if (
                self.portfolio_enabled
                and self.rebalancer is not None
                and isinstance(self.rebalancer.venue, SimulatedTakerVenue)
            ):
                self.rebalancer.venue.sync_from_engine(self._engine)
        self._sync_kill_switch_and_daily_loss()
        if persist:
            self._persist_snapshot(
                allow_recovery=allow_recovery,
                transition_overdue_before_ms=self.now(),
            )
        return res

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
        day_start = self._engine.day_start_nav if self._engine.day_start_nav > ZERO else self.initial_cash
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

    # ------------------------------------------------------------------
    # Public Runtime Operations & Restart Recovery
    # ------------------------------------------------------------------

    @property
    def engine(self) -> ExecutionSafetyEngine:
        return self._engine

    @property
    def portfolio_cursor_ms(self) -> int | None:
        if self.rebalancer is not None and self.rebalancer.last_decision_ms is not None:
            return self.rebalancer.last_decision_ms
        return self._portfolio_cursor_ms

    def initialize_portfolio_cursor(self, previous_slot_ms: int) -> None:
        """Initialize the V4 portfolio cursor before the first burn-in cycle."""
        with self._lock:
            self._assert_not_quarantined()
            if not self.portfolio_enabled or self.rebalancer is None:
                raise ExecutionDisabledError("PORTFOLIO_REQUIRES_SIMULATION")
            if self.portfolio_cursor_ms is None:
                self._portfolio_cursor_ms = int(previous_slot_ms)
                self.rebalancer.last_decision_ms = int(previous_slot_ms)
                self._persist_snapshot()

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
        """Config-only hot-swap for V4 portfolio worker; fail-closed unless completely flat."""
        with self._lock:
            self._assert_not_quarantined()
            if self.live:
                raise ExecutionDisabledError("LIVE_HOT_SWAP_FORBIDDEN")
            if self.pilot_enabled:
                raise ExecutionDisabledError("CONFLICTING_LEGACY_PILOT_AND_V4_MANIFEST")

            loader = ManifestLoader()
            new_reg: ManifestRegistry | None
            if manifest_config is not None:
                new_reg = (
                    manifest_config
                    if isinstance(manifest_config, ManifestRegistry)
                    else loader.load_registry(manifest_config)
                )
            else:
                active_cfg = self.config.state_root / ACTIVE_MANIFESTS_RELPATH
                new_reg = loader.load_registry(active_cfg) if active_cfg.is_file() else None

            if new_reg is not None:
                if (
                    new_reg.primary is not None
                    and self.config.trade_mode != TradeMode.SIMULATION.value
                ):
                    raise ExecutionDisabledError("PORTFOLIO_REQUIRES_SIMULATION")
                validate_manifest_registry(
                    new_reg,
                    require_primary_layer3_eligible=(
                        new_reg.primary is not None
                        and self.config.trade_mode == TradeMode.SIMULATION.value
                    ),
                )

            cur_reg = self.manifest_registry
            if cur_reg is None and self.loaded_primary is not None:
                cur_reg = ManifestRegistry(primary=self.loaded_primary)
            if _registry_identity_key(cur_reg) == _registry_identity_key(new_reg):
                return self.manifest_registry

            open_pos, open_orders = self._open_exposure_and_orders_locked()
            if open_pos:
                raise StrategyContractError(
                    "HOT_SWAP_REQUIRES_FLAT_POSITIONS",
                    f"Open positions {sorted(open_pos)} must be flattened before manifest hot-swap",
                )
            if open_orders:
                raise StrategyContractError(
                    "HOT_SWAP_REQUIRES_FLAT_POSITIONS",
                    f"Open orders {open_orders} must be closed before manifest hot-swap",
                )

            prev_state = (
                self.manifest_registry,
                self.loaded_primary,
                self.portfolio_enabled,
                self.policy,
                self._engine,
                self.rebalancer,
                self._portfolio_cursor_ms,
            )
            prev_cursor_ms = self.portfolio_cursor_ms
            prev_child_seq = max(
                self.rebalancer.child_seq if self.rebalancer is not None else 0,
                max((o.child_seq for o in self._engine.orders.values()), default=0),
            )
            prev_marks = dict(self._engine.last_marks)
            try:
                self.manifest_registry = new_reg
                new_primary = (
                    new_reg.primary
                    if (
                        new_reg is not None
                        and new_reg.primary is not None
                        and self.config.trade_mode == TradeMode.SIMULATION.value
                    )
                    else None
                )
                self.loaded_primary = new_primary
                self.portfolio_enabled = new_primary is not None
                if new_primary is not None:
                    self.policy = AutomationPolicy(
                        strategy_allowlist=(new_primary.strategy_id,),
                        max_isolated_leverage=max(
                            Decimal("1"),
                            new_primary.manifest.execution_profile.max_gross_leverage,
                        ),
                    )
                    ledger = self.store.load_ledger()
                    engine_cfg = build_portfolio_safety_config(
                        new_primary.manifest,
                        run_id=f"v4-{self.config.build_pin}",
                        sink=ExecutionSinkKind.SYNTHETIC_LIVE,
                        initial_cash=self.initial_cash,
                        config_hash=self.config.build_pin,
                        daily_loss_limit_fraction=self.policy.daily_loss_d1_fraction,
                    )
                    new_engine = ExecutionSafetyEngine(engine_cfg, ledger=ledger)
                    new_rebalancer = PortfolioRebalancer(
                        new_primary,
                        engine=new_engine,
                        filter_resolver=self.filter_resolver,
                        initial_cash=self.initial_cash,
                        impact_bps=self._rebalance_impact_bps,
                        sink=ExecutionSinkKind.SYNTHETIC_LIVE,
                    )
                    new_rebalancer.child_seq = prev_child_seq
                    if prev_cursor_ms is not None:
                        new_rebalancer.last_decision_ms = prev_cursor_ms
                    self._portfolio_cursor_ms = prev_cursor_ms
                    new_engine.last_marks.update(prev_marks)
                    new_rebalancer.latest_marks.update(prev_marks)
                    self._engine = new_engine
                    self.rebalancer = new_rebalancer
                    self._bootstrap_or_recover(
                        persist=True,
                        allow_recovery=False,
                        record_portfolio_restart=False,
                    )
                else:
                    self.rebalancer = None
                    self._portfolio_cursor_ms = prev_cursor_ms
                    self._persist_snapshot()
            except Exception:
                (
                    self.manifest_registry,
                    self.loaded_primary,
                    self.portfolio_enabled,
                    self.policy,
                    self._engine,
                    self.rebalancer,
                    self._portfolio_cursor_ms,
                ) = prev_state
                raise
            return self.manifest_registry

    def initialize_pilot_cursor(self, previous_slot_ms: int) -> None:
        """Persist the first slot to attempt before either shadow lane can write."""
        with self._lock:
            self._assert_not_quarantined()
            if self.pilot is None:
                raise ExecutionDisabledError("PILOT_REQUIRES_SIMULATION")
            if self.pilot.last_ms is None:
                self.pilot.last_ms = previous_slot_ms
                self._persist_snapshot()

    def run_pilot_cycle(self, frame, marks, funding=()):
        """Drive the isolated P taker book from completed slots only."""
        with self._lock:
            self._assert_not_quarantined()
            if self.pilot is None or self.config.trade_mode != TradeMode.SIMULATION.value:
                raise ExecutionDisabledError("PILOT_REQUIRES_SIMULATION")
            if self._kill_switch_armed or self._engine.account_state not in (
                AccountState.ACTIVE,
                AccountState.READY,
            ):
                raise ExecutionDisabledError("PILOT_ACCOUNT_BLOCKED")
            if self.pilot.last_ms is not None and frame.bar_cutoff_ms <= self.pilot.last_ms:
                raise ValueError("STALE_PILOT_CYCLE")
            try:
                decisions = self.pilot.cycle(frame, marks, funding)
                self._persist_snapshot()
            except Exception:
                self._persistence_uncertain = True
                self._quarantined_engine = self._engine
                raise
            self.pilot.postings.clear()
            self.pilot.decisions = self.pilot.checkpoint()["decisions"]
            return decisions

    def run_portfolio_cycle(
        self,
        frame,
        *,
        marks=None,
        atr_24h=None,
        funding=(),
    ) -> RebalanceCycleResult:
        """Drive the manifest-loaded ABI-V4 PortfolioRebalancer from completed frames."""
        with self._lock:
            self._assert_not_quarantined()
            if (
                self.rebalancer is None
                or self.loaded_primary is None
                or self.config.trade_mode != TradeMode.SIMULATION.value
            ):
                raise ExecutionDisabledError("PORTFOLIO_REQUIRES_SIMULATION")
            validate_loaded_portfolio_plugin(self.loaded_primary, require_layer3_eligible=True)
            if self._kill_switch_armed or self._engine.account_state not in (
                AccountState.ACTIVE,
                AccountState.READY,
            ):
                raise ExecutionDisabledError("PORTFOLIO_ACCOUNT_BLOCKED")
            try:
                result = self.rebalancer.run_cycle(
                    frame,
                    marks=marks,
                    atr_24h=atr_24h,
                    funding=funding,
                )
                self._portfolio_cursor_ms = frame.bar_cutoff_ms
                self._persist_snapshot()
            except Exception:
                self._persistence_uncertain = True
                self._quarantined_engine = self._engine
                raise
            return result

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
                return {"tier": "D0", "triggered": False, "flattened_positions": 0,
                        "account_state": self._engine.account_state.value, "daily_loss_used_pct": "0"}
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
            out = {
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
        """Execute a validated versioned command strictly under TRADE_MODE=SIMULATION."""
        with self._lock:
            if self.pilot_enabled and command_type == "FLATTEN_REDUCE_ONLY" and (
                not isinstance(idempotency_key, str) or not idempotency_key.strip()
            ):
                return {"accepted": False, "status": "REJECTED", "reason": "IDEMPOTENCY_KEY_REQUIRED"}
            existing = self.store.get_command_execution(idempotency_key)
            if existing is not None:
                return {**existing["result"], "idempotent_replay": True}

            was_quarantined = self._is_quarantined()
            if was_quarantined and (
                command_type != "TRIGGER_RECONCILE"
                or self.config.trade_mode != TradeMode.SIMULATION.value
            ):
                return {
                    "accepted": False,
                    "status": "REJECTED",
                    "reason": "PERSISTENCE_RECOVERY_REQUIRED",
                    "trade_mode": self.config.trade_mode,
                    "account_state": self._engine.account_state.value,
                }

            now_ms = self.now()
            if self.config.trade_mode != TradeMode.SIMULATION.value:
                result = {
                    "accepted": False,
                    "status": "REJECTED",
                    "reason": "TRADE_MODE_DISABLED",
                    "trade_mode": self.config.trade_mode,
                    "account_state": self._engine.account_state.value,
                }
                self._persist_snapshot(
                    command_execution={
                        "idempotency_key": idempotency_key,
                        "command_id": command_id,
                        "command_type": command_type,
                        "status": "REJECTED",
                        "processed_ms": now_ms,
                        "result": result,
                    }
                )
                return result

            if command_type in HIGH_IMPACT_COMMANDS and payload.get("confirm") is not True:
                result = {
                    "accepted": False,
                    "status": "REJECTED",
                    "reason": "EXPLICIT_CONFIRMATION_REQUIRED",
                    "trade_mode": self.config.trade_mode,
                    "account_state": self._engine.account_state.value,
                }
                self._persist_snapshot(
                    command_execution={
                        "idempotency_key": idempotency_key,
                        "command_id": command_id,
                        "command_type": command_type,
                        "status": "REJECTED",
                        "processed_ms": now_ms,
                        "result": result,
                    }
                )
                return result

            handlers = {
                "CONFIRM": self._cmd_confirm,
                "TWEAK": self._cmd_tweak,
                "CANCEL": self._cmd_cancel,
                "SNOOZE": self._cmd_snooze,
                "FLATTEN_REDUCE_ONLY": self._cmd_flatten,
                "ARM_KILL_SWITCH": self._cmd_arm_kill_switch,
                "DISARM_KILL_SWITCH": self._cmd_disarm_kill_switch,
                "TRIGGER_RECONCILE": self._cmd_reconcile,
            }
            handler = handlers.get(command_type)
            payload_sid = payload.get("strategy_id")
            payload_ep = str(payload.get("episode_id") or "")
            if _is_hold_strategy(payload_sid) or any(
                payload_ep.startswith((f"{hid}:", f"SIMULATION:{hid}:"))
                for hid in HOLD_STRATEGY_IDS
            ):
                result = {
                    "accepted": False,
                    "status": "REJECTED",
                    "reason": "STRATEGY_ON_HOLD",
                    "rejection_reasons": ["STRATEGY_ON_HOLD"],
                }
            elif payload_sid == CHALLENGER or payload_ep.startswith(CHALLENGER + ":"):
                result = {
                    "accepted": False,
                    "status": "REJECTED",
                    "reason": "SHADOW_ONLY_BLOCKED_FROM_LAYER3",
                    "rejection_reasons": ["SHADOW_ONLY_BLOCKED_FROM_LAYER3"],
                }
            elif self.portfolio_enabled and command_type in ("CONFIRM", "TWEAK", "CANCEL"):
                result = {
                    "accepted": False,
                    "status": "REJECTED",
                    "reason": "PORTFOLIO_REQUIRES_STRATEGY_CYCLE",
                }
            elif (
                (not self.pilot_enabled or command_type != "FLATTEN_REDUCE_ONLY") and (
                    payload.get("strategy_id") == PRIMARY
                    or str(payload.get("episode_id")).startswith((PRIMARY + ":", "SIMULATION:P:"))
                    or self.pilot_enabled and command_type in ("CONFIRM", "TWEAK", "CANCEL")
                )
            ):
                result = {
                    "accepted": False,
                    "status": "REJECTED",
                    "reason": "PILOT_REQUIRES_STRATEGY_CYCLE",
                }
            elif handler is None:
                result = {
                    "accepted": False,
                    "status": "REJECTED",
                    "reason": "UNKNOWN_COMMAND",
                }
            else:
                try:
                    result = handler(command_id=command_id, payload=payload, now_ms=now_ms)
                except Exception:
                    if self.pilot_enabled and command_type == "FLATTEN_REDUCE_ONLY":
                        self._persistence_uncertain = True
                        self._quarantined_engine = self._engine
                    raise

            status_str = "PROCESSED" if result.get("accepted") else "REJECTED"
            # P0-S2-03 & P2: Commit ledger delta, staged side-tables, overdue MANUAL_REVIEW
            # transitions (for TRIGGER_RECONCILE), worker_state, and command receipt in ONE atomic
            # SQLite transaction so first response and same-key replay are strictly identical.
            moved_overdue = self._persist_snapshot(
                command_execution={
                    "idempotency_key": idempotency_key,
                    "command_id": command_id,
                    "command_type": command_type,
                    "status": status_str,
                    "processed_ms": now_ms,
                    "result": result,
                },
                allow_recovery=(was_quarantined and command_type == "TRIGGER_RECONCILE"),
                transition_overdue_before_ms=(now_ms if command_type == "TRIGGER_RECONCILE" else None),
            )
            if command_type == "TRIGGER_RECONCILE":
                result["overdue_moved_to_manual_review"] = len(moved_overdue)
            return result

    def poll_terminal_commands(
        self,
        terminal_store: TerminalStore,
        *,
        max_commands: int = 50,
        page_size: int = 50,
    ) -> list[dict[str, Any]]:
        """Page pending commands in oldest-first FIFO order, capping work on unprocessed items only."""
        if type(max_commands) is not int or max_commands < 1:
            raise ValueError("INVALID_MAX_COMMANDS")
        if type(page_size) is not int or not 1 <= page_size <= 500:
            raise ValueError("INVALID_PAGE_SIZE")
        if self._is_quarantined():
            return []

        results: list[dict[str, Any]] = []
        after_submitted_ms: int | None = None
        after_rowid: int | None = None

        while len(results) < max_commands:
            page = terminal_store.list_commands_fifo_page(
                status="PENDING",
                after_submitted_ms=after_submitted_ms,
                after_rowid=after_rowid,
                limit=page_size,
            )
            if not page:
                break
            after_submitted_ms = page[-1]["submitted_ms"]
            after_rowid = page[-1]["rowid"]
            executed = self.store.get_executed_idempotency_keys(
                [cmd["idempotency_key"] for cmd in page]
            )
            for cmd in page:
                if cmd["idempotency_key"] in executed:
                    if self.pilot_enabled or self.portfolio_enabled:
                        durable = self.store.get_command_execution(cmd["idempotency_key"])
                        terminal_store.update_command_status(
                            cmd["idempotency_key"], status=durable["status"], result=durable["result"],
                        )
                    continue
                res = self.execute_command(
                    command_id=cmd["command_id"],
                    idempotency_key=cmd["idempotency_key"],
                    command_type=cmd["command_type"],
                    payload=cmd["payload"],
                )
                if self.pilot_enabled or self.portfolio_enabled:
                    durable = self.store.get_command_execution(cmd["idempotency_key"])
                    if durable is not None:
                        terminal_store.update_command_status(
                            cmd["idempotency_key"], status=durable["status"], result=durable["result"],
                        )
                results.append(res)
                if len(results) >= max_commands:
                    break
            if len(page) < page_size:
                break
        return results

    # ------------------------------------------------------------------
    # Command Handlers
    # ------------------------------------------------------------------

    def _cmd_confirm(
        self, *, command_id: str, payload: dict[str, Any], now_ms: int
    ) -> dict[str, Any]:
        symbol = payload.get("symbol")
        side_str = payload.get("side")
        entry_raw = payload.get("entry_price")
        stop_raw = payload.get("stop_price")
        if not symbol or side_str not in ("BUY", "SELL") or not entry_raw or not stop_raw:
            return {
                "accepted": False,
                "status": "REJECTED",
                "reason": "MISSING_CONFIRM_ORDER_FIELDS",
            }
        entry_px = parse_decimal(entry_raw, name="entry_price")
        stop_px = parse_decimal(stop_raw, name="stop_price")
        current_px = (
            parse_decimal(payload["current_price"], name="current_price")
            if payload.get("current_price")
            else entry_px
        )
        side_int = 1 if side_str == "BUY" else -1
        strategy_id = str(payload.get("strategy_id") or "B2_TREND_SETUP_V1")
        req_risk_frac = parse_decimal(
            payload.get("requested_risk_fraction") or "0.005", name="requested_risk_fraction"
        )
        leverage = parse_decimal(payload.get("leverage") or "3", name="leverage")
        margin_mode = str(payload.get("margin_mode") or "ISOLATED")
        obs_mode = str(payload.get("observation_mode") or "ELIGIBLE")
        gov_ceiling = str(payload.get("governance_ceiling") or "ELIGIBLE")

        eval_marks = {**self._current_marks(), symbol: current_px}
        nav = self._engine.marked_nav(eval_marks)
        _, held_gross, _, _ = self._engine.held_exposures(eval_marks)
        _, pending_gross, _, _ = self._engine.pending_entry_reservations()
        held_risk_usdt = held_gross + pending_gross
        cur_risk_frac = (held_risk_usdt / nav) if nav > ZERO else Decimal("1")
        active_pos_count = sum(1 for q in self._engine.positions.values() if q != ZERO)

        policy_check = evaluate_automation_policy(
            policy=self.policy,
            strategy_id=strategy_id,
            requested_risk_fraction=req_risk_frac,
            current_combined_risk_fraction=cur_risk_frac,
            active_position_count=active_pos_count,
            margin_mode=margin_mode,
            venue_leverage=leverage,
            account_state=self._engine.account_state,
            observation_mode=obs_mode,
            governance_ceiling=gov_ceiling,
            enforce_allowlist=True,
            side=side_int,
            planned_entry_px=entry_px,
            stop_px=stop_px,
            current_px=current_px,
            daily_loss_tier=self._daily_loss_tier,
        )
        if not policy_check.allowed:
            return {
                "accepted": False,
                "status": "REJECTED",
                "reason": policy_check.rejection_reasons[0],
                "rejection_reasons": list(policy_check.rejection_reasons),
                "policy_check": policy_check.as_dict(),
                "account_state": self._engine.account_state.value,
            }

        filter_spec = self.filters.get(symbol)
        if filter_spec is None:
            return {
                "accepted": False,
                "status": "REJECTED",
                "reason": "FILTER_UNAVAILABLE",
            }

        req_risk_usdt = nav * req_risk_frac
        unit_risk = abs(entry_px - stop_px)
        raw_target_qty = (
            parse_decimal(payload["quantity"], name="quantity")
            if payload.get("quantity")
            else (req_risk_usdt / unit_risk if unit_risk > ZERO else ZERO)
        )
        order_type_str = str(payload.get("order_type") or "POST_ONLY_TTL")
        if order_type_str == "MARKET":
            k_otype = OrderType.MARKET
            k_tif = TimeInForce.IOC
            f_otype = "MARKET"
            f_tif = None
            f_price = None
        elif order_type_str == "LIMIT":
            k_otype = OrderType.LIMIT
            k_tif = TimeInForce.GTC
            f_otype = "LIMIT"
            f_tif = "GTC"
            f_price = entry_px
        else:
            k_otype = OrderType.LIMIT_POST_ONLY
            k_tif = TimeInForce.GTX
            f_otype = "LIMIT"
            f_tif = "GTX"
            f_price = entry_px

        signal = SignalIntent(
            strategy_hash=strategy_id,
            signal_id=str(payload.get("intent_id") or command_id),
            symbol=symbol,
            side=side_int,
            origin_ms=now_ms,
            decision_reference_px=entry_px,
            requested_risk_usdt=req_risk_usdt,
            target_qty=raw_target_qty,
            stop_px=stop_px,
            exit_policy_id=str(payload.get("extra", {}).get("exit_policy_id") or "STOP_PROTECTED"),
            sizing_policy_hash="b12_default_v1",
            intent_kind=IntentKind.ENTRY,
            order_type=k_otype,
            tif=k_tif,
            reduce_only=False,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            decision_mid=current_px,
            decision_mark=current_px,
            ttl_ms=payload.get("ttl_ms"),
        )
        now_ns = now_ms * NS_PER_MS
        admission = self._engine.admit_and_reserve_order(
            signal=signal,
            filter_spec=filter_spec,
            now_ns=now_ns,
            order_px=f_price,
            marks=eval_marks,
        )
        if not admission.admitted or admission.order_request is None or admission.client_order_id is None:
            return {
                "accepted": False,
                "status": "REJECTED",
                "reason": admission.reject_code.value if admission.reject_code else "ADMISSION_REJECTED",
                "detail": admission.detail,
                "account_state": self._engine.account_state.value,
            }

        req = admission.order_request
        cid = req.client_order_id
        self._order_meta[cid] = {
            "intent_kind": IntentKind.ENTRY.value,
            "episode_id": payload.get("episode_id"),
        }
        self._engine.mark_submitted(cid, submit_ns=now_ns)
        fixture_req = TradeOrderRequestV1(
            client_order_id=cid,
            symbol=symbol,
            side=side_str,
            position_side="BOTH",
            order_type=f_otype,
            quantity=req.qty,
            price=f_price,
            stop_price=None,
            reduce_only=False,
            time_in_force=f_tif,
            is_algo=False,
        )
        ack = self.fixture.submit(fixture_req, ttl_ms=payload.get("ttl_ms"), now_ms=now_ms)
        if ack.status is TradeOrderState.REJECTED:
            self._engine.on_order_reject(
                cid, event_ns=now_ns, reason=ack.error_code or "REJECTED"
            )
            return {
                "accepted": False,
                "status": "REJECTED",
                "reason": ack.error_code or "VENUE_REJECTED",
                "client_order_id": cid,
                "account_state": self._engine.account_state.value,
            }
        if ack.status is TradeOrderState.UNKNOWN:
            self._engine.on_submit_unknown(
                cid, event_ns=now_ns, reason=ack.error_code or "UNKNOWN"
            )
            return {
                "accepted": True,
                "status": "SUBMIT_UNKNOWN",
                "client_order_id": cid,
                "account_state": self._engine.account_state.value,
            }

        self._engine.on_order_ack(cid, ack_ns=now_ns, exchange_event_ns=now_ns)

        filled_info: dict[str, Any] | None = None
        protection_cid: str | None = None
        lift_summary: dict[str, Any] | None = None
        if payload.get("simulate_fill", True):
            fill_px = entry_px
            fill_ack = self.fixture.fill(
                symbol,
                cid,
                req.qty,
                fill_px,
                fill_ms=now_ms,
                liquidity_role="MAKER" if f_tif == "GTX" else "TAKER",
            )
            if fill_ack.status in (TradeOrderState.FILLED, TradeOrderState.PARTIALLY_FILLED):
                last_fill = self.fixture.fills()[-1]
                obs_fill = ObservedFillRecord(
                    fill_id=last_fill.fill_id,
                    client_order_id=cid,
                    symbol=symbol,
                    side=side_int,
                    fill_ns=now_ns,
                    fill_px=last_fill.price,
                    fill_qty=last_fill.quantity,
                    aggressor_side=side_int,
                    liquidity_role=(
                        LiquidityRole.MAKER
                        if last_fill.liquidity_role == "MAKER"
                        else LiquidityRole.TAKER
                    ),
                    fee_amount=last_fill.fee_usdt,
                    fee_asset="USDT",
                    fee_usdt=last_fill.fee_usdt,
                    arrival_mid=current_px,
                    reference_px=entry_px,
                    exchange_event_ns=now_ns,
                    receive_ns=now_ns,
                )
                booking = self._engine.on_fill(obs_fill, receive_ns=now_ns, processing_ns=now_ns)

                # EXEC-05 / B09: Immediately attach mandatory SL-before-TP protection on first fill.
                protection_cid = self._attach_protective_stop_locked(
                    symbol=symbol,
                    entry_side=side_int,
                    qty=last_fill.quantity,
                    stop_px=stop_px,
                    entry_px=fill_px,
                    parent_intent_id=req.intent_id,
                    signal_id=signal.signal_id,
                    strategy_id=strategy_id,
                    filter_spec=filter_spec,
                    now_ms=now_ms,
                )

                # Compute & persist real paired ExecutionLift = PnL_observed - PnL_shadow.
                shadow_px = (
                    parse_decimal(payload["shadow_fill_price"], name="shadow_fill_price")
                    if payload.get("shadow_fill_price")
                    else entry_px
                    * (
                        Decimal("1")
                        + Decimal(side_int) * DEFAULT_SHADOW_SLIPPAGE_BPS / Decimal("10000")
                    )
                )
                notional = last_fill.quantity * entry_px
                obs_gross = Decimal(side_int) * (current_px - last_fill.price) * last_fill.quantity
                shd_gross = Decimal(side_int) * (current_px - shadow_px) * last_fill.quantity
                shd_fee = last_fill.quantity * shadow_px * filter_spec.taker_fee_bps / Decimal("10000")
                lift = compute_execution_lift(
                    PairedPnLDecomposition(
                        pair_id=req.pair_id,
                        sink=ExecutionSinkKind.SYNTHETIC_LIVE.value,
                        gross_price_pnl_usdt=obs_gross,
                        fees_usdt=last_fill.fee_usdt,
                        funding_usdt=ZERO,
                    ),
                    PairedPnLDecomposition(
                        pair_id=req.pair_id,
                        sink=ExecutionSinkKind.SHADOW_SIM.value,
                        gross_price_pnl_usdt=shd_gross,
                        fees_usdt=shd_fee,
                        funding_usdt=ZERO,
                    ),
                )
                self._staged_execution_lifts.append(
                    {
                        "lift": lift,
                        "symbol": symbol,
                        "notional_usdt": notional,
                        "recorded_ms": now_ms,
                        "episode_id": payload.get("episode_id"),
                    }
                )
                lift_summary = lift.as_dict()
                filled_info = {
                    "fill_id": booking.fill_id,
                    "fill_px": amount(last_fill.price),
                    "fill_qty": amount(last_fill.quantity),
                    "fee_usdt": amount(last_fill.fee_usdt),
                    "liquidity_role": last_fill.liquidity_role,
                    "protection_client_order_id": protection_cid,
                }
                self._emit_push(
                    severity=Severity.INFO,
                    code="FILL",
                    dedupe_key=f"fill_{last_fill.fill_id}",
                    episode_id=payload.get("episode_id"),
                    symbol=symbol,
                    direction="LONG" if side_int == 1 else "SHORT",
                )

        return {
            "accepted": True,
            "status": "FILLED" if filled_info else "ACKNOWLEDGED",
            "trade_mode": self.config.trade_mode,
            "intent_id": req.intent_id,
            "pair_id": req.pair_id,
            "client_order_id": cid,
            "exchange_order_id": ack.exchange_order_id,
            "quantity": amount(req.qty),
            "fill": filled_info,
            "protection_client_order_id": protection_cid,
            "execution_lift": lift_summary,
            "account_state": self._engine.account_state.value,
        }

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
        now_ns = now_ms * NS_PER_MS
        exit_side_int = -entry_side
        exit_side_str = "SELL" if exit_side_int == -1 else "BUY"
        stop_signal = SignalIntent(
            strategy_hash=strategy_id,
            signal_id=f"{signal_id}:sl",
            symbol=symbol,
            side=exit_side_int,
            origin_ms=now_ms,
            decision_reference_px=entry_px,
            requested_risk_usdt=ZERO,
            target_qty=qty,
            stop_px=stop_px,
            exit_policy_id="PROTECTIVE_SL",
            sizing_policy_hash="b12_default_v1",
            intent_kind=IntentKind.PROTECTIVE_STOP,
            order_type=OrderType.STOP_MARKET,
            tif=TimeInForce.GTC,
            reduce_only=True,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            parent_intent_id=parent_intent_id,
        )
        sl_adm = self._engine.admit_and_reserve_order(
            signal=stop_signal,
            filter_spec=filter_spec,
            now_ns=now_ns,
            marks=self._current_marks(),
        )
        if not sl_adm.admitted or sl_adm.client_order_id is None or sl_adm.order_request is None:
            self._emit_push(
                severity=Severity.CRITICAL,
                code="GUARDIAN_MISSING_STOP",
                dedupe_key=f"missing_stop_{symbol}_{now_ms}",
                symbol=symbol,
            )
            return None

        sl_cid = sl_adm.client_order_id
        self._order_meta[sl_cid] = {"intent_kind": IntentKind.PROTECTIVE_STOP.value}
        self._engine.mark_submitted(sl_cid, submit_ns=now_ns)
        sl_req = TradeOrderRequestV1(
            client_order_id=sl_cid,
            symbol=symbol,
            side=exit_side_str,
            position_side="BOTH",
            order_type="STOP_MARKET",
            quantity=sl_adm.order_request.qty,
            price=None,
            stop_price=stop_px,
            reduce_only=True,
            time_in_force=None,
            is_algo=True,
        )
        sl_ack = self.fixture.submit(sl_req, now_ms=now_ms)
        if sl_ack.status is TradeOrderState.ACKNOWLEDGED:
            self._engine.on_order_ack(sl_cid, ack_ns=now_ns, exchange_event_ns=now_ns)
            return sl_cid
        self._engine.on_order_reject(
            sl_cid, event_ns=now_ns, reason=sl_ack.error_code or "SL_REJECT"
        )
        self._emit_push(
            severity=Severity.CRITICAL,
            code="GUARDIAN_MISSING_STOP",
            dedupe_key=f"missing_stop_{symbol}_{now_ms}",
            symbol=symbol,
        )
        return None

    def _cmd_tweak(
        self, *, command_id: str, payload: dict[str, Any], now_ms: int
    ) -> dict[str, Any]:
        del command_id
        cid = payload.get("client_order_id")
        symbol = payload.get("symbol")
        new_px = payload.get("entry_price")
        new_qty = payload.get("quantity")
        if cid and symbol and new_px and new_qty:
            order = self._engine.orders.get(cid)
            if order is None:
                return {"accepted": False, "status": "REJECTED", "reason": "ORDER_NOT_FOUND"}
            ack = self.fixture.amend_order(
                symbol,
                client_order_id=cid,
                exchange_order_id=None,
                side="BUY" if order.side == 1 else "SELL",
                quantity=str(new_qty),
                price=str(new_px),
            )
            if ack.status is TradeOrderState.REJECTED:
                return {
                    "accepted": False,
                    "status": "REJECTED",
                    "reason": ack.error_code or "AMEND_REJECTED",
                }
            order.order_px = parse_decimal(new_px, name="entry_price")
            order.original_qty = parse_decimal(new_qty, name="quantity")
            order.remaining_qty = order.original_qty - order.cumulative_filled_qty
            return {
                "accepted": True,
                "status": "AMENDED",
                "client_order_id": cid,
                "order_px": amount(order.order_px),
                "quantity": amount(order.original_qty),
            }
        # Draft-parameter tweak recorded cleanly for pending UI action.
        return {
            "accepted": True,
            "status": "TWEAK_RECORDED",
            "episode_id": payload.get("episode_id"),
            "symbol": symbol,
            "updated_ms": now_ms,
        }

    def _cmd_cancel(
        self, *, command_id: str, payload: dict[str, Any], now_ms: int
    ) -> dict[str, Any]:
        del command_id
        cid = payload.get("client_order_id")
        symbol = payload.get("symbol")
        if not cid or not symbol:
            return {"accepted": False, "status": "REJECTED", "reason": "CLIENT_ORDER_ID_REQUIRED"}
        order = self._engine.orders.get(cid)
        if order is None:
            return {"accepted": False, "status": "REJECTED", "reason": "ORDER_NOT_FOUND"}
        now_ns = now_ms * NS_PER_MS
        self._engine.request_cancel(cid, cancel_request_ns=now_ns)
        is_algo = order.intent_kind == IntentKind.PROTECTIVE_STOP
        ack = self.fixture.cancel(symbol, cid, is_algo=is_algo)
        k_state = map_trade_state_to_kernel(
            ack.status, cancel_pending=self.fixture.is_cancel_pending(cid)
        )
        if ack.status is TradeOrderState.CANCELED:
            self._engine.on_cancel_ack(cid, cancel_ack_ns=now_ns, exchange_event_ns=now_ns)
            return {
                "accepted": True,
                "status": "CANCELED",
                "client_order_id": cid,
                "kernel_state": k_state.value,
                "account_state": self._engine.account_state.value,
            }
        return {
            "accepted": True,
            "status": "CANCEL_PENDING",
            "client_order_id": cid,
            "kernel_state": k_state.value,
            "account_state": self._engine.account_state.value,
        }

    def _cmd_snooze(
        self, *, command_id: str, payload: dict[str, Any], now_ms: int
    ) -> dict[str, Any]:
        ep = payload.get("episode_id") or command_id
        symbol = payload.get("symbol") or "BTCUSDT"
        direction = "LONG" if payload.get("side") != "SELL" else "SHORT"
        snooze_until = payload.get("snooze_until_ms") or (now_ms + 900_000)
        self._staged_pending_actions.append(
            {
                "action_id": str(payload.get("intent_id") or ep),
                "episode_id": str(ep),
                "revision": int(payload.get("revision") or 1),
                "symbol": str(symbol),
                "direction": direction,
                "status": "SNOOZED",
                "expires_ms": int(snooze_until),
                "snooze_until_ms": int(snooze_until),
                "now_ms": now_ms,
                "detail": {"reason": payload.get("reason", "")},
            }
        )
        return {
            "accepted": True,
            "status": "SNOOZED",
            "episode_id": ep,
            "snooze_until_ms": int(snooze_until),
        }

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
        """Verify final positions are ZERO and zero open/pending exits exist before reporting flat."""
        outstanding_positions: dict[str, str] = {
            sym: amount(qty)
            for sym, qty in sorted(self._engine.positions.items())
            if qty != ZERO
        }
        remaining_qty: dict[str, str] = {
            sym: amount(abs(qty))
            for sym, qty in sorted(self._engine.positions.items())
            if qty != ZERO
        }
        pending_exit_orders: list[str] = []
        pending_exit_symbols: set[str] = set()
        for o in sorted(self._engine.orders.values(), key=lambda x: x.client_order_id):
            if (
                o.intent_kind
                in (IntentKind.EXIT, IntentKind.FLATTEN, IntentKind.EMERGENCY_REDUCE)
                and o.state not in TERMINAL_ORDER_STATES
            ):
                pending_exit_orders.append(o.client_order_id)
                pending_exit_symbols.add(o.symbol)

        blocked_map: dict[str, str] = {
            str(sym): str(code) for sym, code in sorted((blocked_symbols or {}).items())
        }
        partial_map: dict[str, str] = {}
        for sym, val in sorted((partial_exits or {}).items()):
            if isinstance(val, Mapping):
                rem = val.get("remaining_qty", remaining_qty.get(str(sym), "0"))
                partial_map[str(sym)] = str(rem)
            elif isinstance(val, Decimal):
                partial_map[str(sym)] = amount(abs(val)) or "0"
            else:
                partial_map[str(sym)] = str(val)

        # Any symbol with an outstanding position or open exit order that wasn't already flagged
        # as blocked is an incomplete/partial exit.
        for sym in sorted(set(outstanding_positions) | pending_exit_symbols):
            if sym not in blocked_map and sym not in partial_map:
                partial_map[sym] = remaining_qty.get(sym, "0")

        # Only report a symbol as flattened when its final position is genuinely ZERO
        # AND it has zero open/pending exit orders and is not blocked/partial.
        verified_flattened = sorted(
            {
                str(sym)
                for sym in candidate_flattened
                if self._engine.positions.get(str(sym), ZERO) == ZERO
                and str(sym) not in pending_exit_symbols
                and str(sym) not in blocked_map
                and str(sym) not in partial_map
            }
        )

        codes: list[str] = []
        for c in fault_codes:
            sc = str(c)
            if sc and sc not in codes:
                codes.append(sc)
        for code in blocked_map.values():
            if code not in codes:
                codes.append(code)
        if partial_map or pending_exit_orders:
            if "PARTIAL_EXIT" not in codes:
                codes.append("PARTIAL_EXIT")
            if "FLATTEN_INCOMPLETE" not in codes:
                codes.append("FLATTEN_INCOMPLETE")

        all_flattened = (
            not outstanding_positions
            and not pending_exit_orders
            and not blocked_map
            and not partial_map
            and (raw_all_flattened is not False)
        )
        if not all_flattened and "FLATTEN_INCOMPLETE" not in codes:
            codes.append("FLATTEN_INCOMPLETE")

        if all_flattened:
            status = "FLATTENED"
            reason = None
        elif any(c == "FILTER_UNAVAILABLE_EXIT_BLOCKED" for c in codes) and not partial_map:
            status = "FILTER_UNAVAILABLE_EXIT_BLOCKED"
            reason = "FILTER_UNAVAILABLE_EXIT_BLOCKED"
        elif partial_map and not blocked_map:
            status = "FLATTEN_INCOMPLETE"
            reason = "PARTIAL_EXIT"
        else:
            status = "FLATTEN_INCOMPLETE"
            reason = codes[0] if codes else "FLATTEN_INCOMPLETE"

        serialized_statuses: dict[str, Any] = {}
        for sym, st in sorted((symbol_statuses or {}).items()):
            serialized_statuses[str(sym)] = st.to_dict() if hasattr(st, "to_dict") else dict(st)
        for sym in verified_flattened:
            serialized_statuses.setdefault(
                sym,
                {
                    "symbol": sym,
                    "status": "FLATTENED",
                    "remaining_qty": "0",
                    "open_exit_order_ids": [],
                },
            )
        for sym, code in blocked_map.items():
            serialized_statuses.setdefault(
                sym,
                {
                    "symbol": sym,
                    "status": code,
                    "remaining_qty": remaining_qty.get(sym, "0"),
                    "open_exit_order_ids": [],
                },
            )
        for sym, rem in partial_map.items():
            serialized_statuses.setdefault(
                sym,
                {
                    "symbol": sym,
                    "status": "PARTIAL_EXIT",
                    "remaining_qty": rem,
                    "open_exit_order_ids": [
                        o.client_order_id
                        for o in self._engine.orders.values()
                        if o.symbol == sym
                        and o.intent_kind
                        in (IntentKind.EXIT, IntentKind.FLATTEN, IntentKind.EMERGENCY_REDUCE)
                        and o.state not in TERMINAL_ORDER_STATES
                    ],
                },
            )

        return {
            "accepted": all_flattened,
            "status": status,
            "all_flattened": all_flattened,
            "flattened_positions": len(verified_flattened),
            "flattened_symbols": verified_flattened,
            "outstanding_positions": outstanding_positions,
            "remaining_qty": remaining_qty,
            "partial_exits": partial_map,
            "blocked_symbols": blocked_map,
            "pending_exit_orders": pending_exit_orders,
            "pending_cancel_stop_ids": {
                str(s): list(cids) for s, cids in sorted((pending_cancel_stop_ids or {}).items())
            },
            "symbol_statuses": serialized_statuses,
            "faults": [dict(f) for f in faults],
            "fault_codes": codes,
            **({"reason": reason} if reason is not None else {}),
            "account_state": self._engine.account_state.value,
        }

    def _flatten_all_positions_detail_locked(
        self, *, now_ms: int, reason: str
    ) -> dict[str, Any] | None:
        del reason
        now_ns = now_ms * NS_PER_MS
        # If halted ONLY by manual owner Kill Switch (zero integrity/durability faults),
        # temporarily enter REDUCE_ONLY via clean EXEC-08 reconcile to execute reduce-only flatten,
        # then restore HALTED afterward. Never bypass non-manual halts!
        restore_manual_halt = False
        if self._engine.account_state == AccountState.HALTED:
            if (
                self._engine.sticky_halt_reasons == {"MANUAL_KILL_SWITCH"}
                and not self._engine.ledger.persistence_uncertain
            ):
                restore_manual_halt = True
                self._engine.sticky_halt_reasons.discard("MANUAL_KILL_SWITCH")
                self._engine._transition_account(
                    AccountState.DISABLED, reason="OWNER_FLATTEN_MANUAL_HALT_STEP"
                )
                observed = self._build_observed_snapshot(now_ns)
                self._engine.bootstrap_and_reconcile(
                    checkpoint_ns=now_ns, observed_snapshot=observed
                )
            else:
                if self.pilot is not None or self.rebalancer is not None:
                    return None
                return self._collect_post_flatten_verification_locked(candidate_flattened=())

        try:
            if self.pilot is None and self.rebalancer is None:
                cand, blocked = self._flatten_fixture_positions_locked(now_ms)
                return self._collect_post_flatten_verification_locked(
                    candidate_flattened=cand,
                    blocked_symbols=blocked,
                )
            if not self._engine.connection_known or self._engine.sticky_halt_reasons or (
                self._engine.account_state
                not in (
                    AccountState.READY,
                    AccountState.ACTIVE,
                    AccountState.DEGRADED,
                    AccountState.REDUCE_ONLY,
                )
            ):
                return None
            if self.rebalancer is not None:
                raw_res = self.rebalancer.flatten_all(now_ms=now_ms)
                if isinstance(raw_res, FlattenResult):
                    return self._collect_post_flatten_verification_locked(
                        candidate_flattened=raw_res.flattened_symbols,
                        partial_exits=raw_res.partial_exits,
                        blocked_symbols=raw_res.blocked_symbols,
                        fault_codes=raw_res.fault_codes,
                        faults=raw_res.faults,
                        symbol_statuses=raw_res.symbol_statuses,
                        pending_cancel_stop_ids=raw_res.pending_cancel_stop_ids,
                        raw_all_flattened=raw_res.all_flattened,
                    )
                cand_syms = tuple(str(s) for s in raw_res)
                return self._collect_post_flatten_verification_locked(
                    candidate_flattened=cand_syms,
                )
            pilot_syms = self.pilot.flatten(now_ms)
            return self._collect_post_flatten_verification_locked(
                candidate_flattened=tuple(str(s) for s in pilot_syms),
            )
        finally:
            if restore_manual_halt:
                self._engine.sticky_halt_reasons.add("MANUAL_KILL_SWITCH")
                if self._engine.account_state != AccountState.HALTED:
                    self._engine._transition_account(
                        AccountState.HALTED, reason="RESTORE_MANUAL_KILL_SWITCH_AFTER_FLATTEN"
                    )

    def _flatten_all_positions_locked(self, *, now_ms: int, reason: str) -> int | None:
        detail = self._flatten_all_positions_detail_locked(now_ms=now_ms, reason=reason)
        if detail is None:
            return None
        return int(detail["flattened_positions"])

    def _flatten_fixture_positions_locked(self, now_ms: int) -> tuple[list[str], dict[str, str]]:
        now_ns = now_ms * NS_PER_MS
        # First cancel any working ENTRY orders.
        for o in list(self._engine.orders.values()):
            if o.intent_kind == IntentKind.ENTRY and o.state in (
                OrderState.ACKNOWLEDGED,
                OrderState.PARTIAL,
            ):
                self._engine.request_cancel(o.client_order_id, cancel_request_ns=now_ns)
                c_ack = self.fixture.cancel(o.symbol, o.client_order_id, is_algo=False)
                if c_ack.status is TradeOrderState.CANCELED:
                    self._engine.on_cancel_ack(
                        o.client_order_id, cancel_ack_ns=now_ns, exchange_event_ns=now_ns
                    )

        marks = self._current_marks()
        flattened_syms: list[str] = []
        blocked_syms: dict[str, str] = {}
        for sym, qty in sorted(self._engine.positions.items()):
            if qty == ZERO:
                continue
            exit_side_int = -1 if qty > ZERO else 1
            exit_side_str = "SELL" if exit_side_int == -1 else "BUY"
            abs_qty = abs(qty)
            px = marks.get(sym, Decimal("100"))
            filter_spec = self.filters.get(sym)
            if filter_spec is None:
                blocked_syms[sym] = "FILTER_UNAVAILABLE_EXIT_BLOCKED"
                continue
            flatten_sig = SignalIntent(
                strategy_hash="flatten_reduce_only",
                signal_id=f"flatten_{sym}_{now_ms}_{len(flattened_syms)}",
                symbol=sym,
                side=exit_side_int,
                origin_ms=now_ms,
                decision_reference_px=px,
                requested_risk_usdt=ZERO,
                target_qty=abs_qty,
                stop_px=ZERO,
                exit_policy_id="FLATTEN_REDUCE_ONLY",
                sizing_policy_hash="b12_default_v1",
                intent_kind=IntentKind.FLATTEN,
                order_type=OrderType.MARKET,
                tif=TimeInForce.IOC,
                reduce_only=True,
                data_domain=DataDomain.SYNTHETIC_EXECUTION,
            )
            adm = self._engine.admit_and_reserve_order(
                signal=flatten_sig,
                filter_spec=filter_spec,
                now_ns=now_ns,
                marks=marks,
            )
            if not adm.admitted or adm.client_order_id is None or adm.order_request is None:
                blocked_syms[sym] = "FLATTEN_ORDER_NOT_ADMITTED"
                continue
            cid = adm.client_order_id
            self._order_meta[cid] = {"intent_kind": IntentKind.FLATTEN.value}
            self._engine.mark_submitted(cid, submit_ns=now_ns)
            f_req = TradeOrderRequestV1(
                client_order_id=cid,
                symbol=sym,
                side=exit_side_str,
                position_side="BOTH",
                order_type="MARKET",
                quantity=adm.order_request.qty,
                price=None,
                stop_price=None,
                reduce_only=True,
                time_in_force=None,
                is_algo=False,
            )
            f_ack = self.fixture.submit(f_req, now_ms=now_ms)
            if f_ack.status is TradeOrderState.ACKNOWLEDGED:
                self._engine.on_order_ack(cid, ack_ns=now_ns, exchange_event_ns=now_ns)
                self.fixture.fill(sym, cid, adm.order_request.qty, px, fill_ms=now_ms, liquidity_role="TAKER")
                last_fill = self.fixture.fills()[-1]
                self._engine.on_fill(
                    ObservedFillRecord(
                        fill_id=last_fill.fill_id,
                        client_order_id=cid,
                        symbol=sym,
                        side=exit_side_int,
                        fill_ns=now_ns,
                        fill_px=last_fill.price,
                        fill_qty=last_fill.quantity,
                        aggressor_side=exit_side_int,
                        liquidity_role=LiquidityRole.TAKER,
                        fee_amount=last_fill.fee_usdt,
                        fee_asset="USDT",
                        fee_usdt=last_fill.fee_usdt,
                        arrival_mid=px,
                        reference_px=px,
                        exchange_event_ns=now_ns,
                        receive_ns=now_ns,
                    ),
                    receive_ns=now_ns,
                    processing_ns=now_ns,
                )
                # Cancel protective stops ONLY if symbol is actually flat!
                if self._engine.positions.get(sym, ZERO) == ZERO:
                    for sl_cid in list(self._engine.active_protection_by_symbol.get(sym, [])):
                        sl_ord = self._engine.orders.get(sl_cid)
                        if sl_ord and sl_ord.state in (OrderState.ACKNOWLEDGED, OrderState.PARTIAL):
                            self._engine.request_cancel(sl_cid, cancel_request_ns=now_ns)
                            c_sl = self.fixture.cancel(sym, sl_cid, is_algo=True)
                            if c_sl.status is TradeOrderState.CANCELED:
                                self._engine.on_cancel_ack(
                                    sl_cid, cancel_ack_ns=now_ns, exchange_event_ns=now_ns
                                )
                    flattened_syms.append(sym)
                self._emit_push(
                    severity=Severity.INFO,
                    code="FILL",
                    dedupe_key=f"flatten_{last_fill.fill_id}",
                    symbol=sym,
                )
        return flattened_syms, blocked_syms

    def _cmd_flatten(
        self, *, command_id: str, payload: dict[str, Any], now_ms: int
    ) -> dict[str, Any]:
        del command_id
        detail = self._flatten_all_positions_detail_locked(
            now_ms=now_ms, reason=str(payload.get("reason") or "OWNER_FLATTEN")
        )
        if detail is None:
            return {
                "accepted": False,
                "status": "REJECTED",
                "reason": "PILOT_ACCOUNT_BLOCKED",
                "all_flattened": False,
                "account_state": self._engine.account_state.value,
            }
        return detail

    def _cmd_arm_kill_switch(
        self, *, command_id: str, payload: dict[str, Any], now_ms: int
    ) -> dict[str, Any]:
        now_ns = now_ms * NS_PER_MS
        reason = str(payload.get("reason") or "OWNER_ARMED_KILL_SWITCH")
        # Cancel pending entry orders immediately.
        for o in list(self._engine.orders.values()):
            if o.intent_kind == IntentKind.ENTRY and o.state in (
                OrderState.ACKNOWLEDGED,
                OrderState.PARTIAL,
            ):
                if self.pilot is not None:
                    self.pilot.cancel_entry(o.symbol, now_ms)
                    continue
                if self.rebalancer is not None:
                    self.rebalancer._cancel_order_clean(o.client_order_id, now_ms=now_ms)
                    continue
                self._engine.request_cancel(o.client_order_id, cancel_request_ns=now_ns)
                c_ack = self.fixture.cancel(o.symbol, o.client_order_id, is_algo=False)
                if c_ack.status is TradeOrderState.CANCELED:
                    self._engine.on_cancel_ack(
                        o.client_order_id, cancel_ack_ns=now_ns, exchange_event_ns=now_ns
                    )
        self._engine.activate_risk_lock(
            RiskLockKind.MANUAL_REDUCE_ONLY.value,
            now_ns=now_ns,
            reason=reason,
            detail=f"command={command_id}",
        )
        self._engine._trigger_halt(
            now_ns=now_ns,
            reason="MANUAL_KILL_SWITCH",
            detail=reason,
        )
        self._kill_switch_armed = True
        push_status = self._emit_push(
            severity=Severity.CRITICAL,
            code="KILL_SWITCH",
            dedupe_key=f"kill_switch_{command_id}",
        )
        return {
            "accepted": True,
            "status": "KILL_SWITCH_ARMED",
            "account_state": self._engine.account_state.value,
            "kill_switch_armed": True,
            "push_status": push_status,
        }

    def _cmd_disarm_kill_switch(
        self, *, command_id: str, payload: dict[str, Any], now_ms: int
    ) -> dict[str, Any]:
        now_ns = now_ms * NS_PER_MS
        reason = str(payload.get("reason") or "OWNER_DISARMED_KILL_SWITCH")
        self._clear_manual_halt(now_ns, reason, command_id)
        observed = self._build_observed_snapshot(now_ns)
        if self._engine.account_state == AccountState.HALTED and not self._engine.sticky_halt_reasons:
            self._engine._transition_account(AccountState.DISABLED, reason="OWNER_DISARM_RESET")
            recon = self._engine.bootstrap_and_reconcile(
                checkpoint_ns=now_ns, observed_snapshot=observed
            )
        else:
            recon = self._engine.run_restart_recovery(observed)
        self._sync_kill_switch_and_daily_loss()
        push_status = self._emit_push(
            severity=Severity.INFO,
            code="DISARM",
            dedupe_key=f"disarm_{command_id}",
        )
        return {
            "accepted": not self._kill_switch_armed,
            "status": "KILL_SWITCH_DISARMED" if not self._kill_switch_armed else "STILL_HALTED",
            "account_state": self._engine.account_state.value,
            "zero_diff": recon.zero_diff,
            "kill_switch_armed": self._kill_switch_armed,
            "sticky_halt_reasons": sorted(self._engine.sticky_halt_reasons),
            "push_status": push_status,
        }

    def _clear_manual_halt(self, now_ns: int, reason: str, command_id: str) -> None:
        # Explicit owner disarm: clear manual lock & persist durable MANUAL_KILL_SWITCH_DISARMED
        # event (never clears non-manual integrity/durability sticky halts), then run EXEC-08 reconcile.
        self._engine.clear_risk_lock(
            RiskLockKind.MANUAL_REDUCE_ONLY.value,
            now_ns=now_ns,
            reason=reason,
        )
        was_manual_halted = "MANUAL_KILL_SWITCH" in self._engine.sticky_halt_reasons
        if was_manual_halted and not self._engine.ledger.persistence_uncertain:
            proc_ns = self._engine._resolve_processing_ns(now_ns, advance=False)
            ev_id = self._engine._peek_event_id("rsk")
            mono_ns = self._engine._peek_monotonic_ns()
            self._engine.ledger.append_risk_state(
                RiskStateEvent(
                    event_id=ev_id,
                    event_ns=now_ns,
                    event_kind="MANUAL_KILL_SWITCH_DISARMED",
                    lock_name="MANUAL_KILL_SWITCH",
                    reason=reason,
                    detail=f"command={command_id}",
                    day_start_nav=self._engine.day_start_nav,
                    external_cashflows_total=self._engine.external_cashflows_total,
                    external_cashflows_today=self._engine.external_cashflows_today,
                    local_monotonic_ns=mono_ns,
                    processing_ns=proc_ns,
                    utc_day=self._engine.last_utc_day,
                    connection_epoch=self._engine.connection_epoch,
                )
            )
            self._engine._event_counter += 1
            self._engine._monotonic_ns = mono_ns
            self._engine._last_processing_ns = proc_ns
        self._engine.sticky_halt_reasons.discard("MANUAL_KILL_SWITCH")

    def _cmd_reconcile(
        self, *, command_id: str, payload: dict[str, Any], now_ms: int
    ) -> dict[str, Any]:
        del command_id, payload
        now_ns = now_ms * NS_PER_MS
        if self._is_quarantined():
            prev_marks = dict(self._engine.last_marks)
            self._engine = self._build_engine()
            self._engine.last_marks.update(prev_marks)
            recon = self._bootstrap_or_recover(persist=False)
        else:
            observed = self._build_observed_snapshot(now_ns)
            recon = self._engine.run_restart_recovery(observed)
        if not recon.zero_diff:
            self._emit_push(
                severity=Severity.CRITICAL,
                code="RECONCILE_REQUIRED",
                dedupe_key=f"reconcile_diff_{now_ms}",
            )
        return {
            "accepted": True,
            "status": "RECONCILED",
            "zero_diff": recon.zero_diff,
            "final_account_state": recon.final_account_state.value,
            "overdue_moved_to_manual_review": 0,
            "reconcile_id": recon.reconciliation_event.reconcile_id,
        }


@dataclass(frozen=True, slots=True)
class Exposure:
    unprotected_qty: Decimal
    unprotected_since_ms: int | None
    unprotected_duration_ms: int
    protection: str

    def as_dict(self):
        return {
            "unprotected_qty": str(self.unprotected_qty),
            "unprotected_since_ms": self.unprotected_since_ms,
            "unprotected_duration_ms": self.unprotected_duration_ms,
            "protection": self.protection,
        }


class LiveExecutionSupervisor:
    """Serialize Stage B operations with the worker's durable EXEC-02/08 ledger."""

    def __init__(self, worker: ExecutionWorker, adapter: BinanceUsdmLiveAdapter):
        self.worker = worker
        self.adapter = adapter
        self._exposure: dict[str, Exposure] = {}
        self.audit: list[dict] = []

    @property
    def engine(self):
        return self.worker.engine

    def restore_exposure(self, positions):
        for row in positions:
            self._exposure[row["symbol"]] = Exposure(
                number(row["unprotected_qty"]),
                row["unprotected_since_ms"],
                row["unprotected_duration_ms"],
                row["protection"],
            )

    def exposure(self, symbol: str, at_ms: int | None = None) -> Exposure:
        current = self._exposure.get(symbol, Exposure(ZERO, None, 0, "FLAT"))
        if current.unprotected_since_ms is None:
            return current
        now = self.adapter.local_ms() if at_ms is None else at_ms
        return replace(current, unprotected_duration_ms=max(0, now - current.unprotected_since_ms))

    def _measure(self, symbol, qty, *, since=None):
        now = self.adapter.local_ms()
        prior = self.exposure(symbol, now)
        start = (prior.unprotected_since_ms or since or now) if qty else None
        status = (
            "UNPROTECTED"
            if qty
            else ("EXCHANGE_PROTECTED" if self.engine.positions.get(symbol) else "FLAT")
        )
        self._exposure[symbol] = Exposure(
            qty, start, max(0, now - start) if start else prior.unprotected_duration_ms, status
        )
        last = self.engine.ledger.reconciliation_events
        self.audit.append(
            {
                "reconcile_id": last[-1].reconcile_id if last else None,
                "symbol": symbol,
                "at_ms": now,
                "state": self.engine.account_state.value,
                **self._exposure[symbol].as_dict(),
            }
        )

    def _block(self):
        engine = self.engine
        engine.unresolved_reconciliation = True
        engine.connection_known = False
        if engine.account_state == AccountState.DISABLED:
            engine._transition_account(AccountState.BOOTSTRAP, reason="STAGE_B_BOOTSTRAP")
        if engine.account_state not in (AccountState.HALTED, AccountState.RECOVERY_REQUIRED):
            engine._transition_account(
                AccountState.RECOVERY_REQUIRED, reason="LIVE_RECONCILE_REQUIRED"
            )

    @staticmethod
    def _matches(local: ManagedOrder, row: VenueOrder):
        kind = "LIMIT" if local.order_type == OrderType.LIMIT_POST_ONLY else local.order_type.value
        require(
            row.symbol == local.symbol
            and row.side == ("BUY" if local.side > 0 else "SELL")
            and row.reduce_only == local.reduce_only
            and row.order_type == kind
            and row.is_algo == (local.intent_kind == IntentKind.PROTECTIVE_STOP)
            and row.quantity == local.original_qty
            and (kind != "LIMIT" or (local.order_px == row.price and local.tif.value == row.tif))
            and (not row.is_algo or local.stop_px == row.stop),
            "VENUE_ORDER_MISMATCH",
        )

    def _observed(self, snap: VenueSnapshot, queried: dict) -> ObservedAccountSnapshot:
        engine = self.engine
        open_map = {o.ack.client_order_id: o for o in snap.orders}
        require(open_map.keys() <= engine.orders.keys(), "UNRECOGNIZED_OPEN_ORDER")
        open_rows, terminal, by_id = [], [], {}
        for cid, local in engine.orders.items():
            if local.state in TERMINAL_ORDER_STATES or local.submit_ns is None:
                require(cid not in open_map, "UNEXPECTED_OPEN_ORDER")
                continue
            row = open_map.get(cid)
            if cid in queried:
                found = queried[cid]
                if found is None:
                    require(row is None, "CONFLICTING_ORDER_QUERY")
                    continue
                require(
                    not row or row.ack.exchange_order_id == found.ack.exchange_order_id,
                    "CONFLICTING_ORDER_QUERY",
                )
                row = row or found
            if not row:
                row = self.adapter.lookup(
                    local.symbol, cid, is_algo=local.intent_kind == IntentKind.PROTECTIVE_STOP
                )
            require(row is not None, "UNCONFIRMED_ORDER")
            self._matches(local, row)
            if row.is_algo and row.ack.error_code in ("ALGO_TRIGGERING", "ALGO_TRIGGERED"):
                raise SourceBlocked(row.ack.error_code)
            state = OrderState(map_trade_state_to_kernel(row.ack.status).value)
            require(
                row.updated_ms <= self.adapter.now_ms() + TIMING_MODEL.edge_skew_ms,
                "INVALID_ORDER_TIME",
            )
            active = cid in open_map
            require(active == (state not in TERMINAL_ORDER_STATES), "OPEN_ORDER_NOT_VERIFIED")
            if not row.is_algo or row.child_order_id:
                key = (row.symbol, row.child_order_id or row.ack.exchange_order_id)
                require(key not in by_id, "DUPLICATE_VENUE_ID")
                by_id[key] = cid
            # Ordinary USD-M orders have no SL field. Keep the separately journaled
            # authorization there. Only conditional orders can establish coverage.
            observed = ObservedOrderSnapshot(
                cid,
                row.symbol,
                local.side,
                state,
                row.quantity,
                row.ack.executed_qty,
                row.quantity - row.ack.executed_qty,
                row.price,
                row.reduce_only,
                local.intent_kind,
                row.updated_ms * NS_PER_MS,
                local.order_type,
                row.stop if row.is_algo else local.stop_px,
            )
            (open_rows if active else terminal).append(observed)

        fills = []
        fees = ZERO
        seen = set()
        for trade in snap.trades:
            symbol = trade["symbol"]
            fid = f"{symbol}:{venue_id(trade.get('id'))}"
            require(fid not in seen and trade.get("commissionAsset") == "USDT", "INVALID_TRADE")
            seen.add(fid)
            fee = number(trade.get("commission"))
            fees += fee
            if fid in engine.ledger.seen_fill_ids:
                continue
            cid = by_id.get((symbol, venue_id(trade.get("orderId"))))
            require(
                cid
                and trade.get("side") in ("BUY", "SELL")
                and type(trade.get("maker")) is bool
                and type(trade.get("time")) is int
                and 0 < trade["time"] <= self.adapter.now_ms(),
                "UNATTRIBUTED_TRADE",
            )
            side = 1 if trade["side"] == "BUY" else -1
            maker = trade["maker"]
            fills.append(
                ObservedFillRecord(
                    fid,
                    cid,
                    symbol,
                    side,
                    trade["time"] * NS_PER_MS,
                    number(trade.get("price"), positive=True),
                    number(trade.get("qty"), positive=True),
                    -side if maker else side,
                    LiquidityRole.MAKER if maker else LiquidityRole.TAKER,
                    fee,
                    "USDT",
                    fee,
                    engine.orders[cid].reference_px,
                )
            )
        require(engine.ledger.seen_fill_ids <= seen, "INCOMPLETE_TRADE_HISTORY")
        for row in (*open_rows, *terminal):
            cid = row.client_order_id
            booked = engine.orders[cid].cumulative_filled_qty
            delta = sum(f.fill_qty for f in fills if f.client_order_id == cid)
            require(booked + delta == row.cumulative_filled_qty, "INCOMPLETE_TRADE_HISTORY")
        funding = []
        for item in snap.income:
            if item.get("incomeType") != "FUNDING_FEE":
                require(
                    item.get("incomeType") in ("COMMISSION", "REALIZED_PNL"), "UNRECONCILED_INCOME"
                )
                continue
            # Income alone does not establish the causal funding mark/rate.
            resolver = self.worker.config.funding_record
            require(resolver is not None, "FUNDING_CONTEXT_REQUIRED")
            sid = venue_id(item.get("tranId"))
            record = resolver(sid)
            require(
                record.settlement_id == sid
                and record.symbol == item.get("symbol")
                and item.get("asset") == "USDT"
                and type(item.get("time")) is int
                and record.settlement_ns == item["time"] * NS_PER_MS
                and record.observed_funding == number(item.get("income")),
                "FUNDING_MISMATCH",
            )
            funding.append(record)
        for cid, row in queried.items():
            if row is None:
                local = engine.orders[cid]
                require(
                    local.state == OrderState.SUBMIT_UNKNOWN
                    and snap.positions == {s: p for s, p in engine.positions.items() if p}
                    and snap.cash == engine.cash
                    and not fills,
                    "UNCONFIRMED_ABSENCE",
                )
                engine.on_order_reject(cid, event_ns=self.worker._now_ns(), reason="NO_SUCH_ORDER")
        return ObservedAccountSnapshot(
            snap.captured_ms * NS_PER_MS,
            engine.connection_epoch + 1,
            snap.cash,
            fees,
            snap.positions,
            tuple(open_rows),
            tuple(fills),
            tuple(funding),
            tuple(terminal),
        )

    def _scan(self, allow_recovery=False):
        engine = self.engine
        self._block()
        queried = {}
        for cid in engine.submit_unknown_order_ids():
            local = engine.orders[cid]
            queried[cid] = self.adapter.lookup(
                local.symbol,
                cid,
                is_algo=local.intent_kind == IntentKind.PROTECTIVE_STOP,
                submitted_ms=local.submit_ns // NS_PER_MS,
            )
        previous = engine.ledger.reconciliation_events
        open_ms_by_sym: dict[str, int] = {}
        for sym, pos in engine.positions.items():
            if pos != ZERO:
                entry_times = [
                    o.submit_ns // NS_PER_MS
                    for o in engine.orders.values()
                    if o.symbol == sym and o.intent_kind == IntentKind.ENTRY and o.submit_ns > 0
                ]
                if entry_times:
                    open_ms_by_sym[sym] = min(entry_times)
        capture_kw: dict[str, Any] = {
            "previous_ms": previous[-1].checkpoint_ns // NS_PER_MS if previous else 0
        }
        if open_ms_by_sym:
            capture_kw["position_open_ms_by_symbol"] = open_ms_by_sym
        snap = self.adapter.capture(**capture_kw)
        engine.last_marks.update(snap.marks)
        # Record exchange exposure even when the trade stream lags the position snapshot.
        for symbol, pos in snap.positions.items():
            if not any(
                o.covers(symbol, pos, engine.position_stop_px.get(symbol)) for o in snap.orders
            ):
                fills = [
                    r["time"]
                    for r in snap.trades
                    if r.get("symbol") == symbol
                    and type(r.get("time")) is int
                    and 0 < r["time"] <= snap.captured_ms
                    and f"{symbol}:{venue_id(r.get('id'))}" not in engine.ledger.seen_fill_ids
                ]
                covered = max(
                    (
                        o.coverage(symbol, pos, engine.position_stop_px.get(symbol))
                        for o in snap.orders
                    ),
                    default=ZERO,
                )
                self._measure(symbol, abs(pos) - covered, since=min(fills, default=None))
        observed = self._observed(snap, queried)
        require(
            self.adapter.now_ms() - snap.captured_ms <= TIMING_MODEL.fast_freshness_ms,
            "STALE_RECONCILIATION_SNAPSHOT",
        )
        # A terminal entry with a residual must not release its unfilled reservation
        # before that residual is independently covered. Defer only that terminal ACK.
        deferred = {
            row.client_order_id
            for row in observed.terminal_orders
            if row.intent_kind == IntentKind.ENTRY
            and row.cumulative_filled_qty
            and row.order_state in (OrderState.CANCELED, OrderState.EXPIRED)
            and snap.positions.get(row.symbol)
            and not any(
                stop.covers(row.symbol, snap.positions[row.symbol], row.stop_px)
                for stop in snap.orders
            )
        }
        if deferred:
            observed = replace(
                observed,
                terminal_orders=tuple(
                    row for row in observed.terminal_orders if row.client_order_id not in deferred
                ),
            )
        pending = {cid for cid, o in engine.orders.items() if o.state == OrderState.CANCEL_PENDING}
        result = engine.bootstrap_and_reconcile(
            checkpoint_ns=observed.checkpoint_ns, observed_snapshot=observed
        )
        for cid in deferred | pending:
            if engine.orders[cid].state == OrderState.PARTIAL:
                engine.request_cancel(cid, cancel_request_ns=self.worker._now_ns())
        # The only planned difference is the held terminal ACK. The snapshot
        # proved connectivity, and the kernel still admits reductions only.
        if (
            deferred
            and engine.account_state == AccountState.REDUCE_ONLY
            and not result.reconciliation_event.position_diff_qty
            and set(engine.last_reconcile_order_mismatches)
            == {f"{cid}:missing_on_exchange" for cid in deferred}
        ):
            engine.connection_known = True
        if (
            any(o.state == OrderState.CANCEL_PENDING for o in engine.orders.values())
            and result.zero_diff
        ):
            self._block()
            result = replace(result, zero_diff=False, final_account_state=engine.account_state)
        for symbol in self.adapter.caps.symbols:
            pos = snap.positions.get(symbol, ZERO)
            bound = engine.position_stop_px.get(symbol)
            covered = max((o.coverage(symbol, pos, bound) for o in snap.orders), default=ZERO)
            gap = max(ZERO, abs(pos) - covered)
            since = min(
                (f.fill_ns // NS_PER_MS for f in observed.fills if f.symbol == symbol), default=None
            )
            self._measure(symbol, gap, since=since)
        self.worker._persist_snapshot(allow_recovery=allow_recovery)
        return result

    def _send(self, signal: SignalIntent, *, child_seq=0, replaces=None):
        engine = self.engine
        now_ns = self.adapter.now_ms() * NS_PER_MS
        limit = signal.order_type in (OrderType.LIMIT_POST_ONLY, OrderType.LIMIT)
        admission = engine.admit_and_reserve_order(
            signal=signal,
            filter_spec=self.worker.filters.get(signal.symbol),
            now_ns=now_ns,
            child_seq=child_seq,
            replaces_order_id=replaces,
            order_px=signal.decision_reference_px if limit else None,
        )
        cid = admission.client_order_id
        require(admission.admitted and cid, "ORDER_ADMISSION_DENIED")
        local = engine.orders[cid]
        stop = local.intent_kind == IntentKind.PROTECTIVE_STOP
        request = TradeOrderRequestV1(
            cid,
            local.symbol,
            "BUY" if local.side > 0 else "SELL",
            "BOTH",
            "LIMIT" if limit else local.order_type.value,
            local.original_qty,
            local.order_px if limit else None,
            local.stop_px if stop else None,
            local.reduce_only,
            local.tif.value if limit else None,
            stop,
        )
        engine.mark_submitted(cid, submit_ns=now_ns)
        self.worker._persist_snapshot()  # A process death after this point is query-only.
        try:
            ack = self.adapter.submit(request)
        except SourceBlocked as exc:
            # Preflight failed before a POST. Lost POST replies always return ambiguous ACKs.
            engine.on_order_reject(cid, event_ns=now_ns, reason=exc.code)
            self.worker._persist_snapshot()
            raise
        if ack.ambiguous:
            engine.on_submit_unknown(cid, event_ns=now_ns, reason=ack.error_code or "AMBIGUOUS")
        elif ack.status == TradeOrderState.REJECTED:
            engine.on_order_reject(cid, event_ns=now_ns, reason=ack.error_code or "REJECTED")
        elif stop:
            # Do not let the kernel count an ACK as a stop until independently observed.
            try:
                row = next(
                    (o for o in self.adapter.open_orders() if o.ack.client_order_id == cid), None
                )
                require(
                    row and row.covers(local.symbol, engine.positions[local.symbol], local.stop_px),
                    "UNVERIFIED_PROTECTION",
                )
                self._matches(local, row)
                require(row.ack.exchange_order_id == ack.exchange_order_id, "VENUE_ORDER_MISMATCH")
            except SourceBlocked:
                engine.on_submit_unknown(cid, event_ns=now_ns, reason="UNVERIFIED_PROTECTION")
                ack = TradeOrderAckV1(
                    TradeOrderState.UNKNOWN,
                    None,
                    cid,
                    error_code="UNVERIFIED_PROTECTION",
                    ambiguous=True,
                )
            else:
                engine.on_order_ack(
                    cid, ack_ns=self.worker._now_ns(), exchange_event_ns=row.updated_ms * NS_PER_MS
                )
                self._measure(local.symbol, ZERO)
        else:
            engine.on_order_ack(cid, ack_ns=now_ns, exchange_event_ns=now_ns)
        self.worker._persist_snapshot()
        return ack

    def _protect(self, symbol, replaces=None, *, stop_px: Decimal | None = None):
        engine = self.engine
        pos = engine.positions[symbol]
        parents = [
            o
            for o in engine.orders.values()
            if o.symbol == symbol and o.intent_kind == IntentKind.ENTRY and o.cumulative_filled_qty
        ]
        require(parents and symbol in engine.position_stop_px, "UNKNOWN_PROTECTION_BOUND")
        parent = parents[-1]
        if stop_px is not None:
            target_stop = number(stop_px, positive=True)
        elif replaces is not None and engine.orders[replaces].stop_px is not None:
            target_stop = engine.orders[replaces].stop_px
        else:
            target_stop = engine.position_stop_px[symbol]
        seq = 1 + max(
            (o.child_seq for o in engine.orders.values() if o.symbol == symbol), default=0
        )
        signal = SignalIntent(
            strategy_hash=engine.ledger.get_intent(parent.intent_id).strategy_hash,
            signal_id=parent.signal_id,
            symbol=symbol,
            side=-1 if pos > 0 else 1,
            origin_ms=self.adapter.now_ms(),
            decision_reference_px=engine.last_marks[symbol],
            requested_risk_usdt=ZERO,
            target_qty=abs(pos),
            stop_px=target_stop,
            exit_policy_id="PROTECTIVE_SL",
            sizing_policy_hash="stage_b",
            intent_kind=IntentKind.PROTECTIVE_STOP,
            order_type=OrderType.STOP_MARKET,
            tif=TimeInForce.GTC,
            reduce_only=True,
            parent_intent_id=parent.intent_id,
        )
        ack = self._send(signal, child_seq=seq, replaces=replaces)
        if ack.status == TradeOrderState.REJECTED and self.exposure(symbol).unprotected_qty:
            if ack.error_code in ("WOULD_IMMEDIATELY_TRIGGER", "INSUFFICIENT_MARGIN"):
                ack = self._send(
                    replace(
                        signal, intent_kind=IntentKind.EMERGENCY_REDUCE, order_type=OrderType.MARKET
                    ),
                    child_seq=seq + 1,
                )
            if ack.status == TradeOrderState.REJECTED:
                engine.on_unconfirmable_residual(
                    symbol=symbol, residual_qty=abs(pos), event_ns=self.worker._now_ns()
                )
                self.worker._persist_snapshot()
        elif ack.status == TradeOrderState.ACKNOWLEDGED and replaces:
            self._cancel(replaces)
        return ack

    @exact_decimal
    def _recover(self, *, allow_recovery=False):
        try:
            result = self._scan(allow_recovery)
            engine = self.engine
            # One bounded protection attempt per symbol per recovery. Never loop on a lost ACK.
            for symbol in sorted(self.adapter.caps.symbols):
                if (
                    self.exposure(symbol).unprotected_qty
                    and engine.connection_known
                    and engine.account_state == AccountState.REDUCE_ONLY
                    and not engine.has_submit_unknown_orders()
                    and not any(
                        o.symbol == symbol and o.intent_kind == IntentKind.EMERGENCY_REDUCE
                        and o.state not in TERMINAL_ORDER_STATES
                        for o in engine.orders.values()
                    )
                ):
                    active = engine.active_protection_by_symbol.get(symbol, [])
                    ack = self._protect(symbol, active[-1] if active else None)
                    require(not ack.ambiguous, "UNVERIFIED_PROTECTION")
                    result = self._scan()
            return result
        except Exception:
            self._block()
            if not self.worker.persistence_uncertain:
                self.worker._persist_snapshot()
            raise

    def reconcile(self) -> RecoveryResult:
        with self.worker._lock:
            self.worker._assert_not_quarantined()
            return self._recover()

    @exact_decimal
    def submit(self, signal: SignalIntent) -> TradeOrderAckV1:
        with self.worker._lock:
            self.worker._assert_not_quarantined()
            require(
                self.engine.account_state in (AccountState.READY, AccountState.ACTIVE),
                "NEW_RISK_BLOCKED",
            )
            require(
                signal.intent_kind in (IntentKind.ENTRY, IntentKind.EXIT)
                and signal.order_type
                in (OrderType.LIMIT, OrderType.LIMIT_POST_ONLY, OrderType.MARKET)
                and signal.reduce_only == (signal.intent_kind == IntentKind.EXIT)
                and (
                    signal.order_type != OrderType.LIMIT_POST_ONLY or signal.tif == TimeInForce.GTX
                )
                and signal.symbol in self.adapter.caps.symbols,
                "INVALID_SIGNAL",
            )
            require(
                self._recover().zero_diff
                and self.engine.account_state == AccountState.READY
                and not self.exposure(signal.symbol).unprotected_qty,
                "NEW_RISK_BLOCKED",
            )
            require(
                signal.reduce_only
                or (
                    not self.engine.positions.get(signal.symbol)
                    and not any(
                        o.symbol == signal.symbol
                        and not o.reduce_only
                        and o.state not in TERMINAL_ORDER_STATES
                        for o in self.engine.orders.values()
                    )
                ),
                "POSITION_ALREADY_OPEN",
            )
            ack = self._send(signal)
            if ack.executed_qty or ack.status in (
                TradeOrderState.CANCELED,
                TradeOrderState.EXPIRED,
            ):
                self._recover()
            return ack

    def _cancel(self, cid):
        local = self.engine.orders[cid]
        require(local.state in (OrderState.ACKNOWLEDGED, OrderState.PARTIAL), "CANCEL_NOT_ALLOWED")
        self.engine.request_cancel(cid, cancel_request_ns=self.worker._now_ns())
        self.worker._persist_snapshot()
        return self.adapter.cancel(
            local.symbol, cid, is_algo=local.intent_kind == IntentKind.PROTECTIVE_STOP
        )

    def cancel(self, cid):
        with self.worker._lock:
            self.worker._assert_not_quarantined()
            require(
                self.engine.orders[cid].intent_kind != IntentKind.PROTECTIVE_STOP,
                "REPLACEMENT_REQUIRED",
            )
            ack = self._cancel(cid)
            if ack.ambiguous:
                self._block()
                self.worker._persist_snapshot()
            else:
                self._recover()
            return ack

    def replace_stop(self, cid, new_stop_px: Decimal | None = None):
        with self.worker._lock:
            self.worker._assert_not_quarantined()
            old = self.engine.orders[cid]
            require(
                old.intent_kind == IntentKind.PROTECTIVE_STOP
                and old.state == OrderState.ACKNOWLEDGED
                and self._recover().zero_diff,
                "NO_ACTIVE_STOP",
            )
            pos = self.engine.positions.get(old.symbol, ZERO)
            require(pos != ZERO, "NO_ACTIVE_STOP")
            if new_stop_px is not None:
                target_stop = number(new_stop_px, positive=True)
                bound = old.stop_px
                require(
                    bound is not None
                    and (target_stop >= bound if pos > ZERO else target_stop <= bound),
                    "UNVERIFIED_REPLACEMENT",
                )
            else:
                target_stop = old.stop_px
            ack = self._protect(old.symbol, cid, stop_px=target_stop)
            if not ack.ambiguous:
                self._recover()
            return ack

    def kill_switch(self) -> dict[str, Any]:
        with self.worker._lock:
            self.worker._assert_not_quarantined()
            self.engine._trigger_halt(
                reason="MANUAL_KILL_SWITCH", now_ns=self.worker._now_ns(), detail="OWNER_ARMED"
            )
            self.worker._persist_snapshot()
            attempted: list[str] = []
            canceled: list[str] = []
            failed: dict[str, str] = {}
            for cid, order in list(self.engine.orders.items()):
                if order.intent_kind == IntentKind.ENTRY and order.state in (
                    OrderState.ACKNOWLEDGED,
                    OrderState.PARTIAL,
                ):
                    attempted.append(cid)
                    try:
                        ack = self._cancel(cid)
                    except SourceBlocked as exc:
                        failed[cid] = exc.code
                    except Exception as exc:
                        if self.worker.persistence_uncertain:
                            raise
                        failed[cid] = type(exc).__name__
                    else:
                        if ack.status == TradeOrderState.CANCELED:
                            canceled.append(cid)
                        else:
                            failed[cid] = ack.error_code or ack.status.value
            return {
                "halted": True,
                "attempted": tuple(attempted),
                "canceled": tuple(canceled),
                "failed": failed,
            }

    def disarm(self, *, owner_confirmed=False):
        with self.worker._lock:
            self.worker._assert_not_quarantined()
            require(owner_confirmed is True, "OWNER_DISARM_REQUIRED")
            self.worker._clear_manual_halt(self.worker._now_ns(), "OWNER_DISARM", "STAGE_B")
            if (
                self.engine.account_state == AccountState.HALTED
                and not self.engine.sticky_halt_reasons
            ):
                self.engine._transition_account(AccountState.DISABLED, reason="OWNER_DISARM")
            return self._recover()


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
