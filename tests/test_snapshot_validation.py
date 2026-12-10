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

    def test_holding_reference_cost_amount_and_fill_intent_pass(self) -> None:
        payload = copy.deepcopy(self.latest)
        payload["positions"][0]["cost_amount"] = 9689.45
        payload["next_instruction"].update(
            holding_close=7.12,
            holding_limit=7.35,
            holding_status="below",
            holding_comparison="strict_greater_than",
        )
        payload["fills"][0]["intent"] = "RESTORE"
        validate_public_payload(payload)

        payload = copy.deepcopy(self.latest)
        payload["next_instruction"].update(
            holding_close=7.35,
            holding_limit=7.35,
            holding_status="equal",
            holding_comparison="strict_greater_than",
        )
        validate_public_payload(payload)

    def test_invalid_holding_reference_and_fill_intent_are_rejected(self) -> None:
        payload = copy.deepcopy(self.latest)
        payload["next_instruction"].update(holding_close=7.12)
        with self.assertRaisesRegex(RuntimeError, "必须同时提供"):
            validate_public_payload(payload)

        payload = copy.deepcopy(self.latest)
        payload["next_instruction"].update(
            holding_close=7.12,
            holding_limit=7.35,
            holding_status="below",
            holding_comparison="greater_than",
        )
        with self.assertRaisesRegex(RuntimeError, "严格大于"):
            validate_public_payload(payload)

        for status, close, limit, message in (
            ("unknown", 7.12, 7.35, "状态无效"),
            ("missing", 7.12, 7.35, "不得提供"),
            ("above", 7.1, 7.35, "不一致"),
            ("below", 7.4, 7.35, "不一致"),
            ("equal", 7.4, 7.35, "不一致"),
            ("above", 7.35, 7.35, "不一致"),
            ("below", 7.35, 7.35, "不一致"),
        ):
            payload = copy.deepcopy(self.latest)
            payload["next_instruction"].update(
                holding_close=close,
                holding_limit=limit,
                holding_status=status,
                holding_comparison="strict_greater_than",
            )
            with self.subTest(status=status), self.assertRaisesRegex(RuntimeError, message):
                validate_public_payload(payload)

        for intent, side, message in (
            ("UNKNOWN", "SELL", "入账类型无效"),
            ("REDUCE", "BUY", "减仓入账必须为卖出"),
            ("RESTORE", "SELL", "加仓恢复入账必须为买入"),
        ):
            payload = copy.deepcopy(self.latest)
            payload["fills"][0].update(intent=intent, side=side)
            with self.subTest(intent=intent), self.assertRaisesRegex(RuntimeError, message):
                validate_public_payload(payload)

    def test_cost_amount_must_agree_with_cost_price_and_pnl(self) -> None:
        for cost_amount, drop_cost_price, message in (
            (9600.0, False, "持仓成本与成本价"),
            (9700.0, True, "成本与盈亏金额"),
        ):
            payload = copy.deepcopy(self.latest)
            payload["positions"][0]["cost_amount"] = cost_amount
            if drop_cost_price:
                payload["positions"][0].pop("cost_price")
            with self.subTest(cost_amount=cost_amount), self.assertRaisesRegex(RuntimeError, message):
                validate_public_payload(payload)

    def test_new_fill_intent_and_historical_label_are_allowed(self) -> None:
        current = self._next_snapshot()
        current["fills"].append(
            {
                "date": "2026-10-29",
                "code": "601988",
                "side": "SELL",
                "quantity": 100,
                "price": 7.0,
                "amount": 700.0,
                "commission": 0.11,
                "pnl": 0.0,
                "intent": "REDUCE",
            }
        )
        validate_snapshot_history([self.latest, current])

        changed = self._next_snapshot()
        changed["fills"][0]["intent"] = "RESTORE"
        validate_snapshot_history([self.latest, changed])
        changed["fills"][0]["pnl"] = 0
        with self.assertRaisesRegex(RuntimeError, "历史成交发生变化"):
            validate_snapshot_history([self.latest, changed])

    def test_historical_fill_may_gain_label_but_not_lose_published_label(self) -> None:
        current = self._next_snapshot()
        current["fills"][0]["intent"] = "RESTORE"
        validate_snapshot_history([self.latest, current])

        published = copy.deepcopy(self.latest)
        published["fills"][0]["intent"] = "RESTORE"
        removed = self._next_snapshot()
        with self.assertRaisesRegex(RuntimeError, "历史成交发生变化"):
            validate_snapshot_history([published, removed])

    def test_historical_sell_may_gain_reduce_label(self) -> None:
        previous = copy.deepcopy(self.latest)
        previous["fills"][0].update(side="SELL", pnl=0.0)
        current = copy.deepcopy(previous)
        current["account"]["as_of"] = current["valuation"]["date"] = "2026-10-29"
        point = copy.deepcopy(current["performance"]["series"][-1])
        point["date"] = "2026-10-29"
        current["performance"]["series"].append(point)
        current["performance"]["period_end"] = "2026-10-29"
        current["fills"][0]["intent"] = "REDUCE"
        validate_snapshot_history([previous, current])

    def test_rounded_equal_holding_boundary_is_accepted(self) -> None:
        payload = copy.deepcopy(self.latest)
        payload["next_instruction"].update(
            holding_close=3.99,
            holding_limit=3.9899999999999993,
            holding_status="equal",
            holding_comparison="strict_greater_than",
        )
        validate_public_payload(payload)

    def test_near_boundary_above_and_below_keep_original_precision(self) -> None:
        for status, close, limit in (
            ("above", 3.9901, 3.99009975),
            ("below", 3.9899, 3.98990025),
        ):
            payload = copy.deepcopy(self.latest)
            payload["next_instruction"].update(
                holding_close=close,
                holding_limit=limit,
                holding_status=status,
                holding_comparison="strict_greater_than",
            )
            with self.subTest(status=status):
                validate_public_payload(payload)

    def test_cost_amount_rounding_does_not_change_unit_cost_metrics(self) -> None:
        payload = copy.deepcopy(self.latest)
        payload["positions"][0].update(
            quantity=700,
            cost_amount=2366.36,
            cost_price=3.380507,
            last_price=3.39,
            market_value=2373.0,
            pnl_pct=0.002808,
            pnl_amount=6.65,
        )
        payload["valuation"].update(
            market_value=2373.0, total_equity=2683.55
        )
        payload["performance"]["series"][-1].update(
            total_equity=2683.55, drawdown=-0.735312
        )
        validate_public_payload(payload)


if __name__ == "__main__":
    unittest.main()
