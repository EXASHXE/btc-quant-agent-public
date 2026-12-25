"""Focused regression tests for AGY-A Wave 3-R1 Track 1 remediation (F12, F13, F11, F1)."""

from __future__ import annotations

import itertools
import math
import os
import subprocess
import sys
import textwrap
import types
from decimal import Decimal
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from quant_research.studio.sdk.causal_panel import CausalMatrixPanel
from quant_research.studio.sdk.plugins.spack2_portfolio import (
    _compute_causal_risk_budget_weights,
)
from quant_research.studio.sdk.registry import StrategyRegistration, StrategyRegistry

from quant_core.plugins.sp2_portfolio_core import (
    DEFAULT_CATASTROPHE_STOP_V4,
    aggregate_5m_bars_for_hour,
    compute_gk_from_ohlc,
    compute_risk_budget_allocation_row,
    format_feature_decimal_lossless,
    quantize_row_down_zero_tolerance,
)
from quant_core.plugins.sp2_portfolio_plugin import _extract_bar_features
from quant_core.portfolio_v2 import CatastropheStopSpecV2
from quant_core.strategy_v2 import DECIMAL_STR_RE, StrategyContractError


def _run_fresh_python(code: str) -> subprocess.CompletedProcess[str]:
    repo_root = Path(__file__).resolve().parents[2]
    src_paths = [
        str(repo_root / "packages" / "quant_research" / "src"),
        str(repo_root / "packages" / "quant_core" / "src"),
    ]
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join([*src_paths, existing_pp] if existing_pp else src_paths)
    for var in (
        "OPENBLAS_NUM_THREADS",
        "OMP_NUM_THREADS",
        "MKL_NUM_THREADS",
        "NUMEXPR_NUM_THREADS",
        "ARROW_NUM_THREADS",
        "VECLIB_MAXIMUM_THREADS",
        "POLARS_MAX_THREADS",
    ):
        env[var] = "1"
    return subprocess.run(
        [sys.executable, "-B", "-c", code],
        check=False,
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )


# ---------------------------------------------------------------------------
# F12: Circular import order independence & atomic StrategyRegistry loading
# ---------------------------------------------------------------------------


