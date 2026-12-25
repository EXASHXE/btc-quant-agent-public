"""Execution kernel for PKG-R22-V15-SHORT-EXT-72H.

Reuses unmodified ``s2_v15_exec_kernel.py`` directly via duck-typed ``ExtendedExitPolicySpec``
for all ``X0/X1/X2/X3`` rules at both 24H and 72H caps, and provides an additive native
``lifecycle.replay`` + fast exact Decimal pricer and single-slot L3 runner for ``X3_PROT@72H``
(asymmetric post-24H winner protection: X3 4H checkpoints over 0-24H, then entry-VWAP soft
breakeven floor + 1.5x frozen-entry-ATR trailing stop on completed 5m closes + continuing X3
4H checkpoints up to the 72H cap, preserving the immutable hard stop on ``lifecycle.py``).
"""

from __future__ import annotations

from bisect import bisect_left
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import numpy as np

from .._common import DAY, ZERO, D, ResearchError, exact
from . import lifecycle as life
from .s2_v15_exec_contracts import (
    DEV_CUTOFF_MS,
    MS_1H,
    MS_4H,
    MS_5M,
    EpisodeResult,
    V15AssetPath,
)
from .s2_v15_exec_kernel import (
    L3AccountResult,
    L3Signal,
    _EpisodeManager,
    _EpisodeSettled,
    _infeasible_result,
    _L3FlatJump,
    _step_bar_account,
    price_adaptive_episode_fast,
    run_episode_lifecycle,
    run_l3_account,
    size_v15_entry,
)
from .s2_v15_exec_tape import Tape5m, to_dec
from .s2_v15_short72_contracts import ExtendedExitPolicySpec

_ONE = D("1")
_TWO = D("2")
_BPS = D("10000")


@dataclass
class _X3ProtEpisodeManager(_EpisodeManager):
    """Causal episode manager extending ``_EpisodeManager`` with ``X3_PROT``."""

    protect_after_ms: int = 0
    prot_best_close: Decimal | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.exit_spec.kind == "X3_PROT":
            self.x3_checkpoint_set = frozenset(
                self.origin_ms + h * MS_1H for h in self.exit_spec.x3_checkpoints_hours
            )
            self.protect_after_ms = self.origin_ms + self.exit_spec.protect_after_hours * MS_1H
            self.prot_best_close = None

    @exact
    def decide(
        self,
        now_ms: int,
        bar_close_price: Decimal,
        state: life.State,
        path: V15AssetPath,
    ) -> tuple[life.Intent | life.Cancel, ...]:
        if self.exit_spec.kind != "X3_PROT":
            return super().decide(now_ms, bar_close_price, state, path)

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
        if (
            now_ms > self.origin_ms
            and (now_ms - self.origin_ms) % MS_4H == 0
            and (state.quantity != ZERO or bool(state.orders))
        ):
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

        # Hard time cap takes priority over all soft triggers
        if now_ms >= self.cap_ms:
            if state.quantity != ZERO:
                _flatten("TIME")
            return tuple(actions)

        # Keep prior 4H close strictly synchronized even if waiting on entry
        prev_4h_close = self.x3_last_4h_close
        if now_ms > self.origin_ms and (now_ms - self.origin_ms) % MS_4H == 0:
            self.x3_last_4h_close = bar_close_price

        if state.quantity == ZERO:
            return tuple(actions)

        s = Decimal(self.side)
        hit_x3 = False
        if now_ms in self.x3_checkpoint_set:
            hit_x3 = (
                s * (bar_close_price - self.signal_close) <= ZERO
                and s * (bar_close_price - prev_4h_close) <= ZERO
            )

        # Phase 1: 0..24H — standard X3 checkpoints only (cut weak trades early)
        if now_ms <= self.protect_after_ms:
            if hit_x3:
                age_h = (now_ms - self.origin_ms) // MS_1H
                _flatten(f"X3_INVAL_{age_h}H")
            elif now_ms == self.protect_after_ms:
                # Trade survived 24H invalidation: seed post-24H trailing peak at 24H close
                self.prot_best_close = bar_close_price
            return tuple(actions)

        # Phase 2: t > 24H — arm soft entry-VWAP breakeven floor + 1.5x ATR trail + X3 checkpoints
        if self.side == 1:
            self.prot_best_close = (
                bar_close_price
                if self.prot_best_close is None
                else max(self.prot_best_close, bar_close_price)
            )
        else:
            self.prot_best_close = (
                bar_close_price
                if self.prot_best_close is None
                else min(self.prot_best_close, bar_close_price)
            )

        trail_dist = self.exit_spec.trail_atr_mult * self.entry_atr
        floor_thresh = self.entry_vwap
        assert floor_thresh is not None

        if self.side == 1:
            hit_floor = bar_close_price <= floor_thresh
            hit_trail = bar_close_price <= self.prot_best_close - trail_dist
        else:
            hit_floor = bar_close_price >= floor_thresh
            hit_trail = bar_close_price >= self.prot_best_close + trail_dist

        if hit_floor or hit_trail or hit_x3:
            if hit_floor and hit_trail:
                reason = "X3P_FLOOR_TRAIL"
            elif hit_floor:
                reason = "X3P_FLOOR"
            elif hit_trail:
                reason = "X3P_TRAIL"
            else:
                age_h = (now_ms - self.origin_ms) // MS_1H
                reason = f"X3_INVAL_{age_h}H"
            _flatten(reason)

        return tuple(actions)


