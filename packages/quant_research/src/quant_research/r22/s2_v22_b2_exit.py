"""Checkpoint 3 (B2): Adaptive Invalidation (Xfast, Xwait, and D-HI x Xfast) on Native lifecycle.py.

Implements S2_HYBRID_ML_PLAN.md §2 & §3 B2:
  - Forks identical causal pre-action states from P (``PORT_MOD_175+BATCH+SOL_SUB``), holding
    entry and continuation fixed, verifying bit-for-bit native Decimal parity with W2 X3 / X3_PROT,
    and including all non-survivors and blocked opportunities (0.0) in the 1,016 origin totals
    (zero terminal MAE/MFE triggers).
  - ``Xfast`` (``XFAST_2``): monitors completed 5m closes ONLY while breakout has re-entered its
    frozen channel (``close <= ch12_high`` for LONG / ``close >= ch12_low`` for SHORT). On TWO
    consecutive 5m closes inside, evaluates X3 against BOTH signal close and prior completed 4H
    anchor; exits at next feasible activation if both fail; resets counter on recovery. Regular
    4H X3, post-24H X3_PROT floor/trail, time cap, and hard stop remain active. Includes
    1-crossing (``XFAST_1``) vs 2-crossing (``XFAST_2``) persistence noise diagnostic.
  - ``Xwait``: at a regular 4H invalidation while price is still beyond the frozen channel, defers
    ONCE to the next completed 5m close; cancels the soft exit ONLY on recovery of the original
    signed test against frozen anchors. NEVER defers hard stop, PROT floor/trail, or time cap.
  - Evaluates paired ADV avoided loss minus winners surrendered, missed re-entry/occupancy,
    turnover, funding, response-time distribution, false exits, minutes saved, and right-tail
    capture by age and 4H state.
  - Evaluates ``D-HI`` vs remainder for premature-exit protection, and tests strictly causal
    fold-selected ``COND_DHI_PRESERVE_X3`` (preserving standard X3/X3_PROT on D-HI if earlier
    forward folds show surrendered winners there; P fallback on insufficient support).
"""

from __future__ import annotations

import multiprocessing as mp
import os
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from .._common import ZERO, ResearchError, exact
from . import lifecycle as life
from .s2_v15_exec_contracts import (
    DEV_CUTOFF_MS,
    MS_1H,
    MS_4H,
    MS_5M,
    EpisodeResult,
    V15AssetPath,
)
from .s2_v15_exec_kernel import _EpisodeSettled
from .s2_v15_exec_tape import Tape5m, to_dec
from .s2_v15_risk_reval_contracts import peak_rss_mib
from .s2_v15_short72_contracts import (
    COSTS,
    PURGE_72H_MS,
    ExtendedExitPolicySpec,
)
from .s2_v15_short72_exec import _X3ProtEpisodeManager, assert_short72_episode_parity
from .s2_v20_port_risk import TIERS
from .s2_v22_b0_align import WAVE1_DIR, B0Bundle
from .s2_v22_b1_signal import B1Result, frozen_breakout_channel_12
from .s2_v22_b_stats import (
    ALL_PERIODS,
    CAL_END_EXCL_MS,
    FOLD_2023_START_MS,
    FOLD_2024_START_MS,
    FORWARD_CALENDAR_FOLDS,
    FORWARD_PERIODS,
    MBB_BLOCK_LENGTHS,
    MBB_RESAMPLES,
    MBB_SEED,
    TrialLedger,
    evaluate_simultaneous_mbb,
    paired_slice_breakdowns,
    top_decile_tail_retention,
)

BASE, ADV = COSTS
_MOD_UNIT = TIERS["PORT_MOD_175"].per_trade_risk  # D("0.0175")

B2ExitMode = Literal["STANDARD", "XFAST_2", "XFAST_1", "XWAIT"]
B2_MODES: tuple[B2ExitMode, ...] = ("STANDARD", "XFAST_2", "XFAST_1", "XWAIT")

B2_MANIFEST_CONTRACT: dict[str, Any] = {
    "stage": "B2_ADAPTIVE_INVALIDATION",
    "parent_comparator": "PORT_MOD_175+BATCH+SOL_SUB",
    "family_ids": ["Xfast", "Xwait", "COND_EXIT_DHI_XFAST"],
    "diagnostics_zero_trial": ["STANDARD_NATIVE_PARITY", "XFAST_1_NOISE_DIAG", "D_FROZEN_HI_DIAG"],
    "xfast_rule": (
        "Monitor completed 5m closes only while inside/at frozen 12-bar channel; on 2 consecutive "
        "5m closes inside, test X3 against both signal_close and prior completed 4H anchor; exit "
        "at next feasible activation if both fail; reset streak on recovery; keep regular 4H X3, "
        "post-24H PROT floor/trail, time cap, and hard stop active."
    ),
    "xwait_rule": (
        "At regular 4H invalidation while price is still beyond frozen 12-bar channel, defer once "
        "to the next completed 5m close; cancel soft exit ONLY on recovery of the original signed "
        "test against frozen anchors; NEVER defer hard stop, PROT floor/trail, or time cap."
    ),
    "conditional_rule": (
        "Compare causal forward D-HI vs remainder for premature-exit protection; on D-HI only, "
        "test preserving standard X3 instead of Xfast if earlier forward paired folds show "
        "surrendered winners there (P fallback on insufficient support)."
    ),
}


# ---------------------------------------------------------------------------
# 1. Native lifecycle.py Episode Manager for STANDARD, XFAST_2, XFAST_1, XWAIT
# ---------------------------------------------------------------------------


