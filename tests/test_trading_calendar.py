from __future__ import annotations

import sys
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Strategy4"))

from core.trading_calendar import SHANGHAI, is_session, latest_closed_session, next_session, require_calendar_coverage


class TradingCalendarTest(unittest.TestCase):
    def test_all_provisional_holidays_are_closed_inclusively(self) -> None:
        for start, end, previous, following in (
            ("01-01", "01-03", "2026-12-31", "01-04"),
            ("02-05", "02-13", "2027-02-04", "02-15"),
            ("04-03", "04-05", "2027-04-02", "04-06"),
            ("05-01", "05-05", "2027-04-30", "05-06"),
            ("06-09", "06-09", "2027-06-08", "06-10"),
            ("09-15", "09-15", "2027-09-14", "09-16"),
            ("10-01", "10-07", "2027-09-30", "10-08"),
        ):
            with self.subTest(start=start, end=end):
                day = date.fromisoformat(f"2027-{start}")
                while day <= date.fromisoformat(f"2027-{end}"):
                    self.assertFalse(is_session(day), str(day))
                    day += timedelta(days=1)
                self.assertEqual(next_session(previous), f"2027-{following}")

    def test_makeup_workdays_do_not_open_the_exchange(self) -> None:
        for key in ("01-31", "02-14", "05-08", "09-26", "10-09"):
            with self.subTest(day=key):
                self.assertFalse(is_session(date.fromisoformat(f"2027-{key}")))

    def test_cross_year_preflight_logs_provisional_calendar_and_honors_close_cutoff(self) -> None:
        with self.assertLogs("core.trading_calendar", "WARNING") as logs:
            self.assertEqual(require_calendar_coverage(datetime(2026, 12, 31, 15, 5, tzinfo=SHANGHAI)), "2026-12-31")
        self.assertIn("下一交易日 2027-01-04", logs.output[0])
        self.assertIn("尚未经交易所确认", logs.output[0])
        jan_fourth = datetime(2027, 1, 4, 15, 5, tzinfo=SHANGHAI)
        self.assertEqual(latest_closed_session(jan_fourth.replace(minute=4)), "2026-12-31")
        self.assertEqual(latest_closed_session(jan_fourth), "2027-01-04")
        self.assertEqual(latest_closed_session(jan_fourth.replace(month=2, day=5, hour=19)), "2027-02-04")

    def test_unconfigured_years_are_not_inferred_even_on_weekends(self) -> None:
        with self.assertRaisesRegex(ValueError, "尚未配置 2028 年"):
            next_session("2027-12-31")
        with self.assertRaisesRegex(ValueError, "尚未配置 2028 年"):
            latest_closed_session(datetime(2028, 1, 1, 10, tzinfo=SHANGHAI))
