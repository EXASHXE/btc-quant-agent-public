"""Opt-in Radar-only reuse of canonical whole-journal verification.

A checkpoint authenticates the exact bytes of a previously fully verified
rollback-journal SQLite file. No inference of trusted cross-process appends.
Cold/mismatching snapshots use the existing canonical reader. Manual audit,
S9 and the strategy implementation remain unchanged.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sqlite3
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path

from quant_transport.http_entity import json_body
from quant_transport.scope import open_directory, secure_dir_stat

from .journal import file_generation
from .model import check, encode
from .reader import CoreJournalReader

CHECKPOINT = "decision-verified-v1.json"
CREDENTIAL = "quant-radar-journal-verifier"
SCHEMA = "QUANT_RADAR_EXACT_JOURNAL_CHECKPOINT_V1"
_SHA = re.compile(r"[0-9a-f]{64}")
_MAX_RECORD_BYTES = 4096


def _stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns)


def _private_regular(info, modes):
    return (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
            and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) in modes)


def _read_private(path, modes, maximum, *, credential=False):
    with open_directory(path.parent, outside_git=True) as parent:
        info = os.fstat(parent)
        if credential:
            check(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) in (0o500, 0o700),
                  "RADAR_CHECKPOINT_CREDENTIAL_DIRECTORY")
        else:
            secure_dir_stat(info)
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            check(_private_regular(before, modes), "RADAR_CHECKPOINT_PRIVATE_FILE")
            data = stream.read(maximum + 1)
            check(len(data) == before.st_size <= maximum and _stamp(before) == _stamp(os.fstat(stream.fileno())),
                  "RADAR_CHECKPOINT_FILE_CHANGED")
            return data


def _sidecars_absent(path):
    return not any(os.path.lexists(str(path) + suffix) for suffix in ("-wal", "-journal", "-shm"))


def _fingerprint(path):
    """Hash every DB byte, never just size, mtime, SQLite header or tail."""
    with open_directory(path.parent, outside_git=True) as parent:
        secure_dir_stat(os.fstat(parent))
        check(_sidecars_absent(path), "RADAR_CHECKPOINT_SIDECAR")
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            check(_private_regular(before, (0o600,)), "RADAR_CHECKPOINT_JOURNAL_PERMISSIONS")
            sha = hashlib.file_digest(stream, "sha256").hexdigest()
            after = os.fstat(stream.fileno())
            current = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            check(_stamp(before) == _stamp(after) == _stamp(current) and _sidecars_absent(path),
                  "RADAR_CHECKPOINT_JOURNAL_CHANGED")
            return _stamp(after), sha


def _verifier_identity():
    # Source-version binding prevents old attestations from being reused after
    # the canonical verification implementation or schema changes.
    root = Path(__file__).parent
    return hashlib.sha256(encode({
        name: hashlib.sha256((root / name).read_bytes()).hexdigest()
        for name in ("reader.py", "journal.py", "model.py", "radar_journal.py")
    }).encode()).hexdigest()


def _mac(key, body):
    return hmac.digest(key, encode(body).encode(), "sha256").hex()


class RadarJournalReader:
    """Exact-snapshot attestation and compact verified reads for B2 Radar.

    The credential is an explicitly provisioned local verifier key, not a
    market/API credential. Cache failures never grant verification authority.
    This class trusts the private key holder to attest a canonical audit.
    """

    def __init__(self, state, checkpoint_dir, *, key):
        self.path = Path(state).absolute() / "decision.sqlite"
        self.checkpoint = Path(checkpoint_dir).absolute() / CHECKPOINT
        check(type(key) is bytes and len(key) == 32, "RADAR_CHECKPOINT_CREDENTIAL")
        self.key = key
        self.verifier_identity = _verifier_identity()
        self._verified_stamp = None
        self._canonical = None
        self.last_verification = self.verification_source = "NOT_VERIFIED"

    def _load(self, stamp, sha):
        try:
            body = json_body(_read_private(self.checkpoint, (0o600,), _MAX_RECORD_BYTES))
            if type(body) is not dict or set(body) != {"schema", "path", "stamp", "sha256", "verifier_sha256", "mac"}:
                return False
            mac = body.pop("mac")
            return (body == {"schema": SCHEMA, "path": str(self.path), "stamp": list(stamp), "sha256": sha,
                             "verifier_sha256": self.verifier_identity}
                    and isinstance(mac, str) and _SHA.fullmatch(mac) is not None
                    and hmac.compare_digest(mac, _mac(self.key, body)))
        except (OSError, ValueError, RuntimeError, TypeError):
            return False

    def _save(self, stamp, sha):
        body = {"schema": SCHEMA, "path": str(self.path), "stamp": list(stamp), "sha256": sha,
                             "verifier_sha256": self.verifier_identity}
        data = encode(body | {"mac": _mac(self.key, body)}).encode()
        with open_directory(self.checkpoint.parent, outside_git=True) as directory:
            secure_dir_stat(os.fstat(directory))
            fd, name = tempfile.mkstemp(prefix=".decision-verified-", dir=self.checkpoint.parent)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(name, self.checkpoint)
                os.fsync(directory)
            finally:
                if os.path.exists(name):
                    os.unlink(name)

    def refresh(self):
        # A previous in-process attestation can only be reused while the
        # same protected inode and generation remain unchanged.
        generation = file_generation(self.path)
        if (self._verified_stamp is not None and generation == (self._verified_stamp, None)
                and _private_regular(self.path.lstat(), (0o600,)) and _sidecars_absent(self.path)):
            self.last_verification = "PROCESS_HIT"
            return
        self._verified_stamp = None
        self._canonical = None
        try:
            stamp, sha = _fingerprint(self.path)
        except (OSError, ValueError, RuntimeError):
            # WAL/hot journal/race: preserve existing full-reader semantics,
            # but do not issue or consume an exact-file checkpoint.
            self._canonical = CoreJournalReader(self.path)
            self._canonical.refresh()
            self.last_verification = self.verification_source = "FULL_UNCACHED"
            return
        if self._load(stamp, sha):
            check(file_generation(self.path) == (stamp, None) and _sidecars_absent(self.path),
                  "RADAR_CHECKPOINT_JOURNAL_CHANGED")
            self._verified_stamp = stamp
            self.last_verification = self.verification_source = "EXACT_CHECKPOINT_HIT"
            return
        reader = CoreJournalReader(self.path)
        reader.refresh()
        after_stamp, after_sha = _fingerprint(self.path)
        check((stamp, sha) == (after_stamp, after_sha), "RADAR_CHECKPOINT_JOURNAL_CHANGED")
        self._verified_stamp = stamp
        self.last_verification = self.verification_source = "FULL_CANONICAL"
        try:
            self._save(stamp, sha)
        except (OSError, ValueError, RuntimeError):
            # A cache-write failure cannot weaken an otherwise verified read.
            self.last_verification = self.verification_source = "FULL_CANONICAL_NOT_PERSISTED"

    @contextmanager
    def _read(self):
        self.refresh()
        check(self._canonical is None and self._verified_stamp is not None,
              "RADAR_CHECKPOINT_SNAPSHOT_REQUIRED")
        db = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=2)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN")
            policy = CoreJournalReader.schema(db)
            check(file_generation(self.path) == (self._verified_stamp, None) and _sidecars_absent(self.path),
                  "RADAR_CHECKPOINT_JOURNAL_CHANGED")
            yield db, policy
            check(file_generation(self.path) == (self._verified_stamp, None) and _sidecars_absent(self.path),
                  "RADAR_CHECKPOINT_JOURNAL_CHANGED")
        finally:
            db.close()

    def card(self, card_id):
        self.refresh()
        if self._canonical is not None:
            return self._canonical.card(card_id)
        with self._read() as (db, policy):
            if not db.execute("SELECT 1 FROM cards WHERE id=?", (card_id,)).fetchone():
                return None
            return CoreJournalReader._card(db, card_id, policy)

    def latest_cards(self):
        self.refresh()
        if self._canonical is not None:
            rows = self._canonical.cards()
            return sorted({x["symbol"]: x for x in rows}.values(), key=_order)
        with self._read() as (db, policy):
            ids = _latest_ids(db)
            return sorted((CoreJournalReader._card(db, ident, policy) for ident in ids), key=_order)

    def previous_cards(self):
        """Preserve latest full cards, every ID and historical transition facts.

        Only the scheduler's active_symbols, scan_candidate_events, allowed
        card-ID membership and plan_scan consume this projection. Never use
        these compact older rows for a decision replay or full card render.
        """
        self.refresh()
        if self._canonical is not None:
            return self._canonical.cards()
        with self._read() as (db, policy):
            latest = set(_latest_ids(db))
            rows = []
            for row in db.execute("SELECT id,symbol,as_of,episode_id FROM cards ORDER BY as_of,id"):
                ident = row["id"]
                if ident in latest:
                    rows.append(CoreJournalReader._card(db, ident, policy))
                elif row["episode_id"]:
                    payload = db.execute("SELECT payload FROM cards WHERE id=?", (ident,)).fetchone()[0]
                    rows.append(_transition_projection(json.loads(payload)))
                else:
                    rows.append({"card_id": ident, "symbol": row["symbol"], "evaluated_ms": row["as_of"]})
            return rows


def _order(card):
    return card["evaluated_ms"], card["card_id"]


def _latest_ids(db):
    return [row[0] for row in db.execute(
        "SELECT c.id FROM cards c JOIN (SELECT symbol,max(as_of) AS last_as_of FROM cards GROUP BY symbol) l "
        "ON c.symbol=l.symbol AND c.as_of=l.last_as_of"
    )]


def _transition_projection(card):
    return {key: card.get(key) for key in (
        "card_id", "symbol", "evaluated_ms", "episode_id", "strategy_evaluated",
        "evidence", "market_status", "strategy", "reasons", "plan", "current_regime_4h",
    )}


def radar_reader_from_env(state):
    """Default-off; missing/bad optional credential preserves canonical path."""
    value = os.environ.get("CREDENTIALS_DIRECTORY")
    if not value:
        return None
    directory = Path(value)
    if not directory.is_absolute() or directory.resolve() != directory:
        return None
    try:
        key = _read_private(directory / CREDENTIAL, (0o400, 0o600), 32, credential=True)
        if len(key) != 32:
            return None
    except (OSError, ValueError, RuntimeError):
        return None
    from .radar_runtime import radar_state_path
    return RadarJournalReader(state, radar_state_path(Path(state)), key=key)
