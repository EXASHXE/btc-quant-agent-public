"""Strict Discovery-only data loader for FAM-11 / L3-C2-MAJORS-PA-VOL.

Data isolation & independence guarantees:
- Loads EXCLUSIVELY `tier='discovery'` (`2021-12` warmup, `2022-01..2024-12` eval).
- ZERO access to `selection` (2025), `internal_audit` (2026-01..04), or holdout (>=2026-05-01).
- Loads ONLY perp `klines` (5m), perp `mark_klines` (5m), perp `funding`, and the 24-symbol
  causal PIT breadth return columns (`available_ms`, `pct_pos_ret_24h`, `pct_pos_ret_72h`).
- ZERO `oi_metrics`, ZERO spot klines / spot-CVD, ZERO zero-fee-promo dependencies.
- Compute wrapped in `tier1_light_slot(requested_workers=2, timeout_s=360.0)` + `pinned_thread_env(1)`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd
from quant_research.step4.compute_gate import pinned_thread_env, tier1_light_slot
from quant_research.step4.dev_loader import (
    DISCOVERY_END_MS,
    load_dev_dataset,
    load_funding,
)
from quant_research.step4.lanes.common.eval_harness import (
    FundingLedger,
    build_funding_ledger,
)
from quant_research.step4.lanes.l3_c2_pa_vol.policy import (
    BREADTH_REQUIRED_COLS,
    SYMBOLS,
    prepare_hourly_perp_bars,
)

EVAL_START_MS: int = 1_640_995_200_000  # 2022-01-01T00:00:00Z
EVAL_END_MS: int = DISCOVERY_END_MS  # 2025-01-01T00:00:00Z exclusive
EVIDENCE_DIR: Path = Path("/root/workspace/quant/evidence/PKG-STEP4-L3-C2-PA-VOL")
BREADTH_PARQUET_PATH: Path = Path(
    "/root/workspace/quant/evidence/PKG-STEP4-COMMON/breadth_24sym_discovery_1h.parquet"
)

PERP_KLINE_COLS: tuple[str, ...] = (
    "open_ms",
    "close_ms",
    "available_ms",
    "open",
    "high",
    "low",
    "close",
)
MARK_COLS: tuple[str, ...] = ("open_ms", "close_ms", "available_ms", "close")
FUNDING_COLS: tuple[str, ...] = ("funding_time_ms", "available_ms", "funding_rate", "interval_hours")


def load_discovery_c2_inputs(
    *,
    symbols: tuple[str, ...] = SYMBOLS,
    cache_dir: Path | None = None,
    use_cache: bool = True,
) -> tuple[dict[str, pd.DataFrame], dict[str, FundingLedger], pd.DataFrame, dict[str, Any]]:
    """Load strictly Discovery-tier perp 1h bars (from 5m), funding ledgers, and 24-sym breadth."""
    cdir = cache_dir if cache_dir is not None else (EVIDENCE_DIR / "cache")
    cdir.mkdir(parents=True, exist_ok=True)

    bars_1h_by_sym: dict[str, pd.DataFrame] = {}
    ledgers_by_sym: dict[str, FundingLedger] = {}
    audit_syms: dict[str, dict[str, Any]] = {}

    need_load = [
        s
        for s in symbols
        if not (
            use_cache
            and (cdir / f"{s}_1h_perp_discovery.parquet").is_file()
            and (cdir / f"{s}_funding_ledger_discovery.parquet").is_file()
        )
    ]

    if need_load:
        with tier1_light_slot(requested_workers=2, timeout_s=360.0), pinned_thread_env(1):
            for sym in need_load:
                perp_5m = load_dev_dataset(
                    sym,
                    "klines",
                    market_type="perp",
                    frame="5m",
                    tier="discovery",
                    columns=PERP_KLINE_COLS,
                )
                mark_5m = load_dev_dataset(
                    sym,
                    "mark_klines",
                    market_type="perp",
                    frame="5m",
                    tier="discovery",
                    columns=MARK_COLS,
                )
                fund_raw = load_funding(sym, tier="discovery", columns=FUNDING_COLS)

                assert int(perp_5m["available_ms"].max()) <= DISCOVERY_END_MS
                assert int(mark_5m["available_ms"].max()) <= DISCOVERY_END_MS
                assert int(fund_raw["available_ms"].max()) <= DISCOVERY_END_MS

                bars_1h = prepare_hourly_perp_bars(perp_5m)
                bars_1h = bars_1h.loc[bars_1h["available_ms"] <= DISCOVERY_END_MS].reset_index(
                    drop=True
                )
                fund_df = build_funding_ledger(fund_raw, mark_5m, strict_mark_match=False)

                bars_1h.to_parquet(cdir / f"{sym}_1h_perp_discovery.parquet", index=False)
                fund_df.to_parquet(cdir / f"{sym}_funding_ledger_discovery.parquet", index=False)

    for sym in symbols:
        b1h = pd.read_parquet(cdir / f"{sym}_1h_perp_discovery.parquet")
        fdf = pd.read_parquet(cdir / f"{sym}_funding_ledger_discovery.parquet")
        assert int(b1h["available_ms"].max()) <= DISCOVERY_END_MS
        assert int(fdf["funding_time_ms"].max()) < DISCOVERY_END_MS
        bars_1h_by_sym[sym] = b1h
        ledgers_by_sym[sym] = FundingLedger(fdf)
        audit_syms[sym] = {
            "n_1h_bars_total": len(b1h),
            "n_1h_bars_eval": int(
                ((b1h["open_ms"] >= EVAL_START_MS) & (b1h["open_ms"] < EVAL_END_MS)).sum()
            ),
            "min_open_ms": int(b1h["open_ms"].min()),
            "max_available_ms": int(b1h["available_ms"].max()),
            "n_funding_events": len(fdf),
            "n_funding_stale_mark": int(fdf["mark_stale"].sum()) if "mark_stale" in fdf.columns else 0,
            "source": "dev_loader" if sym in need_load else "cache",
        }

    if not BREADTH_PARQUET_PATH.is_file():
        raise FileNotFoundError(f"Missing causal 24-sym discovery breadth cache: {BREADTH_PARQUET_PATH}")
    # Project strictly to return breadth columns ONLY (ZERO oi_metrics / spot-CVD columns).
    breadth_df = pd.read_parquet(
        BREADTH_PARQUET_PATH,
        columns=["available_ms", *BREADTH_REQUIRED_COLS],
    )
    assert int(breadth_df["available_ms"].max()) <= DISCOVERY_END_MS

    audit = {
        "tier": "discovery",
        "eval_start_ms": EVAL_START_MS,
        "eval_end_ms": EVAL_END_MS,
        "discovery_end_ms": DISCOVERY_END_MS,
        "zero_oi_metrics_dependency": True,
        "zero_spot_cvd_dependency": True,
        "breadth_columns_loaded": ["available_ms", *BREADTH_REQUIRED_COLS],
        "breadth_rows": len(breadth_df),
        "breadth_max_available_ms": int(breadth_df["available_ms"].max()),
        "symbols": audit_syms,
    }
    return bars_1h_by_sym, ledgers_by_sym, breadth_df, audit
