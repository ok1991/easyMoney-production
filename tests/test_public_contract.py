"""公开契约：内部字段、敏感标识和本机路径必须被拒绝。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "public-ledger"))

from public_ledger.public_contract import PublicContractError, assert_public_contract  # noqa: E402


class PublicContractTests(unittest.TestCase):
    def test_internal_fields_are_rejected_at_any_depth(self) -> None:
        for key in (
            "weight",
            "target_weight",
            "reason",
            "guard",
            "strategy",
            "factor",
            "stretch",
            "threshold",
            "strategy_signal",
        ):
            with self.subTest(key=key), self.assertRaises(PublicContractError):
                assert_public_contract({"account": {"as_of": "2026-12-09"}, key: 1})
            with self.subTest(key=f"nested-{key}"), self.assertRaises(PublicContractError):
                assert_public_contract({"positions": [{"code": "601988", key: "x"}]})

    def test_account_must_not_expose_strategy_keys(self) -> None:
        with self.assertRaises(PublicContractError):
            assert_public_contract(
                {"account": {"strategy_version": "v4", "as_of": "2026-12-09"}}
            )

    def test_sensitive_value_markers_are_rejected(self) -> None:
        for value in ("strategy3", "Strategy4", "state/strategy4.sqlite", "API KEY", "token"):
            with self.subTest(value=value), self.assertRaises(PublicContractError):
                assert_public_contract({"name": value})

    def test_local_absolute_paths_are_rejected(self) -> None:
        for value in (
            r"D:\Lam\Money\state",
            "/home/user/easyMoney",
            "/app/secret",
            "file:///app/secret",
            r"\\server\share\file",
        ):
            with self.subTest(value=value), self.assertRaises(PublicContractError):
                assert_public_contract({"name": value})

    def test_urls_and_relative_paths_are_allowed(self) -> None:
        for value in (
            "https://example.com/public/ledger",
            "http://example.com/app/secret",
            "data/public.json",
            "../public/ledger",
        ):
            with self.subTest(value=value):
                assert_public_contract({"name": value})

    def test_public_facts_still_pass(self) -> None:
        assert_public_contract(
            {
                "account": {
                    "name": "Public Ledger",
                    "as_of": "2026-12-09",
                    "model": "STANDARD_10000",
                },
                "valuation": {"cash": 100.0, "market_value": 0.0, "total_equity": 100.0},
                "positions": [
                    {
                        "code": "601988",
                        "quantity": 1400,
                        "cost_amount": 9689.45,
                        "cost_price": 6.921036,
                    }
                ],
                "next_instruction": {
                    "holding_close": 7.12,
                    "holding_limit": 7.35,
                    "holding_status": "below",
                    "holding_comparison": "strict_greater_than",
                },
                "fills": [{"side": "SELL", "intent": "REDUCE"}],
            }
        )


if __name__ == "__main__":
    unittest.main()
