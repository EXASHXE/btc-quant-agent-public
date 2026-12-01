"""Read local USD-M Data Vision CSV/ZIP archives without downloading or extracting."""

import csv
import re
import zipfile
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from io import BytesIO, TextIOWrapper
from itertools import chain
from pathlib import Path, PurePosixPath

from ._common import FRAMES, ResearchError, local_path, timestamp
from .manifest import ArchiveReceipt
from .records import (
    MODELED_CONSERVATIVE_LAG,
    RECORDED_EVENT_TIME,
    Funding,
    Kline,
    OpenInterest,
    validate_symbol,
)

LOCAL_ARCHIVE = "LOCAL_PUBLIC_ARCHIVE"
SYNTHETIC_FIXTURE = "SYNTHETIC_FIXTURE"
NAME = re.compile(r"([A-Z]+USDT)-(1d|4h|1h|15m|5m|fundingRate|metrics)(?:-.+)?\.(?:csv|zip)\Z")
UTC_EPOCH = datetime(1970, 1, 1)
SCIENTIFIC_NUMBER = re.compile(r"[+-]?[0-9]{1,40}(?:\.[0-9]{1,40})?[eE]([+-]?[0-9]{1,3})\Z")
SERIES = {"klines": set(FRAMES), "funding": {"settlement", "8h"}, "oi": {"5m"}}
COLUMNS = {
    "klines": (
        "open_time",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "close_time",
        "quote_volume",
        "count",
        "taker_buy_volume",
        "taker_buy_quote_volume",
        "ignore",
    ),
    "funding": ("calc_time", "funding_interval_hours", "last_funding_rate", "mark_price"),
    "oi": ("create_time", "symbol", "sum_open_interest", "sum_open_interest_value"),
}
ALIASES = {
    "open_timestamp": "open_time",
    "close_timestamp": "close_time",
    "quote_asset_volume": "quote_volume",
    "number_of_trades": "count",
    "taker_buy_base_asset_volume": "taker_buy_volume",
    "taker_buy_quote_asset_volume": "taker_buy_quote_volume",
    "funding_time": "calc_time",
    "fundingtime": "calc_time",
    "funding_rate": "last_funding_rate",
    "fundingrate": "last_funding_rate",
    "markprice": "mark_price",
}
REQUIRED = {
    "klines": set(COLUMNS["klines"][:7]),
    "funding": {"calc_time", "last_funding_rate"},
    "oi": {"create_time", "symbol", "sum_open_interest"},
}


@dataclass(frozen=True, slots=True)
class ArchiveInput:
    path: Path
    symbol: str
    series: str
    frame: str
    source_kind: str = LOCAL_ARCHIVE

    def __post_init__(self):
        object.__setattr__(self, "path", local_path(self.path))
        validate_symbol(self.symbol)
        if self.frame not in SERIES.get(self.series, ()) or self.source_kind not in {
            LOCAL_ARCHIVE,
            SYNTHETIC_FIXTURE,
        }:
            raise ResearchError("Invalid archive series, frame or source kind")
        if self.series == "funding":
            object.__setattr__(self, "frame", "settlement")
        if self.path.suffix.lower() not in {".csv", ".zip"}:
            raise ResearchError("Expected a local .csv or .zip archive")

    @classmethod
    def infer(cls, path, *, symbol=None, series=None, frame=None, source_kind=LOCAL_ARCHIVE):
        if match := NAME.fullmatch(Path(path).name):
            named_symbol, family = match.groups()
            named_series, named_frame = {
                "fundingRate": ("funding", "settlement"),
                "metrics": ("oi", "5m"),
            }.get(
                family,
                ("klines", family),
            )
            if any(
                x is not None and x != y and (x, y) != ("8h", "settlement")
                for x, y in zip(
                    (symbol, series, frame),
                    (named_symbol, named_series, named_frame),
                    strict=True,
                )
            ):
                raise ResearchError("Explicit metadata conflicts with archive filename")
            symbol, series, frame = named_symbol, named_series, named_frame
        if not all((symbol, series, frame)):
            raise ResearchError("Archive filename requires explicit --symbol, --series and --frame")
        return cls(Path(path), symbol, series, frame, source_kind)


def epoch_ms(value):
    if re.fullmatch(r"[0-9]{1,13}", value):
        return timestamp(int(value))
    raise ResearchError("Expected UTC epoch milliseconds")


