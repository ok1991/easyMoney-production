"""Strategy4 v3 配置、拉伸边界、切换门禁与有效目标。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

import numpy as np
import pandas as pd


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Strategy4"))

from config import (  # noqa: E402
    held_guard_fingerprint,
    load_config,
    validate_held_guard_binding,
)
from guard import (  # noqa: E402
    STRATEGY4_CUTOVER,
    DayLedger,
    StretchMasks,
    build_effective_target,
    stretch_masks,
)
from strategy import _third_choice_status  # noqa: E402


def _config(window: int = 2) -> dict:
    return {
        "locked_daily": {"trend_fast": window, "max_stretch": 0.30},
        "third_choice": {
            "code": "601988",
            "ma_exit": window,
            "entry_ma20_stretch_max": 0.05,
        },
    }


def _ohlc(main: list[float], bank: list[float] | None = None) -> dict[str, pd.DataFrame]:
    index = pd.bdate_range("2024-01-02", periods=len(main))
    close = pd.DataFrame({"AAA": main}, index=index)
    close["601988"] = bank if bank is not None else 10.0
    return {
        "open": close.copy(),
        "high": close * 1.01,
        "low": close * 0.99,
        "close": close,
        "volume": pd.DataFrame(1_000_000.0, index=index, columns=close.columns),
        "amount": pd.DataFrame(100_000_000.0, index=index, columns=close.columns),
    }


class StretchMaskTests(unittest.TestCase):
    def test_main_strict_boundary_and_equality(self) -> None:
        # window=2 时，前一收盘10、当前x的边界解为 x=10*(1+0.3)/(1-0.3)。
        exact = 10.0 * 1.3 / 0.7
        for value, condition, equal in (
            (exact, False, True),
            (exact + 0.01, True, False),
            (exact - 0.01, False, False),
        ):
            data = _ohlc([10.0, 10.0, value])
            masks = stretch_masks(data, _config())
            date = data["close"].index[-1]
            self.assertTrue(bool(masks.raw_valid.at[date, "AAA"]))
            self.assertEqual(bool(masks.raw_condition.at[date, "AAA"]), condition)
            self.assertEqual(bool(masks.raw_equal.at[date, "AAA"]), equal)

    def test_bank_uses_ma20_and_five_percent_strict_boundary(self) -> None:
        exact = 10.0 * 1.05 / 0.95
        data = _ohlc([10.0, 10.0, 10.0], [10.0, 10.0, exact])
        masks = stretch_masks(data, _config())
        date = data["close"].index[-1]
        self.assertFalse(bool(masks.raw_condition.at[date, "601988"]))
        self.assertTrue(bool(masks.raw_equal.at[date, "601988"]))

        data = _ohlc([10.0, 10.0, 10.0], [10.0, 10.0, exact + 0.01])
        masks = stretch_masks(data, _config())
        self.assertTrue(bool(masks.raw_condition.at[date, "601988"]))

    def test_float_near_boundary_is_equal_not_triggered_for_both_layers(self) -> None:
        config = {
            "locked_daily": {"trend_fast": 60, "max_stretch": 0.30},
            "third_choice": {
                "code": "601988",
                "ma_exit": 20,
                "entry_ma20_stretch_max": 0.05,
            },
        }
        main_exact = 76.7 / 58.7 * 10.0
        main_near = np.nextafter(main_exact, np.inf)
        bank_equal = [3.80] * 40 + [3.61] + [3.80] * 18 + [3.99]

        data = _ohlc([10.0] * 59 + [main_near], bank_equal)
        masks = stretch_masks(data, config)
        date = data["close"].index[-1]
        self.assertGreater(
            float(masks.raw_close.at[date, "AAA"]),
            float(masks.raw_threshold.at[date, "AAA"]),
        )
        self.assertFalse(bool(masks.raw_condition.at[date, "AAA"]))
        self.assertTrue(bool(masks.raw_equal.at[date, "AAA"]))
        self.assertGreater(
            float(masks.raw_close.at[date, "601988"]),
            float(masks.raw_threshold.at[date, "601988"]),
        )
        self.assertFalse(bool(masks.raw_condition.at[date, "601988"]))
        self.assertTrue(bool(masks.raw_equal.at[date, "601988"]))

        for delta, condition, equal in (
            (0.01, True, False),
            (-0.01, False, False),
        ):
            main = [10.0] * 59 + [main_near + delta]
            bank = [*bank_equal[:-1], bank_equal[-1] + delta]
            masks = stretch_masks(_ohlc(main, bank), config)
            for code in ("AAA", "601988"):
                self.assertEqual(
                    bool(masks.raw_condition.at[date, code]), condition, code
                )
                self.assertEqual(bool(masks.raw_equal.at[date, code]), equal, code)

    def test_bank_near_boundary_above_and_below_stay_strict(self) -> None:
        config = {
            "locked_daily": {"trend_fast": 60, "max_stretch": 0.30},
            "third_choice": {
                "code": "601988",
                "ma_exit": 20,
                "entry_ma20_stretch_max": 0.05,
            },
        }
        cases = (
            ([3.80] * 40 + [3.6118] + [3.80] * 18 + [3.9901], True, 3.99009975),
            ([3.80] * 40 + [3.6082] + [3.80] * 18 + [3.9899], False, 3.98990025),
        )
        for bank, condition, expected_limit in cases:
            data = _ohlc([10.0] * 60, bank)
            masks = stretch_masks(data, config)
            date = data["close"].index[-1]
            self.assertTrue(bool(masks.raw_valid.at[date, "601988"]))
            self.assertEqual(
                bool(masks.raw_condition.at[date, "601988"]), condition
            )
            self.assertFalse(bool(masks.raw_equal.at[date, "601988"]))
            self.assertAlmostEqual(
                float(masks.raw_threshold.at[date, "601988"]),
                expected_limit,
                places=12,
            )

    def test_condition_is_shifted_to_execution_day(self) -> None:
        exact = 10.0 * 1.3 / 0.7
        data = _ohlc([10.0, 10.0, exact + 0.01, 10.0])
        masks = stretch_masks(data, _config())
        signal_date = data["close"].index[2]
        execution_date = data["close"].index[3]
        self.assertTrue(bool(masks.raw_condition.at[signal_date, "AAA"]))
        self.assertFalse(bool(masks.condition.at[signal_date, "AAA"]))
        self.assertTrue(bool(masks.condition.at[execution_date, "AAA"]))

    def test_missing_history_and_inactive_day_are_not_valid(self) -> None:
        data = _ohlc([10.0, 10.0, 10.0])
        masks = stretch_masks(data, _config(window=3))
        self.assertFalse(bool(masks.raw_valid.iloc[0]["AAA"]))
        self.assertFalse(bool(masks.raw_valid.iloc[1]["AAA"]))
        self.assertTrue(bool(masks.raw_valid.iloc[2]["AAA"]))

        data = _ohlc([10.0, 10.0, 10.0])
        data["volume"].iloc[-1, data["volume"].columns.get_loc("AAA")] = 0.0
        masks = stretch_masks(data, _config())
        self.assertFalse(bool(masks.raw_valid.iloc[-1]["AAA"]))
        self.assertFalse(bool(masks.raw_condition.iloc[-1]["AAA"]))

    def test_missing_close_is_not_treated_as_zero_or_trigger(self) -> None:
        data = _ohlc([10.0, 10.0, 10.0])
        data["close"].iloc[-1, data["close"].columns.get_loc("AAA")] = np.nan
        masks = stretch_masks(data, _config())
        self.assertFalse(bool(masks.raw_valid.iloc[-1]["AAA"]))
        self.assertFalse(bool(masks.raw_condition.iloc[-1]["AAA"]))


class V3ContractTests(unittest.TestCase):
    def test_dead_keys_removed_and_guard_factors_v3(self) -> None:
        config = load_config()
        locked = config["locked_daily"]
        for key in ("min_amount", "amount_window", "target_vol", "breadth_denom"):
            self.assertNotIn(key, locked)
        third = config["third_choice"]
        for key in ("trend_fast", "trend_slow"):
            self.assertNotIn(key, third)
        self.assertTrue(locked["ban_stretch_skip"])
        self.assertTrue(locked["cash_stretch_skip"])
        self.assertEqual(
            config["held_stretch_guard"]["layer_reduce_factors"],
            {"primary": 0.25, "third": 0.25},
        )
        binding = validate_held_guard_binding(config)
        self.assertEqual(binding["id"], "strategy4_held_stretch_guard_v3")
        self.assertEqual(binding["config_fingerprint"], held_guard_fingerprint(config))

    def test_cutover_is_execution_day_boundary(self) -> None:
        self.assertEqual(STRATEGY4_CUTOVER, "2026-12-10")

    def test_third_choice_ready_without_ma60_ma120(self) -> None:
        dates = pd.bdate_range("2020-01-01", periods=300)
        prices = np.concatenate(
            [np.linspace(2.0, 0.8, 280), np.linspace(0.8, 0.82, 20)]
        )
        close = pd.DataFrame({"601988": prices}, index=dates)
        rules = {
            "ma_exit": 20,
            "entry_ma20_stretch_max": 0.05,
            "factor_replacement": "当日上涨",
            "ma_exit_buffer": 0.005,
            "consecutive_break_days": 2,
        }
        status = _third_choice_status(
            close, "601988", rules, start=dates[-1], end=dates[-1]
        )
        last = dates[-1]
        price = float(close.at[last, "601988"])
        ma20 = float(close["601988"].rolling(20).mean().at[last])
        ma60 = float(close["601988"].rolling(60).mean().at[last])
        ma120 = float(close["601988"].rolling(120).mean().at[last])
        self.assertTrue(bool(status.at[last, "ready"]))
        self.assertLessEqual(ma20, price)
        self.assertLess(price, ma60)
        self.assertLess(price, ma120)


class CutoverTests(unittest.TestCase):
    DATES = pd.bdate_range("2026-12-07", periods=5)

    def _masks(self, condition: list[bool]) -> StretchMasks:
        index = self.DATES

        def frame(values):
            return pd.DataFrame({"AAA": values}, index=index)

        raw_condition = frame(condition)
        raw_valid = frame([True] * len(index))
        raw_equal = frame([False] * len(index))
        raw_stretch = frame([0.4] * len(index))
        raw_close = frame([14.0] * len(index))
        raw_ma = frame([10.0] * len(index))
        raw_threshold = frame([13.0] * len(index))
        raw_max = frame([0.3] * len(index))
        return StretchMasks(
            raw_condition=raw_condition,
            raw_valid=raw_valid,
            raw_equal=raw_equal,
            raw_stretch=raw_stretch,
            raw_close=raw_close,
            raw_ma=raw_ma,
            raw_threshold=raw_threshold,
            raw_max_stretch=raw_max,
            condition=raw_condition.copy(),
            valid=raw_valid.copy(),
            equal=raw_equal.copy(),
            stretch=raw_stretch.copy(),
            close=raw_close.copy(),
            ma=raw_ma.copy(),
            threshold=raw_threshold.copy(),
            max_stretch=raw_max.copy(),
        )

    def _ledger(self) -> dict[pd.Timestamp, DayLedger]:
        ledger = {}
        for date in self.DATES:
            ledger[date] = DayLedger(
                date=date,
                positions_before={"AAA": 1000},
                positions_after={"AAA": 1000},
                cash_before=0.0,
                cash_after=0.0,
                opening_equity=14_000.0,
                equity=14_000.0,
                fills=[],
            )
        return ledger

    def _run(self, guard_start=STRATEGY4_CUTOVER):
        target = pd.DataFrame({"AAA": 1.0}, index=self.DATES)
        signal = target.copy()
        signal.attrs["mode_by_date"] = {
            str(date.date()): "primary" for date in self.DATES
        }
        return build_effective_target(
            target,
            signal,
            self._ledger(),
            self._masks([True] * len(self.DATES)),
            {
                "window": {"start": str(self.DATES[0].date())},
                "third_choice": {"code": "601988"},
                "held_stretch_guard": {
                    "enabled": True,
                    "layer_reduce_factors": {"primary": 0.25, "third": 0.25},
                    "layers": ["primary", "third"],
                },
            },
            exit_queue={},
            guard_start=guard_start,
        )

    def test_guard_is_inert_before_cutover_and_reduces_on_cutover(self) -> None:
        result = self._run()
        before = result.target.loc[:"2026-12-09", "AAA"]
        self.assertTrue((before == 1.0).all())
        self.assertEqual(float(result.target.at[pd.Timestamp("2026-12-10"), "AAA"]), 0.25)
        reasons = {row["date"]: row["reason"] for row in result.evaluations}
        self.assertEqual(reasons["2026-12-09"], "pre_cutover")
        self.assertEqual(reasons["2026-12-10"], "stretched")
        guarded = [row for row in result.events if row.get("guard_applied")]
        self.assertEqual(guarded[0]["date"], "2026-12-10")

    def test_guard_start_none_enables_full_history(self) -> None:
        result = self._run(guard_start=None)
        self.assertTrue((result.target["AAA"] == 0.25).all())
        self.assertEqual(
            {row["reason"] for row in result.evaluations}, {"stretched"}
        )


if __name__ == "__main__":
    unittest.main()
