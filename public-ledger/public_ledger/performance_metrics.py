"""Shared summary metrics for the public equity series."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any


def summarize_performance(
    series: Iterable[Mapping[str, Any]], trade_count: int
) -> dict[str, Any]:
    """Summarize a public equity series without inferring missing data."""
    points = list(series)
    if not points:
        return {
            "total_return": None,
            "max_drawdown": None,
            "trading_days": 0,
            "trade_count": 0,
        }

    first = float(points[0]["total_equity"])
    last = float(points[-1]["total_equity"])
    max_drawdown = min(float(point["drawdown"]) for point in points)
    return {
        "total_return": round(last / first - 1.0, 6) if first > 0 else None,
        "max_drawdown": round(max_drawdown, 6),
        "trading_days": len(points),
        "trade_count": int(trade_count),
    }
