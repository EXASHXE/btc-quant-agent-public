"""Durable proactive analysis planning, independent of reactive Hermes tools."""

from contextlib import closing
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path
import re
import sqlite3
import time

from quant_core.collector import GENUINE, ORIGIN_GENUINE
from quant_core.model import digest, encode
from quant_transport.budget import secure_database
from quant_transport.http_entity import json_body
from quant_transport.routes import DAILY_USE_SYMBOLS, SYMBOLS

from .analysis_card import LEDGER_VERSION, VOCABULARY, make_artifact, observation, parse_interpretation
from .context_reader import read_card_context
from .hermes_runs_client import RUN_ID, TERMINAL, make_request, normalized_telemetry

POLICY = "S5_PROACTIVE_AI_30_60_UTC_V1"
TRANSITION_POLICY = "S5_IMMUTABLE_B2_TRANSITIONS_V1"
MATERIAL_INVALIDATIONS = frozenset({"STRUCTURAL_INVALIDATION", "MISSED_NO_CHASE", "OPPOSING_4H_REGIME"})
# Waiting for a new candle and ordinary in-zone quote motion are not alerts.
ROUTINE_WATCH = frozenset({"INDEPENDENT_15M_PENDING", "WICK_ONLY_BREAKOUT", "TRIGGER_BODY_NOT_CONFIRMED",
                           "OUTSIDE_ENTRY_ZONE"})
MAX_AGE_MS = 240_000
SUMMARY_MS = 14_400_000
DAY_MS = 86_400_000
SOFT = 30
HARD = 60
SUMMARY_SLOTS = 6
NATIVE_SOFT = 10
NATIVE_HARD = 20
LIMITS = {"input_tokens_proposed": 12_000, "output_tokens_proposed": 2_000, "timeout_seconds": 90, "retry": 0}
QUEUE_BYTES = 32_768
MAX_PENDING = 288
APP_ID = 0x51533541
DIGEST = re.compile(r"[a-f0-9]{64}")
LABELS = frozenset({"WATCH_FOR_CONFIRMATION", "REVIEW_ENTRY_ZONE", "REVIEW_MARKET_RISK",
                    "MONITOR_REGIME", "INSUFFICIENT_CONTEXT"})
RULES = "Select applicable interpretation labels only. Observations are separately sourced and fixed."


def _fresh(card, now_ms, *, symbols=SYMBOLS):
    receipt = card.get("evaluation_receipt") or {}
    visible = receipt.get("source_published_venue_ms")
    cutoff = receipt.get("bar_cutoff_venue_ms")
    stamp = card.get("evaluated_ms")
    return (
        card.get("symbol") in symbols
        and card.get("evidence") == receipt.get("source_lane") == GENUINE
        and receipt.get("source_origin") == ORIGIN_GENUINE
        and type(cutoff) is int and type(visible) is int and type(stamp) is int
        and 0 < cutoff <= visible <= stamp <= now_ms and now_ms - visible <= MAX_AGE_MS
        and type(receipt.get("source_scan_id")) is int
        and isinstance(receipt.get("source_publication_sha256"), str)
        and DIGEST.fullmatch(receipt["source_publication_sha256"])
        and card.get("market_status") in {"EXECUTABLE", "WATCH", "NO_SETUP", "INVALID"}
        and card.get("strategy_evaluated") is True
    )


def _entry(card):
    plan = card.get("plan") or {}
    return [plan.get("entry_low"), plan.get("entry_high")]


def _regime(card, context):
    block = (context.get("features") or {}).get("regime") or {}
    values = block.get("values") or {}
    if block.get("status") == "OK":
        return values.get("regime_1d_4h")
    return (card.get("current_regime_4h") or {}).get("direction")


def _decision_entry(card):
    try:
        low, high = (Decimal(value) for value in _entry(card))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not low.is_finite() or not high.is_finite() or not 0 < low <= high:
        return None
    # Preserve exact numeric identity without Decimal context rounding.
    return tuple(text.rstrip("0").rstrip(".") if "." in text else text
                 for text in (format(low, "f"), format(high, "f")))


def _decision_regime(card):
    return (card.get("current_regime_4h") or {}).get("direction")


def _blockers(card):
    if card["market_status"] != "WATCH":
        return ()
    return tuple(sorted(set(card.get("reasons") or ()) - ROUTINE_WATCH))


