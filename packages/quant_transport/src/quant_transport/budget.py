"""Durable spend-before-dispatch ledger for one personal operator."""

import json
import os
import re
import sqlite3
import stat
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC
from email.utils import parsedate_to_datetime
from hashlib import sha256
from pathlib import Path

from .clock import TIMING_MODEL, SystemClock
from .routes import (
    DAILY_REQUEST_LIMIT,
    DAILY_WEIGHT_LIMIT,
    FAMILIES,
    FUNDING,
    OI_HISTORY,
    QUOTE,
    SYMBOLS,
    SourceBlocked,
    is_symbol_rejection,
    require,
)
from .scope import open_directory, secure_dir_stat
from .sqlite_util import open_readonly_sqlite, open_rw_sqlite

APP_ID = 0x51544D45
MINUTE = 60_000
BOOTSTRAP_WEIGHT_LIMIT = 64
FIVE_MINUTES = 5 * MINUTE
PERMANENT = {403, 418, 451}
MAX_COOLDOWN_MS = 24 * 60 * MINUTE
DDL = (
    "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE runs (
       id INTEGER PRIMARY KEY, run_id TEXT NOT NULL UNIQUE, scope_sha TEXT NOT NULL,
       stage TEXT NOT NULL, origin TEXT NOT NULL, scope TEXT NOT NULL, started_ms INTEGER NOT NULL,
       state TEXT NOT NULL, issue TEXT)""",
    """CREATE TABLE debits (
       id INTEGER PRIMARY KEY, scan INTEGER NOT NULL REFERENCES runs(id), route TEXT NOT NULL,
       request TEXT NOT NULL, weight INTEGER NOT NULL, family TEXT, boot TEXT NOT NULL,
       wall INTEGER NOT NULL, mono INTEGER NOT NULL, wire_started INTEGER NOT NULL DEFAULT 0, response TEXT, raw BLOB)""",
    "CREATE INDEX debits_clock ON debits(boot,mono,wall)",
    "CREATE INDEX debits_run ON debits(scan,id)",
    """CREATE TABLE telemetry (
       id INTEGER PRIMARY KEY, wall INTEGER NOT NULL, scan INTEGER, code TEXT NOT NULL, detail TEXT NOT NULL)""",
    """CREATE TABLE publications (
       scan INTEGER PRIMARY KEY REFERENCES runs(id), visible_ms INTEGER NOT NULL,
       payload TEXT NOT NULL, sha256 TEXT NOT NULL, durable_stamp TEXT)""",
    "CREATE INDEX publications_visible ON publications(visible_ms,scan)",
)


def encode(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)


def source_lineage(db, origin, legacy_path):
    """Read the persisted logical lineage; unseeded legacy stores keep their old identity."""
    row = db.execute("SELECT value FROM settings WHERE key=?", ("source_lineage:" + origin,)).fetchone()
    if row is None:
        return sha256(encode([origin, str(Path(legacy_path).absolute())]).encode()).hexdigest()
    value = json.loads(row[0])
    require(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value), "SOURCE_LINEAGE_INVALID")
    return value


def bind_source_lineage(db, origin, lineage):
    """Insert once; an existing identity must agree and is never overwritten."""
    require(isinstance(lineage, str) and re.fullmatch(r"[0-9a-f]{64}", lineage), "SOURCE_LINEAGE_INVALID")
    key = "source_lineage:" + origin
    db.execute("INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO NOTHING", (key, encode(lineage)))
    require(source_lineage(db, origin, "/") == lineage, "SOURCE_LINEAGE_CONFLICT")


def boot_id():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def secure_database(path):
    """Create a single-link 0600 SQLite target in a current-UID 0700 directory."""
    path = Path(path)
    with open_directory(path.parent) as parent:
        secure_dir_stat(os.fstat(parent))
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            fd = os.open(path.name, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        except FileExistsError:
            # Never open+close an existing SQLite file: on Linux POSIX, closing any
            # FD on the same inode immediately drops all fcntl locks held in-process.
            info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            require(
                stat.S_ISREG(info.st_mode)
                and info.st_uid == os.getuid()
                and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) == 0o600,
                "LEDGER_FILE_PERMISSIONS",
            )
            return
        try:
            os.fchmod(fd, 0o600)
            info = os.fstat(fd)
            require(
                stat.S_ISREG(info.st_mode)
                and info.st_uid == os.getuid()
                and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) == 0o600,
                "LEDGER_FILE_PERMISSIONS",
            )
        finally:
            os.close(fd)


@dataclass(frozen=True)
class Spend:
    seq: int
    scan: int
    request: object
    weight: int
    ledger: "BudgetLedger"


class BudgetLedger:
    def __init__(self, path, *, clock=None, boot=None, prior_daily_spend=(0, 0)):
        self.path = Path(path).absolute()
        self.clock = clock or SystemClock()
        self.prior_daily_spend = prior_daily_spend
        self.boot = boot if boot is not None else boot_id()
        secure_database(self.path)
        with self.connection(write=True, initial=True) as db:
            app = db.execute("PRAGMA application_id").fetchone()[0]
            if app == 0:
                require(not db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone(), "LEDGER_SCHEMA")
                for statement in DDL:
                    db.execute(statement)
                db.execute(f"PRAGMA application_id={APP_ID}")
                db.execute("PRAGMA user_version=1")
            self._verify_identity(db)

    @staticmethod
    def _verify_identity(db):
        require(db.execute("PRAGMA application_id").fetchone()[0] == APP_ID
                and db.execute("PRAGMA user_version").fetchone()[0] == 1, "LEDGER_SCHEMA")

    @contextmanager
    def connection(self, *, write=False, initial=False):
        app_id = None if initial else APP_ID
        user_version = None if initial else 1
        if write:
            ctx = open_rw_sqlite(
                self.path,
                mode="rw",
                app_id=app_id,
                user_version=user_version,
                timeout=3,
                row_factory=sqlite3.Row,
                synchronous="FULL",
                foreign_keys=True,
                begin="IMMEDIATE",
                error_cls=SourceBlocked,
                error_code="LEDGER_SCHEMA",
            )
        else:
            ctx = open_readonly_sqlite(
                self.path,
                app_id=app_id,
                user_version=user_version,
                timeout=3,
                row_factory=sqlite3.Row,
                foreign_keys=True,
                begin=True,
                error_cls=SourceBlocked,
                error_code="LEDGER_SCHEMA",
            )
        with ctx as db:
            yield db

    @staticmethod
    def _get(db, key, default=None):
        row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    @staticmethod
    def _set(db, key, value):
        db.execute("INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (key, encode(value)))

    @staticmethod
    def _log(db, stamp, scan, code, detail):
        db.execute("INSERT INTO telemetry(wall,scan,code,detail) VALUES (?,?,?,?)",
                   (stamp.wall_ms, scan, code, encode(detail)))

    def _active(self, db, scope, stamp, scan=None):
        scope.require_active(stamp.wall_ms)
        require(self._get(db, "permanent_stop") is None, "STICKY_VENUE_STOP")
        cooldown = self._get(db, "cooldown")
        if cooldown:
            until, boot, mono_until, observed = cooldown
            blocked = (stamp.mono_ms < mono_until if boot == self.boot else
                       stamp.wall_ms < until or stamp.wall_ms < observed)
            require(not blocked, "VENUE_COOLDOWN")
        if scan is not None:
            row = db.execute("SELECT scope_sha,state,started_ms FROM runs WHERE id=?", (scan,)).fetchone()
            require(row and row["scope_sha"] == scope.sha256 and row["state"] == "CLAIMED", "RUN_NOT_CLAIMED")
            require(stamp.wall_ms <= row["started_ms"] + TIMING_MODEL.scan_timeout_ms
                    + TIMING_MODEL.max_wall_step_ms, "SCAN_DEADLINE")

    def claim(self, scope, origin):
        now = self.clock.sample()
        with self.connection(write=True) as db:
            require(not db.execute("SELECT 1 FROM runs WHERE run_id=?", (scope.run_id,)).fetchone(),
                    "RUN_ID_ALREADY_SPENT")
            self._active(db, scope, now)
            if self._get(db, "venue_limits") is None:
                require(
                    2 <= BOOTSTRAP_WEIGHT_LIMIT - scope.budget.headroom_weight,
                    "COLD_START_HEADROOM_EXCEEDS_BOOTSTRAP",
                    "headroom_weight must be <= 62 until exchangeInfo initializes venue_limits",
                )
            key = "source_lineage:" + origin
            if not db.execute("SELECT 1 FROM settings WHERE key=?", (key,)).fetchone():
                existing = db.execute("SELECT 1 FROM runs WHERE origin=? LIMIT 1", (origin,)).fetchone()
                lineage = (source_lineage(db, origin, self.path) if existing else
                           sha256(encode(["QUANT_SOURCE_LINEAGE_V1", origin, scope.run_id]).encode()).hexdigest())
                bind_source_lineage(db, origin, lineage)
            else:
                source_lineage(db, origin, self.path)  # Validate the persisted identity.
            # The caller serializes scans with an OS lock. An earlier unfinished
            # run keeps its spent identity but never resumes.
            db.execute("UPDATE runs SET state='ABANDONED', issue='PROCESS_INTERRUPTED' WHERE state IN ('CLAIMED','PUBLISH_PENDING')")
            binding = {"transport": asdict(scope.transport_profile), "ca_bundle_sha256": scope.ca_bundle_sha256,
                       "funding": asdict(scope.funding), "budget": asdict(scope.budget),
                       "not_before_ms": scope.not_before_ms, "expires_ms": scope.expires_ms}
            if scope.symbols != SYMBOLS:
                binding["symbols"] = scope.symbols
            scan = db.execute("INSERT INTO runs(run_id,scope_sha,stage,origin,scope,started_ms,state) "
                              "VALUES (?,?,?,?,?,?,'CLAIMED')",
                              (scope.run_id, scope.sha256, scope.stage, origin, encode(binding), now.wall_ms)).lastrowid
            prior = self._get(db, "ceiling_scope")
            version = {"scope_sha": scope.sha256, "max_weight": scope.budget.max_weight,
                       "rolling_weight": scope.budget.rolling_weight, "headroom_weight": scope.budget.headroom_weight}
            self._set(db, "ceiling_scope", version)
            if prior != version:
                self._log(db, now, scan, "scope_ceiling_changed", {"prior": prior, "current": version})
            return scan

    def proxy_scan_begin(self, profile):
        """Admit one scan at a time under the caller's existing scan lock."""
        key = "proxy_breaker:" + profile.proxy_uri
        stamp = self.clock.sample()
        with self.connection(write=True) as db:
            state, failures, boot, mono, wall, observed = self._get(db, key, ["CLOSED", 0, None, 0, 0, 0])
            if state in ("OPEN", "HALF_OPEN"):
                ready = stamp.mono_ms >= mono if boot == self.boot else stamp.wall_ms >= max(wall, observed)
                require(ready, "PROXY_BREAKER_OPEN")
            if state != "CLOSED":
                # A crash during the probe leaves durable cooldown for the next scan.
                self._set(db, key, ["HALF_OPEN", failures, self.boot, stamp.mono_ms + 60_000,
                                    stamp.wall_ms + 60_000, stamp.wall_ms])
            return state if state == "CLOSED" else "HALF_OPEN"

    def proxy_scan_end(self, profile, state, *, failed, reached_venue):
        key = "proxy_breaker:" + profile.proxy_uri
        stamp = self.clock.sample()
        with self.connection(write=True) as db:
            _, failures, *_ = self._get(db, key, ["CLOSED", 0])
            failures = min(2, failures + 1) if failed else (0 if reached_venue else failures)
            if failures >= 2 or (state == "HALF_OPEN" and not reached_venue):
                self._set(db, key, ["OPEN", failures, self.boot, stamp.mono_ms + 60_000,
                                    stamp.wall_ms + 60_000, stamp.wall_ms])
                return "OPEN"
            self._set(db, key, ["CLOSED", failures, None, 0, 0, 0])
            return "CLOSED"

    def _window(self, db, now, window, *, after=0, family=None):
        sql = """
            SELECT count(*),coalesce(sum(weight),0) FROM debits WHERE id>?
            AND ((boot=? AND mono>?) OR (boot<>? AND wall>?))
        """
        args = [after, self.boot, now.mono_ms - window, self.boot, now.wall_ms - window]
        if family is not None:
            sql += " AND family=?"
            args.append(family)
        return db.execute(sql, args).fetchone()

    def _venue_usage(self, db, now, window, local):
        record = self._get(db, f"header_{window}")
        if record is None:
            return local
        weight, seq, observed_boot, wall, mono = record
        age = now.mono_ms - mono if self.boot == observed_boot else now.wall_ms - wall
        if age >= window:
            return local
        _, since = self._window(db, now, window, after=seq)
        return max(local, weight + since)

    def _guard_headroom(self, db, scope, stamp, next_weight):
        budget = scope.budget
        requests, local = self._window(db, stamp, MINUTE)
        require(requests + 1 <= budget.rolling_requests, "ROLLING_REQUEST_CAP")
        require(local + next_weight <= budget.rolling_weight - budget.headroom_weight, "ROLLING_WEIGHT_CAP")
        daily_requests, daily_weight = self._window(db, stamp, 24 * 60 * MINUTE)
        require(self.prior_daily_spend[0] + daily_requests + 1 <= DAILY_REQUEST_LIMIT, "DAILY_REQUEST_CAP")
        require(self.prior_daily_spend[1] + daily_weight + next_weight <= DAILY_WEIGHT_LIMIT, "DAILY_WEIGHT_CAP")
        venue_limits = self._get(db, "venue_limits", {"60000": BOOTSTRAP_WEIGHT_LIMIT})
        for window_text, venue_limit in venue_limits.items():
            window = int(window_text)
            _, usage = self._window(db, stamp, window)
            cap = min(venue_limit, budget.rolling_weight) if window == MINUTE else venue_limit
            venue_use = self._venue_usage(db, stamp, window, usage)
            if usage + next_weight > cap - budget.headroom_weight:
                raise SourceBlocked("VENUE_WEIGHT_LIMIT")
            if venue_use + next_weight > cap - budget.headroom_weight:
                raise SourceBlocked("SHARED_IP_HEADROOM_EXCEEDED")

    def reserve(self, scan, scope, request):
        weight, _ = request.validate(scope.funding.assumed_debit_d, scope.symbols)
        stamp = self.clock.sample()
        with self.connection(write=True) as db:
            self._active(db, scope, stamp, scan)
            count, used, pending = db.execute(
                "SELECT count(*),coalesce(sum(weight),0),count(*)-count(response) FROM debits WHERE scan=?", (scan,)
            ).fetchone()
            require(not pending, "INCOMPLETE_PRIOR_DISPATCH")
            require(count < scope.budget.max_requests and used + weight <= scope.budget.max_weight, "SCAN_BUDGET")
            self._guard_headroom(db, scope, stamp, weight)
            family = FAMILIES.get(request.route)
            if family:
                name, cap = family
                calls, _ = self._window(db, stamp, FIVE_MINUTES, family=name)
                require(calls < cap, "FAMILY_REQUEST_CAP", name)
            seq = db.execute("INSERT INTO debits(scan,route,request,weight,family,boot,wall,mono) VALUES (?,?,?,?,?,?,?,?)",
                             (scan, request.route, encode(request.data()), weight, family[0] if family else None,
                              self.boot, stamp.wall_ms, stamp.mono_ms)).lastrowid
        return Spend(seq, scan, request, weight, self)

    def begin_wire(self, spend, scope):
        stamp = self.clock.sample()
        with self.connection(write=True) as db:
            self._active(db, scope, stamp, spend.scan)
            marked = db.execute(
                "UPDATE debits SET wire_started=1 WHERE id=? AND scan=? AND request=? AND weight=? "
                "AND wire_started=0 AND response IS NULL",
                (spend.seq, spend.scan, encode(spend.request.data()), spend.weight),
            )
            require(marked.rowcount == 1, "SPEND_REQUIRED_OR_ALREADY_SENT")

    @staticmethod
    def _cooldown_ms(value, now):
        duration = MINUTE
        try:
            if value and re.fullmatch(r"[0-9]{1,10}", value):
                duration = int(value) * 1000
            elif value:
                date = parsedate_to_datetime(value)
                if date.tzinfo is None:
                    date = date.replace(tzinfo=UTC)
                duration = int(date.timestamp() * 1000) - now
        except (ValueError, OverflowError, TypeError):
            pass
        return max(MINUTE, min(duration, MAX_COOLDOWN_MS))

    def receive(self, spend, reply, received):
        """Persist even a rate-limit response before exposing a failed attempt."""
        stored = {"status": reply.status, "headers": dict(reply.headers), "tls": reply.tls,
                  "body_sha256": sha256(reply.body).hexdigest(),
                  "received_wall_ms": received.wall_ms, "received_mono_ms": received.mono_ms}
        issue = None
        with self.connection(write=True) as db:
            updated = db.execute("UPDATE debits SET response=?,raw=? WHERE id=? AND scan=? AND response IS NULL",
                                 (encode(stored), reply.body, spend.seq, spend.scan))
            require(updated.rowcount == 1, "UNRESERVED_RESPONSE")
            if reply.status in PERMANENT:
                self._set(db, "permanent_stop", reply.status)
                issue = "STICKY_VENUE_STOP"
            elif reply.status == 429:
                duration = self._cooldown_ms(reply.headers.get("retry-after"), received.wall_ms)
                self._set(db, "cooldown", [received.wall_ms + duration, self.boot,
                                           received.mono_ms + duration, received.wall_ms])
                issue = "VENUE_COOLDOWN"
            elif reply.status != 200 and not is_symbol_rejection(reply.status, spend.request):
                issue = "VENUE_HTTP_STATUS"
            else:
                issue = self._reconcile(db, spend, reply.headers, received)
            if issue:
                self._log(db, received, spend.scan, issue, {"seq": spend.seq, "status": reply.status})
        require(issue is None, issue or "SOURCE_BLOCKED")

    def _reconcile(self, db, spend, headers, stamp):
        if spend.request.route == OI_HISTORY:
            return None
        if spend.request.route == FUNDING and "x-mbx-used-weight-1m" not in headers:
            return None
        quote = spend.request.route == QUOTE
        if not quote and not re.fullmatch(r"[0-9]{1,10}", headers.get("x-mbx-used-weight-1m", "")):
            return "WEIGHT_HEADER_MISSING_OR_INVALID"
        units = {"s": 1000, "m": MINUTE, "h": 60 * MINUTE, "d": 24 * 60 * MINUTE}
        issue = None
        for name, text in headers.items():
            match = re.fullmatch(r"x-mbx-used-weight-([1-9][0-9]{0,3})([smhd])", name)
            if not match or not re.fullmatch(r"[0-9]{1,10}", text):
                continue
            window = int(match[1]) * units[match[2]]
            header = int(text)
            _, local = self._window(db, stamp, window)
            expected = self._venue_usage(db, stamp, window, local)
            if header > expected:
                self._log(db, stamp, spend.scan, "external_weight_observed",
                          {"header": header, "local": local, "previously_accounted": expected, "window_ms": window})
            # bookTicker reports an unreliable edge counter. Its local debit
            # still counts, and the header is retained in the receipt.
            if quote:
                continue
            key = f"header_{window}"
            previous = self._get(db, f"raw_{key}")
            if previous and previous[3] // window == stamp.wall_ms // window and header < previous[0]:
                margin = TIMING_MODEL.max_clock_uncertainty_ms
                current_phase, previous_phase = stamp.wall_ms % window, previous[3] % window
                near_boundary = (
                    current_phase < margin or window - current_phase <= margin
                    or previous_phase < margin or window - previous_phase <= margin
                )
                if near_boundary:
                    self._log(db, stamp, spend.scan, "weight_header_rollover_boundary",
                              {"header": header, "previous": previous[0], "window_ms": window,
                               "wall_ms": stamp.wall_ms})
                else:
                    regression = previous[0] - header
                    self._log(db, stamp, spend.scan, "weight_header_regression",
                              {"regression": regression, "header": header, "window_ms": window})
                    if regression > 2:
                        issue = "WEIGHT_HEADER_REGRESSION"
            self._set(db, f"raw_{key}", [header, None, self.boot, stamp.wall_ms, stamp.mono_ms])
            if header >= expected:
                self._set(db, key, [header, spend.seq, self.boot, stamp.wall_ms, stamp.mono_ms])
        return issue

    def update_venue_limits(self, limits):
        with self.connection(write=True) as db:
            self._set(db, "venue_limits", limits)

    def record_collection_plan(self, scan, mode):
        with self.connection(write=True) as db:
            self._log(db, self.clock.sample(), scan, "collection_plan", mode)

    def stage_publication(self, scan, payload):
        encoded = encode(payload)
        digest = sha256(encoded.encode()).hexdigest()
        with self.connection(write=True) as db:
            require(db.execute("UPDATE runs SET state='PUBLISH_PENDING' WHERE id=? AND state='CLAIMED'",
                               (scan,)).rowcount == 1, "RUN_NOT_CLAIMED")
            db.execute("INSERT INTO publications VALUES (?,0,?,?,NULL)", (scan, encoded, digest))
        return self.clock.sample()

    def expose_publication(self, scan, visible_ms, durable_stamp):
        with self.connection(write=True) as db:
            require(db.execute("UPDATE runs SET state='COMPLETE' WHERE id=? AND state='PUBLISH_PENDING'",
                               (scan,)).rowcount == 1, "RUN_NOT_PENDING")
            db.execute("UPDATE publications SET visible_ms=?,durable_stamp=? WHERE scan=?",
                       (visible_ms, encode(asdict(durable_stamp)), scan))

    def fail(self, scan, issue):
        with self.connection(write=True) as db:
            db.execute("UPDATE runs SET state='FAILED',issue=? WHERE id=? AND state IN ('CLAIMED','PUBLISH_PENDING')", (issue, scan))
