from concurrent.futures import ThreadPoolExecutor
import sqlite3

from quant_agent_bridge.proactive_analysis import (
    AnalysisApproval, AnalysisQueue, FakeAnalysisAdapter, consume, plan_scan, SUMMARY_MS,
)

DAY = 1_735_689_600_000
PIN = "c" * 64
DESTINATION = "test-chat"
APPROVAL = AnalysisApproval("fixture", "fixture-model", DESTINATION, PIN, DAY, DAY + 172_800_000, True)


def market(tick, status="WATCH", *, card_id="a" * 64, reasons=None):
    return {
        "card_id": card_id, "symbol": "BTCUSDT", "evaluated_ms": tick + 15000,
        "episode_id": "episode-1", "evidence": "PERSONAL_PUBLIC_MARKET_GENUINE", "strategy_evaluated": True,
        "episode_state": "CANDIDATE", "market_status": status, "reasons": reasons or ["WAITING_TRIGGER"],
        "evaluation_receipt": {"source_lane": "PERSONAL_PUBLIC_MARKET_GENUINE",
                               "source_origin": "PERSONAL_TRANSPORT_V3", "source_published_venue_ms": tick + 15000,
                               "bar_cutoff_venue_ms": tick + 10000, "source_scan_id": 12,
                               "source_publication_sha256": "b" * 64},
    }


def test_plan_semantics_coalescing_and_stale_suppression(private_state):
    tick = DAY + 300_000
    card = market(tick)
    plan = plan_scan(private_state, previous=[], cards=[card], tick_ms=tick, summary=False, now_ms=tick + 18000)
    assert [event["code"] for event in plan["events"]] == ["NEW_WATCH"]
    current = market(tick + 300_000, card_id="d" * 64)
    args = {"tick_ms": tick + 300_000, "summary": False, "now_ms": tick + 318000}
    assert not plan_scan(private_state, previous=[card], cards=[current], **args)["events"]
    assert not plan_scan(private_state, previous=[], cards=[card], **args)["events"]
    current["market_status"] = "EXECUTABLE"
    event = plan_scan(private_state, previous=[card], cards=[current], **args)["events"][0]
    assert event["code"] == "FIRST_EXECUTABLE" and event["important"]
    current["evidence"] = "SYNTHETIC_QA_ONLY"
    assert not plan_scan(private_state, previous=[], cards=[current], **args)["facts"]
    summary = plan_scan(private_state, previous=[card], cards=[market(DAY, "NO_SETUP")],
                        tick_ms=DAY, summary=True, now_ms=DAY + 18000)
    assert [event["code"] for event in summary["events"]] == ["FOUR_HOUR_SUMMARY"]
    assert summary["missing_symbols"] == ["ETHUSDT", "SOLUSDT"]


def job(queue, tick, kind, offset=0):
    event = {"id": f"evt-{tick}-{kind}", "code": kind, "symbol": "BTCUSDT", "important": kind == "RISK"}
    plan = {"tick_ms": tick, "facts": [{"symbol": "BTCUSDT", "as_of_ms": tick + 20000}],
            "events": [event], "missing_symbols": []}
    return queue.enqueue(plan, release_sha=PIN, destination=DESTINATION, now_ms=tick + offset)


def test_daily_reservations_include_failed_calls_and_preserve_summaries(private_state):
    queue = AnalysisQueue(private_state)
    summaries = ordinary = extra = 0
    for index in range(288):
        tick = DAY + index * 300_000
        kind = "FOUR_HOUR_SUMMARY" if tick % SUMMARY_MS == 0 else "WATCH" if index < 50 else "RISK"
        job(queue, tick, kind)
        row, state = queue.reserve(APPROVAL, tick + 20_000)
        if row is not None:
            queue.finish(tick, "MODEL_ATTEMPTED", "MODEL_FAILED")
            with sqlite3.connect(queue.path) as db:
                bucket = db.execute("SELECT bucket FROM jobs WHERE tick=?", (tick,)).fetchone()[0]
            summaries += bucket == "SUMMARY"
            ordinary += bucket == "ORDINARY"
            extra += bucket == "IMPORTANT"
        else:
            assert state == "SUPPRESSED_BUDGET"
    assert (summaries, ordinary, extra) == (6, 24, 30)
    tick = DAY + 86_400_000
    job(queue, tick, "FOUR_HOUR_SUMMARY")
    assert queue.reserve(APPROVAL, tick + 20_000)[1] == "MODEL_ATTEMPTED"


