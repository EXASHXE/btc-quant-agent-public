"""Shared synthetic test path wiring for INFRA-2.0 offline test suites."""

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
for candidate in (
    REPO / "apps/quant_api/src",
    REPO / "packages/quant_core/src",
    REPO / "packages/quant_transport/src",
    REPO / "packages/quant_runtime/src",
    REPO / "packages/quant_agent_bridge/src",
):
    text = str(candidate)
    if text not in sys.path:
        sys.path.insert(0, text)
