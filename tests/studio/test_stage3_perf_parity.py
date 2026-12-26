"""Stage 3 performance-optimization parity and isolation regression tests."""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
from decimal import Decimal
from typing import Any

import numpy as np
import pandas as pd
import pytest
from quant_research.step4.lanes.common import FundingCoverageSpec, build_funding_ledger_v2
from quant_research.studio.api import batch
from quant_research.studio.compute import runner
from quant_research.studio.compute.store import read
from quant_research.studio.data import MAJORS_3
from quant_research.studio.data.digest import (
    clear_verified_digest_cache,
    read_verified_bytes,
    verified_digest_cache_info,
)
from quant_research.studio.data.exogenous import HOUR_MS
from quant_research.studio.data.market import funding_ledger
from quant_research.studio.engine.ledger import _FundingIndex
from quant_research.studio.export._parity_v2.frames import (
    _build_s2_context_payload,
    _finite_float_to_dec_str,
    _row_to_bar_tuple,
    _s2_value_to_strict_str,
    build_isolated_frames_from_panel,
)
from quant_research.studio.sdk.plugins.spack1_crisis import (
    clear_spack1_crisis_weight_cache,
    spack1_crisis_weight_cache_info,
)
from quant_research.studio.sdk.plugins.spack1_microstructure import (
    clear_spack1_micro_weight_cache,
    spack1_micro_weight_cache_info,
)
from quant_research.studio.sdk.plugins.spack2_portfolio import (
    clear_spack2_portfolio_caches,
    compute_spack2_portfolio_weights,
    get_finalist_portfolio_params,
    spack2_portfolio_cache_info,
)
from quant_research.studio.sdk.swarm_common import (
    clear_swarm_panel_caches,
    panel_content_fingerprint,
    swarm_panel_cache_info,
)
from quant_research.studio.sdk.swarm_directional import (
    b1_host_weight_cache_info,
    clear_b1_host_weight_cache,
)

from quant_core.plugins.sp2_portfolio_core import format_feature_decimal_lossless
from quant_core.strategy_contracts import StrategyContractError

from ._synthetic import T0, _synthetic_r2_s2_data, _synthetic_swarm_panel
from .test_studio import F, H, S, T, bars, funding

WINDOW = (T + H, T + 40 * H)


# ---------------------------------------------------------------------------
# 1. Dynamic Runner Sharding, Strategy Affinity & Exact W1/W4 Parity
# ---------------------------------------------------------------------------


def test_strategy_key_groups_capital_tiers_and_interleaves_initial_workers() -> None:
    def_p = get_finalist_portfolio_params("SP2_DEFENSIVE_RB5_R1B_3M", capital_usdt=500.0)
    bal_p = get_finalist_portfolio_params("SP2_BALANCED_RB5_R1B_3M", capital_usdt=500.0)
    specs = [
        {"strategy": "SPACK2-PORTFOLIO", "capital": 500.0, "params": def_p},
        {"strategy": "SPACK2-PORTFOLIO", "capital": 1000.0, "params": def_p},
        {"strategy": "SPACK2-PORTFOLIO", "capital": 5000.0, "params": def_p},
        {"strategy": "SPACK2-PORTFOLIO", "capital": 500.0, "params": bal_p},
        {"strategy": "SPACK2-PORTFOLIO", "capital": 1000.0, "params": bal_p},
        {"strategy": "SPACK2-PORTFOLIO", "capital": 5000.0, "params": bal_p},
    ]
    keys = [runner._strategy_key(sp) for sp in specs]
    assert keys[0] == keys[1] == keys[2]
    assert keys[3] == keys[4] == keys[5]
    # Initial 4 workers must pick 2 DEF + 2 BAL rather than 3 DEF + 1 BAL.
    init = runner._pick_initial_indices(keys, 4)
    assert len(init) == 4
    assert len(set(init)) == 4
    if keys[0] != keys[3]:
        assert [keys[i] for i in init].count(keys[0]) == 2
        assert [keys[i] for i in init].count(keys[3]) == 2


