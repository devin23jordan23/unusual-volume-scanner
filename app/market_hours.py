from calendar import monthrange
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo


def is_market_open(
    tz_name: str = "America/New_York", now: datetime | None = None,
) -> bool:
    local = _local_now(tz_name, now)
    close = market_session_close(local.date())
    return close is not None and time(9, 30) <= local.time() < close


def is_premarket(
    tz_name: str = "America/New_York", now: datetime | None = None,
) -> bool:
    local = _local_now(tz_name, now)
    return market_session_close(local.date()) is not None and time(8, 0) <= local.time() < time(9, 30)


def market_session_close(day: date) -> time | None:
    if day.weekday() >= 5 or day in market_holidays(day.year):
        return None
    if day in early_close_days(day.year):
        return time(13, 0)
    return time(16, 0)


def market_holidays(year: int) -> set[date]:
    holidays = {
        _new_year_observed(year),
        _nth_weekday(year, 1, 0, 3),
        _nth_weekday(year, 2, 0, 3),
        _easter_sunday(year) - timedelta(days=2),
        _last_weekday(year, 5, 0),
        _observed(date(year, 6, 19)),
        _observed(date(year, 7, 4)),
        _nth_weekday(year, 9, 0, 1),
        _nth_weekday(year, 11, 3, 4),
        _observed(date(year, 12, 25)),
    }
    return {day for day in holidays if day.year == year}


def early_close_days(year: int) -> set[date]:
    thanksgiving = _nth_weekday(year, 11, 3, 4)
    candidates = {thanksgiving + timedelta(days=1)}
    july_fourth = date(year, 7, 4)
    if july_fourth.weekday() in {1, 2, 3, 4}:
        candidates.add(july_fourth - timedelta(days=1))
    christmas_eve = date(year, 12, 24)
    if christmas_eve.weekday() < 5:
        candidates.add(christmas_eve)
    holidays = market_holidays(year)
    return {day for day in candidates if day.weekday() < 5 and day not in holidays}


def _local_now(tz_name: str, now: datetime | None) -> datetime:
    timezone = ZoneInfo(tz_name)
    if now is None:
        return datetime.now(timezone)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone)
    return now.astimezone(timezone)


def _observed(day: date) -> date:
    if day.weekday() == 5:
        return day - timedelta(days=1)
    if day.weekday() == 6:
        return day + timedelta(days=1)
    return day


def _new_year_observed(year: int) -> date:
    day = date(year, 1, 1)
    if day.weekday() == 6:
        return day + timedelta(days=1)
    return day


def _nth_weekday(year: int, month: int, weekday: int, occurrence: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (occurrence - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    last = date(year, month, monthrange(year, month)[1])
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _easter_sunday(year: int) -> date:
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
    return date(year, month, day)
