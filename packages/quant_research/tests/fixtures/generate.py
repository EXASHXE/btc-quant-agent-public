"""Write fabricated USD-M archive files for end-to-end offline tests and a sample report."""

import argparse
import csv
from decimal import localcontext
from pathlib import Path

from quant_research._common import CONTEXT, FRAMES, FUNDING_WIDTH, MINUTE, D
from quant_research.ingestion import COLUMNS

SIGNAL_END = 1_735_689_600_000
START_MS = SIGNAL_END + 5 * MINUTE
END_MS = SIGNAL_END + 110 * MINUTE
PULLBACK = {
    -4: ("100.95", "101.30", "100.50", "100.95"),
    -3: ("100.95", "101.16", "98.95", "99.25"),
    -2: ("99.25", "99.70", "99.02", "99.28"),
    -1: ("99.28", "99.66", "99.14", "99.47"),
    0: ("99.47", "100.58", "99.35", "100.39"),
}
EARLY = {
    -4: ("100.89", "101.12", "100.65", "100.98"),
    -3: ("100.98", "101.20", "100.72", "100.93"),
    -2: ("100.93", "101.18", "100.80", "101.04"),
    -1: ("101.04", "101.24", "100.84", "101.10"),
    0: ("101.09", "101.90", "101.00", "101.74"),
}


def _prices(frame, i, family, variant):
    entry = D("100.74") if family == "TREND_PULLBACK" else D("102.11")
    close = 101 + D(i) * D("0.26")
    opened, high, low = close - D("0.32"), close + D("0.27"), close - D("0.55")
    if frame == "1d":
        close = 97 + D(i % 7) * D("0.45")
        opened, high, low = close - D("0.21"), close + D("0.38"), close - D("0.43")
        if i == -9:
            high = D("110.25")
    elif frame == "4h":
        if variant == "chop":
            close = D("100") + D(i) * D("0.001") * (-1 if i % 2 else 1)
            opened, high, low = close, close + D("0.32"), close - D("0.32")
        elif i == -12:
            high = D("101.28") if variant == "tight" else D("107.30")
    elif frame == "1h":
        data = PULLBACK if family == "TREND_PULLBACK" else EARLY
        if i in data:
            opened, high, low, close = map(D, data[i])
        if i > 0:
            opened, high, low, close = entry, entry + D("0.17"), entry - D("0.17"), entry
        if i == 0 and variant == "misaligned":
            opened, high, low, close = map(D, ("90.4", "90.8", "89.8", "90.0"))
        if i == 0 and variant == "no-family":
            opened = close
    elif frame == "15m":
        if i in (1, 2) and variant != "expired":
            near = D("100.75") if family == "TREND_PULLBACK" else D("102.10")
            opened, high, low, close = near - D("0.50"), near + D("0.05"), near - D("0.60"), near
        else:
            close = entry - D("0.62") if i < 3 or variant == "expired" else entry
            opened, high, low = close - D("0.07"), close + D("0.10"), close - D("0.15")
    else:
        close = entry - D("0.32") if i <= 5 else entry
        opened, high, low = close - D("0.06"), close + D("0.12"), close - D("0.16")
        if i == 8 and variant != "expired":
            high = D("104.50")
        if i == 11 and variant == "later-stop":
            low = D("96.00")
    return opened, high, low, close


def _write(path, header, rows):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)
    return path


def archives(
    destination,
    symbol="BTCUSDT",
    *,
    family="TREND_PULLBACK",
    direction="LONG",
    variant="base",
    mutate_after=None,
    warmup=35,
):
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    inputs = []
    with localcontext(CONTEXT):
        for frame, width in FRAMES.items():
            rows = []
            final_index = (END_MS - SIGNAL_END) // width
            for i in range(-warmup + 1, max(1, final_index + 1)):
                end = SIGNAL_END + i * width
                opened, high, low, close = _prices(frame, i, family, variant)
                if mutate_after is not None and end > mutate_after:
                    close -= 2
                    low = min(low, close - 1)
                if direction == "SHORT":
                    opened, high, low, close = 200 - opened, 200 - low, 200 - high, 200 - close
                rows.append(
                    [
                        end - width,
                        opened,
                        high,
                        low,
                        close,
                        "12.3400",
                        end - 1,
                        "100.123000",
                        7,
                        "5.000",
                        "55.0010",
                        "0",
                    ]
                )
            inputs.append(
                _write(destination / f"{symbol}-{frame}-2025-01.csv", COLUMNS["klines"], rows)
            )

        funding = [
            (stamp, 8, "-0.00001500" if i % 2 else "0.00010000", "101.00")
            for i in range(-9, 1)
            if (stamp := SIGNAL_END + i * FUNDING_WIDTH) >= 0
        ]
        inputs.append(
            _write(destination / f"{symbol}-fundingRate-2025-01.csv", COLUMNS["funding"], funding)
        )
        oi = [
            (SIGNAL_END + i * FRAMES["5m"], symbol, "10000.100", "999999.0100")
            for i in range(-2, 4)
        ]
        inputs.append(_write(destination / f"{symbol}-metrics-2025-01-01.csv", COLUMNS["oi"], oi))
    return inputs


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    archives(args.output)
    archives(args.output, "ETHUSDT", family="EARLY_CONTINUATION", direction="SHORT")
    archives(args.output, "SOLUSDT", variant="chop")


if __name__ == "__main__":
    main()
