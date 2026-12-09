from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "public-ledger"))
sys.path.insert(0, str(ROOT / "Strategy4"))

from public_ledger.strategy_snapshot import build_snapshot
from public_ledger.snapshot_history import append_snapshot
from public_ledger.snapshot_validation import validate_public_payload


class SnapshotBuilderWindowTest(unittest.TestCase):
    def test_rolling_year_preserves_benchmark_anchor_and_published_history(self) -> None:
        dates = pd.bdate_range("2026-10-23", "2027-10-27")
        with tempfile.TemporaryDirectory() as temp:
            benchmark_path = Path(temp) / "benchmark.parquet"
            pd.DataFrame({"date": dates, "close": [10 + index / 100 for index in range(len(dates))]}).to_parquet(benchmark_path)
            history = []
            for as_of in ("2027-10-26", "2027-10-27"):
                close = pd.DataFrame({"601988": 7.0}, index=dates[dates <= as_of])
                equity = pd.Series(10000.0, index=close.loc["2026-10-26":].index)
                equity.attrs.update(positions_end={}, cash_end=10000.0)
                instruction = {"asof": as_of, "next_session": str((pd.Timestamp(as_of) + pd.offsets.BDay(1)).date()), "action": "CASH", "code": None, "target_weight": 0.0}
                guard_run = SimpleNamespace(candidate_equity=equity, candidate_trades=pd.DataFrame())
                with patch("strategy.load_ohlc", return_value={"close": close, "amount": close}), patch("public_ledger.strategy_snapshot._run_forward_only", return_value=(guard_run, instruction)), patch("public_ledger.strategy_snapshot.BENCHMARK_PATH", benchmark_path):
                    snapshot = build_snapshot()
                validate_public_payload(snapshot)
                history = append_snapshot(history, snapshot)
            self.assertEqual(len(history), 2)
            first, second = history
            self.assertNotEqual(first["performance"]["period_start"], second["performance"]["period_start"])
            old = {point["date"]: point["benchmark_equity"] for point in first["performance"]["series"]}
            new = {point["date"]: point["benchmark_equity"] for point in second["performance"]["series"]}
            self.assertTrue(all(old[day] == new[day] for day in old.keys() & new.keys()))
            self.assertGreater(second["performance"]["series"][0]["benchmark_equity"], 10000)


if __name__ == "__main__":
    unittest.main()
