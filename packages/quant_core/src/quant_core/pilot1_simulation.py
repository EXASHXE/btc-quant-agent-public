"""J2 D0 portfolio allocation and causal taker simulation on the canonical safety ledger."""

from collections.abc import Callable
from dataclasses import asdict, dataclass
from decimal import Decimal as D

from .execution_kernel import (
    ZERO,
    DataDomain,
    ExecutionSafetyEngine,
    ExecutionSinkKind,
    IntentKind,
    LiquidityRole,
    ObservedFillRecord,
    ObservedFundingRecord,
    OrderType,
    SafetyEngineConfig,
    SignalIntent,
    TimeInForce,
)
from .execution_kernel.contracts import exact_decimal
from .execution_kernel.filters import (
    EffectiveFilterSpec,
    floor_qty_to_grid,
    resolve_effective_filter,
)
from .pilot1 import (
    COMBINED_CAP,
    HOUR,
    LEVERAGE,
    NET_CAP,
    PILOT_STRATEGIES,
    PRIMARY,
    SLEEVE_CAP,
    STEP,
    SYMBOLS,
    PilotStrategy,
)
from .strategy_contracts import require_contract
from .strategy_v2 import PositionLifecycleView, StrategyStateV2, parse_strict_decimal

IMPACT = {"ADVERSE_PROXY": D("5.0"), "BASE_PROXY": D("1.5")}


@dataclass
class Ticket:
    side: int
    target: D
    unit: D
    mark: D
    step: D
    minimum: D


