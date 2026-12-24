"""Unified strictly causal position/exit contract and composable exit overlays.

Does NOT modify legacy simulation loops in batch1_abc.py, swarm_r1.py, swarm_r2.py,
or swarm_r2b.py; provides an explicit, side-effect-free contract for new research plugins.

Exit Clock & Untradable-Row Semantics (Astra P2.3 Unified Contract)
-------------------------------------------------------------------
1. Clock Modes (``ExitClockMode``):
   - ``BAR_COUNT`` (legacy R2 ``simulate_r2_directional`` semantics): expiry compares
     ``snapshot.bars_held >= limit`` using discrete panel rows.
   - ``ELAPSED_MS`` (legacy R2-B ``_simulate_fixed_leg_state_machine`` semantics):
     expiry compares wall-clock ``snapshot.elapsed_ms >= limit_ms`` (requires finite
     non-negative ``snapshot.elapsed_ms``; fails closed with ``ValueError`` if absent).
2. Untradable-Row Policy (``UntradableRowPolicy``):
   - ``COUNT_AND_DEFER``: untradable rows advance bar count / wall-clock elapsed time
     while holding the position. When an exit triggers on an untradable row, rules
     return ``ExitAction.HOLD`` with ``pending_exit=True``; the first subsequent
     ``exit_tradable=True`` row flushes ``ExitAction.EXIT`` (``pending_exit_flush``).
   - ``FREEZE_CLOCK`` (``BAR_COUNT`` only): untradable rows do not increment
     ``bars_held`` and defer exit evaluation until ``exit_tradable=True``.
3. Target Intent vs Confirmed Fill & Warmed-Signal Resets:
   - An ``ExitDecision(action=ExitAction.EXIT)`` is a causal *target-flat intent*,
     never a confirmed venue fill; rejected orders retry hourly via the replay engine's
     ``retry_clock_ms = HOUR_MS``.
   - Windowed resets that precompute targets over a warmed panel before passing
     ``start_ms`` to ``AbcWeightPolicy`` represent separate accounts with warmed
     signals (never zero-history cold starts).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol, runtime_checkable

EPS: float = 1e-12


class ExitClockMode(str, Enum):
    """Explicit time-stop clock semantics."""

    BAR_COUNT = "BAR_COUNT"
    ELAPSED_MS = "ELAPSED_MS"


class UntradableRowPolicy(str, Enum):
    """Explicit untradable-row clock advancement and deferred-exit semantics."""

    COUNT_AND_DEFER = "COUNT_AND_DEFER"
    FREEZE_CLOCK = "FREEZE_CLOCK"


class ExitAction(str, Enum):
    """Canonical exit overlay decision actions ordered by precedence."""

    HOLD = "HOLD"
    LET_RUN = "LET_RUN"
    PROTECT = "PROTECT"
    TRIM = "TRIM"
    EXIT = "EXIT"


_ACTION_PRIORITY: dict[ExitAction, int] = {
    ExitAction.HOLD: 0,
    ExitAction.LET_RUN: 1,
    ExitAction.PROTECT: 2,
    ExitAction.TRIM: 3,
    ExitAction.EXIT: 4,
}


@dataclass(frozen=True)
class ExitClockState:
    """Immutable causal exit clock state supporting BAR_COUNT and ELAPSED_MS."""

    entry_ms: int
    bars_held: int = 0
    elapsed_ms: int = 0
    pending_exit: bool = False

    def __post_init__(self) -> None:
        for name, val in (
            ("entry_ms", self.entry_ms),
            ("bars_held", self.bars_held),
            ("elapsed_ms", self.elapsed_ms),
        ):
            if type(val) is not int or val < 0:
                raise ValueError(f"{name} must be a non-negative int, got {val!r}")
        if type(self.pending_exit) is not bool:
            raise ValueError(f"pending_exit must be bool, got {self.pending_exit!r}")

    def advance(
        self,
        current_ms: int,
        *,
        exit_tradable: bool = True,
        untradable_policy: UntradableRowPolicy = UntradableRowPolicy.COUNT_AND_DEFER,
    ) -> ExitClockState:
        """Advance clock to current_ms under the declared untradable-row policy."""
        if not isinstance(untradable_policy, UntradableRowPolicy):
            raise TypeError(
                f"untradable_policy must be UntradableRowPolicy, got {untradable_policy!r}"
            )
        if type(current_ms) is not int or current_ms < self.entry_ms:
            raise ValueError(
                f"current_ms ({current_ms!r}) must be an int >= entry_ms ({self.entry_ms})"
            )
        next_elapsed = current_ms - self.entry_ms
        if next_elapsed < self.elapsed_ms:
            raise ValueError(
                f"non-monotonic exit clock: {next_elapsed} < {self.elapsed_ms}"
            )
        if exit_tradable or untradable_policy == UntradableRowPolicy.COUNT_AND_DEFER:
            next_bars = self.bars_held + 1
        else:
            next_bars = self.bars_held
        return ExitClockState(
            entry_ms=self.entry_ms,
            bars_held=next_bars,
            elapsed_ms=next_elapsed,
            pending_exit=self.pending_exit,
        )


@dataclass(frozen=True)
class PositionSnapshot:
    """Strictly causal as-of snapshot of an open position at decision bar t."""

    symbol: str
    side: int
    entry_price: float
    current_price: float
    best_price: float
    bars_held: int
    daily_vol: float
    exit_tradable: bool = True
    mfe_armed: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)
    elapsed_ms: int | None = None
    pending_exit: bool = False

    def __post_init__(self) -> None:
        if self.side not in (-1, 1):
            raise ValueError(f"side must be -1 or 1, got {self.side!r}")
        for name, val in (
            ("entry_price", self.entry_price),
            ("current_price", self.current_price),
            ("best_price", self.best_price),
        ):
            if not math.isfinite(val) or val <= 0.0:
                raise ValueError(f"{name} must be finite and positive, got {val!r}")
        if not math.isfinite(self.daily_vol) or self.daily_vol < 0.0:
            raise ValueError(f"daily_vol must be finite and non-negative, got {self.daily_vol!r}")
        if type(self.bars_held) is not int or self.bars_held < 0:
            raise ValueError(f"bars_held must be a non-negative int, got {self.bars_held!r}")
        if self.elapsed_ms is not None and (type(self.elapsed_ms) is not int or self.elapsed_ms < 0):
            raise ValueError(f"elapsed_ms must be a non-negative int, got {self.elapsed_ms!r}")
        if type(self.pending_exit) is not bool:
            raise ValueError(f"pending_exit must be bool, got {self.pending_exit!r}")

    @property
    def mfe(self) -> float:
        """Maximum favorable excursion from entry_price up to and including current bar."""
        if self.side == 1:
            return max(
                0.0,
                (max(self.best_price, self.current_price) - self.entry_price)
                / max(self.entry_price, EPS),
            )
        return max(
            0.0,
            (self.entry_price - min(self.best_price, self.current_price))
            / max(self.entry_price, EPS),
        )

    @property
    def drawdown_from_best(self) -> float:
        """Adverse pullback fraction from causal favorable extreme."""
        if self.side == 1:
            best = max(self.best_price, self.current_price)
            return max(0.0, (best - self.current_price) / max(best, EPS))
        best = min(self.best_price, self.current_price)
        return max(0.0, (self.current_price - best) / max(best, EPS))


@dataclass(frozen=True)
class ExitDecision:
    """Output of an ExitRule or composed overlay evaluation (target intent, not venue fill)."""

    action: ExitAction
    reason: str = ""
    trim_fraction: float | None = None
    stop_price: float | None = None
    block_same_bar_reentry: bool = False
    mfe_armed: bool = False
    pending_exit: bool = False
    clock_mode: ExitClockMode | None = None


@runtime_checkable
class ExitRule(Protocol):
    """Protocol for stateless, strictly causal exit overlay rules."""

    def evaluate(self, snapshot: PositionSnapshot) -> ExitDecision: ...


def _stop_price(snapshot: PositionSnapshot, trail_vol: float, min_vol: float) -> float:
    d_vol = max(snapshot.daily_vol, min_vol)
    if snapshot.side == 1:
        best = max(snapshot.best_price, snapshot.current_price)
        return best * (1.0 - trail_vol * d_vol)
    best = min(snapshot.best_price, snapshot.current_price)
    return best * (1.0 + trail_vol * d_vol)


@dataclass(frozen=True)
class LetRunExit:
    """Marks winning positions as LET_RUN once MFE exceeds min_mfe_vol * daily_vol."""

    min_mfe_vol: float = 1.0
    min_vol: float = 0.005

    def evaluate(self, snapshot: PositionSnapshot) -> ExitDecision:
        if not snapshot.exit_tradable:
            return ExitDecision(
                ExitAction.HOLD,
                reason="untradable",
                mfe_armed=snapshot.mfe_armed,
                pending_exit=snapshot.pending_exit,
            )
        d_vol = max(snapshot.daily_vol, self.min_vol)
        if snapshot.mfe >= self.min_mfe_vol * d_vol:
            return ExitDecision(
                ExitAction.LET_RUN, reason="mfe_let_run", mfe_armed=snapshot.mfe_armed
            )
        return ExitDecision(
            ExitAction.HOLD, reason="below_let_run_mfe", mfe_armed=snapshot.mfe_armed
        )


@dataclass(frozen=True)
class TimeStopExit:
    """Fixed holding-period exit enforcing explicit BAR_COUNT or ELAPSED_MS clock semantics."""

    max_hold_bars: int | None = None
    short_max_hold_bars: int | None = None
    block_same_bar_reentry: bool = False
    clock_mode: ExitClockMode = ExitClockMode.BAR_COUNT
    max_hold_ms: int | None = None
    short_max_hold_ms: int | None = None
    untradable_policy: UntradableRowPolicy = UntradableRowPolicy.COUNT_AND_DEFER

    def __post_init__(self) -> None:
        if not isinstance(self.clock_mode, ExitClockMode):
            raise TypeError(f"clock_mode must be ExitClockMode, got {self.clock_mode!r}")
        if not isinstance(self.untradable_policy, UntradableRowPolicy):
            raise TypeError(
                f"untradable_policy must be UntradableRowPolicy, got {self.untradable_policy!r}"
            )
        if self.clock_mode == ExitClockMode.BAR_COUNT:
            if type(self.max_hold_bars) is not int or self.max_hold_bars <= 0:
                raise ValueError(
                    f"BAR_COUNT mode requires positive int max_hold_bars, got {self.max_hold_bars!r}"
                )
            if self.short_max_hold_bars is not None and (
                type(self.short_max_hold_bars) is not int or self.short_max_hold_bars <= 0
            ):
                raise ValueError(
                    f"short_max_hold_bars must be a positive int, got {self.short_max_hold_bars!r}"
                )
            if self.max_hold_ms is not None or self.short_max_hold_ms is not None:
                raise ValueError(
                    "BAR_COUNT mode does not accept max_hold_ms / short_max_hold_ms; "
                    "set clock_mode=ExitClockMode.ELAPSED_MS"
                )
        else:
            if type(self.max_hold_ms) is not int or self.max_hold_ms <= 0:
                raise ValueError(
                    f"ELAPSED_MS mode requires positive int max_hold_ms, got {self.max_hold_ms!r}"
                )
            if self.short_max_hold_ms is not None and (
                type(self.short_max_hold_ms) is not int or self.short_max_hold_ms <= 0
            ):
                raise ValueError(
                    f"short_max_hold_ms must be a positive int, got {self.short_max_hold_ms!r}"
                )
            if self.max_hold_bars is not None or self.short_max_hold_bars is not None:
                raise ValueError(
                    "ELAPSED_MS mode does not accept max_hold_bars / short_max_hold_bars; "
                    "set clock_mode=ExitClockMode.BAR_COUNT"
                )
            if self.untradable_policy == UntradableRowPolicy.FREEZE_CLOCK:
                raise ValueError(
                    "ELAPSED_MS wall-clock mode is incompatible with UntradableRowPolicy.FREEZE_CLOCK"
                )

    def advance_clock(
        self,
        clock: ExitClockState,
        current_ms: int,
        *,
        exit_tradable: bool = True,
    ) -> ExitClockState:
        """Advance clock using this rule's bound untradable_policy."""
        return clock.advance(
            current_ms,
            exit_tradable=exit_tradable,
            untradable_policy=self.untradable_policy,
        )

    def evaluate(self, snapshot: PositionSnapshot) -> ExitDecision:
        if self.clock_mode == ExitClockMode.BAR_COUNT:
            assert self.max_hold_bars is not None
            limit = (
                self.short_max_hold_bars
                if (snapshot.side == -1 and self.short_max_hold_bars is not None)
                else self.max_hold_bars
            )
            expired = snapshot.bars_held >= limit
        else:
            assert self.max_hold_ms is not None
            if snapshot.elapsed_ms is None:
                raise ValueError(
                    "TimeStopExit(clock_mode=ELAPSED_MS) requires snapshot.elapsed_ms"
                )
            limit_ms = (
                self.short_max_hold_ms
                if (snapshot.side == -1 and self.short_max_hold_ms is not None)
                else self.max_hold_ms
            )
            expired = snapshot.elapsed_ms >= limit_ms

        if not snapshot.exit_tradable:
            deferred = snapshot.pending_exit or expired
            return ExitDecision(
                ExitAction.HOLD,
                reason="untradable_deferred_exit" if deferred else "untradable",
                mfe_armed=snapshot.mfe_armed,
                pending_exit=deferred,
                clock_mode=self.clock_mode,
            )

        if snapshot.pending_exit:
            return ExitDecision(
                ExitAction.EXIT,
                reason="pending_exit_flush",
                block_same_bar_reentry=self.block_same_bar_reentry,
                mfe_armed=snapshot.mfe_armed,
                pending_exit=False,
                clock_mode=self.clock_mode,
            )

        if expired:
            return ExitDecision(
                ExitAction.EXIT,
                reason="time_stop",
                block_same_bar_reentry=self.block_same_bar_reentry,
                mfe_armed=snapshot.mfe_armed,
                pending_exit=False,
                clock_mode=self.clock_mode,
            )
        return ExitDecision(
            ExitAction.HOLD,
            reason="within_time_stop",
            mfe_armed=snapshot.mfe_armed,
            pending_exit=False,
            clock_mode=self.clock_mode,
        )


