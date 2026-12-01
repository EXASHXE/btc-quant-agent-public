"""Offline-only personal market decision support."""

# Exercise the shipped B2 V1 kernel with the accepted legacy adapter and fixtures.
import sys

from quant_core import engine_v1 as engine, journal, model, risk_v1 as risk
from quant_core import strategy_v1 as strategy

for name in ("model", "strategy", "risk", "engine", "journal"):
    sys.modules[f"{__name__}.{name}"] = globals()[name]
