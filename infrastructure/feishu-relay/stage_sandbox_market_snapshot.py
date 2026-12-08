#!/usr/bin/env python3
"""Stage a new, minimal public-market snapshot, never copying owner journals or credentials."""

import argparse
import json
import os
import shutil
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

from quant_agent_bridge.cli import product_facade
from quant_agent_bridge.facade import card_evidence
from quant_core.cli import read_s9_product_activation
from quant_core.journal import APP_ID, SCHEMA, Journal
from quant_core.model import digest
from quant_core.radar_runtime import radar_state_path
from quant_core.reader import CoreJournalReader
from quant_transport.routes import DAILY_USE_SYMBOLS


def require(condition, code):
    if not condition:
        raise ValueError(code)


def stage(source, target):
    source, target = Path(source), Path(target)
    require(
        source.is_absolute()
        and target.is_absolute()
        and source.resolve() == source
        and target.resolve() == target,
        "SNAPSHOT_PATH_INVALID",
    )
    if target.exists() or target.is_relative_to(source) or source.is_relative_to(target):
        raise ValueError("SNAPSHOT_PATH_INVALID")
    if read_s9_product_activation(source) is not None:
        raise ValueError("S9_SOURCE_NOT_DEFAULT_OFF")
    target.mkdir(mode=0o700)
    try:
        with closing(
            sqlite3.connect((source / "decision.sqlite").as_uri() + "?mode=ro", uri=True)
        ) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            policy = CoreJournalReader.schema(db)
            rows = []
            for symbol in DAILY_USE_SYMBOLS:
                row = db.execute(
                    "SELECT * FROM cards WHERE symbol=? ORDER BY as_of DESC LIMIT 1", (symbol,)
                ).fetchone()
                if row is not None:
                    card = json.loads(row["payload"])
                    require(card_evidence(card) == "GENUINE", "SNAPSHOT_CARD_NOT_GENUINE")
                    require(
                        CoreJournalReader._card(db, row["id"], policy) == card,
                        "SNAPSHOT_CARD_DIGEST",
                    )
                    rows.append((row, card))
            require(bool(rows), "SNAPSHOT_NO_CARDS")
            publications = {
                (
                    card["evaluation_receipt"]["source_scan_id"],
                    card["evaluation_receipt"]["source_publication_sha256"],
                )
                for _, card in rows
            }
            require(len(publications) == 1, "SNAPSHOT_MIXED_PUBLICATIONS")
            with sqlite3.connect(target / "decision.sqlite") as dst:
                dst.row_factory = sqlite3.Row
                for stmt in SCHEMA:
                    dst.execute(stmt)
                dst.execute(f"PRAGMA application_id={APP_ID}")
                dst.execute("PRAGMA user_version=1")
                dst.execute("INSERT INTO identity VALUES (?)", (policy,))
                for row, card in rows:
                    ep = card["episode_id"]
                    if (
                        ep
                        and not dst.execute("SELECT 1 FROM episodes WHERE id=?", (ep,)).fetchone()
                    ):
                        er = db.execute("SELECT * FROM episodes WHERE id=?", (ep,)).fetchone()
                        require(
                            er is not None
                            and CoreJournalReader._episode(db, ep, card["symbol"])
                            == json.loads(er["immutable"]),
                            "SNAPSHOT_EPISODE_INVALID",
                        )
                        dst.execute("INSERT INTO episodes VALUES (?,?,?,?,?)", tuple(er))
                    dst.execute("INSERT INTO cards VALUES (?,?,?,?,?,?,?,?)", tuple(row))
                    events = db.execute(
                        "SELECT * FROM events WHERE card_id=? AND kind='PUBLICATION'", (row["id"],)
                    ).fetchall()
                    require(len(events) == 1, "SNAPSHOT_PUBLICATION_EVENT_INVALID")
                    e = events[0]
                    detail = json.loads(e["payload"])
                    full = {
                        k: e[k] for k in ("kind", "card_id", "episode_id", "evidence", "prior_sha")
                    }
                    full.update(id=e["event_id"], detail=detail)
                    require(
                        digest(full) == e["sha"] and e["evidence"] == card["evidence"],
                        "SNAPSHOT_PUBLICATION_DIGEST",
                    )
                    Journal.add_event(
                        dst,
                        "PUBLICATION",
                        card,
                        detail,
                        identity=e["event_id"],
                        evidence=e["evidence"],
                    )
                for table in ("identity", "episodes", "cards", "events"):
                    for op in ("UPDATE", "DELETE"):
                        dst.execute(
                            f"CREATE TRIGGER lock_{table}_{op} BEFORE {op} ON {table} BEGIN SELECT RAISE(ABORT,'B2_APPEND_ONLY'); END"
                        )
            db.rollback()
        ctx = target / "radar-v2" / "card-context"
        ctx.parent.mkdir(mode=0o700)
        ctx.mkdir(mode=0o700)
        copied = 0
        for row, card in rows:
            f = radar_state_path(source) / "radar-v2" / "card-context" / f"{row['id']}.json"
            if f.exists():
                info = f.lstat()
                require(
                    stat.S_ISREG(info.st_mode)
                    and info.st_uid == os.geteuid()
                    and info.st_nlink == 1
                    and info.st_size <= 131072,
                    "SNAPSHOT_CONTEXT_FILE_INVALID",
                )
                shutil.copyfile(f, ctx / f.name)
                (ctx / f.name).chmod(0o400)
                copied += 1
        (target / "decision.sqlite").chmod(0o400)
        facade = product_facade(target)
        verified = facade.latest_cards()
        require(
            len(verified) == len(rows)
            and {c["card_id"] for c in verified} == {r["id"] for r, _ in rows},
            "SNAPSHOT_VERIFY_FAILED",
        )
        valid_contexts = sum(
            facade.market_context(card_id=c["card_id"])["context"] is not None for c in verified
        )
        with sqlite3.connect((target / "decision.sqlite").as_uri() + "?mode=ro", uri=True) as db:
            require(
                db.execute("SELECT count(*) FROM events WHERE kind!='PUBLICATION'").fetchone()[0]
                == 0,
                "SNAPSHOT_PRIVATE_EVENT_PRESENT",
            )
        print(
            json.dumps(
                {
                    "status": "PUBLIC_SNAPSHOT_READY",
                    "cards": len(verified),
                    "publication_scan": next(iter(publications))[0],
                    "contexts_copied": copied,
                    "contexts_verified": valid_contexts,
                    "manual_events": 0,
                    "private_databases": 0,
                    "history": "LATEST_CARDS_ONLY",
                },
                sort_keys=True,
            ),
            flush=True,
        )
    except BaseException:
        shutil.rmtree(target)
        raise


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--source", required=True, type=Path)
    p.add_argument("--target", required=True, type=Path)
    args = p.parse_args()
    stage(args.source, args.target)
