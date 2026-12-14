"""Pinned state-only projections. No execution market reader or evaluation entrypoint."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path

from .._common import HOUR, MINUTE, ResearchError
from . import market
from .s2_learned import ASSETS

FIRST = 1640995200000  # December 2021 is leading history only.
PINS = {
    "hybrid_ml/v1/manifests/inventory_v1.json": "904f968d90e9ab4fa2a836cc2d504c5e55bda5e4c1032d155dd52ffd6afcb4fe",
    "hybrid_ml_features/v2/feature_store_manifest.json": "bc2a3cc48ed30a8350dce35889cf995f87978bc1ad509b5bc3d90577692dad44",
    "hybrid_ml_features/v2/feature_registry_manifest.json": "bebe0e6f5cf4d0c656f8ddef15d94068db5b3967c57170d236f639dda7a144de",
}
INVENTORY, STORE, REGISTRY = PINS
FEATURES = ("log_return_1", "atr_pct_14")
OI_STEP = 5 * MINUTE


class Catalog:
    def __init__(self, root: Path):
        self.root = market.validate_partition_path(root)
        self.inventory = self.root / INVENTORY
        self.store = (self.root / STORE).parent

        def manifest(key):
            file = market.validate_partition_path(self.root / key, allowed_root=self.root)
            raw = file.read_bytes()
            if hashlib.sha256(raw).hexdigest() != PINS[key]:
                raise ResearchError(f"Manifest mismatch {key}")
            return json.loads(raw)

        inventory, store, registry = map(manifest, PINS)
        if (
            store["source_manifest_pin"]["source_manifest_sha256"] != PINS[INVENTORY]
            or store["registry_hash"] != registry["registry_hash"]
            or not set(FEATURES) <= {f["name"] for f in registry["features"] if f["causal"]}
        ):
            raise ResearchError("Inconsistent DATA-03/04 lineage")
        self.entries = {}
        self.digests = {}
        for item in inventory["entries"]:
            part = item["partition"]
            if part["venue"] != "binance" or part["symbol"] not in ASSETS:
                continue
            key = (part["symbol"], part["market_type"], part["dataset"], part["frame"])
            if key in self.entries or item["time_unit"] != "ms":
                raise ResearchError("Invalid inventory identity or unit")
            self.entries[key] = item["metadata"]
            self.digests.update(item["metadata"]["locator_sha256s"])
        for item in store["partitions"]:
            if item["symbol"] in ASSETS and item["frame"] == "1h":
                self.digests[str(self.store / item["relative_path"])] = item["sha256"]

    def lineage(self, stream):
        return {p: self.digests[p] for p in stream.provenance.source_paths}


class Inputs:
    """Strictly bounded records for hourly decisions first through last inclusive."""

    def __init__(self, catalog: Catalog, asset: str, first: int, last: int, lag_minutes: int):
        market.enforce_dev_window(first - HOUR, last + 1)
        if (
            asset not in ASSETS
            or first % HOUR
            or last % HOUR
            or first > last
            or type(lag_minutes) is not int
            or lag_minutes not in (5, 10, 15)
        ):
            raise ResearchError("Invalid input slice")
        self.asset = asset
        self.lag = lag_minutes
        self.records = {}
        self.lineage = {}
        lag = lag_minutes * MINUTE
        feature = market.project_data04_stream(
            catalog.store,
            symbol=asset,
            frame="1h",
            start_ms=first,
            end_ms=last + 1,
            columns=FEATURES,
            expected_store_manifest_sha256=PINS[STORE],
        )
        spot = market.project_data03_stream(
            catalog.inventory,
            symbol=asset,
            dataset="klines",
            market_type="spot",
            frame="1m",
            start_ms=first - HOUR,
            end_ms=last,
            columns=("close", "volume", "quote_volume"),
            expected_manifest_sha256=PINS[INVENTORY],
        )
        oi = market.project_data03_stream(
            catalog.inventory,
            symbol=asset,
            dataset="oi_metrics",
            frame="5m",
            start_ms=first - lag - 30 * MINUTE,
            end_ms=last - lag + 1,
            columns=("sum_open_interest",),
            expected_manifest_sha256=PINS[INVENTORY],
        )
        for name, stream in (("features_1h", feature), ("spot_1m", spot), ("oi_5m", oi)):
            self.lineage.update(catalog.lineage(stream))
            rows = self.records[name] = {}
            for row in stream.to_records():
                key = row.interval_open_ms
                if name == "oi_5m":
                    key = row.event_time_ms
                    if key % OI_STEP or row.available_ms < key + OI_STEP:
                        raise ResearchError("Invalid base OI clock")
                    delay = max(lag, row.available_ms - key)
                    if key + delay >= market.DEV_CUTOFF_MS:
                        continue
                    row = replace(
                        row,
                        available_ms=key + delay,
                        quality=replace(row.quality, release_lag_ms=delay, is_delayed=True),
                        provenance=replace(
                            row.provenance,
                            notes={
                                **row.provenance.notes,
                                "oi_effective_lag_ms": str(delay),
                                "stored_available_ms": str(row.available_ms),
                                "unit": "base_asset",
                            },
                        ),
                    )
                elif row.available_ms != row.event_time_ms:
                    raise ResearchError("Unexpected final bar availability")
                if row.instrument != asset or key is None or key in rows:
                    raise ResearchError("Invalid projected key")
                if name == "features_1h" and key < market.DEV_START_MS + 14 * HOUR:
                    row = replace(row, quality=replace(row.quality, is_warmup=True))
                rows[key] = replace(row, source=f"{row.source}/{key}")

    def get(self, asset, stream, open_or_create_ms):
        if asset != self.asset or stream not in self.records:
            raise ResearchError("Wrong state source")
        return self.records[stream].get(open_or_create_ms)
