"""Local deterministic samples, causal completion, and separate actual trades."""

import re
import sqlite3
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import astuple, dataclass
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path

from quant_transport.budget import secure_database
from quant_transport.routes import INTERVALS, is_symbol
from quant_transport.sqlite_util import open_rw_sqlite

from .certified_oi import PROVENANCE, matched_oi
from .collection_planner import completed_end
from .model import STRATEGY, digest
from .monitoring_contracts import utc_milliseconds, utc_timestamp
from .oi_publication import OiPublicationReference
from .regime_router import SHADOW_STRATEGY_IDS, SQUEEZE_OI_SHADOW_V1
from .review_storage import review_db
from .shadow_strategies import SHADOW_SIGNAL_REASON, SQUEEZE_OI_SPEC
from .strategy_contracts import canonical_sha256
from .strategy_journal_v2 import (
    TERMINAL_COMPLETED_CYCLE_STATUSES,
    CycleReceiptReaderV2,
    StrategyJournalV2Reader,
)

_APP_ID = 0x51573253
_SHA = re.compile(r"[0-9a-f]{64}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,128}")
_NUMBER = re.compile(r"-?[0-9]{1,36}(?:\.[0-9]{1,24})?")
SIGNALS = "prospective_signals_and_outcomes"
TRADES = "actual_trades_reconciliation"
SIGNAL_FIELDS = ["sample_id", "symbol", "tick_utc", "source_card_id", "source_publication_sha256", "strategy_id", "market_status", "direction", "entry_price", "invalidation_price", "target_price", "fee_bps", "expiry_utc", "created_utc", "eligibility_reason"]
OUTCOME_FIELDS = ["outcome_status", "completed_utc", "mfe_bps", "mae_bps", "hypothetical_net_return_bps", "outcome_basis"]
TRADE_FIELDS = ["trade_id", "linked_sample_id", "symbol", "side", "entry_utc", "exit_utc", "realized_net_pnl_usdt", "source", "notes_redacted"]
_DDL = (
    f"""CREATE TABLE {SIGNALS} (
        sample_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, tick_utc TEXT NOT NULL, source_card_id TEXT NOT NULL,
        source_publication_sha256 TEXT NOT NULL, strategy_id TEXT NOT NULL, market_status TEXT NOT NULL,
        direction TEXT NOT NULL, entry_price TEXT, invalidation_price TEXT, target_price TEXT, fee_bps TEXT,
        expiry_utc TEXT NOT NULL, created_utc TEXT NOT NULL, eligibility_reason TEXT NOT NULL,
        outcome_status TEXT NOT NULL DEFAULT 'PENDING'
            CHECK(outcome_status IN ('PENDING','COMPLETED','EXPIRED','AMBIGUOUS')),
        completed_utc TEXT, mfe_bps TEXT, mae_bps TEXT, hypothetical_net_return_bps TEXT, outcome_basis TEXT
    ) WITHOUT ROWID""",
    f"""CREATE TABLE {TRADES} (
        trade_id TEXT PRIMARY KEY, linked_sample_id TEXT REFERENCES {SIGNALS}(sample_id),
        symbol TEXT NOT NULL, side TEXT NOT NULL, entry_utc TEXT NOT NULL, exit_utc TEXT NOT NULL,
        realized_net_pnl_usdt TEXT NOT NULL, source TEXT NOT NULL, notes_redacted TEXT
    ) WITHOUT ROWID""",
    f"""CREATE TRIGGER immutable_signal BEFORE UPDATE OF {','.join(SIGNAL_FIELDS)} ON {SIGNALS}
        BEGIN SELECT RAISE(ABORT,'IMMUTABLE_SIGNAL'); END""",
    f"""CREATE TRIGGER complete_once BEFORE UPDATE OF {','.join(OUTCOME_FIELDS)} ON {SIGNALS}
        WHEN OLD.outcome_status <> 'PENDING' OR NEW.outcome_status = 'PENDING'
        BEGIN SELECT RAISE(ABORT,'OUTCOME_ALREADY_TERMINAL'); END""",
    f"""CREATE TRIGGER retain_signal BEFORE DELETE ON {SIGNALS}
        BEGIN SELECT RAISE(ABORT,'IMMUTABLE_SIGNAL'); END""",
)

