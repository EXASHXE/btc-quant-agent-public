"""Unified local operator commands."""

import argparse
import fcntl
import hashlib
import json
import os
import pwd
import sqlite3
import stat
import sys
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timezone
from pathlib import Path

from quant_transport.budget import FIVE_MINUTES, MINUTE, BudgetLedger, boot_id
from quant_transport.clock import SystemClock, TIMING_MODEL
from quant_transport.routes import (
    ROUTES, SYMBOLS, SourceBlocked, is_symbol, parse_symbols, require, scan_request_limit,
)
from quant_transport.scope import (
    STAGES, Budget, FundingPolicy, Scope, TransportProfile, absolute_path, confirm_foreground,
    confirm_personal, load_personal_config, open_directory, personal_scope, protected_file, reject_environment, require_foreground, secure_dir_stat,
)
from quant_transport.transport_v3 import TransportV3

from . import __version__
from .admission import CausalAdapter, publication_row, read_store
from .collector import CANARY, ORIGIN_FIXTURE, ORIGIN_GENUINE, collect, completed_end, plan_a
from .engine_v1 import Engine
from .fixtures import FixtureClock, FixtureTransport, VENUE_START_MS
from .journal import Journal, SCHEMA
from .model import DEFAULT_POLICY, DecisionError, check, digest, encode
from .reader import CoreJournalReader



def state_path(state=None):
    if state is not None:
        return absolute_path(state)
    if os.environ.get("QUANT_RUNTIME_CONFIG"):
        from quant_runtime import RuntimePaths

        return RuntimePaths.configured().operator
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".quant-v080"


