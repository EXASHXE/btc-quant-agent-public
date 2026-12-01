"""Versioned, append-only experiment trials in a local research SQLite database."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from ._common import ResearchError, digest, digest_text, encode, local_path
from ._database import connection
from .interfaces import freeze

REGISTRY_SCHEMA = "QUANT_RESEARCH_EXPERIMENT_V1"
APP_ID = 0x51524531
SCHEMA = (
    """CREATE TABLE experiments (
    experiment_id TEXT PRIMARY KEY, dataset_manifest_hash TEXT NOT NULL, spec_hash TEXT NOT NULL,
    trial_index INTEGER NOT NULL, split_config TEXT NOT NULL, metrics_summary TEXT NOT NULL,
    promotion_status TEXT NOT NULL,
    UNIQUE(dataset_manifest_hash, trial_index)
) WITHOUT ROWID""",
)


class PromotionStatus(StrEnum):
    BASELINE = "BASELINE"
    CANDIDATE = "CANDIDATE"
    REJECTED = "REJECTED"
    PROMOTED = "PROMOTED"
    NON_PROMOTABLE = "NON_PROMOTABLE"
    AUDIT_ONLY = "AUDIT_ONLY"


@dataclass(frozen=True, slots=True)
class ExperimentRecord:
    experiment_id: str
    dataset_manifest_hash: str
    spec_hash: str
    trial_index: int
    split_config: Mapping
    metrics_summary: Mapping
    promotion_status: str
    schema_version: str = REGISTRY_SCHEMA


def _record(row):
    data = dict(row)
    for name in ("split_config", "metrics_summary"):
        data[name] = freeze(json.loads(data[name]))
    return ExperimentRecord(**data)


P3_REGISTRY_PATH = "/root/.quant-research-data/p3_experiments.sqlite"
P3_TRIAL_CAP = 24
P3_SLOTS = {
    "TRACK_A_PRIMARY": tuple(f"TA-{i:02}" for i in range(1, 9)),
    "TRACK_B_PRIMARY": tuple(f"TB-{i:02}" for i in range(1, 7)),
    "TRACK_A_NEIGHBOR": tuple(f"RN-{i:02}" for i in range(1, 5)),
    "TRACK_B_NEIGHBOR": tuple(f"RN-{i:02}" for i in range(5, 9)),
    "AUDIT": ("AU-01", "AU-02"),
    "ANCHOR": ("T00",),
}
P3_TABLE = """CREATE TABLE IF NOT EXISTS p3_trials (
    dataset_manifest_hash TEXT NOT NULL, slot TEXT NOT NULL, spec_hash TEXT NOT NULL,
    slot_group TEXT NOT NULL, promotion_status TEXT NOT NULL, state TEXT NOT NULL,
    metrics_summary TEXT NOT NULL, PRIMARY KEY (dataset_manifest_hash,slot),
    UNIQUE (dataset_manifest_hash,spec_hash)
) WITHOUT ROWID"""


class ExperimentRegistry:
    def __init__(self, path):
        self.path = local_path(path)

    def register(
        self,
        *,
        dataset_manifest_hash,
        spec_hash,
        split_config,
        metrics_summary,
        promotion_status=PromotionStatus.BASELINE,
    ):
        if self.path.name == "p3_experiments.sqlite":
            raise ResearchError("The global P3 registry requires a preregistered trial slot")
        dataset_manifest_hash, spec_hash = map(digest_text, (dataset_manifest_hash, spec_hash))
        try:
            status = PromotionStatus(promotion_status).value
        except ValueError as exc:
            raise ResearchError("Invalid promotion status") from exc
        split_text, metrics_text = encode(split_config), encode(metrics_summary)
        if not split_text.startswith("{") or not metrics_text.startswith("{"):
            raise ResearchError("Experiment split and metrics must be JSON objects")
        with connection(self.path, APP_ID, schema=SCHEMA) as db:
            trial = (
                1
                + db.execute(
                    "SELECT COALESCE(MAX(trial_index),0) FROM experiments WHERE dataset_manifest_hash=?",
                    (dataset_manifest_hash,),
                ).fetchone()[0]
            )
            identity = digest(
                [REGISTRY_SCHEMA, dataset_manifest_hash, spec_hash, trial, split_text]
            )
            db.execute(
                "INSERT INTO experiments VALUES (?,?,?,?,?,?,?)",
                (
                    identity,
                    dataset_manifest_hash,
                    spec_hash,
                    trial,
                    split_text,
                    metrics_text,
                    status,
                ),
            )
            row = db.execute(
                "SELECT * FROM experiments WHERE experiment_id=?", (identity,)
            ).fetchone()
            return _record(row)

    def get(self, experiment_id):
        with connection(self.path, APP_ID) as db:
            row = db.execute(
                "SELECT * FROM experiments WHERE experiment_id=?", (digest_text(experiment_id),)
            ).fetchone()
            return _record(row) if row is not None else None

    def list(self, dataset_manifest_hash=None):
        with connection(self.path, APP_ID) as db:
            if dataset_manifest_hash is None:
                rows = db.execute(
                    "SELECT * FROM experiments ORDER BY dataset_manifest_hash,trial_index"
                )
            else:
                rows = db.execute(
                    "SELECT * FROM experiments WHERE dataset_manifest_hash=? ORDER BY trial_index",
                    (digest_text(dataset_manifest_hash),),
                )
            return tuple(_record(row) for row in rows)

    def reserve_p3(self, *, dataset_manifest_hash, slot, spec_hash):
        dataset_manifest_hash, spec_hash = map(digest_text, (dataset_manifest_hash, spec_hash))
        group = next((group for group, slots in P3_SLOTS.items() if slot in slots), None)
        if group is None:
            raise ResearchError(
                f"Unregistered trial slot or beyond the {P3_TRIAL_CAP}-trial cap: {slot}"
            )
        status = (
            PromotionStatus.BASELINE
            if group == "ANCHOR"
            else PromotionStatus.NON_PROMOTABLE
            if group.endswith("_NEIGHBOR")
            else PromotionStatus.AUDIT_ONLY
            if group == "AUDIT"
            else PromotionStatus.CANDIDATE
        )
        with connection(self.path, APP_ID, schema=SCHEMA) as db:
            db.execute(P3_TABLE)
            existing = db.execute(
                "SELECT * FROM p3_trials WHERE dataset_manifest_hash=? AND slot=?",
                (dataset_manifest_hash, slot),
            ).fetchone()
            if existing:
                if existing["spec_hash"] != spec_hash:
                    raise ResearchError(f"P3 trial slot {slot} is already frozen")
                return dict(existing)
            duplicate = db.execute(
                "SELECT slot FROM p3_trials WHERE dataset_manifest_hash=? AND spec_hash=?",
                (dataset_manifest_hash, spec_hash),
            ).fetchone()
            if duplicate:
                raise ResearchError(
                    f"Spec already registered at {duplicate['slot']}; stresses reuse that slot"
                )
            count = db.execute(
                "SELECT COUNT(DISTINCT spec_hash) FROM p3_trials WHERE dataset_manifest_hash=? AND slot!='T00'",
                (dataset_manifest_hash,),
            ).fetchone()[0]
            if slot != "T00" and count >= P3_TRIAL_CAP:
                raise ResearchError(f"P3 distinct-spec budget is exhausted ({P3_TRIAL_CAP})")
            values = (dataset_manifest_hash, slot, spec_hash, group, status.value, "RESERVED", "{}")
            db.execute("INSERT INTO p3_trials VALUES (?,?,?,?,?,?,?)", values)
            return dict(
                db.execute(
                    "SELECT * FROM p3_trials WHERE dataset_manifest_hash=? AND slot=?",
                    (dataset_manifest_hash, slot),
                ).fetchone()
            )

    def finish_p3(self, *, dataset_manifest_hash, slot, spec_hash, metrics_summary):
        dataset_manifest_hash, spec_hash = map(digest_text, (dataset_manifest_hash, spec_hash))
        summary = encode(metrics_summary)
        with connection(self.path, APP_ID, schema=SCHEMA) as db:
            old = db.execute(
                "SELECT * FROM p3_trials WHERE dataset_manifest_hash=? AND slot=?",
                (dataset_manifest_hash, slot),
            ).fetchone()
            if old is None or old["spec_hash"] != spec_hash:
                raise ResearchError("P3 result does not match a reserved spec")
            if old["state"] == "COMPLETED" and old["metrics_summary"] != summary:
                raise ResearchError("A completed P3 result is immutable")
            db.execute(
                "UPDATE p3_trials SET state='COMPLETED',metrics_summary=? WHERE dataset_manifest_hash=? AND slot=?",
                (summary, dataset_manifest_hash, slot),
            )

    def list_p3(self, dataset_manifest_hash):
        if not self.path.exists():
            return ()
        with connection(self.path, APP_ID) as db:
            rows = db.execute(
                "SELECT * FROM p3_trials WHERE dataset_manifest_hash=? ORDER BY slot",
                (digest_text(dataset_manifest_hash),),
            )
            return tuple(
                {**dict(row), "metrics_summary": json.loads(row["metrics_summary"])} for row in rows
            )

    def p3_budget(self, dataset_manifest_hash):
        rows = self.list_p3(dataset_manifest_hash)
        used = sum(row["slot"] != "T00" for row in rows)
        return {
            "cap": P3_TRIAL_CAP,
            "used": used,
            "remaining": P3_TRIAL_CAP - used,
            "remaining_by_group": {
                group: len(slots) - sum(row["slot"] in slots for row in rows)
                for group, slots in P3_SLOTS.items()
                if group != "ANCHOR"
            },
        }
