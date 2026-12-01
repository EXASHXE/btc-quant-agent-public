import sqlite3
from decimal import Decimal as D
from pathlib import Path
from zipfile import ZipFile

import pytest
from fixtures.generate import SIGNAL_END
from quant_research._common import FRAMES, FUNDING_WIDTH, ResearchError
from quant_research.data_store import ResearchStore
from quant_research.ingestion import SYNTHETIC_FIXTURE, ArchiveInput
from quant_research.records import LookaheadError, MarketSlice

TINY = Path(__file__).parent / "fixtures/BTCUSDT-5m-tiny.csv"
WIDTH = FRAMES["5m"]
SYMBOL = "BTCUSDT"


def write(path, data):
    path.write_text(data, encoding="utf-8")
    return path


def test_local_csv_zip_funding_metrics_storage_and_gaps(tmp_path):
    funding = write(
        tmp_path / "BTCUSDT-fundingRate-2025-01.csv",
        f"calc_time,funding_interval_hours,last_funding_rate\n{SIGNAL_END},8,-0.00001500\n"
        f"{SIGNAL_END + 2 * FUNDING_WIDTH + 1},8,0.00002000\n",
    )
    metrics = tmp_path / "BTCUSDT-metrics-2025-01-01.zip"
    with ZipFile(metrics, "w") as bundle:
        bundle.writestr(
            metrics.stem + ".csv",
            "create_time,symbol,sum_open_interest,sum_open_interest_value,ignore_me\n"
            "2025-01-01 00:05:00,BTCUSDT,100.00010,99998.0000,1.3\n",
        )
    archive_inputs = [
        ArchiveInput.infer(path, source_kind=SYNTHETIC_FIXTURE) for path in (TINY, metrics, funding)
    ]
    store = ResearchStore(tmp_path / "a.sqlite")
    result = store.ingest(archive_inputs)
    assert result == store.manifest()
    assert store.ingest(list(reversed(archive_inputs))).manifest_hash == result.manifest_hash
    assert (
        ResearchStore(tmp_path / "different.sqlite").ingest(list(reversed(archive_inputs)))
        == result
    )
    assert {row.series: row.rows for row in result.series} == {"klines": 2, "funding": 2, "oi": 1}
    first, next_bar = SIGNAL_END + WIDTH, SIGNAL_END + 3 * WIDTH
    coverage = {row.series: row for row in result.series}
    assert (coverage["klines"].first_available_ms, coverage["klines"].last_available_ms) == (
        first,
        next_bar,
    )
    assert coverage["klines"].gaps[0].missing_rows == 1
    assert coverage["funding"].gaps[0].missing_rows == 1
    assert result.schema_version == "QUANT_RESEARCH_DATASET_MANIFEST_V1"
    with sqlite3.connect(store.path.as_uri() + "?mode=ro", uri=True) as db:
        assert db.execute(
            "SELECT typeof(volume),volume,quote_volume FROM klines ORDER BY open_ms"
        ).fetchone() == ("text", "5.1001", "510.000")
        assert db.execute(
            "SELECT typeof(rate),rate FROM funding ORDER BY funding_time_ms"
        ).fetchone() == ("text", "-0.00001500")
        assert db.execute(
            "SELECT typeof(sum_open_interest_value),sum_open_interest_value FROM oi"
        ).fetchone() == ("text", "99998.0000")
    before = store.path.read_bytes()
    past = store.slice(SYMBOL, first - 1)
    current = store.slice(SYMBOL, first)
    assert past.bars["5m"] == () and past.oi == ()
    assert current.oi[0].sum_open_interest == D("100.00010")
    bar = current.bars["5m"][0]
    assert bar.close == D("100.025") and bar.archive_close_ms == first - 1
    assert bar.close_ms == bar.available_ms == first
    assert store.bar_at(SYMBOL, "5m", SIGNAL_END, decision_ms=first) == bar
    assert store.bar_at(SYMBOL, "5m", first, decision_ms=next_bar) is None
    with pytest.raises(LookaheadError):
        store.bar_at(SYMBOL, "5m", SIGNAL_END, decision_ms=first - 1)
    with pytest.raises(LookaheadError):
        MarketSlice(SYMBOL, first - 1, {"5m": (bar,)})
    with pytest.raises(LookaheadError):
        current.require_visible(store.slice(SYMBOL, next_bar).bars["5m"][-1])
    assert store.path.read_bytes() == before


