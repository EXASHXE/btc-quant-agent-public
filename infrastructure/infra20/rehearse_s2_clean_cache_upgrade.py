#!/usr/bin/env python3
"""Deterministic offline clean-cache S2 upgrade rehearsal (EXOGENOUS_S2_LIVE_V1).

Zero production mutation; operates strictly inside isolated temporary directories.
Exercises ``apps/quant_api/src/quant_api/exogenous_feed.py`` (read-only) across:
  1. Seeding a legacy S2 cache containing points lacking per-observation ``fetched_ms``.
  2. Running a mocked HTTP 503 refresh and asserting:
       - legacy points are discarded on load and after refresh;
       - persisted cache contains zero legacy points;
       - ``build_exogenous_context`` reports ``UNAVAILABLE`` across all series.
  3. Running a verified post-close refresh (with valid closed observations for all 9
     series plus one unclosed forming bar that must be dropped) and asserting:
       - context status is restored to ``AVAILABLE``;
       - every persisted point satisfies exact integer invariant
         ``0 <= available_ms <= fetched_ms <= updated_ms``;
       - zero binary ``float`` values anywhere in persisted cache or context;
       - state survives cache reload from disk.

Also supports ``--audit-cache <path>`` to fail closed on any existing cache JSON that
contains duplicate keys, binary floats, missing ``fetched_ms``, or invalid timestamps.

Exit codes:
  0: PASS
  1: VERIFICATION_FAILED
  2: CONFIG_OR_IO_ERROR
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

# Support direct invocation without requiring editable install.
_REPO_ROOT = Path(__file__).resolve().parents[2]
for _rel in (
    "apps/quant_api/src",
    "packages/quant_core/src",
):
    _cand = str(_REPO_ROOT / _rel)
    if _cand not in sys.path:
        sys.path.insert(0, _cand)

import httpx
from quant_api import exogenous_feed
from quant_api.exogenous_calendar import nyse_close_available_ms
from quant_api.exogenous_feed import (
    ALL_SERIES_KEYS,
    CACHE_REL_PATH,
    DEFILLAMA_SERIES_KEY,
    DEFILLAMA_STABLECOIN_URL,
    EXOGENOUS_SCHEMA_VERSION,
    FARSIDE_BTC_ETF_URL,
    FARSIDE_SERIES_KEY,
    YAHOO_SERIES,
    S2ExogenousCollector,
    build_exogenous_context,
    load_exogenous_cache,
)

RECEIPT_SCHEMA_VERSION = "S2_CLEAN_CACHE_UPGRADE_REHEARSAL_V1"
EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_CONFIG_ERROR = 2

_YAHOO_PRICES: dict[str, str] = {
    "SPY": "598.25",
    "QQQ": "512.75",
    "^VIX": "16.4",
    "DX-Y.NYB": "107.12",
    "^TNX": "4.35",
    "COIN": "281.9",
    "MSTR": "392.4",
}


def _utc_ms(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=UTC).timestamp()) * 1000


def _find_float_paths(value: Any, path: str = "root") -> list[str]:
    hits: list[str] = []
    if isinstance(value, float):
        hits.append(f"{path}={value!r}")
    elif isinstance(value, Mapping):
        for k, v in value.items():
            hits.extend(_find_float_paths(v, f"{path}.{k}"))
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            hits.extend(_find_float_paths(item, f"{path}[{idx}]"))
    return hits


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, val in pairs:
        if key in obj:
            raise ValueError(f"DUPLICATE_JSON_KEY:{key}")
        obj[key] = val
    return obj


def _parse_strict_json(raw_text: str) -> Any:
    return json.loads(raw_text, parse_float=str, object_pairs_hook=_reject_duplicate_keys)


def audit_cache_document(
    doc: Mapping[str, Any],
    *,
    require_nonempty_all: bool = False,
) -> list[str]:
    """Return list of invariant violations found in a raw S2 cache document."""
    errors: list[str] = []
    if not isinstance(doc, Mapping):
        return ["CACHE_NOT_OBJECT"]
    if doc.get("schema_version") != EXOGENOUS_SCHEMA_VERSION:
        errors.append(f"BAD_SCHEMA_VERSION:{doc.get('schema_version')!r}")
    updated_ms = doc.get("updated_ms")
    if type(updated_ms) is not int or updated_ms < 0:
        errors.append(f"INVALID_UPDATED_MS:{updated_ms!r}")
        updated_ms = None
    float_hits = _find_float_paths(doc)
    if float_hits:
        errors.append(f"BINARY_FLOATS_FOUND:{','.join(float_hits[:5])}")

    series = doc.get("series")
    if not isinstance(series, Mapping):
        errors.append("SERIES_NOT_OBJECT")
        return errors

    for key in ALL_SERIES_KEYS:
        points = series.get(key)
        if not isinstance(points, list):
            errors.append(f"SERIES_NOT_LIST:{key}")
            continue
        if require_nonempty_all and not points:
            errors.append(f"SERIES_EMPTY:{key}")
            continue
        for idx, pt in enumerate(points):
            if not isinstance(pt, Mapping):
                errors.append(f"POINT_NOT_OBJECT:{key}[{idx}]")
                continue
            avail = pt.get("available_ms")
            fetched = pt.get("fetched_ms")
            if type(fetched) is not int:
                errors.append(f"MISSING_OR_INVALID_FETCHED_MS:{key}[{idx}]")
                continue
            if type(avail) is not int:
                errors.append(f"INVALID_AVAILABLE_MS:{key}[{idx}]")
                continue
            if updated_ms is None or not (0 <= avail <= fetched <= updated_ms):
                errors.append(
                    f"TIMESTAMP_INVARIANT_VIOLATION:{key}[{idx}]:"
                    f"avail={avail},fetched={fetched},updated={updated_ms}"
                )
    return errors


def _build_legacy_cache_doc(seed_ms: int, close_ms: int) -> dict[str, Any]:
    """Build a legacy S2 cache lacking per-observation ``fetched_ms``."""
    doc = exogenous_feed._empty_cache_doc()
    doc["updated_ms"] = seed_ms
    for key in YAHOO_SERIES:
        doc["series"][key] = [
            {
                "observation_date": "2026-12-22",
                "value": "500",
                "available_ms": close_ms,
            }
        ]
        doc["source_status"][key] = {"ok": True, "fetched_ms": seed_ms}
    doc["series"][DEFILLAMA_SERIES_KEY] = [
        {
            "observation_date": "2026-12-22",
            "value": "195000000000",
            "available_ms": _utc_ms(2026, 12, 22, 0, 0) + 25 * 3_600_000,
        }
    ]
    doc["source_status"][DEFILLAMA_SERIES_KEY] = {"ok": True, "fetched_ms": seed_ms}
    doc["series"][FARSIDE_SERIES_KEY] = [
        {
            "observation_date": "2026-12-21",
            "value": "55.2",
            "available_ms": _utc_ms(2026, 12, 22, 6, 0),
        }
    ]
    doc["source_status"][FARSIDE_SERIES_KEY] = {"ok": True, "fetched_ms": seed_ms}
    return doc


def _build_verified_transport() -> httpx.MockTransport:
    """Mock transport returning closed observations for all 9 series + 1 unclosed forming bar."""
    ts_mon = _utc_ms(2026, 12, 21, 14, 30) // 1000
    ts_tue = _utc_ms(2026, 12, 22, 14, 30) // 1000
    ts_wed_forming = _utc_ms(2026, 12, 23, 15, 0) // 1000  # close avail 21:30Z (> refresh 20:00Z)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.host == "query1.finance.yahoo.com":
            for ticker, price in _YAHOO_PRICES.items():
                enc = ticker.replace("^", "%5E")
                if f"/chart/{enc}" in url or f"/chart/{ticker}" in url:
                    body = (
                        '{"chart":{"error":null,"result":[{"timestamp":'
                        f"[{ts_mon},{ts_tue},{ts_wed_forming}],"
                        '"indicators":{"quote":[{"close":'
                        f'[{price},{price},{price}]'
                        "}]}}]}}"
                    )
                    return httpx.Response(200, text=body, headers={"Content-Type": "application/json"})
        if url == DEFILLAMA_STABLECOIN_URL:
            day1 = _utc_ms(2026, 12, 22, 0, 0) // 1000
            day2_forming = _utc_ms(2026, 12, 23, 0, 0) // 1000  # avail 24T01:00Z (> refresh)
            body = (
                f'[{{"date":"{day1}","totalCirculatingUSD":{{"peggedUSD":195123456789.42}}}},'
                f'{{"date":"{day2_forming}","totalCirculatingUSD":{{"peggedUSD":195800000000.15}}}}]'
            )
            return httpx.Response(200, text=body, headers={"Content-Type": "application/json"})
        if url == FARSIDE_BTC_ETF_URL:
            html = (
                "<html><body><table>"
                "<thead><tr><th>Date</th><th>IBIT</th><th>Total</th></tr></thead>"
                "<tbody>"
                "<tr><td>21 Dec 2026</td><td>80.5</td><td>80.5</td></tr>"
                "<tr><td>22 Dec 2026</td><td>(60.5)</td><td>(60.5)</td></tr>"
                "<tr><td>23 Dec 2026</td><td>10.0</td><td>10.0</td></tr>"
                "</tbody></table></body></html>"
            )
            return httpx.Response(200, text=html, headers={"Content-Type": "text/html"})
        return httpx.Response(503, text="mock_unavailable")

    return httpx.MockTransport(handler)


def run_rehearsal(work_dir: Path | None = None) -> dict[str, Any]:
    """Run the full 3-phase offline clean-cache S2 upgrade rehearsal inside a temp directory."""
    if work_dir is None:
        with tempfile.TemporaryDirectory(prefix="quant_s2_rehearsal_") as tmp:
            return _execute_rehearsal(Path(tmp))
    target = Path(work_dir)
    target.mkdir(parents=True, exist_ok=True)
    return _execute_rehearsal(target)


def _execute_rehearsal(state_root: Path) -> dict[str, Any]:
    errors: list[str] = []

    seed_ms = _utc_ms(2026, 12, 22, 14, 0)
    tue_close_ms = nyse_close_available_ms(date(2026, 12, 22), buffer_minutes=30)
    assert tue_close_ms is not None
    refresh_503_ms = _utc_ms(2026, 12, 23, 12, 0)
    post_close_refresh_ms = _utc_ms(2026, 12, 23, 20, 0)

    cache_path = state_root / CACHE_REL_PATH
    cache_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)

    # Phase 1: Seed legacy cache lacking per-observation fetched_ms.
    legacy_doc = _build_legacy_cache_doc(seed_ms, tue_close_ms)
    legacy_point_count = sum(len(v) for v in legacy_doc["series"].values())
    cache_path.write_text(json.dumps(legacy_doc, sort_keys=True), encoding="utf-8")

    legacy_loaded = load_exogenous_cache(cache_path)
    legacy_retained_on_load = sum(len(v) for v in legacy_loaded["series"].values())
    if legacy_retained_on_load != 0:
        errors.append(f"LEGACY_POINTS_SURVIVED_LOAD:{legacy_retained_on_load}")

    # Phase 2: Mocked HTTP 503 refresh must discard legacy points and keep context UNAVAILABLE.
    collector_503 = S2ExogenousCollector(
        state_root,
        transport=httpx.MockTransport(lambda _req: httpx.Response(503, text="service_unavailable")),
    )
    collector_503.collect_once(now_ms=refresh_503_ms)
    persisted_503 = _parse_strict_json(cache_path.read_text(encoding="utf-8"))
    errors.extend(f"POST_503:{e}" for e in audit_cache_document(persisted_503))

    post_503_points = sum(len(v) for v in persisted_503["series"].values())
    ctx_503 = build_exogenous_context(post_close_refresh_ms, persisted_503)
    float_hits_503 = _find_float_paths(ctx_503)
    if post_503_points != 0:
        errors.append(f"LEGACY_POINTS_SURVIVED_503:{post_503_points}")
    if ctx_503.get("freshness_status") != "UNAVAILABLE":
        errors.append(f"POST_503_STATUS_NOT_UNAVAILABLE:{ctx_503.get('freshness_status')}")
    if len(ctx_503.get("unavailable_series", ())) != len(ALL_SERIES_KEYS):
        errors.append(
            f"POST_503_UNAVAILABLE_COUNT:{len(ctx_503.get('unavailable_series', ()))}"
        )
    if float_hits_503:
        errors.append(f"POST_503_CTX_FLOATS:{','.join(float_hits_503[:5])}")

    # Phase 3: Verified post-close refresh restores AVAILABLE with timestamp invariant surviving reload.
    collector_ok = S2ExogenousCollector(
        state_root,
        transport=_build_verified_transport(),
    )
    collector_ok.collect_once(now_ms=post_close_refresh_ms)
    persisted_ok = _parse_strict_json(cache_path.read_text(encoding="utf-8"))
    errors.extend(
        f"POST_RECOVERY:{e}" for e in audit_cache_document(persisted_ok, require_nonempty_all=True)
    )

    reloaded_ok = load_exogenous_cache(cache_path)
    errors.extend(
        f"RELOADED:{e}" for e in audit_cache_document(reloaded_ok, require_nonempty_all=True)
    )
    ctx_ok = build_exogenous_context(post_close_refresh_ms, reloaded_ok)
    float_hits_ok = _find_float_paths(ctx_ok)
    if ctx_ok.get("freshness_status") != "AVAILABLE":
        errors.append(f"POST_RECOVERY_STATUS_NOT_AVAILABLE:{ctx_ok.get('freshness_status')}")
    if float_hits_ok:
        errors.append(f"POST_RECOVERY_CTX_FLOATS:{','.join(float_hits_ok[:5])}")

    dropped_unclosed_total = sum(
        int(status.get("dropped_unclosed_count", 0))
        for status in persisted_ok.get("source_status", {}).values()
        if isinstance(status, Mapping)
    )
    recovered_point_count = sum(len(v) for v in reloaded_ok["series"].values())
    all_points_invariant_ok = not any("TIMESTAMP_INVARIANT" in e or "FETCHED_MS" in e for e in errors)

    ok = len(errors) == 0
    return {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "exogenous_schema_version": EXOGENOUS_SCHEMA_VERSION,
        "ok": ok,
        "exit_code": EXIT_PASS if ok else EXIT_FAIL,
        "production_paths_mutated": False,
        "series_count": len(ALL_SERIES_KEYS),
        "phase1_legacy_seed": {
            "seed_ms": seed_ms,
            "legacy_points_seeded": legacy_point_count,
            "legacy_points_retained_on_load": legacy_retained_on_load,
        },
        "phase2_mock_503_refresh": {
            "refresh_ms": refresh_503_ms,
            "persisted_point_count": post_503_points,
            "freshness_status": ctx_503.get("freshness_status"),
            "unavailable_series_count": len(ctx_503.get("unavailable_series", ())),
            "binary_float_count": len(float_hits_503),
        },
        "phase3_verified_post_close_refresh": {
            "refresh_ms": post_close_refresh_ms,
            "updated_ms": reloaded_ok.get("updated_ms"),
            "recovered_point_count": recovered_point_count,
            "dropped_unclosed_count": dropped_unclosed_total,
            "freshness_status": ctx_ok.get("freshness_status"),
            "timestamp_invariant_ok": all_points_invariant_ok,
            "binary_float_count": len(float_hits_ok),
        },
        "errors": errors,
    }


def audit_cache_file(cache_path: Path, *, require_nonempty_all: bool = False) -> dict[str, Any]:
    """Audit an existing S2 cache JSON file on disk and return a structured receipt."""
    raw_text = cache_path.read_text(encoding="utf-8")
    doc = _parse_strict_json(raw_text)
    errors = audit_cache_document(doc, require_nonempty_all=require_nonempty_all)
    ok = len(errors) == 0
    return {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "mode": "audit_cache",
        "cache_path": str(cache_path),
        "ok": ok,
        "exit_code": EXIT_PASS if ok else EXIT_FAIL,
        "errors": errors,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="infrastructure/infra20/rehearse_s2_clean_cache_upgrade.py",
        description="Offline clean-cache S2 upgrade rehearsal (zero production mutation).",
    )
    parser.add_argument(
        "--work-dir",
        type=Path,
        default=None,
        help="Optional isolated temp directory for rehearsal state (defaults to ephemeral tempdir).",
    )
    parser.add_argument(
        "--audit-cache",
        type=Path,
        default=None,
        help="Audit an existing s2_cache.json file instead of running the synthetic rehearsal.",
    )
    parser.add_argument(
        "--require-nonempty",
        action="store_true",
        help="With --audit-cache, fail if any S2 series is empty.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional path to write the structured JSON receipt.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.audit_cache is not None:
            receipt = audit_cache_file(
                args.audit_cache,
                require_nonempty_all=args.require_nonempty,
            )
        else:
            receipt = run_rehearsal(work_dir=args.work_dir)
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        receipt = {
            "schema_version": RECEIPT_SCHEMA_VERSION,
            "ok": False,
            "exit_code": EXIT_CONFIG_ERROR,
            "errors": [f"{type(exc).__name__}:{exc}"],
        }

    rendered = json.dumps(receipt, indent=2, sort_keys=True) + "\n"
    if args.output is not None:
        try:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(rendered, encoding="utf-8")
        except OSError as exc:
            sys.stderr.write(json.dumps({"error": str(exc)}, sort_keys=True) + "\n")
            return EXIT_CONFIG_ERROR
    sys.stdout.write(rendered)
    return int(receipt["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