def private_state(path):
    with open_directory(path.parent) as parent:
        try:
            os.mkdir(path.name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
    with open_directory(path) as fd:
        secure_dir_stat(os.fstat(fd))
    return path


S9_ACTIVATION_FILE = "s9-product.json"
S9_ACTIVATION_SCHEMA = "QUANT_S9_PRODUCT_ACTIVATION_V1"


@dataclass(frozen=True)
class S9ProductActivation:
    state: Path
    shadow_root: Path
    selection_path: Path
    approval_path: Path
    release_manifest_path: Path
    record_sha256: str

    def approval_paths(self):
        return {
            "selection_path": self.selection_path,
            "approval_path": self.approval_path,
            "config_path": self.state / "config.json",
            "release_manifest_path": self.release_manifest_path,
            "feishu_config_path": self.state / "feishu.json",
        }

    def validate_approval(self, now_utc):
        from .strategy_selection import validate_selection_and_approval

        return validate_selection_and_approval(
            **self.approval_paths(), now_utc=now_utc, require_owner_only_mode=True,
        )


def _entry_exists(fd, name):
    try:
        os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def read_s9_product_activation(state):
    """Read the fixed protected dispatch record, with no fallback on partial state."""
    from .radar_runtime import radar_state_path

    state = absolute_path(os.fspath(state))
    radar_root = radar_state_path(state)
    shadow_root = radar_root / "s9"
    record = state / S9_ACTIVATION_FILE
    try:
        with open_directory(state.parent) as parent:
            state_present = _entry_exists(parent, state.name)
            radar_present = _entry_exists(parent, radar_root.name)
    except SourceBlocked as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            return None
        raise
    present = False
    if state_present:
        with open_directory(state) as fd:
            present = _entry_exists(fd, record.name)
            if present:
                secure_dir_stat(os.fstat(fd))
    initialized = False
    if radar_present:
        with open_directory(radar_root) as fd:
            initialized = _entry_exists(fd, shadow_root.name)
    if not present:
        require(not initialized, "S9_ACTIVATION_MISSING")
        return None
    from .strategy_journal_v2 import FORBIDDEN_PATH_COMPONENTS
    from .strategy_selection import parse_strict_json

    require(initialized, "S9_SHADOW_ROOT_MISSING")
    require(not FORBIDDEN_PATH_COMPONENTS.intersection(shadow_root.parts), "S9_ACTIVATION_INVALID")
    with open_directory(radar_root) as fd:
        secure_dir_stat(os.fstat(fd))
    with open_directory(shadow_root) as fd:
        secure_dir_stat(os.fstat(fd))
    raw = protected_file(record)
    try:
        data = parse_strict_json(raw, S9_ACTIVATION_FILE)
    except ValueError as exc:
        raise SourceBlocked("S9_ACTIVATION_INVALID") from exc
    require(data.keys() == {"schema", "selection_path", "approval_path", "release_manifest_path"}
            and data["schema"] == S9_ACTIVATION_SCHEMA, "S9_ACTIVATION_INVALID")
    activation = S9ProductActivation(
        state, shadow_root, absolute_path(data["selection_path"]), absolute_path(data["approval_path"]),
        absolute_path(data["release_manifest_path"]), hashlib.sha256(raw).hexdigest(),
    )
    paths = set(activation.approval_paths().values())
    require(len(paths) == 5 and record not in paths, "S9_ACTIVATION_PATH_ALIAS")
    return activation


def require_b2_writer(state):
    require(read_s9_product_activation(state) is None, "S9_B2_WRITER_DISABLED")


@contextmanager
def scan_lock(path):
    with open_directory(path) as parent:
        secure_dir_stat(os.fstat(parent))
        fd = os.open(".operator.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=parent)
        try:
            info = os.fstat(fd)
            require(
                stat.S_ISREG(info.st_mode)
                and info.st_uid == os.getuid()
                and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) == 0o600,
                "OPERATOR_LOCK_PERMISSIONS",
            )
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise SourceBlocked("ACTIVE_SCAN_LOCKED") from exc
            yield
        finally:
            os.close(fd)


def offline_scope(stage, clock, symbols=SYMBOLS, budget=None):
    now = clock.sample().wall_ms
    ident = "fixture-" + uuid.uuid4().hex
    return Scope(stage, ident, now - 1, now + 60_001, TransportProfile("DIRECT", None), Path("/"),
                 "0" * 64, FundingPolicy("OWNER_EMPIRICAL_CONSERVATIVE_CAP", 5, None, "Fixture only"),
                 budget or Budget(scan_request_limit(symbols), 240, max(80, scan_request_limit(symbols)), 600, 10),
                 digest(ident), symbols)


def _evaluate_unlocked(state, scan, *, origin=None, symbol=None, symbols=None, radar_reader=None):
    require_b2_writer(state)
    journal_path = state / "decision.sqlite"
    if radar_reader is not None:
        check(radar_reader.path == journal_path.absolute(), "RADAR_CHECKPOINT_PATH_MISMATCH")
    if journal_path.exists():
        (radar_reader or CoreJournalReader(journal_path)).refresh()
    journal = Journal(journal_path, create=True, policy=DEFAULT_POLICY)
    adapter = CausalAdapter(state / "market_evidence.sqlite", lineage_origin=origin)
    engine = Engine(adapter, journal)
    selected = symbols if symbols is not None else (symbol,) if symbol else adapter.qualified_symbols(scan)
    cards = [engine.evaluate(s, scan=scan) for s in selected]
    if radar_reader is not None:
        radar_reader.refresh()  # attest the newly published exact snapshot
    return cards


def evaluate(state, scan, *, origin=None, symbol=None, symbols=None):
    with scan_lock(state):
        return _evaluate_unlocked(state, scan, origin=origin, symbol=symbol, symbols=symbols)


def scan(args):
    radar_v2 = getattr(args, "radar_v2", False)
    scheduler_tick = getattr(args, "radar_tick_ms", None)
    config_pin = getattr(args, "radar_config_sha256", None)
    normal_minutes = getattr(args, "radar_normal_minutes", None)
    require(normal_minutes is None or scheduler_tick is not None, "RADAR_SCHEDULER_BINDING_REQUIRED")
    require(
        (scheduler_tick is None and config_pin is None)
        or (radar_v2 and args.live and args.yes and args.stage == "S3_PLAN_A"
            and scheduler_tick is not None and config_pin is not None),
        "RADAR_SCHEDULER_BINDING_REQUIRED",
    )

    def result(state, payload, cards, origin):
        response = scan_result(payload, cards)
        if radar_v2:
            from .radar_runtime import assemble_contexts

            response["radar_v2"] = {
                "scan": "PUBLISHED" if cards else "NOT_EVALUATED",
                "cards": assemble_contexts(state, payload, cards, origin=origin) if cards else [],
            }
        return response

    rehearsal_symbols = getattr(args, "symbols", None)
    require(rehearsal_symbols is None or (not args.live and args.state is None),
            "SYMBOLS_REQUIRE_STATELESS_REHEARSAL")
    if not args.live:
        require(not args.yes, "YES_REQUIRES_LIVE_STAGE")
        require(args.scope is None, "SCOPE_REQUIRES_LIVE_FLAG")
        stage = args.stage or "S3_PLAN_A"
        if args.state is None:
            symbols = parse_symbols(rehearsal_symbols) if rehearsal_symbols is not None else SYMBOLS
            nominal = CANARY if stage == "S2_CANARY" else (*CANARY, *plan_a(VENUE_START_MS, symbols))
            return ({"mode": "OFFLINE_REHEARSAL", "stage": stage, "planned_gets": len(nominal),
                    "market_status": "NOT_EVALUATED", "attempts": 0, "retry": 0, "cards": 0,
                    "routes": [request.route for request in nominal]}
                    | ({"radar_v2": {"scan": "NOT_RUN", "cards": []}} if radar_v2 else {}))
        state = private_state(state_path(args.state))
        path = state / "market_evidence.sqlite"
        with scan_lock(state):
            require_b2_writer(state)
            latest = VENUE_START_MS
            if path.exists():
                with read_store(path) as db:
                    require(not db.execute("SELECT 1 FROM runs WHERE origin<>? LIMIT 1",
                                           (ORIGIN_FIXTURE,)).fetchone(), "SOURCE_LINEAGE_CONFLICT")
                    last = db.execute("SELECT max(started_ms) FROM runs").fetchone()[0]
                    if last:
                        latest = last + 300_000
            clock = FixtureClock(latest)
            config_path = state / "config.json"
            config = load_personal_config(config_path)[0] if os.path.lexists(config_path) else {}
            universe = parse_symbols(config.get("symbols", SYMBOLS))
            budget = Budget.parse(config["budget"], universe) if config else None
            scope = offline_scope(stage, clock, universe, budget)
            options = {}
            if radar_v2 and stage == "S3_PLAN_A":
                from .radar_runtime import collection_cache
                options["cache"] = collection_cache(state, ORIGIN_FIXTURE)
            payload = collect(BudgetLedger(path, clock=clock, boot="fixture"), scope, FixtureTransport(clock, universe),
                              origin=ORIGIN_FIXTURE, **options)
            cards = (_evaluate_unlocked(state, payload["scan"], origin=ORIGIN_FIXTURE,
                                        symbols=tuple(payload["fast_age_ms"]))
                     if radar_v2 and stage == "S3_PLAN_A" else [])
            return result(state, payload, cards, ORIGIN_FIXTURE)
    require(args.state is None and ((args.scope is None) != (args.stage is None)),
            "LIVE_SCOPE_AND_FIXED_STATE_REQUIRED")
    require(not args.yes or args.stage is not None, "YES_REQUIRES_LIVE_STAGE")
    if not args.yes:
        require_foreground()
    wire = None
    if args.scope is not None:
        scope = Scope.load(args.scope, SystemClock().sample().wall_ms)
        wire = TransportV3(confirm_foreground(scope))
    state = private_state(state_path())
    with scan_lock(state):
        require_b2_writer(state)
        if wire is None:
            scope = _personal_scan_scope(state, args.stage, config_pin)
        symbols = scope.symbols
        radar_reader = None
        if scheduler_tick is not None:
            from .radar_journal import radar_reader_from_env

            radar_reader = radar_reader_from_env(state)
            now = SystemClock().sample().wall_ms
            require(scheduler_tick % 300_000 == 0 and 15_000 <= now - scheduler_tick <= 45_000,
                    "RADAR_TICK_WINDOW_CLOSED")
            if scheduler_tick % ((normal_minutes or 15) * 60_000):
                from .radar_runtime import active_symbols

                journal = state / "decision.sqlite"
                previous = (radar_reader.latest_cards() if radar_reader is not None
                            else CoreJournalReader(journal).cards()) if journal.exists() else []
                symbols = active_symbols(previous, now, symbols=scope.symbols)
                if not symbols:
                    return {"radar_v2": {"scan": "SKIPPED_NO_ACTIVE", "cards": []}, "attempts": 0}
        if wire is None:
            wire = TransportV3(confirm_personal(scope, yes=args.yes))
        payload = _collect_live(state, scope, wire, scheduler_tick, incremental=radar_v2)
        cards = (_evaluate_unlocked(state, payload["scan"], origin=ORIGIN_GENUINE,
                                    symbols=tuple(symbol for symbol in symbols if symbol in payload["fast_age_ms"]),
                                    **({"radar_reader": radar_reader} if radar_reader is not None else {}))
                 if scope.stage == "S3_PLAN_A" else [])
        return result(state, payload, cards, ORIGIN_GENUINE)


def _personal_scan_scope(state, stage, config_pin):
    scope = personal_scope(state / "config.json", stage, SystemClock().sample().wall_ms)
    if config_pin is not None:
        raw = protected_file(state / "config.json")
        require(hashlib.sha256(raw).hexdigest() == config_pin
                and hashlib.sha256(raw + b"\0" + scope.run_id.encode()).hexdigest() == scope.sha256,
                "RADAR_CONFIG_BINDING_CHANGED")
    return scope


def _collect_live(state, scope, wire, scheduler_tick, *, incremental=False):
    prior_daily_spend = require_archived_budget_expired(state)
    options = {"prior_daily_spend": prior_daily_spend} if prior_daily_spend and any(prior_daily_spend) else {}
    ledger = BudgetLedger(state / "market_evidence.sqlite", **options)
    with ledger.connection() as db:
        require(not db.execute("SELECT 1 FROM runs WHERE origin<>? LIMIT 1", (ORIGIN_GENUINE,)).fetchone(),
                "SOURCE_LINEAGE_CONFLICT")
    options = {}
    if incremental and scope.stage == "S3_PLAN_A":
        from .radar_runtime import collection_cache

        options["cache"] = collection_cache(state, ORIGIN_GENUINE)
    payload = collect(ledger, scope, wire, origin=ORIGIN_GENUINE, **options)
    if scheduler_tick is not None:
        require(completed_end("5m", payload["bar_cutoff_ms"]) == scheduler_tick,
                "RADAR_TICK_VENUE_ALIGNMENT_FAILED")
    return payload


def collect_s9_radar(activation, *, tick, config_pin, revalidate):
    """Internal Radar producer, with no ordinary CLI collection-only selector."""
    state = activation.state
    with scan_lock(state):
        require(read_s9_product_activation(state) == activation, "S9_ACTIVATION_CHANGED")
        now = SystemClock().sample().wall_ms
        require(tick % 300_000 == 0 and 15_000 <= now - tick <= 45_000, "RADAR_TICK_WINDOW_CLOSED")
        revalidate()
        approval = activation.validate_approval(datetime.now(UTC)).approval
        require(approval is not None and config_pin == approval.config_sha256, "S9_RADAR_APPROVAL_MISMATCH")
        scope = _personal_scan_scope(state, "S3_PLAN_A", config_pin)
        wire = TransportV3(confirm_personal(scope, yes=True))
        try:
            return _collect_live(state, scope, wire, tick)
        finally:
            wire.close()


def s9_market_publication(state, scan):
    """Resolve one exact durable S3 publication, independent of journal cards."""
    require(type(scan) is int and scan > 0, "S9_SOURCE_SCAN_INVALID")
    with read_store(state / "market_evidence.sqlite") as db:
        row = publication_row(db, scan, None)
    require(row is not None and row["origin"] == ORIGIN_GENUINE and row["stage"] == "S3_PLAN_A",
            "S9_SOURCE_PUBLICATION_MISSING")
    raw = row["payload"].encode()
    require(hashlib.sha256(raw).hexdigest() == row["sha256"], "S9_SOURCE_PUBLICATION_DIGEST")
    publication = json.loads(raw)
    require(publication["scan"] == scan and publication["run_id"] == row["run_id"],
            "S9_SOURCE_PUBLICATION_IDENTITY")
    return publication | {"as_of_ms": row["visible_ms"], "publication_sha256": row["sha256"]}


def require_archived_budget_expired(state):
    # An explicit reset can retire a 451 record, but must not grant fresh
    # request capacity while the previous ledger still accounts for spend.
    archives = sorted(state.glob("archived-evidence-*.sqlite"))
    if not archives:
        return (0, 0)
    archive = archives[-1]
    now = SystemClock().sample()
    current_boot = boot_id()
    with read_store(archive) as db:
        venue_window = max([MINUTE, *map(int, BudgetLedger._get(db, "venue_limits", {}))])
        recent = db.execute(
            """SELECT 1 FROM debits
               WHERE CASE WHEN boot=? THEN ?-mono ELSE ?-wall END
                   < CASE WHEN family IS NULL THEN ? ELSE max(?, ?) END
               LIMIT 1""",
            (current_boot, now.mono_ms, now.wall_ms, venue_window, venue_window, FIVE_MINUTES),
        ).fetchone()
        require(recent is None, "ARCHIVED_RATE_WINDOW_ACTIVE")
        for key, value in db.execute("SELECT key,value FROM settings WHERE key GLOB 'header_[0-9]*'"):
            _, _, boot, wall, mono = json.loads(value)
            age = now.mono_ms - mono if boot == current_boot else now.wall_ms - wall
            require(age >= int(key.removeprefix("header_")), "ARCHIVED_RATE_WINDOW_ACTIVE")

    daily_requests = daily_weight = 0
    for path in reversed(archives):
        # A whole scan uses this conservative prior-day total. Capacity can
        # expire during the scan, but an archived debit cannot become younger.
        with read_store(path) as db:
            requests, weight = db.execute(
                """SELECT count(*),coalesce(sum(weight),0) FROM debits
                   WHERE (boot=? AND mono>?) OR (boot<>? AND wall>?)""",
                (current_boot, now.mono_ms - 86_400_000, current_boot, now.wall_ms - 86_400_000),
            ).fetchone()
        daily_requests += requests
        daily_weight += weight
    return daily_requests, daily_weight


def reset_stop(state):
    if not state.exists():
        return {"status": "NO_EVIDENCE_TO_ARCHIVE"}
    with scan_lock(state), open_directory(state) as directory:
        secure_dir_stat(os.fstat(directory))
        require_b2_writer(state)
        name = "market_evidence.sqlite"
        try:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            return {"status": "NO_EVIDENCE_TO_ARCHIVE"}
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) == 0o600, "LEDGER_FILE_PERMISSIONS")
        require(not any(os.path.lexists(state / (name + suffix)) for suffix in ("-wal", "-shm", "-journal")),
                "LEDGER_SIDECAR_PRESENT")
        with read_store(state / name) as db:
            stop = BudgetLedger._get(db, "permanent_stop")
            require(stop is None or stop == 451, "STICKY_VENUE_STOP")
            cooldown = BudgetLedger._get(db, "cooldown")
            if cooldown:
                until, boot, mono_until, observed = cooldown
                stamp = SystemClock().sample()
                blocked = (stamp.mono_ms < mono_until if boot == boot_id() else
                           stamp.wall_ms < until or stamp.wall_ms < observed)
                require(not blocked, "VENUE_COOLDOWN")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        archive = f"archived-evidence-{stamp}.sqlite"
        require(not os.path.lexists(state / archive), "EVIDENCE_ARCHIVE_EXISTS")
        os.rename(name, archive, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
        return {"status": "EVIDENCE_ARCHIVED", "archive": str(state / archive)}


def scan_result(payload, cards=()):
    return {key: payload[key] for key in (
        "scan", "run_id", "stage", "lane", "attempts", "total_weight", "as_of_ms", "retry", "fast_age_ms",
        "scan_elapsed_ms",
    )} | {"market_status": "EVALUATED" if cards else "NOT_EVALUATED",
          "cards": len(cards), "card_ids": [card["card_id"] for card in cards]} | {
        key: payload[key] for key in ("symbols", "symbol_errors", "proxy_breaker_state") if key in payload} | (
        {"cache_mode": payload["collection"]["mode"]} if "collection" in payload else {}
    )


class ReplayJournal(Journal):
    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        for statement in SCHEMA:
            self.db.execute(statement)
        self.policy_json = encode(DEFAULT_POLICY.data())
        self.db.execute("INSERT INTO identity VALUES (?)", (self.policy_json,))
        self.db.commit()

    @contextmanager
    def connect(self, *, write=False):
        with self.db:
            if write:
                self.db.execute("BEGIN IMMEDIATE")
            yield self.db


def replay(state, reader, card_id, symbol):
    history = reader.cards(symbol=symbol)
    target = reader.card(card_id) if card_id else (history[-1] if history else None)
    check(target is not None, "CARD_UNKNOWN")
    journal = ReplayJournal()
    engine = Engine(CausalAdapter(state / "market_evidence.sqlite"), journal)
    expected_time = target["evaluated_ms"]
    try:
        for expected in reader.cards(symbol=target["symbol"], as_of_ms=expected_time):
            receipt = expected["evaluation_receipt"] or {}
            reprice = expected["reprice"] or {}
            rebuilt = engine.evaluate(
                expected["symbol"], scan=receipt.get("source_scan_id"), as_of_ms=expected["evaluated_ms"],
                reprice_minutes=reprice.get("requested_delay_minutes"),
                episode_id=expected["episode_id"] if reprice else None,
            )
            ignore_recorded = ("journal_recorded_wall_ms",)
            check({k: v for k, v in rebuilt.items() if k not in ignore_recorded} ==
                  {k: v for k, v in expected.items() if k not in ignore_recorded}, "REPLAY_DIVERGENCE")
    finally:
        journal.db.close()
    return {"card_id": target["card_id"], "symbol": target["symbol"], "status": "REPLAY_MATCH"}


def _symbol_arg(value):
    if not is_symbol(value):
        raise argparse.ArgumentTypeError("expected an uppercase USD-M USDT symbol")
    return value


def account_refresh(args):
    from .account_context import refresh_account_cache
    from quant_transport.layer2 import LiveLayer2Policy
    from quant_transport.layer2_store import Layer2Store

    require(args.live_readonly and args.approval is not None and args.state is not None, "LAYER2_NOT_AUTHORIZED")
    policy = LiveLayer2Policy.from_path(args.approval)
    clock = SystemClock()
    policy.require_approval(clock.sample().wall_ms)
    try:
        require_foreground()
        root = absolute_path(args.state)
        # Layer 2 state is outside Git and shares Radar's read-only cache layout.
        with open_directory(root.parent, outside_git=True):
            path = private_state(root) / "account_context.sqlite"
        snapshot = refresh_account_cache(policy, Layer2Store(path), clock=clock)
        return {"layer2": snapshot.context.status}
    except SourceBlocked as exc:
        code = exc.code
    except (OSError, ValueError, sqlite3.Error):
        code = "LAYER2_CAPTURE_FAILED"
    raise SourceBlocked(code)


def account_history_sync(args):
    from dataclasses import asdict

    from .exchange_history import EXCHANGE_HISTORY_DB, ExchangeHistoryStore
    from quant_transport.layer2 import ALL_ORDERS, INCOME, USER_TRADES, Layer2Transport, LiveLayer2Policy
    from quant_transport.layer2_store import Layer2Store

    require(args.live_readonly, "LAYER2_NOT_AUTHORIZED")
    require_foreground()
    policy = LiveLayer2Policy.from_path(args.approval)
    root = absolute_path(args.state)
    try:
        with open_directory(root.parent, outside_git=True):
            private_state(root)
        transport = Layer2Transport(policy, Layer2Store(root / "account_context.sqlite"))
        history = ExchangeHistoryStore(root / EXCHANGE_HISTORY_DB)
        route = {"trades": USER_TRADES, "income": INCOME, "orders": ALL_ORDERS}[args.route]
        return asdict(history.sync(
            transport, route, args.symbol, start_ms=args.start_ms, through_ms=args.through_ms,
            limit=args.limit, max_pages=args.max_pages, refresh_orders=args.refresh_orders,
        ))
    except SourceBlocked:
        raise
    except (OSError, ValueError, sqlite3.Error):
        pass
    raise SourceBlocked("EXCHANGE_HISTORY_SYNC_FAILED")


def parser():
    arg = argparse.ArgumentParser(prog="quant", allow_abbrev=False)
    arg.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = arg.add_subparsers(dest="command", required=True)
    commands.add_parser("doctor", allow_abbrev=False)
    command = commands.add_parser("scan", allow_abbrev=False)
    command.add_argument("--live", action="store_true")
    command.add_argument("--radar-v2", action="store_true")
    command.add_argument("--radar-tick-ms", type=int, help=argparse.SUPPRESS)
    command.add_argument("--radar-config-sha256", help=argparse.SUPPRESS)
    command.add_argument("--radar-normal-minutes", type=int, choices=(15, 30), help=argparse.SUPPRESS)
    command.add_argument("--scope")
    command.add_argument("--stage", choices=STAGES)
    command.add_argument("--symbols", nargs="+", help="symbols for the stateless offline rehearsal")
    command.add_argument("--state")
    command.add_argument("--yes", action="store_true")
    commands.add_parser("reset-stop", allow_abbrev=False)
    command = commands.add_parser("account-refresh", allow_abbrev=False)
    command.add_argument("--live-readonly", action="store_true")
    command.add_argument("--approval")
    command.add_argument("--state")
    command = commands.add_parser("account-history-sync", allow_abbrev=False)
    command.add_argument("--live-readonly", action="store_true")
    command.add_argument("--approval", required=True)
    command.add_argument("--state", required=True)
    command.add_argument("--route", choices=("trades", "income", "orders"), required=True)
    command.add_argument("--symbol", type=_symbol_arg, required=True)
    command.add_argument("--start-ms", type=int, required=True)
    command.add_argument("--through-ms", type=int, required=True)
    command.add_argument("--limit", type=int, default=200)
    command.add_argument("--max-pages", type=int, default=4)
    command.add_argument("--refresh-orders", action="store_true")
    for name in ("decide", "cards", "inspect", "replay"):
        command = commands.add_parser(name, allow_abbrev=False)
        command.add_argument("--state")
        if name in ("decide", "cards", "replay"):
            command.add_argument("--symbol", type=_symbol_arg)
        if name in ("inspect", "replay"):
            command.add_argument("--card-id", required=name == "inspect")
        if name == "decide":
            command.add_argument("--scan", type=int)
        if name == "cards":
            command.add_argument("--as-of-ms", type=int)
    return arg


def main(argv=None):
    try:
        reject_environment()
        args = parser().parse_args(argv)
        if args.command == "doctor":
            result = {"mode": "OFFLINE", "unsigned_get_routes": len(ROUTES),
                      "live_stage": ["--live", "--stage", "FOREGROUND_CONFIRMATION_OR_EXPLICIT_YES"],
                      "legacy_live_scope": ["--live", "--scope", "FOREGROUND_TTY", "SINGLE_USE_RUN_ID"],
                      "timing": vars(TIMING_MODEL)}
        elif args.command == "scan":
            result = scan(args)
        elif args.command == "account-refresh":
            result = account_refresh(args)
        elif args.command == "account-history-sync":
            result = account_history_sync(args)
        elif args.command == "reset-stop":
            result = reset_stop(state_path())
        else:
            state = state_path(args.state)
            if args.command == "decide":
                # As-of lookup can fail before opening the decision journal.
                require_b2_writer(state)
                adapter = CausalAdapter(state / "market_evidence.sqlite")
                if args.symbol:
                    adapter.read(args.symbol, scan=args.scan)
                else:
                    adapter.qualified_symbols(args.scan)
                with scan_lock(state):
                    result = _evaluate_unlocked(state, args.scan, symbol=args.symbol)
            else:
                reader = CoreJournalReader(state / "decision.sqlite")
                if args.command == "cards":
                    result = reader.cards(symbol=args.symbol, as_of_ms=args.as_of_ms)
                elif args.command == "inspect":
                    result = reader.card(args.card_id)
                    check(result is not None, "CARD_UNKNOWN")
                else:
                    result = replay(state, reader, args.card_id, args.symbol)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    except (SourceBlocked, DecisionError, OSError, sqlite3.Error, ValueError) as exc:
        print(json.dumps({"error": getattr(exc, "code", type(exc).__name__), "detail": str(exc)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
