from dataclasses import replace
from decimal import Decimal as D
from hashlib import sha256
from threading import Event
from zipfile import ZipFile

import pytest
from fixtures.generate import END_MS, START_MS
from test_simulator import SYMBOL, WIDTH, Scripted, bar, run
from test_validation_registry_report import command

from quant_research import _database, partitions
from quant_research._common import DAY, FRAMES, HOUR, ResearchError
from quant_research.costs import CostModel
from quant_research.data_store import DEV_ONLY, SEALED_FINAL_HOLDOUT, MarketTape, ResearchStore
from quant_research.downloader import (
    ArchiveObject,
    ArchiveUnavailable,
    _acquire,
    _download_schedule,
    archive_location,
    objects,
)
from quant_research.ingestion import ArchiveInput
from quant_research.interfaces import Target
from quant_research.metrics import calculate_metrics
from quant_research.partitions import (
    DEV_NAME,
    MANIFEST_NAME,
    build_partitioned_stores,
)
from quant_research.profiler import profile_archives, profile_download
from quant_research.records import MODELED_CONSERVATIVE_LAG
from quant_research.simulator import (
    CLOSED_5M_REFERENCE,
    FIXED_INITIAL_RISK,
    FIXED_NOTIONAL,
    NEXT_BAR_OPEN,
    SimulationConfig,
    Simulator,
)
from quant_research.validation import PACKAGE2_PARTITIONS, package2_plan, utc_ms


def test_execution_modes_share_signals_but_immediate_open_stop_differs():
    start = 5 * WIDTH
    rows = (bar(start), bar(start + WIDTH, low="94", high="111"), bar(start + 2 * WIDTH))
    options = {"start": start, "end": start + 3 * WIDTH, "costs": CostModel("0", "0", "0", "0")}
    closed = run(rows, execution_mode=CLOSED_5M_REFERENCE, **options)
    opened = run(rows, execution_mode=NEXT_BAR_OPEN, **options)
    assert closed.decisions == opened.decisions
    assert closed.trades == () and closed.canceled_entry_count == 1
    (trade,) = opened.trades
    assert trade.opened.time_ms == start and trade.exits[0].reason == "HARD_STOP"
    assert trade.exits[0].time_ms == start + WIDTH and opened.ambiguous_intrabar_count == 1
    closed_metrics, opened_metrics = map(calculate_metrics, (closed, opened))
    assert (
        closed_metrics["executable_signal_count"] == opened_metrics["executable_signal_count"] == 1
    )
    assert closed_metrics["fill_rate"] == 0 and opened_metrics["fill_rate"] == 1
    assert closed_metrics["conditional_expectancy_r"] is None
    for dimension, category in (("symbol", SYMBOL), ("family", "TREND_PULLBACK"), ("regime", "UP")):
        row = closed_metrics["attribution"][dimension][category]
        assert row["trade_count"] == 0 and row["executable_signal_count"] == 1
        assert row["unconditional_expectancy_r"] == 0
    assert closed_metrics["unconditional_expectancy_r"] == 0
    assert (
        opened_metrics["unconditional_expectancy_r"]
        == opened_metrics["conditional_expectancy_r"]
        == -1
    )


@pytest.mark.parametrize("mode", [CLOSED_5M_REFERENCE, NEXT_BAR_OPEN])
def test_delays_and_normalized_sizing(mode):
    start = 5 * WIDTH
    bars = [bar(t) for t in range(start, start + 7 * WIDTH, WIDTH)]
    options = {
        "start": start,
        "end": start + 7 * WIDTH,
        "execution_mode": mode,
        "costs": CostModel("0", "0", "0", "0"),
    }
    baseline = run(bars, **options)
    actual_open = baseline.trades[0].opened.time_ms
    for delay in (1, 2):
        delayed = run(bars, entry_delay_bars=delay, **options)
        assert baseline.decisions == delayed.decisions
        assert delayed.trades[0].opened.time_ms == actual_open + delay * WIDTH
    risk = run(bars, sizing_mode=FIXED_INITIAL_RISK, target_risk_usdt="50", **options).trades[0]
    notional = run(bars, sizing_mode=FIXED_NOTIONAL, target_notional_usdt="2000", **options).trades[
        0
    ]
    assert risk.initial_risk == 50 and risk.opened.quantity == 10
    assert notional.opened.quantity * notional.opened.price == 2000
    assert baseline.trades[0].opened.quantity == 2


