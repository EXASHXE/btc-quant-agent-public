"""P-02 volume without market files. Measure the whole process high-water RSS on Linux."""

import json
import os
import sys
from math import fsum
from pathlib import Path
from time import perf_counter

import numpy as np
import pytest
from quant_research._common import DAY, SYMBOLS
from quant_research.ml_research.empirical.contracts import EXEC_FRAME_MS as W
from quant_research.ml_research.empirical.contracts import HOLDOUT_CUTOFF_MS as END
from quant_research.ml_research.empirical.replay import (
    build_daily_mtm_panel,
    build_synthetic_market_series,
    replay_candidate_event,
)
from quant_research.v2.exits import FIXED_REVERSION

START = 1638316800000
N = (END - START) // W - 1


def available():
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            mib = int(line.split()[1]) / 1024
            if mib < 640:
                pytest.exit("R5 stop: MemAvailable below 640 MiB", returncode=1)
            return mib
    raise AssertionError("MemAvailable absent")


class CountedTrades(list):
    visits = 0

    def __iter__(self):
        for trade in super().__iter__():
            self.visits += 1
            yield trade


@pytest.mark.skipif(sys.platform != "linux", reason="Linux MemAvailable and ru_maxrss benchmark")
def test_t12_scale():
    import resource

    before = available()
    started = perf_counter()
    errors, timings = [], []
    for symbol in SYMBOLS:
        available()
        opens = START + np.arange(N) * W
        prices = np.full(N, 100.0)
        # One overnight trade every two days. Alternate signs and terminal outcomes.
        prices[290::576] = 102
        market = build_synthetic_market_series(
            symbol,
            open_ms=opens,
            close_ms=opens + W,
            open_px=prices,
            high_px=prices,
            low_px=prices,
            close_px=prices,
        )
        available()
        rows = CountedTrades()
        for day in range(1, 1611, 2):
            entry = START + day * DAY - W
            event = {
                "symbol": symbol,
                "event_id": f"SYNTH:{symbol}-{day}",
                "direction": 1 if day % 4 == 1 else -1,
                "decision_ms": entry - W,
                "actionable_ms": entry,
                "next_eligible_5m_open_ms": entry,
                "atr_pct_14": 0.004,
            }
            rows.append(replay_candidate_event(event, market, exit_spec=FIXED_REVERSION))
        for fraction in (2, 1):
            sample = CountedTrades(rows[: len(rows) // fraction])
            t0 = perf_counter()
            panel = build_daily_mtm_panel(sample, {symbol: market}, start_ms=START, end_ms=END)
            elapsed = perf_counter() - t0
            assert len(panel.day_start_ms) == 1612 and panel.open_at_close_days == len(sample)
            assert sample.visits <= 3 * len(sample)
            timings.append(
                {
                    "symbol": symbol,
                    "trades": len(sample),
                    "trade_visits": sample.visits,
                    "mtm_seconds": elapsed,
                }
            )
            errors.append(abs(fsum(panel.daily_mtm_r) - fsum(t.net_r for t in sample)))
        del market, opens, prices, rows
    assert N * len(SYMBOLS) == 1392765 and max(errors) < 1e-12
    print(
        "P02_BENCHMARK "
        + json.dumps(
            {
                "bars": N * len(SYMBOLS),
                "days": 1612,
                "mtm": timings,
                "elapsed_seconds": perf_counter() - started,
                "peak_rss_mib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024,
                "conservation_abs_error_r": max(errors),
                "mem_available_before_mib": before,
                "mem_available_after_mib": available(),
                "openblas_threads": os.environ.get("OPENBLAS_NUM_THREADS"),
            }
        )
    )
