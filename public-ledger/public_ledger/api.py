"""Read-only public projection.

Nothing in this module should read strategy rules, factors, candidate ranks or
backtest results. The projection is intentionally a small allow-list.
"""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from .db import connect_readonly
from .fifo import FifoPositionLedger
from .launch import parse_launch_date
from .performance_metrics import summarize_performance
from .position_metrics import position_pnl_amount, position_pnl_pct
from .public_contract import assert_public_contract


def _as_of(conn: sqlite3.Connection, value: str | None) -> str:
    if value is not None:
        text = str(value).strip()
        try:
            date.fromisoformat(text)
        except ValueError as exc:
            raise ValueError("as_of 必须是 YYYY-MM-DD") from exc
        return text
    row = conn.execute(
        "SELECT MAX(day) AS day FROM ("
        "SELECT MAX(date) AS day FROM daily_valuations "
        "UNION ALL SELECT MAX(date) FROM cash "
        "UNION ALL SELECT MAX(asof) FROM position_snapshots "
        "UNION ALL SELECT MAX(asof) FROM positions "
        "UNION ALL SELECT MAX(trade_date) FROM fills"
        ")"
    ).fetchone()
    return str(row["day"]) if row is not None and row["day"] is not None else date.today().isoformat()


def _account_name(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT value FROM meta WHERE key = 'account_name'").fetchone()
    return str(row["value"]) if row is not None else "Public Ledger"


def _public_launch_date(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = 'launch_date'").fetchone()
    return parse_launch_date(str(row["value"])) if row is not None else None


def _position_rows(
    conn: sqlite3.Connection,
    as_of: str,
    launch_date: str | None = None,
) -> tuple[str | None, list[sqlite3.Row]]:
    lower_bound = launch_date or "0000-01-01"
    row = conn.execute(
        "SELECT MAX(asof) AS day FROM position_snapshots "
        "WHERE asof >= ? AND asof <= ?",
        (lower_bound, as_of),
    ).fetchone()
    day = str(row["day"]) if row is not None and row["day"] is not None else None
    if day is None:
        return None, []
    rows = conn.execute(
        "SELECT code, name, quantity, avg_cost, last_price, market_value "
        "FROM positions WHERE asof = ? ORDER BY market_value DESC, code",
        (day,),
    ).fetchall()
    return day, rows


def _current_valuation(
    conn: sqlite3.Connection,
    as_of: str,
    launch_date: str | None = None,
) -> dict[str, Any] | None:
    lower_bound = launch_date or "0000-01-01"
    cash = conn.execute(
        "SELECT date, balance FROM cash "
        "WHERE date >= ? AND date <= ? ORDER BY date DESC LIMIT 1",
        (lower_bound, as_of),
    ).fetchone()
    if cash is None:
        return None
    position_day, positions = _position_rows(conn, as_of, launch_date)
    market = sum(float(row["market_value"]) for row in positions)
    cash_value = float(cash["balance"])
    latest_day = max(str(cash["date"]), position_day or str(cash["date"]))
    return {
        "date": latest_day,
        "cash": round(cash_value, 2),
        "market_value": round(market, 2),
        "total_equity": round(cash_value + market, 2),
    }


def _next_instruction(
    conn: sqlite3.Connection,
    as_of: str,
    launch_date: str | None = None,
) -> dict[str, Any] | None:
    lower_bound = launch_date or "0000-01-01"
    row = conn.execute(
        "SELECT signal_date, execute_date, action, code, name, quantity, status "
        "FROM instructions "
        "WHERE status IN ('PENDING', 'PARTIAL') "
        "AND signal_date >= ? AND execute_date >= ? "
        "ORDER BY execute_date, signal_date LIMIT 1",
        (lower_bound, as_of),
    ).fetchone()
    return dict(row) if row is not None else None


def _fifo_pnl(
    conn: sqlite3.Connection,
    as_of: str,
    launch_date: str | None = None,
) -> dict[int, tuple[Decimal | None, Decimal | None]]:
    lower_bound = launch_date or "0000-01-01"
    rows = conn.execute(
        "SELECT * FROM fills "
        "WHERE trade_date >= ? AND trade_date <= ? "
        "ORDER BY trade_date, fill_id",
        (lower_bound, as_of),
    ).fetchall()
    ledger = FifoPositionLedger()
    result: dict[int, tuple[Decimal | None, Decimal | None]] = {}
    for row in rows:
        code = str(row["code"])
        qty = int(row["quantity"])
        amount = Decimal(str(row["amount"]))
        commission = Decimal(str(row["commission"]))
        if row["side"] == "BUY":
            ledger.add_buy(code, qty, amount + commission)
            continue
        result[int(row["fill_id"])] = ledger.sell(
            code, qty, amount - commission
        ) or (None, None)
    return result


def _public_fills(
    conn: sqlite3.Connection,
    as_of: str,
    fill_days: int,
    launch_date: str | None = None,
) -> list[dict[str, Any]]:
    if not 1 <= int(fill_days) <= 365:
        raise ValueError("公开成交窗口 fill_days 必须在 1..365")
    cutoff = (date.fromisoformat(as_of) - timedelta(days=int(fill_days))).isoformat()
    cutoff = max(cutoff, launch_date) if launch_date else cutoff
    pnl = _fifo_pnl(conn, as_of, launch_date)
    rows = conn.execute(
        "SELECT fill_id, trade_date, code, name, side, quantity, price, amount, commission "
        "FROM fills WHERE trade_date >= ? AND trade_date <= ? "
        "ORDER BY trade_date DESC, "
        "CASE side WHEN 'BUY' THEN 0 WHEN 'SELL' THEN 1 ELSE 2 END, "
        "fill_id",
        (cutoff, as_of),
    ).fetchall()
    result = []
    for row in rows:
        trade_pnl, trade_pct = pnl.get(int(row["fill_id"]), (None, None))
        result.append(
            {
                "date": str(row["trade_date"]),
                "code": str(row["code"]),
                "name": str(row["name"]),
                "side": str(row["side"]),
                "quantity": int(row["quantity"]),
                "price": round(float(row["price"]), 6),
                "amount": round(float(row["amount"]), 2),
                "commission": round(float(row["commission"]), 2),
                "pnl": float(trade_pnl) if trade_pnl is not None else None,
                "pnl_pct": float(trade_pct) if trade_pct is not None else None,
            }
        )
    return result


def _performance(
    conn: sqlite3.Connection,
    as_of: str,
    current: dict[str, Any] | None,
    launch_date: str | None = None,
) -> dict[str, Any]:
    cutoff = (date.fromisoformat(as_of) - timedelta(days=365)).isoformat()
    cutoff = max(cutoff, launch_date) if launch_date else cutoff
    rows = conn.execute(
        "SELECT date, total_equity FROM daily_valuations "
        "WHERE date >= ? AND date <= ? ORDER BY date",
        (cutoff, as_of),
    ).fetchall()
    points = [(str(row["date"]), float(row["total_equity"])) for row in rows]
    if current is not None and current.get("date"):
        current_point = (str(current["date"]), float(current["total_equity"]))
        if not points or current_point[0] > points[-1][0]:
            points.append(current_point)
        elif current_point[0] == points[-1][0]:
            points[-1] = current_point
    if not points:
        return {
            "period_start": None,
            "period_end": None,
            **summarize_performance([], 0),
            "latest_equity": None,
            "series": [],
        }
    values = [value for _, value in points]
    peak = values[0]
    series = []
    for day, value in points:
        peak = max(peak, value)
        drawdown = value / peak - 1.0 if peak > 0 else 0.0
        series.append(
            {
                "date": day,
                "total_equity": round(value, 2),
                "drawdown": round(drawdown, 6),
            }
        )
    last = values[-1]
    trade_count = conn.execute(
        "SELECT COUNT(*) FROM fills WHERE trade_date >= ? AND trade_date <= ?",
        (cutoff, as_of),
    ).fetchone()[0]
    summary = summarize_performance(series, int(trade_count))
    if launch_date is not None:
        summary["trading_days"] = sum(
            1 for point in series if str(point["date"]) > launch_date
        )
    return {
        "period_start": points[0][0],
        "period_end": points[-1][0],
        **summary,
        "latest_equity": round(last, 2),
        "series": series,
    }


def public_snapshot(
    db_path: str | Path,
    *,
    as_of: str | None = None,
    fill_days: int = 365,
) -> dict[str, Any]:
    """Return the only fields the public UI is allowed to see."""
    conn = connect_readonly(db_path)
    try:
        launch_date = _public_launch_date(conn)
        day = _as_of(conn, as_of)
        if launch_date is not None and day < launch_date:
            raise ValueError("指定日期早于上线日期")
        current = _current_valuation(conn, day, launch_date)
        _, positions = _position_rows(conn, day, launch_date)
        public_positions = []
        for row in positions:
            quantity = int(row["quantity"])
            avg_cost = Decimal(str(row["avg_cost"]))
            cost_basis = quantity * avg_cost if avg_cost > 0 else None
            market_value = round(float(row["market_value"]), 2)
            public_positions.append(
                {
                    "code": str(row["code"]),
                    "name": str(row["name"]),
                    "quantity": quantity,
                    "last_price": round(float(row["last_price"]), 6),
                    "market_value": market_value,
                    # Ledger.record_fill capitalizes buy commission into avg_cost.
                    "cost_price": (
                        round(float(avg_cost), 6) if avg_cost > 0 else None
                    ),
                    "pnl_pct": position_pnl_pct(market_value, cost_basis),
                    "pnl_amount": position_pnl_amount(
                        market_value, cost_basis
                    ),
                }
            )
        snapshot = {
            "account": {
                "name": _account_name(conn),
                "as_of": day,
                **({"launch_date": launch_date} if launch_date else {}),
            },
            "valuation": current,
            "positions": public_positions,
            "next_instruction": _next_instruction(conn, day, launch_date),
            "fills": _public_fills(conn, day, fill_days, launch_date),
            "performance": _performance(conn, day, current, launch_date),
            "disclaimer": "非投资建议",
        }
        assert_public_contract(snapshot, context="公开投影")
        return snapshot
    finally:
        conn.close()