def test_headerless_csv_and_funding_metadata(tmp_path):
    path = write(tmp_path / "BTCUSDT-5m-raw.csv", TINY.read_text().splitlines()[1] + "\n")
    settlement = write(tmp_path / "fund.csv", f"{SIGNAL_END},8,0.00010,101.5000\n")
    store = ResearchStore(tmp_path / "raw.sqlite")
    store.ingest(
        [
            ArchiveInput.infer(path),
            ArchiveInput.infer(settlement, symbol=SYMBOL, frame="8h", series="funding"),
        ]
    )
    assert store.slice(SYMBOL, SIGNAL_END).funding[0].mark_price == D("101.5000")
    assert store.slice(SYMBOL, SIGNAL_END + WIDTH).bars["5m"][0].trade_count == 3


def test_manifest_raw_checksum_and_conflict_rollback(tmp_path):
    store = ResearchStore(tmp_path / "research.sqlite")
    accepted = store.ingest([ArchiveInput.infer(TINY)])
    extra = write(
        tmp_path / "BTCUSDT-5m-different.csv", TINY.read_text().replace("100.025", "100.035")
    )
    another = write(
        tmp_path / "BTCUSDT-metrics-2025-01-01.csv",
        f"create_time,symbol,sum_open_interest\n{SIGNAL_END},BTCUSDT,1.000\n",
    )
    expected = store.path.read_bytes()
    with pytest.raises(ResearchError, match="Conflicting archived revision"):
        store.ingest([ArchiveInput.infer(another), ArchiveInput.infer(extra)])
    assert store.path.read_bytes() == expected and store.manifest() == accepted
    extra.write_text(TINY.read_text() + "\n")
    expanded = store.ingest([ArchiveInput.infer(extra)])
    assert expanded.manifest_hash != accepted.manifest_hash
    assert expanded.series == accepted.series


@pytest.mark.parametrize(
    "source_format",
    [
        "wrong-symbol",
        "zip-traversal",
        "zip-two-members",
        "microseconds",
        "bad-grid",
        "bad-funding-cadence",
        "bad-ohlcv",
        "non-decimal",
    ],
)
def test_reject_malformed_archives(tmp_path, source_format):
    if source_format.startswith("zip"):
        path = tmp_path / "BTCUSDT-5m-test.zip"
        with ZipFile(path, "w") as bundle:
            bundle.writestr(
                "../nested.csv" if source_format == "zip-traversal" else "one.csv", TINY.read_text()
            )
            if source_format == "zip-two-members":
                bundle.writestr("two.csv", TINY.read_text())
    elif source_format == "wrong-symbol":
        path = write(
            tmp_path / "BTCUSDT-metrics-2025-01-01.csv",
            f"create_time,symbol,sum_open_interest\n{SIGNAL_END},ETHUSDT,1\n",
        )
    elif source_format == "bad-funding-cadence":
        path = write(
            tmp_path / "BTCUSDT-fundingRate-2025-01.csv",
            f"calc_time,funding_interval_hours,last_funding_rate\n{SIGNAL_END},0,0.00010\n",
        )
    else:
        replacements = {
            "microseconds": ("1735689600000", "1735689600000000"),
            "bad-grid": ("1735689899999", "1735689899998"),
            "bad-ohlcv": ("100.025", "1000"),
            "non-decimal": ("5.1001", "NaN"),
        }
        path = write(
            tmp_path / "BTCUSDT-5m-test.csv", TINY.read_text().replace(*replacements[source_format])
        )
    with pytest.raises(ResearchError):
        ResearchStore(tmp_path / "bad.sqlite").ingest([ArchiveInput.infer(path)])


def test_protected_path_and_foreign_database_rejected(tmp_path):
    for name in (".quant-v080", ".hermes"):
        with pytest.raises(ResearchError, match="outside research scope"):
            ResearchStore(tmp_path / name / "state.sqlite")
    foreign = tmp_path / "existing.sqlite"
    with sqlite3.connect(foreign) as db:
        db.execute("CREATE TABLE private_state(private TEXT)")
    before = foreign.read_bytes()
    with pytest.raises(ResearchError, match="not a supported"):
        ResearchStore(foreign).ingest([ArchiveInput.infer(TINY)])
    assert foreign.read_bytes() == before
