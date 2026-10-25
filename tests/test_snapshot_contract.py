from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "public-ledger"))
sys.path.insert(0, str(ROOT / "Strategy3"))

from public_ledger.launch import (  # noqa: E402
    LAUNCH_DATE,
    bootstrap_snapshot,
    validate_forward_only_snapshot,
)
from public_ledger.strategy_snapshot import write_snapshot  # noqa: E402
from public_ledger.snapshot_store import read_snapshots  # noqa: E402


class SnapshotContractTest(unittest.TestCase):
    def test_bootstrap_passes_forward_only_contract(self) -> None:
        snapshot = bootstrap_snapshot()
        validate_forward_only_snapshot(snapshot, LAUNCH_DATE)
        self.assertEqual(snapshot["account"]["as_of"], LAUNCH_DATE)
        self.assertEqual(snapshot["valuation"]["total_equity"], 10000.0)
        self.assertEqual(snapshot["positions"], [])
        self.assertEqual(snapshot["fills"], [])

    def test_prelaunch_facts_are_rejected(self) -> None:
        snapshot = bootstrap_snapshot()
        snapshot["fills"] = [
            {
                "date": "2026-10-24",
                "code": "601988",
                "side": "BUY",
            }
        ]
        with self.assertRaisesRegex(RuntimeError, "早于上线日期"):
            validate_forward_only_snapshot(snapshot, LAUNCH_DATE)

    def test_snapshot_writer_removes_unmarked_and_prelaunch_rows(self) -> None:
        latest = bootstrap_snapshot()
        latest["account"]["as_of"] = "2026-10-26"
        latest["valuation"]["date"] = "2026-10-26"
        old = bootstrap_snapshot()
        old["account"]["as_of"] = "2026-10-24"
        same_day = bootstrap_snapshot()

        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "public-snapshots.jsonl"
            target.write_text(
                "\n".join(
                    json.dumps(row, ensure_ascii=False)
                    for row in (
                        old,
                        {"account": {"as_of": "2026-10-24"}},
                        same_day,
                    )
                )
                + "\n",
                encoding="utf-8",
            )
            with patch(
                "public_ledger.strategy_snapshot.build_snapshot",
                return_value=latest,
            ):
                write_snapshot(target, launch_date=LAUNCH_DATE)

            rows = read_snapshots(target)
            self.assertEqual(
                [row["account"]["as_of"] for row in rows],
                ["2026-10-25", "2026-10-26"],
            )

    def test_strategy_binding_and_launch_capital_are_explicit(self) -> None:
        from config import load_config, validate_locked20_fallback_binding

        config = load_config()
        validate_locked20_fallback_binding(config)
        self.assertEqual(config["costs"]["initial_capital"], 10000)


if __name__ == "__main__":
    unittest.main()
