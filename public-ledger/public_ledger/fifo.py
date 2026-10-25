"""Shared FIFO lot matching for public realized P&L."""

from __future__ import annotations

from collections import defaultdict, deque
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any


_CENT = Decimal("0.01")
_RATE = Decimal("0.000001")
_ZERO = Decimal("0")


def _finite_decimal(value: Any, field: str) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as error:
        raise ValueError(f"{field}必须是有限数") from error
    if not number.is_finite():
        raise ValueError(f"{field}必须是有限数")
    return number


def _quantity(value: Any) -> Decimal:
    number = _finite_decimal(value, "数量")
    if number <= 0 or number != number.to_integral_value():
        raise ValueError("数量必须为正整数")
    return number


class FifoPositionLedger:
    """Track per-code buy lots and consume them strictly in FIFO order."""

    def __init__(self) -> None:
        self._lots: dict[str, deque[tuple[Decimal, Decimal]]] = defaultdict(deque)

    def add_buy(self, code: str, quantity: Any, total_cost: Any) -> None:
        quantity_value = _quantity(quantity)
        cost_value = _finite_decimal(total_cost, "买入总成本")
        if cost_value < 0:
            raise ValueError("买入总成本必须为非负有限数")
        self._lots[str(code)].append((quantity_value, cost_value))

    def sell(
        self, code: str, quantity: Any, net_proceeds: Any
    ) -> tuple[Decimal, Decimal] | None:
        """Return cent-quantized P&L and six-place return, or None if unsafe."""
        quantity_value = _quantity(quantity)
        proceeds_value = _finite_decimal(net_proceeds, "卖出净收入")

        lots = self._lots.get(str(code))
        if not lots:
            return None
        available = sum((lot_quantity for lot_quantity, _ in lots), _ZERO)
        if available < quantity_value:
            return None

        remaining = quantity_value
        cost = _ZERO
        for lot_quantity, lot_cost in lots:
            if remaining <= 0:
                break
            taken = min(remaining, lot_quantity)
            cost += lot_cost * taken / lot_quantity
            remaining -= taken
        if cost <= 0:
            return None

        remaining = quantity_value
        while remaining > 0:
            lot_quantity, lot_cost = lots[0]
            taken = min(remaining, lot_quantity)
            if taken >= lot_quantity:
                lots.popleft()
            else:
                lots[0] = (
                    lot_quantity - taken,
                    lot_cost * (lot_quantity - taken) / lot_quantity,
                )
            remaining -= taken
        if not lots:
            self._lots.pop(str(code), None)

        pnl = proceeds_value - cost
        return (
            pnl.quantize(_CENT, rounding=ROUND_HALF_UP),
            (pnl / cost).quantize(_RATE, rounding=ROUND_HALF_UP),
        )

    def open_position(self, code: str) -> tuple[int, Decimal]:
        lots = self._lots.get(str(code), ())
        return (
            int(sum((quantity for quantity, _ in lots), _ZERO)),
            sum((cost for _, cost in lots), _ZERO),
        )

    def open_positions(self) -> dict[str, tuple[int, Decimal]]:
        result: dict[str, tuple[int, Decimal]] = {}
        for code in self._lots:
            quantity, cost = self.open_position(code)
            if quantity > 0:
                result[code] = (quantity, cost)
        return result
