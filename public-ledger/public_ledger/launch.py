"""Launch boundary shared by reset, snapshot generation and public reads."""

from __future__ import annotations

from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Any


LAUNCH_DATE = "2026-10-25"
INITIAL_CASH = Decimal("10000.00")
_CENT = Decimal("0.01")


def parse_launch_date(value: str) -> str:
    try:
        return date.fromisoformat(str(value)).isoformat()
    except ValueError as exc:
        raise ValueError("launch_date 必须是 YYYY-MM-DD") from exc


def validate_forward_only_snapshot(
    snapshot: dict[str, Any],
    launch_date: str = LAUNCH_DATE,
) -> None:
    """Reject a public snapshot containing any fact before the launch cutoff."""
    launch_day = parse_launch_date(launch_date)
    account = snapshot.get("account")
    if not isinstance(account, dict):
        raise RuntimeError("公开快照缺少账户信息")
    if account.get("launch_date") != launch_day:
        raise RuntimeError("公开快照上线标记不一致")

    dated_values = [
        ("account.as_of", account.get("as_of")),
        (
            "valuation.date",
            (snapshot.get("valuation") or {}).get("date")
            if isinstance(snapshot.get("valuation"), dict)
            else None,
        ),
    ]
    performance = snapshot.get("performance")
    if isinstance(performance, dict):
        dated_values.extend(
            [
                ("performance.period_start", performance.get("period_start")),
                ("performance.period_end", performance.get("period_end")),
            ]
        )
    for label, value in dated_values:
        if value is None:
            continue
        try:
            fact_day = date.fromisoformat(str(value)).isoformat()
        except ValueError as exc:
            raise RuntimeError(f"公开快照 {label} 日期无效") from exc
        if fact_day < launch_day:
            raise RuntimeError(f"公开快照 {label} 早于上线日期")

    for collection, label in (("fills", "成交"), ("series", "资产曲线")):
        values = (
            performance.get(collection, [])
            if collection == "series" and isinstance(performance, dict)
            else snapshot.get(collection, [])
        )
        if not isinstance(values, list):
            raise RuntimeError(f"公开快照{label}格式无效")
        for index, item in enumerate(values):
            if not isinstance(item, dict):
                raise RuntimeError(f"公开快照{label}第 {index + 1} 项格式无效")
            fact_day = item.get("date")
            try:
                parsed_day = date.fromisoformat(str(fact_day)).isoformat()
            except ValueError as exc:
                raise RuntimeError(f"公开快照{label}第 {index + 1} 项日期无效") from exc
            if parsed_day < launch_day:
                raise RuntimeError(f"公开快照{label}第 {index + 1} 项早于上线日期")

    instruction = snapshot.get("next_instruction")
    if isinstance(instruction, dict):
        for field, label in (
            ("signal_date", "指令信号日期"),
            ("execute_date", "指令执行日期"),
        ):
            value = instruction.get(field)
            if value is None:
                continue
            try:
                fact_day = date.fromisoformat(str(value)).isoformat()
            except ValueError as exc:
                raise RuntimeError(f"公开快照{label}无效") from exc
            if fact_day < launch_day:
                raise RuntimeError(f"公开快照{label}早于上线日期")


def bootstrap_snapshot(
    as_of: str = LAUNCH_DATE,
    initial_cash: Decimal = INITIAL_CASH,
) -> dict[str, Any]:
    """Return the only public fact set allowed on launch day."""
    launch_day = parse_launch_date(as_of)
    equity = float(initial_cash.quantize(_CENT, rounding=ROUND_HALF_UP))
    return {
        "account": {
            "name": "Public Ledger",
            "as_of": launch_day,
            "launch_date": launch_day,
        },
        "valuation": {
            "date": launch_day,
            "cash": equity,
            "market_value": 0.0,
            "total_equity": equity,
        },
        "positions": [],
        "next_instruction": None,
        "fills": [],
        "performance": {
            "period_start": launch_day,
            "period_end": launch_day,
            "total_return": 0.0,
            "max_drawdown": 0.0,
            "trading_days": 0,
            "trade_count": 0,
            "series": [
                {
                    "date": launch_day,
                    "total_equity": equity,
                    "drawdown": 0.0,
                    "benchmark_equity": equity,
                }
            ],
        },
    }
