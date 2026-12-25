"""Offline regression suite for V4-A1 Studio hardening & 5 P2 diagnostic fixes."""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from quant_research.step4.lanes.common import HOUR_MS, FundingCoverageSpec, build_funding_ledger_v2
from quant_research.step4.universe import DEV_24_SYMBOLS
from quant_research.studio.data import market
from quant_research.studio.data.digest import admit_cached_job, sha256_bytes
from quant_research.studio.engine.diagnostics import (
    DAY_MS,
    align_btc_and_portfolio_daily,
    btc_turnover_share_pct,
    compare_fees_and_netting,
    pool_multi_window_daily,
    rank_strategy_rows,
    summarize_jobs_payload,
    utc_close_daily_returns,
    validate_pooled_aggregate,
)

T0 = 1704067200000  # 2024-01-01 00:00:00 UTC


def _build_pair_fixture(root: Path, *, flip_breadth: bool = False) -> dict[str, str]:
    root.mkdir(parents=True, exist_ok=True)
    p_rows = []
    for sym in sorted(DEV_24_SYMBOLS):
        for i in range(4):
            ts = T0 + i * HOUR_MS
            p_rows.append(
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
    b_rows = [
        {
            "decision_ms": T0 + i * HOUR_MS,
            "pct_pos_ret_24h": (1.0 - 0.75) if flip_breadth else 0.75,
        }
        for i in range(4)
    ]
    p_name = f"shared_panel_1h_{market.PANEL_V2_KEY}.parquet"
    b_name = f"shared_breadth_1h_{market.PANEL_V2_KEY}.parquet"
    p_path = root / p_name
    b_path = root / b_name
    pq.write_table(pa.Table.from_pandas(pd.DataFrame(p_rows), preserve_index=False), p_path)
    pq.write_table(pa.Table.from_pandas(pd.DataFrame(b_rows), preserve_index=False), b_path)
    p_sha = sha256_bytes(p_path.read_bytes())
    b_sha = sha256_bytes(b_path.read_bytes())
    meta_path = root / f"shared_panel_meta_{market.PANEL_V2_KEY}.json"
    envelope = {
        "cache_key": market.PANEL_V2_KEY,
        "manifest_sha256": market.PANEL_V2_MANIFEST,
        "payload": {
            "cache_key": market.PANEL_V2_KEY,
            "manifest_sha256": market.PANEL_V2_MANIFEST,
            "start_ms": int(market.DEV[0]),
            "end_ms": int(market.DEV[1]),
            "symbols": list(DEV_24_SYMBOLS),
            "panel_parquet": p_name,
            "panel_parquet_sha256": p_sha,
            "breadth_parquet": b_name,
            "breadth_parquet_sha256": b_sha,
        },
    }
    meta_bytes = json.dumps(envelope, sort_keys=True).encode()
    meta_path.write_bytes(meta_bytes)
    return {
        "panel_name": p_name,
        "breadth_name": b_name,
        "meta_name": meta_path.name,
        "panel_sha": p_sha,
        "breadth_sha": b_sha,
        "meta_sha": sha256_bytes(meta_bytes),
    }


def _rewrite_breadth(root: Path, info: dict[str, str], *, update_meta: bool) -> None:
    b_path = root / info["breadth_name"]
    b_rows = [
        {"decision_ms": T0 + i * HOUR_MS, "pct_pos_ret_24h": 1.0 - 0.75}
        for i in range(4)
    ]
    pq.write_table(pa.Table.from_pandas(pd.DataFrame(b_rows), preserve_index=False), b_path)
    if update_meta:
        meta_path = root / info["meta_name"]
        env = json.loads(meta_path.read_text())
        env["payload"]["breadth_parquet_sha256"] = sha256_bytes(b_path.read_bytes())
        meta_path.write_bytes(json.dumps(env, sort_keys=True).encode())


def test_breadth_admission_roundtrip_and_9_adversarial_rejections(tmp_path: Path, monkeypatch):
    # Positive round-trip: authenticates both streams and returns seal with no future cols
    good_dir = tmp_path / "good"
    info = _build_pair_fixture(good_dir)
    monkeypatch.setattr(market, "PANEL_V2_SHA", info["panel_sha"])
    monkeypatch.setattr(market, "PANEL_V2_META_SHA", info["meta_sha"])
    monkeypatch.setattr(market, "PANEL_V2_BREADTH_SHA", info["breadth_sha"])
    monkeypatch.setattr(market, "get_manifest_digest", lambda: market.PANEL_V2_MANIFEST)

    panel_df, breadth_df, seal = market.reference_panel_and_breadth(
        good_dir, ["BTCUSDT"], (T0, T0 + 4 * HOUR_MS), swarm=True
    )
    assert not (market.FORBIDDEN_CAUSAL_COLS & set(panel_df.columns))
    assert (breadth_df["pct_pos_ret_24h"] == 0.75).all()
    assert seal == {
        "cache_key": market.PANEL_V2_KEY,
        "manifest_sha256": market.PANEL_V2_MANIFEST,
        "meta_sha256": info["meta_sha"],
        "panel_sha256": info["panel_sha"],
        "breadth_sha256": info["breadth_sha"],
    }

    # Ensure parquet decoding NEVER happens on any rejected adversarial input
    monkeypatch.setattr(pq, "read_table", lambda *a, **kw: pytest.fail("decoded before admission"))

    # 1. Flipped pct_pos_ret_24h in breadth parquet (digest mismatch vs metadata & pin)
    c1 = tmp_path / "c1_flip_breadth"
    i1 = _build_pair_fixture(c1)
    _rewrite_breadth(c1, i1, update_meta=False)
    monkeypatch.setattr(market, "PANEL_V2_SHA", i1["panel_sha"])
    monkeypatch.setattr(market, "PANEL_V2_META_SHA", i1["meta_sha"])
    monkeypatch.setattr(market, "PANEL_V2_BREADTH_SHA", i1["breadth_sha"])
    with pytest.raises(ValueError, match="sha256 mismatch"):
        market.reference_panel_and_breadth(c1, ["BTCUSDT"], (T0, T0 + 4 * HOUR_MS))

    # 2. Flipped pct_pos_ret_24h WITH locally rewritten breadth_parquet_sha256 in metadata
    c2 = tmp_path / "c2_flip_breadth_rewritten_meta"
    i2 = _build_pair_fixture(c2)
    _rewrite_breadth(c2, i2, update_meta=True)
    monkeypatch.setattr(market, "PANEL_V2_SHA", i2["panel_sha"])
    monkeypatch.setattr(market, "PANEL_V2_META_SHA", i2["meta_sha"])
    monkeypatch.setattr(market, "PANEL_V2_BREADTH_SHA", i2["breadth_sha"])
    with pytest.raises(ValueError, match="sha256 mismatch"):
        market.reference_panel_and_breadth(c2, ["BTCUSDT"], (T0, T0 + 4 * HOUR_MS))

    # 3. Tampered panel parquet bytes
    c3 = tmp_path / "c3_tamper_panel"
    i3 = _build_pair_fixture(c3)
    (c3 / i3["panel_name"]).write_bytes(b"corrupted-panel-stream")
    monkeypatch.setattr(market, "PANEL_V2_SHA", i3["panel_sha"])
    monkeypatch.setattr(market, "PANEL_V2_META_SHA", i3["meta_sha"])
    monkeypatch.setattr(market, "PANEL_V2_BREADTH_SHA", i3["breadth_sha"])
    with pytest.raises(ValueError, match="sha256 mismatch"):
        market.reference_panel_and_breadth(c3, ["BTCUSDT"], (T0, T0 + 4 * HOUR_MS))

    # 4. Execution manifest drift
    c4 = tmp_path / "c4_manifest_drift"
    i4 = _build_pair_fixture(c4)
    monkeypatch.setattr(market, "PANEL_V2_SHA", i4["panel_sha"])
    monkeypatch.setattr(market, "PANEL_V2_META_SHA", i4["meta_sha"])
    monkeypatch.setattr(market, "PANEL_V2_BREADTH_SHA", i4["breadth_sha"])
    monkeypatch.setattr(market, "get_manifest_digest", lambda: market.PANEL_V1_MANIFEST)
    with pytest.raises(ValueError, match="signal/execution manifest mismatch"):
        market.reference_panel_and_breadth(c4, ["BTCUSDT"], (T0, T0 + 4 * HOUR_MS))
    monkeypatch.setattr(market, "get_manifest_digest", lambda: market.PANEL_V2_MANIFEST)

    # 5. Symlinked breadth parquet
    c5 = tmp_path / "c5_symlink_breadth"
    i5 = _build_pair_fixture(c5)
    real_b = tmp_path / "real_breadth.parquet"
    (c5 / i5["breadth_name"]).rename(real_b)
    (c5 / i5["breadth_name"]).symlink_to(real_b)
    monkeypatch.setattr(market, "PANEL_V2_SHA", i5["panel_sha"])
    monkeypatch.setattr(market, "PANEL_V2_META_SHA", i5["meta_sha"])
    monkeypatch.setattr(market, "PANEL_V2_BREADTH_SHA", i5["breadth_sha"])
    with pytest.raises(ValueError, match="symlinked"):
        market.reference_panel_and_breadth(c5, ["BTCUSDT"], (T0, T0 + 4 * HOUR_MS))

    # 6. Symlinked panel parquet
    c6 = tmp_path / "c6_symlink_panel"
    i6 = _build_pair_fixture(c6)
    real_p = tmp_path / "real_panel.parquet"
    (c6 / i6["panel_name"]).rename(real_p)
    (c6 / i6["panel_name"]).symlink_to(real_p)
    monkeypatch.setattr(market, "PANEL_V2_SHA", i6["panel_sha"])
    monkeypatch.setattr(market, "PANEL_V2_META_SHA", i6["meta_sha"])
    monkeypatch.setattr(market, "PANEL_V2_BREADTH_SHA", i6["breadth_sha"])
    with pytest.raises(ValueError, match="symlinked"):
        market.reference_panel_and_breadth(c6, ["BTCUSDT"], (T0, T0 + 4 * HOUR_MS))

    # 7. Symlinked metadata JSON
    c7 = tmp_path / "c7_symlink_meta"
    i7 = _build_pair_fixture(c7)
    real_m = tmp_path / "real_meta.json"
    (c7 / i7["meta_name"]).rename(real_m)
    (c7 / i7["meta_name"]).symlink_to(real_m)
    monkeypatch.setattr(market, "PANEL_V2_SHA", i7["panel_sha"])
    monkeypatch.setattr(market, "PANEL_V2_META_SHA", i7["meta_sha"])
    monkeypatch.setattr(market, "PANEL_V2_BREADTH_SHA", i7["breadth_sha"])
    with pytest.raises(ValueError, match="symlinked"):
        market.reference_panel_and_breadth(c7, ["BTCUSDT"], (T0, T0 + 4 * HOUR_MS))

    # 8. Ambiguous extra breadth parquet matching glob
    c8 = tmp_path / "c8_ambiguous_breadth"
    i8 = _build_pair_fixture(c8)
    (c8 / "shared_breadth_1h_duplicate.parquet").write_bytes(b"extra")
    monkeypatch.setattr(market, "PANEL_V2_SHA", i8["panel_sha"])
    monkeypatch.setattr(market, "PANEL_V2_META_SHA", i8["meta_sha"])
    monkeypatch.setattr(market, "PANEL_V2_BREADTH_SHA", i8["breadth_sha"])
    with pytest.raises(ValueError, match="ambiguous"):
        market.reference_panel_and_breadth(c8, ["BTCUSDT"], (T0, T0 + 4 * HOUR_MS))

    # 9. Metadata cache_key / inner manifest mismatch (even with caller passing matching meta_sha)
    c9 = tmp_path / "c9_meta_binding_mismatch"
    i9 = _build_pair_fixture(c9)
    meta9_path = c9 / i9["meta_name"]
    env9 = json.loads(meta9_path.read_text())
    env9["payload"]["manifest_sha256"] = market.PANEL_V1_MANIFEST
    meta9_bytes = json.dumps(env9, sort_keys=True).encode()
    meta9_path.write_bytes(meta9_bytes)
    monkeypatch.setattr(market, "PANEL_V2_SHA", i9["panel_sha"])
    monkeypatch.setattr(market, "PANEL_V2_META_SHA", sha256_bytes(meta9_bytes))
    monkeypatch.setattr(market, "PANEL_V2_BREADTH_SHA", i9["breadth_sha"])
    with pytest.raises(ValueError, match="manifest, cache key, or panel hash mismatch"):
        market.reference_panel_and_breadth(c9, ["BTCUSDT"], (T0, T0 + 4 * HOUR_MS))


def test_admit_cached_job_rejects_unbound_drift_and_symlink(tmp_path: Path):
    binding = {"manifest_sha256": "m1", "panel_sha256": "p1", "breadth_sha256": "b1"}
    missing = tmp_path / "missing.json"
    assert admit_cached_job(missing, binding) is None

    unbound = tmp_path / "unbound.json"
    unbound.write_text(json.dumps({"metrics": {"sharpe": 1.0}}))
    with pytest.raises(ValueError, match="unbound cached job"):
        admit_cached_job(unbound, binding)

    drifted = tmp_path / "drifted.json"
    drifted.write_text(json.dumps({"binding": dict(binding, breadth_sha256="b2"), "metrics": {}}))
    with pytest.raises(ValueError, match="binding drift"):
        admit_cached_job(drifted, binding)

    valid = tmp_path / "valid.json"
    valid.write_text(json.dumps({"binding": binding, "metrics": {"sharpe": 1.5}}))
    assert admit_cached_job(valid, binding)["metrics"]["sharpe"] == 1.5

    link = tmp_path / "link.json"
    link.symlink_to(valid)
    with pytest.raises(ValueError, match="symlinked cached job"):
        admit_cached_job(link, binding)


def test_studio_ref_panel_v2_pair_on_disk_integrity(monkeypatch):
    v2_root = Path("/root/workspace/quant/data/active/studio_ref_panel_v2")
    v2_mf = Path(
        "/root/workspace/quant/evidence/PKG-STUDIO-DATA-INTEGRITY-R1B-20261224/dev_file_manifest_r1b_repaired.json"
    )
    if not v2_root.is_dir() or not v2_mf.is_file():
        pytest.skip("studio_ref_panel_v2 not present on host")
    monkeypatch.setenv("QUANT_DEV_MANIFEST", str(v2_mf))
    panel_df, breadth_df, seal = market.reference_panel_and_breadth(
        v2_root,
        ["BTCUSDT", "ETHUSDT", "SOLUSDT"],
        (1730140800000, 1730156400000),
        swarm=True,
    )
    assert not (market.FORBIDDEN_CAUSAL_COLS & set(panel_df.columns))
    assert "pct_pos_ret_24h" in breadth_df.columns
    assert seal["meta_sha256"] == market.PANEL_V2_META_SHA
    assert seal["breadth_sha256"] == market.PANEL_V2_BREADTH_SHA


def _make_3w_jobs(sid: str = "S42_COMP_B1"):
    return [
        {
            "job_id": f"{sid}__{w}",
            "strategy_id": sid,
            "weight_key": sid,
            "window_name": w,
            "capital": 5000,
            "cost_bps": 10,
            "fund_mult": 1,
            "metrics": {
                "valid": True,
                "reconciled": True,
                "peak_dd_pct": dd,
                "n_fills": fills,
                "n_violations": 0,
                "n_rejections": 0,
                "sharpe": sh,
            },
        }
        for w, dd, fills, sh in [
            ("B1_W1", 10.0, 10, 1.9),
            ("B1_W2", 14.0, 12, 0.6),
            ("B1_W3", 12.0, 8, 1.1),
        ]
    ]


def test_pooled_daily_series_and_ranking_rejects_malformed_sets():
    jobs = _make_3w_jobs()
    # Different volatilities across disjoint windows make simple window mean diverge from pooled
    w1 = {f"2023-01-{d:02d}": 0.002 if d % 2 else -0.001 for d in range(1, 21)}
    w2 = {f"2023-04-{d:02d}": 0.020 if d % 2 else -0.019 for d in range(1, 21)}
    w3 = {f"2023-07-{d:02d}": 0.004 if d % 2 else -0.002 for d in range(1, 21)}
    daily_map = {"B1_W1": w1, "B1_W2": w2, "B1_W3": w3}

    pooled = pool_multi_window_daily("S42_COMP_B1", jobs, daily_map)
    all_vals = np.asarray(list(w1.values()) + list(w2.values()) + list(w3.values()), dtype=float)
    exp_sharpe = round(float(all_vals.mean() / all_vals.std(ddof=1) * math.sqrt(365.0)), 3)
    assert pooled["sharpe"] == exp_sharpe
    assert pooled["pooling"] == "pooled_daily_series"
    assert pooled["window"] == "B1_CLEAN_WINDOWS_3W"
    assert pooled["variant_label"] == "base"
    assert pooled["n_days"] == 60
    assert pooled["n_fills"] == 30
    assert pooled["peak_dd_pct"] == 14.0

    # Malformed: missing window
    with pytest.raises(ValueError, match="malformed window set"):
        pool_multi_window_daily("S42_COMP_B1", jobs[:2], daily_map)

    # Malformed: duplicate window
    dup_jobs = [*jobs, dict(jobs[0], job_id="dup")]
    with pytest.raises(ValueError, match="malformed window set"):
        pool_multi_window_daily("S42_COMP_B1", dup_jobs, daily_map)

    # Malformed: overlapping date across windows
    w2_overlap = dict(w2)
    w2_overlap["2023-01-01"] = 0.01
    with pytest.raises(ValueError, match="overlapping date"):
        pool_multi_window_daily("S42_COMP_B1", jobs, {"B1_W1": w1, "B1_W2": w2_overlap, "B1_W3": w3})

    # Variant contamination: capped job excluded from base window set -> incomplete
    capped_jobs = [jobs[0], jobs[1], dict(jobs[2], capped=True)]
    with pytest.raises(ValueError, match="malformed window set"):
        pool_multi_window_daily("S42_COMP_B1", capped_jobs, daily_map)

    # Validate aggregate check
    agg_ok = {
        "valid_all_3w": True,
        "sharpe_3w": exp_sharpe,
        "net_pct_sum_3w": pooled["net_pct"],
        "max_peak_dd_pct_3w": 14.0,
        "n_fills_3w": 30,
        "n_violations_3w": 0,
        "n_rejections_3w": 0,
    }
    assert validate_pooled_aggregate("S42_COMP_B1", jobs, agg_ok)["sharpe"] == exp_sharpe
    with pytest.raises(ValueError, match="disagree"):
        validate_pooled_aggregate("S42_COMP_B1", jobs, dict(agg_ok, n_fills_3w=29))
    with pytest.raises(ValueError, match="non-finite"):
        validate_pooled_aggregate("S42_COMP_B1", jobs, dict(agg_ok, sharpe_3w=float("nan")))

    # Ranking requires explicit window labels and labels capped/lagged variants
    with pytest.raises(ValueError, match="missing explicit window label"):
        rank_strategy_rows([{"strategy_id": "X", "valid": True, "sharpe": 1.2}])

    ranked = rank_strategy_rows(
        [
            pooled,
            {
                "strategy_id": "LAG_VARIANT",
                "valid": True,
                "window": "FULL",
                "sharpe": pooled["sharpe"] - 0.25,
                "capped": True,
                "lag_minutes": 60,
            },
        ]
    )
    assert ranked[0]["rank"] == 1 and ranked[0]["strategy_id"] == "S42_COMP_B1"
    assert ranked[1]["rank"] == 2 and ranked[1]["variant_label"] == "capped+lag_60m"


def _mk_funding_ledger(symbol: str, rows: list[tuple[int, int]], cov_end: int):
    f_df = pd.DataFrame(
        {
            "funding_time_ms": [r[0] for r in rows],
            "funding_rate": [-0.0002] * len(rows),
            "interval_hours": [r[1] for r in rows],
            "available_ms": [r[0] for r in rows],
        }
    )
    # Build fresh 5m mark bars covering each settlement time
    m_rows = [
        {
            "open_ms": r[0] - 300_000,
            "close_ms": r[0],
            "open": 15.0,
            "high": 15.5,
            "low": 14.5,
            "close": 15.0,
            "available_ms": r[0],
        }
        for r in rows
    ]
    cov = FundingCoverageSpec(symbol, rows[0][0], cov_end, "EVIDENCED_COMPLETE")
    return build_funding_ledger_v2(f_df, pd.DataFrame(m_rows), symbol=symbol, coverage_spec=cov)


def test_funding_cadence_transition_reconciled_without_relaxing_real_holes():
    # Exact SOL 2022-11 witness: 1668758400016 (2h) -> 1668787200000 (8h)
    t_prev = 1668758400016
    t_next = 1668787200000
    t_mid_fail_old = 1668765899999
    ledger = _mk_funding_ledger(
        "SOLUSDT",
        [(t_prev - 2 * HOUR_MS, 2), (t_prev, 2), (t_next, 8), (t_next + 8 * HOUR_MS, 8)],
        cov_end=t_next + 8 * HOUR_MS,
    )
    assert ledger.audit.cadence_gap_intervals == ()
    assert ledger.validate_exposure_interval(t_prev, t_mid_fail_old) == (True, ())
    assert ledger.validate_exposure_interval(t_prev, t_next) == (True, ())

    # Real hole at constant 2h cadence (4h gap) MUST still fail
    hole_const = _mk_funding_ledger(
        "SOLUSDT",
        [(t_prev, 2), (t_prev + 4 * HOUR_MS, 2)],
        cov_end=t_prev + 6 * HOUR_MS,
    )
    ok_c, reasons_c = hole_const.validate_exposure_interval(t_prev, t_prev + 3 * HOUR_MS)
    assert not ok_c
    assert any(r.startswith("missing_funding_after:") for r in reasons_c)
    assert any(r.startswith("missing_funding_cadence_gap:") for r in reasons_c)

    # Real hole at 2h -> 8h transition (10h gap) MUST still fail
    hole_trans = _mk_funding_ledger(
        "SOLUSDT",
        [(t_prev, 2), (t_prev + 10 * HOUR_MS, 8)],
        cov_end=t_prev + 12 * HOUR_MS,
    )
    ok_t, reasons_t = hole_trans.validate_exposure_interval(t_prev, t_prev + 3 * HOUR_MS)
    assert not ok_t
    assert any(r.startswith("missing_funding_after:") for r in reasons_t)
    assert any(r.startswith("missing_funding_cadence_gap:") for r in reasons_t)

    # Trailing hole with no subsequent settlement MUST still fail
    tail_hole = _mk_funding_ledger(
        "SOLUSDT",
        [(t_prev, 2)],
        cov_end=t_prev + 6 * HOUR_MS,
    )
    ok_e, reasons_e = tail_hole.validate_exposure_interval(t_prev, t_prev + 3 * HOUR_MS)
    assert not ok_e
    assert any(r.startswith("missing_funding_after:") for r in reasons_e)


def test_btc_turnover_share_validation_never_silent_zero():
    fills = pd.DataFrame(
        {
            "symbol": ["BTCUSDT", "ETHUSDT"],
            "delta_units": [0.5, -10.0],
            "multiplier": [1.0, 1.0],
            "fill_price": [60000.0, 5000.0],
            "turnover_usdt": [30000.0, 50000.0],
        }
    )
    assert btc_turnover_share_pct(fills) == 37.5
    assert btc_turnover_share_pct(fills.iloc[:0]) is None

    # Missing schema raises when strict=True, returns None when strict=False (never 0.0)
    missing_col = fills.drop(columns=["turnover_usdt"])
    with pytest.raises(ValueError, match="missing required turnover schema"):
        btc_turnover_share_pct(missing_col, strict=True)
    assert btc_turnover_share_pct(missing_col, strict=False) is None

    # Mismatched turnover_usdt raises
    bad_val = fills.copy()
    bad_val.loc[0, "turnover_usdt"] = 30010.0
    with pytest.raises(ValueError, match="turnover_usdt mismatch"):
        btc_turnover_share_pct(bad_val)

    # Negative turnover raises
    neg_val = fills.copy()
    neg_val.loc[0, "turnover_usdt"] = -30000.0
    with pytest.raises(ValueError, match="negative turnover_usdt"):
        btc_turnover_share_pct(neg_val)


def test_utc_close_clock_alignment_and_partial_final_day():
    # 2 full days (2023-12-30, 2023-12-31 ending at 2024-01-01 00:00:00 UTC),
    # plus 6 bars into 2024-01-01 (partial final day).
    closes = [T0 - 2 * DAY_MS + (i + 1) * HOUR_MS for i in range(48 + 6)]
    btc_bars = pd.DataFrame(
        {"decision_ms": closes, "close": [40000.0 + i * 100.0 for i in range(len(closes))]}
    )
    port_mtm = pd.DataFrame({"close_ms": closes, "bar_pct": [0.001] * len(closes)})

    btc_daily, port_daily, meta = align_btc_and_portfolio_daily(btc_bars, port_mtm)
    assert meta["boundary"] == "close_ms_minus_1_utc"
    # Midnight T0 (2024-01-01 00:00 UTC) belongs to 2023-12-31, NOT 2024-01-01;
    # 6 bars after T0 belong to 2024-01-01 (partial final day).
    assert btc_daily.index.strftime("%Y-%m-%d").tolist() == ["2023-12-31", "2024-01-01"]
    assert port_daily.index.strftime("%Y-%m-%d").tolist() == ["2023-12-31", "2024-01-01"]
    assert meta["btc"]["final_date"] == "2024-01-01"
    assert meta["btc"]["final_day_partial"] is True
    assert meta["btc"]["final_day_bars"] == 6
    assert meta["portfolio"]["final_day_partial"] is True
    # Verify exact midnight boundary: a single bar closing at T0 groups to 2023-12-31.
    single_btc, s_meta = utc_close_daily_returns(
        pd.DataFrame({"close_ms": [T0], "bar_pct": [0.01]}), ts_col="close_ms", bar_pct_col="bar_pct"
    )
    assert single_btc.index.strftime("%Y-%m-%d").tolist() == ["2023-12-31"]
    assert s_meta["final_date"] == "2023-12-31"

    # Complete final day check
    full_closes = [T0 + (i + 1) * HOUR_MS for i in range(48)]
    full_mtm = pd.DataFrame({"close_ms": full_closes, "bar_pct": [0.001] * 48})
    _, f_meta = utc_close_daily_returns(full_mtm, ts_col="close_ms", bar_pct_col="bar_pct")
    assert f_meta["final_day_partial"] is False
    assert f_meta["final_date"] == "2024-01-02"


def test_fees_comparator_separates_standalone_sum_from_matched_netting():
    port = {"n_fills": 600, "fees_usdt": 1000.0, "capital": 5000, "allocation_digest": "a1"}
    sleeves = [{"n_fills": 1000, "fees_usdt": 2000.0}, {"n_fills": 2500, "fees_usdt": 4000.0}]

    unmatched = compare_fees_and_netting(port, sleeves)
    assert unmatched["pure_netting_available"] is False
    assert unmatched["matched_unnetted_netting"] is None
    assert unmatched["standalone_sum_comparison"]["comparison_type"] == "standalone_sum_unmatched"
    assert unmatched["standalone_sum_comparison"]["standalone_sum_fills"] == 3500
    assert unmatched["standalone_sum_comparison"]["standalone_sum_fees_usdt"] == 6000.0

    matched_ref = {"n_fills": 750, "fees_usdt": 1250.0, "capital": 5000, "allocation_digest": "a1"}
    both = compare_fees_and_netting(port, sleeves, matched_unnetted_metrics=matched_ref)
    assert both["pure_netting_available"] is True
    net = both["matched_unnetted_netting"]
    assert net["comparison_type"] == "matched_size_unnetted"
    assert net["fill_savings"] == 150
    assert net["fee_savings_usdt"] == 250.0
    assert net["fee_savings_pct"] == 20.0

    with pytest.raises(ValueError, match="capital mismatch"):
        compare_fees_and_netting(
            port, sleeves, matched_unnetted_metrics=dict(matched_ref, capital=10000)
        )


def test_summary_separates_peak_exposure_guards_first_and_max_breach():
    jobs = [
        {
            "job_id": "J_A",
            "metrics": {
                "valid": False,
                "n_rejections": 434,
                "n_violations": 435,
                "n_breach_bars": 237,
                "peak_exposure": 1.927552,
                "peak_exposure_ms": 1700003600000,
                "first_breach": {"value": 1.901546, "timestamp_ms": 1700000000000},
                "max_breach": {"value": 1.930414, "timestamp_ms": 1700007200000},
            },
            "violation_codes": {"INSUFFICIENT_MARGIN": 434, "CONSERVATIVE_BOUND": 1},
        },
        {
            "job_id": "SWARM-R2B-A1-01",
            "metrics": {
                "valid": False,
                "n_rejections": 0,
                "n_violations": 6,
                "n_breach_bars": 0,
                "peak_exposure": 1.2,
                "peak_exposure_ms": 1700010000000,
            },
            "violation_codes": {"MISSING_HELD_EXTREMA": 6},
        },
        {
            "job_id": "J_OK",
            "metrics": {
                "valid": True,
                "n_rejections": 0,
                "n_violations": 0,
                "n_breach_bars": 0,
                "peak_exposure": 1.848970,
                "peak_exposure_ms": 1700020000000,
            },
        },
    ]
    s = summarize_jobs_payload(jobs, exposure_limit=1.85)
    assert s["total_jobs"] == 3
    assert s["valid_jobs"] == 1 and s["invalid_jobs"] == 2 and s["error_jobs"] == 0
    assert s["total_rejections"] == 434
    assert s["total_violations"] == 441
    assert s["total_breach_bars"] == 237
    assert s["peak_exposure"]["value"] == 1.927552
    assert s["first_breach"] == {
        "value": 1.901546,
        "job_id": "J_A",
        "timestamp_ms": 1700000000000,
    }
    assert s["max_breach"] == {
        "value": 1.930414,
        "job_id": "J_A",
        "timestamp_ms": 1700007200000,
    }
    assert s["guard_triggers"] == {
        "CONSERVATIVE_BOUND": 1,
        "INSUFFICIENT_MARGIN": 434,
        "MISSING_HELD_EXTREMA": 6,
    }
    assert s["missing_marks_only_jobs"] == ["SWARM-R2B-A1-01"]


def test_adversarial_qa_surface1_and_surface2_regressions(tmp_path: Path, monkeypatch):
    """Targeted regression lock for all 11 Surface 1 & Surface 2 QA findings (#1-#11)."""
    # Bug #1: Caller expected_meta_sha/expected_breadth_sha cannot override pinned V2 hashes
    d_flip = tmp_path / "flip_override"
    info = _build_pair_fixture(d_flip)
    monkeypatch.setattr(market, "get_manifest_digest", lambda: market.PANEL_V2_MANIFEST)
    monkeypatch.setattr(market, "PANEL_V2_SHA", info["panel_sha"])
    monkeypatch.setattr(market, "PANEL_V2_META_SHA", info["meta_sha"])
    monkeypatch.setattr(market, "PANEL_V2_BREADTH_SHA", info["breadth_sha"])
    _rewrite_breadth(d_flip, info, update_meta=True)
    new_b_sha = sha256_bytes((d_flip / info["breadth_name"]).read_bytes())
    new_m_sha = sha256_bytes((d_flip / info["meta_name"]).read_bytes())
    with pytest.raises(ValueError, match="expected_meta_sha override mismatch"):
        market.reference_panel_and_breadth(
            d_flip,
            ["BTCUSDT"],
            (T0, T0 + 4 * HOUR_MS),
            expected_meta_sha=new_m_sha,
            expected_breadth_sha=new_b_sha,
        )

    # Bug #2: V1 reference_panel rejects forged envelope.cache_key and omitted panel_parquet_sha256
    d_v1 = tmp_path / "v1_forged"
    d_v1.mkdir()
    p_v1_name = f"shared_panel_1h_{market.PANEL_KEY}.parquet"
    pq.write_table(
        pa.Table.from_pandas(
            pd.DataFrame(
                [
                    {
                        "decision_ms": T0,
                        "symbol": sym,
                        "open": 100.0,
                        "high": 101.0,
                        "low": 99.0,
                        "close": 100.5,
                        "rv_5m": 1e-4,
                        "gk_5m": 1e-4,
                        "funding_rate_hour": 0.0,
                        "venue_tradable": True,
                        "bar_valid": True,
                        "hard_ceiling_vetoed": False,
                    }
                    for sym in sorted(DEV_24_SYMBOLS)
                ]
            ),
            preserve_index=False,
        ),
        d_v1 / p_v1_name,
    )
    v1_sha = sha256_bytes((d_v1 / p_v1_name).read_bytes())
    monkeypatch.setattr(market, "PANEL_SHA", v1_sha)
    monkeypatch.setattr(market, "get_manifest_digest", lambda: market.PANEL_V1_MANIFEST)
    forged_env = {
        "cache_key": "FORGED_KEY",
        "manifest_sha256": market.PANEL_V1_MANIFEST,
        "payload": {
            "cache_key": market.PANEL_KEY,
            "start_ms": int(market.DEV[0]),
            "end_ms": int(market.DEV[1]),
            "symbols": list(DEV_24_SYMBOLS),
        },
    }
    (d_v1 / f"shared_panel_meta_{market.PANEL_KEY}.json").write_text(json.dumps(forged_env))
    with pytest.raises(ValueError, match="cache key, or panel hash mismatch"):
        market.reference_panel(d_v1, ["BTCUSDT"], (T0, T0 + HOUR_MS))

    # Bug #3: admit_cached_job rejects bool/int/float type confusion and JSON NaN
    j_type = tmp_path / "job_type_trick.json"
    j_type.write_text(json.dumps({"binding": {"capped": 1, "capital": 5000.0}, "ok": True}))
    with pytest.raises(ValueError, match="binding drift"):
        admit_cached_job(j_type, {"capped": True, "capital": 5000})
    j_nan = tmp_path / "job_nan.json"
    j_nan.write_text('{"binding":{"k":"v"},"metrics":{"sharpe":NaN}}')
    with pytest.raises(ValueError, match="non-standard JSON constant"):
        admit_cached_job(j_nan, {"k": "v"})

    # Bug #4: market._cached rejects float type confusion, missing keys (ValueError), and JSON NaN
    c_dir = tmp_path / "cached_types"
    span = (T0, T0 + HOUR_MS)
    market._cached(c_dir, "BTCUSDT", span, "klines", lambda: pd.DataFrame({"open_ms": [T0], "close": [100.0]}))
    idx_file = next(c_dir.glob("*.json"))
    orig_meta = json.loads(idx_file.read_text())
    float_meta = dict(orig_meta, start_ms=float(orig_meta["start_ms"]), version=2.0)
    idx_file.write_text(json.dumps(float_meta))
    with pytest.raises(ValueError, match="cache metadata drift"):
        market._cached(c_dir, "BTCUSDT", span, "klines", lambda: pd.DataFrame())
    miss_meta = dict(orig_meta)
    del miss_meta["manifest"]
    idx_file.write_text(json.dumps(miss_meta))
    with pytest.raises(ValueError, match="cache metadata drift"):
        market._cached(c_dir, "BTCUSDT", span, "klines", lambda: pd.DataFrame())

    # Bug #5: utc_close_daily_returns rejects epoch seconds, NaN bar_pct, duplicate timestamps
    with pytest.raises(ValueError, match="UTC epoch milliseconds"):
        utc_close_daily_returns(pd.DataFrame({"close_ms": [1704067200, 1704070800], "bar_pct": [0.01, 0.02]}), bar_pct_col="bar_pct")
    with pytest.raises(ValueError, match="non-finite"):
        utc_close_daily_returns(pd.DataFrame({"close_ms": [T0 + HOUR_MS], "bar_pct": [float("nan")]}), bar_pct_col="bar_pct")
    with pytest.raises(ValueError, match="duplicate timestamps"):
        utc_close_daily_returns(pd.DataFrame({"close_ms": [T0 + HOUR_MS, T0 + HOUR_MS], "bar_pct": [0.01, 0.01]}), bar_pct_col="bar_pct")

    # Bug #6: compare_fees_and_netting rejects window/cost mismatch, missing binding, NaN/negative fees
    pf_m = {"n_fills": 100, "fees_usdt": 50.0, "capital": 5000, "allocation_digest": "a1", "window_name": "B1_W1", "cost_bps": 10}
    un_bad = {"n_fills": 200, "fees_usdt": 200.0, "capital": 5000, "allocation_digest": "a1", "window_name": "B1_W2", "cost_bps": 20}
    with pytest.raises(ValueError, match="window_name mismatch"):
        compare_fees_and_netting(pf_m, [{"n_fills": 100, "fees_usdt": 50.0}], matched_unnetted_metrics=un_bad)
    with pytest.raises(ValueError, match="requires non-null"):
        compare_fees_and_netting({"n_fills": 100, "fees_usdt": 50.0, "capital": 5000}, [], matched_unnetted_metrics={"n_fills": 100, "fees_usdt": 50.0})
    with pytest.raises(ValueError, match="non-finite"):
        compare_fees_and_netting({"n_fills": 10, "fees_usdt": float("nan")}, [])
    with pytest.raises(ValueError, match=">= 0.0"):
        compare_fees_and_netting({"n_fills": 10, "fees_usdt": -1.0}, [])

    # Bug #7: summarize_jobs_payload rejects non-finite peak_exposure / breach values
    with pytest.raises(ValueError, match="non-finite"):
        summarize_jobs_payload([{"job_id": "j_nan", "metrics": {"valid": False, "peak_exposure": float("nan")}}], exposure_limit=1.85)

    # Bug #8: validate_pooled_aggregate rejects max_peak_dd_pct_3w mismatch & bool/float counts
    jobs = _make_3w_jobs()
    agg_bad_dd = {
        "valid_all_3w": True,
        "sharpe_3w": 1.0,
        "net_pct_sum_3w": 10.0,
        "max_peak_dd_pct_3w": 5.0,
        "n_fills_3w": 30,
        "n_violations_3w": 0,
        "n_rejections_3w": 0,
    }
    with pytest.raises(ValueError, match="disagree"):
        validate_pooled_aggregate("S42_COMP_B1", jobs, agg_bad_dd)
    with pytest.raises(ValueError, match=">= 0.0"):
        validate_pooled_aggregate("S42_COMP_B1", jobs, dict(agg_bad_dd, max_peak_dd_pct_3w=-10.0))
    with pytest.raises(ValueError, match="must be int"):
        validate_pooled_aggregate("S42_COMP_B1", jobs, dict(agg_bad_dd, max_peak_dd_pct_3w=14.0, n_fills_3w=True))

    # Bug #9: pool_multi_window_daily normalizes date keys, enforces strict types, rejects overflow
    dmap_iso = {
        "B1_W1": {"2024-01-01": 0.01, "2024-01-02": -0.005},
        "B1_W2": {"2024-01-01T00:00:00Z": 0.02, "2024-01-03": 0.005},
        "B1_W3": {"2024-01-04": 0.003},
    }
    with pytest.raises(ValueError, match="overlapping date"):
        pool_multi_window_daily("S42_COMP_B1", jobs, dmap_iso)
    bad_type_jobs = [dict(j, capped="false", lag_minutes=True) for j in jobs]
    with pytest.raises(ValueError, match="must be bool"):
        pool_multi_window_daily("S42_COMP_B1", bad_type_jobs, {"B1_W1": {"2024-01-01": 0.01}, "B1_W2": {"2024-01-02": 0.01}, "B1_W3": {"2024-01-03": 0.01}})
    with pytest.raises(ValueError, match="non-finite"):
        pool_multi_window_daily(
            "S42_COMP_B1",
            jobs,
            {"B1_W1": {"2024-01-01": 1e308}, "B1_W2": {"2024-01-02": -1e308}, "B1_W3": {"2024-01-03": 1e308}},
        )

    # Bug #10: rank_strategy_rows rejects non-bool valid, bool sharpe, negative lag, and optional mixed windows
    with pytest.raises(ValueError, match="must be bool"):
        rank_strategy_rows([{"strategy_id": "X", "valid": "false", "sharpe": 1.0, "window": "W1"}])
    with pytest.raises(ValueError, match="non-numeric sharpe"):
        rank_strategy_rows([{"strategy_id": "X", "valid": True, "sharpe": True, "window": "W1"}])
    with pytest.raises(ValueError, match=">= 0"):
        rank_strategy_rows([{"strategy_id": "X", "valid": True, "sharpe": 1.0, "window": "W1", "lag_minutes": -10}])
    with pytest.raises(ValueError, match="mismatched windows"):
        rank_strategy_rows(
            [
                {"strategy_id": "A", "valid": True, "sharpe": 2.0, "window": "W1"},
                {"strategy_id": "B", "valid": True, "sharpe": 1.0, "window": "W2"},
            ],
            require_same_window=True,
        )

    # Bug #11: btc_turnover_share_pct rejects non-positive multiplier / fill_price
    neg_df = pd.DataFrame(
        [{"symbol": "BTCUSDT", "turnover_usdt": 500.0, "delta_units": 0.01, "multiplier": -1.0, "fill_price": -50000.0}]
    )
    with pytest.raises(ValueError, match="non-positive multiplier or fill_price"):
        btc_turnover_share_pct(neg_df)
