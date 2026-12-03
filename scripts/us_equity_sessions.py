"""Standard US equity session hours used by daily and intraday views."""
import datetime as dt
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


def _nth_weekday(year, month, weekday, occurrence):
    first = dt.date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + dt.timedelta(days=offset + 7 * (occurrence - 1))


def _last_weekday(year, month, weekday):
    if month == 12:
        last = dt.date(year + 1, 1, 1) - dt.timedelta(days=1)
    else:
        last = dt.date(year, month + 1, 1) - dt.timedelta(days=1)
    return last - dt.timedelta(days=(last.weekday() - weekday) % 7)


def _easter_sunday(year):
    """Gregorian Easter (Meeus/Jones/Butcher), used for Good Friday."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = (h + l - 7 * m + 114) % 31 + 1
    return dt.date(year, month, day)


def _observed(date):
    if date.weekday() == 5:
        return date - dt.timedelta(days=1)
    if date.weekday() == 6:
        return date + dt.timedelta(days=1)
    return date


def us_equity_holidays(year):
    """Deterministic standard US equity closures for the requested year."""
    holidays = {}
    for base_year in (year, year + 1):
        for base, name in (
            (dt.date(base_year, 1, 1), "New Year's Day"),
            (dt.date(base_year, 7, 4), "Independence Day"),
            (dt.date(base_year, 12, 25), "Christmas Day"),
        ):
            observed = _observed(base)
            if observed.year == year:
                holidays[observed] = name
    holidays[_nth_weekday(year, 1, 0, 3)] = "Martin Luther King Jr. Day"
    holidays[_nth_weekday(year, 2, 0, 3)] = "Washington's Birthday"
    holidays[_easter_sunday(year) - dt.timedelta(days=2)] = "Good Friday"
    holidays[_last_weekday(year, 5, 0)] = "Memorial Day"
    if year >= 2022:
        holidays[_observed(dt.date(year, 6, 19))] = "Juneteenth"
    holidays[_nth_weekday(year, 9, 0, 1)] = "Labor Day"
    holidays[_nth_weekday(year, 11, 3, 4)] = "Thanksgiving Day"
    return holidays


def market_session(date):
    """Return standard NYSE/Nasdaq session bounds, including common early closes.

    Unscheduled exchange closures remain the responsibility of the required
    event calendar, but weekends, standard holidays, and recurring 13:00 ET
    early closes are deterministic here.
    """
    if date.weekday() >= 5:
        return {"date": date.isoformat(), "open": False, "reason": "weekend", "calendar": "us_equity_v1"}
    holiday = us_equity_holidays(date.year).get(date)
    if holiday:
        return {"date": date.isoformat(), "open": False, "reason": holiday, "calendar": "us_equity_v1"}

    close_time = dt.time(16, 0)
    reason = "regular_session"
    thanksgiving = _nth_weekday(date.year, 11, 3, 4)
    if date == thanksgiving + dt.timedelta(days=1):
        close_time, reason = dt.time(13, 0), "day_after_thanksgiving_early_close"
    elif date.month == 7 and date.day == 3 and date.weekday() <= 3:
        close_time, reason = dt.time(13, 0), "pre_independence_day_early_close"
    elif date.month == 12 and date.day == 24 and date.weekday() <= 3:
        close_time, reason = dt.time(13, 0), "christmas_eve_early_close"

    opened = dt.datetime.combine(date, dt.time(9, 30), tzinfo=ET)
    closed = dt.datetime.combine(date, close_time, tzinfo=ET)
    return {
        "date": date.isoformat(), "open": True,
        "openAt": opened.isoformat(timespec="minutes"),
        "closeAt": closed.isoformat(timespec="minutes"),
        "newEntryStart": (opened + dt.timedelta(minutes=15)).isoformat(timespec="minutes"),
        "newEntryEnd": (closed - dt.timedelta(minutes=90)).isoformat(timespec="minutes"),
        "reason": reason, "earlyClose": close_time != dt.time(16, 0),
        "calendar": "us_equity_v1",
    }