def oi_time(value):
    if value.isascii() and value.isdecimal():
        return epoch_ms(value)
    if not re.fullmatch(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:\.\d{1,3})?(?:Z|\+00:00)?", value):
        raise ResearchError("Invalid Data Vision metrics UTC timestamp")
    # The format check accepts only UTC. Strip its notation and use exact timedelta arithmetic.
    stamp = datetime.fromisoformat(value.removesuffix("Z").removesuffix("+00:00"))
    delta = stamp - UTC_EPOCH
    return timestamp((delta.days * 86_400 + delta.seconds) * 1000 + delta.microseconds // 1000)


def optional(row, name):
    return row.get(name) or None


def archive_number(value):
    if value is not None and (match := SCIENTIFIC_NUMBER.fullmatch(value)):
        if abs(int(match[1])) > 80:
            raise ResearchError("Archive decimal exponent exceeds the supported range")
        return Decimal(value)
    return value


def observation(source, row):
    symbol = source.symbol
    if source.series == "klines":
        opened, raw_close = epoch_ms(row["open_time"]), epoch_ms(row["close_time"])
        close = raw_close + 1
        count = optional(row, "count")
        if count is not None and not re.fullmatch(r"[0-9]+", count):
            raise ResearchError("Invalid kline trade count")
        return Kline(
            symbol,
            source.frame,
            opened,
            close,
            close,
            archive_number(row["open"]),
            archive_number(row["high"]),
            archive_number(row["low"]),
            archive_number(row["close"]),
            archive_number(row["volume"]),
            archive_number(optional(row, "quote_volume")),
            int(count) if count else None,
            archive_number(optional(row, "taker_buy_volume")),
            archive_number(optional(row, "taker_buy_quote_volume")),
        )
    if source.series == "funding":
        when = epoch_ms(row["calc_time"])
        interval = optional(row, "funding_interval_hours")
        if interval is not None and not re.fullmatch(r"[0-9]{1,2}", interval):
            raise ResearchError("Invalid archived funding interval")
        return Funding(
            symbol,
            when,
            when,
            archive_number(row["last_funding_rate"]),
            archive_number(optional(row, "mark_price")),
            int(interval) if interval else None,
        )
    if row["symbol"] != symbol:
        raise ResearchError("Metrics symbol differs from archive metadata")
    when = oi_time(row["create_time"])
    synthetic = source.source_kind == SYNTHETIC_FIXTURE
    return OpenInterest(
        symbol,
        when,
        when if synthetic else when + FRAMES["5m"],
        archive_number(row["sum_open_interest"]),
        archive_number(optional(row, "sum_open_interest_value")),
        RECORDED_EVENT_TIME if synthetic else MODELED_CONSERVATIVE_LAG,
    )


def parse_csv(binary, source, *, inspect=None):
    with TextIOWrapper(binary, encoding="utf-8-sig", newline="") as stream:
        csv_rows = csv.reader(stream, strict=True)
        first = next(csv_rows, None)
        if not first:
            raise ResearchError("Empty archive")
        header = tuple(ALIASES.get(cell.strip().lower(), cell.strip().lower()) for cell in first)
        raw_header = tuple(cell.strip() for cell in first)
        required = REQUIRED[source.series]
        if required.issubset(header):
            if len(set(header)) != len(header):
                raise ResearchError("Duplicate CSV column")
            rows = csv_rows
            has_header = True
        else:
            header = COLUMNS[source.series]
            rows = chain((first,), csv_rows)
            has_header = False
        result = []
        for fields in rows:
            if not fields or not any(cell.strip() for cell in fields):
                continue
            try:
                minimum = len(required)
                if len(fields) < minimum or (source.series != "oi" and len(fields) > len(header)):
                    raise ResearchError("Unexpected CSV field count")
                row = dict(zip(header, (cell.strip() for cell in fields)))
                if not required.issubset(row):
                    raise ResearchError("Required archive field missing")
                result.append(observation(source, row))
                if inspect is not None:
                    inspect(raw_header if has_header else None, row, result[-1])
            except (KeyError, ValueError, OverflowError) as exc:
                raise ResearchError(
                    f"{source.path.name}, CSV line {csv_rows.line_num}: {exc}"
                ) from exc
    if not result:
        raise ResearchError("Archive contains no observations")
    return result


def read_archive(source: ArchiveInput, *, inspect=None):
    data = source.path.read_bytes()
    try:
        if source.path.suffix.lower() == ".zip":
            with zipfile.ZipFile(BytesIO(data)) as archive:
                members = [item for item in archive.infolist() if not item.is_dir()]
                if len(members) != 1:
                    raise ResearchError("A Data Vision ZIP must contain one CSV")
                member = members[0]
                name = PurePosixPath(member.filename)
                if (
                    name.is_absolute()
                    or len(name.parts) != 1
                    or "\\" in member.filename
                    or name.suffix.lower() != ".csv"
                ):
                    raise ResearchError("Unsafe or unsupported archive member")
                if NAME.fullmatch(name.name):
                    ArchiveInput.infer(
                        source.path.with_name(name.name),
                        symbol=source.symbol,
                        series=source.series,
                        frame=source.frame,
                        source_kind=source.source_kind,
                    )
                rows = parse_csv(archive.open(member), source, inspect=inspect)
        else:
            rows = parse_csv(BytesIO(data), source, inspect=inspect)
    except (csv.Error, UnicodeError, zipfile.BadZipFile) as exc:
        raise ResearchError(f"Invalid archive {source.path.name}") from exc
    rows.sort(key=lambda row: row.available_ms)
    manifest = ArchiveReceipt(
        source.path.name,
        sha256(data).hexdigest(),
        source.source_kind,
        source.series,
        source.symbol,
        source.frame,
        len(rows),
        rows[0].available_ms,
        rows[-1].available_ms,
    )
    return manifest, rows
