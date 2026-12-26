"""Persistent SQLite rolling cache for completed HourlyFeatureBarV2 rows (DELETE journal)."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import contextmanager, nullcontext
from decimal import Decimal
from pathlib import Path
from typing import Any

from quant_core.portfolio_v2 import HourlyFeatureBarV2
from quant_core.strategy_contracts import canonical_encode, require_exact_int, require_symbol
from quant_core.strategy_v2 import format_canonical_decimal, parse_strict_decimal
from quant_transport.sqlite_util import (
    open_readonly_sqlite,
    open_rw_sqlite,
    reject_sealed_holdout_sqlite,
)

from .parsers import (
    _CACHE_DDL,
    FEATURE_CACHE_APP_ID,
    FEATURE_CACHE_USER_VERSION,
    ONE_HOUR_MS,
    _loads_no_float,
    validate_taker_volume_identity,
)


class HourlyFeatureCacheV2:
    """Persistent SQLite rolling cache for completed HourlyFeatureBarV2 rows (DELETE journal)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        reject_sealed_holdout_sqlite(self.db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with open_rw_sqlite(
            self.db_path,
            mode="rwc",
            app_id=FEATURE_CACHE_APP_ID,
            user_version=FEATURE_CACHE_USER_VERSION,
            require_delete_journal=True,
            synchronous="FULL",
            begin="IMMEDIATE",
            init_ddl=_CACHE_DDL,
        ) as db:
            # Explicit verification that DELETE journal mode is active and persisted.
            mode = str(db.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            if mode != "delete":
                raise sqlite3.DatabaseError(f"EXPECTED_DELETE_JOURNAL_MODE:{mode}")
            # Idempotent legacy schema migration: add gk_5m TEXT column if missing.
            cols = {
                str(r[1])
                for r in db.execute("PRAGMA table_info(hourly_feature_bars_v2)").fetchall()
            }
            if "gk_5m" not in cols:
                db.execute("ALTER TABLE hourly_feature_bars_v2 ADD COLUMN gk_5m TEXT")

    @staticmethod
    def _has_complete_features(bar: HourlyFeatureBarV2) -> bool:
        return (
            bar.rv_5m is not None
            and bar.up_rv_5m is not None
            and bar.dn_rv_5m is not None
            and bar.prem_mean is not None
            and bar.source.get("gk_5m") is not None
        )

    @contextmanager
    def read_session(self):
        """Short-lived read-only SQLite session for batching queries within one slot."""
        with open_readonly_sqlite(
            self.db_path,
            app_id=FEATURE_CACHE_APP_ID,
            user_version=FEATURE_CACHE_USER_VERSION,
            require_delete_journal=True,
        ) as db:
            yield db

    @contextmanager
    def write_session(self):
        """Short-lived read-write SQLite session (DELETE journal, FULL sync) for one slot/batch."""
        with open_rw_sqlite(
            self.db_path,
            mode="rw",
            app_id=FEATURE_CACHE_APP_ID,
            user_version=FEATURE_CACHE_USER_VERSION,
            require_delete_journal=True,
            synchronous="FULL",
            begin="IMMEDIATE",
        ) as db:
            yield db

    def journal_mode(self) -> str:
        with self.read_session() as db:
            return str(db.execute("PRAGMA journal_mode").fetchone()[0]).lower()

    @staticmethod
    def _validate_and_prepare_bar_row(sym: str, bar: HourlyFeatureBarV2) -> tuple[Any, ...]:
        if not isinstance(bar, HourlyFeatureBarV2):
            raise TypeError(f"Expected HourlyFeatureBarV2, got {type(bar).__name__}")
        if bar.end_ms - bar.open_ms != ONE_HOUR_MS or bar.open_ms % ONE_HOUR_MS != 0:
            raise ValueError("INVALID_HOURLY_FEATURE_BAR_ALIGNMENT")
        validate_taker_volume_identity(
            bar.volume, bar.taker_buy_volume, bar.taker_sell_volume
        )
        source_dict = dict(bar.source)
        raw_gk = source_dict.get("gk_5m")
        gk_str: str | None = None
        if raw_gk is not None:
            gk_dec = parse_strict_decimal(raw_gk, "bar.source.gk_5m", nonnegative=True)
            assert gk_dec is not None
            gk_str = format_canonical_decimal(gk_dec)
            assert gk_str is not None
            source_dict["gk_5m"] = gk_str
        return (
            sym,
            bar.open_ms,
            bar.end_ms,
            format_canonical_decimal(bar.open),
            format_canonical_decimal(bar.high),
            format_canonical_decimal(bar.low),
            format_canonical_decimal(bar.close),
            format_canonical_decimal(bar.volume),
            format_canonical_decimal(bar.quote_volume),
            format_canonical_decimal(bar.taker_buy_volume),
            format_canonical_decimal(bar.taker_sell_volume),
            format_canonical_decimal(bar.rv_5m),
            format_canonical_decimal(bar.up_rv_5m),
            format_canonical_decimal(bar.dn_rv_5m),
            gk_str,
            format_canonical_decimal(bar.prem_mean),
            1 if bar.tradable else 0,
            canonical_encode(source_dict),
        )

    _UPSERT_SQL = """
        INSERT OR REPLACE INTO hourly_feature_bars_v2 (
            symbol, open_ms, end_ms, open, high, low, close, volume,
            quote_volume, taker_buy_volume, taker_sell_volume,
            rv_5m, up_rv_5m, dn_rv_5m, gk_5m, prem_mean, tradable, source_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """

    def upsert_bars(
        self,
        symbol: str,
        bars: Sequence[HourlyFeatureBarV2],
        *,
        db: sqlite3.Connection | None = None,
    ) -> int:
        sym = require_symbol(symbol)
        if not bars:
            return 0
        rows_to_write = [self._validate_and_prepare_bar_row(sym, bar) for bar in bars]
        ctx = nullcontext(db) if db is not None else self.write_session()
        with ctx as conn:
            conn.executemany(self._UPSERT_SQL, rows_to_write)
        return len(rows_to_write)

    def upsert_bars_batch(
        self,
        bars_by_symbol: Mapping[str, Sequence[HourlyFeatureBarV2]],
        *,
        db: sqlite3.Connection | None = None,
    ) -> int:
        """Atomically upsert completed HourlyFeatureBarV2 rows for multiple symbols in one tx."""
        if not bars_by_symbol:
            return 0
        rows_to_write: list[tuple[Any, ...]] = []
        for symbol, bars in bars_by_symbol.items():
            sym = require_symbol(symbol)
            for bar in bars:
                rows_to_write.append(self._validate_and_prepare_bar_row(sym, bar))
        if not rows_to_write:
            return 0
        ctx = nullcontext(db) if db is not None else self.write_session()
        with ctx as conn:
            conn.executemany(self._UPSERT_SQL, rows_to_write)
        return len(rows_to_write)

    @staticmethod
    def _row_to_bar(row: tuple[Any, ...]) -> HourlyFeatureBarV2:
        (
            open_ms,
            end_ms,
            o,
            h,
            low_p,
            c,
            vol,
            qvol,
            tbv,
            tsv,
            rv,
            up_rv,
            dn_rv,
            gk_col,
            prem,
            tradable,
            source_json,
        ) = row
        source_map = _loads_no_float(source_json)
        if not isinstance(source_map, dict):
            source_map = {}
        raw_gk = gk_col if gk_col is not None else source_map.get("gk_5m")
        if raw_gk is not None:
            gk_dec = parse_strict_decimal(raw_gk, "gk_5m", nonnegative=True)
            assert gk_dec is not None
            source_map["gk_5m"] = format_canonical_decimal(gk_dec)
        return HourlyFeatureBarV2(
            open_ms=open_ms,
            end_ms=end_ms,
            open=Decimal(o),
            high=Decimal(h),
            low=Decimal(low_p),
            close=Decimal(c),
            volume=Decimal(vol),
            quote_volume=Decimal(qvol),
            taker_buy_volume=Decimal(tbv),
            taker_sell_volume=Decimal(tsv),
            rv_5m=Decimal(rv) if rv is not None else None,
            up_rv_5m=Decimal(up_rv) if up_rv is not None else None,
            dn_rv_5m=Decimal(dn_rv) if dn_rv is not None else None,
            prem_mean=Decimal(prem) if prem is not None else None,
            tradable=bool(tradable),
            source=source_map,
        )

    def load_range(
        self,
        symbol: str,
        start_open_ms: int,
        cutoff_ms: int,
        *,
        db: sqlite3.Connection | None = None,
    ) -> dict[int, HourlyFeatureBarV2]:
        sym = require_symbol(symbol)
        require_exact_int(start_open_ms, "start_open_ms", minimum=0)
        require_exact_int(cutoff_ms, "cutoff_ms", minimum=1)
        ctx = nullcontext(db) if db is not None else self.read_session()
        with ctx as conn:
            rows = conn.execute(
                """
                SELECT open_ms, end_ms, open, high, low, close, volume,
                       quote_volume, taker_buy_volume, taker_sell_volume,
                       rv_5m, up_rv_5m, dn_rv_5m, gk_5m, prem_mean, tradable, source_json
                FROM hourly_feature_bars_v2
                WHERE symbol=? AND open_ms>=? AND end_ms<=?
                ORDER BY open_ms ASC
                """,
                (sym, start_open_ms, cutoff_ms),
            ).fetchall()
        return {row[0]: self._row_to_bar(row) for row in rows}

    def load_range_batch(
        self,
        symbols: Sequence[str],
        start_open_ms: int,
        cutoff_ms: int,
        *,
        db: sqlite3.Connection | None = None,
    ) -> dict[str, dict[int, HourlyFeatureBarV2]]:
        """Load completed 1h bars across multiple symbols in a single SQLite query."""
        require_exact_int(start_open_ms, "start_open_ms", minimum=0)
        require_exact_int(cutoff_ms, "cutoff_ms", minimum=1)
        syms = tuple(dict.fromkeys(require_symbol(s) for s in symbols))
        out: dict[str, dict[int, HourlyFeatureBarV2]] = {s: {} for s in syms}
        if not syms:
            return out
        placeholders = ",".join("?" for _ in syms)
        ctx = nullcontext(db) if db is not None else self.read_session()
        with ctx as conn:
            rows = conn.execute(
                f"""
                SELECT symbol, open_ms, end_ms, open, high, low, close, volume,
                       quote_volume, taker_buy_volume, taker_sell_volume,
                       rv_5m, up_rv_5m, dn_rv_5m, gk_5m, prem_mean, tradable, source_json
                FROM hourly_feature_bars_v2
                WHERE symbol IN ({placeholders}) AND open_ms>=? AND end_ms<=?
                ORDER BY symbol ASC, open_ms ASC
                """,
                (*syms, start_open_ms, cutoff_ms),
            ).fetchall()
        for row in rows:
            sym = row[0]
            out[sym][row[1]] = self._row_to_bar(row[1:])
        return out

    @classmethod
    def _contiguous_window_from_map(
        cls,
        cached: Mapping[int, HourlyFeatureBarV2],
        start_open_ms: int,
        hours: int,
        *,
        require_features: bool = True,
    ) -> tuple[HourlyFeatureBarV2, ...] | None:
        if len(cached) < hours:
            return None
        bars: list[HourlyFeatureBarV2] = []
        for i in range(hours):
            expected_open = start_open_ms + i * ONE_HOUR_MS
            bar = cached.get(expected_open)
            if bar is None or bar.end_ms != expected_open + ONE_HOUR_MS:
                return None
            if require_features and not cls._has_complete_features(bar):
                return None
            bars.append(bar)
        return tuple(bars)

    @classmethod
    def _missing_hour_ranges_from_map(
        cls,
        cached: Mapping[int, HourlyFeatureBarV2],
        start_open_ms: int,
        cutoff_ms: int,
        *,
        require_features: bool = True,
    ) -> list[tuple[int, int]]:
        missing_opens: list[int] = []
        for open_ms in range(start_open_ms, cutoff_ms, ONE_HOUR_MS):
            bar = cached.get(open_ms)
            complete = (
                bar is not None
                and bar.end_ms == open_ms + ONE_HOUR_MS
                and (not require_features or cls._has_complete_features(bar))
            )
            if not complete:
                missing_opens.append(open_ms)
        if not missing_opens:
            return []
        ranges: list[tuple[int, int]] = []
        span_start = span_prev = missing_opens[0]
        for ts in missing_opens[1:]:
            if ts == span_prev + ONE_HOUR_MS:
                span_prev = ts
            else:
                ranges.append((span_start, span_prev))
                span_start = span_prev = ts
        ranges.append((span_start, span_prev))
        return ranges

    def load_contiguous_window(
        self,
        symbol: str,
        cutoff_ms: int,
        hours: int,
        *,
        require_features: bool = True,
        db: sqlite3.Connection | None = None,
    ) -> tuple[HourlyFeatureBarV2, ...] | None:
        """Fast-path load of ``hours`` contiguous completed 1h bars ending at ``cutoff_ms``."""
        require_exact_int(cutoff_ms, "cutoff_ms", minimum=ONE_HOUR_MS)
        require_exact_int(hours, "hours", minimum=1)
        if cutoff_ms % ONE_HOUR_MS != 0:
            raise ValueError("CUTOFF_NOT_HOURLY_ALIGNED")
        start_open_ms = cutoff_ms - hours * ONE_HOUR_MS
        cached = self.load_range(symbol, start_open_ms, cutoff_ms, db=db)
        return self._contiguous_window_from_map(
            cached, start_open_ms, hours, require_features=require_features
        )

    def missing_hour_ranges(
        self,
        symbol: str,
        start_open_ms: int,
        cutoff_ms: int,
        *,
        require_features: bool = True,
        db: sqlite3.Connection | None = None,
    ) -> list[tuple[int, int]]:
        """Return minimal contiguous inclusive (first_open_ms, last_open_ms) missing spans."""
        require_exact_int(start_open_ms, "start_open_ms", minimum=0)
        require_exact_int(cutoff_ms, "cutoff_ms", minimum=ONE_HOUR_MS)
        if start_open_ms >= cutoff_ms or start_open_ms % ONE_HOUR_MS != 0 or cutoff_ms % ONE_HOUR_MS != 0:
            raise ValueError("INVALID_HOURLY_RANGE")

        cached = self.load_range(symbol, start_open_ms, cutoff_ms, db=db)
        return self._missing_hour_ranges_from_map(
            cached, start_open_ms, cutoff_ms, require_features=require_features
        )

    def prune_before(
        self,
        symbol: str,
        min_open_ms: int,
        *,
        db: sqlite3.Connection | None = None,
    ) -> int:
        sym = require_symbol(symbol)
        require_exact_int(min_open_ms, "min_open_ms", minimum=0)
        ctx = nullcontext(db) if db is not None else self.write_session()
        with ctx as conn:
            cur = conn.execute(
                "DELETE FROM hourly_feature_bars_v2 WHERE symbol=? AND open_ms<?",
                (sym, min_open_ms),
            )
            return int(cur.rowcount)

    def prune_before_batch(
        self,
        symbols: Sequence[str],
        min_open_ms: int,
        *,
        db: sqlite3.Connection | None = None,
    ) -> int:
        """Delete expired rows for multiple symbols in one SQLite statement."""
        require_exact_int(min_open_ms, "min_open_ms", minimum=0)
        syms = tuple(dict.fromkeys(require_symbol(s) for s in symbols))
        if not syms:
            return 0
        placeholders = ",".join("?" for _ in syms)
        ctx = nullcontext(db) if db is not None else self.write_session()
        with ctx as conn:
            cur = conn.execute(
                f"DELETE FROM hourly_feature_bars_v2 WHERE symbol IN ({placeholders}) AND open_ms<?",
                (*syms, min_open_ms),
            )
            return int(cur.rowcount)

    def count_rows(
        self,
        symbol: str | None = None,
        *,
        db: sqlite3.Connection | None = None,
    ) -> int:
        ctx = nullcontext(db) if db is not None else self.read_session()
        with ctx as conn:
            if symbol is None:
                return int(conn.execute("SELECT COUNT(*) FROM hourly_feature_bars_v2").fetchone()[0])
            return int(
                conn.execute(
                    "SELECT COUNT(*) FROM hourly_feature_bars_v2 WHERE symbol=?",
                    (require_symbol(symbol),),
                ).fetchone()[0]
            )