_OI_TABLE = "squeeze_oi_provenance"
_OI_FIELDS = ["sample_id", "receipt_path", "cycle_id", "receipt_sha256", "series_sha256", "policy_sha256"]
_OI_DDL = (
    f"""CREATE TABLE {_OI_TABLE} (
        sample_id TEXT PRIMARY KEY REFERENCES {SIGNALS}(sample_id), receipt_path TEXT NOT NULL,
        cycle_id TEXT NOT NULL, receipt_sha256 TEXT NOT NULL, series_sha256 TEXT NOT NULL,
        policy_sha256 TEXT NOT NULL
    ) WITHOUT ROWID""",
    f"""CREATE TRIGGER immutable_squeeze_provenance BEFORE UPDATE ON {_OI_TABLE}
        BEGIN SELECT RAISE(ABORT,'IMMUTABLE_SQUEEZE_PROVENANCE'); END""",
    f"""CREATE TRIGGER retain_squeeze_provenance BEFORE DELETE ON {_OI_TABLE}
        BEGIN SELECT RAISE(ABORT,'IMMUTABLE_SQUEEZE_PROVENANCE'); END""",
)


def _has_provenance_table(db):
    return db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (_OI_TABLE,)).fetchone() is not None


def _check(condition, code):
    if not condition:
        raise ValueError(code)


def _matches(value, pattern):
    return type(value) is str and pattern.fullmatch(value) is not None


def _amount(value, *, optional=False, positive=False):
    if value is None and optional:
        return None
    _check(_matches(value, _NUMBER), "SCORECARD_NUMBER")
    number = Decimal(value)
    _check(not positive or number > 0, "SCORECARD_NUMBER")
    return number


@dataclass(frozen=True, slots=True)
class ProspectiveSignal:
    sample_id: str
    symbol: str
    tick_utc: str
    source_card_id: str
    source_publication_sha256: str
    strategy_id: str
    market_status: str
    direction: str
    entry_price: str | None
    invalidation_price: str | None
    target_price: str | None
    fee_bps: str | None
    expiry_utc: str
    created_utc: str
    eligibility_reason: str

    def __post_init__(self):
        _check(all(_matches(value, _SHA) for value in (
            self.sample_id, self.source_card_id, self.source_publication_sha256,
        )) and is_symbol(self.symbol) and _matches(self.strategy_id, _TOKEN)
            and _matches(self.eligibility_reason, _TOKEN), "SCORECARD_SIGNAL_IDENTITY")
        _check(self.market_status in ("WATCH", "EXECUTABLE") and self.direction in ("LONG", "SHORT")
               and utc_milliseconds(self.tick_utc) <= utc_milliseconds(self.created_utc)
               < utc_milliseconds(self.expiry_utc), "SCORECARD_SIGNAL_FIELDS")
        prices = tuple(_amount(price, optional=self.market_status == "WATCH", positive=True)
                       for price in (self.entry_price, self.invalidation_price, self.target_price))
        fee = _amount(self.fee_bps, optional=self.market_status == "WATCH")
        _check(fee is None or fee >= 0, "SCORECARD_FEE")
        if self.strategy_id in SHADOW_STRATEGY_IDS:
            _check(self.eligibility_reason == SHADOW_SIGNAL_REASON and self.market_status == "WATCH"
                   and prices[0] is not None and prices[2] is fee is None,
                   "SCORECARD_SHADOW_SIGNAL_FIELDS")
        if self.market_status == "EXECUTABLE":
            entry, invalidation, target = prices
            _check(invalidation < entry < target if self.direction == "LONG" else target < entry < invalidation,
                   "SCORECARD_LEVEL_ORDER")

    @classmethod
    def from_card(cls, card, tick_ms):
        if card.get("strategy_evaluated") is not True or card.get("market_status") not in ("WATCH", "EXECUTABLE"):
            return None
        receipt = card.get("evaluation_receipt") or {}
        episode = card.get("episode") or {}
        expiry = episode.get("expires_at_ms")
        if (type(expiry) is not int or expiry <= card["evaluated_ms"]
                or episode.get("direction") not in ("LONG", "SHORT")
                or type(receipt.get("bar_cutoff_venue_ms")) is not int
                or completed_end("5m", receipt["bar_cutoff_venue_ms"]) != tick_ms):
            return None
        plan = card.get("plan") or {}
        tp1 = next((target.get("price") for target in plan.get("targets", ()) if target.get("label") == "TP1"), None)
        fee = plan.get("fee_rate_each_side")
        try:
            fee_bps = format(Decimal(fee) * 10_000, "f") if fee is not None else None
        except (InvalidOperation, TypeError):
            raise ValueError("SCORECARD_FEE") from None
        return cls(
            digest([card["card_id"], receipt["source_publication_sha256"], tick_ms]),
            card["symbol"], utc_timestamp(tick_ms), card["card_id"], receipt["source_publication_sha256"],
            card["strategy"], card["market_status"], episode["direction"], plan.get("entry_fill"),
            plan.get("hard_stop"), tp1, fee_bps, utc_timestamp(expiry), utc_timestamp(card["evaluated_ms"]),
            "MARKET_PLAN_EXECUTABLE" if card["market_status"] == "EXECUTABLE" else "DETERMINISTIC_WATCH",
        )


