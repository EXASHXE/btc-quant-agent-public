"""Pure-stdlib NYSE calendar (Rule 7.2, DST-aware) and causal macro event flags.

Zero third-party imports, zero ``quant_research`` imports, zero binary floats.
Uses ``zoneinfo.ZoneInfo("America/New_York")`` for exact EST/EDT session bounds.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from zoneinfo import ZoneInfo

NY_TZ = ZoneInfo("America/New_York")
MS_PER_MINUTE = 60_000
MS_PER_HOUR = 3_600_000
KNOWN_MACRO_EVENT_TYPES: frozenset[str] = frozenset({"FOMC", "CPI", "NFP"})

# Special one-off NYSE full-day closures (aligned with studio/data/exogenous.py).
_NYSE_SPECIAL_CLOSURES: frozenset[date] = frozenset({date(2025, 1, 9)})


def _validate_year(year: int) -> int:
    if type(year) is not int or year < 1990 or year > 2100:
        raise ValueError(f"Unsupported NYSE calendar year: {year!r}")
    return year


def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    """Return the n-th (1-indexed) occurrence of ``weekday`` (Mon=0..Sun=6) in month."""
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday_of_month(year: int, month: int, weekday: int) -> date:
    """Return the last occurrence of ``weekday`` (Mon=0..Sun=6) in month."""
    if month == 12:
        next_month = date(year + 1, 1, 1)
    else:
        next_month = date(year, month + 1, 1)
    last_day = next_month - timedelta(days=1)
    offset = (last_day.weekday() - weekday) % 7
    return last_day - timedelta(days=offset)


def _gregorian_easter(year: int) -> date:
    """Compute Gregorian Easter Sunday (Meeus/Jones/Butcher algorithm)."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    ell = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * ell) // 451
    month = (h + ell - 7 * m + 114) // 31
    day = ((h + ell - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _observed_standard_holiday(d: date) -> date:
    """Observe Saturday on preceding Friday, Sunday on following Monday."""
    if d.weekday() == 5:  # Saturday
        return d - timedelta(days=1)
    if d.weekday() == 6:  # Sunday
        return d + timedelta(days=1)
    return d


def nyse_holidays(year: int) -> frozenset[date]:
    """Return full-day NYSE market closures for ``year`` per NYSE Rule 7.2.

    Specifically enforces Rule 7.2 for New Year's Day:
      - If Jan 1 falls on Sunday, Monday Jan 2 is closed.
      - If Jan 1 falls on Saturday, the Exchange does NOT close on preceding Friday Dec 31.
    """
    yr = _validate_year(year)
    holidays: set[date] = set()

    # 1. New Year's Day (NYSE Rule 7.2: no Friday Dec 31 closure when Jan 1 is Saturday).
    new_years = date(yr, 1, 1)
    if new_years.weekday() == 6:  # Sunday -> observed Monday Jan 2
        holidays.add(date(yr, 1, 2))
    elif new_years.weekday() < 5:  # Mon-Fri
        holidays.add(new_years)

    # 2. Martin Luther King Jr. Day (3rd Monday of January, NYSE observed since 1998)
    if yr >= 1998:
        holidays.add(_nth_weekday_of_month(yr, 1, 0, 3))

    # 3. Washington's Birthday / Presidents' Day (3rd Monday of February)
    holidays.add(_nth_weekday_of_month(yr, 2, 0, 3))

    # 4. Good Friday (2 days before Easter Sunday)
    holidays.add(_gregorian_easter(yr) - timedelta(days=2))

    # 5. Memorial Day (last Monday of May)
    holidays.add(_last_weekday_of_month(yr, 5, 0))

    # 6. Juneteenth National Independence Day (effective 2022)
    if yr >= 2022:
        holidays.add(_observed_standard_holiday(date(yr, 6, 19)))

    # 7. Independence Day (July 4)
    holidays.add(_observed_standard_holiday(date(yr, 7, 4)))

    # 8. Labor Day (1st Monday of September)
    holidays.add(_nth_weekday_of_month(yr, 9, 0, 1))

    # 9. Thanksgiving Day (4th Thursday of November)
    holidays.add(_nth_weekday_of_month(yr, 11, 3, 4))

    # 10. Christmas Day (December 25)
    holidays.add(_observed_standard_holiday(date(yr, 12, 25)))

    holidays.update(d for d in _NYSE_SPECIAL_CLOSURES if d.year == yr)
    return frozenset(d for d in holidays if d.year == yr)


def nyse_early_closes(year: int) -> frozenset[date]:
    """Return NYSE 13:00 ET early-close trading days for ``year``."""
    yr = _validate_year(year)
    holidays = nyse_holidays(yr)
    early: set[date] = set()

    # Day before Independence Day (July 3) if weekday, not a holiday, and July 4 is a weekday.
    jul3 = date(yr, 7, 3)
    if jul3.weekday() < 5 and jul3 not in holidays and date(yr, 7, 4).weekday() < 5:
        early.add(jul3)

    # Day after Thanksgiving (Black Friday)
    black_friday = _nth_weekday_of_month(yr, 11, 3, 4) + timedelta(days=1)
    if black_friday.weekday() < 5 and black_friday not in holidays:
        early.add(black_friday)

    # Christmas Eve (Dec 24) if weekday, not a holiday, and Dec 25 is a weekday.
    dec24 = date(yr, 12, 24)
    if dec24.weekday() < 5 and dec24 not in holidays and date(yr, 12, 25).weekday() < 5:
        early.add(dec24)

    return frozenset(early)


def is_nyse_trading_day(d: date) -> bool:
    """Return True iff ``d`` is a regular or early-close NYSE trading day."""
    if not isinstance(d, date) or isinstance(d, datetime):
        raise TypeError(f"Expected datetime.date, got {type(d).__name__}")
    if d.weekday() >= 5:
        return False
    return d not in nyse_holidays(d.year)


def nyse_session_bounds_ms(d: date) -> tuple[int, int] | None:
    """Return ``(open_utc_ms, close_utc_ms)`` for NYSE date ``d``, or ``None`` if closed."""
    if not is_nyse_trading_day(d):
        return None
    open_dt = datetime(d.year, d.month, d.day, 9, 30, tzinfo=NY_TZ).astimezone(UTC)
    close_hour = 13 if d in nyse_early_closes(d.year) else 16
    close_dt = datetime(d.year, d.month, d.day, close_hour, 0, tzinfo=NY_TZ).astimezone(UTC)
    open_ms = int(open_dt.timestamp()) * 1000 + open_dt.microsecond // 1000
    close_ms = int(close_dt.timestamp()) * 1000 + close_dt.microsecond // 1000
    return open_ms, close_ms


def nyse_close_available_ms(d: date, buffer_minutes: int = 30) -> int | None:
    """Return UTC ms when daily equity bar for ``d`` becomes causally available.

    Equals ``close_utc_ms + buffer_minutes * 60_000`` for trading days, else ``None``.
    """
    if type(buffer_minutes) is not int or buffer_minutes < 0:
        raise ValueError(f"buffer_minutes must be non-negative int, got {buffer_minutes!r}")
    bounds = nyse_session_bounds_ms(d)
    if bounds is None:
        return None
    _, close_ms = bounds
    return close_ms + buffer_minutes * MS_PER_MINUTE


def _format_hours_decimal(delta_ms: int) -> str:
    hours = (Decimal(delta_ms) / Decimal(MS_PER_HOUR)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    if hours == Decimal("0"):
        return "0"
    text = format(hours, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def compute_macro_event_flags(
    as_of_ms: int,
    macro_events: Sequence[Mapping[str, Any]],
    *,
    lookahead_hours: int = 24,
    lookback_hours: int = 24,
) -> dict[str, Any]:
    """Compute causal pre-known macro calendar flags (FOMC/CPI/NFP) at ``as_of_ms``.

    Emits strictly JSON-safe primitives and Decimal strings (zero Python floats).
    """
    if type(as_of_ms) is not int or as_of_ms < 0:
        raise ValueError(f"as_of_ms must be non-negative int, got {as_of_ms!r}")
    if type(lookahead_hours) is not int or lookahead_hours < 0:
        raise ValueError(f"lookahead_hours must be non-negative int, got {lookahead_hours!r}")
    if type(lookback_hours) is not int or lookback_hours < 0:
        raise ValueError(f"lookback_hours must be non-negative int, got {lookback_hours!r}")

    ahead_ms = lookahead_hours * MS_PER_HOUR
    back_ms = lookback_hours * MS_PER_HOUR
    as_of_utc_date = datetime.fromtimestamp(as_of_ms // 1000, tz=UTC).date()

    pre_flags: dict[str, bool] = {"FOMC": False, "CPI": False, "NFP": False}
    post_flags: dict[str, bool] = {"FOMC": False, "CPI": False, "NFP": False}
    macro_event_day = False
    next_event_type: str | None = None
    next_event_ms: int | None = None

    for item in macro_events:
        if not isinstance(item, Mapping):
            raise TypeError("macro_calendar entry must be a mapping")
        event_type = item.get("event_type")
        if type(event_type) is not str or event_type.upper() not in KNOWN_MACRO_EVENT_TYPES:
            raise ValueError(f"Unsupported macro event_type: {event_type!r}")
        etype = event_type.upper()
        scheduled_ms = item.get("scheduled_ms")
        if type(scheduled_ms) is not int or scheduled_ms < 0:
            raise ValueError(f"Macro event {etype} scheduled_ms must be non-negative int")
        avail_ms = item.get("available_ms")
        if avail_ms is not None:
            if type(avail_ms) is not int or avail_ms < 0:
                raise ValueError(f"Macro event {etype} available_ms must be non-negative int")
            if avail_ms > as_of_ms:
                continue

        event_date = datetime.fromtimestamp(scheduled_ms // 1000, tz=UTC).date()
        if event_date == as_of_utc_date:
            macro_event_day = True

        delta_ms = scheduled_ms - as_of_ms
        # Align exact release boundary (delta_ms == 0) with studio macro_event_features: post window.
        if 0 < delta_ms <= ahead_ms:
            pre_flags[etype] = True
        if -back_ms <= delta_ms <= 0:
            post_flags[etype] = True
        if delta_ms > 0 and (next_event_ms is None or scheduled_ms < next_event_ms):
            next_event_ms = scheduled_ms
            next_event_type = etype

    active_types = sorted(
        etype for etype in KNOWN_MACRO_EVENT_TYPES if pre_flags[etype] or post_flags[etype]
    )
    hours_to_next = (
        _format_hours_decimal(next_event_ms - as_of_ms) if next_event_ms is not None else None
    )

    return {
        "source": "local_macro_calendar",
        "calendar_loaded": bool(macro_events),
        "fomc_within_24h": pre_flags["FOMC"],
        "cpi_within_24h": pre_flags["CPI"],
        "nfp_within_24h": pre_flags["NFP"],
        "fomc_post_24h": post_flags["FOMC"],
        "cpi_post_24h": post_flags["CPI"],
        "nfp_post_24h": post_flags["NFP"],
        "macro_event_day": macro_event_day,
        "active_event_types": active_types,
        "next_event_type": next_event_type,
        "next_event_ms": next_event_ms,
        "hours_to_next_event": hours_to_next,
    }
