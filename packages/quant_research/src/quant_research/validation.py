"""Chronological diagnostic partitions and metadata-only final OOS seal."""

from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from itertools import pairwise

from ._common import DAY, ResearchError, digest, digest_text, jsonable, timestamp

SPLIT_SCHEMA = "QUANT_RESEARCH_CHRONOLOGICAL_SPLIT_V1"


@dataclass(frozen=True, slots=True)
class Window:
    start_ms: int
    end_ms: int

    def __post_init__(self):
        timestamp(self.start_ms)
        timestamp(self.end_ms)
        if self.end_ms <= self.start_ms:
            raise ResearchError("Empty chronological window")

    def contains(self, time_ms):
        return self.start_ms <= timestamp(time_ms) < self.end_ms


@dataclass(frozen=True, slots=True)
class SplitConfig:
    start_ms: int
    end_ms: int
    train_ms: int | None = None
    walk_forward_ms: int | None = None
    holdout_ms: int | None = None
    purge_ms: int = DAY
    embargo_ms: int = DAY
    calendar_windows: tuple[Window, ...] = ()

    def __post_init__(self):
        Window(self.start_ms, self.end_ms)
        timestamp(self.purge_ms)
        timestamp(self.embargo_ms)
        widths = (self.train_ms, self.walk_forward_ms, self.holdout_ms)
        if self.calendar_windows:
            if (
                any(value is not None for value in widths)
                or len(self.calendar_windows) < 3
                or self.calendar_windows[0].start_ms != self.start_ms
                or self.calendar_windows[-1].end_ms != self.end_ms
                or any(a.end_ms != b.start_ms for a, b in pairwise(self.calendar_windows))
            ):
                raise ResearchError(
                    "Calendar split must cover the envelope with contiguous UTC windows"
                )
        else:
            for size in widths:
                if timestamp(size) == 0:
                    raise ResearchError("Train, walk-forward and holdout spans must be positive")

    @classmethod
    def from_calendar(cls, boundaries, *, purge_ms=DAY, embargo_ms=DAY):
        stamps = [utc_ms(boundary) for boundary in boundaries]
        windows = tuple(Window(start, end) for start, end in pairwise(stamps))
        if len(windows) < 3:
            raise ResearchError(
                "Calendar split requires IS, walk-forward and final holdout windows"
            )
        return cls(
            stamps[0],
            stamps[-1],
            purge_ms=purge_ms,
            embargo_ms=embargo_ms,
            calendar_windows=windows,
        )

    @classmethod
    def from_json(cls, data):
        if "utc_boundaries" in data:
            data = dict(data)
            return cls.from_calendar(data.pop("utc_boundaries"), **data)
        return cls(**data)


def utc_ms(text):
    if not isinstance(text, str) or not text.endswith("Z"):
        raise ResearchError("Use an explicit ISO-8601 UTC timestamp ending in Z")
    stamp = datetime.fromisoformat(text.removesuffix("Z"))
    if stamp.tzinfo is not None or "T" not in text or stamp.microsecond % 1000:
        raise ResearchError("UTC timestamps must specify time to millisecond precision or coarser")
    delta = stamp.replace(tzinfo=UTC) - datetime(1970, 1, 1, tzinfo=UTC)
    return timestamp(delta.days * DAY + delta.seconds * 1000 + delta.microseconds // 1000)


@dataclass(frozen=True, slots=True)
class ValidationPlan:
    config: SplitConfig
    train: Window
    walk_forward: tuple[Window, ...]
    final_holdout: Window
    schema_version: str = SPLIT_SCHEMA

    def select(self, partition):
        if partition in {"train", "IS"}:
            return self.train
        if partition in {"final-holdout", "final_holdout"}:
            raise ResearchError("Final OOS holdout is sealed")
        if isinstance(partition, str) and partition.startswith("WF"):
            partition = "walk-forward-" + partition[2:]
        if isinstance(partition, str) and partition.startswith("walk-forward-"):
            index = partition.removeprefix("walk-forward-")
            if (
                index.isascii()
                and index.isdecimal()
                and len(index) <= 10
                and 1 <= int(index) <= len(self.walk_forward)
            ):
                return self.walk_forward[int(index) - 1]
        raise ResearchError("Unknown chronological partition")

    @property
    def split_id(self):
        return digest(self)

    def sealed_metadata(self, dataset_manifest_hash, spec_hash, partition):
        selected = self.select(partition)
        return {
            **jsonable(self),
            "selected_partition": partition,
            "split_id": self.split_id,
            "selected_window": jsonable(selected),
            "final_holdout_status": "SEALED",
            "holdout_seal": digest(
                [digest_text(dataset_manifest_hash), digest_text(spec_hash), self]
            ),
        }


def split_chronologically(config: SplitConfig):
    if config.calendar_windows:
        *development, holdout = config.calendar_windows
        train, *walk_forward = (
            Window(w.start_ms + config.embargo_ms, w.end_ms - config.purge_ms) for w in development
        )
        return ValidationPlan(config, train, tuple(walk_forward), holdout)

    train = Window(config.start_ms, config.start_ms + config.train_ms)
    holdout_start = config.end_ms - config.holdout_ms
    holdout = Window(holdout_start, config.end_ms)
    gap = config.purge_ms + config.embargo_ms
    cursor = train.end_ms + gap
    windows = []
    while cursor + config.walk_forward_ms + gap <= holdout.start_ms:
        windows.append(Window(cursor, cursor + config.walk_forward_ms))
        cursor = windows[-1].end_ms + gap
    if not windows:
        raise ResearchError("Envelope cannot fit train, walk-forward, protected gaps and holdout")
    return ValidationPlan(config, train, tuple(windows), holdout)


WARMUP_START = utc_ms("2023-09-01T00:00:00Z")
PACKAGE2_PARTITIONS = ("IS", "WF1", "WF2", "WF3", "WF4", "WF5", "WF6")


@lru_cache(maxsize=1)
def package2_plan():
    dates = (
        "2023-11-01",
        "2024-11-01",
        "2025-02-01",
        "2025-05-01",
        "2025-08-01",
        "2025-11-01",
        "2026-02-01",
        "2026-05-01",
        "2026-11-01",
    )
    return split_chronologically(
        SplitConfig.from_calendar(tuple(day + "T00:00:00Z" for day in dates))
    )


def guard_research_window(start_ms, end_ms):
    Window(start_ms, end_ms)
    holdout = package2_plan().final_holdout
    if start_ms < holdout.end_ms and end_ms > holdout.start_ms:
        raise ResearchError("Requested timestamps overlap the sealed final holdout")
