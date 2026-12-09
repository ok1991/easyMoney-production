"""REDUCE/RESTORE 参考计划与撮合引擎逐股、逐分对齐。"""

from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

import pandas as pd


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "public-ledger"))
sys.path.insert(0, str(ROOT / "Strategy4"))

from core.engine import run_backtest  # noqa: E402
from public_ledger.reference_plan import build_reference_plan  # noqa: E402
from public_ledger.snapshot_validation import validate_reference_plan  # noqa: E402


DATES = pd.to_datetime(["2026-12-10", "2026-12-11", "2026-12-14"])
COSTS = {
    "lot_size": 100,
    "commission_pct": 0.00015,
    "min_commission": 0.0,
    "slippage_pct": 0.0,
}


def _engine(weights: list[float], capital: float = 100_000.0):
    close = pd.DataFrame({"600000": 10.0}, index=DATES)
    prices = {
        "open": close.copy(),
        "high": close * 1.01,
        "low": close * 0.99,
        "close": close.copy(),
    }
    signal = pd.DataFrame({"600000": weights}, index=DATES)
    equity, trades = run_backtest(
        prices,
        signal,
        initial_capital=capital,
        lot_size=100,
        commission_pct=COSTS["commission_pct"],
        slippage_pct=0.0,
        min_commission=0.0,
        rebalance_days=1,
        rebalance_execution="next_open",
        rebalance_dates=DATES[1:],
        max_weight_per_code=1.0,
        max_positions=1,
        allow_add=True,
        allow_trim=True,
        atr_stop_mult=None,
        drawdown_brake=None,
        start_date=str(DATES[0].date()),
    )
    return equity, trades


def _instruction(action: str, *, execute: str = "2026-12-14") -> dict:
    return {
        "signal_date": "2026-12-11",
        "execute_date": execute,
        "action": action,
        "code": "600000",
        "name": "测试",
    }


def _legs(plan: dict) -> list[tuple[str, str, int]]:
    return [(leg["side"], leg["code"], int(leg["quantity"])) for leg in plan["legs"]]


class ReducePlanTests(unittest.TestCase):
    def test_reduce_matches_engine_share_for_share(self) -> None:
        equity, trades = _engine([0.0, 1.0, 0.25])
        bought = trades[pd.to_datetime(trades["date"]).eq(DATES[1])].iloc[0]
        quantity = int(bought["shares"])
        cash = 100_000.0 - float(bought["amount"]) - float(bought["amount"]) * COSTS["commission_pct"]
        plan = build_reference_plan(
            _instruction("REDUCE"),
            [{"code": "600000", "quantity": quantity}],
            cash,
            {"600000": 10.0},
            {"600000": "测试"},
            COSTS,
            target_weight=0.25,
        )
        validate_reference_plan(plan, "2026-12-11")
        actual = [
            (row.side.upper(), row.code, int(row.shares))
            for row in trades[pd.to_datetime(trades["date"]).eq(DATES[2])].itertuples(index=False)
        ]
        self.assertEqual(_legs(plan), actual)
        self.assertEqual(_legs(plan), [("SELL", "600000", 7500)])
        self.assertIsNone(plan["buy_budget"])
        self.assertAlmostEqual(float(equity.attrs["cash_end"]), plan["estimated_cash_after"], places=2)

    def test_reduce_is_empty_when_target_keeps_current_quantity(self) -> None:
        plan = build_reference_plan(
            _instruction("REDUCE"),
            [{"code": "600000", "quantity": 10_000}],
            0.0,
            {"600000": 10.0},
            {},
            COSTS,
            target_weight=1.0,
        )
        validate_reference_plan(plan, "2026-12-11")
        self.assertEqual(plan["legs"], [])
        self.assertEqual(plan["estimated_cash_after"], 0.0)


class RestorePlanTests(unittest.TestCase):
    def test_restore_matches_engine_and_uses_cash_only_budget(self) -> None:
        equity, trades = _engine([0.0, 0.25, 1.0])
        bought = trades[pd.to_datetime(trades["date"]).eq(DATES[1])].iloc[0]
        quantity = int(bought["shares"])
        cash = 100_000.0 - float(bought["amount"]) - float(bought["amount"]) * COSTS["commission_pct"]
        plan = build_reference_plan(
            _instruction("RESTORE"),
            [{"code": "600000", "quantity": quantity}],
            cash,
            {"600000": 10.0},
            {"600000": "测试"},
            COSTS,
            target_weight=1.0,
        )
        validate_reference_plan(plan, "2026-12-11")
        actual = [
            (row.side.upper(), row.code, int(row.shares))
            for row in trades[pd.to_datetime(trades["date"]).eq(DATES[2])].itertuples(index=False)
        ]
        self.assertEqual(_legs(plan), actual)
        self.assertEqual(_legs(plan), [("BUY", "600000", 7400)])
        self.assertAlmostEqual(plan["buy_budget"], round(cash, 2), places=2)
        self.assertAlmostEqual(float(equity.attrs["cash_end"]), plan["estimated_cash_after"], places=2)

    def test_restore_does_not_spend_receivables_before_payment(self) -> None:
        plan = build_reference_plan(
            _instruction("RESTORE"),
            [{"code": "600000", "quantity": 2_500}],
            70_000.0,
            {"600000": 10.0},
            {},
            COSTS,
            target_weight=1.0,
            receivables=5_000.0,
        )
        validate_reference_plan(plan, "2026-12-11")
        self.assertEqual(_legs(plan), [("BUY", "600000", 6900)])
        self.assertEqual(plan["buy_budget"], 70_000.0)
        self.assertNotIn("receivables", plan)


