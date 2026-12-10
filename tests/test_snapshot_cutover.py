"""跨 2026-12-10 切换日：公开快照构建与历史校验端到端链路。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "public-ledger"))
sys.path.insert(0, str(ROOT / "Strategy4"))

import guard  # noqa: E402
from config import load_config, universe_codes  # noqa: E402
from public_ledger.snapshot_history import append_snapshot  # noqa: E402
from public_ledger.snapshot_validation import validate_snapshot_history  # noqa: E402
from public_ledger.strategy_snapshot import build_snapshot  # noqa: E402


SPIKE_DAYS = (
    ("2026-12-08", 1.06),
    ("2026-12-09", 1.01),
    ("2026-12-10", 0.94),
)


def _close_panel() -> pd.DataFrame:
    """13 只 ETF 缓跌保持主策略/2号空仓；601988 缓涨后冲高再回落。"""
    config = load_config()
    dates = pd.bdate_range("2021-01-04", "2026-12-31")
    trend = 10.0 * np.exp(-0.0002 * np.arange(len(dates), dtype=float))
    close = pd.DataFrame(
        {code: trend for code in universe_codes(config)}, index=dates
    )
    decline = dates <= pd.Timestamp("2026-08-31")
    decline_days = int(decline.sum())
    bank = np.empty(len(dates))
    bank[:decline_days] = np.linspace(4.0, 2.6, decline_days)
    rise_days = len(dates) - decline_days
    bank[decline_days:] = 2.6 * (1.002 ** np.arange(1, rise_days + 1))
    close["601988"] = bank
    for day, multiplier in SPIKE_DAYS:
        position = close.index.get_loc(pd.Timestamp(day))
        close.iloc[position:, close.columns.get_loc("601988")] *= multiplier
    return close


def _panels(close: pd.DataFrame, asof: str) -> dict[str, pd.DataFrame]:
    window = close.loc[:asof]
    return {
        "open": window.copy(),
        "high": window * 1.01,
        "low": window * 0.99,
        "close": window.copy(),
        "volume": pd.DataFrame(1_000_000.0, index=window.index, columns=window.columns),
        "amount": pd.DataFrame(100_000_000.0, index=window.index, columns=window.columns),
    }


class SnapshotCutoverTest(unittest.TestCase):
    def test_three_day_cutover_chain(self) -> None:
        close = _close_panel()
        instructions: list[dict] = []
        real_instruction = guard.make_guard_instruction

        def record_instruction(*args, **kwargs):
            instruction = real_instruction(*args, **kwargs)
            instructions.append(instruction)
            return instruction

        history: list[dict] = []
        with tempfile.TemporaryDirectory() as temp:
            benchmark = Path(temp) / "benchmark.parquet"
            pd.DataFrame(
                {
                    "date": close.index,
                    "close": 4.0 + np.arange(len(close)) * 0.001,
                }
            ).to_parquet(benchmark)
            for asof in ("2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"):
                with (
                    patch(
                        "strategy.load_ohlc",
                        side_effect=lambda config, end=None, adjustment="qfq": _panels(
                            close, asof
                        ),
                    ),
                    patch("public_ledger.strategy_snapshot.BENCHMARK_PATH", benchmark),
                    patch("core.corporate_actions.load_corporate_actions", return_value=()),
                    patch("guard.make_guard_instruction", side_effect=record_instruction),
                ):
                    history = append_snapshot(history, build_snapshot())

        # 切换前拉伸只产生 HOLD，且必须报告 pre_cutover，不能误报“仍在保护状态”。
        before = history[0]
        self.assertEqual(before["account"]["as_of"], "2026-12-08")
        self.assertEqual(before["next_instruction"]["action"], "HOLD")
        self.assertEqual(before["next_instruction"]["legs"], [])
        self.assertEqual(instructions[0]["guard"]["reason"], "pre_cutover")
        self.assertNotIn("仍在保护状态", instructions[0]["reason"])
        self.assertEqual(before["next_instruction"]["holding_status"], "above")
        self.assertGreater(
            before["next_instruction"]["holding_close"],
            before["next_instruction"]["holding_limit"],
        )

        # 切换日收盘信号对应 2026-12-10 执行日：单腿 REDUCE 至 25%。
        cutover = history[1]
        self.assertEqual(cutover["account"]["as_of"], "2026-12-09")
        self.assertEqual(cutover["next_instruction"]["action"], "REDUCE")
        self.assertAlmostEqual(instructions[1]["target_weight"], 0.25)
        reduce_legs = cutover["next_instruction"]["legs"]
        self.assertEqual(
            [(leg["side"], leg["code"]) for leg in reduce_legs],
            [("SELL", "601988")],
        )
        self.assertIsNone(cutover["next_instruction"]["buy_budget"])
        self.assertEqual(instructions[1]["guard"]["reason"], "stretched")
        self.assertEqual(cutover["next_instruction"]["holding_status"], "above")
        self.assertEqual(
            cutover["next_instruction"]["holding_comparison"], "strict_greater_than"
        )

        # 12-10 开盘完成减仓，收盘拉伸解除，下一开盘单腿 RESTORE 回原权重。
        restored = history[2]
        self.assertEqual(restored["account"]["as_of"], "2026-12-10")
        self.assertEqual(
            [(row["code"], row["quantity"]) for row in restored["positions"]],
            [("601988", 800)],
        )
        self.assertEqual(restored["next_instruction"]["action"], "RESTORE")
        restore_legs = restored["next_instruction"]["legs"]
        self.assertEqual(
            [(leg["side"], leg["code"], leg["quantity"]) for leg in restore_legs],
            [("BUY", "601988", reduce_legs[0]["quantity"])],
        )
        self.assertEqual(instructions[2]["guard"]["reason"], "not_stretched")
        self.assertEqual(restored["next_instruction"]["holding_status"], "below")
        reduced_position = restored["positions"][0]
        self.assertEqual(reduced_position["quantity"], 800)
        self.assertEqual(reduced_position["cost_amount"], 2253.39)
        self.assertEqual(reduced_position["cost_price"], 2.816743)
        self.assertAlmostEqual(
            reduced_position["cost_amount"],
            reduced_position["quantity"] * reduced_position["cost_price"],
            places=2,
        )
        reduce_fill = next(
            fill for fill in restored["fills"]
            if fill["date"] == "2026-12-10" and fill["side"] == "SELL"
        )
        self.assertEqual(reduce_fill["intent"], "REDUCE")

        # 12-11 开盘完成加仓恢复，实际入账成交与普通买卖区分。
        restored_fill_day = history[3]
        self.assertEqual(restored_fill_day["account"]["as_of"], "2026-12-11")
        self.assertEqual(
            [(row["code"], row["quantity"]) for row in restored_fill_day["positions"]],
            [("601988", 3500)],
        )
        restore_fill = next(
            fill for fill in restored_fill_day["fills"]
            if fill["date"] == "2026-12-11" and fill["side"] == "BUY"
        )
        self.assertEqual(restore_fill["intent"], "RESTORE")
        self.assertEqual(
            [fill["intent"] for fill in restored_fill_day["fills"] if "intent" in fill],
            ["RESTORE", "REDUCE"],
        )
        restored_position = restored_fill_day["positions"][0]
        self.assertAlmostEqual(
            restored_position["cost_amount"],
            reduced_position["cost_amount"]
            + restore_fill["amount"]
            + restore_fill["commission"],
            places=2,
        )
        self.assertAlmostEqual(
            restored_position["cost_amount"],
            restored_position["quantity"] * restored_position["cost_price"],
            places=2,
        )

        # 四日串接必须通过公开契约、上线日校验与已发布历史零漂移校验。
        validate_snapshot_history(history)


if __name__ == "__main__":
    unittest.main()