@dataclass(frozen=True, slots=True)
class CausalOutcome:
    outcome_status: str
    completed_utc: str
    mfe_bps: str | None
    mae_bps: str | None
    hypothetical_net_return_bps: str | None
    outcome_basis: str

    def __post_init__(self):
        utc_milliseconds(self.completed_utc)
        mfe, mae, net = (_amount(value, optional=True) for value in (
            self.mfe_bps, self.mae_bps, self.hypothetical_net_return_bps,
        ))
        _check((mfe is None) == (mae is None) and (mfe is None or mfe >= 0 >= mae), "SCORECARD_EXCURSION")
        factors = {
            "MFE_MAE_OBSERVATION": ("COMPLETED", mfe is not None and net is None),
            "HYPOTHETICAL_CAUSAL_NET_OF_COST": ("COMPLETED", net is not None),
            "EXPIRY_WITHOUT_CAUSAL_EXIT": ("EXPIRED", net is None),
            "AMBIGUOUS_CAUSAL_PATH": ("AMBIGUOUS", net is None),
        }
        status, valid = factors.get(self.outcome_basis, (None, False))
        _check(self.outcome_status == status and valid, "SCORECARD_OUTCOME_BASIS")


@dataclass(frozen=True, slots=True)
class ActualTrade:
    trade_id: str
    linked_sample_id: str | None
    symbol: str
    side: str
    entry_utc: str
    exit_utc: str
    realized_net_pnl_usdt: str
    source: str
    notes_redacted: str | None = None

    def __post_init__(self):
        _check(_matches(self.trade_id, _TOKEN) and is_symbol(self.symbol) and self.side in ("LONG", "SHORT")
               and (self.linked_sample_id is None or _matches(self.linked_sample_id, _SHA))
               and self.source in ("HUMAN_LOGGED", "LAYER2_RECONCILED"), "SCORECARD_TRADE_FIELDS")
        _check(utc_milliseconds(self.exit_utc) >= utc_milliseconds(self.entry_utc), "SCORECARD_TRADE_CLOCK")
        _amount(self.realized_net_pnl_usdt)
        notes = self.notes_redacted
        _check(notes is None or (type(notes) is str and len(notes) <= 512 and notes.isprintable()),
               "SCORECARD_NOTES_REDACTED")


