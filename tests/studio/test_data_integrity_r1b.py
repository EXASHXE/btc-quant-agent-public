"""Regression tests for PKG-STUDIO-DATA-INTEGRITY-R1B (signal/execution convergence & zero lookahead)."""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from quant_research.step4.universe import DEV_24_SYMBOLS
from quant_research.studio.data import market

H = 3_600_000
T0 = 1704067200000  # 2024-01-01 00:00:00 UTC


def _write_fixture_panel(root: Path, panel_key: str, manifest_sha: str) -> str:
    rows = []
    for sym in sorted(DEV_24_SYMBOLS):
        for i in range(6):
            ts = T0 + i * H
            rows.append(
                {
                    "decision_ms": ts,
                    "symbol": sym,
                    "open": 100.0,
                    "high": 101.0,
                    "low": 99.0,
                    "close": 100.5,
                    "quote_volume": 1e7,
                    "taker_buy_volume": 5e4,
                    "taker_sell_volume": 5e4,
                    "rv_5m": 1e-4,
                    "up_rv_5m": 5e-5,
                    "dn_rv_5m": 5e-5,
                    "gk_5m": 1e-4,
                    "mark_ready": True,
                    "prem_mean": 0.0,
                    "funding_rate_hour": 0.0,
                    "spot_taker_buy_volume": 2e4,
                    "spot_taker_sell_volume": 2e4,
                    "spot_ready": True,
                    "venue_tradable": True,
                    "bar_valid": True,
                    "hard_ceiling_vetoed": False,
                    "next_5m_open": 99999.0,
                    "next_5m_vol": 0.0,
                    "next_5m_avail_ms": ts + 300_000,
                    "v2_fill_valid": False,
                    "v2_fill_slot_ms": ts + 300_000,
                }
            )
    p_path = root / f"shared_panel_1h_{panel_key}.parquet"
    pq.write_table(pa.Table.from_pandas(pd.DataFrame(rows), preserve_index=False), p_path)
    p_sha = market.file_hash(p_path)
    envelope = {
        "cache_key": panel_key,
        "manifest_sha256": manifest_sha,
        "payload": {
            "start_ms": int(market.DEV[0]),
            "end_ms": int(market.DEV[1]),
            "symbols": list(DEV_24_SYMBOLS),
            "cache_key": panel_key,
            "manifest_sha256": manifest_sha,
            "panel_parquet_sha256": p_sha,
        },
    }
    (root / f"shared_panel_meta_{panel_key}.json").write_text(json.dumps(envelope))
    return p_sha


def test_signal_execution_manifest_binding_fail_closed(tmp_path: Path, monkeypatch):
    p_sha = _write_fixture_panel(tmp_path, market.PANEL_V2_KEY, market.PANEL_V2_MANIFEST)
    monkeypatch.setattr(market, "PANEL_V2_SHA", p_sha)

    # Mismatched active manifest MUST fail closed
    monkeypatch.setattr(market, "get_manifest_digest", lambda: market.PANEL_V1_MANIFEST)
    with pytest.raises(ValueError, match="signal/execution manifest mismatch"):
        market.reference_panel(tmp_path, ["BTCUSDT"], (T0, T0 + 4 * H))

    # Matched active manifest MUST succeed and strip all forbidden future columns
    monkeypatch.setattr(market, "get_manifest_digest", lambda: market.PANEL_V2_MANIFEST)
    assert market.active_panel_sha() == p_sha
    for kwargs in (
        {"rotation": False},
        {"rotation": True},
        {"extended": True},
        {"swarm": True},
    ):
        df = market.reference_panel(tmp_path, ["BTCUSDT"], (T0, T0 + 4 * H), **kwargs)
        assert not (market.FORBIDDEN_CAUSAL_COLS & set(df.columns))