def assert_short72_episode_parity(fast: EpisodeResult, direct: EpisodeResult, *, ctx: str) -> None:
    """Assert exact bit-for-bit Decimal and timing parity between fast and native lifecycle.replay."""
    fields = (
        "feasible",
        "filled",
        "stopped",
        "unresolved_tail",
        "mark_gap_exposed",
        "unsupported_reason",
        "exit_reason",
        "budget",
        "planned_qty",
        "filled_qty",
        "entry_ref",
        "entry_vwap",
        "stop",
        "first_fill_ms",
        "resolution_ms",
        "holding_ms",
        "blocked_slots",
        "gross_usdt",
        "fees_usdt",
        "impact_usdt",
        "funding_usdt",
        "net_usdt",
        "gross_r",
        "net_r",
        "turnover_usdt",
        "late_fill_qty",
        "x2_diag",
    )
    for field in fields:
        vf, vd = getattr(fast, field), getattr(direct, field)
        if vf != vd:
            raise ResearchError(
                f"Short72 native lifecycle parity mismatch ({ctx}) on {field}: "
                f"fast={vf!r} != direct={vd!r}"
            )


@exact
def run_episode_short72_lifecycle(
    tape: Tape5m,
    *,
    bar_idx: int,
    side: int,
    atr_4h: Decimal | None,
    exit_spec: ExtendedExitPolicySpec,
    path: V15AssetPath,
    ch12_high: Decimal | None = None,
    ch12_low: Decimal | None = None,
    cash: Decimal | None = None,
    ticket_override: tuple[Decimal, Decimal] | None = None,
    strict_mark_gap_unsupported: bool = True,
    max_bars_after_cap: int = 48,
) -> EpisodeResult:
    """Ground-truth native ``lifecycle.replay`` episode runner for all 24H & 72H exits.

    Delegates ``X0/X1/X2/X3`` directly to unmodified ``s2_v15_exec_kernel.run_episode_lifecycle``
    via duck-typed ``ExtendedExitPolicySpec``; executes ``X3_PROT`` on the identical ``lifecycle.replay``
    stream with ``_X3ProtEpisodeManager``.
    """
    if exit_spec.kind != "X3_PROT":
        return run_episode_lifecycle(
            tape,
            bar_idx=bar_idx,
            side=side,
            atr_4h=atr_4h,
            exit_spec=exit_spec,  # type: ignore[arg-type]
            path=path,
            ch12_high=ch12_high,
            ch12_low=ch12_low,
            cash=cash,
            ticket_override=ticket_override,
            strict_mark_gap_unsupported=strict_mark_gap_unsupported,
            max_bars_after_cap=max_bars_after_cap,
        )

    if bar_idx < 1 or bar_idx >= tape.n_bars:
        raise ResearchError(f"bar_idx {bar_idx} out of valid range [1, {tape.n_bars - 1}]")
    origin_ms = int(tape.time[bar_idx])
    cash0 = path.config.initial_cash if cash is None else cash
    budget = cash0 * path.config.risk_fraction
    sig_close = to_dec(tape.close[bar_idx - 1])
    sig_mark_ok = bool(tape.mark_valid[bar_idx - 1])
    sig_mark = tape.mark_price(
        bar_idx - 1, "close", allow_perp_proxy=not strict_mark_gap_unsupported
    )

    if not sig_mark_ok and strict_mark_gap_unsupported:
        return _infeasible_result(
            asset=path.asset,
            decision_ms=origin_ms,
            side=side,
            exit_spec=exit_spec,  # type: ignore[arg-type]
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
            exit_spec=exit_spec,  # type: ignore[arg-type]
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
            exit_spec=exit_spec,  # type: ignore[arg-type]
            path=path,
            budget=budget,
            signal_close=sig_close,
            stop_px=stop_px,
            reason=rej or "FILTER",
            mark_gap_exposed=not sig_mark_ok,
        )

    cap_bars = exit_spec.cap_hours * 12
    last_k = min(tape.n_bars - 1, bar_idx + cap_bars + max_bars_after_cap)
    hit_tape_end = last_k == tape.n_bars - 1
    last_close_ms = int(tape.time[last_k]) + MS_5M

    f_lo = int(np.searchsorted(tape.ft, origin_ms, side="right"))
    f_hi = int(np.searchsorted(tape.ft, last_close_ms, side="right"))
    funding_times = tuple(int(x) for x in tape.ft[f_lo:f_hi])

    ep_id = f"{path.asset}:{origin_ms}:{side}:{exit_spec.label}"
    mgr = _X3ProtEpisodeManager(
        asset=path.asset,
        origin_ms=origin_ms,
        side=side,
        exit_spec=exit_spec,  # type: ignore[arg-type]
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

            on_grid_rate: Decimal | None = None
            while f_cursor < f_hi and int(tape.ft[f_cursor]) <= close_k:
                ft_ms = int(tape.ft[f_cursor])
                f_rate_d = to_dec(tape.f_rate[f_cursor])
                f_cursor += 1
                if ft_ms == close_k:
                    on_grid_rate = f_rate_d
                    break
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
                if used >= rem_cap > ZERO and (step.state.orders or step.state.triggered):
                    mgr.capacity_clipped = True
                rem_cap = max(ZERO, rem_cap - used)
        mgr.book_step(step, prev_state, prev_time_ms)
        prev_state = step.state
        prev_time_ms = step.record.time_ms

        if step.state.insolvent:
            settled_box.append((step.state.cash, step.record.time_ms, False))
            return
        if step.record.terminal:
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


@exact
def price_episode_short72_fast(
    tape: Tape5m,
    *,
    bar_idx: int,
    side: int,
    atr_4h: Decimal | None,
    exit_spec: ExtendedExitPolicySpec,
    path: V15AssetPath,
    ch12_high: Decimal | None = None,
    ch12_low: Decimal | None = None,
    cash: Decimal | None = None,
    ticket_override: tuple[Decimal, Decimal] | None = None,
    strict_mark_gap_unsupported: bool = True,
    max_bars_after_cap: int = 48,
) -> EpisodeResult:
    """Fast exact Decimal episode pricer for all 24H & 72H exits (0 mismatches vs lifecycle.replay)."""
    if exit_spec.kind != "X3_PROT":
        return price_adaptive_episode_fast(
            tape,
            bar_idx=bar_idx,
            side=side,
            atr_4h=atr_4h,
            exit_spec=exit_spec,  # type: ignore[arg-type]
            path=path,
            ch12_high=ch12_high,
            ch12_low=ch12_low,
            cash=cash,
            ticket_override=ticket_override,
            strict_mark_gap_unsupported=strict_mark_gap_unsupported,
            max_bars_after_cap=max_bars_after_cap,
        )

    origin_ms = int(tape.time[bar_idx])
    cash0 = path.config.initial_cash if cash is None else cash
    budget = cash0 * path.config.risk_fraction
    sig_close = to_dec(tape.close[bar_idx - 1])
    sig_mark_ok = bool(tape.mark_valid[bar_idx - 1])
    sig_mark = tape.mark_price(
        bar_idx - 1, "close", allow_perp_proxy=not strict_mark_gap_unsupported
    )

    if not sig_mark_ok and strict_mark_gap_unsupported:
        return _infeasible_result(
            asset=path.asset,
            decision_ms=origin_ms,
            side=side,
            exit_spec=exit_spec,  # type: ignore[arg-type]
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
            exit_spec=exit_spec,  # type: ignore[arg-type]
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
            exit_spec=exit_spec,  # type: ignore[arg-type]
            path=path,
            budget=budget,
            signal_close=sig_close,
            stop_px=stop_px,
            reason=rej or "FILTER",
            mark_gap_exposed=not sig_mark_ok,
        )

    cap_bars = exit_spec.cap_hours * 12
    k_cap = bar_idx + cap_bars - 1
    k_prot = bar_idx + exit_spec.protect_after_hours * 12 - 1

    def _fallback() -> EpisodeResult:
        return run_episode_short72_lifecycle(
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

    if bar_idx + 2 >= tape.n_bars or k_cap >= tape.n_bars - 1:
        return _fallback()

    cap_i1 = tape.bar_capacity(
        bar_idx + 1, lot=path.terms.lot, capacity_fraction=path.config.capacity_fraction
    )
    if cap_i1 < qty:
        return _fallback()

    acc = life._Account(cash0, path.terms, path.execution)
    ep_id = f"{path.asset}:{origin_ms}:{side}:{exit_spec.label}"
    mgr = _X3ProtEpisodeManager(
        asset=path.asset,
        origin_ms=origin_ms,
        side=side,
        exit_spec=exit_spec,  # type: ignore[arg-type]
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
    step0 = acc.advance(
        dec_row,
        lambda r, s: mgr.decide(r.available_ms, sig_close, s, path),
        path.config.priority,
    )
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

    if acc.quantity == ZERO or acc.triggered or mgr.entry_vwap is None:
        return _fallback()

    # Conservative maintenance bound across [bar_idx + 2, k_cap]
    scan_lo = bar_idx + 2
    scan_hi = k_cap + 1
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
    if (
        acc.cash - max_debit + acc.quantity * worst_px_d
        <= abs(acc.quantity) * worst_px_d * path.terms.maintenance
    ):
        return _fallback()

    funding_bars: set[int] = set()
    for j in range(f_b_lo, f_b_hi):
        ft_ms = int(tape.ft[j])
        k_f = (ft_ms - 1 - tape.first_open_ms) // MS_5M
        if scan_lo <= k_f <= k_cap:
            funding_bars.add(int(k_f))

    stop_f = float(stop_px)
    if side == 1:
        stop_hits = np.flatnonzero(
            (tape.low[scan_lo:scan_hi] <= stop_f) & (tape.volume[scan_lo:scan_hi] > 0.0)
        )
    else:
        stop_hits = np.flatnonzero(
            (tape.high[scan_lo:scan_hi] >= stop_f) & (tape.volume[scan_lo:scan_hi] > 0.0)
        )
    first_stop_k = (scan_lo + int(stop_hits[0])) if len(stop_hits) else None

    trail_dist_f = float(exit_spec.trail_atr_mult * atr_4h)
    eps = max(1e-9, abs(float(sig_close)) * 1e-11)
    sorted_fund_bars = sorted(funding_bars)
    x3_bars = sorted(
        bar_idx + h * 12 - 1 for h in exit_spec.x3_checkpoints_hours if bar_idx + h * 12 - 1 < k_cap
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
            last_4h_k = bar_idx + hi_m * 48 - 1
            mgr.x3_last_4h_close = to_dec(float(closes_all[last_4h_k]))

    k = scan_lo
    while k <= last_k:
        must_step = (
            bool(acc.orders)
            or mgr.flattening
            or acc.triggered
            or k >= k_cap
            or k == k_prot
            or k in funding_bars
            or (first_stop_k is not None and k >= first_stop_k)
        )

        if not must_step:
            hi_lim = k_cap
            if k < k_prot < hi_lim:
                hi_lim = k_prot
            if first_stop_k is not None and first_stop_k < hi_lim:
                hi_lim = first_stop_k
            f_idx_nxt = bisect_left(sorted_fund_bars, k)
            if f_idx_nxt < len(sorted_fund_bars) and sorted_fund_bars[f_idx_nxt] < hi_lim:
                hi_lim = sorted_fund_bars[f_idx_nxt]
            x3_idx = bisect_left(x3_bars, k)
            if x3_idx < len(x3_bars) and x3_bars[x3_idx] < hi_lim:
                hi_lim = x3_bars[x3_idx]

            if hi_lim > k:
                if k < k_prot:
                    # Phase 1 (0..24H): jump directly to earliest X3 checkpoint / funding / stop / 24H
                    _skip_quiet_span(k, hi_lim)
                    k = hi_lim
                    continue
                else:
                    # Phase 2 (t > 24H): jump to earliest floor breach / ATR trail / X3 cp / funding / stop / cap
                    sl = closes_all[k:hi_lim]
                    assert mgr.entry_vwap is not None
                    fl_f = float(mgr.entry_vwap)
                    init_b = (
                        float(mgr.prot_best_close)
                        if mgr.prot_best_close is not None
                        else float(sl[0])
                    )
                    if side == 1:
                        rb = np.maximum(init_b, np.maximum.accumulate(sl))
                        hits = np.flatnonzero((sl <= fl_f + eps) | (sl <= rb - trail_dist_f + eps))
                    else:
                        rb = np.minimum(init_b, np.minimum.accumulate(sl))
                        hits = np.flatnonzero((sl >= fl_f - eps) | (sl >= rb + trail_dist_f - eps))
                    jump_to = (k + int(hits[0])) if len(hits) else hi_lim
                    if jump_to > k:
                        best_seg = (
                            float(sl[: jump_to - k].max())
                            if side == 1
                            else float(sl[: jump_to - k].min())
                        )
                        best_d = to_dec(best_seg)
                        if side == 1:
                            mgr.prot_best_close = (
                                best_d
                                if mgr.prot_best_close is None
                                else max(mgr.prot_best_close, best_d)
                            )
                        else:
                            mgr.prot_best_close = (
                                best_d
                                if mgr.prot_best_close is None
                                else min(mgr.prot_best_close, best_d)
                            )
                        _skip_quiet_span(k, jump_to)
                        k = jump_to
                        continue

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

    raise ResearchError(f"X3_PROT fast pricer did not terminate for {ep_id}")


@exact
def run_l3_account_short72(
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
    """Single-slot L3 runner supporting all 24H & 72H exits including ``X3_PROT@72H``.

    Delegates directly to unmodified ``s2_v15_exec_kernel.run_l3_account`` whenever no signal
    uses ``X3_PROT``; mirrors the exact same single-slot accounting and Decimal reconciliation
    with ``_X3ProtEpisodeManager`` for ``X3_PROT`` under both ``engine="fast"`` and
    ``engine="lifecycle"``.
    """
    if not any(getattr(s.exit_spec, "kind", None) == "X3_PROT" for s in signals):
        return run_l3_account(
            tape,
            signals,
            path,
            policy_name=policy_name,
            start_ms=start_ms,
            end_exclusive_ms=end_exclusive_ms,
            allow_flat_skip=allow_flat_skip,
            engine=engine,
        )

    if engine not in ("fast", "lifecycle"):
        raise ResearchError(f"Unsupported L3 engine: {engine!r}; expected 'fast' or 'lifecycle'")

    initial_cash = path.config.initial_cash
    terms = path.terms
    cap_frac = path.config.capacity_fraction
    probe_order = ("low", "high") if path.config.probes == "LOW_THEN_HIGH" else ("high", "low")
    scen = path.config.priority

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

    active_mgr: _X3ProtEpisodeManager | None = None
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
                        life.Observation(
                            mark=m_close, rate=on_grid_rate, allow_discretionary=False
                        ),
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
                        active_mgr = _X3ProtEpisodeManager(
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
        busy_until_ms = start_ms
        init_rate_f = float(terms.initial)
        if last_bar < tape.n_bars - 1:
            sub_len = last_bar + 1
            sub_ft_hi = int(
                np.searchsorted(tape.ft, int(tape.time[last_bar]) + MS_5M, side="right")
            )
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
                ep = price_episode_short72_fast(
                    tape_l3,
                    bar_idx=sig.bar_idx,
                    side=sig.side,
                    atr_4h=sig.atr_4h,
                    exit_spec=sig.exit_spec,  # type: ignore[arg-type]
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
                sl_b = slice(k_start, k_end + 1)
                n_b = k_end - k_start + 1
                mv = tape_l3.mark_valid[sl_b]
                mo = np.where(mv, tape_l3.m_open[sl_b], tape_l3.open[sl_b])
                ml = np.where(mv, tape_l3.m_low[sl_b], tape_l3.low[sl_b])
                mh = np.where(mv, tape_l3.m_high[sl_b], tape_l3.high[sl_b])
                mc = np.where(mv, tape_l3.m_close[sl_b], tape_l3.close[sl_b])
                t_open = tape_l3.time[sl_b]
                t_close = t_open + MS_5M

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
                pos_ck = np.clip(np.searchsorted(ck_t, pts_t, side="right") - 1, 0, len(ck_t) - 1)
                nav_pts = ck_cash[pos_ck] + ck_qty[pos_ck] * pts_m
                if len(pts_t) and pts_t[-1] == res_actual:
                    nav_pts[-1] = float(cur_cash + ep.net_usdt)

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

                close_keep = t_close <= res_actual
                if close_keep.any():
                    tc_v = t_close[close_keep]
                    mc_v = mc[close_keep]
                    p_ck_c = np.clip(
                        np.searchsorted(ck_t, tc_v, side="right") - 1, 0, len(ck_t) - 1
                    )
                    nav_c = ck_cash[p_ck_c] + ck_qty[p_ck_c] * mc_v
                    m_ms_trade = float(np.sum(np.abs(ck_qty[p_ck_c]) * mc_v * init_rate_f * MS_5M))
                    fast_margin_ms_accum += to_dec(m_ms_trade)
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

    final_ms = int(tape.time[last_bar]) + MS_5M
    day_lo = start_ms // DAY
    day_hi = final_ms // DAY
    dense_daily: list[tuple[int, Decimal]] = []
    carry_nav = initial_cash
    for d_id in range(day_lo, day_hi + 1):
        if d_id in daily_nav_dec:
            carry_nav = daily_nav_dec[d_id]
        dense_daily.append((d_id, carry_nav))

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
    daily_es05 = float(sum(sorted_rets[:tail_n], ZERO) / Decimal(tail_n)) if tail_n else 0.0

    wk_lo = start_ms // (7 * DAY)
    wk_hi = final_ms // (7 * DAY)
    weekly_returns: dict[int, float] = {}
    wk_prev_nav = initial_cash
    for w_id in range(wk_lo, wk_hi + 1):
        w_end = weekly_end_nav.get(w_id, wk_prev_nav)
        last_day_of_wk = min(day_hi, (w_id + 1) * 7 - 1)
        if last_day_of_wk >= day_lo:
            w_end = dense_daily[last_day_of_wk - day_lo][1]
        weekly_returns[w_id] = float(w_end / wk_prev_nav - _ONE) if wk_prev_nav > ZERO else 0.0
        wk_prev_nav = w_end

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

    yearly_returns: dict[str, float] = {}
    for yr in (2023, 2024, 2025, 2026):
        y_lo = int(datetime(yr, 1, 1, tzinfo=UTC).timestamp()) * 1000
        y_hi = min(end_exclusive_ms, int(datetime(yr + 1, 1, 1, tzinfo=UTC).timestamp()) * 1000)
        if y_hi <= start_ms or y_lo >= final_ms:
            continue
        d_start = max(day_lo, y_lo // DAY)
        d_end = min(day_hi, (y_hi - 1) // DAY)
        nav_start_y = dense_daily[d_start - 1 - day_lo][1] if d_start > day_lo else initial_cash
        nav_end_y = dense_daily[d_end - day_lo][1]
        yearly_returns[str(yr)] = (
            float(nav_end_y / nav_start_y - _ONE) if nav_start_y > ZERO else 0.0
        )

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
    "_X3ProtEpisodeManager",
    "assert_short72_episode_parity",
    "price_episode_short72_fast",
    "run_episode_short72_lifecycle",
    "run_l3_account_short72",
]
