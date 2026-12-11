"""Profile raw archive integrity and clock conventions before SQLite ingestion."""

from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta

from ._common import DAY, FRAMES, ResearchError, digest
from .downloader import archive_location, external_root, objects, verify_archive
from .funding import Cadence
from .ingestion import ArchiveInput, read_archive
from .report import pretty_json, write_output
from .validation import utc_ms

PROFILE_SCHEMA = "QUANT_RESEARCH_ARCHIVE_PROFILE_V2"
OI_LEAD_MS = utc_ms("2026-06-25T00:00:00Z")


def _period_bounds(item):
    start = datetime.fromisoformat(item.period + ("-01" if item.required else "")).replace(
        tzinfo=UTC
    )
    if item.required:
        end = (start + timedelta(days=32)).replace(day=1)
    else:
        end = start + timedelta(days=1)
    return int(start.timestamp()) * 1000, int(end.timestamp()) * 1000


def partition_time(row):
    # The last completed kline of a month belongs to its open's month, even
    # though its close is available at the next calendar boundary.
    return getattr(row, "open_ms", row.event_ms)


def oi_format(text):
    if text.isdecimal():
        return "EPOCH_MS"
    return "ISO_UTC" if text.endswith(("Z", "+00:00")) else "DATETIME_UTC_ASSUMED"