@pytest.mark.filterwarnings("error::DeprecationWarning")
def test_dynamic_runner_w1_w4_parity_over_6_jobs(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    lock_dir = tmp_path / "r5_gate_lock"
    orig_gate = runner.tier2_heavy_exclusive

    def _isolated_gate(**kwargs: Any) -> Any:
        kwargs.setdefault("lock_dir", lock_dir)
        return orig_gate(**kwargs)

    monkeypatch.setattr(runner, "tier2_heavy_exclusive", _isolated_gate)
    specs = [
        {
            "stage": "L3_fast",
            "symbols": [S],
            "window": WINDOW,
            "capital": cap,
            "params": {"lookback": lb, "hold_horizon": "6h"},
            "cost": cost,
            "run_id": f"job_{i}",
        }
        for i, (cap, lb, cost) in enumerate(
            [
                (1000, 2, 10),
                (5000, 2, 11),
                (2000, 2, 12),
                (1000, 3, 13),
                (5000, 3, 14),
                (2000, 3, 15),
            ]
        )
    ]

    def _exec(workers: int) -> tuple[dict[str, bytes], list[str]]:
        root = tmp_path / f"w{workers}"
        status = batch(specs, root, workers=workers)
        assert status["state"] == "completed", status
        assert status["completed"] == len(specs)
        assert status["peak_workers"] == workers
        assert status["host_oom_delta"] == status["sigkill"] == 0
        metrics = [read(p) for p in root.glob("*/metrics.json")]
        assert len(metrics) == len(specs)
        assert len({m["pid"] for m in metrics}) == workers
        assert all(m["peak_mib"] > 0 for m in metrics)
        reg_lines = [json.loads(line) for line in (root / "registry.jsonl").read_text().splitlines()]
        reg_ids = [row["id"] for row in reg_lines]
        results = {p.parent.name: p.read_bytes() for p in root.glob("*/result.json")}
        return results, reg_ids

    res_w1, order_w1 = _exec(1)
    res_w4, order_w4 = _exec(4)
    assert res_w1 == res_w4
    assert order_w1 == order_w4
    assert len(order_w1) == len(specs)


# ---------------------------------------------------------------------------
# 2. V4 Parity Frame Builder & S2 Causality / Exact Decimal Equivalence
# ---------------------------------------------------------------------------


def _ref_s2_context_payload(
    s2_tables: dict[str, pd.DataFrame],
    as_of_ms: int,
    *,
    max_staleness_ms: int = 120 * HOUR_MS,
    tail_limit: int | None = None,
) -> dict[str, Any]:
    series_out: dict[str, list[dict[str, Any]]] = {}
    for key, df in sorted(s2_tables.items()):
        sub = df.loc[df["available_ms"] <= as_of_ms]
        if tail_limit is not None and tail_limit > 0 and len(sub) > tail_limit:
            sub = sub.iloc[-tail_limit:]
        pts: list[dict[str, Any]] = []
        for row in sub.itertuples(index=False):
            av = int(row.available_ms)
            val = float(row.value)
            if not np.isfinite(val):
                continue
            pts.append(
                {
                    "available_ms": av,
                    "fetched_ms": av,
                    "updated_ms": av,
                    "value": _s2_value_to_strict_str(val),
                    "source": key,
                }
            )
        series_out[key] = pts
    return {
        "schema_version": "QUANT_S2_SNAPSHOT_V2",
        "as_of_ms": int(as_of_ms),
        "max_staleness_ms": int(max_staleness_ms),
        "series": series_out,
    }


def test_finite_float_to_dec_str_exact_lossless_parity() -> None:
    rng = random.Random(20261226)
    cache: dict[float, str | None] = {}
    samples = [
        0.0,
        -0.0,
        1.0,
        -1.0,
        1e-4,
        1e-5,
        9.999999999999999e-05,
        1e-12,
        1e-24,
        -1e-24,
        1e-25,
        -1e-25,
        1e-300,
        5e-324,
        1e16,
        1e20,
        1e35,
        -1e35,
        float("nan"),
        float("inf"),
        float("-inf"),
    ]
    for exp in range(-28, 35):
        for _ in range(15):
            mant = round(rng.uniform(1.0, 9.999999999999999), rng.randint(0, 14))
            samples.append(float(f"{mant * rng.choice((-1.0, 1.0))}e{exp:+d}"))

    for val in samples:
        got = _finite_float_to_dec_str(val, cache)
        expected = format_feature_decimal_lossless(val)
        assert got == expected, f"mismatch for {val!r}: got={got!r}, expected={expected!r}"

    with pytest.raises(StrategyContractError, match="FEATURE_DECIMAL_OUT_OF_GRAMMAR"):
        _finite_float_to_dec_str(1e36, {})


def test_s2_context_index_boundary_causality_and_unsorted_parity() -> None:
    base = T0
    s2_tables = {
        "qqq": pd.DataFrame(
            {
                "available_ms": [
                    base + 1 * HOUR_MS,
                    base + 2 * HOUR_MS,
                    base + 2 * HOUR_MS,  # duplicate at exact boundary
                    base + 3 * HOUR_MS,
                    base + 4 * HOUR_MS,
                    base + 5 * HOUR_MS,
                ],
                "value": [400.0, 401.5, float("nan"), 402.25, float("inf"), 999.0],
            }
        ),
        "unsorted": pd.DataFrame(
            {
                "available_ms": [base + 4 * HOUR_MS, base + 1 * HOUR_MS, base + 2 * HOUR_MS],
                "value": [4.0, 1.0, 2.0],
            }
        ),
        "empty": pd.DataFrame({"available_ms": pd.Series([], dtype="int64"), "value": pd.Series([], dtype="float64")}),
    }
    for as_of in (
        base,
        base + 1 * HOUR_MS - 1,
        base + 1 * HOUR_MS,
        base + 2 * HOUR_MS,
        base + 4 * HOUR_MS,
        base + 10 * HOUR_MS,
    ):
        for tail in (None, 2, 3, 10):
            got = _build_s2_context_payload(s2_tables, as_of, tail_limit=tail)
            exp = _ref_s2_context_payload(s2_tables, as_of, tail_limit=tail)
            assert got == exp, f"mismatch at as_of={as_of}, tail={tail}"
            # Strict causality: no returned point may exceed as_of.
            for pts in got["series"].values():
                assert all(pt["available_ms"] <= as_of for pt in pts)


def test_build_isolated_frames_exact_row_equivalence_and_isolation() -> None:
    panel = _synthetic_swarm_panel(MAJORS_3, n_hours=40, seed=314).copy()
    # Inject edge cases: NaN optional feature, high < close clamp, vetoed bar, missing symbol row.
    panel.loc[panel.index[0], "rv_5m"] = float("nan")
    panel.loc[panel.index[1], "high"] = float(panel.loc[panel.index[1], "close"]) * 0.5
    panel.loc[panel.index[2], "low"] = float(panel.loc[panel.index[2], "close"]) * 2.0
    panel.loc[panel.index[3], "hard_ceiling_vetoed"] = True
    drop_idx = panel.loc[panel["symbol"] == MAJORS_3[-1]].index[5]
    panel = panel.drop(index=drop_idx).reset_index(drop=True)

    s2_data = _synthetic_r2_s2_data()
    times, frames = build_isolated_frames_from_panel(
        panel, s2_data, symbols=MAJORS_3, warmup_bars=24, equity_usdt=Decimal("5000")
    )
    assert len(times) == len(frames) == 17

    # Reference bar mapping via _row_to_bar_tuple
    ref_by_t: dict[int, dict[str, list[Any]]] = {}
    for row in panel.itertuples(index=False):
        if row.symbol in MAJORS_3:
            ref_by_t.setdefault(int(row.decision_ms), {})[str(row.symbol)] = _row_to_bar_tuple(row)
    grid = sorted(int(t) for t in panel["decision_ms"].unique())
    warm_times = grid[:24]
    assert frames[0]["bars"] == {
        s: {"1h": [ref_by_t[t][s] for t in warm_times if s in ref_by_t.get(t, {})]} for s in MAJORS_3
    }
    for offset, t_ms in enumerate(grid[24:], start=1):
        assert frames[offset]["bars"] == {
            s: {"1h": [ref_by_t[t_ms][s]] if s in ref_by_t.get(t_ms, {}) else []} for s in MAJORS_3
        }
        assert frames[offset]["s2_snapshot"] == _ref_s2_context_payload(s2_data, t_ms, tail_limit=30)

    # Mutating frame 1's S2 payload must not leak into frame 2.
    first_val_before = frames[2]["s2_snapshot"]["series"]["qqq"][0]["value"]
    frames[1]["s2_snapshot"]["series"]["qqq"][0]["value"] = "MUTATED"
    assert frames[2]["s2_snapshot"]["series"]["qqq"][0]["value"] == first_val_before


# ---------------------------------------------------------------------------
# 3. Cache Isolation (Caller Mutation Cannot Poison Cached Policy Outputs)
# ---------------------------------------------------------------------------


def test_spack2_policy_cache_isolation_against_caller_mutation() -> None:
    clear_spack2_portfolio_caches(include_upstream=True)
    panel = _synthetic_swarm_panel(MAJORS_3, n_hours=300, seed=271).copy()
    fp_before = panel_content_fingerprint(panel)
    s2_data = _synthetic_r2_s2_data()
    params = get_finalist_portfolio_params("SP2_DEFENSIVE_RB5_R1B_3M", capital_usdt=5000.0)
    params["exogenous_data"] = s2_data

    c1, w1, s1, m1 = compute_spack2_portfolio_weights(
        "SPACK2-PORTFOLIO", panel, dict(params), capital_usdt=5000.0
    )
    info1 = spack2_portfolio_cache_info()
    assert info1["portfolio_weights"]["misses"] == 1
    assert info1["portfolio_weights"]["hits"] == 0
    assert info1["raw_net"]["misses"] == 1
    w1_copy = np.array(w1, copy=True)
    s1_copy = np.array(s1, copy=True)
    close1_copy = np.array(c1.close, copy=True)
    m1_keys = set(m1.keys())

    # Attempt to mutate every returned container/array.
    if w1.flags.writeable:
        w1[...] = -999.0
    if s1.flags.writeable:
        s1[...] = -999.0
    if c1.close.flags.writeable:
        c1.close[...] = -1.0
    m1["__poisoned__"] = True

    c2, w2, s2, m2 = compute_spack2_portfolio_weights(
        "SPACK2-PORTFOLIO", panel, dict(params), capital_usdt=5000.0
    )
    info2 = spack2_portfolio_cache_info()
    assert info2["portfolio_weights"]["hits"] == 1
    np.testing.assert_array_equal(w2, w1_copy)
    np.testing.assert_array_equal(s2, s1_copy)
    np.testing.assert_array_equal(c2.close, close1_copy)
    assert "__poisoned__" not in m2
    assert set(m2.keys()) == m1_keys

    # Different capital tier reuses capital-independent raw_net cache.
    params_500 = get_finalist_portfolio_params("SP2_DEFENSIVE_RB5_R1B_3M", capital_usdt=500.0)
    params_500["exogenous_data"] = s2_data
    compute_spack2_portfolio_weights("SPACK2-PORTFOLIO", panel, dict(params_500), capital_usdt=500.0)
    assert spack2_portfolio_cache_info()["raw_net"]["hits"] == 1

    # In-place input DataFrame mutation must change fingerprint and trigger a cache miss.
    panel.loc[panel.index[-20:], "close"] = panel.loc[panel.index[-20:], "close"] * 1.25
    fp_after = panel_content_fingerprint(panel)
    assert fp_after != fp_before
    c3, _w3, _s3, _m3 = compute_spack2_portfolio_weights(
        "SPACK2-PORTFOLIO", panel, dict(params), capital_usdt=5000.0
    )
    info3 = spack2_portfolio_cache_info()
    assert info3["portfolio_weights"]["misses"] == 3
    assert info3["raw_net"]["misses"] == 2
    assert not np.array_equal(c3.close, close1_copy)

    # Clear helpers reset occupancy cleanly.
    clear_spack2_portfolio_caches(include_upstream=True)
    clear_swarm_panel_caches()
    clear_b1_host_weight_cache()
    clear_spack1_micro_weight_cache()
    clear_spack1_crisis_weight_cache()
    assert spack2_portfolio_cache_info()["portfolio_weights"]["currsize"] == 0
    assert spack2_portfolio_cache_info()["raw_net"]["currsize"] == 0
    sp_info = swarm_panel_cache_info()
    assert sp_info["swarm_panel"]["currsize"] == 0
    assert sp_info["abc_features"]["currsize"] == 0
    assert sp_info["s2_tables"]["currsize"] == 0
    assert b1_host_weight_cache_info()["currsize"] == 0
    assert spack1_micro_weight_cache_info()["currsize"] == 0
    assert spack1_crisis_weight_cache_info()["currsize"] == 0


def test_verified_digest_cache_hit_and_stat_tamper_invalidation(tmp_path: Any) -> None:
    clear_verified_digest_cache()
    payload = b"alpha-beta-gamma-" * 32
    expected = hashlib.sha256(payload).hexdigest()
    target = tmp_path / "sample.bin"
    target.write_bytes(payload)

    assert read_verified_bytes(tmp_path, "sample.bin", "sample.bin", expected) == payload
    info1 = verified_digest_cache_info()
    assert info1["misses"] == 1
    assert info1["hits"] == 0
    assert info1["currsize"] == 1

    # Second read with identical stat + content hits the verified digest cache.
    assert read_verified_bytes(tmp_path, "sample.bin", "sample.bin", expected) == payload
    info2 = verified_digest_cache_info()
    assert info2["hits"] == 1

    # Wrong expected SHA fails closed even when the file is already cached.
    wrong = "0" * 64
    with pytest.raises(ValueError, match="sha256 mismatch"):
        read_verified_bytes(tmp_path, "sample.bin", "sample.bin", wrong)

    # Same-size overwrite with preserved mtime_ns must still be rejected immediately.
    orig_st = target.stat()
    tampered = b"X" + payload[1:]
    assert len(tampered) == len(payload)
    target.write_bytes(tampered)
    os.utime(target, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
    with pytest.raises(ValueError, match="sha256 mismatch"):
        read_verified_bytes(tmp_path, "sample.bin", "sample.bin", expected)

    # Modified content + new mtime must also fail closed against old expected SHA.
    target.write_bytes(payload + b"!")
    with pytest.raises(ValueError, match="sha256 mismatch"):
        read_verified_bytes(tmp_path, "sample.bin", "sample.bin", expected)

    # Valid read under new digest succeeds after cache invalidation.
    new_expected = hashlib.sha256(payload + b"!").hexdigest()
    assert read_verified_bytes(tmp_path, "sample.bin", "sample.bin", new_expected) == payload + b"!"

    clear_verified_digest_cache()
    info_cleared = verified_digest_cache_info()
    assert info_cleared["hits"] == 0
    assert info_cleared["misses"] == 0
    assert info_cleared["currsize"] == 0


# ---------------------------------------------------------------------------
# 4. Funding Pre-Index Edge Cases (Gaps, Boundaries, Empty, Shifts, Cutoffs)
# ---------------------------------------------------------------------------


def test_funding_index_edge_cases_gaps_boundaries_and_shifts() -> None:
    # Gap between 8h and 24h (missing 16h settlement).
    ledger = funding_ledger(S, funding((0, 8, 24, 32)), bars(), (T, WINDOW[1]))
    for shift in (-1, 0, 1):
        idx = _FundingIndex(ledger, WINDOW[1] - 1, shift)
        # Empty / reversed intervals must match ledger verbatim.
        for a, b in ((T, T), (T + 8 * H, T + 8 * H), (T + 9 * H, T + 8 * H)):
            assert idx.validate_exposure_interval(a, b) == ledger.validate_exposure_interval(a, b)
            assert idx.has_settlement(a, b) == bool(
                ledger.settlements_in(a, b, boundary_shift_ms=shift)
            )
        # Exact boundary checks around settlements & inside the 8h->24h gap.
        for h in (0, 8, 16, 24, 32, 36):
            anchor = T + h * H
            for delta in (-1, 0, 1):
                t = anchor + delta
                for start in (T, T + H, T + 8 * H):
                    assert idx.validate_exposure_interval(
                        start, t
                    ) == ledger.validate_exposure_interval(start, t)
                assert idx.has_settlement(max(T, t - F), t) == bool(
                    ledger.settlements_in(max(T, t - F), t, boundary_shift_ms=shift)
                )
        # Repeated query on gap must never flip from invalid to valid.
        ok1, r1 = idx.validate_exposure_interval(T, T + 25 * H)
        ok2, r2 = idx.validate_exposure_interval(T, T + 25 * H)
        assert (ok1, r1) == (ok2, r2) == ledger.validate_exposure_interval(T, T + 25 * H)
        assert not ok1


def test_funding_index_empty_ledger_and_partial_spell_cutoff() -> None:
    empty_raw = funding(()).iloc[0:0]
    empty_led = funding_ledger(S, empty_raw, bars(), (T, WINDOW[1]))
    idx = _FundingIndex(empty_led, WINDOW[1] - 1, 0)
    assert not idx.has_settlement(T, WINDOW[1])
    assert idx.validate_exposure_interval(T, T) == empty_led.validate_exposure_interval(T, T)
    assert idx.validate_exposure_interval(T, T + 8 * H) == empty_led.validate_exposure_interval(
        T, T + 8 * H
    )
    assert math.isfinite(float(len(empty_led.df)))


def test_funding_index_leading_stale_mark_and_coverage_spec_replacement() -> None:
    # Leading settlement at T has no mark bar with close_ms <= T (marks start at T + F).
    raw = funding((0, 8, 16, 24))
    late_marks = bars().iloc[1:].reset_index(drop=True)
    cov = FundingCoverageSpec(S, T, T + 32 * H, "EVIDENCED_COMPLETE", source_hash="a" * 64)
    led = build_funding_ledger_v2(raw, late_marks, symbol=S, coverage_spec=cov)
    idx = _FundingIndex(led, WINDOW[1] - 1, 0)

    # Exposure strictly after t0 passes via clean suffix; spanning t0 rejects stale mark.
    assert idx.validate_exposure_interval(T, T + 16 * H) == led.validate_exposure_interval(
        T, T + 16 * H
    )
    assert idx.validate_exposure_interval(T, T + 16 * H)[0] is True

    ok_span, reasons_span = idx.validate_exposure_interval(T - 1, T + 16 * H)
    assert ok_span is False
    assert (ok_span, reasons_span) == led.validate_exposure_interval(T - 1, T + 16 * H)
    assert any(f"stale_or_missing_funding_mark:{T}" in r for r in reasons_span)

    # Post-init coverage_spec replacement must bypass cached clean shortcut immediately.
    led.coverage_spec = FundingCoverageSpec(
        S, T, T + 8 * H, "UNKNOWN", source_hash="b" * 64
    )
    ok_rep, reasons_rep = idx.validate_exposure_interval(T + H, T + 16 * H)
    assert ok_rep is False
    assert (ok_rep, reasons_rep) == led.validate_exposure_interval(T + H, T + 16 * H)


def test_funding_index_out_of_order_rewind_and_settlement_indices() -> None:
    led = funding_ledger(S, funding((0, 8, 16, 24, 32, 40)), bars(), (T, WINDOW[1]))
    queries = [
        (T + 23 * H, T + 33 * H),  # forward jump
        (T - 1, T + 9 * H),        # rewind to beginning
        (T + 15 * H, T + 25 * H),  # middle jump
        (T + 8 * H, T + 8 * H),    # empty at settlement
        (T + 7 * H, T + 16 * H),   # rewind overlapping previous end
        (T + 31 * H, T + 32 * H),  # exact end boundary
        (T + 32 * H, T + 33 * H),  # strictly past boundary
    ]
    for shift in (-1, 0, 1):
        idx = _FundingIndex(led, WINDOW[1] - 1, shift)
        for a, b in queries:
            expected_events = led.settlements_in(a, b, boundary_shift_ms=shift)
            assert bool(idx.has_settlement(a, b)) == bool(expected_events), (shift, a, b)
            lo, hi = idx.settlement_indices(a, b)
            assert (hi - lo) == len(expected_events), (shift, a, b)
            got_times = [int(led.df.iloc[i]["funding_time_ms"]) for i in range(lo, hi)]
            exp_times = [int(ev["funding_time_ms"]) for ev in expected_events]
            assert got_times == exp_times, (shift, a, b)


def test_funding_index_cadence_transitions_vs_real_holes() -> None:
    # Valid SOL-style cadence transition: 8h -> 4h -> 2h -> 8h.
    valid_hours = (0, 8, 12, 14, 16, 24)
    valid_iv = (8, 8, 4, 2, 2, 8)
    ts_valid = T + np.array(valid_hours) * H
    raw_valid = pd.DataFrame(
        {
            "funding_time_ms": ts_valid,
            "available_ms": ts_valid + 57,
            "funding_rate": 0.0001,
            "interval_hours": valid_iv,
        }
    )
    led_valid = funding_ledger(S, raw_valid, bars(), (T, WINDOW[1]))
    idx_valid = _FundingIndex(led_valid, WINDOW[1] - 1, 0)
    ok_v, r_v = idx_valid.validate_exposure_interval(T, T + 24 * H)
    assert (ok_v, r_v) == led_valid.validate_exposure_interval(T, T + 24 * H)
    assert ok_v is True

    # Real hole: missing 14h settlement between 12h (4h) and 24h (8h).
    hole_hours = (0, 8, 12, 24)
    hole_iv = (8, 8, 4, 8)
    ts_hole = T + np.array(hole_hours) * H
    raw_hole = pd.DataFrame(
        {
            "funding_time_ms": ts_hole,
            "available_ms": ts_hole + 57,
            "funding_rate": 0.0001,
            "interval_hours": hole_iv,
        }
    )
    led_hole = funding_ledger(S, raw_hole, bars(), (T, WINDOW[1]))
    idx_hole = _FundingIndex(led_hole, WINDOW[1] - 1, 0)
    ok_h, r_h = idx_hole.validate_exposure_interval(T, T + 24 * H)
    assert (ok_h, r_h) == led_hole.validate_exposure_interval(T, T + 24 * H)
    assert ok_h is False


# ---------------------------------------------------------------------------
# 5. Astra Stage 4A Finding 3 & Finding 4 Regressions
# ---------------------------------------------------------------------------


def test_policy_builders_isolate_symbols_and_sym_to_idx_from_cached_panel() -> None:
    """Astra Stage 4A Finding 3 regression: mutating policy.symbols/sym_to_idx cannot poison cache."""
    from quant_research.studio.sdk.plugins.spack1_crisis import build_spack1_crisis_policy
    from quant_research.studio.sdk.plugins.spack1_microstructure import build_spack1_micro_policy
    from quant_research.studio.sdk.plugins.spack2_portfolio import build_spack2_portfolio_policy
    from quant_research.studio.sdk.swarm_common import build_swarm_causal_panel

    clear_spack2_portfolio_caches(include_upstream=True)
    opts = {
        **get_finalist_portfolio_params("SP2_DEFENSIVE_RB5_R1B_3M", capital_usdt=5000.0),
        "exogenous_data": _synthetic_r2_s2_data(),
    }
    builders = [
        (
            "SPACK2-PORTFOLIO",
            lambda p: build_spack2_portfolio_policy(
                "SPACK2-PORTFOLIO", p, opts, capital_usdt=5000.0, symbols=MAJORS_3
            ),
        ),
        (
            "SPACK1-B2-R2N101-MFE",
            lambda p: build_spack1_crisis_policy("SPACK1-B2-R2N101-MFE", p),
        ),
        (
            "SPACK1-B3-N202-LIQ",
            lambda p: build_spack1_micro_policy("SPACK1-B3-N202-LIQ", p),
        ),
    ]
    for seed, (tag, builder) in enumerate(builders):
        panel = _synthetic_swarm_panel(MAJORS_3, n_hours=400, seed=715 + seed)
        first = builder(panel)
        orig_syms = list(first.symbols)
        orig_map = dict(first.sym_to_idx)
        first.symbols[0] = "POISON"
        first.sym_to_idx[orig_syms[0]] = 999

        fresh_panel = build_swarm_causal_panel(panel).base
        assert list(fresh_panel.symbols) == orig_syms, tag
        assert dict(fresh_panel.sym_to_idx) == orig_map, tag

        second = builder(panel)
        assert list(second.symbols) == orig_syms, tag
        assert dict(second.sym_to_idx) == orig_map, tag
        assert second.symbols is not first.symbols, tag
        assert second.sym_to_idx is not first.sym_to_idx, tag

        # Astra Stage 4A R2 Finding 3 regression: private arrays must be detached from cache.
        for attr in ("_weights", "_daily_vol", "_trad", "_grid_ms"):
            a = getattr(first, attr)
            b = getattr(second, attr)
            assert not np.shares_memory(a, b), (tag, attr)
            assert a is not b, (tag, attr)
        orig_grid_shape = first._grid_ms.shape
        orig_trad_shape = first._trad.shape
        first._grid_ms.shape = (1, first._grid_ms.size)
        first._trad.shape = (first._trad.size,)
        first._grid_ms.flat[0] = -1
        first._trad.flat[0] = not bool(first._trad.flat[0])
        third = builder(panel)
        assert third._grid_ms.shape == orig_grid_shape, tag
        assert third._trad.shape == orig_trad_shape, tag
        assert third._grid_ms.flat[0] != -1, tag
        assert build_swarm_causal_panel(panel).base.decision_ms.shape == orig_grid_shape, tag


def test_public_scan_active_labels_return_vector_not_scalar_str() -> None:
    """Astra Stage 4A Finding 4 regression: public scan() column 12 keeps 1-D (n,) shape when active."""
    from types import SimpleNamespace

    from quant_research.step4.lanes.common import l3_simulator
    from quant_research.studio.engine.intervals import scan

    from .test_studio import prepared

    assert l3_simulator.scan is scan
    prep = prepared(bars())
    ix = prep["prepared_tape"]._tables["mark", S][1]

    for qty in (0.0, 0.02, -0.015):
        for offset, n in ((12, 1), (12, 11), (12, 12), (24, 24), (72, 96)):
            pos = SimpleNamespace(
                qty=qty,
                quarantined_unpriceable=False,
                spell_start_ms=T + H,
                multiplier=1.0,
                avg_entry_price=43000.0,
            )
            res = scan(
                T + offset * F,
                n,
                {S: pos},
                {S: ix},
                prep["margin_schedules"],
                prep["funding_by_symbol"],
                5000.0,
                10.0,
                5100.0,
                5000.0,
                {S: None},
            )
            assert res is not None
            arrays, _last = res
            labels = arrays[12]
            if qty == 0.0:
                assert labels == "flat"
            else:
                assert isinstance(labels, np.ndarray), (qty, offset, n, type(labels))
                assert labels.shape == (n,), (qty, offset, n, labels.shape)
                assert isinstance(labels[0], str) and len(labels[0]) > 1
                assert labels[0] in ("open", "post_fill_simultaneous_adverse")
