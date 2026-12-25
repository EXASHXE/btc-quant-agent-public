"""Synthetic stores with the pinned Core/compatibility schema; never production paths."""

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "apps/quant_api/src"))
for package in ("quant_core", "quant_transport", "quant_runtime", "quant_agent_bridge"):
    sys.path.insert(0, str(REPO / "packages" / package / "src"))
