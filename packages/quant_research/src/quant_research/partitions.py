"""Build and bind isolated development and sealed holdout SQLite files."""

import json
import os
import tempfile
from dataclasses import replace
from pathlib import Path

from ._common import ResearchError, digest, jsonable
from ._database import connection
from .data_store import (
    APP_ID,
    DATA_VERSION,
    DEV_ONLY,
    SCHEMA,
    SEALED_APP_ID,
    SEALED_FINAL_HOLDOUT,
    insert_archive,
)
from .downloader import archive_location, external_root, objects, verify_archive
from .ingestion import ArchiveInput, read_archive
from .profiler import PROFILE_SCHEMA, partition_time
from .report import pretty_json, write_output
from .validation import WARMUP_START, package2_plan

MANIFEST_NAME = "full_archive_manifest.json"
DEV_NAME = "dev_research.sqlite"
HOLDOUT_NAME = "final_holdout.sqlite"
MANIFEST_SCHEMA = "QUANT_RESEARCH_PHYSICAL_SPLIT_V2"


def read_manifest(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if data.get("schema_version") != MANIFEST_SCHEMA:
        raise ResearchError("Unsupported physical partition manifest")
    expected = digest({key: val for key, val in data.items() if key != "manifest_sha256"})
    if data.get("manifest_sha256") != expected:
        raise ResearchError("Physical partition manifest checksum mismatch")
    return data


def _planned_manifest(profile):
    plan = package2_plan()
    holdout = plan.final_holdout
    payload = jsonable(
        {
            "schema_version": MANIFEST_SCHEMA,
            "data_class": "PERSONAL_PUBLIC_MARKET",
            "profile_sha256": profile["profile_hash"],
            "split_id": plan.split_id,
            "split": plan,
            "physical_partitions": {
                DEV_ONLY: {"file": DEV_NAME, "start_ms": WARMUP_START, "end_ms": holdout.start_ms},
                SEALED_FINAL_HOLDOUT: {
                    "file": HOLDOUT_NAME,
                    "start_ms": holdout.start_ms,
                    "end_ms": holdout.end_ms,
                    "causal_warmup_manifest_reference": DEV_NAME,
                },
            },
            "partition_time_basis": {"klines": "OPEN_MS", "funding": "EVENT_MS", "oi": "EVENT_MS"},
            "archives": profile["archives"],
            "unpublished_metrics": (profile["acquisition"] or {}).get("unpublished_metrics", []),
        }
    )
    return {**payload, "manifest_sha256": digest(payload)}


def build_partitioned_stores(root, profile, *, schedule=None):
    root = external_root(root)
    body = {key: val for key, val in profile.items() if key != "profile_hash"}
    if (
        profile.get("schema_version") != PROFILE_SCHEMA
        or profile.get("status") != "PROFILED"
        or profile.get("profile_hash") != digest(body)
    ):
        raise ResearchError("Physical ingestion requires a verified, unblocked archive profile")
    schedule = tuple(objects() if schedule is None else schedule)
    reported = {row["path"]: row for row in profile["archives"]}
    catalog = {item.path.as_posix(): item for item in schedule}
    if (
        not reported
        or len(reported) != len(profile["archives"])
        or set(reported) - set(catalog)
        or any(item.required and key not in reported for key, item in catalog.items())
        or any(not row["checksum_verified"] for row in reported.values())
    ):
        raise ResearchError("Profile does not cover the required checksum-verified archive catalog")
    selected = [item for item in schedule if item.path.as_posix() in reported]
    manifest = _planned_manifest(profile)
    names = (DEV_NAME, HOLDOUT_NAME, MANIFEST_NAME)
    lock_path = root / ".physical-build.lock"
    with lock_path.open("x"):
        pass
    published = []
    try:
        if any((root / name).exists() for name in names):
            raise ResearchError("A partitioned store or manifest already exists")
        with tempfile.TemporaryDirectory(prefix=".physical-build-", dir=root) as directory:
            staged = Path(directory)
            _build_databases(root, staged, selected, reported, manifest)
            write_output(staged / MANIFEST_NAME, pretty_json(manifest))
            for name in names:
                path = staged / name
                path.chmod(0o444)
                os.link(path, root / name)
                published.append(root / name)
    except BaseException:
        for path in published:
            path.unlink()
        raise
    finally:
        lock_path.unlink()
    return manifest


def _build_databases(root, staged, selected, reported, manifest):
    dev_spec = manifest["physical_partitions"][DEV_ONLY]
    holdout_spec = manifest["physical_partitions"][SEALED_FINAL_HOLDOUT]
    boundary = holdout_spec["start_ms"]
    with (
        connection(staged / DEV_NAME, APP_ID, schema=SCHEMA, version=DATA_VERSION) as dev,
        connection(
            staged / HOLDOUT_NAME, SEALED_APP_ID, schema=SCHEMA, version=DATA_VERSION
        ) as holdout,
    ):
        for db, role, spec in (
            (dev, DEV_ONLY, dev_spec),
            (holdout, SEALED_FINAL_HOLDOUT, holdout_spec),
        ):
            tags = {
                "role": role,
                "start_ms": str(spec["start_ms"]),
                "end_ms": str(spec["end_ms"]),
                "split_id": manifest["split_id"],
                "full_archive_manifest": MANIFEST_NAME,
                "full_archive_manifest_sha256": manifest["manifest_sha256"],
            }
            if role == SEALED_FINAL_HOLDOUT:
                tags["causal_warmup_manifest_reference"] = DEV_NAME
            db.executemany("INSERT INTO store_metadata VALUES (?,?)", tags.items())
        for item in selected:
            key = item.path.as_posix()
            path, sidecar = archive_location(root, item)
            checksum = verify_archive(path, sidecar)
            receipt, rows = read_archive(ArchiveInput.infer(path))
            if checksum != receipt.sha256 or checksum != reported[key]["sha256"]:
                raise ResearchError(f"Archive changed after profiling: {key}")
            dev_rows, holdout_rows = [], []
            for row in rows:
                event = partition_time(row)
                if not dev_spec["start_ms"] <= event < holdout_spec["end_ms"]:
                    raise ResearchError(f"Event is outside the locked archive envelope: {key}")
                (dev_rows if event < boundary else holdout_rows).append(row)
            for db, partition_rows in ((dev, dev_rows), (holdout, holdout_rows)):
                if partition_rows:
                    scoped = replace(
                        receipt,
                        rows=len(partition_rows),
                        first_available_ms=partition_rows[0].available_ms,
                        last_available_ms=partition_rows[-1].available_ms,
                    )
                    insert_archive(db, scoped, partition_rows)
