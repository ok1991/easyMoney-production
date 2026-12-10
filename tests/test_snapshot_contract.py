from __future__ import annotations

import json
import copy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "public-ledger"))
sys.path.insert(0, str(ROOT / "Strategy4"))

from public_ledger.launch import (  # noqa: E402
    LAUNCH_DATE,
    bootstrap_snapshot,
    validate_forward_only_snapshot,
)
from public_ledger.strategy_snapshot import write_snapshot  # noqa: E402
from public_ledger.snapshot_store import read_snapshots  # noqa: E402
from public_ledger.snapshot_history import append_snapshot  # noqa: E402


class SnapshotContractTest(unittest.TestCase):
    def test_bootstrap_passes_forward_only_contract(self) -> None:
        snapshot = bootstrap_snapshot()
        validate_forward_only_snapshot(snapshot, LAUNCH_DATE)
        self.assertEqual(snapshot["account"]["as_of"], LAUNCH_DATE)
        self.assertEqual(snapshot["valuation"]["total_equity"], 10000.0)
        self.assertEqual(snapshot["positions"], [])
        self.assertEqual(snapshot["fills"], [])

    def test_prelaunch_facts_are_rejected(self) -> None:
        snapshot = bootstrap_snapshot()
        snapshot["fills"] = [
            {
                "date": "2026-10-24",
                "code": "601988",
                "side": "BUY",
            }
        ]
        with self.assertRaisesRegex(RuntimeError, "早于上线日期"):
            validate_forward_only_snapshot(snapshot, LAUNCH_DATE)

    @staticmethod
    def _day(day: str) -> dict:
        row = bootstrap_snapshot()
        row["account"]["as_of"] = row["valuation"]["date"] = day
        if day > LAUNCH_DATE:
            row["performance"]["period_end"] = day
            row["performance"]["series"].append(
                {"date": day, "total_equity": 10000, "drawdown": 0, "benchmark_equity": 10000}
            )
        return row

    def test_consecutive_daily_writes_and_same_day_retry_preserve_history(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "public-snapshots.jsonl"
            history = [bootstrap_snapshot()]
            target.write_text(json.dumps(history[0]) + "\n", encoding="utf-8")
            for day in ("2026-10-26", "2026-10-27"):
                row = copy.deepcopy(history[-1])
                row["account"]["as_of"] = row["valuation"]["date"] = day
                row["performance"]["period_end"] = day
                row["performance"]["series"].append(
                    {"date": day, "total_equity": 10000, "drawdown": 0, "benchmark_equity": 10000}
                )
                with patch("public_ledger.strategy_snapshot.build_snapshot", return_value=row):
                    write_snapshot(target)
                    before_retry = target.read_bytes()
                    write_snapshot(target)
                    self.assertEqual(target.read_bytes(), before_retry)
                history.append(row)
                self.assertEqual(read_snapshots(target), history)
            self.assertEqual([row["account"]["as_of"] for row in read_snapshots(target)], [LAUNCH_DATE, "2026-10-26", "2026-10-27"])

    def test_published_history_wins_over_daily_production_bootstrap(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "production.jsonl"
            target.write_text(json.dumps(bootstrap_snapshot()) + "\n", encoding="utf-8")
            history = root / "published.jsonl"
            rows = [bootstrap_snapshot(), self._day("2026-10-26")]
            history.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            latest = copy.deepcopy(rows[-1])
            latest["account"]["as_of"] = latest["valuation"]["date"] = "2026-10-27"
            latest["performance"]["period_end"] = "2026-10-27"
            latest["performance"]["series"].append(
                {"date": "2026-10-27", "total_equity": 10000, "drawdown": 0, "benchmark_equity": 10000}
            )
            before_history = history.read_bytes()
            with patch("public_ledger.strategy_snapshot.build_snapshot", return_value=latest):
                write_snapshot(target, history_path=history)
            self.assertEqual(read_snapshots(target), [*rows, latest])
            self.assertEqual(history.read_bytes(), before_history)

    def test_same_day_retry_does_not_backfill_review_date(self) -> None:
        current = self._day("2026-11-02")
        current["next_instruction"] = {"signal_date": "2026-11-02", "execute_date": "2026-11-03", "action": "HOLD"}
        candidate = copy.deepcopy(current)
        candidate["next_instruction"]["next_primary_review_date"] = "2026-11-18"
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "history.jsonl"
            target.write_text(json.dumps(current) + "\n", encoding="utf-8")
            before = target.read_bytes()
            with patch("public_ledger.strategy_snapshot.build_snapshot", return_value=candidate):
                write_snapshot(target)
                self.assertEqual(target.read_bytes(), before)
                candidate["next_instruction"].update(action="SELL", next_primary_review_date="2026-11-18")
                with self.assertRaisesRegex(RuntimeError, "同日快照"):
                    write_snapshot(target)
                self.assertEqual(target.read_bytes(), before)

    def test_same_day_display_only_retry_is_ignored_without_overwrite(self) -> None:
        current = self._day("2026-10-26")
        current["next_instruction"] = {
            "signal_date": "2026-10-26",
            "execute_date": "2026-10-27",
            "action": "HOLD",
            "holding_close": 7.12,
            "holding_limit": 7.35,
            "holding_status": "below",
            "holding_comparison": "strict_greater_than",
        }
        current["fills"] = [
            {
                "date": "2026-10-26",
                "code": "601988",
                "side": "BUY",
                "quantity": 100,
                "price": 7.0,
                "amount": 700.0,
                "commission": 0.11,
                "pnl": None,
            }
        ]
        candidate = copy.deepcopy(current)
        candidate["next_instruction"]["holding_limit"] = 7.36
        candidate["fills"][0]["intent"] = "RESTORE"
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "history.jsonl"
            target.write_text(json.dumps(current) + "\n", encoding="utf-8")
            before = target.read_bytes()
            with patch("public_ledger.strategy_snapshot.build_snapshot", return_value=candidate):
                write_snapshot(target)
                self.assertEqual(target.read_bytes(), before)
                candidate["fills"][0].update(price=7.01, amount=701.0)
                with self.assertRaisesRegex(RuntimeError, "同日快照"):
                    write_snapshot(target)
                self.assertEqual(target.read_bytes(), before)

    def test_same_day_legacy_position_can_gain_cost_amount_without_overwrite(self) -> None:
        current = self._day("2026-10-26")
        current["positions"] = [
            {
                "code": "601988",
                "name": "中国银行",
                "quantity": 700,
                "cost_price": 3.380507,
                "last_price": 3.39,
                "market_value": 2373.0,
                "pnl_pct": 0.002808,
                "pnl_amount": 6.65,
            }
        ]
        current["valuation"].update(
            cash=310.55, market_value=2373.0, total_equity=2683.55
        )
        current["performance"]["series"][-1].update(
            total_equity=2683.55, drawdown=-0.731645
        )
        candidate = copy.deepcopy(current)
        candidate["positions"][0]["cost_amount"] = 2366.36
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "history.jsonl"
            target.write_text(json.dumps(current) + "\n", encoding="utf-8")
            before = target.read_bytes()
            with patch("public_ledger.strategy_snapshot.build_snapshot", return_value=candidate):
                write_snapshot(target)
                self.assertEqual(target.read_bytes(), before)
                candidate["positions"][0].update(
                    cost_price=3.38,
                    cost_amount=2366.0,
                    pnl_amount=7.0,
                    pnl_pct=0.002959,
                )
                with self.assertRaisesRegex(RuntimeError, "同日快照"):
                    write_snapshot(target)
                self.assertEqual(target.read_bytes(), before)

    def test_missing_published_history_does_not_reset_or_write_output(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with self.assertRaisesRegex(FileNotFoundError, "拒绝退回"):
                write_snapshot(root / "output.jsonl", history_path=root / "missing.jsonl")
            self.assertFalse((root / "output.jsonl").exists())

    def test_empty_published_history_is_rejected_before_replay(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            history = root / "empty.jsonl"
            history.write_text("", encoding="utf-8")
            with patch("public_ledger.strategy_snapshot.build_snapshot") as build:
                with self.assertRaisesRegex(RuntimeError, "尚未生成"):
                    write_snapshot(root / "output.jsonl", history_path=history)
                build.assert_not_called()
            self.assertFalse((root / "output.jsonl").exists())

    def test_invalid_history_same_day_correction_and_backdate_do_not_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "history.jsonl"
            current = self._day("2026-10-26")
            target.write_text(json.dumps(current) + "\n", encoding="utf-8")
            before = target.read_bytes()
            changed = copy.deepcopy(current)
            changed["next_instruction"] = {"action": "HOLD"}
            for candidate, message in ((changed, "同日快照"), (bootstrap_snapshot(), "早于已发布")):
                with self.subTest(message=message), patch("public_ledger.strategy_snapshot.build_snapshot", return_value=candidate):
                    with self.assertRaisesRegex(RuntimeError, message):
                        write_snapshot(target)
                self.assertEqual(target.read_bytes(), before)
            invalid = bootstrap_snapshot()
            invalid.pop("account")
            target.write_text(json.dumps(invalid) + "\n", encoding="utf-8")
            before = target.read_bytes()
            with patch("public_ledger.strategy_snapshot.build_snapshot", return_value=current):
                with self.assertRaisesRegex(RuntimeError, "账户信息"):
                    write_snapshot(target)
            self.assertEqual(target.read_bytes(), before)

    def test_atomic_install_failure_keeps_history_and_removes_temp(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "history.jsonl"
            target.write_text(json.dumps(bootstrap_snapshot()) + "\n", encoding="utf-8")
            before = target.read_bytes()
            with patch("public_ledger.strategy_snapshot.build_snapshot", return_value=self._day("2026-10-26")), patch("pathlib.Path.replace", side_effect=OSError("install failed")):
                with self.assertRaisesRegex(OSError, "install failed"):
                    write_snapshot(target)
            self.assertEqual(target.read_bytes(), before)
            self.assertFalse(target.with_suffix(".tmp").exists())

    def test_first_snapshot_can_initialize_empty_history(self) -> None:
        self.assertEqual(append_snapshot([], bootstrap_snapshot()), [bootstrap_snapshot()])

    def test_command_line_passes_explicit_history(self) -> None:
        from public_ledger.strategy_snapshot import BENCHMARK_PATH, main

        with (
            patch("config.load_config", return_value={}) as config,
            patch("core.trading_calendar.require_calendar_coverage", return_value="2026-10-30"),
            patch("core.quote_coverage.require_quote_coverage") as coverage,
            patch("public_ledger.strategy_snapshot.write_snapshot", return_value=Path("output.jsonl")) as writer,
        ):
            main(["--history", "published.jsonl"])
            coverage.assert_called_once_with(config.return_value, "2026-10-30", benchmark_path=BENCHMARK_PATH)
            coverage.side_effect = RuntimeError("510300 行情缺行")
            with self.assertRaisesRegex(RuntimeError, "510300 行情缺行"):
                main(["--history", "published.jsonl"])
        writer.assert_called_once_with(history_path=Path("published.jsonl"))

    def test_strategy_binding_and_launch_capital_are_explicit(self) -> None:
        from config import load_config, validate_locked20_fallback_binding

        config = load_config()
        validate_locked20_fallback_binding(config)
        self.assertEqual(config["costs"]["initial_capital"], 10000)


if __name__ == "__main__":
    unittest.main()
