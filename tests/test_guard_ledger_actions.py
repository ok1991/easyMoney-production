"""guard 账本与 qfq/raw 双基准：公司行动联合回放。"""

from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

import numpy as np
import pandas as pd


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Strategy4"))

from config import load_config  # noqa: E402
from core.corporate_actions import CorporateAction  # noqa: E402
from core.engine import run_backtest  # noqa: E402
from guard import _odd_lot_sell_allowed, reconstruct_ledger, run_held_guard  # noqa: E402
from strategy import _execute_fallback_target  # noqa: E402


def _panels(close: pd.DataFrame) -> dict[str, pd.DataFrame]:
    return {
        "open": close.copy(),
        "high": close * 1.01,
        "low": close * 0.99,
        "close": close.copy(),
        "volume": pd.DataFrame(1_000_000.0, index=close.index, columns=close.columns),
        "amount": pd.DataFrame(100_000_000.0, index=close.index, columns=close.columns),
    }


class LedgerCorporateActionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = {
            "costs": {
                "initial_capital": 10000,
                "lot_size": 100,
                "commission_pct": 0.0,
                "min_commission": 0.0,
                "slippage_pct": 0.0,
            },
            "window": {"start": "2026-10-26"},
        }
        self.dates = pd.bdate_range("2026-10-26", periods=5)

    def _run(self, values: list[float], actions: tuple):
        close = pd.DataFrame({"AAA": values}, index=self.dates)
        prices = _panels(close)
        signal = pd.DataFrame({"AAA": 1.0}, index=self.dates)
        equity, trades = run_backtest(
            prices,
            signal,
            initial_capital=10000,
            rebalance_execution="next_open",
            rebalance_days=1,
            rebalance_dates=pd.DatetimeIndex([self.dates[1]]),
            max_weight_per_code=1.0,
            max_positions=1,
            atr_stop_mult=None,
            drawdown_brake=None,
            corporate_actions=actions,
            price_basis="raw",
            start_date=str(self.dates[0].date()),
        )
        ledger, error = reconstruct_ledger(
            equity,
            trades,
            prices,
            self.config,
            corporate_actions=actions,
            price_basis="raw",
        )
        return equity, trades, ledger, error

    def test_split_doubles_shares_without_rewriting_buy_trade(self) -> None:
        action = CorporateAction(
            action_id="split-1",
            code="AAA",
            kind="split",
            known_date="2026-10-23",
            record_date="2026-10-27",
            effective_date="2026-10-28",
            source_ids=("fixture",),
            multiplier=2,
        )
        equity, trades, ledger, error = self._run([10, 10, 5, 5, 5], (action,))
        self.assertLessEqual(error, 1e-9)
        self.assertEqual(int(trades.iloc[0]["shares"]), 1000)
        self.assertEqual(float(trades.iloc[0]["price"]), 10)
        self.assertEqual(equity.attrs["positions_end"]["AAA"], 2000)
        self.assertEqual(ledger[self.dates[2]].positions_before["AAA"], 2000)

    def test_dividend_accrues_receivable_then_pays_cash(self) -> None:
        action = CorporateAction(
            action_id="dividend-1",
            code="AAA",
            kind="cash_dividend",
            known_date="2026-10-23",
            record_date="2026-10-27",
            effective_date="2026-10-28",
            payment_date="2026-10-29",
            cash_per_share="1",
            source_ids=("fixture",),
        )
        equity, _, ledger, error = self._run([10, 10, 9, 9, 9], (action,))
        self.assertLessEqual(error, 1e-9)
        self.assertEqual(equity.attrs["cash_end"], 1000)
        self.assertEqual(equity.attrs["receivables_end"], 0)
        self.assertEqual(ledger[self.dates[2]].cash_after, 0)
        self.assertEqual(ledger[self.dates[3]].cash_after, 0)
        self.assertEqual(ledger[self.dates[4]].cash_after, 1000)


class DualPriceBasisTests(unittest.TestCase):
    def test_signals_use_qfq_and_trades_use_raw_through_split(self) -> None:
        config = copy.deepcopy(load_config())
        config["universe"]["codes"] = ["159206", "159259"]
        config["window"]["start"] = "2022-01-01"
        dates = pd.bdate_range("2020-01-01", "2026-12-20")
        x = np.arange(len(dates))
        qfq = pd.DataFrame(
            {
                "159206": 10 * np.exp(x * 0.0004 + np.sin(x) * 0.002),
                "159259": 8 * np.exp(x * 0.0003 + np.sin(x) * 0.001),
                "601988": 4 * np.exp(x * 0.0001),
            },
            index=dates,
        )
        split_date = pd.Timestamp("2026-06-01")
        raw = qfq.copy()
        raw.loc[split_date:, "159206"] = raw.loc[split_date:, "159206"] / 2.0
        action = CorporateAction(
            action_id="split-159206",
            code="159206",
            kind="split",
            known_date="2026-05-28",
            record_date="2026-05-29",
            effective_date="2026-06-01",
            source_ids=("fixture",),
            multiplier=2,
        )
        qfq_panels = _panels(qfq)
        raw_panels = _panels(raw)
        result = run_held_guard(
            qfq_panels,
            config,
            end="2026-12-20",
            execution_ohlc=raw_panels,
            corporate_actions=(action,),
        )
        self.assertLessEqual(result.ledger_error, 1e-9)
        pd.testing.assert_frame_equal(result.masks.raw_close, qfq)
        self.assertFalse(result.candidate_trades.empty)
        for row in result.candidate_trades.itertuples(index=False):
            expected = float(raw.at[pd.Timestamp(row.date), str(row.code)])
            self.assertAlmostEqual(float(row.price), expected, places=12)

    def test_execute_rejects_misaligned_signal_close(self) -> None:
        config = copy.deepcopy(load_config())
        dates = pd.bdate_range("2026-01-05", periods=5)
        close = pd.DataFrame({"601988": 4.0}, index=dates)
        panels = _panels(close)
        signal = pd.DataFrame({"601988": 1.0}, index=dates)
        signal.attrs["rebalance_dates"] = [str(date.date()) for date in dates]
        with self.assertRaisesRegex(AssertionError, "signal_close"):
            _execute_fallback_target(
                panels, config, signal, signal_close=close.iloc[:-1]
            )


class OddLotSellRuleTests(unittest.TestCase):
    def test_full_sell_or_lot_restoring_trim_is_allowed(self) -> None:
        for shares in (1_450, 1_150, 350):
            with self.subTest(shares=shares):
                self.assertTrue(
                    _odd_lot_sell_allowed(
                        side="sell",
                        code="AAA",
                        shares=shares,
                        held_before=1_450,
                        lot_size=100,
                        corporate_odd={"AAA"},
                    )
                )

    def test_partial_sell_leaving_odd_remainder_is_rejected(self) -> None:
        self.assertFalse(
            _odd_lot_sell_allowed(
                side="sell",
                code="AAA",
                shares=1_100,
                held_before=1_450,
                lot_size=100,
                corporate_odd={"AAA"},
            )
        )

    def test_normal_holding_or_buy_is_still_rejected(self) -> None:
        self.assertFalse(
            _odd_lot_sell_allowed(
                side="sell",
                code="AAA",
                shares=1_150,
                held_before=1_450,
                lot_size=100,
                corporate_odd=set(),
            )
        )
        self.assertFalse(
            _odd_lot_sell_allowed(
                side="buy",
                code="AAA",
                shares=1_150,
                held_before=1_450,
                lot_size=100,
                corporate_odd={"AAA"},
            )
        )


if __name__ == "__main__":
    unittest.main()
