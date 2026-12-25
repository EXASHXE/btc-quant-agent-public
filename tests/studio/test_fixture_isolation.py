"""R1-F5 regression: verify Studio cached DEV fixtures isolate per-test mutations."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
import pytest


def test_conftest_isolation_helpers_block_leakage() -> None:
    import importlib.util
    from pathlib import Path

    conftest_path = Path(__file__).with_name("conftest.py")
    spec = importlib.util.spec_from_file_location("_studio_conftest_under_test", conftest_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _freeze_backing_arrays = mod._freeze_backing_arrays
    _isolate_value = mod._isolate_value

    base = {
        "panel": pd.DataFrame({"a": np.array([1.0, 2.0], dtype=np.float64)}),
        "nested": {"BTCUSDT": pd.DataFrame({"open_ms": np.array([10, 20], dtype=np.int64)})},
    }
    _freeze_backing_arrays(base)
    view1 = _isolate_value(base)
    view1["injected_key"] = 123
    view1["panel"]["injected_col"] = 99
    view1["nested"]["BTCUSDT"]["injected_inner"] = 42
    try:
        view1["nested"]["BTCUSDT"].iat[0, 0] = 999
    except (ValueError, TypeError):
        pass

    view2 = _isolate_value(base)
    assert "injected_key" not in view2
    assert "injected_col" not in view2["panel"].columns
    assert "injected_inner" not in view2["nested"]["BTCUSDT"].columns
    assert int(view2["nested"]["BTCUSDT"]["open_ms"].iloc[0]) == 10
    with pytest.raises(ValueError, match="read-only"):
        view2["panel"]["a"].to_numpy(copy=False)[0] = 999.0


_TAPE_WITNESS_ORIG: dict[str, int] = {}


@pytest.mark.l2_golden
def test_cached_dev_fixtures_mutation_writer(
    dev_panel_full: Any,
    dev_s2_tables: dict[str, Any],
    dev_v4_exports: dict[str, Any],
    dev_tape_full: dict[str, Any],
) -> None:
    dev_panel_full["__r1_f5_injected_col__"] = 1
    dev_s2_tables["__r1_f5_injected_s2__"] = "mutated"
    dev_v4_exports["__r1_f5_injected_export__"] = "mutated"
    dev_tape_full["__r1_f5_injected_tape__"] = "mutated"
    dev_tape_full["raw_5m_perp_by_symbol"]["__r1_f5_injected_sym__"] = "mutated"

    # Astra R2 R1-F5 witness: cell-level mutation via df.iat on nested tape & panel frames
    perp_df = dev_tape_full["raw_5m_perp_by_symbol"]["BTCUSDT"]
    mark_df = dev_tape_full["raw_5m_mark_by_symbol"]["BTCUSDT"]
    col_i = perp_df.columns.get_loc("open_ms")
    mark_i = mark_df.columns.get_loc("open_ms")
    panel_i = dev_panel_full.columns.get_loc("decision_ms")
    _TAPE_WITNESS_ORIG["perp_open_ms"] = int(perp_df.iat[0, col_i])
    _TAPE_WITNESS_ORIG["mark_open_ms"] = int(mark_df.iat[0, mark_i])
    _TAPE_WITNESS_ORIG["panel_decision_ms"] = int(dev_panel_full.iat[0, panel_i])

    for df, idx, orig in (
        (perp_df, col_i, _TAPE_WITNESS_ORIG["perp_open_ms"]),
        (mark_df, mark_i, _TAPE_WITNESS_ORIG["mark_open_ms"]),
        (dev_panel_full, panel_i, _TAPE_WITNESS_ORIG["panel_decision_ms"]),
    ):
        try:
            df.iat[0, idx] = orig + 1
        except (ValueError, TypeError):
            pass


@pytest.mark.l2_golden
def test_cached_dev_fixtures_mutation_observer_sees_clean_state(
    dev_panel_full: Any,
    dev_s2_tables: dict[str, Any],
    dev_v4_exports: dict[str, Any],
    dev_tape_full: dict[str, Any],
) -> None:
    assert "__r1_f5_injected_col__" not in dev_panel_full.columns
    assert "__r1_f5_injected_s2__" not in dev_s2_tables
    assert "__r1_f5_injected_export__" not in dev_v4_exports
    assert "__r1_f5_injected_tape__" not in dev_tape_full
    assert "__r1_f5_injected_sym__" not in dev_tape_full["raw_5m_perp_by_symbol"]

    # Confirm zero cell-level leakage across tests and intact PreparedMarketTape identity check
    if _TAPE_WITNESS_ORIG:
        assert int(dev_tape_full["raw_5m_perp_by_symbol"]["BTCUSDT"]["open_ms"].iloc[0]) == (
            _TAPE_WITNESS_ORIG["perp_open_ms"]
        )
        assert int(dev_tape_full["raw_5m_mark_by_symbol"]["BTCUSDT"]["open_ms"].iloc[0]) == (
            _TAPE_WITNESS_ORIG["mark_open_ms"]
        )
        assert int(dev_panel_full["decision_ms"].iloc[0]) == _TAPE_WITNESS_ORIG["panel_decision_ms"]
    dev_tape_full["prepared_tape"]._check(
        dev_tape_full["raw_5m_perp_by_symbol"],
        dev_tape_full["raw_5m_mark_by_symbol"],
    )
