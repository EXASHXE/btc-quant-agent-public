"""Internal submodules for ABI-V4 portfolio parity verification."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

if importlib.util.find_spec("quant_core") is None:
    _core_src = Path(__file__).resolve().parents[6] / "quant_core" / "src"
    if _core_src.is_dir() and str(_core_src) not in sys.path:
        sys.path.insert(0, str(_core_src))