def _shadow_signal(receipt, outcome):
    boundary = receipt["boundary_identity"]
    card_id = outcome["card_id"]
    _check(_matches(card_id, _SHA) and card_id not in receipt["production_card_ids_deduped"],
           "SCORECARD_SHADOW_RECEIPT")
    card = StrategyJournalV2Reader(Path(outcome["journal_path"])).card(card_id)
    _check(card is not None
           and (card["strategy_id"], card["spec_sha256"], card["symbol"]) ==
           (outcome["strategy_id"], outcome["spec_sha256"], outcome["symbol"])
           and card["journal_lane"] == "SHADOW"
           and card["observation_mode"] == "SHADOW_OBSERVATION"
           and card["governance_ceiling"] == "SHADOW_ONLY"
           and any(
               (slot["strategy_id"], slot["strategy_version"], slot["spec_sha256"], slot["code_sha256"])
               == (card["strategy_id"], card["strategy_version"], card["spec_sha256"], card["code_sha256"])
               and card["symbol"] in slot["symbols"]
               for slot in boundary["shadow_identities"]
           )
           and card["market_status"] == "WATCH"
           and card["reasons"] == [SHADOW_SIGNAL_REASON]
           and card["evaluated_ms"] == boundary["cycle_ms"]
           and card["bar_cutoff_ms"] == boundary["bar_cutoff_ms"]
           and card["generation_id"] == boundary["generation_id"]
           and card["evidence_sha256"] == boundary["source_publication_sha256"],
           "SCORECARD_SHADOW_CARD")
    if card["strategy_id"] == SQUEEZE_OI_SHADOW_V1:
        _check(outcome.get("card_sha256") == canonical_sha256(card), PROVENANCE)
    signal = card["diagnostics"]["shadow_signal"]
    trigger = signal["trigger_close_ms"]
    _check(type(trigger) is int and trigger == completed_end("5m", card["bar_cutoff_ms"])
           and 0 <= card["evaluated_ms"] - trigger < INTERVALS["5m"]
           and signal["expiry_ms"] == trigger + INTERVALS["4h"],
           "SCORECARD_SHADOW_SIGNAL_CLOCK")
    return card, ProspectiveSignal(
        digest([card_id, card["evidence_sha256"], trigger]),
        card["symbol"], utc_timestamp(trigger), card_id, card["evidence_sha256"],
        card["strategy_id"], "WATCH", signal["direction"], signal["reference_price"],
        signal["invalidation_price"], None, None, utc_timestamp(signal["expiry_ms"]),
        utc_timestamp(card["evaluated_ms"]), SHADOW_SIGNAL_REASON,
    )


def _squeeze_proof(receipt_path, receipt, card, sample, *, oi_policy, oi_evidence):
    _check(oi_policy is not None and oi_evidence is not None, PROVENANCE)
    boundary = receipt["boundary_identity"]
    diagnostics = card["diagnostics"]
    sealed = diagnostics.get("oi_provenance")
    _check(type(sealed) is dict and type(sealed.get("source_scan_id")) is int
           and card["spec_sha256"] == SQUEEZE_OI_SPEC.spec_sha256
           and card["code_sha256"] == SQUEEZE_OI_SPEC.code_sha256, PROVENANCE)
    origin = boundary["source_origin"]
    scan = sealed["source_scan_id"]
    trigger = diagnostics["shadow_signal"]["trigger_close_ms"]
    ref = OiPublicationReference(Path(oi_evidence), scan, sample.source_publication_sha256, oi_policy)
    series_sha, points, published, market = ref.verify(
        symbol=sample.symbol, origin=origin, lane=boundary["evidence_lane"], trigger_ms=trigger,
        cutoff_ms=boundary["bar_cutoff_ms"], cycle_ms=boundary["cycle_ms"],
        publication_sha256=boundary["source_publication_sha256"],
    )
    delta, refs = matched_oi(sample.symbol, points, market.bars["5m"],
                             trigger_ms=trigger, cycle_ms=boundary["cycle_ms"], direction=sample.direction)
    trigger_bar = market.bars["4h"][-1]
    _check(sealed == {"series_sha256": series_sha, "policy_sha256": oi_policy.sha256, "source_scan_id": scan,
                      "publication_exposure_ms": published.exposure_ms, "exposure_sha256": published.exposure_sha256,
                      "price_bars": refs}
           and trigger_bar.end_ms == trigger and trigger_bar.close == Decimal(sample.entry_price)
           and delta is not None and delta == _amount(diagnostics["shadow_signal"]["oi_delta_base"]),
           PROVENANCE)
    return (sample.sample_id, str(Path(receipt_path).absolute()), receipt["cycle_id"], receipt["sha256"],
            series_sha, oi_policy.sha256)


