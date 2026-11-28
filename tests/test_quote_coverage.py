from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Strategy3"))

from core import quote_coverage
from core.trading_calendar import is_session


class QuoteCoverageTest(unittest.TestCase):
    days = ["2026-12-29", "2026-12-30", "2026-12-31", "2027-01-04", "2027-01-05"]
    codes = ["159206", "601988", "510300"]
    close = days[-1]

    def setUp(self) -> None:
        self.cache = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = {
            "data": {"cache_dir": str(self.cache), "start_date": "20261229"},
            "universe": {"codes": ["159206"]},
            "third_choice": {"code": "601988"},
        }
        self.exceptions = self.cache / "exceptions.json"
        self.exceptions.write_text("[]", encoding="utf-8")
        self.enterContext(patch.object(quote_coverage, "EXCEPTIONS_PATH", self.exceptions))
        self._write_market(self.days)

    def _write(self, code, suffix, days, *, last_close=1.0):
        frame = pd.DataFrame({
            "date": pd.to_datetime(days), "open": 1.0, "close": 1.0, "high": 1.0,
            "low": 1.0, "volume": 100, "amount": 100,
        })
        if len(frame):
            frame.loc[frame.index[-1], "close"] = last_close
        frame.to_parquet(self.cache / f"{code}_daily{suffix}.parquet", index=False)

    def _write_market(self, days):
        for code in self.codes:
            self._write(code, "", days)
            self._write(code, "_raw", days)

    def _check(self):
        with self.assertLogs("core.trading_calendar", "WARNING"):
            quote_coverage.require_quote_coverage(self.config, self.close)

    def _exceptions(self, *entries):
        self.exceptions.write_text(json.dumps(entries), encoding="utf-8")

    def test_complete_quotes_pass_without_needing_holiday_rows(self):
        self._check()

    def test_a_market_wide_missing_session_cannot_disappear_from_the_alignment(self):
        self._write_market([day for day in self.days if day != "2026-12-31"])
        with self.assertRaises(RuntimeError) as failure:
            self._check()
        for code in self.codes:
            self.assertIn(f"{code} raw 行情缺行：2026-12-31", str(failure.exception))

    def test_stale_market_fails_even_if_every_code_stops_on_same_date(self):
        self._write_market(self.days[:-1])
        with self.assertRaisesRegex(RuntimeError, "最近收盘 2027-01-05"):
            self._check()

    def test_single_symbol_and_basis_gap_surfaces_with_exact_date(self):
        self._write("601988", "_raw", self.days[:1] + self.days[2:])
        with self.assertRaises(RuntimeError) as failure:
            self._check()
        self.assertIn("601988 raw 行情缺行：2026-12-30", str(failure.exception))
        self.assertIn("601988 raw/qfq 行情日期不一致：2026-12-30", str(failure.exception))

    def test_benchmark_is_required_and_cannot_be_carried_forward(self):
        self._write("510300", "", self.days, last_close=float("nan"))
        with self.assertRaisesRegex(RuntimeError, "510300 qfq 行情字段无效或日期重复：2027-01-05"):
            self._check()
        self._write("510300", "", self.days[:-1])
        with self.assertRaisesRegex(RuntimeError, "510300 qfq 行情缺行：2027-01-05"):
            self._check()

    def test_bars_on_a_provisional_holiday_are_a_calendar_conflict(self):
        self._write("159206", "", self.days + ["2027-01-01"])
        with self.assertRaisesRegex(RuntimeError, "159206 qfq 行情日期与交易日历冲突：2027-01-01"):
            self._check()

    def test_bars_after_latest_close_are_not_silently_clipped(self):
        self._write("159206", "", self.days + ["2027-01-06"])
        with self.assertRaisesRegex(RuntimeError, "159206 qfq 晚于最近已收盘日：2027-01-06"):
            self._check()

    def test_official_listing_and_historical_suspension_may_explain_missing_bars(self):
        self._exceptions(
            {"code": "159206", "kind": "pre_listing", "listed_on": "2026-12-30", "source": "https://www.szse.cn/fixture"},
            {"code": "601988", "kind": "suspension", "start": "2027-01-04", "end": "2027-01-04", "source": "https://www.sse.com.cn/fixture"},
        )
        for suffix in ("", "_raw"):
            self._write("159206", suffix, self.days[1:])
            self._write("601988", suffix, self.days[:3] + self.days[4:])
        self._check()
        self._write("601988", "", self.days)
        with self.assertRaisesRegex(RuntimeError, "601988 raw/qfq 行情日期不一致：2027-01-04"):
            self._check()

    def test_exceptions_require_a_source_and_can_never_excuse_the_latest_close(self):
        listing = {"code": "159206", "kind": "pre_listing", "listed_on": "2027-01-06", "source": ""}
        self._exceptions(listing)
        with self.assertRaisesRegex(ValueError, "官方公告链接"):
            quote_coverage.require_quote_coverage(self.config, self.close)
        listing["source"] = "https://www.szse.cn/fixture"
        self._exceptions(listing)
        for suffix in ("", "_raw"):
            self._write("159206", suffix, [])
        with self.assertRaisesRegex(RuntimeError, "159206 qfq 行情缺行：2027-01-05"):
            self._check()

    def test_unconfigured_past_year_keeps_existing_history_behavior(self):
        self.config["data"]["start_date"] = "20251230"
        sessions = [str(day.date()) for day in pd.bdate_range("2026-01-01", self.close) if is_session(day.date())]
        self._write_market(sessions)
        self._write("159206", "_raw", ["2025-12-31", *sessions])
        self._check()