def _transition_ordinal(history, extract, before, after):
    # Collapse repeated observations, and count genuine previous occurrences of
    # the same transition. A -> B -> A -> B therefore has two distinct A -> B IDs.
    count = 1
    prior = None
    for old in history:
        value = extract(old)
        if value is None:
            continue
        if prior != value and (prior, value) == (before, after):
            count += 1
        prior = value
    return count


def _events(card, history):
    episode = card.get("episode_id")
    status = card["market_status"]
    if not episode or status == "NO_SETUP":
        return []
    strategy = card.get("strategy")
    prior = history[-1] if history else {}
    events = []

    def emit(code, meaning, important, ordinal=1):
        events.append({
            "id": digest([TRANSITION_POLICY, card["symbol"], strategy, episode, code, meaning, ordinal]),
            "code": code, "symbol": card["symbol"], "episode_id": episode, "important": important,
        })

    first_watch = status == "WATCH" and not any(old["market_status"] == "WATCH" for old in history)
    first_exec = status == "EXECUTABLE" and not any(old["market_status"] == "EXECUTABLE" for old in history)
    if first_watch:
        emit("NEW_WATCH", (), False)
    if first_exec:
        emit("FIRST_EXECUTABLE", (), True)
    reasons = set(card.get("reasons") or ())
    if status == "INVALID" and prior.get("market_status") in {"WATCH", "EXECUTABLE"}:
        if reasons & MATERIAL_INVALIDATIONS:
            emit("INVALIDATION", sorted(reasons & MATERIAL_INVALIDATIONS), True)
    if prior and status in {"WATCH", "EXECUTABLE"}:
        for code, extract, important in (
            ("BLOCKER_CHANGE", _blockers, card.get("episode_state") in {"TRIGGERED", "EXECUTABLE"}),
            ("ENTRY_ZONE_CHANGE", _decision_entry, True),
            ("REGIME_CHANGE", _decision_regime, status == "EXECUTABLE"),
        ):
            before, after = extract(prior), extract(card)
            if before is not None and after is not None and before != after:
                emit(code, (before, after), important, _transition_ordinal(history, extract, before, after))
    return events


def _summary_id(tick_ms, symbol=None):
    return digest([TRANSITION_POLICY, "FOUR_HOUR_SUMMARY", tick_ms, symbol])


def delivery_selection(plan, cards, *, field_id=None, include_summary=True, aggregate_summary=False):
    """Coalesce one exact-card delivery per symbol, preserving semantic event IDs.

    When ``aggregate_summary=True`` (V4 unified 4H summary mode), per-symbol
    FOUR_HOUR_SUMMARY events are omitted here so only genuine candidate
    transitions remain on individual symbol cards while one aggregate summary
    is delivered separately for the whole configured universe.
    """
    by_symbol = {}
    for event in plan["events"]:
        if "symbol" in event:
            by_symbol.setdefault(event["symbol"], []).append(event)
    summary = (
        include_summary
        and not aggregate_summary
        and any(event["code"] == "FOUR_HOUR_SUMMARY" for event in plan["events"])
    )
    facts = {fact["card_id"] for fact in plan["facts"]}
    selected = []
    for card in cards:
        if card["card_id"] not in facts:
            continue
        symbol = card["symbol"]
        events = list(by_symbol.get(symbol, ()))
        if summary and (card["market_status"] != "INVALID" or events):
            events.append({"id": _summary_id(plan["tick_ms"], symbol), "code": "FOUR_HOUR_SUMMARY", "important": False})
        if field_id is not None and card["market_status"] == "NO_SETUP":
            events.append({"id": digest([TRANSITION_POLICY, "FIELD_DEMONSTRATION", field_id, symbol]),
                           "code": "FIELD_DEMONSTRATION", "important": False})
        if events:
            selected.append((card, events))
    return sorted(selected, key=lambda item: (not any(event["important"] for event in item[1]), item[0]["symbol"]))