def _verify_comparison_squeeze(db, sample_id, *, oi_policy, oi_evidence, receipt_path):
    if receipt_path is None or oi_policy is None or oi_evidence is None or not _has_provenance_table(db):
        return False
    proof = db.execute(f"SELECT {','.join(_OI_FIELDS)} FROM {_OI_TABLE} WHERE sample_id=?", (sample_id,)).fetchone()
    if proof is None or proof["receipt_path"] != str(Path(receipt_path).absolute()):
        return False
    try:
        receipt = CycleReceiptReaderV2(receipt_path).latest_for_cycle(proof["cycle_id"])
        _check(receipt is not None and receipt["sha256"] == proof["receipt_sha256"]
               and receipt["status"] in TERMINAL_COMPLETED_CYCLE_STATUSES
               and not receipt["publication_suppressed"], PROVENANCE)
        row = db.execute(f"SELECT {','.join(SIGNAL_FIELDS)} FROM {SIGNALS} WHERE sample_id=?", (sample_id,)).fetchone()
        matches = [outcome for outcome in receipt["shadow_outcomes"]
                   if outcome["strategy_id"] == SQUEEZE_OI_SHADOW_V1 and outcome["card_id"] == row["source_card_id"]
                   and outcome["status"] == "WATCH" and outcome["reason"] == SHADOW_SIGNAL_REASON]
        _check(len(matches) == 1, PROVENANCE)
        card, sample = _shadow_signal(receipt, matches[0])
        return tuple(row) == astuple(sample) and tuple(proof) == _squeeze_proof(
            receipt_path, receipt, card, sample, oi_policy=oi_policy, oi_evidence=oi_evidence,
        )
    except (ValueError, TypeError, KeyError, IndexError, sqlite3.Error, OSError):
        return False