def test_f12_import_order_spack2_portfolio_first() -> None:
    proc = _run_fresh_python(
        textwrap.dedent(
            """
            import quant_research.studio.sdk.plugins.spack2_portfolio as sp2
            assert hasattr(sp2, 'register') and callable(sp2.register)
            import quant_research.studio.sdk.reference as ref
            assert ref.REGISTRY.contains('SPACK2-PORTFOLIO'), ref.REGISTRY.names()
            assert 'SPACK2-PORTFOLIO' in ref.CATALOG
            reg = ref.REGISTRY.get('SPACK2-PORTFOLIO')
            assert reg.family == 'spack2_portfolio'
            print(','.join(ref.CATALOG))
            """
        )
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "SPACK2-PORTFOLIO" in proc.stdout.strip().split(",")


def test_f12_import_order_reference_first() -> None:
    proc = _run_fresh_python(
        textwrap.dedent(
            """
            import quant_research.studio.sdk.reference as ref
            assert ref.REGISTRY.contains('SPACK2-PORTFOLIO'), ref.REGISTRY.names()
            assert 'SPACK2-PORTFOLIO' in ref.CATALOG
            import quant_research.studio.sdk.plugins.spack2_portfolio as sp2
            assert hasattr(sp2, 'register') and callable(sp2.register)
            print(','.join(ref.CATALOG))
            """
        )
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "SPACK2-PORTFOLIO" in proc.stdout.strip().split(",")


def test_f12_both_import_orders_yield_identical_catalog() -> None:
    code_a = (
        "import quant_research.studio.sdk.plugins.spack2_portfolio;"
        "import quant_research.studio.sdk.reference as ref;"
        "print(','.join(ref.CATALOG))"
    )
    code_b = (
        "import quant_research.studio.sdk.reference as ref;"
        "import quant_research.studio.sdk.plugins.spack2_portfolio;"
        "print(','.join(ref.CATALOG))"
    )
    proc_a = _run_fresh_python(code_a)
    proc_b = _run_fresh_python(code_b)
    assert proc_a.returncode == 0, proc_a.stderr
    assert proc_b.returncode == 0, proc_b.stderr
    assert proc_a.stdout.strip() == proc_b.stdout.strip()


def test_f12_registry_rollback_on_partial_register_failure(tmp_path: Path) -> None:
    plugin_file = tmp_path / "failing_plugin.py"
    plugin_file.write_text(
        textwrap.dedent(
            """
            from quant_research.studio.sdk.registry import StrategyRegistration
            def _b(*a, **k): return {}
            def register(registry):
                registry.register(StrategyRegistration(name='PARTIAL_ONE', builder=_b, family='t'))
                raise RuntimeError('boom after partial register')
            """
        ),
        encoding="utf-8",
    )
    reg = StrategyRegistry()
    with pytest.raises(RuntimeError, match="boom after partial register"):
        reg.discover_plugins(path=tmp_path)
    assert not reg.contains("PARTIAL_ONE")
    mod_key = f"file:{plugin_file.resolve()}"
    assert mod_key not in reg._loaded_plugins
    assert mod_key not in reg._initializing_plugins

    # register_many also rolls back atomically on duplicate or failure
    existing = StrategyRegistration(name="EXISTING", builder=lambda *a, **k: {}, family="t")
    reg.register(existing)
    with pytest.raises(ValueError, match="duplicate"):
        reg.register_many(
            [
                StrategyRegistration(name="NEW_TEMP", builder=lambda *a, **k: {}, family="t"),
                existing,
            ]
        )
    assert reg.contains("EXISTING")
    assert not reg.contains("NEW_TEMP")


def test_f12_registry_skips_initializing_module_without_caching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg_dir = tmp_path / "fake_pkg"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "reentrant_plug.py").write_text(
        textwrap.dedent(
            """
            from quant_research.studio.sdk.registry import StrategyRegistration
            def _b(*a, **k): return {}
            def register(registry):
                registry.register(StrategyRegistration(name='REENTRANT_OK', builder=_b, family='t'))
            """
        ),
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))

    # Simulate partially initialized module currently on the import stack
    mod_name = "fake_pkg.reentrant_plug"
    half_mod = types.ModuleType(mod_name)
    half_mod.__spec__ = types.SimpleNamespace(_initializing=True)  # type: ignore[assignment]
    monkeypatch.setitem(sys.modules, mod_name, half_mod)

    reg = StrategyRegistry()
    loaded_first = reg.discover_plugins("fake_pkg")
    assert loaded_first == []
    assert mod_name not in reg._loaded_plugins
    assert not reg.contains("REENTRANT_OK")

    # Once removed / finished initializing, discovery loads and registers it cleanly
    monkeypatch.delitem(sys.modules, mod_name)
    loaded_second = reg.discover_plugins("fake_pkg")
    assert loaded_second == [mod_name]
    assert mod_name in reg._loaded_plugins
    assert reg.contains("REENTRANT_OK")


# ---------------------------------------------------------------------------
# F13: Single-source deterministic risk-budget allocation & zero-tolerance caps
# ---------------------------------------------------------------------------


def _dummy_panel_for_close(close: np.ndarray, decision_ms: np.ndarray) -> CausalMatrixPanel:
    syms = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
    zeros = np.zeros_like(close, dtype="float64")
    return CausalMatrixPanel(
        decision_ms=decision_ms,
        symbols=syms,
        sym_to_idx={s: i for i, s in enumerate(syms)},
        open=close.copy(),
        high=close.copy(),
        low=close.copy(),
        close=close.copy(),
        quote_volume=zeros.copy(),
        taker_buy_vol=zeros.copy(),
        taker_sell_vol=zeros.copy(),
        rv_5m=zeros.copy(),
        gk_5m=zeros.copy(),
        prem_mean=zeros.copy(),
        funding_rate=zeros.copy(),
        tradable=np.ones_like(close, dtype=bool),
    )


