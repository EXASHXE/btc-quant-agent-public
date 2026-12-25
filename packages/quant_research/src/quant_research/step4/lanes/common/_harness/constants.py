"""Shared constants, dataclasses, and DEV-wall assertions for Step 4 harness."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

import numpy as np
import pandas as pd

from ....dev_loader import DEV_CUTOFF_MS, HoldoutBoundaryError

FIVE_MIN_MS: int = 300_000
HOUR_MS: int = 3_600_000
DAY_MS: int = 24 * HOUR_MS
WEEK_MS: int = 7 * DAY_MS
MAX_HOLD_MS: int = 504 * HOUR_MS  # 21 days
DEFAULT_COST_BP_PER_SIDE: float = 10.0
DISCOVERY_YEARS: tuple[int, ...] = (2022, 2023, 2024)

V2_BAR_FRAMES_MS: Mapping[str, int] = MappingProxyType(
    {
        "5m": 300_000,
        "15m": 900_000,
        "1h": 3_600_000,
        "4h": 14_400_000,
        "1d": 86_400_000,
    }
)
V2_FLOW_COLUMNS: tuple[str, ...] = (
    "volume",
    "quote_volume",
    "trade_count",
    "taker_buy_volume",
    "taker_buy_quote_volume",
    "taker_sell_volume",
    "taker_sell_quote_volume",
)
V2_MAX_FUNDING_MARK_AGE_MS: int = 300_000
V2_DEFAULT_JITTER_TOL_MS: int = 60_000
V2_BOUNDARY_SENSITIVITY_MS: tuple[int, ...] = (-100, 0, 100)
ASOF_MARK_PROXY_LABEL: str = "ASOF_MARK_PROXY"


@dataclass(frozen=True, slots=True)
class SimulationResult:
    """Output container for L2 single-asset and 2-leg RV simulations."""

    trades: pd.DataFrame
    metrics: dict[str, Any]
    equity_curve: pd.DataFrame


def _assert_strict_lt_wall_array(values: np.ndarray, *, label: str) -> None:
    if len(values) > 0 and bool(np.any(values >= DEV_CUTOFF_MS)):
        bad = int(np.max(values))
        raise HoldoutBoundaryError(
            f"Wall violation in {label}: {bad} >= DEV_CUTOFF_MS={DEV_CUTOFF_MS}"
        )


__all__ = [
    "ASOF_MARK_PROXY_LABEL",
    "DAY_MS",
    "DEFAULT_COST_BP_PER_SIDE",
    "DISCOVERY_YEARS",
    "FIVE_MIN_MS",
    "HOUR_MS",
    "MAX_HOLD_MS",
    "V2_BAR_FRAMES_MS",
    "V2_BOUNDARY_SENSITIVITY_MS",
    "V2_DEFAULT_JITTER_TOL_MS",
    "V2_FLOW_COLUMNS",
    "V2_MAX_FUNDING_MARK_AGE_MS",
    "WEEK_MS",
    "SimulationResult",
    "_assert_strict_lt_wall_array",
]
