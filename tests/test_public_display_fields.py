"""Public display fields stay aligned with the guard and FIFO ledger."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

import pandas as pd


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "public-ledger"))

from public_ledger.strategy_snapshot import (  # noqa: E402
    _holding_reference,
    _position_rows,
    _visible_fills,
)


CONFIG = {"held_stretch_guard": {"layers": ["primary"]}}


def _guard(**overrides):
    value = {
        "layer": "primary",
        "valid": True,
        "active": False,
        "equal_boundary": False,
        "close": 7.12,
        "threshold": 7.35,
        "comparison": "strict_greater_than",
    }
    value.update(overrides)
    return value


def _instruction(**overrides):
    value = {
        "held": "601988",
        "code": "601988",
        "action": "HOLD",
        "guard": _guard(),
    }
    value.update(overrides)
    return value


class HoldingReferenceTest(unittest.TestCase):
    def test_below_equal_above_and_missing_states(self) -> None:
        below = _holding_reference(_instruction(), CONFIG)
        self.assertEqual(below["holding_status"], "below")
        self.assertEqual(below["holding_close"], 7.12)
        self.assertEqual(below["holding_limit"], 7.35)

        equal = _holding_reference(
            _instruction(guard=_guard(equal_boundary=True)), CONFIG
        )
        self.assertEqual(equal["holding_status"], "equal")

        above = _holding_reference(
            _instruction(guard=_guard(active=True)), CONFIG
        )
        self.assertEqual(above["holding_status"], "above")

        missing = _holding_reference(
            _instruction(
                guard=_guard(valid=False, close=float("nan"), threshold=float("nan"))
            ),
            CONFIG,
        )
        self.assertEqual(missing["holding_status"], "missing")
        self.assertIsNone(missing["holding_close"])
        self.assertIsNone(missing["holding_limit"])

    def test_equal_boundary_keeps_equal_status_at_original_precision(self) -> None:
        reference = _holding_reference(
            _instruction(
                guard=_guard(
                    active=False,
                    equal_boundary=True,
                    close=3.99,
                    threshold=3.9899999999999993,
                )
            ),
            CONFIG,
        )
        self.assertEqual(reference["holding_status"], "equal")
        self.assertAlmostEqual(reference["holding_close"], 3.99, places=12)
        self.assertAlmostEqual(reference["holding_limit"], 3.99, places=12)

    def test_near_boundary_above_and_below_keep_original_precision(self) -> None:
        above = _holding_reference(
            _instruction(
                guard=_guard(
                    active=True,
                    close=3.9901,
                    threshold=3.99009975,
                )
            ),
            CONFIG,
        )
        self.assertEqual(above["holding_status"], "above")
        self.assertEqual(above["holding_close"], 3.9901)
        self.assertEqual(above["holding_limit"], 3.99009975)
        self.assertGreater(above["holding_close"], above["holding_limit"])

        below = _holding_reference(
            _instruction(
                guard=_guard(
                    active=False,
                    close=3.9899,
                    threshold=3.98990025,
                )
            ),
            CONFIG,
        )
        self.assertEqual(below["holding_status"], "below")
        self.assertEqual(below["holding_close"], 3.9899)
        self.assertEqual(below["holding_limit"], 3.98990025)
        self.assertLess(below["holding_close"], below["holding_limit"])

    def test_empty_position_and_fallback_layer_hide_reference(self) -> None:
        self.assertEqual(_holding_reference(_instruction(held=None), CONFIG), {})
        self.assertEqual(
            _holding_reference(_instruction(guard=_guard(layer="fallback")), CONFIG),
            {},
        )

    def test_rotation_and_priority_exit_hide_reference(self) -> None:
        rotation = _instruction(code="510300", action="BUY")
        self.assertEqual(_holding_reference(rotation, CONFIG), {})
        priority_exit = _instruction(action="SELL", guard=_guard(reason="priority_exit"))
        self.assertEqual(_holding_reference(priority_exit, CONFIG), {})
        original_exit = _instruction(action="SELL", guard=_guard(reason="exit"))
        self.assertEqual(_holding_reference(original_exit, CONFIG), {})
        reduce_reference = _holding_reference(
            _instruction(action="REDUCE", guard=_guard(active=True, reason="stretched")),
            CONFIG,
        )
        self.assertEqual(reduce_reference["holding_status"], "above")

    def test_unknown_comparison_is_rejected(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "比较口径"):
            _holding_reference(
                _instruction(guard=_guard(comparison="greater_than")),
                CONFIG,
            )


class FillIntentTest(unittest.TestCase):
    def test_only_booked_reduce_and_restore_fills_are_tagged(self) -> None:
        trades = pd.DataFrame(
            [
                {
                    "date": "2026-12-10",
                    "code": "601988",
                    "side": "sell",
                    "shares": 600,
                    "price": 7.2,
                    "amount": 4320.0,
                },
                {
                    "date": "2026-12-11",
                    "code": "601988",
                    "side": "buy",
                    "shares": 600,
                    "price": 7.2,
                    "amount": 4320.0,
                },
                {
                    "date": "2026-12-12",
                    "code": "510300",
                    "side": "buy",
                    "shares": 100,
                    "price": 4.0,
                    "amount": 400.0,
                },
            ]
        )
        evaluations = [
            {"date": "2026-12-10", "action": "REDUCE", "held": "601988"},
            {"date": "2026-12-11", "action": "RESTORE", "held": "601988"},
            {"date": "2026-12-12", "action": "BUY", "held": None},
        ]
        rows = {
            row["date"]: row
            for row in _visible_fills(
                trades, {"601988": "中国银行", "510300": "沪深300ETF"},
                "2026-12-09", evaluations,
            )
        }
        self.assertEqual(rows["2026-12-10"]["intent"], "REDUCE")
        self.assertEqual(rows["2026-12-11"]["intent"], "RESTORE")
        self.assertNotIn("intent", rows["2026-12-12"])


class PositionCostTest(unittest.TestCase):
    def test_fifo_metrics_use_unrounded_open_cost(self) -> None:
        trades = pd.DataFrame(
            [
                {
                    "date": "2026-12-01",
                    "code": "601988",
                    "side": "buy",
                    "shares": 2800,
                    "price": 3.38,
                    "amount": 9464.0,
                },
                {
                    "date": "2026-12-02",
                    "code": "601988",
                    "side": "sell",
                    "shares": 2100,
                    "price": 3.38,
                    "amount": 7098.0,
                },
            ]
        )
        asof = pd.Timestamp("2026-12-09")
        close = pd.DataFrame({"601988": [3.39]}, index=[asof])
        rows = _position_rows(
            {"601988": 700}, close, asof, {"601988": "中国银行"}, trades
        )
        self.assertEqual(rows[0]["cost_amount"], 2366.36)
        self.assertEqual(rows[0]["cost_price"], 3.380507)
        self.assertEqual(rows[0]["pnl_amount"], 6.65)
        self.assertEqual(rows[0]["pnl_pct"], 0.002808)


if __name__ == "__main__":
    unittest.main()