class ProspectiveScorecard:
    def __init__(self, path: Path):
        self.path = Path(path).absolute()
        secure_database(self.path)

    @contextmanager
    def _write(self):
        with open_rw_sqlite(
            self.path,
            mode="rw",
            timeout=3,
            synchronous="FULL",
            foreign_keys=True,
            require_delete_journal=True,
            begin="IMMEDIATE",
            error_cls=ValueError,
            error_code="SCORECARD_JOURNAL",
        ) as db:
            identity = db.execute("PRAGMA application_id").fetchone()[0]
            if identity == 0 and db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone() is None:
                for statement in _DDL:
                    db.execute(statement)
                db.execute(f"PRAGMA application_id={_APP_ID}")
            else:
                _check(identity == _APP_ID, "SCORECARD_IDENTITY")
            yield db

    @staticmethod
    def _insert(db, table, fields, values):
        columns = ",".join(fields)
        bindings = ",".join("?" for _ in values)
        inserted = db.execute(
            f"INSERT INTO {table} ({columns}) VALUES ({bindings}) ON CONFLICT({fields[0]}) DO NOTHING", values,
        ).rowcount
        if not inserted:
            row = db.execute(f"SELECT {columns} FROM {table} WHERE {fields[0]}=?", (values[0],)).fetchone()
            _check(row == values, "SCORECARD_IDENTITY_CONFLICT")
        return bool(inserted)

    def capture(self, signals):
        with self._write() as db:
            count = 0
            for signal in signals:
                _check(type(signal) is ProspectiveSignal, "SCORECARD_SIGNAL_FIELDS")
                _check(signal.strategy_id != SQUEEZE_OI_SHADOW_V1, PROVENANCE)
                count += self._insert(db, SIGNALS, SIGNAL_FIELDS, astuple(signal))
            return count

    def capture_cards(self, cards, *, tick_ms):
        signals = tuple(signal for card in cards if (signal := ProspectiveSignal.from_card(card, tick_ms)) is not None)
        return self.capture(signals)

    def capture_shadow_cycle(self, receipt_path: Path, *, cycle_id: str, oi_policy=None, oi_evidence=None) -> int:
        """Capture immutable observations from a verified completed S9 cycle."""
        receipt = CycleReceiptReaderV2(receipt_path).latest_for_cycle(cycle_id)
        if (receipt is None or receipt["status"] not in TERMINAL_COMPLETED_CYCLE_STATUSES
                or receipt["publication_suppressed"]):
            return 0
        records = []
        for outcome in receipt["shadow_outcomes"]:
            if (outcome["strategy_id"] not in SHADOW_STRATEGY_IDS or outcome["status"] != "WATCH"
                    or outcome["reason"] != SHADOW_SIGNAL_REASON):
                continue
            card, sample = _shadow_signal(receipt, outcome)
            proof = None
            if sample.strategy_id == SQUEEZE_OI_SHADOW_V1:
                proof = _squeeze_proof(receipt_path, receipt, card, sample,
                                       oi_policy=oi_policy, oi_evidence=oi_evidence)
            records.append((sample, proof))
        if not records:
            return 0
        with self._write() as db:
            if any(proof is not None for _, proof in records) and not _has_provenance_table(db):
                for statement in _OI_DDL:
                    db.execute(statement)
            count = 0
            for sample, proof in records:
                count += self._insert(db, SIGNALS, SIGNAL_FIELDS, astuple(sample))
                if proof is not None:
                    self._insert(db, _OI_TABLE, _OI_FIELDS, proof)
            return count

    def complete(self, sample_id, outcome: CausalOutcome):
        with self._write() as db:
            row = db.execute(
                f"SELECT created_utc,expiry_utc,entry_price,eligibility_reason,{','.join(OUTCOME_FIELDS)} FROM {SIGNALS} WHERE sample_id=?",
                (sample_id,),
            ).fetchone()
            _check(row is not None, "SCORECARD_SIGNAL_UNKNOWN")
            created, expires, entry, reason, *prior = row
            _check(outcome.completed_utc > created
                   and (outcome.outcome_status != "EXPIRED" or outcome.completed_utc >= expires)
                   and (entry is not None or outcome.mfe_bps is outcome.hypothetical_net_return_bps is None)
                   and (reason != SHADOW_SIGNAL_REASON or outcome.hypothetical_net_return_bps is None),
                   "SCORECARD_OUTCOME_CAUSAL_ORDER")
            values = astuple(outcome)
            if prior[0] != "PENDING":
                _check(tuple(prior) == values, "SCORECARD_OUTCOME_ALREADY_TERMINAL")
                return False
            updates = ",".join(f"{key}=?" for key in OUTCOME_FIELDS)
            db.execute(f"UPDATE {SIGNALS} SET {updates} WHERE sample_id=?", (*values, sample_id))
            return True

    def observe_expired(self, *, observed_ms, load_bars):
        """Complete elapsed samples using only complete subsequent five-minute bars."""
        observed = utc_timestamp(observed_ms)
        with self._write() as db:
            pending = db.execute(
                f"""SELECT sample_id,symbol,direction,entry_price,invalidation_price,target_price,created_utc,expiry_utc,eligibility_reason
                    FROM {SIGNALS} WHERE outcome_status='PENDING' AND expiry_utc<=?
                    ORDER BY expiry_utc,sample_id LIMIT 512""", (observed,),
            ).fetchall()
        loaded = {}
        count = 0
        for sample, symbol, direction, entry, stop, target, created, expires, reason in pending:
            if entry is not None and symbol not in loaded:
                bars = load_bars(symbol)
                loaded[symbol] = tuple(bars) if bars is not None else None
            if entry is not None and loaded[symbol] is None:
                continue
            outcome = _observe_window(
                direction, entry, stop, target, created, expires, observed, loaded.get(symbol, ()),
                shadow_symbol=symbol if reason == SHADOW_SIGNAL_REASON else None,
            )
            count += self.complete(sample, outcome)
        return count

    @staticmethod
    def read_hypothetical(path, *, sample_id, symbol):
        """Read the prospective lane by stable sample ID without opening the actual-trades table."""
        path = Path(path)
        if not path.exists() and not path.is_symlink():
            return None
        with review_db(path, _APP_ID) as db:
            row = db.execute(
                f"SELECT sample_id, symbol, {', '.join(OUTCOME_FIELDS)} FROM {SIGNALS} WHERE sample_id=? AND symbol=?",
                (sample_id, symbol),
            ).fetchone()
            return dict(row) if row is not None else None

    @staticmethod
    def read_matched_comparison(path, *, symbol, tick_ms, source_publication_sha256,
                                oi_policy=None, oi_evidence=None, oi_receipt_path=None):
        """Export at most one B2/shadow pair per approved shadow strategy for an exact market tick."""
        _check(is_symbol(symbol) and _matches(source_publication_sha256, _SHA),
               "SCORECARD_COMPARISON_IDENTITY")
        tick = utc_timestamp(tick_ms)
        path = Path(path)
        rows = {}
        squeeze_unverified = False
        if path.exists() or path.is_symlink():
            columns = "sample_id, source_card_id, direction, created_utc, expiry_utc, " + ", ".join(OUTCOME_FIELDS)
            with review_db(path, _APP_ID) as db:
                for strategy in (STRATEGY, *SHADOW_STRATEGY_IDS):
                    reason_clause = "<>" if strategy == STRATEGY else "="
                    rows[strategy] = tuple(dict(row) for row in db.execute(
                        f"""SELECT {columns} FROM {SIGNALS}
                            WHERE symbol=? AND tick_utc=? AND source_publication_sha256=?
                              AND strategy_id=? AND eligibility_reason {reason_clause} ?
                            ORDER BY sample_id LIMIT 2""",
                        (symbol, tick, source_publication_sha256, strategy, SHADOW_SIGNAL_REASON),
                    ))
                squeeze = rows[SQUEEZE_OI_SHADOW_V1]
                if len(squeeze) == 1:
                    squeeze_unverified = not _verify_comparison_squeeze(
                        db, squeeze[0]["sample_id"], oi_policy=oi_policy, oi_evidence=oi_evidence,
                        receipt_path=oi_receipt_path,
                    )
                    if squeeze_unverified:
                        rows[SQUEEZE_OI_SHADOW_V1] = ()

        baseline = rows.get(STRATEGY, ())
        comparisons = []
        for strategy in SHADOW_STRATEGY_IDS:
            shadow = rows.get(strategy, ())
            b2_row = baseline[0] if len(baseline) == 1 else None
            shadow_row = shadow[0] if len(shadow) == 1 else None
            if not rows:
                status = "SCORECARD_UNAVAILABLE"
            elif len(baseline) > 1 or len(shadow) > 1:
                status = "AMBIGUOUS_SAMPLE_IDENTITY"
            elif strategy == SQUEEZE_OI_SHADOW_V1 and squeeze_unverified:
                status = "SHADOW_PROVENANCE_UNVERIFIED"
            elif b2_row is None or shadow_row is None:
                status = "B2_SAMPLE_UNAVAILABLE" if b2_row is None else "SHADOW_SAMPLE_UNAVAILABLE"
            else:
                status = "MATCHED"
            comparisons.append({"shadow_strategy_id": strategy, "match_status": status,
                                "b2": b2_row, "shadow": shadow_row})
        return {
            "schema": "B2_SHADOW_PROSPECTIVE_COMPARISON_V1",
            "symbol": symbol,
            "tick_utc": tick,
            "source_publication_sha256": source_publication_sha256,
            "observation_contract": {
                "matching": "EXACT_SYMBOL_TICK_AND_SOURCE_PUBLICATION",
                "terminal_statuses": ("COMPLETED", "AMBIGUOUS", "EXPIRED"),
                "nonterminal_status": "PENDING",
                "b2_bar_admission": "LEGACY_FIVE_MINUTE_CLOSE_CHECK",
                "shadow_bar_admission": "FIVE_MINUTE_CLOSE_LE_AVAILABILITY_LE_OBSERVATION",
                "shadow_finality": "REJECT_NONFINAL_MARKERS_AND_DUPLICATE_VALID_OPENS",
                "persisted_bar_finality_and_availability": "UNAVAILABLE",
                "comparison_basis": "DESCRIPTIVE_SAMPLE_OUTCOMES_WITH_INDIVIDUAL_WINDOWS",
                "promotion_authority": "NONE",
            },
            "comparisons": tuple(comparisons),
        }

    def reconcile(self, trade: ActualTrade):
        with self._write() as db:
            if trade.linked_sample_id is not None:
                link = db.execute(
                    f"SELECT symbol,direction FROM {SIGNALS} WHERE sample_id=? AND eligibility_reason<>?",
                    (trade.linked_sample_id, SHADOW_SIGNAL_REASON),
                ).fetchone()
                _check(link == (trade.symbol, trade.side), "SCORECARD_TRADE_LINK")
            return self._insert(db, TRADES, TRADE_FIELDS, astuple(trade))


