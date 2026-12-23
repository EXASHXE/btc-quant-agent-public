"""Independent controls. The historical simulator is loaded from its exact Git object."""

import itertools
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from types import ModuleType

BASE = "3e7e528e8c710dfb3eb674362b840b23e8624128"


def pinned(monkeypatch):
    root = Path(__file__).resolve().parents[2]
    prefix = "quant_research.step4.lanes.oracle"
    for name in ("eval_harness", "l3_simulator"):
        mod = ModuleType(prefix + "." + name)
        mod.__package__ = prefix
        monkeypatch.setitem(sys.modules, mod.__name__, mod)
        source = subprocess.check_output(
            [
                "git",
                "show",
                f"{BASE}:packages/quant_research/src/quant_research/step4/lanes/common/{name}.py",
            ],
            cwd=root,
        )
        exec(compile(source, name + ".py", "exec"), mod.__dict__)  # noqa: S102
    return mod


def half(q, step, minimum, price):
    retained = int(Decimal(q) / 2 / Decimal(step)) * Decimal(step)
    return float(retained) if abs(retained) * price >= minimum else 0.0


def missing(hours, cadence):
    return [a + cadence for a, b in itertools.pairwise(hours) if b - a > cadence]


def spells(fills):
    units = 0
    start = None
    for t, delta in fills:
        if units == 0 and delta:
            start = t
        units += delta
        if units == 0:
            start = None
    return units, start
