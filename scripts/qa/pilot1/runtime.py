"""Runtime-side adapter from the pinned DEV arrays to completed V2 bars. No reference signals."""

from dataclasses import replace
from decimal import Decimal as D
from hashlib import sha256

import numpy as np

from quant_core.pilot1 import HOUR, STEP, SYMBOLS, wilder_series
from quant_core.pilot1_simulation import PilotSimulation
from quant_core.strategy_v2 import BarV2, CrossAssetFrameV2, StrategyStateV2


def dec(value):
    return D(str(value.item()))


class Market:
    def __init__(self, a, path, start, end, stress):
        with np.load(path, allow_pickle=False) as src:
            self.time = src["time"]
            assert int(self.time[-1]) + STEP < 1777593600000 and int(src["ft"][-1]) < 1777593600000
            assert (np.diff(self.time) == STEP).all()
            self.first = int(self.time[0])
            self.raw = {k: src[k] for k in ("open", "high", "low", "close", "volume", "m_close")}
            self.funds = {}
            for ts, rate in zip(src["ft"], src["f_funding_rate"], strict=True):
                t = int(ts)
                if start < t <= end:
                    close = (t + STEP - 1) // STEP * STEP
                    mark = self.mark(t // STEP * STEP)
                    self.funds[close] = (t, a, dec(rate), mark)
        if stress and a == "BTCUSDT":
            self.raw["volume"][self.time == 1746100800000] = 1
        assert self.first % (4 * HOUR) == 0
        self.four = [self.bar(t, 4 * HOUR) for t in range(self.first + 4 * HOUR, end + 1, 4 * HOUR)]
        self.atr = wilder_series(self.four)
        self.hours = {t: self.bar(t, HOUR) for t in range(start - 84 * HOUR, end + 1, HOUR)}

    def mark(self, t):
        i = (t - self.first) // STEP - 1
        return dec(self.raw["m_close"][i])

    def bar(self, end, width):
        j = (end - self.first) // STEP
        i = j - width // STEP
        raw = self.raw
        return BarV2(
            end - width,
            end,
            dec(raw["open"][i]),
            dec(raw["high"][i:j].max()),
            dec(raw["low"][i:j].min()),
            dec(raw["close"][j - 1]),
            dec(raw["volume"][i:j].sum()),
        )

    def snapshot(self, t, entry):
        frames = {"5m": (self.bar(t - STEP, STEP), self.bar(t, STEP))}
        if entry:
            j = (t - self.first) // (4 * HOUR)
            four = self.four[j - 195 : j]
            four[0] = replace(
                four[0], source={"finality": "COMPLETE", "wilder_atr_14": self.atr[j - 195]}
            )
            frames["4h"] = tuple(four)
            frames["1h"] = tuple(self.hours[k] for k in range(t - 82 * HOUR, t + 1, HOUR))
        return frames


def replay(files, window, cases, restarts):
    start, end, stress = window
    markets = {a: Market(a, files[a]["tape"], start, end, stress) for a in SYMBOLS}
    runs = [PilotSimulation(lane, start, cost) for lane, cost in cases]
    for t in range(start, end + 1, STEP):
        entry = t % (4 * HOUR) == 0 and t < end - 267000000
        if not entry and not any(
            r.active or any(s.payload.get("pending_confirmation") for s in r.states.values())
            for r in runs
        ):
            continue
        marks = {a: m.mark(t) for a, m in markets.items()}
        funding = [m.funds[t] for m in markets.values() if t in m.funds]
        digest = sha256(f"DEV:{t}:{stress}".encode()).hexdigest()
        frame = CrossAssetFrameV2(
            digest,
            t,
            t,
            SYMBOLS,
            "DEV",
            "J2",
            digest,
            {a: m.snapshot(t, entry) for a, m in markets.items()},
        )
        for run in runs:
            run.cycle(frame, marks, funding, admit=entry)
            for a, s in run.states.items():
                if s.payload.get("pending_confirmation"):
                    kind = "defer"
                elif a in run.active and run.active[a].filled and s.payload.get("best"):
                    kind = "position"
                else:
                    continue
                if kind not in restarts:
                    restored = StrategyStateV2.from_json(
                        s.to_json(), expected_sha256=s.state_sha256
                    )
                    assert restored.to_json() == s.to_json()
                    run.states[a] = restored
                    restarts[kind] = {
                        "before": s.state_sha256,
                        "after": restored.state_sha256,
                        "strategy_id": s.strategy_id,
                        "symbol": a,
                        "cycle_ms": t,
                        "state": s.to_canonical_dict(),
                    }
    return runs