def _observable_shadow_bars(bars, first, end, observed_ms, symbol):
    visible = {}
    duplicates = set()
    for bar in bars:
        source = getattr(bar, "source", {})
        source = source if isinstance(source, Mapping) else {}
        opened = getattr(bar, "open_ms", None)
        closed = getattr(bar, "close_ms", getattr(bar, "end_ms", None))
        available = getattr(bar, "available_ms", source.get("source_available_venue_ms"))
        high, low = getattr(bar, "high", None), getattr(bar, "low", None)
        if (type(opened) is int and first <= opened < end and closed == opened + INTERVALS["5m"]
                and type(available) is int and closed <= available <= observed_ms
                and getattr(bar, "symbol", symbol) == symbol and getattr(bar, "frame", "5m") == "5m"
                and getattr(bar, "finalized", True) is True and getattr(bar, "is_final", True) is True
                and source.get("finalized", True) is True
                and source.get("finality", "COMPLETE") == "COMPLETE"
                and isinstance(high, Decimal) and high.is_finite()
                and isinstance(low, Decimal) and low.is_finite() and 0 < low <= high):
            if opened in visible:
                duplicates.add(opened)
            visible[opened] = bar
    for opened in duplicates:
        visible.pop(opened)
    return visible


def _observe_window(direction, entry, stop, target, created, expires, observed, bars, *, shadow_symbol=None):
    width = INTERVALS["5m"]
    first = (utc_milliseconds(created) + width - 1) // width * width
    end = utc_milliseconds(expires) // width * width
    if entry is None or first >= end:
        return CausalOutcome("EXPIRED", observed, None, None, None, "EXPIRY_WITHOUT_CAUSAL_EXIT")
    entry = Decimal(entry)
    stop = Decimal(stop) if stop is not None else None
    target = Decimal(target) if target is not None else None
    selected = (_observable_shadow_bars(bars, first, end, utc_milliseconds(observed), shadow_symbol)
                if shadow_symbol else {bar.open_ms: bar for bar in bars if first <= bar.open_ms < end})
    mfe = mae = Decimal(0)
    sign = 1 if direction == "LONG" else -1
    ambiguous = False
    with localcontext() as context:
        context.prec = 64
        for opened in range(first, end, width):
            bar = selected.get(opened)
            if bar is None or getattr(bar, "close_ms", getattr(bar, "end_ms", None)) != opened + width:
                return CausalOutcome("AMBIGUOUS", observed, None, None, None, "AMBIGUOUS_CAUSAL_PATH")
            favorable, adverse = (bar.high, bar.low) if sign > 0 else (bar.low, bar.high)
            mfe = max(mfe, sign * (favorable - entry) / entry * 10_000)
            mae = min(mae, sign * (adverse - entry) / entry * 10_000)
            if stop is not None and target is not None:
                hit_stop = sign * (adverse - stop) <= 0
                hit_target = sign * (favorable - target) >= 0
                if hit_stop or hit_target:
                    ambiguous = hit_stop and hit_target
                    break
        mfe_bps, mae_bps = (format(value.quantize(Decimal("0.00000001")), "f") for value in (mfe, mae))
    if ambiguous:
        return CausalOutcome("AMBIGUOUS", observed, mfe_bps, mae_bps, None, "AMBIGUOUS_CAUSAL_PATH")
    return CausalOutcome("COMPLETED", observed, mfe_bps, mae_bps, None, "MFE_MAE_OBSERVATION")
