"""Read-only projection of point-in-time archive rows into the frozen B2 kernels."""

from dataclasses import dataclass, field
from decimal import Decimal
from functools import lru_cache
from hashlib import sha256
from importlib.resources import files
from itertools import pairwise

from quant_core import engine_v1, risk_v1, strategy_v1
from quant_core.model import DEFAULT_POLICY, STRATEGY, Bar, DecisionError, Market

from ._common import FRAMES, FUNDING_WIDTH, HOUR, ZERO, ResearchError, decimal, encode, exact
from .data_store import WARMUP_BARS
from .interfaces import Decision, EntrySignal, ExitPlan, StrategySpec, Target, TradeIntent

BASELINE_FUNNEL = (
    "REGIME_NOT_DIRECTIONAL",
    "ONE_HOUR_TREND_NOT_ALIGNED",
    "NO_FAMILY_MATCH",
    "TRIGGER_EXPIRED",
    "FILTER_REJECTED",
    "EXECUTABLE",
)
REFERENCE_MODEL = "B2_ARCHIVE_CLOSED_5M_PROXY_V1"
KERNELS = ("model.py", "strategy_v1.py", "risk_v1.py", "engine_v1.py")


def _kernel_digests():
    core = files("quant_core")
    return {name: sha256(core.joinpath(name).read_bytes()).hexdigest() for name in KERNELS}


@dataclass(frozen=True, slots=True)
class InstrumentModel:
    """Versioned research geometry; callers can supply a valid historical filter profile."""

    tick: Decimal = Decimal("0.01")
    lot_step: Decimal = Decimal("0.001")
    minimum_notional: Decimal = Decimal(5)
    minimum_price: Decimal = Decimal("0.01")
    maximum_price: Decimal = Decimal(0)
    minimum_quantity: Decimal = Decimal("0.001")
    maximum_quantity: Decimal = Decimal(1000000)

    def __post_init__(self):
        for key in (
            "tick",
            "lot_step",
            "minimum_notional",
            "minimum_price",
            "maximum_price",
            "minimum_quantity",
            "maximum_quantity",
        ):
            object.__setattr__(self, key, decimal(getattr(self, key)))
        if (
            self.tick <= 0
            or self.lot_step <= 0
            or min(self.minimum_notional, self.minimum_price, self.maximum_price) < 0
            or not 0 < self.minimum_quantity <= self.maximum_quantity
            or self.maximum_price != 0
            and self.maximum_price < self.minimum_price
        ):
            raise ResearchError("Invalid modeled instrument geometry")

    def core_values(self):
        def text(value):
            return format(value, "f")

        lot = {
            "minQty": text(self.minimum_quantity),
            "maxQty": text(self.maximum_quantity),
            "stepSize": text(self.lot_step),
        }
        return {
            "filters": {
                "PRICE_FILTER": {
                    "minPrice": text(self.minimum_price),
                    "maxPrice": text(self.maximum_price),
                    "tickSize": text(self.tick),
                },
                "LOT_SIZE": lot,
                "MARKET_LOT_SIZE": dict(lot),
                "MIN_NOTIONAL": {"notional": text(self.minimum_notional)},
            }
        }


DEFAULT_INSTRUMENT = InstrumentModel()


@lru_cache(maxsize=4096)
def _encode_row(identity, row):
    # The cached row retains the object while its id is a key. Identity also
    # keeps numerically equal Decimal representations from sharing provenance.
    payload = encode(row)
    return payload, sha256(payload.encode()).hexdigest()


def _snapshot_digest(snapshot):
    def series(rows):
        return "[" + ",".join(_encode_row(id(row), row)[0] for row in rows) + "]"

    # These are the canonical JSON keys and their established sorted order.
    bars = ",".join(
        encode(frame) + ":" + series(rows) for frame, rows in sorted(snapshot.bars.items())
    )
    payload = (
        '{"bars":{'
        + bars
        + '},"decision_ms":'
        + str(snapshot.decision_ms)
        + ',"funding":'
        + series(snapshot.funding)
        + ',"oi":'
        + series(snapshot.oi)
        + ',"symbol":'
        + encode(snapshot.symbol)
        + "}"
    )
    return sha256(payload.encode()).hexdigest()


def _core_bar(row):
    _, payload = _encode_row(id(row), row)
    return Bar(
        row.open_ms,
        row.close_ms,
        row.open,
        row.high,
        row.low,
        row.close,
        row.volume,
        {
            "receipt_id": int(payload[:15], 16),
            "revision": 1,
            "source_row_sha256": payload,
            "source_available_venue_ms": row.available_ms,
            "evidence": "OFFLINE_ARCHIVE_FINAL_BAR",
        },
    )