def profile_archives(sources, *, acquisitions=None):
    series = defaultdict(
        lambda: {
            "schema_counts": Counter(),
            "schemas": {},
            "availability_bases": Counter(),
            "time_deltas_ms": Counter(),
            "funding_intervals_hours": Counter(),
            "oi_conventions": defaultdict(Counter),
            "missing_timestamp_spans": [],
            "duplicate_timestamps_ms": [],
            "out_of_order_count": 0,
        }
    )
    archives = []
    errors = []
    series_times = defaultdict(dict)
    for key, source, checksum, bounds in sources:
        source_key = (source.symbol, source.series, source.frame)
        stats = series[source_key]
        rows_seen = 0
        preceding = None

        def inspect(header, raw, row, *, stats=stats, series_name=source.series):
            nonlocal rows_seen, preceding
            stats["availability_bases"][row.availability_basis] += 1
            if not rows_seen:
                columns = list(header) if header is not None else ["HEADERLESS", *raw]
                schema_key = digest(columns)
                stats["schema_counts"][schema_key] += 1
                stats["schemas"][schema_key] = columns
            rows_seen += 1
            event = partition_time(row)
            stats["out_of_order_count"] += int(preceding is not None and event < preceding)
            preceding = event
            if series_name == "oi":
                delta = event - OI_LEAD_MS
                segment = (
                    "pre_lead"
                    if delta < -7 * DAY
                    else "lead_prior_week"
                    if delta < 0
                    else "lead_following_week"
                    if delta < 7 * DAY
                    else "post_lead"
                )
                phase = event % FRAMES["5m"]
                stats["oi_conventions"][segment][
                    f"{oi_format(raw['create_time'])} phase_ms={phase}"
                ] += 1

        try:
            receipt, records = read_archive(source, inspect=inspect)
            if checksum is not None and checksum != receipt.sha256:
                raise ResearchError("Raw archive changed after SHA-256 verification")
            for row in records:
                event = partition_time(row)
                if bounds is not None and not bounds[0] <= event < bounds[1]:
                    raise ResearchError(
                        f"Timestamp {event} is outside the advertised calendar archive"
                    )
                times = series_times[source_key]
                if event in times:
                    stats["duplicate_timestamps_ms"].append(event)
                times[event] = getattr(row, "interval_hours", None)
            archives.append(
                {
                    "path": key,
                    "sha256": receipt.sha256,
                    "checksum_verified": checksum is not None,
                    "source_kind": receipt.source_kind,
                    "symbol": receipt.symbol,
                    "series": receipt.series,
                    "frame": receipt.frame,
                    "rows": receipt.rows,
                    "first_event_ms": records[0].event_ms,
                    "last_event_ms": records[-1].event_ms,
                    "first_available_ms": receipt.first_available_ms,
                    "last_available_ms": receipt.last_available_ms,
                }
            )
        except (OSError, ResearchError) as exc:
            errors.append({"path": key, "message": str(exc)})

    results = []
    for key, stats in sorted(series.items()):
        symbol, name, frame = key
        times = series_times[key]
        previous = None
        cadence = Cadence()
        for stamp, interval in sorted(times.items()):
            if previous is not None:
                stats["time_deltas_ms"][str(stamp - previous)] += 1
            if name == "funding":
                stats["funding_intervals_hours"][
                    str(interval) if interval is not None else "UNDECLARED"
                ] += 1
                missing = cadence.observe(stamp, interval)
            else:
                missing = 0 if previous is None else max(0, (stamp - previous) // FRAMES[frame] - 1)
            if missing:
                stats["missing_timestamp_spans"].append(
                    {
                        "after_ms": previous,
                        "before_ms": stamp,
                        "estimated_missing_rows": missing,
                    }
                )
            previous = stamp
        if len(stats["schemas"]) > 1:
            errors.append(
                {"path": "/".join(key), "message": "Unexpected raw schema change within a series"}
            )
        if stats["duplicate_timestamps_ms"]:
            errors.append({"path": "/".join(key), "message": "Duplicate archive event timestamps"})
        results.append({"symbol": symbol, "series": name, "frame": frame, **stats})
    payload = {
        "schema_version": PROFILE_SCHEMA,
        "data_class": "PERSONAL_PUBLIC_MARKET",
        "oi_clock_lead_utc": "2026-06-25T00:00:00Z",
        "oi_availability_assumption": "OBSERVED_EVENT_PLUS_ONE_5M_PERIOD",
        "acquisition": acquisitions,
        "archives": archives,
        "series": results,
        "errors": errors,
        "status": "BLOCKED" if errors or (acquisitions or {}).get("blocking_error") else "PROFILED",
    }
    return {**payload, "profile_hash": digest(payload)}


def profile_download(root, *, acquisitions=None, schedule=None):
    root = external_root(root)
    sources = []
    acquired = {} if acquisitions is None else dict(acquisitions["verified"])
    unpublished = []
    errors = []
    for item in objects() if schedule is None else schedule:
        key = item.path.as_posix()
        if acquisitions is not None and key not in acquired:
            continue
        path, sidecar = archive_location(root, item)
        if (
            acquisitions is None
            and not item.required
            and not path.exists()
            and not sidecar.exists()
        ):
            unpublished.append(key)
            continue
        try:
            checksum = verify_archive(path, sidecar)
            if key in acquired and acquired[key] != checksum:
                raise ResearchError("Checksum differs from the recorded acquisition")
            sources.append((key, ArchiveInput.infer(path), checksum, _period_bounds(item)))
        except (OSError, ResearchError) as exc:
            errors.append({"path": key, "message": str(exc)})
    if acquisitions is None:
        acquisitions = {
            "verified": {source[0]: source[2] for source in sources},
            "unpublished_metrics": unpublished,
            "blocking_error": None,
            "archive_files_verified": len(sources),
        }
    report = profile_archives(sources, acquisitions=acquisitions)
    if errors:
        report["errors"].extend(errors)
        report["status"] = "BLOCKED"
        report["profile_hash"] = digest(
            {key: val for key, val in report.items() if key != "profile_hash"}
        )
    return report


def profile_markdown(report):
    download = report["acquisition"] or {}
    lines = [
        "# Binance USD-M Data Vision archive profile",
        "",
        f"- Status {report['status']}",
        f"- Verified and parsed archives {len(report['archives'])}",
        f"- Archive profile SHA-256 `{report['profile_hash']}`",
        f"- Unpublished metrics days {len(download.get('unpublished_metrics', ()))}",
        "- Metrics visibility uses a modeled 5-minute lag from the archived event timestamp.",
        "",
    ]
    if error := download.get("blocking_error"):
        lines += ["## Acquisition blocker", "", f"- {error['message']}", ""]
    if report["errors"]:
        lines += ["## Integrity findings", ""]
        lines.extend(f"- `{row['path']}` {row['message']}" for row in report["errors"])
        lines.append("")
    lines += [
        "## Profile by series",
        "",
        "| Symbol | Series | Frame | Schemas | Timestamp gaps | Duplicates | Out of order | Funding intervals (h) |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | --- |",
    ]
    for row in report["series"]:
        cadence = ", ".join(
            f"{interval} ({count})"
            for interval, count in sorted(row["funding_intervals_hours"].items())
        )
        lines.append(
            f"| {row['symbol']} | {row['series']} | {row['frame']} | {len(row['schemas'])} | "
            f"{len(row['missing_timestamp_spans'])} | {len(row['duplicate_timestamps_ms'])} | "
            f"{row['out_of_order_count']} | {cadence} |"
        )
    lines += ["", "## Metrics timestamps around 2026-06-25 UTC", ""]
    for row in report["series"]:
        for segment, counts in sorted(row["oi_conventions"].items()):
            modes = ", ".join(f"{basis} ({count})" for basis, count in sorted(counts.items()))
            lines.append(f"- {row['symbol']} {segment.replace('_', ' ')} — {modes}")
    if not any(row["oi_conventions"] for row in report["series"]):
        lines.append("- No metrics archives were profiled.")
    return "\n".join([*lines, ""])


def write_profile(report, output_json, output_markdown):
    if output_json:
        write_output(output_json, pretty_json(report))
    if output_markdown:
        write_output(output_markdown, profile_markdown(report))
