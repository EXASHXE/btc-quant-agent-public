"""S2-D bar-grid projection and continuous account replay. No sub-bar entries."""

from collections import Counter
from dataclasses import replace
from decimal import Decimal

from .._common import DAY, ZERO, exact
from . import oi_lifecycle as life
from .market import enforce_dev_window, project_data03_stream
from .oi_deleveraging import (
    CORE3_SPECS,
    DECISION_MS,
    DEFAULT_POLICY_CONFIG,
    DEV_CALENDAR,
    build_causal_states,
    detect_policy_signals,
    rebuild_oi_samples,
)
from .oi_preflight import _bars_from_stream
from .s2_sources import INVENTORY, PINS, ROOT, STEP, check

BLOCK = 28 * DAY
POLICIES = (
    "CANDIDATE_DUAL",
    "CONTROL_PRICE_DISPLACEMENT_ONLY",
    "CONTROL_OI_SHOCK_REVERT",
    "CONTROL_OI_SHOCK_CONTINUE",
    "CONTROL_CASH",
)


class DevTapeSource:
    """Use only after file seals and independent settlement clocks have been verified."""

    def get_tape(self, symbol, start_ms, end_ms):
        enforce_dev_window(start_ms, end_ms)
        check(symbol in CORE3_SPECS and end_ms - start_ms <= BLOCK + 3 * DAY, "block")

        def project(ds, cols, market="perp"):
            return project_data03_stream(
                ROOT / INVENTORY,
                symbol=symbol,
                market_type=market,
                dataset=ds,
                frame="settlement" if ds == "funding" else "5m",
                columns=cols,
                start_ms=start_ms,
                end_ms=end_ms if ds in ("funding", "oi_metrics") else end_ms - STEP,
                expected_manifest_sha256=PINS[INVENTORY],
            )

        prices = ("open", "high", "low", "close")
        perp = _bars_from_stream(project("klines", (*prices, "volume")))
        spot = _bars_from_stream(project("klines", prices, "spot"), with_volume=False)
        mark = _bars_from_stream(project("mark_klines", prices), with_volume=False)
        oi = project("oi_metrics", ("sum_open_interest",))
        raw = tuple(
            (int(r.create_time_ms), float(r.sum_open_interest), int(r.available_ms))
            for r in oi.data.itertuples()
        )
        fund = project("funding", ("funding_rate", "interval_hours"))
        coupons = tuple(
            life.FundingEvent(
                int(r.funding_time_ms), Decimal(str(r.funding_rate)), int(r.interval_hours)
            )
            for r in fund.data.itertuples()
        )
        check(
            all(b.available_ms == b.close_ms for b in (*perp, *mark))
            and all(r.available_ms == r.funding_time_ms for r in fund.data.itertuples()),
            "late execution",
        )
        return life.MarketTape(
            symbol,
            perp,
            spot,
            mark,
            raw,
            coupons,
            quality="CERTIFIED_DEV_SCENARIO",
            provenance=f"DATA03:{PINS[INVENTORY]}:{symbol}:5m:perp,mark,spot,oi,funding",
        )


