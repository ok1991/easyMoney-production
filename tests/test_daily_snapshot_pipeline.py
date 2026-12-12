from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "public-ledger"))
sys.path.insert(0, str(ROOT / "Strategy4"))

import run as daily_runner
from config import load_config, universe_codes
from public_ledger.launch import bootstrap_snapshot
from public_ledger.snapshot_store import read_snapshots
from public_ledger.snapshot_validation import validate_holding_bars
from public_ledger.strategy_snapshot import write_snapshot


class DailySnapshotPipelineTest(unittest.TestCase):
    def test_daily_refresh_checks_calendar_before_accessing_quotes(self) -> None:
        shanghai = ZoneInfo("Asia/Shanghai")
        cutoff = datetime(2027, 12, 31, 15, 5, tzinfo=shanghai)
        with (
            patch.object(daily_runner, "refresh_history", side_effect=RuntimeError("offline refresh checkpoint")) as refresh,
            patch.object(daily_runner, "load_ohlc") as load_quotes,
        ):
            for now in (cutoff, datetime(2028, 1, 4, 19, 13, tzinfo=shanghai)):
                with self.subTest(now=now), self.assertRaisesRegex(ValueError, "尚未配置 2028 年交易日历"):
                    daily_runner.run(now=now)
            refresh.assert_not_called()
            load_quotes.assert_not_called()

            with self.assertRaisesRegex(RuntimeError, "offline refresh checkpoint"):
                daily_runner.run(now=cutoff.replace(minute=4))
            refresh.assert_called_once()

    def test_provisional_close_validates_refreshed_quotes_before_alignment(self) -> None:
        now = datetime(2027, 1, 4, 19, 13, tzinfo=ZoneInfo("Asia/Shanghai"))
        with (
            patch.object(daily_runner, "refresh_history") as refresh,
            patch.object(daily_runner, "require_quote_coverage", side_effect=RuntimeError("行情缺行")) as coverage,
            patch.object(daily_runner, "load_ohlc") as aligned,
            self.assertLogs("core.trading_calendar", "WARNING"),
        ):
            with self.assertRaisesRegex(RuntimeError, "行情缺行"):
                daily_runner.run(now=now)
            refresh.assert_called_once()
            coverage.assert_called_once_with(refresh.call_args.args[0], "2027-01-04")
            aligned.assert_not_called()

    def test_local_no_refresh_flag_is_preserved(self) -> None:
        with patch.object(sys, "argv", ["run.py", "--no-refresh"]), patch.object(daily_runner, "run") as run_daily:
            daily_runner.main()
        run_daily.assert_called_once_with(refresh=False)

    def test_real_signal_engine_builder_and_atomic_writer_across_trading_days(self) -> None:
        config = load_config()
        codes = [*universe_codes(config), config["third_choice"]["code"]]
        # 保留预登记要求的 2021 年预热，窗口内按周采样并保留上线周以控制测试耗时。
        dates = pd.bdate_range("2021-01-04", "2021-12-31").union(
            pd.date_range("2022-01-03", "2026-10-19", freq="W-MON")
        ).union(pd.bdate_range("2026-10-23", "2026-11-03"))
        trend = 5 + np.arange(len(dates)) * 0.001
        base = pd.DataFrame({code: trend for code in codes}, index=dates)
        panels = {field: base.copy() for field in ("open", "close", "high", "low")}
        panels["volume"] = base * 100000
        panels["amount"] = base * 1000000
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            benchmark = root / "benchmark.parquet"
            pd.DataFrame({"date": dates, "close": trend}).to_parquet(benchmark)
            history = root / "published.jsonl"
            history.write_text(json.dumps(bootstrap_snapshot()) + "\n", encoding="utf-8")
            output = root / "production.jsonl"
            holding_bars_path = root / "holding-bars.json"
            for day in ("2026-10-27", "2026-10-28", "2026-11-03"):
                before = read_snapshots(history)
                ohlc = {field: panel.loc[:day] for field, panel in panels.items()}
                with patch("strategy.load_ohlc", return_value=ohlc), patch("public_ledger.strategy_snapshot.BENCHMARK_PATH", benchmark):
                    write_snapshot(output, history_path=history)
                rows = read_snapshots(output)
                holding_bars = json.loads(
                    holding_bars_path.read_text(encoding="utf-8")
                )
                validate_holding_bars(holding_bars, rows[-1])
                self.assertEqual(holding_bars["as_of"], day)
                self.assertEqual(holding_bars["code"], rows[-1]["positions"][0]["code"])
                self.assertEqual(rows[:-1], before)
                self.assertEqual(rows[-1]["account"]["as_of"], day)
                self.assertTrue(rows[-1]["fills"])
                self.assertTrue(rows[-1]["positions"])
                history.write_bytes(output.read_bytes())
            self.assertEqual([row["account"]["as_of"] for row in rows], ["2026-10-25", "2026-10-27", "2026-10-28", "2026-11-03"])
            self.assertEqual(rows[1]["fills"], rows[2]["fills"])
            for row in rows[1:-1]:
                self.assertNotIn("next_primary_review_date", row["next_instruction"])
            self.assertEqual(rows[-1]["next_instruction"]["next_primary_review_date"], "2026-11-04")


if __name__ == "__main__":
    unittest.main()
