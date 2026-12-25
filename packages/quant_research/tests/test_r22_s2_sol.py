from dataclasses import replace
from decimal import Decimal as D

import pytest
from quant_research.r22.s2_sol import BASE, END, FADE, PATHS, START, STEP, Price, fixture, run, tick
from quant_research.r22.s2_sol_data import cadence


def sample(changes=None, arm=FADE, path=PATHS[0], length=17, **kwargs):
    bars = [b for b, _ in fixture()]
    for i in range(18, length + 1):
        end = START + i * STEP
        bars.append(replace(bars[-1], end=end, available=end))
    for i, v in (changes or {}).items():
        bars[i - 1] = replace(bars[i - 1], **v)
    return run(((b, i == length) for i, b in enumerate(bars[:length], 1)), arm, path, **kwargs)


def events(a, key):
    return [r for r in a.log if r[1] == key]


def price(lo, hi, c):
    return Price(*map(D, (lo, hi, c)))


def test_upper_lower_clocks_and_conservation():
    for change, sign in [
        ({}, -1),
        (
            {
                13: {"perp": price(98, 100, "99.2"), "spot": price(99, 101, "100.1")},
                14: {"perp": price(99, 100, "99.4")},
            },
            1,
        ),
    ]:
        if sign == 1:
            for v in change.values():
                v["mark"] = v["perp"]
        a = sample(change)
        assert events(a, "open")[0][2] * sign > 0
        assert events(a, "open")[0][0] == START + 14 * STEP
        assert events(a, "exit") and not a.qty
        assert a.cash == 10000 + a.gross - a.friction - a.fees + a.funding
        assert a.fees > 0 and a.friction > 0 and a.margin_ms > 0


def test_confirmation_acceptance_and_controls():
    divergent = {13: {"spot": price(99, 102, "101.1")}}
    assert events(sample(divergent), "divergence")
    assert events(sample(divergent, "PERP"), "open")
    assert events(sample(arm="CONTINUE"), "open")[0][2] > 0
    assert sample(arm="CASH").cash == 10000
    outside = price(100, 104, 102)
    accepted = {13: {"perp": outside, "mark": outside}, 14: {"perp": price(101, 103, "102.1")}}
    assert events(sample(accepted), "decline")
    assert events(sample(accepted, "CONTINUE"), "open")
    assert not events(sample({13: {"perp": price(98, 102, 100)}}), "probe")


def test_delay_prefix_and_suppression():
    t = START + 13 * STEP
    later = sample(
        {
            13: {"available": t + STEP - 500},
            14: {"perp": price(100, 103, 101)},
            15: {"perp": price(100, 101, "100.2")},
        }
    )
    assert events(later, "plan")[0][:3] == (t + STEP - 500, "plan", t + STEP + 500)
    assert events(later, "open")[0][0] == t + 2 * STEP
    assert events(later, "suppressed")
    assert events(sample({14: {"volume": D(0)}}), "plan") == events(sample(), "plan")
    assert events(sample({14: {"volume": D(0)}}), "nonfill")
    assert events(
        sample(
            {
                16: {"perp": price(98, 100, "99.2"), "spot": price(99, 101, "100.2")},
                15: {"perp": price(100, 101, "100.1")},
            }
        ),
        "displaced",
    )


@pytest.mark.parametrize("i", [2, 13])
def test_halt(i):
    assert events(sample({i: {"spot": None}}), "unsupported")
    assert events(sample({i: {"spot": None}}, "PERP"), "open")


@pytest.mark.parametrize(
    "change",
    [
        {"index_ok": False},
        {"mark": None},
        {"end": END},
        {"end": START + 16 * STEP},
        {"available": START + 14 * STEP},
    ],
)
def test_no_splice(change):
    with pytest.raises(ValueError):
        sample({15: change})


def test_stop_cancels_exit_shared_capacity_and_jitter():
    t = START + 15 * STEP + 7
    changes = {
        14: {"volume": D(10000)},
        16: {"perp": price(100, 104, 103), "volume": D(3000), "coupon": (t, D(".001"))},
    }
    first, last = [sample(changes, path=path) for path in PATHS]
    for a in first, last:
        assert events(a, "cancel_remainder") and events(a, "cancel_exit")
        assert not events(a, "exit")
        assert [x[2] for x in events(a, "stop")] == [3, 7]
        assert events(a, "funding")[0][0] == t
        assert not a.qty
    assert first.funding == D(".7") and last.funding == 1
    changes[16]["coupon"] = (t + STEP - 7, D(".001"))
    assert sample(changes).cash == sample(changes, path=PATHS[1]).cash


def test_terminal_and_margin():
    assert events(sample(length=14), "expired")
    a = sample(length=16)
    assert events(a, "expired") and events(a, "terminal")
    crash = sample({15: {"mark": price(100, 900, 110)}})
    assert events(crash, "forced") and crash.cash < 0 and not crash.qty
    assert crash.friction > BASE.forced_gap * 900 * 20


def test_clock_regimes():
    assert [tick(t) for t in (START, 1643673600000, 1667260800000, 1764547200000)] == [
        D(".001"),
        D(".01"),
    ] * 2
    h = 3600000
    rows = [
        (START + n * h + j, START + n * h + j, i)
        for n, j, i in [(0, 0, 8), (8, 18, 4), (12, 11, 2), (14, 0, 8)]
    ]
    assert cadence(rows) == ([[t, i] for t, _, i in rows], 2)
    with pytest.raises(ValueError):
        cadence(rows[:1] + rows[2:])


