"""Independent controls. The historical simulator is loaded from its exact Git object."""

import itertools
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from types import ModuleType

BASE = "3e7e528e8c710dfb3eb674362b840b23e8624128"


def pinned(monkeypatch, ref=BASE):
    root = Path(__file__).resolve().parents[2]
    modules = []
    if ref != BASE:
        modules.extend(
            ("studio/engine", "studio.engine", n) for n in ("intervals", "ledger", "tape")
        )
    modules.extend(
        ("step4/lanes/common", "step4.lanes.oracle", n) for n in ("eval_harness", "l3_simulator")
    )
    for directory, package, name in modules:
        mod = ModuleType(f"quant_research.{package}.{name}")
        mod.__package__ = mod.__name__.rsplit(".", 1)[0]
        monkeypatch.setitem(sys.modules, mod.__name__, mod)
        source = subprocess.check_output(
            [
                "git",
                "show",
                f"{ref}:packages/quant_research/src/quant_research/{directory}/{name}.py",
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