def test_strategy_per_frame_warmup_through_store_tape_and_replay(fixture_store):
    requirements = {"1d": 41, "5m": 45}
    store = fixture_store(warmup=49)
    _, tapes = store.dataset(
        (SYMBOL,),
        start_ms=START_MS,
        end_ms=END_MS,
        warmup_bars=requirements,
    )

    class NeedsHistory(Scripted):
        spec = replace(Scripted.spec, warmup_bars=requirements)

        def evaluate(self, market):
            assert {frame: len(market.bars[frame]) for frame in requirements} == requirements
            return ()

    assert len(tapes[0].slice(START_MS, warmup_bars=requirements).bars["1d"]) == 41
    Simulator(SimulationConfig(START_MS, END_MS)).run(
        tapes,
        lambda: NeedsHistory(START_MS, "LONG", HOUR, "1", ("95", "105")),
    )
    with pytest.raises(ResearchError, match="Insufficient warmup.*need 150"):
        store.dataset((SYMBOL,), start_ms=START_MS, end_ms=END_MS, warmup_bars={"1d": 150})


def test_funding_transition_preserved_in_store_and_settled_without_invented_events(tmp_path):
    now = 16 * HOUR
    timestamps = [4 * HOUR, 12 * HOUR, now + 17, now + HOUR + 31, now + 2 * HOUR + 9]
    path = tmp_path / f"{SYMBOL}-fundingRate-fixture.csv"
    path.write_text(
        "calc_time,funding_interval_hours,last_funding_rate,mark_price\n"
        + "".join(
            f"{stamp},{width},0.001,100\n"
            for stamp, width in zip(timestamps, [8, 8, 4, 1, 1], strict=True)
        )
    )
    store = ResearchStore(tmp_path / "dev.sqlite")
    manifest = store.ingest([ArchiveInput.infer(path)])
    records = store.slice(SYMBOL, now + 3 * HOUR).funding
    assert [row.event_ms for row in records] == timestamps
    assert [row.interval_hours for row in records] == [8, 8, 4, 1, 1]
    assert manifest.series[0].gaps == ()
    start, end = now - 3 * WIDTH, now + 2 * HOUR + 2 * WIDTH
    rows = [bar(t) for t in range(start, end, WIDTH)]
    (trade,) = run(rows, records, start=start, end=end).trades
    assert [row.time_ms for row in trade.funding] == timestamps[2:]
    assert trade.funding_pnl == D("-0.6")


def save_archive(root, item, data):
    path, checksum = archive_location(root, item)
    path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(path, "w") as bundle:
        bundle.writestr(path.stem + ".csv", data)
    checksum.write_text(f"{sha256(path.read_bytes()).hexdigest()}  {path.name}\n")
    return path


def test_profile_metrics_clock_shift_and_conservative_visibility(tmp_path):
    aperture = FRAMES["5m"]
    lead = utc_ms("2026-06-25T00:00:00Z")
    before = tmp_path / f"{SYMBOL}-metrics-2026-06-24.csv"
    after = tmp_path / f"{SYMBOL}-metrics-2026-06-25.csv"
    header = "create_time,symbol,sum_open_interest\n"
    before.write_text(header + f"2026-06-24 23:55:00,{SYMBOL},15\n")
    after.write_text(header + f"{lead + 17},{SYMBOL},20\n")
    inputs = [ArchiveInput.infer(p) for p in (before, after)]
    report = profile_archives((source.path.name, source, None, None) for source in inputs)
    (series,) = report["series"]
    assert report["status"] == "PROFILED"
    assert series["oi_conventions"]["lead_prior_week"] == {"DATETIME_UTC_ASSUMED phase_ms=0": 1}
    assert series["oi_conventions"]["lead_following_week"] == {"EPOCH_MS phase_ms=17": 1}

    # Move these fixtures into development to exercise the ordinary point-in-time reader.
    for path in (before, after):
        path.write_text(
            path.read_text()
            .replace("2026-06-24", "2026-04-24")
            .replace(str(lead + 17), str(utc_ms("2026-04-25T00:00:00Z") + 17))
        )
    event = utc_ms("2026-04-25T00:00:00Z") + 17
    store = ResearchStore(tmp_path / "oi.sqlite")
    manifest = store.ingest(inputs)
    assert manifest.series[0].availability_bases == (MODELED_CONSERVATIVE_LAG,)
    assert [row.sum_open_interest for row in store.slice(SYMBOL, event + aperture - 1).oi] == [15]
    row = store.slice(SYMBOL, event + aperture).oi[-1]
    assert (row.event_ms, row.available_ms, row.availability_basis) == (
        event,
        event + aperture,
        MODELED_CONSERVATIVE_LAG,
    )