@exact
def account(source, symbol, path, policy, clocks, emit, calendar=DEV_CALENDAR, block=BLOCK):
    """One S1 account across all blocks. Flush posting attribution only at flat boundaries."""
    check(
        path.activation_ms in (STEP, 2 * STEP) and policy in POLICIES and block % DECISION_MS == 0,
        "bar grid",
    )
    spec = CORE3_SPECS[symbol]
    tracker = life._ActiveEpisodeTracker(
        asset=spec,
        execution=path.execution,
        config=DEFAULT_POLICY_CONFIG,
        signals_by_ms={},
        last_origin_ms=calendar.last_origin_ms,
    )
    first, end = calendar.active_start_ms, calendar.terminal_bar_ms
    schedule = tuple(t for t in clocks if first <= t <= end)
    prefix = []
    bars = {}
    episodes = []
    daily = {}
    counters = Counter()
    suppressed = Counter()
    cash = peak = path.initial_cash
    drawdown = impact = capital = ZERO
    previous = None
    stream = None
    quality = None
    gap = None

    def flush(reason=None):
        nonlocal cash
        if not prefix:
            return
        result = life._reconcile_postings_and_episodes(
            steps=prefix,
            initial_cash=cash,
            submitted_meta=tracker.submitted_meta,
            suppressed_by_parent=suppressed,
            perp_by_close=bars,
            unsupported_reason=reason,
        )
        counters["unresolved_crossings"] += result[6]
        episodes.extend(result[-2])
        cash = prefix[-1].state.cash
        tracker.submitted_meta.clear()
        prefix.clear()
        bars.clear()

    def committed(step):
        nonlocal peak, drawdown, capital, impact, previous
        s = stream.committed = step.state
        t = step.record.time_ms
        if previous:
            capital += (previous.state.margin + previous.state.reserved) * (
                t - previous.record.time_ms
            )
        previous = step
        for post in step.postings:
            if post.delta:
                impact += post.delta * (post.price - post.reference)
        peak = max(peak, s.nav)
        drawdown = max(drawdown, 1 - s.nav / peak)
        daily[t // DAY] = s.nav
        if step.record.source.startswith("BAR:"):
            bars[t] = stream.audit.perp_by_close[t]
        prefix.append(step)
        if len(prefix) >= 2016 and not (s.quantity or s.orders):
            flush()

    def records():
        nonlocal stream, quality
        last_emit = None
        for start in range(first, end + 1, block):
            stop = min(start + block - STEP, end)
            warm = max(calendar.warmup_start_ms, start - 2 * DAY)
            tape = source.get_tape(symbol, warm, stop + 1)
            check(tape.symbol == symbol and not tape.extra_prints, "sub-bar tape")
            quality = tape.quality
            decision = ((start + DECISION_MS - 1) // DECISION_MS) * DECISION_MS
            # Replay the pre-block warmup decisions to preserve the four clean slots after gaps.
            context = max(
                (first + DECISION_MS - 1) // DECISION_MS * DECISION_MS, decision - 5 * DECISION_MS
            )
            states = build_causal_states(
                symbol=symbol,
                perp_bars=tape.perp_bars,
                mark_bars=tape.mark_bars,
                spot_bars=tape.spot_bars,
                oi_samples=rebuild_oi_samples(
                    tape.oi_raw, lag_ms=path.oi_lag_ms, cutoff_ms=calendar.end_ms
                ),
                oi_lag_ms=path.oi_lag_ms,
                decision_times_ms=range(context, stop + 1, DECISION_MS),
            )
            signals = detect_policy_signals(
                [st for st in states if st.decision_ms >= start],
                policy_kind=policy,
                previous_emission=last_emit,
            )
            tracker.signals_by_ms = {sig.decision_ms: sig for sig in signals}
            lower = start if start == first else start - STEP + 1
            audit = life._audit_execution_clock(tape, start_ms=lower, terminal_ms=stop)
            check(
                tuple(f.time_ms for f in audit.funding_events)
                == tuple(t for t in schedule if lower <= t <= stop),
                "funding clock",
            )
            stream = life._CausalRecordStream(
                tape=tape,
                audit=replace(audit, terminal_is_gap=stop == end and audit.terminal_is_gap),
                asset=spec,
                path=path,
                tracker=tracker,
                terminal_ms=end,
            )
            if previous:
                stream.committed = previous.state
            for row in stream:
                yield row
                if row.source.startswith("BAR:") and (
                    sig := tracker.signals_by_ms.get(row.time_ms)
                ):
                    counters[sig.disposition] += 1
                    if sig.disposition == "EMIT":
                        last_emit = sig
                        emit("origin", sig)
                    if sig.parent_episode_id:
                        suppressed[sig.parent_episode_id] += 1
            counters["flat_gaps"] += len(audit.execution_gaps)

    try:
        life.replay(
            records(),
            tracker,
            cash=cash,
            terms=life.Terms(
                spec.raw_tick,
                spec.lot,
                spec.initial_margin,
                spec.maintenance_margin,
                path.activation_ms,
                path.cancel_ms,
            ),
            execution=path.execution,
            funding_times=schedule,
            scenario=path.funding_ordering,
            on_step=committed,
        )
    except life.UnsupportedInterval as exc:
        gap = (exc.when, exc.reason)
    flush(gap[1] if gap else None)
    # A flat flush can precede the same bar’s signal and later cooldown follow-ups.
    for i, episode in enumerate(episodes):
        count = suppressed[episode.episode_id]
        if episode.suppressed_children != count:
            episodes[i] = replace(episode, suppressed_children=count)
    for item in tracker.displaced_occupied:
        emit("displaced", item)
    return {
        "quality": quality,
        "episodes": episodes,
        "daily": daily,
        "nav": None if gap else cash,
        "drawdown": drawdown,
        "unsupported": gap,
        "impact": impact,
        "capital_ms": capital,
        "counters": dict(counters),
        "displaced": len(tracker.displaced_occupied),
        "declines": tracker.declined_reasons,
    }
