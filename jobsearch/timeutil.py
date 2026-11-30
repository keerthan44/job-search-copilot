from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo


def now_utc() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def to_local(
    iso: str | None, tz: str, date_only: bool = False, date_format: str = "%Y-%m-%d"
) -> str:
    """ISO UTC -> '<date> HH:MM IST' (or just '<date>') for the sheet."""
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(iso).astimezone(ZoneInfo(tz))
    except ValueError:
        return iso  # free text carried over from the sheet; leave as-is
    if date_only:
        return dt.strftime(date_format)
    return dt.strftime(f"{date_format} %H:%M ") + (dt.tzname() or "")


def add_business_days(day: date, n: int) -> date:
    """`n` weekdays (Mon-Fri) after `day`."""
    while n > 0:
        day += timedelta(days=1)
        if day.weekday() < 5:
            n -= 1
    return day


def local_date(iso: str, tz: str) -> date:
    return datetime.fromisoformat(iso).astimezone(ZoneInfo(tz)).date()