def test_f13_bal_witness_exact_parity_research_and_core() -> None:
    """BAL witness (ts=1695913200000): sleeve inputs [0.8, 0.8, 0, 0, 0] -> exact 0.400000."""
    units = [
        "PK_B1_SYSA1_N301",
        "PK_B1_S2503_VETO",
        "SP1_B2_R2N101_MFE",
        "SP1_B3_R2N202_ES_LIQ",
        "SP1_B3_R2N201_3M_H42",
    ]
    risk_budgets = {
        "PK_B1_SYSA1_N301": 0.30,
        "PK_B1_S2503_VETO": 0.20,
        "SP1_B2_R2N101_MFE": 0.20,
        "SP1_B3_R2N202_ES_LIQ": 0.15,
        "SP1_B3_R2N201_3M_H42": 0.15,
    }
    gross_scale = 1.0
    sleeve_btc_inputs = [0.8, 0.8, 0.0, 0.0, 0.0]

    # Direct Core helper check (equal vols -> exact sum 0.5 * 0.8 = 0.4)
    core_raw, core_shares = compute_risk_budget_allocation_row(
        units,
        [[v, 0.0, 0.0] for v in sleeve_btc_inputs],
        [0.002] * 5,
        risk_budgets,
        gross_scale=gross_scale,
        enforce_caps=True,
    )
    assert core_raw[0] == 0.4
    assert Decimal(str(core_raw[0])) == Decimal("0.4")
    q_core = quantize_row_down_zero_tolerance(
        {"BTCUSDT": core_raw[0], "ETHUSDT": core_raw[1], "SOLUSDT": core_raw[2]}
    )
    assert q_core["BTCUSDT"] == Decimal("0.400000")

    # Research _compute_causal_risk_budget_weights delegates to the exact same helper
    ts = np.array([1_695_913_200_000], dtype="int64")
    close = np.array([[27_000.0, 1_650.0, 20.0]], dtype="float64")
    c = _dummy_panel_for_close(close, ts)
    sleeves = [np.array([[v, 0.0, 0.0]], dtype="float64") for v in sleeve_btc_inputs]
    res_raw, res_shares = _compute_causal_risk_budget_weights(
        c,
        units,
        sleeves,
        risk_budgets,
        lookback_hours=1440,
        min_periods=168,
        gross_scale=gross_scale,
        default_vol=0.002,
        floor_vol=0.0005,
        enforce_caps=True,
    )
    assert res_raw[0, 0] == core_raw[0] == 0.4
    np.testing.assert_array_equal(res_shares[0], np.asarray(core_shares, dtype="float64"))
    q_res = quantize_row_down_zero_tolerance(
        {"BTCUSDT": float(res_raw[0, 0]), "ETHUSDT": float(res_raw[0, 1]), "SOLUSDT": float(res_raw[0, 2])}
    )
    assert q_res["BTCUSDT"] == Decimal("0.400000")


def test_f13_quantize_row_down_zero_tolerance_all_float64_orders() -> None:
    """Literal zero-tolerance caps: sum(|w|) <= 1.85 and max(|w|) <= 0.95 across all orders."""
    cases = [
        {"BTCUSDT": 0.832891, "ETHUSDT": 0.930807, "SOLUSDT": 0.086302},
        {"BTCUSDT": 0.95, "ETHUSDT": 0.90, "SOLUSDT": 0.0},
        {"BTCUSDT": -0.99, "ETHUSDT": 0.99, "SOLUSDT": -0.50},
        {"BTCUSDT": 0.950001, "ETHUSDT": -0.950001, "SOLUSDT": 0.25},
        {"BTCUSDT": math.nan, "ETHUSDT": math.inf, "SOLUSDT": -0.50},
    ]
    for raw in cases:
        q = quantize_row_down_zero_tolerance(raw)
        assert set(q.keys()) == {"BTCUSDT", "ETHUSDT", "SOLUSDT"}
        assert sum(abs(v) for v in q.values()) <= Decimal("1.85")
        assert max(abs(v) for v in q.values()) <= Decimal("0.95")
        vals = [abs(float(v)) for v in q.values()]
        for perm in itertools.permutations(vals):
            total = 0.0
            for x in perm:
                total += x
            assert total <= 1.85
        assert max(vals) <= 0.95