@dataclass(frozen=True)
class MfeRatchetStop:
    """MFE-armed trailing volatility ratchet stop (tightens trail after favorable excursion)."""

    mfe_arm_vol: float
    lock_trail_vol: float
    base_trail_vol: float | None = None
    min_vol: float = 0.005
    block_same_bar_reentry: bool = False

    def evaluate(self, snapshot: PositionSnapshot) -> ExitDecision:
        if not snapshot.exit_tradable:
            return ExitDecision(
                ExitAction.HOLD,
                reason="untradable",
                mfe_armed=snapshot.mfe_armed,
                pending_exit=snapshot.pending_exit,
            )
        d_vol = max(snapshot.daily_vol, self.min_vol)
        armed = snapshot.mfe_armed or (snapshot.mfe >= self.mfe_arm_vol * d_vol)
        if armed:
            eff_tr = (
                min(self.base_trail_vol, self.lock_trail_vol)
                if self.base_trail_vol is not None
                else self.lock_trail_vol
            )
        else:
            eff_tr = self.base_trail_vol
        if eff_tr is None:
            return ExitDecision(ExitAction.HOLD, reason="mfe_unarmed", mfe_armed=False)
        stop = _stop_price(snapshot, eff_tr, self.min_vol)
        if snapshot.drawdown_from_best >= eff_tr * d_vol:
            return ExitDecision(
                ExitAction.EXIT,
                reason="mfe_ratchet_stop" if armed else "base_vol_trail",
                stop_price=stop,
                block_same_bar_reentry=self.block_same_bar_reentry,
                mfe_armed=armed,
            )
        return ExitDecision(
            ExitAction.PROTECT if armed else ExitAction.HOLD,
            reason="mfe_ratchet_armed" if armed else "base_vol_trail_open",
            stop_price=stop,
            mfe_armed=armed,
        )


