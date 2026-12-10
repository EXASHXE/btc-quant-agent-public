"""Read-only offline preflight validator for legacy and V2 S6 Market Structure Radar."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import time
from typing import Callable

MINUTE_MS = 60_000
FIVE_MINUTES_MS = 5 * MINUTE_MS
BOOTSTRAP_WEIGHT_LIMIT = 64

LEDGER_APP_ID = 0x51544D45
DECISION_APP_ID = 0x51423244
OUTBOX_APP_ID = 0x51424F58
LEGACY_RELEASE_VERSION = "1.0.0rc2"
V13_RELEASE_VERSION = "1.3.0"
V2_DEVELOPMENT_VERSION = "1.1.0.dev0"
LEGACY_DISTRIBUTIONS = ("quant-transport", "quant-core", "quant-agent-bridge", "quant-research")
RUNTIME_DISTRIBUTIONS = (*LEGACY_DISTRIBUTIONS, "quant-runtime")
RELEASE_SCHEMA = "QUANT_S5_UNIFIED_RELEASE_V1"
DISTRIBUTION_SET_VERSION = 2

LAYER1_UNSIGNED_GET_ROUTES = frozenset({
    "/fapi/v1/time",
    "/fapi/v1/exchangeInfo",
    "/fapi/v1/klines",
    "/fapi/v1/ticker/24hr",
    "/fapi/v1/ticker/bookTicker",
    "/fapi/v1/depth",
    "/fapi/v1/openInterest",
    "/futures/data/openInterestHist",
    "/fapi/v1/fundingRate",
    "/fapi/v1/premiumIndex",
})
PROXY_RE = re.compile(r"http://127\.0\.0\.1:([1-9][0-9]{3,4})")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
PROXY_ENV_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
FORBIDDEN_LIVE_ENV_KEYS = frozenset({
    "QUANT_LIVE",
    "B5_ENABLED",
    "QUANT_YES",
    "SSLKEYLOGFILE",
    "BINANCE_API_KEY",
    "BINANCE_API_SECRET",
    "BINANCE_LIVE_API_KEY",
    "BINANCE_LIVE_API_SECRET",
    "BINANCE_MAINNET_API_KEY",
    "BINANCE_MAINNET_API_SECRET",
    "BINANCE_PRIVATE_KEY",
})


def _load_run_radar():
    module_path = Path(__file__).resolve().parent / "run_radar.py"
    spec = importlib.util.spec_from_file_location("run_radar", module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load sibling module {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("run_radar", module)
    spec.loader.exec_module(module)
    return module


run_radar = _load_run_radar()


def verify_field_units(expected, runner):
    properties = "Id,LoadState,ActiveState,SubState,UnitFileState,Job,NeedDaemonReload"
    proc = runner(["systemctl", "show", *run_radar.FIELD_UNITS, "--property=" + properties])
    if proc.returncode != 0 or len(proc.stdout) > run_radar.MAX_JSON_BYTES:
        raise ValueError("FIELD_SYSTEMD_UNVERIFIED")
    observed = {}
    for block in re.split(r"\n\s*\n", proc.stdout.strip()):
        pairs = [line.split("=", 1) for line in block.splitlines()]
        if any(len(pair) != 2 for pair in pairs) or len({pair[0] for pair in pairs}) != len(pairs):
            raise ValueError("FIELD_SYSTEMD_UNVERIFIED")
        fields = dict(pairs)
        name = fields.get("Id")
        if name not in run_radar.FIELD_UNITS or name in observed:
            raise ValueError("FIELD_SYSTEMD_UNVERIFIED")
        if (fields.get("ActiveState") != "inactive" or fields.get("SubState") != "dead"
                or fields.get("Job") not in ("", "0")):
            raise ValueError("FIELD_SYSTEMD_UNIT_NOT_QUIET")
        if fields.get("LoadState") == "not-found" and fields.get("UnitFileState") == "":
            observed[name] = "ABSENT"
        elif (fields.get("LoadState") == "loaded" and fields.get("UnitFileState") == "disabled"
              and fields.get("NeedDaemonReload") == "no"):
            observed[name] = "DISABLED"
        else:
            raise ValueError("FIELD_SYSTEMD_UNIT_UNSAFE")
    if observed != expected:
        raise ValueError("FIELD_SYSTEMD_UNIT_BINDING_CHANGED")


def _default_boot_id() -> str:
    return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()


def _default_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


@contextmanager
def _readonly_sqlite(path: Path, expected_app_id: int, label: str):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        app_id = db.execute("PRAGMA application_id").fetchone()[0]
        user_ver = db.execute("PRAGMA user_version").fetchone()[0]
        if app_id != expected_app_id or user_ver != 1:
            raise ValueError(
                f"{label} schema mismatch: application_id={hex(app_id)} (expected {hex(expected_app_id)}), "
                f"user_version={user_ver}"
            )
        yield db
    finally:
        db.close()


def _check_sidecars(db_path: Path) -> list[str]:
    return [
        suffix
        for suffix in ("-wal", "-shm", "-journal")
        if os.path.lexists(str(db_path) + suffix)
    ]


def _check_personal_config(
    state_dir: Path, stage: str, *, expected_uid: int, now_ms: int | None = None,
) -> dict[str, object]:
    errors: list[str] = []
    config_path = state_dir / "config.json"

    if not state_dir.exists():
        return {
            "status": "FAIL",
            "errors": [f"State directory does not exist: {state_dir}"],
        }

    try:
        dir_fd = run_radar._open_parent_dir_nofollow(state_dir)
        try:
            dir_st = os.fstat(dir_fd)
        finally:
            os.close(dir_fd)
        if dir_st.st_uid != expected_uid:
            errors.append(f"State dir owner uid {dir_st.st_uid} != {expected_uid}")
        if stat.S_IMODE(dir_st.st_mode) != 0o700:
            errors.append(f"State dir permissions {oct(stat.S_IMODE(dir_st.st_mode))} != 0o700")
    except OSError as exc:
        errors.append(f"Cannot inspect state dir {state_dir}: {exc}")

    try:
        raw = run_radar._read_regular_file_bytes(
            config_path,
            label="Personal config",
            check_owner_uid=expected_uid,
            forbid_group_world_write=True,
            require_owner_only_mode=True,
        )
        config_sha256 = hashlib.sha256(raw).hexdigest()
        data = run_radar._parse_strict_json(raw, "Personal config")
    except (OSError, PermissionError, RuntimeError, ValueError) as exc:
        return {
            "status": "FAIL",
            "errors": [*errors, str(exc)],
        }

    if not run_radar.valid_config_keys(data):
        errors.append(f"Unexpected config keys: {sorted(data.keys())}")
        return {"status": "FAIL", "errors": errors, "config_sha256": config_sha256}

    from quant_agent_bridge.event_advisory import FIXTURE_MODEL
    from quant_agent_bridge.event_llm_gate import EventAdvisoryPolicy
    from quant_core.event_bus import EventBusPolicy
    from quant_transport.layer2 import Layer2Policy
    from quant_transport.routes import SYMBOLS, parse_symbols, scan_request_limit

    try:
        symbols = parse_symbols(data.get("symbols", SYMBOLS))
        event_bus = EventBusPolicy.parse(data.get("event_bus", {}))
        advisory = EventAdvisoryPolicy.parse(data.get("event_advisory", {}))
        layer2 = Layer2Policy.parse(data.get("layer2", {}))
        if advisory.enabled and (not event_bus.enabled or (
            advisory.native_provider is None and any(
                model not in (None, FIXTURE_MODEL) for model in (
                    advisory.model_requested, advisory.fast_model_requested, advisory.strong_model_requested,
                )
            )
        )):
            raise ValueError("EVENT_ADVISORY_REQUIRES_ENABLED_BUS_AND_APPROVED_BACKEND")
        if "owner_advisory" in data:
            owner_advisory, _ = run_radar.load_sibling("horizon_advisory").parse_owner_advisory(
                data["owner_advisory"], symbols,
            )
            if (owner_advisory.allow_unvalidated_personal_advisory and not owner_advisory.revoked
                    and not (event_bus.enabled and advisory.enabled and advisory.advisory_version == "v2")):
                raise ValueError("OWNER_ADVISORY_REQUIRES_EVENT_ADVISORY_V2")
    except ValueError as exc:
        return {"status": "FAIL", "errors": [*errors, str(exc)], "config_sha256": config_sha256}

    tp = data["transport_profile"]
    proxy_uri = None
    transport_mode = None
    if type(tp) is not dict or tp.keys() != {"mode", "proxy_uri"}:
        errors.append("Invalid transport_profile object")
    else:
        transport_mode = tp["mode"]
        proxy_uri = tp["proxy_uri"]
        if transport_mode == "DIRECT":
            if proxy_uri is not None:
                errors.append("DIRECT transport_profile must have proxy_uri=null")
        elif transport_mode == "EXPLICIT_LOCAL_PROXY":
            if not isinstance(proxy_uri, str):
                errors.append("EXPLICIT_LOCAL_PROXY requires string proxy_uri")
            else:
                match = PROXY_RE.fullmatch(proxy_uri)
                if not match or not (1024 <= int(match[1]) <= 65535):
                    errors.append(f"Forbidden proxy_uri: {proxy_uri!r}")
        else:
            errors.append(f"Unsupported transport_profile.mode: {transport_mode!r}")

    for env_key, env_val in os.environ.items():
        if not env_val:
            continue
        upper = env_key.upper()
        if upper in FORBIDDEN_LIVE_ENV_KEYS:
            errors.append(f"Forbidden environment switch set: {upper}")
        if upper in PROXY_ENV_KEYS and (proxy_uri is None or env_val != proxy_uri):
            errors.append(f"Ambient proxy conflict on {env_key} vs transport_profile.proxy_uri")

    funding = data["funding_weight_policy"]
    assumed_debit = None
    if type(funding) is not dict or funding.keys() != {
        "provenance",
        "assumed_debit_d",
        "official_evidence_sha256",
        "owner_policy_note",
    }:
        errors.append("Invalid funding_weight_policy object")
    else:
        assumed_debit = funding["assumed_debit_d"]
        if type(assumed_debit) is not int or not (1 <= assumed_debit <= 240):
            errors.append("funding_weight_policy.assumed_debit_d must be int in [1, 240]")
        prov = funding["provenance"]
        ev_sha = funding["official_evidence_sha256"]
        note = funding["owner_policy_note"]
        if prov == "OFFICIAL_VENDOR_DOCUMENTED_WEIGHT":
            if not isinstance(ev_sha, str) or not SHA256_RE.fullmatch(ev_sha) or note is not None:
                errors.append("OFFICIAL_VENDOR_DOCUMENTED_WEIGHT requires 64-hex sha256 and null note")
        elif prov == "OWNER_EMPIRICAL_CONSERVATIVE_CAP":
            if (
                ev_sha is not None
                or not isinstance(note, str)
                or not (0 < len(note.strip()) <= 500)
                or not note.isprintable()
            ):
                errors.append("OWNER_EMPIRICAL_CONSERVATIVE_CAP requires non-empty printable note and null sha256")
        else:
            errors.append(f"Invalid funding_weight_policy.provenance: {prov!r}")

    budget = data["budget"]
    parsed_budget = None
    if type(budget) is not dict or budget.keys() != {"max_requests", "max_weight", "rolling_60s", "headroom_weight"}:
        errors.append("Invalid budget object")
    else:
        rolling = budget["rolling_60s"]
        if type(rolling) is not dict or rolling.keys() != {"requests", "weight"}:
            errors.append("Invalid budget.rolling_60s object")
        else:
            max_req = budget["max_requests"]
            max_w = budget["max_weight"]
            roll_req = rolling["requests"]
            roll_w = rolling["weight"]
            headroom = budget["headroom_weight"]
            request_limit = scan_request_limit(symbols)
            if not (type(max_req) is int and 2 <= max_req <= request_limit):
                errors.append(f"budget.max_requests must be int in [2, {request_limit}]")
            if not (type(max_w) is int and 2 <= max_w <= 240):
                errors.append("budget.max_weight must be int in [2, 240]")
            if not (type(roll_req) is int and type(max_req) is int and max_req <= roll_req <= 600):
                errors.append("budget.rolling_60s.requests invalid")
            if not (type(roll_w) is int and type(max_w) is int and max_w <= roll_w <= 600):
                errors.append("budget.rolling_60s.weight invalid")
            if not (type(headroom) is int and 1 <= headroom <= 599):
                errors.append("budget.headroom_weight must be int in [1, 599]")
            if (
                type(roll_w) is int
                and type(max_w) is int
                and type(headroom) is int
                and roll_w < max_w + headroom
            ):
                errors.append("budget.rolling_60s.weight must be >= max_weight + headroom_weight")
            if not errors:
                parsed_budget = {
                    "max_requests": max_req,
                    "max_weight": max_w,
                    "rolling_requests": roll_req,
                    "rolling_weight": roll_w,
                    "headroom_weight": headroom,
                }

    planned_requests = 2
    planned_weight = 2 if stage == "S2_CANARY" else None
    if type(assumed_debit) is int and 1 <= assumed_debit <= 240:
        if stage != "S2_CANARY":
            plan = run_radar.load_sibling("cadence_policy").plan_cost(1_735_689_720_000, assumed_debit, symbols)
            planned_requests, planned_weight = plan["requests"], plan["weight"]
        if parsed_budget is not None:
            effective_max_req = 2 if stage == "S2_CANARY" else parsed_budget["max_requests"]
            effective_max_w = 2 if stage == "S2_CANARY" else parsed_budget["max_weight"]
            if planned_requests > effective_max_req:
                errors.append(f"Planned requests {planned_requests} > max_requests {effective_max_req}")
            if planned_weight > effective_max_w:
                errors.append(f"Planned weight {planned_weight} > max_weight {effective_max_w}")

    return {
        "status": "PASS" if not errors else "FAIL",
        "config_path": str(config_path),
        "config_sha256": config_sha256,
        "transport_mode": transport_mode,
        "proxy_uri": proxy_uri,
        "assumed_debit_d": assumed_debit,
        "planned_requests": planned_requests,
        "planned_weight": planned_weight,
        "symbols": symbols,
        "event_bus": data.get("event_bus", {}),
        **({"event_advisory": data["event_advisory"]} if "event_advisory" in data else {}),
        **({"owner_advisory": data["owner_advisory"]} if "owner_advisory" in data else {}),
        **({"layer2": data["layer2"], "layer2_status": layer2.status(
            time.time_ns() // 1_000_000 if now_ms is None else now_ms, symbols=symbols,
        )} if "layer2" in data else {}),
        "budget": parsed_budget,
        "errors": errors,
    }


def _ledger_get(db: sqlite3.Connection, key: str, default=None):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def _ledger_window(db: sqlite3.Connection, boot: str, wall_ms: int, mono_ms: int, window_ms: int, *, after: int = 0):
    row = db.execute(
        """
        SELECT count(*), coalesce(sum(weight), 0)
        FROM debits
        WHERE id > ?
          AND ((boot = ? AND mono > ?) OR (boot <> ? AND wall > ?))
        """,
        (after, boot, mono_ms - window_ms, boot, wall_ms - window_ms),
    ).fetchone()
    return int(row[0]), int(row[1])


def _ledger_venue_usage(db: sqlite3.Connection, boot: str, wall_ms: int, mono_ms: int, window_ms: int, local: int) -> int:
    record = _ledger_get(db, f"header_{window_ms}")
    if record is None:
        return local
    weight, seq, observed_boot, rec_wall, rec_mono = record
    age = mono_ms - rec_mono if boot == observed_boot else wall_ms - rec_wall
    if age >= window_ms:
        return local
    _, since = _ledger_window(db, boot, wall_ms, mono_ms, window_ms, after=seq)
    return max(local, int(weight) + since)


def _check_budget_and_headroom(
    state_dir: Path,
    config_info: dict[str, object],
    *,
    boot: str,
    wall_ms: int,
    mono_ms: int,
    planned_families: dict[str, int] | None = None,
) -> dict[str, object]:
    from quant_transport.routes import DAILY_REQUEST_LIMIT, DAILY_WEIGHT_LIMIT

    errors: list[str] = []
    budget = config_info.get("budget")
    planned_requests = config_info.get("planned_requests")
    planned_weight = config_info.get("planned_weight")
    if not isinstance(budget, dict) or not isinstance(planned_requests, int) or not isinstance(planned_weight, int):
        return {"status": "FAIL", "errors": ["Skipped budget/headroom check because personal_config failed"]}

    headroom_weight = budget["headroom_weight"]
    rolling_req_cap = budget["rolling_requests"]
    rolling_w_cap = budget["rolling_weight"]

    evidence_path = state_dir / "market_evidence.sqlite"
    ledger_state: dict[str, object] = {}
    if evidence_path.exists():
        sidecars = _check_sidecars(evidence_path)
        if sidecars:
            errors.append(f"SQLite sidecar files present on market_evidence.sqlite: {sidecars}")
        try:
            with _readonly_sqlite(evidence_path, LEDGER_APP_ID, "market_evidence.sqlite") as db:
                bad_origin = db.execute(
                    "SELECT DISTINCT origin FROM runs WHERE origin <> 'PERSONAL_TRANSPORT_V3' LIMIT 5"
                ).fetchall()
                if bad_origin:
                    errors.append(f"SOURCE_LINEAGE_CONFLICT: {[r[0] for r in bad_origin]}")

                perm_stop = _ledger_get(db, "permanent_stop")
                if perm_stop is not None:
                    errors.append(f"STICKY_VENUE_STOP: permanent_stop={perm_stop}")

                cooldown = _ledger_get(db, "cooldown")
                cooldown_active = False
                if cooldown:
                    until, cd_boot, mono_until, observed = cooldown
                    cooldown_active = (
                        mono_ms < mono_until if cd_boot == boot else wall_ms < until or wall_ms < observed
                    )
                    if cooldown_active:
                        errors.append(f"VENUE_COOLDOWN active until wall_ms={until}")

                venue_limits = _ledger_get(db, "venue_limits")
                if venue_limits is None:
                    if 2 > BOOTSTRAP_WEIGHT_LIMIT - headroom_weight:
                        errors.append(
                            "COLD_START_HEADROOM_EXCEEDS_BOOTSTRAP: headroom_weight must be <= 62"
                        )
                    effective_limits = {"60000": BOOTSTRAP_WEIGHT_LIMIT}
                else:
                    effective_limits = venue_limits

                reqs_60s, local_w_60s = _ledger_window(db, boot, wall_ms, mono_ms, MINUTE_MS)
                if reqs_60s + planned_requests > rolling_req_cap:
                    errors.append(
                        f"ROLLING_REQUEST_CAP: used={reqs_60s} + planned={planned_requests} > {rolling_req_cap}"
                    )
                if local_w_60s + planned_weight > rolling_w_cap - headroom_weight:
                    errors.append(
                        f"ROLLING_WEIGHT_CAP: local={local_w_60s} + planned={planned_weight} > "
                        f"{rolling_w_cap - headroom_weight}"
                    )

                daily_requests, daily_weight = _ledger_window(db, boot, wall_ms, mono_ms, 86_400_000)
                if daily_requests + planned_requests > DAILY_REQUEST_LIMIT:
                    errors.append("DAILY_REQUEST_CAP")
                if daily_weight + planned_weight > DAILY_WEIGHT_LIMIT:
                    errors.append("DAILY_WEIGHT_CAP")

                window_headroom: dict[str, dict[str, int]] = {}
                for window_text, venue_limit in effective_limits.items():
                    window_ms = int(window_text)
                    _, usage = _ledger_window(db, boot, wall_ms, mono_ms, window_ms)
                    cap = min(int(venue_limit), rolling_w_cap) if window_ms == MINUTE_MS else int(venue_limit)
                    venue_use = _ledger_venue_usage(db, boot, wall_ms, mono_ms, window_ms, usage)
                    usable_cap = cap - headroom_weight
                    planned_venue_weight = 2 if venue_limits is None else planned_weight
                    window_headroom[window_text] = {
                        "venue_cap": cap,
                        "usable_cap": usable_cap,
                        "local_weight": usage,
                        "observed_venue_weight": venue_use,
                        "remaining_headroom_after_scan": usable_cap - (venue_use + planned_venue_weight),
                    }
                    if usage + planned_venue_weight > usable_cap:
                        errors.append(
                            f"VENUE_WEIGHT_LIMIT ({window_text}ms): {usage} + {planned_venue_weight} > {usable_cap}"
                        )
                    if venue_use + planned_venue_weight > usable_cap:
                        errors.append(
                            f"SHARED_IP_HEADROOM_EXCEEDED ({window_text}ms): {venue_use} + {planned_venue_weight} > {usable_cap}"
                        )

                if planned_families:
                    from quant_transport.routes import FAMILIES

                    family_caps = dict(FAMILIES.values())
                    for family, calls in planned_families.items():
                        used = db.execute(
                            "SELECT count(*) FROM debits WHERE family=? "
                            "AND ((boot=? AND mono>?) OR (boot<>? AND wall>?))",
                            (family, boot, mono_ms - 300_000, boot, wall_ms - 300_000),
                        ).fetchone()[0]
                        if used + calls > family_caps[family]:
                            errors.append(f"FAMILY_REQUEST_CAP {family}: {used} + {calls} > {family_caps[family]}")

                ledger_state = {
                    "exists": True,
                    "permanent_stop": perm_stop,
                    "cooldown_active": cooldown_active,
                    "rolling_60s_requests_used": reqs_60s,
                    "rolling_60s_local_weight_used": local_w_60s,
                    "window_headroom": window_headroom,
                }
        except (OSError, sqlite3.Error, ValueError) as exc:
            errors.append(f"market_evidence.sqlite read-only check failed: {exc}")
    else:
        if 2 > BOOTSTRAP_WEIGHT_LIMIT - headroom_weight:
            errors.append("COLD_START_HEADROOM_EXCEEDS_BOOTSTRAP: headroom_weight must be <= 62")
        ledger_state = {
            "exists": False,
            "state": "INITIAL_UNCREATED",
            "bootstrap_weight_limit": BOOTSTRAP_WEIGHT_LIMIT,
        }

    archived = max(state_dir.glob("archived-evidence-*.sqlite"), default=None)
    if archived is not None:
        try:
            with _readonly_sqlite(archived, LEDGER_APP_ID, archived.name) as adb:
                venue_limits = _ledger_get(adb, "venue_limits", {})
                venue_window = max([MINUTE_MS, *map(int, venue_limits)])
                recent = adb.execute(
                    """
                    SELECT 1 FROM debits
                    WHERE CASE WHEN boot = ? THEN ? - mono ELSE ? - wall END
                          < CASE WHEN family IS NULL THEN ? ELSE max(?, ?) END
                    LIMIT 1
                    """,
                    (boot, mono_ms, wall_ms, venue_window, venue_window, FIVE_MINUTES_MS),
                ).fetchone()
                if recent is not None:
                    errors.append(f"ARCHIVED_RATE_WINDOW_ACTIVE in {archived.name}")
                for key, value in adb.execute("SELECT key, value FROM settings WHERE key GLOB 'header_[0-9]*'"):
                    _, _, h_boot, h_wall, h_mono = json.loads(value)
                    age = mono_ms - h_mono if h_boot == boot else wall_ms - h_wall
                    if age < int(key.removeprefix("header_")):
                        errors.append(f"ARCHIVED_RATE_WINDOW_ACTIVE ({key}) in {archived.name}")
        except (OSError, sqlite3.Error, ValueError) as exc:
            errors.append(f"Archived ledger check failed ({archived.name}): {exc}")

    outbox_path = state_dir / "bridge_outbox.sqlite"
    unresolved_outbox = 0
    if outbox_path.exists():
        sidecars = _check_sidecars(outbox_path)
        if sidecars:
            errors.append(f"SQLite sidecar files present on bridge_outbox.sqlite: {sidecars}")
        try:
            with _readonly_sqlite(outbox_path, OUTBOX_APP_ID, "bridge_outbox.sqlite") as odb:
                latest_rows = odb.execute(
                    """
                    SELECT d.card_id, d.state
                    FROM delivery_events d
                    JOIN (
                        SELECT card_id, receive_id, card_digest, MAX(seq) AS max_seq
                        FROM delivery_events
                        GROUP BY card_id, receive_id, card_digest
                    ) latest ON d.seq = latest.max_seq
                    """
                ).fetchall()
                unresolved = [
                    {"card_id": row["card_id"], "state": row["state"]}
                    for row in latest_rows
                    if row["state"] in ("ATTEMPTED", "UNKNOWN_DELIVERY")
                ]
                unresolved_outbox = len(unresolved)
                if unresolved:
                    errors.append(
                        f"UNRESOLVED_OUTBOX_DELIVERY: {unresolved}. Review bridge_outbox.sqlite before next scan."
                    )
        except (OSError, sqlite3.Error, ValueError) as exc:
            errors.append(f"bridge_outbox.sqlite read-only check failed: {exc}")

    decision_path = state_dir / "decision.sqlite"
    if decision_path.exists():
        sidecars = _check_sidecars(decision_path)
        if sidecars:
            errors.append(f"SQLite sidecar files present on decision.sqlite: {sidecars}")
        try:
            with _readonly_sqlite(decision_path, DECISION_APP_ID, "decision.sqlite"):
                pass
        except (OSError, sqlite3.Error, ValueError) as exc:
            errors.append(f"decision.sqlite read-only check failed: {exc}")

    return {
        "status": "PASS" if not errors else "FAIL",
        "ledger": ledger_state,
        "unresolved_outbox_deliveries": unresolved_outbox,
        "errors": errors,
    }


def _check_layer1_scope(
    venv_dir: Path,
    stage: str,
    planned_requests: int,
    *,
    symbols: tuple[str, ...] | None,
    require_approval: bool,
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]],
) -> dict[str, object]:
    errors: list[str] = []
    warnings: list[str] = []
    quant_bin = venv_dir / "bin/quant"
    bridge_bin = venv_dir / "bin/quant-bridge"
    if not os.access(quant_bin, os.X_OK):
        return {"status": "FAIL", "errors": [f"quant CLI not executable at {quant_bin}"], "warnings": []}
    bridge_exec = os.access(bridge_bin, os.X_OK)
    if not bridge_exec:
        errors.append(f"quant-bridge CLI not executable at {bridge_bin}")

    supports_expected_receive_id = False
    if bridge_exec:
        help_proc = runner([str(bridge_bin), "send", "--help"])
        supports_expected_receive_id = (
            help_proc.returncode == 0 and "--expected-receive-id" in help_proc.stdout
        )
        if not supports_expected_receive_id:
            msg = (
                "Installed quant-bridge lacks --expected-receive-id support; refresh "
                "the managed QUANT venv with the approved Bridge wheel before Feishu delivery."
            )
            if require_approval:
                errors.append(msg)
            else:
                warnings.append(msg)

    doctor_data = None
    doctor_proc = runner([str(quant_bin), "doctor"])
    if doctor_proc.returncode != 0:
        errors.append(f"quant doctor exited {doctor_proc.returncode}: {doctor_proc.stderr.strip()}")
    else:
        try:
            doctor_data = json.loads(doctor_proc.stdout)
            if doctor_data.get("mode") != "OFFLINE":
                errors.append(f"quant doctor unexpected mode: {doctor_data.get('mode')!r}")
            if doctor_data.get("unsigned_get_routes") != len(LAYER1_UNSIGNED_GET_ROUTES):
                errors.append(
                    f"quant doctor unsigned_get_routes={doctor_data.get('unsigned_get_routes')!r}, expected 10"
                )
            if (doctor_data.get("timing") or {}).get("retry") != 0:
                errors.append(f"quant doctor retry={(doctor_data.get('timing') or {}).get('retry')!r}, expected 0")
        except ValueError as exc:
            errors.append(f"quant doctor invalid JSON: {exc}")

    from quant_transport.routes import SYMBOLS

    rehearsal_cmd = [str(quant_bin), "scan", "--stage", stage]
    if symbols is not None and symbols != SYMBOLS and stage != "S2_CANARY":
        rehearsal_cmd.extend(["--symbols", *symbols])
    rehearsal_proc = runner(rehearsal_cmd)
    rehearsal_routes: list[str] = []
    if rehearsal_proc.returncode != 0:
        errors.append(f"quant scan rehearsal exited {rehearsal_proc.returncode}: {rehearsal_proc.stderr.strip()}")
    else:
        try:
            rehearsal = json.loads(rehearsal_proc.stdout)
            rehearsal_routes = list(rehearsal.get("routes") or [])
            if rehearsal.get("mode") != "OFFLINE_REHEARSAL":
                errors.append(f"Unexpected rehearsal mode: {rehearsal.get('mode')!r}")
            if rehearsal.get("attempts") != 0 or rehearsal.get("retry") != 0:
                errors.append(f"Rehearsal attempts/retry must be 0, got {rehearsal.get('attempts')}/{rehearsal.get('retry')}")
            if rehearsal.get("planned_gets") != planned_requests or len(rehearsal_routes) != planned_requests:
                errors.append(
                    f"Rehearsal planned_gets={rehearsal.get('planned_gets')} routes={len(rehearsal_routes)} != {planned_requests}"
                )
            disallowed = sorted(set(rehearsal_routes) - LAYER1_UNSIGNED_GET_ROUTES)
            if disallowed:
                errors.append(f"Disallowed routes outside Layer 1 allowlist: {disallowed}")
        except ValueError as exc:
            errors.append(f"quant scan rehearsal invalid JSON: {exc}")

    return {
        "status": "PASS" if not errors else "FAIL",
        "unsigned_get_routes_verified": len(set(rehearsal_routes)),
        "planned_gets": len(rehearsal_routes),
        "doctor_retry": (doctor_data or {}).get("timing", {}).get("retry") if isinstance(doctor_data, dict) else None,
        "bridge_supports_expected_receive_id": supports_expected_receive_id,
        "warnings": warnings,
        "errors": errors,
    }


def _runtime_manifest_pin(path: Path, expected_version: str, uid: int) -> str | None:
    raw = run_radar._read_regular_file_bytes(
        path, label="Release manifest", check_owner_uid=uid, forbid_group_world_write=True,
        max_bytes=1_048_576,
    )
    manifest = run_radar._parse_strict_json(raw, "Release manifest")
    if manifest.get("schema") != RELEASE_SCHEMA:
        raise ValueError("unsupported release manifest schema")
    wheels = manifest.get("wheels")
    pins = manifest.get("python_payloads")
    if "distribution_set_version" not in manifest:
        if ("wheel_sha256sums_sha256" in manifest
                or isinstance(wheels, dict) and any(name.startswith("quant_runtime-") for name in wheels)
                or isinstance(pins, dict) and any(name.startswith(("quant_runtime/", "quant_runtime-")) for name in pins)):
            raise ValueError("five-wheel release requires a distribution set version")
        return None
    version = manifest["distribution_set_version"]
    if type(version) is not int or version != DISTRIBUTION_SET_VERSION:
        raise ValueError("unsupported release distribution set version")
    if manifest.get("release_version") != expected_version:
        raise ValueError("release manifest version does not match expected version")
    stems = [name.replace("-", "_") for name in RUNTIME_DISTRIBUTIONS]
    names = {f"{stem}-{expected_version}-py3-none-any.whl": stem for stem in stems}
    if not isinstance(wheels, dict) or wheels.keys() != names.keys():
        raise ValueError("release manifest must pin exactly five wheel names and versions")
    combined = {}
    sums = []
    for name, stem in sorted(names.items()):
        wheel = wheels[name]
        if not isinstance(wheel, dict):
            raise ValueError("invalid wheel record in release manifest")  # noqa: TRY004
        wheel_hash = wheel.get("sha256")
        record_hash = wheel.get("zip_record_sha256")
        if not all(isinstance(pin, str) and SHA256_RE.fullmatch(pin) for pin in (wheel_hash, record_hash)):
            raise ValueError("invalid wheel checksum in release manifest")
        payload = wheel.get("payload_sha256")
        dist_info = f"{stem}-{expected_version}.dist-info/"
        if (not isinstance(payload, dict)
                or not {stem + "/__init__.py", dist_info + "METADATA"} <= payload.keys()
                or not all(relative.startswith((stem + "/", dist_info))
                           and not set(relative.split("/")) & {"", ".", ".."}
                           and all(32 <= ord(char) < 127 and char not in "\\:" for char in relative)
                           and isinstance(pin, str) and SHA256_RE.fullmatch(pin)
                           for relative, pin in payload.items())
                or type(wheel.get("zip_record_entries")) is not int
                or wheel["zip_record_entries"] != len(payload) + 1):
            raise ValueError("missing or invalid wheel payload checksums in release manifest")
        if stem == "quant_runtime" and not {
            "quant_runtime/config.py", "quant_runtime/paths.py",
            dist_info + "WHEEL", dist_info + "top_level.txt",
        } <= payload.keys():
            raise ValueError("missing runtime foundation payload pins")
        combined.update(payload)
        sums.append(f"{wheel_hash}  {name}\n")
    if pins != combined or manifest.get("wheel_sha256sums_sha256") != hashlib.sha256(
        "".join(sums).encode("ascii"),
    ).hexdigest():
        raise ValueError("release checksum index does not match the wheel records")
    return hashlib.sha256(raw).hexdigest()


def _check_cli_versions(
    venv_dir: Path,
    expected_version: str,
    *,
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]],
    runtime_foundation: bool = False,
) -> dict[str, object]:
    errors: list[str] = []
    py_bin = venv_dir / "bin/python"
    if not os.access(py_bin, os.X_OK):
        return {"status": "FAIL", "errors": [f"venv python not executable at {py_bin}"]}

    distributions = RUNTIME_DISTRIBUTIONS if runtime_foundation else LEGACY_DISTRIBUTIONS
    runtime_import = "import quant_runtime; " if runtime_foundation else ""
    runtime_field = ", 'runtime_version': quant_runtime.__version__" if runtime_foundation else ""
    probe_code = (
        "import importlib.metadata as m, json, quant_agent_bridge; "
        + runtime_import
        + f"dists = {{p: m.version(p) for p in {distributions!r}}}; "
        + "print(json.dumps({'distributions': dists, 'bridge_version': quant_agent_bridge.__version__"
        + runtime_field + "}))"
    )
    proc = runner([str(py_bin), "-I", "-B", "-c", probe_code])
    versions = {}
    bridge_ver = None
    runtime_ver = None
    if proc.returncode != 0:
        errors.append(f"venv version probe failed ({proc.returncode}): {proc.stderr.strip()}")
    else:
        try:
            payload = json.loads(proc.stdout)
            if not isinstance(payload, dict) or not isinstance(payload.get("distributions"), dict):
                raise ValueError("missing distribution version map")  # noqa: TRY004
            versions = payload.get("distributions") or {}
            bridge_ver = payload.get("bridge_version")
            runtime_ver = payload.get("runtime_version")
            for dist in distributions:
                if versions.get(dist) != expected_version:
                    errors.append(f"{dist} version {versions.get(dist)!r} != expected {expected_version!r}")
            if bridge_ver != expected_version:
                errors.append(f"quant_agent_bridge.__version__={bridge_ver!r} != expected {expected_version!r}")
            if runtime_foundation and runtime_ver != expected_version:
                errors.append(f"quant_runtime.__version__={runtime_ver!r} != expected {expected_version!r}")
        except ValueError as exc:
            errors.append(f"venv version probe invalid JSON: {exc}")

    return {
        "status": "PASS" if not errors else "FAIL",
        "expected_version": expected_version,
        "distributions": versions,
        "bridge_version": bridge_ver,
        **({"runtime_version": runtime_ver} if runtime_foundation else {}),
        "errors": errors,
    }


def _check_owner_approval(
    approval_path: Path,
    config_path: Path,
    *,
    require_approval: bool,
    expected_cadence: str | None,
    timer_unit_path: Path | None,
    manual_field_run: bool = False,
    verify_systemd_timer: bool | None = None,
    release_manifest_path: Path | None = None,
    now: datetime,
    expected_uid: int,
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, object]:
    if manual_field_run and (timer_unit_path is not None or verify_systemd_timer is True):
        return {
            "status": "FAIL",
            "state": "INVALID_EXECUTION_MODE",
            "execution_mode": "INVALID",
            "systemd_timer_verified": False,
            "errors": ["--manual-field-run cannot be combined with --timer-unit or --verify-systemd-timer"],
        }
    if manual_field_run and expected_cadence in run_radar.RECURRING_CADENCES:
        return {
            "status": "FAIL",
            "state": "V2_RECURRENCE_REQUIRES_TIMER",
            "execution_mode": "MANUAL_FIELD_RUN",
            "systemd_timer_verified": False,
            "errors": ["Use the paired V2 timer for recurrence. Manual V2 Field uses a separate tick-bound approval."],
        }
    if verify_systemd_timer is True and timer_unit_path is None:
        return {
            "status": "FAIL",
            "state": "TIMER_UNIT_REQUIRED",
            "execution_mode": "INVALID",
            "systemd_timer_verified": False,
            "errors": ["--verify-systemd-timer requires --timer-unit"],
        }
    if require_approval and timer_unit_path is not None and verify_systemd_timer is not True:
        return {
            "status": "FAIL",
            "state": "SYSTEMD_TIMER_VERIFICATION_REQUIRED",
            "execution_mode": "OFFLINE_TIMER_FILE",
            "systemd_timer_verified": False,
            "errors": [
                "--require-approval with --timer-unit requires --verify-systemd-timer "
                "(OFFLINE_TIMER_LIVE_PATH: offline timer-file checks cannot establish activation readiness; "
                "use --manual-field-run or pass --verify-systemd-timer)"
            ],
        }

    should_verify_systemd = (
        run_radar.should_verify_systemd_timer(timer_unit_path, verify_systemd_timer)
        if timer_unit_path is not None
        else False
    )
    if manual_field_run:
        execution_mode = "MANUAL_FIELD_RUN"
    elif timer_unit_path is not None and should_verify_systemd:
        execution_mode = "RECURRING_TIMER"
    elif timer_unit_path is not None:
        execution_mode = "OFFLINE_TIMER_FILE"
    elif not require_approval:
        execution_mode = "STAGE4A_DRY"
    else:
        execution_mode = "UNSPECIFIED"

    timer_cadence = None
    systemd_timer_verified = False
    if timer_unit_path is not None:
        try:
            timer_cadence = run_radar.resolve_timer_cadence(timer_unit_path)
        except run_radar.ApprovalError as exc:
            return {
                "status": "FAIL",
                "state": "TIMER_UNIT_INVALID",
                "execution_mode": execution_mode,
                "systemd_timer_verified": False,
                "errors": [str(exc)],
            }
        if timer_cadence in run_radar.RECURRING_CADENCES and expected_cadence is None:
            return {
                "status": "FAIL",
                "state": "CADENCE_UNBOUND",
                "execution_mode": execution_mode,
                "systemd_timer_verified": False,
                "errors": ["Pass the explicit V2 --expected-cadence when checking a V2 timer"],
            }
        if expected_cadence is not None and timer_cadence != expected_cadence:
            return {
                "status": "FAIL",
                "state": "CADENCE_MISMATCH",
                "execution_mode": execution_mode,
                "systemd_timer_verified": False,
                "errors": [
                    f"Timer OnCalendar cadence {timer_cadence!r} disagrees with expected cadence {expected_cadence!r}"
                ],
            }
        if should_verify_systemd:
            try:
                run_radar.verify_loaded_systemd_timer(
                    timer_unit_path,
                    expected_cadence=expected_cadence or timer_cadence,
                    runner=runner,
                )
            except run_radar.ApprovalError as exc:
                return {
                    "status": "FAIL",
                    "state": "SYSTEMD_TIMER_INVALID",
                    "execution_mode": execution_mode,
                    "timer_cadence": timer_cadence,
                    "systemd_timer_verified": False,
                    "errors": [str(exc)],
                }
            systemd_timer_verified = True

    if require_approval and expected_cadence is None and timer_unit_path is None:
        return {
            "status": "FAIL",
            "state": "CADENCE_UNBOUND",
            "execution_mode": execution_mode,
            "systemd_timer_verified": systemd_timer_verified,
            "errors": ["--expected-cadence (or --timer-unit) is required when --require-approval is active"],
        }
    if require_approval and timer_unit_path is None and not manual_field_run:
        return {
            "status": "FAIL",
            "state": "EXECUTION_MODE_UNSPECIFIED",
            "execution_mode": execution_mode,
            "systemd_timer_verified": False,
            "errors": [
                "--require-approval requires either --timer-unit with --verify-systemd-timer "
                "(recurring systemd timer mode) or --manual-field-run (bounded manual first field run)"
            ],
        }

    if not approval_path.exists() and not approval_path.is_symlink():
        if require_approval:
            return {
                "status": "FAIL",
                "state": "MISSING_REQUIRED",
                "execution_mode": execution_mode,
                "systemd_timer_verified": systemd_timer_verified,
                "errors": [f"Owner approval is required: {approval_path} is missing"],
            }
        return {
            "status": "PASS",
            "state": "ABSENT_STAGE4A_INACTIVE",
            "execution_mode": execution_mode,
            "timer_cadence": timer_cadence,
            "systemd_timer_verified": systemd_timer_verified,
            "errors": [],
        }

    try:
        record = run_radar.validate_approval(
            approval_path=approval_path,
            config_path=config_path,
            now=now,
            expected_uid=expected_uid,
            expected_cadence=expected_cadence,
            timer_unit_path=timer_unit_path,
            verify_systemd_timer=False,
            release_manifest_path=release_manifest_path or run_radar.RELEASE_MANIFEST,
        )
    except run_radar.ApprovalError as exc:
        return {
            "status": "FAIL",
            "state": "INVALID_OR_REVOKED",
            "execution_mode": execution_mode,
            "systemd_timer_verified": systemd_timer_verified,
            "errors": [str(exc)],
        }

    return {
        "status": "PASS",
        "state": "ACTIVE_APPROVED",
        "execution_mode": execution_mode,
        "cadence": record.cadence,
        "timer_cadence": timer_cadence,
        "systemd_timer_verified": systemd_timer_verified,
        "approved_destination": record.approved_destination,
        "config_sha256": record.config_sha256,
        "release_manifest_sha256": record.release_manifest_sha256,
        "valid_from_utc": record.valid_from_utc.isoformat(),
        "valid_until_utc": record.valid_until_utc.isoformat(),
        "errors": [],
    }


def run_preflight(
    *,
    state_dir: Path = Path(run_radar.STATE),
    venv_dir: Path = run_radar.BIN.parent,
    approval_path: Path | None = None,
    stage: str = run_radar.STAGE,
    expected_version: str | None = None,
    require_approval: bool = False,
    expected_cadence: str | None = None,
    timer_unit_path: Path | None = None,
    manual_field_run: bool = False,
    verify_systemd_timer: bool | None = None,
    release_manifest_path: Path | None = None,
    now: datetime | None = None,
    expected_uid: int | None = None,
    boot: str | None = None,
    wall_ms: int | None = None,
    mono_ms: int | None = None,
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, object]:
    """Execute all offline read-only preflight checks without touching network or mutating SQLite."""
    now_utc = (datetime.now(timezone.utc) if now is None else now).astimezone(timezone.utc)
    uid = os.geteuid() if expected_uid is None else expected_uid
    approval_uid = run_radar.EXPECTED_APPROVAL_UID if expected_uid is None else expected_uid
    exec_runner = _default_runner if runner is None else runner
    current_boot = _default_boot_id() if boot is None else boot
    now_wall = int(now_utc.timestamp() * 1000) if wall_ms is None else wall_ms
    now_mono = time.monotonic_ns() // 1_000_000 if mono_ms is None else mono_ms

    v2 = expected_cadence in run_radar.RECURRING_CADENCES
    approval_path = approval_path or (run_radar.RECURRING_APPROVAL if v2 else run_radar.APPROVAL)
    explicit_manifest = release_manifest_path is not None
    release_manifest_path = release_manifest_path or (
        run_radar.RELEASE_MANIFEST if approval_path == run_radar.RECURRING_APPROVAL
        else approval_path.with_name("RELEASE_MANIFEST.json")
    )
    expected_version = expected_version or (V13_RELEASE_VERSION if v2 else LEGACY_RELEASE_VERSION)

    config_res = _check_personal_config(state_dir, stage, expected_uid=uid, now_ms=now_wall)
    budget_res = _check_budget_and_headroom(
        state_dir,
        config_res,
        boot=current_boot,
        wall_ms=now_wall,
        mono_ms=now_mono,
    )
    planned_requests = config_res.get("planned_requests") if isinstance(config_res.get("planned_requests"), int) else (
        2 if stage == "S2_CANARY" else 39
    )
    layer1_res = _check_layer1_scope(
        venv_dir,
        stage,
        planned_requests,
        symbols=config_res.get("symbols"),
        require_approval=require_approval,
        runner=exec_runner,
    )
    approval_res = _check_owner_approval(
        approval_path,
        state_dir / "config.json",
        require_approval=require_approval,
        expected_cadence=expected_cadence,
        timer_unit_path=timer_unit_path,
        manual_field_run=manual_field_run,
        verify_systemd_timer=verify_systemd_timer,
        release_manifest_path=release_manifest_path,
        now=now_utc,
        expected_uid=approval_uid,
        runner=exec_runner,
    )
    manifest_pin = approval_res.get("release_manifest_sha256")
    runtime_pin = None
    package_set_errors = []
    if explicit_manifest or manifest_pin or os.path.lexists(release_manifest_path):
        try:
            runtime_pin = _runtime_manifest_pin(release_manifest_path, expected_version, approval_uid)
            if runtime_pin and manifest_pin and runtime_pin != manifest_pin:
                raise ValueError("release manifest changed after approval check")
        except (OSError, ValueError, RecursionError) as exc:
            package_set_errors.append(f"release package set check failed: {exc}")
    cli_res = _check_cli_versions(
        venv_dir, expected_version, runner=exec_runner, runtime_foundation=runtime_pin is not None,
    )

    checks = {
        "personal_config": config_res,
        "budget_and_headroom": budget_res,
        "layer1_scope": layer1_res,
        "rc2_cli_versions" if not v2 and expected_version == LEGACY_RELEASE_VERSION else "cli_versions": cli_res,
        "owner_approval": approval_res,
    }
    if package_set_errors:
        checks["release_package_set"] = {"status": "FAIL", "errors": package_set_errors}
    elif runtime_pin or (v2 and manifest_pin):
        probe = (
            "import runpy, sys; "
            "runpy.run_path(sys.argv[1])['verify_runtime_release'](sys.argv[2], sys.argv[3])"
        )
        errors = []
        try:
            proc = exec_runner([str(venv_dir / "bin/python"), "-I", "-B", "-c", probe,
                                str(Path(__file__).resolve().with_name("run_radar.py")),
                                str(release_manifest_path), runtime_pin or manifest_pin])
            if proc.returncode != 0:
                errors.append("installed runtime does not match the release payload")
        except OSError:
            errors.append("runtime release probe could not run")
        checks["runtime_release"] = {"status": "FAIL" if errors else "PASS", "errors": errors}

    ok = all(section["status"] == "PASS" for section in checks.values())
    return {
        "ok": ok,
        "mode": "READ_ONLY_OFFLINE_PREFLIGHT",
        "checked_at_utc": now_utc.isoformat(),
        "stage": stage,
        "state_dir": str(state_dir),
        "venv_dir": str(venv_dir),
        "approval_path": str(approval_path),
        "require_approval": require_approval,
        "expected_cadence": expected_cadence,
        "timer_unit_path": str(timer_unit_path) if timer_unit_path is not None else None,
        "manual_field_run": manual_field_run,
        "verify_systemd_timer": verify_systemd_timer,
        "execution_mode": approval_res.get("execution_mode"),
        "systemd_timer_verified": approval_res.get("systemd_timer_verified", False),
        "release_label": (
            "V1_3_DAILY_USE" if expected_version == V13_RELEASE_VERSION
            else "V1_2_DEVELOPMENT" if expected_version == V2_DEVELOPMENT_VERSION
            else "HISTORICAL_RC2" if expected_version == LEGACY_RELEASE_VERSION
            else "RC3_RELEASE" if expected_version == "1.0.0rc3" else "EXPLICIT_RELEASE_VERSION"
        ),
        "activation_matrix": {
            "controller_review": "REQUIRED",
            "market_recurrence": "OFFLINE_CHECKS_PASSED" if v2 and require_approval and ok else "PENDING",
            "layer2": "SEPARATE_ROUTE_GRANTS_REQUIRED",
            "advisory_provider": "SEPARATE_GRANT_AND_IN_PROCESS_PROOF_REQUIRED",
            "feishu_delivery": "SEPARATE_DESTINATION_AND_RUNTIME_CONFIG_BINDING_REQUIRED",
            "feishu_ingress": "PAIRED_PRINCIPAL_AND_IN_PROCESS_PROOF_REQUIRED",
            "s9": "DEFAULT_OFF",
        },
        "checks": checks,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="preflight_radar.py",
        description="Read-only offline preflight validator for S6 Market Structure Radar",
        allow_abbrev=False,
    )
    parser.add_argument("--state", type=Path, default=Path(run_radar.STATE))
    parser.add_argument("--venv", type=Path, default=run_radar.BIN.parent)
    parser.add_argument("--approval", type=Path)
    parser.add_argument("--stage", default=run_radar.STAGE, choices=("S2_CANARY", "S3_PLAN_A"))
    parser.add_argument("--expected-version", help="Exact distribution version from the approved release")
    parser.add_argument("--release-manifest", type=Path, help="Release manifest, defaulting beside the approval")
    parser.add_argument("--expected-cadence", choices=sorted(run_radar.ALLOWED_CADENCES), default=None)
    parser.add_argument("--timer-unit", type=Path, default=None)
    parser.add_argument("--manual-field-run", action="store_true")
    parser.add_argument("--verify-systemd-timer", action="store_true")
    parser.add_argument("--require-approval", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.manual_field_run and (args.timer_unit is not None or args.verify_systemd_timer):
        parser.error("--manual-field-run cannot be combined with --timer-unit or --verify-systemd-timer")
    if args.verify_systemd_timer and args.timer_unit is None:
        parser.error("--verify-systemd-timer requires --timer-unit")
    report = run_preflight(
        state_dir=args.state,
        venv_dir=args.venv,
        approval_path=args.approval,
        release_manifest_path=args.release_manifest,
        stage=args.stage,
        expected_version=args.expected_version,
        require_approval=args.require_approval,
        expected_cadence=args.expected_cadence,
        timer_unit_path=args.timer_unit,
        manual_field_run=args.manual_field_run,
        verify_systemd_timer=True if args.verify_systemd_timer else None,
    )
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2))
    return 0 if report["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