def test_common_and_independent_synthetic():
    from quant_research.r22.s2_sol_dev import study

    results = list(study(list(fixture())))
    assert len(results) == 32
    for account, episode in zip(results[::2], results[1::2], strict=True):
        assert account[1:4] == episode[1:4]
        assert account[4]["cash"] - 10000 == episode[8]
        assert episode[4] == START + 13 * STEP


def test_max_hold_and_late_terminal():
    p = price(100, 101, "100.5")
    a = sample({i: {"perp": p} for i in range(15, 28)}, length=28)
    assert events(a, "exit")[0][0] == START + 26 * STEP
    assert events(sample(length=15), "terminal")


def test_effective_order_grid_preserves_observations():
    from quant_research.r22.s2_sol import grid

    raw = D("100.123")
    assert grid(raw, 1, START) == raw
    assert grid(raw, 1, 1643673600000) == D("100.12")
    assert grid(raw, -1, 1643673600000) == D("100.13")
    assert price(99, 101, raw).close == raw


def test_funding_full_stop_and_delayed_known_entry():
    t = START + 14 * STEP + 9
    changes = {15: {"perp": price(100, 104, 103), "coupon": (t, D(".001"))}}
    protective, funded = [sample(changes, path=path) for path in PATHS]
    assert events(protective, "funding")[0][3] == 0
    assert funded.funding > 0 and events(funded, "funding")[0][-1] == D("100.6")
    assert not sample({14: {"coupon": (t - STEP, D(".01"))}}).funding


def test_synthetic_calendar_and_cutoff(tmp_path, monkeypatch):
    import pyarrow as pa
    import pyarrow.parquet as pq
    from quant_research.r22 import s2_sol_dev as dev

    monkeypatch.setattr(dev, "END", dev.BEGIN + 18 * STEP)
    folder = tmp_path / "period=2024-01"
    folder.mkdir()
    files = {}
    for key in ("perp", "spot", "mark", "funding"):
        rows = []
        for i, (bar, _) in enumerate(fixture(), 1):
            t = dev.BEGIN + i * STEP
            if key == "funding":
                if i == 15:
                    rows.append({"funding_time_ms": t - STEP + 1, "funding_rate": "0.001"})
                continue
            p = getattr(bar, key)
            rows.append(
                {
                    "close_ms": t,
                    "available_ms": t + 476,
                    "low": str(p.low),
                    "high": str(p.high),
                    "close": str(p.close),
                    "volume": "50000",
                }
            )
        if key != "funding":
            rows.append({**rows[-1], "close_ms": dev.END, "close": "excluded"})
        path = folder / (key + ".parquet")
        pq.write_table(pa.Table.from_pylist(rows), path)
        files[key] = [path]
    bars = list(dev.calendar(files))
    assert len(bars) == 17 and bars[-1][1]
    a = run(bars, FADE, PATHS[0])
    assert a.funding > 0 and events(a, "plan")[0][0] == dev.BEGIN + 13 * STEP + 476
    files["spot"] = []
    with pytest.raises(RuntimeError):
        list(dev.calendar(files))


@pytest.mark.parametrize("offset", [0, 12345])
def test_funding_calendar_boundaries(monkeypatch, offset):
    from quant_research.r22 import s2_sol_dev as dev

    grid = dev.BEGIN
    assert grid == 1704067200000 and cadence([(grid, grid, 8)]) == ([[grid, 8]], 0)
    begin = grid + offset
    end = grid + 18 * STEP
    monkeypatch.setattr(dev, "BEGIN", begin)
    monkeypatch.setattr(dev, "END", end)
    files = {k: k for k in ("funding", "perp", "spot", "mark")}
    times = [begin - 1, begin, begin + 1, grid + 15 * STEP, end - 1, end, end + 1]

    def source(key, cols):
        if key == "funding":
            for t in times:
                yield {"funding_time_ms": t, "funding_rate": "0.001"}
            return
        for i, (bar, _) in enumerate(fixture(), 1):
            p = getattr(bar, key)
            t = grid + i * STEP
            yield {
                "close_ms": t,
                "available_ms": t,
                "low": p.low,
                "high": p.high,
                "close": p.close,
                "volume": bar.volume,
            }

    monkeypatch.setattr(dev, "source", source)
    bars = list(dev.calendar(files))
    assert [b.coupon for b, _ in bars if b.coupon] == [
        (begin + 1, D(".001")),
        (grid + 15 * STEP, D(".001")),
    ]
    assert bars[-1][1] and bars[-1][0].end == end - STEP
    clean = [
        (replace(b, end=t, available=t, coupon=(t, D(".001")) if i == 15 else None), last)
        for i, (b, last) in enumerate(fixture(), 1)
        for t in [grid + i * STEP]
    ]
    # The first coupon settles while flat and cannot affect the account.
    for path in PATHS:
        assert vars(run(bars, FADE, path)) == vars(run(clean, FADE, path))

    # END-1 is eligible when it is itself a completed close before the cutoff.
    monkeypatch.setattr(dev, "END", end - STEP + 1)
    times[:] = [dev.END - 1, dev.END, dev.END + 1]
    assert list(dev.calendar(files))[-1] == (
        replace(bars[-1][0], coupon=(dev.END - 1, D(".001"))),
        True,
    )
