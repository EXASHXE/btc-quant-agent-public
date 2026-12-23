"""Compare every public output of the accepted physics witnesses against R2."""

import dataclasses
import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "packages/quant_research/src"))
from quant_research.step4.lanes.common import l3_simulator as current

BASE = "3e7e528e8c710dfb3eb674362b840b23e8624128"


def compare(left, right):
    if dataclasses.is_dataclass(left):
        for f in dataclasses.fields(left):
            compare(getattr(left, f.name), getattr(right, f.name))
    elif isinstance(left, pd.DataFrame):
        pd.testing.assert_frame_equal(left, right, check_exact=True)
    elif isinstance(left, (list, tuple)):
        for a, b in zip(left, right, strict=True):
            compare(a, b)
    elif isinstance(left, dict):
        assert left.keys() == right.keys()
        for key in left:
            compare(left[key], right[key])
    elif isinstance(left, float):
        assert left == pytest.approx(right, rel=0, abs=1e-11, nan_ok=True)
    else:
        assert left == right


def test_physics_witness_parity(monkeypatch):
    source = Path(current.__file__).relative_to(ROOT)
    result = subprocess.run(
        ["git", "show", f"{BASE}:{source.as_posix()}"], cwd=ROOT, capture_output=True, check=False
    )
    if result.returncode:
        pytest.skip("R2 history absent from checkout")
    old = ModuleType(current.__package__ + ".r2")
    old.__package__ = current.__package__
    monkeypatch.setitem(sys.modules, old.__name__, old)
    exec(compile(result.stdout, "r2", "exec"), old.__dict__)  # noqa: S102 - pinned git object
    spec = importlib.util.spec_from_file_location(
        "witness", ROOT / "tests/step4/test_step42_v2_physics_witnesses.py"
    )
    witness = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(witness)

    def run(engine, fn):
        records = []

        def capture(method):
            def call(*args, **kw):
                out = method(*args, **kw)
                records.append(out)
                return out

            return call

        for name in (
            "simulate_v2_replay",
            "run_dual_account_replay",
            "run_attribution_bridge_replay",
        ):
            monkeypatch.setattr(witness, name, capture(getattr(engine, name)))
        fn()
        return records

    count = 0
    for name, fn in vars(witness).items():
        if name.startswith("test_"):
            expected = run(old, fn)
            compare(expected, run(current, fn))
            count += len(expected)
    assert count > 20
