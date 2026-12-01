"""Versioned content and provenance manifest for an offline dataset."""

from dataclasses import dataclass

from ._common import digest, jsonable

MANIFEST_SCHEMA = "QUANT_RESEARCH_DATASET_MANIFEST_V1"


@dataclass(frozen=True, slots=True)
class ArchiveReceipt:
    filename: str
    sha256: str
    source_kind: str
    series: str
    symbol: str
    frame: str
    rows: int
    first_available_ms: int
    last_available_ms: int


@dataclass(frozen=True, slots=True)
class Gap:
    after_ms: int
    before_ms: int
    missing_rows: int


@dataclass(frozen=True, slots=True)
class SeriesCoverage:
    series: str
    symbol: str
    frame: str
    rows: int
    first_available_ms: int
    last_available_ms: int
    gaps: tuple[Gap, ...]
    content_sha256: str
    availability_bases: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class DatasetManifest:
    sources: tuple[ArchiveReceipt, ...]
    series: tuple[SeriesCoverage, ...]
    schema_version: str = MANIFEST_SCHEMA

    @property
    def manifest_hash(self):
        return digest(self)

    def as_dict(self):
        return {**jsonable(self), "manifest_hash": self.manifest_hash}