@dataclass(frozen=True)
class VolTrailStop:
    """Constant volatility-scaled trailing stop from causal favorable extreme."""

    trail_vol: float
    short_trail_vol: float | None = None
    min_vol: float = 0.005
    block_same_bar_reentry: bool = False

    def evaluate(self, snapshot: PositionSnapshot) -> ExitDecision:
        if not snapshot.exit_tradable:
            return ExitDecision(
                ExitAction.HOLD,
                reason="untradable",
                mfe_armed=snapshot.mfe_armed,
                pending_exit=snapshot.pending_exit,
            )
        eff_tr = (
            self.short_trail_vol
            if (snapshot.side == -1 and self.short_trail_vol is not None)
            else self.trail_vol
        )
        d_vol = max(snapshot.daily_vol, self.min_vol)
        stop = _stop_price(snapshot, eff_tr, self.min_vol)
        if snapshot.drawdown_from_best >= eff_tr * d_vol:
            return ExitDecision(
                ExitAction.EXIT,
                reason="vol_trail_stop",
                stop_price=stop,
                block_same_bar_reentry=self.block_same_bar_reentry,
            )
        return ExitDecision(ExitAction.HOLD, reason="vol_trail_open", stop_price=stop)


def compose_exit_overlays(
    overlays: Sequence[ExitRule],
    snapshot: PositionSnapshot,
) -> ExitDecision:
    """Evaluate causal exit overlays and combine via EXIT > TRIM > PROTECT > LET_RUN > HOLD.

    Enforces untradable-row safety fail-closed: when ``snapshot.exit_tradable`` is False,
    any EXIT decision is converted into a deferred HOLD with ``pending_exit=True``, and
    the first subsequent ``exit_tradable=True`` evaluation flushes ``ExitAction.EXIT``.
    """
    if not overlays:
        if not snapshot.exit_tradable:
            return ExitDecision(
                ExitAction.HOLD,
                reason="untradable_deferred_exit" if snapshot.pending_exit else "untradable",
                mfe_armed=snapshot.mfe_armed,
                pending_exit=snapshot.pending_exit,
            )
        if snapshot.pending_exit:
            return ExitDecision(
                ExitAction.EXIT,
                reason="pending_exit_flush",
                mfe_armed=snapshot.mfe_armed,
                pending_exit=False,
            )
        return ExitDecision(ExitAction.HOLD, reason="no_overlays", mfe_armed=snapshot.mfe_armed)

    decisions = [rule.evaluate(snapshot) for rule in overlays]
    mfe_armed = snapshot.mfe_armed or any(d.mfe_armed for d in decisions)
    clock_modes = [d.clock_mode for d in decisions if d.clock_mode is not None]
    eff_clock = clock_modes[0] if len(set(clock_modes)) == 1 else None

    if not snapshot.exit_tradable:
        deferred = (
            snapshot.pending_exit
            or any(d.pending_exit for d in decisions)
            or any(d.action == ExitAction.EXIT for d in decisions)
        )
        return ExitDecision(
            ExitAction.HOLD,
            reason="untradable_deferred_exit" if deferred else "untradable",
            mfe_armed=mfe_armed,
            pending_exit=deferred,
            clock_mode=eff_clock,
        )

    winner = max(decisions, key=lambda d: _ACTION_PRIORITY[d.action])
    if snapshot.pending_exit and winner.action != ExitAction.EXIT:
        return ExitDecision(
            ExitAction.EXIT,
            reason="pending_exit_flush",
            block_same_bar_reentry=any(d.block_same_bar_reentry for d in decisions),
            mfe_armed=mfe_armed,
            pending_exit=False,
            clock_mode=eff_clock,
        )

    block_reentry = any(d.block_same_bar_reentry for d in decisions if d.action == ExitAction.EXIT)
    stops = [
        d.stop_price
        for d in decisions
        if d.stop_price is not None and math.isfinite(d.stop_price)
    ]
    tight_stop = (max(stops) if snapshot.side == 1 else min(stops)) if stops else None
    reasons = [d.reason for d in decisions if d.action == winner.action and d.reason]
    trim_fraction = None
    if winner.action == ExitAction.TRIM:
        trims = [
            d.trim_fraction
            for d in decisions
            if d.action == ExitAction.TRIM and d.trim_fraction is not None
        ]
        trim_fraction = min(1.0, max(0.0, max(trims))) if trims else winner.trim_fraction
    return ExitDecision(
        action=winner.action,
        reason=";".join(reasons),
        trim_fraction=trim_fraction,
        stop_price=tight_stop,
        block_same_bar_reentry=block_reentry,
        mfe_armed=mfe_armed,
        pending_exit=False,
        clock_mode=eff_clock,
    )


__all__ = [
    "ExitAction",
    "ExitClockMode",
    "ExitClockState",
    "ExitDecision",
    "ExitRule",
    "LetRunExit",
    "MfeRatchetStop",
    "PositionSnapshot",
    "TimeStopExit",
    "UntradableRowPolicy",
    "VolTrailStop",
    "compose_exit_overlays",
]