# ---------------------------------------------------------------------------
# F11: Lossless feature decimals, 5m->1h parity, and plugin precision
# ---------------------------------------------------------------------------


def test_f11_format_feature_decimal_lossless_and_grammar() -> None:
    assert format_feature_decimal_lossless(None) is None
    assert format_feature_decimal_lossless(math.nan) is None
    assert format_feature_decimal_lossless(math.inf) is None
    assert format_feature_decimal_lossless(-math.inf) is None
    assert format_feature_decimal_lossless(0.0) == "0"
    assert format_feature_decimal_lossless(-0.0) == "0"
    with pytest.raises(StrategyContractError, match="BOOLEAN_AS_DECIMAL"):
        format_feature_decimal_lossless(True)  # type: ignore[arg-type]

    # Bit-for-bit round-trip across normal feature magnitudes (no sci-notation, <= 24 frac digits)
    exact_roundtrip_vals = [
        1.2345678901234567e-5,
        3.4567890123456789e-6,
        9.876543210987654e-7,
        1.2345678901234567e-8,
        0.000123456789012345,
        0.25,
        12345.6789012345,
        -0.0000123456789,
    ]
    for val in exact_roundtrip_vals:
        s = format_feature_decimal_lossless(val)
        assert s is not None
        assert "e" not in s and "E" not in s
        assert DECIMAL_STR_RE.fullmatch(s) is not None
        assert float(Decimal(s)) == val

    # Subnormals / tiny values stay strictly within ABI-V4 24-fraction-digit grammar
    for tiny in (1e-30, 5e-25, 1e-24, 5e-324):
        s = format_feature_decimal_lossless(tiny)
        assert s is not None
        assert "e" not in s and "E" not in s
        assert DECIMAL_STR_RE.fullmatch(s) is not None


def test_f11_aggregate_5m_bars_exact_zero_diff_vs_pandas_panel_formula() -> None:
    """Verify aggregate_5m_bars_for_hour matches pandas groupby().sum() at exact 0.0 diff."""
    five_min_ms = 300_000
    hour_open_ms = 1_700_000_400_000
    hour_end_ms = hour_open_ms + 3_600_000

    # Anchor bar + 12 in-hour bars + 1 excluded future bar
    rng = np.random.default_rng(42)
    closes = 30_000.0 * np.exp(np.cumsum(rng.normal(0.0, 0.002, size=14)))
    bars: list[dict[str, object]] = []
    for i in range(14):
        oms = hour_open_ms + (i - 1) * five_min_ms
        c_i = float(closes[i])
        o_i = float(closes[i - 1]) if i > 0 else c_i * 0.9995
        h_i = max(o_i, c_i) * (1.0 + float(rng.uniform(0.0002, 0.0015)))
        l_i = min(o_i, c_i) * (1.0 - float(rng.uniform(0.0002, 0.0015)))
        bars.append(
            {
                "open_ms": oms,
                "end_ms": oms + five_min_ms,
                "open": o_i,
                "high": h_i,
                "low": l_i,
                "close": c_i,
            }
        )

    a_rv, a_up, a_dn, a_gk, next_oms, next_c = aggregate_5m_bars_for_hour(
        bars, hour_open_ms, hour_end_ms, None, math.nan
    )
    assert next_oms == hour_open_ms + 11 * five_min_ms
    assert next_c == bars[12]["close"]

    # Reference pandas groupby().sum() over anchor + 12 in-hour bars (excluding bar 13 future bar)
    df = pd.DataFrame(bars[:13])
    r5 = np.log(np.maximum(df["close"], 1e-12)).diff().fillna(0.0)
    df["rv"] = r5 * r5
    df["up"] = np.where(r5 > 0.0, df["rv"], 0.0)
    df["dn"] = np.where(r5 < 0.0, df["rv"], 0.0)
    df["gk"] = [compute_gk_from_ohlc(r.open, r.high, r.low, r.close) for r in df.itertuples()]
    in_h = df.loc[df["open_ms"] >= hour_open_ms].assign(h=hour_open_ms)
    grp = in_h.groupby("h")[["rv", "up", "dn", "gk"]].sum().iloc[0]

    assert a_rv - float(grp["rv"]) == 0.0
    assert a_up - float(grp["up"]) == 0.0
    assert a_dn - float(grp["dn"]) == 0.0
    assert a_gk - float(grp["gk"]) == 0.0


