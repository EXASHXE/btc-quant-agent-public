"""Local DEV binding. The state-only diagnostic never imports this module."""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import asdict
from itertools import product
from pathlib import Path

from .._common import DAY, HOUR, MINUTE, ZERO, D, ResearchError, exact
from . import lifecycle as life
from . import market
from .s2_learned import ASSETS, CASH, HORIZON, IDENTITY, Extremes, Tape, Unsupported
from .s2_learned import Path as Scenario
from .s2_learned_eval import DEV_CALENDAR, POLICIES, evaluate
from .s2_learned_inputs import FIRST, INVENTORY, PINS, Catalog, Inputs

END = market.DEV_CUTOFF_MS
BLOCK = 7 * DAY
STUDY = "R22-S2B-DWELL-DEV-01"
PATHS = tuple(
    Scenario(*args)
    for args in product((5, 10, 15), (False, True), ("PROTECTIVE_FIRST", "FUNDING_FIRST"))
)


def number(row, key):
    value = row.value[key]
    if value is None:
        raise Unsupported(f"Missing {key}")
    value = D(str(value))
    if not value.is_finite():
        raise Unsupported(f"Missing {key}")
    return value


def point(table, event):
    row = table.get(event)
    if row is None or row.available_ms != event:
        raise Unsupported("missing or late execution point")
    return row


