"""Unified strictly causal position/exit contract and composable exit overlays.

Does NOT modify legacy simulation loops in batch1_abc.py, swarm_r1.py, swarm_r2.py,
or swarm_r2b.py; provides an explicit, side-effect-free contract for new research plugins.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol, runtime_checkable

EPS: float = 1e-12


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
        if self.bars_held < 0:
            raise ValueError(f"bars_held must be non-negative, got {self.bars_held!r}")

    @property
    def mfe(self) -> float:
        """Maximum favorable excursion from entry_price up to and including current bar."""
        if self.side == 1:
            return max(0.0, (max(self.best_price, self.current_price) - self.entry_price) / max(self.entry_price, EPS))
        return max(0.0, (self.entry_price - min(self.best_price, self.current_price)) / max(self.entry_price, EPS))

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
    """Output of an ExitRule or composed overlay evaluation."""

    action: ExitAction
    reason: str = ""
    trim_fraction: float | None = None
    stop_price: float | None = None
    block_same_bar_reentry: bool = False
    mfe_armed: bool = False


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
            return ExitDecision(ExitAction.HOLD, reason="untradable")
        d_vol = max(snapshot.daily_vol, self.min_vol)
        if snapshot.mfe >= self.min_mfe_vol * d_vol:
            return ExitDecision(ExitAction.LET_RUN, reason="mfe_let_run", mfe_armed=snapshot.mfe_armed)
        return ExitDecision(ExitAction.HOLD, reason="below_let_run_mfe", mfe_armed=snapshot.mfe_armed)


@dataclass(frozen=True)
class TimeStopExit:
    """Fixed holding-period exit supporting optional asymmetric short duration."""

    max_hold_bars: int
    short_max_hold_bars: int | None = None
    block_same_bar_reentry: bool = False

    def evaluate(self, snapshot: PositionSnapshot) -> ExitDecision:
        if not snapshot.exit_tradable:
            return ExitDecision(ExitAction.HOLD, reason="untradable")
        limit = (
            self.short_max_hold_bars
            if (snapshot.side == -1 and self.short_max_hold_bars is not None)
            else self.max_hold_bars
        )
        if snapshot.bars_held >= limit:
            return ExitDecision(
                ExitAction.EXIT,
                reason="time_stop",
                block_same_bar_reentry=self.block_same_bar_reentry,
            )
        return ExitDecision(ExitAction.HOLD, reason="within_time_stop")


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
            return ExitDecision(ExitAction.HOLD, reason="untradable", mfe_armed=snapshot.mfe_armed)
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
            return ExitDecision(ExitAction.HOLD, reason="untradable")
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
    """Evaluate causal exit overlays and combine via EXIT > TRIM > PROTECT > LET_RUN > HOLD."""
    if not overlays:
        return ExitDecision(ExitAction.HOLD, reason="no_overlays", mfe_armed=snapshot.mfe_armed)
    decisions = [rule.evaluate(snapshot) for rule in overlays]
    winner = max(decisions, key=lambda d: _ACTION_PRIORITY[d.action])
    mfe_armed = snapshot.mfe_armed or any(d.mfe_armed for d in decisions)
    block_reentry = any(d.block_same_bar_reentry for d in decisions if d.action == ExitAction.EXIT)
    stops = [d.stop_price for d in decisions if d.stop_price is not None and math.isfinite(d.stop_price)]
    tight_stop = (max(stops) if snapshot.side == 1 else min(stops)) if stops else None
    reasons = [d.reason for d in decisions if d.action == winner.action and d.reason]
    trim_fraction = None
    if winner.action == ExitAction.TRIM:
        trims = [d.trim_fraction for d in decisions if d.action == ExitAction.TRIM and d.trim_fraction is not None]
        trim_fraction = min(1.0, max(0.0, max(trims))) if trims else winner.trim_fraction
    return ExitDecision(
        action=winner.action,
        reason=";".join(reasons),
        trim_fraction=trim_fraction,
        stop_price=tight_stop,
        block_same_bar_reentry=block_reentry,
        mfe_armed=mfe_armed,
    )


__all__ = [
    "ExitAction",
    "ExitDecision",
    "ExitRule",
    "LetRunExit",
    "MfeRatchetStop",
    "PositionSnapshot",
    "TimeStopExit",
    "VolTrailStop",
    "compose_exit_overlays",
]
