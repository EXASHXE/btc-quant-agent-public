"""Pure offline MarketContextV1 (S6.1) factor computation package.

Strictly Python 3.11+ stdlib only. Zero I/O, zero network, zero wall clock,
zero runtime dependency on quant_research, quant_transport, quant_agent_bridge,
rolling_cache, or Baseline B2 strategy/risk/engine modules.
"""

from __future__ import annotations

from .context import build_market_context
from .contracts import (
    ALGORITHM_VERSION,
    COMPRESSION_PROXY_ID,
    COMPRESSION_STAGE7_DISTINCTION,
    SCHEMA_VERSION,
    VP_VERSION,
    FundingPoint,
    MarketContextV1,
    OhlcvBar,
    OiPoint,
    VpResult,
)
from .volume_profile import RollingVpAccumulator, compute_rolling_vp, vp_bin_width

__all__ = [
    "ALGORITHM_VERSION",
    "COMPRESSION_PROXY_ID",
    "COMPRESSION_STAGE7_DISTINCTION",
    "SCHEMA_VERSION",
    "VP_VERSION",
    "FundingPoint",
    "MarketContextV1",
    "OhlcvBar",
    "OiPoint",
    "RollingVpAccumulator",
    "VpResult",
    "build_market_context",
    "compute_rolling_vp",
    "vp_bin_width",
]