def test_f11_plugin_extract_bar_features_preserves_exact_decimal_gk() -> None:
    raw_gk_val = 1.2345678901234567e-5
    raw_rv_val = 2.3456789012345678e-5
    raw_up_val = 1.1111111111111111e-5
    raw_dn_val = 1.2345677901234567e-5
    s_gk = format_feature_decimal_lossless(raw_gk_val)
    s_rv = format_feature_decimal_lossless(raw_rv_val)
    s_up = format_feature_decimal_lossless(raw_up_val)
    s_dn = format_feature_decimal_lossless(raw_dn_val)
    assert s_gk is not None and s_rv is not None and s_up is not None and s_dn is not None

    bar = {
        "open_ms": 1_700_000_400_000,
        "end_ms": 1_700_004_000_000,
        "tradable": True,
        "open": "30000",
        "high": "30100",
        "low": "29900",
        "close": "30050",
        "quote_volume": "1000000",
        "taker_buy_volume": "500000",
        "taker_sell_volume": "500000",
        "rv_5m": s_rv,
        "up_rv_5m": s_up,
        "dn_rv_5m": s_dn,
        "prem_mean": "0.0001",
        "source": {"gk_5m": s_gk},
    }
    feat = _extract_bar_features(bar, frame_available=True, bars_5m=(), sym_state={})
    assert feat.gk_5m == float(Decimal(s_gk)) == raw_gk_val
    assert feat.rv_5m == float(Decimal(s_rv)) == raw_rv_val
    assert feat.up_rv_5m == float(Decimal(s_up)) == raw_up_val
    assert feat.dn_rv_5m == float(Decimal(s_dn)) == raw_dn_val


# ---------------------------------------------------------------------------
# F1: Reconciled DEFAULT_CATASTROPHE_STOP_V4 spec (0.35 / 0.35 / 0.70)
# ---------------------------------------------------------------------------


def test_f1_default_catastrophe_stop_v4_spec() -> None:
    expected = CatastropheStopSpecV2(
        floor_pct=Decimal("0.35"),
        atr_24h_mult=Decimal("5"),
        max_distance_pct=Decimal("0.35"),
        liquidation_safety_fraction=Decimal("0.70"),
    )
    assert DEFAULT_CATASTROPHE_STOP_V4 == expected
    assert DEFAULT_CATASTROPHE_STOP_V4.compute_stop_price(
        side=1,
        reference_px=Decimal("100"),
        atr_24h=Decimal("2"),
        leverage=Decimal("1.85"),
    ) == Decimal("65.00000000")
    assert DEFAULT_CATASTROPHE_STOP_V4.compute_stop_price(
        side=-1,
        reference_px=Decimal("100"),
        atr_24h=Decimal("2"),
        leverage=Decimal("1.85"),
    ) == Decimal("135.00000000")

