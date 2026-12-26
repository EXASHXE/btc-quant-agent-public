"""V4 manifest-driven portfolio driver, hot-swap reload, and cycle runner for ExecutionWorker."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

from quant_core.automation_policy import AutomationPolicy
from quant_core.execution_kernel import (
    ZERO,
    AccountState,
    ExecutionDisabledError,
    ExecutionSafetyEngine,
    ExecutionSinkKind,
)
from quant_core.manifest_loader import (
    LoadedPortfolioPlugin,
    ManifestLoader,
    ManifestRegistry,
)
from quant_core.plugins.composite import CompositePortfolioPlugin, _apply_mode_gate
from quant_core.portfolio_rebalancer import (
    REBALANCER_CHECKPOINT_KIND,
    PortfolioRebalancer,
    RebalanceCycleResult,
    _estimate_atr_24h_from_frame,
    _extract_marks_from_frame,
    build_portfolio_safety_config,
)
from quant_core.portfolio_v2 import CandidateManifestV2
from quant_core.strategy_contracts import HOUR_MS, StrategyContractError
from quant_core.strategy_v2 import CrossAssetFrameV2, _bar_end_ms
from quant_transport.trade_routes import TradeMode

from ..execution_store import ExecutionReader
from ..pilot1 import ACTIVE_MANIFESTS_RELPATH
from .models import (
    _registry_identity_key,
    validate_loaded_portfolio_plugin,
    validate_manifest_registry,
)
from .warmup import WarmupInsufficientError, hydrate_active_plugin_warmup, plugin_needs_warmup

if TYPE_CHECKING:
    from .runtime import ExecutionWorker


def load_initial_portfolio_manifests(
    config: Any,
    *,
    primary_manifest: (
        Path | str | Mapping[str, Any] | CandidateManifestV2 | LoadedPortfolioPlugin | None
    ),
    primary_plugin_path: Path | str | None,
    manifest_config: Path | str | Mapping[str, Any] | ManifestRegistry | None,
) -> tuple[ManifestRegistry | None, LoadedPortfolioPlugin | None]:
    """Load and F3-validate initial V4 manifest registry / primary plugin for ExecutionWorker."""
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
        return None, loaded

    if manifest_config is not None:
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
        return reg, reg.primary

    active_cfg = config.state_root / ACTIVE_MANIFESTS_RELPATH
    if active_cfg.is_file():
        reg = loader.load_registry(active_cfg)
        validate_manifest_registry(
            reg,
            require_primary_layer3_eligible=(
                reg.primary is not None and config.trade_mode == TradeMode.SIMULATION.value
            ),
        )
        primary = (
            reg.primary
            if (reg.primary is not None and config.trade_mode == TradeMode.SIMULATION.value)
            else None
        )
        return reg, primary

    return None, None


def build_portfolio_rebalancer(
    worker: ExecutionWorker,
    engine: ExecutionSafetyEngine,
    ledger: Any,
) -> PortfolioRebalancer:
    """Instantiate and restore PortfolioRebalancer (handling flat manifest hot-swap)."""
    assert worker.loaded_primary is not None
    rebalancer = PortfolioRebalancer(
        worker.loaded_primary,
        engine=engine,
        filter_resolver=worker.filter_resolver,
        initial_cash=worker.initial_cash,
        impact_bps=worker._rebalance_impact_bps,
        sink=ExecutionSinkKind.SYNTHETIC_LIVE,
    )
    checkpoint = ExecutionReader(worker.config.execution_db).pilot_checkpoint()
    if checkpoint:
        same_manifest = (
            checkpoint.get("kind") == REBALANCER_CHECKPOINT_KIND
            and checkpoint.get("spec_sha256") == worker.loaded_primary.spec_sha256
            and checkpoint.get("artifact_sha256") == worker.loaded_primary.artifact_sha256
        )
        if same_manifest:
            rebalancer.restore(checkpoint)
            if rebalancer.last_decision_ms is not None:
                worker._portfolio_cursor_ms = rebalancer.last_decision_ms
        elif checkpoint.get("kind") == REBALANCER_CHECKPOINT_KIND:
            # Config-only strategy hot-swap: permitted cleanly when flat.
            recon_acct = ledger.reconstruct_accounting(worker.initial_cash)
            open_pos = {s: q for s, q in recon_acct.positions.items() if q != ZERO}
            if open_pos:
                raise StrategyContractError(
                    "HOT_SWAP_REQUIRES_FLAT_POSITIONS",
                    f"Open positions {sorted(open_pos)} must be flattened before manifest hot-swap",
                )
            rebalancer.child_seq = max(
                int(checkpoint.get("child_seq", 0)),
                max((oe.child_seq for oe in ledger.order_events), default=0),
            )
            prev_last_ms = checkpoint.get("last_decision_ms")
            if type(prev_last_ms) is int:
                rebalancer.last_decision_ms = prev_last_ms
                worker._portfolio_cursor_ms = prev_last_ms
        else:
            raise ExecutionDisabledError("PORTFOLIO_CHECKPOINT_KIND_MISMATCH")
    return rebalancer


def initialize_portfolio_cursor(worker: ExecutionWorker, previous_slot_ms: int) -> None:
    """Initialize the V4 portfolio cursor before the first burn-in cycle."""
    with worker._lock:
        worker._assert_not_quarantined()
        if not worker.portfolio_enabled or worker.rebalancer is None:
            raise ExecutionDisabledError("PORTFOLIO_REQUIRES_SIMULATION")
        if worker.portfolio_cursor_ms is None:
            worker._portfolio_cursor_ms = int(previous_slot_ms)
            worker.rebalancer.last_decision_ms = int(previous_slot_ms)
            worker._persist_snapshot()


def reload_manifests(
    worker: ExecutionWorker,
    manifest_config: Path | str | Mapping[str, Any] | ManifestRegistry | None = None,
) -> ManifestRegistry | None:
    """Config-only hot-swap for V4 portfolio worker; fail-closed unless completely flat."""
    with worker._lock:
        worker._assert_not_quarantined()
        if worker.live:
            raise ExecutionDisabledError("LIVE_HOT_SWAP_FORBIDDEN")
        if worker.pilot_enabled:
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
            active_cfg = worker.config.state_root / ACTIVE_MANIFESTS_RELPATH
            new_reg = loader.load_registry(active_cfg) if active_cfg.is_file() else None

        if new_reg is not None:
            if (
                new_reg.primary is not None
                and worker.config.trade_mode != TradeMode.SIMULATION.value
            ):
                raise ExecutionDisabledError("PORTFOLIO_REQUIRES_SIMULATION")
            validate_manifest_registry(
                new_reg,
                require_primary_layer3_eligible=(
                    new_reg.primary is not None
                    and worker.config.trade_mode == TradeMode.SIMULATION.value
                ),
            )

        cur_reg = worker.manifest_registry
        if cur_reg is None and worker.loaded_primary is not None:
            cur_reg = ManifestRegistry(primary=worker.loaded_primary)
        if _registry_identity_key(cur_reg) == _registry_identity_key(new_reg):
            return worker.manifest_registry

        open_pos, open_orders = worker._open_exposure_and_orders_locked()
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
            worker.manifest_registry,
            worker.loaded_primary,
            worker.portfolio_enabled,
            worker.policy,
            worker._engine,
            worker.rebalancer,
            worker._portfolio_cursor_ms,
        )
        prev_cursor_ms = worker.portfolio_cursor_ms
        prev_child_seq = max(
            worker.rebalancer.child_seq if worker.rebalancer is not None else 0,
            max((o.child_seq for o in worker._engine.orders.values()), default=0),
        )
        prev_marks = dict(worker._engine.last_marks)
        try:
            worker.manifest_registry = new_reg
            new_primary = (
                new_reg.primary
                if (
                    new_reg is not None
                    and new_reg.primary is not None
                    and worker.config.trade_mode == TradeMode.SIMULATION.value
                )
                else None
            )
            worker.loaded_primary = new_primary
            worker.portfolio_enabled = new_primary is not None
            if new_primary is not None:
                worker.policy = AutomationPolicy(
                    strategy_allowlist=(new_primary.strategy_id,),
                    max_isolated_leverage=max(
                        Decimal("1"),
                        new_primary.manifest.execution_profile.max_gross_leverage,
                    ),
                )
                ledger = worker.store.load_ledger()
                engine_cfg = build_portfolio_safety_config(
                    new_primary.manifest,
                    run_id=f"v4-{worker.config.build_pin}",
                    sink=ExecutionSinkKind.SYNTHETIC_LIVE,
                    initial_cash=worker.initial_cash,
                    config_hash=worker.config.build_pin,
                    daily_loss_limit_fraction=worker.policy.daily_loss_d1_fraction,
                )
                new_engine = ExecutionSafetyEngine(engine_cfg, ledger=ledger)
                new_rebalancer = PortfolioRebalancer(
                    new_primary,
                    engine=new_engine,
                    filter_resolver=worker.filter_resolver,
                    initial_cash=worker.initial_cash,
                    impact_bps=worker._rebalance_impact_bps,
                    sink=ExecutionSinkKind.SYNTHETIC_LIVE,
                )
                new_rebalancer.child_seq = prev_child_seq
                if prev_cursor_ms is not None:
                    new_rebalancer.last_decision_ms = prev_cursor_ms
                worker._portfolio_cursor_ms = prev_cursor_ms
                new_engine.last_marks.update(prev_marks)
                new_rebalancer.latest_marks.update(prev_marks)
                worker._engine = new_engine
                worker.rebalancer = new_rebalancer
                worker._bootstrap_or_recover(
                    persist=True,
                    allow_recovery=False,
                    record_portfolio_restart=False,
                )
            else:
                worker.rebalancer = None
                worker._portfolio_cursor_ms = prev_cursor_ms
                worker._persist_snapshot()
        except Exception:
            (
                worker.manifest_registry,
                worker.loaded_primary,
                worker.portfolio_enabled,
                worker.policy,
                worker._engine,
                worker.rebalancer,
                worker._portfolio_cursor_ms,
            ) = prev_state
            raise
        return worker.manifest_registry


def _has_hourly_window(
    frame: CrossAssetFrameV2, loaded: LoadedPortfolioPlugin, end_ms: int, count: int
) -> bool:
    if not count:
        return True
    for sym in loaded.manifest.symbols:
        bars = frame.bars.get(sym, {}).get("1h", ())
        if len(bars) < count:
            return False
        for i, bar in enumerate(reversed(bars[-count:])):
            if _bar_end_ms(bar) != end_ms - i * HOUR_MS:
                return False
    return True


def run_portfolio_cycle(
    worker: ExecutionWorker,
    frame: Any,
    *,
    marks: Any = None,
    atr_24h: Any = None,
    funding: Any = (),
) -> RebalanceCycleResult:
    """Drive the manifest-loaded ABI-V4 PortfolioRebalancer from completed frames."""
    with worker._lock:
        worker._assert_not_quarantined()
        if (
            worker.rebalancer is None
            or worker.loaded_primary is None
            or worker.config.trade_mode != TradeMode.SIMULATION.value
        ):
            raise ExecutionDisabledError("PORTFOLIO_REQUIRES_SIMULATION")
        validate_loaded_portfolio_plugin(worker.loaded_primary, require_layer3_eligible=True)
        if worker._kill_switch_armed or worker._engine.account_state not in (
            AccountState.ACTIVE,
            AccountState.READY,
        ):
            raise ExecutionDisabledError("PORTFOLIO_ACCOUNT_BLOCKED")
        hour_ms = frame.bar_cutoff_ms // HOUR_MS * HOUR_MS
        if worker._loaded_active_config_version is not None:
            loaded = worker.loaded_primary
            cold = plugin_needs_warmup(
                loaded, worker.rebalancer.state, hydrated_single_spec=worker._hydrated_single_spec
            )
            if cold:
                children = (
                    [c.loaded for c in loaded.plugin.children]
                    if isinstance(loaded.plugin, CompositePortfolioPlugin)
                    else [loaded]
                )
                if not all(
                    _has_hourly_window(frame, child, hour_ms, child.manifest.warmup_bars.get("1h", 0))
                    for child in children
                ):
                    hydrated, _ = hydrate_active_plugin_warmup(
                        state_root=worker.config.state_root,
                        loaded=loaded,
                        state=worker.rebalancer.state,
                        as_of_ms=hour_ms - HOUR_MS,
                    )
                    worker.rebalancer.state = hydrated
                    worker._last_hour_ms = hour_ms - HOUR_MS
            # A full bar count alone cannot bridge a gap after hydration or restart.
            if worker._last_hour_ms is not None and loaded.manifest.warmup_bars.get("1h", 0):
                count = (hour_ms - worker._last_hour_ms) // HOUR_MS
                if count < 0 or not _has_hourly_window(frame, loaded, hour_ms, count):
                    raise WarmupInsufficientError(
                        "WARMUP_INSUFFICIENT", f"non-contiguous history ending {hour_ms}"
                    )

        try:
            if (
                not isinstance(worker.rebalancer.plugin, CompositePortfolioPlugin)
                and worker._single_strategy_mode == "PAUSE_NEW_ENTRIES"
            ):
                from dataclasses import replace as dc_replace

                from quant_core.rebalancer.engine import _validate_funding_records
                from quant_core.strategy_contracts import require_contract

                if worker.rebalancer.last_decision_ms is not None:
                    require_contract(
                        frame.bar_cutoff_ms > worker.rebalancer.last_decision_ms,
                        "STALE_PORTFOLIO_CYCLE",
                        f"cutoff={frame.bar_cutoff_ms}<=last={worker.rebalancer.last_decision_ms}",
                    )
                _validate_funding_records(funding, frame.cycle_ms)
                resolved_marks = _extract_marks_from_frame(
                    frame, worker.loaded_primary.manifest.symbols, marks
                )
                resolved_atr = _estimate_atr_24h_from_frame(
                    frame, worker.loaded_primary.manifest.symbols, atr_24h
                )
                filter_specs_map: dict[str, dict[str, Decimal]] = {}
                for sym in worker.loaded_primary.manifest.symbols:
                    eff = worker.rebalancer.filter_resolver(sym, frame.bar_cutoff_ms)
                    if eff is not None:
                        filter_specs_map[sym] = {
                            "step_size": eff.lot_step,
                            "min_qty": eff.min_qty,
                            "min_notional": eff.min_notional,
                            "tick_size": eff.tick_size,
                            "min_notional_buffer": worker.rebalancer.profile.min_notional_buffer,
                        }
                prior_state = worker.rebalancer.state or worker.rebalancer.plugin.initial_state(
                    frame.cycle_ms
                )
                cur_positions = {
                    s: q for s, q in sorted(worker._engine.positions.items()) if q != ZERO
                }
                decision = worker.rebalancer.plugin.evaluate_portfolio_v2(
                    frame,
                    state=prior_state,
                    positions=cur_positions,
                    equity_usdt=None,
                    filter_specs=filter_specs_map,
                )
                prev_raw = (
                    (worker.rebalancer.latest_decision or {}).get("target_weights") or {}
                )
                equity_now = worker._engine.marked_nav(resolved_marks)
                clamped_w: dict[str, Decimal] = {}
                for s in worker.loaded_primary.manifest.symbols:
                    cur_q = worker._engine.positions.get(s, ZERO)
                    if cur_q == ZERO:
                        # Flat position (e.g. after FLATTEN_AND_PAUSE) must never reopen from stale prev_raw.
                        prev_w = ZERO
                    else:
                        cand_prev = Decimal(str(prev_raw.get(s, "0")))
                        if (cur_q > ZERO and cand_prev > ZERO) or (
                            cur_q < ZERO and cand_prev < ZERO
                        ):
                            prev_w = cand_prev
                        elif equity_now > ZERO and s in resolved_marks:
                            prev_w = (cur_q * resolved_marks[s]) / equity_now
                        else:
                            prev_w = ZERO
                    clamped_w[s] = _apply_mode_gate(
                        "PAUSE_NEW_ENTRIES",
                        prev_w,
                        decision.target_weights.get(s, ZERO),
                    )
                clamped_stops = {
                    s: px
                    for s, px in decision.catastrophe_stops.items()
                    if clamped_w.get(s, ZERO) != ZERO
                }
                clamped_dec = dc_replace(
                    decision,
                    target_weights=clamped_w,
                    catastrophe_stops=clamped_stops,
                )
                result = worker.rebalancer.rebalance_decision(
                    clamped_dec,
                    marks=resolved_marks,
                    atr_24h=resolved_atr,
                    funding=funding,
                    now_ms=frame.cycle_ms,
                    cycle_key_ms=frame.bar_cutoff_ms,
                    _commit_state=(decision.next_state or prior_state),
                )
            else:
                result = worker.rebalancer.run_cycle(
                    frame,
                    marks=marks,
                    atr_24h=atr_24h,
                    funding=funding,
                )
            worker._portfolio_cursor_ms = frame.bar_cutoff_ms
            if worker._loaded_active_config_version is not None:
                worker._last_hour_ms = hour_ms
                if not isinstance(worker.rebalancer.plugin, CompositePortfolioPlugin):
                    worker._hydrated_single_spec = worker.loaded_primary.spec_sha256
            worker._persist_snapshot()
            worker._acknowledge_reload()
        except Exception:
            worker._persistence_uncertain = True
            worker._quarantined_engine = worker._engine
            raise
        return result
