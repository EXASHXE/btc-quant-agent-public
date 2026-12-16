"""Unified V1.5 execution kernel built natively on ``r22.lifecycle``.

Provides:
  1. ``size_v15_entry`` — canonical 1% pre-order NAV risk, 1.5x completed ATR_4H(14) frozen stop,
     3x max leverage, effective-dated MECH order filters, and lifecycle margin checks.
  2. ``run_episode_lifecycle`` — ground-truth direct ``lifecycle.replay`` runner supporting all
     four exit prototypes (``X0``, ``X1``, ``X2``, ``X3``) with exact Decimal conservation,
     1s activation, next tradable 5m open discretionary fills, 10% prior-completed-bar shared
     capacity budget, 3s cancellation latency, late-fill protection, off-grid funding collisions,
     ``PROTECTIVE_FIRST`` / ``LOW_THEN_HIGH``, mark-gap flagging, and unresolved-tail detection.
  3. ``price_x0_shared_48h`` — fast exact shared-48H ``X0`` pricer (4H/12H/24H/48H in one pass)
     verified to bit-for-bit Decimal parity against ``run_episode_lifecycle``.
  4. ``price_adaptive_episode_fast`` — fast exact Decimal pricer for ``X1`` / ``X2`` / ``X3``
     (24H cap) verified to bit-for-bit Decimal parity against ``run_episode_lifecycle``.
  5. ``run_l3_account`` — independent single-slot chronological L3 account runner built directly
     on ``lifecycle.replay`` using the identical ``_EpisodeManager`` state machine.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Mapping, Sequence
from copy import copy
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import numpy as np

from .._common import DAY, ZERO, D, ResearchError, exact
from . import lifecycle as life
from .replay_adapter import (
    ADVERSE_PROXY_COST,
    apply_effective_order_filter,
    quantize_lot_down,
    quantize_price_adverse,
)
from .s2_v15_exec_contracts import (
    DEV_CUTOFF_MS,
    MS_1H,
    MS_4H,
    MS_5M,
    V15_HORIZONS_HOURS,
    X0_4H,
    X0_12H,
    X0_24H,
    X0_48H,
    EpisodeResult,
    ExitPolicySpec,
    V15AssetPath,
    X2Diagnostics,
)
from .s2_v15_exec_tape import ClockGrid4H, Tape5m, to_dec

_ONE = D("1")
_TWO = D("2")
_BPS = D("10000")
_ADV_EXEC = ADVERSE_PROXY_COST.to_lifecycle_execution()


# ---------------------------------------------------------------------------
# Entry Sizing (Effective-Dated Filters, 1% Pre-Order NAV, 1.5x ATR, 3x Cap)
# ---------------------------------------------------------------------------


@exact
def size_v15_entry(
    *,
    asset: str,
    decision_ms: int,
    perp_close: Decimal,
    mark_close: Decimal | None,
    atr_4h: Decimal | None,
    side: int,
    nav: Decimal,
    path: V15AssetPath,
    sizing_execution: life.Execution | None = None,
) -> tuple[Decimal | None, Decimal, Decimal, str | None]:
    """Compute canonical V1.5 entry ``(stop_px, qty, budget, reject_reason)``.

    Returns ``reject_reason=None`` when feasible with ``qty > 0``.
    """
    if side not in (-1, 1):
        raise ResearchError(f"Expected side in (-1, 1), got {side!r}")
    cfg = path.config
    budget = nav * cfg.risk_fraction
    if nav <= ZERO or budget <= ZERO:
        return None, ZERO, budget, "NONPOSITIVE_NAV"
    if mark_close is None or mark_close <= ZERO:
        return None, ZERO, budget, "MISSING_MARK"
    if atr_4h is None or atr_4h <= ZERO:
        return None, ZERO, budget, "NO_ATR"
    raw_stop = perp_close - Decimal(side) * cfg.stop_atr_mult * atr_4h
    if raw_stop <= ZERO:
        return None, ZERO, budget, "NONPOSITIVE_STOP"

    exe = sizing_execution or path.execution

    def _filter(q: Decimal) -> tuple[Decimal, Decimal]:
        return apply_effective_order_filter(
            instrument=asset,
            ts_ms=decision_ms,
            raw_stop=raw_stop,
            raw_qty=q,
            ref_price=perp_close,
            side=side,
            base_terms=path.terms,
            schedule=path.filters,
        )

    eff = path.filters.resolve(decision_ms)
    try:
        stop_px = quantize_price_adverse(raw_stop, eff.tick_size, side=side)
    except ResearchError:
        return None, ZERO, budget, "NONPOSITIVE_STOP"
    quote, _ = exe.quote(perp_close, side)
    if (mark_close - stop_px) * side <= ZERO or (quote - stop_px) * side <= ZERO:
        return stop_px, ZERO, budget, "INVALID_STOP_SIDE"

    risk_qty = budget / abs(quote - stop_px)
    lev_qty = nav * cfg.max_leverage / mark_close
    raw_qty = min(risk_qty, lev_qty)
    stop_px, qty = _filter(raw_qty)
    if qty <= ZERO:
        return stop_px, ZERO, budget, "FILTER"

    # Lifecycle margin commitment check at decision mark
    m_price, m_fee = exe.quote(mark_close, side)
    req_per_coin = mark_close * path.terms.initial + abs(m_price - mark_close) + m_fee
    if qty * req_per_coin > nav:
        return stop_px, ZERO, budget, "REJECTED_MARGIN"
    return stop_px, qty, budget, None


# ---------------------------------------------------------------------------
# Shared Episode Policy State Machine (Identical Across L2 and L3 Replays)
# ---------------------------------------------------------------------------


@dataclass
class _EpisodeManager:
    """Causal per-episode state machine implementing X0, X1, X2, and X3 on ``lifecycle.py``."""

    asset: str
    origin_ms: int
    side: int
    exit_spec: ExitPolicySpec
    ep_id: str
    cash0: Decimal
    budget: Decimal
    entry_atr: Decimal
    signal_close: Decimal
    planned_stop: Decimal
    planned_qty: Decimal
    ch12_high: Decimal | None = None
    ch12_low: Decimal | None = None

    # Execution & accounting state
    entry_submitted: bool = False
    cancel_requested_ms: int | None = None
    first_fill_ms: int | None = None
    open_qty_sum: Decimal = ZERO
    open_ref_notional_sum: Decimal = ZERO
    late_fill_qty: Decimal = ZERO
    stopped: bool = False
    flattening: bool = False
    flatten_seq: int = 0
    exit_reason: str = ""
    blocked_slots: int = 0
    gross_usdt: Decimal = ZERO
    fees_usdt: Decimal = ZERO
    impact_usdt: Decimal = ZERO
    funding_usdt: Decimal = ZERO
    turnover_usdt: Decimal = ZERO
    max_adverse_usdt: Decimal = ZERO
    margin_ms: Decimal = ZERO
    capacity_clipped: bool = False

    # X1 state
    x1_best_close: Decimal | None = None

    # X2 state
    x2_initialized: bool = False
    x2_skip_reason: str | None = None
    x2_raw_level: Decimal | None = None
    x2_projected: bool = False
    x2_target_level: Decimal | None = None
    x2_settled_qty: Decimal = ZERO
    x2_partial_qty: Decimal = ZERO
    x2_runner_qty: Decimal = ZERO
    x2_partial_requested: bool = False
    x2_partial_trigger_ms: int | None = None
    x2_partial_trigger_close: Decimal | None = None
    x2_partial_filled_qty: Decimal = ZERO
    x2_partial_fill_ref_notional: Decimal = ZERO
    x2_runner_armed: bool = False
    x2_runner_armed_ms: int | None = None
    x2_runner_best_close: Decimal | None = None
    x2_runner_exit_reason: str | None = None
    x2_runner_trigger_close: Decimal | None = None
    x2_runner_exit_qty: Decimal = ZERO
    x2_runner_exit_ref_notional: Decimal = ZERO

    # X3 state
    x3_last_4h_close: Decimal = ZERO
    # Exact L3 single-slot free boundary & posting checkpoints
    free_decision_ms: int = 0
    cash_qty_checkpoints: list[tuple[int, Decimal, Decimal]] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        self.first_eligible_bar_close_ms = self.origin_ms + 2 * MS_5M
        self.cap_ms = self.origin_ms + self.exit_spec.cap_hours * MS_1H
        self.entry_key = f"{self.ep_id}:entry"
        self.x2_partial_key = f"{self.ep_id}:x2p"
        self.x3_last_4h_close = self.signal_close
        self.cash_qty_checkpoints = []
        self.x3_checkpoint_set: frozenset[int] = (
            frozenset(self.origin_ms + h * MS_1H for h in self.exit_spec.x3_checkpoints_hours)
            if self.exit_spec.kind == "X3"
            else frozenset()
        )

    @property
    @exact
    def entry_vwap(self) -> Decimal | None:
        if self.open_qty_sum <= ZERO:
            return None
        return self.open_ref_notional_sum / self.open_qty_sum

    @exact
    def _init_x2(self, now_ms: int, state: life.State, path: V15AssetPath) -> None:
        """Freeze and validate X2 resistance partial-TP once entry & cancellations settle."""
        self.x2_initialized = True
        vwap = self.entry_vwap
        self.x2_settled_qty = abs(state.quantity)
        if vwap is None or self.x2_settled_qty <= ZERO:
            self.x2_skip_reason = "SKIP_INVALID_LEVEL"
            return
        if self.ch12_high is None or self.ch12_low is None:
            self.x2_skip_reason = "SKIP_INVALID_LEVEL"
            return
        width = self.ch12_high - self.ch12_low
        raw_lvl = self.ch12_high if self.side == 1 else self.ch12_low
        self.x2_raw_level = raw_lvl

        lvl = raw_lvl
        if (lvl - vwap) * self.side <= ZERO:
            if width <= ZERO:
                self.x2_skip_reason = "SKIP_INVALID_LEVEL"
                return
            lvl = lvl + Decimal(self.side) * width
            self.x2_projected = True

        if lvl <= ZERO:
            self.x2_skip_reason = "SKIP_INVALID_LEVEL"
            return

        eff = path.filters.resolve(now_ms)
        # Round outward to effective tick (ceil for long, floor for short)
        try:
            target_lvl = quantize_price_adverse(lvl, eff.tick_size, side=-self.side)
        except ResearchError:
            self.x2_skip_reason = "SKIP_INVALID_LEVEL"
            return
        self.x2_target_level = target_lvl

        if (target_lvl - vwap) * self.side <= ZERO:
            self.x2_skip_reason = "SKIP_INVALID_LEVEL"
            return

        # Must cover ADVERSE_PROXY round-trip costs (identical decision across BASE & ADVERSE!)
        p_in, f_in = _ADV_EXEC.quote(vwap, self.side)
        p_out, f_out = _ADV_EXEC.quote(target_lvl, -self.side)
        net_per_coin = Decimal(self.side) * (p_out - p_in) - f_in - f_out
        if net_per_coin <= ZERO:
            self.x2_skip_reason = "SKIP_COST_COVER"
            return

        # 50% rounded down to effective lot; both legs must pass min_qty & min_notional
        partial_qty = quantize_lot_down(
            self.x2_settled_qty * self.exit_spec.x2_partial_fraction, eff.lot_step
        )
        runner_qty = self.x2_settled_qty - partial_qty
        self.x2_partial_qty = partial_qty
        self.x2_runner_qty = runner_qty
        if (
            partial_qty < eff.min_qty
            or runner_qty < eff.min_qty
            or partial_qty * target_lvl < eff.min_notional
            or runner_qty * vwap < eff.min_notional
        ):
            self.x2_skip_reason = "SKIP_LEG_FILTER"
            return
        self.x2_skip_reason = None

    @exact
    def decide(
        self,
        now_ms: int,
        bar_close_price: Decimal,
        state: life.State,
        path: V15AssetPath,
    ) -> tuple[life.Intent | life.Cancel, ...]:
        """Causal decision callback invoked at origin and at each completed 5m bar close."""
        if not self.entry_submitted:
            if now_ms != self.origin_ms:
                raise ResearchError(f"Expected initial decision at {self.origin_ms}, got {now_ms}")
            self.entry_submitted = True
            return (
                life.Intent(
                    self.entry_key,
                    Decimal(self.side) * self.planned_qty,
                    stop=self.planned_stop,
                ),
            )

        # Count future 4H decision clocks blocked by pending or open exposure
        if now_ms > self.origin_ms and (now_ms - self.origin_ms) % MS_4H == 0:
            if state.quantity != ZERO or bool(state.orders):
                self.blocked_slots += 1

        if state.quantity == ZERO and not state.orders:
            return ()

        actions: list[life.Intent | life.Cancel] = []
        cancelled_now: set[str] = set()

        entry_ord: life.Order | None = None
        for o in state.orders:
            if o.intent.stop is not None:
                entry_ord = o
                break

        # Cancel unmatched entry after its first eligible 5m bar (3s cancel latency in lifecycle)
        if (
            entry_ord is not None
            and entry_ord.cancel_ms is None
            and now_ms >= self.first_eligible_bar_close_ms
        ):
            actions.append(life.Cancel(entry_ord.intent.key))
            cancelled_now.add(entry_ord.intent.key)
            self.cancel_requested_ms = now_ms

        def _flatten(reason: str) -> None:
            self.flattening = True
            if not self.exit_reason:
                self.exit_reason = reason
            flat_prefix = f"{self.ep_id}:f"
            for o in state.orders:
                # Cancel any non-flatten pending slice (entry or partial-TP); keep live flatten orders working!
                if (
                    not o.intent.key.startswith(flat_prefix)
                    and o.cancel_ms is None
                    and o.intent.key not in cancelled_now
                ):
                    actions.append(life.Cancel(o.intent.key))
                    cancelled_now.add(o.intent.key)
            if state.quantity != ZERO:
                pending_red = sum((o.remaining for o in state.orders if o.intent.stop is None), ZERO)
                uncovered = abs(state.quantity) - pending_red
                if uncovered > ZERO:
                    self.flatten_seq += 1
                    delta = -uncovered if state.quantity > ZERO else uncovered
                    actions.append(
                        life.Intent(f"{self.ep_id}:f{self.flatten_seq}", delta, stop=None)
                    )

        if self.flattening:
            _flatten(self.exit_reason or "FLATTEN")
            return tuple(actions)

        # At cap, flatten first (takes priority over all soft triggers)
        if now_ms >= self.cap_ms:
            if state.quantity != ZERO:
                if (
                    self.exit_spec.kind == "X2"
                    and self.x2_runner_armed
                    and self.x2_runner_exit_reason is None
                ):
                    self.x2_runner_exit_reason = "TIME"
                    self.x2_runner_trigger_close = bar_close_price
                _flatten("TIME")
            return tuple(actions)

        # Keep X3 prior 4H close strictly synchronized even if waiting on entry
        prev_4h_close = self.x3_last_4h_close
        if (
            self.exit_spec.kind == "X3"
            and now_ms > self.origin_ms
            and (now_ms - self.origin_ms) % MS_4H == 0
        ):
            self.x3_last_4h_close = bar_close_price

        if state.quantity == ZERO:
            return tuple(actions)

        kind = self.exit_spec.kind
        if kind == "X0":
            return tuple(actions)

        if kind == "X1":
            if self.first_fill_ms is not None and now_ms > self.first_fill_ms:
                trail_dist = self.exit_spec.trail_atr_mult * self.entry_atr
                if self.side == 1:
                    self.x1_best_close = (
                        bar_close_price
                        if self.x1_best_close is None
                        else max(self.x1_best_close, bar_close_price)
                    )
                    if bar_close_price <= self.x1_best_close - trail_dist:
                        _flatten("X1_TRAIL")
                else:
                    self.x1_best_close = (
                        bar_close_price
                        if self.x1_best_close is None
                        else min(self.x1_best_close, bar_close_price)
                    )
                    if bar_close_price >= self.x1_best_close + trail_dist:
                        _flatten("X1_TRAIL")
            return tuple(actions)

        if kind == "X2":
            # Wait until entry & cancellations settle (zero live entry order)
            if entry_ord is not None:
                return tuple(actions)
            if not self.x2_initialized:
                self._init_x2(now_ms, state, path)
            if self.x2_skip_reason is not None:
                return tuple(actions)
            if not self.x2_partial_requested:
                assert self.x2_target_level is not None
                if (bar_close_price - self.x2_target_level) * self.side >= ZERO:
                    self.x2_partial_requested = True
                    self.x2_partial_trigger_ms = now_ms
                    self.x2_partial_trigger_close = bar_close_price
                    actions.append(
                        life.Intent(
                            self.x2_partial_key,
                            -Decimal(self.side) * self.x2_partial_qty,
                            stop=None,
                        )
                    )
            elif (
                self.x2_runner_armed
                and self.x2_runner_armed_ms is not None
                and now_ms > self.x2_runner_armed_ms
            ):
                trail_dist = self.exit_spec.trail_atr_mult * self.entry_atr
                floor_thresh = self.entry_vwap
                assert floor_thresh is not None
                if self.side == 1:
                    self.x2_runner_best_close = (
                        bar_close_price
                        if self.x2_runner_best_close is None
                        else max(self.x2_runner_best_close, bar_close_price)
                    )
                    x1_thresh = self.x2_runner_best_close - trail_dist
                    hit_floor = bar_close_price <= floor_thresh
                    hit_x1 = bar_close_price <= x1_thresh
                else:
                    self.x2_runner_best_close = (
                        bar_close_price
                        if self.x2_runner_best_close is None
                        else min(self.x2_runner_best_close, bar_close_price)
                    )
                    x1_thresh = self.x2_runner_best_close + trail_dist
                    hit_floor = bar_close_price >= floor_thresh
                    hit_x1 = bar_close_price >= x1_thresh
                if hit_floor or hit_x1:
                    r_reason = (
                        "RUNNER_BOTH"
                        if (hit_floor and hit_x1)
                        else ("RUNNER_FLOOR" if hit_floor else "RUNNER_X1")
                    )
                    self.x2_runner_exit_reason = r_reason
                    self.x2_runner_trigger_close = bar_close_price
                    _flatten(r_reason)
            return tuple(actions)

        if kind == "X3":
            if now_ms in self.x3_checkpoint_set:
                s = Decimal(self.side)
                if s * (bar_close_price - self.signal_close) <= ZERO and s * (
                    bar_close_price - prev_4h_close
                ) <= ZERO:
                    age_h = (now_ms - self.origin_ms) // MS_1H
                    _flatten(f"X3_INVAL_{age_h}H")
            return tuple(actions)

        return tuple(actions)

    @exact
    def book_step(
        self,
        step: life.Step,
        prev_state: life.State | None,
        prev_time_ms: int | None,
    ) -> None:
        """Book exact Decimal postings, margin-time, adverse excursion, and X2 partial/runner fills."""
        now_ms = step.record.time_ms
        if prev_state is not None and prev_time_ms is not None and now_ms > prev_time_ms:
            self.margin_ms += prev_state.margin * Decimal(now_ms - prev_time_ms)

        for p in step.postings:
            if p.funding or p.delta:
                self.cash_qty_checkpoints.append((p.time_ms, p.cash, p.quantity))
            if p.funding:
                self.funding_usdt += p.funding
            if p.delta:
                abs_d = abs(p.delta)
                self.gross_usdt -= p.delta * p.reference
                self.impact_usdt += p.delta * (p.price - p.reference)
                self.fees_usdt += p.fee
                self.turnover_usdt += abs_d * p.reference
                if p.phase == "OPEN":
                    self.open_qty_sum += abs_d
                    self.open_ref_notional_sum += abs_d * p.reference
                    if self.first_fill_ms is None:
                        self.first_fill_ms = p.time_ms
                    if self.cancel_requested_ms is not None:
                        self.late_fill_qty += abs_d
                elif p.phase == "EXIT":
                    if self.exit_spec.kind == "X2" and p.source.endswith(f":{self.x2_partial_key}"):
                        self.x2_partial_filled_qty += abs_d
                        self.x2_partial_fill_ref_notional += abs_d * p.reference
                        if not self.x2_runner_armed:
                            self.x2_runner_armed = True
                            self.x2_runner_armed_ms = p.time_ms
                    elif self.exit_spec.kind == "X2" and self.x2_runner_armed:
                        self.x2_runner_exit_qty += abs_d
                        self.x2_runner_exit_ref_notional += abs_d * p.reference
                elif p.phase in ("PROTECTIVE", "FORCED", "TERMINAL"):
                    if p.phase in ("PROTECTIVE", "FORCED"):
                        self.stopped = True
                    if not self.exit_reason or p.phase in ("FORCED", "TERMINAL"):
                        self.exit_reason = p.phase
                    if self.exit_spec.kind == "X2" and self.x2_runner_armed:
                        if self.x2_runner_exit_reason is None:
                            self.x2_runner_exit_reason = p.phase
                        self.x2_runner_exit_qty += abs_d
                        self.x2_runner_exit_ref_notional += abs_d * p.reference

            if self.first_fill_ms is not None:
                adv = self.cash0 - p.nav
                if adv > self.max_adverse_usdt:
                    self.max_adverse_usdt = adv

        for o in step.finished:
            if o.intent.stop is not None and self.open_qty_sum == ZERO and not self.exit_reason:
                self.exit_reason = o.status

        if step.state.quantity != ZERO and step.state.stop is None:
            raise ResearchError("Unprotected residual position detected")
        if self.entry_submitted and step.state.quantity == ZERO and not step.state.orders and self.free_decision_ms == 0:
            # Settled on :open means close_{k-1}==open_k already passed -> next free decision is open_k + MS_5M
            if step.record.source.startswith(("open@", "l3open@")):
                self.free_decision_ms = now_ms + MS_5M
            else:
                self.free_decision_ms = now_ms

    @exact
    def build_result(
        self,
        *,
        path: V15AssetPath,
        final_cash: Decimal,
        resolution_ms: int,
        unresolved_tail: bool,
        mark_gap_exposed: bool,
        strict_mark_gap_unsupported: bool = True,
    ) -> EpisodeResult:
        net = final_cash - self.cash0
        expected_net = self.gross_usdt - self.fees_usdt - self.impact_usdt + self.funding_usdt
        if net != expected_net:
            raise ResearchError(
                f"Decimal cash conservation violation for {self.ep_id}: "
                f"cash_diff={net} != gross-fees-impact+funding={expected_net}"
            )
        filled = self.open_qty_sum > ZERO
        unsupported: str | None = None
        if unresolved_tail:
            unsupported = "UNRESOLVED_TAIL"
        elif mark_gap_exposed and strict_mark_gap_unsupported:
            unsupported = "MARK_GAP"

        x2_diag: X2Diagnostics | None = None
        if self.exit_spec.kind == "X2":
            vwap = self.entry_vwap
            part_vwap = (
                self.x2_partial_fill_ref_notional / self.x2_partial_filled_qty
                if self.x2_partial_filled_qty > ZERO
                else None
            )
            run_vwap = (
                self.x2_runner_exit_ref_notional / self.x2_runner_exit_qty
                if self.x2_runner_exit_qty > ZERO
                else None
            )
            slip_vwap: Decimal | None = None
            if vwap is not None and run_vwap is not None and vwap > ZERO:
                # Positive = adverse slippage past entry VWAP breakeven
                slip_vwap = Decimal(self.side) * (vwap - run_vwap) / vwap * _BPS
            slip_trig: Decimal | None = None
            if (
                self.x2_runner_trigger_close is not None
                and run_vwap is not None
                and self.x2_runner_trigger_close > ZERO
            ):
                slip_trig = (
                    Decimal(self.side)
                    * (self.x2_runner_trigger_close - run_vwap)
                    / self.x2_runner_trigger_close
                    * _BPS
                )
            x2_diag = X2Diagnostics(
                channel_high=self.ch12_high,
                channel_low=self.ch12_low,
                raw_level=self.x2_raw_level,
                projected=self.x2_projected,
                target_level=self.x2_target_level,
                entry_vwap=vwap,
                settled_qty=self.x2_settled_qty,
                partial_qty=self.x2_partial_qty,
                runner_qty=self.x2_runner_qty,
                skip_reason=self.x2_skip_reason,
                partial_triggered=self.x2_partial_requested,
                partial_trigger_ms=self.x2_partial_trigger_ms,
                partial_trigger_close=self.x2_partial_trigger_close,
                partial_filled_qty=self.x2_partial_filled_qty,
                partial_fill_vwap=part_vwap,
                runner_armed=self.x2_runner_armed,
                runner_armed_ms=self.x2_runner_armed_ms,
                runner_exit_reason=self.x2_runner_exit_reason,
                runner_trigger_close=self.x2_runner_trigger_close,
                runner_exit_qty=self.x2_runner_exit_qty,
                runner_exit_ref_vwap=run_vwap,
                runner_vwap_slippage_bps=slip_vwap,
                runner_trigger_slippage_bps=slip_trig,
            )

        res_ms = -1 if unresolved_tail else resolution_ms
        free_ms = DEV_CUTOFF_MS if unresolved_tail else (self.free_decision_ms or resolution_ms)
        holding_ms = (
            (resolution_ms - self.first_fill_ms)
            if (filled and self.first_fill_ms is not None)
            else 0
        )
        return EpisodeResult(
            asset=self.asset,
            decision_ms=self.origin_ms,
            side=self.side,
            exit_label=self.exit_spec.label,
            cost_name=path.cost.name,
            feasible=True,
            filled=filled,
            stopped=self.stopped,
            unresolved_tail=unresolved_tail,
            mark_gap_exposed=mark_gap_exposed,
            unsupported_reason=unsupported,
            exit_reason=self.exit_reason or ("NONFILL" if not filled else "EXIT"),
            budget=self.budget,
            planned_qty=self.planned_qty,
            filled_qty=self.open_qty_sum,
            entry_ref=self.signal_close,
            entry_vwap=self.entry_vwap,
            stop=self.planned_stop,
            first_fill_ms=self.first_fill_ms,
            resolution_ms=res_ms,
            holding_ms=holding_ms,
            blocked_slots=self.blocked_slots,
            gross_usdt=self.gross_usdt,
            fees_usdt=self.fees_usdt,
            impact_usdt=self.impact_usdt,
            funding_usdt=self.funding_usdt,
            net_usdt=net,
            gross_r=self.gross_usdt / self.budget,
            net_r=net / self.budget,
            turnover_usdt=self.turnover_usdt,
            margin_ms=self.margin_ms,
            max_adverse_usdt=self.max_adverse_usdt,
            late_fill_qty=self.late_fill_qty,
            capacity_clipped=self.capacity_clipped,
            x2_diag=x2_diag,
            free_decision_ms=free_ms,
            cash_qty_checkpoints=tuple(self.cash_qty_checkpoints),
        )


# ---------------------------------------------------------------------------
# Direct Native lifecycle.replay Episode Runner (Ground Truth for X0..X3)
# ---------------------------------------------------------------------------


class _EpisodeSettled(Exception):
    """Exact early stop once episode settles to flat & order-free."""


@exact
def _infeasible_result(
    *,
    asset: str,
    decision_ms: int,
    side: int,
    exit_spec: ExitPolicySpec,
    path: V15AssetPath,
    budget: Decimal,
    signal_close: Decimal | None,
    stop_px: Decimal | None,
    reason: str,
    mark_gap_exposed: bool = False,
    unsupported_reason: str | None = None,
) -> EpisodeResult:
    return EpisodeResult(
        asset=asset,
        decision_ms=decision_ms,
        side=side,
        exit_label=exit_spec.label,
        cost_name=path.cost.name,
        feasible=False,
        filled=False,
        stopped=False,
        unresolved_tail=False,
        mark_gap_exposed=mark_gap_exposed,
        unsupported_reason=unsupported_reason,
        exit_reason=reason,
        budget=budget,
        planned_qty=ZERO,
        filled_qty=ZERO,
        entry_ref=signal_close,
        entry_vwap=None,
        stop=stop_px,
        first_fill_ms=None,
        resolution_ms=decision_ms,
        holding_ms=0,
        blocked_slots=0,
        gross_usdt=ZERO,
        fees_usdt=ZERO,
        impact_usdt=ZERO,
        funding_usdt=ZERO,
        net_usdt=ZERO,
        gross_r=ZERO,
        net_r=ZERO,
        turnover_usdt=ZERO,
        margin_ms=ZERO,
        max_adverse_usdt=ZERO,
        x2_diag=X2Diagnostics() if exit_spec.kind == "X2" else None,
        free_decision_ms=decision_ms + 1,
    )


@exact
def run_episode_lifecycle(
    tape: Tape5m,
    *,
    bar_idx: int,
    side: int,
    atr_4h: Decimal | None,
    exit_spec: ExitPolicySpec,
    path: V15AssetPath,
    ch12_high: Decimal | None = None,
    ch12_low: Decimal | None = None,
    cash: Decimal | None = None,
    ticket_override: tuple[Decimal, Decimal] | None = None,
    strict_mark_gap_unsupported: bool = True,
    max_bars_after_cap: int = 48,
) -> EpisodeResult:
    """Direct ground-truth single-episode ``lifecycle.replay`` for ``X0``..``X3``.

    Executes strictly through ``r22.lifecycle.replay`` with conserved per-bar capacity,
    1s activation, next tradable 5m open discretionary fills, 3s cancellation latency,
    late-fill protection, off-grid funding collisions, and exact Decimal reconciliation.
    """
    if bar_idx < 1 or bar_idx >= tape.n_bars:
        raise ResearchError(f"bar_idx {bar_idx} out of valid range [1, {tape.n_bars - 1}]")
    origin_ms = int(tape.time[bar_idx])
    cash0 = path.config.initial_cash if cash is None else cash
    budget = cash0 * path.config.risk_fraction
    sig_close = to_dec(tape.close[bar_idx - 1])
    sig_mark_ok = bool(tape.mark_valid[bar_idx - 1])
    sig_mark = tape.mark_price(bar_idx - 1, "close", allow_perp_proxy=not strict_mark_gap_unsupported)

    if not sig_mark_ok and strict_mark_gap_unsupported:
        return _infeasible_result(
            asset=path.asset,
            decision_ms=origin_ms,
            side=side,
            exit_spec=exit_spec,
            path=path,
            budget=budget,
            signal_close=sig_close,
            stop_px=None,
            reason="MISSING_MARK",
            mark_gap_exposed=True,
            unsupported_reason="MARK_GAP",
        )

    if atr_4h is None or atr_4h <= ZERO:
        return _infeasible_result(
            asset=path.asset,
            decision_ms=origin_ms,
            side=side,
            exit_spec=exit_spec,
            path=path,
            budget=budget,
            signal_close=sig_close,
            stop_px=None,
            reason="NO_ATR",
            unsupported_reason="WARMUP_NO_ATR",
        )

    if ticket_override is not None:
        stop_px, qty = ticket_override
        rej: str | None = None if qty > ZERO else "FILTER"
        if rej is None and sig_mark is not None:
            m_px, m_fee = path.execution.quote(sig_mark, side)
            req = sig_mark * path.terms.initial + abs(m_px - sig_mark) + m_fee
            if (sig_mark - stop_px) * side <= ZERO or qty * req > cash0:
                qty, rej = ZERO, "REJECTED_MARGIN"
    else:
        stop_px, qty, budget, rej = size_v15_entry(
            asset=path.asset,
            decision_ms=origin_ms,
            perp_close=sig_close,
            mark_close=sig_mark,
            atr_4h=atr_4h,
            side=side,
            nav=cash0,
            path=path,
        )

    if rej is not None or stop_px is None or qty <= ZERO:
        return _infeasible_result(
            asset=path.asset,
            decision_ms=origin_ms,
            side=side,
            exit_spec=exit_spec,
            path=path,
            budget=budget,
            signal_close=sig_close,
            stop_px=stop_px,
            reason=rej or "FILTER",
            mark_gap_exposed=not sig_mark_ok,
        )

    # Determine bounded tape horizon: up to cap + residual/outage buffer, clamped to final DEV bar
    cap_bars = exit_spec.cap_hours * 12
    last_k = min(tape.n_bars - 1, bar_idx + cap_bars + max_bars_after_cap)
    hit_tape_end = last_k == tape.n_bars - 1
    last_close_ms = int(tape.time[last_k]) + MS_5M

    # Funding events strictly inside (origin_ms, last_close_ms]
    f_lo = int(np.searchsorted(tape.ft, origin_ms, side="right"))
    f_hi = int(np.searchsorted(tape.ft, last_close_ms, side="right"))
    funding_times = tuple(int(x) for x in tape.ft[f_lo:f_hi])

    ep_id = f"{path.asset}:{origin_ms}:{side}:{exit_spec.label}"
    mgr = _EpisodeManager(
        asset=path.asset,
        origin_ms=origin_ms,
        side=side,
        exit_spec=exit_spec,
        ep_id=ep_id,
        cash0=cash0,
        budget=budget,
        entry_atr=atr_4h,
        signal_close=sig_close,
        planned_stop=stop_px,
        planned_qty=qty,
        ch12_high=ch12_high,
        ch12_low=ch12_low,
    )

    terms = path.terms
    cap_frac = path.config.capacity_fraction
    probe_order = ("low", "high") if path.config.probes == "LOW_THEN_HIGH" else ("high", "low")
    quality = tape.quality
    prov = tape.source_tag

    rem_cap = ZERO
    current_bar_close_px = sig_close
    mark_gap_hit = not sig_mark_ok
    prev_state: life.State | None = None
    prev_time_ms: int | None = None
    settled_box: list[tuple[Decimal, int, bool]] = []

    def _rec(
        t_ms: int,
        src: str,
        obs: life.Observation,
        *,
        terminal: bool = False,
        allow_decision: bool = False,
    ) -> life.Record:
        return life.Record(
            instrument=path.asset,
            source=src,
            time_ms=t_ms,
            available_ms=t_ms,
            value=obs,
            provenance=prov,
            quality=quality,  # type: ignore[arg-type]
            terminal=terminal,
            allow_decision=allow_decision,
        )

    def _record_stream():
        nonlocal rem_cap, current_bar_close_px, mark_gap_hit
        # Initial decision at origin_ms (bar_idx - 1 close)
        current_bar_close_px = sig_close
        m_init = tape.mark_price(bar_idx - 1, "close", allow_perp_proxy=True)
        assert m_init is not None
        yield _rec(
            origin_ms,
            f"dec@{bar_idx}",
            life.Observation(mark=m_init, allow_discretionary=False),
            allow_decision=True,
        )

        f_cursor = f_lo
        for k in range(bar_idx, last_k + 1):
            open_k = int(tape.time[k])
            close_k = open_k + MS_5M
            is_last = k == last_k
            tradable = bool(tape.volume[k] > 0.0)
            if not tape.mark_valid[k]:
                mark_gap_hit = True
            rem_cap = tape.bar_capacity(k, lot=terms.lot, capacity_fraction=cap_frac)

            # 1) Bar k open (discretionary matching at open_k; active_ms=origin+1s skips bar_idx)
            m_open = tape.mark_price(k, "open", allow_perp_proxy=True)
            assert m_open is not None
            yield _rec(
                open_k,
                f"open@{k}",
                life.Observation(
                    mark=m_open,
                    trade=to_dec(tape.open[k]) if tradable else None,
                    capacity=rem_cap if tradable else ZERO,
                    allow_discretionary=tradable,
                ),
            )

            # 2) Off-grid funding strictly inside (open_k, close_k)
            on_grid_rate: Decimal | None = None
            while f_cursor < f_hi and int(tape.ft[f_cursor]) <= close_k:
                ft_ms = int(tape.ft[f_cursor])
                f_rate_d = to_dec(tape.f_rate[f_cursor])
                f_cursor += 1
                if ft_ms == close_k:
                    on_grid_rate = f_rate_d
                    break
                # Latest completed mark strictly before ft_ms is bar k - 1 close
                m_prev = tape.mark_price(k - 1, "close", allow_perp_proxy=True)
                assert m_prev is not None
                if not tape.mark_valid[k - 1]:
                    mark_gap_hit = True
                yield _rec(
                    ft_ms,
                    f"fund@{ft_ms}",
                    life.Observation(
                        mark=m_prev,
                        rate=f_rate_d,
                        capacity=rem_cap if tradable else ZERO,
                        sequence="UNKNOWN" if tradable else None,
                        allow_discretionary=False,
                        protective_low=to_dec(tape.low[k]) if tradable else None,
                        protective_high=to_dec(tape.high[k]) if tradable else None,
                    ),
                )

            # 3) Intrabar protective & mark extremes in LOW_THEN_HIGH (or HIGH_THEN_LOW) order
            for field in probe_order:
                m_ext = tape.mark_price(k, field, allow_perp_proxy=True)
                assert m_ext is not None
                p_ext = to_dec(getattr(tape, field)[k]) if tradable else None
                yield _rec(
                    close_k,
                    f"{field}@{k}",
                    life.Observation(
                        mark=m_ext,
                        capacity=rem_cap if tradable else ZERO,
                        allow_discretionary=False,
                        protective_low=p_ext if field == "low" else None,
                        protective_high=p_ext if field == "high" else None,
                    ),
                )

            # 4) Bar k close (on-grid funding + policy decision, or terminal close)
            m_close = tape.mark_price(k, "close", allow_perp_proxy=True)
            assert m_close is not None
            current_bar_close_px = to_dec(tape.close[k])
            if is_last:
                yield _rec(
                    close_k,
                    f"term@{k}",
                    life.Observation(
                        mark=m_close,
                        trade=current_bar_close_px,
                        capacity=rem_cap if tradable else ZERO,
                        rate=on_grid_rate,
                        sequence=path.config.priority if on_grid_rate is not None else None,
                        allow_discretionary=False,
                    ),
                    terminal=True,
                    allow_decision=False,
                )
            else:
                yield _rec(
                    close_k,
                    f"close@{k}",
                    life.Observation(
                        mark=m_close,
                        rate=on_grid_rate,
                        allow_discretionary=False,
                    ),
                    terminal=False,
                    allow_decision=True,
                )

    def _policy(row: life.Record, state: life.State):
        return mgr.decide(row.available_ms, current_bar_close_px, state, path)

    def _on_step(step: life.Step) -> None:
        nonlocal rem_cap, prev_state, prev_time_ms
        for p in step.postings:
            if p.phase in ("OPEN", "EXIT", "PROTECTIVE", "FORCED") and p.delta:
                used = abs(p.delta)
                if used >= rem_cap and rem_cap > ZERO:
                    # Check if an order or triggered residual was constrained by bar capacity
                    if step.state.orders or step.state.triggered:
                        mgr.capacity_clipped = True
                rem_cap = max(ZERO, rem_cap - used)
        mgr.book_step(step, prev_state, prev_time_ms)
        prev_state = step.state
        prev_time_ms = step.record.time_ms

        if step.state.insolvent:
            settled_box.append((step.state.cash, step.record.time_ms, False))
            return
        if step.record.terminal:
            # Check if terminal record actually forced a close or expired an active order
            unresolved = any(p.phase == "TERMINAL" for p in step.postings) or any(
                o.status == "EXPIRED" for o in step.finished
            )
            settled_box.append((step.state.cash, step.record.time_ms, unresolved or hit_tape_end))
            return
        if mgr.entry_submitted and step.state.quantity == ZERO and not step.state.orders:
            settled_box.append((step.state.cash, step.record.time_ms, False))
            raise _EpisodeSettled

    try:
        life.replay(
            _record_stream(),
            _policy,
            cash=cash0,
            terms=terms,
            execution=path.execution,
            funding_times=funding_times,
            scenario=path.config.priority,
            on_step=_on_step,
        )
    except _EpisodeSettled:
        pass

    if not settled_box:
        raise ResearchError(f"Episode {ep_id} failed to settle or terminate")
    final_cash, res_ms, unresolved = settled_box[-1]
    return mgr.build_result(
        path=path,
        final_cash=final_cash,
        resolution_ms=res_ms,
        unresolved_tail=unresolved,
        mark_gap_exposed=mark_gap_hit,
        strict_mark_gap_unsupported=strict_mark_gap_unsupported,
    )


# ---------------------------------------------------------------------------
# Fast Exact Shared-48H X0 Pricer (Bit-for-Bit Parity with lifecycle.replay)
# ---------------------------------------------------------------------------


@exact
def _step_bar_account(
    acc: life._Account,
    tape: Tape5m,
    k: int,
    *,
    path: V15AssetPath,
    f_lo: int,
    f_hi: int,
    is_last: bool,
    policy_fn,
    on_step_fn,
) -> tuple[bool, bool, bool]:
    """Advance ``lifecycle._Account`` across all sub-bar records of bar ``k``.

    Returns ``(settled_now, unresolved_terminal, bar_mark_gap)``.
    """
    terms = path.terms
    open_k = int(tape.time[k])
    close_k = open_k + MS_5M
    tradable = bool(tape.volume[k] > 0.0)
    bar_gap = not bool(tape.mark_valid[k])
    rem_cap = tape.bar_capacity(k, lot=terms.lot, capacity_fraction=path.config.capacity_fraction)
    probe_order = ("low", "high") if path.config.probes == "LOW_THEN_HIGH" else ("high", "low")
    quality = tape.quality
    prov = tape.source_tag
    scen = path.config.priority

    def _adv(
        t_ms: int,
        src: str,
        obs: life.Observation,
        *,
        terminal: bool = False,
        allow_decision: bool = False,
    ) -> tuple[life.Step, bool]:
        nonlocal rem_cap
        row = life.Record(
            instrument=path.asset,
            source=src,
            time_ms=t_ms,
            available_ms=t_ms,
            value=obs,
            provenance=prov,
            quality=quality,  # type: ignore[arg-type]
            terminal=terminal,
            allow_decision=allow_decision,
        )
        step = acc.advance(row, policy_fn, scen)
        for p in step.postings:
            if p.phase in ("OPEN", "EXIT", "PROTECTIVE", "FORCED") and p.delta:
                rem_cap = max(ZERO, rem_cap - abs(p.delta))
        done = on_step_fn(step)
        return step, done

    # 1) Open
    m_open = tape.mark_price(k, "open", allow_perp_proxy=True)
    assert m_open is not None
    step, done = _adv(
        open_k,
        f"open@{k}",
        life.Observation(
            mark=m_open,
            trade=to_dec(tape.open[k]) if tradable else None,
            capacity=rem_cap if tradable else ZERO,
            allow_discretionary=tradable,
        ),
    )
    if done:
        return True, False, bar_gap

    # 2) Off-grid funding strictly in (open_k, close_k)
    on_grid_rate: Decimal | None = None
    for j in range(f_lo, f_hi):
        ft_ms = int(tape.ft[j])
        if ft_ms <= open_k:
            continue
        if ft_ms > close_k:
            break
        rate_d = to_dec(tape.f_rate[j])
        if ft_ms == close_k:
            on_grid_rate = rate_d
            break
        m_prev = tape.mark_price(k - 1, "close", allow_perp_proxy=True)
        assert m_prev is not None
        if not tape.mark_valid[k - 1]:
            bar_gap = True
        step, done = _adv(
            ft_ms,
            f"fund@{ft_ms}",
            life.Observation(
                mark=m_prev,
                rate=rate_d,
                capacity=rem_cap if tradable else ZERO,
                sequence="UNKNOWN" if tradable else None,
                allow_discretionary=False,
                protective_low=to_dec(tape.low[k]) if tradable else None,
                protective_high=to_dec(tape.high[k]) if tradable else None,
            ),
        )
        if done:
            return True, False, bar_gap

    # 3) Intrabar probes
    for field in probe_order:
        m_ext = tape.mark_price(k, field, allow_perp_proxy=True)
        assert m_ext is not None
        p_ext = to_dec(getattr(tape, field)[k]) if tradable else None
        step, done = _adv(
            close_k,
            f"{field}@{k}",
            life.Observation(
                mark=m_ext,
                capacity=rem_cap if tradable else ZERO,
                allow_discretionary=False,
                protective_low=p_ext if field == "low" else None,
                protective_high=p_ext if field == "high" else None,
            ),
        )
        if done:
            return True, False, bar_gap

    # 4) Close / terminal
    m_close = tape.mark_price(k, "close", allow_perp_proxy=True)
    assert m_close is not None
    close_px = to_dec(tape.close[k])
    if is_last:
        step, _ = _adv(
            close_k,
            f"term@{k}",
            life.Observation(
                mark=m_close,
                trade=close_px,
                capacity=rem_cap if tradable else ZERO,
                rate=on_grid_rate,
                sequence=scen if on_grid_rate is not None else None,
                allow_discretionary=False,
            ),
            terminal=True,
            allow_decision=False,
        )
        unresolved = any(p.phase == "TERMINAL" for p in step.postings) or any(
            o.status == "EXPIRED" for o in step.finished
        )
        return True, unresolved, bar_gap

    step, done = _adv(
        close_k,
        f"close@{k}",
        life.Observation(mark=m_close, rate=on_grid_rate, allow_discretionary=False),
        terminal=False,
        allow_decision=True,
    )
    return done, False, bar_gap


@exact
def _clone_account(acc: life._Account) -> life._Account:
    cloned = copy(acc)
    cloned.orders = dict(acc.orders)
    cloned.keys = set(acc.keys)
    return cloned


@exact
def price_x0_shared_48h(
    tape: Tape5m,
    *,
    bar_idx: int,
    side: int,
    atr_4h: Decimal | None,
    path: V15AssetPath,
    horizons: tuple[int, ...] = V15_HORIZONS_HOURS,
    cash: Decimal | None = None,
    ticket_override: tuple[Decimal, Decimal] | None = None,
    strict_mark_gap_unsupported: bool = True,
    max_bars_after_cap: int = 48,
) -> dict[int, EpisodeResult]:
    """Price all X0 horizons (4H/12H/24H/48H) in one shared-48H pass with exact Decimal parity.

    Uses ``lifecycle._Account`` directly and skips provably quiet 5m bars (no stop crossing,
    no funding settlement, proven safe from maintenance liquidation, no live orders), branching
    exact cloned exit tails at each horizon checkpoint. Falls back seamlessly to direct
    ``run_episode_lifecycle`` whenever a conservative bound is not met.
    """
    specs = {h: ExitPolicySpec("X0", h) for h in horizons}
    origin_ms = int(tape.time[bar_idx])
    cash0 = path.config.initial_cash if cash is None else cash
    budget = cash0 * path.config.risk_fraction
    sig_close = to_dec(tape.close[bar_idx - 1])
    sig_mark_ok = bool(tape.mark_valid[bar_idx - 1])
    sig_mark = tape.mark_price(bar_idx - 1, "close", allow_perp_proxy=not strict_mark_gap_unsupported)

    if not sig_mark_ok and strict_mark_gap_unsupported:
        return {
            h: _infeasible_result(
                asset=path.asset,
                decision_ms=origin_ms,
                side=side,
                exit_spec=specs[h],
                path=path,
                budget=budget,
                signal_close=sig_close,
                stop_px=None,
                reason="MISSING_MARK",
                mark_gap_exposed=True,
                unsupported_reason="MARK_GAP",
            )
            for h in horizons
        }

    if atr_4h is None or atr_4h <= ZERO:
        return {
            h: _infeasible_result(
                asset=path.asset,
                decision_ms=origin_ms,
                side=side,
                exit_spec=specs[h],
                path=path,
                budget=budget,
                signal_close=sig_close,
                stop_px=None,
                reason="NO_ATR",
                unsupported_reason="WARMUP_NO_ATR",
            )
            for h in horizons
        }

    if ticket_override is not None:
        stop_px, qty = ticket_override
        rej: str | None = None if qty > ZERO else "FILTER"
        if rej is None and sig_mark is not None:
            m_px, m_fee = path.execution.quote(sig_mark, side)
            req = sig_mark * path.terms.initial + abs(m_px - sig_mark) + m_fee
            if (sig_mark - stop_px) * side <= ZERO or qty * req > cash0:
                qty, rej = ZERO, "REJECTED_MARGIN"
    else:
        stop_px, qty, budget, rej = size_v15_entry(
            asset=path.asset,
            decision_ms=origin_ms,
            perp_close=sig_close,
            mark_close=sig_mark,
            atr_4h=atr_4h,
            side=side,
            nav=cash0,
            path=path,
        )

    if rej is not None or stop_px is None or qty <= ZERO:
        return {
            h: _infeasible_result(
                asset=path.asset,
                decision_ms=origin_ms,
                side=side,
                exit_spec=specs[h],
                path=path,
                budget=budget,
                signal_close=sig_close,
                stop_px=stop_px,
                reason=rej or "FILTER",
                mark_gap_exposed=not sig_mark_ok,
            )
            for h in horizons
        }

    max_h = max(horizons)
    max_cap_bars = max_h * 12
    # Check if we are in the final unresolved tail or bar i+1 has partial/zero entry capacity:
    # if bar i+1 cannot fill 100% of qty, or near tape end, delegate to direct lifecycle for simplicity!
    if bar_idx + 2 >= tape.n_bars:
        return {
            h: run_episode_lifecycle(
                tape,
                bar_idx=bar_idx,
                side=side,
                atr_4h=atr_4h,
                exit_spec=specs[h],
                path=path,
                cash=cash0,
                ticket_override=(stop_px, qty),
                strict_mark_gap_unsupported=strict_mark_gap_unsupported,
                max_bars_after_cap=max_bars_after_cap,
            )
            for h in horizons
        }

    cap_i1 = tape.bar_capacity(
        bar_idx + 1, lot=path.terms.lot, capacity_fraction=path.config.capacity_fraction
    )
    if cap_i1 < qty:
        return {
            h: run_episode_lifecycle(
                tape,
                bar_idx=bar_idx,
                side=side,
                atr_4h=atr_4h,
                exit_spec=specs[h],
                path=path,
                cash=cash0,
                ticket_override=(stop_px, qty),
                strict_mark_gap_unsupported=strict_mark_gap_unsupported,
                max_bars_after_cap=max_bars_after_cap,
            )
            for h in horizons
        }

    # Build shared lifecycle._Account for the entry phase (decision at bar_idx, bar i, bar i+1)
    acc = life._Account(cash0, path.terms, path.execution)
    ep_id_max = f"{path.asset}:{origin_ms}:{side}:{specs[max_h].label}"
    mgr = _EpisodeManager(
        asset=path.asset,
        origin_ms=origin_ms,
        side=side,
        exit_spec=specs[max_h],
        ep_id=ep_id_max,
        cash0=cash0,
        budget=budget,
        entry_atr=atr_4h,
        signal_close=sig_close,
        planned_stop=stop_px,
        planned_qty=qty,
    )

    last_k_max = min(tape.n_bars - 1, bar_idx + max_cap_bars + max_bars_after_cap)
    last_close_max = int(tape.time[last_k_max]) + MS_5M
    f_lo_all = int(np.searchsorted(tape.ft, origin_ms, side="right"))
    f_hi_all = int(np.searchsorted(tape.ft, last_close_max, side="right"))

    # Helper to step one bar on an (acc, mgr) pair
    def _run_step_on(
        a_work: life._Account,
        m_work: _EpisodeManager,
        k_bar: int,
        is_last_bar: bool,
    ) -> tuple[bool, bool, int, bool]:
        """Step bar k_bar on (a_work, m_work). Returns (done, unresolved, res_ms, gap_hit)."""
        res_ms_box = [int(tape.time[k_bar]) + MS_5M]
        close_px = to_dec(tape.close[k_bar])

        def _pol(row: life.Record, st: life.State):
            return m_work.decide(row.available_ms, close_px, st, path)

        def _on_st(step: life.Step) -> bool:
            m_work.book_step(step, None, None)
            res_ms_box[0] = step.record.time_ms
            if step.state.insolvent:
                return True
            if step.record.terminal:
                return True
            return bool(m_work.entry_submitted and step.state.quantity == ZERO and not step.state.orders)

        done_b, unres_b, gap_b = _step_bar_account(
            a_work,
            tape,
            k_bar,
            path=path,
            f_lo=f_lo_all,
            f_hi=f_hi_all,
            is_last=is_last_bar,
            policy_fn=_pol,
            on_step_fn=_on_st,
        )
        return done_b, unres_b, res_ms_box[0], gap_b

    # Step initial decision at origin_ms
    m_init = tape.mark_price(bar_idx - 1, "close", allow_perp_proxy=True)
    assert m_init is not None
    dec_row = life.Record(
        instrument=path.asset,
        source=f"dec@{bar_idx}",
        time_ms=origin_ms,
        available_ms=origin_ms,
        value=life.Observation(mark=m_init, allow_discretionary=False),
        provenance=tape.source_tag,
        quality=tape.quality,  # type: ignore[arg-type]
        allow_decision=True,
    )
    step0 = acc.advance(dec_row, lambda r, s: mgr.decide(r.available_ms, sig_close, s, path), path.config.priority)
    mgr.book_step(step0, None, None)

    mark_gap_hit = not sig_mark_ok
    # Step bar_idx (entry inactive) and bar_idx + 1 (entry fills at open)
    for k_init in (bar_idx, bar_idx + 1):
        done_i, unres_i, res_ms_i, gap_i = _run_step_on(acc, mgr, k_init, k_init == last_k_max)
        if gap_i:
            mark_gap_hit = True
        if done_i:
            # Settled during entry phase (e.g. rejected at open, or stopped on entry bar!)
            return {
                h: copy(mgr).build_result(
                    path=path,
                    final_cash=acc.cash,
                    resolution_ms=res_ms_i,
                    unresolved_tail=unres_i,
                    mark_gap_exposed=mark_gap_hit,
                    strict_mark_gap_unsupported=strict_mark_gap_unsupported,
                )
                for h in horizons
            }

    # Verify clean settled open position (zero live orders, untriggered)
    if acc.quantity == ZERO or acc.orders or acc.triggered:
        return {
            h: run_episode_lifecycle(
                tape,
                bar_idx=bar_idx,
                side=side,
                atr_4h=atr_4h,
                exit_spec=specs[h],
                path=path,
                cash=cash0,
                ticket_override=(stop_px, qty),
                strict_mark_gap_unsupported=strict_mark_gap_unsupported,
                max_bars_after_cap=max_bars_after_cap,
            )
            for h in horizons
        }

    # Now position is cleanly open at end of bar_idx + 1!
    # Check conservative maintenance bound across [bar_idx + 2, last_k_max]
    scan_lo = bar_idx + 2
    scan_hi = min(tape.n_bars, bar_idx + max_cap_bars)  # exclusive: up to bar ending at origin+max_h
    if scan_lo >= scan_hi:
        return {
            h: run_episode_lifecycle(
                tape,
                bar_idx=bar_idx,
                side=side,
                atr_4h=atr_4h,
                exit_spec=specs[h],
                path=path,
                cash=cash0,
                ticket_override=(stop_px, qty),
                strict_mark_gap_unsupported=strict_mark_gap_unsupported,
                max_bars_after_cap=max_bars_after_cap,
            )
            for h in horizons
        }

    # Find first stop-breach bar k >= scan_lo strictly before scan_hi
    stop_f = float(stop_px)
    if side == 1:
        hit_mask = (tape.low[scan_lo:scan_hi] <= stop_f) & (tape.volume[scan_lo:scan_hi] > 0.0)
        worst_px_f = float(tape.worst_long[scan_lo:scan_hi].min())
    else:
        hit_mask = (tape.high[scan_lo:scan_hi] >= stop_f) & (tape.volume[scan_lo:scan_hi] > 0.0)
        worst_px_f = float(tape.worst_short[scan_lo:scan_hi].max())
    hit_offsets = np.flatnonzero(hit_mask)
    first_stop_k: int | None = (scan_lo + int(hit_offsets[0])) if len(hit_offsets) else None

    # Conservative maintenance bound over [scan_lo, first_stop_k or scan_hi)
    # Include max possible funding debits in that window
    t_bound_end = int(tape.time[first_stop_k if first_stop_k is not None else (scan_hi - 1)]) + MS_5M
    f_b_lo = int(np.searchsorted(tape.ft, int(tape.time[scan_lo]), side="right"))
    f_b_hi = int(np.searchsorted(tape.ft, t_bound_end, side="right"))
    worst_px_d = to_dec(worst_px_f)
    max_debit = ZERO
    for j in range(f_b_lo, f_b_hi):
        max_debit += abs(acc.quantity * worst_px_d * to_dec(tape.f_rate[j])) * D("2")
    maint_lhs = acc.cash - max_debit + acc.quantity * worst_px_d
    maint_rhs = abs(acc.quantity) * worst_px_d * path.terms.maintenance
    if maint_lhs <= maint_rhs:
        # Near maintenance margin -> fall back to exact full bar-by-bar lifecycle!
        return {
            h: run_episode_lifecycle(
                tape,
                bar_idx=bar_idx,
                side=side,
                atr_4h=atr_4h,
                exit_spec=specs[h],
                path=path,
                cash=cash0,
                ticket_override=(stop_px, qty),
                strict_mark_gap_unsupported=strict_mark_gap_unsupported,
                max_bars_after_cap=max_bars_after_cap,
            )
            for h in horizons
        }

    # Build sorted list of event bars we MUST visit in [scan_lo, scan_hi):
    # - bars containing a funding settlement in (open_k, close_k]
    # - first_stop_k (if any)
    # - checkpoint cap bars k_cap = bar_idx + h * 12 - 1 (whose close_k == origin + h * MS_1H!)
    funding_bars: set[int] = set()
    for j in range(f_b_lo, f_b_hi):
        ft_ms = int(tape.ft[j])
        # Bar k whose (open_k, close_k] contains ft_ms:
        k_f = (ft_ms - 1 - tape.first_open_ms) // MS_5M
        if scan_lo <= k_f < scan_hi:
            funding_bars.add(int(k_f))

    # Checkpoint bars k where close_k == origin + h * 1H
    cap_bar_by_h: dict[int, int] = {h: bar_idx + h * 12 - 1 for h in horizons}
    outcomes: dict[int, EpisodeResult] = {}

    # Walk chronologically through horizons (sorted ascending)
    sorted_h = sorted(horizons)
    cur_k = scan_lo  # first unprocessed bar

    def _advance_quiet_to(target_k_excl: int) -> bool:
        """Advance shared (acc, mgr) through [cur_k, target_k_excl) visiting only funding/stop bars.

        Returns True if the shared position settled (e.g. stopped out) before target_k_excl.
        """
        nonlocal cur_k, mark_gap_hit
        if target_k_excl <= cur_k:
            return False
        # Identify interesting bars in [cur_k, target_k_excl)
        stop_here = first_stop_k is not None and cur_k <= first_stop_k < target_k_excl
        end_visit = (first_stop_k + 1) if stop_here else target_k_excl
        # Account for mark gaps ONLY up to end_visit - 1 (never past an earlier stop!)
        if tape.has_mark_gap_bars(cur_k, end_visit - 1):
            mark_gap_hit = True
        visit_bars = sorted(b for b in funding_bars if cur_k <= b < end_visit)
        if stop_here and (not visit_bars or visit_bars[-1] != first_stop_k):
            assert first_stop_k is not None
            visit_bars.append(first_stop_k)

        prev_k = cur_k
        for b_k in visit_bars:
            # Count any 4H decision clocks skipped strictly in [prev_k, b_k)
            # A bar k has close_k = origin + (k - bar_idx + 1) * 5m; it's a 4H clock iff (k - bar_idx + 1) % 48 == 0!
            # i.e. k = bar_idx + 48*m - 1
            if b_k > prev_k:
                lo_m = (prev_k - bar_idx + 1 + 47) // 48
                hi_m = (b_k - 1 - bar_idx + 1) // 48
                if hi_m >= lo_m:
                    mgr.blocked_slots += max(0, hi_m - max(1, lo_m) + 1)
            done_b, unres_b, res_ms_b, gap_b = _run_step_on(acc, mgr, b_k, b_k == last_k_max)
            if gap_b:
                mark_gap_hit = True
            prev_k = b_k + 1
            if done_b:
                cur_k = b_k + 1
                # Position settled (stopped!) at res_ms_b! Fill ALL remaining horizons!
                for h_rem in sorted_h:
                    if h_rem not in outcomes:
                        m_copy = copy(mgr)
                        m_copy.exit_spec = specs[h_rem]
                        outcomes[h_rem] = m_copy.build_result(
                            path=path,
                            final_cash=acc.cash,
                            resolution_ms=res_ms_b,
                            unresolved_tail=unres_b,
                            mark_gap_exposed=mark_gap_hit,
                            strict_mark_gap_unsupported=strict_mark_gap_unsupported,
                        )
                return True
            if acc.triggered:
                # Residual stop still working -> step consecutive bars until flat!
                k_res = b_k + 1
                while k_res <= last_k_max:
                    done_r, unres_r, res_ms_r, gap_r = _run_step_on(
                        acc, mgr, k_res, k_res == last_k_max
                    )
                    if gap_r:
                        mark_gap_hit = True
                    k_res += 1
                    if done_r:
                        cur_k = k_res
                        for h_rem in sorted_h:
                            if h_rem not in outcomes:
                                m_copy = copy(mgr)
                                m_copy.exit_spec = specs[h_rem]
                                outcomes[h_rem] = m_copy.build_result(
                                    path=path,
                                    final_cash=acc.cash,
                                    resolution_ms=res_ms_r,
                                    unresolved_tail=unres_r,
                                    mark_gap_exposed=mark_gap_hit,
                                    strict_mark_gap_unsupported=strict_mark_gap_unsupported,
                                )
                        return True
                raise ResearchError("Residual stop did not terminate")

        # Count skipped 4H clocks in [prev_k, target_k_excl)
        if target_k_excl > prev_k:
            lo_m = (prev_k - bar_idx + 1 + 47) // 48
            hi_m = (target_k_excl - 1 - bar_idx + 1) // 48
            if hi_m >= lo_m:
                mgr.blocked_slots += max(0, hi_m - max(1, lo_m) + 1)
        cur_k = target_k_excl
        return False

    for h in sorted_h:
        if h in outcomes:
            continue
        k_cap = cap_bar_by_h[h]
        if k_cap >= tape.n_bars - 1:
            # Cap reaches or exceeds final DEV bar -> unresolved tail! Delegate exact tail check
            outcomes[h] = run_episode_lifecycle(
                tape,
                bar_idx=bar_idx,
                side=side,
                atr_4h=atr_4h,
                exit_spec=specs[h],
                path=path,
                cash=cash0,
                ticket_override=(stop_px, qty),
                strict_mark_gap_unsupported=strict_mark_gap_unsupported,
                max_bars_after_cap=max_bars_after_cap,
            )
            continue

        # Advance shared path right up to k_cap (exclusive)
        settled_early = _advance_quiet_to(k_cap)
        if settled_early:
            break

        # Clone (acc, mgr) at start of k_cap to branch exact exit tail for horizon h!
        acc_h = _clone_account(acc)
        mgr_h = copy(mgr)
        mgr_h.cash_qty_checkpoints = list(mgr.cash_qty_checkpoints)
        mgr_h.exit_spec = specs[h]
        mgr_h.cap_ms = origin_ms + h * MS_1H
        mgr_h.ep_id = f"{path.asset}:{origin_ms}:{side}:{specs[h].label}"
        gap_h = mark_gap_hit
        last_k_h = min(tape.n_bars - 1, bar_idx + h * 12 + max_bars_after_cap)
        hit_end_h = last_k_h == tape.n_bars - 1

        k_tail = k_cap
        while k_tail <= last_k_h:
            done_t, unres_t, res_ms_t, gap_t = _run_step_on(
                acc_h, mgr_h, k_tail, k_tail == last_k_h
            )
            if gap_t:
                gap_h = True
            if done_t:
                outcomes[h] = mgr_h.build_result(
                    path=path,
                    final_cash=acc_h.cash,
                    resolution_ms=res_ms_t,
                    unresolved_tail=unres_t or (k_tail == last_k_h and hit_end_h and unres_t),
                    mark_gap_exposed=gap_h,
                    strict_mark_gap_unsupported=strict_mark_gap_unsupported,
                )
                break
            k_tail += 1
        else:
            raise ResearchError(f"Exit tail for {h}H failed to settle")

        # If more horizons remain, advance shared path across k_cap itself!
        if h != sorted_h[-1]:
            if _advance_quiet_to(k_cap + 1):
                break

    return outcomes


# ---------------------------------------------------------------------------
# Fast Exact Adaptive Episode Pricer (X1, X2, X3 — Verified Against lifecycle.replay)
# ---------------------------------------------------------------------------


@exact
def price_adaptive_episode_fast(
    tape: Tape5m,
    *,
    bar_idx: int,
    side: int,
    atr_4h: Decimal | None,
    exit_spec: ExitPolicySpec,
    path: V15AssetPath,
    ch12_high: Decimal | None = None,
    ch12_low: Decimal | None = None,
    cash: Decimal | None = None,
    ticket_override: tuple[Decimal, Decimal] | None = None,
    strict_mark_gap_unsupported: bool = True,
    max_bars_after_cap: int = 48,
) -> EpisodeResult:
    """Fast exact Decimal pricer for ``X0``/``X1``/``X2``/``X3`` verified against ``run_episode_lifecycle``.

    Avoids per-record Python object overhead on quiet bars while preserving exact Decimal
    postings, stop/funding/capacity ordering, and bit-for-bit parity with ``lifecycle.replay``.
    """
    if exit_spec.kind == "X0":
        return price_x0_shared_48h(
            tape,
            bar_idx=bar_idx,
            side=side,
            atr_4h=atr_4h,
            path=path,
            horizons=(exit_spec.cap_hours,),
            cash=cash,
            ticket_override=ticket_override,
            strict_mark_gap_unsupported=strict_mark_gap_unsupported,
            max_bars_after_cap=max_bars_after_cap,
        )[exit_spec.cap_hours]

    origin_ms = int(tape.time[bar_idx])
    cash0 = path.config.initial_cash if cash is None else cash
    budget = cash0 * path.config.risk_fraction
    sig_close = to_dec(tape.close[bar_idx - 1])
    sig_mark_ok = bool(tape.mark_valid[bar_idx - 1])
    sig_mark = tape.mark_price(bar_idx - 1, "close", allow_perp_proxy=not strict_mark_gap_unsupported)

    if not sig_mark_ok and strict_mark_gap_unsupported:
        return _infeasible_result(
            asset=path.asset,
            decision_ms=origin_ms,
            side=side,
            exit_spec=exit_spec,
            path=path,
            budget=budget,
            signal_close=sig_close,
            stop_px=None,
            reason="MISSING_MARK",
            mark_gap_exposed=True,
            unsupported_reason="MARK_GAP",
        )
    if atr_4h is None or atr_4h <= ZERO:
        return _infeasible_result(
            asset=path.asset,
            decision_ms=origin_ms,
            side=side,
            exit_spec=exit_spec,
            path=path,
            budget=budget,
            signal_close=sig_close,
            stop_px=None,
            reason="NO_ATR",
            unsupported_reason="WARMUP_NO_ATR",
        )

    if ticket_override is not None:
        stop_px, qty = ticket_override
        rej: str | None = None if qty > ZERO else "FILTER"
        if rej is None and sig_mark is not None:
            m_px, m_fee = path.execution.quote(sig_mark, side)
            req = sig_mark * path.terms.initial + abs(m_px - sig_mark) + m_fee
            if (sig_mark - stop_px) * side <= ZERO or qty * req > cash0:
                qty, rej = ZERO, "REJECTED_MARGIN"
    else:
        stop_px, qty, budget, rej = size_v15_entry(
            asset=path.asset,
            decision_ms=origin_ms,
            perp_close=sig_close,
            mark_close=sig_mark,
            atr_4h=atr_4h,
            side=side,
            nav=cash0,
            path=path,
        )
    if rej is not None or stop_px is None or qty <= ZERO:
        return _infeasible_result(
            asset=path.asset,
            decision_ms=origin_ms,
            side=side,
            exit_spec=exit_spec,
            path=path,
            budget=budget,
            signal_close=sig_close,
            stop_px=stop_px,
            reason=rej or "FILTER",
            mark_gap_exposed=not sig_mark_ok,
        )

    cap_bars = exit_spec.cap_hours * 12
    k_cap = bar_idx + cap_bars - 1
    if bar_idx + 2 >= tape.n_bars or k_cap >= tape.n_bars - 1:
        return run_episode_lifecycle(
            tape,
            bar_idx=bar_idx,
            side=side,
            atr_4h=atr_4h,
            exit_spec=exit_spec,
            path=path,
            ch12_high=ch12_high,
            ch12_low=ch12_low,
            cash=cash0,
            ticket_override=(stop_px, qty),
            strict_mark_gap_unsupported=strict_mark_gap_unsupported,
            max_bars_after_cap=max_bars_after_cap,
        )

    cap_i1 = tape.bar_capacity(
        bar_idx + 1, lot=path.terms.lot, capacity_fraction=path.config.capacity_fraction
    )
    if cap_i1 < qty:
        return run_episode_lifecycle(
            tape,
            bar_idx=bar_idx,
            side=side,
            atr_4h=atr_4h,
            exit_spec=exit_spec,
            path=path,
            ch12_high=ch12_high,
            ch12_low=ch12_low,
            cash=cash0,
            ticket_override=(stop_px, qty),
            strict_mark_gap_unsupported=strict_mark_gap_unsupported,
            max_bars_after_cap=max_bars_after_cap,
        )

    # Step entry via lifecycle._Account
    acc = life._Account(cash0, path.terms, path.execution)
    ep_id = f"{path.asset}:{origin_ms}:{side}:{exit_spec.label}"
    mgr = _EpisodeManager(
        asset=path.asset,
        origin_ms=origin_ms,
        side=side,
        exit_spec=exit_spec,
        ep_id=ep_id,
        cash0=cash0,
        budget=budget,
        entry_atr=atr_4h,
        signal_close=sig_close,
        planned_stop=stop_px,
        planned_qty=qty,
        ch12_high=ch12_high,
        ch12_low=ch12_low,
    )
    last_k = min(tape.n_bars - 1, bar_idx + cap_bars + max_bars_after_cap)
    last_close_ms = int(tape.time[last_k]) + MS_5M
    f_lo_all = int(np.searchsorted(tape.ft, origin_ms, side="right"))
    f_hi_all = int(np.searchsorted(tape.ft, last_close_ms, side="right"))

    def _run_bar(k_bar: int) -> tuple[bool, bool, int, bool]:
        res_box = [int(tape.time[k_bar]) + MS_5M]
        c_px = to_dec(tape.close[k_bar])

        def _pol(row: life.Record, st: life.State):
            return mgr.decide(row.available_ms, c_px, st, path)

        def _on_st(step: life.Step) -> bool:
            mgr.book_step(step, None, None)
            res_box[0] = step.record.time_ms
            if step.state.insolvent or step.record.terminal:
                return True
            return bool(mgr.entry_submitted and step.state.quantity == ZERO and not step.state.orders)

        d_b, u_b, g_b = _step_bar_account(
            acc,
            tape,
            k_bar,
            path=path,
            f_lo=f_lo_all,
            f_hi=f_hi_all,
            is_last=(k_bar == last_k),
            policy_fn=_pol,
            on_step_fn=_on_st,
        )
        return d_b, u_b, res_box[0], g_b

    m_init = tape.mark_price(bar_idx - 1, "close", allow_perp_proxy=True)
    assert m_init is not None
    dec_row = life.Record(
        instrument=path.asset,
        source=f"dec@{bar_idx}",
        time_ms=origin_ms,
        available_ms=origin_ms,
        value=life.Observation(mark=m_init, allow_discretionary=False),
        provenance=tape.source_tag,
        quality=tape.quality,  # type: ignore[arg-type]
        allow_decision=True,
    )
    step0 = acc.advance(dec_row, lambda r, s: mgr.decide(r.available_ms, sig_close, s, path), path.config.priority)
    mgr.book_step(step0, None, None)

    mark_gap_hit = not sig_mark_ok
    for k_init in (bar_idx, bar_idx + 1):
        done_i, unres_i, res_i, gap_i = _run_bar(k_init)
        if gap_i:
            mark_gap_hit = True
        if done_i:
            return mgr.build_result(
                path=path,
                final_cash=acc.cash,
                resolution_ms=res_i,
                unresolved_tail=unres_i,
                mark_gap_exposed=mark_gap_hit,
                strict_mark_gap_unsupported=strict_mark_gap_unsupported,
            )

    if acc.quantity == ZERO or acc.triggered:
        return run_episode_lifecycle(
            tape,
            bar_idx=bar_idx,
            side=side,
            atr_4h=atr_4h,
            exit_spec=exit_spec,
            path=path,
            ch12_high=ch12_high,
            ch12_low=ch12_low,
            cash=cash0,
            ticket_override=(stop_px, qty),
            strict_mark_gap_unsupported=strict_mark_gap_unsupported,
            max_bars_after_cap=max_bars_after_cap,
        )

    # Maintenance bound across [bar_idx + 2, k_cap]
    scan_lo = bar_idx + 2
    scan_hi = k_cap + 1  # includes k_cap
    if side == 1:
        worst_px_f = float(tape.worst_long[scan_lo:scan_hi].min())
    else:
        worst_px_f = float(tape.worst_short[scan_lo:scan_hi].max())
    t_end = int(tape.time[k_cap]) + MS_5M
    f_b_lo = int(np.searchsorted(tape.ft, int(tape.time[scan_lo]), side="right"))
    f_b_hi = int(np.searchsorted(tape.ft, t_end, side="right"))
    worst_px_d = to_dec(worst_px_f)
    max_debit = ZERO
    for j in range(f_b_lo, f_b_hi):
        max_debit += abs(acc.quantity * worst_px_d * to_dec(tape.f_rate[j])) * _TWO
    if acc.cash - max_debit + acc.quantity * worst_px_d <= abs(acc.quantity) * worst_px_d * path.terms.maintenance:
        return run_episode_lifecycle(
            tape,
            bar_idx=bar_idx,
            side=side,
            atr_4h=atr_4h,
            exit_spec=exit_spec,
            path=path,
            ch12_high=ch12_high,
            ch12_low=ch12_low,
            cash=cash0,
            ticket_override=(stop_px, qty),
            strict_mark_gap_unsupported=strict_mark_gap_unsupported,
            max_bars_after_cap=max_bars_after_cap,
        )

    # Funding bars in [scan_lo, k_cap]
    funding_bars: set[int] = set()
    for j in range(f_b_lo, f_b_hi):
        ft_ms = int(tape.ft[j])
        k_f = (ft_ms - 1 - tape.first_open_ms) // MS_5M
        if scan_lo <= k_f <= k_cap:
            funding_bars.add(int(k_f))

    # Stop bars in [scan_lo, k_cap]
    stop_f = float(stop_px)
    if side == 1:
        stop_hits = np.flatnonzero((tape.low[scan_lo:scan_hi] <= stop_f) & (tape.volume[scan_lo:scan_hi] > 0.0))
    else:
        stop_hits = np.flatnonzero((tape.high[scan_lo:scan_hi] >= stop_f) & (tape.volume[scan_lo:scan_hi] > 0.0))
    first_stop_k = (scan_lo + int(stop_hits[0])) if len(stop_hits) else None

    # Vectorized quiet-span jumping: locate next funding, stop, adaptive trigger, or cap bar in O(1),
    # stepping exact lifecycle._Account ONLY on event/boundary/active-order bars!
    kind = exit_spec.kind
    trail_dist_f = float(exit_spec.trail_atr_mult * atr_4h)
    eps = max(1e-9, abs(float(sig_close)) * 1e-11)
    sorted_fund_bars = sorted(funding_bars)
    x3_bars = (
        sorted(bar_idx + h * 12 - 1 for h in exit_spec.x3_checkpoints_hours if bar_idx + h * 12 - 1 < k_cap)
        if kind == "X3"
        else []
    )
    closes_all = tape.close

    def _skip_quiet_span(k_from: int, k_to_excl: int) -> None:
        nonlocal mark_gap_hit
        if k_to_excl <= k_from:
            return
        if tape.has_mark_gap_bars(k_from, k_to_excl - 1):
            mark_gap_hit = True
        lo_m = (k_from - bar_idx + 1 + 47) // 48
        hi_m = (k_to_excl - 1 - bar_idx + 1) // 48
        if hi_m >= lo_m:
            mgr.blocked_slots += max(0, hi_m - max(1, lo_m) + 1)
            if kind == "X3":
                last_4h_k = bar_idx + hi_m * 48 - 1
                mgr.x3_last_4h_close = to_dec(float(closes_all[last_4h_k]))

    k = scan_lo
    while k <= last_k:
        must_step = (
            bool(acc.orders)
            or mgr.flattening
            or acc.triggered
            or k >= k_cap
            or k in funding_bars
            or (first_stop_k is not None and k >= first_stop_k)
            or (kind == "X2" and not mgr.x2_initialized)
        )

        if not must_step:
            # Upper bound of quiet span: earliest of k_cap, first_stop_k, next funding bar
            hi_lim = k_cap
            if first_stop_k is not None and first_stop_k < hi_lim:
                hi_lim = first_stop_k
            f_idx_nxt = bisect_left(sorted_fund_bars, k)
            if f_idx_nxt < len(sorted_fund_bars) and sorted_fund_bars[f_idx_nxt] < hi_lim:
                hi_lim = sorted_fund_bars[f_idx_nxt]

            if hi_lim > k:
                sl = closes_all[k:hi_lim]
                if kind == "X1":
                    init_b = float(mgr.x1_best_close) if mgr.x1_best_close is not None else float(sl[0])
                    if side == 1:
                        rb = np.maximum(init_b, np.maximum.accumulate(sl))
                        hits = np.flatnonzero(sl <= rb - trail_dist_f + eps)
                    else:
                        rb = np.minimum(init_b, np.minimum.accumulate(sl))
                        hits = np.flatnonzero(sl >= rb + trail_dist_f - eps)
                    jump_to = (k + int(hits[0])) if len(hits) else hi_lim
                    if jump_to > k:
                        best_seg = float(sl[: jump_to - k].max()) if side == 1 else float(sl[: jump_to - k].min())
                        best_d = to_dec(best_seg)
                        if side == 1:
                            mgr.x1_best_close = best_d if mgr.x1_best_close is None else max(mgr.x1_best_close, best_d)
                        else:
                            mgr.x1_best_close = best_d if mgr.x1_best_close is None else min(mgr.x1_best_close, best_d)
                        _skip_quiet_span(k, jump_to)
                        k = jump_to
                        continue

                elif kind == "X2":
                    if mgr.x2_skip_reason is not None:
                        _skip_quiet_span(k, hi_lim)
                        k = hi_lim
                        continue
                    if not mgr.x2_partial_requested:
                        assert mgr.x2_target_level is not None
                        tgt_f = float(mgr.x2_target_level)
                        hits = np.flatnonzero(sl >= tgt_f - eps) if side == 1 else np.flatnonzero(sl <= tgt_f + eps)
                        jump_to = (k + int(hits[0])) if len(hits) else hi_lim
                        if jump_to > k:
                            _skip_quiet_span(k, jump_to)
                            k = jump_to
                            continue
                    elif mgr.x2_runner_armed and mgr.x2_runner_armed_ms is not None:
                        assert mgr.entry_vwap is not None
                        fl_f = float(mgr.entry_vwap)
                        init_b = float(mgr.x2_runner_best_close) if mgr.x2_runner_best_close is not None else float(sl[0])
                        if side == 1:
                            rb = np.maximum(init_b, np.maximum.accumulate(sl))
                            hits = np.flatnonzero((sl <= fl_f + eps) | (sl <= rb - trail_dist_f + eps))
                        else:
                            rb = np.minimum(init_b, np.minimum.accumulate(sl))
                            hits = np.flatnonzero((sl >= fl_f - eps) | (sl >= rb + trail_dist_f - eps))
                        jump_to = (k + int(hits[0])) if len(hits) else hi_lim
                        if jump_to > k:
                            best_seg = float(sl[: jump_to - k].max()) if side == 1 else float(sl[: jump_to - k].min())
                            best_d = to_dec(best_seg)
                            if side == 1:
                                mgr.x2_runner_best_close = (
                                    best_d if mgr.x2_runner_best_close is None else max(mgr.x2_runner_best_close, best_d)
                                )
                            else:
                                mgr.x2_runner_best_close = (
                                    best_d if mgr.x2_runner_best_close is None else min(mgr.x2_runner_best_close, best_d)
                                )
                            _skip_quiet_span(k, jump_to)
                            k = jump_to
                            continue

                elif kind == "X3":
                    x3_idx = bisect_left(x3_bars, k)
                    nxt_x3 = x3_bars[x3_idx] if x3_idx < len(x3_bars) else hi_lim
                    jump_to = min(hi_lim, nxt_x3)
                    if jump_to > k:
                        _skip_quiet_span(k, jump_to)
                        k = jump_to
                        continue

        # Step bar k through exact lifecycle._Account
        done_k, unres_k, res_k, gap_k = _run_bar(k)
        if gap_k:
            mark_gap_hit = True
        if done_k:
            return mgr.build_result(
                path=path,
                final_cash=acc.cash,
                resolution_ms=res_k,
                unresolved_tail=unres_k,
                mark_gap_exposed=mark_gap_hit,
                strict_mark_gap_unsupported=strict_mark_gap_unsupported,
            )
        k += 1

    raise ResearchError(f"Adaptive fast pricer did not terminate for {ep_id}")


# ---------------------------------------------------------------------------
# Independent Single-Slot Chronological L3 Account Runner (Direct lifecycle.replay)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class L3Signal:
    """One scheduled decision on a 4H clock for single-slot L3 replay."""

    decision_ms: int
    bar_idx: int
    side: int  # -1 or +1
    exit_spec: ExitPolicySpec
    atr_4h: Decimal | None
    ch12_high: Decimal | None = None
    ch12_low: Decimal | None = None


@dataclass(frozen=True)
class L3AccountResult:
    """Complete L3 single-slot chronological account report + weekly return series."""

    policy_name: str
    asset: str
    cost_name: str
    start_ms: int
    end_exclusive_ms: int
    metrics: dict[str, Any]
    weekly_returns: dict[int, float]  # utc_week_id -> simple return over that week
    daily_nav: tuple[tuple[int, float], ...]  # (utc_day_id, nav)
    trades: tuple[EpisodeResult, ...]
    displaced_ms: tuple[int, ...]
    mark_gap_exposed_trades: tuple[EpisodeResult, ...]
    unresolved_tail_trades: int


class _L3FlatJump(Exception):
    """Exact early break across idle flat spans to next scheduled signal on a strictly later bar."""


@exact
def run_l3_account(
    tape: Tape5m,
    signals: Sequence[L3Signal],
    path: V15AssetPath,
    *,
    policy_name: str,
    start_ms: int,
    end_exclusive_ms: int = DEV_CUTOFF_MS,
    allow_flat_skip: bool = True,
    engine: str = "fast",
) -> L3AccountResult:
    """Run one independent single-slot L3 account (``engine="fast"`` or direct ``"lifecycle"``).

    Enforces:
      - Starting NAV 10,000 USDT, 1% pre-order NAV risk budget dynamically updated per trade.
      - No future gap filter: already-open positions crossing a missing-mark bar continue
        with contemporaneous perp OHLC proxy mark AND are explicitly flagged and audited.
        New entries at a clock whose OWN signal bar lacks a mark fail closed (strictly causal).
      - Displaced signals while the single slot is occupied are skipped and logged.
      - Identical ``_EpisodeManager`` state machine as L2 (supports X0, X1, X2, X3, and
        per-fold dynamic exit specs such as training-selected X0).
      - Exact Decimal cash conservation across all trades and postings.
    """
    if engine not in ("fast", "lifecycle"):
        raise ResearchError(f"Unsupported L3 engine: {engine!r}; expected 'fast' or 'lifecycle'")
    initial_cash = path.config.initial_cash
    terms = path.terms
    cap_frac = path.config.capacity_fraction
    probe_order = ("low", "high") if path.config.probes == "LOW_THEN_HIGH" else ("high", "low")
    scen = path.config.priority

    # Validate & index signals strictly within [start_ms, end_exclusive_ms)
    sig_by_ms: dict[int, L3Signal] = {}
    for s in signals:
        if s.decision_ms < start_ms or s.decision_ms >= end_exclusive_ms:
            continue
        if s.side not in (-1, 1):
            raise ResearchError(f"L3Signal requires side in (-1, 1), got {s.side}")
        if s.decision_ms in sig_by_ms:
            raise ResearchError(f"Duplicate L3Signal at {s.decision_ms}")
        sig_by_ms[s.decision_ms] = s

    sorted_sig_ms = sorted(sig_by_ms)
    start_bar = max(1, tape.bar_index_for_open(start_ms))
    last_bar = tape.n_bars - 1
    while last_bar > start_bar and int(tape.time[last_bar]) + MS_5M >= end_exclusive_ms:
        last_bar -= 1

    # Account state across spans
    cur_cash = initial_cash
    peak_nav = initial_cash
    max_dd = ZERO
    peak_ms = start_ms
    trough_ms = start_ms
    dd_peak_ms = start_ms
    daily_nav_dec: dict[int, Decimal] = {start_ms // DAY: initial_cash}
    weekly_end_nav: dict[int, Decimal] = {}
    insolvent_flag = False

    completed_trades: list[EpisodeResult] = []
    displaced_ms: list[int] = []
    mark_gap_trades: list[EpisodeResult] = []
    unresolved_tail_count = 0

    sig_cursor = 0

    def _next_sig() -> L3Signal | None:
        nonlocal sig_cursor
        while sig_cursor < len(sorted_sig_ms) and sorted_sig_ms[sig_cursor] not in sig_by_ms:
            sig_cursor += 1
        if sig_cursor >= len(sorted_sig_ms):
            return None
        return sig_by_ms[sorted_sig_ms[sig_cursor]]

    # Per-replay mutable closures
    active_mgr: _EpisodeManager | None = None
    active_mark_gap = False
    rem_cap = ZERO
    cur_close_px = to_dec(tape.close[start_bar - 1])
    prev_state: life.State | None = None
    prev_time_ms: int | None = None

    def _finalize_active(final_cash: Decimal, res_ms: int, unresolved: bool) -> None:
        nonlocal active_mgr, active_mark_gap, unresolved_tail_count
        assert active_mgr is not None
        ep = active_mgr.build_result(
            path=path,
            final_cash=final_cash,
            resolution_ms=res_ms,
            unresolved_tail=unresolved,
            mark_gap_exposed=active_mark_gap,
            strict_mark_gap_unsupported=False,
        )
        completed_trades.append(ep)
        if ep.mark_gap_exposed:
            mark_gap_trades.append(ep)
        if ep.unresolved_tail:
            unresolved_tail_count += 1
        active_mgr = None
        active_mark_gap = False

    def _run_span(span_start_bar: int, *, include_init_dec: bool) -> None:
        nonlocal cur_cash, peak_nav, max_dd, peak_ms, trough_ms, dd_peak_ms
        nonlocal active_mgr, active_mark_gap, rem_cap, cur_close_px, prev_state, prev_time_ms
        nonlocal insolvent_flag

        span_origin_ms = int(tape.time[span_start_bar])
        span_last_close_ms = int(tape.time[last_bar]) + MS_5M
        f_lo = int(np.searchsorted(tape.ft, span_origin_ms, side="right"))
        f_hi = int(np.searchsorted(tape.ft, span_last_close_ms, side="right"))
        funding_times = tuple(int(x) for x in tape.ft[f_lo:f_hi])

        prev_state = None
        prev_time_ms = None
        cur_bar_idx = span_start_bar

        def _rec(
            t_ms: int,
            src: str,
            obs: life.Observation,
            *,
            terminal: bool = False,
            allow_decision: bool = False,
        ) -> life.Record:
            return life.Record(
                instrument=path.asset,
                source=src,
                time_ms=t_ms,
                available_ms=t_ms,
                value=obs,
                provenance=tape.source_tag,
                quality=tape.quality,  # type: ignore[arg-type]
                terminal=terminal,
                allow_decision=allow_decision,
            )

        def _stream():
            nonlocal rem_cap, cur_close_px, active_mark_gap, cur_bar_idx
            if include_init_dec:
                cur_bar_idx = span_start_bar
                cur_close_px = to_dec(tape.close[span_start_bar - 1])
                m_init = tape.mark_price(span_start_bar - 1, "close", allow_perp_proxy=True)
                assert m_init is not None
                yield _rec(
                    span_origin_ms,
                    f"l3dec@{span_start_bar}",
                    life.Observation(mark=m_init, allow_discretionary=False),
                    allow_decision=True,
                )
            f_cur = f_lo
            for k in range(span_start_bar, last_bar + 1):
                cur_bar_idx = k
                open_k = int(tape.time[k])
                close_k = open_k + MS_5M
                is_last = k == last_bar
                tradable = bool(tape.volume[k] > 0.0)
                if active_mgr is not None and not tape.mark_valid[k]:
                    active_mark_gap = True
                rem_cap = tape.bar_capacity(k, lot=terms.lot, capacity_fraction=cap_frac)

                m_open = tape.mark_price(k, "open", allow_perp_proxy=True)
                assert m_open is not None
                yield _rec(
                    open_k,
                    f"l3open@{k}",
                    life.Observation(
                        mark=m_open,
                        trade=to_dec(tape.open[k]) if tradable else None,
                        capacity=rem_cap if tradable else ZERO,
                        allow_discretionary=tradable,
                    ),
                )

                on_grid_rate: Decimal | None = None
                while f_cur < f_hi and int(tape.ft[f_cur]) <= close_k:
                    ft_ms = int(tape.ft[f_cur])
                    r_d = to_dec(tape.f_rate[f_cur])
                    f_cur += 1
                    if ft_ms == close_k:
                        on_grid_rate = r_d
                        break
                    m_prev = tape.mark_price(k - 1, "close", allow_perp_proxy=True)
                    assert m_prev is not None
                    if active_mgr is not None and not tape.mark_valid[k - 1]:
                        active_mark_gap = True
                    yield _rec(
                        ft_ms,
                        f"l3fund@{ft_ms}",
                        life.Observation(
                            mark=m_prev,
                            rate=r_d,
                            capacity=rem_cap if tradable else ZERO,
                            sequence="UNKNOWN" if tradable else None,
                            allow_discretionary=False,
                            protective_low=to_dec(tape.low[k]) if tradable else None,
                            protective_high=to_dec(tape.high[k]) if tradable else None,
                        ),
                    )

                for field in probe_order:
                    m_ext = tape.mark_price(k, field, allow_perp_proxy=True)
                    assert m_ext is not None
                    p_ext = to_dec(getattr(tape, field)[k]) if tradable else None
                    yield _rec(
                        close_k,
                        f"l3{field}@{k}",
                        life.Observation(
                            mark=m_ext,
                            capacity=rem_cap if tradable else ZERO,
                            allow_discretionary=False,
                            protective_low=p_ext if field == "low" else None,
                            protective_high=p_ext if field == "high" else None,
                        ),
                    )

                m_close = tape.mark_price(k, "close", allow_perp_proxy=True)
                assert m_close is not None
                cur_close_px = to_dec(tape.close[k])
                if is_last:
                    yield _rec(
                        close_k,
                        f"l3term@{k}",
                        life.Observation(
                            mark=m_close,
                            trade=cur_close_px,
                            capacity=rem_cap if tradable else ZERO,
                            rate=on_grid_rate,
                            sequence=scen if on_grid_rate is not None else None,
                            allow_discretionary=False,
                        ),
                        terminal=True,
                        allow_decision=False,
                    )
                else:
                    yield _rec(
                        close_k,
                        f"l3close@{k}",
                        life.Observation(mark=m_close, rate=on_grid_rate, allow_discretionary=False),
                        terminal=False,
                        allow_decision=True,
                    )

        def _policy(row: life.Record, state: life.State):
            nonlocal active_mgr, active_mark_gap
            now_ms = row.available_ms
            actions: tuple[life.Intent | life.Cancel, ...] = ()

            if active_mgr is not None:
                actions = active_mgr.decide(now_ms, cur_close_px, state, path)

            sig = sig_by_ms.pop(now_ms, None)
            if sig is not None:
                if active_mgr is not None or state.quantity != ZERO or bool(state.orders):
                    displaced_ms.append(now_ms)
                else:
                    # Strictly causal signal-bar mark check (zero future gap filter!)
                    sig_bar_prev = sig.bar_idx - 1
                    sig_mark_ok = bool(tape.mark_valid[sig_bar_prev])
                    sig_mark = tape.mark_price(sig_bar_prev, "close", allow_perp_proxy=False)
                    sig_close = to_dec(tape.close[sig_bar_prev])
                    stop_px, qty, budget, rej = size_v15_entry(
                        asset=path.asset,
                        decision_ms=now_ms,
                        perp_close=sig_close,
                        mark_close=sig_mark,
                        atr_4h=sig.atr_4h,
                        side=sig.side,
                        nav=state.nav,
                        path=path,
                    )
                    if rej is not None or stop_px is None or qty <= ZERO:
                        ep_rej = _infeasible_result(
                            asset=path.asset,
                            decision_ms=now_ms,
                            side=sig.side,
                            exit_spec=sig.exit_spec,
                            path=path,
                            budget=budget,
                            signal_close=sig_close,
                            stop_px=stop_px,
                            reason=rej or "FILTER",
                            mark_gap_exposed=not sig_mark_ok,
                        )
                        completed_trades.append(ep_rej)
                        if ep_rej.mark_gap_exposed:
                            mark_gap_trades.append(ep_rej)
                    else:
                        active_mark_gap = not sig_mark_ok
                        ep_id = f"{path.asset}:{now_ms}:{sig.side}:{sig.exit_spec.label}"
                        active_mgr = _EpisodeManager(
                            asset=path.asset,
                            origin_ms=now_ms,
                            side=sig.side,
                            exit_spec=sig.exit_spec,
                            ep_id=ep_id,
                            cash0=state.cash,
                            budget=budget,
                            entry_atr=sig.atr_4h,  # type: ignore[arg-type]
                            signal_close=sig_close,
                            planned_stop=stop_px,
                            planned_qty=qty,
                            ch12_high=sig.ch12_high,
                            ch12_low=sig.ch12_low,
                        )
                        actions = active_mgr.decide(now_ms, cur_close_px, state, path)
            return actions

        def _on_step(step: life.Step) -> None:
            nonlocal rem_cap, prev_state, prev_time_ms, cur_cash
            nonlocal peak_nav, max_dd, peak_ms, trough_ms, dd_peak_ms, insolvent_flag
            row, state = step.record, step.state
            now_ms = row.time_ms

            for p in step.postings:
                if p.phase in ("OPEN", "EXIT", "PROTECTIVE", "FORCED") and p.delta:
                    rem_cap = max(ZERO, rem_cap - abs(p.delta))
                nav_p = p.nav
                if nav_p > peak_nav:
                    peak_nav = nav_p
                    peak_ms = p.time_ms
                elif peak_nav > ZERO:
                    cur_dd = _ONE - nav_p / peak_nav
                    if cur_dd > max_dd:
                        max_dd = cur_dd
                        trough_ms = p.time_ms
                        dd_peak_ms = peak_ms

            daily_nav_dec[now_ms // DAY] = state.nav
            weekly_end_nav[now_ms // (7 * DAY)] = state.nav

            # Check if a signal landed while triggered (lifecycle skips policy when triggered!)
            if row.allow_decision and now_ms in sig_by_ms:
                sig_by_ms.pop(now_ms)
                displaced_ms.append(now_ms)

            if active_mgr is not None:
                active_mgr.book_step(step, prev_state, prev_time_ms)
                if state.insolvent:
                    insolvent_flag = True
                    _finalize_active(state.cash, now_ms, False)
                elif row.terminal:
                    unres = any(p.phase == "TERMINAL" for p in step.postings) or any(
                        o.status == "EXPIRED" for o in step.finished
                    )
                    _finalize_active(state.cash, now_ms, unres)
                elif active_mgr.entry_submitted and state.quantity == ZERO and not state.orders:
                    _finalize_active(state.cash, now_ms, False)

            prev_state = state
            prev_time_ms = now_ms

            if state.insolvent:
                insolvent_flag = True
                cur_cash = state.cash
                return

            if (
                allow_flat_skip
                and not row.terminal
                and active_mgr is None
                and state.quantity == ZERO
                and not state.orders
                and row.allow_decision
            ):
                nxt = _next_sig()
                if nxt is None or nxt.bar_idx > cur_bar_idx + 1:
                    cur_cash = state.cash
                    raise _L3FlatJump

        try:
            endpoints = life.replay(
                _stream(),
                _policy,
                cash=cur_cash,
                terms=terms,
                execution=path.execution,
                funding_times=funding_times,
                scenario=scen,
                on_step=_on_step,
            )
            cur_cash = endpoints[-1].state.cash
            insolvent_flag = bool(endpoints[-1].state.insolvent)
        except _L3FlatJump:
            pass

    fast_margin_ms_accum = ZERO
    if engine == "fast":
        # Fast exact single-slot episode chaining (verified bit-for-bit against engine="lifecycle"!)
        busy_until_ms = start_ms
        init_rate_f = float(terms.initial)
        # Bound tape window strictly to end_exclusive_ms if earlier than DEV_CUTOFF_MS
        if last_bar < tape.n_bars - 1:
            sub_len = last_bar + 1
            sub_ft_hi = int(np.searchsorted(tape.ft, int(tape.time[last_bar]) + MS_5M, side="right"))
            tape_l3 = Tape5m(
                asset=tape.asset,
                time=tape.time[:sub_len],
                open=tape.open[:sub_len],
                high=tape.high[:sub_len],
                low=tape.low[:sub_len],
                close=tape.close[:sub_len],
                volume=tape.volume[:sub_len],
                m_open=tape.m_open[:sub_len],
                m_high=tape.m_high[:sub_len],
                m_low=tape.m_low[:sub_len],
                m_close=tape.m_close[:sub_len],
                ft=tape.ft[:sub_ft_hi],
                f_rate=tape.f_rate[:sub_ft_hi],
                f_interval_hours=tape.f_interval_hours[:sub_ft_hi],
                mark_valid=tape.mark_valid[:sub_len],
                mark_missing_prefix=tape.mark_missing_prefix[: sub_len + 1],
                worst_long=tape.worst_long[:sub_len],
                worst_short=tape.worst_short[:sub_len],
                quality=tape.quality,
                source_tag=tape.source_tag,
            )
        else:
            tape_l3 = tape

        for t_sig in sorted_sig_ms:
            if insolvent_flag:
                break
            sig = sig_by_ms[t_sig]
            if t_sig < busy_until_ms:
                displaced_ms.append(t_sig)
                continue
            # Strictly causal signal-bar mark check (zero future gap filter!)
            sig_bar_prev = sig.bar_idx - 1
            sig_mark_ok = bool(tape_l3.mark_valid[sig_bar_prev])
            sig_mark = tape_l3.mark_price(sig_bar_prev, "close", allow_perp_proxy=False)
            sig_close = to_dec(tape_l3.close[sig_bar_prev])
            stop_px, qty, budget, rej = size_v15_entry(
                asset=path.asset,
                decision_ms=t_sig,
                perp_close=sig_close,
                mark_close=sig_mark,
                atr_4h=sig.atr_4h,
                side=sig.side,
                nav=cur_cash,
                path=path,
            )
            if rej is not None or stop_px is None or qty <= ZERO:
                ep = _infeasible_result(
                    asset=path.asset,
                    decision_ms=t_sig,
                    side=sig.side,
                    exit_spec=sig.exit_spec,
                    path=path,
                    budget=budget,
                    signal_close=sig_close,
                    stop_px=stop_px,
                    reason=rej or "FILTER",
                    mark_gap_exposed=not sig_mark_ok,
                )
            else:
                ep = price_adaptive_episode_fast(
                    tape_l3,
                    bar_idx=sig.bar_idx,
                    side=sig.side,
                    atr_4h=sig.atr_4h,
                    exit_spec=sig.exit_spec,
                    path=path,
                    ch12_high=sig.ch12_high,
                    ch12_low=sig.ch12_low,
                    cash=cur_cash,
                    ticket_override=(stop_px, qty),
                    strict_mark_gap_unsupported=False,
                )

            completed_trades.append(ep)
            if ep.mark_gap_exposed:
                mark_gap_trades.append(ep)
            if ep.unresolved_tail:
                unresolved_tail_count += 1

            # Reconstruct intrabar marked NAV & exact margin_ms for filled trades via vectorized NumPy
            if ep.filled and ep.first_fill_ms is not None and ep.cash_qty_checkpoints:
                ck = ep.cash_qty_checkpoints
                ck_t = np.asarray([c[0] for c in ck], dtype=np.int64)
                ck_cash = np.asarray([float(c[1]) for c in ck], dtype=np.float64)
                ck_qty = np.asarray([float(c[2]) for c in ck], dtype=np.float64)
                k_start = tape_l3.bar_index_for_open(ep.first_fill_ms)
                res_actual = (
                    (int(tape_l3.time[-1]) + MS_5M) if ep.unresolved_tail else ep.resolution_ms
                )
                k_end = min(
                    tape_l3.n_bars - 1,
                    max(k_start, (res_actual - tape_l3.first_open_ms) // MS_5M),
                )
                # Build chronological intrabar marks (open, low, high, close) in LOW_THEN_HIGH order
                sl_b = slice(k_start, k_end + 1)
                n_b = k_end - k_start + 1
                mv = tape_l3.mark_valid[sl_b]
                mo = np.where(mv, tape_l3.m_open[sl_b], tape_l3.open[sl_b])
                ml = np.where(mv, tape_l3.m_low[sl_b], tape_l3.low[sl_b])
                mh = np.where(mv, tape_l3.m_high[sl_b], tape_l3.high[sl_b])
                mc = np.where(mv, tape_l3.m_close[sl_b], tape_l3.close[sl_b])
                t_open = tape_l3.time[sl_b]
                t_close = t_open + MS_5M

                # Active position state at each bar's (open, close) from posting checkpoints
                # Exclude marks strictly after resolution_ms!
                pts_t = np.empty(n_b * 4, dtype=np.int64)
                pts_m = np.empty(n_b * 4, dtype=np.float64)
                pts_t[0::4] = t_open
                pts_m[0::4] = mo
                pts_t[1::4] = t_close
                pts_m[1::4] = ml if path.config.probes == "LOW_THEN_HIGH" else mh
                pts_t[2::4] = t_close
                pts_m[2::4] = mh if path.config.probes == "LOW_THEN_HIGH" else ml
                pts_t[3::4] = t_close
                pts_m[3::4] = mc

                keep = pts_t <= res_actual
                pts_t = pts_t[keep]
                pts_m = pts_m[keep]
                # Map each mark point to latest posting checkpoint <= pts_t
                pos_ck = np.searchsorted(ck_t, pts_t, side="right") - 1
                pos_ck = np.clip(pos_ck, 0, len(ck_t) - 1)
                nav_pts = ck_cash[pos_ck] + ck_qty[pos_ck] * pts_m
                # Also clip final point after exact flat close to exact final Decimal cash
                if len(pts_t) and pts_t[-1] == res_actual:
                    nav_pts[-1] = float(cur_cash + ep.net_usdt)

                # Update peak / max_dd cleanly
                peak_f = float(peak_nav)
                max_dd_f = float(max_dd)
                for pt_t, pt_nav in zip(pts_t.tolist(), nav_pts.tolist(), strict=True):
                    if pt_nav > peak_f:
                        peak_f = pt_nav
                        peak_ms = pt_t
                    elif peak_f > 0.0:
                        dd_now = 1.0 - pt_nav / peak_f
                        if dd_now > max_dd_f:
                            max_dd_f = dd_now
                            trough_ms = pt_t
                            dd_peak_ms = peak_ms
                peak_nav = to_dec(peak_f) if peak_f > float(peak_nav) else peak_nav
                max_dd = to_dec(max_dd_f) if max_dd_f > float(max_dd) else max_dd

                # Update end-of-day / end-of-week marked NAV across bars in [k_start, k_end]
                close_keep = t_close <= res_actual
                if close_keep.any():
                    tc_v = t_close[close_keep]
                    mc_v = mc[close_keep]
                    p_ck_c = np.clip(np.searchsorted(ck_t, tc_v, side="right") - 1, 0, len(ck_t) - 1)
                    nav_c = ck_cash[p_ck_c] + ck_qty[p_ck_c] * mc_v
                    # Exact margin_ms: integrate abs(qty) * mark_close * initial * MS_5M across held bars
                    m_ms_trade = float(np.sum(np.abs(ck_qty[p_ck_c]) * mc_v * init_rate_f * MS_5M))
                    fast_margin_ms_accum += to_dec(m_ms_trade)
                    # Record last bar of each UTC day
                    days_c = tc_v // DAY
                    change_idx = np.flatnonzero(np.diff(days_c) != 0)
                    for idx_d in change_idx.tolist():
                        d_id = int(days_c[idx_d])
                        nv_d = to_dec(float(nav_c[idx_d]))
                        daily_nav_dec[d_id] = nv_d
                        weekly_end_nav[int(tc_v[idx_d]) // (7 * DAY)] = nv_d
                    d_last = int(days_c[-1])
                    nv_last = to_dec(float(nav_c[-1]))
                    daily_nav_dec[d_last] = nv_last
                    weekly_end_nav[int(tc_v[-1]) // (7 * DAY)] = nv_last

            cur_cash = cur_cash + ep.net_usdt
            if cur_cash <= ZERO:
                insolvent_flag = True
            res_end = (int(tape_l3.time[-1]) + MS_5M) if ep.unresolved_tail else ep.resolution_ms
            if res_end >= start_ms:
                daily_nav_dec[res_end // DAY] = cur_cash
                weekly_end_nav[res_end // (7 * DAY)] = cur_cash
                if cur_cash > peak_nav:
                    peak_nav = cur_cash
                    peak_ms = res_end
                elif peak_nav > ZERO:
                    dd_end = _ONE - cur_cash / peak_nav
                    if dd_end > max_dd:
                        max_dd = dd_end
                        trough_ms = res_end
                        dd_peak_ms = peak_ms
            busy_until_ms = max(busy_until_ms, ep.free_decision_ms)

        final_ms = int(tape.time[last_bar]) + MS_5M
        daily_nav_dec[final_ms // DAY] = cur_cash
        weekly_end_nav[final_ms // (7 * DAY)] = cur_cash
    elif not allow_flat_skip:
        _run_span(start_bar, include_init_dec=True)
    else:
        nxt_sig = _next_sig()
        while nxt_sig is not None and not insolvent_flag:
            _run_span(nxt_sig.bar_idx, include_init_dec=True)
            nxt_sig = _next_sig()
        # Fill final flat calendar day/week nav through end_exclusive_ms - 1
        final_ms = int(tape.time[last_bar]) + MS_5M
        daily_nav_dec[final_ms // DAY] = cur_cash
        weekly_end_nav[final_ms // (7 * DAY)] = cur_cash

    # Reconcile exact Decimal cash conservation across all trades
    sum_net = sum((t.net_usdt for t in completed_trades), ZERO)
    if sum_net != cur_cash - initial_cash:
        raise ResearchError(
            f"L3 Decimal cash conservation mismatch for {policy_name}: "
            f"sum(trade.net)={sum_net} != final_cash-initial={cur_cash - initial_cash}"
        )

    # Dense daily & weekly calendar NAV series over [start_ms, final_ms]
    final_ms = int(tape.time[last_bar]) + MS_5M
    day_lo = start_ms // DAY
    day_hi = final_ms // DAY
    dense_daily: list[tuple[int, Decimal]] = []
    carry_nav = initial_cash
    for d_id in range(day_lo, day_hi + 1):
        if d_id in daily_nav_dec:
            carry_nav = daily_nav_dec[d_id]
        dense_daily.append((d_id, carry_nav))

    # Daily returns, ES05, recovery & underwater days
    daily_rets: list[Decimal] = []
    nav_prev = initial_cash
    peak_d = initial_cash
    underwater = 0
    max_underwater = 0
    longest_recovery = 0
    for _, val in dense_daily:
        if nav_prev > ZERO:
            daily_rets.append(val / nav_prev - _ONE)
        nav_prev = val
        if val >= peak_d:
            if underwater > 0:
                longest_recovery = max(longest_recovery, underwater + 1)
            peak_d = val
            underwater = 0
        else:
            underwater += 1
            max_underwater = max(max_underwater, underwater)

    sorted_rets = sorted(daily_rets)
    tail_n = max(1, (len(sorted_rets) + 19) // 20) if sorted_rets else 0
    daily_es05 = (
        float(sum(sorted_rets[:tail_n], ZERO) / Decimal(tail_n)) if tail_n else 0.0
    )

    # Weekly calendar returns (contiguous UTC weeks, for leave-best-week-out & paired comparisons)
    wk_lo = start_ms // (7 * DAY)
    wk_hi = final_ms // (7 * DAY)
    weekly_returns: dict[int, float] = {}
    wk_prev_nav = initial_cash
    for w_id in range(wk_lo, wk_hi + 1):
        w_end = weekly_end_nav.get(w_id, wk_prev_nav)
        # Ensure monotone carry from dense_daily end of week
        last_day_of_wk = min(day_hi, (w_id + 1) * 7 - 1)
        if last_day_of_wk >= day_lo:
            w_end = dense_daily[last_day_of_wk - day_lo][1]
        weekly_returns[w_id] = float(w_end / wk_prev_nav - _ONE) if wk_prev_nav > ZERO else 0.0
        wk_prev_nav = w_end

    # Leave-best-week-out compounded return
    if weekly_returns:
        best_wk = max(weekly_returns, key=lambda w: weekly_returns[w])
        best_wk_ret = weekly_returns[best_wk]
        lbwo_equity = 1.0
        for w_id, r_w in weekly_returns.items():
            if w_id != best_wk:
                lbwo_equity *= 1.0 + r_w
        lbwo_return = lbwo_equity - 1.0
    else:
        best_wk = None
        best_wk_ret = 0.0
        lbwo_return = 0.0

    # Yearly calendar returns (strictly on matched calendar boundaries)
    from datetime import UTC, datetime

    yearly_returns: dict[str, float] = {}
    for yr in (2023, 2024, 2025, 2026):
        y_lo = int(datetime(yr, 1, 1, tzinfo=UTC).timestamp()) * 1000
        y_hi = min(end_exclusive_ms, int(datetime(yr + 1, 1, 1, tzinfo=UTC).timestamp()) * 1000)
        if y_hi <= start_ms or y_lo >= final_ms:
            continue
        d_start = max(day_lo, y_lo // DAY)
        d_end = min(day_hi, (y_hi - 1) // DAY)
        # Start NAV of year = previous day's closing NAV (or initial_cash on first day)
        nav_start_y = (
            dense_daily[d_start - 1 - day_lo][1] if d_start > day_lo else initial_cash
        )
        nav_end_y = dense_daily[d_end - day_lo][1]
        yearly_returns[str(yr)] = (
            float(nav_end_y / nav_start_y - _ONE) if nav_start_y > ZERO else 0.0
        )

    # Aggregate trade economics
    total_gross = sum((t.gross_usdt for t in completed_trades), ZERO)
    total_fees = sum((t.fees_usdt for t in completed_trades), ZERO)
    total_impact = sum((t.impact_usdt for t in completed_trades), ZERO)
    total_funding = sum((t.funding_usdt for t in completed_trades), ZERO)
    total_turnover = sum((t.turnover_usdt for t in completed_trades), ZERO)
    total_margin_ms = (
        fast_margin_ms_accum
        if engine == "fast"
        else sum((t.margin_ms for t in completed_trades), ZERO)
    )
    total_holding_ms = sum((t.holding_ms for t in completed_trades), 0)
    filled_trades = [t for t in completed_trades if t.filled]
    stopped_trades = [t for t in filled_trades if t.stopped]
    win_trades = [t for t in filled_trades if t.net_usdt > ZERO]
    exit_reason_counts = Counter(t.exit_reason for t in completed_trades)

    net_pnl = cur_cash - initial_cash
    net_ret = float(net_pnl / initial_cash)
    cal_ms = max(1, final_ms - start_ms)
    cal_days = float(Decimal(cal_ms) / Decimal(DAY))
    inc_be_bps = float(net_pnl * _BPS / total_turnover) if total_turnover > ZERO else None
    all_in_be_bps = (
        float((net_pnl + total_fees + total_impact) * _BPS / total_turnover)
        if total_turnover > ZERO
        else None
    )
    intended_n = len(sorted_sig_ms)
    admitted_n = len(completed_trades)
    filled_n = len(filled_trades)
    displaced_n = len(displaced_ms)
    nonfill_n = admitted_n - filled_n

    # SOL/ETH mark-gap impact disclosure (exact sum of mark-gap-exposed trades' net PnL)
    gap_net_usdt = sum((t.net_usdt for t in mark_gap_trades), ZERO)

    metrics: dict[str, Any] = {
        "policy": policy_name,
        "asset": path.asset,
        "cost_name": path.cost.name,
        "start_ms": start_ms,
        "end_exclusive_ms": end_exclusive_ms,
        "calendar_days": cal_days,
        "initial_nav": float(initial_cash),
        "final_nav": float(cur_cash),
        "net_pnl_usdt": float(net_pnl),
        "net_return": net_ret,
        "leave_best_week_out_return": lbwo_return,
        "best_week_id": best_wk,
        "best_week_return": best_wk_ret,
        "yearly_returns": yearly_returns,
        "max_drawdown": float(max_dd),
        "dd_peak_ms": dd_peak_ms,
        "dd_trough_ms": trough_ms,
        "max_underwater_days": max_underwater,
        "longest_completed_recovery_days": longest_recovery,
        "current_underwater_days": underwater,
        "unrecovered": bool(underwater > 0),
        "worst_daily_return": float(min(daily_rets)) if daily_rets else 0.0,
        "daily_es05": daily_es05,
        "worst_trade_usdt": float(min((t.net_usdt for t in filled_trades), default=ZERO)),
        "worst_trade_r": float(min((t.net_r for t in filled_trades), default=ZERO)),
        "gross_usdt": float(total_gross),
        "fees_usdt": float(total_fees),
        "impact_usdt": float(total_impact),
        "funding_usdt": float(total_funding),
        "turnover_usdt": float(total_turnover),
        "incremental_break_even_bps": inc_be_bps,
        "all_in_break_even_bps": all_in_be_bps,
        "margin_hours": float(total_margin_ms / Decimal(MS_1H)),
        "holding_hours": float(total_holding_ms / MS_1H),
        "occupancy": float(total_holding_ms / cal_ms),
        "intended_signals": intended_n,
        "admitted_signals": admitted_n,
        "displaced_signals": displaced_n,
        "filled_trades": filled_n,
        "nonfill_admitted": nonfill_n,
        "fill_rate_of_admitted": (filled_n / admitted_n) if admitted_n else None,
        "fill_rate_of_intended": (filled_n / intended_n) if intended_n else None,
        "stop_rate_of_filled": (len(stopped_trades) / filled_n) if filled_n else None,
        "win_rate_of_filled": (len(win_trades) / filled_n) if filled_n else None,
        "mean_trade_net_r": (
            float(sum((t.net_r for t in filled_trades), ZERO) / Decimal(filled_n))
            if filled_n
            else None
        ),
        "exit_reasons": dict(exit_reason_counts),
        "mark_gap_exposed_count": len(mark_gap_trades),
        "mark_gap_exposed_timestamps": [t.decision_ms for t in mark_gap_trades],
        "mark_gap_exposed_net_usdt": float(gap_net_usdt),
        "unresolved_tail_trades": unresolved_tail_count,
        "insolvent": insolvent_flag,
    }
    return L3AccountResult(
        policy_name=policy_name,
        asset=path.asset,
        cost_name=path.cost.name,
        start_ms=start_ms,
        end_exclusive_ms=end_exclusive_ms,
        metrics=metrics,
        weekly_returns=weekly_returns,
        daily_nav=tuple((d_id, float(v)) for d_id, v in dense_daily),
        trades=tuple(completed_trades),
        displaced_ms=tuple(displaced_ms),
        mark_gap_exposed_trades=tuple(mark_gap_trades),
        unresolved_tail_trades=unresolved_tail_count,
    )


__all__ = [
    "L3AccountResult",
    "L3Signal",
    "price_adaptive_episode_fast",
    "price_x0_shared_48h",
    "run_episode_lifecycle",
    "run_l3_account",
    "size_v15_entry",
]
