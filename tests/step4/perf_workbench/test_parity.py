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


@pytest.fixture
def baseline(monkeypatch):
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

    return old, witness


def test_physics_witness_parity(monkeypatch, baseline):
    old, witness = baseline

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


@pytest.mark.parametrize("shift", [-100, 100])
def test_shifted_boundary_tail(baseline, shift):
    old, w = baseline
    t, f = w.BASE_MS, w.FIVE_MIN_MS
    sym = "ETHUSDT"
    bars = w._make_5m_series(t, 72)
    times = [t + i * f for i in (4, 15, 22, 52, 60, 66)]
    funding = pd.DataFrame(
        {
            "funding_time_ms": times,
            "available_ms": times,
            "funding_rate": 0.001,
            "interval_hours": 8,
            "mark_price": float("nan"),
        }
    )
    ledger = w.build_funding_ledger_v2(
        funding,
        bars,
        symbol=sym,
        coverage_spec=w.FundingCoverageSpec(
            sym, t, t + 72 * f, "EVIDENCED_COMPLETE", jitter_tolerance_ms=8 * w.HOUR_MS
        ),
    )
    actions = {t + (i - 1) * f: q for i, q in [(15, 1.0), (22, 0.0), (52, 1.0), (66, 0.0)]}

    def decide(view, state, model):
        now = view.decision_ms
        return [
            w.TargetOrderIntent(
                str(now),
                str(now),
                sym,
                actions[now],
                now,
                now,
                "boundary",
                reference_price=100.0,
                initial_risk_usdt=5.0,
            )
        ]

    def run(engine):
        return engine.simulate_v2_replay(
            w.V2ReplayConfig(
                "shift", "e", "ECONOMIC", 500, t, t + 72 * f, funding_boundary_shift_ms=shift
            ),
            raw_5m_perp_by_symbol={sym: bars},
            raw_5m_mark_by_symbol={sym: bars},
            funding_by_symbol={sym: ledger},
            decision_timestamps_ms=list(actions),
            decide=decide,
        )

    actual = run(current)
    assert len(actual.fills) == 4 and len(actual.funding_events) == 3
    compare(run(old), actual)


def test_visible_prefix_order_and_isolation(baseline):
    old, w = baseline
    t, f = w.BASE_MS, w.FIVE_MIN_MS
    sym = "ETHUSDT"
    bars = w._make_5m_series(
        t, 60, overrides={2: {"available_ms": t + 32 * f}, 14: {"available_ms": t + 40 * f}}
    )
    inputs = {"raw_5m_perp_by_symbol": {sym: bars}, "raw_5m_mark_by_symbol": {sym: bars}}
    tape = current.prepare_market_tape(**inputs)
    with pytest.raises(ValueError, match="original source"):
        tape._check({sym: bars.copy()}, inputs["raw_5m_mark_by_symbol"])

    def snapshots(engine, **kwargs):
        seen = []

        def decide(view, state, model):
            for mapping in (view.bars_5m, view.bars_by_frame["1h"]):
                frame = mapping[sym]
                seen.append(frame.copy())
                if engine is current and not frame.empty:
                    frame.iloc[0, frame.columns.get_loc("close")] = -1.0
                    pd.testing.assert_frame_equal(mapping[sym], seen[-1], check_exact=True)
            return []

        engine.simulate_v2_replay(
            w.V2ReplayConfig("view", "e", "ECONOMIC", 500, t, t + 60 * f),
            **inputs,
            **kwargs,
            funding_by_symbol={},
            decision_timestamps_ms=[t + i * f for i in (12, 24, 36, 48)],
            decide=decide,
        )
        return seen

    expected = snapshots(old)
    assert len(expected) == 8 and len(expected[0]) == 11 and not expected[-1].empty
    for _ in range(2):
        compare(expected, snapshots(current, prepared_tape=tape))
