"""UTC epoch millisecond helpers and conversion to the hub's configured time zone.

Function names keep their historical ``uk`` prefix, like the ``uk_date`` columns they fill. The zone
is Europe/London unless ``pipeline.time_zone`` says otherwise.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

DEFAULT_TIME_ZONE = "Europe/London"
_zone = ZoneInfo(DEFAULT_TIME_ZONE)


def set_time_zone(name: str) -> None:
    """Set the zone used for issue dates, schedules and displayed times in this process."""
    global _zone
    _zone = ZoneInfo(name)


def time_zone_name() -> str:
    """Return the configured IANA zone name."""
    return _zone.key


def now_utc_ms() -> int:
    """Return current wall-clock time as UTC epoch milliseconds."""
    return int(datetime.now(tz=UTC).timestamp() * 1000)


def ms_to_utc_dt(ms: int) -> datetime:
    """Convert UTC epoch milliseconds to a timezone-aware UTC datetime."""
    return datetime.fromtimestamp(ms / 1000.0, tz=UTC)


def ms_to_uk_dt(ms: int) -> datetime:
    """Convert UTC epoch milliseconds to a datetime in the hub's time zone."""
    return ms_to_utc_dt(ms).astimezone(_zone)


def ms_to_utc_date(ms: int) -> str:
    """Format UTC epoch milliseconds as YYYY-MM-DD in UTC."""
    return ms_to_utc_dt(ms).strftime("%Y-%m-%d")


def ms_to_uk_date(ms: int) -> str:
    """Format UTC epoch milliseconds as YYYY-MM-DD in the hub's time zone."""
    return ms_to_uk_dt(ms).strftime("%Y-%m-%d")


def ms_to_uk_week_key(ms: int) -> str:
    """Format UTC epoch milliseconds as ISO week key YYYY-Www in the hub's time zone."""
    iso_year, iso_week, _ = ms_to_uk_dt(ms).isocalendar()
    return f"{iso_year}-W{iso_week:02d}"


def uk_local_ms(uk_date: str, hour: int, minute: int) -> int:
    """Return UTC epoch ms for a wall-clock time on a calendar day in the hub's time zone."""
    local = datetime.fromisoformat(uk_date).replace(hour=hour, minute=minute, tzinfo=_zone)
    return int(local.timestamp() * 1000)


def shift_uk_date(uk_date: str, days: int) -> str:
    """Return the YYYY-MM-DD calendar day that is ``days`` away from ``uk_date``."""
    return (datetime.fromisoformat(uk_date) + timedelta(days=days)).strftime("%Y-%m-%d")


def ms_to_utc_month(ms: int) -> str:
    """Format UTC epoch milliseconds as YYYY-MM in UTC."""
    return ms_to_utc_dt(ms).strftime("%Y-%m")


def ms_to_iso_utc(ms: int) -> str:
    """Format UTC epoch milliseconds as readable UTC timestamp."""
    return ms_to_utc_dt(ms).strftime("%Y-%m-%d %H:%M UTC")


def ms_to_iso_uk(ms: int) -> str:
    """Format UTC epoch milliseconds as a readable local timestamp."""
    return ms_to_uk_dt(ms).strftime("%Y-%m-%d %H:%M %Z")


def utc_midnight_ms(reference_ms: int | None = None) -> int:
    """Return 00:00:00.000 UTC epoch ms for the UTC day containing reference_ms."""
    ref = ms_to_utc_dt(reference_ms if reference_ms is not None else now_utc_ms())
    midnight = ref.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(midnight.timestamp() * 1000)


def utc_month_start_ms(reference_ms: int | None = None) -> int:
    """Return 00:00:00.000 UTC epoch ms for day 1 of the UTC month containing reference_ms."""
    ref = ms_to_utc_dt(reference_ms if reference_ms is not None else now_utc_ms())
    first = ref.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return int(first.timestamp() * 1000)


def uk_window_start_ms(days_back: int = 7, reference_ms: int | None = None) -> int:
    """Return UTC epoch ms corresponding to days_back before reference_ms."""
    ref_ms = reference_ms if reference_ms is not None else now_utc_ms()
    return int((ms_to_utc_dt(ref_ms) - timedelta(days=days_back)).timestamp() * 1000)


def parse_datetime_to_ms(raw: str | None) -> int | None:
    """Parse ISO-8601 or RFC-2822 timestamp string to UTC epoch milliseconds."""
    if not raw or not raw.strip():
        return None
    text = raw.strip()
    try:
        iso_text = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(iso_text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return int(dt.astimezone(UTC).timestamp() * 1000)
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return int(dt.astimezone(UTC).timestamp() * 1000)
    except (TypeError, ValueError):
        return None