def test_concurrent_claim_crash_and_unknown_delivery_have_no_retry(private_state):
    queue = AnalysisQueue(private_state)
    tick = DAY + 300_000
    job(queue, tick, "RISK")
    now = tick + 30000
    with ThreadPoolExecutor(2) as pool:
        states = list(pool.map(lambda _: queue.reserve(APPROVAL, now)[1], range(2)))
    assert sorted(states) == ["IDLE", "MODEL_ATTEMPTED"]
    assert queue.reserve(APPROVAL, now + 120_000)[1] == "IDLE"
    with sqlite3.connect(queue.path) as db:
        assert db.execute("SELECT state FROM jobs").fetchone()[0] == "UNKNOWN_MODEL"
    assert job(queue, tick, "RISK") == "DUPLICATE_SCAN"
    tick += 300_000
    job(queue, tick, "RISK")
    calls = []

    def adapter(plan, **kwargs):
        calls.append(kwargs)
        return {"labels": ["REVIEW_MARKET_RISK"], "usage": None}

    def deliver(_advisory, *, destination, logical_id):
        assert destination == DESTINATION and len(logical_id) == 64
        raise OSError("mock lost ack")

    kwargs = {"approve": lambda: APPROVAL, "adapter": FakeAnalysisAdapter("fixture", "fixture-model", adapter),
              "deliver": deliver, "clock_ms": lambda: tick + 30_000}
    assert consume(queue, **kwargs) == "UNKNOWN_DELIVERY"
    assert consume(queue, **kwargs) == "IDLE"
    assert len(calls) == 1 and calls[0]["retry"] == 0 and calls[0]["timeout_seconds"] == 90
    assert consume(None, approve=None, adapter=None, deliver=None) == "PROVIDER_ADAPTER_UNVERIFIED"


def test_96_no_setup_normal_ticks_only_produce_six_summaries(private_state):
    from quant_agent_bridge.proactive_analysis import delivery_selection

    previous = []
    sent = 0
    summaries = 0
    for index in range(96):
        tick = DAY + index * 900_000
        card = market(tick, "NO_SETUP", card_id=f"{index:064x}")
        summary = tick % SUMMARY_MS == 0
        plan = plan_scan(private_state, previous=previous, cards=[card], tick_ms=tick,
                         summary=summary, now_ms=tick + 18_000)
        selection = delivery_selection(plan, [card])
        sent += len(selection)
        summaries += len(plan["events"])
        if summary:
            assert selection[0][1][0]["code"] == "FOUR_HOUR_SUMMARY"
        else:
            assert not selection
        previous.append(card)
    assert (sent, summaries) == (6, 6)


def test_semantic_transitions_ignore_quote_noise_and_allow_legitimate_recurrence(private_state):
    from quant_agent_bridge.proactive_analysis import delivery_selection

    history = []

    def step(index, status, reason, *, low="100.0", high="110", regime=1,
             episode="episode-1", want=None):
        tick = DAY + index * 300_000
        card = market(tick, status, card_id=f"{index:064x}", reasons=[reason])
        card.update(episode_id=episode, plan={"entry_low": low, "entry_high": high},
                    current_regime_4h={"direction": regime},
                    card_context={"quote": {"values": {"bidPrice": str(index)}}})
        plan = plan_scan(private_state, previous=history, cards=[card], tick_ms=tick, summary=False,
                         now_ms=tick + 18_000)
        history.append(card)
        assert [event["code"] for event in plan["events"]] == (want or [])
        assert bool(delivery_selection(plan, [card])) == bool(want)
        return plan["events"]

    step(1, "WATCH", "INDEPENDENT_15M_PENDING", want=["NEW_WATCH"])
    step(2, "WATCH", "WICK_ONLY_BREAKOUT", low="100.000")
    step(3, "EXECUTABLE", "MARKET_SIDE_ELIGIBLE_GENUINE", want=["FIRST_EXECUTABLE"])
    step(4, "EXECUTABLE", "MARKET_SIDE_ELIGIBLE_GENUINE")
    first = step(5, "WATCH", "REFERENCE_DEPTH_INSUFFICIENT", want=["BLOCKER_CHANGE"])
    step(6, "WATCH", "REFERENCE_DEPTH_INSUFFICIENT")
    step(7, "EXECUTABLE", "MARKET_SIDE_ELIGIBLE_GENUINE", want=["BLOCKER_CHANGE"])
    second = step(8, "WATCH", "REFERENCE_DEPTH_INSUFFICIENT", want=["BLOCKER_CHANGE"])
    assert first[0]["id"] != second[0]["id"]
    step(9, "WATCH", "REFERENCE_DEPTH_INSUFFICIENT", low="101", regime=0,
         want=["ENTRY_ZONE_CHANGE", "REGIME_CHANGE"])
    step(10, "INVALID", "STRUCTURAL_INVALIDATION", want=["INVALIDATION"])
    step(11, "INVALID", "STRUCTURAL_INVALIDATION")
    step(12, "WATCH", "INDEPENDENT_15M_PENDING", episode="episode-2", want=["NEW_WATCH"])


