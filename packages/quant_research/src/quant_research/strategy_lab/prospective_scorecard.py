"""Verify and compare historical S9 observations against the production scorecard."""

import sqlite3
from collections.abc import Mapping
from dataclasses import astuple, dataclass
from decimal import Decimal
from functools import partial
from pathlib import Path

from quant_core.certified_oi import PROVENANCE, matched_oi
from quant_core.collection_planner import completed_end
from quant_core.model import STRATEGY, digest
from quant_core.monitoring_contracts import utc_milliseconds, utc_timestamp
from quant_core.oi_publication import OiPublicationReference
from quant_core.prospective_scorecard import (
    _APP_ID,
    _SHA,
    OUTCOME_FIELDS,
    SIGNAL_FIELDS,
    SIGNALS,
    TRADES,
    ActualTrade,
    CausalOutcome,
    _amount,
    _check,
    _matches,
    _observe_window,
)
from quant_core.prospective_scorecard import (
    ProspectiveScorecard as B2Scorecard,
)
from quant_core.prospective_scorecard import (
    ProspectiveSignal as B2Signal,
)
from quant_core.review_storage import review_db
from quant_core.strategy_contracts import canonical_sha256
from quant_transport.routes import INTERVALS, is_symbol

from .regime_router import SHADOW_STRATEGY_IDS, SQUEEZE_OI_SHADOW_V1
from .shadow_strategies import SHADOW_SIGNAL_REASON, SQUEEZE_OI_SPEC
from .strategy_journal_v2 import (
    TERMINAL_COMPLETED_CYCLE_STATUSES,
    CycleReceiptReaderV2,
    StrategyJournalV2Reader,
)

__all__ = ["SIGNALS", "TRADES", "ActualTrade", "CausalOutcome", "ProspectiveScorecard", "ProspectiveSignal"]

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


@dataclass(frozen=True, slots=True)
class ProspectiveSignal(B2Signal):
    def __post_init__(self):
        B2Signal.__post_init__(self)
        if self.strategy_id in SHADOW_STRATEGY_IDS:
            _check(self.eligibility_reason == SHADOW_SIGNAL_REASON and self.market_status == "WATCH"
                   and self.entry_price is not None and self.target_price is self.fee_bps is None,
                   "SCORECARD_SHADOW_SIGNAL_FIELDS")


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


class ProspectiveScorecard(B2Scorecard):
    def capture(self, signals):
        with self._write() as db:
            count = 0
            for signal in signals:
                _check(type(signal) in (B2Signal, ProspectiveSignal), "SCORECARD_SIGNAL_FIELDS")
                _check(signal.strategy_id != SQUEEZE_OI_SHADOW_V1, PROVENANCE)
                count += self._insert(db, SIGNALS, SIGNAL_FIELDS, astuple(signal))
            return count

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

    def observe_expired(self, *, observed_ms, load_bars):
        return self._observe_expired(
            observed_ms, load_bars, self._observe_sample, include_observation_only=True,
        )

    @staticmethod
    def _observe_sample(symbol, direction, entry, stop, target, created, expires, reason, observed, bars):
        select = None
        if reason == SHADOW_SIGNAL_REASON:
            select = partial(_observable_shadow_bars, observed_ms=utc_milliseconds(observed), symbol=symbol)
        return _observe_window(direction, entry, stop, target, created, expires, observed, bars, select_bars=select)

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
