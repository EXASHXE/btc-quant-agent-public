"""Pure-stdlib PortfolioRebalancer engine orchestrating ABI-V4 onto ExecutionSafetyEngine."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any

from ..execution_kernel import (
    BPS_SCALE,
    NS_PER_MS,
    ONE,
    TERMINAL_ORDER_STATES,
    ZERO,
    AccountState,
    DataDomain,
    EffectiveFilterSpec,
    ExecutionEventLedger,
    ExecutionSafetyEngine,
    ExecutionSinkKind,
    IntentKind,
    ObservedAccountSnapshot,
    ObservedFundingRecord,
    OrderState,
    OrderType,
    SafetyEngineConfig,
    SignalIntent,
    TimeInForce,
    exact_decimal,
    floor_qty_to_grid,
    parse_decimal,
    resolve_effective_filter,
)
from ..manifest_loader import LoadedPortfolioPlugin
from ..portfolio_v2 import (
    DEFAULT_MAX_GROSS_LEVERAGE,
    DEFAULT_MAX_LEG_LEVERAGE,
    PORTFOLIO_STATE_SYMBOL,
    CandidateManifestV2,
    ExecutionProfileSpecV2,
    PortfolioPluginV2,
    PortfolioTargetDecisionV2,
)
from ..strategy_contracts import DAY_MS, require_contract, require_exact_int
from ..strategy_v2 import (
    CrossAssetFrameV2,
    StrategyStateV2,
    format_canonical_decimal,
    parse_strict_decimal,
)
from .checkpoint import (
    _validate_funding_records,
    build_observed_account_snapshot,
    build_rebalancer_checkpoint,
    restore_rebalancer_checkpoint,
    restore_rebalancer_from_files,
    save_rebalancer_checkpoint,
)
from .models import (
    _MAX_RECENT_SUPPRESSED,
    _RISK_EPSILON,
    DEFAULT_REBALANCE_IMPACT_BPS,
    FlattenResult,
    FlattenSymbolStatus,
    ProtectiveStopAction,
    RebalanceCycleResult,
    RebalanceOrderRecord,
    UnfillableSuppressedEvent,
    _DailyStats,
    _estimate_atr_24h_from_frame,
    _extract_marks_from_frame,
    build_portfolio_safety_config,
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
        self._active_stop_px: dict[str, Decimal] = {}
        self._avg_entry_px: dict[str, Decimal] = {}
        self.pending_cancel_stop_ids: dict[str, list[str]] = {}
        self._reconcile_avg_entry_px_from_engine()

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

    @exact_decimal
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
        reduce_only = intent_kind in (
            IntentKind.EXIT,
            IntentKind.FLATTEN,
            IntentKind.EMERGENCY_REDUCE,
        )
        seq = self._next_seq()
        now_ns = self._ns(now_ms)

        if reduce_only:
            req_risk_usdt = ZERO
            intent_stop = ZERO
        else:
            # Match evaluate_order_sizing unit_risk exactly; add tiny epsilon so target_qty
            # governs raw_qty cleanly with zero Decimal division rounding drift.
            entry_px = ref_px * (ONE + Decimal(side) * self.impact_bps / BPS_SCALE)
            unit_risk = abs(entry_px - stop_px)
            require_contract(unit_risk > ZERO, "INVALID_STOP_UNIT_RISK", symbol)
            req_risk_usdt = qty * unit_risk + _RISK_EPSILON
            intent_stop = stop_px

        signal = SignalIntent(
            strategy_hash=self.manifest.spec_sha256,
            signal_id=f"{signal_tag}:{symbol}:{intent_kind.value}:{seq}",
            symbol=symbol,
            side=side,
            origin_ms=now_ms,
            feature_asof_ms=now_ms,
            decision_reference_px=ref_px,
            decision_mark=marks.get(symbol, ref_px),
            decision_mid=ref_px,
            requested_risk_usdt=req_risk_usdt,
            target_qty=qty,
            stop_px=intent_stop,
            exit_policy_id="PORTFOLIO_REBALANCE_V4",
            sizing_policy_hash=self.manifest.spec_sha256,
            intent_kind=intent_kind,
            order_type=OrderType.MARKET,
            tif=TimeInForce.IOC,
            reduce_only=reduce_only,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            ttl_ms=None,
        )
        adm = self.engine.admit_and_reserve_order(
            signal=signal,
            filter_spec=eff,
            now_ns=now_ns,
            child_seq=seq,
            marks=marks,
            entry_impact_bps=self.impact_bps,
            entry_fee_bps=eff.taker_fee_bps,
            quantize_stop=False,
        )
        if not adm.admitted or adm.client_order_id is None or adm.order_request is None:
            return False, ZERO, ZERO, ZERO, None

        cid = adm.client_order_id
        self.engine.mark_submitted(cid, submit_ns=self._ns(now_ms))
        res = self.venue.submit_order(
            adm.order_request,
            ref_px=ref_px,
            filter_spec=eff,
            now_ms=now_ms,
        )
        if not res.accepted or res.order_state == OrderState.REJECTED:
            self.engine.on_order_reject(
                cid,
                event_ns=self._ns(now_ms),
                reason=res.reject_reason or "VENUE_REJECTED",
            )
            executed_orders.append(
                RebalanceOrderRecord(
                    seq=len(executed_orders) + 1,
                    phase=phase,
                    symbol=symbol,
                    side=side,
                    intent_kind=intent_kind,
                    reduce_only=reduce_only,
                    client_order_id=cid,
                    qty=adm.order_request.qty,
                    ref_px=ref_px,
                    fill_px=None,
                    fee_usdt=ZERO,
                    slippage_usdt=ZERO,
                    stop_px=None if reduce_only else stop_px,
                    order_state=OrderState.REJECTED,
                )
            )
            return False, ZERO, ZERO, ZERO, adm.intent_id

        if res.order_state == OrderState.SUBMIT_UNKNOWN:
            self.engine.on_submit_unknown(
                cid,
                event_ns=self._ns(now_ms),
                reason=res.reject_reason or "SUBMIT_UNKNOWN",
            )
            return False, ZERO, ZERO, ZERO, adm.intent_id

        ack_ns = self._ns(now_ms)
        self.engine.on_order_ack(
            cid,
            ack_ns=ack_ns,
            exchange_event_ns=res.exchange_event_ns or ack_ns,
        )

        total_fee = ZERO
        total_slippage = ZERO
        total_turnover = ZERO
        weighted_px_sum = ZERO
        total_filled = ZERO
        for fill in res.fills:
            prev_pos = self.engine.positions.get(fill.symbol, ZERO)
            recv_ns = self._ns(now_ms)
            self.engine.on_fill(fill, receive_ns=recv_ns, processing_ns=recv_ns)
            self._update_avg_entry_px(
                symbol=fill.symbol,
                prev_pos=prev_pos,
                fill_side=fill.side,
                fill_qty=fill.fill_qty,
                fill_px=fill.fill_px,
            )
            total_fee += fill.fee_usdt
            total_slippage += Decimal(side) * (fill.fill_px - ref_px) * fill.fill_qty
            total_turnover += fill.fill_qty * fill.fill_px
            weighted_px_sum += fill.fill_qty * fill.fill_px
            total_filled += fill.fill_qty

        avg_fill_px = (weighted_px_sum / total_filled) if total_filled > ZERO else None
        executed_orders.append(
            RebalanceOrderRecord(
                seq=len(executed_orders) + 1,
                phase=phase,
                symbol=symbol,
                side=side,
                intent_kind=intent_kind,
                reduce_only=reduce_only,
                client_order_id=cid,
                qty=adm.order_request.qty,
                ref_px=ref_px,
                fill_px=avg_fill_px,
                fee_usdt=total_fee,
                slippage_usdt=total_slippage,
                stop_px=None if reduce_only else stop_px,
                order_state=self.engine.orders[cid].state,
            )
        )
        return True, total_fee, total_slippage, total_turnover, adm.intent_id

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
        t_ms = decision.decision_ms if now_ms is None else require_exact_int(now_ms, "now_ms", minimum=1)
        require_contract(decision.decision_ms <= t_ms, "FUTURE_DECISION_TIMESTAMP")

        # F6: Validate ALL funding records BEFORE mutating any engine, venue, or daily state.
        validated_funding = _validate_funding_records(funding, t_ms)

        # Zero-tolerance leverage cap verification before any execution.
        max_gross_cap = min(
            self.profile.max_gross_leverage,
            decision.max_gross_leverage,
            DEFAULT_MAX_GROSS_LEVERAGE,
        )
        max_leg_cap = min(
            self.profile.max_leg_leverage,
            decision.max_leg_leverage,
            DEFAULT_MAX_LEG_LEVERAGE,
        )
        effective_weights: dict[str, Decimal] = {}
        gross_requested = ZERO
        for sym, raw_w in sorted(decision.target_weights.items()):
            w = ZERO if (self.profile.btc_policy == "exclude" and sym == "BTCUSDT") else raw_w
            require_contract(abs(w) <= max_leg_cap, "LEG_LEVERAGE_CAP_BREACH", sym)
            effective_weights[sym] = w
            gross_requested += abs(w)
        require_contract(gross_requested <= max_gross_cap, "GROSS_LEVERAGE_CAP_BREACH", str(gross_requested))

        # Parse marks for all manifest, decision, and currently held symbols.
        all_symbols = sorted(
            set(self.manifest.symbols)
            | set(effective_weights.keys())
            | {s for s, q in self.engine.positions.items() if q != ZERO}
        )
        parsed_marks: dict[str, Decimal] = {}
        for sym in all_symbols:
            require_contract(sym in marks, "MISSING_MARK_PRICE", sym)
            px = parse_strict_decimal(marks[sym], f"marks[{sym}]", positive=True)
            assert px is not None
            parsed_marks[sym] = px
        self.engine.last_marks.update(parsed_marks)
        self.latest_marks.update(parsed_marks)

        # Apply UTC midnight rollover if day advanced.
        utc_day = t_ms // DAY_MS
        if self.engine.last_utc_day is not None and utc_day > self.engine.last_utc_day:
            self.engine.on_utc_midnight_rollover(
                new_day_ns=self._ns(t_ms),
                marks=parsed_marks,
            )

        # Apply causal funding settlements before rebalancing (all records pre-validated above).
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

        # Optional F1 stop-trigger replay before planning this cycle.
        if stop_extrema is not None:
            self.check_stop_triggers(stop_extrema, now_ms=t_ms)

        equity_before = self.engine.marked_nav(parsed_marks)
        require_contract(equity_before > ZERO, "NONPOSITIVE_EQUITY")

        daily = self.daily_stats.get(utc_day)
        if daily is None:
            daily = _DailyStats(
                utc_day=utc_day,
                start_equity_usdt=equity_before,
                end_equity_usdt=equity_before,
            )
            self.daily_stats[utc_day] = daily
        daily.funding_usdt += cycle_funding
        key_ms = decision.decision_ms if cycle_key_ms is None else cycle_key_ms
        daily.cycles[str(key_ms)] = decision.decision_sha256

        # Plan Phase 1 (REDUCE_ONLY exits) and Phase 2 (ENTRY orders) across all symbols.
        # ZERO cross-bar residual debt: each bar translates target_weights * equity / ref_px freshly.
        suppressed_events: list[UnfillableSuppressedEvent] = []
        deadband_held: list[str] = []
        executed_orders: list[RebalanceOrderRecord] = []
        stop_actions: list[ProtectiveStopAction] = []
        faults: list[dict[str, Any]] = []

        # F4: Retry canceling any previously refused old protective stops first.
        self._retry_pending_cancel_stops(now_ms=t_ms, stop_actions=stop_actions)

        # Planned actions keyed by symbol:
        # phase1_exits: (sym, exit_side, exit_qty, is_full_close, eff)
        # phase2_entries: (sym, entry_side, target_abs_qty, is_add_delta, eff, target_w)
        phase1_exits: list[tuple[str, int, Decimal, bool, EffectiveFilterSpec]] = []
        phase2_entries: list[tuple[str, int, Decimal, bool, EffectiveFilterSpec, Decimal]] = []
        filters_by_sym: dict[str, EffectiveFilterSpec] = {}
        atr_map = atr_24h or {}
        cur_gross_weight = sum(
            (abs(self.engine.positions.get(s, ZERO)) * parsed_marks[s] / equity_before for s in all_symbols),
            ZERO,
        )

        for sym in all_symbols:
            ref_px = parsed_marks[sym]
            eff = self.filter_resolver(sym, t_ms)
            cur_qty = self.engine.positions.get(sym, ZERO)
            w = effective_weights.get(sym, ZERO)

            if eff is None:
                if cur_qty != ZERO and w == ZERO:
                    # F5: Never silently skip an open position targeting 0 when filter is unavailable!
                    faults.append(
                        {
                            "severity": "ERROR",
                            "code": "FILTER_UNAVAILABLE_EXIT_BLOCKED",
                            "symbol": sym,
                            "target_weight": "0",
                            "remaining_qty": format_canonical_decimal(cur_qty),
                            "detail": "filter_resolver returned None for open position targeting zero",
                        }
                    )
                    self._record_suppressed(
                        UnfillableSuppressedEvent(
                            symbol=sym,
                            decision_ms=decision.decision_ms,
                            reason="FILTER_UNAVAILABLE_EXIT_BLOCKED",
                            action="EXIT_BLOCKED_HOLD_PROTECTED",
                            target_weight=ZERO,
                            equity_usdt=equity_before,
                            ref_px=ref_px,
                            raw_qty=abs(cur_qty),
                            floored_qty=ZERO,
                            raw_notional_usdt=abs(cur_qty) * ref_px,
                            floored_notional_usdt=ZERO,
                            min_qty=ZERO,
                            step_size=ZERO,
                            min_notional=ZERO,
                            min_notional_buffer=self.profile.min_notional_buffer,
                            min_notional_floor_usdt=ZERO,
                        ),
                        daily,
                        suppressed_events,
                    )
                elif w != ZERO:
                    raw_not = abs(w) * equity_before
                    self._record_suppressed(
                        UnfillableSuppressedEvent(
                            symbol=sym,
                            decision_ms=decision.decision_ms,
                            reason="FILTER_UNAVAILABLE",
                            action="STAY_FLAT" if cur_qty == ZERO else "HOLD_EXISTING",
                            target_weight=w,
                            equity_usdt=equity_before,
                            ref_px=ref_px,
                            raw_qty=raw_not / ref_px,
                            floored_qty=ZERO,
                            raw_notional_usdt=raw_not,
                            floored_notional_usdt=ZERO,
                            min_qty=ZERO,
                            step_size=ZERO,
                            min_notional=ZERO,
                            min_notional_buffer=self.profile.min_notional_buffer,
                            min_notional_floor_usdt=ZERO,
                        ),
                        daily,
                        suppressed_events,
                    )
                continue

            filters_by_sym[sym] = eff
            cur_sign = 1 if cur_qty > ZERO else (-1 if cur_qty < ZERO else 0)
            cur_weight = (cur_qty * ref_px) / equity_before

            # Case 0: Target weight is zero -> full REDUCE_ONLY close (never blocked by deadband/min_notional).
            if w == ZERO:
                if cur_qty != ZERO:
                    phase1_exits.append((sym, -cur_sign, abs(cur_qty), True, eff))
                continue

            target_sign = 1 if w > ZERO else -1
            same_dir = cur_qty != ZERO and cur_sign == target_sign
            is_flip = cur_qty != ZERO and cur_sign != target_sign

            # Deadband check for same-direction resizes (never suppresses opens, flips, or full closes;
            # never blocks risk reduction if held position exceeds max_leg_cap or portfolio exceeds max_gross_cap).
            if same_dir and abs(cur_weight) <= max_leg_cap and cur_gross_weight <= max_gross_cap:
                tol = max(self.profile.deadband_abs, self.profile.deadband_rel * abs(cur_weight))
                if tol > ZERO and abs(w - cur_weight) <= tol:
                    deadband_held.append(sym)
                    continue

            # Compute strict ROUND_FLOOR target qty from target_weights[sym] * equity_usdt / ref_px.
            raw_target_notional = abs(w) * equity_before
            raw_target_qty = raw_target_notional / ref_px
            floored_target_abs = floor_qty_to_grid(raw_target_qty, eff.effective_grid)
            floored_target_notional = floored_target_abs * ref_px
            min_notional_floor = eff.min_notional * self.profile.min_notional_buffer

            below_min_qty = floored_target_abs < eff.min_qty or floored_target_abs <= ZERO
            below_min_notional = (
                self.profile.min_notional_aware and floored_target_notional < min_notional_floor
            )

            if below_min_qty or below_min_notional:
                reason = "BELOW_MIN_QTY" if below_min_qty else "BELOW_MIN_NOTIONAL_BUFFER"
                if is_flip:
                    # Close stale opposite position via REDUCE_ONLY, suppress unfillable opposite ENTRY.
                    phase1_exits.append((sym, -cur_sign, abs(cur_qty), True, eff))
                    action = "CLOSE_OPPOSITE_AND_SUPPRESS_ENTRY"
                elif cur_qty == ZERO:
                    action = "STAY_FLAT"
                else:
                    action = "HOLD_EXISTING"
                self._record_suppressed(
                    UnfillableSuppressedEvent(
                        symbol=sym,
                        decision_ms=decision.decision_ms,
                        reason=reason,
                        action=action,
                        target_weight=w,
                        equity_usdt=equity_before,
                        ref_px=ref_px,
                        raw_qty=raw_target_qty,
                        floored_qty=floored_target_abs,
                        raw_notional_usdt=raw_target_notional,
                        floored_notional_usdt=floored_target_notional,
                        min_qty=eff.min_qty,
                        step_size=eff.lot_step,
                        min_notional=eff.min_notional,
                        min_notional_buffer=self.profile.min_notional_buffer,
                        min_notional_floor_usdt=min_notional_floor,
                    ),
                    daily,
                    suppressed_events,
                )
                continue

            # Target is fillable on grid & above min_notional * buffer.
            if cur_qty == ZERO:
                phase2_entries.append((sym, target_sign, floored_target_abs, False, eff, w))
            elif is_flip:
                # Direction flip: REDUCE_ONLY full exit FIRST, then opposite ENTRY SECOND.
                phase1_exits.append((sym, -cur_sign, abs(cur_qty), True, eff))
                phase2_entries.append((sym, target_sign, floored_target_abs, False, eff, w))
            else:
                # Same direction resize: shrink or add.
                cur_abs = abs(cur_qty)
                if floored_target_abs < cur_abs:
                    shrink_qty = floor_qty_to_grid(cur_abs - floored_target_abs, eff.effective_grid)
                    if shrink_qty >= eff.min_qty:
                        is_full = shrink_qty >= cur_abs
                        phase1_exits.append(
                            (sym, -cur_sign, min(shrink_qty, cur_abs), is_full, eff)
                        )
                elif floored_target_abs > cur_abs:
                    add_raw = floored_target_abs - cur_abs
                    add_qty = floor_qty_to_grid(add_raw, eff.effective_grid)
                    add_notional = add_qty * ref_px
                    add_below_qty = add_qty < eff.min_qty or add_qty <= ZERO
                    add_below_not = (
                        self.profile.min_notional_aware and add_notional < min_notional_floor
                    )
                    if add_below_qty or add_below_not:
                        self._record_suppressed(
                            UnfillableSuppressedEvent(
                                symbol=sym,
                                decision_ms=decision.decision_ms,
                                reason=(
                                    "ADD_DELTA_BELOW_MIN_QTY"
                                    if add_below_qty
                                    else "ADD_DELTA_BELOW_MIN_NOTIONAL_BUFFER"
                                ),
                                action="HOLD_EXISTING",
                                target_weight=w,
                                equity_usdt=equity_before,
                                ref_px=ref_px,
                                raw_qty=add_raw,
                                floored_qty=add_qty,
                                raw_notional_usdt=add_raw * ref_px,
                                floored_notional_usdt=add_notional,
                                min_qty=eff.min_qty,
                                step_size=eff.lot_step,
                                min_notional=eff.min_notional,
                                min_notional_buffer=self.profile.min_notional_buffer,
                                min_notional_floor_usdt=min_notional_floor,
                            ),
                            daily,
                            suppressed_events,
                        )
                    else:
                        phase2_entries.append((sym, target_sign, add_qty, True, eff, w))

        signal_tag = f"reb:{decision.decision_ms}:{self.cycle_count + 1}"
        cycle_fees = ZERO
        cycle_slippage = ZERO
        cycle_turnover = ZERO
        touched_symbols: set[str] = set()

        # --- PHASE 1: ALL REDUCE_ONLY EXITS FIRST (shrinks, full closes, flip close legs) ---
        for sym, exit_side, exit_qty, is_full, eff in phase1_exits:
            ref_px = parsed_marks[sym]
            ok, fee_u, slip_u, turn_u, intent_id = self._execute_order(
                phase="REDUCE_ONLY_EXIT",
                symbol=sym,
                side=exit_side,
                intent_kind=IntentKind.EXIT,
                qty=exit_qty,
                ref_px=ref_px,
                stop_px=ZERO,
                eff=eff,
                marks=parsed_marks,
                now_ms=t_ms,
                signal_tag=signal_tag,
                executed_orders=executed_orders,
            )
            if ok:
                cycle_fees += fee_u
                cycle_slippage += slip_u
                cycle_turnover += turn_u
                touched_symbols.add(sym)
                rem_pos = self.engine.positions.get(sym, ZERO)
                open_exits = self._open_exit_order_ids(sym)
                if rem_pos == ZERO:
                    # Cancel obsolete protective stop now that position is flat.
                    e_fee, e_slip, e_turn = self._sync_protective_stop(
                        symbol=sym,
                        ref_px=ref_px,
                        eff=eff,
                        stop_px=ZERO,
                        marks=parsed_marks,
                        now_ms=t_ms,
                        signal_tag=signal_tag,
                        stop_actions=stop_actions,
                        parent_intent_id=intent_id,
                        executed_orders=executed_orders,
                        faults=faults,
                    )
                    cycle_fees += e_fee
                    cycle_slippage += e_slip
                    cycle_turnover += e_turn
                    if is_full and open_exits:
                        faults.append(
                            {
                                "severity": "WARNING",
                                "code": "FLATTEN_INCOMPLETE",
                                "symbol": sym,
                                "remaining_qty": "0",
                                "open_exit_order_ids": list(open_exits),
                                "detail": "OPEN_EXIT_ORDERS_PENDING",
                            }
                        )
                else:
                    if is_full:
                        faults.append(
                            {
                                "severity": "WARNING",
                                "code": "PARTIAL_EXIT",
                                "symbol": sym,
                                "remaining_qty": format_canonical_decimal(rem_pos),
                                "open_exit_order_ids": list(open_exits),
                                "detail": "FLATTEN_INCOMPLETE",
                            }
                        )
                    # Partial shrink: preserve existing stop (tighten only on liq-safety cap violation).
                    rem_side = 1 if rem_pos > ZERO else -1
                    cur_nav = self.engine.marked_nav(parsed_marks)
                    leg_lev = (abs(rem_pos) * ref_px / cur_nav) if cur_nav > ZERO else ONE
                    old_cid = self._active_stop_order_id(sym)
                    old_stop = self.engine.orders[old_cid].stop_px if old_cid else None
                    new_stop = self._compute_target_stop(
                        symbol=sym,
                        side=rem_side,
                        ref_px=ref_px,
                        eff=eff,
                        atr_24h=atr_map.get(sym),
                        leverage=max(ONE, leg_lev),
                        decision_stop=decision.catastrophe_stops.get(sym),
                        existing_stop=old_stop,
                    )
                    e_fee, e_slip, e_turn = self._sync_protective_stop(
                        symbol=sym,
                        ref_px=ref_px,
                        eff=eff,
                        stop_px=new_stop,
                        marks=parsed_marks,
                        now_ms=t_ms,
                        signal_tag=signal_tag,
                        stop_actions=stop_actions,
                        parent_intent_id=intent_id,
                        executed_orders=executed_orders,
                        faults=faults,
                    )
                    cycle_fees += e_fee
                    cycle_slippage += e_slip
                    cycle_turnover += e_turn

        # --- PHASE 2: ALL ENTRIES / ADDITIONS SECOND (with zero-tolerance leverage & EXEC-05 SL) ---
        # Pre-estimate conservative total Phase-2 fee+slippage drag so post-fill realized leg and
        # gross leverage NEVER breach <=0.95 / <=1.85 even after taker fees reduce NAV.
        remaining_cost_by_idx: list[Decimal] = []
        for sym, _entry_side, req_qty, _is_add, eff, _target_w in phase2_entries:
            cost_rate = (eff.taker_fee_bps + self.impact_bps) / BPS_SCALE
            remaining_cost_by_idx.append(req_qty * parsed_marks[sym] * cost_rate)

        for idx_p2, (sym, entry_side, req_qty, _is_add, eff, target_w) in enumerate(phase2_entries):
            if (
                self.engine.account_state
                in (AccountState.HALTED, AccountState.REDUCE_ONLY, AccountState.DISABLED)
                or self.engine.has_uncovered_protection()
            ):
                break
            ref_px = parsed_marks[sym]
            cur_nav = self.engine.marked_nav(parsed_marks)
            if cur_nav <= ZERO:
                break

            # Fail closed on direction flip if Phase-1 REDUCE_ONLY_EXIT did not flatten the opposite leg.
            cur_pos = self.engine.positions.get(sym, ZERO)
            if cur_pos != ZERO and (
                (cur_pos > ZERO and entry_side < 0) or (cur_pos < ZERO and entry_side > 0)
            ):
                min_notional_floor = eff.min_notional * self.profile.min_notional_buffer
                self._record_suppressed(
                    UnfillableSuppressedEvent(
                        symbol=sym,
                        decision_ms=decision.decision_ms,
                        reason="OPPOSITE_POSITION_NOT_FLAT",
                        action="SUPPRESSED_OPPOSITE_EXIT_INCOMPLETE",
                        target_weight=target_w,
                        equity_usdt=cur_nav,
                        ref_px=ref_px,
                        raw_qty=req_qty,
                        floored_qty=ZERO,
                        raw_notional_usdt=req_qty * ref_px,
                        floored_notional_usdt=ZERO,
                        min_qty=eff.min_qty,
                        step_size=eff.lot_step,
                        min_notional=eff.min_notional,
                        min_notional_buffer=self.profile.min_notional_buffer,
                        min_notional_floor_usdt=min_notional_floor,
                    ),
                    daily,
                    suppressed_events,
                )
                continue

            # Fail closed if a stale opposite-direction protective stop failed to cancel after close.
            if cur_pos == ZERO:
                stale_opposite_stop = any(
                    (ord_obj := self.engine.orders.get(cid)) is not None
                    and ord_obj.state not in TERMINAL_ORDER_STATES
                    and ord_obj.side == entry_side
                    for cid in self.engine.active_protection_by_symbol.get(sym, ())
                )
                if stale_opposite_stop:
                    min_notional_floor = eff.min_notional * self.profile.min_notional_buffer
                    self._record_suppressed(
                        UnfillableSuppressedEvent(
                            symbol=sym,
                            decision_ms=decision.decision_ms,
                            reason="STALE_OPPOSITE_STOP_PENDING_CANCEL",
                            action="SUPPRESSED_STALE_OPPOSITE_STOP",
                            target_weight=target_w,
                            equity_usdt=cur_nav,
                            ref_px=ref_px,
                            raw_qty=req_qty,
                            floored_qty=ZERO,
                            raw_notional_usdt=req_qty * ref_px,
                            floored_notional_usdt=ZERO,
                            min_qty=eff.min_qty,
                            step_size=eff.lot_step,
                            min_notional=eff.min_notional,
                            min_notional_buffer=self.profile.min_notional_buffer,
                            min_notional_floor_usdt=min_notional_floor,
                        ),
                        daily,
                        suppressed_events,
                    )
                    continue

            # Reserve estimated execution cost of this and remaining Phase-2 entries from NAV denominator.
            rem_cost = sum(remaining_cost_by_idx[idx_p2:], ZERO)
            eff_nav = cur_nav - rem_cost
            if eff_nav <= ZERO:
                break

            # Enforce zero-tolerance leg (<=0.95) and gross (<=1.85) leverage caps against post-cost NAV.
            held_notional = sum(
                (abs(q) * parsed_marks[s] for s, q in self.engine.positions.items() if q != ZERO),
                ZERO,
            )
            cur_sym_notional = abs(cur_pos) * ref_px
            max_add_notional_leg = max(ZERO, max_leg_cap * eff_nav - cur_sym_notional)
            max_add_notional_gross = max(ZERO, max_gross_cap * eff_nav - held_notional)
            max_add_notional = min(max_add_notional_leg, max_add_notional_gross)
            cap_qty = floor_qty_to_grid(max_add_notional / ref_px, eff.effective_grid)
            entry_qty = min(req_qty, cap_qty)
            min_notional_floor = eff.min_notional * self.profile.min_notional_buffer

            if entry_qty < eff.min_qty or (
                self.profile.min_notional_aware and entry_qty * ref_px < min_notional_floor
            ):
                self._record_suppressed(
                    UnfillableSuppressedEvent(
                        symbol=sym,
                        decision_ms=decision.decision_ms,
                        reason=(
                            "LEVERAGE_CAP_TRIMMED_BELOW_MIN_FLOOR"
                            if cap_qty < req_qty
                            else "BELOW_MIN_NOTIONAL_BUFFER"
                        ),
                        action="SUPPRESSED_AT_ENTRY_PHASE",
                        target_weight=target_w,
                        equity_usdt=cur_nav,
                        ref_px=ref_px,
                        raw_qty=req_qty,
                        floored_qty=entry_qty,
                        raw_notional_usdt=req_qty * ref_px,
                        floored_notional_usdt=entry_qty * ref_px,
                        min_qty=eff.min_qty,
                        step_size=eff.lot_step,
                        min_notional=eff.min_notional,
                        min_notional_buffer=self.profile.min_notional_buffer,
                        min_notional_floor_usdt=min_notional_floor,
                    ),
                    daily,
                    suppressed_events,
                )
                continue

            old_cid = self._active_stop_order_id(sym) if cur_pos != ZERO else None
            old_stop = self.engine.orders[old_cid].stop_px if old_cid else None
            proj_leg_lev = (cur_sym_notional + entry_qty * ref_px) / cur_nav
            entry_px_est = ref_px * (ONE + Decimal(entry_side) * self.impact_bps / BPS_SCALE)
            proj_avg_entry: Decimal | None = None
            if cur_pos != ZERO:
                cur_avg = self._avg_entry_px.get(sym) or ref_px
                proj_avg_entry = (abs(cur_pos) * cur_avg + entry_qty * entry_px_est) / (
                    abs(cur_pos) + entry_qty
                )
            else:
                proj_avg_entry = entry_px_est
            stop_px = self._compute_target_stop(
                symbol=sym,
                side=entry_side,
                ref_px=ref_px,
                eff=eff,
                atr_24h=atr_map.get(sym),
                leverage=max(ONE, proj_leg_lev),
                decision_stop=decision.catastrophe_stops.get(sym),
                existing_stop=old_stop,
                projected_avg_entry_px=proj_avg_entry,
            )
            if cur_pos == ZERO:
                violates_init, init_cap = self._stop_violates_liquidation_cap(
                    side=entry_side,
                    stop_px=stop_px,
                    avg_entry_px=entry_px_est,
                    leverage=max(ONE, proj_leg_lev),
                    eff=eff,
                )
                if violates_init:
                    stop_px = max(stop_px, init_cap) if entry_side == 1 else min(stop_px, init_cap)
            # Protective sanity: stop must lie strictly on the protective side of reference/entry price.
            if (ref_px - stop_px) * entry_side <= ZERO or (entry_px_est - stop_px) * entry_side <= ZERO:
                continue

            ok, fee_u, slip_u, turn_u, intent_id = self._execute_order(
                phase="ENTRY",
                symbol=sym,
                side=entry_side,
                intent_kind=IntentKind.ENTRY,
                qty=entry_qty,
                ref_px=ref_px,
                stop_px=stop_px,
                eff=eff,
                marks=parsed_marks,
                now_ms=t_ms,
                signal_tag=signal_tag,
                executed_orders=executed_orders,
            )
            if ok:
                cycle_fees += fee_u
                cycle_slippage += slip_u
                cycle_turnover += turn_u
                touched_symbols.add(sym)
                # EXEC-05: Immediately place or atomically replace confirmed PROTECTIVE_STOP
                # covering full net position BEFORE admitting any subsequent symbol's ENTRY.
                e_fee, e_slip, e_turn = self._sync_protective_stop(
                    symbol=sym,
                    ref_px=ref_px,
                    eff=eff,
                    stop_px=stop_px,
                    marks=parsed_marks,
                    now_ms=t_ms,
                    signal_tag=signal_tag,
                    stop_actions=stop_actions,
                    parent_intent_id=intent_id,
                    executed_orders=executed_orders,
                    faults=faults,
                )
                cycle_fees += e_fee
                cycle_slippage += e_slip
                cycle_turnover += e_turn

        # --- PHASE 3: PROTECTIVE STOP MAINTENANCE ON UNCHANGED OPEN POSITIONS (F1 NON-RATCHETING) ---
        for sym in all_symbols:
            if sym in touched_symbols:
                continue
            pos = self.engine.positions.get(sym, ZERO)
            if pos == ZERO:
                if self._active_stop_order_id(sym) is not None and sym in filters_by_sym:
                    e_fee, e_slip, e_turn = self._sync_protective_stop(
                        symbol=sym,
                        ref_px=parsed_marks[sym],
                        eff=filters_by_sym[sym],
                        stop_px=ZERO,
                        marks=parsed_marks,
                        now_ms=t_ms,
                        signal_tag=signal_tag,
                        stop_actions=stop_actions,
                        executed_orders=executed_orders,
                        faults=faults,
                    )
                    cycle_fees += e_fee
                    cycle_slippage += e_slip
                    cycle_turnover += e_turn
                continue
            eff = filters_by_sym.get(sym)
            if eff is None:
                continue
            ref_px = parsed_marks[sym]
            pos_side = 1 if pos > ZERO else -1
            cur_nav = self.engine.marked_nav(parsed_marks)
            leg_lev = (abs(pos) * ref_px / cur_nav) if cur_nav > ZERO else ONE
            old_cid = self._active_stop_order_id(sym)
            old_stop = self.engine.orders[old_cid].stop_px if old_cid else None
            uncovered_now = self.engine.uncovered_protection_qty(sym)
            avg_entry = self._avg_entry_px.get(sym) or ref_px

            if old_cid is not None and old_stop is not None:
                violates_liq, cap_stop = self._stop_violates_liquidation_cap(
                    side=pos_side,
                    stop_px=old_stop,
                    avg_entry_px=avg_entry,
                    leverage=max(ONE, leg_lev),
                    eff=eff,
                )
                if uncovered_now == ZERO and not violates_liq:
                    # F1: Retain confirmed full-coverage stop untouched (zero hourly ratcheting!).
                    self._active_stop_px[sym] = old_stop
                    stop_actions.append(
                        ProtectiveStopAction(
                            symbol=sym,
                            action="RETAINED",
                            new_client_order_id=None,
                            old_client_order_id=old_cid,
                            stop_px=old_stop,
                            qty=abs(pos),
                            uncovered_qty_after=ZERO,
                            detail="EXISTING_STOP_RETAINED_NON_RATCHETING",
                        )
                    )
                    continue
                target_stop = (
                    (max(old_stop, cap_stop) if pos_side == 1 else min(old_stop, cap_stop))
                    if violates_liq
                    else old_stop
                )
            else:
                target_stop = self._compute_target_stop(
                    symbol=sym,
                    side=pos_side,
                    ref_px=ref_px,
                    eff=eff,
                    atr_24h=atr_map.get(sym),
                    leverage=max(ONE, leg_lev),
                    decision_stop=decision.catastrophe_stops.get(sym),
                    existing_stop=old_stop,
                )

            if (ref_px - target_stop) * pos_side > ZERO or uncovered_now > ZERO:
                e_fee, e_slip, e_turn = self._sync_protective_stop(
                    symbol=sym,
                    ref_px=ref_px,
                    eff=eff,
                    stop_px=target_stop,
                    marks=parsed_marks,
                    now_ms=t_ms,
                    signal_tag=signal_tag,
                    stop_actions=stop_actions,
                    executed_orders=executed_orders,
                    faults=faults,
                )
                cycle_fees += e_fee
                cycle_slippage += e_slip
                cycle_turnover += e_turn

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
            **decision.to_canonical_dict(),
            "as_of_ms": decision.decision_ms,
            "equity_after_usdt": format_canonical_decimal(equity_after),
            "realized_weights": {
                s: format_canonical_decimal(w) for s, w in sorted(realized_weights.items())
            },
            "marks": {s: format_canonical_decimal(p) for s, p in sorted(parsed_marks.items())},
            "suppressed_count": len(suppressed_events),
        }

        if _commit_state is not None:
            self.state = _commit_state

        return RebalanceCycleResult(
            strategy_id=self.manifest.strategy_id,
            strategy_version=self.manifest.strategy_version,
            spec_sha256=self.manifest.spec_sha256,
            decision_ms=decision.decision_ms,
            decision_sha256=decision.decision_sha256,
            equity_before_usdt=equity_before,
            equity_after_usdt=equity_after,
            fees_usdt=cycle_fees,
            slippage_usdt=cycle_slippage,
            funding_usdt=cycle_funding,
            turnover_usdt=cycle_turnover,
            executed_orders=tuple(executed_orders),
            protective_stop_actions=tuple(stop_actions),
            suppressed=tuple(suppressed_events),
            deadband_held=tuple(sorted(deadband_held)),
            positions_after=MappingProxyType(positions_after),
            realized_weights_after=MappingProxyType(realized_weights),
            gross_leverage_after=gross_lev,
            max_leg_leverage_after=max_leg_lev,
            uncovered_protection_qty=self.engine.total_uncovered_protection_qty(),
            state_sha256=self.state.state_sha256 if self.state is not None else None,
            account_state=self.engine.account_state,
            pending_cancel_stop_ids=self._pending_cancel_snapshot(),
            faults=tuple(faults),
        )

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
            sorted(set(self.manifest.symbols) | {s for s, q in self.engine.positions.items() if q != ZERO})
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

    @exact_decimal
    def flatten_all(
        self,
        *,
        now_ms: int,
        marks: Mapping[str, Decimal | str | int] | None = None,
    ) -> FlattenResult:
        """Close all open portfolio positions via REDUCE_ONLY FLATTEN with honest F5 verification."""
        require_exact_int(now_ms, "now_ms", minimum=1)
        resolved_marks: dict[str, Decimal] = dict(self.engine.last_marks)
        resolved_marks.update(self.latest_marks)
        if marks is not None:
            for sym, px in marks.items():
                parsed = parse_strict_decimal(px, f"marks[{sym}]", positive=True)
                assert parsed is not None
                resolved_marks[sym] = parsed

        flattened: list[str] = []
        executed_orders: list[RebalanceOrderRecord] = []
        stop_actions: list[ProtectiveStopAction] = []
        faults: list[dict[str, Any]] = []
        symbol_statuses: dict[str, FlattenSymbolStatus] = {}

        self._retry_pending_cancel_stops(now_ms=now_ms, stop_actions=stop_actions)

        for sym, qty in sorted(self.engine.positions.items()):
            if qty == ZERO:
                continue
            eff = self.filter_resolver(sym, now_ms)
            if eff is None:
                # F5: Never silently skip! Record blocking fault & preserve existing protection.
                faults.append(
                    {
                        "severity": "ERROR",
                        "code": "FILTER_UNAVAILABLE_EXIT_BLOCKED",
                        "symbol": sym,
                        "remaining_qty": format_canonical_decimal(qty),
                        "detail": "filter_resolver returned None during flatten_all",
                    }
                )
                symbol_statuses[sym] = FlattenSymbolStatus(
                    symbol=sym,
                    status="FILTER_UNAVAILABLE_EXIT_BLOCKED",
                    initial_qty=qty,
                    remaining_qty=qty,
                    open_exit_order_ids=self._open_exit_order_ids(sym),
                    detail="FILTER_UNAVAILABLE_EXIT_BLOCKED",
                )
                continue
            ref_px = resolved_marks.get(sym)
            if ref_px is None or ref_px <= ZERO:
                faults.append(
                    {
                        "severity": "ERROR",
                        "code": "MARK_UNAVAILABLE_EXIT_BLOCKED",
                        "symbol": sym,
                        "remaining_qty": format_canonical_decimal(qty),
                        "detail": "missing positive mark price during flatten_all",
                    }
                )
                symbol_statuses[sym] = FlattenSymbolStatus(
                    symbol=sym,
                    status="MARK_UNAVAILABLE_EXIT_BLOCKED",
                    initial_qty=qty,
                    remaining_qty=qty,
                    open_exit_order_ids=self._open_exit_order_ids(sym),
                    detail="MARK_UNAVAILABLE_EXIT_BLOCKED",
                )
                continue

            exit_side = -1 if qty > ZERO else 1
            _ok, _, _, _, intent_id = self._execute_order(
                phase="FLATTEN",
                symbol=sym,
                side=exit_side,
                intent_kind=IntentKind.FLATTEN,
                qty=abs(qty),
                ref_px=ref_px,
                stop_px=ZERO,
                eff=eff,
                marks=resolved_marks,
                now_ms=now_ms,
                signal_tag=f"flatten:{now_ms}",
                executed_orders=executed_orders,
            )

            # F5: Verify ACTUAL position == ZERO AND zero open/pending exit orders before FLATTENED!
            rem_pos = self.engine.positions.get(sym, ZERO)
            open_exits = self._open_exit_order_ids(sym)
            if rem_pos == ZERO and not open_exits:
                flattened.append(sym)
                self._sync_protective_stop(
                    symbol=sym,
                    ref_px=ref_px,
                    eff=eff,
                    stop_px=ZERO,
                    marks=resolved_marks,
                    now_ms=now_ms,
                    signal_tag=f"flatten:{now_ms}",
                    stop_actions=stop_actions,
                    parent_intent_id=intent_id,
                    executed_orders=executed_orders,
                    faults=faults,
                )
                symbol_statuses[sym] = FlattenSymbolStatus(
                    symbol=sym,
                    status="FLATTENED",
                    initial_qty=qty,
                    remaining_qty=ZERO,
                    open_exit_order_ids=(),
                    detail="VERIFIED_FLAT",
                )
            else:
                if rem_pos != ZERO:
                    # Preserve/resize protective stop covering residual abs(rem_pos).
                    rem_side = 1 if rem_pos > ZERO else -1
                    cur_nav = self.engine.marked_nav(resolved_marks)
                    leg_lev = (abs(rem_pos) * ref_px / cur_nav) if cur_nav > ZERO else ONE
                    old_cid = self._active_stop_order_id(sym)
                    old_stop = self.engine.orders[old_cid].stop_px if old_cid else None
                    new_stop = self._compute_target_stop(
                        symbol=sym,
                        side=rem_side,
                        ref_px=ref_px,
                        eff=eff,
                        atr_24h=None,
                        leverage=max(ONE, leg_lev),
                        decision_stop=None,
                        existing_stop=old_stop,
                    )
                    self._sync_protective_stop(
                        symbol=sym,
                        ref_px=ref_px,
                        eff=eff,
                        stop_px=new_stop,
                        marks=resolved_marks,
                        now_ms=now_ms,
                        signal_tag=f"flatten:{now_ms}",
                        stop_actions=stop_actions,
                        parent_intent_id=intent_id,
                        executed_orders=executed_orders,
                        faults=faults,
                        allow_recovery=False,
                    )
                status_label = (
                    "PARTIAL_EXIT"
                    if (rem_pos != ZERO and abs(rem_pos) < abs(qty))
                    else "FLATTEN_INCOMPLETE"
                )
                faults.append(
                    {
                        "severity": "ERROR",
                        "code": "FLATTEN_INCOMPLETE",
                        "status": status_label,
                        "symbol": sym,
                        "initial_qty": format_canonical_decimal(qty),
                        "remaining_qty": format_canonical_decimal(rem_pos),
                        "open_exit_order_ids": list(open_exits),
                    }
                )
                symbol_statuses[sym] = FlattenSymbolStatus(
                    symbol=sym,
                    status=status_label,
                    initial_qty=qty,
                    remaining_qty=rem_pos,
                    open_exit_order_ids=open_exits,
                    detail="FLATTEN_INCOMPLETE",
                )

        outstanding = {s: q for s, q in sorted(self.engine.positions.items()) if q != ZERO}
        all_flat = (
            len(outstanding) == 0
            and len(faults) == 0
            and all(st.status == "FLATTENED" for st in symbol_statuses.values())
        )
        return FlattenResult(
            flattened_symbols=tuple(flattened),
            all_flattened=all_flat,
            outstanding_positions=MappingProxyType(outstanding),
            symbol_statuses=MappingProxyType(symbol_statuses),
            faults=tuple(faults),
            executed_orders=tuple(executed_orders),
            protective_stop_actions=tuple(stop_actions),
            pending_cancel_stop_ids=self._pending_cancel_snapshot(),
        )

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
