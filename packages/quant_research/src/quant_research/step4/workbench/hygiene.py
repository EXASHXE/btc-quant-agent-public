"""UTC attribution, paired resampling and durable research artifacts."""

import hashlib
import json
import os
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd

FIELDS = frozenset(
    [
        "id",
        "family_and_mechanism",
        "variant_and_components",
        "status",
        "failure_class",
        "evidence_summary",
        "provenance",
        "revival_or_lineage",
    ]
)


def daily_returns(hourly_mtm):
    """Assign (open, close] increments to the UTC day containing close minus 1 ms."""
    dates = pd.to_datetime(hourly_mtm["close_ms"] - 1, unit="ms", utc=True)
    return hourly_mtm["bar_pct"].groupby(dates.dt.floor("D")).sum()


def weekly_returns(daily):
    return daily.groupby(daily.index - pd.to_timedelta(daily.index.weekday, unit="D")).sum()


def moving_block_bootstrap(windows, block=7, draws=1000, seed=42):
    """Return synchronized sample means, preserving window sizes and all columns."""
    rng = np.random.default_rng(seed)
    total, n = 0.0, 0
    if block < 1 or draws < 1:
        raise ValueError("positive block and draws required")
    for window in windows:
        a = np.asarray(window, float)
        if not len(a) or not np.isfinite(a).all():
            raise ValueError("empty or nonfinite window")
        size = min(block, len(a))
        starts = rng.integers(len(a) - size + 1, size=(draws, (len(a) + size - 1) // size))
        indices = (starts[..., None] + np.arange(size)).reshape(draws, -1)[:, : len(a)]
        total = total + a[indices].sum(axis=1)
        n += len(a)
    if not n:
        raise ValueError("no windows")
    return total / n


def digest(obj):
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()
    ).hexdigest()


def save_checkpoint(path, binding, result):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {"key": digest(binding), "result": result, "checksum": digest(result)}
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w") as f:
        json.dump(doc, f, allow_nan=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def load_checkpoint(path, binding):
    doc = json.loads(Path(path).read_text())
    if doc["key"] != digest(binding) or doc["checksum"] != digest(doc["result"]):
        raise ValueError("stale or corrupt checkpoint")
    return doc["result"]


REGISTRY_STATUSES = frozenset(
    ("PASS", "FAIL", "INVALID", "INCONCLUSIVE", "BLOCKED", "CLOSED_IDENTITY", "PENDING_R1_QA")
)
FAILURE_CLASSES = frozenset(
    (
        "mechanism",
        "implementation",
        "conditional",
        "engineering_invalid",
        "insufficient_evidence",
        "none",
    )
)


def validate_registry(status, failure_class):
    if status not in REGISTRY_STATUSES:
        raise ValueError(f"invalid registry status {status!r}")
    if failure_class not in FAILURE_CLASSES:
        raise ValueError(f"invalid failure_class {failure_class!r}")


def append_registry(path, record):
    if set(record) != FIELDS or not record["id"]:
        raise ValueError("expected exact eight-field registry record")
    validate_registry(record["status"], record["failure_class"])
    line = json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n"
    with Path(path).open("a", encoding="utf-8") as f:
        f.write(line)