class PlanValidationTests(unittest.TestCase):
    def _restore(self) -> dict:
        return build_reference_plan(
            _instruction("RESTORE"),
            [{"code": "600000", "quantity": 2_500}],
            75_000.0,
            {"600000": 10.0},
            {},
            COSTS,
            target_weight=1.0,
        )

    def _reduce(self) -> dict:
        return build_reference_plan(
            _instruction("REDUCE"),
            [{"code": "600000", "quantity": 10_000}],
            0.0,
            {"600000": 10.0},
            {},
            COSTS,
            target_weight=0.25,
        )

    def _zero_leg_restore(self) -> dict:
        # 期初权益 1500 元、现金 500 元，目标一手 100 股已满足，资金不足以再买。
        return build_reference_plan(
            _instruction("RESTORE"),
            [{"code": "600000", "quantity": 100}],
            500.0,
            {"600000": 10.0},
            {},
            COSTS,
            target_weight=1.0,
        )

    def test_reduce_rejects_buy_budget_or_wrong_leg(self) -> None:
        plan = self._reduce()
        for mutate in (
            lambda row: row.update(buy_budget=1.0),
            lambda row: row["legs"][0].update(code="BBB"),
            lambda row: row.update(legs=[{**row["legs"][0], "side": "BUY"}]),
        ):
            invalid = copy.deepcopy(plan)
            mutate(invalid)
            with self.assertRaises(RuntimeError):
                validate_reference_plan(invalid, "2026-12-11")

    def test_restore_rejects_wrong_leg_and_budget_mismatch(self) -> None:
        plan = self._restore()
        for mutate in (
            lambda row: row["legs"][0].update(side="SELL"),
            lambda row: row.update(buy_budget=row["buy_budget"] - 1),
            lambda row: row["legs"][0].update(code="BBB"),
        ):
            invalid = copy.deepcopy(plan)
            mutate(invalid)
            with self.assertRaises(RuntimeError):
                validate_reference_plan(invalid, "2026-12-11")

    def test_restore_without_legs_requires_matching_budget(self) -> None:
        plan = self._zero_leg_restore()
        self.assertEqual(plan["legs"], [])
        self.assertEqual(plan["buy_budget"], plan["estimated_cash_after"])
        validate_reference_plan(plan, "2026-12-11")
        invalid = copy.deepcopy(plan)
        invalid["buy_budget"] += 1.0
        with self.assertRaises(RuntimeError):
            validate_reference_plan(invalid, "2026-12-11")

    def test_restore_rejects_invalid_plan_code_without_legs(self) -> None:
        plan = self._zero_leg_restore()
        plan["code"] = "BAD"
        with self.assertRaises(RuntimeError):
            validate_reference_plan(plan, "2026-12-11")

    def test_reduce_rejects_invalid_plan_code_without_legs(self) -> None:
        plan = build_reference_plan(
            _instruction("REDUCE"),
            [{"code": "600000", "quantity": 10_000}],
            0.0,
            {"600000": 10.0},
            {},
            COSTS,
            target_weight=1.0,
        )
        self.assertEqual(plan["legs"], [])
        plan["code"] = "BAD"
        with self.assertRaises(RuntimeError):
            validate_reference_plan(plan, "2026-12-11")

    def test_reduce_supports_corporate_action_odd_lot(self) -> None:
        # 拆分后余仓 1450 股（非整手），目标 25% 对应 300 股，应卖出 1150 股。
        plan = build_reference_plan(
            _instruction("REDUCE"),
            [{"code": "600000", "quantity": 1_450}],
            0.0,
            {"600000": 10.0},
            {},
            COSTS,
            target_weight=0.25,
        )
        validate_reference_plan(plan, "2026-12-11")
        self.assertEqual(_legs(plan), [("SELL", "600000", 1_150)])


if __name__ == "__main__":
    unittest.main()

