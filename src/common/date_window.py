"""Understand date expressions in questions, in the briefing time zone (L0)."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta

from src.common.time_utils import ms_to_uk_dt, uk_local_ms


@dataclass(frozen=True, slots=True)
class DateWindow:
    """A closed-open time range and the days it covers."""

    start_ms: int
    end_ms: int
    first_day: date
    last_day: date

    @property
    def label(self) -> str:
        """Readable form such as '12 月 7 日' or '12 月 1 日至 12 月 7 日'."""
        first, last = (f"{day.month} 月 {day.day} 日" for day in (self.first_day, self.last_day))
        return first if first == last else f"{first}至 {last}"


def _month(day: date, months_back: int = 0) -> tuple[date, date]:
    index = day.year * 12 + day.month - 1 - months_back
    first = date(index // 12, index % 12 + 1, 1)
    following = date((index + 1) // 12, (index + 1) % 12 + 1, 1)
    return first, following - timedelta(days=1)


def _week(day: date, weeks_back: int = 0) -> tuple[date, date]:
    monday = day - timedelta(days=day.weekday() + 7 * weeks_back)
    return monday, monday + timedelta(days=6)


def _single(offset: int) -> Callable[[date], tuple[date, date]]:
    return lambda today: (today - timedelta(days=offset),) * 2  # type: ignore[return-value]


_RELATIVE: tuple[tuple[re.Pattern[str], Callable[[date], tuple[date, date]]], ...] = (
    (re.compile(r"前天"), _single(2)),
    (re.compile(r"昨[天日晚]|\byesterday\b", re.I), _single(1)),
    (re.compile(r"今[天日早晚](?!头条)|\btoday\b", re.I), _single(0)),
    (re.compile(r"上上个?(?:周|星期)"), lambda d: _week(d, 2)),
    (re.compile(r"上个?(?:周|星期)|\blast week\b", re.I), lambda d: _week(d, 1)),
    (re.compile(r"[本这]一?个?(?:周|星期)|\bthis week\b", re.I), _week),
    (re.compile(r"上个?月|\blast month\b", re.I), lambda d: _month(d, 1)),
    (re.compile(r"[本这]个?月|\bthis month\b", re.I), _month),
)
_LAST_DAYS_RE = re.compile(r"(?:最近|过去|近)\s*(\d{1,3}|[一二两三四五六七八九十])\s*(天|日|周|个?星期|个月)")
_WEEKDAY_RE = re.compile(r"(?<![一两每上])(上上|上|本|这)?个?(?:周|星期)([一二三四五六日天])(?!次)")
_WEEKS_BACK = {"上上": 2, "上": 1, "本": 0, "这": 0}
_RANGE_RE = re.compile(
    r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?\s*(?:到|至|-|~|—)\s*(?:(\d{1,2})\s*月\s*)?(\d{1,2})\s*[日号]"
)
_ISO_RE = re.compile(r"(?<!\d)(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})(?!\d)日?")
_MONTH_DAY_RE = re.compile(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]")
_NUMERALS = {char: value for value, char in enumerate("一二三四五六七八九十", start=1)} | {"两": 2}
_UNIT_DAYS = {"天": 1, "日": 1, "周": 7, "个月": 30}


def _past_day(month: int, day: int, today: date) -> date:
    """The latest occurrence of a calendar day that is not in the future."""
    found = date(today.year, month, day)
    return found if found <= today else date(today.year - 1, month, day)


def _explicit_range(text: str, today: date) -> tuple[date, date, str] | None:
    match = _RANGE_RE.search(text)
    if not match:
        return None
    month, first_day, last_month, last_day = match.groups()
    try:
        first = _past_day(int(month), int(first_day), today)
        last = date(first.year, int(last_month or month), int(last_day))
    except ValueError:
        return None
    return (first, last, match.group(0)) if first <= last else None


def _weekday(text: str, today: date) -> tuple[date, str] | None:
    match = _WEEKDAY_RE.search(text)
    if not match:
        return None
    prefix, name = match.groups()
    index = "一二三四五六日".index("日" if name == "天" else name)
    if prefix:
        return _week(today, _WEEKS_BACK[prefix])[0] + timedelta(days=index), match.group(0)
    return today - timedelta(days=(today.weekday() - index) % 7), match.group(0)


def _explicit_day(text: str, today: date) -> tuple[date, str] | None:
    """Find a calendar date; one without a year means its latest past occurrence."""
    match = _ISO_RE.search(text)
    try:
        if match:
            return date(*(int(part) for part in match.groups())), match.group(0)
        match = _MONTH_DAY_RE.search(text)
        if match:
            return _past_day(int(match.group(1)), int(match.group(2)), today), match.group(0)
    except ValueError:
        return None
    return None


def _find_days(text: str, today: date) -> tuple[date, date, str] | None:
    period = _explicit_range(text, today)
    if period:
        return period
    explicit = _explicit_day(text, today) or _weekday(text, today)
    if explicit:
        return explicit[0], explicit[0], explicit[1]
    match = _LAST_DAYS_RE.search(text)
    if match:
        count = int(match.group(1)) if match.group(1).isdigit() else _NUMERALS[match.group(1)]
        span = count * _UNIT_DAYS.get(match.group(2), 7)
        return today - timedelta(days=max(1, span) - 1), today, match.group(0)
    for pattern, resolve in _RELATIVE:
        match = pattern.search(text)
        if match:
            return *resolve(today), match.group(0)
    return None


def find_date_window(text: str, now_ms: int) -> tuple[DateWindow | None, str]:
    """Return the period a question is about and the question without that expression."""
    today = ms_to_uk_dt(now_ms).date()
    found = _find_days(text, today)
    if found is None:
        return None, text
    first, last, expression = found
    start_ms = uk_local_ms(first.isoformat(), 0, 0)
    end_ms = uk_local_ms((last + timedelta(days=1)).isoformat(), 0, 0)
    return DateWindow(start_ms, end_ms, first, last), text.replace(expression, " ", 1).strip()
