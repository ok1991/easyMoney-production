from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if (ROOT / "public-ledger").is_dir():
    sys.path.insert(0, str(ROOT / "public-ledger"))

from public_ledger.launch import bootstrap_snapshot
from public_ledger.snapshot_validation import (
    validate_public_payload,
    validate_snapshot_history,
)


class SnapshotValidationTest(unittest.TestCase):
    def setUp(self) -> None:
        path = ROOT / "tests" / "fixtures" / "public-snapshots.jsonl"
        self.rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        self.latest = copy.deepcopy(self.rows[-1])

    def test_existing_financial_facts_and_bootstrap_pass(self) -> None:
        validate_snapshot_history(self.rows)
        validate_public_payload(bootstrap_snapshot())

    def test_optional_primary_review_date_must_be_a_future_date(self) -> None:
        plan = self.latest["next_instruction"]
        for date in (None, "2026-11-18"):
            plan["next_primary_review_date"] = date
            validate_public_payload(self.latest)
        for date in ("2026-10-28", "2026-10-27", "2026-11-31", "20261118", 20261118):
            plan["next_primary_review_date"] = date
            with self.subTest(date=date), self.assertRaisesRegex(RuntimeError, "下次定期复核日"):
                validate_public_payload(self.latest)

    def test_invalid_fill_values_are_rejected(self) -> None:
        cases = (
            ("quantity", True, "正整数"), ("quantity", 1.5, "正整数"),
            ("quantity", 0, "正整数"), ("quantity", -100, "正整数"),
            ("price", 99, "数量、价格与金额"), ("price", 0, "大于 0"),
            ("price", "6.92", "有效数值"), ("price", None, "有效数值"),
            ("amount", 9689, "数量、价格与金额"), ("commission", -1, "不得小于"),
            ("side", "HOLD", "方向"), ("code", 601988, "代码"),
            ("code", "ABCDEF", "代码"), ("code", "６０１９８８", "代码"),
            ("date", "2026-10-29", "超出账户区间"),
            ("date", "20261027", "YYYY-MM-DD"),
            ("date", "2026-02-30", "日期无效"),
            ("pnl", "unknown", "有效数值"),
        )
        for field, value, message in cases:
            with self.subTest(field=field, value=value):
                payload = copy.deepcopy(self.latest)
                payload["fills"][0][field] = value
                with self.assertRaisesRegex(RuntimeError, message):
                    validate_public_payload(payload)

    def test_invalid_position_values_and_aggregates_are_rejected(self) -> None:
        cases = (
            ("quantity", False, "正整数"), ("last_price", -1, "大于 0"),
            ("market_value", 9829, "数量、最新价与市值"),
            ("cost_price", "unknown", "有效数值"),
            ("pnl_pct", True, "有效数值"), ("pnl_amount", "1", "有效数值"),
        )
        for field, value, message in cases:
            with self.subTest(field=field):
                payload = copy.deepcopy(self.latest)
                payload["positions"][0][field] = value
                with self.assertRaisesRegex(RuntimeError, message):
                    validate_public_payload(payload)
        for positions, message in (([], "持仓明细汇总"), ([self.latest["positions"][0]] * 2, "持仓代码不得重复")):
            payload = copy.deepcopy(self.latest)
            payload["positions"] = positions
            with self.assertRaisesRegex(RuntimeError, message):
                validate_public_payload(payload)

    def test_cost_and_pnl_fields_must_agree(self) -> None:
        for field, value, message in (("pnl_pct", 0.5, "成本与盈亏百分比"), ("pnl_amount", 999, "成本与盈亏金额"), ("cost_price", 6.5, "成本与盈亏金额")):
            payload = copy.deepcopy(self.latest)
            payload["positions"][0][field] = value
            with self.subTest(field=field), self.assertRaisesRegex(RuntimeError, message):
                validate_public_payload(payload)

    def test_nullable_metrics_and_odd_lot_holdings_are_supported(self) -> None:
        payload = copy.deepcopy(self.latest)
        row = payload["positions"][0]
        row.update(quantity=1401, last_price=7.02, market_value=9835.02, cost_price=None, pnl_pct=None, pnl_amount=None)
        payload["valuation"].update(market_value=9835.02, total_equity=10145.57)
        payload["performance"]["series"][-1]["total_equity"] = 10145.57
        validate_public_payload(payload)
        # 展示价格有六位舍入，不能据此错误拒绝合法成交金额。
        payload["fills"][0].update(quantity=1401, price=6.123456, amount=8578.96)
        validate_public_payload(payload)

    def test_invalid_container_and_account_values_are_rejected(self) -> None:
        cases = (
            ("positions", None, "格式无效"), ("fills", None, "格式无效"),
            ("positions", [None], "格式无效"), ("fills", [None], "格式无效"),
            ("performance", None, "缺少表现信息"), ("account", None, "缺少账户信息"),
            ("valuation", None, "缺少账户或估值信息"),
        )
        for field, value, message in cases:
            with self.subTest(field=field, value=value):
                payload = copy.deepcopy(self.latest)
                payload[field] = value
                with self.assertRaisesRegex(RuntimeError, message):
                    validate_public_payload(payload)
        for field, value, message in (("cash", -1, "不得小于"), ("total_equity", 0, "大于 0"), ("total_equity", 10139, "现金、持仓市值"), ("date", "2026-10-27", "账户日期与估值日期")):
            payload = copy.deepcopy(self.latest)
            payload["valuation"][field] = value
            with self.assertRaisesRegex(RuntimeError, message):
                validate_public_payload(payload)

    def test_curve_dates_and_account_end_must_reconcile(self) -> None:
        mutations = (
            (lambda p: p["performance"].update(series=[]), "不能为空"),
            (lambda p: p["performance"]["series"].append(copy.deepcopy(p["performance"]["series"][-1])), "严格升序"),
            (lambda p: p["performance"]["series"].reverse(), "严格升序"),
            (lambda p: p["performance"]["series"][-1].update(date="2026-10-29"), "严格升序"),
            (lambda p: p["performance"]["series"][-1].update(total_equity=10139), "末点与账户总资产"),
            (lambda p: p["performance"]["series"][-1].update(drawdown=-0.1), "回撤不一致"),
            (lambda p: p["performance"]["series"][-1].update(benchmark_equity=0), "大于 0"),
            (lambda p: p["performance"].update(period_start="2026-10-26"), "区间起点"),
            (lambda p: p["performance"].update(period_end="2026-10-27"), "区间终点"),
        )
        for mutate, message in mutations:
            payload = copy.deepcopy(self.latest)
            mutate(payload)
            with self.subTest(message=message), self.assertRaisesRegex(RuntimeError, message):
                validate_public_payload(payload)

    def test_nonfinite_values_never_publish(self) -> None:
        for value in (float("nan"), float("inf"), -float("inf")):
            payload = copy.deepcopy(self.latest)
            payload["fills"][0]["price"] = value
            with self.assertRaisesRegex(RuntimeError, "非有限"):
                validate_public_payload(payload)

    def test_history_requires_valid_unique_ascending_rows(self) -> None:
        for rows, message in (([], "尚未生成"), (self.rows[::-1], "升序"), (self.rows + [self.rows[-1]], "不得重复")):
            with self.subTest(message=message), self.assertRaisesRegex(RuntimeError, message):
                validate_snapshot_history(rows)
        payload = copy.deepcopy(self.latest)
        payload["account"]["launch_date"] = "2026-10-24"
        with self.assertRaisesRegex(RuntimeError, "上线日校验"):
            validate_snapshot_history([payload])

    def _next_snapshot(self) -> dict:
        payload = copy.deepcopy(self.latest)
        payload["account"]["as_of"] = "2026-10-29"
        payload["valuation"]["date"] = "2026-10-29"
        point = copy.deepcopy(payload["performance"]["series"][-1])
        point["date"] = "2026-10-29"
        payload["performance"]["series"].append(point)
        payload["performance"]["period_end"] = "2026-10-29"
        return payload

    def test_changed_removed_or_duplicated_historical_fill_is_blocked(self) -> None:
        for mode in ("price", "removed", "duplicate", "pnl"):
            payload = self._next_snapshot()
            if mode == "price":
                payload["fills"][0].update(price=6.93, amount=9702)
            elif mode == "removed":
                payload["fills"] = []
            elif mode == "duplicate":
                payload["fills"].append(copy.deepcopy(payload["fills"][0]))
            else:
                payload["fills"][0]["pnl"] = 0
            with self.subTest(mode=mode), self.assertRaisesRegex(RuntimeError, "历史成交发生变化"):
                validate_snapshot_history([self.latest, payload])

    def test_changed_or_missing_historical_curve_is_blocked(self) -> None:
        for mode in ("benchmark", "equity", "missing"):
            payload = self._next_snapshot()
            if mode == "benchmark":
                payload["performance"]["series"][1]["benchmark_equity"] += 1
            elif mode == "equity":
                payload["performance"]["series"][1]["total_equity"] += 1
            else:
                del payload["performance"]["series"][1]
            with self.subTest(mode=mode), self.assertRaisesRegex(RuntimeError, "历史资产曲线发生变化"):
                validate_snapshot_history([self.latest, payload])

    def test_rolling_window_can_expire_old_fills_and_reset_drawdown(self) -> None:
        previous = bootstrap_snapshot("2027-10-26")
        previous["account"]["launch_date"] = "2026-10-25"
        previous["performance"]["series"] = [
            {"date": "2026-10-26", "total_equity": 11000, "benchmark_equity": 11000, "drawdown": 0},
            {"date": "2027-10-26", "total_equity": 10000, "benchmark_equity": 10000, "drawdown": -0.090909},
        ]
        previous["performance"]["period_start"] = "2026-10-26"
        previous["fills"] = [{"date": "2026-10-26", "code": "510300", "side": "BUY", "quantity": 100, "price": 1, "amount": 100, "commission": 0, "pnl": None}]
        current = copy.deepcopy(previous)
        current["fills"] = []
        current["account"]["as_of"] = current["valuation"]["date"] = "2027-10-27"
        current["performance"]["period_start"] = "2027-10-26"
        current["performance"]["period_end"] = "2027-10-27"
        current["performance"]["series"] = [
            {"date": day, "total_equity": 10000, "benchmark_equity": 10000, "drawdown": 0}
            for day in ("2027-10-26", "2027-10-27")
        ]
        validate_snapshot_history([previous, current])


if __name__ == "__main__":
    unittest.main()