def plan_scan(root, *, previous, cards, tick_ms, summary, now_ms, symbols=SYMBOLS):
    """Plan one semantic batch for one scan. Missing observations remain explicit."""
    if type(tick_ms) is not int or tick_ms <= 0 or tick_ms % 300_000 or summary != (tick_ms % SUMMARY_MS == 0):
        raise ValueError("ANALYSIS_TICK_BINDING")
    if type(now_ms) is not int or not tick_ms <= now_ms <= tick_ms + MAX_AGE_MS:
        raise ValueError("ANALYSIS_SCAN_STALE")
    if isinstance(symbols, (str, bytes)):
        raise ValueError("ANALYSIS_SYMBOLS_INVALID")
    universe = tuple(symbols)
    if (not universe or len(set(universe)) != len(universe)
            or any(type(sym) is not str or sym not in DAILY_USE_SYMBOLS for sym in universe)):
        raise ValueError("ANALYSIS_SYMBOLS_INVALID")
    by_episode = {}
    for card in previous:
        if (card.get("episode_id") and card.get("strategy_evaluated") is True and card.get("evidence") == GENUINE
                and card.get("market_status") in {"WATCH", "EXECUTABLE", "INVALID"}):
            by_episode.setdefault((card["symbol"], card["episode_id"], card.get("strategy")), []).append(card)
    facts, events = [], []
    scans = set()
    for card in cards:
        if not _fresh(card, now_ms, symbols=universe) or card["evaluation_receipt"]["bar_cutoff_venue_ms"] < tick_ms:
            continue
        symbol = card["symbol"]
        # Use the identical verified snapshot reader used for deterministic delivery.
        resolved = read_card_context(root, card, card_lane="GENUINE", symbols=universe)
        context = resolved["context"] or {}
        card_events = _events(card, by_episode.get((symbol, card.get("episode_id"), card.get("strategy")), ()))
        receipt = card["evaluation_receipt"]
        scans.add((receipt["source_scan_id"], receipt["source_publication_sha256"]))
        quote = (card.get("card_context") or {}).get("quote") or {}
        features = context.get("features") or {}
        facts.append({
            "symbol": symbol, "card_id": card["card_id"], "card_sha": digest(card), "episode_id": card.get("episode_id"),
            "state": card["market_status"], "blockers": card.get("reasons") or [],
            "as_of_ms": receipt["source_published_venue_ms"], "cutoff_ms": receipt["bar_cutoff_venue_ms"],
            "publication_sha": receipt["source_publication_sha256"],
            "context_sha": digest(context) if context else None, "source_sha": context.get("source_sha"),
            "context_status": context.get("context_status", resolved["reason"]),
            "generation": context.get("generation"),
            "quote": {k: quote.get("values", {}).get(k) for k in ("bidPrice", "askPrice")},
            "entry_zone": _entry(card), "market_regime": _regime(card, context),
            "missing_features": {key: value["reason"] or value["status"] for key, value in features.items()
                                 if value["status"] != "OK"} if features else {"all": resolved["reason"]},
            "account": "UNAVAILABLE",
        })
        events.extend(card_events)
    if len(scans) > 1 or len({item["symbol"] for item in facts}) != len(facts):
        raise ValueError("ANALYSIS_MIXED_SCAN")
    if summary and facts:
        events.append({"id": _summary_id(tick_ms), "code": "FOUR_HOUR_SUMMARY", "important": False})
    return {"tick_ms": tick_ms, "facts": facts, "events": events,
            "missing_symbols": sorted(set(universe) - {item["symbol"] for item in facts}) if summary else []}