@exact_decimal
def allocate(tickets, gross_a, gross, signed, leverage):
    """Pro-rate on one NAV, reflowing orders below the 25% floor after lot rounding."""
    pending = dict(sorted(tickets.items()))
    while pending:
        risk = {a: r.target for a, r in pending.items()}

        def scale(keys, room, demand, risk=risk):
            if demand > max(room, ZERO) + D("1e-35"):
                ratio = max(room, ZERO) / demand
                for a in keys:
                    risk[a] *= ratio

        def rounded(a, risk=risk):
            step = pending[a].step
            return (risk[a] // step) * step

        scale(pending, SLEEVE_CAP - gross_a, sum(risk.values()))
        scale(pending, COMBINED_CAP - gross, sum(risk.values()))
        scale(
            pending,
            LEVERAGE - leverage,
            sum(risk[a] * (r.mark / r.unit) for a, r in pending.items()),
        )
        for side in (1, -1):
            same = [a for a, r in pending.items() if r.side == side]
            offset = sum(rounded(a) for a, r in pending.items() if r.side != side)
            scale(same, NET_CAP - side * signed + offset, sum(risk[a] for a in same))
        failed = [a for a, r in pending.items() if rounded(a) < max(r.minimum, r.target * D(".25"))]
        if failed:
            for a in failed:
                del pending[a]
            continue
        if abs(signed + sum(r.side * rounded(a) for a, r in pending.items())) > NET_CAP + D(
            "1e-32"
        ):
            return {}
        return {a: (rounded(a), risk[a]) for a in pending}
    return {}


@dataclass
class Episode:
    side: int
    stop: D
    unit: D
    qty: D
    submit_ms: int
    entry: str = ""
    protection: str = ""
    exit_order: str = ""
    exit_ms: int = 0
    reason: str = ""
    opened_ms: int = 0
    reference_sum: D = ZERO
    filled: D = ZERO
    triggered: bool = False
    revision: int = 0


class PilotSimulation:
    """Consumes completed 5m slots. The ledger is the only cash and position book."""

    def __init__(
        self, strategy_id, start_ms, cost="ADVERSE_PROXY", *, engine=None,
        filter_resolver: Callable[[str, int], EffectiveFilterSpec | None] | None = None,
    ):
        self.filter_resolver = resolve_effective_filter if filter_resolver is None else filter_resolver
        self.plugin = (
            PILOT_STRATEGIES[strategy_id] if filter_resolver is None
            else PilotStrategy(strategy_id, filter_resolver)
        )
        self.bps = IMPACT[cost]
        self.states = {}
        self.active = {}
        self.last_ms = None
        self.decisions = []
        self.postings = []
        self.latest = {}
        self.shadow = strategy_id != PRIMARY
        if engine is None:
            engine = ExecutionSafetyEngine(
                SafetyEngineConfig(
                    run_id=f"pilot-{strategy_id}-{start_ms}",
                    strategy_hash=self.plugin.digest,
                    config_hash=cost,
                    sink=ExecutionSinkKind.SHADOW_SIM
                    if self.shadow
                    else ExecutionSinkKind.SYNTHETIC_LIVE,
                    initial_cash=D(10000),
                    max_gross_leverage=LEVERAGE,
                    sleeve_a_gross_cap_fraction=SLEEVE_CAP,
                    combined_ab_gross_cap_fraction=COMBINED_CAP,
                    max_lot_distortion=D(".75"),
                )
            )
            engine.bootstrap_and_reconcile(checkpoint_ns=start_ms * 1_000_000)
        require_contract(
            engine.config.sink
            == (ExecutionSinkKind.SHADOW_SIM if self.shadow else ExecutionSinkKind.SYNTHETIC_LIVE),
            "INVALID_PILOT_SINK",
        )
        self.engine = engine

    def checkpoint(self):
        return {
            "spec_sha256": self.plugin.digest,
            "last_ms": self.last_ms,
            "states": {a: s.to_json() for a, s in self.states.items()},
            "active": {a: asdict(ep) for a, ep in self.active.items()},
            "latest": self.latest,
            "decisions": [
                r
                for r in self.decisions
                if (
                    r["symbol"] in self.active
                    or self.states.get(r["symbol"])
                    and self.states[r["symbol"]].payload.get("pending_confirmation")
                )
                and r["origin_ms"] == self.states[r["symbol"]].payload["origin_ms"]
            ],
        }

    def restore(self, data):
        require_contract(data["spec_sha256"] == self.plugin.digest, "PILOT_SPEC_CHANGED")
        self.last_ms = data["last_ms"]
        self.states = {a: StrategyStateV2.from_json(s) for a, s in data["states"].items()}
        require_contract(
            all(s.spec_sha256 == self.plugin.digest for s in self.states.values()),
            "PILOT_SPEC_CHANGED",
        )
        self.latest = data["latest"]
        self.decisions = data["decisions"]
        for a, row in data["active"].items():
            self.active[a] = Episode(
                **{
                    k: D(v) if k in ("stop", "unit", "qty", "reference_sum", "filled") else v
                    for k, v in row.items()
                }
            )

    def _ns(self, t):
        return max(t * 1_000_000, self.engine._last_processing_ns + 1000)

    def _submit(self, a, kind, t, px, qty, marks, replace=""):
        ep = self.active[a]
        entry = kind == IntentKind.ENTRY
        protective = kind == IntentKind.PROTECTIVE_STOP
        ep.revision += 1
        ns = self._ns(t)
        intent = SignalIntent(
            strategy_hash=self.plugin.digest,
            signal_id=f"{a}:{ep.submit_ms}:{kind.value}:{ep.revision}",
            symbol=a,
            side=ep.side if entry else -ep.side,
            origin_ms=t,
            feature_asof_ms=t,
            decision_reference_px=px,
            decision_mark=marks[a],
            decision_mid=px,
            requested_risk_usdt=qty * ep.unit if entry else ZERO,
            target_qty=qty,
            stop_px=ep.stop if entry or protective else ZERO,
            exit_policy_id=self.plugin.spec_v2.parameters["exit_map"][a]["policy_kind"],
            sizing_policy_hash=self.plugin.digest,
            intent_kind=kind,
            order_type=OrderType.STOP_MARKET if protective else OrderType.MARKET,
            tif=TimeInForce.IOC if kind in (IntentKind.EXIT, IntentKind.FLATTEN) else TimeInForce.GTC,
            reduce_only=not entry,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            ttl_ms=None,
        )
        result = self.engine.admit_and_reserve_order(
            signal=intent,
            filter_spec=None if kind == IntentKind.FLATTEN else self.filter_resolver(a, t),
            now_ns=ns,
            child_seq=ep.revision,
            replaces_order_id=replace or None,
            marks=marks,
            entry_impact_bps=self.bps,
            entry_fee_bps=D(5),
            quantize_stop=False,
        )
        if not result.admitted or result.order_request.qty != qty:
            raise ValueError(f"Pilot admission mismatch {a} {t} {kind} {result.detail}")
        cid = result.client_order_id
        self.engine.mark_submitted(cid, submit_ns=ns + 100)
        self.engine.on_order_ack(cid, ack_ns=ns + 200, exchange_event_ns=ns + 200)
        return cid

    def _cancel(self, cid, t):
        if cid and self.engine.orders[cid].remaining_qty:
            ns = self._ns(t)
            self.engine.request_cancel(cid, cancel_request_ns=ns)
            self.engine.on_cancel_ack(cid, cancel_ack_ns=ns + 100, exchange_event_ns=ns + 100)

    def _record(self, t, a, phase, qty, reference, price, fee=ZERO, funding=ZERO):
        self.postings.append(
            {
                "time_ms": t,
                "symbol": a,
                "phase": phase,
                "qty": qty,
                "reference": reference,
                "price": price,
                "fee": fee,
                "funding": funding,
                "cash": self.engine.cash,
            }
        )

    def _row(self, a):
        return next(
            r
            for r in reversed(self.decisions)
            if r["symbol"] == a and r["origin_ms"] == self.states[a].payload["origin_ms"]
        )

    def _fill(self, a, phase, t, ref, cap, marks, *, at_mark=False):
        ep = self.active[a]
        cid = {"OPEN": ep.entry, "EXIT": ep.exit_order, "PROTECTIVE": ep.protection}[phase]
        order = self.engine.orders[cid]
        qty = min(cap[a], order.remaining_qty)
        if not qty:
            return
        side = order.side
        price = ref if at_mark else ref * (1 + side * self.bps / 10000)
        fee = qty * (price * D(".0005"))
        ns = self._ns(t)
        self.engine.on_fill(
            ObservedFillRecord(
                f"{cid}:{t}",
                cid,
                a,
                side,
                ns,
                price,
                qty,
                side,
                LiquidityRole.TAKER,
                fee,
                "USDT",
                fee,
                ref,
                reference_px=ref,
                exchange_event_ns=ns,
                receive_ns=ns,
            )
        )
        self._record(t, a, phase, side * qty, ref, price, fee)
        cap[a] -= qty
        if phase == "OPEN":
            ep.opened_ms = ep.opened_ms or t
            ep.filled += qty
            ep.reference_sum += qty * ref
            if ep.filled == ep.qty:
                ep.entry = ""
        live = abs(self.engine.positions[a])
        old = ep.protection
        if live and (not old or self.engine.orders[old].remaining_qty != live):
            ep.protection = self._submit(a, IntentKind.PROTECTIVE_STOP, t, ref, live, marks, old)
            self._cancel(old, t)
        if not live:
            self._cancel(old, t)
            self._cancel(ep.exit_order, t)
            self._cancel(ep.entry, t)
            self._row(a)["exit_reason"] = ep.reason or phase
            del self.active[a]

    def cancel_entry(self, symbol, t):
        ep = self.active[symbol]
        self._cancel(ep.entry, t)
        ep.entry = ""
        if not ep.filled:
            self._row(symbol)["exit_reason"] = "NONFILL"
            del self.active[symbol]

    @exact_decimal
    def flatten(self, t):
        positions = {a: qty for a, qty in self.engine.positions.items() if qty}
        require_contract(positions.keys() <= self.active.keys(), "UNTRACKED_PILOT_POSITION")
        marks = {
            a: parse_strict_decimal(self.engine.last_marks[a], "mark", positive=True)
            for a in positions
        }
        for a, ep in sorted(self.active.items()):
            self._cancel(ep.entry, t)
            self._cancel(ep.exit_order, t)
            ep.entry = ep.exit_order = ""
            ep.reason = "OWNER_FLATTEN"
            if a in positions:
                qty = abs(positions[a])
                ep.exit_order = self._submit(a, IntentKind.FLATTEN, t, marks[a], qty, marks)
                self._fill(a, "EXIT", t, marks[a], {a: qty}, marks, at_mark=True)
            else:
                self._cancel(ep.protection, t)
                self._row(a)["exit_reason"] = ep.reason
                del self.active[a]
        for a, state in tuple(self.states.items()):
            if state.payload.get("pending_confirmation"):
                del self.states[a]
        self.latest.clear()
        return tuple(sorted(positions))

    def _match(self, frame, marks, funding):
        now = frame.bar_cutoff_ms
        start = now - STEP
        cap = {}
        bars = {}
        for a, ep in sorted(self.active.items()):
            previous, b = frame.bars[a]["5m"][-2:]
            require_contract(
                previous.end_ms == b.open_ms == start and b.end_ms == now, "PILOT_5M_GAP"
            )
            bars[a] = b
            eff = self.filter_resolver(a, start)
            require_contract(eff is not None, "PILOT_FILTER_UNAVAILABLE")
            cap[a] = (
                floor_qty_to_grid(previous.volume * D(".1"), eff.effective_grid)
                if b.volume
                else ZERO
            )
            if ep.entry and start >= ep.submit_ms + 1000:
                if (b.open - ep.stop) * ep.side > 0:
                    self._fill(a, "OPEN", start, b.open, cap, {a: b.open})
                # Cancellation is requested at the first eligible close. The next
                # open still precedes the 3s acknowledgement.
                if ep.entry and (
                    start >= ep.submit_ms + 2 * STEP or (b.open - ep.stop) * ep.side <= 0
                ):
                    self.cancel_entry(a, start + 3000)
            elif ep.exit_order and start >= ep.exit_ms + 1000:
                self._fill(a, "EXIT", start, b.open, cap, {a: b.open})

        def protect(a, t):
            ep = self.active.get(a)
            if ep and ep.protection and bars[a].volume:
                probe = bars[a].low if ep.side == 1 else bars[a].high
                if ep.triggered or (probe - ep.stop) * ep.side <= 0:
                    ep.triggered = True
                    self._cancel(ep.entry, t)
                    self._cancel(ep.exit_order, t)
                    ep.entry = ep.exit_order = ""
                    self._fill(a, "PROTECTIVE", t, probe, cap, {a: probe})

        def settle(t, a, rate, mark):
            require_contract(start < t <= now and mark > 0, "PILOT_FUNDING_TIME")
            qty = self.engine.positions.get(a, ZERO)
            if qty:
                amount = -qty * mark * rate
                ns = self._ns(t)
                inserted = self.engine.on_funding_settlement(
                    ObservedFundingRecord(f"{a}:{t}", a, ns, qty, rate, mark, ns, amount)
                )
                require_contract(inserted, "DUPLICATE_FUNDING")
                self._record(t, a, "FUNDING", ZERO, mark, mark, funding=amount)

        for t, a, rate, mark in sorted(funding):
            if t != now:
                protect(a, t)
                settle(t, a, rate, mark)
        for side in (1, -1):
            for a in sorted(self.active):
                if self.active[a].side == side:
                    protect(a, now)
        for t, a, rate, mark in sorted(funding):
            if t == now:
                settle(t, a, rate, mark)
        self.engine.last_marks.update(marks)
        if now % (24 * HOUR) == 0:
            self.engine.on_utc_midnight_rollover(new_day_ns=self._ns(now), marks=marks)

    def _admit(self, entries, marks, now):
        nav = self.engine.marked_nav(marks)
        require_contract(nav > ZERO, "NONPOSITIVE_NAV")
        gross = signed = notional = ZERO
        for a, ep in sorted(self.active.items()):
            held = abs(self.engine.positions.get(a, ZERO))
            pending = self.engine.orders[ep.entry].remaining_qty if ep.entry else ZERO
            gross += (held + pending) * ep.unit
            signed += ep.side * (held + pending) * ep.unit
            notional += (held + pending) * marks[a]
        tickets = {}
        for a, d in sorted(entries.items()):
            side = 1 if d.direction == "LONG" else -1
            unit = abs(d.entry_price * (1 + side * self.bps / 10000) - d.stop_price)
            if side * (marks[a] - d.stop_price) <= 0:
                continue
            eff = self.filter_resolver(a, now)
            if eff is None:
                continue
            tickets[a] = Ticket(
                side,
                d.requested_risk_fraction,
                unit,
                marks[a],
                eff.lot_step * unit / nav,
                max(eff.min_qty, eff.min_notional / d.entry_price) * unit / nav,
            )
        grants = allocate(tickets, gross / nav, gross / nav, signed / nav, notional / nav)
        for a, (grant, ceiling) in grants.items():
            r = tickets[a]
            d = entries[a]
            eff = self.filter_resolver(a, now)
            require_contract(eff is not None, "PILOT_FILTER_UNAVAILABLE")
            qty = min(
                (grant / r.step).to_integral_value() * eff.lot_step,
                floor_qty_to_grid(ceiling * nav / r.unit, eff.effective_grid),
            )
            self._row(a).update(qty=qty, granted_risk=grant)
            ep = Episode(r.side, d.stop_price, r.unit, qty, now)
            self.active[a] = ep
            ep.entry = self._submit(a, IntentKind.ENTRY, now, d.entry_price, qty, marks)

    @exact_decimal
    def cycle(self, frame, marks, funding=(), *, admit=True):
        now = frame.bar_cutoff_ms
        require_contract(
            now % STEP == 0
            and (self.last_ms is None or now > self.last_ms)
            and (not self.active or now == self.last_ms + STEP),
            "STALE_OR_MISSING_PILOT_CYCLE",
        )
        marks = {a: parse_strict_decimal(marks[a], "mark", positive=True) for a in SYMBOLS}
        settlements = []
        for t, symbol, rate, mark in funding:
            require_contract(
                type(t) is int and now - STEP < t <= now and symbol in SYMBOLS, "PILOT_FUNDING_TIME"
            )
            settlements.append(
                (
                    t,
                    symbol,
                    parse_strict_decimal(rate, "funding_rate"),
                    parse_strict_decimal(mark, "funding_mark", positive=True),
                )
            )
        require_contract(
            len({(t, a) for t, a, _, _ in settlements}) == len(settlements), "DUPLICATE_FUNDING"
        )
        self._match(frame, marks, settlements)
        self.last_ms = now
        out = []
        entries = {}
        for a, ep in sorted(self.active.items()):
            if ep.filled and not ep.reason and not ep.triggered:
                # J2 X3_PROT uses the reference-price VWAP, before impact.
                position = PositionLifecycleView(
                    a,
                    "LONG" if ep.side == 1 else "SHORT",
                    ep.reference_sum / ep.filled,
                    abs(self.engine.positions[a]),
                    ep.filled,
                    ep.opened_ms,
                    now,
                    ep.stop,
                )
                d = self.plugin.evaluate_v2(frame, a, state=self.states[a], position=position)
                self.states[a] = d.next_state
                if d.decision_kind == "EXIT_INTENT":
                    ep.reason = d.reasons[0]
                    ep.exit_ms = now
                    ep.exit_order = self._submit(
                        a, IntentKind.EXIT, now, marks[a], position.remaining_qty, marks
                    )
                    out.append(d)
        for a in SYMBOLS:
            if a in self.states and self.states[a].payload.get("pending_confirmation"):
                d = self.plugin.evaluate_v2(frame, a, state=self.states[a])
                self.states[a] = d.next_state
                self._row(a)["confirmation"] = d.reasons[0]
                if d.decision_kind == "ENTRY_INTENT":
                    entries[a] = d
                out.append(d)
        if admit and now % (4 * HOUR) == 0:
            for a in self.plugin.raw_batch(frame):
                busy = a in self.active
                d = self.plugin.evaluate_v2(frame, a, state=None if busy else self.states.get(a))
                if d.decision_kind == "NO_ACTION":
                    continue
                self.decisions.append(
                    {
                        "origin_ms": now,
                        "symbol": a,
                        "side": 1 if d.direction == "LONG" else -1,
                        "batch_sync_count": d.batch_sync_count,
                        "uplift": d.filter_meta["uplift"],
                        "deferred_until_ms": None if busy else d.expiry_ms,
                        "confirmation": None,
                        "stop_price": None if busy else d.stop_price,
                        "requested_risk_fraction": d.requested_risk_fraction,
                        "granted_risk": ZERO,
                        "qty": ZERO,
                        "exit_reason": None,
                    }
                )
                if not busy:
                    self.states[a] = d.next_state
                    out.append(d)
                    if d.decision_kind == "ENTRY_INTENT":
                        entries[a] = d
        if entries:
            self._admit(entries, marks, now)
        for d in out:
            self.latest[d.symbol] = dict(
                d.to_canonical_dict(), as_of_ms=now, revision=d.next_state.state_version
            )
        return out