class DevSource:
    """Per-symbol, per-path binding. Cache at most one week plus boundary context."""

    def __init__(self, catalog: Catalog, asset: str, path: Scenario):
        if asset not in ASSETS or path not in PATHS:
            raise ResearchError("Invalid source configuration")
        self.catalog = catalog
        self.asset = asset
        self.path = path
        self.lineage = {}
        self._input_start = self._market_start = None

    def _verify(self, lineage):
        for name, digest in lineage.items():
            if name not in self.lineage:
                fp = market.validate_partition_path(name, allowed_root=self.catalog.root)
                with fp.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                        raise ResearchError(f"Partition digest mismatch {name}")
                self.lineage[name] = digest

    def _block(self, asset, time):
        if asset != self.asset or not FIRST <= time < END:
            raise ResearchError("Invalid DEV asset or decision")
        return time - (time - FIRST) % BLOCK

    def get(self, asset, stream, open_or_create_ms):
        width = {"features_1h": HOUR, "spot_1m": MINUTE, "oi_5m": self.path.lag_minutes * MINUTE}
        if stream not in width or not FIRST - HOUR <= open_or_create_ms < END:
            raise ResearchError("Invalid input request")
        earliest = open_or_create_ms + width[stream]
        decision = ((earliest + HOUR - 1) // HOUR) * HOUR
        first = self._block(asset, decision)
        if self._input_start != first:
            inputs = Inputs(
                self.catalog, asset, first, min(first + BLOCK, END) - HOUR, self.path.lag_minutes
            )
            self._verify(inputs.lineage)
            self._inputs, self._input_start = inputs, first
        return self._inputs.get(asset, stream, open_or_create_ms)

    def _project(self, first, dataset, columns):
        funding = dataset == "funding"
        terminal = min(first + BLOCK - HOUR + HORIZON, END - MINUTE)
        stream = market.project_data03_stream(
            self.catalog.inventory,
            symbol=self.asset,
            dataset=dataset,
            frame="settlement" if funding else "1m",
            columns=columns,
            start_ms=first if funding else first - MINUTE,
            end_ms=terminal + 1 if funding else terminal,
            expected_manifest_sha256=PINS[INVENTORY],
        )
        self._verify(self.catalog.lineage(stream))
        return {r.event_time_ms: r for r in stream.to_records()}

    @exact
    def window(self, asset, start, terminal):
        first = self._block(asset, start)
        if start % HOUR or terminal != start + HORIZON or terminal >= END:
            raise ResearchError("Invalid execution window")
        if self._market_start != first:
            cols = ("low", "high", "close")
            self._marks = self._project(first, "mark_klines", cols)
            self._trades = self._project(first, "klines", (*cols, "volume"))
            self._funding = self._project(first, "funding", ("funding_rate", "interval_hours"))
            self._market_start = first

        # Both assets have eight-hour settlement. Check the independent nominal
        # schedule, including flat coupons. Preserve actual timestamps and jitter.
        coupons = tuple(t for t in self._funding if start <= t <= terminal)
        period = 8 * HOUR
        slots = range(start + (-start % period), terminal + 1, period)
        if len(slots) != len(coupons) or any(
            not 0 <= t - slot <= 31 or number(point(self._funding, t), "interval_hours") != 8
            for t, slot in zip(coupons, slots)
        ):
            raise Unsupported("funding schedule mismatch")

        records, extremes = [], []
        lot = market.DEFAULT_PROXY_INSTRUMENT_SCHEDULES[asset].resolve(start).lot_step
        for event in sorted(set(range(start, terminal + 1, MINUTE)).union(coupons)):
            boundary = event - event % MINUTE
            mark = point(self._marks, boundary)
            price = number(mark, "close")
            origins = [f"{mark.source}@{boundary}"]
            trade = rate = sequence = None
            capacity = ZERO
            if event == boundary:
                bar = point(self._trades, event)
                trade = number(bar, "close")
                origins.append(f"{bar.source}@{event}")
                if event > start:
                    # Volume from the minute completed before the modeled minute begins.
                    previous = point(self._trades, event - MINUTE)
                    volume = number(previous, "volume")
                    if volume < 0:
                        raise ResearchError("Negative volume")
                    capacity = (volume * D("0.001") // lot) * lot
                    origins.append(f"{previous.source}@{event - MINUTE}")
                    x = Extremes(
                        number(mark, "low"),
                        number(mark, "high"),
                        number(bar, "low"),
                        number(bar, "high"),
                        trade,
                        bar.interval_open_ms,
                        bar.interval_close_ms,
                    )
                    x.verify(start + len(extremes) * MINUTE)
                    if (mark.interval_open_ms, mark.interval_close_ms) != (
                        x.open_ms,
                        x.close_ms,
                    ) or x.close_ms != event:
                        raise ResearchError("Misaligned mark or trade interval")
                    if not (
                        0 < x.mark_low <= price <= x.mark_high
                        and 0 < x.trade_low <= trade <= x.trade_high
                    ):
                        raise ResearchError("Inconsistent execution range")
                    extremes.append(x)
            if event in coupons:
                coupon = point(self._funding, event)
                rate = number(coupon, "funding_rate")
                origins.append(f"{coupon.source}@{event}")
                if trade is not None:
                    sequence = "UNKNOWN"
            records.append(
                life.Record(
                    asset,
                    f"{asset}/{event}",
                    event,
                    event,
                    life.Observation(price, trade, capacity, rate, sequence),
                    "|".join([PINS[INVENTORY], *origins]),
                    quality="CERTIFIED_DEV",
                    terminal=event == terminal,
                )
            )
        return Tape(tuple(records), coupons, tuple(extremes))


def contract():
    """Exact study choices and implementation. Authorization is external to the template."""
    modules = (
        "lifecycle",
        "market",
        "s2_learned",
        "s2_learned_inputs",
        "s2_learned_eval",
        "s2_learned_dev",
    )
    directory = Path(__file__).parent
    files = {m: directory / f"{m}.py" for m in modules}
    files.update({m: directory.parent / f"{m}.py" for m in ("_common", "records")})
    return {
        "study": STUDY,
        "identity": IDENTITY,
        "single_use": True,
        "pins": PINS,
        "assets": list(ASSETS),
        "calendar": list(DEV_CALENDAR),
        "policies": list(POLICIES),
        "initial_cash_usdt": str(CASH),
        "horizon_ms": HORIZON,
        "instruments": {
            asset: [
                spec.as_dict() for spec in market.DEFAULT_PROXY_INSTRUMENT_SCHEDULES[asset].entries
            ]
            for asset in ASSETS
        },
        "paths": [
            {
                **asdict(p),
                "execution": {k: str(v) for k, v in asdict(p.execution).items()},
                "activation_ms": p.terms(D("0.001")).activation_ms,
            }
            for p in PATHS
        ],
        "censoring": "complete pairs then -2R if excluded",
        "implementation": {
            m: hashlib.sha256(file.read_bytes()).hexdigest() for m, file in files.items()
        },
    }


def launch(root: Path):
    """Only for a separately issued Owner grant under the controller's evidence root."""
    evidence = root / "evidence"
    grant = evidence / f"{STUDY}.ISSUED.json"
    expected = {"status": "ISSUED", "authority": "Owner", "contract": contract()}
    payload = (json.dumps(expected, sort_keys=True, indent=2) + "\n").encode()
    if not grant.is_file() or grant.is_symlink() or grant.read_bytes() != payload:
        raise ResearchError("Missing or mismatched Owner grant")
    out = evidence / STUDY
    out.mkdir(mode=0o700, exist_ok=False)
    (out / "grant.json").write_bytes(payload)
    catalog = Catalog(root / "data/active")
    for asset, scenario in product(ASSETS, PATHS):
        for missing in (None, -2.0):
            name = f"{asset}-{scenario.lag_minutes}-{int(scenario.adverse)}-{scenario.ordering}-{missing}"
            source = DevSource(catalog, asset, scenario)
            with (out / f"{name}.json").open("x") as file:
                result = evaluate(source, asset, scenario, DEV_CALENDAR, missing_r=missing)
                result["lineage"] = source.lineage
                json.dump(result, file, sort_keys=True, default=str, allow_nan=False)
                excluded = bool(result["excluded"])
                del result
            if not excluded:
                break


if __name__ == "__main__":
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.parse_args()
    launch(Path("/root/workspace/quant"))