def test_profile_reports_duplicate_timestamps_missing_bars_and_schema_changes(tmp_path):
    first, second = (tmp_path / f"{SYMBOL}-metrics-2025-01-0{n}.csv" for n in (1, 2))
    first.write_text(
        "create_time,symbol,sum_open_interest\n"
        f"2025-01-01 00:00:00,{SYMBOL},10\n"
        f"2025-01-01 00:00:00,{SYMBOL},10\n"
    )
    second.write_text(
        "create_time,symbol,sum_open_interest,sum_open_interest_value\n"
        f"2025-01-01 00:10:00,{SYMBOL},20,200\n"
    )
    profiles = profile_archives(
        (p.name, ArchiveInput.infer(p), None, None) for p in (first, second)
    )
    assert profiles["status"] == "BLOCKED"
    assert len(profiles["series"][0]["duplicate_timestamps_ms"]) == 1
    assert profiles["series"][0]["missing_timestamp_spans"][0]["estimated_missing_rows"] == 1
    assert "Unexpected raw schema change" in profiles["errors"][0]["message"]


def test_calendar_and_physical_holdout_are_guarded_by_header_and_window(tmp_path, monkeypatch):
    synthetic_sealed_name = "synthetic_sealed_partition.sqlite"
    monkeypatch.setattr(partitions, "HOLDOUT_NAME", synthetic_sealed_name)
    plan = package2_plan()
    assert len(plan.walk_forward) == 6
    for partition, nominal in zip(
        PACKAGE2_PARTITIONS, plan.config.calendar_windows[:-1], strict=True
    ):
        scored = plan.select(partition)
        assert scored.start_ms == nominal.start_ms + DAY
        assert scored.end_ms == nominal.end_ms - DAY
    with pytest.raises(ResearchError, match="holdout is sealed"):
        plan.select("final_holdout")

    before, after = (ArchiveObject("5m", SYMBOL, month) for month in ("2026-04", "2026-05"))
    split = plan.final_holdout.start_ms
    for item, time in ((before, split - WIDTH), (after, split)):
        save_archive(tmp_path, item, f"{time},100,101,99,100,10,{time + WIDTH - 1}\n")
    profile = profile_download(tmp_path, schedule=(before, after))
    manifest = build_partitioned_stores(tmp_path, profile, schedule=(before, after))
    dev, sealed = (tmp_path / filename for filename in (DEV_NAME, synthetic_sealed_name))
    assert manifest["split_id"] == plan.split_id
    assert (tmp_path / MANIFEST_NAME).stat().st_mode & 0o222 == 0
    assert sealed.stat().st_mode & 0o222 == 0
    assert ResearchStore(dev).metadata()["role"] == DEV_ONLY
    # Fixtures may be inspected to assert physical row routing and seal metadata.
    for file, role, opening in (
        (dev, DEV_ONLY, split - WIDTH),
        (sealed, SEALED_FINAL_HOLDOUT, split),
    ):
        with _database.sqlite3.connect(file) as db:
            assert db.execute("SELECT open_ms FROM klines").fetchall() == [(opening,)]
            assert db.execute("SELECT value FROM store_metadata WHERE key='role'").fetchone() == (
                role,
            )
    alias = tmp_path / "copied.sqlite"
    alias.write_bytes(sealed.read_bytes())
    monkeypatch.setattr(_database.sqlite3, "connect", lambda *_, **__: pytest.fail("SQLite opened"))
    with pytest.raises(ResearchError, match="SEALED_FINAL_HOLDOUT"):
        ResearchStore(alias).manifest()
    with pytest.raises(ResearchError, match="overlap"):
        ResearchStore(dev).dataset((SYMBOL,), start_ms=split - DAY, end_ms=split + DAY)
    for cli in ("backtest-b2", "sensitivity"):
        args = ("--start-ms", START_MS, "--end-ms", END_MS)
        assert "SEALED_FINAL_HOLDOUT" in command(cli, "--db", alias, *args, ok=False)["error"]
        assert (
            "overlap"
            in command(
                cli, "--db", dev, "--start-ms", split - DAY, "--end-ms", split + DAY, ok=False
            )["error"]
        )


