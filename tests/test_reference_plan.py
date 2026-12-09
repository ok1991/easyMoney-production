from __future__ import annotations

import copy
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pandas as pd
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "public-ledger"))
sys.path.insert(0, str(ROOT / "Strategy4"))

from core.engine import run_backtest
from core.rules import next_scheduled_review_date
from core.trading_calendar import next_session, require_latest_close
from public_ledger.reference_plan import build_reference_plan
from public_ledger.snapshot_validation import validate_reference_plan
from strategy import _make_fallback_target, make_locked20_fallback_instruction, reference_target


class ReferencePlanTest(unittest.TestCase):
    def setUp(self):
        self.costs = {"lot_size": 100, "commission_pct": 0.00015, "min_commission": 0, "slippage_pct": 0}
        self.instruction = {"signal_date": "2026-10-30", "execute_date": "2026-11-02", "action": "BUY", "code": "159259"}

    def plan(self, *, positions=(), cash=10000, instruction=None, costs=None):
        return build_reference_plan(
            instruction or self.instruction, positions, cash,
            {"159206": 10, "159259": 5}, {}, costs or self.costs,
        )

    def test_cash_buy_estimate_includes_commission_and_lot_limit(self):
        plan = self.plan()
        validate_reference_plan(plan, "2026-10-30")
        self.assertEqual(plan["legs"][0]["quantity"], 1900)
        self.assertEqual(plan["legs"][0]["estimated_amount"], 9500)
        self.assertEqual(plan["estimated_cash_after"], 498.58)
        self.assertIsNone(plan["quantity"])

    def test_rotation_sells_first_and_uses_net_cash_to_buy(self):
        plan = self.plan(positions=[{"code": "159206", "quantity": 1000}], cash=0)
        validate_reference_plan(plan, "2026-10-30")
        self.assertEqual([item["side"] for item in plan["legs"]], ["SELL", "BUY"])
        self.assertEqual(plan["buy_budget"], 9998.5)
        self.assertEqual(plan["legs"][0]["quantity"], 1000)

    def test_hold_cash_and_sell_do_not_invent_buys(self):
        for action, code, positions in (
            ("HOLD", "159206", [{"code": "159206", "quantity": 1000}]),
            ("CASH", None, []),
            ("SELL", "159206", [{"code": "159206", "quantity": 1001}]),
        ):
            with self.subTest(action=action):
                plan = self.plan(instruction={**self.instruction, "action": action, "code": code}, positions=positions, cash=0)
                validate_reference_plan(plan, "2026-10-30")
                self.assertEqual([leg["side"] for leg in plan["legs"]], ["SELL"] if action == "SELL" else [])

    def test_insufficient_cash_and_minimum_fee(self):
        self.assertEqual(self.plan(cash=100)["legs"], [])
        plan = self.plan(cash=1000, costs={**self.costs, "min_commission": 5})
        self.assertEqual(plan["legs"][0]["quantity"], 100)
        self.assertEqual(plan["estimated_cash_after"], 495)

    def test_slippage_is_side_specific_and_missing_price_stops_plan(self):
        plan = self.plan(positions=[{"code": "159206", "quantity": 1000}], costs={**self.costs, "slippage_pct": .01})
        validate_reference_plan(plan, "2026-10-30")
        self.assertEqual(plan["legs"][0]["estimated_price"], 9.9)
        self.assertEqual(plan["legs"][1]["estimated_price"], 5.05)
        for side, prices in (("BUY", {"159259": float("nan")}), ("SELL", {"159206": 0})):
            with self.subTest(side=side), self.assertRaises(ValueError):
                build_reference_plan(
                    {**self.instruction, "action": side},
                    [] if side == "BUY" else [{"code": "159206", "quantity": 100}],
                    10000, prices, {}, self.costs,
                )

    def test_plan_validation_rejects_fabricated_amount_or_reversed_legs(self):
        plan = self.plan(positions=[{"code": "159206", "quantity": 1000}])
        for mutate in (
            lambda p: p["legs"][0].update(estimated_amount=1),
            lambda p: p.update(legs=list(reversed(p["legs"]))),
            lambda p: p.update(estimated_cash_after=-1),
            lambda p: p.update(buy_budget=1),
            lambda p: p.update(execute_date="2026-10-30"),
        ):
            invalid = copy.deepcopy(plan)
            mutate(invalid)
            with self.assertRaises(RuntimeError):
                validate_reference_plan(invalid, "2026-10-30")

    def test_unchanged_open_matches_estimate_and_gap_recalculates_quantity(self):
        plan = self.plan()
        for opening, expected in ((5, 1900), (6, 1600)):
            dates = pd.to_datetime(["2026-10-30", "2026-11-02"])
            prices = {key: pd.DataFrame({"159259": [5, opening]}, index=dates) for key in ("open", "high", "low", "close")}
            _, trades = run_backtest(
                prices, pd.DataFrame({"159259": [0, 1]}, index=dates),
                initial_capital=10000, commission_pct=self.costs["commission_pct"],
                rebalance_execution="next_open", rebalance_days=1, max_weight_per_code=1,
                atr_stop_mult=None, drawdown_brake=None,
            )
            self.assertEqual(int(trades.iloc[0]["shares"]), expected)
        self.assertEqual(plan["legs"][0]["quantity"], 1900)


