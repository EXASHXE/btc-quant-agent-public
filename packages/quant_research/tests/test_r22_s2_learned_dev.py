"""Synthetic Parquet only, including emulation of the certified source boundary."""

import hashlib
import json
from dataclasses import replace
from math import log

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from quant_research._common import DAY, HOUR, MINUTE, D, ResearchError
from quant_research.r22 import market
from quant_research.r22 import s2_learned_dev as dev
from quant_research.r22 import s2_learned_inputs as inp
from quant_research.r22 import s2_learned_preflight as diagnostic
from quant_research.r22.s2_learned import (
    ASSETS,
    HORIZON,
    Label,
    Path,
    State,
    Unsupported,
    execute,
    fit,
    observe,
    score,
)

ETH, BTC = ASSETS
T = inp.FIRST + DAY + 7 * HOUR
EVENT = T + HOUR
END = T + HORIZON


def sha(file):
    return hashlib.sha256(file.read_bytes()).hexdigest()


@pytest.fixture
def make_catalog(tmp_path, monkeypatch):
    def make(asset=ETH, jitter=5, hole=None, late=False, severe=False, hours=1):
        offset = (hours - 1) * HOUR
        entries = []

        def parquet(file, rows):
            file.parent.mkdir(parents=True, exist_ok=True)
            pq.write_table(pa.Table.from_pylist(rows), file)
            return str(file)

        def add(kind, frame, rows, venue="perp"):
            key = {
                "venue": "binance",
                "market_type": venue,
                "symbol": asset,
                "dataset": kind,
                "frame": frame,
            }
            file = tmp_path / venue / kind / "period=2022-01" / "data.parquet"
            name = parquet(file, rows)
            entries.append(
                {
                    "partition": key,
                    "time_unit": "ms",
                    "locator": [name],
                    "metadata": {"locator_sha256s": {name: sha(file)}},
                }
            )

        def clock(t):
            return {"open_ms": t - MINUTE, "close_ms": t, "available_ms": t}

        add(
            "klines",
            "1m",
            [
                dict(**clock(t), close=101, volume=1, quote_volume=100)
                for t in range(T - HOUR + MINUTE, T + offset + 1, MINUTE)
                if t != hole
            ],
            "spot",
        )
        add(
            "oi_metrics",
            "5m",
            [
                {
                    "create_time_ms": t,
                    "available_ms": t + 5 * MINUTE,
                    "sum_open_interest": 100 + (t - T) // MINUTE,
                }
                for t in range(T - 45 * MINUTE, T + offset, 5 * MINUTE)
                if t != hole
            ],
        )
        bars = []
        marks = []
        for t in range(T, END + offset + 1, MINUTE):
            close = 97 if t == EVENT else 100
            bars.append(
                dict(
                    **clock(t),
                    close=close,
                    low=96 if t == T + 4 * MINUTE else close,
                    high=100,
                    volume=3000 if t == T else 100000,
                )
            )
            if t != hole:
                marks.append(
                    dict(
                        **clock(t), close=100.00098118, low=99.123, high=1000 if severe else 101.55
                    )
                )
        if late:
            marks[1]["available_ms"] += 1
        add("klines", "1m", bars)
        add("mark_klines", "1m", marks)
        add(
            "funding",
            "settlement",
            [
                {
                    "funding_time_ms": EVENT + jitter,
                    "available_ms": EVENT + jitter,
                    "interval_hours": 8,
                    "funding_rate": 0.0001,
                }
            ],
        )

        def write(key, payload):
            path = tmp_path / key
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload))
            monkeypatch.setitem(inp.PINS, key, sha(path))

        write(inp.INVENTORY, {"entries": entries})
        write(
            inp.REGISTRY,
            {
                "registry_hash": "fixture",
                "features": [{"name": k, "causal": True} for k in inp.FEATURES],
            },
        )
        relative = "period=2022-01/features.parquet"
        file = (tmp_path / inp.STORE).parent / relative
        parquet(
            file,
            [
                {
                    "open_ms": t - HOUR,
                    "close_ms": t,
                    "available_ms": t,
                    "symbol": asset,
                    "frame": "1h",
                    "log_return_1": 0.01,
                    "atr_pct_14": 0.01,
                }
                for t in range(T, T + offset + 1, HOUR)
            ],
        )
        write(
            inp.STORE,
            {
                "registry_hash": "fixture",
                "source_manifest_pin": {"source_manifest_sha256": inp.PINS[inp.INVENTORY]},
                "partitions": [
                    {
                        "symbol": asset,
                        "frame": "1h",
                        "market_type": "perp",
                        "venue": "binance",
                        "period_start_ms": inp.FIRST,
                        "period_end_ms": inp.FIRST + 31 * DAY,
                        "relative_path": relative,
                        "sha256": sha(file),
                    }
                ],
            },
        )
        return inp.Catalog(tmp_path)

    return make