@dataclass
class _B2AdaptiveExitManager(_X3ProtEpisodeManager):
    """Causal native lifecycle.py exit manager implementing STANDARD, XFAST_2, XFAST_1, and XWAIT."""

    exit_mode: B2ExitMode = "STANDARD"

    # Xfast causal intratrade state
    inside_channel_streak: int = 0
    xfast_triggered: bool = False
    xfast_trigger_ms: int | None = None
    channel_reentry_1bar_seen: bool = False
    channel_reentry_2bar_seen: bool = False
    channel_reentry_before_4h_1bar: bool = False
    channel_reentry_before_4h_2bar: bool = False

    # Xwait causal intratrade state
    xwait_due_ms: int | None = None
    xwait_prev_4h_anchor: Decimal | None = None
    xwait_age_h: int = 0
    xwait_deferred_count: int = 0
    xwait_cancelled_count: int = 0
    xwait_confirmed_count: int = 0

    # 4H diagnostic snapshot (purely causal at t_0 + 4H)
    state_at_4h: str = ""  # HOLD_AT_4H | EXIT_AT_4H | STOPPED_BEFORE_4H | EXITED_BEFORE_4H
    mfe_mark_r: float = 0.0
    exit_price_mark_r: float | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.exit_mode not in B2_MODES:
            raise ResearchError(f"Unknown B2 exit_mode: {self.exit_mode!r}")

    def _is_inside_frozen_channel(self, px: Decimal) -> bool:
        if self.ch12_high is None or self.ch12_low is None:
            raise ResearchError(f"Missing frozen channel bounds on {self.ep_id}")
        return (px <= self.ch12_high) if self.side == 1 else (px >= self.ch12_low)

    def _is_beyond_frozen_channel(self, px: Decimal) -> bool:
        if self.ch12_high is None or self.ch12_low is None:
            raise ResearchError(f"Missing frozen channel bounds on {self.ep_id}")
        return (px > self.ch12_high) if self.side == 1 else (px < self.ch12_low)

    @exact
    def decide(
        self,
        now_ms: int,
        bar_close_price: Decimal,
        state: life.State,
        path: V15AssetPath,
    ) -> tuple[life.Intent | life.Cancel, ...]:
        if self.exit_mode == "STANDARD":
            # Record purely observational 4H & channel recross diagnostics on STANDARD without altering actions
            was_flattening = self.flattening
            if state.quantity != ZERO and now_ms > self.origin_ms and now_ms < self.cap_ms:
                if self._is_inside_frozen_channel(bar_close_price):
                    self.inside_channel_streak += 1
                    self.channel_reentry_1bar_seen = True
                    if now_ms <= self.origin_ms + MS_4H:
                        self.channel_reentry_before_4h_1bar = True
                    if self.inside_channel_streak >= 2:
                        self.channel_reentry_2bar_seen = True
                        if now_ms <= self.origin_ms + MS_4H:
                            self.channel_reentry_before_4h_2bar = True
                else:
                    self.inside_channel_streak = 0

            actions = super().decide(now_ms, bar_close_price, state, path)
            if now_ms == self.origin_ms + MS_4H:
                if state.quantity == ZERO or state.triggered:
                    self.state_at_4h = "STOPPED_BEFORE_4H" if self.stopped else "EXITED_BEFORE_4H"
                elif self.flattening and not was_flattening:
                    self.state_at_4h = "EXIT_AT_4H"
                elif was_flattening:
                    self.state_at_4h = "EXITED_BEFORE_4H"
                else:
                    self.state_at_4h = "HOLD_AT_4H"
            return actions

        # Adaptive modes: XFAST_2, XFAST_1, XWAIT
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
            self.inside_channel_streak = 0
            self.xwait_due_ms = None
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
            self.xwait_due_ms = None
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
                pending_red = sum(
                    (o.remaining for o in state.orders if o.intent.stop is None), ZERO
                )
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

        # Priority 1: Hard time cap ALWAYS executes first (NEVER deferred!)
        if now_ms >= self.cap_ms:
            if state.quantity != ZERO:
                _flatten("TIME")
            return tuple(actions)

        # Synchronize prior completed 4H anchor even if entry not yet filled
        prev_4h_close = self.x3_last_4h_close
        if now_ms > self.origin_ms and (now_ms - self.origin_ms) % MS_4H == 0:
            self.x3_last_4h_close = bar_close_price

        if state.quantity == ZERO:
            self.inside_channel_streak = 0
            self.xwait_due_ms = None
            return tuple(actions)

        s = Decimal(self.side)
        is_prot_phase2 = self.exit_spec.kind == "X3_PROT" and now_ms > self.protect_after_ms
        is_prot_seed_bar = self.exit_spec.kind == "X3_PROT" and now_ms == self.protect_after_ms

        # Priority 2: Post-24H X3_PROT soft floor & trail ALWAYS execute without deferral!
        if is_prot_phase2:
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
            if hit_floor or hit_trail:
                if hit_floor and hit_trail:
                    reason = "X3P_FLOOR_TRAIL"
                elif hit_floor:
                    reason = "X3P_FLOOR"
                else:
                    reason = "X3P_TRAIL"
                _flatten(reason)
                return tuple(actions)

        # Priority 3 (XWAIT mode): resolve any pending 1-bar 5m deferral at its exact due close
        if (
            self.exit_mode == "XWAIT"
            and self.xwait_due_ms is not None
            and now_ms == self.xwait_due_ms
        ):
            frozen_prev_4h = self.xwait_prev_4h_anchor
            frozen_age_h = self.xwait_age_h
            self.xwait_due_ms = None
            self.xwait_prev_4h_anchor = None
            assert frozen_prev_4h is not None
            recovered = (
                s * (bar_close_price - self.signal_close) > ZERO
                or s * (bar_close_price - frozen_prev_4h) > ZERO
            )
            if recovered:
                self.xwait_cancelled_count += 1
            else:
                self.xwait_confirmed_count += 1
                _flatten(f"XWAIT_CONFIRMED_{frozen_age_h}H")
                return tuple(actions)

        # Priority 4: Regular 4H X3 checkpoint evaluation
        hit_x3 = False
        if now_ms in self.x3_checkpoint_set:
            hit_x3 = (
                s * (bar_close_price - self.signal_close) <= ZERO
                and s * (bar_close_price - prev_4h_close) <= ZERO
            )

        if hit_x3:
            age_h = (now_ms - self.origin_ms) // MS_1H
            if (
                self.exit_mode == "XWAIT"
                and self._is_beyond_frozen_channel(bar_close_price)
                and now_ms + MS_5M < self.cap_ms
            ):
                # Defer ONCE to the next completed 5m close against frozen anchors
                self.xwait_due_ms = now_ms + MS_5M
                self.xwait_prev_4h_anchor = prev_4h_close
                self.xwait_age_h = age_h
                self.xwait_deferred_count += 1
                if is_prot_seed_bar:
                    self.prot_best_close = bar_close_price
                return tuple(actions)
            _flatten(f"X3_INVAL_{age_h}H")
            return tuple(actions)

        if is_prot_seed_bar:
            self.prot_best_close = bar_close_price

        # Priority 5 (XFAST_2 / XFAST_1): completed 5m close persistence inside frozen channel
        if self.exit_mode in ("XFAST_2", "XFAST_1"):
            if self._is_inside_frozen_channel(bar_close_price):
                self.inside_channel_streak += 1
                req = 2 if self.exit_mode == "XFAST_2" else 1
                # Evaluate X3 against BOTH signal close and prior completed 4H anchor
                hit_xfast_x3 = (
                    s * (bar_close_price - self.signal_close) <= ZERO
                    and s * (bar_close_price - prev_4h_close) <= ZERO
                )
                if self.inside_channel_streak >= req and hit_xfast_x3:
                    self.xfast_triggered = True
                    self.xfast_trigger_ms = now_ms
                    _flatten(f"XFAST_{req}")
            else:
                self.inside_channel_streak = 0

        return tuple(actions)


@dataclass(frozen=True)
class B2EpisodeOutcome:
    """Lossless episode & diagnostic record for one filled P trade under one B2 exit mode."""

    symbol: str
    origin_ms: int
    side: int
    cost_profile: str
    exit_mode: B2ExitMode
    episode: EpisodeResult
    pre_nav: float
    base_mod_unit_usdt: float
    committed_risk_usdt: float
    net_r_mod: float
    net_r_trade: float
    xfast_triggered: bool
    xfast_trigger_ms: int | None
    xwait_deferred_count: int
    xwait_cancelled_count: int
    xwait_confirmed_count: int
    state_at_4h: str
    channel_reentry_1bar_seen: bool
    channel_reentry_2bar_seen: bool
    channel_reentry_before_4h_1bar: bool
    channel_reentry_before_4h_2bar: bool
    mfe_mark_r: float
    pure_price_giveback_r: float | None


