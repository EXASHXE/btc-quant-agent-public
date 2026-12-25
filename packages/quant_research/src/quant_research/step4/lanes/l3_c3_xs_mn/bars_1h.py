"""Build and cache strictly causal 1h OHLC bars for DEV_24_SYMBOLS (Discovery ONLY).

Resamples 5m perp klines from `dev_loader.load_dev_dataset(..., tier='discovery')` onto
a clean UTC 1h grid enforcing `available_ms <= hour_close_ms`, and trims dead-tail rows
after exchange delisting (e.g., MATICUSDT after 2024-09-05T00:00:00Z).
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pandas as pd
from quant_research.step4.compute_gate import pinned_thread_env, tier1_light_slot
from quant_research.step4.dev_loader import DISCOVERY_END_MS, load_dev_dataset
from quant_research.step4.lanes.common.eval_harness import HOUR_MS, assert_causal_alignment
from quant_research.step4.universe import DEV_24_SYMBOLS

EVIDENCE_DIR: Path = Path("/root/workspace/quant/evidence/PKG-STEP4-L3-C3-XS-MN")
BARS_1H_CACHE_PATH: Path = EVIDENCE_DIR / "bars_24sym_1h_discovery.parquet"
DISCOVERY_EVAL_START_MS: int = int(pd.Timestamp("2022-01-01T00:00:00Z").value // 10**6)
DISCOVERY_WARMUP_START_MS: int = int(pd.Timestamp("2021-12-01T00:00:00Z").value // 10**6)


def _resample_5m_to_1h_causal(perp_5m: pd.DataFrame, *, symbol: str) -> pd.DataFrame:
    """Strictly causal 5m -> 1h OHLCV aggregation (`available_ms <= hour_close_ms`)."""
    if perp_5m.empty:
        return pd.DataFrame(columns=["symbol", "open_ms", "close_ms", "open", "high", "low", "close", "volume"])
    df = perp_5m.sort_values("open_ms", kind="mergesort").drop_duplicates("open_ms", keep="last").copy()
    df["hour_open_ms"] = (df["open_ms"].astype("int64") // HOUR_MS) * HOUR_MS
    df["hour_close_ms"] = df["hour_open_ms"] + HOUR_MS
    df = df.loc[df["available_ms"] <= df["hour_close_ms"]].copy()

    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")

    agg = (
        df.groupby("hour_open_ms", sort=True, as_index=False)
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            volume=("volume", "sum"),
            max_avail_ms=("available_ms", "max"),
            close_ms=("hour_close_ms", "first"),
        )
        .rename(columns={"hour_open_ms": "open_ms"})
    )
    assert_causal_alignment(agg["max_avail_ms"], agg["close_ms"], label=f"{symbol}_1h")
    agg = agg.loc[
        (agg["open_ms"] >= DISCOVERY_WARMUP_START_MS) & (agg["open_ms"] < DISCOVERY_END_MS)
    ].copy()
    agg.insert(0, "symbol", symbol)
    return agg[["symbol", "open_ms", "close_ms", "open", "high", "low", "close", "volume"]].reset_index(drop=True)


def build_or_load_discovery_1h_bars(
    *,
    cache_path: Path = BARS_1H_CACHE_PATH,
    force_rebuild: bool = False,
) -> tuple[dict[str, pd.DataFrame], dict[str, Any]]:
    """Load cached 24-symbol 1h Discovery bars, building them once under Tier 1 light slot."""
    if cache_path.is_file() and not force_rebuild:
        full = pd.read_parquet(cache_path)
        bars_map = {
            str(sym): grp.drop(columns=["symbol"]).sort_values("open_ms", kind="mergesort").reset_index(drop=True)
            for sym, grp in full.groupby("symbol", sort=True)
        }
        return bars_map, {"cached": True, "path": str(cache_path), "rows": len(full), "n_symbols": len(bars_map)}

    t0 = time.monotonic()
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    parts: list[pd.DataFrame] = []
    with tier1_light_slot(requested_workers=2, timeout_s=360.0), pinned_thread_env(1):
        for sym in DEV_24_SYMBOLS:
            kl5 = load_dev_dataset(
                sym,
                "klines",
                market_type="perp",
                frame="5m",
                tier="discovery",
                columns=["open_ms", "open", "high", "low", "close", "volume"],
            )
            h1 = _resample_5m_to_1h_causal(kl5, symbol=sym)
            parts.append(h1)

    full = pd.concat(parts, ignore_index=True)
    full.to_parquet(cache_path, index=False)
    bars_map = {
        str(sym): grp.drop(columns=["symbol"]).sort_values("open_ms", kind="mergesort").reset_index(drop=True)
        for sym, grp in full.groupby("symbol", sort=True)
    }
    return bars_map, {
        "cached": False,
        "path": str(cache_path),
        "rows": len(full),
        "n_symbols": len(bars_map),
        "elapsed_s": round(time.monotonic() - t0, 2),
    }


def main() -> None:
    bars_map, meta = build_or_load_discovery_1h_bars()
    print(f"1h bars ready: {meta}")
    for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "MATICUSDT", "SUIUSDT"):
        b = bars_map[sym]
        print(
            f"  {sym:10s}: {len(b):5d} bars | "
            f"{pd.to_datetime(int(b['open_ms'].min()), unit='ms', utc=True)} .. "
            f"{pd.to_datetime(int(b['open_ms'].max()), unit='ms', utc=True)}"
        )


if __name__ == "__main__":
    main()
