"""Explicit exchange calendar; unknown years fail closed instead of guessing."""

import json
import logging
from collections.abc import Iterable
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo


CALENDAR = {
    int(year): entry for year, entry in json.loads(
        Path(__file__).with_name("exchange-calendar.json").read_text(encoding="utf-8")
    ).items()
}
SHANGHAI = ZoneInfo("Asia/Shanghai")


class UnverifiedCalendarYearError(ValueError):
    pass


def calendar_status(year: int) -> str:
    status = CALENDAR.get(year, {}).get("status")
    if status not in {"exchange_confirmed", "provisional"}:
        raise UnverifiedCalendarYearError(f"尚未配置 {year} 年交易日历，停止发布")
    return status


def log_provisional_calendar(years: Iterable[int], *, context: str) -> None:
    for year in sorted(set(years)):
        if calendar_status(year) == "provisional":
            entry = CALENDAR[year]
            logging.getLogger(__name__).warning("%s：使用 %s 年临时交易日历，%s 来源：%s", context, year, entry["note"], entry["source"])


def is_session(day: date) -> bool:
    calendar_status(day.year)
    key = day.isoformat()
    return day.weekday() < 5 and not any(
        start <= key <= end for start, end in CALENDAR[day.year]["holidays"]
    )


def next_session(day: str) -> str:
    candidate = date.fromisoformat(day) + timedelta(days=1)
    while not is_session(candidate):
        candidate += timedelta(days=1)
    return candidate.isoformat()


def latest_closed_session(now: datetime | None = None) -> str:
    now = (now or datetime.now(SHANGHAI)).astimezone(SHANGHAI)
    calendar_status(now.year)
    expected = now.date()
    if now.time() < time(15, 5):
        expected -= timedelta(days=1)
    while not is_session(expected):
        expected -= timedelta(days=1)
    return expected.isoformat()


def require_calendar_coverage(now: datetime | None = None) -> str:
    now = (now or datetime.now(SHANGHAI)).astimezone(SHANGHAI)
    close = latest_closed_session(now)
    following = next_session(close)
    log_provisional_calendar(
        range(int(close[:4]), int(following[:4]) + 1), context=f"收盘 {close}，下一交易日 {following}"
    )
    return close


def require_latest_close(day: str, now: datetime | None = None) -> None:
    expected = latest_closed_session(now)
    if day != expected:
        raise RuntimeError(f"行情过期或未收盘：需要 {expected}，实际 {day}，停止发布")