class InstructionAndCalendarTest(unittest.TestCase):
    def instruction(self, held, target, *, actual=None, pending=()):
        dates = pd.to_datetime(["2026-10-30", "2026-11-02"])
        close = pd.DataFrame(10.0, index=dates, columns=["159206", "159259", "601988"])
        signal = close * 0
        if target:
            signal.loc[dates[1], target] = 1
        signal.attrs["snapshots"] = [
            {"date": "2026-10-30", "held": held, "mode": "primary"},
            {"date": "2026-11-02", "held": target, "mode": "primary"},
        ]
        equity = None
        if actual is not None:
            equity = pd.Series([10000.0], index=dates[:1])
            equity.attrs.update(
                positions_end=actual,
                exit_queue_end={"2026-10-30": {code: "ma20_break" for code in pending}},
            )
        return make_locked20_fallback_instruction(
            close, close, dates[0], {"window": {"start": "2026-10-30"}, "third_choice": {"code": "601988"}},
            signal=signal, equity=equity,
        )

    def test_rotation_is_buy_not_hold(self):
        self.assertEqual(self.instruction("159206", "159259")["action"], "BUY")
        self.assertEqual(self.instruction("159206", "159206")["action"], "HOLD")
        self.assertEqual(self.instruction("159206", None)["action"], "SELL")
        self.assertEqual(self.instruction(None, None)["action"], "CASH")

    def test_actual_model_position_and_pending_exit_override_virtual_hold(self):
        self.assertEqual(self.instruction("159206", "159206", actual={})["action"], "BUY")
        self.assertEqual(self.instruction("159206", "159206", actual={"159206": 100}, pending=["159206"])["action"], "SELL")

    def test_calendar_skips_holidays_and_weekends(self):
        self.assertEqual(next_session("2026-09-30"), "2026-10-08")
        self.assertEqual(next_session("2026-10-30"), "2026-11-02")

    def test_next_review_skips_holidays_and_excludes_the_current_close(self):
        sessions = pd.bdate_range("2026-09-03", "2026-09-30").drop(pd.Timestamp("2026-09-25"))
        self.assertEqual(next_scheduled_review_date(sessions, 20), "2026-10-08")
        sessions = sessions.append(pd.DatetimeIndex(["2026-10-08"]))
        self.assertEqual(next_scheduled_review_date(sessions, 20), "2026-11-05")

    def test_next_review_is_unknown_when_only_the_next_open_is_verified(self):
        sessions = pd.DatetimeIndex(["2027-12-30"])
        self.assertEqual(next_session("2027-12-30"), "2027-12-31")
        self.assertIsNone(next_scheduled_review_date(sessions, 20))

    def test_review_date_can_use_provisional_calendar(self):
        sessions = pd.bdate_range("2026-12-07", "2026-12-31")
        self.assertEqual(next_scheduled_review_date(sessions, 20), "2027-01-04")

    def test_freshness_rejects_old_quotes_after_close(self):
        tz = ZoneInfo("Asia/Shanghai")
        cutoff = datetime(2026, 10, 30, 15, 5, tzinfo=tz)
        require_latest_close("2026-10-29", cutoff.replace(minute=4))
        require_latest_close("2026-10-30", datetime(2026, 11, 1, 16, tzinfo=tz))
        require_latest_close("2026-09-30", datetime(2026, 10, 5, 16, tzinfo=tz))
        with self.assertRaisesRegex(RuntimeError, "行情过期"):
            require_latest_close("2026-10-29", cutoff)
        require_latest_close("2026-10-30", cutoff)

    def test_cutover_preserves_old_target_and_uses_continuous_future(self):
        dates = pd.to_datetime(["2026-10-30", "2026-11-02", "2026-11-03"])
        old = pd.DataFrame({"159206": [1., 1., 1.]}, index=dates)
        new = old * 0
        for frame in (old, new):
            frame.attrs.update(
                snapshots=[{"date": str(day.date()), "held": "159206" if frame is old else None} for day in dates],
                decisions=[{"date": str(day.date())} for day in dates],
                mode_by_date={str(day.date()): "primary" if frame is old else "cash" for day in dates},
                rebalance_dates=[str(day.date()) for day in dates],
            )
        with patch("strategy._make_fallback_target", side_effect=[old, new]) as make:
            target = reference_target(old, old, "2026-10-26", "2026-11-03", {"window": {"start": "2022-01-01"}})
        self.assertEqual(list(target["159206"]), [1., 0., 0.])
        self.assertEqual(make.call_args_list[1].args[2], "2022-01-01")
        self.assertEqual(target.attrs["snapshots"][0]["held"], "159206")
        self.assertIsNone(target.attrs["snapshots"][1]["held"])