def test_reference_panel_missing_or_wrong_manifest_fails_closed(tmp_path: Path, monkeypatch):
    # Missing manifest_sha256 on v2 panel MUST fail closed (P2-01)
    v2_dir = tmp_path / "v2_missing"
    v2_dir.mkdir()
    p_sha_v2 = _write_fixture_panel(v2_dir, market.PANEL_V2_KEY, market.PANEL_V2_MANIFEST)
    meta_v2 = v2_dir / f"shared_panel_meta_{market.PANEL_V2_KEY}.json"
    env_v2 = json.loads(meta_v2.read_text())
    env_v2.pop("manifest_sha256")
    meta_v2.write_text(json.dumps(env_v2))
    monkeypatch.setattr(market, "PANEL_V2_SHA", p_sha_v2)
    monkeypatch.setattr(market, "get_manifest_digest", lambda: market.PANEL_V2_MANIFEST)
    with pytest.raises(ValueError, match="reference panel manifest binding missing or invalid"):
        market.reference_panel(v2_dir, ["BTCUSDT"], (T0, T0 + 4 * H))

    # Wrong manifest_sha256 inside v2 meta MUST fail closed (P2-01)
    env_v2["manifest_sha256"] = market.PANEL_V1_MANIFEST
    meta_v2.write_text(json.dumps(env_v2))
    with pytest.raises(ValueError, match="reference panel manifest binding missing or invalid"):
        market.reference_panel(v2_dir, ["BTCUSDT"], (T0, T0 + 4 * H))

    # Missing manifest_sha256 on v1 panel MUST also fail closed (P2-01)
    v1_dir = tmp_path / "v1_missing"
    v1_dir.mkdir()
    p_sha_v1 = _write_fixture_panel(v1_dir, market.PANEL_KEY, market.PANEL_V1_MANIFEST)
    meta_v1 = v1_dir / f"shared_panel_meta_{market.PANEL_KEY}.json"
    env_v1 = json.loads(meta_v1.read_text())
    env_v1.pop("manifest_sha256")
    meta_v1.write_text(json.dumps(env_v1))
    monkeypatch.setattr(market, "PANEL_SHA", p_sha_v1)
    monkeypatch.setattr(market, "get_manifest_digest", lambda: market.PANEL_V1_MANIFEST)
    with pytest.raises(ValueError, match="reference panel manifest binding missing or invalid"):
        market.reference_panel(v1_dir, ["BTCUSDT"], (T0, T0 + 4 * H))


def test_active_panel_sha_unadmitted_manifest_never_falls_back_to_v1(tmp_path: Path, monkeypatch):
    # P2-02: intermediate / custom manifest must not masquerade as PANEL_SHA (v1)
    r1_manifest = "fc70047f34bbc4aa0a64450cac7ff84dcc8ea996a9d2cd06133aedf8b14fcd67"
    monkeypatch.setattr(market, "get_manifest_digest", lambda: market.PANEL_V1_MANIFEST)
    assert market.active_panel_sha() == market.PANEL_SHA
    monkeypatch.setattr(market, "get_manifest_digest", lambda: market.PANEL_V2_MANIFEST)
    assert market.active_panel_sha() == market.PANEL_V2_SHA
    monkeypatch.setattr(market, "get_manifest_digest", lambda: r1_manifest)
    got = market.active_panel_sha()
    assert got == f"unadmitted:{r1_manifest}"
    assert got not in (market.PANEL_SHA, market.PANEL_V2_SHA)

    # Loading either v1 or v2 panel under an unadmitted manifest MUST fail closed
    p_sha = _write_fixture_panel(tmp_path, market.PANEL_V2_KEY, market.PANEL_V2_MANIFEST)
    monkeypatch.setattr(market, "PANEL_V2_SHA", p_sha)
    with pytest.raises(ValueError, match="signal/execution manifest mismatch"):
        market.reference_panel(tmp_path, ["BTCUSDT"], (T0, T0 + 4 * H))


def test_sdk_strategies_never_read_execution_future_columns():
    sdk_dir = Path(market.__file__).resolve().parents[1] / "sdk"
    forbidden = ("next_5m_open", "next_5m_vol", "next_5m_avail_ms", "v2_fill_valid", "v2_fill_slot_ms")
    for py_file in sorted(sdk_dir.glob("*.py")):
        src = py_file.read_text()
        for col in forbidden:
            # Allow explicit guard/denylist documentation & assertion in causal_panel.py
            if py_file.name == "causal_panel.py":
                continue
            assert f'"{col}"' not in src and f"'{col}'" not in src, (
                f"Forbidden future column {col} referenced in {py_file.name}"
            )


def test_studio_ref_panel_v2_on_disk_integrity(monkeypatch):
    v2_root = Path("/root/workspace/quant/data/active/studio_ref_panel_v2")
    v2_mf = Path("/root/workspace/quant/evidence/PKG-STUDIO-DATA-INTEGRITY-R1B-20261224/dev_file_manifest_r1b_repaired.json")
    if not v2_root.is_dir() or not v2_mf.is_file():
        pytest.skip("studio_ref_panel_v2 not present on host")
    monkeypatch.setenv("QUANT_DEV_MANIFEST", str(v2_mf))
    df = market.reference_panel(
        v2_root,
        ["BTCUSDT", "ETHUSDT", "SOLUSDT"],
        (1730140800000, 1730156400000),  # 2024-10-28 18:00..22:20 UTC
        swarm=True,
    )
    assert not (market.FORBIDDEN_CAUSAL_COLS & set(df.columns))
    oct21 = df[df["decision_ms"] == 1730149200000]  # 2024-10-28 21:00 UTC
    assert len(oct21) == 3
    assert (oct21["quote_volume"] > 0.0).all()
    assert (oct21["rv_5m"] > 0.0).all()
