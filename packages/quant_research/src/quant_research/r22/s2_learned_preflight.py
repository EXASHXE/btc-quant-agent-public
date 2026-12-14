"""Fixed point-in-time DEV input diagnostic. No tape, model or policy options."""

import argparse
import json
from pathlib import Path

from .._common import HOUR, MINUTE, ResearchError
from .market import DEV_CUTOFF_MS, DEV_START_MS
from .s2_learned import ASSETS, Unsupported, observe
from .s2_learned import Path as Scenario
from .s2_learned_inputs import FEATURES, FIRST, PINS, Catalog, Inputs

# Source qualification probes only. December's first close checks feature warmup.
PROBES = (
    DEV_START_MS + HOUR,
    FIRST,
    1679662800000,
    1679666400000,
    1679670000000,  # Spot halt and resumption
    1708095600000,  # OI outage
    DEV_CUTOFF_MS - HOUR,
)


def check(catalog, asset, decision, lag):
    inputs = Inputs(catalog, asset, decision, decision, lag)
    coverage = {}
    for key, step, start, count, columns in (
        ("features_1h", HOUR, decision - HOUR, 1, FEATURES),
        ("spot_1m", MINUTE, decision - HOUR, 60, ("close", "volume", "quote_volume")),
        ("oi_5m", 5 * MINUTE, decision - (lag + 30) * MINUTE, 7, ("sum_open_interest",)),
    ):
        rows = inputs.records[key]
        expected = {start + i * step for i in range(count)}
        if rows.keys() - expected or any(row.available_ms > decision for row in rows.values()):
            raise ResearchError("Misaligned diagnostic slice")
        coverage[key] = {
            "expected": count,
            "rows": len(rows),
            "missing": sorted(expected - rows.keys()),
            "field_nulls": {
                col: sum(r.value[col] is None for r in rows.values()) for col in columns
            },
            "warmup": sum(r.quality.is_warmup for r in rows.values()),
        }
    oi = inputs.records["oi_5m"].values()
    if any(
        int(r.provenance.notes["stored_available_ms"]) != r.event_time_ms + 5 * MINUTE
        or r.available_ms != r.event_time_ms + lag * MINUTE
        for r in oi
    ):
        raise ResearchError("Unverified OI release clock")
    status = "leading only"
    if decision >= FIRST:
        try:
            state = observe(inputs, asset, decision, Scenario(lag), None)
            status = "eligible" if state.oi is not None else "eligible without OI"
        except Unsupported as exc:
            status = f"unsupported {exc}"
    return {
        "asset": asset,
        "decision_ms": decision,
        "lag_minutes": lag,
        "coverage": coverage,
        "status": status,
        "lineage": inputs.lineage,
    }


def preflight(root):
    catalog = Catalog(root)
    runs, lineage, marks = [], {}, {}
    for asset in ASSETS:
        meta = catalog.entries[asset, "perp", "mark_klines", "1m"]
        marks[asset] = {
            k: int(meta[k]) for k in ("total_rows", "expected_grid_points", "missing_grid_points")
        }
        if (
            marks[asset]["total_rows"] + marks[asset]["missing_grid_points"]
            != marks[asset]["expected_grid_points"]
        ):
            raise ResearchError("Inconsistent mark inventory counts")
        for decision in PROBES:
            for lag in (5, 10, 15):
                row = check(catalog, asset, decision, lag)
                lineage.update(row.pop("lineage"))
                runs.append(row)
    return {
        "pins": PINS,
        "inventory_mark_metadata_only": marks,
        "input_partition_pins": lineage,
        "observations": runs,
        "cutoff_exclusive_ms": DEV_CUTOFF_MS,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("root", type=Path)
    print(json.dumps(preflight(parser.parse_args().root), sort_keys=True, indent=2))
