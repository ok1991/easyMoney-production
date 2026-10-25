"""Read-only public API backed by the daily GitHub snapshot file."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

from .launch import LAUNCH_DATE, parse_launch_date
from .ordering import sort_public_fills
from .performance_metrics import summarize_performance
from .public_contract import assert_public_contract
from .snapshot_store import SNAPSHOT_PATH, read_snapshots


def snapshot_public_data(
    path: str | Path = SNAPSHOT_PATH,
    *,
    as_of: str | None = None,
    fill_days: int = 365,
    launch_date: str = LAUNCH_DATE,
) -> dict[str, Any]:
    if not 1 <= int(fill_days) <= 365:
        raise ValueError("公开成交窗口 fill_days 必须在 1..365")
    launch_day = parse_launch_date(launch_date)
    if as_of is not None and str(as_of) < launch_day:
        raise ValueError("指定日期早于上线日期")
    rows = read_snapshots(path)
    if not rows:
        raise FileNotFoundError("公开快照尚未生成")
    rows = [
        row
        for row in rows
        if row.get("account", {}).get("launch_date") == launch_day
        and str(row.get("account", {}).get("as_of") or "") >= launch_day
    ]
    if not rows:
        raise FileNotFoundError("公开快照尚未按上线日生成")
    if as_of is not None:
        selected = [row for row in rows if row.get("account", {}).get("as_of") == as_of]
        row = selected[-1] if selected else None
    else:
        row = rows[-1]
    if row is None:
        raise ValueError("指定日期没有公开快照")

    end_day = str(row.get("account", {}).get("as_of") or "")
    cutoff = (date.fromisoformat(end_day) - timedelta(days=int(fill_days))).isoformat()
    cutoff = max(cutoff, launch_day)
    fills = sort_public_fills(
        (
            item for item in row.get("fills", [])
            if cutoff <= str(item.get("date") or "") <= end_day
        )
    )
    valuation = row.get("valuation")
    if valuation is not None and str(valuation.get("date") or "") < launch_day:
        raise ValueError("公开快照包含上线前估值")

    performance = dict(row.get("performance") or {})
    raw_series = [
        item
        for item in (performance.get("series") or [])
        if cutoff <= str(item.get("date") or "") <= end_day
    ]
    series: list[dict[str, Any]] = []
    peak = 0.0
    for item in raw_series:
        value = float(item["total_equity"])
        peak = max(peak, value)
        point = {
            "date": str(item["date"]),
            "total_equity": value,
            "drawdown": round(value / peak - 1.0, 6) if peak > 0 else 0.0,
        }
        if item.get("benchmark_equity") is None:
            raise ValueError("公开快照曲线缺少 benchmark_equity")
        point["benchmark_equity"] = float(item["benchmark_equity"])
        series.append(point)
    summary = summarize_performance(series, len(fills))
    summary["trading_days"] = sum(
        1 for item in series if str(item["date"]) > launch_day
    )
    performance = {
        "period_start": series[0]["date"] if series else None,
        "period_end": series[-1]["date"] if series else None,
        **summary,
        "series": series,
    }

    instruction = row.get("next_instruction")
    if instruction is not None and (
        str(instruction.get("signal_date") or "") < launch_day
        or str(instruction.get("execute_date") or "") < launch_day
    ):
        instruction = None
    payload = {
        **row,
        "account": {**row.get("account", {}), "launch_date": launch_day},
        "fills": fills,
        "next_instruction": instruction,
        "performance": performance,
        "disclaimer": "非投资建议",
    }
    assert_public_contract(payload, context="公开快照")
    return payload