@pytest.mark.parametrize("asset", ASSETS)
def test_bound_inputs_and_independent_minute_tape(make_catalog, asset):
    cat = make_catalog(asset)
    for lag in (5, 10, 15):
        path = Path(lag)
        source = dev.DevSource(cat, asset, path)
        state = observe(source, asset, T, path, None)
        assert state.oi == pytest.approx(log((100 - lag) / (70 - lag)))
        oi = source.get(asset, "oi_5m", T - lag * MINUTE)
        assert oi.available_ms == T and oi.event_time_ms == T - lag * MINUTE
        assert oi.provenance.notes["unit"] == "base_asset"
        assert oi.quality.release_lag_ms == lag * MINUTE
        assert state.dwell == 1
        assert source.get(asset, "features_1h", T - HOUR).interval_close_ms == T
        tape = source.window(asset, T, END)
        assert tape == source.window(asset, T, END)
        assert len(tape.rows) == len({r.source for r in tape.rows}) == 121
        assert len(tape.extremes) == 119 and tape.funding_times == (EVENT + 5,)
        assert all(
            r.time_ms == r.available_ms
            and r.quality == "CERTIFIED_DEV"
            and inp.PINS[inp.INVENTORY] in r.provenance
            for r in tape.rows
        )
        assert len(source.lineage) == 6
        assert tape.rows[-1].terminal and tape.rows[-1].time_ms == END
        assert tape.rows[1].value.capacity == 3 and tape.rows[2].value.capacity == 100
        assert tape.rows[1].value.mark == D("100.00098118")
        assert tape.rows[61].time_ms == EVENT + 5 and tape.rows[61].value.trade is None
        assert tape.rows[61].value.capacity == 0
        long = execute(state, 1, tape)
        short = execute(state, -1, tape)
        assert long.status == "PROTECTIVE" and long.funding == 0 and long.release == EVENT
        assert short.status == "TERMINAL" and short.funding > 0
        assert short.release == END and short.coins == short.requested
        assert long.first_fill == T + MINUTE and long.unsampled_stop_minutes == 1


def test_funding_ordering_and_quality_seam(make_catalog):
    source = dev.DevSource(make_catalog(jitter=0), ETH, Path())
    tape = source.window(ETH, T, END)
    state = observe(source, ETH, T, Path(), None)
    assert tape.rows[60].value.sequence == "UNKNOWN"
    assert execute(state, 1, tape).funding == 0
    assert execute(replace(state, path=Path(ordering="FUNDING_FIRST")), 1, tape).funding < 0
    for bad in ("SYNTHETIC", "DEV", ""):
        rows = (replace(tape.rows[0], quality=bad), *tape.rows[1:])
        with pytest.raises(ResearchError, match="Invalid or duplicate"):
            execute(state, 1, replace(tape, rows=rows))


@pytest.mark.parametrize("kwargs", [{"hole": T + MINUTE}, {"late": True}, {"jitter": 32}])
def test_no_splicing_or_invented_funding(make_catalog, kwargs):
    source = dev.DevSource(make_catalog(**kwargs), ETH, Path())
    with pytest.raises(Unsupported):
        source.window(ETH, T, END)


def test_intra_minute_maintenance_is_unsupported(make_catalog):
    source = dev.DevSource(make_catalog(severe=True), ETH, Path())
    with pytest.raises(Unsupported, match="maintenance"):
        execute(observe(source, ETH, T, Path(), None), -1, source.window(ETH, T, END))


def test_source_only_and_no_cutoff_access(make_catalog, monkeypatch):
    cat = make_catalog(hole=T - 2 * MINUTE)
    original = market.project_data03_stream

    def project(*args, **kwargs):
        assert kwargs["dataset"] == "oi_metrics" or kwargs.get("market_type") == "spot"
        assert kwargs["end_ms"] <= T
        return original(*args, **kwargs)

    monkeypatch.setattr(market, "project_data03_stream", project)
    report = diagnostic.check(cat, ETH, T, 10)
    assert report["coverage"]["spot_1m"]["missing"] == [T - 3 * MINUTE]
    assert report["status"] == "unsupported spot_1m"
    assert not hasattr(inp.Inputs, "window")
    source = dev.DevSource(cat, ETH, Path())

    def fail(*args, **kwargs):
        pytest.fail("projection before guard")

    monkeypatch.setattr(market, "project_data04_stream", fail)
    monkeypatch.setattr(market, "project_data03_stream", fail)
    for start, end in (
        (T, T + 1),
        (dev.END - HOUR, dev.END - HOUR + HORIZON),
        (inp.FIRST - HOUR, inp.FIRST - HOUR + HORIZON),
    ):
        with pytest.raises(ResearchError):
            source.window(ETH, start, end)
    with pytest.raises(ResearchError):
        source.get(ETH, "features_1h", dev.END - HOUR)
    with pytest.raises(ResearchError):
        source.get(BTC, "features_1h", T - HOUR)
    with pytest.raises(ResearchError):
        inp.Inputs(cat, ETH, T, dev.END, 5)


