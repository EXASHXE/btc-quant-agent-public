"""Declarative schedules. Fixed horizons can be set with dataclasses.replace."""

from ..._common import DAY, D
from ...exit_contract import SWING_SHORT_STAGED_EXIT_V1, TargetStage
from ..contracts import ExitSpec


def _fixed(name, multiple):
    return ExitSpec(name, DAY, (TargetStage("TP1", D(multiple), D(1)),))


FIXED_REVERSION = _fixed("FIXED_REVERSION", "1.25")
FIXED_UNWIND = _fixed("FIXED_UNWIND", "1.5")
FIXED_BASIS = _fixed("FIXED_BASIS", "1.5")
FIXED_RESIDUAL = _fixed("FIXED_RESIDUAL", "1.75")
EXIT_A_FIXED_TB_24H = _fixed("EXIT_A_FIXED_TB_24H", "2")
_trend = SWING_SHORT_STAGED_EXIT_V1
STAGED_TREND = ExitSpec(
    "STAGED_TREND", _trend.max_hold_ms, _trend.targets, D("0.2"), "TP1", _trend.trail
)
