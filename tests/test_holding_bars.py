from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

import numpy as np
import pandas as pd


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "public-ledger"))
sys.path.insert(0, str(ROOT / "Strategy4"))

from public_ledger.snapshot_validation import validate_holding_bars
from public_ledger.strategy_snapshot import _holding_bars_payload


def _ohlc(days: int = 80) -> tuple[dict[str, pd.DataFrame], pd.Timestamp]:
    dates = pd.bdate_range("2026-08-03", periods=days)
    close = 7.0 + np.arange(days) * 0.01
    base = pd.DataFrame(
        {
            "open": close - 0.02,
            "high": close + 0.05,
            "low": close - 0.06,
            "close": close,
            "volume": 100000 + np.arange(days) * 1000,
        },
        index=dates,
    )
    return {
        name: pd.DataFrame({"601988": base[name]}, index=dates)
        for name in base.columns
    }, dates[-1]


class HoldingBarsTest(unittest.TestCase):
    def _snapshot(self, as_of: str, *, code: str = "601988") -> dict:
        return {
            "account": {"as_of": as_of},
            "positions": [{"code": code, "name": "中国银行"}],
        }

    def test_ma20_is_computed_before_the_60_day_window(self) -> None:
        ohlc, as_of = _ohlc(80)
        snapshot = self._snapshot(str(as_of.date()))
        payload = _holding_bars_payload(snapshot, ohlc)

        self.assertEqual(len(payload["bars"]), 60)
        self.assertEqual(payload["bars"][-1]["date"], str(as_of.date()))
        self.assertIsNotNone(payload["bars"][0]["ma20"])
        self.assertIsNotNone(payload["bars"][0]["vol_ma20"])
        validate_holding_bars(payload, snapshot)

    def test_short_history_keeps_leading_ma20_null(self) -> None:
        ohlc, as_of = _ohlc(10)
        snapshot = self._snapshot(str(as_of.date()))
        payload = _holding_bars_payload(snapshot, ohlc)

        self.assertEqual(len(payload["bars"]), 10)
        self.assertTrue(all(bar["ma20"] is None for bar in payload["bars"]))
        self.assertTrue(all(bar["vol_ma20"] is None for bar in payload["bars"]))
        validate_holding_bars(payload, snapshot)

    def test_empty_position_exports_empty_bars(self) -> None:
        ohlc, as_of = _ohlc(10)
        snapshot = {"account": {"as_of": str(as_of.date())}, "positions": []}
        payload = _holding_bars_payload(snapshot, ohlc)

        self.assertIsNone(payload["code"])
        self.assertIsNone(payload["name"])
        self.assertEqual(payload["bars"], [])
        validate_holding_bars(payload, snapshot)

    def test_validation_rejects_mismatched_or_illegal_bars(self) -> None:
        ohlc, as_of = _ohlc(25)
        snapshot = self._snapshot(str(as_of.date()))
        payload = _holding_bars_payload(snapshot, ohlc)
        mutations = (
            (lambda p: p.update(as_of="2026-01-01"), "日期与账户日期"),
            (lambda p: p.update(price_basis="raw"), "qfq"),
            (lambda p: p.update(window_days=59), "60"),
            (lambda p: p.update(code="000001"), "代码与持仓"),
            (lambda p: p["bars"][-1].update(date=p["bars"][-2]["date"]), "严格递增"),
            (lambda p: p["bars"][-1].update(volume=-1), "不得小于"),
            (lambda p: p["bars"][-1].update(high=p["bars"][-1]["low"] - 1), "OHLC"),
            (lambda p: p["bars"][-1].update(ma20=None), "双均线"),
            (lambda p: p["bars"][-1].update(ma20=None, vol_ma20=None), "均线不得"),
        )
        for mutate, message in mutations:
            with self.subTest(message=message):
                invalid = copy.deepcopy(payload)
                mutate(invalid)
                with self.assertRaisesRegex(RuntimeError, message):
                    validate_holding_bars(invalid, snapshot)


if __name__ == "__main__":
    unittest.main()
