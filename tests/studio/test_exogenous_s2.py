"""Offline unit tests for S2 PIT exogenous feed, NYSE calendar, and light S1 panel hooks."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from quant_research.step4.dev_loader import HoldoutBoundaryError
from quant_research.studio.data import (
    admit_exogenous_manifest,
    feed_provenance,
    load_exogenous_bundle,
    load_panel,
    nyse_session_bounds_ms,
    sha256_json,
)
from quant_research.studio.data import exogenous as exog_mod
from quant_research.studio.data import panel as panel_mod
from quant_research.studio.data.exogenous import (
    ACTIVE_DEV_END_MS,
    EXOGENOUS_ROOT_ENV,
    HARD_WALL_MS,
    HOUR_MS,
    align_asof,
    is_nyse_trading_day,
    macro_event_features,
    nyse_close_available_ms,
    nyse_early_closes,
    nyse_holidays,
)

UTC = dt.UTC
S = "BTCUSDT"
T0 = 1704067200000  # 2024-01-01T00:00:00Z


def _utc_ms(y: int, m: int, d: int, hh: int = 0, mm: int = 0) -> int:
    return int(dt.datetime(y, m, d, hh, mm, tzinfo=UTC).timestamp() * 1000)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_exog_fixture(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    vix_df = pd.DataFrame(
        {
            "event_ms": [_utc_ms(2024, 1, 2, 21, 0), _utc_ms(2024, 1, 3, 21, 0)],
            "available_ms": [_utc_ms(2024, 1, 2, 21, 30), _utc_ms(2024, 1, 3, 21, 30)],
            "value": [13.2, 14.5],
        }
    )
    vix_path = root / "vix.parquet"
    vix_df.to_parquet(vix_path, index=False)

    cal_df = pd.DataFrame(
        {
            "event_type": ["FOMC", "CPI"],
            "event_date_et": ["2024-01-03", "2024-01-04"],
            "event_ms": [_utc_ms(2024, 1, 3, 19, 0), _utc_ms(2024, 1, 4, 13, 30)],
            "available_ms": [_utc_ms(2023, 12, 1, 0, 0), _utc_ms(2023, 12, 1, 0, 0)],
        }
    )
    cal_path = root / "macro_calendar.parquet"
    cal_df.to_parquet(cal_path, index=False)

    manifest = {
        "schema_version": "exogenous_s2_v1",
        "active_dev_end_ms": ACTIVE_DEV_END_MS,
        "hard_wall_ms": HARD_WALL_MS,
        "series": {
            "vix": {
                "status": "OK",
                "filename": "vix.parquet",
                "sha256": _sha256(vix_path),
                "rows": 2,
                "max_event_ms": int(vix_df["event_ms"].max()),
                "max_available_ms": int(vix_df["available_ms"].max()),
            },
            "missing_feed": {"status": "UNAVAILABLE", "error": "HTTP 404"},
        },
        "calendar": {
            "status": "OK",
            "filename": "macro_calendar.parquet",
            "sha256": _sha256(cal_path),
            "rows": 2,
            "max_event_ms": int(cal_df["event_ms"].max()),
            "max_available_ms": int(cal_df["available_ms"].max()),
        },
    }
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root


def test_nyse_calendar_dst_holidays_and_early_closes():
    # Spring forward 2024-03-10: EST (UTC-5) -> EDT (UTC-4)
    assert nyse_session_bounds_ms(dt.date(2024, 3, 8)) == (
        _utc_ms(2024, 3, 8, 14, 30),
        _utc_ms(2024, 3, 8, 21, 0),
    )
    assert nyse_close_available_ms(dt.date(2024, 3, 8), 30) == _utc_ms(2024, 3, 8, 21, 30)
    assert nyse_session_bounds_ms(dt.date(2024, 3, 11)) == (
        _utc_ms(2024, 3, 11, 13, 30),
        _utc_ms(2024, 3, 11, 20, 0),
    )
    assert nyse_close_available_ms(dt.date(2024, 3, 11), 30) == _utc_ms(2024, 3, 11, 20, 30)

    # Fall back 2024-11-03: EDT (UTC-4) -> EST (UTC-5)
    assert nyse_close_available_ms(dt.date(2024, 11, 1), 30) == _utc_ms(2024, 11, 1, 20, 30)
    assert nyse_close_available_ms(dt.date(2024, 11, 4), 30) == _utc_ms(2024, 11, 4, 21, 30)

    # Weekends & holidays
    assert not is_nyse_trading_day(dt.date(2024, 3, 9))
    assert not is_nyse_trading_day(dt.date(2024, 3, 10))
    assert nyse_session_bounds_ms(dt.date(2024, 3, 9)) is None
    with pytest.raises(ValueError, match="not an NYSE trading day"):
        nyse_close_available_ms(dt.date(2024, 3, 9))

    for hol in (
        dt.date(2024, 1, 1),   # New Year's
        dt.date(2024, 1, 15),  # MLK
        dt.date(2024, 3, 29),  # Good Friday
        dt.date(2024, 6, 19),  # Juneteenth
        dt.date(2024, 7, 4),   # Independence Day
        dt.date(2024, 11, 28), # Thanksgiving
        dt.date(2024, 12, 25), # Christmas
        dt.date(2025, 1, 9),   # Jimmy Carter National Day of Mourning
    ):
        assert hol in nyse_holidays(hol.year)
        assert not is_nyse_trading_day(hol)

    # Early closes (13:00 ET)
    assert dt.date(2024, 7, 3) in nyse_early_closes(2024)
    assert nyse_session_bounds_ms(dt.date(2024, 7, 3))[1] == _utc_ms(2024, 7, 3, 17, 0)
    assert dt.date(2024, 11, 29) in nyse_early_closes(2024)
    assert nyse_close_available_ms(dt.date(2024, 11, 29), 30) == _utc_ms(2024, 11, 29, 18, 30)
    assert dt.date(2024, 12, 24) in nyse_early_closes(2024)


def test_align_asof_zero_lookahead_and_readonly():
    avail = np.array([_utc_ms(2024, 1, 2, 21, 30), _utc_ms(2024, 1, 3, 21, 30)], dtype=np.int64)
    vals = np.array([13.2, 14.5], dtype=np.float64)
    dec = np.array(
        [
            _utc_ms(2024, 1, 2, 21, 29),  # 1m before release -> NaN (zero lookahead!)
            _utc_ms(2024, 1, 2, 21, 30),  # exact release -> 13.2, age=0h
            _utc_ms(2024, 1, 3, 21, 29),  # 1m before 2nd release -> still 13.2
            _utc_ms(2024, 1, 3, 21, 30),  # exact 2nd release -> 14.5, age=0h
            _utc_ms(2024, 1, 6, 21, 30),  # 72h later -> stale under 48h cap
        ],
        dtype=np.int64,
    )
    out, age, mask = align_asof(dec, avail, vals, max_staleness_hours=48.0)
    assert np.isnan(out[0]) and not mask[0]
    assert out[1] == pytest.approx(13.2) and age[1] == pytest.approx(0.0) and mask[1]
    assert out[2] == pytest.approx(13.2) and mask[2]
    assert out[3] == pytest.approx(14.5) and age[3] == pytest.approx(0.0) and mask[3]
    assert out[4] == pytest.approx(14.5) and age[4] == pytest.approx(72.0) and not mask[4]

    for arr in (out, age, mask):
        assert not arr.flags.writeable
        with pytest.raises(ValueError):
            arr[0] = 0


def test_macro_event_features_causal_windows():
    ev_ms = _utc_ms(2024, 1, 3, 19, 0)
    df = pd.DataFrame(
        {
            "event_type": ["FOMC"],
            "event_ms": [ev_ms],
            "available_ms": [_utc_ms(2024, 1, 3, 0, 0)],
        }
    )
    dec = np.array(
        [
            _utc_ms(2024, 1, 2, 23, 0),  # before schedule available_ms -> False
            _utc_ms(2024, 1, 3, 10, 0),  # 9h before FOMC -> pre_24h=True, post_24h=False
            ev_ms,                       # exact release -> pre=False, post=True
            ev_ms + 24 * HOUR_MS,        # 24h after -> post=True
            ev_ms + 25 * HOUR_MS,        # 25h after -> post=False
        ],
        dtype=np.int64,
    )
    feats = macro_event_features(dec, df, pre_hours=(24,), post_hours=(24,))
    assert list(feats["is_pre_fomc_24h"]) == [False, True, False, False, False]
    assert list(feats["is_post_fomc_24h"]) == [False, False, True, True, False]
    assert list(feats["is_pre_any_24h"]) == [False, True, False, False, False]
    for arr in feats.values():
        assert not arr.flags.writeable


@pytest.mark.parametrize("bad_ts", [ACTIVE_DEV_END_MS, HARD_WALL_MS, HARD_WALL_MS + 1000])
def test_hard_wall_and_april_2026_denial(tmp_path, bad_ts):
    with pytest.raises(HoldoutBoundaryError):
        align_asof(np.array([bad_ts]), np.array([T0]), np.array([1.0]))
    with pytest.raises(HoldoutBoundaryError):
        align_asof(np.array([T0]), np.array([bad_ts]), np.array([1.0]))

    root = _make_exog_fixture(tmp_path / "wall")
    mpath = root / "manifest.json"
    doc = json.loads(mpath.read_text())
    doc["series"]["vix"]["max_available_ms"] = bad_ts
    mpath.write_text(json.dumps(doc))
    with pytest.raises(HoldoutBoundaryError):
        admit_exogenous_manifest(root)


def test_manifest_tamper_symlink_and_traversal_rejection(tmp_path, monkeypatch):
    root = _make_exog_fixture(tmp_path / "exog")
    # Valid admission via env var
    monkeypatch.setenv(EXOGENOUS_ROOT_ENV, str(root))
    bundle = load_exogenous_bundle(np.array([_utc_ms(2024, 1, 3, 22, 0)]))
    assert bundle["series"]["vix"]["value"][0] == pytest.approx(14.5)
    assert not bundle["series"]["vix"]["value"].flags.writeable
    with pytest.raises(ValueError, match="not available"):
        load_exogenous_bundle(np.array([_utc_ms(2024, 1, 3, 22, 0)]), series=("missing_feed",))

    # Unset env var + no explicit root -> ValueError
    monkeypatch.delenv(EXOGENOUS_ROOT_ENV)
    with pytest.raises(ValueError, match="QUANT_EXOGENOUS_ROOT"):
        admit_exogenous_manifest(None)

    # Path traversal '..' rejected
    with pytest.raises(ValueError, match="Unsafe path"):
        admit_exogenous_manifest(str(root / ".." / "exog"))

    # Symlink root rejected
    link_root = tmp_path / "exog_link"
    link_root.symlink_to(root)
    with pytest.raises(ValueError, match="Unsafe or missing exogenous root"):
        admit_exogenous_manifest(link_root)

    # SHA-256 tamper rejected
    (root / "vix.parquet").write_bytes((root / "vix.parquet").read_bytes() + b"\x00")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        admit_exogenous_manifest(root)

    # Symlink file inside root rejected
    root2 = _make_exog_fixture(tmp_path / "exog2")
    real_vix = tmp_path / "external_vix.parquet"
    (root2 / "vix.parquet").rename(real_vix)
    (root2 / "vix.parquet").symlink_to(real_vix)
    with pytest.raises(ValueError, match="Unsafe or missing exogenous file"):
        admit_exogenous_manifest(root2)


def test_s1_provenance_and_panel_backward_compatibility(tmp_path, monkeypatch):
    # Verify all 8 opt-in S1 fields + provenance flags
    expected_s1 = {
        "taker_buy_volume",
        "taker_sell_volume",
        "spot_taker_buy_volume",
        "spot_taker_sell_volume",
        "prem_mean",
        "oi_value_usdt",
        "count_long_short_ratio",
        "taker_ls_vol_ratio",
    }
    assert expected_s1 <= set(panel_mod.FEED_SPECS)

    prov = feed_provenance(
        ("taker_buy_volume", "spot_taker_sell_volume", "prem_mean", "oi_value_usdt", "funding")
    )
    assert prov["taker_buy_volume"]["signal_release_verified"] is True
    assert prov["taker_buy_volume"]["unverified_latency"] is False
    assert prov["spot_taker_sell_volume"]["signal_release_verified"] is True
    assert prov["prem_mean"]["signal_release_verified"] is True
    assert prov["oi_value_usdt"]["signal_release_verified"] is False
    assert prov["oi_value_usdt"]["unverified_latency"] is True
    assert prov["funding"]["signal_release_verified"] is False
    assert prov["funding"]["unverified_latency"] is True

    # Offline mock of base_panel + load_scoped_dev_dataset for load_panel() compatibility
    t = np.array([_utc_ms(2024, 1, 2, 20, 0) + i * 300_000 for i in range(48)], dtype=np.int64)
    bars = pd.DataFrame(
        {
            "open_ms": t,
            "close_ms": t + 300_000,
            "available_ms": t + 300_000,
            "open": 43000.0,
            "high": 43010.0,
            "low": 42990.0,
            "close": 43000.0,
            "volume": 100.0,
            "quote_volume": 4_300_000.0,
        }
    )
    window = (_utc_ms(2024, 1, 2, 20, 0), _utc_ms(2024, 1, 3, 0, 0))
    base = panel_mod.MarketPanel.from_frames({S: bars}, decision_clock="1h", window=window)
    monkeypatch.setattr(panel_mod, "base_panel", lambda *a, **kw: base)

    def fake_dev_dataset(bound, sym, dataset, market_type="perp", frame="5m", columns=()):
        col = columns[0]
        return pd.DataFrame({"available_ms": t + 300_000, col: np.linspace(1.0, 2.0, len(t))})

    monkeypatch.setattr(panel_mod, "load_scoped_dev_dataset", fake_dev_dataset)

    # 1) Default call preserves exact backward-compatible fingerprint
    p_default = load_panel([S], "1h", window)
    assert p_default.fingerprint == sha256_json([base.fingerprint, ()])
    assert dict(p_default.feed_provenance) == {}

    # 2) Opt-in S1 + S2 exogenous call
    exog_root = _make_exog_fixture(tmp_path / "exog_panel")
    p_s12 = load_panel(
        [S],
        "1h",
        window,
        feeds=("taker_buy_volume", "oi_value_usdt", "funding"),
        exogenous_root=exog_root,
        exogenous_series=("vix",),
        include_calendar=True,
    )
    d = p_s12.decision[S]
    assert "taker_buy_volume" in d and "oi_value_usdt" in d and "funding" in d
    assert "exog_vix" in d and "exog_vix_age_h" in d and "exog_vix_avail" in d
    assert "cal_is_pre_fomc_24h" in d
    assert not d["exog_vix"].flags.writeable
    assert p_s12.feed_provenance["oi_value_usdt"]["unverified_latency"] is True
    assert p_s12.feed_provenance["funding"]["signal_release_verified"] is False
    assert p_s12.feed_provenance["taker_buy_volume"]["signal_release_verified"] is True
    assert p_s12.exogenous_provenance["manifest_sha256"] == _sha256(exog_root / "manifest.json")
    assert p_s12.fingerprint != p_default.fingerprint
    # Ensure exog_vix is NaN at 20:00 and 21:00 UTC (release is 21:30 UTC), and 13.2 at 22:00 UTC
    assert np.isnan(d["exog_vix"][0]) and np.isnan(d["exog_vix"][1])
    assert d["exog_vix"][2] == pytest.approx(13.2)
    assert exog_mod.EXOGENOUS_ROOT_ENV == "QUANT_EXOGENOUS_ROOT"
