"""Publication-bound public chart projection outside the Feishu callback deadline."""
import json
import os
import tempfile
import time
from pathlib import Path
from threading import Lock, Thread
from types import SimpleNamespace

from quant_core import admission
from quant_core.collector import ORIGIN_GENUINE
from quant_core.model import Bar

from .market_summary_view import project_closed_price_history
from .public_history import make_projection, read_projected_bars


def project_publication(state, cards, target):
    """Rebuild one verified public publication, not historical revision chains.

    This projection is display-only. Never use it as a strategy or research
    input. Missing or noncontiguous frames remain missing.
    """
    if not cards:
        return 0
    state, target = Path(state), Path(target)
    r = cards[0]["evaluation_receipt"]
    identity = tuple(r[k] for k in ("source_scan_id", "source_publication_sha256",
                                    "bar_cutoff_venue_ms", "source_published_venue_ms"))
    if any(tuple(c["evaluation_receipt"][k] for k in (
        "source_scan_id", "source_publication_sha256", "bar_cutoff_venue_ms",
        "source_published_venue_ms")) != identity for c in cards):
        raise ValueError("PRODUCTION_HISTORY_MIXED_PUBLICATIONS")
    scan, sha, cutoff, visible = identity
    adapter = admission.CausalAdapter(state / "market_evidence.sqlite", lineage_origin=ORIGIN_GENUINE)
    projected = {}
    with adapter._publication(scan, None) as (db, row):
        publication, (_, _, receipts, cut, published, markets, reused) = adapter._validated_publication(db, row)
        if (row["sha256"], cut, published) != (sha, cutoff, visible):
            raise ValueError("PRODUCTION_HISTORY_PUBLICATION_BINDING")
        raw = admission.kline_receipts(receipts)
        warm = admission.publication_warmup_frames(publication)
        for card in cards:
            symbol = card["symbol"]
            if symbol not in markets:
                continue
            frames = {}
            for frame in ("4h", "1h", "15m"):
                candles = admission.frame_candles(symbol, frame, cutoff, raw, reused, warmup_frames=warm)
                # The already verified publication supplies the availability
                # bound. This is not a research revision-history certificate.
                frames[frame] = tuple(Bar(
                    c.open_ms, c.end_ms_exclusive, c.open, c.high, c.low, c.close, c.base_volume,
                    {"finality": "COMPLETE", "source_available_venue_ms": visible,
                     "source_row_sha256": row_sha, "raw_sha256": receipt.body_sha},
                ) for c, row_sha, receipt in candles if c.end_ms_exclusive <= cutoff)
            market = SimpleNamespace(source={"source_publication_sha256": sha},
                                     cutoff_ms=cutoff, evaluated_ms=visible, bars=frames)
            base = make_projection(card, market)
            if base is None:
                continue
            base["frames"] = {frame: value for frame in ("1h", "15m")
                              if (value := make_projection(card, market, frame=frame)) is not None}
            projected[symbol] = base
    if not projected:
        return 0
    fd, tmp = tempfile.mkstemp(prefix=".public-history-", suffix=".json", dir=target.parent)
    tmp = Path(tmp)
    try:
        os.fchmod(fd, 0o400)
        with os.fdopen(fd, "w") as handle:
            json.dump(projected, handle, sort_keys=True, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        for card in cards:
            entry = projected.get(card["symbol"])
            if entry:
                for frame in ("4h", *entry["frames"]):
                    if not read_projected_bars(tmp, card, frame=frame):
                        raise ValueError("PRODUCTION_HISTORY_VERIFY")
        os.replace(tmp, target)
        return sum(len(v["data"]["rows"]) + sum(len(f["data"]["rows"]) for f in v["frames"].values())
                   for v in projected.values())
    finally:
        tmp.unlink(missing_ok=True)


class HistoryRefresher:
    """One background refresh per new publication; never delay callback handling."""
    def __init__(self, facade, *, authorized, min_interval=5):
        self.facade = facade
        self.authorized = authorized
        self.interval = min_interval
        self.lock = Lock()
        self.last_check = 0.0
        self.last_publication = None

    def tick(self):
        now = time.monotonic()
        if now - self.last_check < self.interval or not self.lock.acquire(blocking=False):
            return
        self.last_check = now

        def work():
            try:
                if not self.authorized():
                    return
                cards = self.facade.latest_cards()
                if not cards:
                    return
                newest = max(cards, key=lambda c: (
                    c["evaluation_receipt"]["source_published_venue_ms"],
                    c["evaluation_receipt"]["source_scan_id"]))
                r = newest["evaluation_receipt"]
                keys = ("source_scan_id", "source_publication_sha256", "bar_cutoff_venue_ms",
                        "source_published_venue_ms")
                cards = [c for c in cards if all(c["evaluation_receipt"].get(k) == r[k] for k in keys)]
                publication = tuple(c["card_id"] for c in cards)
                if publication == self.last_publication and self.facade.public_history_path.is_file():
                    return
                if project_publication(self.facade.state, cards, self.facade.public_history_path):
                    self.last_publication = publication
            except (OSError, ValueError, KeyError):
                # Missing/stale projections are never substituted with another publication.
                return
            finally:
                self.lock.release()

        try:
            Thread(target=work, name="quant-production-public-history", daemon=True).start()
        except RuntimeError:
            self.lock.release()
            raise


def projected_history(path, card, frame):
    r = card.get("evaluation_receipt") or {}
    return project_closed_price_history(
        read_projected_bars(path, card, frame=frame), cutoff_ms=r.get("bar_cutoff_venue_ms"),
        published_ms=r.get("source_published_venue_ms"), max_bars=32, frame=frame)