def test_summary_overlap_coalesces_per_symbol_and_field_requires_demonstration(private_state):
    from quant_agent_bridge.proactive_analysis import delivery_selection

    watch = market(DAY)
    quiet = market(DAY, "NO_SETUP", card_id="e" * 64) | {"symbol": "ETHUSDT"}
    plan = plan_scan(private_state, previous=[], cards=[watch, quiet], tick_ms=DAY, summary=True, now_ms=DAY + 18_000)
    picks = delivery_selection(plan, [watch, quiet])
    assert [[event["code"] for event in events] for _, events in picks] == [
        ["NEW_WATCH", "FOUR_HOUR_SUMMARY"], ["FOUR_HOUR_SUMMARY"],
    ]
    field = delivery_selection(plan, [watch, quiet], include_summary=False)
    assert [card["symbol"] for card, _ in field] == ["BTCUSDT"]
    demo = delivery_selection(plan, [watch, quiet], include_summary=False, field_id="f" * 64)
    assert [event["code"] for event in demo[1][1]] == ["FIELD_DEMONSTRATION"]


def native_plan(tick, *, summary=False, important=False):
    from hashlib import sha256

    card = market(tick, "NO_SETUP" if summary else "WATCH", card_id="a" * 64)
    card.update(episode_id=None if summary else "d" * 64, reasons=["WAITING_TRIGGER"])
    event = {"id": sha256(str(tick).encode()).hexdigest(),
             "code": "FOUR_HOUR_SUMMARY" if summary else "NEW_WATCH", "important": important}
    if not summary:
        event["symbol"] = "BTCUSDT"
    return {"tick_ms": tick, "facts": [{
        "symbol": "BTCUSDT", "card_id": card["card_id"], "card_sha": "e" * 64, "episode_id": card["episode_id"],
        "state": card["market_status"], "as_of_ms": tick + 20_000, "cutoff_ms": tick + 10_000,
        "publication_sha": "b" * 64, "context_sha": None, "source_sha": None, "context_status": "CONTEXT_ABSENT",
        "blockers": card["reasons"], "missing_features": {"all": "CONTEXT_ABSENT"},
    }], "events": [event], "missing_symbols": ["ETHUSDT", "SOLUSDT"] if summary else []}


def test_native_subordinate_caps_include_all_six_summaries_and_hold_across_clock_changes(private_state):
    queue = AnalysisQueue(private_state)
    counted = {"ORDINARY": 0, "IMPORTANT": 0, "SUMMARY": 0}
    for index in range(288):
        tick = DAY + index * 300_000
        summary = tick % SUMMARY_MS == 0
        queued = native_plan(tick, summary=summary, important=index > 15 and not summary)
        assert queue.enqueue(queued, release_sha=PIN, destination=DESTINATION, now_ms=tick + 20_000) == "PLANNED"
        claim, state = queue.reserve_native(APPROVAL, tick + 20_000, index * 300_000 + 20_000, "fixture")
        if claim is None:
            assert state == "NATIVE_RUN_BUDGET"
            continue
        run_id = f"run_{index:032x}"
        assert queue.native_admission(tick, run_id) == "ADMITTED"
        active = queue.native_active()
        assert queue.reserve_native(APPROVAL, tick + 20_000, index * 300_000 + 20_000, "fixture")[1] == "NATIVE_SLOT_OCCUPIED"
        counted[active["bucket"]] += 1
        queue.native_terminal(active, "FAILED", {"native_state": "failed"})
    assert counted == {"ORDINARY": 4, "IMPORTANT": 10, "SUMMARY": 6}
    next_day = DAY + 86_400_000
    queue.enqueue(native_plan(next_day, summary=True), release_sha=PIN, destination=DESTINATION, now_ms=next_day + 20_000)
    assert queue.reserve_native(APPROVAL, next_day + 20_000, 20_000, "fixture")[1] == "CLOCK_REGRESSION"
    assert queue.reserve_native(APPROVAL, next_day + 20_000, 86_420_000, "fixture")[1] == "NATIVE_RESERVED"
    assert queue.native_admission(next_day, None) == "ADMISSION_UNKNOWN"
    assert queue.reserve_native(APPROVAL, next_day + 120_000, 23, "new-boot")[1] == "NATIVE_SLOT_OCCUPIED"


