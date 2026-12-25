from __future__ import annotations

import importlib.util
import os
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any

import numpy as np
import pandas as pd
import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_QR_SRC = _REPO_ROOT / "packages/quant_research/src"
_QC_SRC = _REPO_ROOT / "packages/quant_core/src"
if str(_QR_SRC) not in sys.path:
    sys.path.insert(0, str(_QR_SRC))
if importlib.util.find_spec("quant_core") is None and str(_QC_SRC) not in sys.path:
    sys.path.insert(0, str(_QC_SRC))

FULL_DEV_START_MS: int = 1_640_995_200_000  # 2022-01-01T00:00:00Z
FINALISTS: tuple[str, ...] = ("SP2_DEFENSIVE_RB5_R1B_3M", "SP2_BALANCED_RB5_R1B_3M")
CAPITAL_MODES: tuple[int | None, ...] = (500, 1000, 2000, 5000, None)


def _freeze_backing_arrays(obj: Any) -> None:
    """Mark numpy backing arrays non-writeable in-place so cached data cannot be silently mutated."""
    if isinstance(obj, np.ndarray):
        try:
            obj.flags.writeable = False
        except ValueError:
            pass
    elif isinstance(obj, pd.DataFrame):
        for col in obj.columns:
            arr = obj[col].to_numpy(copy=False)
            if isinstance(arr, np.ndarray):
                try:
                    arr.flags.writeable = False
                except ValueError:
                    pass
    elif isinstance(obj, Mapping):
        for v in obj.values():
            _freeze_backing_arrays(v)
    elif hasattr(obj, "__dict__"):
        for v in vars(obj).values():
            if isinstance(v, np.ndarray):
                try:
                    v.flags.writeable = False
                except ValueError:
                    pass


