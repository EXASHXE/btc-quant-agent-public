"""Pure-stdlib PortfolioRebalancer engine orchestrating ABI-V4 onto ExecutionSafetyEngine."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any

from ..execution_kernel import (
    NS_PER_MS,
    TERMINAL_ORDER_STATES,
    ZERO,
    EffectiveFilterSpec,
    ExecutionEventLedger,
    ExecutionSafetyEngine,
    ExecutionSinkKind,
    IntentKind,
    ObservedAccountSnapshot,
    ObservedFundingRecord,
    SafetyEngineConfig,
    exact_decimal,
    parse_decimal,
    resolve_effective_filter,
)
from ..manifest_loader import LoadedPortfolioPlugin
from ..portfolio_v2 import (
    DEFAULT_MAX_GROSS_LEVERAGE,
    DEFAULT_MAX_LEG_LEVERAGE,
    HOLD_STRATEGY_IDS,
    PORTFOLIO_STATE_SYMBOL,
    CandidateManifestV2,
    ExecutionProfileSpecV2,
    PortfolioPluginV2,
    PortfolioTargetDecisionV2,
)
from ..strategy_contracts import DAY_MS, canonical_sha256, require_contract, require_exact_int
from ..strategy_v2 import (
    CrossAssetFrameV2,
    StrategyStateV2,
    format_canonical_decimal,
)
from .checkpoint import (
    _validate_funding_records,
    build_observed_account_snapshot,
    build_rebalancer_checkpoint,
    restore_rebalancer_checkpoint,
    restore_rebalancer_from_files,
    save_rebalancer_checkpoint,
)
from .execution import (
    execute_order,
    execute_phase1_exits,
    execute_phase2_entries,
    maintain_unchanged_stops,
)
from .flatten import flatten_all_positions
from .models import (
    _MAX_DAILY_STATS_DAYS,
    _MAX_RECENT_SUPPRESSED,
    DEFAULT_REBALANCE_IMPACT_BPS,
    FlattenResult,
    ProtectiveStopAction,
    RebalanceCycleResult,
    RebalanceOrderRecord,
    UnfillableSuppressedEvent,
    _DailyStats,
    _estimate_atr_24h_from_frame,
    _extract_marks_from_frame,
    _parse_symbol_extrema,
    build_portfolio_safety_config,
)
from .planner import (
    parse_cycle_marks,
    plan_rebalance_cycle,
    validate_decision_weights,
)
from .stops import ProtectiveStopMixin
from .venues import RebalanceVenueAdapter, SimulatedTakerVenue


class PortfolioRebalancer(ProtectiveStopMixin):
    """Strategy-agnostic ABI-V4 rebalancer over the frozen Gate J1 ExecutionSafetyEngine."""

    def __init__(
        self,
        loaded: LoadedPortfolioPlugin | PortfolioPluginV2,
        *,
        engine: ExecutionSafetyEngine | None = None,
        venue: RebalanceVenueAdapter | None = None,
        filter_resolver: Callable[[str, int], EffectiveFilterSpec | None] | None = None,
        execution_profile: ExecutionProfileSpecV2 | None = None,
        initial_cash: Decimal = Decimal("500"),
        impact_bps: Decimal = DEFAULT_REBALANCE_IMPACT_BPS,
        sink: ExecutionSinkKind = ExecutionSinkKind.SYNTHETIC_LIVE,
        start_ms: int | None = None,
        run_id: str | None = None,
        ledger_jsonl_path: Path | None = None,
        max_daily_stats_days: int = _MAX_DAILY_STATS_DAYS,
    ) -> None:
        if isinstance(loaded, LoadedPortfolioPlugin):
            self.manifest: CandidateManifestV2 = loaded.manifest
            self.plugin: PortfolioPluginV2 = loaded.plugin
            self.artifact_path: Path | None = loaded.artifact_path
            self.manifest_path: Path | None = loaded.manifest_path
        else:
            require_contract(isinstance(loaded, PortfolioPluginV2), "INVALID_PORTFOLIO_PLUGIN_V2")
            self.manifest = loaded.manifest_v2
            self.plugin = loaded
            self.artifact_path = None
            self.manifest_path = None

        require_contract(
            self.manifest.strategy_id not in HOLD_STRATEGY_IDS
            and self.plugin.manifest_v2.strategy_id not in HOLD_STRATEGY_IDS,
            "STRATEGY_ON_HOLD",
            self.manifest.strategy_id,
        )

        self._explicit_execution_profile: ExecutionProfileSpecV2 | None = execution_profile
        self.profile: ExecutionProfileSpecV2 = execution_profile or self.manifest.execution_profile
        require_contract(
            self.profile.max_gross_leverage <= DEFAULT_MAX_GROSS_LEVERAGE,
            "GROSS_LEVERAGE_CAP_BREACH",
            str(self.profile.max_gross_leverage),
        )
        require_contract(
            self.profile.max_leg_leverage <= DEFAULT_MAX_LEG_LEVERAGE,
            "LEG_LEVERAGE_CAP_BREACH",
            str(self.profile.max_leg_leverage),
        )
        require_contract(self.profile.rounding_mode == "ROUND_FLOOR", "ROUND_FLOOR_REQUIRED")

        self.filter_resolver = filter_resolver or resolve_effective_filter
        self.impact_bps = parse_decimal(impact_bps, name="impact_bps")
        self.initial_cash = parse_decimal(initial_cash, name="initial_cash")

        if engine is None:
            cfg = build_portfolio_safety_config(
                self.manifest,
                run_id=run_id or f"v4-{self.manifest.strategy_id}-{self.manifest.spec_sha256[:8]}",
                sink=sink,
                initial_cash=self.initial_cash,
            )
            ledger = (
                ExecutionEventLedger(jsonl_path=Path(ledger_jsonl_path))
                if ledger_jsonl_path is not None
                else None
            )
            engine = ExecutionSafetyEngine(cfg, ledger=ledger)
            if start_ms is not None:
                engine.bootstrap_and_reconcile(checkpoint_ns=start_ms * NS_PER_MS)
        self.engine: ExecutionSafetyEngine = engine
        self._owns_venue: bool = venue is None
        self.venue: RebalanceVenueAdapter = (
            venue
            if venue is not None
            else SimulatedTakerVenue(
                initial_cash=self.engine.config.initial_cash,
                impact_bps=self.impact_bps,
            )
        )

        # Restart-safe state (symbol="PORTFOLIO") and monotonic counters.
        self.state: StrategyStateV2 | None = None
        self.last_decision_ms: int | None = None
        self.child_seq: int = 0
        self.cycle_count: int = 0
        self.latest_decision: dict[str, Any] | None = None
        self.latest_marks: dict[str, Decimal] = {}
        self.suppressed_counts: dict[str, int] = {}
        self.recent_suppressed: list[dict[str, Any]] = []
        self.daily_stats: dict[int, _DailyStats] = {}
        self._max_daily_stats_days: int = require_exact_int(
            max_daily_stats_days, "max_daily_stats_days", minimum=1
        )
        self._memo_state_obj: StrategyStateV2 | None = None
        self._memo_state_sha256: str | None = None
        self._memo_state_json: str | None = None
        self._active_stop_px: dict[str, Decimal] = {}
        self._avg_entry_px: dict[str, Decimal] = {}
        self.pending_cancel_stop_ids: dict[str, list[str]] = {}
        self._reconcile_avg_entry_px_from_engine()

    def _clear_state_memo(self) -> None:
        self._memo_state_obj = None
        self._memo_state_sha256 = None
        self._memo_state_json = None

    def _cached_state_sha256(self) -> str | None:
        st = self.state
        if st is None:
            return None
        if st is self._memo_state_obj and self._memo_state_sha256 is not None:
            return self._memo_state_sha256
        sha = st.state_sha256
        self._memo_state_obj = st
        self._memo_state_sha256 = sha
        self._memo_state_json = None
        return sha

    def _cached_state_json(self) -> str | None:
        st = self.state
        if st is None:
            return None
        if st is self._memo_state_obj and self._memo_state_json is not None:
            return self._memo_state_json
        raw_json = st.to_json()
        sha = (
            self._memo_state_sha256
            if st is self._memo_state_obj and self._memo_state_sha256 is not None
            else st.state_sha256
        )
        self._memo_state_obj = st
        self._memo_state_sha256 = sha
        self._memo_state_json = raw_json
        return raw_json

    def prune_daily_stats(self, max_days: int | None = None) -> int:
        """Bound ``self.daily_stats`` to the most recent ``max_days`` UTC days."""
        limit = (
            self._max_daily_stats_days
            if max_days is None
            else require_exact_int(max_days, "max_days", minimum=1)
        )
        excess = len(self.daily_stats) - limit
        if excess <= 0:
            return 0
        for old_day in sorted(self.daily_stats)[:excess]:
            del self.daily_stats[old_day]
        return excess

    def _open_exit_order_ids(self, symbol: str) -> tuple[str, ...]:
        return tuple(
            cid
            for cid, o in sorted(self.engine.orders.items())
            if o.symbol == symbol
            and o.intent_kind in (IntentKind.EXIT, IntentKind.FLATTEN, IntentKind.EMERGENCY_REDUCE)
            and o.state not in TERMINAL_ORDER_STATES
        )

    def _next_seq(self) -> int:
        self.child_seq += 1
        return self.child_seq

    def _ns(self, ts_ms: int) -> int:
        return max(ts_ms * NS_PER_MS, self.engine._last_processing_ns + 1_000)

    def _record_suppressed(
        self,
        event: UnfillableSuppressedEvent,
        daily: _DailyStats,
        out_list: list[UnfillableSuppressedEvent],
    ) -> None:
        out_list.append(event)
        self.suppressed_counts[event.symbol] = self.suppressed_counts.get(event.symbol, 0) + 1
        daily.suppressed_by_symbol[event.symbol] = (
            daily.suppressed_by_symbol.get(event.symbol, 0) + 1
        )
        daily.suppressed_notional_by_symbol_usdt[event.symbol] = (
            daily.suppressed_notional_by_symbol_usdt.get(event.symbol, ZERO)
            + event.raw_notional_usdt
        )
        self.recent_suppressed.append(event.to_dict())
        if len(self.recent_suppressed) > _MAX_RECENT_SUPPRESSED:
            del self.recent_suppressed[:-_MAX_RECENT_SUPPRESSED]

    def _execute_order(
        self,
        *,
        phase: str,
        symbol: str,
        side: int,
        intent_kind: IntentKind,
        qty: Decimal,
        ref_px: Decimal,
        stop_px: Decimal,
        eff: EffectiveFilterSpec,
        marks: Mapping[str, Decimal],
        now_ms: int,
        signal_tag: str,
        executed_orders: list[RebalanceOrderRecord],
    ) -> tuple[bool, Decimal, Decimal, Decimal, str | None]:
        """Admit, submit, ACK, and book fills for one ENTRY / EXIT / FLATTEN order."""
        return execute_order(
            self,
            phase=phase,
            symbol=symbol,
            side=side,
            intent_kind=intent_kind,
            qty=qty,
            ref_px=ref_px,
            stop_px=stop_px,
            eff=eff,
            marks=marks,
            now_ms=now_ms,
            signal_tag=signal_tag,
            executed_orders=executed_orders,
        )

    @exact_decimal
    def rebalance_decision(
        self,
        decision: PortfolioTargetDecisionV2,
        *,
        marks: Mapping[str, Decimal | str | int],
        atr_24h: Mapping[str, Decimal | None] | None = None,
        funding: Sequence[tuple[int, str, Decimal, Decimal]] = (),
        now_ms: int | None = None,
        cycle_key_ms: int | None = None,
        stop_extrema: Mapping[str, Any] | None = None,
        _commit_state: StrategyStateV2 | None = None,
    ) -> RebalanceCycleResult:
        """Translate a PortfolioTargetDecisionV2 onto ExecutionSafetyEngine with strict invariants."""
        require_contract(isinstance(decision, PortfolioTargetDecisionV2), "INVALID_PORTFOLIO_DECISION")
        require_contract(
            decision.strategy_id == self.manifest.strategy_id
            and decision.spec_sha256 == self.manifest.spec_sha256,
            "DECISION_MANIFEST_MISMATCH",
        )
        t_ms = (
            decision.decision_ms
            if now_ms is None
            else require_exact_int(now_ms, "now_ms", minimum=1)
        )
        require_contract(decision.decision_ms <= t_ms, "FUTURE_DECISION_TIMESTAMP")

        # F6: Validate ALL funding records BEFORE mutating any engine, venue, or daily state.
        validated_funding = _validate_funding_records(funding, t_ms)
        effective_weights, max_gross_cap, max_leg_cap = validate_decision_weights(
            decision, self.profile
        )

        all_symbols = sorted(
            set(self.manifest.symbols)
            | set(effective_weights.keys())
            | {s for s, q in self.engine.positions.items() if q != ZERO}
        )
        parsed_marks = parse_cycle_marks(all_symbols, marks)
        if stop_extrema is not None:
            _parse_symbol_extrema(stop_extrema)
        # Resolve ALL planning filter lookups BEFORE mutating marks, funding, rollover, or daily state.
        resolved_filters: dict[str, EffectiveFilterSpec | None] = {
            sym: self.filter_resolver(sym, t_ms) for sym in all_symbols
        }

        self.engine.last_marks.update(parsed_marks)
        self.latest_marks.update(parsed_marks)

        utc_day = t_ms // DAY_MS
        if self.engine.last_utc_day is not None and utc_day > self.engine.last_utc_day:
            self.engine.on_utc_midnight_rollover(
                new_day_ns=self._ns(t_ms),
                marks=parsed_marks,
            )

        cycle_funding = self._apply_funding_records(validated_funding)

        if stop_extrema is not None:
            self.check_stop_triggers(stop_extrema, now_ms=t_ms)

        equity_before = self.engine.marked_nav(parsed_marks)
        require_contract(equity_before > ZERO, "NONPOSITIVE_EQUITY")

        decision_canon = decision.to_canonical_dict()
        decision_sha = canonical_sha256(decision_canon)

        daily = self.daily_stats.get(utc_day)
        if daily is None:
            daily = _DailyStats(
                utc_day=utc_day,
                start_equity_usdt=equity_before,
                end_equity_usdt=equity_before,
            )
            self.daily_stats[utc_day] = daily
            self.prune_daily_stats()
        daily.funding_usdt += cycle_funding
        key_ms = decision.decision_ms if cycle_key_ms is None else cycle_key_ms
        daily.cycles[str(key_ms)] = decision_sha

        executed_orders: list[RebalanceOrderRecord] = []
        stop_actions: list[ProtectiveStopAction] = []

        # F4: Retry canceling any previously refused old protective stops first.
        self._retry_pending_cancel_stops(now_ms=t_ms, stop_actions=stop_actions)

        plan = plan_rebalance_cycle(
            self,
            decision=decision,
            all_symbols=all_symbols,
            effective_weights=effective_weights,
            parsed_marks=parsed_marks,
            equity_before=equity_before,
            max_leg_cap=max_leg_cap,
            max_gross_cap=max_gross_cap,
            t_ms=t_ms,
            daily=daily,
            resolved_filters=resolved_filters,
        )

        atr_map = atr_24h or {}
        signal_tag = f"reb:{decision.decision_ms}:{self.cycle_count + 1}"
        touched_symbols: set[str] = set()

        f1, s1, t1 = execute_phase1_exits(
            self,
            phase1_exits=plan.phase1_exits,
            decision=decision,
            parsed_marks=parsed_marks,
            atr_map=atr_map,
            t_ms=t_ms,
            signal_tag=signal_tag,
            executed_orders=executed_orders,
            stop_actions=stop_actions,
            faults=plan.faults,
            touched_symbols=touched_symbols,
        )
        f2, s2, t2 = execute_phase2_entries(
            self,
            phase2_entries=plan.phase2_entries,
            decision=decision,
            parsed_marks=parsed_marks,
            atr_map=atr_map,
            max_leg_cap=max_leg_cap,
            max_gross_cap=max_gross_cap,
            t_ms=t_ms,
            signal_tag=signal_tag,
            daily=daily,
            executed_orders=executed_orders,
            stop_actions=stop_actions,
            suppressed_events=plan.suppressed_events,
            faults=plan.faults,
            touched_symbols=touched_symbols,
        )
        f3, s3, t3 = maintain_unchanged_stops(
            self,
            all_symbols=all_symbols,
            touched_symbols=touched_symbols,
            filters_by_sym=plan.filters_by_sym,
            decision=decision,
            parsed_marks=parsed_marks,
            atr_map=atr_map,
            t_ms=t_ms,
            signal_tag=signal_tag,
            executed_orders=executed_orders,
            stop_actions=stop_actions,
            faults=plan.faults,
        )
        cycle_fees = f1 + f2 + f3
        cycle_slippage = s1 + s2 + s3
        cycle_turnover = t1 + t2 + t3

        equity_after = self.engine.marked_nav(parsed_marks)
        positions_after = {s: q for s, q in sorted(self.engine.positions.items()) if q != ZERO}
        realized_weights: dict[str, Decimal] = {}
        gross_lev = ZERO
        max_leg_lev = ZERO
        for sym in all_symbols:
            q = positions_after.get(sym, ZERO)
            rw = (q * parsed_marks[sym] / equity_after) if equity_after > ZERO else ZERO
            realized_weights[sym] = rw
            gross_lev += abs(rw)
            max_leg_lev = max(max_leg_lev, abs(rw))

        daily.end_equity_usdt = equity_after
        daily.fees_usdt += cycle_fees
        daily.slippage_usdt += cycle_slippage
        daily.turnover_usdt += cycle_turnover
        daily.orders_executed += len(executed_orders)

        self.cycle_count += 1
        self.last_decision_ms = decision.decision_ms
        self.latest_decision = {
            **decision_canon,
            "as_of_ms": decision.decision_ms,
            "equity_after_usdt": format_canonical_decimal(equity_after),
            "realized_weights": {
                s: format_canonical_decimal(w) for s, w in sorted(realized_weights.items())
            },
            "marks": {s: format_canonical_decimal(p) for s, p in sorted(parsed_marks.items())},
            "suppressed_count": len(plan.suppressed_events),
        }

        if _commit_state is not None:
            self.state = _commit_state

        state_sha: str | None = None
        if self.state is not None:
            if (
                self.state is decision.next_state
                and decision_canon.get("next_state_sha256") is not None
            ):
                state_sha = str(decision_canon["next_state_sha256"])
                if self._memo_state_obj is not self.state:
                    self._memo_state_obj = self.state
                    self._memo_state_sha256 = state_sha
                    self._memo_state_json = None
                else:
                    self._memo_state_sha256 = state_sha
            else:
                state_sha = self._cached_state_sha256()

        return RebalanceCycleResult(
            strategy_id=self.manifest.strategy_id,
            strategy_version=self.manifest.strategy_version,
            spec_sha256=self.manifest.spec_sha256,
            decision_ms=decision.decision_ms,
            decision_sha256=decision_sha,
            equity_before_usdt=equity_before,
            equity_after_usdt=equity_after,
            fees_usdt=cycle_fees,
            slippage_usdt=cycle_slippage,
            funding_usdt=cycle_funding,
            turnover_usdt=cycle_turnover,
            executed_orders=tuple(executed_orders),
            protective_stop_actions=tuple(stop_actions),
            suppressed=tuple(plan.suppressed_events),
            deadband_held=tuple(sorted(plan.deadband_held)),
            positions_after=MappingProxyType(positions_after),
            realized_weights_after=MappingProxyType(realized_weights),
            gross_leverage_after=gross_lev,
            max_leg_leverage_after=max_leg_lev,
            uncovered_protection_qty=self.engine.total_uncovered_protection_qty(),
            state_sha256=state_sha,
            account_state=self.engine.account_state,
            pending_cancel_stop_ids=self._pending_cancel_snapshot(),
            faults=tuple(plan.faults),
        )

    def _apply_funding_records(
        self, validated_funding: Sequence[tuple[int, str, Decimal, Decimal]]
    ) -> Decimal:
        cycle_funding = ZERO
        for f_ms, f_sym, f_rate_d, f_mark_d in validated_funding:
            pos_q = self.engine.positions.get(f_sym, ZERO)
            if pos_q == ZERO:
                continue
            cashflow = -pos_q * f_mark_d * f_rate_d
            f_ns = self._ns(f_ms)
            rec = ObservedFundingRecord(
                settlement_id=f"fund:{f_sym}:{f_ms}",
                symbol=f_sym,
                settlement_ns=f_ns,
                signed_position_qty=pos_q,
                funding_rate=f_rate_d,
                mark_px=f_mark_d,
                mark_available_ns=f_ns,
                observed_funding=cashflow,
            )
            if self.engine.on_funding_settlement(rec):
                if isinstance(self.venue, SimulatedTakerVenue):
                    self.venue.apply_funding(rec)
                cycle_funding += cashflow
        return cycle_funding

    @exact_decimal
    def run_cycle(
        self,
        frame: CrossAssetFrameV2,
        *,
        marks: Mapping[str, Decimal | str | int] | None = None,
        atr_24h: Mapping[str, Decimal | str | int] | None = None,
        funding: Sequence[tuple[int, str, Decimal, Decimal]] = (),
        stop_extrema: Mapping[str, Any] | None = None,
    ) -> RebalanceCycleResult:
        """Evaluate PortfolioPluginV2 causally on frame, advance StrategyStateV2, and rebalance."""
        require_contract(isinstance(frame, CrossAssetFrameV2), "INVALID_CROSS_ASSET_FRAME_V2")
        if self.last_decision_ms is not None:
            require_contract(
                frame.bar_cutoff_ms > self.last_decision_ms,
                "STALE_PORTFOLIO_CYCLE",
                f"cutoff={frame.bar_cutoff_ms}<=last={self.last_decision_ms}",
            )
        # F6: Fail closed on future/invalid funding BEFORE advancing plugin/strategy state.
        _validate_funding_records(funding, frame.cycle_ms)

        all_syms = tuple(
            sorted(
                set(self.manifest.symbols)
                | {s for s, q in self.engine.positions.items() if q != ZERO}
            )
        )
        resolved_marks = _extract_marks_from_frame(frame, all_syms, marks)
        resolved_atr = _estimate_atr_24h_from_frame(frame, all_syms, atr_24h)

        filter_specs_map: dict[str, dict[str, Decimal]] = {}
        for sym in self.manifest.symbols:
            eff = self.filter_resolver(sym, frame.bar_cutoff_ms)
            if eff is not None:
                filter_specs_map[sym] = {
                    "step_size": eff.lot_step,
                    "min_qty": eff.min_qty,
                    "min_notional": eff.min_notional,
                    "tick_size": eff.tick_size,
                    "min_notional_buffer": self.profile.min_notional_buffer,
                }

        prior_state = self.state or self.plugin.initial_state(frame.cycle_ms)
        require_contract(
            prior_state.symbol == PORTFOLIO_STATE_SYMBOL
            and prior_state.spec_sha256 == self.manifest.spec_sha256,
            "PORTFOLIO_STATE_IDENTITY_MISMATCH",
        )
        cur_positions = MappingProxyType(
            {s: q for s, q in sorted(self.engine.positions.items()) if q != ZERO}
        )
        # Keep signal evaluation capital-tier-agnostic (matching PortfolioShadowLaneV2) so
        # PortfolioRebalancer owns honest ROUND_FLOOR + min_notional*buffer suppression and
        # Live vs Shadow 4-way attribution preserves exact 100% signal parity.
        decision = self.plugin.evaluate_portfolio_v2(
            frame,
            state=prior_state,
            positions=cur_positions,
            equity_usdt=None,
            filter_specs=filter_specs_map,
        )
        require_contract(isinstance(decision, PortfolioTargetDecisionV2), "INVALID_PORTFOLIO_DECISION")
        next_state = decision.next_state or prior_state
        require_contract(
            next_state.symbol == PORTFOLIO_STATE_SYMBOL
            and next_state.strategy_id == self.manifest.strategy_id
            and next_state.strategy_version == self.manifest.strategy_version
            and next_state.spec_sha256 == self.manifest.spec_sha256,
            "NEXT_STATE_IDENTITY_MISMATCH",
        )
        require_contract(
            next_state.state_version >= prior_state.state_version
            and next_state.updated_ms >= prior_state.updated_ms
            and next_state.updated_ms <= frame.cycle_ms,
            "NON_MONOTONIC_PORTFOLIO_STATE",
        )
        return self.rebalance_decision(
            decision,
            marks=resolved_marks,
            atr_24h=resolved_atr,
            funding=funding,
            now_ms=frame.cycle_ms,
            cycle_key_ms=frame.bar_cutoff_ms,
            stop_extrema=stop_extrema,
            _commit_state=next_state,
        )

    def flatten_all(
        self,
        *,
        now_ms: int,
        marks: Mapping[str, Decimal | str | int] | None = None,
    ) -> FlattenResult:
        """Close all open portfolio positions via REDUCE_ONLY FLATTEN with honest F5 verification."""
        return flatten_all_positions(self, now_ms=now_ms, marks=marks)

    def record_restart(self, now_ms: int) -> None:
        """Track process restart count on the active UTC day for 4-way attribution."""
        utc_day = require_exact_int(now_ms, "now_ms", minimum=1) // DAY_MS
        daily = self.daily_stats.get(utc_day)
        if daily is not None:
            daily.restart_count += 1

    def checkpoint(self) -> dict[str, Any]:
        """Build JSON-canonical restart-safe checkpoint including StrategyStateV2 & F7 profile."""
        return build_rebalancer_checkpoint(self)

    def restore(
        self,
        data: Mapping[str, Any],
        *,
        execution_profile: ExecutionProfileSpecV2 | None = None,
    ) -> None:
        """Restore checkpoint fail-closed, verifying manifest hashes, F7 execution profile, and state."""
        restore_rebalancer_checkpoint(self, data, execution_profile=execution_profile)

    def save_checkpoint(
        self, checkpoint_path: Path, *, ledger_jsonl_path: Path | None = None
    ) -> None:
        """Atomically persist checkpoint JSON (and optional JSONL ledger snapshot) for recovery."""
        save_rebalancer_checkpoint(self, checkpoint_path, ledger_jsonl_path=ledger_jsonl_path)

    @classmethod
    def restore_from_files(
        cls,
        loaded: LoadedPortfolioPlugin | PortfolioPluginV2,
        *,
        checkpoint_path: Path,
        ledger_jsonl_path: Path,
        config: SafetyEngineConfig | None = None,
        venue: RebalanceVenueAdapter | None = None,
        filter_resolver: Callable[[str, int], EffectiveFilterSpec | None] | None = None,
        execution_profile: ExecutionProfileSpecV2 | None = None,
        impact_bps: Decimal = DEFAULT_REBALANCE_IMPACT_BPS,
    ) -> PortfolioRebalancer:
        """Restore engine from JSONL ledger + checkpoint JSON ready for EXEC-08 recovery."""
        return restore_rebalancer_from_files(
            cls,
            loaded,
            checkpoint_path=checkpoint_path,
            ledger_jsonl_path=ledger_jsonl_path,
            config=config,
            venue=venue,
            filter_resolver=filter_resolver,
            execution_profile=execution_profile,
            impact_bps=impact_bps,
        )

    def build_observed_snapshot(self, *, checkpoint_ns: int) -> ObservedAccountSnapshot:
        """Return observed account snapshot for EXEC-08 reconciliation."""
        return build_observed_account_snapshot(self, checkpoint_ns=checkpoint_ns)