def test_native_reservation_is_atomic_and_ledger_migration_rolls_back_without_reset(private_state, monkeypatch):
    import subprocess
    import sys
    from types import ModuleType

    # Load the immutable R2 implementation as a fixture. Its legacy schema,
    # attempts and old reader remain usable on code rollback.
    file = "packages/quant_agent_bridge/src/quant_agent_bridge/proactive_analysis.py"
    source = subprocess.check_output(["git", "show", f"03af5397311641b042daef0b808047fed0fcc18e:{file}"])
    legacy = ModuleType("quant_agent_bridge._r2_queue_fixture")
    monkeypatch.setitem(sys.modules, legacy.__name__, legacy)
    exec(compile(source, file, "exec"), legacy.__dict__)
    previous = legacy.AnalysisQueue(private_state)
    job(previous, DAY, "WATCH")
    row, state = previous.reserve(APPROVAL, DAY + 20_000)
    assert state == "MODEL_ATTEMPTED"
    previous.finish(row["tick"], "MODEL_ATTEMPTED", "MODEL_FAILED")
    migrated = AnalysisQueue(private_state)
    tick = DAY + 300_000
    migrated.enqueue(native_plan(tick), release_sha=PIN, destination=DESTINATION, now_ms=tick + 20_000)
    with ThreadPoolExecutor(4) as pool:
        reserved = list(pool.map(lambda _: migrated.reserve_native(APPROVAL, tick + 20_000, 320_000, "fixture")[1],
                                 range(4)))
    assert sorted(reserved) == ["NATIVE_RESERVED", "NATIVE_SLOT_OCCUPIED", "NATIVE_SLOT_OCCUPIED", "NATIVE_SLOT_OCCUPIED"]
    assert previous.reserve(APPROVAL, tick + 20_000)[1] == "IDLE"
    with sqlite3.connect(migrated.path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert db.execute("SELECT phase FROM native_runs").fetchone()[0] == "INTENT"
        assert db.execute("SELECT state,bucket FROM jobs WHERE tick=?", (DAY,)).fetchone() == ("MODEL_FAILED", "ORDINARY")


def test_five_symbol_universe_plan_scan_and_aggregate_summary_selection(private_state):
    from quant_agent_bridge.analysis_card import observation
    from quant_agent_bridge.proactive_analysis import delivery_selection
    from quant_transport.routes import DAILY_USE_SYMBOLS

    cards = [
        market(DAY, "NO_SETUP", card_id=f"{i + 1:064x}") | {"symbol": sym, "episode_id": None}
        for i, sym in enumerate(DAILY_USE_SYMBOLS)
    ]
    plan = plan_scan(
        private_state, previous=[], cards=cards, tick_ms=DAY, summary=True,
        now_ms=DAY + 18_000, symbols=DAILY_USE_SYMBOLS,
    )
    assert [f["symbol"] for f in plan["facts"]] == list(DAILY_USE_SYMBOLS)
    assert plan["missing_symbols"] == []
    obs = observation(plan)
    assert len(obs["facts"]) == 5 and obs["missing_symbols"] == []
    # Legacy mode selects 5 per-symbol summary cards; aggregate_summary mode omits per-symbol summaries.
    assert len(delivery_selection(plan, cards, aggregate_summary=False)) == 5
    assert delivery_selection(plan, cards, aggregate_summary=True) == []
    # Partial 3-of-5 scan reports missing HYPEUSDT/LINKUSDT accurately.
    partial_plan = plan_scan(
        private_state, previous=[], cards=cards[:3], tick_ms=DAY, summary=True,
        now_ms=DAY + 18_000, symbols=DAILY_USE_SYMBOLS,
    )
    assert partial_plan["missing_symbols"] == ["HYPEUSDT", "LINKUSDT"]