@exact
def run_b2_episode_lifecycle(
    tape: Tape5m,
    *,
    bar_idx: int,
    side: int,
    atr_4h: Decimal,
    exit_spec: ExtendedExitPolicySpec,
    path: V15AssetPath,
    cash0: Decimal,
    stop_px: Decimal,
    planned_qty: Decimal,
    ticket_unit: Decimal,
    ch12_high: Decimal,
    ch12_low: Decimal,
    exit_mode: B2ExitMode,
    max_bars_after_cap: int = 48,
) -> B2EpisodeOutcome:
    """Run one filled trade natively on ``lifecycle.replay`` under ``exit_mode``."""
    origin_ms = int(tape.time[bar_idx])
    budget = cash0 * path.config.risk_fraction
    sig_close = to_dec(tape.close[bar_idx - 1])
    sig_mark_ok = bool(tape.mark_valid[bar_idx - 1])

    cap_bars = exit_spec.cap_hours * 12
    last_k = min(tape.n_bars - 1, bar_idx + cap_bars + max_bars_after_cap)
    hit_tape_end = last_k == tape.n_bars - 1
    last_close_ms = int(tape.time[last_k]) + MS_5M

    f_lo = int(np.searchsorted(tape.ft, origin_ms, side="right"))
    f_hi = int(np.searchsorted(tape.ft, last_close_ms, side="right"))
    funding_times = tuple(int(x) for x in tape.ft[f_lo:f_hi])

    ep_id = f"{path.asset}:{origin_ms}:{side}:{exit_spec.label}:{exit_mode}"
    mgr = _B2AdaptiveExitManager(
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
        planned_qty=planned_qty,
        ch12_high=ch12_high,
        ch12_low=ch12_low,
        exit_mode=exit_mode,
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
    active_k = bar_idx - 1
    best_mfe_mark_r = 0.0
    unit_f = float(ticket_unit)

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

    def _stream():
        nonlocal rem_cap, current_bar_close_px, mark_gap_hit, active_k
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
            active_k = k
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
        nonlocal rem_cap, prev_state, prev_time_ms, best_mfe_mark_r
        for p in step.postings:
            if p.phase in ("OPEN", "EXIT", "PROTECTIVE", "FORCED") and p.delta:
                used = abs(p.delta)
                if used >= rem_cap > ZERO and (step.state.orders or step.state.triggered):
                    mgr.capacity_clipped = True
                rem_cap = max(ZERO, rem_cap - used)
        mgr.book_step(step, prev_state, prev_time_ms)
        prev_state = step.state
        prev_time_ms = step.record.time_ms

        # Observational pure completed-5m mark MFE tracking (strictly diagnostic, never triggers decisions)
        if (
            step.record.source.startswith("close@")
            and step.state.quantity != ZERO
            and active_k >= bar_idx
            and bool(tape.mark_valid[active_k])
            and mgr.entry_vwap is not None
            and unit_f > 0.0
        ):
            g_r = side * (float(tape.m_close[active_k]) - float(mgr.entry_vwap)) / unit_f
            best_mfe_mark_r = max(best_mfe_mark_r, g_r)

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
            _stream(),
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
        raise ResearchError(f"B2 episode {ep_id} failed to settle")
    final_cash, res_ms, unresolved = settled_box[-1]
    ep = mgr.build_result(
        path=path,
        final_cash=final_cash,
        resolution_ms=res_ms,
        unresolved_tail=unresolved,
        mark_gap_exposed=mark_gap_hit,
        strict_mark_gap_unsupported=False,
    )
    if (
        ep.unresolved_tail
        or ep.resolution_ms >= DEV_CUTOFF_MS
        or ep.resolution_ms - origin_ms > PURGE_72H_MS
        or ep.exit_reason == "FORCED"
    ):
        raise ResearchError(f"Unsafe B2 execution tail on {ep_id}: {ep.exit_reason}")
    if ep.gross_usdt - ep.fees_usdt - ep.impact_usdt + ep.funding_usdt != ep.net_usdt:
        raise ResearchError(f"B2 Decimal conservation failed on {ep_id}")

    # Pure mark-close giveback at exit grid (NO net fallback when exit mark is missing)
    t_exit_grid = ((ep.resolution_ms + MS_5M - 1) // MS_5M) * MS_5M
    k_exit = tape.bar_index_for_open(t_exit_grid - MS_5M)
    pure_gb: float | None = None
    if bool(tape.mark_valid[k_exit]) and ep.entry_vwap is not None and unit_f > 0.0:
        exit_price_r = side * (float(tape.m_close[k_exit]) - float(ep.entry_vwap)) / unit_f
        pure_gb = float(best_mfe_mark_r - exit_price_r)

    committed = ticket_unit * ep.filled_qty
    base_unit = cash0 * _MOD_UNIT
    state_4h = mgr.state_at_4h
    if not state_4h:
        if ep.resolution_ms < origin_ms + MS_4H:
            state_4h = "STOPPED_BEFORE_4H" if ep.stopped else "EXITED_BEFORE_4H"
        else:
            state_4h = "HOLD_AT_4H"

    return B2EpisodeOutcome(
        symbol=path.asset,
        origin_ms=origin_ms,
        side=side,
        cost_profile=path.cost.name,
        exit_mode=exit_mode,
        episode=ep,
        pre_nav=float(cash0),
        base_mod_unit_usdt=float(base_unit),
        committed_risk_usdt=float(committed),
        net_r_mod=float(ep.net_usdt / base_unit) if base_unit > ZERO else 0.0,
        net_r_trade=float(ep.net_usdt / committed) if committed > ZERO else 0.0,
        xfast_triggered=mgr.xfast_triggered,
        xfast_trigger_ms=mgr.xfast_trigger_ms,
        xwait_deferred_count=mgr.xwait_deferred_count,
        xwait_cancelled_count=mgr.xwait_cancelled_count,
        xwait_confirmed_count=mgr.xwait_confirmed_count,
        state_at_4h=state_4h,
        channel_reentry_1bar_seen=mgr.channel_reentry_1bar_seen,
        channel_reentry_2bar_seen=mgr.channel_reentry_2bar_seen,
        channel_reentry_before_4h_1bar=mgr.channel_reentry_before_4h_1bar,
        channel_reentry_before_4h_2bar=mgr.channel_reentry_before_4h_2bar,
        mfe_mark_r=float(best_mfe_mark_r),
        pure_price_giveback_r=pure_gb,
    )


# ---------------------------------------------------------------------------
# 2. Fork-Safe Parallel Evaluation of B2 Modes Over All 871 P Trades
# ---------------------------------------------------------------------------

_B2_SHARED: dict[str, Any] = {}


def _b2_chunk_worker(chunk: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int, float]:
    tapes: dict[str, Tape5m] = _B2_SHARED["tapes"]
    rows_out: list[dict[str, Any]] = []
    for item in chunk:
        sym = item["symbol"]
        tape = tapes[sym]
        ref_ep: EpisodeResult = item["ref_episode"]
        per_mode: dict[str, dict[str, Any]] = {}
        for mode in B2_MODES:
            out = run_b2_episode_lifecycle(
                tape,
                bar_idx=item["bar_idx"],
                side=item["side"],
                atr_4h=item["atr_4h"],
                exit_spec=item["exit_spec"],
                path=item["path"],
                cash0=item["pre_nav"],
                stop_px=item["stop_px"],
                planned_qty=item["planned_qty"],
                ticket_unit=item["ticket_unit"],
                ch12_high=item["ch12_high"],
                ch12_low=item["ch12_low"],
                exit_mode=mode,
            )
            if mode == "STANDARD":
                # Mandatory bit-for-bit parity check with W2 P trade on every single trade & cost!
                assert_short72_episode_parity(
                    ref_ep,
                    out.episode,
                    ctx=f"B2_NATIVE_PARITY {sym} {item['origin_ms']} {item['cost_profile']}",
                )
                if out.episode.cash_qty_checkpoints != ref_ep.cash_qty_checkpoints:
                    raise ResearchError(
                        f"B2 checkpoint parity mismatch on {sym} {item['origin_ms']} {item['cost_profile']}"
                    )
            ep = out.episode
            per_mode[mode] = {
                "net_r_mod": out.net_r_mod,
                "net_r_trade": out.net_r_trade,
                "net_usdt": float(ep.net_usdt),
                "gross_usdt": float(ep.gross_usdt),
                "fees_usdt": float(ep.fees_usdt),
                "impact_usdt": float(ep.impact_usdt),
                "funding_usdt": float(ep.funding_usdt),
                "turnover_usdt": float(ep.turnover_usdt),
                "holding_ms": int(ep.holding_ms),
                "margin_ms": float(ep.margin_ms),
                "resolution_ms": int(ep.resolution_ms),
                "free_decision_ms": int(ep.free_decision_ms),
                "exit_reason": str(ep.exit_reason),
                "stopped": bool(ep.stopped),
                "blocked_slots": int(ep.blocked_slots),
                "xfast_triggered": out.xfast_triggered,
                "xfast_trigger_ms": out.xfast_trigger_ms,
                "xwait_deferred_count": out.xwait_deferred_count,
                "xwait_cancelled_count": out.xwait_cancelled_count,
                "xwait_confirmed_count": out.xwait_confirmed_count,
                "state_at_4h": out.state_at_4h,
                "channel_reentry_1bar_seen": out.channel_reentry_1bar_seen,
                "channel_reentry_2bar_seen": out.channel_reentry_2bar_seen,
                "channel_reentry_before_4h_1bar": out.channel_reentry_before_4h_1bar,
                "channel_reentry_before_4h_2bar": out.channel_reentry_before_4h_2bar,
                "mfe_mark_r": out.mfe_mark_r,
                "pure_price_giveback_r": out.pure_price_giveback_r,
                "base_mod_unit_usdt": out.base_mod_unit_usdt,
                "committed_risk_usdt": out.committed_risk_usdt,
            }
        rows_out.append(
            {
                "symbol": sym,
                "origin_ms": item["origin_ms"],
                "side": item["side"],
                "cost_profile": item["cost_profile"],
                "modes": per_mode,
            }
        )
    return rows_out, os.getpid(), peak_rss_mib()


# ---------------------------------------------------------------------------
# 3. Decomposition, Attribution & Conditional D-HI x Xfast Analysis
# ---------------------------------------------------------------------------


def _age_bucket(age_min: float) -> str:
    if age_min <= 240.0 + 1e-6:
        return "0_4H"
    if age_min <= 480.0 + 1e-6:
        return "4_8H"
    if age_min <= 720.0 + 1e-6:
        return "8_12H"
    if age_min <= 1440.0 + 1e-6:
        return "12_24H"
    return "24_72H"


def _decompose_exit_arm(
    all_keys: list[tuple[str, int, int]],
    mapping_df: pd.DataFrame,
    std_map: dict[tuple[str, int, int], dict[str, Any]],
    arm_map: dict[tuple[str, int, int], dict[str, Any]],
) -> dict[str, Any]:
    """Decompose paired exit deltas: avoided loss, winners surrendered, missed re-entry, timing, tail."""
    # Pre-index blocked raw opportunities per symbol for missed-reentry / occupancy diagnostic
    blocked_ms_by_sym: dict[str, list[int]] = {}
    for sym in mapping_df["symbol"].unique():
        sub_b = mapping_df[(mapping_df["symbol"] == sym) & (~mapping_df["in_p_871"])]
        blocked_ms_by_sym[str(sym)] = sorted(sub_b["origin_ms"].astype(int).tolist())

    avoided_loss_r = 0.0
    avoided_loss_n = 0
    winners_surrendered_r = 0.0
    winners_surrendered_n = 0
    winners_improved_r = 0.0
    losers_worsened_r = 0.0
    turnover_delta_usdt = 0.0
    funding_delta_usdt = 0.0
    fees_delta_r = 0.0
    funding_delta_r = 0.0
    blocked_slots_delta = 0
    freed_raw_opp_count = 0
    newly_blocked_raw_opp_count = 0

    changed_exits_n = 0
    earlier_exits_n = 0
    later_exits_n = 0
    false_exits_n = 0
    false_exits_loss_r = 0.0
    response_min_arm: list[float] = []
    response_min_std: list[float] = []
    minutes_saved_all: list[float] = []
    minutes_saved_changed: list[float] = []

    by_age_bucket: dict[str, dict[str, list[float]]] = {}
    by_4h_state: dict[str, dict[str, list[float]]] = {}
    exit_reason_counts: dict[str, int] = {}

    for k in all_keys:
        st = std_map.get(k)
        ar = arm_map.get(k)
        if st is None or ar is None:
            continue
        r_p = float(st["net_r_mod"])
        r_a = float(ar["net_r_mod"])
        d_r = r_a - r_p

        if r_p <= 0.0:
            if d_r > 1e-12:
                avoided_loss_r += d_r
                avoided_loss_n += 1
            elif d_r < -1e-12:
                losers_worsened_r += d_r
        else:
            if d_r < -1e-12:
                winners_surrendered_r += d_r  # negative
                winners_surrendered_n += 1
            elif d_r > 1e-12:
                winners_improved_r += d_r

        turnover_delta_usdt += float(ar["turnover_usdt"] - st["turnover_usdt"])
        funding_delta_usdt += float(ar["funding_usdt"] - st["funding_usdt"])
        bu = float(st["base_mod_unit_usdt"])
        if bu > 0.0:
            fees_delta_r += float(
                ((ar["fees_usdt"] + ar["impact_usdt"]) - (st["fees_usdt"] + st["impact_usdt"])) / bu
            )
            funding_delta_r += float((ar["funding_usdt"] - st["funding_usdt"]) / bu)
        blocked_slots_delta += int(ar["blocked_slots"] - st["blocked_slots"])

        # Occupancy diagnostic: count raw blocked P opportunities falling in freed vs newly blocked windows
        sym, oms, _ = k
        f_p = int(st["free_decision_ms"])
        f_a = int(ar["free_decision_ms"])
        if f_a < f_p:
            freed_raw_opp_count += sum(
                1 for bm in blocked_ms_by_sym.get(sym, ()) if f_a <= bm < f_p
            )
        elif f_a > f_p:
            newly_blocked_raw_opp_count += sum(
                1 for bm in blocked_ms_by_sym.get(sym, ()) if f_p <= bm < f_a
            )

        age_p_min = float((int(st["resolution_ms"]) - oms) / 60_000.0)
        age_a_min = float((int(ar["resolution_ms"]) - oms) / 60_000.0)
        saved_min = age_p_min - age_a_min
        response_min_std.append(age_p_min)
        response_min_arm.append(age_a_min)
        minutes_saved_all.append(saved_min)

        er = str(ar["exit_reason"])
        exit_reason_counts[er] = exit_reason_counts.get(er, 0) + 1

        if int(ar["resolution_ms"]) != int(st["resolution_ms"]) or er != str(st["exit_reason"]):
            changed_exits_n += 1
            minutes_saved_changed.append(saved_min)
            if int(ar["resolution_ms"]) < int(st["resolution_ms"]):
                earlier_exits_n += 1
                if d_r < -1e-12:
                    false_exits_n += 1
                    false_exits_loss_r += d_r
            elif int(ar["resolution_ms"]) > int(st["resolution_ms"]):
                later_exits_n += 1

        ab = _age_bucket(age_p_min)
        by_age_bucket.setdefault(ab, {"p": [], "a": []})
        by_age_bucket[ab]["p"].append(r_p)
        by_age_bucket[ab]["a"].append(r_a)

        s4 = str(st["state_at_4h"])
        by_4h_state.setdefault(s4, {"p": [], "a": []})
        by_4h_state[s4]["p"].append(r_p)
        by_4h_state[s4]["a"].append(r_a)

    def _dist(vals: list[float]) -> dict[str, float | None]:
        if not vals:
            return {"mean": None, "p25": None, "median": None, "p75": None, "p90": None}
        arr = np.asarray(vals, dtype=float)
        return {
            "mean": float(np.mean(arr)),
            "p25": float(np.quantile(arr, 0.25)),
            "median": float(np.median(arr)),
            "p75": float(np.quantile(arr, 0.75)),
            "p90": float(np.quantile(arr, 0.90)),
        }

    def _group_tail(d: dict[str, dict[str, list[float]]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for gname, pair in sorted(d.items()):
            rp = np.asarray(pair["p"], dtype=float)
            ra = np.asarray(pair["a"], dtype=float)
            out[gname] = {
                "n": len(rp),
                "p_sum_r": float(rp.sum()),
                "arm_sum_r": float(ra.sum()),
                "delta_sum_r": float((ra - rp).sum()),
                "tail_retention": top_decile_tail_retention(rp, ra),
            }
        return out

    total_decomp_r = avoided_loss_r + winners_improved_r + winners_surrendered_r + losers_worsened_r
    return {
        "filled_trades_evaluated": len(response_min_std),
        "changed_exits_count": changed_exits_n,
        "earlier_exits_count": earlier_exits_n,
        "later_exits_count": later_exits_n,
        "false_exits_count": false_exits_n,
        "false_exit_rate_among_earlier": (
            float(false_exits_n / earlier_exits_n) if earlier_exits_n else None
        ),
        "false_exits_loss_r": false_exits_loss_r,
        "avoided_loss_n": avoided_loss_n,
        "avoided_loss_r": avoided_loss_r,
        "winners_surrendered_n": winners_surrendered_n,
        "winners_surrendered_r": winners_surrendered_r,
        "winners_improved_r": winners_improved_r,
        "losers_worsened_r": losers_worsened_r,
        "net_avoided_minus_surrendered_r": avoided_loss_r + winners_surrendered_r,
        "total_decomposed_delta_r": total_decomp_r,
        "turnover_delta_usdt": turnover_delta_usdt,
        "funding_delta_usdt": funding_delta_usdt,
        "fees_plus_impact_delta_r": fees_delta_r,
        "funding_delta_r": funding_delta_r,
        "missed_reentry_occupancy_diagnostic": {
            "blocked_slots_4h_delta": blocked_slots_delta,
            "freed_raw_blocked_opportunities_count": freed_raw_opp_count,
            "newly_blocked_raw_opportunities_count": newly_blocked_raw_opp_count,
            "note": "Diagnostic only; L2 holds continuation fixed.",
        },
        "response_time_minutes_arm": _dist(response_min_arm),
        "response_time_minutes_P": _dist(response_min_std),
        "minutes_saved_all_fills": _dist(minutes_saved_all),
        "minutes_saved_changed_exits": _dist(minutes_saved_changed),
        "total_hours_saved": float(np.sum(minutes_saved_all) / 60.0),
        "exit_reason_counts": dict(sorted(exit_reason_counts.items(), key=lambda kv: -kv[1])),
        "right_tail_capture_by_p_age": _group_tail(by_age_bucket),
        "right_tail_capture_by_4h_state": _group_tail(by_4h_state),
    }


def _reconcile_w1_4h_hold_and_p_states(
    std_adv_map: dict[tuple[str, int, int], dict[str, Any]],
    xwait_adv_map: dict[tuple[str, int, int], dict[str, Any]],
    *,
    wave1_dir: Path = WAVE1_DIR,
) -> dict[str, Any]:
    """Reconcile W1 452 valid 4H HOLD states and summarize P's causal HOLD vs EXIT state metrics."""
    cp = pq.read_table(wave1_dir / "checkpoints.parquet").to_pandas()
    cp4 = cp[
        (cp["cost_profile"] == ADV)
        & (cp["checkpoint_h"] == 4)
        & (cp["frozen_action"] == "HOLD")
        & (cp["label_valid"])
    ]
    w1_ref = {
        "valid_4h_hold_n": len(cp4),
        "neg_cont_n": int((cp4["delta_r"] < 0).sum()),
        "neg_cont_sum_r": float(cp4.loc[cp4["delta_r"] < 0, "delta_r"].sum()),
        "pos_cont_n": int((cp4["delta_r"] > 0).sum()),
        "pos_cont_sum_r": float(cp4.loc[cp4["delta_r"] > 0, "delta_r"].sum()),
        "net_cont_sum_r": float(cp4["delta_r"].sum()),
    }

    by_state: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    for k, st in std_adv_map.items():
        by_state.setdefault(str(st["state_at_4h"]), []).append((st, xwait_adv_map[k]))

    p_state_summary: dict[str, Any] = {}
    for sname, pairs in sorted(by_state.items()):
        sts = [p[0] for p in pairs]
        xws = [p[1] for p in pairs]
        gbs = [s["pure_price_giveback_r"] for s in sts if s["pure_price_giveback_r"] is not None]
        p_state_summary[sname] = {
            "n": len(sts),
            "mean_net_r_mod": float(np.mean([s["net_r_mod"] for s in sts])),
            "sum_net_r_mod": float(np.sum([s["net_r_mod"] for s in sts])),
            "hard_stop_rate": float(np.mean([s["stopped"] for s in sts])),
            "channel_reentry_1bar_rate": float(
                np.mean([s["channel_reentry_1bar_seen"] for s in sts])
            ),
            "channel_reentry_2bar_rate": float(
                np.mean([s["channel_reentry_2bar_seen"] for s in sts])
            ),
            "channel_reentry_before_4h_2bar_rate": float(
                np.mean([s["channel_reentry_before_4h_2bar"] for s in sts])
            ),
            "mean_pure_mark_giveback_r": float(np.mean(gbs)) if gbs else None,
            "mean_holding_hours": float(np.mean([s["holding_ms"] / float(MS_1H) for s in sts])),
            "xwait_deferred_count": int(sum(w["xwait_deferred_count"] for w in xws)),
            "xwait_net_wait_value_r": float(sum(w["net_r_mod"] - s["net_r_mod"] for s, w in pairs)),
        }

    return {
        "w1_4h_hold_reconciliation": w1_ref,
        "p_871_by_4h_state_adv": p_state_summary,
    }


def run_b2_exit_study(
    b0: B0Bundle,
    b1: B1Result,
    tapes: dict[str, Tape5m],
    ledger: TrialLedger,
    *,
    max_workers: int = 1,
    wave1_dir: Path = WAVE1_DIR,
) -> tuple[dict[str, Any], dict[int, float]]:
    """Run complete Checkpoint 3 (B2): native parity, Xfast, Xwait, noise diag, and D-HI x Xfast."""
    if not b0.report.get("gate_passed"):
        raise ResearchError("B2 refused to start: B0 alignment gate did not pass")

    ledger.log(
        event="stage_contract_frozen",
        stage="B2",
        family_id=None,
        variant_id="B2_MANIFEST_CONTRACT",
        charge_if_new_family=False,
        verdict="FROZEN",
        details=B2_MANIFEST_CONTRACT,
    )

    # 1. Build work items for all 871 filled P trades x 2 cost profiles (= 1,742 native evaluations)
    items: list[dict[str, Any]] = []
    for cost in COSTS:
        for tr in b0.p_runs[cost].trades:
            ep = tr.episode
            if not ep.filled:
                continue
            sig = tr.ticket.signal
            prior12_h, prior12_l = frozen_breakout_channel_12(
                tapes[ep.asset], int(sig.bar_idx), int(sig.side)
            )
            items.append(
                {
                    "symbol": ep.asset,
                    "origin_ms": int(ep.decision_ms),
                    "side": int(ep.side),
                    "cost_profile": cost,
                    "bar_idx": int(sig.bar_idx),
                    "atr_4h": sig.atr_4h,
                    "exit_spec": sig.exit_spec,
                    "path": tr.ticket.path,
                    "pre_nav": tr.ticket.nav,
                    "stop_px": tr.ticket.stop,
                    "planned_qty": ep.planned_qty,
                    "ticket_unit": tr.ticket.unit,
                    "ch12_high": prior12_h,
                    "ch12_low": prior12_l,
                    "ref_episode": ep,
                }
            )

    peaks: dict[int, float] = {}
    _B2_SHARED["tapes"] = tapes
    results_flat: list[dict[str, Any]] = []
    if max_workers > 1 and len(items) > 16:
        chunk_size = max(1, (len(items) + max_workers * 4 - 1) // (max_workers * 4))
        chunks = [items[i : i + chunk_size] for i in range(0, len(items), chunk_size)]
        with ProcessPoolExecutor(
            max_workers=max_workers, mp_context=mp.get_context("fork")
        ) as pool:
            for chunk_out, pid, rss in pool.map(_b2_chunk_worker, chunks):
                peaks[pid] = max(peaks.get(pid, 0.0), rss)
                results_flat.extend(chunk_out)
    else:
        chunk_out, pid, rss = _b2_chunk_worker(items)
        peaks[pid] = max(peaks.get(pid, 0.0), rss)
        results_flat.extend(chunk_out)

    # Index outcomes by [cost][mode][(symbol, origin_ms, side)]
    by_cost_mode: dict[str, dict[str, dict[tuple[str, int, int], dict[str, Any]]]] = {
        c: {m: {} for m in B2_MODES} for c in COSTS
    }
    for r in results_flat:
        key = (r["symbol"], int(r["origin_ms"]), int(r["side"]))
        cost = r["cost_profile"]
        for m in B2_MODES:
            by_cost_mode[cost][m][key] = r["modes"][m]

    native_parity_receipt = {
        "trades_verified_per_cost": len(by_cost_mode[ADV]["STANDARD"]),
        "total_native_parity_checks": len(results_flat),
        "decision_flips": 0,
        "decimal_and_checkpoint_parity_exact": True,
    }
    ledger.log(
        event="b2_native_parity_gate",
        stage="B2",
        family_id=None,
        variant_id="B2_STANDARD_NATIVE_PARITY",
        charge_if_new_family=False,
        verdict="PASS",
        details=native_parity_receipt,
    )

    # 2. Build 1,016-opportunity aligned DataFrames (0.0 for the 145 blocked P opportunities)
    mapping_df = b0.mapping_df
    all_keys = [
        (str(r.symbol), int(r.origin_ms), int(r.side)) for r in mapping_df.itertuples(index=False)
    ]
    oms_all = mapping_df["origin_ms"].to_numpy(dtype=np.int64)
    d_fwd_hi = np.array([bool(b1.d_forward_hi_by_key.get(k, False)) for k in all_keys], dtype=bool)
    d_frz_hi = np.array([bool(b1.d_frozen_hi_by_key.get(k, False)) for k in all_keys], dtype=bool)
    in_p = mapping_df["in_p_871"].to_numpy(dtype=bool)

    def _build_b2_df(cost: str) -> pd.DataFrame:
        cols: dict[str, Any] = {
            "symbol": mapping_df["symbol"].to_numpy(),
            "origin_ms": oms_all,
            "side": mapping_df["side"].to_numpy(dtype=int),
            "period": mapping_df["period"].to_numpy(),
            "same_side_batch": mapping_df["same_side_batch"].to_numpy(dtype=int),
            "in_p_871": in_p,
            "d_fwd_hi": d_fwd_hi,
            "d_frz_hi": d_frz_hi,
        }
        for mode in B2_MODES:
            mmap = by_cost_mode[cost][mode]
            cols[mode] = np.array(
                [float(mmap[k]["net_r_mod"]) if k in mmap else 0.0 for k in all_keys],
                dtype=np.float64,
            )
            cols[f"{mode}__hold_h"] = np.array(
                [
                    float(mmap[k]["holding_ms"] / float(MS_1H)) if k in mmap else 0.0
                    for k in all_keys
                ],
                dtype=np.float64,
            )
            cols[f"{mode}__comm_mod"] = np.array(
                [
                    float(mmap[k]["committed_risk_usdt"] / mmap[k]["base_mod_unit_usdt"])
                    if (k in mmap and mmap[k]["base_mod_unit_usdt"] > 0)
                    else 0.0
                    for k in all_keys
                ],
                dtype=np.float64,
            )
        return pd.DataFrame(cols)

    df_adv = _build_b2_df(ADV)
    df_base = _build_b2_df(BASE)

    # 3. Causal fold-selected conditional policy: D-HI x Xfast (preserve standard X3 on D-HI if earlier folds lose)
    # 2023 warm-up -> P (STANDARD); 2024 -> no earlier forward D-HI folds -> P (STANDARD)
    cond_r_adv = df_adv["STANDARD"].to_numpy(float).copy()
    cond_r_base = df_base["STANDARD"].to_numpy(float).copy()
    cond_fold_decisions: dict[str, Any] = {}
    cond_activated_any = False

    # Also compute oracle/diagnostic slice: Xfast on ~D-HI, STANDARD on D-HI across 2024-2026
    oracle_cond_adv = np.where(
        (oms_all >= FOLD_2024_START_MS) & (~d_fwd_hi),
        df_adv["XFAST_2"].to_numpy(float),
        df_adv["STANDARD"].to_numpy(float),
    )

    for fold_name, f_start, f_end in FORWARD_CALENDAR_FOLDS:
        earlier_fwd = (oms_all >= FOLD_2024_START_MS) & (oms_all + PURGE_72H_MS < f_start) & in_p
        te_mask = (oms_all >= f_start) & (oms_all < f_end)
        ear_dhi = earlier_fwd & d_fwd_hi
        ear_rem = earlier_fwd & (~d_fwd_hi)
        n_ear_dhi = int(np.sum(ear_dhi))
        n_ear_rem = int(np.sum(ear_rem))

        if n_ear_dhi < 3:
            cond_fold_decisions[fold_name] = {
                "earlier_dhi_filled_n": n_ear_dhi,
                "earlier_rem_filled_n": n_ear_rem,
                "action_dhi": "STANDARD_P_FALLBACK",
                "action_rem": "STANDARD_P_FALLBACK",
                "activated": False,
                "reason": "INSUFFICIENT_EARLIER_FORWARD_DHI_SUPPORT",
            }
            continue

        d_xfast_on_dhi = float(
            np.mean(
                df_adv.loc[ear_dhi, "XFAST_2"].to_numpy(float)
                - df_adv.loc[ear_dhi, "STANDARD"].to_numpy(float)
            )
        )
        d_xfast_on_rem = (
            float(
                np.mean(
                    df_adv.loc[ear_rem, "XFAST_2"].to_numpy(float)
                    - df_adv.loc[ear_rem, "STANDARD"].to_numpy(float)
                )
            )
            if n_ear_rem > 0
            else 0.0
        )
        dhi_surrendered = d_xfast_on_dhi < 0.0
        rem_positive = d_xfast_on_rem > 0.0

        # Preserve standard X3 on D-HI if earlier forward folds show surrendered winners there;
        # apply Xfast on remainder if remainder had positive lift (or keep Xfast conditional contrast explicit).
        if dhi_surrendered and rem_positive:
            cond_activated_any = True
            use_xfast = te_mask & (~d_fwd_hi)
            cond_r_adv[use_xfast] = df_adv.loc[use_xfast, "XFAST_2"].to_numpy(float)
            cond_r_base[use_xfast] = df_base.loc[use_xfast, "XFAST_2"].to_numpy(float)
            act_dhi, act_rem = "STANDARD_PRESERVED_ON_DHI", "XFAST_2"
        elif dhi_surrendered and not rem_positive:
            # Xfast failed on BOTH D-HI and remainder in earlier fold -> P fallback
            act_dhi, act_rem = "STANDARD_P_FALLBACK", "STANDARD_P_FALLBACK"
        elif rem_positive:
            cond_activated_any = True
            cond_r_adv[te_mask] = df_adv.loc[te_mask, "XFAST_2"].to_numpy(float)
            cond_r_base[te_mask] = df_base.loc[te_mask, "XFAST_2"].to_numpy(float)
            act_dhi, act_rem = "XFAST_2", "XFAST_2"
        else:
            act_dhi, act_rem = "STANDARD_P_FALLBACK", "STANDARD_P_FALLBACK"

        cond_fold_decisions[fold_name] = {
            "earlier_dhi_filled_n": n_ear_dhi,
            "earlier_rem_filled_n": n_ear_rem,
            "earlier_xfast_delta_mean_r_on_dhi": d_xfast_on_dhi,
            "earlier_xfast_delta_mean_r_on_rem": d_xfast_on_rem,
            "dhi_surrendered_winners_earlier": dhi_surrendered,
            "rem_positive_earlier": rem_positive,
            "action_dhi": act_dhi,
            "action_rem": act_rem,
            "activated": act_rem == "XFAST_2",
        }

    df_adv["COND_DHI_XFAST"] = cond_r_adv
    df_base["COND_DHI_XFAST"] = cond_r_base
    df_adv["DIAG_PRESERVE_X3_ON_DHI"] = oracle_cond_adv

    # Direct conditional D-HI vs remainder attribution on forward window (2024-2026)
    fwd_df_adv = df_adv[df_adv["origin_ms"] >= FOLD_2024_START_MS].reset_index(drop=True)
    fwd_df_base = df_base[df_base["origin_ms"] >= FOLD_2024_START_MS].reset_index(drop=True)

    def _dhi_slice_table(df_w: pd.DataFrame, hi_col: str) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for label, mask in (
            ("D_HI", df_w[hi_col].to_numpy(bool)),
            ("REMAINDER", ~df_w[hi_col].to_numpy(bool)),
        ):
            sub = df_w[mask]
            sub_f = sub[sub["in_p_871"]]
            rp = sub["STANDARD"].to_numpy(float)
            rx = sub["XFAST_2"].to_numpy(float)
            rw = sub["XWAIT"].to_numpy(float)
            out[label] = {
                "n_opp": len(sub),
                "n_filled": len(sub_f),
                "p_sum_r": float(rp.sum()),
                "xfast_sum_r": float(rx.sum()),
                "xfast_delta_sum_r": float((rx - rp).sum()),
                "xfast_delta_mean_r_per_opp": float(np.mean(rx - rp)) if len(rp) else None,
                "xfast_delta_mean_r_per_fill": (
                    float(
                        np.mean(
                            sub_f["XFAST_2"].to_numpy(float) - sub_f["STANDARD"].to_numpy(float)
                        )
                    )
                    if len(sub_f)
                    else None
                ),
                "xwait_delta_sum_r": float((rw - rp).sum()),
                "xfast_tail_retention": top_decile_tail_retention(rp, rx),
            }
        # Interaction difference-of-differences: (Xfast - P | D_HI) - (Xfast - P | REMAINDER) per fill
        m_hi = out["D_HI"]["xfast_delta_mean_r_per_fill"]
        m_rm = out["REMAINDER"]["xfast_delta_mean_r_per_fill"]
        out["interaction_did_per_fill_dhi_minus_rem"] = (
            float(m_hi - m_rm) if (m_hi is not None and m_rm is not None) else None
        )
        return out

    dhi_interaction_forward_causal = _dhi_slice_table(fwd_df_adv, "d_fwd_hi")
    dhi_interaction_frozen_diag = _dhi_slice_table(df_adv, "d_frz_hi")

    # 4. Simultaneous moving-block bootstrap (14d & 28d, B=2000, seed=20261218) over selectable B2 contrasts
    b2_deltas_all: dict[str, np.ndarray] = {
        "Xfast_vs_P": df_adv["XFAST_2"].to_numpy(float) - df_adv["STANDARD"].to_numpy(float),
        "Xwait_vs_P": df_adv["XWAIT"].to_numpy(float) - df_adv["STANDARD"].to_numpy(float),
        "Xfast_1_noise_diag_vs_P": (
            df_adv["XFAST_1"].to_numpy(float) - df_adv["STANDARD"].to_numpy(float)
        ),
        "Xfast_2_minus_Xfast_1_diag": (
            df_adv["XFAST_2"].to_numpy(float) - df_adv["XFAST_1"].to_numpy(float)
        ),
    }
    selectable_b2_all = ["Xfast_vs_P", "Xwait_vs_P"]
    if cond_activated_any:
        b2_deltas_all["COND_DHI_XFAST_vs_P"] = df_adv["COND_DHI_XFAST"].to_numpy(float) - df_adv[
            "STANDARD"
        ].to_numpy(float)
        selectable_b2_all.append("COND_DHI_XFAST_vs_P")

    mbb_all_adv = evaluate_simultaneous_mbb(
        b2_deltas_all,
        oms_all,
        cal_start_ms=FOLD_2023_START_MS,
        cal_end_excl_ms=CAL_END_EXCL_MS,
        block_lengths=MBB_BLOCK_LENGTHS,
        n_resamples=MBB_RESAMPLES,
        seed=MBB_SEED,
        selectable_names=tuple(selectable_b2_all),
    )

    # Also compute forward-window (2024-2026) MBB for apples-to-apples comparison with B1 & conditional D-HI
    b2_deltas_fwd: dict[str, np.ndarray] = {
        "Xfast_vs_P": fwd_df_adv["XFAST_2"].to_numpy(float)
        - fwd_df_adv["STANDARD"].to_numpy(float),
        "Xwait_vs_P": fwd_df_adv["XWAIT"].to_numpy(float) - fwd_df_adv["STANDARD"].to_numpy(float),
        "COND_DHI_XFAST_vs_P": (
            fwd_df_adv["COND_DHI_XFAST"].to_numpy(float) - fwd_df_adv["STANDARD"].to_numpy(float)
        ),
        "DIAG_PRESERVE_X3_ON_DHI_vs_Xfast": (
            fwd_df_adv["DIAG_PRESERVE_X3_ON_DHI"].to_numpy(float)
            - fwd_df_adv["XFAST_2"].to_numpy(float)
        ),
    }
    mbb_fwd_adv = evaluate_simultaneous_mbb(
        b2_deltas_fwd,
        fwd_df_adv["origin_ms"].to_numpy(np.int64),
        cal_start_ms=FOLD_2024_START_MS,
        cal_end_excl_ms=CAL_END_EXCL_MS,
        block_lengths=MBB_BLOCK_LENGTHS,
        n_resamples=MBB_RESAMPLES,
        seed=MBB_SEED,
        selectable_names=("Xfast_vs_P", "Xwait_vs_P")
        + (("COND_DHI_XFAST_vs_P",) if cond_activated_any else ()),
    )

    # 5. Evaluate primary B2 families (Xfast, Xwait, plus COND_EXIT_DHI_XFAST if activated)
    b2_arm_reports: dict[str, Any] = {}
    b2_shortlist: list[str] = []

    def _capital_hour_summary(df_w: pd.DataFrame, col: str) -> dict[str, Any]:
        sum_r = float(df_w[col].sum())
        if f"{col}__hold_h" in df_w.columns:
            rh = float(
                np.sum(
                    df_w[f"{col}__comm_mod"].to_numpy(float)
                    * df_w[f"{col}__hold_h"].to_numpy(float)
                )
            )
            tot_h = float(df_w[f"{col}__hold_h"].sum())
        else:
            rh = None
            tot_h = None
        return {
            "sum_net_r_mod": sum_r,
            "mean_net_r_per_opp": sum_r / len(df_w) if len(df_w) else 0.0,
            "total_holding_hours": tot_h,
            "total_risk_unit_hours": rh,
            "net_r_per_risk_unit_hour": float(sum_r / rh) if (rh is not None and rh > 0) else None,
        }

    for fam_id, col_name, is_full_support in (
        ("Xfast", "XFAST_2", True),
        ("Xwait", "XWAIT", True),
    ):
        vs_p_adv = paired_slice_breakdowns(df_adv, col_name, "STANDARD", periods=ALL_PERIODS)
        vs_p_base = paired_slice_breakdowns(df_base, col_name, "STANDARD", periods=ALL_PERIODS)
        vs_p_fwd_adv = paired_slice_breakdowns(
            fwd_df_adv, col_name, "STANDARD", periods=FORWARD_PERIODS
        )
        decomp_adv = _decompose_exit_arm(
            all_keys, mapping_df, by_cost_mode[ADV]["STANDARD"], by_cost_mode[ADV][col_name]
        )
        decomp_base = _decompose_exit_arm(
            all_keys, mapping_df, by_cost_mode[BASE]["STANDARD"], by_cost_mode[BASE][col_name]
        )

        delta_adv = float(vs_p_adv["overall"]["delta_mean_r"] or 0.0)
        delta_base = float(vs_p_base["overall"]["delta_mean_r"] or 0.0)
        yrs_imp = int(vs_p_adv["periods_improved"])
        yrs_req = 3 if is_full_support else 2
        tail_ok = bool(vs_p_adv["top_decile_retention"]["passes_85pct"])
        base_agrees = delta_adv > 0.0 and delta_base > 0.0
        c14 = mbb_all_adv["14d"]["contrasts"][f"{fam_id}_vs_P"]
        c28 = mbb_all_adv["28d"]["contrasts"][f"{fam_id}_vs_P"]
        sim_robust = bool(c14["robust_positive_sim"] and c28["robust_positive_sim"])

        if delta_adv > 0.0 and base_agrees and yrs_imp >= yrs_req and tail_ok and sim_robust:
            verdict = "PROMOTE_ROBUST_DEV"
            b2_shortlist.append(fam_id)
        elif delta_adv > 0.0 and base_agrees and yrs_imp >= yrs_req and tail_ok:
            verdict = "INCONCLUSIVE_EXPLORATORY"
        else:
            verdict = "DROP"

        b2_arm_reports[fam_id] = {
            "family_id": fam_id,
            "mode_key": col_name,
            "verdict": verdict,
            "gates": {
                "adv_positive_vs_P": delta_adv > 0.0,
                "base_direction_agrees": base_agrees,
                "years_improved_pass": yrs_imp >= yrs_req,
                "years_improved": yrs_imp,
                "years_required": yrs_req,
                "top_decile_retention_ge_85pct": tail_ok,
                "sim_mbb_14d_28d_positive_vs_P": sim_robust,
            },
            "capital_hour_summary_adv": _capital_hour_summary(df_adv, col_name),
            "paired_vs_P_all_adv": vs_p_adv,
            "paired_vs_P_all_base": vs_p_base,
            "paired_vs_P_forward_adv": vs_p_fwd_adv,
            "decomposition_adv": decomp_adv,
            "decomposition_base": decomp_base,
            "mbb_14d_vs_P": c14,
            "mbb_28d_vs_P": c28,
        }
        ledger.log(
            event="b2_primary_exit_eval",
            stage="B2",
            family_id=fam_id,
            variant_id=f"B2_{fam_id}",
            charge_if_new_family=True,
            verdict=verdict,
            details={
                "adv_delta_sum_r": vs_p_adv["overall"]["delta_sum_r"],
                "adv_delta_mean_r": delta_adv,
                "base_delta_mean_r": delta_base,
                "avoided_loss_r": decomp_adv["avoided_loss_r"],
                "winners_surrendered_r": decomp_adv["winners_surrendered_r"],
                "false_exits": decomp_adv["false_exits_count"],
                "t14_vs_P": c14["t_stat"],
                "t28_vs_P": c28["t_stat"],
                "sim_ci95_14d_lo": c14["sim_ci95_lo"],
                "sim_ci95_28d_lo": c28["sim_ci95_lo"],
                "top_decile_retention": vs_p_adv["top_decile_retention"]["retention_ratio"],
                "gates": b2_arm_reports[fam_id]["gates"],
            },
        )

    # Noise diagnostic: XFAST_1 vs XFAST_2 (+0 trials)
    decomp_xf1_adv = _decompose_exit_arm(
        all_keys, mapping_df, by_cost_mode[ADV]["STANDARD"], by_cost_mode[ADV]["XFAST_1"]
    )
    noise_diag = {
        "note": "Noise diagnostic (+0 trials): 1-bar channel crossing (XFAST_1) vs 2-bar persistence (XFAST_2).",
        "XFAST_1_vs_P_all_adv": paired_slice_breakdowns(
            df_adv, "XFAST_1", "STANDARD", periods=ALL_PERIODS
        ),
        "XFAST_2_minus_XFAST_1_all_adv": paired_slice_breakdowns(
            df_adv, "XFAST_2", "XFAST_1", periods=ALL_PERIODS
        ),
        "XFAST_1_decomposition_adv": decomp_xf1_adv,
        "comparison_summary": {
            "xfast_1_changed_exits": decomp_xf1_adv["changed_exits_count"],
            "xfast_2_changed_exits": b2_arm_reports["Xfast"]["decomposition_adv"][
                "changed_exits_count"
            ],
            "xfast_1_false_exits": decomp_xf1_adv["false_exits_count"],
            "xfast_2_false_exits": b2_arm_reports["Xfast"]["decomposition_adv"][
                "false_exits_count"
            ],
            "xfast_1_false_exit_rate": decomp_xf1_adv["false_exit_rate_among_earlier"],
            "xfast_2_false_exit_rate": b2_arm_reports["Xfast"]["decomposition_adv"][
                "false_exit_rate_among_earlier"
            ],
            "xfast_1_net_delta_r": decomp_xf1_adv["total_decomposed_delta_r"],
            "xfast_2_net_delta_r": b2_arm_reports["Xfast"]["decomposition_adv"][
                "total_decomposed_delta_r"
            ],
        },
    }

    # Conditional exit family (COND_EXIT_DHI_XFAST): charge +1 ONLY if activated on >= 1 forward fold
    if cond_activated_any:
        cond_vs_p_adv = paired_slice_breakdowns(
            fwd_df_adv, "COND_DHI_XFAST", "STANDARD", periods=FORWARD_PERIODS
        )
        cond_vs_p_base = paired_slice_breakdowns(
            fwd_df_base, "COND_DHI_XFAST", "STANDARD", periods=FORWARD_PERIODS
        )
        cond_vs_xf_adv = paired_slice_breakdowns(
            fwd_df_adv, "COND_DHI_XFAST", "XFAST_2", periods=FORWARD_PERIODS
        )
        c14 = mbb_fwd_adv["14d"]["contrasts"]["COND_DHI_XFAST_vs_P"]
        c28 = mbb_fwd_adv["28d"]["contrasts"]["COND_DHI_XFAST_vs_P"]
        d_adv = float(cond_vs_p_adv["overall"]["delta_mean_r"] or 0.0)
        d_base = float(cond_vs_p_base["overall"]["delta_mean_r"] or 0.0)
        tail_ok = bool(cond_vs_p_adv["top_decile_retention"]["passes_85pct"])
        yrs_ok = int(cond_vs_p_adv["periods_improved"]) >= 2
        sim_ok = bool(c14["robust_positive_sim"] and c28["robust_positive_sim"])
        if d_adv > 0.0 and d_base > 0.0 and yrs_ok and tail_ok and sim_ok:
            cond_verdict = "PROMOTE_ROBUST_DEV"
            b2_shortlist.append("COND_EXIT_DHI_XFAST")
        elif d_adv > 0.0 and d_base > 0.0 and yrs_ok and tail_ok:
            cond_verdict = "INCONCLUSIVE_EXPLORATORY"
        else:
            cond_verdict = "DROP"
        cond_report = {
            "status": "ACTIVATED_AND_TESTED",
            "verdict": cond_verdict,
            "fold_decisions": cond_fold_decisions,
            "paired_vs_P_forward_adv": cond_vs_p_adv,
            "paired_vs_P_forward_base": cond_vs_p_base,
            "paired_vs_Xfast_forward_adv": cond_vs_xf_adv,
            "mbb_14d_vs_P_forward": c14,
            "mbb_28d_vs_P_forward": c28,
        }
        ledger.log(
            event="b2_conditional_exit_eval",
            stage="B2",
            family_id="COND_EXIT_DHI_XFAST",
            variant_id="B2_COND_DHI_XFAST",
            charge_if_new_family=True,
            verdict=cond_verdict,
            details={
                "fold_decisions": cond_fold_decisions,
                "adv_delta_sum_r": cond_vs_p_adv["overall"]["delta_sum_r"],
                "t14_vs_P": c14["t_stat"],
                "t28_vs_P": c28["t_stat"],
            },
        )
    else:
        cond_report = {
            "status": "SKIPPED_NO_POSITIVE_EARLIER_FOLD_SUPPORT",
            "verdict": "SKIPPED_P_FALLBACK",
            "fold_decisions": cond_fold_decisions,
        }
        ledger.log(
            event="b2_conditional_exit_skipped",
            stage="B2",
            family_id="COND_EXIT_DHI_XFAST",
            variant_id="B2_COND_DHI_XFAST",
            charge_if_new_family=False,
            verdict="SKIPPED_P_FALLBACK",
            details={"fold_decisions": cond_fold_decisions},
        )

    # Reconcile W1 452 valid 4H HOLD states & P's causal 4H HOLD vs EXIT states
    hold_exit_diag = _reconcile_w1_4h_hold_and_p_states(
        by_cost_mode[ADV]["STANDARD"],
        by_cost_mode[ADV]["XWAIT"],
        wave1_dir=wave1_dir,
    )

    report = {
        "schema": "r22.v22.b2.exit.v1",
        "contract": B2_MANIFEST_CONTRACT,
        "native_parity_vs_w2_p": native_parity_receipt,
        "p_baseline_capital_hour_adv": _capital_hour_summary(df_adv, "STANDARD"),
        "hold_and_exit_state_diagnostics": hold_exit_diag,
        "l2_exit_results": b2_arm_reports,
        "xfast_1_vs_2_noise_diagnostic": noise_diag,
        "d_hi_x_xfast_interaction": {
            "forward_causal_2024_2026": dhi_interaction_forward_causal,
            "frozen_diagnostic_only_all_years": dhi_interaction_frozen_diag,
            "preserve_x3_on_dhi_vs_xfast_mbb": {
                "14d": mbb_fwd_adv["14d"]["contrasts"]["DIAG_PRESERVE_X3_ON_DHI_vs_Xfast"],
                "28d": mbb_fwd_adv["28d"]["contrasts"]["DIAG_PRESERVE_X3_ON_DHI_vs_Xfast"],
            },
            "causal_fold_selected_policy": cond_report,
        },
        "simultaneous_mbb_all_adv": mbb_all_adv,
        "simultaneous_mbb_forward_adv": mbb_fwd_adv,
        "shortlist_for_stage4": b2_shortlist,
    }
    return report, peaks