class AnalysisQueue:
    def __init__(self, root: Path):
        self.path = root / "analysis.sqlite"
        secure_database(self.path)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=3)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            app_id = db.execute("PRAGMA application_id").fetchone()[0]
            if app_id == 0 and not db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                db.execute(f"PRAGMA application_id={APP_ID}")
                db.execute(
                    "CREATE TABLE jobs (tick INTEGER PRIMARY KEY, expires INTEGER NOT NULL, "
                    "state TEXT NOT NULL, priority INTEGER NOT NULL, summary INTEGER NOT NULL, "
                    "release_sha TEXT NOT NULL, destination TEXT NOT NULL, payload TEXT NOT NULL, "
                    "attempt_ms INTEGER, bucket TEXT, receipt TEXT)"
                )
                db.execute("CREATE TABLE events (id TEXT PRIMARY KEY, tick INTEGER NOT NULL)")
                db.execute("CREATE INDEX attempts_time ON jobs (attempt_ms)")
            elif app_id != APP_ID:
                raise ValueError("ANALYSIS_LEDGER_IDENTITY")
            self._migrate_native(db)
            return db
        except BaseException:
            db.close()
            raise

    def enqueue(self, plan, *, release_sha, destination, now_ms):
        if not DIGEST.fullmatch(release_sha) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", destination):
            raise ValueError("ANALYSIS_QUEUE_BINDING")
        tick = plan["tick_ms"]
        with closing(self.connect()) as db, db:
            existing = db.execute("SELECT state FROM jobs WHERE tick=?", (tick,)).fetchone()
            if existing:
                return "DUPLICATE_SCAN"
            self._expire(db, now_ms)
            events = [event for event in plan["events"]
                      if not db.execute("SELECT 1 FROM events WHERE id=?", (event["id"],)).fetchone()]
            summary = any(event["code"] == "FOUR_HOUR_SUMMARY" for event in events)
            if not events:
                return "SUPPRESSED_NO_DATA" if tick % SUMMARY_MS == 0 and not plan["facts"] else "SUPPRESSED_UNCHANGED"
            if db.execute("SELECT count(*) FROM jobs WHERE state='PLANNED'").fetchone()[0] >= MAX_PENDING:
                return "SUPPRESSED_QUEUE_FULL"
            symbols = {event.get("symbol") for event in events}
            facts = plan["facts"] if summary else [fact for fact in plan["facts"] if fact["symbol"] in symbols]
            payload = encode({**plan, "facts": facts, "events": events})
            if len(payload.encode()) > QUEUE_BYTES:
                return "SUPPRESSED_PAYLOAD_LIMIT"
            expires = min(tick + 600_000, min(fact["as_of_ms"] for fact in facts) + MAX_AGE_MS)
            if expires <= now_ms:
                return "SUPPRESSED_STALE"
            db.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,NULL,NULL,NULL)",
                       (tick, expires, "PLANNED", any(event["important"] for event in events), summary,
                        release_sha, destination, payload))
            db.executemany("INSERT INTO events VALUES (?,?)", ((event["id"], tick) for event in events))
        return "PLANNED"

    @staticmethod
    def _expire(db, now_ms):
        db.execute("UPDATE jobs SET state='SUPPRESSED_STALE' WHERE state='PLANNED' AND expires<=?", (now_ms,))
        db.execute("UPDATE jobs SET state='UNKNOWN_MODEL' WHERE state='MODEL_ATTEMPTED' AND attempt_ms<=?",
                   (now_ms - 120_000,))
        db.execute("UPDATE jobs SET state='UNKNOWN_DELIVERY' WHERE state='DELIVERY_ATTEMPTED' AND attempt_ms<=?",
                   (now_ms - 180_000,))
        floor = now_ms - 7 * DAY_MS
        db.execute("DELETE FROM events WHERE tick<?", (floor,))
        db.execute("DELETE FROM jobs WHERE tick<? AND tick NOT IN (SELECT tick FROM native_runs)", (floor,))

    def reserve(self, approval, now_ms):
        day = now_ms // DAY_MS * DAY_MS
        with closing(self.connect()) as db, db:
            if db.execute(
                "SELECT 1 FROM jobs WHERE attempt_ms>? LIMIT 1", (now_ms,),
            ).fetchone():
                return None, "CLOCK_REGRESSION"
            self._expire(db, now_ms)
            job = db.execute(
                "SELECT * FROM jobs WHERE state='PLANNED' AND tick<=? AND release_sha=? AND destination=? "
                "ORDER BY priority DESC, summary DESC, expires, tick LIMIT 1",
                (now_ms, approval.release_sha, approval.destination),
            ).fetchone()
            if not job:
                return None, "IDLE"
            counts = dict(db.execute(
                "SELECT bucket,count(*) FROM jobs WHERE attempt_ms>=? AND attempt_ms<? GROUP BY bucket",
                (day, day + DAY_MS),
            ).fetchall())
            summaries = counts.get("SUMMARY", 0)
            ordinary = counts.get("ORDINARY", 0)
            reserve = counts.get("IMPORTANT", 0)
            room = SUMMARY_SLOTS - summaries
            if job["summary"]:
                bucket = "SUMMARY" if room > 0 and ordinary + summaries < SOFT else None
            elif ordinary + summaries < SOFT - room:
                bucket = "ORDINARY"
            elif job["priority"] and reserve < HARD - SOFT:
                bucket = "IMPORTANT"
            else:
                bucket = None
            if bucket is None or ordinary + summaries + reserve >= HARD:
                db.execute("UPDATE jobs SET state='SUPPRESSED_BUDGET' WHERE tick=?", (job["tick"],))
                return None, "SUPPRESSED_BUDGET"
            db.execute("UPDATE jobs SET state='MODEL_ATTEMPTED',attempt_ms=?,bucket=? WHERE tick=?",
                       (now_ms, bucket, job["tick"]))
            return dict(job), "MODEL_ATTEMPTED"

    def finish(self, tick, before, after, receipt=None):
        with closing(self.connect()) as db, db:
            return db.execute("UPDATE jobs SET state=?,receipt=? WHERE tick=? AND state=?",
                              (after, encode(receipt) if receipt is not None else None, tick, before)).rowcount == 1


    @staticmethod
    def _migrate_native(db):
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == LEDGER_VERSION:
            return
        if version not in (0, 1):
            raise ValueError("ANALYSIS_LEDGER_VERSION")
        # connect() owns BEGIN IMMEDIATE. Use individual statements so the
        # schema, triggers and version advance commit together.
        db.execute(
            "CREATE TABLE native_runs (tick INTEGER PRIMARY KEY, attempt_ms INTEGER NOT NULL, mono_ms INTEGER NOT NULL,"
            "boot TEXT NOT NULL, deadline_ms INTEGER NOT NULL, expires INTEGER NOT NULL, bucket TEXT NOT NULL,"
            "phase TEXT NOT NULL, run_id TEXT UNIQUE, stop_claimed INTEGER NOT NULL DEFAULT 0,"
            "idempotency_key TEXT NOT NULL UNIQUE, request_sha TEXT NOT NULL, release_sha TEXT NOT NULL,"
            "destination TEXT NOT NULL, approval_sha TEXT NOT NULL, observation TEXT NOT NULL, receipt TEXT)"
        )
        db.execute("CREATE INDEX native_day ON native_runs(attempt_ms)")
        db.execute("CREATE TABLE native_clock (id INTEGER PRIMARY KEY CHECK(id=1), wall INTEGER, mono INTEGER, boot TEXT)")
        db.execute(
            "CREATE TABLE analysis_artifacts (id TEXT PRIMARY KEY, tick INTEGER NOT NULL UNIQUE, "
            "created_ms INTEGER NOT NULL, destination TEXT NOT NULL, payload TEXT NOT NULL, payload_sha TEXT NOT NULL)"
        )
        db.execute(
            "CREATE TABLE analysis_card_refs (card_id TEXT NOT NULL, analysis_id TEXT NOT NULL "
            "REFERENCES analysis_artifacts(id), PRIMARY KEY(card_id,analysis_id))"
        )
        for table in ("analysis_artifacts", "analysis_card_refs"):
            for operation in ("UPDATE", "DELETE"):
                db.execute(f"CREATE TRIGGER no_{operation.lower()}_{table} BEFORE {operation} ON {table} "
                           "BEGIN SELECT RAISE(ABORT,'ANALYSIS_ARTIFACT_IMMUTABLE'); END")
        db.execute(f"PRAGMA user_version={LEDGER_VERSION}")

    @staticmethod
    def _native_clock(db, wall, mono, boot):
        if type(wall) is not int or wall <= 0 or type(mono) is not int or mono < 0 or not re.fullmatch(
            r"[A-Za-z0-9-]{1,64}", boot
        ):
            raise ValueError("ANALYSIS_CLOCK_INVALID")
        last = db.execute("SELECT wall,mono,boot FROM native_clock WHERE id=1").fetchone()
        if last is not None:
            same_boot = last["boot"] == boot
            if wall < last["wall"] or same_boot and (
                mono < last["mono"] or abs((wall - last["wall"]) - (mono - last["mono"])) > 2500
            ):
                return False
        db.execute("INSERT INTO native_clock VALUES (1,?,?,?) ON CONFLICT(id) "
                   "DO UPDATE SET wall=excluded.wall,mono=excluded.mono,boot=excluded.boot", (wall, mono, boot))
        return True

    def reserve_native(self, approval, wall, mono, boot):
        """Reserve one prospective native run. These counters are not physical provider debits."""
        if not approval.active(wall):
            return None, "SUPPRESSED_AUTHORIZATION"
        day = wall // DAY_MS * DAY_MS
        with closing(self.connect()) as db, db:
            if not self._native_clock(db, wall, mono, boot):
                return None, "CLOCK_REGRESSION"
            if db.execute("SELECT 1 FROM native_runs WHERE phase IN ('INTENT','ADMISSION_UNKNOWN','ADMITTED')").fetchone():
                return None, "NATIVE_SLOT_OCCUPIED"
            self._expire(db, wall)
            job = db.execute(
                "SELECT * FROM jobs WHERE state='PLANNED' AND tick<=? AND release_sha=? AND destination=? "
                "ORDER BY priority DESC, summary DESC, expires, tick LIMIT 1",
                (wall, approval.release_sha, approval.destination),
            ).fetchone()
            if job is None:
                return None, "IDLE"
            counts = dict(db.execute(
                "SELECT bucket,count(*) FROM native_runs WHERE attempt_ms>=? AND attempt_ms<? GROUP BY bucket",
                (day, day + DAY_MS),
            ).fetchall())
            ordinary, summaries, reserve = (counts.get(name, 0) for name in ("ORDINARY", "SUMMARY", "IMPORTANT"))
            if job["summary"]:
                bucket = "SUMMARY" if summaries < SUMMARY_SLOTS and ordinary + summaries < NATIVE_SOFT else None
            elif ordinary < NATIVE_SOFT - SUMMARY_SLOTS:
                bucket = "ORDINARY"
            elif job["priority"] and reserve < NATIVE_HARD - NATIVE_SOFT:
                bucket = "IMPORTANT"
            else:
                bucket = None
            tick = job["tick"]
            if bucket is None or sum(counts.values()) >= NATIVE_HARD:
                db.execute("UPDATE jobs SET state='NATIVE_RUN_BUDGET' WHERE tick=?", (tick,))
                return None, "NATIVE_RUN_BUDGET"
            try:
                observed = observation(json_body(job["payload"].encode()))
                request = make_request(observation=observed, vocabulary=VOCABULARY, provider=approval.provider,
                                       model=approval.model, request_scope=[approval.release_sha, approval.destination, tick])
            except (KeyError, TypeError, ValueError):
                db.execute("UPDATE jobs SET state='NATIVE_PLAN_INVALID' WHERE tick=?", (tick,))
                return None, "NATIVE_PLAN_INVALID"
            db.execute(
                "INSERT INTO native_runs(tick,attempt_ms,mono_ms,boot,deadline_ms,expires,bucket,phase,"
                "idempotency_key,request_sha,release_sha,destination,approval_sha,observation) "
                "VALUES (?,?,?,?,?,?,?,'INTENT',?,?,?,?,?,?)",
                (tick, wall, mono, boot, mono + 90_000, job["expires"], bucket, request.key, request.fingerprint,
                 approval.release_sha, approval.destination, _approval_sha(approval), encode(observed)),
            )
            db.execute("UPDATE jobs SET state='NATIVE_RESERVED' WHERE tick=?", (tick,))
            return (tick, request), "NATIVE_RESERVED"

    def native_admission(self, tick, run_id):
        if run_id is not None and not RUN_ID.fullmatch(run_id):
            raise ValueError("NATIVE_RUN_ID")
        with closing(self.connect()) as db, db:
            if run_id is not None and db.execute(
                "SELECT 1 FROM native_runs WHERE run_id=? AND tick<>?", (run_id, tick),
            ).fetchone():
                run_id = None
            phase = "ADMITTED" if run_id else "ADMISSION_UNKNOWN"
            changed = db.execute(
                "UPDATE native_runs SET phase=?,run_id=? WHERE tick=? AND phase='INTENT'",
                (phase, run_id, tick),
            ).rowcount
            return phase if changed else "NATIVE_SLOT_OCCUPIED"

    def native_active(self):
        with closing(self.connect()) as db, db:
            row = db.execute(
                "SELECT * FROM native_runs WHERE phase IN ('INTENT','ADMISSION_UNKNOWN','ADMITTED') ORDER BY tick LIMIT 1"
            ).fetchone()
            return dict(row) if row else None

    def native_status_observed(self, run, state, physical_id):
        """Retain bounded status-observed session tips without asserting ancestry."""
        with closing(self.connect()) as db, db:
            row = db.execute("SELECT receipt FROM native_runs WHERE tick=? AND run_id=? AND phase='ADMITTED'",
                             (run["tick"], run["run_id"])).fetchone()
            if row is None:
                return []
            receipt = json_body(row["receipt"].encode()) if row["receipt"] else {}
            tips = receipt.get("status_observed_session_ids", [])
            if physical_id is not None and (not tips or tips[-1] != physical_id) and len(tips) < 8:
                tips.append(physical_id)
            db.execute("UPDATE native_runs SET receipt=? WHERE tick=?",
                       (encode({"last_observed_state": state, "status_observed_session_ids": tips}), run["tick"]))
            return tips

    def native_stop_needed(self, run, wall, mono, boot, *, urgent=False):
        with closing(self.connect()) as db, db:
            verified_clock = self._native_clock(db, wall, mono, boot)
            if not (urgent or not verified_clock or run["boot"] != boot or mono >= run["deadline_ms"]):
                return False
            return db.execute(
                "UPDATE native_runs SET stop_claimed=1 WHERE tick=? AND run_id=? AND phase='ADMITTED' AND stop_claimed=0",
                (run["tick"], run["run_id"]),
            ).rowcount == 1

    def native_terminal(self, run, state, receipt, artifact=None):
        with closing(self.connect()) as db, db:
            if db.execute(
                "UPDATE native_runs SET phase=?,receipt=? WHERE tick=? AND run_id=? AND phase='ADMITTED'",
                (state, encode(receipt), run["tick"], run["run_id"]),
            ).rowcount != 1:
                return False
            if artifact is not None:
                payload = encode(artifact)
                db.execute("INSERT INTO analysis_artifacts VALUES (?,?,?,?,?,?)",
                           (artifact["analysis_id"], run["tick"], artifact["created_ms"], run["destination"],
                            payload, sha256(payload.encode()).hexdigest()))
                db.executemany(
                    "INSERT INTO analysis_card_refs VALUES (?,?)",
                    ((fact["card_id"], artifact["analysis_id"]) for fact in artifact["observation"]["facts"]),
                )
            db.execute("UPDATE jobs SET state=? WHERE tick=?", (state, run["tick"]))
        return True


