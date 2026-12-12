"""Single-writer append-only trial ledger. Exploration never increments M."""

import json
from datetime import datetime, timedelta
from pathlib import Path

from .._common import ResearchError
from .contracts import Pool

HEADER = {
    "schema": "QUANT_RESEARCH_LEDGER_V2",
    "m_initial": 0,
    "legacy_research_1_0_ref": {"m_global": 34, "status": "ARCHIVED_READ_ONLY"},
    "l1_prior_exposure": True,
}
FIELDS = (
    "seq",
    "recorded_at_utc",
    "record_type",
    "data_pool",
    "strategy_id",
    "variant_id",
    "spec_hash",
    "code_commit",
    "m_delta",
    "m_after",
    "result_status",
    "evidence_path",
    "note",
)


def validate(rows):
    counted = set()
    m = k = 0
    for seq, row in enumerate(rows, 1):
        if not isinstance(row, dict) or row.keys() != set(FIELDS):
            raise ResearchError("Expected 13 ledger fields")
        if any(type(row[f]) is not int for f in ("seq", "m_delta", "m_after")) or any(
            not isinstance(row[f], str) or (f != "note" and not row[f].strip())
            for f in FIELDS
            if f not in ("seq", "m_delta", "m_after")
        ):
            raise ResearchError("Invalid flat ledger field")
        kind, delta = row["record_type"], row["m_delta"]
        if (
            kind not in {"EXPLORATION", "PARAM_COMPARE", "FROZEN_VERIFY"}
            or row["data_pool"] not in set(Pool)
            or datetime.fromisoformat(row["recorded_at_utc"]).utcoffset() != timedelta(0)
            or seq != row["seq"]
            or delta not in (0, 1)
            or kind != "FROZEN_VERIFY"
            and delta
            or row["m_after"] != m + delta
        ):
            raise ResearchError("Invalid ledger sequence, type, pool, UTC or M")
        if delta:
            identity = tuple(
                row[key] for key in ("data_pool", "strategy_id", "variant_id", "spec_hash")
            )
            if identity in counted:
                raise ResearchError("Duplicate counted identity")
            counted.add(identity)
        m += delta
        k += kind in {"EXPLORATION", "PARAM_COMPARE"}
    return m, k


def read(path):
    with Path(path).open(encoding="utf-8") as stream:
        if json.loads(stream.readline()) != HEADER:
            raise ResearchError("Invalid ledger header")
        rows = [json.loads(line) for line in stream]
    validate(rows)
    return rows


def append(path, row):
    path = Path(path)
    exists = path.exists()
    rows = read(path) if exists else []
    totals = validate([*rows, row])
    if exists:
        with path.open("rb") as stream:
            stream.seek(-1, 2)
            if stream.read(1) != b"\n":
                raise ResearchError("Incomplete ledger line")
    with path.open("a" if exists else "x", encoding="utf-8", newline="\n") as stream:
        if not exists:
            stream.write(json.dumps(HEADER) + "\n")
        stream.write(json.dumps(row) + "\n")
    return totals