def test_pins_and_partition_drift(make_catalog, tmp_path):
    cat = make_catalog()
    file = cat.store / "period=2022-01/features.parquet"
    cat.digests[str(file)] = "0" * 64
    with pytest.raises(ResearchError, match="digest mismatch"):
        dev.DevSource(cat, ETH, Path()).get(ETH, "features_1h", T - HOUR)
    (tmp_path / inp.REGISTRY).write_text("{}")
    with pytest.raises(ResearchError, match="Manifest mismatch"):
        inp.Catalog(tmp_path)


def test_constant_underflow_and_invalid_scale():
    s = State(ETH, T, Path(), 1, 0, 0.01, None, T)
    rows = [Label(s, (-1, 1)), Label(replace(s, time=T + HOUR), (1, -1))]
    with pytest.raises(Unsupported):
        fit(rows[:1], T + 4 * HOUR)
    m = fit(rows, T + 4 * HOUR)
    assert m.scale == (1,) * 6 and not any(any(row) for row in m.slopes)
    for bad in (0, -1, float("nan"), float("inf")):
        with pytest.raises(ResearchError, match="scale"):
            score(replace(m, scale=(bad,) * 6), replace(s, time=m.asof))
    with pytest.raises(ResearchError, match="scale"):
        fit([rows[0], Label(replace(s, time=T + HOUR, ret=1e-250), (1, -1))], m.asof)


def test_grant_identity_before_catalog(tmp_path, monkeypatch):
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    grant = evidence / f"{dev.STUDY}.ISSUED.json"
    expected = dev.contract()
    assert len(expected["paths"]) == 12
    monkeypatch.setattr(dev, "Catalog", lambda *args: pytest.fail("ungranted data access"))
    for change in (
        {"assets": [ETH]},
        {"calendar": [T, END]},
        {"paths": []},
        {"pins": {}},
        {"initial_cash_usdt": "50000"},
        {"horizon_ms": HOUR},
        {"policies": ["learned"]},
        {"implementation": {}},
        {"identity": "other"},
        {"single_use": False},
        {},
    ):
        obj = {
            "status": "ISSUED" if change else "NOT_ISSUED",
            "authority": "Owner",
            "contract": expected | change,
        }
        grant.write_text(json.dumps(obj, sort_keys=True, indent=2) + "\n")
        with pytest.raises(ResearchError, match="grant"):
            dev.launch(tmp_path)
    assert not (evidence / dev.STUDY).exists()


def test_synthetic_parquet_to_calendar(make_catalog):
    source = dev.DevSource(make_catalog(hours=5), ETH, Path())
    result = dev.evaluate(source, ETH, Path(), (T, T + 3 * HOUR, T + 6 * HOUR))
    assert result["folds"][0]["rows"] == 2
    assert result["paired"] == 2 and result["gaps"] == {T + 5 * HOUR: "terminal stub"}
    assert set(result["accounts"]) == set(dev.POLICIES)
    assert all(set(r["alternatives"]) == {-1, 1} for r in result["rows"])


def test_last_admissible_window(make_catalog, monkeypatch):
    source = dev.DevSource(make_catalog(), ETH, Path())
    # Move the exclusive boundary to the minute after this synthetic terminal.
    monkeypatch.setattr(dev, "END", END + MINUTE)
    project = market.project_data03_stream
    seen = {}

    def bounded(*args, **kwargs):
        seen[kwargs["dataset"]] = kwargs["end_ms"]
        return project(*args, **kwargs)

    monkeypatch.setattr(market, "project_data03_stream", bounded)
    tape = source.window(ETH, T, END)
    assert tape.rows[-1].time_ms == dev.END - MINUTE
    assert seen == {"klines": END, "mark_klines": END, "funding": END + 1}
    with pytest.raises(ResearchError):
        source.window(ETH, T + HOUR, END + HOUR)
