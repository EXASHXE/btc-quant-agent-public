"""Local, explicit lessons and error patterns for on-demand review."""

import json
import re
from dataclasses import dataclass
from pathlib import Path

from quant_core.monitoring_contracts import utc_timestamp
from quant_core.review_storage import review_db
from quant_transport.routes import is_symbol

from ._primitives import BridgeError
from .review_privacy import private_text, stable_id

TRADE_MEMORY_DB = "trade_memory.sqlite"
_APP_ID = 0x51544D45
_LABEL = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,23}")
_SCHEMA = (
    """CREATE TABLE trade_memory (
        memory_id TEXT PRIMARY KEY, category TEXT NOT NULL, symbol TEXT, tags TEXT NOT NULL,
        lesson TEXT NOT NULL, error_pattern TEXT NOT NULL, linked_episode_id TEXT, linked_journal_id TEXT,
        origin TEXT NOT NULL, created_utc TEXT NOT NULL, updated_utc TEXT NOT NULL,
        search_text TEXT NOT NULL, search_tags TEXT NOT NULL
    ) WITHOUT ROWID""",
)


@dataclass(frozen=True, slots=True)
class TradeMemoryEntry:
    memory_id: str
    category: str
    symbol: str | None
    tags: tuple[str, ...]
    lesson: str
    error_pattern: str
    linked_episode_id: str | None
    linked_journal_id: str | None
    origin: str
    created_utc: str
    updated_utc: str


def _label(value):
    if not _LABEL.fullmatch(private_text(value, limit=24)):
        raise BridgeError("MEMORY_LABEL_INVALID")
    return value.casefold()


class TradeMemory:
    def __init__(self, path: Path, *, max_entries=500):
        if type(max_entries) is not int or not 1 <= max_entries <= 5000:
            raise BridgeError("MEMORY_CAPACITY_INVALID")
        self.path = Path(path).absolute()
        self.max_entries = max_entries

    def record(self, *, memory_id, category, lesson, now_ms, symbol=None, tags=(), error_pattern="",
               linked_episode_id=None, linked_journal_id=None, origin="HUMAN_CURATED"):
        """Save an explicit entry and evict the least recently updated entry at capacity."""
        stable_id(private_text(memory_id, limit=30))
        category = _label(category)
        if type(tags) not in (tuple, list) or len(tags) > 12:
            raise BridgeError("MEMORY_TAGS_INVALID")
        tags = tuple(sorted({_label(tag) for tag in tags}))
        lesson = private_text(lesson)
        private_text(error_pattern)
        if not lesson.strip() or (symbol is not None and not is_symbol(symbol)):
            raise BridgeError("MEMORY_ENTRY_INVALID")
        if origin not in ("HUMAN_CURATED", "REVIEW_DERIVED"):
            raise BridgeError("MEMORY_ORIGIN_INVALID")
        for identifier in (linked_episode_id, linked_journal_id):
            if identifier is not None:
                stable_id(identifier)
        stamp = utc_timestamp(now_ms)
        with review_db(self.path, _APP_ID, schema=_SCHEMA) as db:
            prior = db.execute("SELECT created_utc, updated_utc FROM trade_memory WHERE memory_id=?",
                               (memory_id,)).fetchone()
            if prior is not None and stamp < prior["updated_utc"]:
                raise BridgeError("MEMORY_ENTRY_STALE")
            entry = TradeMemoryEntry(memory_id, category, symbol, tags, lesson, error_pattern, linked_episode_id,
                                     linked_journal_id, origin, prior["created_utc"] if prior else stamp, stamp)
            db.execute(
                """INSERT INTO trade_memory VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(memory_id) DO UPDATE SET category=excluded.category, symbol=excluded.symbol,
                   tags=excluded.tags, lesson=excluded.lesson, error_pattern=excluded.error_pattern,
                   linked_episode_id=excluded.linked_episode_id, linked_journal_id=excluded.linked_journal_id,
                   origin=excluded.origin, updated_utc=excluded.updated_utc, search_text=excluded.search_text,
                   search_tags=excluded.search_tags""",
                (memory_id, category, symbol, json.dumps(tags), lesson, error_pattern, linked_episode_id,
                 linked_journal_id, origin, entry.created_utc, stamp,
                 " ".join((category, *tags, lesson, error_pattern)).casefold(), "|" + "|".join(tags) + "|"),
            )
            db.execute(
                """DELETE FROM trade_memory WHERE memory_id IN
                   (SELECT memory_id FROM trade_memory ORDER BY updated_utc DESC, memory_id LIMIT -1 OFFSET ?)""",
                (self.max_entries,),
            )
            return entry

    def retrieve(self, *, keywords="", tag=None, symbol=None, limit=10):
        """Read matches in stable recency order for Hermes or a grounded advisory."""
        if type(limit) is not int or not 1 <= limit <= 50 or (symbol is not None and not is_symbol(symbol)):
            raise BridgeError("MEMORY_QUERY_INVALID")
        terms = private_text(keywords, limit=200).casefold().split()
        if len(terms) > 8:
            raise BridgeError("MEMORY_QUERY_INVALID")
        tag = f"|{_label(tag)}|" if tag is not None else None
        if not self.path.exists() and not self.path.is_symlink():
            return ()
        with review_db(self.path, _APP_ID) as db:
            filters = "".join(" AND instr(search_text, ?) > 0" for _ in terms)
            rows = db.execute(
                f"""SELECT memory_id, category, symbol, tags, lesson, error_pattern, linked_episode_id,
                    linked_journal_id, origin, created_utc, updated_utc FROM trade_memory
                    WHERE (? IS NULL OR symbol=?) AND (? IS NULL OR instr(search_tags, ?) > 0){filters}
                    ORDER BY updated_utc DESC, memory_id LIMIT ?""",
                (symbol, symbol, tag, tag, *terms, min(limit, self.max_entries)),
            )
            return tuple(TradeMemoryEntry(**(dict(row) | {"tags": tuple(json.loads(row["tags"]))})) for row in rows)
