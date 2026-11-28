"""Reviewed exchange calendar; unknown years fail closed instead of guessing."""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo


# 上交所2026年休市安排；周末调休不意味着证券市场开市。
# https://www.sse.com.cn/disclosure/dealinstruc/closed/
HOLIDAY_RANGES = {
    2026: (
        ("2026-01-01", "2026-01-03"), ("2026-02-15", "2026-02-23"),
        ("2026-04-04", "2026-04-06"), ("2026-05-01", "2026-05-05"),
        ("2026-06-19", "2026-06-21"), ("2026-09-25", "2026-09-27"),
        ("2026-10-01", "2026-10-07"),
    ),
}
SHANGHAI = ZoneInfo("Asia/Shanghai")


class UnverifiedCalendarYearError(ValueError):
    pass


def is_session(day: date) -> bool:
    if day.year not in HOLIDAY_RANGES:
        raise UnverifiedCalendarYearError(f"尚未核实 {day.year} 年交易日历，停止生成指令")
    return day.weekday() < 5 and not any(
        start <= day.isoformat() <= end for start, end in HOLIDAY_RANGES[day.year]
    )


def next_session(day: str) -> str:
    candidate = date.fromisoformat(day) + timedelta(days=1)
    while not is_session(candidate):
        candidate += timedelta(days=1)
    return candidate.isoformat()


def _latest_closed_session(now: datetime | None) -> str:
    now = (now or datetime.now(SHANGHAI)).astimezone(SHANGHAI)
    expected = now.date()
    if now.time() < time(15, 5):
        expected -= timedelta(days=1)
    while not is_session(expected):
        expected -= timedelta(days=1)
    return expected.isoformat()


def require_calendar_coverage(now: datetime | None = None) -> None:
    next_session(_latest_closed_session(now))


def require_latest_close(day: str, now: datetime | None = None) -> None:
    expected = _latest_closed_session(now)
    if day != expected:
        raise RuntimeError(f"行情过期或未收盘：需要 {expected}，实际 {day}，停止发布")