def enqueue_scan(root, *, release_sha, destination, now_ms, plan=None, **scan):
    if plan is None:
        plan = plan_scan(root, now_ms=now_ms, **scan)
    tick_ms = plan["tick_ms"]
    summary = tick_ms % SUMMARY_MS == 0
    if not plan["events"]:
        return "SUPPRESSED_NO_DATA" if summary and not plan["facts"] else "SUPPRESSED_UNCHANGED"
    return AnalysisQueue(root).enqueue(plan, release_sha=release_sha, destination=destination, now_ms=now_ms)


@dataclass(frozen=True)
class AnalysisApproval:
    provider: str
    model: str
    destination: str
    release_sha: str
    valid_from_ms: int
    valid_until_ms: int
    delivery_allowed: bool
    revoked: bool = False
    model_allowed: bool = True
    feishu_config_sha: str | None = None

    def active(self, now_ms):
        return self.revoked is False and self.model_allowed is True and self.valid_from_ms <= now_ms < self.valid_until_ms


@dataclass(frozen=True)
class FakeAnalysisAdapter:
    """Fixture adapter. No subprocess, provider endpoint, or tools."""
    provider: str
    model: str
    request: object
    name = "FAKE_PROVIDER_ADAPTER"


def consume(queue, *, approve, adapter, deliver, clock_ms=None):
    """Reserve at most one provider attempt with no retries or free-text model output."""
    import json

    if adapter is None:
        return "PROVIDER_ADAPTER_UNVERIFIED"
    clock_ms = clock_ms or (lambda: time.time_ns() // 1_000_000)
    approval = approve()
    now_ms = clock_ms()
    if not approval.active(now_ms) or (adapter.provider, adapter.model) != (approval.provider, approval.model):
        return "SUPPRESSED_AUTHORIZATION"
    job, state = queue.reserve(approval, now_ms)
    if job is None:
        return state
    tick = job["tick"]
    before = "MODEL_ATTEMPTED"
    plan = json.loads(job["payload"])
    try:
        if approve() != approval or not approval.active(clock_ms()) or clock_ms() >= job["expires"]:
            state = "SUPPRESSED_AUTHORIZATION_OR_STALE"
        else:
            response = adapter.request(
                plan, allowed_labels=LABELS, instruction=RULES, **LIMITS,
            )
            if (type(response) is not dict or set(response) != {"labels", "usage"}
                    or type(response["labels"]) is not list or len(response["labels"]) > len(LABELS)
                    or any(type(label) is not str or label not in LABELS for label in response["labels"])
                    or response["usage"] is not None and (
                        type(response["usage"]) is not dict or set(response["usage"]) != {"input_tokens", "output_tokens"}
                        or any(type(count) is not int or count < 0 for count in response["usage"].values())
                    )):
                raise ValueError("ANALYSIS_RESPONSE_INVALID")
            state = "MODEL_COMPLETED"
    except (OSError, ValueError, TypeError, RuntimeError):
        state = "MODEL_FAILED"
    if state != "MODEL_COMPLETED":
        queue.finish(tick, before, state)
        return state
    advisory = {"observed_facts": plan["facts"], "missing_symbols": plan["missing_symbols"],
                "interpretation_labels": response["labels"], "event_ids": [event["id"] for event in plan["events"]],
                "provider": approval.provider, "model": approval.model, "adapter": adapter.name,
                "usage": response["usage"], "policy": POLICY, "trade_execution": "DISABLED"}
    if (approve() != approval or not approval.active(clock_ms()) or not approval.delivery_allowed
            or clock_ms() >= job["expires"]):
        queue.finish(tick, before, "SUPPRESSED_DELIVERY_AUTHORIZATION_OR_STALE", advisory)
        return "SUPPRESSED_DELIVERY_AUTHORIZATION_OR_STALE"
    if not queue.finish(tick, before, "DELIVERY_ATTEMPTED", advisory):
        return "UNKNOWN_MODEL"
    try:
        state = deliver(advisory, destination=approval.destination, logical_id=digest([POLICY, tick, approval.release_sha]))
        state = state if state in {"COMPLETED", "FAILED", "UNKNOWN_DELIVERY"} else "UNKNOWN_DELIVERY"
    except (OSError, ValueError, TypeError, RuntimeError):
        state = "UNKNOWN_DELIVERY"
    queue.finish(tick, "DELIVERY_ATTEMPTED", state, advisory)
    return state


def _approval_sha(approval):
    return digest(asdict(approval))


def drive_native_once(queue, *, approve, client, wall_ms, mono_ms, boot):
    """Advance one offline-testable run. Production deliberately has no caller.

    Unknown POST admission cannot be resolved with this profile/credential
    contract. A restart polls only a previously recorded exact run ID.
    """
    approval = approve()
    active = queue.native_active()
    if active is None:
        reserved, state = queue.reserve_native(approval, wall_ms, mono_ms, boot)
        if reserved is None:
            return {"state": state}
        tick, request = reserved
        if approve() != approval:
            return {"state": queue.native_admission(tick, None)}
        try:
            run_id = client.start(request, deadline=time.monotonic() + 3)
        except (ValueError, OSError):
            run_id = None
        return {"state": queue.native_admission(tick, run_id)}
    if active["phase"] in {"INTENT", "ADMISSION_UNKNOWN"}:
        return {"state": "ADMISSION_UNKNOWN"}
    if _approval_sha(approval) != active["approval_sha"]:
        return {"state": "NATIVE_SCOPE_CHANGED_SLOT_HELD"}

    run_id = active["run_id"]
    try:
        status = client.status(run_id, deadline=time.monotonic() + 3)
    except (ValueError, OSError):
        status = {"status": "unknown"}
    native_state = status["status"]
    telemetry = normalized_telemetry(status)
    tips = queue.native_status_observed(active, native_state, telemetry["physical_session_id"])
    if native_state not in TERMINAL:
        urgent = native_state == "waiting_for_approval" or not approval.active(wall_ms) or wall_ms >= active["expires"]
        if queue.native_stop_needed(active, wall_ms, mono_ms, boot, urgent=urgent):
            try:
                state = client.stop(run_id, deadline=time.monotonic() + 3)
            except (ValueError, OSError):
                state = "STOP_EFFECT_UNKNOWN"
            return {"state": state}
        return {"state": native_state.upper()}

    elapsed = mono_ms - active["mono_ms"] if active["boot"] == boot else None
    receipt = {"native_state": native_state, "telemetry": telemetry,
               "status_observed_session_ids": tips, "session_ancestry": None,
               "local_observed_elapsed_ms": elapsed if elapsed is not None and elapsed >= 0 else None}
    state, artifact = native_state.upper(), None
    if native_state == "completed":
        if (telemetry["provider"], telemetry["model"]) != (approval.provider, approval.model):
            state = "COMPLETED_RUNTIME_UNVERIFIED"
        else:
            try:
                artifact = make_artifact(
                    observation_data=json_body(active["observation"].encode()),
                    interpretation=parse_interpretation(status.get("output")),
                    telemetry=telemetry, release_sha=active["release_sha"], request_sha=active["request_sha"],
                    run_id=run_id, tick=active["tick"], created_ms=wall_ms, expires_ms=active["expires"],
                )
                state = "CARD_B_PERSISTED"
            except (ValueError, TypeError, KeyError):
                state = "COMPLETED_OUTPUT_REJECTED"
    if not queue.native_terminal(active, state, receipt, artifact):
        return {"state": "NATIVE_STATE_CHANGED"}
    return {"state": state} | ({"analysis_id": artifact["analysis_id"]} if artifact else {})
