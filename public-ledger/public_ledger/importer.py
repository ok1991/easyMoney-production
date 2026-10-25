"""Explicit daily fact importer for the public ledger.

The importer never reads external strategy or broker data by itself. A production
job exports the day's verified facts to JSON, then calls this module.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from decimal import Decimal, ROUND_HALF_UP

from .db import Ledger


def _cash_delta(item: dict[str, Any]) -> float:
    amount = (Decimal(str(item["price"])) * Decimal(str(item["quantity"]))).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    commission = (amount * Decimal("0.00015")).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    value = amount + commission
    return float(-value if str(item["side"]).upper() == "BUY" else value)


def _require_object(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{field} 必须是 JSON object")
    return value


def _require_list(value: Any, field: str) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ValueError(f"{field} 必须是 JSON array")
    for index, item in enumerate(value, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"{field}[{index - 1}] 必须是 JSON object")
    return value


def _project_cash(
    ledger: Ledger, fill_items: list[dict[str, Any]], cash_day: str
) -> float | None:
    """Project cash without writing fills; used as the acceptance control."""
    balances: dict[str, float] = {}
    for item in fill_items:
        day = str(item["trade_date"])
        if day not in balances:
            row = ledger.conn.execute(
                "SELECT balance FROM cash WHERE date <= ? ORDER BY date DESC LIMIT 1",
                (day,),
            ).fetchone()
            if row is not None:
                balances[day] = float(row["balance"])

    previous_day: str | None = None
    previous_cash = 0.0
    for item in sorted(
        fill_items,
        key=lambda row: (str(row["trade_date"]), str(row.get("external_id") or "")),
    ):
        day = str(item["trade_date"])
        if previous_day is not None and previous_day < day:
            previous_cash = balances[previous_day]
        if day not in balances:
            balances[day] = previous_cash
        balances[day] = round(balances[day] + _cash_delta(item), 2)
        previous_day = day
        previous_cash = balances[day]
    return balances.get(cash_day)


def import_daily_facts(db_path: str | Path, input_path: str | Path) -> dict[str, Any]:
    """Import one explicit daily fact file into the ledger."""
    source_path = Path(input_path)
    with source_path.open("r", encoding="utf-8") as handle:
        try:
            payload = json.load(handle)
        except json.JSONDecodeError as exc:
            raise ValueError(f"事实文件不是合法 JSON: {exc}") from exc
    payload = _require_object(payload, "payload")

    instruction_items = _require_list(payload.get("instructions", []), "instructions")
    fill_items = _require_list(payload.get("fills", []), "fills")
    cash = _require_object(payload.get("cash"), "cash")
    valuation = _require_object(payload.get("valuation"), "valuation")
    positions = _require_list(valuation.get("positions", []), "valuation.positions")
    fact_digest = hashlib.sha256(source_path.read_bytes()).hexdigest()

    # The input file is the sole fact source. No strategy or backtest data is
    # inferred here, including fills for HOLD/CASH instructions.
    if any(fill.get("instruction_signal_date") is None for fill in fill_items):
        raise ValueError("每日事实导入的成交必须绑定 instruction_signal_date")

    ledger = Ledger(db_path)
    existing_import = ledger.conn.execute(
        "SELECT value FROM meta WHERE key = 'daily_import_digest'"
    ).fetchone()
    if existing_import is not None and str(existing_import["value"]) == fact_digest:
        ledger.close()
        return {
            "db": str(Path(db_path)),
            "input": str(source_path),
            "idempotent": True,
            "instructions": len(instruction_items),
            "fills": len(fill_items),
        }

    valuation_day = valuation.get("asof") or cash.get("date")
    if valuation_day is None:
        raise ValueError("valuation.asof 或 cash.date 必须提供")
    cash_day = cash.get("date", valuation_day)
    if cash_day is None or cash.get("balance") is None:
        raise ValueError("cash.date 和 cash.balance 必须提供")

    projected_cash = _project_cash(ledger, fill_items, str(cash_day)) if fill_items else None
    if projected_cash is not None:
        expected_cash = float(cash["balance"])
        if abs(projected_cash - expected_cash) > 0.01:
            ledger.close()
            raise ValueError(
                f"现金事实不匹配: 文件 {expected_cash:.2f}, 账本 {projected_cash:.2f}"
            )

    imported_instructions = 0
    imported_fills = 0
    try:
        for item in instruction_items:
            ledger.record_instruction(
                item["signal_date"],
                item["execute_date"],
                item["action"],
                item.get("code"),
                item.get("name"),
                item.get("quantity"),
                status=item.get("status", "PENDING"),
            )
            imported_instructions += 1

        for item in fill_items:
            ledger.record_fill(
                item["trade_date"],
                item["code"],
                item["name"],
                item["side"],
                item["quantity"],
                item["price"],
                instruction_signal_date=item["instruction_signal_date"],
                source=item.get("source", "shadow"),
                external_id=item.get("external_id"),
            )
            imported_fills += 1

        if fill_items:
            # Fills derive cash and positions; the supplied cash is only the
            # broker/manual control total and was validated before writing.
            price_map = {
                str(item["code"]): item["last_price"]
                for item in positions
                if int(item.get("quantity", 0)) > 0
            }
            result = ledger.record_valuation(
                valuation_day,
                price_map or None,
            )
        else:
            # No fill means the verified broker/manual snapshot is the source
            # of cash and positions for this day.
            result = ledger.record_daily_snapshot(
                valuation_day,
                cash["balance"],
                positions,
                prices={
                    str(item["code"]): item["last_price"]
                    for item in positions
                    if int(item.get("quantity", 0)) > 0
                },
            )

        ledger.set_daily_import_digest(fact_digest)
        return {
            "db": str(Path(db_path)),
            "input": str(source_path),
            "instructions": imported_instructions,
            "fills": imported_fills,
            "valuation": result,
            "idempotent": False,
        }
    finally:
        ledger.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Import one explicit daily fact file")
    parser.add_argument("--db", default="state/ledger.sqlite", help="SQLite ledger path")
    parser.add_argument("input", help="Daily facts JSON path")
    args = parser.parse_args()
    summary = import_daily_facts(args.db, args.input)
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