def _warmth(snapshot):
    for frame, width in FRAMES.items():
        rows = snapshot.bars.get(frame, ())
        if len(rows) < WARMUP_BARS:
            return "FEATURE_WARMUP", frame
        end = snapshot.decision_ms // width * width
        if any(
            row.close_ms != end - index * width
            for index, row in enumerate(reversed(rows[-WARMUP_BARS:]))
        ):
            return "DATA_GAP", frame
    return None


@exact
def to_core_market(snapshot, instrument=DEFAULT_INSTRUMENT):
    """Supply only PIT history and explicitly modeled microstructure to Core."""
    warmth = _warmth(snapshot)
    if warmth is not None:
        raise ResearchError(f"{warmth[0]}: {warmth[1]}")
    now = snapshot.decision_ms
    price = snapshot.bars["5m"][-1].close
    row = [format(price, "f"), format(DEFAULT_POLICY.reference_base, "f")]
    last_funding = snapshot.funding[-1] if snapshot.funding else None
    oi = snapshot.oi
    contexts = {
        "instrument": instrument.core_values(),
        "quote": {"bidPrice": price, "askPrice": price},
        "mark": {
            "markPrice": price,
            "indexPrice": price,
            "lastFundingRate": last_funding.rate if last_funding else ZERO,
            "nextFundingTime": (now // FUNDING_WIDTH + 1) * FUNDING_WIDTH,
        },
        "depth": {"bids": [row.copy()], "asks": [row.copy()]},
        "funding": {
            "rows": [
                {"source_ms": f.funding_time_ms, "fundingRateType": "Regular"}
                for f in snapshot.funding
            ]
        },
        "oi": {"openInterest": oi[-1].sum_open_interest if oi else None},
        "oi_history": {
            "period_ms": FRAMES["5m"],
            "rows": [
                {"source_ms": f.create_time_ms, "sumOpenInterest": f.sum_open_interest} for f in oi
            ],
            "omitted_periods": [
                {
                    "after_ms": a.create_time_ms,
                    "before_ms": b.create_time_ms,
                    "missing_periods": (b.create_time_ms - a.create_time_ms) // FRAMES["5m"] - 1,
                }
                for a, b in pairwise(oi)
                if b.create_time_ms - a.create_time_ms >= 2 * FRAMES["5m"]
            ],
        },
    }
    bars = {
        frame: tuple(_core_bar(bar) for bar in snapshot.bars[frame][-WARMUP_BARS:])
        for frame in FRAMES
    }
    source = {
        "source_publication_sha256": _snapshot_digest(snapshot),
        "source_lane": REFERENCE_MODEL,
        "historical_l2_bookticker_available": False,
    }
    context = {name: {"values": values, "receipt_id": now} for name, values in contexts.items()}
    return Market(snapshot.symbol, now, now, source, bars, context, True)


@dataclass
class _Episode:
    core: dict
    hard_stop: Decimal
    trigger_ms: int | None = None
    first_targets: list | None = None
    reported_filters: set[tuple[str, ...]] = field(default_factory=set)

    @property
    def id(self):
        return self.core["episode_id"]


class BaselineB2:
    """Evaluate at closed 5m boundaries, trade the first modeled eligible point per episode."""

    def __init__(self, instrument=DEFAULT_INSTRUMENT):
        self.instrument = instrument
        self.spec = StrategySpec(
            STRATEGY,
            "1",
            "quant_core.strategy_v1.regime",
            ("quant_core.strategy_v1.setup_candidates",),
            "quant_core.strategy_v1.trigger+quant_core.risk_v1.market_plan",
            "quant_core.risk_v1.prices+archive-simulator-v1",
            {
                "policy": DEFAULT_POLICY.data(),
                "pricing_model": REFERENCE_MODEL,
                "instrument": instrument,
                "warmup_bars": WARMUP_BARS,
                "frozen_kernel_sha256": _kernel_digests(),
            },
            warmup_bars={frame: WARMUP_BARS for frame in FRAMES},
        )
        self._episodes: dict[str, _Episode] = {}
        self._last_hour: dict[str, int] = {}
        self._last_hole: dict[str, tuple[str, str]] = {}

    def reset(self, symbol):
        self._episodes.pop(symbol, None)

    @exact
    def evaluate(self, snapshot):
        symbol, now = snapshot.symbol, snapshot.decision_ms
        events = []

        def report(code, reasons=(), episode_id=None, intent=None):
            events.append(Decision(symbol, now, code, tuple(reasons), episode_id, intent))

        if hole := self._history_gap(snapshot):
            self.reset(symbol)
            if self._last_hole.get(symbol) != hole:
                report(hole[0], (hole[1],))
                self._last_hole[symbol] = hole
            return tuple(events)
        self._last_hole.pop(symbol, None)
        episode = self._episodes.get(symbol)
        hour = snapshot.bars["1h"][-1].close_ms
        if episode is None and self._last_hour.get(symbol) == hour:
            return ()
        market = self._project(snapshot)
        if episode is None:
            self._last_hour[symbol] = hour
            try:
                candidates, diagnostics = self._setup_candidates(market)
            except DecisionError as exc:
                report(
                    "FEATURE_WARMUP" if exc.code == "FEATURE_WARMUP" else "FILTER_REJECTED",
                    (exc.code,),
                )
                return tuple(events)
            if not candidates:
                reason = diagnostics["screen"]
                code = (
                    "TRIGGER_EXPIRED"
                    if reason == "SIGNAL_K_TOO_OLD_FOR_INDEPENDENT_TRIGGER"
                    else reason
                )
                report(code, (reason,))
                return tuple(events)
            selected = candidates[0]
            if reason := self._setup_filter(snapshot, selected):
                report("REGIME_NOT_DIRECTIONAL", (reason,))
                return tuple(events)
            filters = risk_v1.filters(self.instrument.core_values())
            episode = _Episode(selected, risk_v1.prices(selected, filters)[2])
            self._episodes[symbol] = episode
            report("SETUP_CANDIDATE", (selected["family"],), episode.id)

        core = episode.core
        if now >= core["expires_at_ms"] or (
            episode.trigger_ms is None and now > core["trigger_deadline_ms"]
        ):
            reason = (
                "EPISODE_EXPIRED" if now >= core["expires_at_ms"] else "TRIGGER_DEADLINE_PASSED"
            )
            report(
                "TRIGGER_EXPIRED" if episode.trigger_ms is None else "EPISODE_EXPIRED",
                (reason,),
                episode.id,
            )
            self.reset(symbol)
            return tuple(events)

        hit_stop, hit_target = engine_v1.crossed_levels(
            market,
            core,
            {
                "first_hard_stop": episode.hard_stop,
                "first_targets": episode.first_targets,
                "first_trigger_evaluation_ms": episode.trigger_ms,
            },
        )
        regime = self._regime(market)
        if hit_stop or hit_target or regime["direction"] == -core["sign"]:
            reason = (
                "STRUCTURAL_INVALIDATION"
                if hit_stop
                else "MISSED_NO_CHASE"
                if hit_target
                else "OPPOSING_4H_REGIME"
            )
            report("FILTER_REJECTED", (reason,), episode.id)
            self.reset(symbol)
            return tuple(events)
        if not regime["direction"]:
            return tuple(events)
        if episode.trigger_ms is None:
            confirmed, _ = strategy_v1.trigger(core, market)
            if confirmed is None:
                return tuple(events)
            episode.trigger_ms = now
            report("TRIGGER_CONFIRMED", ("INDEPENDENT_15M_CONFIRMED",), episode.id)

        plan, reasons = self._risk(market, snapshot, episode)
        if reasons:
            if reasons not in episode.reported_filters:
                report("FILTER_REJECTED", reasons, episode.id)
                episode.reported_filters.add(reasons)
            if "MISSED_NO_CHASE" in reasons:
                self.reset(symbol)
            return tuple(events)

        entry = EntrySignal(
            episode.id,
            symbol,
            now,
            core["direction"],
            core["family"],
            regime["state"],
            plan["entry_low"],
            plan["entry_high"],
            core["expires_at_ms"],
        )
        exits = self._exit_plan(plan)
        report(
            "EXECUTABLE",
            ("MODELED_HISTORICAL_MARKET_SIDE",),
            episode.id,
            TradeIntent(entry, exits, core["structural_invalidation"]),
        )
        self.reset(symbol)
        return tuple(events)

    @staticmethod
    def _history_gap(snapshot):
        return _warmth(snapshot)

    def _project(self, snapshot):
        return to_core_market(snapshot, self.instrument)

    def _setup_candidates(self, market):
        return strategy_v1.setup_candidates(market, self.instrument.tick, DEFAULT_POLICY)

    def _regime(self, market):
        return strategy_v1.regime(market.bars["4h"])

    def _setup_filter(self, snapshot, selected):
        return None

    def _exit_plan(self, plan):
        targets = tuple(
            Target(row["label"], row["price"], fraction)
            for row, fraction in zip(plan["targets"], DEFAULT_POLICY.exit_fractions, strict=True)
            if row["price"] is not None
        )
        return ExitPlan(
            plan["hard_stop"],
            targets,
            plan["unit_stop_loss_usdt"],
            DEFAULT_POLICY.holding_hours * HOUR,
        )

    @staticmethod
    def _risk(market, snapshot, episode):
        if not snapshot.funding:
            return None, ("HISTORICAL_FUNDING_INPUT_MISSING",)
        pinned = {**episode.core, "hard_stop_unrounded": episode.hard_stop}
        try:
            plan, reasons = risk_v1.market_plan(
                market, pinned, DEFAULT_POLICY, episode.first_targets
            )
        except DecisionError as exc:
            return None, (exc.code,)
        if episode.first_targets is None:
            episode.first_targets = [
                {name: row[name] for name in ("label", "price", "status", "reason")}
                for row in plan["targets"]
            ]
        return plan, tuple(reasons)
