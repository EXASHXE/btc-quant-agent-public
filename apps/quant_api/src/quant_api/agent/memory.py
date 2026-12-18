"""3-tier structured AI memory (terminal_app.sqlite + deterministic regime aggregates).

Zero vector database. Strict Owner-approval gate on Tier 2 personal memory:
AI runs and tools have ZERO autonomous write authority over personal trade memory.
"""

from __future__ import annotations

import json
import re
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from typing import Any

from quant_core.strategy_v1 import regime as core_regime

from ..readers import READ_ERRORS
from ..readers import market as market_reader
from ..schemas import amount, wire
from ..terminal_store import TerminalStore
from .fencing import fence_untrusted_text, sanitize_text

_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_LABEL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,23}$")
_DAY_MS = 86_400_000


def _validate_id(value: str, code: str = "INVALID_ID") -> str:
    if type(value) is not str or not _ID_RE.fullmatch(value) or ".." in value:
        raise ValueError(code)
    return value


def _validate_label(value: str) -> str:
    if type(value) is not str or not _LABEL_RE.fullmatch(value):
        raise ValueError("INVALID_MEMORY_LABEL")
    return value.casefold()


class StructuredMemory:
    """Manages Tier-1 ephemeral episode context, Tier-2 Owner personal memory, Tier-3 regime aggregates."""

    def __init__(self, store: TerminalStore, *, max_personal_entries: int = 500) -> None:
        self.store = store
        self.max_personal_entries = max_personal_entries

    # ------------------------------------------------------------------
    # Tier 1: Ephemeral Episode Working Context (keyed by episode_id, revision)
    # ------------------------------------------------------------------
    def put_episode_context(
        self,
        *,
        episode_id: str,
        revision: int,
        symbol: str | None,
        context: dict[str, Any],
        now_ms: int,
        ttl_ms: int = 86_400_000,
    ) -> dict[str, Any]:
        _validate_id(episode_id, "INVALID_EPISODE_ID")
        if type(revision) is not int or revision < 1:
            raise ValueError("INVALID_REVISION")
        if type(ttl_ms) is not int or not 1_000 <= ttl_ms <= 7 * _DAY_MS:
            raise ValueError("INVALID_TTL")
        expires_ms = now_ms + ttl_ms
        encoded = json.dumps(wire(context), sort_keys=True, separators=(",", ":"), allow_nan=False)
        with self.store.write() as db:
            db.execute(
                """INSERT INTO ai_episode_context(episode_id,revision,symbol,context_json,updated_ms,expires_ms)
                   VALUES (?,?,?,?,?,?)
                   ON CONFLICT(episode_id,revision) DO UPDATE SET
                     symbol=excluded.symbol,
                     context_json=excluded.context_json,
                     updated_ms=excluded.updated_ms,
                     expires_ms=excluded.expires_ms""",
                (episode_id, revision, symbol, encoded, now_ms, expires_ms),
            )
            db.execute("DELETE FROM ai_episode_context WHERE expires_ms <= ?", (now_ms,))
        return {
            "episode_id": episode_id,
            "revision": revision,
            "symbol": symbol,
            "updated_ms": now_ms,
            "expires_ms": expires_ms,
            "context": wire(context),
        }

    def get_episode_context(
        self, *, episode_id: str, revision: int | None = None, now_ms: int
    ) -> dict[str, Any] | None:
        _validate_id(episode_id, "INVALID_EPISODE_ID")
        with self.store.read() as db:
            if revision is not None:
                row = db.execute(
                    """SELECT episode_id,revision,symbol,context_json,updated_ms,expires_ms
                       FROM ai_episode_context
                       WHERE episode_id=? AND revision=? AND expires_ms>?""",
                    (episode_id, revision, now_ms),
                ).fetchone()
            else:
                row = db.execute(
                    """SELECT episode_id,revision,symbol,context_json,updated_ms,expires_ms
                       FROM ai_episode_context
                       WHERE episode_id=? AND expires_ms>?
                       ORDER BY revision DESC LIMIT 1""",
                    (episode_id, now_ms),
                ).fetchone()
        if row is None:
            return None
        return {
            "episode_id": row[0],
            "revision": row[1],
            "symbol": row[2],
            "context": json.loads(row[3]),
            "updated_ms": row[4],
            "expires_ms": row[5],
        }

    # ------------------------------------------------------------------
    # Tier 2: Owner-Approved Personal Trade Memory (zero autonomous AI writes)
    # ------------------------------------------------------------------
    def save_personal_memory(
        self,
        *,
        memory_id: str,
        category: str,
        lesson: str,
        now_ms: int,
        owner_approved: bool,
        symbol: str | None = None,
        tags: tuple[str, ...] | list[str] = (),
        error_pattern: str = "",
        linked_episode_id: str | None = None,
        linked_journal_id: str | None = None,
        origin: str = "OWNER_APPROVED",
        expires_ms: int | None = None,
    ) -> dict[str, Any]:
        """Persist Owner-approved personal memory. Strictly blocks autonomous AI writes."""
        if owner_approved is not True:
            raise PermissionError("OWNER_APPROVAL_REQUIRED_FOR_PERSONAL_MEMORY")
        _validate_id(memory_id, "INVALID_MEMORY_ID")
        clean_cat = _validate_label(category)
        if origin not in ("OWNER_APPROVED", "REVIEW_CORRECTED"):
            raise ValueError("INVALID_MEMORY_ORIGIN")
        if len(tags) > 12:
            raise ValueError("TOO_MANY_TAGS")
        clean_tags = sorted({_validate_label(t) for t in tags})
        clean_lesson = sanitize_text(lesson, max_len=600)
        if not clean_lesson:
            raise ValueError("MEMORY_LESSON_REQUIRED")
        clean_pattern = sanitize_text(error_pattern, max_len=300)
        if linked_episode_id is not None:
            _validate_id(linked_episode_id, "INVALID_LINKED_EPISODE_ID")
        if linked_journal_id is not None:
            _validate_id(linked_journal_id, "INVALID_LINKED_JOURNAL_ID")
        if expires_ms is not None and (type(expires_ms) is not int or expires_ms <= now_ms):
            raise ValueError("INVALID_MEMORY_EXPIRY")

        search_text = " ".join((clean_cat, *clean_tags, clean_lesson, clean_pattern)).casefold()
        search_tags = "|" + "|".join(clean_tags) + "|"
        tags_json = json.dumps(clean_tags)

        with self.store.write() as db:
            prior = db.execute(
                "SELECT created_ms FROM ai_personal_memory WHERE memory_id=?", (memory_id,)
            ).fetchone()
            created_ms = int(prior[0]) if prior is not None else now_ms
            db.execute(
                """INSERT INTO ai_personal_memory (
                     memory_id,category,symbol,tags_json,lesson,error_pattern,
                     linked_episode_id,linked_journal_id,origin,approved_by_owner,
                     created_ms,updated_ms,expires_ms,revoked,search_text,search_tags
                   ) VALUES (?,?,?,?,?,?,?,?,?,1,?,?,?,0,?,?)
                   ON CONFLICT(memory_id) DO UPDATE SET
                     category=excluded.category,
                     symbol=excluded.symbol,
                     tags_json=excluded.tags_json,
                     lesson=excluded.lesson,
                     error_pattern=excluded.error_pattern,
                     linked_episode_id=excluded.linked_episode_id,
                     linked_journal_id=excluded.linked_journal_id,
                     origin=excluded.origin,
                     updated_ms=excluded.updated_ms,
                     expires_ms=excluded.expires_ms,
                     revoked=0,
                     search_text=excluded.search_text,
                     search_tags=excluded.search_tags""",
                (
                    memory_id,
                    clean_cat,
                    symbol,
                    tags_json,
                    clean_lesson,
                    clean_pattern,
                    linked_episode_id,
                    linked_journal_id,
                    origin,
                    created_ms,
                    now_ms,
                    expires_ms,
                    search_text,
                    search_tags,
                ),
            )
            db.execute(
                """DELETE FROM ai_personal_memory WHERE memory_id IN (
                     SELECT memory_id FROM ai_personal_memory
                     ORDER BY updated_ms DESC, memory_id LIMIT -1 OFFSET ?
                   )""",
                (self.max_personal_entries,),
            )
        return {
            "memory_id": memory_id,
            "category": clean_cat,
            "symbol": symbol,
            "tags": clean_tags,
            "lesson": clean_lesson,
            "error_pattern": clean_pattern,
            "linked_episode_id": linked_episode_id,
            "linked_journal_id": linked_journal_id,
            "origin": origin,
            "approved_by_owner": True,
            "created_ms": created_ms,
            "updated_ms": now_ms,
            "expires_ms": expires_ms,
        }

    def revoke_personal_memory(self, memory_id: str, *, owner_approved: bool) -> bool:
        if owner_approved is not True:
            raise PermissionError("OWNER_APPROVAL_REQUIRED_FOR_PERSONAL_MEMORY")
        _validate_id(memory_id, "INVALID_MEMORY_ID")
        with self.store.write() as db:
            cur = db.execute(
                "UPDATE ai_personal_memory SET revoked=1 WHERE memory_id=?", (memory_id,)
            )
            return cur.rowcount > 0

    def retrieve_personal_memory(
        self,
        *,
        now_ms: int,
        keywords: str = "",
        tag: str | None = None,
        symbol: str | None = None,
        limit: int = 10,
        fenced: bool = True,
    ) -> list[dict[str, Any]]:
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("INVALID_MEMORY_LIMIT")
        terms = sanitize_text(keywords, max_len=200).casefold().split()[:8]
        tag_filter = f"|{_validate_label(tag)}|" if tag is not None else None
        filters = "".join(" AND instr(search_text, ?) > 0" for _ in terms)
        with self.store.read() as db:
            rows = db.execute(
                f"""SELECT memory_id,category,symbol,tags_json,lesson,error_pattern,
                           linked_episode_id,linked_journal_id,origin,created_ms,updated_ms,expires_ms
                    FROM ai_personal_memory
                    WHERE revoked=0
                      AND (expires_ms IS NULL OR expires_ms > ?)
                      AND (? IS NULL OR symbol=?)
                      AND (? IS NULL OR instr(search_tags, ?) > 0){filters}
                    ORDER BY updated_ms DESC, memory_id LIMIT ?""",
                (now_ms, symbol, symbol, tag_filter, tag_filter, *terms, limit),
            ).fetchall()

        results: list[dict[str, Any]] = []
        for row in rows:
            lesson = (
                fence_untrusted_text(row[4], source=f"personal_memory:{row[0]}.lesson")
                if fenced
                else row[4]
            )
            pattern = (
                fence_untrusted_text(row[5], source=f"personal_memory:{row[0]}.error_pattern")
                if (fenced and row[5])
                else row[5]
            )
            results.append(
                {
                    "memory_id": row[0],
                    "category": row[1],
                    "symbol": row[2],
                    "tags": json.loads(row[3]),
                    "lesson": lesson,
                    "error_pattern": pattern,
                    "linked_episode_id": row[6],
                    "linked_journal_id": row[7],
                    "origin": row[8],
                    "created_ms": row[9],
                    "updated_ms": row[10],
                    "expires_ms": row[11],
                    "untrusted_data_fenced": fenced,
                }
            )
        return results

    # ------------------------------------------------------------------
    # AI Runs Audit & Usage Summary
    # ------------------------------------------------------------------
    def record_ai_run(
        self,
        *,
        run_id: str,
        created_ms: int,
        prompt_sha256: str,
        provider: str,
        model: str,
        status: str,
        tool_rounds: int,
        tool_calls: int,
        token_usage_source: str,
        prompt_tokens: int | None,
        completion_tokens: int | None,
        total_tokens: int | None,
        estimated_cost_usdt: str | None,
        fallback_used: bool,
        linked_episode_id: str | None,
        symbol: str | None,
        advisory_summary: dict[str, Any],
    ) -> None:
        encoded = json.dumps(
            wire(advisory_summary), sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        with self.store.write() as db:
            db.execute(
                """INSERT OR REPLACE INTO ai_runs (
                     run_id,created_ms,prompt_sha256,provider,model,status,
                     tool_rounds,tool_calls,token_usage_source,prompt_tokens,
                     completion_tokens,total_tokens,estimated_cost_usdt,
                     fallback_used,linked_episode_id,symbol,advisory_summary_json
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    run_id,
                    created_ms,
                    prompt_sha256,
                    provider,
                    model,
                    status,
                    tool_rounds,
                    tool_calls,
                    token_usage_source,
                    prompt_tokens,
                    completion_tokens,
                    total_tokens,
                    estimated_cost_usdt,
                    1 if fallback_used else 0,
                    linked_episode_id,
                    symbol,
                    encoded,
                ),
            )

    def list_ai_runs(
        self, *, episode_id: str | None = None, symbol: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        with self.store.read() as db:
            rows = db.execute(
                """SELECT run_id,created_ms,prompt_sha256,provider,model,status,
                          tool_rounds,tool_calls,token_usage_source,prompt_tokens,
                          completion_tokens,total_tokens,estimated_cost_usdt,
                          fallback_used,linked_episode_id,symbol,advisory_summary_json
                   FROM ai_runs
                   WHERE (? IS NULL OR linked_episode_id=?) AND (? IS NULL OR symbol=?)
                   ORDER BY created_ms DESC LIMIT ?""",
                (episode_id, episode_id, symbol, symbol, limit),
            ).fetchall()
        return [
            {
                "run_id": r[0],
                "created_ms": r[1],
                "prompt_sha256": r[2],
                "provider": r[3],
                "model": r[4],
                "status": r[5],
                "tool_rounds": r[6],
                "tool_calls": r[7],
                "token_usage": {
                    "source": r[8],
                    "prompt_tokens": r[9],
                    "completion_tokens": r[10],
                    "total_tokens": r[11],
                },
                "estimated_cost_usdt": r[12],
                "fallback_used": bool(r[13]),
                "linked_episode_id": r[14],
                "symbol": r[15],
                "advisory_summary": json.loads(r[16]),
            }
            for r in rows
        ]

    def ai_usage_last_hour(self, now_ms: int) -> dict[str, Any]:
        window_start = now_ms - 3_600_000
        with self.store.read() as db:
            rows = db.execute(
                """SELECT token_usage_source, total_tokens, estimated_cost_usdt, fallback_used
                   FROM ai_runs WHERE created_ms > ? AND created_ms <= ?""",
                (window_start, now_ms),
            ).fetchall()
        if not rows:
            return {
                "runs_last_hour": 0,
                "fallback_runs_last_hour": 0,
                "tokens": None,
                "token_usage_source": "unknown",
                "cost": None,
            }
        non_fallback_unknown = any(r[0] == "unknown" and not r[3] for r in rows)
        counted_sources = {r[0] for r in rows if r[1] is not None}
        token_vals = [r[1] for r in rows if r[1] is not None]
        cost_vals = [Decimal(r[2]) for r in rows if r[2] is not None]
        if non_fallback_unknown or not counted_sources:
            source_label = "unknown"
        elif counted_sources == {"provider"}:
            source_label = "provider"
        else:
            source_label = "estimated"
        return {
            "runs_last_hour": len(rows),
            "fallback_runs_last_hour": sum(int(r[3]) for r in rows),
            "tokens": sum(token_vals) if token_vals else None,
            "token_usage_source": source_label,
            "cost": amount(sum(cost_vals, Decimal(0))) if cost_vals else None,
        }


# ----------------------------------------------------------------------
# Tier 3: Deterministic Rolling 7-30d Regime Aggregates (pure Decimal)
# ----------------------------------------------------------------------
def compute_regime_aggregates(config, now_ms: int, symbols: tuple[str, ...] | None = None) -> dict[str, Any]:
    """Derive deterministic rolling 7d and 30d regime aggregates from approved market_evidence."""
    target_symbols = symbols or config.symbols
    try:
        loaded = market_reader.markets(config, now_ms, target_symbols)
    except READ_ERRORS:
        return {"status": "UNAVAILABLE", "windows_days": [7, 30], "symbols": {}}

    per_symbol: dict[str, Any] = {}
    for sym in target_symbols:
        mkt = loaded.get(sym)
        if mkt is None:
            per_symbol[sym] = {"status": "UNAVAILABLE", "windows": {}}
            continue
        bars_4h = [
            b
            for b in mkt.bars.get("4h", ())
            if b.end_ms <= mkt.cutoff_ms and b.source.get("finality") == "COMPLETE"
        ]
        bars_1d = [
            b
            for b in mkt.bars.get("1d", ())
            if b.end_ms <= mkt.cutoff_ms and b.source.get("finality") == "COMPLETE"
        ]
        windows: dict[str, Any] = {}
        for days in (7, 30):
            cutoff_start = mkt.cutoff_ms - days * _DAY_MS
            frame_bars = [b for b in bars_4h if b.end_ms > cutoff_start]
            used_frame = "4h"
            if len(frame_bars) < 2:
                frame_bars = [b for b in bars_1d if b.end_ms > cutoff_start]
                used_frame = "1d"
            if not frame_bars:
                windows[f"{days}d"] = {"status": "UNAVAILABLE", "bars": 0}
                continue
            with localcontext() as ctx:
                ctx.prec = 40
                up_bars = sum(1 for b in frame_bars if b.close >= b.open)
                down_bars = len(frame_bars) - up_bars
                first_open = frame_bars[0].open
                last_close = frame_bars[-1].close
                ret_bps = (
                    ((last_close - first_open) / first_open * Decimal("10000")).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_EVEN
                    )
                    if first_open > 0
                    else Decimal("0")
                )
                avg_range_bps = (
                    sum(
                        (
                            (b.high - b.low) / b.open * Decimal("10000")
                            for b in frame_bars
                            if b.open > 0
                        ),
                        Decimal("0"),
                    )
                    / Decimal(len(frame_bars))
                ).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
                reg_state = (
                    core_regime(mkt.bars.get(used_frame, ()))["state"]
                    if len(mkt.bars.get(used_frame, ())) >= 30
                    else None
                )
            windows[f"{days}d"] = {
                "status": "AVAILABLE",
                "frame": used_frame,
                "bars": len(frame_bars),
                "up_bars": up_bars,
                "down_bars": down_bars,
                "net_return_bps": amount(ret_bps),
                "mean_bar_range_bps": amount(avg_range_bps),
                "core_regime": reg_state,
            }
        per_symbol[sym] = {
            "status": "AVAILABLE",
            "cutoff_ms": mkt.cutoff_ms,
            "source_publication_sha256": mkt.source["source_publication_sha256"],
            "windows": windows,
        }
    overall = (
        "AVAILABLE"
        if any(v["status"] == "AVAILABLE" for v in per_symbol.values())
        else "UNAVAILABLE"
    )
    return {"status": overall, "windows_days": [7, 30], "symbols": per_symbol}
