from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from pathlib import Path

import pandas as pd


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Strategy3"))

from core.corporate_actions import (
    CorporateAction,
    detect_adjustment_candidates,
    load_corporate_actions,
    validate_actions,
)
from core.engine import run_backtest


class CorporateActionBoundaryTest(unittest.TestCase):
    @staticmethod
    def _run(values: list[float], actions: tuple = ()):
        dates = pd.date_range("2026-10-26", periods=len(values), freq="B")
        prices = {
            field: pd.DataFrame({"510300": values}, index=dates)
            for field in ("open", "high", "low", "close")
        }
        signal = pd.DataFrame({"510300": 1.0}, index=dates)
        return run_backtest(
            prices, signal, initial_capital=10000, rebalance_execution="next_open",
            rebalance_days=1, max_weight_per_code=1.0, atr_stop_mult=None,
            drawdown_brake=None, corporate_actions=actions, price_basis="raw",
            dividend_cash_delay=0,
        )

    def test_verified_split_changes_shares_without_rewriting_original_trade(self) -> None:
        action = CorporateAction(
            action_id="fixture-split", code="510300", kind="split",
            known_date="2026-10-23", record_date="2026-10-26",
            effective_date="2026-10-27", source_ids=("synthetic-test-only",), multiplier=2,
        )
        equity, trades = self._run([10, 5, 5], (action,))
        self.assertEqual(equity.attrs["positions_end"]["510300"], 2000)
        self.assertEqual(list(equity), [10000, 10000, 10000])
        self.assertEqual(len(trades), 1)
        self.assertEqual(int(trades.iloc[0]["shares"]), 1000)
        self.assertEqual(float(trades.iloc[0]["price"]), 10)
        event = equity.attrs["action_ledger"][0]
        self.assertEqual((event["shares_before"], event["shares_after"]), (1000, 2000))

    def test_without_event_raw_price_does_not_automatically_change_shares(self) -> None:
        equity, _ = self._run([10, 5, 5])
        self.assertEqual(equity.attrs["positions_end"]["510300"], 1000)
        self.assertEqual(float(equity.iloc[-1]), 5000)
        self.assertEqual(equity.attrs["action_ledger"], [])

    def test_adjusted_price_replay_can_change_original_buy_quantity(self) -> None:
        before, original = self._run([10, 10, 10])
        after, replayed = self._run([5, 5, 5])
        self.assertEqual(int(original.iloc[0]["shares"]), 1000)
        self.assertEqual(int(replayed.iloc[0]["shares"]), 2000)
        self.assertEqual(float(before.iloc[-1]), float(after.iloc[-1]))

    def test_cash_dividend_keeps_shares_and_waits_for_payment(self) -> None:
        action = CorporateAction(
            action_id="fixture-dividend", code="510300", kind="cash_dividend",
            known_date="2026-10-23", record_date="2026-10-26",
            effective_date="2026-10-27", payment_date="2026-10-28",
            cash_per_share="1", source_ids=("synthetic-test-only",),
        )
        equity, _ = self._run([10, 9, 9], (action,))
        self.assertEqual(equity.attrs["positions_end"]["510300"], 1000)
        self.assertEqual(list(equity), [10000, 10000, 10000])
        self.assertEqual(equity.attrs["cash_end"], 1000)
        self.assertEqual(equity.attrs["receivables_end"], 0)
        self.assertEqual([row["stage"] for row in equity.attrs["action_ledger"]], ["entitlement", "receivable", "payment"])

    def test_unverified_fractional_split_is_rejected_not_rounded(self) -> None:
        action = CorporateAction(
            action_id="fixture-fold", code="510300", kind="split",
            known_date="2026-10-23", record_date="2026-10-26",
            effective_date="2026-10-27", source_ids=("synthetic-test-only",), multiplier=1.5,
        )
        with self.assertRaisesRegex(ValueError, "非整数折算不能擅自取整"):
            validate_actions((action,), ["510300"])

    def test_local_ledger_loads_and_validates_reviewed_action(self) -> None:
        action = {
            "action_id": "fixture-split",
            "code": "510300",
            "kind": "split",
            "known_date": "2026-10-23",
            "record_date": "2026-10-26",
            "effective_date": "2026-10-27",
            "source_ids": ["official-announcement-1"],
            "multiplier": 2,
        }
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "corporate_actions.json"
            path.write_text(json.dumps([action]), encoding="utf-8")
            loaded = load_corporate_actions(path, ["510300"])
        self.assertEqual(loaded[0].multiplier, 2)
        self.assertEqual(loaded[0].source_ids, ("official-announcement-1",))

    def test_raw_qfq_detection_is_candidate_only(self) -> None:
        dates = pd.date_range("2026-10-26", periods=3, freq="B")
        raw = pd.DataFrame({"510300": [10.0, 5.0, 5.0]}, index=dates)
        qfq = pd.DataFrame({"510300": [20.0, 20.0, 20.0]}, index=dates)
        candidates = detect_adjustment_candidates(qfq, raw)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["date"], "2026-10-27")
        self.assertEqual(candidates[0]["nearest_integer_ratio"], 2)
        self.assertEqual(candidates[0]["status"], "unconfirmed")


if __name__ == "__main__":
    unittest.main()