class ReferenceIntegrationTest(unittest.TestCase):
    def test_real_state_cutover_keeps_history_and_next_open_matches_two_legs(self):
        from config import load_config
        from public_ledger.strategy_snapshot import _run_forward_only

        config = load_config()
        config["window"]["start"] = "2026-09-01"
        config["universe"]["codes"] = config["universe"]["codes"][:2]
        dates = pd.bdate_range("2025-01-01", "2026-11-02")
        x = np.arange(len(dates))
        close = pd.DataFrame({
            "159206": 10 * np.exp(x * .001 + np.sin(x) * .001),
            "159259": 10 * np.exp(x * .0007 + np.sin(x) * .0015),
            "601988": 5 * np.exp(x * .0004),
        }, index=dates)
        # 连续锚点会转向 B；上线日重置的锚点在 A 破位后只能持有兜底。
        close.loc["2026-10-26":, "159206"] *= .9
        prices = {key: close.copy() for key in ("open", "high", "low", "close")}
        prices["amount"] = close * 1e6
        prices["open"].loc["2026-11-02"] = close.loc["2026-10-30"]
        legacy = _make_fallback_target(close, prices["amount"], "2026-10-26", "2026-11-02", config)
        self.assertEqual(legacy.loc["2026-11-02"].idxmax(), "601988")
        import strategy as strategy_module

        real_reference = strategy_module.reference_target

        def legacy_only_on_signal_day(close, amount, account_start, target_end, cfg):
            if pd.Timestamp(target_end) == pd.Timestamp("2026-11-02"):
                return legacy
            return real_reference(close, amount, account_start, target_end, cfg)

        with patch("strategy.reference_target", side_effect=legacy_only_on_signal_day):
            old_run, _ = _run_forward_only(prices, config, start="2026-10-26", end="2026-11-02")
        old_equity, old_trades = old_run.candidate_equity, old_run.candidate_trades

        before_prices = {key: frame.loc[:"2026-10-30"] for key, frame in prices.items()}
        before_run, instruction = _run_forward_only(before_prices, config, start="2026-10-26", end="2026-10-30")
        before = before_run.candidate_equity
        self.assertEqual((instruction["action"], instruction["code"]), ("BUY", "159259"))
        plan = build_reference_plan(
            {"signal_date": instruction["asof"], "execute_date": instruction["next_session"],
             "action": instruction["action"], "code": instruction["code"]},
            [{"code": code, "quantity": qty} for code, qty in before.attrs["positions_end"].items() if qty],
            before.attrs["cash_end"], close.loc["2026-10-30"], {}, config["costs"],
        )
        validate_reference_plan(plan, "2026-10-30")
        after_run, _ = _run_forward_only(prices, config, start="2026-10-26", end="2026-11-02")
        after, trades = after_run.candidate_equity, after_run.candidate_trades
        self.assertEqual(after_run.effective_target.loc["2026-11-02"].idxmax(), "159259")
        pd.testing.assert_series_equal(after.loc[:"2026-10-30"], old_equity.loc[:"2026-10-30"])
        pd.testing.assert_frame_equal(trades.loc[trades.date < "2026-11-02"], old_trades.loc[old_trades.date < "2026-11-02"])
        actual = trades.loc[trades.date == "2026-11-02"]
        self.assertEqual(
            [(row.side.upper(), row.code, int(row.shares)) for row in actual.itertuples()],
            [(leg["side"], leg["code"], leg["quantity"]) for leg in plan["legs"]],
        )
        self.assertAlmostEqual(after.attrs["cash_end"], plan["estimated_cash_after"], places=2)
        from public_ledger.launch import bootstrap_snapshot
        from public_ledger.snapshot_validation import validate_snapshot_history
        from public_ledger.strategy_snapshot import build_snapshot

        with patch("config.load_config", return_value=config), patch("config.validate_locked20_fallback_binding"), \
             patch("config.validate_held_guard_binding"), \
             patch("strategy.load_ohlc", return_value=prices), \
             patch("public_ledger.strategy_snapshot._benchmark_equities", side_effect=lambda series, path: [10000] * len(series)):
            snapshot = build_snapshot()
        validate_snapshot_history([bootstrap_snapshot(), snapshot])
        self.assertEqual(snapshot["account"]["model"], "STANDARD_10000")
        self.assertEqual(snapshot["assumptions"]["execution"], "NEXT_RAW_OPEN")
        self.assertEqual(snapshot["next_instruction"]["action"], "HOLD")


if __name__ == "__main__":
    unittest.main()
