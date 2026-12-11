"""Isolated, immutable Track C slot ledger."""

from pathlib import Path

from quant_research._common import ResearchError, digest_text, encode
from quant_research._database import connection

from .specs import TRACK_C_SLOTS

TRACK_C_REGISTRY_PATH = "/root/.quant-research-data/track_c_experiments.sqlite"
TRACK_C_TRIAL_CAP = 16
APP_ID = 0x514E5443
SCHEMA = (
    """CREATE TABLE track_c_trials (
        slot TEXT PRIMARY KEY,
        dataset_manifest_hash TEXT NOT NULL,
        spec_hash TEXT NOT NULL UNIQUE,
        tag TEXT NOT NULL CHECK (tag IN ('CANDIDATE','NON_PROMOTABLE','AUDIT_ONLY')),
        state TEXT NOT NULL CHECK (state IN ('RESERVED','COMPLETED')),
        metrics_summary TEXT NOT NULL
    )""",
    """CREATE TRIGGER track_c_cap BEFORE INSERT ON track_c_trials
       WHEN (SELECT count(*) FROM track_c_trials) >= 16
       BEGIN SELECT RAISE(ABORT, 'Track C trial cap'); END""",
    """CREATE TRIGGER track_c_frozen BEFORE UPDATE ON track_c_trials
       WHEN OLD.state = 'COMPLETED' OR NEW.spec_hash != OLD.spec_hash OR NEW.slot != OLD.slot
         OR NEW.tag != OLD.tag OR NEW.dataset_manifest_hash != OLD.dataset_manifest_hash
       BEGIN SELECT RAISE(ABORT, 'Track C row is frozen'); END""",
    """CREATE TRIGGER track_c_no_delete BEFORE DELETE ON track_c_trials
       BEGIN SELECT RAISE(ABORT, 'Track C rows are append-only'); END""",
)


class TrackCRegistry:
    def __init__(self, path=TRACK_C_REGISTRY_PATH):
        self.path = Path(path)

    def reserve(self, dataset_manifest_hash, slot, spec_hash):
        dataset_manifest_hash, spec_hash = map(digest_text, (dataset_manifest_hash, spec_hash))
        if slot not in TRACK_C_SLOTS:
            raise ResearchError(
                f"Unregistered Track C slot or beyond the {TRACK_C_TRIAL_CAP}-trial cap"
            )
        with connection(self.path, APP_ID, schema=SCHEMA) as db:
            old = db.execute("SELECT * FROM track_c_trials WHERE slot=?", (slot,)).fetchone()
            if old:
                if (old["dataset_manifest_hash"], old["spec_hash"]) != (
                    dataset_manifest_hash,
                    spec_hash,
                ):
                    raise ResearchError("Track C slot is already frozen")
                return
            if db.execute(
                "SELECT 1 FROM track_c_trials WHERE spec_hash=?", (spec_hash,)
            ).fetchone():
                raise ResearchError("Track C stresses must reuse the same slot")
            db.execute(
                "INSERT INTO track_c_trials VALUES (?, ?, ?, ?, 'RESERVED', '{}')",
                (slot, dataset_manifest_hash, spec_hash, TRACK_C_SLOTS[slot]),
            )

    def finish(self, slot, spec_hash, metrics):
        summary = encode(metrics)
        with connection(self.path, APP_ID, schema=SCHEMA) as db:
            old = db.execute("SELECT * FROM track_c_trials WHERE slot=?", (slot,)).fetchone()
            if not old or old["spec_hash"] != spec_hash:
                raise ResearchError("Track C result does not match a reserved slot")
            if old["state"] == "COMPLETED":
                if old["metrics_summary"] != summary:
                    raise ResearchError("Completed Track C results are immutable")
                return
            db.execute(
                "UPDATE track_c_trials SET state='COMPLETED', metrics_summary=? WHERE slot=?",
                (summary, slot),
            )

    def rows(self):
        with connection(self.path, APP_ID) as db:
            return tuple(
                dict(row) for row in db.execute("SELECT * FROM track_c_trials ORDER BY slot")
            )