def test_download_catalog_and_mock_checksum_verification(tmp_path):
    catalog = tuple(objects())
    assert len(catalog) == len({item.path for item in catalog})
    assert catalog[0].period == "2026-10"
    assert any(item.period == "2023-09" for item in catalog)
    assert any(item.period == "2026-10-31" for item in catalog)
    assert {item.symbol for item in catalog} == {"BTCUSDT", "ETHUSDT", "SOLUSDT"}
    item = catalog[0]
    payload = b"mock archive content"

    class Fake:
        def __init__(self):
            self.calls = []
            self.content = payload

        def fetch(self, item, target, *, checksum=False):
            self.calls.append((item.path, checksum))
            target.write(
                f"{sha256(payload).hexdigest()} *{item.path.name}\n".encode()
                if checksum
                else self.content
            )

    fake = Fake()
    fake.content = b"corrupted"
    with pytest.raises(ResearchError, match="verification failed"):
        _acquire(fake, tmp_path, item)
    assert not any(path.exists() for path in archive_location(tmp_path, item))
    fake.content = payload
    expected = _acquire(fake, tmp_path, item)
    assert expected == sha256(payload).hexdigest()
    fake.calls.clear()
    assert _acquire(fake, tmp_path, item) == expected
    assert fake.calls == []


def test_archive_decimal_exponents_are_exact_and_do_not_change_schema(tmp_path):
    time = utc_ms("2025-01-01T00:00:00Z")
    path = tmp_path / f"{SYMBOL}-fundingRate-2025-01.csv"
    path.write_text(
        "calc_time,funding_interval_hours,last_funding_rate\n"
        f"{time},8,2.01E-7\n{time + 8 * HOUR},8,-1.0e-8\n"
    )
    store = ResearchStore(tmp_path / "exact.sqlite")
    store.ingest([ArchiveInput.infer(path)])
    rows = store.slice(SYMBOL, time + 8 * HOUR).funding
    assert [row.rate for row in rows] == [D("0.000000201"), D("-0.00000001")]


def test_download_stops_on_required_missing_checksum(tmp_path):
    monthly = ArchiveObject("5m", SYMBOL, "2026-10")

    class Missing:
        stopped = Event()

        def fetch(self, item, target, *, checksum=False):
            assert checksum
            raise ArchiveUnavailable(str(item.path) + ".CHECKSUM", 404)

    summary = _download_schedule(Missing(), tmp_path, (monthly,))
    assert summary["archive_files_verified"] == 0
    assert summary["blocking_error"]["http_status"] == 404
    assert summary["blocking_error"]["object"].endswith(".CHECKSUM")
    assert summary["unpublished_metrics"] == []


def test_normalized_sizing_full_target_schedule_closes_without_rounding_dust():
    start = 5 * WIDTH
    rows = (
        bar(start),
        bar(start + WIDTH),
        bar(start + 2 * WIDTH, high="135"),
        bar(start + 3 * WIDTH),
    )
    config = SimulationConfig(
        start,
        start + 4 * WIDTH,
        CostModel("0", "0", "0", "0"),
        sizing_mode=FIXED_INITIAL_RISK,
        target_risk_usdt="1",
    )

    class FullExit(Scripted):
        def evaluate(self, market):
            decisions = super().evaluate(market)
            if not decisions:
                return ()
            (decision,) = decisions
            intent = decision.intent
            plan = replace(
                intent.exit,
                risk_per_base=D(3),
                targets=(
                    Target("TP1", "110", "0.5"),
                    Target("TP2", "120", "0.3"),
                    Target("TP3", "130", "0.2"),
                ),
            )
            return (replace(decision, intent=replace(intent, exit=plan)),)

    result = Simulator(config).run(
        [MarketTape(SYMBOL, {"5m": rows}, (), ())],
        lambda: FullExit(start, "LONG", HOUR, "1", ("95", "105")),
    )
    (trade,) = result.trades
    assert [row.reason for row in trade.exits] == ["TP1", "TP2", "TP3"]
    assert trade.closed_ms == start + 2 * WIDTH
