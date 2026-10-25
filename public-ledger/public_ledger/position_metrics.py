"""Shared public position metrics."""

from __future__ import annotations

import math
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any


_CENT = Decimal("0.01")


def position_cost_price(cost_basis: Any, quantity: Any) -> float | None:
    """Return per-share cost, or None when the inputs cannot support it."""
    try:
        cost = float(cost_basis)
        shares = int(quantity)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(cost) or cost <= 0 or shares <= 0:
        return None
    return round(cost / shares, 6)


def position_pnl_pct(market_value: Any, cost_basis: Any) -> float | None:
    """Return unrealized return against total cost, or None when unreliable."""
    try:
        market = float(market_value)
        cost = float(cost_basis)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(market) or not math.isfinite(cost) or market < 0 or cost <= 0:
        return None
    value = market / cost - 1.0
    return round(value, 6) if math.isfinite(value) else None


def position_pnl_amount(market_value: Any, cost_basis: Any) -> float | None:
    """Return cent-quantized unrealized P&L, or None when cost is unreliable."""
    try:
        market = Decimal(str(market_value))
        cost = Decimal(str(cost_basis))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not market.is_finite() or not cost.is_finite() or market < 0 or cost <= 0:
        return None
    amount = (market - cost).quantize(_CENT, rounding=ROUND_HALF_UP)
    if amount == 0:
        amount = Decimal("0.00")
    return float(amount)