def _isolate_value(obj: Any) -> Any:
    """Return a cheap test-local isolated view (zero-copy DataFrame headers + fresh mappings)."""
    if isinstance(obj, pd.DataFrame):
        return obj.copy(deep=False)
    if isinstance(obj, Mapping):
        return {k: _isolate_value(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_isolate_value(v) for v in obj]
    return obj


def resolve_dev_paths() -> tuple[Path, Path, Path] | None:
    ref_p = Path(os.environ.get("REF", "/root/workspace/quant/data/active/studio_ref_panel_v2"))
    exog_p = Path(
        os.environ.get("QUANT_EXOGENOUS_ROOT", "/root/workspace/quant/data/active/exogenous_s2_v1")
    )
    mf_p = Path(
        os.environ.get(
            "QUANT_DEV_MANIFEST",
            "/root/workspace/quant/evidence/PKG-STUDIO-DATA-INTEGRITY-R1B-20261224/dev_file_manifest_r1b_repaired.json",
        )
    )
    if ref_p.is_dir() and exog_p.is_dir() and mf_p.is_file():
        return ref_p, exog_p, mf_p
    return None


@pytest.fixture(scope="session")
def dev_env() -> Iterator[tuple[Path, Path, Path]]:
    """Resolve and bind local read-only DEV paths once per session (restored on teardown)."""
    from quant_research.studio.data.exogenous import ACTIVE_DEV_END_MS, HARD_WALL_MS

    paths = resolve_dev_paths()
    if paths is None:
        pytest.skip("requires local read-only DEV studio_ref_panel_v2 and exogenous_s2_v1")
    ref_p, exog_p, mf_p = paths

    assert ACTIVE_DEV_END_MS == 1_775_001_600_000
    assert ACTIVE_DEV_END_MS < HARD_WALL_MS

    prev_env = {
        k: os.environ.get(k) for k in ("QUANT_DEV_MANIFEST", "QUANT_EXOGENOUS_ROOT", "REF")
    }
    os.environ["QUANT_DEV_MANIFEST"] = str(mf_p)
    os.environ["QUANT_EXOGENOUS_ROOT"] = str(exog_p)
    os.environ["REF"] = str(ref_p)
    try:
        yield ref_p, exog_p, mf_p
    finally:
        for k, v in prev_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@pytest.fixture(scope="session")
def _session_dev_panel_full(dev_env: tuple[Path, Path, Path]) -> pd.DataFrame:
    """Private session-cached full 4.25yr DEV studio_ref_panel_v2 (read-only backing arrays)."""
    from quant_research.studio.data import MAJORS_3
    from quant_research.studio.data.exogenous import ACTIVE_DEV_END_MS
    from quant_research.studio.data.market import reference_panel

    ref_p, _exog_p, _mf_p = dev_env
    panel_full = reference_panel(
        ref_p, MAJORS_3, (FULL_DEV_START_MS, ACTIVE_DEV_END_MS), False, extended=True, swarm=True
    )
    assert int(panel_full["decision_ms"].max()) < ACTIVE_DEV_END_MS
    _freeze_backing_arrays(panel_full)
    return panel_full


@pytest.fixture(scope="function")
def dev_panel_full(_session_dev_panel_full: pd.DataFrame) -> pd.DataFrame:
    """Test-isolated view of the full 4.25yr DEV panel (column/index edits cannot leak)."""
    return _session_dev_panel_full.copy(deep=False)


@pytest.fixture(scope="session")
def _session_dev_s2_tables(dev_env: tuple[Path, Path, Path]) -> Mapping[str, pd.DataFrame]:
    """Private session-cached verified S2 exogenous tables strictly < ACTIVE_DEV_END_MS."""
    from quant_research.studio.data.exogenous import ACTIVE_DEV_END_MS
    from quant_research.studio.export.verify_portfolio_v2_parity import load_s2_tables_for_export

    _ref_p, exog_p, _mf_p = dev_env
    s2_tables = load_s2_tables_for_export(exogenous_root=exog_p)
    for sname, sdf in s2_tables.items():
        assert int(sdf["available_ms"].max()) < ACTIVE_DEV_END_MS, f"S2 {sname} crossed DEV wall"
        _freeze_backing_arrays(sdf)
    return MappingProxyType(s2_tables)


@pytest.fixture(scope="function")
def dev_s2_tables(_session_dev_s2_tables: Mapping[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    """Test-isolated mapping of shallow-copied S2 tables (writes cannot leak across tests)."""
    return {k: df.copy(deep=False) for k, df in _session_dev_s2_tables.items()}


@pytest.fixture(scope="session")
def _session_dev_v4_exports(
    dev_env: tuple[Path, Path, Path], tmp_path_factory: pytest.TempPathFactory
) -> Mapping[str, tuple[Path, Any]]:
    """Private session-cached standalone pure-stdlib exports for DEF-3M and BAL-3M."""
    from quant_research.studio.export import export_portfolio_v2

    _ref_p, exog_p, _mf_p = dev_env
    export_root = tmp_path_factory.mktemp("studio_v4_exports")
    exports: dict[str, tuple[Path, Any]] = {}
    for sid in FINALISTS:
        out_dir = export_root / sid
        manifest = export_portfolio_v2(
            sid, out_dir, quant_core_path=_QC_SRC, exogenous_root=exog_p
        )
        exports[sid] = (out_dir, manifest)
    return MappingProxyType(exports)


@pytest.fixture(scope="function")
def dev_v4_exports(
    _session_dev_v4_exports: Mapping[str, tuple[Path, Any]],
) -> dict[str, tuple[Path, Any]]:
    """Test-isolated shallow copy of V4 exports mapping (key edits cannot leak across tests)."""
    return dict(_session_dev_v4_exports)


@pytest.fixture(scope="session")
def _session_dev_full_4y_weights(
    dev_env: tuple[Path, Path, Path], _session_dev_panel_full: pd.DataFrame
) -> Mapping[tuple[str, int | None], tuple[Any, np.ndarray]]:
    """Private session-cached full 4.25yr Research weight matrices across all 2 x 5 modes."""
    from quant_research.studio.sdk.plugins.spack2_portfolio import (
        compute_spack2_portfolio_weights,
        get_finalist_portfolio_params,
    )

    _ref_p, exog_p, _mf_p = dev_env
    full_weights: dict[tuple[str, int | None], tuple[Any, np.ndarray]] = {}
    for sid in FINALISTS:
        for cap in CAPITAL_MODES:
            cap_f = float(cap) if cap is not None else None
            r_params = get_finalist_portfolio_params(sid, capital_usdt=cap_f)
            r_params["exogenous_root"] = str(exog_p)
            c, w_res, _, _ = compute_spack2_portfolio_weights(
                "SPACK2-PORTFOLIO", _session_dev_panel_full, r_params, capital_usdt=cap_f
            )
            w_res.flags.writeable = False
            _freeze_backing_arrays(c)
            full_weights[(sid, cap)] = (c, w_res)
    return MappingProxyType(full_weights)


@pytest.fixture(scope="function")
def dev_full_4y_weights(
    _session_dev_full_4y_weights: Mapping[tuple[str, int | None], tuple[Any, np.ndarray]],
) -> dict[tuple[str, int | None], tuple[Any, np.ndarray]]:
    """Test-isolated shallow mapping of immutable 4.25yr Research weights."""
    return dict(_session_dev_full_4y_weights)


@pytest.fixture(scope="session")
def _session_dev_tape_full(dev_env: tuple[Path, Path, Path]) -> Mapping[str, Any]:
    """Private session-cached full 4.25yr DEV 5m perp + 5m mark tape (read-only backing arrays)."""
    from quant_research.studio.data import MAJORS_3
    from quant_research.studio.data.exogenous import ACTIVE_DEV_END_MS
    from quant_research.studio.engine.replay import prepare

    tape_full = prepare(MAJORS_3, (FULL_DEV_START_MS, ACTIVE_DEV_END_MS), cache=None)
    for sym in MAJORS_3:
        assert int(tape_full["raw_5m_perp_by_symbol"][sym]["open_ms"].max()) < ACTIVE_DEV_END_MS
        assert int(tape_full["raw_5m_mark_by_symbol"][sym]["open_ms"].max()) < ACTIVE_DEV_END_MS
    _freeze_backing_arrays(tape_full)
    return MappingProxyType(tape_full)


@pytest.fixture(scope="function")
def dev_tape_full(_session_dev_tape_full: Mapping[str, Any]) -> Iterator[dict[str, Any]]:
    """Test-isolated view of the full 4.25yr tape preserving PreparedMarketTape source identity.

    Outer dict is freshly copied per test, nested symbol maps are read-only MappingProxyType views
    pointing to the exact source DataFrames required by PreparedMarketTape._check, backing numpy
    arrays are non-writeable, and teardown verifies no consumer mutated the source DataFrame schemas.
    """
    isolated: dict[str, Any] = {}
    tracked_frames: list[tuple[str, pd.DataFrame, tuple[Any, ...], tuple[int, int]]] = []
    for k, v in _session_dev_tape_full.items():
        if isinstance(v, Mapping):
            isolated[k] = MappingProxyType(dict(v))
            for sk, sv in v.items():
                if isinstance(sv, pd.DataFrame):
                    tracked_frames.append((f"{k}[{sk}]", sv, tuple(sv.columns), sv.shape))
        elif isinstance(v, pd.DataFrame):
            isolated[k] = v.copy(deep=False)
        elif isinstance(v, list):
            isolated[k] = list(v)
        else:
            isolated[k] = v

    try:
        yield isolated
    finally:
        mutated: list[str] = []
        for label, df, orig_cols, orig_shape in tracked_frames:
            cur_cols = tuple(df.columns)
            if cur_cols != orig_cols or df.shape != orig_shape:
                mutated.append(f"{label}: cols {orig_cols}->{cur_cols}, shape {orig_shape}->{df.shape}")
                extra = [c for c in cur_cols if c not in orig_cols]
                if extra:
                    df.drop(columns=extra, inplace=True)
        if mutated:
            raise AssertionError(f"Cached dev_tape_full source DataFrame was mutated: {mutated}")
